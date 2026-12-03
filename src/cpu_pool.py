# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Apply and verify the host CPU pools planned for snap services."""

import errno
import fcntl
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath

import cpu_planner
import snap

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")
_DROPIN_NAME = "50-microcloud-cpu-pool.conf"
_DROPIN_MARKER = "# Managed by microcloud-operator host CPU pools."
_MONITOR_UNIT = "microcloud-cpu-pool-monitor@.service"
_PLAN_PATH = Path("/var/lib/microcloud/cpu-pool-plan.json")
_SYSFS_ROOT = Path("/sys")
_PROC_ROOT = Path("/proc")
_IRQ_ROOT = Path("/proc/irq")
_IRQ_MANAGER_UNITS = (
    ("irqbalance.service", "irqbalance"),
    ("tuned.service", "tuned"),
)
_SNAP_GROUPS = {
    "microceph": ("cephcpu", "microceph"),
    "microovn": ("ovncpu", "microovn"),
    "lxd": ("lxdcpu", "lxd"),
}
_ID_RANGE = re.compile(r"([0-9]+)(?:-([0-9]+))?")
logger = logging.getLogger(__name__)


class CPUPoolError(Exception):
    """Raised when a host CPU pool cannot be applied or verified."""

    def __init__(self, message: str, *, status: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class IRQMask:
    """The original and requested affinities for one device IRQ."""

    irq: int
    previous: str
    requested: str
    applied: bool


@dataclass(frozen=True)
class IRQPolicyState:
    """Saved IRQ affinities and limitations reported while applying the policy."""

    masks: tuple[IRQMask, ...]
    limitations: tuple[str, ...]


@dataclass(frozen=True)
class IRQPolicyCheck:
    """IRQ policy errors and effective-affinity warnings."""

    errors: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class MonitorTopology:
    """The device topology needed to verify the persisted CPU plan."""

    osd_devices: tuple[cpu_planner.Device, ...]
    ovn_devices: tuple[cpu_planner.Device, ...]


@dataclass(frozen=True)
class MonitorPlan:
    """The subset of a CPU plan required by the host monitor."""

    profile_name: str
    profile_version: int
    topology: MonitorTopology
    pools: tuple[cpu_planner.CPUPool, ...]
    irq_masks: tuple[IRQMask, ...] | None = None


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


def _pool_specs(
    plan: cpu_planner.CPUPlan | MonitorPlan,
) -> tuple[tuple[str, str, str, str, str], ...]:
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


def _run(command: list[str], *, timeout: int = 30) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=timeout
        )
        return result.stdout.strip()
    except FileNotFoundError as exc:
        raise CPUPoolError(f"Command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CPUPoolError(f"Command timed out: {' '.join(command)}") from exc
    except subprocess.CalledProcessError as exc:
        raise CPUPoolError(
            f"Command {' '.join(command)} failed (rc={exc.returncode}): {exc.stderr.strip()}"
        ) from exc


def _monitor_service(unit_name: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]*/[0-9]+", unit_name):
        raise CPUPoolError(f"Invalid Juju unit name for CPU monitor: {unit_name!r}")
    return f"microcloud-cpu-pool-monitor@{unit_name.replace('/', '-')}.service"


def _monitor_template_owned(charm_dir: Path) -> bool:
    source = charm_dir / "src" / "cpu_pool_monitor.service"
    destination = _SYSTEMD_UNIT_DIR / _MONITOR_UNIT
    try:
        if destination.is_symlink():
            raise CPUPoolError(f"Unowned CPU monitor service: {destination}")
        if not destination.exists():
            return False
        if destination.read_text() != source.read_text():
            raise CPUPoolError(f"Unowned CPU monitor service: {destination}")
        return True
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect CPU monitor service: {exc}") from exc


def ensure_monitor(unit_name: str, charm_dir: Path) -> None:
    """Install and start the per-unit systemd monitor before planning."""
    service = _monitor_service(unit_name)
    if not _monitor_template_owned(charm_dir):
        source = charm_dir / "src" / "cpu_pool_monitor.service"
        destination = _SYSTEMD_UNIT_DIR / _MONITOR_UNIT
        try:
            destination.write_text(source.read_text())
            _run(["systemctl", "daemon-reload"])
        except OSError as exc:
            raise CPUPoolError(f"Cannot install CPU monitor service: {exc}") from exc
    _run(["systemctl", "enable", "--now", service])
    if _run(["systemctl", "is-active", service]) != "active":
        raise CPUPoolError(f"CPU monitor service is not active: {service}")


def restart_monitor(unit_name: str, charm_dir: Path) -> None:
    """Restart an already running monitor after a charm upgrade."""
    service = _monitor_service(unit_name)
    if _monitor_template_owned(charm_dir):
        _run(["systemctl", "try-restart", service])


def remove_monitor(unit_name: str, charm_dir: Path) -> None:
    """Stop and disable this unit's monitor, leaving the shared template intact."""
    service = _monitor_service(unit_name)
    if _monitor_template_owned(charm_dir):
        _run(["systemctl", "disable", "--now", service])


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
            if journal is not None:
                journal("dropins", quota_group)
            path.parent.mkdir(parents=True, exist_ok=True)
            if journal is not None and transaction_id is not None:
                temporary = path.parent / f".microcloud-cpu-pool-{transaction_id}.tmp"
                with temporary.open("x") as stream:
                    stream.write(_dropin_contents(memory_nodes))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, path)
                if created_dropins is not None:
                    created_dropins.append(path)
                temporary.unlink()
            elif created_dropins is not None:
                with path.open("x") as stream:
                    created_dropins.append(path)
                    stream.write(_dropin_contents(memory_nodes))
            else:
                path.write_text(_dropin_contents(memory_nodes))
        except OSError as exc:
            raise CPUPoolError(f"Cannot write {name} systemd drop-in {path}: {exc}") from exc

    _run(["systemctl", "daemon-reload"])

    for (_, quota_group, snap_name, cpu_set, _), _ in paths:
        try:
            if attempted_groups is not None and quota_group in snap.quota_groups():
                raise CPUPoolError(f"Snap quota group appeared during setup: {quota_group}")
            if attempted_groups is None:
                snap.set_cpu_set_quota(quota_group, snap_name, cpu_set)
            else:
                if journal is not None:
                    journal("groups", quota_group)
                snap.create_cpu_set_quota(quota_group, snap_name, cpu_set)
                attempted_groups.append(quota_group)
        except snap.QuotaCreationError as exc:
            if exc.created and attempted_groups is not None:
                attempted_groups.append(quota_group)
            elif uncertain_groups is not None:
                uncertain_groups.append(quota_group)
            raise CPUPoolError(f"Cannot configure {snap_name} CPU quota: {exc}") from exc
        except snap.SnapError as exc:
            if uncertain_groups is not None:
                uncertain_groups.append(quota_group)
            raise CPUPoolError(f"Cannot configure {snap_name} CPU quota: {exc}") from exc
        except OSError as exc:
            if uncertain_groups is not None:
                uncertain_groups.append(quota_group)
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
    _verify_lxd_instances(scope_path)


def verify(plan: cpu_planner.CPUPlan | MonitorPlan) -> None:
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
            raise CPUPoolError(
                f"{slice_unit} is not a valid root partition: found {partition!r}, expected 'root'"
            )
        if effective_cpus != expected_cpus:
            observed = _format_ids(tuple(sorted(effective_cpus)), f"{slice_unit} effective CPUs")
            raise CPUPoolError(
                f"{slice_unit} effective CPU set differs from the plan: "
                f"expected {cpu_set}, found {observed}",
                status={
                    "group": name,
                    "reason": "effective CPU set differs from plan",
                    "desired_cpus": cpu_set,
                    "effective_cpus": observed,
                },
            )
        if exclusive_cpus != expected_cpus:
            observed = _format_ids(tuple(sorted(exclusive_cpus)), f"{slice_unit} exclusive CPUs")
            raise CPUPoolError(
                f"{slice_unit} exclusive CPU set differs from the plan: "
                f"expected {cpu_set}, found {observed}"
            )
        if effective_nodes != expected_nodes:
            observed = _format_ids(
                tuple(sorted(effective_nodes)), f"{slice_unit} effective memory nodes"
            )
            raise CPUPoolError(
                f"{slice_unit} effective memory nodes differ from the plan: "
                f"expected {memory_nodes}, found {observed}",
                status={
                    "group": name,
                    "reason": "effective memory nodes differ from plan",
                    "desired_memory_nodes": memory_nodes,
                    "effective_memory_nodes": observed,
                },
            )

        _verify_service_membership(snap_name, slice_path, expected_nodes)
        if name == "lxd":
            _verify_lxd_scope(slice_path, expected_cpus, expected_nodes)


def _read_irq_ids(path: Path, source: str) -> frozenset[int]:
    try:
        value = path.read_text().strip()
    except OSError as exc:
        raise CPUPoolError(f"Cannot read {source}: {exc}") from exc
    return _parse_ids(value, source)


def _check_irq_managers() -> None:
    for unit, process_name in _IRQ_MANAGER_UNITS:
        active_state = _run(["systemctl", "show", "--property=ActiveState", "--value", unit])
        unit_file_state = _run(["systemctl", "show", "--property=UnitFileState", "--value", unit])
        if active_state == "active" or unit_file_state in {
            "enabled",
            "enabled-runtime",
            "linked",
            "linked-runtime",
            "generated",
            "indirect",
            "alias",
        }:
            raise CPUPoolError(f"Conflicting IRQ manager is configured: {unit}")

        try:
            processes = _PROC_ROOT.iterdir()
            for process in processes:
                if not process.name.isdecimal():
                    continue
                try:
                    name = (process / "comm").read_text().strip()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise CPUPoolError(
                        f"Cannot inspect process {process.name} for IRQ manager {process_name}: {exc}"
                    ) from exc
                if name == process_name:
                    raise CPUPoolError(
                        f"Conflicting IRQ manager process is running: {process_name}"
                    )
        except OSError as exc:
            raise CPUPoolError(f"Cannot inspect running IRQ managers: {exc}") from exc

    _check_default_irq_affinity()


def _read_default_irq_affinity() -> frozenset[int]:
    affinity_list = _IRQ_ROOT / "default_smp_affinity_list"
    try:
        value = affinity_list.read_text().strip()
    except FileNotFoundError:
        affinity_mask = _IRQ_ROOT / "default_smp_affinity"
        try:
            value = affinity_mask.read_text().strip()
        except OSError as exc:
            raise CPUPoolError(f"Cannot read default IRQ affinity: {exc}") from exc
        words = value.split(",")
        if not words or any(not re.fullmatch(r"[0-9a-fA-F]+", word) for word in words):
            raise CPUPoolError(f"Invalid default IRQ affinity mask: {value!r}")

        cpus = set()
        for word_index, word in enumerate(reversed(words)):
            mask = int(word, 16)
            cpus.update(word_index * 32 + bit for bit in range(32) if mask & (1 << bit))
        if not cpus:
            raise CPUPoolError("Default IRQ affinity mask is empty")
        return frozenset(cpus)
    except OSError as exc:
        raise CPUPoolError(f"Cannot read default IRQ affinity: {exc}") from exc
    return _parse_ids(value, str(affinity_list))


def _check_default_irq_affinity() -> None:
    possible_path = _SYSFS_ROOT / "devices/system/cpu/possible"
    possible = _read_irq_ids(possible_path, str(possible_path))
    default = _read_default_irq_affinity()
    if default != possible:
        raise CPUPoolError(
            "Conflicting system-wide IRQ affinity policy differs from possible CPUs"
        )


def _device_sysfs_path(device: cpu_planner.Device, *, block: bool) -> Path:
    try:
        sysfs_devices = (_SYSFS_ROOT / "devices").resolve(strict=True)
    except OSError as exc:
        raise CPUPoolError(f"Cannot resolve sysfs devices: {exc}") from exc
    if block:
        try:
            info = os.stat(device.name)
        except OSError as exc:
            raise CPUPoolError(
                f"Cannot inspect configured OSD device {device.name}: {exc}"
            ) from exc
        if not stat.S_ISBLK(info.st_mode):
            raise CPUPoolError(f"Configured OSD device {device.name} is not a block device")
        path = _SYSFS_ROOT / "dev/block" / f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    else:
        if not device.name or Path(device.name).name != device.name or device.name in (".", ".."):
            raise CPUPoolError(f"Invalid configured network device: {device.name!r}")
        path = _SYSFS_ROOT / "class/net" / device.name / "device"

    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise CPUPoolError(f"Cannot resolve configured device {device.name}: {exc}") from exc
    if not resolved.is_relative_to(sysfs_devices):
        raise CPUPoolError(f"Configured device {device.name} resolves outside sysfs devices")
    return resolved


def _device_irqs(device: cpu_planner.Device, *, block: bool) -> tuple[int, ...]:
    device_path = _device_sysfs_path(device, block=block)
    sysfs_devices = (_SYSFS_ROOT / "devices").resolve(strict=True)
    for parent in (device_path, *device_path.parents):
        if not parent.is_relative_to(sysfs_devices):
            break
        irq_directory = parent / "msi_irqs"
        try:
            irqs = {int(path.name) for path in irq_directory.iterdir()}
        except FileNotFoundError:
            irqs = set()
        except (OSError, ValueError) as exc:
            raise CPUPoolError(
                f"Cannot inspect IRQs for configured device {device.name}: {exc}"
            ) from exc
        steerable_irqs = tuple(sorted(irq for irq in irqs if irq > 0))
        if steerable_irqs:
            return steerable_irqs

        irq_path = parent / "irq"
        try:
            irq_value = irq_path.read_text().strip()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CPUPoolError(
                f"Cannot inspect IRQ for configured device {device.name}: {exc}"
            ) from exc
        if not re.fullmatch(r"[0-9]+", irq_value):
            raise CPUPoolError(f"Invalid IRQ for configured device {device.name}: {irq_value!r}")
        if int(irq_value) > 0:
            return (int(irq_value),)
    return ()


def _irq_assignments(
    plan: cpu_planner.CPUPlan | MonitorPlan,
) -> tuple[dict[int, str], tuple[str, ...]]:
    pools = {pool.name: pool for pool in plan.pools}
    if len(pools) != len(plan.pools):
        raise CPUPoolError("CPU plan contains duplicate pools")
    if set(pools) - {"housekeeping", *_SNAP_GROUPS}:
        raise CPUPoolError("CPU plan contains an unsupported pool")

    devices = []
    if "microceph" in pools:
        devices.extend((device, True) for device in plan.topology.osd_devices)
    devices.extend((device, False) for device in plan.topology.ovn_devices)
    if not devices:
        return {}, ()

    housekeeping = pools.get("housekeeping")
    if housekeeping is None:
        raise CPUPoolError("CPU plan does not contain a housekeeping pool")
    housekeeping_by_node = dict(housekeeping.cpu_ids_by_numa)
    if len(housekeeping_by_node) != len(housekeeping.cpu_ids_by_numa):
        raise CPUPoolError("Housekeeping pool contains duplicate NUMA nodes")

    assignments: dict[int, str] = {}
    limitations = []
    for device, is_block in devices:
        cpus = housekeeping_by_node.get(device.numa_node, ())
        if not cpus:
            raise CPUPoolError(f"No housekeeping CPUs are planned on NUMA node {device.numa_node}")
        affinity = _format_ids(cpus, f"housekeeping CPUs on NUMA node {device.numa_node}")
        irqs = _device_irqs(device, block=is_block)
        if not irqs:
            limitations.append(f"No steerable IRQs were found for configured device {device.name}")
        for irq in irqs:
            previous = assignments.setdefault(irq, affinity)
            if previous != affinity:
                raise CPUPoolError(
                    f"IRQ {irq} is shared by devices with different housekeeping CPU sets"
                )
    return assignments, tuple(limitations)


def _irq_affinity_path(irq: int, filename: str) -> Path:
    if (
        type(irq) is not int
        or irq <= 0
        or filename
        not in (
            "smp_affinity_list",
            "effective_affinity_list",
        )
    ):
        raise CPUPoolError("Invalid IRQ affinity control")
    return _IRQ_ROOT / str(irq) / filename


def _write_irq_affinity(irq: int, affinity: str) -> None:
    _parse_ids(affinity, f"IRQ {irq} affinity")
    path = _irq_affinity_path(irq, "smp_affinity_list")
    try:
        path.write_text(f"{affinity}\n")
    except OSError as exc:
        raise CPUPoolError(f"Cannot set affinity for IRQ {irq}: {exc}") from exc


def _irq_affinity_is_read_only(irq: int) -> bool:
    try:
        return not _irq_affinity_path(irq, "smp_affinity_list").stat().st_mode & 0o222
    except OSError:
        return False


def _rollback_irq_masks(masks: list[tuple[int, str]]) -> tuple[str, ...]:
    errors = []
    for irq, affinity in reversed(masks):
        try:
            _write_irq_affinity(irq, affinity)
        except CPUPoolError as exc:
            errors.append(str(exc))
    return tuple(errors)


def apply_irq_policy(
    plan: cpu_planner.CPUPlan, previous: IRQPolicyState | None = None
) -> IRQPolicyState:
    """Steer configured device IRQs to local housekeeping CPUs and save prior masks."""
    assignments, initial_limitations = _irq_assignments(plan)
    if not assignments:
        return IRQPolicyState((), initial_limitations)

    _check_irq_managers()
    previous_masks = {mask.irq: mask for mask in previous.masks} if previous else {}
    if len(previous_masks) != (len(previous.masks) if previous else 0):
        raise CPUPoolError("Previous IRQ policy contains duplicate IRQs")
    if set(previous_masks) - set(assignments):
        raise CPUPoolError("Previous IRQ policy contains IRQs outside the current plan")

    planned_masks = []
    entry_affinities = {}
    limitations = list(initial_limitations)
    for irq, requested in sorted(assignments.items()):
        affinity_path = _irq_affinity_path(irq, "smp_affinity_list")
        current = _read_irq_ids(affinity_path, str(affinity_path))
        entry_affinities[irq] = _format_ids(tuple(sorted(current)), f"IRQ {irq} affinity")

        previous_mask = previous_masks.get(irq)
        if previous_mask is not None:
            previous_requested = _parse_ids(
                previous_mask.requested, f"previous IRQ {irq} affinity"
            )
            previous_original = _parse_ids(previous_mask.previous, f"previous IRQ {irq} affinity")
            if current != previous_requested and not (
                not previous_mask.applied and current == previous_original
            ):
                raise CPUPoolError(f"IRQ {irq} affinity changed outside the CPU pool policy")
            original = previous_mask.previous
        else:
            original = _format_ids(tuple(sorted(current)), f"previous IRQ {irq} affinity")
        requested_ids = _parse_ids(requested, f"requested IRQ {irq} affinity")
        planned_masks.append(IRQMask(irq, original, requested, current == requested_ids))

    masks = []
    changed = []
    for mask in planned_masks:
        if mask.applied:
            masks.append(mask)
            continue
        try:
            _write_irq_affinity(mask.irq, mask.requested)
            changed.append((mask.irq, entry_affinities[mask.irq]))
            masks.append(IRQMask(mask.irq, mask.previous, mask.requested, True))
        except CPUPoolError as exc:
            cause = exc.__cause__
            unsteerable = isinstance(cause, OSError) and (
                cause.errno in (errno.EINVAL, errno.EIO, errno.ENXIO, errno.EOPNOTSUPP)
                or (
                    cause.errno in (errno.EACCES, errno.EPERM)
                    and _irq_affinity_is_read_only(mask.irq)
                )
            )
            if unsteerable:
                limitations.append(f"IRQ {mask.irq} cannot be steered: {cause}")
                masks.append(mask)
                continue
            rollback_errors = _rollback_irq_masks(changed)
            suffix = f"; rollback failed: {'; '.join(rollback_errors)}" if rollback_errors else ""
            raise CPUPoolError(f"Cannot apply IRQ policy: {exc}{suffix}") from exc

    return IRQPolicyState(tuple(masks), tuple(dict.fromkeys(limitations)))


def verify_irq_policy(plan: cpu_planner.CPUPlan, state: IRQPolicyState) -> IRQPolicyState:
    """Verify requested and effective IRQ affinities, returning any limitations."""
    assignments, mapping_limitations = _irq_assignments(plan)
    state_masks = {mask.irq: mask for mask in state.masks}
    if len(state_masks) != len(state.masks) or set(assignments) != set(state_masks):
        raise CPUPoolError("IRQ mapping changed since the policy was applied")
    _check_irq_managers()

    limitations = list(state.limitations)
    limitations.extend(mapping_limitations)
    check = _check_irq_affinities(assignments, state_masks)
    limitations.extend((*check.errors, *check.warnings))
    return IRQPolicyState(state.masks, tuple(dict.fromkeys(limitations)))


def check_irq_policy(
    plan: cpu_planner.CPUPlan | MonitorPlan, irq_masks: tuple[IRQMask, ...] | None = None
) -> IRQPolicyCheck:
    """Check current IRQ affinities against a plan without requiring saved masks."""
    assignments, limitations = _irq_assignments(plan)
    _check_irq_managers()
    if irq_masks is None and isinstance(plan, MonitorPlan):
        irq_masks = plan.irq_masks
    state_masks = {mask.irq: mask for mask in irq_masks} if irq_masks is not None else None
    check = _check_irq_affinities(assignments, state_masks)
    return IRQPolicyCheck(tuple(dict.fromkeys((*limitations, *check.errors))), check.warnings)


def _check_irq_affinities(
    assignments: dict[int, str], state_masks: dict[int, IRQMask] | None = None
) -> IRQPolicyCheck:
    errors = []
    warnings = []
    for irq, requested in sorted(assignments.items()):
        mask = state_masks.get(irq) if state_masks is not None else None
        if mask is not None and mask.requested != requested:
            raise CPUPoolError("IRQ policy differs from the applied CPU pool plan")
        requested_path = _irq_affinity_path(irq, "smp_affinity_list")
        effective_path = _irq_affinity_path(irq, "effective_affinity_list")
        try:
            requested_ids = _read_irq_ids(requested_path, str(requested_path))
        except CPUPoolError as exc:
            errors.append(str(exc))
        else:
            if mask is not None and not mask.applied:
                if requested_ids != _parse_ids(mask.previous, f"previous IRQ {irq} affinity"):
                    errors.append(f"IRQ {irq} affinity changed outside the CPU pool policy")
                else:
                    warnings.append(
                        f"IRQ {irq} cannot be steered; affinity remains {mask.previous}"
                    )
                continue
            if requested_ids != _parse_ids(requested, f"requested IRQ {irq} affinity"):
                errors.append(
                    f"IRQ {irq} requested affinity differs from the CPU pool policy: "
                    f"expected {requested}, found "
                    f"{_format_ids(tuple(sorted(requested_ids)), f'IRQ {irq} requested affinity')}"
                )

        try:
            effective_ids = _read_irq_ids(effective_path, str(effective_path))
        except CPUPoolError as exc:
            errors.append(f"Cannot verify effective affinity for IRQ {irq}: {exc}")
        else:
            requested_ids = _parse_ids(requested, f"requested IRQ {irq} affinity")
            if not effective_ids or not effective_ids <= requested_ids:
                warnings.append(
                    f"IRQ {irq} effective affinity "
                    f"{_format_ids(tuple(sorted(effective_ids)), f'IRQ {irq} effective affinity')} "
                    f"falls outside requested affinity {requested}; migration may be pending"
                )
    return IRQPolicyCheck(tuple(errors), tuple(warnings))


def restore_irq_policy(state: IRQPolicyState) -> None:
    """Restore saved IRQ affinities without overwriting changes made by another owner."""
    if not state.masks:
        return
    if len({mask.irq for mask in state.masks}) != len(state.masks):
        raise CPUPoolError("IRQ policy contains duplicate IRQs")
    _check_irq_managers()
    errors = []
    for mask in reversed(state.masks):
        previous = _format_ids(
            tuple(sorted(_parse_ids(mask.previous, f"previous IRQ {mask.irq} affinity"))),
            f"previous IRQ {mask.irq} affinity",
        )
        requested = _format_ids(
            tuple(sorted(_parse_ids(mask.requested, f"requested IRQ {mask.irq} affinity"))),
            f"requested IRQ {mask.irq} affinity",
        )
        try:
            current = _read_irq_ids(
                _irq_affinity_path(mask.irq, "smp_affinity_list"), f"IRQ {mask.irq} affinity"
            )
            if current == _parse_ids(previous, f"previous IRQ {mask.irq} affinity"):
                continue
            if not mask.applied:
                errors.append(f"IRQ {mask.irq} affinity changed outside the CPU pool policy")
                continue
            if current != _parse_ids(requested, f"requested IRQ {mask.irq} affinity"):
                errors.append(f"IRQ {mask.irq} affinity changed outside the CPU pool policy")
                continue
            _write_irq_affinity(mask.irq, previous)
        except CPUPoolError as exc:
            errors.append(str(exc))
    if errors:
        raise CPUPoolError(f"Cannot fully restore IRQ policy: {'; '.join(errors)}")


def monitor_plan_data(
    plan: cpu_planner.CPUPlan, irq_state: IRQPolicyState | None = None
) -> dict[str, object]:
    """Return the versioned, JSON-compatible plan data needed by the monitor."""
    data: dict[str, object] = {
        "schema_version": 1,
        "profile_name": plan.profile_name,
        "profile_version": plan.profile_version,
        "pools": [
            {
                "name": pool.name,
                "cpu_ids_by_numa": [
                    [node, list(cpu_ids)] for node, cpu_ids in pool.cpu_ids_by_numa
                ],
                "memory_nodes": list(pool.memory_nodes),
            }
            for pool in plan.pools
        ],
        "osd_devices": [
            {"name": device.name, "numa_node": device.numa_node}
            for device in plan.topology.osd_devices
        ],
        "ovn_devices": [
            {"name": device.name, "numa_node": device.numa_node}
            for device in plan.topology.ovn_devices
        ],
    }
    if irq_state is not None:
        data["irq_masks"] = [asdict(mask) for mask in irq_state.masks]
    return data


def _monitor_integer(value: object, source: str) -> int:
    if type(value) is not int or value < 0:
        raise CPUPoolError(f"Invalid {source} in monitored CPU plan")
    return value


def _monitor_id_list(value: object, source: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise CPUPoolError(f"Invalid {source} in monitored CPU plan")
    ids = tuple(_monitor_integer(item, source) for item in value)
    if len(set(ids)) != len(ids):
        raise CPUPoolError(f"Duplicate {source} in monitored CPU plan")
    return ids


def _monitor_devices(value: object, source: str) -> tuple[cpu_planner.Device, ...]:
    if not isinstance(value, list):
        raise CPUPoolError(f"Invalid {source} in monitored CPU plan")

    devices = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
            raise CPUPoolError(f"Invalid {source} in monitored CPU plan")
        devices.append(
            cpu_planner.Device(
                item["name"],
                _monitor_integer(item.get("numa_node"), f"{source} NUMA node"),
            )
        )
    return tuple(devices)


def _monitor_irq_masks(value: object) -> tuple[IRQMask, ...]:
    if not isinstance(value, list):
        raise CPUPoolError("Invalid IRQ masks in monitored CPU plan")
    masks = []
    for item in value:
        if (
            not isinstance(item, dict)
            or type(item.get("irq")) is not int
            or item["irq"] <= 0
            or not isinstance(item.get("previous"), str)
            or not isinstance(item.get("requested"), str)
            or type(item.get("applied")) is not bool
        ):
            raise CPUPoolError("Invalid IRQ mask in monitored CPU plan")
        _parse_ids(item["previous"], f"previous IRQ {item['irq']} affinity")
        _parse_ids(item["requested"], f"requested IRQ {item['irq']} affinity")
        masks.append(IRQMask(item["irq"], item["previous"], item["requested"], item["applied"]))
    if len({mask.irq for mask in masks}) != len(masks):
        raise CPUPoolError("Duplicate IRQ masks in monitored CPU plan")
    return tuple(masks)


def monitor_plan_from_data(data: object) -> MonitorPlan:
    """Validate persisted monitor data and return its minimal plan representation."""
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
    ):
        raise CPUPoolError("Unsupported or invalid monitored CPU plan")
    profile_name = data.get("profile_name")
    if not isinstance(profile_name, str) or not profile_name:
        raise CPUPoolError("Invalid profile name in monitored CPU plan")
    profile_version = data.get("profile_version")
    if type(profile_version) is not int or profile_version < 1:
        raise CPUPoolError("Invalid profile version in monitored CPU plan")
    pool_data = data.get("pools")
    if not isinstance(pool_data, list):
        raise CPUPoolError("Invalid pools in monitored CPU plan")

    pools = []
    for item in pool_data:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise CPUPoolError("Invalid pool in monitored CPU plan")
        numa_data = item.get("cpu_ids_by_numa")
        if not isinstance(numa_data, list):
            raise CPUPoolError("Invalid pool NUMA allocation in monitored CPU plan")
        cpu_ids_by_numa = []
        for allocation in numa_data:
            if not isinstance(allocation, list) or len(allocation) != 2:
                raise CPUPoolError("Invalid pool NUMA allocation in monitored CPU plan")
            node = _monitor_integer(allocation[0], "NUMA node")
            cpu_ids = _monitor_id_list(allocation[1], "CPU ID")
            cpu_ids_by_numa.append((node, cpu_ids))
        pools.append(
            cpu_planner.CPUPool(
                item["name"],
                (),
                tuple(cpu_ids_by_numa),
                _monitor_id_list(item.get("memory_nodes"), "memory node"),
            )
        )

    return MonitorPlan(
        profile_name,
        profile_version,
        MonitorTopology(
            _monitor_devices(data.get("osd_devices"), "storage devices"),
            _monitor_devices(data.get("ovn_devices"), "network devices"),
        ),
        tuple(pools),
        _monitor_irq_masks(data["irq_masks"]) if "irq_masks" in data else None,
    )


def write_json_atomic(path: Path, data: object, *, overwrite: bool = True) -> None:
    """Atomically write JSON data to a local status or plan file."""
    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(data, temporary, sort_keys=True)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        if overwrite:
            os.replace(temporary_path, path)
        else:
            os.link(temporary_path, path)
            temporary_path.unlink()
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise CPUPoolError(f"Cannot write CPU pool state file {path}: {exc}") from exc


def write_monitor_plan(
    plan: cpu_planner.CPUPlan, path: Path, irq_state: IRQPolicyState | None = None
) -> None:
    """Persist the plan fields required for periodic boundary verification."""
    data = monitor_plan_data(plan, irq_state)
    data["topology_snapshot"] = _snapshot_data(plan.topology)
    write_json_atomic(path, data)


def read_monitor_data(path: Path) -> dict:
    """Read the persisted plan consumed by the host monitor."""
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise CPUPoolError(f"Cannot read monitored CPU plan {path}: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Invalid monitored CPU plan {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CPUPoolError(f"Invalid monitored CPU plan {path}")
    return data


def read_monitor_plan(path: Path) -> MonitorPlan:
    """Read and validate the persisted plan consumed by the host monitor."""
    return monitor_plan_from_data(read_monitor_data(path))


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
    if type(value) is int and value >= 0:
        return str(value)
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
    for name, group, snap_name, cpus, _ in _pool_specs(plan):
        if not snap.quota_group_matches(group, snap_name, cpus):
            raise CPUPoolError(f"Snap quota group for {name} differs from the plan")


def check_initial_controls(plan: cpu_planner.CPUPlan) -> None:
    """Refuse to take over controls or an LXD installation with workloads."""
    groups = snap.quota_groups()
    for _, group, _, _, _ in _pool_specs(plan):
        path = _dropin_path(group)
        if group in groups or path.exists() or path.is_symlink() or path.parent.is_symlink():
            raise CPUPoolError(f"Existing CPU pool control for {group} is not available")
        fragment = _run(
            ["systemctl", "show", "--property=FragmentPath", "--value", f"snap.{group}.slice"]
        )
        if fragment:
            raise CPUPoolError(f"Existing systemd slice for {group} is not available")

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


def _local_lxd_instances(environment: dict) -> list[dict]:
    server_name = environment.get("server_name")
    clustered = environment.get("server_clustered")
    if not isinstance(server_name, str) or not server_name or type(clustered) is not bool:
        raise CPUPoolError("Cannot establish the local LXD member")
    instances = _read_json_command(
        ["lxc", "query", "/1.0/instances?recursion=2&all-projects=true"]
    )
    if not isinstance(instances, list):
        raise CPUPoolError("Cannot establish the all-project LXD instance inventory")
    local = []
    for instance in instances:
        if not isinstance(instance, dict):
            raise CPUPoolError("Invalid instance in the LXD inventory")
        location = instance.get("location")
        project = instance.get("project")
        name = instance.get("name")
        if (
            not isinstance(location, str)
            or not location
            or not isinstance(project, str)
            or not project
            or not isinstance(name, str)
            or not name
        ):
            raise CPUPoolError("Incomplete instance data in the LXD inventory")
        if clustered and location == "none":
            raise CPUPoolError(f"Cannot establish the location of LXD instance {project}/{name}")
        if clustered and location != server_name:
            continue
        if not clustered and location not in ("none", server_name):
            raise CPUPoolError(
                f"Unexpected location for LXD instance {project}/{name}: {location}"
            )
        local.append(instance)
    return local


def _namespace_key(path: Path) -> tuple[int, int]:
    namespace = path.stat()
    return namespace.st_dev, namespace.st_ino


def _container_processes(containers: dict[tuple[int, int], str]) -> dict[str, set[int]]:
    """Find processes in each container PID namespace, including nested namespaces."""
    host_namespace = _namespace_key(_PROC_ROOT / "1/ns/pid")
    if host_namespace in containers:
        raise CPUPoolError("Cannot distinguish an LXD container from the host PID namespace")
    owners: dict[tuple[int, int], str | None] = {host_namespace: None, **containers}
    processes = {name: set() for name in containers.values()}
    for process in _PROC_ROOT.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            namespace_path = process / "ns/pid"
            key = _namespace_key(namespace_path)
            if key not in owners:
                fd = os.open(namespace_path, os.O_RDONLY | os.O_CLOEXEC)
                try:
                    opened = os.fstat(fd)
                    if (opened.st_dev, opened.st_ino) != key:
                        raise CPUPoolError(f"PID namespace changed for process {process.name}")
                    visited = []
                    while key not in owners:
                        visited.append(key)
                        parent = fcntl.ioctl(fd, 0xB702)  # NS_GET_PARENT
                        os.close(fd)
                        fd = parent
                        namespace = os.fstat(fd)
                        key = namespace.st_dev, namespace.st_ino
                    for child in visited:
                        owners[child] = owners[key]
                finally:
                    os.close(fd)
            owner = owners[key]
            if owner is not None:
                processes[owner].add(int(process.name))
        except FileNotFoundError:
            try:
                status = (process / "stat").read_text()
            except FileNotFoundError:
                continue
            end = status.rfind(")")
            if end < 0 or status[end + 2 : end + 3] not in ("Z", "X"):
                raise
    return processes


def _verify_lxd_process(pid: int, name: str, scope_path: PurePosixPath) -> None:
    process = _PROC_ROOT / str(pid)
    try:
        threads = tuple((process / "task").iterdir())
        if not threads:
            raise CPUPoolError(f"Cannot establish threads of LXD instance {name} PID {pid}")
        for thread in threads:
            entries = thread.joinpath("cgroup").read_text().splitlines()
            paths = [line[3:] for line in entries if line.startswith("0::")]
            if len(paths) != 1:
                raise CPUPoolError(f"Cannot establish cgroup of LXD instance {name} PID {pid}")
            path = PurePosixPath(paths[0])
            if not path.is_absolute() or ".." in path.parts:
                raise CPUPoolError(f"Invalid cgroup of LXD instance {name}: {paths[0]!r}")
            if path != scope_path and scope_path not in path.parents:
                raise CPUPoolError(f"LXD instance {name} PID {pid} is outside its CPU pool scope")
    except (OSError, UnicodeDecodeError) as exc:
        raise CPUPoolError(
            f"Cannot inspect process of LXD instance {name} PID {pid}: {exc}"
        ) from exc


def _verify_lxd_instances(scope_path: PurePosixPath) -> None:
    """Verify local LXD runtime and container processes are in the pool scope."""
    running = []
    containers = {}
    for instance in _local_lxd_instances(_lxd_server()["environment"]):
        project, name = instance["project"], instance["name"]
        status = instance.get("status_code")
        state = instance.get("state")
        if type(status) is not int or not isinstance(state, dict):
            raise CPUPoolError(f"Cannot establish state of LXD instance {project}/{name}")
        pid = state.get("pid")
        if status == 102 and state.get("status_code") == 102 and type(pid) is int and pid == 0:
            continue
        if (
            status not in (103, 110)
            or state.get("status_code") != status
            or type(pid) is not int
            or pid <= 0
        ):
            raise CPUPoolError(f"Cannot establish running state of LXD instance {project}/{name}")
        instance_name = f"{project}/{name}"
        instance_type = instance.get("type")
        if instance_type not in ("container", "virtual-machine"):
            raise CPUPoolError(f"Cannot establish type of LXD instance {instance_name}")
        running.append((instance_name, pid, instance_type))
        if instance_type == "container":
            try:
                namespace = _namespace_key(_PROC_ROOT / str(pid) / "ns/pid")
            except OSError as exc:
                raise CPUPoolError(
                    f"Cannot inspect PID namespace of {instance_name}: {exc}"
                ) from exc
            if namespace in containers:
                raise CPUPoolError(f"LXD containers share a PID namespace: {instance_name}")
            containers[namespace] = instance_name

    try:
        container_processes = _container_processes(containers) if containers else {}
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect LXD container PID namespaces: {exc}") from exc
    for name, pid, instance_type in running:
        processes = container_processes[name] if instance_type == "container" else {pid}
        if pid not in processes:
            raise CPUPoolError(
                f"Cannot establish runtime process of LXD instance {name} PID {pid}"
            )
        for process in sorted(processes):
            _verify_lxd_process(process, name, scope_path)


def _check_lxd_instances_stopped(plan: MonitorPlan, expected_cpus: str | None = None) -> None:
    """Use the live local LXD API to prove every instance is stopped."""
    environment = _lxd_server()["environment"]
    expected = expected_cpus or next(spec[3] for spec in _pool_specs(plan) if spec[0] == "lxd")
    accepted = environment["cpu_pool"]
    if (
        _parse_ids(accepted, "LXD accepted CPU pool")
        != _parse_ids(expected, "recorded LXD CPU pool")
        or _lxd_option() != expected
    ):
        raise CPUPoolError("LXD does not report the recorded CPU pool")

    for instance in _local_lxd_instances(environment):
        project, name = instance["project"], instance["name"]
        status = instance.get("status_code")
        state = instance.get("state")
        if (
            status != 102
            or not isinstance(state, dict)
            or state.get("status_code") != 102
            or type(state.get("pid")) is not int
            or state["pid"] != 0
        ):
            raise CPUPoolError(f"LXD instance {project}/{name} is not confirmed stopped")


def _systemd_units_for_snap(snap_name: str) -> tuple[str, ...]:
    output = _run(["systemctl", "list-unit-files", "--type=service", "--no-legend", "--no-pager"])
    prefix = f"snap.{snap_name}."
    return tuple(
        sorted(
            unit
            for line in output.splitlines()
            if (parts := line.split())
            and (unit := parts[0]).startswith(prefix)
            and unit.endswith(".service")
        )
    )


def _require_snap_services_stopped(
    snap_names: tuple[str, ...], *, allow_lxd_daemon: bool = False
) -> None:
    for snap_name in snap_names:
        if not snap.is_installed(snap_name):
            raise CPUPoolError(f"Required snap is not installed: {snap_name}")
        units = _systemd_units_for_snap(snap_name)
        if not units:
            raise CPUPoolError(f"Cannot enumerate services for snap {snap_name}")
        for unit in units:
            state = _run(["systemctl", "show", "--property=ActiveState", "--value", unit])
            if allow_lxd_daemon and unit == "snap.lxd.daemon.service" and state == "active":
                continue
            if state == "inactive":
                continue
            if state == "active":
                substate = _run(["systemctl", "show", "--property=SubState", "--value", unit])
                main_pid = _run(["systemctl", "show", "--property=MainPID", "--value", unit])
                if substate == "exited" and main_pid == "0":
                    control_group = _run(
                        ["systemctl", "show", "--property=ControlGroup", "--value", unit]
                    )
                    if control_group:
                        _require_empty_cgroup(_cgroup_path(control_group, unit), unit)
                    continue
            raise CPUPoolError(
                f"Snap service must be stopped before maintenance: {unit} ({state})"
            )


def _lxd_scope_path() -> Path | None:
    unit = "snap.lxd.cpu-pool.scope"
    load_state = _run(["systemctl", "show", "--property=LoadState", "--value", unit])
    if load_state == "not-found":
        parent = "snap.lxdcpu.slice"
        if _run(["systemctl", "show", "--property=LoadState", "--value", parent]) != "loaded":
            raise CPUPoolError("Cannot establish the LXD CPU pool slice state")
        parent_cgroup = _run(["systemctl", "show", "--property=ControlGroup", "--value", parent])
        path = _cgroup_path(parent_cgroup, parent) / unit
        return path if path.is_dir() else None
    if load_state != "loaded":
        raise CPUPoolError("LXD CPU pool scope is not loaded")
    control_group = _run(["systemctl", "show", "--property=ControlGroup", "--value", unit])
    return _cgroup_path(control_group, unit)


def _require_lxd_scope_empty() -> None:
    scope = _lxd_scope_path()
    if scope is not None:
        _require_empty_cgroup(scope, "the LXD CPU pool scope")


def _require_empty_cgroup(root: Path, description: str) -> None:
    if not root.is_dir():
        raise CPUPoolError(f"Cannot inspect {description}: {root} is missing")
    try:
        for path in root.rglob("cgroup.procs"):
            value = path.read_text().strip()
            if value:
                pids = value.splitlines()
                if not all(item.isdigit() for item in pids):
                    raise CPUPoolError(f"Invalid process list in {path}")
                raise CPUPoolError(f"Processes remain in {description}: {pids}")
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect {description}: {exc}") from exc


def _atomic_write_text(path: Path, contents: str) -> None:
    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise CPUPoolError(f"Refusing symlinked CPU pool drop-in: {path}")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise CPUPoolError(f"Cannot write CPU pool drop-in {path}: {exc}") from exc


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
    # A reboot does not by itself change the host's CPU allocation.
    data.pop("boot_id")
    return {key: _json_data(value) for key, value in data.items()}


def _recorded_topology(data: object) -> cpu_planner.HostTopology:
    if not isinstance(data, dict) or not isinstance(data.get("full_plan"), dict):
        raise CPUPoolError("Recorded CPU plan has no topology")
    topology = data["full_plan"].get("topology")
    if not isinstance(topology, dict):
        raise CPUPoolError("Recorded CPU plan has no topology")

    def integer(value: object, source: str) -> int:
        return _monitor_integer(value, source)

    def cache(value: object) -> cpu_planner.CacheDomain:
        if not isinstance(value, dict):
            raise CPUPoolError("Invalid recorded cache topology")
        level = integer(value.get("level"), "cache level")
        if level == 0:
            raise CPUPoolError("Invalid recorded cache level")
        return cpu_planner.CacheDomain(level, _monitor_id_list(value.get("cpu_ids"), "cache CPU"))

    core_data = topology.get("cores")
    cache_data = topology.get("cache_domains")
    models = topology.get("cpu_models")
    constraints_data = topology.get("constraints")
    if (
        not isinstance(core_data, list)
        or not isinstance(cache_data, list)
        or not isinstance(models, list)
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(item, str) for item in pair)
            for pair in models
        )
        or not isinstance(constraints_data, dict)
        or not isinstance(topology.get("architecture"), str)
        or not isinstance(topology.get("boot_id"), str)
    ):
        raise CPUPoolError("Invalid recorded CPU topology")

    cores = []
    for item in core_data:
        if not isinstance(item, dict):
            raise CPUPoolError("Invalid recorded physical core")
        exclusions = item.get("exclusions")
        if not isinstance(exclusions, list) or not all(isinstance(x, str) for x in exclusions):
            raise CPUPoolError("Invalid recorded core exclusions")
        cores.append(
            cpu_planner.PhysicalCore(
                integer(item.get("socket"), "socket"),
                integer(item.get("die"), "die"),
                integer(item.get("core"), "core"),
                integer(item.get("numa_node"), "NUMA node"),
                _monitor_id_list(item.get("cpu_ids"), "core CPU"),
                None if item.get("cache") is None else cache(item["cache"]),
                tuple(exclusions),
            )
        )

    fields = (
        "present_cpus",
        "online_cpus",
        "parent_effective_cpus",
        "allowed_cpus",
        "isolated_cpus",
        "reserved_cpus",
        "online_nodes",
        "online_memory_nodes",
        "allowed_memory_nodes",
    )
    constraints = cpu_planner.CPUConstraints(
        *(frozenset(_monitor_id_list(constraints_data.get(field), field)) for field in fields)
    )
    return cpu_planner.HostTopology(
        topology["architecture"],
        tuple((pair[0], pair[1]) for pair in models),
        topology["boot_id"],
        tuple(cores),
        tuple(cache(item) for item in cache_data),
        constraints,
        _monitor_devices(topology.get("osd_devices"), "storage devices"),
        _monitor_devices(topology.get("ovn_devices"), "network devices"),
    )


def _recorded_cpu_plan(data: object) -> cpu_planner.CPUPlan:
    if not isinstance(data, dict) or not isinstance(data.get("full_plan"), dict):
        raise CPUPoolError("Recorded CPU plan is incomplete")
    full = data["full_plan"]
    topology = _recorded_topology(data)
    pools_data = full.get("pools")
    if not isinstance(pools_data, list):
        raise CPUPoolError("Invalid recorded CPU pools")

    def core_from_data(value: object) -> cpu_planner.PhysicalCore:
        if not isinstance(value, dict):
            raise CPUPoolError("Invalid recorded physical core")
        core = next(
            (
                item
                for item in topology.cores
                if item.socket == value.get("socket")
                and item.die == value.get("die")
                and item.core == value.get("core")
                and list(item.cpu_ids) == value.get("cpu_ids")
            ),
            None,
        )
        if core is None:
            raise CPUPoolError("Recorded pool core is not in the host topology")
        return core

    pools = []
    for item in pools_data:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise CPUPoolError("Invalid recorded CPU pool")
        allocations = item.get("cpu_ids_by_numa")
        cores = item.get("cores")
        if not isinstance(allocations, list) or not isinstance(cores, list):
            raise CPUPoolError("Invalid recorded CPU pool allocation")
        cpu_ids_by_numa = []
        for allocation in allocations:
            if (
                not isinstance(allocation, list)
                or len(allocation) != 2
                or type(allocation[0]) is not int
                or not isinstance(allocation[1], list)
            ):
                raise CPUPoolError("Invalid recorded CPU pool NUMA allocation")
            cpu_ids_by_numa.append((allocation[0], _monitor_id_list(allocation[1], "pool CPU")))
        pools.append(
            cpu_planner.CPUPool(
                item["name"],
                tuple(core_from_data(core) for core in cores),
                tuple(cpu_ids_by_numa),
                _monitor_id_list(item.get("memory_nodes"), "pool memory node")
                if item.get("memory_nodes")
                else (),
            )
        )
    excluded = full.get("excluded_cores")
    if not isinstance(excluded, list):
        raise CPUPoolError("Invalid recorded excluded cores")
    return cpu_planner.CPUPlan(
        data.get("profile_name", ""),
        _monitor_integer(data.get("profile_version"), "profile version"),
        topology,
        tuple(pools),
        tuple(core_from_data(core) for core in excluded),
        _monitor_integer(full.get("numa_score"), "NUMA score"),
        _monitor_integer(full.get("cache_score"), "cache score"),
    )


def _read_recorded_data(*, allow_maintenance: bool = False) -> dict:
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    try:
        data = json.loads(_PLAN_PATH.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read verified CPU setup: {exc}") from exc
    allowed_states = {"verified", "maintenance"} if allow_maintenance else {"verified"}
    if not isinstance(data, dict) or data.get("setup_state") not in allowed_states:
        raise CPUPoolError("CPU pool setup is not recorded as verified")
    return data


def replan(
    components: frozenset[str], osds: tuple[str, ...], nics: tuple[str, ...]
) -> cpu_planner.CPUPlan:
    """Recollect host facts and calculate a proposal without changing controls."""
    data = _read_recorded_data()
    recorded = monitor_plan_from_data(data)
    groups = snap.quota_groups()
    owned = []
    for _, group, snap_name, cpus, nodes in _pool_specs(recorded):
        path = _dropin_path(group)
        try:
            if (
                path.is_symlink()
                or path.parent.is_symlink()
                or path.read_text() != _dropin_contents(nodes)
                or group not in groups
                or not snap.quota_group_matches(group, snap_name, cpus)
            ):
                raise CPUPoolError(f"Cannot establish ownership of CPU controls for {group}")
        except OSError as exc:
            raise CPUPoolError(f"Cannot inspect CPU controls for {group}: {exc}") from exc
        unit = f"snap.{group}.slice"
        control_group = _run(["systemctl", "show", "--property=ControlGroup", "--value", unit])
        if control_group:
            path = PurePosixPath(control_group)
            if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
                raise CPUPoolError(f"Invalid cgroup for owned slice {unit}: {control_group!r}")
            owned.append(Path(*path.parts[1:]))
    kwargs = {
        "osd_devices": osds,
        "ovn_devices": nics,
        "reserved_cpus": frozenset(),
        "owned_cgroups": frozenset(owned),
    }
    try:
        topology = cpu_planner.collect_host_topology(**kwargs)
    except cpu_planner.CPUPlannerError as initial_error:
        try:
            topology = cpu_planner.collect_host_topology(
                **kwargs, previous=_recorded_topology(data)
            )
        except cpu_planner.CPUPlannerError as exc:
            raise cpu_planner.CPUPlannerError(
                f"{initial_error}; cannot use recorded topology: {exc}"
            ) from exc
    return cpu_planner.validated_cpu_plan(topology, components=components)


def _owned_cgroups(plan: cpu_planner.CPUPlan | MonitorPlan) -> frozenset[Path]:
    paths = []
    for _, group, _, _, _ in _pool_specs(plan):
        unit = f"snap.{group}.slice"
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


def verify_recorded_topology(plan: MonitorPlan, data: dict) -> None:
    """Check the current host topology against the persisted applied snapshot."""
    if not isinstance(data.get("topology_snapshot"), dict):
        raise CPUPoolError("CPU pool plan has no recorded topology snapshot")
    current = _collect_applied_topology(plan)
    if data["topology_snapshot"] != _snapshot_data(current):
        raise CPUPoolError("Host CPU topology or constraints changed; maintenance is required")


def has_recorded_setup() -> bool:
    """Check for a recorded plan without performing host verification."""
    try:
        _PLAN_PATH.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect CPU pool plan {_PLAN_PATH}: {exc}") from exc
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    return True


def verify_recorded_setup(
    components: frozenset[str], osds: tuple[str, ...], nics: tuple[str, ...]
) -> bool:
    """Verify an existing setup without changing controls on a running host."""
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    if not _PLAN_PATH.exists():
        return False
    data = _read_recorded_data()
    plan = monitor_plan_from_data(data)
    if {pool.name for pool in plan.pools} != {"housekeeping", *components}:
        raise CPUPoolError("CPU pool component set changed; maintenance is required")
    if (
        tuple(device.name for device in plan.topology.osd_devices) != osds
        or tuple(device.name for device in plan.topology.ovn_devices) != nics
    ):
        raise CPUPoolError("CPU pool device inputs changed; maintenance is required")
    verify(plan)
    _verify_quota_groups(plan)
    lxd_cpus = next(spec[3] for spec in _pool_specs(plan) if spec[0] == "lxd")
    _verify_lxd_option(lxd_cpus)
    if plan.irq_masks is None:
        raise CPUPoolError("Verified CPU pool plan has no IRQ policy")
    irq_check = check_irq_policy(plan)
    if irq_check.errors:
        raise CPUPoolError("IRQ policy is not verified: " + "; ".join(irq_check.errors))
    for warning in irq_check.warnings:
        logger.warning("IRQ policy limitation: %s", warning)
    verify_recorded_topology(plan, data)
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


def _maintenance_path() -> Path:
    return _PLAN_PATH.with_name(_PLAN_PATH.name + ".maintenance")


def _component_installs_path() -> Path:
    return _PLAN_PATH.with_name(_PLAN_PATH.name + ".components")


def has_initial_setup_state() -> bool:
    """Detect persisted CPU setup state before an unmanaged installation."""
    for path in (
        _PLAN_PATH,
        _journal_path(),
        _recovery_path(),
        _component_installs_path(),
        _maintenance_path(),
    ):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CPUPoolError(f"Cannot inspect CPU pool state {path}: {exc}") from exc
        return True
    return False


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


def record_initial_setup_intent() -> None:
    """Persist setup intent before the first snap installation."""
    path = _component_installs_path()
    try:
        path.lstat()
    except FileNotFoundError:
        write_json_atomic(path, {"schema_version": 1, "components": []}, overwrite=False)
        _sync_state_directory()
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect CPU pool component state: {exc}") from exc
    else:
        pending_component_installs()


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
    path = _journal_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool transaction state is a symlink: {path}")
    write_json_atomic(path, data, overwrite=not create)
    _sync_state_directory()


def _remove_transaction() -> None:
    try:
        _journal_path().unlink()
    except OSError as exc:
        raise CPUPoolError(f"Cannot remove CPU pool transaction state: {exc}") from exc
    _sync_state_directory()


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
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read CPU pool transaction state: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise CPUPoolError("Invalid CPU pool transaction state")
    plan = monitor_plan_from_data(data.get("plan"))
    specs = {spec[1]: spec for spec in _pool_specs(plan)}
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
    masks = _monitor_irq_masks(data.get("irq_masks"))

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
            if _parse_ids(actual.previous, "recorded IRQ affinity") != _parse_ids(
                mask.previous, "transaction IRQ affinity"
            ) or _parse_ids(actual.requested, "recorded IRQ affinity") != _parse_ids(
                mask.requested, "transaction IRQ affinity"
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
        if dropin.exists() and dropin.read_text() != _dropin_contents(specs[group][4]):
            raise CPUPoolError(f"Refusing to remove changed drop-in {dropin}")
        if group in existing:
            if group not in groups:
                raise CPUPoolError(f"Unowned quota group {group} appeared during recovery")
            if not dropin.exists() or not snap.quota_group_matches(
                group, specs[group][2], specs[group][3]
            ):
                raise CPUPoolError(f"Cannot safely recover quota group {group}")

    lxd_affected = data["lxd_option"] or "lxdcpu" in groups or data["lxd_stopping"]
    option = ""
    if lxd_affected:
        option = _lxd_option()
        planned = specs["lxdcpu"][3]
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
        assignments, _ = _irq_assignments(plan)
        if set(assignments) != {mask.irq for mask in masks} or any(
            _parse_ids(assignments[mask.irq], f"IRQ {mask.irq} planned affinity")
            != _parse_ids(mask.requested, f"IRQ {mask.irq} saved affinity")
            for mask in masks
        ):
            raise CPUPoolError("IRQ assignments changed; cannot safely recover")
        restore_irq_policy(IRQPolicyState(masks, ()))
        for mask in masks:
            affinity = _irq_affinity_path(mask.irq, "smp_affinity_list")
            if _read_irq_ids(affinity, str(affinity)) != _parse_ids(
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


def maintenance_pending() -> bool:
    """Return whether a CPU plan is awaiting maintenance recovery or restart."""
    path = _maintenance_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool maintenance state is a symlink: {path}")
    if path.exists():
        return True
    if _PLAN_PATH.is_symlink():
        raise CPUPoolError(f"CPU pool plan is a symlink: {_PLAN_PATH}")
    if not _PLAN_PATH.exists():
        return False
    try:
        data = json.loads(_PLAN_PATH.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read CPU pool setup state: {exc}") from exc
    if not isinstance(data, dict):
        raise CPUPoolError("Invalid CPU pool setup state")
    return data.get("setup_state") == "maintenance"


def _read_maintenance() -> dict:
    path = _maintenance_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool maintenance state is a symlink: {path}")
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CPUPoolError(f"Cannot read CPU pool maintenance state: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or not isinstance(data.get("old_plan"), dict)
        or not isinstance(data.get("target_plan"), dict)
        or not isinstance(data.get("target_full_plan"), dict)
        or data.get("phase")
        not in ("prepared", "lxd-stopped", "old-irqs-restored", "irqs-applied", "applied")
        or not isinstance(data.get("new_irq_masks"), list)
    ):
        raise CPUPoolError("Invalid CPU pool maintenance state")
    return data


def _write_maintenance(data: dict, *, create: bool = False) -> None:
    path = _maintenance_path()
    if path.is_symlink():
        raise CPUPoolError(f"CPU pool maintenance state is a symlink: {path}")
    write_json_atomic(path, data, overwrite=not create)
    _sync_state_directory()


def _remove_maintenance() -> None:
    try:
        _maintenance_path().unlink()
    except OSError as exc:
        raise CPUPoolError(f"Cannot remove CPU pool maintenance state: {exc}") from exc
    _sync_state_directory()


def _validate_owned_maintenance_controls(
    old: MonitorPlan, target: MonitorPlan, *, interrupted: bool = False
) -> tuple[dict[str, tuple], dict[str, tuple]]:
    old_specs = {spec[1]: spec for spec in _pool_specs(old)}
    target_specs = {spec[1]: spec for spec in _pool_specs(target)}
    groups = snap.quota_groups()
    for group in old_specs.keys() | target_specs.keys():
        path = _dropin_path(group)
        if path.parent.is_symlink() or path.is_symlink():
            raise CPUPoolError(f"Refusing symlinked CPU pool drop-in: {path}")
        old_spec = old_specs.get(group)
        target_spec = target_specs.get(group)
        if old_spec is None:
            if target_spec is None:
                raise CPUPoolError(f"Invalid CPU pool maintenance target for {group}")
            target_contents = _dropin_contents(target_spec[4])
            if group in groups and (
                not interrupted
                or not snap.quota_group_matches(group, target_spec[2], target_spec[3])
            ):
                raise CPUPoolError(f"Unowned CPU pool control already exists for {group}")
            if path.exists() and (not interrupted or path.read_text() != target_contents):
                raise CPUPoolError(f"Unowned CPU pool control already exists for {group}")
            if group not in groups and not path.exists():
                fragment = _run(
                    [
                        "systemctl",
                        "show",
                        "--property=FragmentPath",
                        "--value",
                        f"snap.{group}.slice",
                    ]
                )
                if fragment:
                    raise CPUPoolError(f"Unowned systemd slice already exists for {group}")
        else:
            allowed_dropins = {_dropin_contents(old_spec[4])}
            if target_spec is not None:
                allowed_dropins.add(_dropin_contents(target_spec[4]))
            if path.exists() and path.read_text() not in allowed_dropins:
                raise CPUPoolError(f"CPU pool drop-in changed outside the charm: {path}")
            if not interrupted and (group not in groups or not path.exists()):
                raise CPUPoolError(f"Owned CPU pool control is missing for {group}")
            if group in groups:
                matches_old = snap.quota_group_matches(group, old_spec[2], old_spec[3])
                matches_target = target_spec is not None and snap.quota_group_matches(
                    group, target_spec[2], target_spec[3]
                )
                if not matches_old and not matches_target:
                    raise CPUPoolError(f"Snap quota group changed outside the charm: {group}")
    return old_specs, target_specs


def _verify_stopped_plan(plan: MonitorPlan) -> None:
    for name, group, snap_name, cpus, nodes in _pool_specs(plan):
        path = _dropin_path(group)
        if path.read_text() != _dropin_contents(nodes):
            raise CPUPoolError(f"CPU pool drop-in for {name} differs from the plan")
        if not snap.quota_group_matches(group, snap_name, cpus):
            raise CPUPoolError(f"Snap quota group for {name} differs from the plan")
        control_group = _run(
            ["systemctl", "show", "--property=ControlGroup", "--value", f"snap.{group}.slice"]
        )
        cgroup = _cgroup_path(control_group, f"snap.{group}.slice")
        try:
            partition = (cgroup / "cpuset.cpus.partition").read_text().strip()
            effective = _parse_ids(
                (cgroup / "cpuset.cpus.effective").read_text().strip(),
                f"{name} effective CPUs",
            )
            exclusive = _parse_ids(
                (cgroup / "cpuset.cpus.exclusive.effective").read_text().strip(),
                f"{name} exclusive CPUs",
            )
            effective_nodes = _parse_ids(
                (cgroup / "cpuset.mems.effective").read_text().strip(),
                f"{name} effective memory nodes",
            )
        except OSError as exc:
            raise CPUPoolError(f"Cannot verify stopped CPU pool {name}: {exc}") from exc
        if (
            partition != "root"
            or effective != _parse_ids(cpus, f"{name} planned CPUs")
            or exclusive != _parse_ids(cpus, f"{name} planned exclusive CPUs")
            or effective_nodes != _parse_ids(nodes, f"{name} planned memory nodes")
        ):
            raise CPUPoolError(f"Stopped CPU pool {name} differs from the plan")
    lxd_cpus = next(spec[3] for spec in _pool_specs(plan) if spec[0] == "lxd")
    if _lxd_option() != lxd_cpus:
        raise CPUPoolError("LXD snap cpus option differs from the maintenance plan")


def _set_maintenance_dropins(old_specs: dict, target_specs: dict) -> None:
    for group, target in target_specs.items():
        old = old_specs.get(group)
        path = _dropin_path(group)
        expected = _dropin_contents(old[4]) if old else None
        target_contents = _dropin_contents(target[4])
        if path.exists():
            contents = path.read_text()
            if contents not in (expected, target_contents):
                raise CPUPoolError(f"CPU pool drop-in changed outside the charm: {path}")
        _atomic_write_text(path, target_contents)
    _run(["systemctl", "daemon-reload"])


def _set_maintenance_quotas(target_specs: dict) -> None:
    for group, target in target_specs.items():
        _, _, snap_name, cpus, _ = target
        groups = snap.quota_groups()
        if group in groups and snap.quota_group_matches(group, snap_name, cpus):
            continue
        if group in groups:
            snap.update_cpu_set_quota(group, cpus)
        else:
            snap.create_cpu_set_quota(group, snap_name, cpus)
        if not snap.quota_group_matches(group, snap_name, cpus):
            raise CPUPoolError(f"Snap quota group for {snap_name} was not updated")


def _remove_obsolete_maintenance_controls(old_specs: dict, target_specs: dict) -> None:
    for group in old_specs.keys() - target_specs.keys():
        spec = old_specs[group]
        if group in snap.quota_groups():
            if not snap.quota_group_matches(group, spec[2], spec[3]):
                raise CPUPoolError(f"Snap quota group changed outside the charm: {group}")
            _run(["snap", "remove-quota", group], timeout=120)
            if group in snap.quota_groups():
                raise CPUPoolError(f"Snap quota group was not removed: {group}")
        path = _dropin_path(group)
        if path.exists():
            if path.read_text() != _dropin_contents(spec[4]):
                raise CPUPoolError(f"CPU pool drop-in changed outside the charm: {path}")
            path.unlink()
            if path.parent.is_dir() and not any(path.parent.iterdir()):
                path.parent.rmdir()
    if old_specs.keys() - target_specs.keys():
        _run(["systemctl", "daemon-reload"])


def apply_maintenance(
    components: frozenset[str], osds: tuple[str, ...], nics: tuple[str, ...]
) -> MonitorPlan:
    """Reconcile owned CPU controls while LXD workloads and component services are stopped."""
    if _journal_path().exists() or _journal_path().is_symlink():
        raise CPUPoolError("Interrupted initial CPU setup must be recovered first")
    if _recovery_path().exists() or _recovery_path().is_symlink():
        raise CPUPoolError("Pending initial CPU setup recovery must be resolved first")

    transaction_path = _maintenance_path()
    if transaction_path.exists():
        transaction = _read_maintenance()
        old_data = transaction["old_plan"]
        target_data = transaction["target_plan"]
        old_plan = monitor_plan_from_data(old_data)
        target_plan = monitor_plan_from_data(target_data)
        plan = _recorded_cpu_plan(
            {
                "profile_name": target_plan.profile_name,
                "profile_version": target_plan.profile_version,
                "full_plan": transaction["target_full_plan"],
            }
        )
        if {pool.name for pool in target_plan.pools} != {"housekeeping", *components}:
            raise CPUPoolError("Component set changed during interrupted maintenance")
        if (
            tuple(device.name for device in target_plan.topology.osd_devices) != osds
            or tuple(device.name for device in target_plan.topology.ovn_devices) != nics
        ):
            raise CPUPoolError("Device inputs changed during interrupted maintenance")
    else:
        old_data = _read_recorded_data()
        old_plan = monitor_plan_from_data(old_data)
        plan = replan(components, osds, nics)
        target_data = monitor_plan_data(plan)
        target_plan = monitor_plan_from_data(target_data)
        transaction = {
            "schema_version": 1,
            "phase": "prepared",
            "old_plan": old_data,
            "target_plan": target_data,
            "target_full_plan": _json_data(asdict(plan)),
            "new_irq_masks": [],
        }

    old_specs, target_specs = _validate_owned_maintenance_controls(
        old_plan, target_plan, interrupted=transaction_path.exists()
    )
    for name in components:
        if name != "lxd" and not snap.is_installed(name):
            raise CPUPoolError(f"Required snap is not installed: {name}")

    old_lxd = next(spec[3] for spec in _pool_specs(old_plan) if spec[0] == "lxd")
    target_lxd = next(spec[3] for spec in _pool_specs(target_plan) if spec[0] == "lxd")
    current_option = _lxd_option()
    if current_option not in (old_lxd, target_lxd):
        raise CPUPoolError("LXD snap cpus option changed outside the CPU pool policy")

    daemon_state = _run(
        ["systemctl", "show", "--property=ActiveState", "--value", "snap.lxd.daemon.service"]
    )
    if daemon_state == "active":
        _require_snap_services_stopped(tuple(sorted(components)), allow_lxd_daemon=True)
        _check_lxd_instances_stopped(old_plan, current_option)
        if not transaction_path.exists():
            _write_maintenance(transaction, create=True)
        _run(["systemctl", "stop", "snap.lxd.daemon.service"], timeout=120)
        daemon_state = _run(
            ["systemctl", "show", "--property=ActiveState", "--value", "snap.lxd.daemon.service"]
        )
    elif not transaction_path.exists():
        raise CPUPoolError(
            "LXD must be running to verify every project before maintenance; refusing to apply"
        )

    if daemon_state != "inactive":
        raise CPUPoolError(f"LXD daemon is not stopped: {daemon_state}")
    _require_snap_services_stopped(tuple(sorted(components)))
    _require_lxd_scope_empty()
    if transaction["phase"] == "prepared":
        transaction["phase"] = "lxd-stopped"
        _write_maintenance(transaction, create=not transaction_path.exists())

    _set_maintenance_dropins(old_specs, target_specs)
    _set_maintenance_quotas(target_specs)
    if current_option != target_lxd:
        _run(["snap", "set", "lxd", f"cpus={target_lxd}"], timeout=120)
    if _lxd_option() != target_lxd:
        raise CPUPoolError("LXD snap cpus option was not updated")

    if transaction["phase"] not in ("old-irqs-restored", "irqs-applied", "applied"):
        if old_plan.irq_masks is None:
            raise CPUPoolError("Recorded CPU plan has no IRQ policy")
        restore_irq_policy(IRQPolicyState(old_plan.irq_masks, ()))
        transaction["phase"] = "old-irqs-restored"
        _write_maintenance(transaction)

    assignments, _ = _irq_assignments(plan)
    if not transaction["new_irq_masks"]:
        transaction["new_irq_masks"] = [
            asdict(
                IRQMask(
                    irq,
                    _format_ids(
                        tuple(
                            sorted(
                                _read_irq_ids(
                                    _irq_affinity_path(irq, "smp_affinity_list"),
                                    f"IRQ {irq} affinity",
                                )
                            )
                        ),
                        f"IRQ {irq} original affinity",
                    ),
                    requested,
                    False,
                )
            )
            for irq, requested in sorted(assignments.items())
        ]
        _write_maintenance(transaction)
    new_state = IRQPolicyState(_monitor_irq_masks(transaction["new_irq_masks"]), ())
    new_state = apply_irq_policy(plan, new_state)
    checked_irq = verify_irq_policy(plan, new_state)
    transaction["new_irq_masks"] = [asdict(mask) for mask in checked_irq.masks]
    transaction["phase"] = "irqs-applied"
    _write_maintenance(transaction)

    _remove_obsolete_maintenance_controls(old_specs, target_specs)
    _verify_stopped_plan(target_plan)
    _require_snap_services_stopped(tuple(sorted(components)))
    _require_lxd_scope_empty()

    current_topology = _collect_applied_topology(target_plan)
    pending_data = monitor_plan_data(plan, checked_irq)
    pending_data.update(
        setup_state="maintenance",
        full_plan=_json_data(asdict(plan)),
        topology_snapshot=_snapshot_data(current_topology),
        irq_limitations=list(checked_irq.limitations),
    )
    write_json_atomic(_PLAN_PATH, pending_data)
    transaction["phase"] = "applied"
    _write_maintenance(transaction)
    return monitor_plan_from_data(pending_data)


def complete_maintenance(
    components: frozenset[str], osds: tuple[str, ...], nics: tuple[str, ...]
) -> bool:
    """Verify a restarted maintenance plan before marking enforcement active."""
    if not _maintenance_path().exists():
        return False
    transaction = _read_maintenance()
    old_plan = _recorded_cpu_plan(transaction["old_plan"])
    data = _read_recorded_data(allow_maintenance=True)
    if data.get("setup_state") != "maintenance":
        raise CPUPoolError("CPU plan is not awaiting post-maintenance verification")
    plan = _recorded_cpu_plan(data)
    if {pool.name for pool in plan.pools} != {"housekeeping", *components}:
        raise CPUPoolError("CPU pool component set changed during maintenance")
    if (
        tuple(device.name for device in plan.topology.osd_devices) != osds
        or tuple(device.name for device in plan.topology.ovn_devices) != nics
    ):
        raise CPUPoolError("CPU pool device inputs changed during maintenance")

    recorded_plan = monitor_plan_from_data(data)
    _check_lxd_instances_stopped(recorded_plan)
    verify(plan)
    _verify_quota_groups(plan)
    lxd_cpus = next(spec[3] for spec in _pool_specs(plan) if spec[0] == "lxd")
    _verify_lxd_option(lxd_cpus)
    irq_state = IRQPolicyState(recorded_plan.irq_masks or (), ())
    checked_irq = verify_irq_policy(plan, irq_state)
    irq_check = check_irq_policy(plan, checked_irq.masks)
    if irq_check.errors:
        raise CPUPoolError("IRQ policy is not verified: " + "; ".join(irq_check.errors))
    current = _collect_applied_topology(plan)
    planned_constraints = plan.topology.constraints
    owned_cpus = {
        cpu
        for recorded in (old_plan, plan)
        for pool in recorded.pools
        if pool.name != "housekeeping"
        for _, cpus in pool.cpu_ids_by_numa
        for cpu in cpus
    }
    adjusted_topology = replace(
        plan.topology,
        constraints=replace(
            planned_constraints,
            parent_effective_cpus=current.constraints.parent_effective_cpus,
        ),
    )
    changed_parent_cpus = (
        planned_constraints.parent_effective_cpus ^ current.constraints.parent_effective_cpus
    ) - owned_cpus
    if changed_parent_cpus or adjusted_topology != current:
        expected = asdict(adjusted_topology)
        actual = asdict(current)
        changed_fields = [name for name in expected if expected[name] != actual[name]]
        details = []
        if changed_parent_cpus:
            details.append(
                f"parent effective CPUs changed outside recorded pools: "
                f"{_format_ids(tuple(sorted(changed_parent_cpus)), 'changed CPUs')}"
            )
        if changed_fields:
            details.append(f"topology fields changed: {', '.join(changed_fields)}")
        raise CPUPoolError(
            "Host topology or constraints changed during maintenance"
            + (f": {'; '.join(details)}" if details else "")
        )

    verified = monitor_plan_data(plan, checked_irq)
    verified.update(
        setup_state="verified",
        full_plan=_json_data(asdict(plan)),
        topology_snapshot=_snapshot_data(current),
        irq_limitations=list(checked_irq.limitations),
    )
    write_json_atomic(_PLAN_PATH, verified)
    _remove_maintenance()
    return True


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
    specs = {spec[1]: spec for spec in _pool_specs(plan)}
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
            if dropin.exists() and dropin.read_text() != _dropin_contents(specs[group][4]):
                raise CPUPoolError(f"Refusing to remove changed drop-in {dropin}")
            if group in existing and group in groups:
                if not dropin.exists() or not snap.quota_group_matches(
                    group, specs[group][2], specs[group][3]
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
    lxd_cpus = next(spec[3] for spec in _pool_specs(plan) if spec[0] == "lxd")
    created_dropins: list[Path] = []
    attempted_groups: list[str] = []
    uncertain_groups: list[str] = []
    irq_state: IRQPolicyState | None = None
    irq_original: dict[int, frozenset[int]] | None = None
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
        assignments, _ = _irq_assignments(plan)
        irq_original = {
            irq: _read_irq_ids(_irq_affinity_path(irq, "smp_affinity_list"), f"IRQ {irq} affinity")
            for irq in assignments
        }
        original_irq_state = IRQPolicyState(
            tuple(
                IRQMask(
                    irq,
                    _format_ids(tuple(sorted(irq_original[irq])), f"IRQ {irq} original affinity"),
                    requested,
                    False,
                )
                for irq, requested in sorted(assignments.items())
            ),
            (),
        )
        transaction["irq_masks"] = [
            asdict(replace(mask, applied=True)) for mask in original_irq_state.masks
        ]
        _write_transaction(transaction)
        irq_state = apply_irq_policy(plan, original_irq_state)
        checked_irq = verify_irq_policy(plan, irq_state)
        irq_check = check_irq_policy(plan, checked_irq.masks)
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
            rollback("restore IRQs", lambda: restore_irq_policy(irq_state))
        if irq_original is not None:

            def verify_restored_irqs() -> None:
                assignments, _ = _irq_assignments(plan)
                if set(assignments) != set(irq_original):
                    raise CPUPoolError("IRQ assignments changed; cannot verify restoration")
                for irq, expected in irq_original.items():
                    path = _irq_affinity_path(irq, "smp_affinity_list")
                    if _read_irq_ids(path, str(path)) != expected:
                        raise CPUPoolError(f"IRQ {irq} affinity was not restored")

            rollback("verify restored IRQs", verify_restored_irqs)
        pending_recovery = False
        if attempted_groups or uncertain_groups:
            data = {
                "schema_version": 1,
                "plan": monitor_plan_data(plan),
                "groups": list(dict.fromkeys((*attempted_groups, *uncertain_groups))),
                "dropins": [
                    group
                    for _, group, _, _, _ in _pool_specs(plan)
                    if _dropin_path(group) in created_dropins
                ],
            }
            try:
                write_json_atomic(_recovery_path(), data, overwrite=False)
                pending_recovery = True
            except CPUPoolError as error:
                errors.append(f"cannot record quota recovery: {error}")
        lxd_affected = lxd_option_attempted or "lxdcpu" in attempted_groups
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
                spec = next(spec for spec in _pool_specs(plan) if spec[1] == group)
                if path not in created_dropins or path.read_text() != _dropin_contents(spec[4]):
                    raise CPUPoolError(f"Cannot establish ownership of quota group {group}")
                if not snap.quota_group_matches(group, spec[2], spec[3]):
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
                spec = next(spec for spec in _pool_specs(plan) if spec[1] == group)
                if path.exists():
                    if path.is_symlink() or path.read_text() != _dropin_contents(spec[4]):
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
        if pending_recovery and lxd_recovery_recorded:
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
