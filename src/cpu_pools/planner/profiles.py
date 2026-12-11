# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Select and validate host CPU profiles."""

from collections import Counter
from fractions import Fraction

from .models import CPUPlannerError, CPUProfile, CPURequirement, HostTopology
from .topology import _arm_identities

_GROUPS = ("housekeeping", "lxd", "microceph", "microovn")


# Only profiles validated on representative hardware belong in this registry.
_CPU_PROFILES: tuple[CPUProfile, ...] = ()


def _validate_components(components: frozenset[str]) -> None:
    if "lxd" not in components or not components <= set(_GROUPS[1:]):
        raise CPUPlannerError("Components must include LXD and only supported snaps")


def _requirements(profile: CPUProfile, components: frozenset[str]) -> tuple[CPURequirement, ...]:
    _validate_components(components)
    if not profile.name or type(profile.version) is not int or profile.version <= 0:
        raise CPUPlannerError("Invalid profile name or version")
    requirements = {requirement.name: requirement for requirement in profile.groups}
    if len(requirements) != len(profile.groups) or set(requirements) != set(_GROUPS):
        raise CPUPlannerError("Profile must define each CPU group exactly once")
    percentages = []
    for name in _GROUPS:
        requirement = requirements[name]
        if type(requirement.min_cpus) is not int or requirement.min_cpus <= 0:
            raise CPUPlannerError(f"Invalid minimum CPUs for {name}")
        if name == "housekeeping":
            if requirement.percent is not None:
                raise CPUPlannerError("Housekeeping must receive the remainder, not a percentage")
            continue
        if type(requirement.percent) not in (int, float):
            raise CPUPlannerError(f"Invalid CPU percentage for {name}")
        try:
            percent = Fraction(str(requirement.percent))
        except ValueError as exc:
            raise CPUPlannerError(f"Invalid CPU percentage for {name}") from exc
        if not 0 <= percent <= 100:
            raise CPUPlannerError(f"Invalid CPU percentage for {name}")
        percentages.append(percent)
    if sum(percentages) > 100:
        raise CPUPlannerError("Profile CPU percentages exceed 100")
    return tuple(
        requirements[name] for name in _GROUPS if name == "housekeeping" or name in components
    )


def _select_profile(topology: HostTopology, components: frozenset[str]) -> CPUProfile:
    architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(
        topology.architecture, topology.architecture
    )
    models = {value for key, value in topology.cpu_models if key in ("model name", "cpu model")}
    sockets = Counter(core.socket for core in topology.cores)
    arm = (
        _arm_identities(topology.cpu_identities, topology.constraints.online_cpus)
        if architecture == "arm64"
        else {}
    )
    matches = []
    for profile in _CPU_PROFILES:
        if components not in profile.components:
            continue
        if architecture == "arm64":
            identity = dict(profile.cpu_identity)
            identity_matches = (
                len(identity) == len(profile.cpu_identity)
                and {"cpu implementer", "cpu part"} <= identity.keys()
                and all(
                    all(values.get(field) == expected for field, expected in identity.items())
                    for values in arm.values()
                )
            )
        else:
            identity_matches = bool(models) and all(
                model == profile.cpu_model or model.startswith(profile.cpu_model + " ")
                for model in models
            )
        if (
            architecture == profile.architecture
            and identity_matches
            and len(sockets) == profile.sockets
            and set(sockets.values()) == {profile.cores_per_socket}
            and {len(core.cpu_ids) for core in topology.cores} == {profile.threads_per_core}
            and len(topology.constraints.online_nodes) == profile.numa_nodes
        ):
            matches.append(profile)
    if len(matches) != 1:
        reason = "Unsupported host" if not matches else "Ambiguous host profile"
        raise CPUPlannerError(
            f"{reason}: architecture={architecture}, CPU identity={topology.cpu_models}, "
            f"components={sorted(components)}, cores per socket={dict(sockets)}, "
            f"NUMA nodes={sorted(topology.constraints.online_nodes)}"
        )
    return matches[0]
