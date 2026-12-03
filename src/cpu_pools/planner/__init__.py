# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read-only host topology collection and whole-core CPU pool planning."""

from .allocation import _allocate_cpu_pools
from .devices import physical_network_devices
from .models import (
    CacheDomain,
    CPUConstraints,
    CPUPlan,
    CPUPlannerError,
    CPUPool,
    CPUProfile,
    CPURequirement,
    Device,
    HostTopology,
    PhysicalCore,
)
from .profiles import _requirements, _select_profile
from .topology import collect_host_topology

__all__ = [
    "CacheDomain",
    "CPUConstraints",
    "CPUPlan",
    "CPUPlannerError",
    "CPUPool",
    "CPUProfile",
    "CPURequirement",
    "Device",
    "HostTopology",
    "PhysicalCore",
    "collect_host_topology",
    "physical_network_devices",
    "plan_cpu_pools",
    "validated_cpu_plan",
]


def plan_cpu_pools(topology: HostTopology, *, components: frozenset[str]) -> CPUPlan:
    """Select a host profile and return a read-only CPU pool plan."""
    profile = _select_profile(topology)
    return _allocate_cpu_pools(topology, profile, _requirements(profile, components))


def validated_cpu_plan(topology: HostTopology, *, components: frozenset[str]) -> CPUPlan:
    """Plan for deployment only when the matching hardware profile is validated."""
    profile = _select_profile(topology)
    if components not in profile.validated_components:
        raise CPUPlannerError(
            f"Host CPU profile {profile.name} version {profile.version} is not validated "
            f"for components {sorted(components)}"
        )
    return _allocate_cpu_pools(topology, profile, _requirements(profile, components))
