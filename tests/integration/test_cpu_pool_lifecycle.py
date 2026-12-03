# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Juju CPU-pool lifecycle checks against an already prepared disposable cluster.

Set CPU_POOL_JUJU_LIVE=1 and CPU_POOL_JUJU_MODEL to the model containing a
deployed, CPU-managed MicroCloud with LXD, MicroCeph and MicroOVN. The model
must have enabled ``enable-host-cpu-pools`` before deployment, use a supported
host profile and an LXD build with server_cpu_pool.
These tests deliberately invalidate a CPU partition and invoke maintenance;
never run them against a production cluster. A failed maintenance action
leaves the services stopped for operator recovery.

    CPU_POOL_JUJU_LIVE=1 CPU_POOL_JUJU_MODEL=cpu-lifecycle-test \
        PYTHONPATH=src .tox/integration/bin/pytest tests/integration/test_cpu_pool_lifecycle.py
"""

from __future__ import annotations

import json
import os
import shlex
import time
from pathlib import PurePosixPath

import jubilant
import pytest

import cpu_pool
from tests.integration.helpers import (
    MICROCLOUD_CHARM,
    cluster_members,
    leader_unit,
    run_action,
    run_update_status,
    ssh,
    wait_active,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("CPU_POOL_JUJU_LIVE", "0") == "0",
    reason="requires CPU_POOL_JUJU_LIVE=1 on a disposable Juju model",
)

PLAN_PATH = "/var/lib/microcloud/cpu-pool-plan.json"
STATUS_PATH = "/run/microcloud/cpu-pool-status.json"


@pytest.fixture(scope="module")
def juju() -> jubilant.Juju:
    assert os.environ["CPU_POOL_JUJU_LIVE"] == "1", "CPU_POOL_JUJU_LIVE must be 0 or 1"
    model = os.environ.get("CPU_POOL_JUJU_MODEL")
    assert model, "CPU_POOL_JUJU_MODEL must identify the disposable test model"
    return jubilant.Juju(model=model)


def _read_json(juju: jubilant.Juju, unit: str, path: str) -> dict:
    return json.loads(ssh(juju, unit, f"sudo -A cat {shlex.quote(path)}"))


def _partition_path(juju: jubilant.Juju, unit: str, group: str) -> str:
    control_group = ssh(
        juju, unit, f"systemctl show --property=ControlGroup --value snap.{group}.slice"
    ).strip()
    path = PurePosixPath(control_group)
    assert path.is_absolute() and ".." not in path.parts
    assert path.name == f"snap.{group}.slice", control_group
    return str(PurePosixPath("/sys/fs/cgroup") / path.relative_to("/"))


def _wait_monitor(juju: jubilant.Juju, unit: str, state: str) -> None:
    deadline = time.monotonic() + 90
    while True:
        status = _read_json(juju, unit, STATUS_PATH)
        if status["state"] == state:
            return
        assert time.monotonic() < deadline, status
        time.sleep(2)


def test_cpu_plan_is_enforced_for_all_components(juju: jubilant.Juju) -> None:
    unit = leader_unit(juju)
    assert juju.status().apps[MICROCLOUD_CHARM].units[unit].workload_status.current == "active"
    plan = _read_json(juju, unit, PLAN_PATH)
    assert plan["setup_state"] == "verified", plan
    pools = {pool["name"]: pool for pool in plan["pools"]}
    assert set(pools) == {"housekeeping", "lxd", "microceph", "microovn"}
    for name, group in (("lxd", "lxdcpu"), ("microceph", "cephcpu"), ("microovn", "ovncpu")):
        path = _partition_path(juju, unit, group)
        assert ssh(juju, unit, f"cat {shlex.quote(path + '/cpuset.cpus.partition')}").strip() == (
            "root"
        )
        actual = ssh(juju, unit, f"cat {shlex.quote(path + '/cpuset.cpus.effective')}").strip()
        expected = {cpu for _, cpus in pools[name]["cpu_ids_by_numa"] for cpu in cpus}
        assert cpu_pool._parse_ids(actual, f"{name} effective CPUs") == expected
        memory = ssh(juju, unit, f"cat {shlex.quote(path + '/cpuset.mems.effective')}").strip()
        assert cpu_pool._parse_ids(memory, f"{name} effective memory") == set(
            pools[name]["memory_nodes"]
        )

    server = json.loads(ssh(juju, unit, "sudo -A lxc query /1.0"))
    assert "server_cpu_pool" in server["api_extensions"]
    expected_lxd = {cpu for _, cpus in pools["lxd"]["cpu_ids_by_numa"] for cpu in cpus}
    assert cpu_pool._parse_ids(server["environment"]["cpu_pool"], "LXD CPU pool") == expected_lxd
    _wait_monitor(juju, unit, "ok")
    assert run_action(juju, "status", unit)["cpu-pool-monitor-state"] == "ok"


def test_maintenance_rejects_running_services(juju: jubilant.Juju) -> None:
    unit = leader_unit(juju)
    before = _read_json(juju, unit, PLAN_PATH)
    with pytest.raises(jubilant.TaskError, match="Snap service must be stopped"):
        juju.run(unit, "apply-cpu-plan", wait=300)
    assert _read_json(juju, unit, PLAN_PATH) == before
    assert ssh(juju, unit, "systemctl is-active snap.lxd.daemon.service").strip() == "active"
    run_update_status(juju, unit)
    wait_active(juju, recovering=True)


def test_partition_drift_blocks_without_removing_cluster_member(juju: jubilant.Juju) -> None:
    unit = leader_unit(juju)
    before = cluster_members(juju, unit)
    path = _partition_path(juju, unit, "lxdcpu") + "/cpuset.cpus.partition"
    quoted = shlex.quote(path)
    assert ssh(juju, unit, f"cat {quoted}").strip() == "root"
    try:
        ssh(juju, unit, f"printf member | sudo -A tee {quoted} >/dev/null")
        _wait_monitor(juju, unit, "error")
        run_update_status(juju, unit)
        status = juju.status().apps[MICROCLOUD_CHARM].units[unit].workload_status
        assert status.current == "blocked", status
        assert cluster_members(juju, unit) == before
    finally:
        ssh(juju, unit, f"printf root | sudo -A tee {quoted} >/dev/null")
        _wait_monitor(juju, unit, "ok")
        run_update_status(juju, unit)
        wait_active(juju, recovering=True)
    assert cluster_members(juju, unit) == before


def test_maintenance_applies_and_verifies_after_restart(juju: jubilant.Juju) -> None:
    unit = leader_unit(juju)
    before = cluster_members(juju, unit)
    services = ssh(juju, unit, "snap services microceph microovn").splitlines()[1:]
    active = [line.split()[0] for line in services if line.split()[2] == "active"]
    assert active
    ssh(juju, unit, "sudo -A snap stop microceph microovn")
    result = juju.run(unit, "apply-cpu-plan", wait=300)
    assert result.results["state"] == "applied-awaiting-service-restart"
    assert _read_json(juju, unit, PLAN_PATH)["setup_state"] == "maintenance"
    ssh(juju, unit, f"sudo -A snap start {shlex.join(active)}")
    ssh(juju, unit, "sudo -A systemctl start snap.lxd.daemon.service")

    run_update_status(juju, unit)
    _wait_monitor(juju, unit, "ok")
    run_update_status(juju, unit)
    wait_active(juju, recovering=True)
    assert _read_json(juju, unit, PLAN_PATH)["setup_state"] == "verified"
    assert cluster_members(juju, unit) == before
