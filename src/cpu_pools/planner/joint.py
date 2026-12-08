# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Jointly optimize NUMA distribution and node-local cache cost by column."""

from collections.abc import Iterator

from .cache import _CacheAllocator
from .models import _Layout

_Columns = tuple[tuple[int, ...], ...]


def _best_node_counts(
    solver: _CacheAllocator,
    local_domains: tuple[tuple[tuple[int, int], ...], ...],
    totals: tuple[int, ...],
    preferred: tuple[tuple[int, ...], ...],
    capacities: tuple[int, ...],
    score: int,
    layout: _Layout,
    upper: int | None = None,
) -> tuple[tuple[tuple[int, ...], ...], int] | None:
    """Return the cache-optimal count matrix among minimum-NUMA-score matrices.

    Caches never span NUMA nodes here, so both scores are sums over node columns.
    A dynamic program over (node, remaining group totals, remaining NUMA budget)
    replaces enumerating every optimal matrix. Ties on cache cost go to the
    row-major lexicographically smallest matrix, matching the enumeration order
    of ``_optimal_node_counts``. ``upper`` is a known achievable cache cost; columns
    that cannot be part of a plan costing at most that are skipped.
    """
    group_count, node_count = len(totals), len(capacities)
    housekeeping = tuple(name == "housekeeping" for name in layout.groups)
    # later_nodes[n] counts nodes after n that need a housekeeping core.
    later_nodes = tuple(sum(c > 0 for c in capacities[n + 1 :]) for n in range(node_count))
    # later_preferred[n][g] is group g's preferred total on nodes after n.
    later_preferred = tuple(
        tuple(sum(preferred[g][m] for m in range(n + 1, node_count)) for g in range(group_count))
        for n in range(node_count)
    )
    column_costs: dict[tuple[int, tuple[int, ...]], int] = {}
    # Maps a state to its exact best result, or to None with the largest cost
    # budget under which no completion was found.
    found: dict[tuple[int, tuple[int, ...], int], tuple[int, _Columns]] = {}
    missed: dict[tuple[int, tuple[int, ...], int], int] = {}

    # Domains pooled across all nodes from each node on: a relaxation that ignores
    # which node holds which cores but still bounds the suffix cache cost.
    pooled = tuple(
        tuple(sorted(domain for local in local_domains[node:] for domain in local))
        for node in range(node_count)
    )
    lower_bounds: dict[tuple[int, tuple[int, ...]], int] = {}

    lower_bounds: dict[tuple[int, tuple[int, ...]], int] = {}

    def column_cost(node: int, column: tuple[int, ...], limit: int) -> int | None:
        """Return the node column's exact cache cost, or None if it exceeds ``limit``."""
        key = (node, column)
        local = local_domains[node]
        known = column_costs.get(key)
        if known is not None:
            return known if known <= limit else None
        bound = lower_bounds.get(key)
        if bound is None:
            bound = lower_bounds[key] = solver.local_node_lower_bound(local, column)
        if bound > limit:
            return None
        cost = solver.local_cost_within(local, column, limit)
        if cost is None:
            lower_bounds[key] = limit + 1
            return None
        column_costs[key] = cost
        return cost

    def columns(
        node: int, remaining: tuple[int, ...], slack: int
    ) -> Iterator[tuple[tuple[int, ...], int]]:
        """Yield feasible columns with their NUMA deviation."""
        capacity = capacities[node]
        later = later_preferred[node]
        target = preferred
        tail = [0] * (group_count + 1)
        base = [0] * group_count
        for g in range(group_count - 1, -1, -1):
            tail[g] = tail[g + 1] + remaining[g]
            base[g] = abs(remaining[g] - target[g][node] - later[g])
        # Each group deviates at least |remaining - preferred(node and later)|.
        excess_budget = slack - sum(base)
        if excess_budget < 0:
            return
        values = [0] * group_count

        def fill(g: int, left: int, excess: int, deviation: int) -> Iterator[tuple[int, int]]:
            if g == group_count:
                if left == 0:
                    yield deviation, excess
                return
            low = max(0, left - tail[g + 1])
            high = min(remaining[g], left)
            if housekeeping[g]:
                low = max(low, int(capacity > 0))
                high = min(high, remaining[g] - later_nodes[node])
            for value in range(low, high + 1):
                own = abs(value - target[g][node])
                extra = own + abs(remaining[g] - value - later[g]) - base[g]
                if extra > excess:
                    continue
                values[g] = value
                yield from fill(g + 1, left - value, excess - extra, deviation + own)

        for deviation, _ in fill(0, capacity, excess_budget, 0):
            yield tuple(values), deviation

    def solve(
        node: int, remaining: tuple[int, ...], slack: int, budget: int
    ) -> tuple[int, _Columns] | None:
        """Return the best completion costing at most ``budget``, if any."""
        if node == node_count:
            return (0, ()) if not any(remaining) and slack >= 0 else None
        key = (node, remaining, slack)
        known = found.get(key)
        if known is not None:
            return known if known[0] <= budget else None
        if missed.get(key, -1) >= budget:
            return None
        if solver.local_node_lower_bound(pooled[node], remaining) > budget:
            missed[key] = max(missed.get(key, -1), budget)
            return None
        best: tuple[int, _Columns] | None = None
        best_key: tuple[int, ...] | None = None
        for column, deviation in columns(node, remaining, slack):
            limit = budget if best is None else best[0]
            cost = column_cost(node, column, limit)
            if cost is None:
                continue
            following = tuple(value - used for value, used in zip(remaining, column, strict=True))
            rest = solve(node + 1, following, slack - deviation, limit - cost)
            if rest is None:
                continue
            total = cost + rest[0]
            candidate = (column, *rest[1])
            candidate_key = tuple(item[g] for g in range(group_count) for item in candidate)
            if best is None or total < best[0] or candidate_key < (best_key or ()):
                best, best_key = (total, candidate), candidate_key
        if best is None:
            missed[key] = max(missed.get(key, -1), budget)
        else:
            found[key] = best
        return best

    result = solve(0, totals, score, 10**9 if upper is None else upper)
    if result is None:
        return None
    cost, matrix = result
    return tuple(tuple(column[g] for column in matrix) for g in range(group_count)), cost
