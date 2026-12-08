# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Size, validate and assemble CPU pool allocations."""

from fractions import Fraction

from .cache import _cache_domains, _CacheAllocator, _lexicographic_cores
from .joint import _best_node_counts
from .models import (
    CacheDomain,
    CPUPlan,
    CPUPlannerError,
    CPUPool,
    CPUProfile,
    CPURequirement,
    HostTopology,
    PhysicalCore,
    _Layout,
)
from .numa import _minimum_numa_score, _optimal_node_counts
from .topology import _core_exclusions

# Enumerating more optimal matrices than this is slower than the column search,
# except with two nodes, where there are few matrices but each column is expensive.
_ENUMERATION_LIMIT = 2_000
_TWO_NODE_ENUMERATION_FACTOR = 25


def _core_order(core: PhysicalCore) -> tuple[int, int, int, int]:
    return core.socket, -1 if core.die is None else core.die, core.core, min(core.cpu_ids)


def _eligible_cores(topology: HostTopology) -> tuple[PhysicalCore, ...]:
    eligible = tuple(core for core in topology.cores if not core.exclusions)
    if any(not core.cpu_ids for core in eligible):
        raise CPUPlannerError("Invalid eligible core topology: no sibling CPUs")
    cores = tuple(sorted(eligible, key=_core_order))
    if not cores:
        raise CPUPlannerError("No eligible physical cores")
    if len({len(core.cpu_ids) for core in cores}) != 1:
        raise CPUPlannerError("Eligible cores have non-uniform sibling counts")
    seen: set[int] = set()
    for core in cores:
        if (
            len(set(core.cpu_ids)) != len(core.cpu_ids)
            or seen.intersection(core.cpu_ids)
            or _core_exclusions(frozenset(core.cpu_ids), core.numa_node, topology.constraints)
            or core.cache is None
        ):
            raise CPUPlannerError("Invalid eligible core topology")
        seen.update(core.cpu_ids)
    return cores


def _targets(
    requirements: tuple[CPURequirement, ...], cores: tuple[PhysicalCore, ...]
) -> tuple[int, ...]:
    siblings = len(cores[0].cpu_ids)
    targets = []
    for requirement in requirements[1:]:
        percentage = Fraction(str(requirement.percent))
        target = len(cores) * percentage / 100
        targets.append(-(-target.numerator // target.denominator))
    targets.insert(0, len(cores) - sum(targets))
    for requirement, count in zip(requirements, targets, strict=True):
        if count * siblings < requirement.min_cpus:
            raise CPUPlannerError(
                f"{requirement.name} requires at least {requirement.min_cpus} logical CPUs; "
                f"percentage sizing provides {count * siblings}"
            )
    node_count = len({core.numa_node for core in cores})
    if targets[0] < node_count:
        raise CPUPlannerError(
            "Housekeeping requires at least one whole core on each eligible NUMA node"
        )
    return tuple(targets)


def _largest_remainder(total: int, weights: tuple[int, ...]) -> tuple[int, ...]:
    denominator = sum(weights)
    parts = [divmod(total * weight, denominator) for weight in weights]
    counts = [part[0] for part in parts]
    for index in sorted(range(len(weights)), key=lambda index: (-parts[index][1], index))[
        : total - sum(counts)
    ]:
        counts[index] += 1
    return tuple(counts)


def _validate_allocation(
    assignments: tuple[tuple[PhysicalCore, ...], ...],
    cores: tuple[PhysicalCore, ...],
    totals: tuple[int, ...],
    nodes: tuple[int, ...],
    preferred: tuple[tuple[int, ...], ...],
    numa_score: int,
    cache_score: int,
) -> None:
    allocated = tuple(sorted((core for group in assignments for core in group), key=_core_order))
    if allocated != cores or tuple(len(group) for group in assignments) != totals:
        raise CPUPlannerError("CPU pools do not partition eligible cores with the required totals")
    if {core.numa_node for core in assignments[0]} != {core.numa_node for core in cores}:
        raise CPUPlannerError("Housekeeping does not cover every eligible NUMA node")
    actual_numa = sum(
        abs(sum(core.numa_node == node for core in assigned) - preferred[group][index])
        for group, assigned in enumerate(assignments)
        for index, node in enumerate(nodes)
    )
    cache_groups: dict[CacheDomain, set[int]] = {}
    for group, assigned in enumerate(assignments):
        for core in assigned:
            if core.cache is None:
                raise CPUPlannerError("Cannot validate an allocation without cache topology")
            cache_groups.setdefault(core.cache, set()).add(group)
    actual_cache = sum(len(groups) * (len(groups) - 1) // 2 for groups in cache_groups.values())
    if (actual_numa, actual_cache) != (numa_score, cache_score):
        raise CPUPlannerError("CPU pool allocation differs from the optimal scores")


def _allocate_cpu_pools(
    topology: HostTopology, profile: CPUProfile, requirements: tuple[CPURequirement, ...]
) -> CPUPlan:
    """Allocate globally optimal pools for a selected profile without changing the host."""
    cores = _eligible_cores(topology)
    totals = _targets(requirements, cores)
    devices = {
        "microceph": topology.osd_devices,
        "microovn": topology.ovn_devices,
    }
    node_ids = {core.numa_node for core in cores}
    for requirement in requirements:
        node_ids.update(device.numa_node for device in devices.get(requirement.name, ()))
    nodes = tuple(sorted(node_ids))
    layout = _Layout(tuple(requirement.name for requirement in requirements), nodes)
    capacities = tuple(sum(core.numa_node == node for core in cores) for node in nodes)
    preferences: list[tuple[int, ...]] = []
    for requirement, total in zip(requirements, totals, strict=True):
        inventory = devices.get(requirement.name, ())
        weights = (
            tuple(sum(device.numa_node == node for device in inventory) for node in nodes)
            if inventory
            else capacities
        )
        preferences.append(_largest_remainder(total, weights))
    preferred = tuple(preferences)
    numa_score = _minimum_numa_score(totals, preferred, capacities, layout)
    domains, indexes = _cache_domains(cores, nodes)
    solver = _CacheAllocator(layout)
    best_counts: tuple[tuple[int, ...], ...] | None = None
    cache_score: int | None = None
    local_domains = solver.node_local_domains(domains)
    exhausted = True
    limit = _ENUMERATION_LIMIT * (_TWO_NODE_ENUMERATION_FACTOR if len(nodes) <= 2 else 1)
    for visited, counts in enumerate(
        _optimal_node_counts(totals, preferred, capacities, numa_score, layout)
    ):
        if local_domains is not None and visited == limit:
            exhausted = False
            break
        demands = tuple(value for row in counts for value in row)
        if cache_score is not None and solver.lower_bound(domains, demands) >= cache_score:
            continue
        cost = solver.minimum(domains, demands)
        if cost is not None and (cache_score is None or cost < cache_score):
            best_counts, cache_score = counts, cost
            if cost == 0:
                break
    if not exhausted and cache_score != 0:
        # Matrices already visited precede the rest in tie-break order, so only a
        # strictly cheaper plan can replace the incumbent.
        joint = _best_node_counts(
            solver,
            local_domains,
            totals,
            preferred,
            capacities,
            numa_score,
            layout,
            None if cache_score is None else cache_score - 1,
        )
        if joint is not None:
            best_counts, cache_score = joint
    if best_counts is None or cache_score is None:
        raise CPUPlannerError("Cannot satisfy CPU pool allocation requirements")
    assignments = _lexicographic_cores(
        cores, layout, best_counts, domains, indexes, solver, cache_score
    )
    _validate_allocation(assignments, cores, totals, nodes, preferred, numa_score, cache_score)
    pools = []
    for requirement, assigned in zip(requirements, assignments, strict=True):
        cpus = tuple(
            (
                node,
                tuple(
                    sorted(
                        cpu for core in assigned if core.numa_node == node for cpu in core.cpu_ids
                    )
                ),
            )
            for node in nodes
            if any(core.numa_node == node for core in assigned)
        )
        pools.append(
            CPUPool(
                name=requirement.name,
                cores=assigned,
                cpu_ids_by_numa=cpus,
                memory_nodes=()
                if requirement.name == "housekeeping"
                else tuple(node for node, _ in cpus),
            )
        )
    return CPUPlan(
        profile_name=profile.name,
        profile_version=profile.version,
        topology=topology,
        pools=tuple(pools),
        excluded_cores=tuple(core for core in topology.cores if core.exclusions),
        numa_score=numa_score,
        cache_score=cache_score,
    )
