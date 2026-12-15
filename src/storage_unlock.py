# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Install and drive the storage unlock service.

The service (unlock_service.py) opens the unit's encrypted Ceph disks and
loads the key of its local pool at boot. The charm copies it, with the
modules it imports, out of the charm directory, so that a charm upgrade or
removal never breaks a boot. The manifest lists the LUKS UUIDs the service
opens and whether the unit has an encrypted local pool.
"""

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

import luks
import vault
import zfs

logger = logging.getLogger(__name__)

SERVICE = "microcloud-storage-unlock.service"
LIB_DIR = Path("/usr/lib/microcloud-storage-unlock")
UNIT_FILE = Path("/etc/systemd/system") / SERVICE

# Installed name: source file in the charm's src directory.
FILES = {
    "unlock.py": "unlock_service.py",
    "vault_client.py": "vault_client.py",
    "luks.py": "luks.py",
    "zfs.py": "zfs.py",
}

UNIT = f"""\
# Written by the MicroCloud charm. Changes are overwritten.
[Unit]
Description=Open MicroCloud encrypted storage with keys from Vault
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -E -s {LIB_DIR}/unlock.py
LimitCORE=0
LimitMEMLOCK=infinity
MemorySwapMax=0

[Install]
WantedBy=multi-user.target snap.lxd.daemon.service
"""


class StorageUnlockError(Exception):
    """Raised when the unlock service cannot be installed or started."""


def _write(path: Path, content: str) -> bool:
    """Replace ``path`` with ``content``, readable by all. True if it changed."""
    try:
        if path.read_text() == content:
            return False
    except OSError:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(content)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise StorageUnlockError(f"Cannot write {path}: {exc}") from exc
    return True


def _systemctl(*args: str) -> None:
    try:
        subprocess.run(["systemctl", *args], capture_output=True, check=True, timeout=60)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        raise StorageUnlockError(f"systemctl {' '.join(args)}: {detail}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise StorageUnlockError(f"systemctl {' '.join(args)}: {exc}") from exc


def install(src_dir: Path = Path(__file__).parent) -> None:
    """Install the service and enable it at boot. Does not start it."""
    changed = False
    for name, source in FILES.items():
        try:
            content = (src_dir / source).read_text()
        except OSError as exc:
            raise StorageUnlockError(f"Cannot read {source}: {exc}") from exc
        changed = _write(LIB_DIR / name, content) or changed
    if _write(UNIT_FILE, UNIT) or changed:
        _systemctl("daemon-reload")
    # Every time: a hook that failed after writing the files left it disabled.
    _systemctl("enable", SERVICE)


def start() -> None:
    """Start the service without waiting for it to finish."""
    _systemctl("start", "--no-block", SERVICE)


def _manifest_file() -> Path:
    return vault.CONFIG_DIR / "manifest.json"


def write_manifest(uuids: list[str], local: bool = False) -> bool:
    """Record the LUKS UUIDs the service opens, and the local pool. True if they changed."""
    content = json.dumps({"luks": sorted(uuids), "local": local}, indent=2) + "\n"
    try:
        return vault.write_private(_manifest_file(), content)
    except vault.VaultConfigError as exc:
        raise StorageUnlockError(str(exc)) from exc


def _manifest() -> dict:
    try:
        manifest = json.loads(_manifest_file().read_text())
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def has_manifest() -> bool:
    """Return whether this unit enrolled any storage with the unlock service."""
    return _manifest_file().exists()


def enrolled() -> list[str]:
    """Return the LUKS UUIDs in the manifest."""
    return list(_manifest().get("luks", []))


def local_locked() -> bool:
    """Return whether the enrolled local pool is imported with its key not loaded."""
    if not _manifest().get("local"):
        return False
    try:
        return zfs.pool_exists() and zfs.key_unavailable()
    except zfs.ZFSError as exc:
        logger.warning("Cannot read the key status of zpool %s: %s", zfs.POOL, exc)
        return False


def locked() -> list[str]:
    """Return what the service still has to open: LUKS UUIDs, and the local pool."""
    closed = [uuid for uuid in enrolled() if not luks.is_open(uuid)]
    return closed + ([zfs.POOL] if local_locked() else [])
