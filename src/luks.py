# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""LUKS2 on Ceph OSD disks, with keys passed to cryptsetup on stdin.

It uses the Python standard library only, because the storage unlock service
runs it at boot with the host's python3, outside the charm's virtualenv.

Each disk's mapper is named after its LUKS UUID, "crypt-<uuid>", so the name
survives device renames. The key is random, so the header uses a cheap
PBKDF: stretching a 128-byte random key adds nothing.
"""

import ctypes
import resource
import subprocess
from pathlib import Path

KEY_SIZE = 128
MAPPER_DIR = Path("/dev/mapper")
BY_UUID = Path("/dev/disk/by-uuid")

_MCL_CURRENT = 1
_MCL_FUTURE = 2


class LUKSError(Exception):
    """Raised when cryptsetup fails."""


def mapper_name(uuid: str) -> str:
    """Return the device-mapper name for the LUKS volume ``uuid``."""
    return f"crypt-{uuid}"


def mapper_path(uuid: str) -> str:
    """Return the path of the opened LUKS volume ``uuid``."""
    return str(MAPPER_DIR / mapper_name(uuid))


def device_path(uuid: str) -> str:
    """Return the udev path of the device that holds the LUKS header ``uuid``."""
    return str(BY_UUID / uuid)


def _cryptsetup(*args: str, key: bytes | None = None) -> str:
    command = ["cryptsetup", *args]
    try:
        # input= writes the key and closes stdin, so cryptsetup reads exactly
        # these bytes and never waits on an open pipe.
        return subprocess.run(
            command,
            input=key if key is not None else b"",
            capture_output=True,
            check=True,
            timeout=300,
        ).stdout.decode()
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip() or f"exit status {exc.returncode}"
        raise LUKSError(f"cryptsetup {args[0]}: {detail}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LUKSError(f"cryptsetup {args[0]}: {exc}") from exc


def _check_key(key: bytes) -> None:
    if len(key) != KEY_SIZE:
        raise LUKSError(f"LUKS key is {len(key)} bytes, not {KEY_SIZE}")


def luks_uuid(device: str) -> str | None:
    """Return the UUID of the LUKS header on ``device``, or None if it has none."""
    try:
        subprocess.run(
            ["cryptsetup", "isLuks", device], capture_output=True, check=True, timeout=60
        )
    except subprocess.CalledProcessError:
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        raise LUKSError(f"cryptsetup isLuks: {exc}") from exc
    return _cryptsetup("luksUUID", device).strip() or None


def is_open(uuid: str) -> bool:
    """Return whether the LUKS volume ``uuid`` is open."""
    return (MAPPER_DIR / mapper_name(uuid)).exists()


def format_device(device: str, uuid: str, key: bytes) -> None:
    """Write a LUKS2 header with ``uuid`` to ``device``, protected by ``key``."""
    _check_key(key)
    _cryptsetup(
        "luksFormat",
        "--batch-mode",
        "--type",
        "luks2",
        "--uuid",
        uuid,
        "--sector-size",
        "4096",
        "--pbkdf",
        "pbkdf2",
        "--pbkdf-force-iterations",
        "1000",
        "--key-file",
        "-",
        device,
        key=key,
    )


def open_device(device: str, uuid: str, key: bytes) -> None:
    """Open ``device`` as the mapper of ``uuid``, passing discards to the disk."""
    _check_key(key)
    _cryptsetup(
        "open",
        "--type",
        "luks2",
        "--allow-discards",
        "--perf-no_read_workqueue",
        "--perf-no_write_workqueue",
        "--key-file",
        "-",
        device,
        mapper_name(uuid),
        key=key,
    )


def erase(device: str) -> None:
    """Destroy the LUKS header and keyslots on ``device``, and its signatures."""
    _cryptsetup("erase", "--batch-mode", device)
    try:
        subprocess.run(["wipefs", "--all", device], capture_output=True, check=True, timeout=60)
    except subprocess.CalledProcessError as exc:
        raise LUKSError(f"wipefs {device}: {exc.stderr.decode(errors='replace').strip()}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LUKSError(f"wipefs {device}: {exc}") from exc


def protect_memory() -> None:
    """Keep keys out of core dumps and swap for the rest of this process."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.mlockall(_MCL_CURRENT | _MCL_FUTURE) != 0:
        raise OSError(ctypes.get_errno(), "mlockall failed")
