# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Open this host's encrypted Ceph disks at boot with their keys from Vault.

The charm installs this script as /usr/lib/microcloud-storage-unlock/unlock.py
next to vault_client.py and luks.py, and runs it from a systemd unit. It uses
the Python standard library only.

It reads its settings and the manifest of enrolled disks again on every
attempt, so a new secret ID, CA or Vault URL reaches a service that is
already retrying. It only ever reads keys: a new key could not open a disk
that already has a header. It retries with backoff until every disk in the
manifest is open, then exits. Nothing waits for it, so a Vault outage never
holds up the boot. MicroCeph tries each OSD once when it starts and does not
retry one whose disk is still closed, so the service restarts the OSDs after
it opens a disk.
"""

import json
import logging
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import luks
import vault_client

logger = logging.getLogger("microcloud-storage-unlock")

CONFIG_DIR = Path("/var/lib/microcloud/storage-unlock")
BACKOFF_START = 5
BACKOFF_MAX = 300
OSD_SERVICE = "snap.microceph.osd.service"


def unlock_once(
    client_factory: Callable[[str, str], vault_client.VaultClient] = vault_client.VaultClient,
    opened: list[str] | None = None,
) -> list[str]:
    """Open every closed disk in the manifest. Returns why each one still is.

    Adds the UUID of each disk it opens to ``opened``.
    """
    config = json.loads((CONFIG_DIR / "config.json").read_text())
    manifest = json.loads((CONFIG_DIR / "manifest.json").read_text())
    closed = [uuid for uuid in manifest.get("luks", []) if not luks.is_open(uuid)]
    if not closed:
        return []

    client = client_factory(config["vault_url"], (CONFIG_DIR / "vault-ca.pem").read_text())
    client.login(config["role_id"], config["secret_id"])

    failures = []
    for uuid in closed:
        path = f"{config['unit']}/luks/{uuid}"
        try:
            key = client.read_key(config["mount"], path, luks.KEY_SIZE)
            try:
                luks.open_device(luks.device_path(uuid), uuid, key)
            finally:
                del key
        except vault_client.VaultError as exc:
            if exc.status == 404:
                failures.append(f"key {config['mount']}/{path} missing from Vault")
            else:
                failures.append(str(exc))
        except luks.LUKSError as exc:
            failures.append(f"{uuid}: {exc}")
        else:
            logger.info("Opened %s", luks.mapper_name(uuid))
            if opened is not None:
                opened.append(uuid)
    return failures


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], check=check, capture_output=True, text=True)


def restart_osds() -> None:
    """Restart this host's OSDs if MicroCeph runs them, so they find their opened disks.

    The service has usually given up by now, hit its start limit or failed,
    so it is reset and restarted rather than only restarted when running.
    Hosts without MicroCeph OSDs have the service disabled or missing.
    """
    if _systemctl("is-enabled", "--quiet", OSD_SERVICE, check=False).returncode != 0:
        return
    _systemctl("reset-failed", OSD_SERVICE, check=False)
    _systemctl("restart", OSD_SERVICE)


def run(
    sleep: Callable[[float], None] = time.sleep,
    restart: Callable[[], None] = restart_osds,
) -> int:
    """Retry until every disk in the manifest is open and the OSDs have been restarted."""
    delay = BACKOFF_START
    restart_pending = False
    while True:
        opened: list[str] = []
        try:
            failures = unlock_once(opened=opened)
        except (OSError, ValueError, KeyError, vault_client.VaultError) as exc:
            failures = [f"{type(exc).__name__}: {exc}"]
        # The disks stay open, so a failed restart is retried on its own.
        restart_pending = restart_pending or bool(opened)
        if restart_pending:
            try:
                restart()
            except (OSError, subprocess.CalledProcessError) as exc:
                detail = getattr(exc, "stderr", None) or exc
                failures.append(f"restarting {OSD_SERVICE} failed: {detail}")
            else:
                restart_pending = False
                logger.info("Restarted %s", OSD_SERVICE)
        if not failures:
            logger.info("All encrypted disks are open")
            return 0
        for failure in failures:
            logger.warning("%s; retrying in %ss", failure, delay)
        sleep(delay)
        delay = min(delay * 2, BACKOFF_MAX)


def main() -> int:
    """Run the service."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        luks.protect_memory()
    except OSError as exc:
        logger.warning("Cannot lock memory: %s", exc)
    return run()


if __name__ == "__main__":
    sys.exit(main())
