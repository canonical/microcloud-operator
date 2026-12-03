# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Resolve configured device identities and NUMA locality."""

import os
import re
import stat
from dataclasses import replace
from pathlib import Path

from .models import CPUPlannerError, Device
from .sysfs import _number, _read


def _device_node(path: Path, name: str) -> Device:
    value = _read(path)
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
                return _device_node(node, name)
    raise CPUPlannerError(f"Cannot establish NUMA locality for device {name}")


def _osd_device_snapshot(name: str, sysfs_root: Path) -> tuple[Device, tuple[int, int, str]]:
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
    return replace(device, identity=identity), identity


def physical_network_devices(
    names: tuple[str, ...], *, sysfs_root: Path = Path("/sys")
) -> tuple[str, ...]:
    """Resolve configured interfaces to every physical lower interface."""
    devices: set[str] = set()
    visited: set[str] = set()
    visiting: set[str] = set()
    net_root = sysfs_root / "class/net"

    def visit(name: str) -> None:
        if not name or Path(name).name != name or name in (".", ".."):
            raise CPUPlannerError(f"Invalid network device name: {name!r}")
        if name in visiting:
            raise CPUPlannerError(f"Cycle in network device topology at {name}")
        if name in visited:
            return
        path = net_root / name
        try:
            resolved = path.resolve(strict=True)
            lower = sorted(entry for entry in path.iterdir() if entry.name.startswith("lower_"))
            for entry in lower:
                lower_name = entry.name.removeprefix("lower_")
                if entry.resolve(strict=True) != (net_root / lower_name).resolve(strict=True):
                    raise CPUPlannerError(f"Invalid lower device link for {name}: {entry.name}")
            has_device = (path / "device").resolve(strict=True) if not lower else None
        except OSError as exc:
            raise CPUPlannerError(f"Cannot resolve network device {name}: {exc}") from exc
        if not resolved.is_relative_to((sysfs_root / "devices").resolve()):
            raise CPUPlannerError(f"Invalid sysfs topology for network device {name}")
        visiting.add(name)
        if lower:
            for entry in lower:
                visit(entry.name.removeprefix("lower_"))
        elif has_device is not None:
            if not has_device.is_relative_to((sysfs_root / "devices").resolve()):
                raise CPUPlannerError(f"Invalid sysfs device for network interface {name}")
            devices.add(name)
        visiting.remove(name)
        visited.add(name)

    for name in names:
        visit(name)
    return tuple(sorted(devices))


def _ovn_device_snapshot(name: str, sysfs_root: Path) -> tuple[Device, tuple[int, str, str]]:
    if not name or Path(name).name != name or name in (".", ".."):
        raise CPUPlannerError(f"Invalid network device name: {name!r}")
    netdev = sysfs_root / "class/net" / name
    device = netdev / "device"
    try:
        netdev_path = str(netdev.resolve(strict=True))
        device_path = str(device.resolve(strict=True))
    except OSError as exc:
        raise CPUPlannerError(f"Cannot resolve sysfs topology for device {name}: {exc}") from exc
    ifindex = _number(netdev / "ifindex")
    if ifindex == 0:
        raise CPUPlannerError(
            f"Cannot establish interface identity for device {name}: ifindex is zero"
        )
    if (device / "numa_node").exists():
        locality = _device_node(device / "numa_node", name)
    else:
        locality = _device_ancestor_node(device, sysfs_root, name)
    identity = (ifindex, netdev_path, device_path)
    return replace(locality, identity=identity), identity
