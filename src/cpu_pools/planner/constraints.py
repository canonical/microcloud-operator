# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read cgroup and host CPU and memory constraints."""

import os
import re
from pathlib import Path

from .models import CPUConstraints, CPUPlannerError
from .sysfs import _read, _read_ids


def _partition_cpus(
    root: Path, owned_cgroups: frozenset[Path]
) -> tuple[frozenset[int], frozenset[int], tuple[tuple[Path, frozenset[int]], ...]]:
    """Find CPUs held by owned and other descendant cgroups."""
    reserved: set[int] = set()
    owned: set[int] = set()
    invalid_owned: list[tuple[Path, frozenset[int]]] = []

    def failed(exc: OSError) -> None:
        raise CPUPlannerError(f"Cannot inspect cgroup partitions: {exc}") from exc

    for directory, _, files in os.walk(root, onerror=failed):
        path = Path(directory)
        if path == root or "cpuset.cpus.partition" not in files:
            continue
        partition = _read(path / "cpuset.cpus.partition")
        relative = path.relative_to(root)
        if partition not in ("member", "root", "isolated"):
            if relative not in owned_cgroups or not re.fullmatch(
                r"(?:root|isolated) invalid \([^()\r\n]+\)", partition
            ):
                raise CPUPlannerError(f"Invalid cgroup partition at {path}: {partition!r}")
            exclusive = path / "cpuset.cpus.exclusive.effective"
            if not exclusive.exists():
                raise CPUPlannerError(
                    f"Owned cgroup partition drift at {path}: cannot establish availability"
                )
            cpus = _read_ids(exclusive, empty=True)
            if not cpus:
                raise CPUPlannerError(
                    f"Owned cgroup partition drift at {path}: cannot establish availability"
                )
            invalid_owned.append((relative, cpus))
            continue
        exclusive = path / "cpuset.cpus.exclusive.effective"
        if exclusive.exists():
            cpus = _read_ids(exclusive, empty=partition == "member")
        elif partition != "member":
            cpus = _read_ids(path / "cpuset.cpus.effective")
        else:
            continue
        if relative in owned_cgroups:
            owned.update(cpus)
        else:
            reserved.update(cpus)
    return frozenset(reserved), frozenset(owned), tuple(invalid_owned)


def _constraints(
    cpu_root: Path,
    node_root: Path,
    cgroup_root: Path,
    reserved_cpus: frozenset[int],
    owned_cgroups: frozenset[Path],
) -> CPUConstraints:
    present = _read_ids(cpu_root / "present")
    online = _read_ids(cpu_root / "online")
    if not online <= present:
        raise CPUPlannerError("Online CPUs are not all present")
    isolated = _read_ids(cpu_root / "isolated", empty=True)
    parent_effective = _read_ids(cgroup_root / "cpuset.cpus.effective")
    memory = _read_ids(node_root / "has_memory", empty=True)
    online_nodes = _read_ids(node_root / "online")
    allowed_memory = _read_ids(cgroup_root / "cpuset.mems.effective")
    partition_reserved, owned, invalid_owned = _partition_cpus(cgroup_root, owned_cgroups)
    reserved = reserved_cpus | partition_reserved
    claimed = set(reserved | owned)
    for path, cpus in invalid_owned:
        if not cpus <= present:
            raise CPUPlannerError(f"Owned cgroup partition drift at {path}: CPUs are not present")
        if cpus & claimed:
            raise CPUPlannerError(
                f"Owned cgroup partition conflict at {path}: CPUs are reserved elsewhere"
            )
        if cpus & (online - parent_effective):
            raise CPUPlannerError(
                f"Owned cgroup partition conflict at {path}: CPUs are not independently available"
            )
        claimed.update(cpus)
    allowed = parent_effective | (owned & online)
    if not (isolated | allowed | reserved) <= present:
        raise CPUPlannerError("CPU constraints include CPUs not present on the host")
    return CPUConstraints(
        present,
        online,
        parent_effective,
        allowed,
        isolated,
        reserved,
        online_nodes,
        memory & online_nodes,
        allowed_memory,
        tuple(sorted((path for path, _ in invalid_owned), key=str)),
    )
