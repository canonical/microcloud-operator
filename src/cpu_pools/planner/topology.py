# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Collect host CPU, memory, device and cgroup topology."""

import platform
import re
from pathlib import Path
from uuid import UUID

from .constraints import _constraints
from .devices import _osd_device_snapshot, _ovn_device_snapshot
from .models import (
    CacheDomain,
    CPUConstraints,
    CPUPlannerError,
    HostTopology,
    PhysicalCore,
)
from .sysfs import _number, _read, _read_ids


def _cpu_node(cpu_path: Path) -> int:
    try:
        nodes = [
            int(match.group(1))
            for entry in cpu_path.iterdir()
            if (match := re.fullmatch(r"node([0-9]+)", entry.name)) and entry.is_dir()
        ]
    except OSError as exc:
        raise CPUPlannerError(f"Cannot inspect NUMA nodes for {cpu_path}: {exc}") from exc
    if len(nodes) != 1:
        raise CPUPlannerError(f"Cannot establish a unique NUMA node for {cpu_path}")
    return nodes[0]


def _cache(cpu_path: Path, cpu_id: int, present: frozenset[int]) -> CacheDomain:
    cache_path = cpu_path / "cache"
    try:
        indexes = sorted(
            path for path in cache_path.iterdir() if re.fullmatch(r"index[0-9]+", path.name)
        )
    except OSError as exc:
        raise CPUPlannerError(f"Cannot inspect cache topology for CPU {cpu_id}: {exc}") from exc
    candidates = []
    for index in indexes:
        kind = _read(index / "type")
        level = _number(index / "level")
        if level == 0 or kind not in ("Data", "Instruction", "Unified"):
            raise CPUPlannerError(f"Invalid cache metadata in {index}")
        cpus = _read_ids(index / "shared_cpu_list")
        if cpu_id not in cpus or not cpus <= present:
            raise CPUPlannerError(f"Invalid cache membership in {index}")
        if kind in ("Data", "Unified"):
            candidates.append(CacheDomain(level, tuple(sorted(cpus))))
    if not candidates:
        raise CPUPlannerError(f"No data or unified cache for CPU {cpu_id}")
    level = max(cache.level for cache in candidates)
    highest = {cache for cache in candidates if cache.level == level}
    if len(highest) != 1:
        raise CPUPlannerError(f"Ambiguous highest-level cache for CPU {cpu_id}")
    return highest.pop()


def _arm_identities(
    identities: tuple[tuple[int, tuple[tuple[str, str], ...]], ...], online_cpus: frozenset[int]
) -> dict[int, dict[str, str]]:
    """Return each online CPU's identity fields, requiring a complete implementer and part."""
    by_cpu = dict(identities)
    result: dict[int, dict[str, str]] = {}
    for cpu in sorted(online_cpus):
        fields = by_cpu.get(cpu)
        if fields is None:
            raise CPUPlannerError(f"CPU {cpu} is missing from /proc/cpuinfo")
        values: dict[str, str] = {}
        for key, value in fields:
            if values.setdefault(key, value) != value:
                raise CPUPlannerError(f"CPU {cpu} reports conflicting {key}")
        for field in ("cpu implementer", "cpu part"):
            if field not in values:
                raise CPUPlannerError(f"CPU {cpu} is missing {field} in /proc/cpuinfo")
        result[cpu] = values
    return result


_CoreKey = tuple[int, int | None, int, int]
_CoreGroup = tuple[frozenset[int], int, CacheDomain | None]


def _read_core_topology(cpu_path: Path) -> tuple[_CoreKey, frozenset[int]]:
    topology = cpu_path / "topology"
    siblings = _read_ids(topology / "thread_siblings_list")
    die_path = topology / "die_id"
    die = _number(die_path) if die_path.exists() else None
    key = (
        _number(topology / "physical_package_id"),
        die,
        _number(topology / "core_id"),
        min(siblings),
    )
    return key, siblings


def _previous_cpu_cores(
    previous: HostTopology | None, present_cpus: frozenset[int]
) -> dict[int, PhysicalCore]:
    previous_cpus: dict[int, PhysicalCore] = {}
    if previous is not None:
        for core in previous.cores:
            for cpu_id in core.cpu_ids:
                if cpu_id in previous_cpus:
                    raise CPUPlannerError(f"Duplicate CPU {cpu_id} in previous topology")
                previous_cpus[cpu_id] = core
        if previous_cpus.keys() != present_cpus:
            raise CPUPlannerError("Present CPUs differ from the previous topology")
    return previous_cpus


def _add_offline_cores(
    cpu_root: Path,
    constraints: CPUConstraints,
    previous: HostTopology | None,
    groups: dict[_CoreKey, _CoreGroup],
    membership: dict[int, _CoreKey],
) -> None:
    """Complete the collected groups with known offline core membership."""
    if previous is not None:
        for core in previous.cores:
            siblings = frozenset(core.cpu_ids)
            if siblings & constraints.online_cpus:
                continue
            key = (core.socket, core.die, core.core, min(siblings))
            if key in groups:
                raise CPUPlannerError(f"Duplicate core {key} in previous topology")
            groups[key] = (siblings, core.numa_node, None)
            for sibling in siblings:
                membership[sibling] = key

    for cpu_id in sorted(constraints.present_cpus - constraints.online_cpus):
        if previous is not None and cpu_id in membership:
            continue
        path = cpu_root / f"cpu{cpu_id}"
        if not (path / "topology").is_dir():
            continue
        key, siblings = _read_core_topology(path)
        if cpu_id not in siblings or not siblings <= constraints.present_cpus:
            raise CPUPlannerError(f"Inconsistent offline sibling membership for CPU {cpu_id}")
        node = _cpu_node(path)
        if key in groups:
            known_siblings, known_node, _ = groups[key]
            if siblings != known_siblings or node != known_node:
                raise CPUPlannerError(f"Inconsistent offline topology for CPU {cpu_id}")
        else:
            if siblings & constraints.online_cpus:
                raise CPUPlannerError(f"Inconsistent offline sibling membership for CPU {cpu_id}")
            groups[key] = (siblings, node, None)
        for sibling in siblings:
            other = membership.setdefault(sibling, key)
            if other != key:
                raise CPUPlannerError(f"CPU {sibling} belongs to multiple cores")


def _core_exclusions(
    siblings: frozenset[int], node: int, constraints: CPUConstraints
) -> tuple[str, ...]:
    exclusions = []
    if not siblings <= constraints.online_cpus:
        exclusions.append("offline")
    if not siblings <= constraints.allowed_cpus:
        exclusions.append("not allowed")
    if siblings & constraints.isolated_cpus:
        exclusions.append("isolated")
    if siblings & constraints.reserved_cpus:
        exclusions.append("reserved")
    if node not in constraints.online_memory_nodes:
        exclusions.append("no online memory")
    if node not in constraints.allowed_memory_nodes:
        exclusions.append("memory node not allowed")
    return tuple(exclusions)


def _cores(
    cpu_root: Path, constraints: CPUConstraints, previous: HostTopology | None
) -> tuple[PhysicalCore, ...]:
    groups: dict[_CoreKey, _CoreGroup] = {}
    membership: dict[int, _CoreKey] = {}
    caches: dict[int, CacheDomain] = {}
    previous_cpus = _previous_cpu_cores(previous, constraints.present_cpus)

    for cpu_id in sorted(constraints.online_cpus):
        path = cpu_root / f"cpu{cpu_id}"
        key, siblings = _read_core_topology(path)
        if cpu_id not in siblings or not siblings <= constraints.present_cpus:
            raise CPUPlannerError(f"Invalid sibling membership for CPU {cpu_id}")
        node = _cpu_node(path)
        if previous is not None:
            old_core = previous_cpus[cpu_id]
            old_siblings = frozenset(old_core.cpu_ids)
            die_path = path / "topology/die_id"
            if (
                key[0] != old_core.socket
                or (die_path.exists() and key[1] != old_core.die)
                or key[2] != old_core.core
                or node != old_core.numa_node
                or not siblings <= old_siblings
                or siblings & constraints.online_cpus != old_siblings & constraints.online_cpus
            ):
                raise CPUPlannerError(f"CPU {cpu_id} differs from the previous topology")
            siblings = old_siblings
            key = (
                old_core.socket,
                old_core.die,
                old_core.core,
                min(old_siblings),
            )
        cache = _cache(path, cpu_id, constraints.present_cpus)
        if not (siblings & constraints.online_cpus) <= set(cache.cpu_ids):
            raise CPUPlannerError(f"Cache does not contain all online siblings of CPU {cpu_id}")
        existing = groups.get(key)
        if existing is not None and existing != (siblings, node, cache):
            raise CPUPlannerError(f"Inconsistent topology for physical core {key}")
        groups[key] = (siblings, node, cache)
        caches[cpu_id] = cache
        for sibling in siblings:
            other = membership.setdefault(sibling, key)
            if other != key:
                raise CPUPlannerError(f"CPU {sibling} belongs to multiple cores")

    _add_offline_cores(cpu_root, constraints, previous, groups, membership)
    identities: dict[tuple[int, int, int], _CoreKey] = {}
    for key in groups:
        if key[1] is None:
            continue
        other = identities.setdefault((key[0], key[1], key[2]), key)
        if other != key:
            raise CPUPlannerError(
                f"Conflicting sibling reports for physical core {key[:3]}: "
                f"CPUs {sorted(groups[other][0])} and {sorted(groups[key][0])}"
            )
    # The kernel drops topology for offline CPUs and the sibling lists of online
    # ones (nosmt), so an offline CPU with no topology cannot be placed in a core.
    missing = {
        cpu_id
        for cpu_id in constraints.present_cpus - membership.keys()
        if cpu_id in constraints.online_cpus or (cpu_root / f"cpu{cpu_id}/topology").is_dir()
    }
    if missing:
        raise CPUPlannerError(f"Cannot establish sibling membership for CPUs {sorted(missing)}")
    cache_membership: dict[int, CacheDomain] = {}
    for cache in caches.values():
        for shared in cache.cpu_ids:
            existing = cache_membership.setdefault(shared, cache)
            if existing != cache:
                raise CPUPlannerError(f"Inconsistent cache membership for CPU {shared}")

    cores = []
    for (socket, die, core, _), (siblings, node, cache) in sorted(
        groups.items(),
        key=lambda item: (
            item[0][0],
            -1 if item[0][1] is None else item[0][1],
            item[0][2],
            item[0][3],
        ),
    ):
        cores.append(
            PhysicalCore(
                socket,
                die,
                core,
                node,
                tuple(sorted(siblings)),
                cache,
                _core_exclusions(siblings, node, constraints),
            )
        )
    return tuple(cores)


_CPU_FIELDS = {
    "model name",
    "cpu model",
    "cpu implementer",
    "cpu architecture",
    "cpu part",
    "cpu variant",
    "cpu revision",
}


def _cpu_models(
    proc_root: Path,
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[int, tuple[tuple[str, str], ...]], ...]]:
    models = set()
    processors: dict[int, set[tuple[str, str]]] = {}
    current: int | None = None
    for line in _read(proc_root / "cpuinfo").splitlines():
        key, separator, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if not separator:
            continue
        if key == "processor":
            if not re.fullmatch(r"[0-9]+", value) or int(value) in processors:
                raise CPUPlannerError(f"Invalid processor number in /proc/cpuinfo: {value!r}")
            current = int(value)
            processors[current] = set()
        elif key in _CPU_FIELDS and value:
            models.add((key, value))
            if current is not None:
                processors[current].add((key, value))
    if not models:
        raise CPUPlannerError("Cannot establish CPU model from /proc/cpuinfo")
    identities = tuple((cpu, tuple(sorted(fields))) for cpu, fields in sorted(processors.items()))
    return tuple(sorted(models)), identities


def collect_host_topology(
    *,
    osd_devices: tuple[str, ...],
    ovn_devices: tuple[str, ...],
    reserved_cpus: frozenset[int],
    owned_cgroups: frozenset[Path] = frozenset(),
    previous: HostTopology | None = None,
    sysfs_root: Path = Path("/sys"),
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> HostTopology:
    """Collect host facts and configured device locality without using LXD.

    ``reserved_cpus`` contains reservations known outside cgroups.
    ``owned_cgroups`` contains caller-verified owned paths relative to the
    parent cgroup. ``previous`` is this host's snapshot from the same boot.
    Before applying a plan, recollect and compare device identities and locality;
    collection alone does not ensure the snapshot remains current.
    """
    cpu_root = sysfs_root / "devices/system/cpu"
    node_root = sysfs_root / "devices/system/node"
    if any(path.is_absolute() or not path.parts or ".." in path.parts for path in owned_cgroups):
        raise CPUPlannerError("Invalid owned cgroup path")
    constraints = _constraints(cpu_root, node_root, cgroup_root, reserved_cpus, owned_cgroups)
    architecture = platform.machine()
    if not architecture:
        raise CPUPlannerError("Cannot establish host CPU architecture")
    models, identities = _cpu_models(proc_root)
    boot_path = proc_root / "sys/kernel/random/boot_id"
    try:
        boot_id = str(UUID(_read(boot_path)))
    except ValueError as exc:
        raise CPUPlannerError(f"Invalid host boot ID in {boot_path}") from exc
    if previous is not None:
        if previous.boot_id != boot_id:
            raise CPUPlannerError("Previous topology is from a different host boot")
        if previous.architecture != architecture or previous.cpu_models != models:
            raise CPUPlannerError("Host CPU identity differs from the previous topology")
    if architecture in ("aarch64", "arm64"):
        _arm_identities(identities, constraints.online_cpus)
    cores = _cores(cpu_root, constraints, previous)
    if len(set(osd_devices)) != len(osd_devices) or len(set(ovn_devices)) != len(ovn_devices):
        raise CPUPlannerError("Duplicate configured devices")
    osd_snapshots = tuple(_osd_device_snapshot(name, sysfs_root) for name in osd_devices)
    ovn_snapshots = tuple(_ovn_device_snapshot(name, sysfs_root) for name in ovn_devices)
    osds, ovn = osd_snapshots, ovn_snapshots
    block_ids = [device.identity[:2] for device in osds]
    if len(set(block_ids)) != len(block_ids):
        raise CPUPlannerError("Duplicate configured block devices")
    for core in cores:
        if (
            core.numa_node not in constraints.online_nodes
            and set(core.cpu_ids) & constraints.online_cpus
        ):
            raise CPUPlannerError(f"Online core has an unknown NUMA node: {core.numa_node}")
    for device in (*osds, *ovn):
        if device.numa_node not in constraints.online_nodes:
            raise CPUPlannerError(
                f"Device {device.name} has an unknown NUMA node: {device.numa_node}"
            )
    if (
        constraints != _constraints(cpu_root, node_root, cgroup_root, reserved_cpus, owned_cgroups)
        or _read(boot_path) != boot_id
    ):
        raise CPUPlannerError("Host CPU or memory constraints changed during topology collection")
    try:
        osd_after = tuple(_osd_device_snapshot(name, sysfs_root) for name in osd_devices)
        ovn_after = tuple(_ovn_device_snapshot(name, sysfs_root) for name in ovn_devices)
    except CPUPlannerError as exc:
        raise CPUPlannerError(
            "Configured device identity or locality changed during topology collection"
        ) from exc
    if osd_after != osd_snapshots or ovn_after != ovn_snapshots:
        raise CPUPlannerError(
            "Configured device identity or locality changed during topology collection"
        )
    return HostTopology(
        architecture=architecture,
        cpu_models=models,
        cpu_identities=identities,
        boot_id=boot_id,
        cores=cores,
        cache_domains=tuple(
            sorted(
                {core.cache for core in cores if core.cache is not None},
                key=lambda cache: (cache.level, cache.cpu_ids),
            )
        ),
        constraints=constraints,
        osd_devices=osds,
        ovn_devices=ovn,
    )
