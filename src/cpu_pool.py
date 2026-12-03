# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Apply and verify the host CPU pools planned for snap services."""

import errno
import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

import cpu_planner
import snap

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")
_DROPIN_NAME = "50-microcloud-cpu-pool.conf"
_DROPIN_MARKER = "# Managed by microcloud-operator host CPU pools."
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


def write_json_atomic(path: Path, data: object) -> None:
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
        os.replace(temporary_path, path)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise CPUPoolError(f"Cannot write CPU pool state file {path}: {exc}") from exc


def write_monitor_plan(
    plan: cpu_planner.CPUPlan, path: Path, irq_state: IRQPolicyState | None = None
) -> None:
    """Persist the plan fields required for periodic boundary verification."""
    write_json_atomic(path, monitor_plan_data(plan, irq_state))


def read_monitor_plan(path: Path) -> MonitorPlan:
    """Read and validate the persisted plan consumed by the host monitor."""
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise CPUPoolError(f"Cannot read monitored CPU plan {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CPUPoolError(f"Invalid monitored CPU plan {path}: {exc}") from exc
    return monitor_plan_from_data(data)
