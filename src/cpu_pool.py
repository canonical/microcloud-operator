# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Apply and verify the host CPU pools planned for snap services."""

import re
import subprocess
from pathlib import Path, PurePosixPath

import cpu_planner
import snap

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")
_DROPIN_NAME = "50-microcloud-cpu-pool.conf"
_DROPIN_MARKER = "# Managed by microcloud-operator host CPU pools."
_SNAP_GROUPS = {
    "microceph": ("cephcpu", "microceph"),
    "microovn": ("ovncpu", "microovn"),
    "lxd": ("lxdcpu", "lxd"),
}
_ID_RANGE = re.compile(r"([0-9]+)(?:-([0-9]+))?")


class CPUPoolError(Exception):
    """Raised when a host CPU pool cannot be applied or verified."""


def _format_ids(ids: tuple[int, ...], source: str) -> str:
    if not ids or any(type(cpu_id) is not int or cpu_id < 0 for cpu_id in ids):
        raise CPUPoolError(f"Invalid or empty {source}")
    ordered = sorted(ids)
    if len(set(ordered)) != len(ordered):
        raise CPUPoolError(f"Duplicate IDs in {source}")
    return ",".join(map(str, ordered))


def _parse_ids(value: str, source: str) -> frozenset[int]:
    ids: set[int] = set()
    for item in value.split(","):
        match = _ID_RANGE.fullmatch(item)
        if match is None:
            raise CPUPoolError(f"Invalid ID set in {source}: {value!r}")
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if last < first or any(cpu_id in ids for cpu_id in range(first, last + 1)):
            raise CPUPoolError(f"Invalid ID set in {source}: {value!r}")
        ids.update(range(first, last + 1))
    if not ids:
        raise CPUPoolError(f"Empty ID set in {source}")
    return frozenset(ids)


def _pool_specs(plan: cpu_planner.CPUPlan) -> tuple[tuple[str, str, str, str, str], ...]:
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
        specs.append((name, quota_group, snap_name, cpu_set, memory_nodes))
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


def _run(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=30)
        return result.stdout.strip()
    except FileNotFoundError as exc:
        raise CPUPoolError(f"Command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CPUPoolError(f"Command timed out: {' '.join(command)}") from exc
    except subprocess.CalledProcessError as exc:
        raise CPUPoolError(
            f"Command {' '.join(command)} failed (rc={exc.returncode}): {exc.stderr.strip()}"
        ) from exc


def apply(plan: cpu_planner.CPUPlan) -> None:
    """Create quota groups and install owned partition drop-ins for ``plan``."""
    specs = _pool_specs(plan)
    paths = [(spec, _dropin_path(spec[1])) for spec in specs]
    existing_quota_groups = snap.quota_groups()
    for spec, path in paths:
        _, quota_group, _, _, _ = spec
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

    for (name, quota_group, _, _, memory_nodes), path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_dropin_contents(memory_nodes))
        except OSError as exc:
            raise CPUPoolError(f"Cannot write {name} systemd drop-in {path}: {exc}") from exc

    _run(["systemctl", "daemon-reload"])

    for (_, quota_group, snap_name, cpu_set, _), _ in paths:
        try:
            snap.set_cpu_set_quota(quota_group, snap_name, cpu_set)
        except snap.SnapError as exc:
            raise CPUPoolError(f"Cannot configure {snap_name} CPU quota: {exc}") from exc
        except OSError as exc:
            raise CPUPoolError(f"Cannot configure {snap_name} CPU quota: {exc}") from exc


def _cgroup_path(control_group: str, unit: str) -> Path:
    path = PurePosixPath(control_group)
    if not path.is_absolute() or ".." in path.parts:
        raise CPUPoolError(f"Invalid cgroup path for {unit}: {control_group!r}")
    return _CGROUP_ROOT.joinpath(*path.parts[1:])


def _verify_service_membership(
    snap_name: str, slice_path: PurePosixPath, expected_nodes: frozenset[int]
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
            cgroup = service_cgroup
            slice_cgroup = _cgroup_path(str(slice_path), unit)
            while True:
                try:
                    nodes = (cgroup / "cpuset.mems.effective").read_text().strip()
                    break
                except FileNotFoundError:
                    if cgroup == slice_cgroup:
                        raise
                    (cgroup / "cgroup.events").read_text()
                    if "cpuset" in (cgroup.parent / "cgroup.subtree_control").read_text().split():
                        raise
                    cgroup = cgroup.parent
            service_nodes = _parse_ids(
                nodes,
                f"{unit} cpuset.mems.effective",
            )
        except OSError as exc:
            raise CPUPoolError(f"Cannot inspect memory nodes for service {unit}: {exc}") from exc
        if service_nodes != expected_nodes:
            raise CPUPoolError(f"Service {unit} effective memory nodes differ from the plan")
        verified_services += 1

    if not verified_services:
        raise CPUPoolError(f"No active systemd services with processes found for snap {snap_name}")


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
            raise CPUPoolError(f"Cannot inspect LXD managed cgroup {path.parent}: {exc}") from exc
        if not descendant_cpus <= expected_cpus or not descendant_nodes <= expected_nodes:
            raise CPUPoolError(f"LXD managed cgroup {path.parent} exceeds its CPU pool boundary")


def verify(plan: cpu_planner.CPUPlan) -> None:
    """Verify effective CPU/memory boundaries and active snap service membership."""
    for name, quota_group, snap_name, cpu_set, memory_nodes in _pool_specs(plan):
        dropin_path = _dropin_path(quota_group)
        try:
            contents = dropin_path.read_text()
        except OSError as exc:
            raise CPUPoolError(f"Cannot read systemd drop-in {dropin_path}: {exc}") from exc
        if contents != _dropin_contents(memory_nodes):
            raise CPUPoolError(f"Systemd drop-in differs from the {name} CPU plan")

        slice_unit = f"snap.{quota_group}.slice"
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

        expected_cpus = _parse_ids(cpu_set, f"{name} planned CPU set")
        expected_nodes = _parse_ids(memory_nodes, f"{name} planned memory nodes")
        if partition != "root":
            raise CPUPoolError(f"{slice_unit} is not a valid root partition: {partition!r}")
        if effective_cpus != expected_cpus:
            raise CPUPoolError(f"{slice_unit} effective CPU set differs from the plan")
        if exclusive_cpus != expected_cpus:
            raise CPUPoolError(f"{slice_unit} exclusive CPU set differs from the plan")
        if effective_nodes != expected_nodes:
            raise CPUPoolError(f"{slice_unit} effective memory nodes differ from the plan")

        _verify_service_membership(snap_name, slice_path, expected_nodes)
        if name == "lxd":
            _verify_lxd_scope(slice_path, expected_cpus, expected_nodes)
