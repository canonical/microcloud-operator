# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import ast
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import zfs

KEY = bytes(range(32))
DEVICE = "/dev/disk/by-id/wwn-b"


def _done(stdout=b""):
    return subprocess.CompletedProcess([], 0, stdout, b"")


@pytest.fixture
def snap(tmp_path):
    version = tmp_path / "version"
    version.write_text("2.4.1-1ubuntu1\n")
    (tmp_path / "zfs-2.4" / "bin").mkdir(parents=True)
    with (
        patch.object(zfs, "MODULE_VERSION", version),
        patch.object(zfs, "SNAP_DIR", tmp_path),
    ):
        yield tmp_path


def test_tools_follow_the_kernel_module(snap):
    assert zfs.tools_dir() == snap / "zfs-2.4"


def test_a_module_without_snap_tools_is_reported(snap):
    (snap / "version").write_text("2.5.0\n")
    with pytest.raises(zfs.ZFSError, match="LXD snap has no ZFS tools for kernel module 2.5"):
        zfs.tools_dir()


def test_no_module_is_reported(snap):
    (snap / "version").unlink()
    with pytest.raises(zfs.ZFSError, match="ZFS kernel module not loaded"):
        zfs.tools_dir()


def test_create_runs_in_the_lxd_namespace_with_exactly_the_key_on_stdin(snap):
    with patch("zfs.subprocess.run", return_value=_done()) as run:
        zfs.create(DEVICE, KEY)
    create, autotrim = (c for c in run.call_args_list)
    command = create.args[0]
    assert command[:4] == ["nsenter", "--mount=/run/snapd/ns/lxd.mnt", "--", "zpool"]
    assert command[4] == "create"
    assert command[-2:] == ["local", DEVICE]
    for option in (
        "encryption=aes-256-gcm",
        "keyformat=raw",
        "keylocation=prompt",
        "compression=on",
    ):
        assert option in command
    assert create.kwargs["input"] == KEY
    env = create.kwargs["env"]
    assert env["PATH"].startswith(f"{snap}/zfs-2.4/bin:")
    assert env["LD_LIBRARY_PATH"].split(":")[0] == f"{snap}/zfs-2.4/lib"
    assert autotrim.args[0][3:] == ["zpool", "set", "autotrim=on", "local"]
    assert autotrim.kwargs["input"] == b""


def test_load_key_passes_exactly_the_key_on_stdin(snap):
    with patch("zfs.subprocess.run", return_value=_done()) as run:
        zfs.load_key(KEY)
    assert run.call_args.args[0][3:] == ["zfs", "load-key", "-L", "prompt", "local"]
    assert run.call_args.kwargs["input"] == KEY


@pytest.mark.parametrize("call", [lambda k: zfs.create(DEVICE, k), zfs.load_key])
def test_a_key_of_the_wrong_size_is_refused(snap, call):
    with patch("zfs.subprocess.run") as run, pytest.raises(zfs.ZFSError, match="31 bytes"):
        call(KEY[:31])
    run.assert_not_called()


def test_a_missing_pool_does_not_exist(snap):
    error = subprocess.CalledProcessError(1, [], b"", b"cannot open 'local': no such pool")
    with patch("zfs.subprocess.run", side_effect=error):
        assert zfs.pool_exists() is False


def test_other_errors_are_raised(snap):
    error = subprocess.CalledProcessError(1, [], b"", b"failed to initialize the ZFS library")
    with patch("zfs.subprocess.run", side_effect=error), pytest.raises(zfs.ZFSError):
        zfs.pool_exists()


def test_import_from_imports_the_pool_unmounted_from_the_device(snap):
    with patch("zfs.subprocess.run", return_value=_done(b"")) as run:
        assert zfs.import_from("/dev/disk/by-id/wwn-b") is True
    assert (
        run.call_args.args[0][-6:]
        == [
            "zpool",
            "import",
            "-N",
            "-d",
            "/dev/disk/by-id/wwn-b",
            "local",
        ][-6:]
    )


def test_import_from_a_device_without_the_pool(snap):
    error = subprocess.CalledProcessError(
        1, [], b"", b"cannot import 'local': no such pool available"
    )
    with patch("zfs.subprocess.run", side_effect=error):
        assert zfs.import_from("/dev/sdb") is False


@pytest.mark.parametrize(
    ("value", "encrypted"), [("aes-256-gcm", True), ("off", False), ("-", False)]
)
def test_encryption(snap, value, encrypted):
    with patch("zfs.subprocess.run", return_value=_done(f"{value}\n".encode())):
        assert zfs.is_encrypted() is encrypted


@pytest.mark.parametrize(("value", "unavailable"), [("unavailable", True), ("available", False)])
def test_key_status(snap, value, unavailable):
    with patch("zfs.subprocess.run", return_value=_done(f"{value}\n".encode())):
        assert zfs.key_unavailable() is unavailable


def _listing(*vdevs):
    lines = ["local\t1.8T\t1M\t1.8T\t-\t-\t0%\t0%\t1.00x\tONLINE\t-"]
    lines += [f"\t{vdev}\t1.8T\t1M\t1.8T\t-\t-\t0%\t0%\t-\tONLINE" for vdev in vdevs]
    return _done(("\n".join(lines) + "\n").encode())


def test_a_pool_on_a_partition_zpool_made_is_on_the_disk(snap, tmp_path):
    block = tmp_path / "block"
    (block / "sdb" / "sdb1").mkdir(parents=True)
    with (
        patch.object(zfs, "SYS_BLOCK", block),
        patch("zfs.os.path.realpath", side_effect=lambda p: {DEVICE: "/dev/sdb"}.get(p, p)),
        patch("zfs.subprocess.run", return_value=_listing("/dev/sdb1")),
    ):
        assert zfs.on_device(DEVICE) is True


def test_a_pool_on_another_disk_is_not(snap, tmp_path):
    with (
        patch.object(zfs, "SYS_BLOCK", tmp_path),
        patch("zfs.os.path.realpath", side_effect=lambda p: {DEVICE: "/dev/sdb"}.get(p, p)),
        patch("zfs.subprocess.run", return_value=_listing("/dev/sdc1")),
    ):
        assert zfs.on_device(DEVICE) is False


def test_a_pool_on_two_disks_is_not(snap, tmp_path):
    with (
        patch.object(zfs, "SYS_BLOCK", tmp_path),
        patch("zfs.os.path.realpath", side_effect=lambda p: {DEVICE: "/dev/sdb"}.get(p, p)),
        patch("zfs.subprocess.run", return_value=_listing("/dev/sdb", "/dev/sdc")),
    ):
        assert zfs.on_device(DEVICE) is False


def test_uses_the_standard_library_only():
    tree = ast.parse(Path(zfs.__file__).read_text())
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
    assert modules <= sys.stdlib_module_names
