# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Immutable host facts and planner results."""

from dataclasses import dataclass
from pathlib import Path


class CPUPlannerError(Exception):
    """Raised when host facts cannot be established or planning cannot succeed."""


@dataclass(frozen=True)
class _Layout:
    """Group and NUMA-node layout shared by the allocation solvers."""

    groups: tuple[str, ...]
    nodes: tuple[int, ...]

    def index(self, group: int, node: int) -> int:
        """Return the index in a group-major flattened count matrix."""
        return group * len(self.nodes) + node


@dataclass(frozen=True)
class CacheDomain:
    """A highest-level data or unified cache shared by logical CPUs."""

    level: int
    cpu_ids: tuple[int, ...]


@dataclass(frozen=True)
class PhysicalCore:
    """A physical core, including any known offline siblings."""

    socket: int
    die: int | None
    core: int
    numa_node: int
    cpu_ids: tuple[int, ...]
    cache: CacheDomain | None
    exclusions: tuple[str, ...]


@dataclass(frozen=True)
class Device:
    """A configured device and its preferred NUMA node."""

    name: str
    numa_node: int
    identity: tuple[int | str, ...] = ()


@dataclass(frozen=True)
class CPUConstraints:
    """The host state used to determine whether a core is eligible."""

    present_cpus: frozenset[int]
    online_cpus: frozenset[int]
    parent_effective_cpus: frozenset[int]
    allowed_cpus: frozenset[int]
    isolated_cpus: frozenset[int]
    reserved_cpus: frozenset[int]
    online_nodes: frozenset[int]
    online_memory_nodes: frozenset[int]
    allowed_memory_nodes: frozenset[int]
    invalid_owned_partitions: tuple[Path, ...] = ()


@dataclass(frozen=True)
class HostTopology:
    """An immutable snapshot of the inputs needed by the host planner."""

    architecture: str
    cpu_models: tuple[tuple[str, str], ...]
    cpu_identities: tuple[tuple[int, tuple[tuple[str, str], ...]], ...]
    boot_id: str
    cores: tuple[PhysicalCore, ...]
    cache_domains: tuple[CacheDomain, ...]
    constraints: CPUConstraints
    osd_devices: tuple[Device, ...]
    ovn_devices: tuple[Device, ...]


@dataclass(frozen=True)
class CPURequirement:
    """A group's minimum logical CPUs and percentage of eligible CPUs."""

    name: str
    min_cpus: int
    percent: int | float | None = None


@dataclass(frozen=True)
class CPUProfile:
    """Versioned sizing for a host topology, CPU model and approved component sets."""

    name: str
    version: int
    architecture: str
    cpu_model: str
    sockets: int
    cores_per_socket: int
    threads_per_core: int
    numa_nodes: int
    groups: tuple[CPURequirement, ...]
    components: frozenset[frozenset[str]]
    cpu_identity: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CPUPool:
    """A whole-core allocation and its logical CPUs grouped by NUMA node."""

    name: str
    cores: tuple[PhysicalCore, ...]
    cpu_ids_by_numa: tuple[tuple[int, tuple[int, ...]], ...]
    memory_nodes: tuple[int, ...]


@dataclass(frozen=True)
class CPUPlan:
    """A read-only plan with its input snapshot and optimization scores."""

    profile_name: str
    profile_version: int
    topology: HostTopology
    pools: tuple[CPUPool, ...]
    excluded_cores: tuple[PhysicalCore, ...]
    numa_score: int
    cache_score: int
