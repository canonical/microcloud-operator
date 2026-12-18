# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Block devices the charm is about to encrypt: stable paths and safety checks.

Every check here is read-only. The charm runs them on every device before it
erases anything, whatever "storage-wipe" says.
"""

import json
import logging
import os
import stat
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

SYS = Path("/sys")
PROC = Path("/proc")
BY_ID = Path("/dev/disk/by-id")

WIPE_SIZE = 4 * 1024 * 1024


def _stat(path: str) -> os.stat_result:
    return os.stat(path)


class DeviceError(Exception):
    """Raised when a device cannot be read or written."""


def stable_path(path: str) -> str:
    """Return a /dev/disk/by-id link to ``path``, preferring "wwn-" links.

    Falls back to ``path`` when no link points at it.
    """
    target = os.path.realpath(path)
    try:
        links = sorted(BY_ID.iterdir())
    except OSError:
        links = []
    matches = [link for link in links if os.path.realpath(link) == target]
    if not matches:
        logger.warning("No /dev/disk/by-id link for %s; using the kernel path", path)
        return path
    matches.sort(key=lambda link: (not link.name.startswith("wwn-"), link.name))
    return str(matches[0])


def _block_name(path: str) -> str:
    """Return the kernel name of the block device at ``path``, such as "sdb"."""
    return os.path.basename(os.path.realpath(path))


def _major_minor(path: str) -> str:
    rdev = _stat(path).st_rdev
    return f"{os.major(rdev)}:{os.minor(rdev)}"


def _holder_names(name: str) -> list[str]:
    """Return the device-mapper names, or kernel names, of what holds ``name``."""
    holders = []
    try:
        entries = sorted((SYS / "class/block" / name / "holders").iterdir())
    except OSError:
        return []
    for entry in entries:
        try:
            holders.append((SYS / "class/block" / entry.name / "dm/name").read_text().strip())
        except OSError:
            holders.append(entry.name)
    return holders


def _disks_under(name: str) -> set[str]:
    """Return the whole disks that block device ``name`` sits on.

    Follows device-mapper slaves down, and partitions up to their disk.
    """
    base = SYS / "class/block" / name
    try:
        slaves = sorted(path.name for path in (base / "slaves").iterdir())
    except OSError:
        slaves = []
    if slaves:
        return set().union(*(_disks_under(slave) for slave in slaves))
    if (base / "partition").exists():
        return {base.resolve().parent.name}
    return {name}


def _root_disks() -> set[str]:
    """Return the whole disks that hold the root filesystem."""
    for line in (PROC / "self/mountinfo").read_text().splitlines():
        fields = line.split()
        if len(fields) > 4 and fields[4] == "/":
            try:
                name = (SYS / "dev/block" / fields[2]).resolve().name
            except OSError:
                return set()
            return _disks_under(name)
    return set()


def _partitions(name: str) -> list[str]:
    """Return the kernel names of the partitions on block device ``name``."""
    try:
        entries = sorted((SYS / "class/block" / name).iterdir())
    except OSError:
        return []
    return [entry.name for entry in entries if (entry / "partition").exists()]


def _sys_major_minor(name: str) -> str:
    try:
        return (SYS / "class/block" / name / "dev").read_text().strip()
    except OSError:
        return ""


def precheck_use(path: str, own_holder: str | None = None) -> str | None:
    """Return why ``path`` must not be encrypted, or None.

    It must be a block device that is not mounted, not swap, not held by
    anything but ``own_holder`` (its own LUKS mapper), and not the whole disk
    that holds the root filesystem. A spare partition on that disk is fine.
    A whole disk is also refused when one of its partitions is in use, since
    encrypting the disk erases them.
    """
    try:
        if not stat.S_ISBLK(_stat(path).st_mode):
            return f"Cannot encrypt {path}: not a block device"
        device = _major_minor(path)
    except OSError as exc:
        return f"Cannot encrypt {path}: {exc.strerror or exc}"

    name = _block_name(path)
    # The device itself, then each of its partitions.
    targets = [(name, device, os.path.realpath(path), "")]
    for part in _partitions(name):
        targets.append((part, _sys_major_minor(part), f"/dev/{part}", f" (partition {part})"))

    mountinfo = (PROC / "self/mountinfo").read_text().splitlines()
    swaps = [line.split()[0] for line in (PROC / "swaps").read_text().splitlines()[1:] if line]
    for target, number, node, where in targets:
        for line in mountinfo:
            fields = line.split()
            if number and len(fields) > 4 and fields[2] == number:
                return f"Cannot encrypt {path}: mounted on {fields[4]}{where}"

        if any(os.path.realpath(swap) == node for swap in swaps):
            return f"Cannot encrypt {path}: used as swap{where}"

        holders = [holder for holder in _holder_names(target) if holder != own_holder]
        if holders:
            return f"Cannot encrypt {path}: in use by {', '.join(holders)}{where}"

    if name in _root_disks():
        return f"Cannot encrypt {path}: holds the root filesystem"
    return None


def signatures(path: str) -> list[str]:
    """Return the types of the signatures on ``path``, such as "gpt" or "zfs_member"."""
    try:
        out = subprocess.run(
            ["wipefs", "--no-act", "--json", path],
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise DeviceError(f"wipefs {path}: {exc.stderr.strip()}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceError(f"wipefs {path}: {exc}") from exc
    try:
        found = json.loads(out).get("signatures", []) if out.strip() else []
    except ValueError as exc:
        raise DeviceError(f"wipefs {path}: output is not JSON") from exc
    return sorted({str(entry.get("type", "unknown")) for entry in found})


def zero_head_and_tail(path: str, size: int = WIPE_SIZE) -> None:
    """Zero the first and last ``size`` bytes of ``path``.

    That removes the partition tables, ZFS labels and other signatures that
    sit at either end of a device.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC)
        try:
            end = os.lseek(fd, 0, os.SEEK_END)
            zeros = bytes(min(size, end))
            for offset in sorted({0, max(0, end - len(zeros))}):
                os.pwrite(fd, zeros, offset)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise DeviceError(f"Cannot wipe {path}: {exc.strerror or exc}") from exc
