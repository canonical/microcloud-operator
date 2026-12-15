# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Resolve configured device identities and NUMA locality."""

import os
import re
import stat
from dataclasses import replace
from pathlib import Path

from .models import CPUPlannerError, Device
from .sysfs import _number, _read, _read_ids


def _device_node(path: Path, name: str, sysfs_root: Path) -> Device:
    value = _read(path)
    if value == "-1":
        # Firmware without locality data: unambiguous only with a single memory node.
        nodes = _read_ids(sysfs_root / "devices/system/node/online")
        if len(nodes) == 1:
            return Device(name, next(iter(nodes)))
        raise CPUPlannerError(f"Cannot establish NUMA locality for device {name}: no locality")
    if not re.fullmatch(r"[0-9]+", value):
        raise CPUPlannerError(f"Cannot establish NUMA locality for device {name}: {value!r}")
    return Device(name, int(value))


def _device_ancestor_node(device: Path, sysfs_root: Path, name: str) -> Device:
    try:
        device = device.resolve(strict=True)
        root = (sysfs_root / "devices").resolve(strict=True)
    except OSError as exc:
        raise CPUPlannerError(f"Cannot resolve sysfs topology for device {name}: {exc}") from exc
    if not device.is_relative_to(root):
        raise CPUPlannerError(f"Invalid sysfs topology for device {name}")
    for parent in (device, *device.parents):
        if not parent.is_relative_to(root):
            break
        for node in (parent / "device/numa_node", parent / "numa_node"):
            if node.exists():
                return _device_node(node, name, sysfs_root)
    raise CPUPlannerError(f"Cannot establish NUMA locality for device {name}")


def _osd_device_snapshot(name: str, sysfs_root: Path) -> Device:
    try:
        info = os.stat(name)
    except OSError as exc:
        raise CPUPlannerError(f"Cannot inspect OSD device {name}: {exc}") from exc
    if not stat.S_ISBLK(info.st_mode):
        raise CPUPlannerError(f"OSD device {name} is not a block device")
    major, minor = os.major(info.st_rdev), os.minor(info.st_rdev)
    link = sysfs_root / "dev/block" / f"{major}:{minor}"
    device = _device_ancestor_node(link, sysfs_root, name)
    try:
        identity_path = str(link.resolve(strict=True))
    except OSError as exc:
        raise CPUPlannerError(f"Cannot resolve sysfs topology for device {name}: {exc}") from exc
    identity = (major, minor, identity_path)
    return replace(device, identity=identity)


def _lower_names(netdev: Path) -> list[str]:
    names = [entry.name[len("lower_") :] for entry in netdev.glob("lower_*")]
    bridge_ports = netdev / "brif"
    if bridge_ports.is_dir():
        names.extend(entry.name for entry in bridge_ports.iterdir())
    return sorted(names)


def _ovn_locality(
    name: str, sysfs_root: Path, seen: frozenset[str]
) -> tuple[Device, tuple[str, ...]]:
    """Resolve an interface's node and backing device paths, following bonds, VLANs and bridges."""
    if not name or Path(name).name != name or name in (".", ".."):
        raise CPUPlannerError(f"Invalid network device name: {name!r}")
    netdev = sysfs_root / "class/net" / name
    try:
        netdev.resolve(strict=True)
    except OSError as exc:
        raise CPUPlannerError(f"Cannot resolve sysfs topology for device {name}: {exc}") from exc
    device = netdev / "device"
    if device.exists():
        try:
            device_path = str(device.resolve(strict=True))
        except OSError as exc:
            raise CPUPlannerError(
                f"Cannot resolve sysfs topology for device {name}: {exc}"
            ) from exc
        if (device / "numa_node").exists():
            locality = _device_node(device / "numa_node", name, sysfs_root)
        else:
            locality = _device_ancestor_node(device, sysfs_root, name)
        return locality, (device_path,)
    lowers = _lower_names(netdev)
    if not lowers or name in seen:
        raise CPUPlannerError(
            f"Cannot resolve sysfs topology for device {name}: no backing device"
        )
    nodes: set[int] = set()
    paths: list[str] = []
    for lower in lowers:
        lower_device, lower_paths = _ovn_locality(lower, sysfs_root, seen | {name})
        nodes.add(lower_device.numa_node)
        paths.extend(lower_paths)
    if len(nodes) != 1:
        raise CPUPlannerError(
            f"Cannot establish NUMA locality for device {name}: "
            f"lower devices are on NUMA nodes {sorted(nodes)}"
        )
    return Device(name, nodes.pop()), tuple(sorted(set(paths)))


def _ovn_device_snapshot(name: str, sysfs_root: Path) -> Device:
    if not name or Path(name).name != name or name in (".", ".."):
        raise CPUPlannerError(f"Invalid network device name: {name!r}")
    netdev = sysfs_root / "class/net" / name
    try:
        netdev_path = str(netdev.resolve(strict=True))
    except OSError as exc:
        raise CPUPlannerError(f"Cannot resolve sysfs topology for device {name}: {exc}") from exc
    ifindex = _number(netdev / "ifindex")
    locality, device_paths = _ovn_locality(name, sysfs_root, frozenset())
    if ifindex == 0:
        raise CPUPlannerError(
            f"Cannot establish interface identity for device {name}: ifindex is zero"
        )
    identity = (ifindex, netdev_path, *device_paths)
    return replace(locality, identity=identity)
