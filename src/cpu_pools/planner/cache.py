# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Find and reconstruct exact cache-optimal allocations."""

from functools import lru_cache
from itertools import product

from .models import CacheDomain, CPUPlannerError, PhysicalCore, _Layout
from .numa import _bounded_counts

_CacheState = tuple[tuple[tuple[int, ...], int], ...]


def _pairs(mask: int) -> int:
    groups = mask.bit_count()
    return groups * (groups - 1) // 2


class _CacheAllocator:
    """Exact cache-domain search, memoized by interchangeable domain states."""

    def __init__(self, layout: _Layout) -> None:
        self.layout = layout
        self.group_count = len(layout.groups)
        self.node_count = len(layout.nodes)
        self._cached_cost = lru_cache(maxsize=50_000)(self._cost)
        self._cached_local_cost = lru_cache(maxsize=50_000)(self._local_cost)
        self._cached_local_fits = lru_cache(maxsize=200_000)(self._local_fits)

    def node_local_domains(
        self, domains: _CacheState
    ) -> tuple[tuple[tuple[int, int], ...], ...] | None:
        """Split domains per NUMA node, or return None when a domain spans nodes."""
        if any(sum(value > 0 for value in counts) != 1 or mask for counts, mask in domains):
            return None
        return tuple(
            tuple(sorted(((counts[node], 0) for counts, _ in domains if counts[node])))
            for node in range(self.node_count)
        )

    def local_node_lower_bound(
        self, local: tuple[tuple[int, int], ...], column: tuple[int, ...]
    ) -> int:
        """Return a safe lower bound on one NUMA node's cache cost."""
        return self._local_lower_bound(local, column)

    def local_cost_within(
        self, local: tuple[tuple[int, int], ...], column: tuple[int, ...], limit: int
    ) -> int | None:
        """Return one NUMA node's exact cache cost if it is at most ``limit``, else None."""
        if sum(size for size, _ in local) != sum(column):
            return None
        for cost in range(self._local_lower_bound(local, column), limit + 1):
            if self._cached_local_fits(local, column, cost):
                return cost
        return None

    def _local_fits(
        self, domains: tuple[tuple[int, int], ...], demands: tuple[int, ...], budget: int
    ) -> bool:
        if not domains:
            return not any(demands)
        if self._local_lower_bound(domains, demands) > budget:
            return False
        size, mask = domains[0]
        for assignment in _bounded_counts(size, demands, (0,) * self.group_count):
            used = mask
            for group, amount in enumerate(assignment):
                if amount:
                    used |= 1 << group
            cost = _pairs(used)
            if cost > budget:
                continue
            remaining = tuple(
                value - amount for value, amount in zip(demands, assignment, strict=True)
            )
            if self._cached_local_fits(domains[1:], remaining, budget - cost):
                return True
        return False

    def minimum(self, domains: _CacheState, demands: tuple[int, ...]) -> int | None:
        finished = sum(_pairs(mask) for counts, mask in domains if not any(counts))
        live = tuple(
            sorted(
                ((counts, mask) for counts, mask in domains if any(counts)),
                key=lambda item: (
                    sum(value > 0 for value in item[0]) == 1,
                    item[1] == 0,
                    sum(item[0]),
                    item,
                ),
            )
        )
        if all(sum(value > 0 for value in counts) == 1 for counts, _ in live):
            total = 0
            for node in range(self.node_count):
                local = tuple(
                    sorted(
                        ((counts[node], mask) for counts, mask in live if counts[node]),
                        key=lambda item: (item[1] == 0, item[0], item[1]),
                    )
                )
                local_demands = tuple(
                    demands[self.layout.index(group, node)] for group in range(self.group_count)
                )
                cost = self._cached_local_cost(local, local_demands)
                if cost is None:
                    return None
                total += cost
            return finished + total
        cost = self._cached_cost(live, demands)
        return None if cost is None else finished + cost

    def lower_bound(self, domains: _CacheState, demands: tuple[int, ...]) -> int:
        """Return a safe cache-score lower bound for pruning allocation matrices."""
        finished = sum(_pairs(mask) for counts, mask in domains if not any(counts))
        live = tuple((counts, mask) for counts, mask in domains if any(counts))
        if all(sum(value > 0 for value in counts) == 1 for counts, _ in live):
            bound = 0
            for node in range(self.node_count):
                local = tuple((counts[node], mask) for counts, mask in live if counts[node])
                local_demands = tuple(
                    demands[self.layout.index(group, node)] for group in range(self.group_count)
                )
                bound += self._local_lower_bound(local, local_demands)
        else:
            bound = self._lower_bound(live, demands)
        return finished + bound

    def _lower_bound(self, domains: _CacheState, demands: tuple[int, ...]) -> int:
        shared = sum(mask.bit_count() > 1 for _, mask in domains)
        bound = shared
        forced_local_shared = 0
        for node in range(self.node_count):
            local = [
                (counts[node], mask)
                for counts, mask in domains
                if counts[node] and sum(value > 0 for value in counts) == 1
            ]
            # Spanning domains are deliberately omitted: treating them as local
            # could count one shared domain more than once or overstate pure
            # capacity after it has consumed demand.
            pure_limit = 0
            for group in range(self.group_count):
                available = demands[self.layout.index(group, node)]
                sizes = sorted(size for size, mask in local if mask in (0, 1 << group))
                for size in sizes:
                    if size > available:
                        break
                    available -= size
                    pure_limit += 1
            forced_local_shared += max(0, len(local) - pure_limit)
        bound = max(bound, forced_local_shared)
        bound += sum(max(0, _pairs(mask) - 1) for _, mask in domains)
        return bound

    def _choices(
        self, counts: tuple[int, ...], mask: int, demands: tuple[int, ...]
    ) -> list[tuple[int, tuple[int, ...]]]:
        per_node = [
            tuple(
                _bounded_counts(
                    counts[node],
                    tuple(
                        demands[self.layout.index(group, node)]
                        for group in range(self.group_count)
                    ),
                    (0,) * self.group_count,
                )
            )
            for node in range(self.node_count)
        ]
        choices = []
        for parts in product(*per_node):
            assignment = tuple(
                parts[node][group]
                for group in range(self.group_count)
                for node in range(self.node_count)
            )
            used = mask
            for group in range(self.group_count):
                if any(parts[node][group] for node in range(self.node_count)):
                    used |= 1 << group
            choices.append((_pairs(used), assignment))
        return sorted(choices, key=lambda item: (item[0], tuple(-value for value in item[1])))

    def _cost(self, domains: _CacheState, demands: tuple[int, ...]) -> int | None:
        if not domains:
            return None if any(demands) else 0
        if any(
            sum(counts[node] for counts, _ in domains)
            != sum(demands[self.layout.index(group, node)] for group in range(self.group_count))
            for node in range(self.node_count)
        ):
            return None
        lower = self._lower_bound(domains, demands)
        best: int | None = None
        counts, mask = domains[0]
        for cost, assignment in self._choices(counts, mask, demands):
            if best is not None and cost >= best:
                continue
            remaining = tuple(
                value - used for value, used in zip(demands, assignment, strict=True)
            )
            if best is not None and cost + self._lower_bound(domains[1:], remaining) >= best:
                continue
            rest = self.minimum(domains[1:], remaining)
            if rest is not None and (best is None or cost + rest < best):
                best = cost + rest
                if best == lower:
                    break
        return best

    def _local_cost(
        self, domains: tuple[tuple[int, int], ...], demands: tuple[int, ...]
    ) -> int | None:
        if not domains:
            return None if any(demands) else 0
        if sum(size for size, _ in domains) != sum(demands):
            return None

        lower = self._local_lower_bound(domains, demands)

        best: int | None = None
        size, mask = domains[0]
        choices = []
        for assignment in _bounded_counts(size, demands, (0,) * self.group_count):
            used = mask
            for group, amount in enumerate(assignment):
                if amount:
                    used |= 1 << group
            choices.append((_pairs(used), assignment))
        for cost, assignment in sorted(
            choices, key=lambda item: (item[0], tuple(-value for value in item[1]))
        ):
            if best is not None and cost >= best:
                continue
            remaining = tuple(
                value - amount for value, amount in zip(demands, assignment, strict=True)
            )
            rest_domains = domains[1:]
            if (
                best is not None
                and cost + self._local_lower_bound(rest_domains, remaining) >= best
            ):
                continue
            rest = self._cached_local_cost(rest_domains, remaining)
            if rest is not None and (best is None or cost + rest < best):
                best = cost + rest
                if best == lower:
                    break
        return best

    def _local_lower_bound(
        self, domains: tuple[tuple[int, int], ...], demands: tuple[int, ...]
    ) -> int:
        shared = sum(mask.bit_count() > 1 for _, mask in domains)
        pure_limit = 0
        for group in range(self.group_count):
            available = demands[group]
            sizes = sorted(size for size, mask in domains if mask in (0, 1 << group))
            for size in sizes:
                if size > available:
                    break
                available -= size
                pure_limit += 1
        return max(shared, len(domains) - pure_limit) + sum(
            max(0, _pairs(mask) - 1) for _, mask in domains
        )


def _cache_domains(
    cores: tuple[PhysicalCore, ...], nodes: tuple[int, ...]
) -> tuple[_CacheState, dict[CacheDomain, int]]:
    caches = sorted(
        {core.cache for core in cores if core.cache is not None},
        key=lambda cache: (cache.level, cache.cpu_ids),
    )
    indexes = {cache: index for index, cache in enumerate(caches)}
    capacities = [[0] * len(nodes) for _ in caches]
    for core in cores:
        if core.cache is None:
            raise CPUPlannerError("Cannot establish cache topology for an eligible core")
        capacities[indexes[core.cache]][nodes.index(core.numa_node)] += 1
    return tuple((tuple(counts), 0) for counts in capacities), indexes


def _lexicographic_cores(
    cores: tuple[PhysicalCore, ...],
    layout: _Layout,
    counts: tuple[tuple[int, ...], ...],
    domains: _CacheState,
    indexes: dict[CacheDomain, int],
    solver: _CacheAllocator,
    cache_score: int,
) -> tuple[tuple[PhysicalCore, ...], ...]:
    """Take each earliest core only when an optimal completion still exists."""
    remaining = [value for row in counts for value in row]
    state = list(domains)
    selected: dict[int, int] = {}
    for group in range(len(counts)):
        for index, core in enumerate(cores):
            node = layout.nodes.index(core.numa_node)
            demand_index = layout.index(group, node)
            if index in selected or remaining[demand_index] == 0:
                continue
            if core.cache is None:
                raise CPUPlannerError("Cannot establish cache topology for an eligible core")
            cache_index = indexes[core.cache]
            original = state[cache_index]
            capacities, mask = original
            capacities = tuple(value - int(i == node) for i, value in enumerate(capacities))
            state[cache_index] = (capacities, mask | (1 << group))
            remaining[demand_index] -= 1
            if solver.minimum(tuple(state), tuple(remaining)) == cache_score:
                selected[index] = group
            else:
                state[cache_index] = original
                remaining[demand_index] += 1
    if any(remaining) or len(selected) != len(cores):
        raise CPUPlannerError("Cannot reconstruct the optimal CPU allocation")
    return tuple(
        tuple(core for index, core in enumerate(cores) if selected[index] == group)
        for group in range(len(counts))
    )
