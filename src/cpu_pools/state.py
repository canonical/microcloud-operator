# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Persist and validate CPU pool monitor state."""

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import planner as cpu_planner
from .common import CPUPoolError, _parse_ids
from .irq import IRQMask, IRQPolicyState


@dataclass(frozen=True)
class MonitorTopology:
    """The device topology needed to verify the persisted CPU plan."""

    osd_devices: tuple[cpu_planner.Device, ...]
    ovn_devices: tuple[cpu_planner.Device, ...]
    network_devices: tuple[cpu_planner.Device, ...]


@dataclass(frozen=True)
class MonitorPlan:
    """The subset of a CPU plan required by the host monitor."""

    profile_name: str
    profile_version: int
    topology: MonitorTopology
    pools: tuple[cpu_planner.CPUPool, ...]
    irq_masks: tuple[IRQMask, ...] | None = None


def monitor_plan_data(
    plan: cpu_planner.CPUPlan, irq_state: IRQPolicyState | None = None
) -> dict[str, object]:
    """Return the versioned, JSON-compatible plan data needed by the monitor."""
    data: dict[str, object] = {
        "schema_version": 2,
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
        "network_devices": [
            {"name": device.name, "numa_node": device.numa_node}
            for device in plan.topology.network_devices
        ],
    }
    if irq_state is not None:
        data["irq_masks"] = [
            {**asdict(mask), "sources": list(mask.sources)} for mask in irq_state.masks
        ]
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
            or not isinstance(item.get("sources"), list)
            or any(not isinstance(source, str) or not source for source in item["sources"])
            or (
                "settle_until" in item
                and item["settle_until"] is not None
                and not isinstance(item["settle_until"], str)
            )
        ):
            raise CPUPoolError("Invalid IRQ mask in monitored CPU plan")
        settle_until = item.get("settle_until")
        if settle_until is not None:
            try:
                deadline = datetime.fromisoformat(settle_until)
            except ValueError as exc:
                raise CPUPoolError(
                    f"Invalid settling deadline for IRQ {item['irq']}: {settle_until!r}"
                ) from exc
            if deadline.tzinfo is None:
                raise CPUPoolError(
                    f"Invalid settling deadline for IRQ {item['irq']}: {settle_until!r}"
                )
        _parse_ids(item["previous"], f"previous IRQ {item['irq']} affinity")
        _parse_ids(item["requested"], f"requested IRQ {item['irq']} affinity")
        if len(set(item["sources"])) != len(item["sources"]):
            raise CPUPoolError(f"Duplicate controller sources for IRQ {item['irq']}")
        masks.append(
            IRQMask(
                item["irq"],
                item["previous"],
                item["requested"],
                item["applied"],
                tuple(item["sources"]),
                settle_until,
            )
        )
    if len({mask.irq for mask in masks}) != len(masks):
        raise CPUPoolError("Duplicate IRQ masks in monitored CPU plan")
    return tuple(masks)


def monitor_plan_from_data(data: object) -> MonitorPlan:
    """Validate persisted monitor data and return its minimal plan representation."""
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 2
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
            _monitor_devices(data.get("network_devices"), "network IRQ devices"),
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
