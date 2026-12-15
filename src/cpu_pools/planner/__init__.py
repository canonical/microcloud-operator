# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read-only host topology collection and whole-core CPU pool planning."""

from .allocation import _allocate_cpu_pools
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
from .profiles import _requirements, _select_profile, _validate_components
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
    "plan_cpu_pools",
]


def plan_cpu_pools(topology: HostTopology, *, components: frozenset[str]) -> CPUPlan:
    """Select a host profile and return a read-only CPU pool plan."""
    _validate_components(components)
    profile = _select_profile(topology, components)
    return _allocate_cpu_pools(topology, profile, _requirements(profile, components))
