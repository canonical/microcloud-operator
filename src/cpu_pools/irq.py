# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Discover, apply and verify host IRQ affinity policy."""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import planner as cpu_planner
from .common import _SNAP_GROUPS, CPUPoolError, _format_ids, _parse_ids, _run

if TYPE_CHECKING:
    from .state import MonitorPlan

_SYSFS_ROOT = Path("/sys")
_PROC_ROOT = Path("/proc")
_IRQ_ROOT = Path("/proc/irq")
_IRQ_MANAGER_UNITS = (
    ("irqbalance.service", "irqbalance"),
    ("tuned.service", "tuned"),
)
_IRQ_SETTLE_SECONDS = 30
_PCI_DEVICE_NAME = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")


@dataclass(frozen=True)
class IRQMask:
    """The original and requested affinities for one device IRQ."""

    irq: int
    previous: str
    requested: str
    applied: bool
    sources: tuple[str, ...] = ()
    settle_until: str | None = None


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
class IRQAssignment:
    """The requested affinity and controller identity for one IRQ."""

    irq: int
    requested: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class IRQInventory:
    """The discovered IRQ assignments and devices that could not be mapped."""

    assignments: tuple[IRQAssignment, ...]
    limitations: tuple[str, ...]

    def by_irq(self) -> dict[int, IRQAssignment]:
        return {assignment.irq: assignment for assignment in self.assignments}


def _read_irq_ids(path: Path, source: str) -> frozenset[int]:
    try:
        value = path.read_text().strip()
    except OSError as exc:
        raise CPUPoolError(f"Cannot read {source}: {exc}") from exc
    return _parse_ids(value, source)


def _check_irq_managers() -> None:
    unit_file_states = {}
    for unit, _ in _IRQ_MANAGER_UNITS:
        properties = {}
        output = _run(["systemctl", "show", "--property=ActiveState,UnitFileState", unit])
        for line in output.splitlines():
            key, separator, value = line.partition("=")
            if separator:
                properties[key] = value
        if not {"ActiveState", "UnitFileState"} <= properties.keys():
            raise CPUPoolError(f"Cannot inspect IRQ manager service state: {unit}")
        unit_file_states[unit] = properties

    enabled_states = {
        "enabled",
        "enabled-runtime",
        "linked",
        "linked-runtime",
        "generated",
        "indirect",
        "alias",
    }
    for unit, _ in _IRQ_MANAGER_UNITS:
        properties = unit_file_states[unit]
        if properties["ActiveState"] == "active" or properties["UnitFileState"] in enabled_states:
            raise CPUPoolError(f"Conflicting IRQ manager is configured: {unit}")

    manager_processes = {process_name for _, process_name in _IRQ_MANAGER_UNITS}
    running_managers = set()
    try:
        for process in _PROC_ROOT.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                name = (process / "comm").read_text().strip()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CPUPoolError(
                    f"Cannot inspect process {process.name} for IRQ managers: {exc}"
                ) from exc
            if name in manager_processes:
                running_managers.add(name)
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect running IRQ managers: {exc}") from exc

    for unit, process_name in _IRQ_MANAGER_UNITS:
        if process_name in running_managers:
            raise CPUPoolError(f"Conflicting IRQ manager process is running: {process_name}")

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


def _online_default_irq_affinity() -> frozenset[int]:
    """Return the default IRQ affinity as the kernel reports it, limited to online CPUs."""
    online_path = _SYSFS_ROOT / "devices/system/cpu/online"
    online = _read_irq_ids(online_path, str(online_path))
    return _read_default_irq_affinity() & online or _read_default_irq_affinity()


def _check_default_irq_affinity() -> None:
    possible_path = _SYSFS_ROOT / "devices/system/cpu/possible"
    possible = _read_irq_ids(possible_path, str(possible_path))
    default = _read_default_irq_affinity()
    if default != possible:
        raise CPUPoolError(
            "Conflicting system-wide IRQ affinity policy differs from possible CPUs"
        )


def _resolve_sysfs_device(name: str, path: Path, sysfs_devices: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise CPUPoolError(f"Cannot resolve configured device {name}: {exc}") from exc
    if not resolved.is_relative_to(sysfs_devices):
        raise CPUPoolError(f"Configured device {name} resolves outside sysfs devices")
    return resolved


def _net_backing_paths(name: str, sysfs_devices: Path, seen: frozenset[str]) -> tuple[Path, ...]:
    """Resolve an interface to its backing devices, following bonds, VLANs and bridges."""
    if not name or Path(name).name != name or name in (".", ".."):
        raise CPUPoolError(f"Invalid configured network device: {name!r}")
    netdev = _SYSFS_ROOT / "class/net" / name
    device = netdev / "device"
    if device.exists():
        return (_resolve_sysfs_device(name, device, sysfs_devices),)

    lowers = [entry.name[len("lower_") :] for entry in netdev.glob("lower_*")]
    bridge_ports = netdev / "brif"
    if bridge_ports.is_dir():
        lowers.extend(entry.name for entry in bridge_ports.iterdir())
    if not lowers or name in seen:
        raise CPUPoolError(f"Cannot resolve configured device {name}: no backing device")
    paths: dict[Path, None] = {}
    for lower in sorted(lowers):
        paths.update(dict.fromkeys(_net_backing_paths(lower, sysfs_devices, seen | {name})))
    return tuple(paths)


def _device_sysfs_paths(device: cpu_planner.Device, *, block: bool) -> tuple[Path, ...]:
    try:
        sysfs_devices = (_SYSFS_ROOT / "devices").resolve(strict=True)
    except OSError as exc:
        raise CPUPoolError(f"Cannot resolve sysfs devices: {exc}") from exc
    if not block:
        return _net_backing_paths(device.name, sysfs_devices, frozenset())

    try:
        info = os.stat(device.name)
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect configured OSD device {device.name}: {exc}") from exc
    if not stat.S_ISBLK(info.st_mode):
        raise CPUPoolError(f"Configured OSD device {device.name} is not a block device")
    path = _SYSFS_ROOT / "dev/block" / f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    return (_resolve_sysfs_device(device.name, path, sysfs_devices),)


def _device_irq_sources(
    device: cpu_planner.Device, *, block: bool
) -> tuple[tuple[tuple[int, str], ...], tuple[str, ...]]:
    sources: dict[tuple[int, str], None] = {}
    limitations = []
    for device_path in _device_sysfs_paths(device, block=block):
        path_sources, limitation = _path_irq_sources(device, device_path)
        sources.update(dict.fromkeys(path_sources))
        if limitation:
            limitations.append(limitation)
    return tuple(sources), tuple(dict.fromkeys(limitations))


def _path_irq_sources(
    device: cpu_planner.Device, device_path: Path
) -> tuple[tuple[tuple[int, str], ...], str | None]:
    sysfs_devices = (_SYSFS_ROOT / "devices").resolve(strict=True)
    controller = None
    for parent in (device_path, *device_path.parents):
        if not parent.is_relative_to(sysfs_devices):
            break
        if _PCI_DEVICE_NAME.fullmatch(parent.name):
            if not (parent / "class").is_file():
                break
            controller = parent
            break

    if controller is None:
        return (), f"Cannot identify a PCI controller for configured device {device.name}"

    try:
        class_code = (controller / "class").read_text().strip()
    except OSError as exc:
        raise CPUPoolError(
            f"Cannot inspect controller for configured device {device.name}: {exc}"
        ) from exc
    if not re.fullmatch(r"0x[0-9a-fA-F]{6}", class_code):
        raise CPUPoolError(
            f"Invalid PCI class for configured device {device.name}: {class_code!r}"
        )
    if class_code[2:6].lower() == "0604":
        return (), f"Configured device {device.name} resolves to a PCI bridge, not its controller"

    source = str(controller)
    irq_directory = controller / "msi_irqs"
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
        return tuple((irq, source) for irq in steerable_irqs), None

    irq_path = controller / "irq"
    try:
        irq_value = irq_path.read_text().strip()
    except FileNotFoundError:
        irq_value = ""
    except OSError as exc:
        raise CPUPoolError(
            f"Cannot inspect IRQ for configured device {device.name}: {exc}"
        ) from exc
    if irq_value:
        if not re.fullmatch(r"[0-9]+", irq_value):
            raise CPUPoolError(f"Invalid IRQ for configured device {device.name}: {irq_value!r}")
        if int(irq_value) > 0:
            return ((int(irq_value), source),), None
    return (), f"No steerable IRQs were found for configured device {device.name}"


def _device_irqs(device: cpu_planner.Device, *, block: bool) -> tuple[int, ...]:
    """Return discovered IRQ numbers for live test and diagnostic callers."""
    sources, _ = _device_irq_sources(device, block=block)
    return tuple(sorted({irq for irq, _ in sources}))


def _irq_inventory(
    plan: cpu_planner.CPUPlan | MonitorPlan,
) -> IRQInventory:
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
        return IRQInventory((), ())

    housekeeping = pools.get("housekeeping")
    if housekeeping is None:
        raise CPUPoolError("CPU plan does not contain a housekeeping pool")
    housekeeping_by_node = dict(housekeeping.cpu_ids_by_numa)
    if len(housekeeping_by_node) != len(housekeeping.cpu_ids_by_numa):
        raise CPUPoolError("Housekeeping pool contains duplicate NUMA nodes")

    assignments: dict[int, tuple[str, set[str]]] = {}
    limitations = []
    for device, is_block in devices:
        cpus = housekeeping_by_node.get(device.numa_node, ())
        if not cpus:
            raise CPUPoolError(f"No housekeeping CPUs are planned on NUMA node {device.numa_node}")
        affinity = _format_ids(cpus, f"housekeeping CPUs on NUMA node {device.numa_node}")
        sources, device_limitations = _device_irq_sources(device, block=is_block)
        limitations.extend(device_limitations)
        for irq, source in sources:
            previous = assignments.get(irq)
            if previous is None:
                assignments[irq] = affinity, {source}
                continue
            previous_affinity, previous_sources = previous
            if previous_affinity != affinity:
                raise CPUPoolError(
                    f"IRQ {irq} is shared by devices with different housekeeping CPU sets"
                )
            previous_sources.add(source)
    return IRQInventory(
        tuple(
            IRQAssignment(irq, affinity, tuple(sorted(sources)))
            for irq, (affinity, sources) in sorted(assignments.items())
        ),
        tuple(dict.fromkeys(limitations)),
    )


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


def _irq_affinity_hint(irq: int) -> frozenset[int] | None:
    """Return the driver's affinity hint; a driver-spread IRQ sits at its hint."""
    try:
        value = (_IRQ_ROOT / str(irq) / "affinity_hint").read_text().strip()
    except OSError:
        return None
    words = value.split(",")
    if not all(re.fullmatch(r"[0-9a-fA-F]+", word) for word in words):
        return None
    mask = int("".join(word.zfill(8) for word in words), 16)
    return frozenset(cpu for cpu in range(mask.bit_length()) if mask >> cpu & 1) or None


def _is_unsteerable_error(exc: CPUPoolError, irq: int) -> bool:
    cause = exc.__cause__
    return isinstance(cause, OSError) and (
        cause.errno in (errno.EINVAL, errno.EIO, errno.ENXIO, errno.EOPNOTSUPP)
        or (cause.errno in (errno.EACCES, errno.EPERM) and _irq_affinity_is_read_only(irq))
    )


def _irq_affinity_is_read_only(irq: int) -> bool:
    try:
        return not _irq_affinity_path(irq, "smp_affinity_list").stat().st_mode & 0o222
    except OSError:
        return False


def _validate_irq_inventory(
    inventory: IRQInventory,
    masks: tuple[IRQMask, ...],
    *,
    check_requested: bool = True,
) -> None:
    assignments = inventory.by_irq()
    state_masks = {mask.irq: mask for mask in masks}
    if len(state_masks) != len(masks) or set(assignments) != set(state_masks):
        raise CPUPoolError("IRQ mapping changed since the policy was applied")

    for irq, assignment in assignments.items():
        mask = state_masks[irq]
        if mask.sources != assignment.sources:
            raise CPUPoolError(
                f"IRQ {irq} controller mapping changed since the policy was applied"
            )
        if check_requested and mask.requested != assignment.requested:
            raise CPUPoolError("IRQ policy differs from the applied CPU pool plan")


def _settle_deadline() -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=_IRQ_SETTLE_SECONDS)).isoformat()


def _rollback_irq_masks(
    plan: cpu_planner.CPUPlan,
    changed: list[IRQMask],
    expected_masks: tuple[IRQMask, ...],
) -> tuple[str, ...]:
    errors = []
    for rollback_mask in reversed(changed):
        irq = rollback_mask.irq
        try:
            _validate_irq_inventory(_irq_inventory(plan), expected_masks)
            current = _read_irq_ids(
                _irq_affinity_path(irq, "smp_affinity_list"), f"IRQ {irq} affinity"
            )
            previous = _parse_ids(rollback_mask.previous, f"rollback IRQ {irq} affinity")
            requested = _parse_ids(rollback_mask.requested, f"rollback IRQ {irq} affinity")
            if current == previous:
                continue
            if current != requested:
                raise CPUPoolError(f"IRQ {irq} affinity changed outside the CPU pool policy")
            _write_irq_affinity(irq, rollback_mask.previous)
        except CPUPoolError as exc:
            errors.append(str(exc))
    return tuple(errors)


def apply_irq_policy(
    plan: cpu_planner.CPUPlan, previous: IRQPolicyState | None = None
) -> IRQPolicyState:
    """Steer configured device IRQs to local housekeeping CPUs and save prior masks."""
    inventory = _irq_inventory(plan)
    assignments = inventory.by_irq()
    if not assignments:
        return IRQPolicyState((), inventory.limitations)

    _check_irq_managers()
    previous_masks = {mask.irq: mask for mask in previous.masks} if previous else {}
    if len(previous_masks) != (len(previous.masks) if previous else 0):
        raise CPUPoolError("Previous IRQ policy contains duplicate IRQs")
    # A reboot can renumber MSI IRQs; saved masks for IRQs that no longer exist are stale.
    previous_masks = {irq: mask for irq, mask in previous_masks.items() if irq in assignments}

    planned_masks = []
    entry_affinities = {}
    unsteerable = set()
    limitations = list(inventory.limitations)
    system_default = _online_default_irq_affinity()
    for irq, assignment in assignments.items():
        requested = assignment.requested
        affinity_path = _irq_affinity_path(irq, "smp_affinity_list")
        current = _read_irq_ids(affinity_path, str(affinity_path))
        entry_affinity = _format_ids(tuple(sorted(current)), f"IRQ {irq} affinity")
        entry_affinities[irq] = entry_affinity

        previous_mask = previous_masks.get(irq)
        if previous_mask is not None:
            _validate_irq_inventory(
                IRQInventory((assignment,), ()),
                (previous_mask,),
                check_requested=False,
            )
            previous_requested = _parse_ids(
                previous_mask.requested, f"previous IRQ {irq} affinity"
            )
            previous_original = _parse_ids(previous_mask.previous, f"previous IRQ {irq} affinity")
            # A reboot resets affinities to the system default or the original mask.
            if current not in (previous_requested, previous_original, system_default):
                raise CPUPoolError(f"IRQ {irq} affinity changed outside the CPU pool policy")
            original = previous_mask.previous
        else:
            original = entry_affinity
            requested_ids = _parse_ids(requested, f"requested IRQ {irq} affinity")
            if current == requested_ids:
                # The saved mask was lost, so the entry affinity is not the original.
                original = _format_ids(
                    tuple(sorted(system_default)), f"IRQ {irq} default affinity"
                )
            elif current not in (
                system_default,
                _irq_affinity_hint(irq),
            ) and not _irq_affinity_is_read_only(irq):
                try:
                    # Managed IRQs reject writes; writing the current value back is a no-op otherwise.
                    _write_irq_affinity(irq, entry_affinity)
                except CPUPoolError as exc:
                    if not _is_unsteerable_error(exc, irq):
                        raise
                    limitations.append(f"IRQ {irq} cannot be steered: {exc.__cause__}")
                    unsteerable.add(irq)
                else:
                    raise CPUPoolError(
                        f"IRQ {irq} has a custom affinity with no known owner; "
                        "refusing to overwrite it"
                    )
        requested_ids = _parse_ids(requested, f"requested IRQ {irq} affinity")
        already_applied = current == requested_ids
        deadline = None
        if already_applied:
            deadline = (
                previous_mask.settle_until
                if previous_mask is not None
                and previous_mask.applied
                and previous_mask.requested == requested
                else _settle_deadline()
            )
        planned_masks.append(
            IRQMask(
                irq,
                original,
                requested,
                already_applied,
                assignment.sources,
                deadline,
            )
        )

    masks = []
    changed = []
    expected_masks = tuple(planned_masks)
    for mask in planned_masks:
        if mask.applied or mask.irq in unsteerable:
            masks.append(mask)
            continue
        if _irq_affinity_is_read_only(mask.irq):
            limitations.append(f"IRQ {mask.irq} cannot be steered: affinity is read-only")
            masks.append(mask)
            continue
        try:
            _validate_irq_inventory(_irq_inventory(plan), expected_masks)
            _write_irq_affinity(mask.irq, mask.requested)
            changed.append(
                IRQMask(
                    mask.irq,
                    entry_affinities[mask.irq],
                    mask.requested,
                    True,
                    mask.sources,
                )
            )
            masks.append(
                IRQMask(
                    mask.irq,
                    mask.previous,
                    mask.requested,
                    True,
                    mask.sources,
                    _settle_deadline(),
                )
            )
        except CPUPoolError as exc:
            if _is_unsteerable_error(exc, mask.irq):
                limitations.append(f"IRQ {mask.irq} cannot be steered: {exc.__cause__}")
                masks.append(mask)
                continue
            rollback_errors = _rollback_irq_masks(plan, changed, expected_masks)
            suffix = f"; rollback failed: {'; '.join(rollback_errors)}" if rollback_errors else ""
            raise CPUPoolError(f"Cannot apply IRQ policy: {exc}{suffix}") from exc

    return IRQPolicyState(tuple(masks), tuple(dict.fromkeys(limitations)))


def verify_irq_policy(plan: cpu_planner.CPUPlan, state: IRQPolicyState) -> IRQPolicyState:
    """Verify requested and effective IRQ affinities, returning any limitations."""
    inventory = _irq_inventory(plan)
    if not inventory.assignments and not state.masks:
        return IRQPolicyState(
            (), tuple(dict.fromkeys((*state.limitations, *inventory.limitations)))
        )
    _validate_irq_inventory(inventory, state.masks)
    _check_irq_managers()

    limitations = list(state.limitations)
    limitations.extend(inventory.limitations)
    check = _check_irq_affinities(inventory.by_irq(), {mask.irq: mask for mask in state.masks})
    if check.errors:
        raise CPUPoolError("IRQ policy verification failed: " + "; ".join(check.errors))
    limitations.extend(check.warnings)
    return IRQPolicyState(state.masks, tuple(dict.fromkeys(limitations)))


def check_irq_policy(
    plan: cpu_planner.CPUPlan | MonitorPlan, irq_masks: tuple[IRQMask, ...] | None = None
) -> IRQPolicyCheck:
    """Check current IRQ affinities against a plan without requiring saved masks."""
    inventory = _irq_inventory(plan)
    if irq_masks is None and not isinstance(plan, cpu_planner.CPUPlan):
        irq_masks = plan.irq_masks
    if not inventory.assignments and not irq_masks:
        return IRQPolicyCheck((), inventory.limitations)
    _check_irq_managers()
    state_masks = {mask.irq: mask for mask in irq_masks} if irq_masks is not None else None
    if state_masks is None and inventory.assignments:
        return IRQPolicyCheck(("No saved IRQ inventory is available for comparison",), ())
    if state_masks is not None:
        try:
            _validate_irq_inventory(inventory, tuple(irq_masks or ()))
        except CPUPoolError as exc:
            return IRQPolicyCheck((str(exc),), ())
    check = _check_irq_affinities(inventory.by_irq(), state_masks)
    return IRQPolicyCheck(
        check.errors,
        tuple(dict.fromkeys((*inventory.limitations, *check.warnings))),
    )


def _check_irq_affinities(
    assignments: dict[int, IRQAssignment], state_masks: dict[int, IRQMask] | None = None
) -> IRQPolicyCheck:
    errors = []
    warnings = []
    for irq, assignment in sorted(assignments.items()):
        requested = assignment.requested
        mask = state_masks.get(irq) if state_masks is not None else None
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
            effective_value = effective_path.read_text().strip()
            effective_ids = (
                _parse_ids(effective_value, str(effective_path))
                if effective_value
                else frozenset()
            )
        except (OSError, CPUPoolError) as exc:
            errors.append(f"Cannot verify effective affinity for IRQ {irq}: {exc}")
        else:
            if not effective_ids:
                warnings.append(f"IRQ {irq} has no effective affinity; it may be inactive")
                continue
            requested_ids = _parse_ids(requested, f"requested IRQ {irq} affinity")
            if not effective_ids or not effective_ids <= requested_ids:
                observed = _format_ids(
                    tuple(sorted(effective_ids)), f"IRQ {irq} effective affinity"
                )
                if mask is not None and not mask.applied:
                    continue
                if mask is not None and mask.settle_until is not None:
                    try:
                        settle_until = datetime.fromisoformat(mask.settle_until)
                    except ValueError as exc:
                        raise CPUPoolError(
                            f"Invalid settling deadline for IRQ {irq}: {mask.settle_until!r}"
                        ) from exc
                    if settle_until.tzinfo is None:
                        raise CPUPoolError(
                            f"Invalid settling deadline for IRQ {irq}: {mask.settle_until!r}"
                        )
                    if datetime.now(timezone.utc) < settle_until.astimezone(timezone.utc):
                        warnings.append(
                            f"IRQ {irq} effective affinity {observed} falls outside requested "
                            f"affinity {requested}; migration may be pending"
                        )
                        continue
                errors.append(
                    f"IRQ {irq} effective affinity {observed} remains outside requested "
                    f"affinity {requested} after the settling period"
                )
    return IRQPolicyCheck(tuple(errors), tuple(warnings))


def _current_masks(inventory: IRQInventory, masks: tuple[IRQMask, ...]) -> tuple[IRQMask, ...]:
    """Drop saved masks for IRQs that no longer exist, for example after a reboot."""
    irqs = inventory.by_irq()
    return tuple(mask for mask in masks if mask.irq in irqs)


def _restricted(inventory: IRQInventory, masks: tuple[IRQMask, ...]) -> IRQInventory:
    irqs = {mask.irq for mask in masks}
    return IRQInventory(
        tuple(a for a in inventory.assignments if a.irq in irqs), inventory.limitations
    )


def restore_irq_policy(plan: cpu_planner.CPUPlan, state: IRQPolicyState) -> None:
    """Restore saved IRQ affinities without overwriting changes made by another owner."""
    if not state.masks:
        return
    inventory = _irq_inventory(plan)
    masks = _current_masks(inventory, state.masks)
    if not masks:
        return
    _validate_irq_inventory(_restricted(inventory, masks), masks)
    _check_irq_managers()
    system_default = _online_default_irq_affinity()
    errors = []
    for mask in reversed(masks):
        previous = _format_ids(
            tuple(sorted(_parse_ids(mask.previous, f"previous IRQ {mask.irq} affinity"))),
            f"previous IRQ {mask.irq} affinity",
        )
        requested = _format_ids(
            tuple(sorted(_parse_ids(mask.requested, f"requested IRQ {mask.irq} affinity"))),
            f"requested IRQ {mask.irq} affinity",
        )
        try:
            _validate_irq_inventory(_restricted(_irq_inventory(plan), masks), masks)
            current = _read_irq_ids(
                _irq_affinity_path(mask.irq, "smp_affinity_list"), f"IRQ {mask.irq} affinity"
            )
            if current in (
                _parse_ids(previous, f"previous IRQ {mask.irq} affinity"),
                system_default,
            ):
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
