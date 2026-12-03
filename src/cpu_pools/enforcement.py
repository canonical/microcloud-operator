# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Apply and verify the host CPU pools planned for snap services."""

import json
import logging
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath

import snap

from . import irq as cpu_pool_irq
from . import planner as cpu_planner
from .common import _SNAP_GROUPS, _format_ids, _parse_ids, _run
from .common import CPUPoolError as CPUPoolError
from .irq import apply_irq_policy
from .state import (
    MonitorPlan,
    monitor_plan_data,
    monitor_plan_from_data,
    read_monitor_plan,
    write_json_atomic,
)
from .transactions import TransactionStore

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")
_DROPIN_NAME = "50-microcloud-cpu-pool.conf"
_DROPIN_MARKER = "# Managed by microcloud-operator host CPU pools."
_MONITOR_UNIT = "microcloud-cpu-pool-monitor@.service"
_PLAN_PATH = Path("/var/lib/microcloud/cpu-pool-plan.json")

logger = logging.getLogger(__name__)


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


def ensure_monitor(unit_name: str, charm_dir: Path) -> None:
    """Install and start the per-unit systemd monitor before planning."""
    if not re.fullmatch(r"[a-z][a-z0-9-]*/[0-9]+", unit_name):
        raise CPUPoolError(f"Invalid Juju unit name for CPU monitor: {unit_name!r}")
    source = charm_dir / "src" / "cpu_pools" / "monitor.service"
    destination = _SYSTEMD_UNIT_DIR / _MONITOR_UNIT
    try:
        contents = source.read_text()
        if destination.is_symlink():
            raise CPUPoolError(f"Unowned CPU monitor service: {destination}")
        if destination.exists():
            if destination.read_text() != contents:
                raise CPUPoolError(f"Unowned CPU monitor service: {destination}")
        else:
            destination.write_text(contents)
            _run(["systemctl", "daemon-reload"])
    except OSError as exc:
        raise CPUPoolError(f"Cannot install CPU monitor service: {exc}") from exc
    instance = unit_name.replace("/", "-")
    service = f"microcloud-cpu-pool-monitor@{instance}.service"
    _run(["systemctl", "enable", "--now", service])
    if _run(["systemctl", "is-active", service]) != "active":
        raise CPUPoolError(f"CPU monitor service is not active: {service}")


def apply(
    plan: cpu_planner.CPUPlan,
    *,
    created_dropins: list[Path] | None = None,
    attempted_groups: list[str] | None = None,
    uncertain_groups: list[str] | None = None,
    journal: Callable[[str, str], None] | None = None,
    transaction_id: str | None = None,
) -> None:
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
            if journal is not None:
                journal("dropins", spec.quota_group)
            path.parent.mkdir(parents=True, exist_ok=True)
            if journal is not None and transaction_id is not None:
                temporary = path.parent / f".microcloud-cpu-pool-{transaction_id}.tmp"
                with temporary.open("x") as stream:
                    stream.write(_dropin_contents(spec.memory_nodes))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, path)
                if created_dropins is not None:
                    created_dropins.append(path)
                temporary.unlink()
            elif created_dropins is None:
                path.write_text(_dropin_contents(spec.memory_nodes))
            else:
                with path.open("x") as stream:
                    created_dropins.append(path)
                    stream.write(_dropin_contents(spec.memory_nodes))
        except OSError as exc:
            raise CPUPoolError(f"Cannot write {spec.name} systemd drop-in {path}: {exc}") from exc

    _run(["systemctl", "daemon-reload"])

    for spec, _ in paths:
        try:
            if attempted_groups is None:
                snap.set_cpu_set_quota(spec.quota_group, spec.snap_name, spec.cpu_set)
            else:
                if spec.quota_group in snap.quota_groups():
                    raise CPUPoolError(
                        f"Snap quota group appeared during setup: {spec.quota_group}"
                    )
                if journal is not None:
                    journal("groups", spec.quota_group)
                snap.create_cpu_set_quota(spec.quota_group, spec.snap_name, spec.cpu_set)
                attempted_groups.append(spec.quota_group)
        except snap.QuotaCreationError as exc:
            if attempted_groups is not None and exc.created:
                attempted_groups.append(spec.quota_group)
            elif uncertain_groups is not None:
                uncertain_groups.append(spec.quota_group)
            raise CPUPoolError(f"Cannot configure {spec.snap_name} CPU quota: {exc}") from exc
        except snap.SnapError as exc:
            if uncertain_groups is not None:
                uncertain_groups.append(spec.quota_group)
            raise CPUPoolError(f"Cannot configure {spec.snap_name} CPU quota: {exc}") from exc
        except OSError as exc:
            if uncertain_groups is not None:
                uncertain_groups.append(spec.quota_group)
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


def _read_json_command(command: list[str]) -> object:
    try:
        return json.loads(_run(command, timeout=120))
    except json.JSONDecodeError as exc:
        raise CPUPoolError(f"Invalid JSON from {' '.join(command)}: {exc}") from exc


def _lxd_option() -> str:
    config = _read_json_command(["snap", "get", "-d", "lxd"])
    if not isinstance(config, dict):
        raise CPUPoolError("Cannot read LXD snap configuration")
    value = config.get("cpus", "")
    if not isinstance(value, str):
        raise CPUPoolError("Invalid LXD snap cpus option")
    return value


def _lxd_server() -> dict:
    server = _read_json_command(["lxc", "query", "/1.0"])
    if not isinstance(server, dict):
        raise CPUPoolError("Cannot read LXD server information")
    extensions = server.get("api_extensions")
    environment = server.get("environment")
    if (
        not isinstance(extensions, list)
        or "server_cpu_pool" not in extensions
        or not isinstance(environment, dict)
        or not isinstance(environment.get("cpu_pool"), str)
    ):
        raise CPUPoolError("LXD does not report a supported host CPU pool")
    return server


def _verify_lxd_option(expected: str) -> None:
    actual = _lxd_server()["environment"]["cpu_pool"]
    if not actual or _parse_ids(actual, "LXD reported CPU pool") != _parse_ids(
        expected, "planned LXD CPU pool"
    ):
        raise CPUPoolError(f"LXD reported CPU pool {actual!r}, expected {expected!r}")
    option = _lxd_option()
    if not option or _parse_ids(option, "LXD snap cpus option") != _parse_ids(
        expected, "planned LXD CPU pool"
    ):
        raise CPUPoolError(f"LXD snap cpus option {option!r} differs from the plan")


def _verify_quota_groups(plan: cpu_planner.CPUPlan | MonitorPlan) -> None:
    for spec in _pool_specs(plan):
        if not snap.quota_group_matches(spec.quota_group, spec.snap_name, spec.cpu_set):
            raise CPUPoolError(f"Snap quota group for {spec.name} differs from the plan")


def check_initial_controls(plan: cpu_planner.CPUPlan) -> None:
    """Refuse to take over controls or an LXD installation with workloads."""
    groups = snap.quota_groups()
    for spec in _pool_specs(plan):
        path = _dropin_path(spec.quota_group)
        if (
            spec.quota_group in groups
            or path.exists()
            or path.is_symlink()
            or path.parent.is_symlink()
        ):
            raise CPUPoolError(
                f"Existing CPU pool control for {spec.quota_group} is not available"
            )
        fragment = _run(
            [
                "systemctl",
                "show",
                "--property=FragmentPath",
                "--value",
                f"snap.{spec.quota_group}.slice",
            ]
        )
        if fragment:
            raise CPUPoolError(f"Existing systemd slice for {spec.quota_group} is not available")

    _check_lxd_safe_for_setup()


def _check_lxd_safe_for_setup() -> None:
    if _lxd_option():
        raise CPUPoolError("Existing LXD snap cpus option is not owned by this setup")
    if _lxd_server()["environment"]["cpu_pool"]:
        raise CPUPoolError("LXD is already running with a CPU pool")
    _check_lxd_no_workloads()


def _check_lxd_no_workloads() -> None:
    cluster = _read_json_command(["lxc", "query", "/1.0/cluster"])
    if not isinstance(cluster, dict) or type(cluster.get("enabled")) is not bool:
        raise CPUPoolError("Cannot establish whether LXD is clustered")
    if cluster["enabled"]:
        raise CPUPoolError("Refusing to configure an existing LXD cluster during setup")
    instances = _read_json_command(["lxc", "query", "/1.0/instances?all-projects=true"])
    if not isinstance(instances, list):
        raise CPUPoolError("Cannot establish whether LXD has instances")
    if instances:
        raise CPUPoolError("Refusing to restart LXD while instances exist")


def _json_data(value: object) -> object:
    if isinstance(value, dict):
        return {key: _json_data(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_data(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return value


def _snapshot_data(topology: cpu_planner.HostTopology) -> dict[str, object]:
    """Convert host facts to stable JSON-compatible data."""
    data = asdict(topology)
    data.pop("boot_id")
    return {key: _json_data(value) for key, value in data.items()}


def _owned_cgroups(plan: cpu_planner.CPUPlan | MonitorPlan) -> frozenset[Path]:
    paths = []
    for spec in _pool_specs(plan):
        unit = f"snap.{spec.quota_group}.slice"
        control_group = _run(["systemctl", "show", "--property=ControlGroup", "--value", unit])
        path = PurePosixPath(control_group)
        if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
            raise CPUPoolError(f"Invalid cgroup for owned slice {unit}: {control_group!r}")
        paths.append(Path(*path.parts[1:]))
    return frozenset(paths)


def _collect_applied_topology(
    plan: cpu_planner.CPUPlan | MonitorPlan,
) -> cpu_planner.HostTopology:
    return cpu_planner.collect_host_topology(
        osd_devices=tuple(device.name for device in plan.topology.osd_devices),
        ovn_devices=tuple(device.name for device in plan.topology.ovn_devices),
        reserved_cpus=frozenset(),
        owned_cgroups=_owned_cgroups(plan),
    )


def verify_recorded_setup(
    components: frozenset[str], osds: tuple[str, ...], nics: tuple[str, ...]
) -> bool:
    """Verify an existing setup without changing controls on a running host."""
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    if not _PLAN_PATH.exists():
        return False
    try:
        data = json.loads(_PLAN_PATH.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read verified CPU setup: {exc}") from exc
    plan = monitor_plan_from_data(data)
    if not isinstance(data, dict) or data.get("setup_state") != "verified":
        raise CPUPoolError("CPU pool setup is not recorded as verified")
    if {pool.name for pool in plan.pools} != {"housekeeping", *components}:
        raise CPUPoolError("CPU pool component set changed; maintenance is required")
    if (
        tuple(device.name for device in plan.topology.osd_devices) != osds
        or tuple(device.name for device in plan.topology.ovn_devices) != nics
    ):
        raise CPUPoolError("CPU pool device inputs changed; maintenance is required")
    verify(plan)
    _verify_quota_groups(plan)
    lxd_cpus = next(spec.cpu_set for spec in _pool_specs(plan) if spec.name == "lxd")
    _verify_lxd_option(lxd_cpus)
    if plan.irq_masks is None:
        raise CPUPoolError("Verified CPU pool plan has no IRQ policy")
    irq_check = cpu_pool_irq.check_irq_policy(plan)
    if irq_check.errors:
        raise CPUPoolError("IRQ policy is not verified: " + "; ".join(irq_check.errors))
    for warning in irq_check.warnings:
        logger.warning("IRQ policy limitation: %s", warning)
    current = _collect_applied_topology(plan)
    if data.get("topology_snapshot") != _snapshot_data(current):
        raise CPUPoolError("Host CPU topology or constraints changed; maintenance is required")
    return True


def verify_existing_setup() -> bool:
    """Recheck a previously recorded plan without changing a running host."""
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    if not _PLAN_PATH.exists():
        return False
    plan = read_monitor_plan(_PLAN_PATH)
    return verify_recorded_setup(
        frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping"),
        tuple(device.name for device in plan.topology.osd_devices),
        tuple(device.name for device in plan.topology.ovn_devices),
    )


def _recovery_path() -> Path:
    return _PLAN_PATH.with_name(_PLAN_PATH.name + ".recovery")


def _journal_path() -> Path:
    return _PLAN_PATH.with_name(_PLAN_PATH.name + ".transaction")


def _component_installs_path() -> Path:
    return _PLAN_PATH.with_name(_PLAN_PATH.name + ".components")


def _sync_state_directory() -> None:
    try:
        fd = os.open(_PLAN_PATH.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise CPUPoolError(f"Cannot sync CPU pool state directory: {exc}") from exc


def pending_component_installs() -> frozenset[str]:
    """Read component installs started by a previous setup hook."""
    path = _component_installs_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool component state is a symlink: {path}")
    if not path.exists():
        return frozenset()
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read CPU pool component state: {exc}") from exc
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or not isinstance(data.get("components"), list)
        or any(name not in ("microceph", "microovn") for name in data["components"])
        or len(set(data["components"])) != len(data["components"])
    ):
        raise CPUPoolError("Invalid CPU pool component state")
    return frozenset(data["components"])


def record_component_install(name: str) -> None:
    """Persist ownership intent before installing an absent component."""
    if name not in ("microceph", "microovn"):
        raise CPUPoolError(f"Invalid CPU pool component: {name}")
    pending = pending_component_installs() | {name}
    path = _component_installs_path()
    write_json_atomic(
        path, {"schema_version": 1, "components": sorted(pending)}, overwrite=path.exists()
    )
    _sync_state_directory()


def clear_component_installs() -> None:
    """Clear component install intents after the CPU plan is verified."""
    path = _component_installs_path()
    pending_component_installs()
    if path.exists():
        try:
            path.unlink()
        except OSError as exc:
            raise CPUPoolError(f"Cannot remove CPU pool component state: {exc}") from exc
        _sync_state_directory()


def _write_transaction(data: dict, *, create: bool = False) -> None:
    TransactionStore(_journal_path(), "transaction").write(data, create=create)


def _remove_transaction() -> None:
    TransactionStore(_journal_path(), "transaction").remove()


def recover_interrupted_setup(*, allow_rollback: bool = True) -> None:
    """Finish or roll back an initial setup interrupted between host changes."""
    try:
        _recover_interrupted_setup(allow_rollback=allow_rollback)
    except OSError as exc:
        raise CPUPoolError(f"Cannot recover interrupted CPU setup: {exc}") from exc


def _recover_interrupted_setup(*, allow_rollback: bool) -> None:
    path = _journal_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool transaction state is a symlink: {path}")
    if not path.exists():
        return
    data = TransactionStore(path, "transaction").read()
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise CPUPoolError("Invalid CPU pool transaction state")
    plan = monitor_plan_from_data(data.get("plan"))
    specs = {spec.quota_group: spec for spec in _pool_specs(plan)}
    groups = data.get("groups")
    dropins = data.get("dropins")
    token = data.get("transaction_id")
    if (
        not isinstance(token, str)
        or not re.fullmatch(r"[0-9a-f]{32}", token)
        or not isinstance(groups, list)
        or not isinstance(dropins, list)
        or any(not isinstance(group, str) or group not in specs for group in groups + dropins)
        or len(groups) != len(set(groups))
        or len(dropins) != len(set(dropins))
        or not set(groups) <= set(dropins)
        or type(data.get("lxd_option")) is not bool
        or type(data.get("lxd_stopping")) is not bool
    ):
        raise CPUPoolError("Invalid controls in CPU pool transaction state")
    transaction_plan_data = monitor_plan_data(plan)
    transaction_plan_data["irq_masks"] = data.get("irq_masks")
    transaction_plan = monitor_plan_from_data(transaction_plan_data)
    if transaction_plan.irq_masks is None:
        raise CPUPoolError("Invalid IRQ masks in CPU pool transaction state")
    masks = transaction_plan.irq_masks

    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    if _PLAN_PATH.exists():
        recorded = read_monitor_plan(_PLAN_PATH)
        if replace(recorded, irq_masks=None) != plan:
            raise CPUPoolError("Verified CPU pool plan differs from interrupted transaction")
        recorded_masks = {mask.irq: mask for mask in recorded.irq_masks or ()}
        if recorded.irq_masks is None or set(recorded_masks) != {mask.irq for mask in masks}:
            raise CPUPoolError("Verified IRQ policy differs from interrupted transaction")
        for mask in masks:
            actual = recorded_masks[mask.irq]
            if (
                _parse_ids(actual.previous, "recorded IRQ affinity")
                != _parse_ids(mask.previous, "transaction IRQ affinity")
                or _parse_ids(actual.requested, "recorded IRQ affinity")
                != _parse_ids(mask.requested, "transaction IRQ affinity")
                or actual.sources != mask.sources
            ):
                raise CPUPoolError("Verified IRQ policy differs from interrupted transaction")
        if not verify_existing_setup():
            raise CPUPoolError("The verified CPU pool plan disappeared during recovery")
        _remove_transaction()
        return
    if not allow_rollback:
        raise CPUPoolError("Interrupted CPU setup on an initialized host requires maintenance")

    if groups and snap.quota_changes_pending():
        raise CPUPoolError("Snap quota changes are still in progress; recovery will retry")

    existing = snap.quota_groups() if dropins else frozenset()
    for group in dropins:
        dropin = _dropin_path(group)
        temporary = dropin.parent / f".microcloud-cpu-pool-{token}.tmp"
        if dropin.parent.is_symlink() or dropin.is_symlink() or temporary.is_symlink():
            raise CPUPoolError(f"Refusing to recover symlinked drop-in {dropin}")
        if dropin.exists() and dropin.read_text() != _dropin_contents(specs[group].memory_nodes):
            raise CPUPoolError(f"Refusing to remove changed drop-in {dropin}")
        if group in existing:
            if group not in groups:
                raise CPUPoolError(f"Unowned quota group {group} appeared during recovery")
            spec = specs[group]
            if not dropin.exists() or not snap.quota_group_matches(
                group, spec.snap_name, spec.cpu_set
            ):
                raise CPUPoolError(f"Cannot safely recover quota group {group}")

    lxd_affected = data["lxd_option"] or "lxdcpu" in groups or data["lxd_stopping"]
    option = ""
    if lxd_affected:
        option = _lxd_option()
        planned = specs["lxdcpu"].cpu_set
        if option and (
            not data["lxd_option"]
            or _parse_ids(option, "LXD snap option") != _parse_ids(planned, "planned LXD CPUs")
        ):
            raise CPUPoolError("LXD snap cpus option changed outside this setup")
        active = True
        if data["lxd_stopping"]:
            state = _run(
                [
                    "systemctl",
                    "show",
                    "--property=ActiveState",
                    "--value",
                    "snap.lxd.daemon.service",
                ]
            )
            if state not in ("active", "activating", "inactive", "failed"):
                raise CPUPoolError(f"Cannot safely recover LXD while its service is {state!r}")
            active = state in ("active", "activating")
        if active:
            _run(["lxd", "waitready", "--timeout=120"], timeout=150)
            _check_lxd_no_workloads()
        if not data["lxd_stopping"]:
            data["lxd_stopping"] = True
            _write_transaction(data)

    if masks:
        cpu_pool_irq.restore_irq_policy(plan, cpu_pool_irq.IRQPolicyState(masks, ()))
        for mask in masks:
            affinity = cpu_pool_irq._irq_affinity_path(mask.irq, "smp_affinity_list")
            if cpu_pool_irq._read_irq_ids(affinity, str(affinity)) != _parse_ids(
                mask.previous, f"IRQ {mask.irq} previous affinity"
            ):
                raise CPUPoolError(f"IRQ {mask.irq} affinity was not restored")

    if lxd_affected:
        _run(["systemctl", "stop", "snap.lxd.daemon.service"])
        scope = "snap.lxd.cpu-pool.scope"
        if _run(["systemctl", "show", "--property=LoadState", "--value", scope]) != "not-found":
            _run(["systemctl", "stop", scope])
        if option:
            _run(["snap", "unset", "lxd", "cpus"], timeout=120)
        if _lxd_option():
            raise CPUPoolError("LXD cpus option was not restored")

    for group in reversed(groups):
        if group in existing:
            _run(["snap", "remove-quota", group], timeout=120)
            if group in snap.quota_groups():
                raise CPUPoolError(f"Quota group {group} was not removed")
    for group in reversed(dropins):
        dropin = _dropin_path(group)
        temporary = dropin.parent / f".microcloud-cpu-pool-{token}.tmp"
        try:
            dropin.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
            if dropin.parent.is_dir() and not any(dropin.parent.iterdir()):
                dropin.parent.rmdir()
        except OSError as exc:
            raise CPUPoolError(f"Cannot remove CPU pool drop-in {dropin}: {exc}") from exc
    if dropins:
        _run(["systemctl", "daemon-reload"])
    if lxd_affected:
        _run(["systemctl", "start", "snap.lxd.daemon.service"], timeout=120)
        _run(["lxd", "waitready", "--timeout=120"], timeout=150)
        _check_lxd_safe_for_setup()
    _remove_transaction()


def recover_initial_setup() -> None:
    """Recover interrupted setup and retry unresolved quota rollback."""
    recover_interrupted_setup()
    _recover_pending_quota()


def _recover_pending_quota() -> None:
    path = _recovery_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool recovery state is a symlink: {path}")
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read CPU pool recovery state: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise CPUPoolError("Invalid CPU pool recovery state")
    plan = monitor_plan_from_data(data.get("plan"))
    specs = {spec.quota_group: spec for spec in _pool_specs(plan)}
    groups = data.get("groups")
    dropins = data.get("dropins")
    if (
        not isinstance(groups, list)
        or not isinstance(dropins, list)
        or any(not isinstance(group, str) or group not in specs for group in groups + dropins)
        or len(groups) != len(set(groups))
        or len(dropins) != len(set(dropins))
        or not set(groups) <= set(dropins)
    ):
        raise CPUPoolError("Invalid controls in CPU pool recovery state")
    if snap.quota_changes_pending():
        raise CPUPoolError("Snap quota changes are still in progress; recovery will retry")

    try:
        existing = snap.quota_groups()
        for group in dropins:
            dropin = _dropin_path(group)
            if dropin.parent.is_symlink() or dropin.is_symlink():
                raise CPUPoolError(f"Refusing to remove symlinked drop-in {dropin}")
            if dropin.exists() and dropin.read_text() != _dropin_contents(
                specs[group].memory_nodes
            ):
                raise CPUPoolError(f"Refusing to remove changed drop-in {dropin}")
            if group in existing and group in groups:
                spec = specs[group]
                if not dropin.exists() or not snap.quota_group_matches(
                    group, spec.snap_name, spec.cpu_set
                ):
                    raise CPUPoolError(f"Cannot safely recover quota group {group}")
            elif group in existing:
                raise CPUPoolError(f"Unowned quota group {group} appeared during recovery")

        if "lxdcpu" in groups:
            _run(["lxd", "waitready", "--timeout=120"], timeout=150)
            _check_lxd_safe_for_setup()
        for group in reversed(groups):
            if group in existing:
                _run(["snap", "remove-quota", group], timeout=120)
                if group in snap.quota_groups():
                    raise CPUPoolError(f"Quota group {group} was not removed")
        for group in reversed(dropins):
            dropin = _dropin_path(group)
            dropin.unlink(missing_ok=True)
            if dropin.parent.is_dir() and not any(dropin.parent.iterdir()):
                dropin.parent.rmdir()
        if dropins:
            _run(["systemctl", "daemon-reload"])
        if "lxdcpu" in groups:
            _run(["lxd", "waitready", "--timeout=120"], timeout=150)
            _check_lxd_safe_for_setup()
        path.unlink()
    except OSError as exc:
        raise CPUPoolError(f"Cannot recover CPU pool setup: {exc}") from exc


def apply_initial_setup(plan: cpu_planner.CPUPlan) -> None:
    """Apply and verify a new setup, restoring its changes on immediate failure."""
    recover_initial_setup()
    if _PLAN_PATH.exists() or _PLAN_PATH.is_symlink():
        raise CPUPoolError("A CPU pool plan already exists; refusing initial setup")
    check_initial_controls(plan)
    lxd_cpus = next(spec.cpu_set for spec in _pool_specs(plan) if spec.name == "lxd")
    created_dropins: list[Path] = []
    attempted_groups: list[str] = []
    uncertain_groups: list[str] = []
    irq_state: cpu_pool_irq.IRQPolicyState | None = None
    irq_original: dict[int, frozenset[int]] | None = None
    irq_journal_masks: tuple[cpu_pool_irq.IRQMask, ...] | None = None
    lxd_option_attempted = False
    transaction = {
        "schema_version": 1,
        "transaction_id": uuid.uuid4().hex,
        "plan": monitor_plan_data(plan),
        "groups": [],
        "dropins": [],
        "lxd_option": False,
        "lxd_stopping": False,
        "irq_masks": [],
    }
    _write_transaction(transaction, create=True)

    def record_intent(kind: str, group: str) -> None:
        transaction[kind].append(group)
        _write_transaction(transaction)

    try:
        apply(
            plan,
            created_dropins=created_dropins,
            attempted_groups=attempted_groups,
            uncertain_groups=uncertain_groups,
            journal=record_intent,
            transaction_id=transaction["transaction_id"],
        )
        _run(["lxd", "waitready", "--timeout=120"], timeout=150)
        transaction["lxd_option"] = True
        _write_transaction(transaction)
        lxd_option_attempted = True
        _run(["snap", "set", "lxd", f"cpus={lxd_cpus}"], timeout=120)
        _run(["systemctl", "restart", "snap.lxd.daemon.service"], timeout=120)
        _run(["lxd", "waitready", "--timeout=120"], timeout=150)
        verify(plan)
        _verify_quota_groups(plan)
        _verify_lxd_option(lxd_cpus)
        inventory = cpu_pool_irq._irq_inventory(plan)
        original_masks = []
        irq_original = {}
        for assignment in inventory.assignments:
            previous = cpu_pool_irq._read_irq_ids(
                cpu_pool_irq._irq_affinity_path(assignment.irq, "smp_affinity_list"),
                f"IRQ {assignment.irq} affinity",
            )
            irq_original[assignment.irq] = previous
            original_masks.append(
                cpu_pool_irq.IRQMask(
                    assignment.irq,
                    _format_ids(
                        tuple(sorted(previous)), f"IRQ {assignment.irq} original affinity"
                    ),
                    assignment.requested,
                    True,
                    assignment.sources,
                )
            )
        irq_journal_masks = tuple(original_masks)
        transaction["irq_masks"] = [
            {**asdict(mask), "sources": list(mask.sources)} for mask in irq_journal_masks
        ]
        _write_transaction(transaction)
        irq_state = apply_irq_policy(plan)
        checked_irq = cpu_pool_irq.verify_irq_policy(plan, irq_state)
        irq_check = cpu_pool_irq.check_irq_policy(plan, checked_irq.masks)
        if irq_check.errors:
            raise CPUPoolError("IRQ policy is not verified: " + "; ".join(irq_check.errors))
        irq_limitations = tuple(dict.fromkeys((*irq_state.limitations, *irq_check.warnings)))
        for limitation in irq_limitations:
            logger.warning("IRQ policy limitation: %s", limitation)
        applied_topology = _collect_applied_topology(plan)
        planned_constraints = plan.topology.constraints
        applied_constraints = applied_topology.constraints
        owned_cpus = {
            cpu
            for pool in plan.pools
            if pool.name != "housekeeping"
            for _, cpus in pool.cpu_ids_by_numa
            for cpu in cpus
        }
        if (
            planned_constraints.parent_effective_cpus ^ applied_constraints.parent_effective_cpus
        ) - owned_cpus or replace(
            plan.topology,
            constraints=replace(
                planned_constraints,
                parent_effective_cpus=applied_constraints.parent_effective_cpus,
            ),
        ) != applied_topology:
            raise CPUPoolError("Host CPU topology or constraints changed during setup")
        data = monitor_plan_data(plan, checked_irq)
        data.update(
            setup_state="verified",
            full_plan=_json_data(asdict(plan)),
            topology_snapshot=_snapshot_data(applied_topology),
            irq_limitations=list(irq_limitations),
        )
        write_json_atomic(_PLAN_PATH, data, overwrite=False)
    except (CPUPoolError, cpu_planner.CPUPlannerError, snap.SnapError, OSError) as exc:
        errors: list[str] = []

        def rollback(label: str, action) -> None:
            try:
                action()
            except (CPUPoolError, snap.SnapError, OSError) as error:
                errors.append(f"{label}: {error}")

        if irq_state is not None:
            rollback("restore IRQs", lambda: cpu_pool_irq.restore_irq_policy(plan, irq_state))
        elif irq_journal_masks is not None:
            rollback(
                "restore IRQs",
                lambda: cpu_pool_irq.restore_irq_policy(
                    plan, cpu_pool_irq.IRQPolicyState(irq_journal_masks, ())
                ),
            )
        if irq_original is not None:

            def verify_restored_irqs() -> None:
                assignments = cpu_pool_irq._irq_inventory(plan).by_irq()
                if set(assignments) != set(irq_original):
                    raise CPUPoolError("IRQ assignments changed; cannot verify restoration")
                for irq, expected in irq_original.items():
                    path = cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list")
                    if cpu_pool_irq._read_irq_ids(path, str(path)) != expected:
                        raise CPUPoolError(f"IRQ {irq} affinity was not restored")

            rollback("verify restored IRQs", verify_restored_irqs)
        pending_recovery = False
        if attempted_groups or uncertain_groups:
            recovery_data = {
                "schema_version": 1,
                "plan": monitor_plan_data(plan),
                "groups": list(dict.fromkeys((*attempted_groups, *uncertain_groups))),
                "dropins": [
                    spec.quota_group
                    for spec in _pool_specs(plan)
                    if _dropin_path(spec.quota_group) in created_dropins
                ],
            }
            try:
                write_json_atomic(_recovery_path(), recovery_data, overwrite=False)
                pending_recovery = True
            except CPUPoolError as error:
                errors.append(f"cannot record quota recovery: {error}")
        lxd_affected = transaction["lxd_option"] or "lxdcpu" in transaction["groups"]
        lxd_recovery_recorded = True
        if lxd_affected:
            transaction["lxd_stopping"] = True
            try:
                _write_transaction(transaction)
            except CPUPoolError as error:
                errors.append(f"record LXD recovery: {error}")
                lxd_recovery_recorded = False

        if lxd_affected and lxd_recovery_recorded:
            rollback("stop LXD", lambda: _run(["systemctl", "stop", "snap.lxd.daemon.service"]))

            def stop_lxd_scope() -> None:
                scope = "snap.lxd.cpu-pool.scope"
                if (
                    _run(["systemctl", "show", "--property=LoadState", "--value", scope])
                    != "not-found"
                ):
                    _run(["systemctl", "stop", scope])

            rollback("stop LXD CPU pool scope", stop_lxd_scope)

            def restore_option() -> None:
                current = _lxd_option()
                if current and _parse_ids(current, "LXD snap option") != _parse_ids(
                    lxd_cpus, "planned LXD CPUs"
                ):
                    raise CPUPoolError("LXD snap cpus option changed outside this setup")
                if current:
                    _run(["snap", "unset", "lxd", "cpus"], timeout=120)

            if lxd_option_attempted:
                rollback("restore LXD option", restore_option)
        for group in reversed(attempted_groups):
            path = _dropin_path(group)

            def remove_group(group: str = group, path: Path = path) -> None:
                if group == "lxdcpu" and not lxd_recovery_recorded:
                    raise CPUPoolError("LXD recovery could not be recorded")
                if group not in snap.quota_groups():
                    return
                spec = next(spec for spec in _pool_specs(plan) if spec.quota_group == group)
                if path not in created_dropins or path.read_text() != _dropin_contents(
                    spec.memory_nodes
                ):
                    raise CPUPoolError(f"Cannot establish ownership of quota group {group}")
                if not snap.quota_group_matches(group, spec.snap_name, spec.cpu_set):
                    raise CPUPoolError(f"Quota group {group} changed outside this setup")
                _run(["snap", "remove-quota", group], timeout=120)
                if group in snap.quota_groups():
                    raise CPUPoolError(f"Quota group {group} was not removed")

            rollback(f"remove quota {group}", remove_group)
        for path in reversed(created_dropins):

            def remove_dropin(path: Path = path) -> None:
                group = path.parent.name.removeprefix("snap.").removesuffix(".slice.d")
                if group in uncertain_groups:
                    raise CPUPoolError(f"Quota group {group} may still be created")
                if group in snap.quota_groups():
                    raise CPUPoolError(f"Quota group {group} still exists")
                spec = next(spec for spec in _pool_specs(plan) if spec.quota_group == group)
                if path.exists():
                    if path.is_symlink() or path.read_text() != _dropin_contents(
                        spec.memory_nodes
                    ):
                        raise CPUPoolError(f"Refusing to remove changed drop-in {path}")
                    path.unlink()
                if path.parent.is_dir() and not any(path.parent.iterdir()):
                    path.parent.rmdir()

            rollback(f"remove drop-in {path}", remove_dropin)
        if created_dropins:
            rollback("reload systemd", lambda: _run(["systemctl", "daemon-reload"]))
        if lxd_affected and lxd_recovery_recorded:
            rollback(
                "restart LXD",
                lambda: _run(["systemctl", "start", "snap.lxd.daemon.service"], timeout=120),
            )
            rollback(
                "wait for LXD", lambda: _run(["lxd", "waitready", "--timeout=120"], timeout=150)
            )

            def verify_option() -> None:
                if _lxd_option():
                    raise CPUPoolError("LXD cpus option was not restored")
                if _lxd_server()["environment"]["cpu_pool"]:
                    raise CPUPoolError("LXD still reports a CPU pool")

            rollback("verify restored LXD option", verify_option)
        if pending_recovery:
            rollback("quota recovery will retry", _recover_pending_quota)
        for group in transaction["dropins"]:

            def remove_temporary(group: str = group) -> None:
                path = _dropin_path(group).parent / (
                    f".microcloud-cpu-pool-{transaction['transaction_id']}.tmp"
                )
                if path.is_symlink():
                    raise CPUPoolError(f"Refusing to remove symlinked temporary file {path}")
                path.unlink(missing_ok=True)

            rollback(f"remove temporary drop-in for {group}", remove_temporary)
        if not errors:
            rollback("remove transaction state", _remove_transaction)
        suffix = f"; recovery incomplete: {'; '.join(errors)}" if errors else ""
        raise CPUPoolError(f"CPU pool setup failed: {exc}{suffix}") from exc
    _remove_transaction()
