# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Run the LXD snap's ZFS tools on the encrypted "local" pool.

The host never installs zfsutils-linux, whose udev rules would act on every
zvol and vdev, LXD's included. Instead every command runs the tools the LXD
snap bundles for the loaded kernel module, inside LXD's mount namespace, as
the snap's own setup-zfs does. That namespace exists once LXD has run since
boot.

The key is 32 raw bytes on stdin ("keyformat=raw", "keylocation=prompt"),
so it never touches a filesystem. It uses the Python standard library only,
because the storage unlock service runs it at boot.
"""

import os
import subprocess
import sysconfig
from pathlib import Path

POOL = "local"
KEY_SIZE = 32

SNAP_DIR = Path("/snap/lxd/current")
MOUNT_NS = Path("/run/snapd/ns/lxd.mnt")
MODULE_VERSION = Path("/sys/module/zfs/version")
SYS_BLOCK = Path("/sys/class/block")


class ZFSError(Exception):
    """Raised when a ZFS command cannot run or fails."""


def tools_dir() -> Path:
    """Return the LXD snap's ZFS tools for the loaded kernel module."""
    try:
        version = ".".join(MODULE_VERSION.read_text().strip().split(".")[:2])
    except OSError as exc:
        raise ZFSError(f"ZFS kernel module not loaded: {exc}") from exc
    path = SNAP_DIR / f"zfs-{version}"
    if not (path / "bin").is_dir():
        raise ZFSError(f"LXD snap has no ZFS tools for kernel module {version}")
    return path


def _env(tools: Path) -> dict[str, str]:
    """Return the environment the snap's daemon.start and setup-zfs give LXD."""
    arch = sysconfig.get_config_var("MULTIARCH") or ""
    libs = [tools / "lib", SNAP_DIR / "lib", SNAP_DIR / "lib" / arch]
    path = [tools / "bin", SNAP_DIR / "bin", Path("/run/bin")]
    return {
        **os.environ,
        "LD_LIBRARY_PATH": ":".join(str(p) for p in libs),
        "PATH": ":".join([*(str(p) for p in path), os.environ.get("PATH", "")]),
    }


def _run(tool: str, *args: str, key: bytes | None = None) -> str:
    tools = tools_dir()
    command = ["nsenter", f"--mount={MOUNT_NS}", "--", tool, *args]
    try:
        # input= writes the key and closes stdin, so the tool reads exactly
        # these bytes and never waits on an open pipe.
        return subprocess.run(
            command,
            input=key if key is not None else b"",
            env=_env(tools),
            capture_output=True,
            check=True,
            timeout=300,
        ).stdout.decode()
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip() or f"exit status {exc.returncode}"
        raise ZFSError(f"{tool} {args[0]}: {detail}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ZFSError(f"{tool} {args[0]}: {exc}") from exc


def _check_key(key: bytes) -> None:
    if len(key) != KEY_SIZE:
        raise ZFSError(f"ZFS key is {len(key)} bytes, not {KEY_SIZE}")


def pool_exists() -> bool:
    """Return whether the pool is imported."""
    try:
        _run("zpool", "list", "-H", "-o", "name", POOL)
    except ZFSError as exc:
        if "no such pool" in str(exc):
            return False
        raise
    return True


def import_from(device: str) -> bool:
    """Import the pool from ``device`` without mounting it. Returns whether it was there.

    Nothing imports it at boot before LXD adopts it, so a unit that restarts
    between creating the pool and joining finds it exported.
    """
    try:
        _run("zpool", "import", "-N", "-d", device, POOL)
    except ZFSError as exc:
        if "no such pool" in str(exc):
            return False
        raise
    return True


def _get(prop: str) -> str:
    return _run("zfs", "get", "-H", "-o", "value", prop, POOL).strip()


def is_encrypted() -> bool:
    """Return whether the pool's root dataset is encrypted."""
    return _get("encryption") not in ("", "off", "-")


def key_unavailable() -> bool:
    """Return whether the pool is imported with its key not loaded."""
    return _get("keystatus") == "unavailable"


def _covers(vdev: str, device: str) -> bool:
    """Return whether ``vdev`` is ``device`` or a partition that zpool made on it."""
    vdev_name = os.path.basename(os.path.realpath(vdev))
    device_name = os.path.basename(os.path.realpath(device))
    return vdev_name == device_name or (SYS_BLOCK / device_name / vdev_name).exists()


def on_device(device: str) -> bool:
    """Return whether the pool's only vdev is ``device``."""
    vdevs = [
        field
        for line in _run("zpool", "list", "-v", "-H", "-P", POOL).splitlines()
        for field in line.split("\t")
        if field.startswith("/dev/")
    ]
    return len(vdevs) == 1 and _covers(vdevs[0], device)


def create(device: str, key: bytes) -> None:
    """Create the pool on ``device``, encrypted with ``key``, as LXD would create it."""
    _check_key(key)
    _run(
        "zpool",
        "create",
        "-m",
        "none",
        "-O",
        "compression=on",
        "-O",
        "encryption=aes-256-gcm",
        "-O",
        "keyformat=raw",
        "-O",
        "keylocation=prompt",
        POOL,
        device,
        key=key,
    )
    _run("zpool", "set", "autotrim=on", POOL)


def destroy() -> None:
    """Destroy the pool and everything in it."""
    _run("zpool", "destroy", "-f", POOL)


def load_key(key: bytes) -> None:
    """Load ``key`` for the pool's encryption root."""
    _check_key(key)
    _run("zfs", "load-key", "-L", "prompt", POOL, key=key)
