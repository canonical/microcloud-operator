# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read-only host topology collection."""

from .models import (
    CacheDomain,
    CPUConstraints,
    CPUPlannerError,
    Device,
    HostTopology,
    PhysicalCore,
)
from .topology import collect_host_topology

__all__ = [
    "CacheDomain",
    "CPUConstraints",
    "CPUPlannerError",
    "Device",
    "HostTopology",
    "PhysicalCore",
    "collect_host_topology",
]
