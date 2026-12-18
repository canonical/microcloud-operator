# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Enrollment of the local pool against a fake host and a fake Vault mount."""

from unittest.mock import patch

import pytest

import devices
import vault_client
import zfs
import zfs_encryption

MOUNT, UNIT = "charm-microcloud-storage", "microcloud-0"
DEVICE = "/dev/disk/by-id/wwn-b"
PATH = "microcloud-0/zfs/local"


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
        assert size == 32
        self.keys.setdefault(path, bytes(range(size)))
        return self.keys[path]

    def read_key(self, mount, path, size):
        assert size == 32
        return self.keys[path]


class Host:
    """The local pool, the device and the order things happen in."""

    def __init__(self):
        self.pool: tuple[str, bytes | None] | None = None
        self.loaded = True
        self.signatures: list[str] = []
        self.in_use = ""
        self.exported = False
        self.log: list[str] = []

    def import_from(self, device):
        self.log.append("import")
        if self.exported and self.pool and self.pool[0] == device:
            self.exported = False
            return True
        return False

    def create(self, device, key):
        self.log.append("create")
        self.pool = (device, key)

    def destroy(self):
        self.log.append("destroy")
        self.pool = None

    def load_key(self, key):
        self.log.append("load-key")
        assert self.pool and key == self.pool[1]
        self.loaded = True


@pytest.fixture
def host():
    state = Host()
    with (
        patch.object(
            zfs, "pool_exists", side_effect=lambda: state.pool is not None and not state.exported
        ),
        patch.object(zfs, "import_from", side_effect=state.import_from),
        patch.object(zfs, "on_device", side_effect=lambda d: state.pool[0] == d),
        patch.object(zfs, "is_encrypted", side_effect=lambda: state.pool[1] is not None),
        patch.object(zfs, "key_unavailable", side_effect=lambda: not state.loaded),
        patch.object(zfs, "create", side_effect=state.create),
        patch.object(zfs, "destroy", side_effect=state.destroy),
        patch.object(zfs, "load_key", side_effect=state.load_key),
        patch.object(devices, "precheck_use", side_effect=lambda p: state.in_use or None),
        patch.object(
            devices,
            "signatures",
            side_effect=lambda p: ["zfs_member"] if state.pool else state.signatures,
        ),
        patch.object(
            devices, "zero_head_and_tail", side_effect=lambda p: state.log.append("zero")
        ),
    ):
        yield state


@pytest.fixture
def vault():
    return Vault()


def _enroll(vault, wipe=True):
    plan, problem = zfs_encryption.check(DEVICE, vault, MOUNT, UNIT, wipe=wipe)
    if problem:
        return problem
    return zfs_encryption.enroll(plan, vault, MOUNT, UNIT, wipe=wipe)


def test_a_fresh_device_is_keyed_in_vault_before_the_pool_is_created(host, vault):
    assert _enroll(vault) is None
    assert host.log == ["zero", "create"]
    assert host.pool == (DEVICE, vault.keys[PATH])


def test_a_second_pass_keeps_the_pool(host, vault):
    _enroll(vault)
    host.log.clear()
    assert _enroll(vault) is None
    assert host.log == []


def test_a_locked_own_pool_has_its_key_loaded_not_recreated(host, vault):
    _enroll(vault)
    host.loaded = False
    host.log.clear()
    assert _enroll(vault, wipe=False) is None
    assert host.log == ["load-key"]


def test_a_foreign_pool_blocks_without_wipe(host, vault):
    host.pool = (DEVICE, None)
    assert _enroll(vault, wipe=False) == (
        f"Cannot encrypt {DEVICE}: zpool local is not managed by this Vault mount; "
        "set storage-wipe=true to destroy it"
    )
    assert host.log == []


def test_a_foreign_pool_is_destroyed_with_wipe(host, vault):
    host.pool = (DEVICE, None)
    assert _enroll(vault) is None
    assert host.log == ["destroy", "zero", "create"]


def test_an_exported_own_pool_is_imported_and_kept(host, vault):
    """The unit restarted after creating the pool, before it joined."""
    _enroll(vault)
    host.exported, host.loaded = True, False
    host.log.clear()
    assert _enroll(vault, wipe=True) is None
    assert host.log == ["import", "load-key"]


def test_a_zfs_signature_without_an_importable_pool_is_a_signature(host, vault):
    host.signatures = ["zfs_member"]
    assert _enroll(vault, wipe=False) == (
        f"Cannot encrypt {DEVICE}: device has a zfs_member signature; "
        "set storage-wipe=true to overwrite it"
    )
    assert host.log == ["import"]


def test_device_errors_in_the_checks_are_reported(host, vault):
    with patch.object(devices, "signatures", side_effect=devices.DeviceError("wipefs: busy")):
        assert _enroll(vault) == "Cannot encrypt local storage: wipefs: busy"
    with patch.object(zfs, "import_from", side_effect=zfs.ZFSError("zpool import: I/O")):
        host.signatures = ["zfs_member"]
        assert _enroll(vault) == "Cannot encrypt local storage: zpool import: I/O"


def test_a_pool_on_another_device_blocks(host, vault):
    host.pool = ("/dev/disk/by-id/wwn-z", None)
    assert _enroll(vault) == (
        f"Cannot encrypt {DEVICE}: zpool local already exists on another device"
    )
    assert host.log == []


def test_a_signature_blocks_without_wipe(host, vault):
    host.signatures = ["ext4"]
    assert _enroll(vault, wipe=False) == (
        f"Cannot encrypt {DEVICE}: device has a ext4 signature; "
        "set storage-wipe=true to overwrite it"
    )
    assert vault.keys == {}


def test_a_device_in_use_blocks(host, vault):
    host.in_use = f"Cannot use {DEVICE}: mounted at /srv"
    assert _enroll(vault) == f"Cannot use {DEVICE}: mounted at /srv"
    assert host.log == []


def test_vault_errors_are_reported(host, vault):
    host.pool = (DEVICE, b"k")
    vault.fail = vault_client.VaultError("connection refused")
    assert _enroll(vault) == "Cannot reach Vault: connection refused"


def test_zfs_errors_are_reported(host, vault):
    with patch.object(zfs, "create", side_effect=zfs.ZFSError("zpool create: busy")):
        assert _enroll(vault) == "Cannot encrypt local storage: zpool create: busy"
    assert PATH in vault.keys
