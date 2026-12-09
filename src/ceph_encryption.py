# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Encrypt this unit's Ceph disks with LUKS2, with their keys in Vault.

The devices and Vault are the source of truth, not the charm's state: ops
discards state changes when a hook fails, and a failed hook can leave a disk
formatted and open. So every pass reads each disk's LUKS UUID and looks its
key up in Vault.

A pass checks every disk before it erases any. A header whose key is in
this unit's part of the mount is its own: it is reopened, never reformatted,
since that would orphan the key. Any other header is foreign, and is only
erased with "storage-wipe".

Each key is stored in Vault before it is used, so a failed hook can leave an
unused key in Vault but never a disk that no stored key opens.
"""

import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass

import devices
import luks
import vault_client


@dataclass(frozen=True)
class _Disk:
    path: str
    uuid: str | None
    keyed: bool


def key_path(unit: str, uuid: str) -> str:
    """Return where the key of the LUKS volume ``uuid`` lives in the mount."""
    return f"{unit}/luks/{uuid}"


def enroll(
    paths: list[str],
    client: vault_client.VaultClient,
    mount: str,
    unit: str,
    *,
    wipe: bool,
    formatting: Callable[[str], None] = lambda path: None,
) -> tuple[list[str], str | None]:
    """Encrypt and open each disk in ``paths``. Returns (LUKS UUIDs, problem).

    ``unit`` is the unit's prefix in the mount. ``formatting`` is called
    with each path before it is formatted, which takes a while.
    """
    try:
        disks = []
        for path in paths:
            uuid = luks.luks_uuid(path)
            keyed = uuid is not None and client.kv_read(mount, key_path(unit, uuid)) is not None
            problem = devices.precheck_use(
                path, luks.mapper_name(uuid) if keyed and uuid else None
            )
            if problem:
                return [], problem
            if uuid and not keyed and not wipe:
                return [], (
                    f"Cannot encrypt {path}: LUKS header not managed by this Vault mount; "
                    "set storage-wipe=true to erase it"
                )
            if not uuid and not wipe:
                found = devices.signatures(path)
                if found:
                    return [], (
                        f"Cannot encrypt {path}: device has a {found[0]} signature; "
                        "set storage-wipe=true to overwrite it"
                    )
            disks.append(_Disk(path, uuid, keyed))

        # Every disk passed: only now erase anything.
        for disk in disks:
            if disk.keyed:
                continue
            if disk.uuid:
                luks.erase(disk.path)
            if wipe:
                devices.zero_head_and_tail(disk.path)

        uuids = []
        for disk in disks:
            if disk.keyed and disk.uuid:
                uuid = disk.uuid
                if not luks.is_open(uuid):
                    luks.open_device(
                        disk.path,
                        uuid,
                        client.read_key(mount, key_path(unit, uuid), luks.KEY_SIZE),
                    )
            else:
                uuid = str(uuidlib.uuid4())
                key = client.get_or_create_key(mount, key_path(unit, uuid), luks.KEY_SIZE)
                formatting(disk.path)
                luks.format_device(disk.path, uuid, key)
                luks.open_device(disk.path, uuid, key)
                del key
            uuids.append(uuid)
    except vault_client.VaultError as exc:
        return [], f"Cannot reach Vault: {exc}"
    except (luks.LUKSError, devices.DeviceError) as exc:
        return [], f"Cannot encrypt Ceph disks: {exc}"
    return uuids, None
