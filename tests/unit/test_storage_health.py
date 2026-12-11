# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for checking that a unit's storage made it into the cluster."""

import json
import subprocess
from unittest.mock import patch

import storage_health

# As "microceph disk list --json" prints it.
NO_DISKS = '{"ConfiguredDisks":[],"AvailableDisks":[{"Model":"QEMU HARDDISK","Size":"4.00GiB"}]}'
DISKS = json.dumps(
    {
        "ConfiguredDisks": [
            {"osd": 1, "path": "/dev/disk/by-id/a", "location": "node1"},
            {"osd": 2, "path": "/dev/disk/by-id/b", "location": "node2"},
            {"osd": 3, "path": "/dev/disk/by-id/c", "location": "node1"},
        ],
        "AvailableDisks": [],
    }
)
POOLS = {"local": {"node1", "node2"}, "remote": {"node1", "node2"}, "remote-fs": {"node1"}}


def _microceph(stdout):
    return patch(
        "storage_health.subprocess.run",
        return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""),
    )


def _pools(pools):
    return patch("storage_health.lxd_cluster.storage_pools", return_value=pools)


class TestProblems:
    def test_healthy_storage_with_distinct_member_name(self):
        pools = {"local": {"member-a"}, "remote": {"member-a"}, "remote-fs": {"member-a"}}
        with _pools(pools), _microceph(DISKS):
            assert (
                storage_health.problems("node1", "member-a", local=True, ceph_disks=2, cephfs=True)
                == []
            )

    def test_a_cluster_formed_without_any_storage(self):
        with _pools({}), _microceph(NO_DISKS):
            assert storage_health.problems("node1", "node1", local=True, ceph_disks=1) == [
                'no "local" storage pool on node1',
                "0 of 1 Ceph disks on node1 are in MicroCeph",
                'no "remote" storage pool',
            ]

    def test_fewer_osds_than_disks(self):
        with _pools(POOLS), _microceph(DISKS):
            assert storage_health.problems("node1", "node1", local=False, ceph_disks=3) == [
                "2 of 3 Ceph disks on node1 are in MicroCeph"
            ]

    def test_a_local_pool_that_is_not_on_this_member(self):
        with _pools({"local": {"node2"}}):
            assert storage_health.problems("node1", "node1", local=True, ceph_disks=0) == [
                'no "local" storage pool on node1'
            ]

    def test_a_missing_cephfs_pool(self):
        with _pools({"local": {"node1"}, "remote": {"node1"}}), _microceph(DISKS):
            assert storage_health.problems(
                "node1", "node1", local=True, ceph_disks=2, cephfs=True
            ) == ['no "remote-fs" storage pool']

    def test_cephfs_is_not_checked_without_ceph_disks(self):
        with _pools({"local": {"node1"}}):
            assert (
                storage_health.problems("node1", "node1", local=True, ceph_disks=0, cephfs=True)
                == []
            )
