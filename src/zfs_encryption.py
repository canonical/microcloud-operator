# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Encrypt this unit's local storage with ZFS native encryption, its key in Vault.

The charm creates the "local" zpool itself, with the key on stdin, and
MicroCloud passes the pool's name to LXD, which adopts it. Like the Ceph
disks, the device and Vault are the source of truth: a pass that finds the
pool on the device, with its key in this unit's part of the mount, keeps it.
A pool whose key is not in the mount is foreign, and is only destroyed with
"storage-wipe".

The key is stored in Vault before the pool is created, so a failed hook can
leave an unused key in Vault but never a pool that no stored key opens.
"""

from dataclasses import dataclass

import devices
import vault_client
import zfs

# The LXD API extension that adopts an encrypted pool and waits for its key.
EXTENSION = "storage_zfs_encryption"


def key_path(unit: str) -> str:
    """Return where the key of the unit's local pool lives in the mount."""
    return f"{unit}/zfs/{zfs.POOL}"


@dataclass(frozen=True)
class Plan:
    """What enrollment does with the local device, decided before anything is erased."""

    device: str
    keep: bool
    destroy: bool


def check(
    device: str,
    client: vault_client.VaultClient,
    mount: str,
    unit: str,
    *,
    wipe: bool,
) -> tuple[Plan | None, str | None]:
    """Check ``device`` without changing it, apart from importing its own pool.

    Returns (plan, problem).
    """
    try:
        exists = zfs.pool_exists()
        found = [] if exists else devices.signatures(device)
        # A restart before the unit joined leaves the pool exported.
        if not exists and "zfs_member" in found:
            exists = zfs.import_from(device)
        if exists and not zfs.on_device(device):
            return (
                None,
                f"Cannot encrypt {device}: zpool {zfs.POOL} already exists on another device",
            )
        if exists:
            keyed = zfs.is_encrypted() and client.kv_read(mount, key_path(unit)) is not None
            if keyed:
                return Plan(device, keep=True, destroy=False), None
            if not wipe:
                return None, (
                    f"Cannot encrypt {device}: zpool {zfs.POOL} is not managed by this "
                    "Vault mount; set storage-wipe=true to destroy it"
                )
            return Plan(device, keep=False, destroy=True), None

        problem = devices.precheck_use(device)
        if problem:
            return None, problem
        if not wipe and found:
            return None, (
                f"Cannot encrypt {device}: device has a {found[0]} signature; "
                "set storage-wipe=true to overwrite it"
            )
    except vault_client.VaultError as exc:
        return None, f"Cannot reach Vault: {exc}"
    except (zfs.ZFSError, devices.DeviceError) as exc:
        return None, f"Cannot encrypt local storage: {exc}"
    return Plan(device, keep=False, destroy=False), None


def enroll(
    plan: Plan,
    client: vault_client.VaultClient,
    mount: str,
    unit: str,
    *,
    wipe: bool,
) -> str | None:
    """Create the encrypted pool, or load the key of the one ``plan`` keeps."""
    try:
        if plan.keep:
            if zfs.key_unavailable():
                zfs.load_key(client.read_key(mount, key_path(unit), zfs.KEY_SIZE))
            return None
        if plan.destroy:
            zfs.destroy()
        if wipe:
            devices.zero_head_and_tail(plan.device)
        key = client.get_or_create_key(mount, key_path(unit), zfs.KEY_SIZE)
        zfs.create(plan.device, key)
        del key
    except vault_client.VaultError as exc:
        return f"Cannot reach Vault: {exc}"
    except (zfs.ZFSError, devices.DeviceError) as exc:
        return f"Cannot encrypt local storage: {exc}"
    return None
