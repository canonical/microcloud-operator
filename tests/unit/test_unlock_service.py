# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import luks
import storage_unlock
import unlock_service
import vault
from vault_client import VaultError

KEY = bytes(range(128))
ZFS_KEY = bytes(range(32))
A, B = "aaaa-1111", "bbbb-2222"


@pytest.fixture
def config_dir(tmp_path):
    directory = tmp_path / "storage-unlock"
    directory.mkdir()
    (directory / "config.json").write_text(
        json.dumps(
            {
                "vault_url": "https://vault:8200",
                "mount": "charm-microcloud-storage",
                "role_id": "role",
                "secret_id": "secret",
                "unit": "microcloud-0",
            }
        )
    )
    (directory / "vault-ca.pem").write_text("ca")
    (directory / "manifest.json").write_text(json.dumps({"luks": [A, B]}))
    with (
        patch.object(unlock_service, "CONFIG_DIR", directory),
        patch.object(vault, "CONFIG_DIR", directory),
    ):
        yield directory


class FakeClient:
    def __init__(self, keys=None, login_error=None):
        self.keys = {A: KEY, B: KEY} if keys is None else keys
        self.login_error = login_error
        self.created = False

    def __call__(self, url, ca):
        assert (url, ca) == ("https://vault:8200", "ca")
        return self

    def login(self, role_id, secret_id):
        assert (role_id, secret_id) == ("role", "secret")
        if self.login_error:
            raise self.login_error

    def read_key(self, mount, path, size):
        if path == "microcloud-0/zfs/local":
            assert size == 32
            if ZFS_KEY not in self.keys.values():
                raise VaultError(f"No key at {mount}/{path}", 404)
            return ZFS_KEY
        uuid = path.rsplit("/", 1)[1]
        assert path == f"microcloud-0/luks/{uuid}" and size == 128
        if uuid not in self.keys:
            raise VaultError(f"No key at {mount}/{path}", 404)
        return self.keys[uuid]

    def get_or_create_key(self, *args):
        self.created = True


class _Opened(set):
    """The LUKS volumes open on the fake host, and the mocked open_device."""


@pytest.fixture
def opened():
    state = _Opened()
    with (
        patch("unlock_service.luks.is_open", side_effect=lambda uuid: uuid in state),
        patch(
            "unlock_service.luks.open_device",
            side_effect=lambda device, uuid, key: state.add(uuid),
        ) as open_device,
    ):
        state.open_device = open_device
        yield state


def test_opens_every_closed_disk(config_dir, opened):
    assert unlock_service.unlock_once(FakeClient()) == []
    assert opened == {A, B}
    devices = [c.args[0] for c in opened.open_device.call_args_list]
    assert devices == [f"/dev/disk/by-uuid/{A}", f"/dev/disk/by-uuid/{B}"]


def test_does_nothing_when_all_are_open(config_dir, opened):
    opened.update({A, B})
    client = FakeClient(login_error=AssertionError("must not log in"))
    assert unlock_service.unlock_once(client) == []


def test_a_missing_key_is_reported_and_never_created(config_dir, opened):
    client = FakeClient(keys={A: KEY})
    failures = unlock_service.unlock_once(client)
    assert failures == [f"key charm-microcloud-storage/microcloud-0/luks/{B} missing from Vault"]
    assert opened == {A}
    assert client.created is False


def test_a_cryptsetup_failure_is_reported(config_dir, opened):
    opened.open_device.side_effect = luks.LUKSError("cryptsetup open: No key available")
    assert unlock_service.unlock_once(FakeClient()) == [
        f"{A}: cryptsetup open: No key available",
        f"{B}: cryptsetup open: No key available",
    ]


def test_retries_with_backoff_until_open(config_dir):
    results = [VaultError("connection refused")] * 3 + [["still locked"]] * 5 + [[]]
    sleeps = []
    with patch("unlock_service.unlock_once", side_effect=results):
        assert unlock_service.run(sleep=sleeps.append) == 0
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300]


def test_retries_while_the_config_is_missing(config_dir):
    (config_dir / "config.json").unlink()
    sleeps = []
    with patch("unlock_service.unlock_once", side_effect=[FileNotFoundError("config"), []]):
        assert unlock_service.run(sleep=sleeps.append) == 0
    assert sleeps == [5]


def opening(*attempts):
    """Fake unlock_once: each attempt is (failures, UUIDs it opens)."""
    attempts = iter(attempts)

    def unlock_once(opened):
        failures, uuids = next(attempts)
        opened.extend(uuids)
        return failures

    return lambda **kwargs: unlock_once(kwargs["opened"])


def test_opening_a_disk_restarts_the_osds(config_dir):
    restarts = []
    with patch("unlock_service.unlock_once", side_effect=opening(([], [A]))):
        assert unlock_service.run(sleep=lambda _: None, restart=lambda: restarts.append(1)) == 0
    assert restarts == [1]


def test_nothing_opened_restarts_nothing(config_dir):
    restarts = []
    with patch("unlock_service.unlock_once", side_effect=opening(([], []))):
        assert unlock_service.run(sleep=lambda _: None, restart=lambda: restarts.append(1)) == 0
    assert restarts == []


def test_a_failed_restart_is_retried_after_the_disks_are_open(config_dir):
    outcomes = [OSError("systemctl"), None]

    def restart():
        if outcome := outcomes.pop(0):
            raise outcome

    sleeps = []
    # The second attempt has nothing left to open, yet still restarts the OSDs.
    with patch("unlock_service.unlock_once", side_effect=opening(([], [A]), ([], []))):
        assert unlock_service.run(sleep=sleeps.append, restart=restart) == 0
    assert outcomes == []
    assert sleeps == [5]


def test_restart_osds_resets_and_restarts_an_enabled_service():
    with patch("unlock_service.subprocess.run") as run:
        run.return_value.returncode = 0
        unlock_service.restart_osds()
    assert [c.args[0][1:] for c in run.call_args_list] == [
        ["is-enabled", "--quiet", "snap.microceph.osd.service"],
        ["reset-failed", "snap.microceph.osd.service"],
        ["restart", "snap.microceph.osd.service"],
    ]
    assert run.call_args.kwargs["check"] is True


def test_restart_osds_leaves_a_host_without_osds_alone():
    with patch("unlock_service.subprocess.run") as run:
        run.return_value.returncode = 1
        unlock_service.restart_osds()
    assert [c.args[0][1] for c in run.call_args_list] == ["is-enabled"]


def test_opened_disks_are_reported(config_dir, opened):
    uuids = []
    assert unlock_service.unlock_once(FakeClient(), opened=uuids) == []
    assert sorted(uuids) == [A, B]


def test_install_copies_the_service_and_enables_it(tmp_path):
    lib, unit = tmp_path / "lib", tmp_path / "unit.service"
    with (
        patch.object(storage_unlock, "LIB_DIR", lib),
        patch.object(storage_unlock, "UNIT_FILE", unit),
        patch("storage_unlock.subprocess.run") as run,
    ):
        storage_unlock.install()
        assert sorted(p.name for p in lib.iterdir()) == [
            "luks.py",
            "unlock.py",
            "vault_client.py",
            "zfs.py",
        ]
        assert (lib / "unlock.py").read_text() == Path(unlock_service.__file__).read_text()
        assert "ExecStart=/usr/bin/python3 -E -s" in unit.read_text()
        assert [c.args[0][1:] for c in run.call_args_list] == [
            ["daemon-reload"],
            ["enable", "microcloud-storage-unlock.service"],
        ]

        run.reset_mock()
        storage_unlock.install()
        assert [c.args[0][1:] for c in run.call_args_list] == [
            ["enable", "microcloud-storage-unlock.service"]
        ]


def test_the_unit_never_holds_up_lxd_or_microceph():
    assert "Before=" not in storage_unlock.UNIT
    assert "Type=simple" in storage_unlock.UNIT
    assert "WantedBy=multi-user.target snap.lxd.daemon.service" in storage_unlock.UNIT


def test_manifest(config_dir):
    (config_dir / "manifest.json").unlink()
    assert storage_unlock.enrolled() == []
    assert storage_unlock.write_manifest([B, A]) is True
    assert storage_unlock.write_manifest([A, B]) is False
    assert storage_unlock.enrolled() == [A, B]
    assert oct((config_dir / "manifest.json").stat().st_mode & 0o777) == "0o600"
    with patch("storage_unlock.luks.is_open", side_effect=lambda uuid: uuid == A):
        assert storage_unlock.locked() == [B]


def test_start_does_not_wait():
    with patch("storage_unlock.subprocess.run") as run:
        storage_unlock.start()
    assert run.call_args.args[0] == [
        "systemctl",
        "start",
        "--no-block",
        "microcloud-storage-unlock.service",
    ]


def test_service_module_uses_the_standard_library_and_its_neighbors_only():
    import ast
    import sys
    from pathlib import Path

    tree = ast.parse(Path(unlock_service.__file__).read_text())
    modules = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert modules - sys.stdlib_module_names == {"luks", "vault_client", "zfs"}
    assert set(storage_unlock.FILES.values()) == {
        "unlock_service.py",
        "luks.py",
        "vault_client.py",
        "zfs.py",
    }


class _Pool:
    """The local zpool on the fake host, and the mocked zfs calls."""

    def __init__(self, exists=True, loaded=False):
        self.exists = exists
        self.loaded = loaded
        self.keys = []


@pytest.fixture
def pool(config_dir):
    (config_dir / "manifest.json").write_text(json.dumps({"luks": [], "local": True}))
    state = _Pool()

    def load_key(key):
        state.keys.append(key)
        state.loaded = True

    with (
        patch("unlock_service.zfs.pool_exists", side_effect=lambda: state.exists),
        patch("unlock_service.zfs.key_unavailable", side_effect=lambda: not state.loaded),
        patch("unlock_service.zfs.load_key", side_effect=load_key),
    ):
        yield state


def test_loads_the_key_of_the_local_pool(pool, opened):
    assert unlock_service.unlock_once(FakeClient(keys={"local": ZFS_KEY})) == []
    assert pool.keys == [ZFS_KEY]


def test_waits_for_lxd_to_import_the_pool(pool, opened):
    pool.exists = False
    client = FakeClient(login_error=AssertionError("must not log in"))
    assert unlock_service.unlock_once(client) == ["zpool local not imported yet"]
    assert pool.keys == []


def test_a_loaded_pool_needs_no_vault(pool, opened):
    pool.loaded = True
    client = FakeClient(login_error=AssertionError("must not log in"))
    assert unlock_service.unlock_once(client) == []


def test_a_missing_pool_key_is_reported(pool, opened):
    assert unlock_service.unlock_once(FakeClient(keys={})) == [
        "key charm-microcloud-storage/microcloud-0/zfs/local missing from Vault"
    ]
    assert pool.keys == []


def test_the_manifest_records_the_local_pool(config_dir):
    assert storage_unlock.write_manifest(["u1"], local=True)
    assert json.loads((config_dir / "manifest.json").read_text()) == {
        "luks": ["u1"],
        "local": True,
    }
    with (
        patch("storage_unlock.luks.is_open", return_value=True),
        patch("storage_unlock.zfs.pool_exists", return_value=True),
        patch("storage_unlock.zfs.key_unavailable", return_value=True),
    ):
        assert storage_unlock.locked() == ["local"]
    with (
        patch("storage_unlock.luks.is_open", return_value=True),
        patch("storage_unlock.zfs.pool_exists", return_value=True),
        patch("storage_unlock.zfs.key_unavailable", return_value=False),
    ):
        assert storage_unlock.locked() == []
