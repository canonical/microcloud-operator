# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Enrollment of Ceph disks against a fake host and a fake Vault mount."""

from unittest.mock import patch

import pytest

import ceph_encryption
import devices
import luks
import vault_client

MOUNT, UNIT = "charm-microcloud-storage", "microcloud-0"
SDB, SDC = "/dev/disk/by-id/wwn-b", "/dev/disk/by-id/wwn-c"


class Vault:
    def __init__(self):
        self.keys: dict[str, bytes] = {}
        self.fail: vault_client.VaultError | None = None

    def kv_read(self, mount, path):
        assert mount == MOUNT
        if self.fail:
            raise self.fail
        return {"key": "x"} if path in self.keys else None

    def get_or_create_key(self, mount, path, size):
        self.keys.setdefault(path, bytes([len(self.keys)]) * size)
        return self.keys[path]

    def read_key(self, mount, path, size):
        return self.keys[path]


class Host:
    """LUKS headers, open mappers, signatures and the order things happen in."""

    def __init__(self):
        self.headers: dict[str, tuple[str, bytes | None]] = {}
        self.open: set[str] = set()
        self.signatures: dict[str, list[str]] = {}
        self.in_use: dict[str, str] = {}
        self.log: list[tuple[str, str]] = []
        self.format_error: luks.LUKSError | None = None

    def luks_uuid(self, path):
        return self.headers[path][0] if path in self.headers else None

    def precheck_use(self, path, own_holder=None):
        holder = self.in_use.get(path)
        if holder and holder != own_holder:
            return f"Cannot encrypt {path}: in use by {holder}"
        return None

    def format_device(self, path, uuid, key):
        if self.format_error:
            raise self.format_error
        self.log.append(("format", path))
        self.headers[path] = (uuid, key)

    def open_device(self, path, uuid, key):
        assert self.headers[path] == (uuid, key) or self.headers[path][1] is None
        self.log.append(("open", path))
        self.open.add(uuid)
        self.in_use[path] = luks.mapper_name(uuid)

    def erase(self, path):
        self.log.append(("erase", path))
        del self.headers[path]

    def zero(self, path):
        self.log.append(("zero", path))
        self.signatures.pop(path, None)


@pytest.fixture
def host():
    fake = Host()
    with (
        patch.object(luks, "luks_uuid", side_effect=fake.luks_uuid),
        patch.object(luks, "is_open", side_effect=lambda uuid: uuid in fake.open),
        patch.object(luks, "format_device", side_effect=fake.format_device),
        patch.object(luks, "open_device", side_effect=fake.open_device),
        patch.object(luks, "erase", side_effect=fake.erase),
        patch.object(devices, "precheck_use", side_effect=fake.precheck_use),
        patch.object(devices, "signatures", side_effect=lambda p: fake.signatures.get(p, [])),
        patch.object(devices, "zero_head_and_tail", side_effect=fake.zero),
    ):
        yield fake


@pytest.fixture
def vault():
    return Vault()


def _enroll(vault, paths=(SDB, SDC), wipe=True, formatting=None):
    return ceph_encryption.enroll(
        list(paths), vault, MOUNT, UNIT, wipe=wipe, formatting=formatting or (lambda p: None)
    )


def test_fresh_disks_are_keyed_in_vault_before_they_are_formatted(host, vault):
    formatted = []
    uuids, problem = _enroll(vault, formatting=formatted.append)
    assert problem is None
    assert len(uuids) == 2 and len(set(uuids)) == 2
    assert set(vault.keys) == {f"{UNIT}/luks/{uuid}" for uuid in uuids}
    assert host.open == set(uuids)
    assert formatted == [SDB, SDC]
    assert host.log == [
        ("zero", SDB),
        ("zero", SDC),
        ("format", SDB),
        ("open", SDB),
        ("format", SDC),
        ("open", SDC),
    ]


def test_a_second_pass_keeps_the_open_disks(host, vault):
    first, _ = _enroll(vault)
    host.log.clear()
    second, problem = _enroll(vault)
    assert problem is None
    assert second == first
    assert host.log == []


def test_a_closed_own_disk_is_reopened_not_reformatted(host, vault):
    first, _ = _enroll(vault)
    host.open.clear()
    host.in_use.clear()
    host.log.clear()
    second, problem = _enroll(vault, wipe=False)
    assert problem is None
    assert second == first
    assert host.log == [("open", SDB), ("open", SDC)]


def test_a_foreign_header_blocks_without_wipe(host, vault):
    host.headers[SDC] = ("foreign", None)
    uuids, problem = _enroll(vault, wipe=False)
    assert uuids == []
    assert problem == (
        f"Cannot encrypt {SDC}: LUKS header not managed by this Vault mount; "
        "set storage-wipe=true to erase it"
    )
    assert host.log == [] and vault.keys == {}


def test_a_foreign_header_is_erased_with_wipe(host, vault):
    host.headers[SDC] = ("foreign", None)
    uuids, problem = _enroll(vault)
    assert problem is None
    assert ("erase", SDC) in host.log
    assert host.headers[SDC][0] == uuids[1] != "foreign"


def test_a_signature_blocks_without_wipe(host, vault):
    host.signatures[SDB] = ["zfs_member"]
    _, problem = _enroll(vault, wipe=False)
    assert problem == (
        f"Cannot encrypt {SDB}: device has a zfs_member signature; "
        "set storage-wipe=true to overwrite it"
    )


def test_a_disk_in_use_blocks_before_anything_is_erased(host, vault):
    host.headers[SDB] = ("foreign", None)
    host.in_use[SDC] = "ceph--osd--block"
    _, problem = _enroll(vault)
    assert problem == f"Cannot encrypt {SDC}: in use by ceph--osd--block"
    assert host.log == [] and vault.keys == {}


def test_a_failed_format_leaves_only_an_unused_key(host, vault):
    host.format_error = luks.LUKSError("cryptsetup luksFormat: device busy")
    _, problem = _enroll(vault, paths=[SDB])
    assert problem == "Cannot encrypt Ceph disks: cryptsetup luksFormat: device busy"
    assert len(vault.keys) == 1
    assert SDB not in host.headers

    # The next pass picks a new UUID and key: the first key is never used.
    host.format_error = None
    uuids, problem = _enroll(vault, paths=[SDB])
    assert problem is None
    assert len(vault.keys) == 2
    assert host.headers[SDB][0] == uuids[0]


def test_vault_errors_are_reported(host, vault):
    vault.fail = vault_client.VaultError("POST: 403 permission denied", 403)
    host.headers[SDB] = ("some", None)
    _, problem = _enroll(vault, paths=[SDB])
    assert problem == "Cannot reach Vault: POST: 403 permission denied"
