# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Apply and verify the host CPU pools planned for snap services."""

import errno
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import snap

from . import planner as cpu_planner
from .common import _SNAP_GROUPS, _format_ids, _parse_ids, _run
from .common import CPUPoolError as CPUPoolError
from .state import MonitorPlan

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")
_DROPIN_NAME = "50-microcloud-cpu-pool.conf"
_DROPIN_MARKER = "# Managed by microcloud-operator host CPU pools."


@dataclass(frozen=True)
class PoolSpec:
    """Snap quota and systemd settings for one planned CPU pool."""

    name: str
    quota_group: str
    snap_name: str
    cpu_set: str
    memory_nodes: str


def _pool_specs(
    plan: cpu_planner.CPUPlan | MonitorPlan,
) -> tuple[PoolSpec, ...]:
    pools = {pool.name: pool for pool in plan.pools}
    if len(pools) != len(plan.pools):
        raise CPUPoolError("CPU plan contains duplicate pools")
    if "lxd" not in pools:
        raise CPUPoolError("CPU plan does not contain an LXD pool")
    if set(pools) - {"housekeeping", *_SNAP_GROUPS}:
        raise CPUPoolError("CPU plan contains an unsupported pool")

    specs = []
    for name, (quota_group, snap_name) in _SNAP_GROUPS.items():
        pool = pools.get(name)
        if pool is None:
            continue
        cpu_ids = tuple(cpu_id for _, node_cpus in pool.cpu_ids_by_numa for cpu_id in node_cpus)
        cpu_set = _format_ids(cpu_ids, f"{name} CPU pool")
        memory_nodes = _format_ids(pool.memory_nodes, f"{name} memory nodes")
        specs.append(PoolSpec(name, quota_group, snap_name, cpu_set, memory_nodes))
    return tuple(specs)


def _dropin_path(quota_group: str) -> Path:
    return _SYSTEMD_UNIT_DIR / f"snap.{quota_group}.slice.d" / _DROPIN_NAME


def _dropin_contents(memory_nodes: str) -> str:
    return f"{_DROPIN_MARKER}\n[Slice]\nCPUSetPartition=root\nAllowedMemoryNodes={memory_nodes}\n"


def _check_dropin_ownership(path: Path) -> bool:
    if path.parent.is_symlink() or path.is_symlink():
        raise CPUPoolError(f"Refusing to overwrite symlinked systemd drop-in: {path}")
    if not path.exists():
        return False
    try:
        first_line = path.read_text().splitlines()[0]
    except (OSError, IndexError) as exc:
        raise CPUPoolError(f"Cannot inspect systemd drop-in {path}: {exc}") from exc
    if first_line != _DROPIN_MARKER:
        raise CPUPoolError(f"Unowned systemd drop-in conflicts with CPU pool: {path}")
    return True


def apply(plan: cpu_planner.CPUPlan) -> None:
    """Create quota groups and install owned partition drop-ins for ``plan``."""
    specs = _pool_specs(plan)
    paths = [(spec, _dropin_path(spec.quota_group)) for spec in specs]
    existing_quota_groups = snap.quota_groups()
    for spec, path in paths:
        quota_group = spec.quota_group
        owned = _check_dropin_ownership(path)
        if quota_group in existing_quota_groups and not owned:
            raise CPUPoolError(f"Unowned snap quota group already exists: {quota_group}")
        fragment_path = _run(
            [
                "systemctl",
                "show",
                "--property=FragmentPath",
                "--value",
                f"snap.{quota_group}.slice",
            ]
        )
        if fragment_path and (not owned or quota_group not in existing_quota_groups):
            raise CPUPoolError(
                f"Unowned systemd slice already exists for snap quota group {quota_group}"
            )

    for spec, path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_dropin_contents(spec.memory_nodes))
        except OSError as exc:
            raise CPUPoolError(f"Cannot write {spec.name} systemd drop-in {path}: {exc}") from exc

    _run(["systemctl", "daemon-reload"])

    for spec, _ in paths:
        try:
            snap.set_cpu_set_quota(
                spec.quota_group,
                spec.snap_name,
                spec.cpu_set,
                group_exists=spec.quota_group in existing_quota_groups,
            )
        except snap.SnapError as exc:
            raise CPUPoolError(f"Cannot configure {spec.snap_name} CPU quota: {exc}") from exc
        except OSError as exc:
            raise CPUPoolError(f"Cannot configure {spec.snap_name} CPU quota: {exc}") from exc


def _cgroup_path(control_group: str, unit: str) -> Path:
    path = PurePosixPath(control_group)
    if not path.is_absolute() or ".." in path.parts:
        raise CPUPoolError(f"Invalid cgroup path for {unit}: {control_group!r}")
    return _CGROUP_ROOT.joinpath(*path.parts[1:])


def _verify_service_membership(
    snap_name: str,
    slice_path: PurePosixPath,
    expected_cpus: frozenset[int],
    expected_nodes: frozenset[int],
) -> None:
    units = _run(
        [
            "systemctl",
            "list-units",
            "--type=service",
            "--state=active",
            "--no-legend",
            "--plain",
            "--full",
            f"snap.{snap_name}.*.service",
        ]
    )
    service_units = [
        line.split(maxsplit=1)[0]
        for line in units.splitlines()
        if line.split() and line.split(maxsplit=1)[0].startswith(f"snap.{snap_name}.")
    ]
    if not service_units:
        raise CPUPoolError(f"No active systemd services found for snap {snap_name}")

    verified_services = 0
    for unit in service_units:
        control_group = _run(["systemctl", "show", "--property=ControlGroup", "--value", unit])
        if not control_group:
            main_pid = _run(["systemctl", "show", "--property=MainPID", "--value", unit])
            if main_pid == "0":
                continue
        service_path = PurePosixPath(control_group)
        if (
            not service_path.is_absolute()
            or ".." in service_path.parts
            or slice_path not in service_path.parents
        ):
            raise CPUPoolError(
                f"Service {unit} is outside its CPU quota slice {slice_path}: {control_group!r}"
            )
        service_cgroup = _cgroup_path(control_group, unit)
        try:
            slice_cgroup = _cgroup_path(str(slice_path), unit)
            service_cpus = _read_service_cpuset(
                service_cgroup, slice_cgroup, "cpuset.cpus.effective", unit
            )
            service_nodes = _read_service_cpuset(
                service_cgroup, slice_cgroup, "cpuset.mems.effective", unit
            )
        except OSError as exc:
            raise CPUPoolError(
                f"Cannot inspect effective CPU sets for service {unit}: {exc}"
            ) from exc
        if service_cpus != expected_cpus:
            raise CPUPoolError(f"Service {unit} effective CPUs differ from the plan")
        if service_nodes != expected_nodes:
            raise CPUPoolError(f"Service {unit} effective memory nodes differ from the plan")
        verified_services += 1

    if not verified_services:
        raise CPUPoolError(f"No active systemd services with processes found for snap {snap_name}")


def _read_service_cpuset(
    service_cgroup: Path, slice_cgroup: Path, filename: str, unit: str
) -> frozenset[int]:
    cgroup = service_cgroup
    while True:
        try:
            value = (cgroup / filename).read_text().strip()
            return _parse_ids(value, f"{unit} {filename}")
        except FileNotFoundError:
            if cgroup == slice_cgroup:
                raise
            (cgroup / "cgroup.events").read_text()
            if "cpuset" in (cgroup.parent / "cgroup.subtree_control").read_text().split():
                raise
            cgroup = cgroup.parent


def _verify_lxd_scope(
    slice_path: PurePosixPath, expected_cpus: frozenset[int], expected_nodes: frozenset[int]
) -> None:
    unit = "snap.lxd.cpu-pool.scope"
    control_group = _run(["systemctl", "show", "--property=ControlGroup", "--value", unit])
    scope_path = PurePosixPath(control_group)
    if (
        not scope_path.is_absolute()
        or ".." in scope_path.parts
        or slice_path not in scope_path.parents
    ):
        raise CPUPoolError(f"LXD CPU pool scope is outside its quota slice: {control_group!r}")

    scope = _cgroup_path(control_group, unit)
    try:
        scope_cpus = _parse_ids(
            (scope / "cpuset.cpus.effective").read_text().strip(),
            f"{unit} cpuset.cpus.effective",
        )
        scope_nodes = _parse_ids(
            (scope / "cpuset.mems.effective").read_text().strip(),
            f"{unit} cpuset.mems.effective",
        )
        controllers = (scope / "cgroup.controllers").read_text().split()
        subtree_control = (scope / "cgroup.subtree_control").read_text().split()
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect delegated LXD CPU pool scope: {exc}") from exc

    if scope_cpus != expected_cpus or scope_nodes != expected_nodes:
        raise CPUPoolError("LXD CPU pool scope effective sets differ from the plan")
    if "cpuset" not in controllers or "cpuset" not in subtree_control:
        raise CPUPoolError("LXD CPU pool scope does not delegate the cpuset controller")

    for path in scope.rglob("cpuset.cpus.effective"):
        try:
            descendant_cpus = _parse_ids(path.read_text().strip(), f"{path} cpuset.cpus.effective")
            descendant_nodes = _parse_ids(
                path.with_name("cpuset.mems.effective").read_text().strip(),
                f"{path} cpuset.mems.effective",
            )
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENODEV):
                # The instance cgroup was removed after it was listed.
                continue
            raise CPUPoolError(f"Cannot inspect LXD managed cgroup {path.parent}: {exc}") from exc
        if not descendant_cpus <= expected_cpus or not descendant_nodes <= expected_nodes:
            raise CPUPoolError(f"LXD managed cgroup {path.parent} exceeds its CPU pool boundary")


def verify(plan: cpu_planner.CPUPlan | MonitorPlan) -> None:
    """Verify effective CPU/memory boundaries and active snap service membership."""
    for spec in _pool_specs(plan):
        dropin_path = _dropin_path(spec.quota_group)
        try:
            contents = dropin_path.read_text()
        except OSError as exc:
            raise CPUPoolError(f"Cannot read systemd drop-in {dropin_path}: {exc}") from exc
        if contents != _dropin_contents(spec.memory_nodes):
            raise CPUPoolError(f"Systemd drop-in differs from the {spec.name} CPU plan")

        slice_unit = f"snap.{spec.quota_group}.slice"
        control_group = _run(
            ["systemctl", "show", "--property=ControlGroup", "--value", slice_unit]
        )
        cgroup = _cgroup_path(control_group, slice_unit)
        slice_path = PurePosixPath(control_group)
        try:
            partition = (cgroup / "cpuset.cpus.partition").read_text().strip()
            effective_cpus = _parse_ids(
                (cgroup / "cpuset.cpus.effective").read_text().strip(),
                f"{slice_unit} cpuset.cpus.effective",
            )
            exclusive_cpus = _parse_ids(
                (cgroup / "cpuset.cpus.exclusive.effective").read_text().strip(),
                f"{slice_unit} cpuset.cpus.exclusive.effective",
            )
            effective_nodes = _parse_ids(
                (cgroup / "cpuset.mems.effective").read_text().strip(),
                f"{slice_unit} cpuset.mems.effective",
            )
        except OSError as exc:
            raise CPUPoolError(f"Cannot inspect cgroup for {slice_unit}: {exc}") from exc

        expected_cpus = _parse_ids(spec.cpu_set, f"{spec.name} planned CPU set")
        expected_nodes = _parse_ids(spec.memory_nodes, f"{spec.name} planned memory nodes")
        if partition != "root":
            raise CPUPoolError(
                f"{slice_unit} is not a valid root partition: found {partition!r}, expected 'root'"
            )
        if effective_cpus != expected_cpus:
            observed = _format_ids(tuple(sorted(effective_cpus)), f"{slice_unit} effective CPUs")
            raise CPUPoolError(
                f"{slice_unit} effective CPU set differs from the plan: "
                f"expected {spec.cpu_set}, found {observed}",
                status={
                    "group": spec.name,
                    "reason": "effective CPU set differs from plan",
                    "desired_cpus": spec.cpu_set,
                    "effective_cpus": observed,
                },
            )
        if exclusive_cpus != expected_cpus:
            observed = _format_ids(tuple(sorted(exclusive_cpus)), f"{slice_unit} exclusive CPUs")
            raise CPUPoolError(
                f"{slice_unit} exclusive CPU set differs from the plan: "
                f"expected {spec.cpu_set}, found {observed}"
            )
        if effective_nodes != expected_nodes:
            observed = _format_ids(
                tuple(sorted(effective_nodes)), f"{slice_unit} effective memory nodes"
            )
            raise CPUPoolError(
                f"{slice_unit} effective memory nodes differ from the plan: "
                f"expected {spec.memory_nodes}, found {observed}",
                status={
                    "group": spec.name,
                    "reason": "effective memory nodes differ from plan",
                    "desired_memory_nodes": spec.memory_nodes,
                    "effective_memory_nodes": observed,
                },
            )

        _verify_service_membership(spec.snap_name, slice_path, expected_cpus, expected_nodes)
        if spec.name == "lxd":
            _verify_lxd_scope(slice_path, expected_cpus, expected_nodes)
