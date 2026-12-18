# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import os
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import devices

_MOUNTINFO = (
    "22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n"
    "23 22 8:1 / /boot/efi rw,relatime shared:2 - vfat /dev/sda1 rw\n"
)


class Host:
    """A fake /sys, /proc and /dev/disk/by-id, with sda as the root disk."""

    def __init__(self, root):
        self.root = root
        self.sys = root / "sys"
        self.proc = root / "proc"
        self.dev = root / "dev"
        self.by_id = self.dev / "disk/by-id"
        self.by_id.mkdir(parents=True)
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "self/mountinfo").write_text(_MOUNTINFO)
        (self.proc / "swaps").write_text("Filename Type Size Used Priority\n")
        self.numbers = {}
        self.disk("sda", "8:0")
        self.partition("sda", "sda1", "8:1")
        self.partition("sda", "sda2", "8:2")
        self.partition("sda", "sda3", "8:3")
        self.disk("sdb", "8:16")

    def _node(self, name, number):
        (self.dev / name).write_text("")
        self.numbers[str(self.dev / name)] = number
        (self.sys / "dev/block").mkdir(parents=True, exist_ok=True)

    def disk(self, name, number):
        path = self.sys / "devices/pci/block" / name
        (path / "holders").mkdir(parents=True)
        (self.sys / "class/block").mkdir(parents=True, exist_ok=True)
        (self.sys / "class/block" / name).symlink_to(path)
        self._node(name, number)
        (self.sys / "dev/block" / number).symlink_to(path)

    def partition(self, disk, name, number):
        path = self.sys / "devices/pci/block" / disk / name
        (path / "holders").mkdir(parents=True)
        (path / "partition").write_text("1")
        (path / "dev").write_text(number + "\n")
        (self.sys / "class/block" / name).symlink_to(path)
        self._node(name, number)
        (self.sys / "dev/block" / number).symlink_to(path)

    def mapper(self, name, dm_name, slave):
        path = self.sys / "devices/virtual/block" / name
        (path / "dm").mkdir(parents=True)
        (path / "dm/name").write_text(dm_name + "\n")
        (path / "slaves").mkdir()
        (path / "slaves" / slave).symlink_to(self.sys / "class/block" / slave)
        (self.sys / "class/block" / name).symlink_to(path)
        (self.sys / "class/block" / slave / "holders" / name).symlink_to(path)

    def stat(self, path, *args, **kwargs):
        number = self.numbers.get(str(path))
        if number is None:
            return os.stat(path, *args, **kwargs)
        major, minor = (int(part) for part in number.split(":"))
        return SimpleNamespace(st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(major, minor))

    def path(self, name):
        return str(self.dev / name)


@pytest.fixture
def host(tmp_path):
    fake = Host(tmp_path)
    with (
        patch.object(devices, "SYS", fake.sys),
        patch.object(devices, "PROC", fake.proc),
        patch.object(devices, "BY_ID", fake.by_id),
        patch("devices._stat", side_effect=fake.stat),
    ):
        yield fake


def test_stable_path_prefers_a_wwn_link(host):
    for name in ("ata-DISK_1", "wwn-0x5000", "scsi-3500"):
        (host.by_id / name).symlink_to(host.path("sdb"))
    assert devices.stable_path(host.path("sdb")) == str(host.by_id / "wwn-0x5000")


def test_stable_path_takes_any_by_id_link(host):
    (host.by_id / "nvme-SAMSUNG_1").symlink_to(host.path("sdb"))
    (host.by_id / "nvme-eui.0025").symlink_to(host.path("sdb"))
    assert devices.stable_path(host.path("sdb")) == str(host.by_id / "nvme-SAMSUNG_1")


def test_stable_path_falls_back_to_the_kernel_path(host, caplog):
    (host.by_id / "wwn-0x5000").symlink_to(host.path("sda"))
    assert devices.stable_path(host.path("sdb")) == host.path("sdb")
    assert "No /dev/disk/by-id link" in caplog.text


def test_a_spare_disk_passes(host):
    assert devices.precheck_use(host.path("sdb")) is None


def test_a_spare_partition_on_the_root_disk_passes(host):
    assert devices.precheck_use(host.path("sda3")) is None


def test_the_root_disk_is_refused(host):
    # Its first mounted partition is found first.
    assert devices.precheck_use(host.path("sda")).endswith("mounted on /boot/efi (partition sda1)")


def test_a_mounted_device_is_refused(host):
    assert devices.precheck_use(host.path("sda1")).endswith("mounted on /boot/efi")


def test_swap_is_refused(host):
    (host.proc / "swaps").write_text(
        f"Filename Type Size Used Priority\n{host.path('sda3')} partition 1 0 -2\n"
    )
    assert devices.precheck_use(host.path("sda3")).endswith("used as swap")


def test_a_held_device_is_refused_unless_it_is_its_own_mapper(host):
    host.mapper("dm-0", "crypt-1234", "sdb")
    assert devices.precheck_use(host.path("sdb")).endswith("in use by crypt-1234")
    assert devices.precheck_use(host.path("sdb"), own_holder="crypt-1234") is None
    assert devices.precheck_use(host.path("sdb"), own_holder="crypt-5678") is not None


def test_a_disk_under_an_lvm_root_is_refused(host):
    (host.proc / "self/mountinfo").write_text("22 1 253:1 / / rw - ext4 /dev/dm-1 rw\n")
    host.mapper("dm-1", "ubuntu--vg-root", "sdb")
    (host.sys / "dev/block/253:1").symlink_to(host.sys / "class/block/dm-1")
    assert devices.precheck_use(host.path("sdb"), own_holder="ubuntu--vg-root").endswith(
        "holds the root filesystem"
    )


def test_a_disk_with_a_mounted_partition_is_refused(host):
    host.disk("sdc", "8:32")
    host.partition("sdc", "sdc1", "8:33")
    (host.proc / "self/mountinfo").write_text(
        _MOUNTINFO + "40 22 8:33 / /srv rw,relatime shared:3 - ext4 /dev/sdc1 rw\n"
    )
    assert devices.precheck_use(host.path("sdc")).endswith("mounted on /srv (partition sdc1)")


def test_a_disk_with_a_swap_partition_is_refused(host):
    host.disk("sdc", "8:32")
    host.partition("sdc", "sdc1", "8:33")
    with patch.object(devices.os.path, "realpath", side_effect=lambda p: str(p)):
        (host.proc / "swaps").write_text(
            "Filename Type Size Used Priority\n/dev/sdc1 partition 1 0 -2\n"
        )
        assert devices.precheck_use(host.path("sdc")).endswith("used as swap (partition sdc1)")


def test_a_disk_with_a_held_partition_is_refused(host):
    host.disk("sdc", "8:32")
    host.partition("sdc", "sdc1", "8:33")
    host.mapper("dm-2", "vg-data", "sdc1")
    assert devices.precheck_use(host.path("sdc")).endswith("in use by vg-data (partition sdc1)")


def test_a_disk_with_unused_partitions_passes(host):
    host.disk("sdc", "8:32")
    host.partition("sdc", "sdc1", "8:33")
    assert devices.precheck_use(host.path("sdc")) is None


def test_a_file_is_not_a_block_device(host, tmp_path):
    path = tmp_path / "file"
    path.write_text("")
    assert devices.precheck_use(str(path)).endswith("not a block device")


def test_a_missing_device(host, tmp_path):
    assert "No such file" in devices.precheck_use(str(tmp_path / "missing"))


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('{"signatures": [{"type": "gpt"}, {"type": "PMBR"}, {"type": "gpt"}]}', ["PMBR", "gpt"]),
        ('{"signatures": []}', []),
        ("", []),
    ],
)
def test_signatures(stdout, expected):
    done = subprocess.CompletedProcess([], 0, stdout, "")
    with patch("devices.subprocess.run", return_value=done) as run:
        assert devices.signatures("/dev/sdb") == expected
    assert run.call_args.args[0] == ["wipefs", "--no-act", "--json", "/dev/sdb"]


def test_signatures_reports_a_failure():
    error = subprocess.CalledProcessError(1, [], "", "wipefs: error: /dev/sdb: probing failed")
    with patch("devices.subprocess.run", side_effect=error):
        with pytest.raises(devices.DeviceError, match="probing failed"):
            devices.signatures("/dev/sdb")


def test_zero_head_and_tail(tmp_path):
    path = tmp_path / "disk"
    path.write_bytes(b"\xff" * 100)
    devices.zero_head_and_tail(str(path), size=10)
    data = path.read_bytes()
    assert data[:10] == bytes(10) and data[-10:] == bytes(10)
    assert data[10:90] == b"\xff" * 80


def test_zero_head_and_tail_on_a_small_device(tmp_path):
    path = tmp_path / "disk"
    path.write_bytes(b"\xff" * 6)
    devices.zero_head_and_tail(str(path), size=10)
    assert path.read_bytes() == bytes(6)


def test_zero_head_and_tail_reports_a_failure(tmp_path):
    with pytest.raises(devices.DeviceError, match="Cannot wipe"):
        devices.zero_head_and_tail(str(tmp_path / "missing"))
