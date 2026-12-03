# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Juju CPU-pool lifecycle checks against an already prepared disposable cluster.

Set CPU_POOL_JUJU_LIVE=1 and CPU_POOL_JUJU_MODEL to the model containing a
deployed, CPU-managed MicroCloud with LXD, MicroCeph and MicroOVN. The model
must have enabled ``enable-host-cpu-pools`` before deployment, use a supported
host profile and an LXD build with server_cpu_pool.
Set CPU_POOL_JUJU_DISRUPTIVE=1 as a separate opt-in for partition drift and
maintenance tests. Never run these against a production cluster. A failed
maintenance action leaves the services stopped for operator recovery.

    CPU_POOL_JUJU_LIVE=1 CPU_POOL_JUJU_MODEL=cpu-lifecycle-test \
        PYTHONPATH=src .tox/integration/bin/pytest tests/integration/test_cpu_pool_lifecycle.py
"""

from __future__ import annotations

import json
import os
import shlex
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import PurePosixPath

import jubilant
import pytest

from cpu_pools import enforcement as cpu_pool
from tests.integration.helpers import (
    MICROCLOUD_CHARM,
    assert_membership,
    cluster_members,
    leader_unit,
    run_action,
    run_update_status,
    ssh,
    unit_names,
    wait_active,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("CPU_POOL_JUJU_LIVE", "0") == "0",
    reason="requires CPU_POOL_JUJU_LIVE=1 on a disposable Juju model",
)

PLAN_PATH = "/var/lib/microcloud/cpu-pool-plan.json"
STATUS_PATH = "/run/microcloud/cpu-pool-status.json"
MAINTENANCE_PATH = PLAN_PATH + ".maintenance"
REFRESH_MARKER = "/var/lib/microcloud/cpu-pool-refresh-pending"


def _disruptive_enabled() -> None:
    if os.environ.get("CPU_POOL_JUJU_DISRUPTIVE") != "1":
        pytest.skip("requires CPU_POOL_JUJU_DISRUPTIVE=1 on a disposable cluster")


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


def _assert_cpu_plan(juju: jubilant.Juju, unit: str) -> None:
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

    online = cpu_pool._parse_ids(
        ssh(juju, unit, "cat /sys/devices/system/cpu/online").strip(), "online CPUs"
    )
    allocated = {
        cpu for pool in pools.values() for _, cpus in pool["cpu_ids_by_numa"] for cpu in cpus
    }
    assert allocated <= online, (unit, allocated - online)
    server = json.loads(ssh(juju, unit, "sudo -A lxc query /1.0"))
    assert "server_cpu_pool" in server["api_extensions"]
    expected_lxd = {cpu for _, cpus in pools["lxd"]["cpu_ids_by_numa"] for cpu in cpus}
    assert cpu_pool._parse_ids(server["environment"]["cpu_pool"], "LXD CPU pool") == expected_lxd
    _wait_monitor(juju, unit, "ok")
    assert run_action(juju, "status", unit)["cpu-pool-monitor-state"] == "ok"


def test_cpu_plan_is_enforced_for_all_components(juju: jubilant.Juju) -> None:
    wait_active(juju)
    units = unit_names(juju)
    assert units
    assert_membership(juju, len(units))
    for unit in units:
        _assert_cpu_plan(juju, unit)


def test_maintenance_rejects_running_services(juju: jubilant.Juju) -> None:
    _disruptive_enabled()
    unit = leader_unit(juju)
    before = _read_json(juju, unit, PLAN_PATH)
    with pytest.raises(jubilant.TaskError, match="Snap service must be stopped"):
        juju.run(unit, "apply-cpu-plan", wait=300)
    assert _read_json(juju, unit, PLAN_PATH) == before
    assert ssh(juju, unit, "systemctl is-active snap.lxd.daemon.service").strip() == "active"
    run_update_status(juju, unit)
    wait_active(juju, recovering=True)


def test_partition_drift_blocks_without_removing_cluster_member(juju: jubilant.Juju) -> None:
    _disruptive_enabled()
    unit = leader_unit(juju)
    before = cluster_members(juju, unit)
    path = _partition_path(juju, unit, "lxdcpu") + "/cpuset.cpus.partition"
    quoted = shlex.quote(path)
    assert ssh(juju, unit, f"cat {quoted}").strip() == "root"
    marker_path = shlex.quote(REFRESH_MARKER)
    ssh(juju, unit, f"test ! -e {marker_path} && test ! -L {marker_path}")
    marker = None
    try:
        ssh(juju, unit, f"printf member | sudo -A tee {quoted} >/dev/null")
        _wait_monitor(juju, unit, "error")
        # Model a completed snap refresh; this does not actually refresh a snap.
        create_marker = f"""
import datetime, json, os
path = {REFRESH_MARKER!r}
fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({{
        "schema_version": 1,
        "boot_id": open("/proc/sys/kernel/random/boot_id").read().strip(),
        "names": ["lxd"],
        "channels": {{"lxd": "latest/stable"}},
        "phase": "completed",
    }}, f)
    f.flush()
    os.fsync(f.fileno())
    print(json.dumps({{"inode": os.fstat(f.fileno()).st_ino,
                       "created": datetime.datetime.now(datetime.timezone.utc).isoformat()}}))
"""
        marker = json.loads(ssh(juju, unit, f"sudo -A python3 -c {shlex.quote(create_marker)}"))
        run_update_status(juju, unit)
        status = juju.status().apps[MICROCLOUD_CHARM].units[unit].workload_status
        assert status.current == "blocked", status
        assert _read_json(juju, unit, REFRESH_MARKER)["phase"] == "completed"
        assert cluster_members(juju, unit) == before
    finally:
        assert ssh(juju, unit, f"cat {quoted}").strip() == "member", (
            "Partition changed externally; refusing to overwrite it"
        )
        ssh(juju, unit, f"printf root | sudo -A tee {quoted} >/dev/null")
        try:
            _wait_monitor(juju, unit, "ok")
            run_update_status(juju, unit)
            wait_active(juju, recovering=True)
            if marker is not None:
                status = _read_json(juju, unit, STATUS_PATH)
                assert datetime.fromisoformat(status["checked_at"].replace("Z", "+00:00")) > (
                    datetime.fromisoformat(marker["created"])
                )
                ssh(juju, unit, f"test ! -e {shlex.quote(REFRESH_MARKER)}")
        finally:
            if marker is not None:
                cleanup = f"""
import os
path = {REFRESH_MARKER!r}
try:
    stat = os.lstat(path)
except FileNotFoundError:
    pass
else:
    assert stat.st_ino == {marker["inode"]!r}, "Refresh marker changed externally"
    with open(path) as f:
        assert f.read() == "completed\\n", "Refresh marker changed externally"
    os.unlink(path)
"""
                ssh(juju, unit, f"sudo -A python3 -c {shlex.quote(cleanup)}")
    assert marker is not None
    assert cluster_members(juju, unit) == before


@pytest.fixture
def lxd_socket_initially_active(
    request: pytest.FixtureRequest, juju: jubilant.Juju
) -> Iterator[bool]:
    _disruptive_enabled()
    unit = leader_unit(juju)
    socket = "snap.lxd.daemon.unix.socket"
    assert ssh(juju, unit, f"systemctl is-active {socket}").strip() == "active"
    if not request.param:
        ssh(juju, unit, f"sudo -A systemctl stop {socket}")
    try:
        yield request.param
    finally:
        if not request.param:
            state = ssh(juju, unit, f"systemctl is-active {socket} || true").strip()
            if state == "inactive":
                ssh(juju, unit, f"test ! -e {shlex.quote(MAINTENANCE_PATH)}")
                instances = json.loads(ssh(juju, unit, "sudo -A lxc list --all-projects -f json"))
                assert not any(instance["status_code"] in (103, 110) for instance in instances)
                ssh(juju, unit, "sudo -A systemctl stop snap.lxd.daemon.service")
                try:
                    ssh(juju, unit, f"sudo -A systemctl start {socket}")
                finally:
                    ssh(juju, unit, "sudo -A systemctl start snap.lxd.daemon.service")
                ssh(juju, unit, "sudo -A lxd waitready --timeout=120")


@pytest.mark.parametrize(
    ("interrupt_completion", "lxd_socket_initially_active"),
    [(False, True), (True, True), (False, False)],
    indirect=["lxd_socket_initially_active"],
)
def test_maintenance_applies_and_verifies_after_restart(
    juju: jubilant.Juju, interrupt_completion: bool, lxd_socket_initially_active: bool
) -> None:
    _disruptive_enabled()
    unit = leader_unit(juju)
    before = cluster_members(juju, unit)
    ssh(juju, unit, f"test ! -e {shlex.quote(MAINTENANCE_PATH)}")
    services = ssh(juju, unit, "snap services microceph microovn").splitlines()[1:]
    active = [line.split()[0] for line in services if line.split()[2] == "active"]
    assert active
    action_attempted = False
    try:
        ssh(juju, unit, "sudo -A snap stop microceph microovn")
        action_attempted = True
        result = juju.run(unit, "apply-cpu-plan", wait=300)
        assert result.results["state"] == "applied-awaiting-service-restart"
        assert _read_json(juju, unit, PLAN_PATH)["setup_state"] == "maintenance"
        transaction = _read_json(juju, unit, MAINTENANCE_PATH)
        assert transaction["phase"] == "applied"
        assert transaction["lxd_socket"]["active"] is lxd_socket_initially_active
        assert (
            ssh(juju, unit, "systemctl is-active snap.lxd.daemon.service || true").strip()
            == "inactive"
        )
        client = """
import socket
s = socket.socket(socket.AF_UNIX)
s.settimeout(3)
try:
    s.connect("/var/snap/lxd/common/lxd/unix.socket")
except OSError:
    pass
else:
    raise SystemExit("LXD socket accepted a client during maintenance")
finally:
    s.close()
"""
        ssh(juju, unit, f"sudo -A python3 -c {shlex.quote(client)}")
        assert (
            ssh(juju, unit, "systemctl is-active snap.lxd.daemon.service || true").strip()
            == "inactive"
        )
        if interrupt_completion:
            # Synthesize the persisted crash boundary without killing a hook.
            script = f"""
import json, os
path = {PLAN_PATH!r}
transaction = {MAINTENANCE_PATH!r}
with open(transaction) as f:
    assert json.load(f)["phase"] == "applied"
with open(path) as f:
    data = json.load(f)
assert data["setup_state"] == "maintenance"
data["setup_state"] = "verified"
staging = path + ".integration-test"
created = False
try:
    fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, os.stat(path).st_mode & 0o777)
    created = True
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(staging, path)
    created = False
finally:
    if created:
        os.unlink(staging)
"""
            ssh(juju, unit, f"sudo -A python3 -c {shlex.quote(script)}")
            assert _read_json(juju, unit, PLAN_PATH)["setup_state"] == "verified"
            assert _read_json(juju, unit, MAINTENANCE_PATH)["phase"] == "applied"
    finally:
        # Reconciliation releases the socket guard before explicit restart.
        try:
            if action_attempted:
                run_update_status(juju, unit)
        finally:
            try:
                ssh(juju, unit, f"sudo -A snap start {shlex.join(active)}")
            finally:
                if action_attempted:
                    if lxd_socket_initially_active:
                        ssh(juju, unit, "sudo -A systemctl start snap.lxd.daemon.unix.socket")
                    ssh(juju, unit, "sudo -A systemctl start snap.lxd.daemon.service")
                    ssh(juju, unit, "sudo -A lxd waitready --timeout=120")

    run_update_status(juju, unit)
    _wait_monitor(juju, unit, "ok")
    run_update_status(juju, unit)
    wait_active(juju, recovering=True)
    assert _read_json(juju, unit, PLAN_PATH)["setup_state"] == "verified"
    ssh(juju, unit, f"test ! -e {shlex.quote(MAINTENANCE_PATH)}")
    socket_state = ssh(
        juju, unit, "systemctl is-active snap.lxd.daemon.unix.socket || true"
    ).strip()
    assert socket_state == ("active" if lxd_socket_initially_active else "inactive")
    assert cluster_members(juju, unit) == before
    _assert_cpu_plan(juju, unit)


def test_monitor_cost_on_populated_host(juju: jubilant.Juju) -> None:
    """Measure checks and freshness against a prepared workload, without modifying it."""
    if os.environ.get("CPU_POOL_JUJU_PERFORMANCE") != "1":
        pytest.skip("requires CPU_POOL_JUJU_PERFORMANCE=1 and a populated test member")

    unit = leader_unit(juju)
    charm_src = f"/var/lib/juju/agents/unit-{unit.replace('/', '-')}/charm/src"
    script = f"""
import json
import os
import sys
import time
sys.path.insert(0, {charm_src!r})
from cpu_pools import enforcement, monitor

instances = enforcement._local_lxd_instances(enforcement._lxd_server()["environment"])
running = [item for item in instances if item["status_code"] in (103, 110)]
containers = {{
    enforcement._namespace_key(enforcement._PROC_ROOT / str(item["state"]["pid"]) / "ns/pid"):
        f'{{item["project"]}}/{{item["name"]}}'
    for item in running if item["type"] == "container"
}}
processes = enforcement._container_processes(containers) if containers else {{}}
workload_processes = sum(len(pids) for pids in processes.values())
cache = monitor._TopologyCheck()
durations = []
ages = []
for index in range(6):
    started = time.monotonic()
    result = monitor.check_once(monitor.DEFAULT_PLAN_PATH, cache)
    if result["state"] != "ok":
        raise RuntimeError(f"Monitor check failed: {{result}}")
    current = monitor.read_status(monitor.DEFAULT_PLAN_PATH, monitor.DEFAULT_STATUS_PATH)
    if current.state != "ok":
        raise RuntimeError(f"Running monitor is unhealthy: {{current}}")
    checked = monitor.datetime.fromisoformat(current.checked_at.replace("Z", "+00:00"))
    ages.append((monitor.datetime.now(monitor.timezone.utc) - checked).total_seconds())
    durations.append(time.monotonic() - started)
    if index < 5:
        time.sleep(max(0, started + monitor.CHECK_INTERVAL_SECONDS - time.monotonic()))
print(json.dumps({{
    "cpus": os.cpu_count(),
    "running_instances": len(running),
    "container_processes": workload_processes,
    "durations_seconds": durations,
    "status_ages_seconds": ages,
}}))
"""
    result = json.loads(ssh(juju, unit, f"sudo -A python3 -c {shlex.quote(script)}"))
    print(f"CPU pool monitor populated-host measurements: {json.dumps(result, sort_keys=True)}")
    assert result["running_instances"] >= 3, result
    assert result["container_processes"] >= 30, result
    assert max(result["durations_seconds"]) < 10, result
    assert max(result["status_ages_seconds"]) <= 30, result
