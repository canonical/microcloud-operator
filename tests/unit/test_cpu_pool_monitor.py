# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread
from urllib.request import urlopen

import pytest

from cpu_pools import enforcement as cpu_pool
from cpu_pools import irq as cpu_pool_irq
from cpu_pools import monitor as cpu_pool_monitor
from cpu_pools import planner as cpu_planner
from cpu_pools import state as cpu_pool_state


def _plan():
    constraints = cpu_planner.CPUConstraints(
        present_cpus=frozenset(),
        online_cpus=frozenset(),
        parent_effective_cpus=frozenset(),
        allowed_cpus=frozenset(),
        isolated_cpus=frozenset(),
        reserved_cpus=frozenset(),
        online_nodes=frozenset(),
        online_memory_nodes=frozenset(),
        allowed_memory_nodes=frozenset(),
    )
    topology = cpu_planner.HostTopology(
        "amd64",
        (),
        (),
        "boot-id",
        (),
        (),
        constraints,
        (cpu_planner.Device("/dev/sda", 0),),
        (cpu_planner.Device("eth0", 0),),
    )
    pools = (
        cpu_planner.CPUPool("housekeeping", (), ((0, (0, 1)),), ()),
        cpu_planner.CPUPool("lxd", (), ((0, (2, 3)),), (0,)),
        cpu_planner.CPUPool("microceph", (), ((0, (4, 5)),), (0,)),
    )
    return cpu_planner.CPUPlan("test-profile", 1, topology, pools, (), 0, 0)


def test_monitor_plan_round_trip(tmp_path):
    plan_path = tmp_path / "state" / "plan.json"

    cpu_pool_state.write_monitor_plan(_plan(), plan_path)
    loaded = cpu_pool_state.read_monitor_plan(plan_path)

    assert loaded.profile_name == "test-profile"
    assert loaded.profile_version == 1
    assert [(pool.name, pool.cpu_ids_by_numa, pool.memory_nodes) for pool in loaded.pools] == [
        ("housekeeping", ((0, (0, 1)),), ()),
        ("lxd", ((0, (2, 3)),), (0,)),
        ("microceph", ((0, (4, 5)),), (0,)),
    ]
    assert loaded.topology.osd_devices == (cpu_planner.Device("/dev/sda", 0),)
    assert loaded.topology.ovn_devices == (cpu_planner.Device("eth0", 0),)


def test_monitor_plan_rejects_unknown_schema(tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text('{"schema_version": 3}')

    with pytest.raises(cpu_pool.CPUPoolError, match="Unsupported or invalid"):
        cpu_pool_state.read_monitor_plan(plan_path)


@pytest.mark.parametrize(
    "masks",
    [
        [
            {
                "irq": 42,
                "previous": "0",
                "requested": "1",
                "applied": "false",
                "sources": ["/devices/pci/0000:00:01.0"],
                "settle_until": None,
            }
        ],
        [
            {
                "irq": 42,
                "previous": "invalid",
                "requested": "1",
                "applied": False,
                "sources": ["/devices/pci/0000:00:01.0"],
                "settle_until": None,
            }
        ],
        [
            {
                "irq": 42,
                "previous": "0",
                "requested": "1",
                "applied": False,
                "sources": ["/devices/pci/0000:00:01.0"],
                "settle_until": None,
            },
            {
                "irq": 42,
                "previous": "0",
                "requested": "1",
                "applied": True,
                "sources": ["/devices/pci/0000:00:01.0"],
                "settle_until": None,
            },
        ],
    ],
)
def test_monitor_plan_rejects_invalid_irq_masks(masks):
    data = cpu_pool_state.monitor_plan_data(_plan())
    data["irq_masks"] = masks

    with pytest.raises(cpu_pool.CPUPoolError):
        cpu_pool_state.monitor_plan_from_data(data)


def test_check_once_reports_missing_plan(tmp_path):
    record = cpu_pool_monitor.check_once(tmp_path / "missing.json")

    assert record["state"] == "error"
    assert "Cannot read monitored CPU plan" in record["reason"]


def test_monitor_module_runs_from_charm_src(tmp_path):
    status_path = tmp_path / "status.json"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cpu_pools.monitor",
            "--once",
            "--plan-file",
            str(tmp_path / "missing.json"),
            "--status-file",
            str(status_path),
        ],
        cwd=Path(__file__).resolve().parents[2] / "src",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(status_path.read_text())["state"] == "error"


def test_plan_valid_requires_a_recent_successful_status(tmp_path):
    status_path = tmp_path / "status.json"
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    assert cpu_pool_monitor.plan_valid(status_path, now) == 0

    status_path.write_text(
        json.dumps({"state": "ok", "checked_at": (now - timedelta(seconds=30)).isoformat()})
    )
    assert cpu_pool_monitor.plan_valid(status_path, now) == 1

    status_path.write_text(
        json.dumps({"state": "ok", "checked_at": (now - timedelta(seconds=31)).isoformat()})
    )
    assert cpu_pool_monitor.plan_valid(status_path, now) == 0

    status_path.write_text(
        json.dumps({"state": "error", "checked_at": now.isoformat(), "reason": "not exposed"})
    )
    assert cpu_pool_monitor.plan_valid(status_path, now) == 0


def test_plan_valid_rejects_malformed_and_future_timestamps(tmp_path):
    status_path = tmp_path / "status.json"
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    for checked_at in ("invalid", (now + timedelta(seconds=1)).isoformat(), "2026-01-01T00:00:00"):
        status_path.write_text(json.dumps({"state": "ok", "checked_at": checked_at}))
        assert cpu_pool_monitor.plan_valid(status_path, now) == 0


def test_metrics_endpoint_reports_only_the_health_gauge(tmp_path):
    status_path = tmp_path / "status.json"
    now = datetime.now(timezone.utc)
    status_path.write_text(json.dumps({"state": "ok", "checked_at": now.isoformat()}))
    server = cpu_pool_monitor.create_metrics_server(status_path, ("127.0.0.1", 0))
    thread = Thread(target=server.serve_forever)
    thread.start()

    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/metrics", timeout=5) as response:
            body = response.read().decode()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert "microcloud_host_cpu_plan_valid 1" in body
    assert "reason" not in body
    assert "{" not in body


def test_metrics_server_is_gated_by_the_cos_enable_flag(tmp_path, monkeypatch):
    enabled_path = tmp_path / "metrics-enabled"
    monkeypatch.setattr(cpu_pool_monitor, "METRICS_ENABLED_PATH", enabled_path)
    create_server = cpu_pool_monitor.create_metrics_server
    monkeypatch.setattr(
        cpu_pool_monitor,
        "create_metrics_server",
        lambda status_path: create_server(status_path, ("127.0.0.1", 0)),
    )

    assert cpu_pool_monitor._sync_metrics_server(None, tmp_path / "status.json") is None

    cpu_pool_monitor.enable_metrics()
    server = cpu_pool_monitor._sync_metrics_server(None, tmp_path / "status.json")
    assert server is not None

    cpu_pool_monitor.disable_metrics()
    assert cpu_pool_monitor._sync_metrics_server(server, tmp_path / "status.json") is None


def _monitor_irq_state(settle_until):
    source = "/devices/pci0000:00/0000:01:00.0"
    return cpu_pool_irq.IRQPolicyState(
        (cpu_pool_irq.IRQMask(42, "0-3", "0-1", True, (source,), settle_until),),
        (),
    )


def _monitor_irq_inventory(plan):
    source = "/devices/pci0000:00/0000:01:00.0"
    return cpu_pool_irq.IRQInventory((cpu_pool_irq.IRQAssignment(42, "0-1", (source,)),), ())


def test_check_irq_policy_reports_effective_affinity_during_settling_period(tmp_path, monkeypatch):
    irq_root = tmp_path / "proc" / "irq"
    irq_dir = irq_root / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    (irq_dir / "effective_affinity_list").write_text("0-3\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_root)
    monkeypatch.setattr(cpu_pool_irq, "_irq_inventory", _monitor_irq_inventory)
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)

    state = _monitor_irq_state((datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
    check = cpu_pool_irq.check_irq_policy(_plan(), state.masks)

    assert not check.errors
    assert check.warnings == (
        "IRQ 42 effective affinity 0,1,2,3 falls outside requested affinity 0-1; "
        "migration may be pending",
    )


def test_monitor_reports_effective_mismatch_until_it_resolves(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    state = _monitor_irq_state((datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
    cpu_pool_state.write_monitor_plan(_plan(), plan_path, state)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    effective = irq_dir / "effective_affinity_list"
    effective.write_text("2\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    monkeypatch.setattr(cpu_pool_irq, "_irq_inventory", _monitor_irq_inventory)
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)

    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "ok"
    assert "migration may be pending" in record["warnings"][0]

    effective.write_text("0\n")
    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "ok"
    assert "warnings" not in record

    effective.write_text("2\n")
    expired = _monitor_irq_state((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    cpu_pool_state.write_monitor_plan(_plan(), plan_path, expired)
    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "error"
    assert "after the settling period" in record["errors"][0]

    (irq_dir / "smp_affinity_list").write_text("2\n")
    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "error"
    assert "requested affinity differs" in record["errors"][0]


def test_monitor_reports_unreadable_effective_affinity_as_error(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    state = _monitor_irq_state((datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
    cpu_pool_state.write_monitor_plan(_plan(), plan_path, state)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    monkeypatch.setattr(cpu_pool_irq, "_irq_inventory", _monitor_irq_inventory)
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)

    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "error"
    assert "Cannot verify effective affinity" in record["errors"][0]


def test_check_once_reports_cpu_and_irq_failures(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    cpu_pool_state.write_monitor_plan(_plan(), plan_path)
    calls = []

    def verify(plan):
        calls.append("cpu")
        raise cpu_pool.CPUPoolError(
            "lxd effective CPU set differs from plan",
            status={
                "group": "lxd",
                "reason": "effective CPU set differs from plan",
                "desired_cpus": "2,3",
                "effective_cpus": "2",
            },
        )

    def verify_irqs(plan):
        calls.append("irq")
        return cpu_pool_irq.IRQPolicyCheck(("IRQ 42 cannot be steered",), ())

    monkeypatch.setattr(cpu_pool, "verify", verify)
    monkeypatch.setattr(cpu_pool_irq, "check_irq_policy", verify_irqs)

    record = cpu_pool_monitor.check_once(plan_path)

    assert calls == ["cpu", "irq"]
    assert record["state"] == "error"
    assert record["profile_name"] == "test-profile"
    assert record["group"] == "lxd"
    assert record["desired_cpus"] == "2,3"
    assert record["effective_cpus"] == "2"
    assert record["reason"] == "effective CPU set differs from plan"
    assert record["errors"] == [
        "lxd effective CPU set differs from plan",
        "IRQ policy limitation: IRQ 42 cannot be steered",
    ]


def test_once_command_writes_success_status(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "run" / "status.json"
    cpu_pool_state.write_monitor_plan(_plan(), plan_path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(
        cpu_pool_irq, "check_irq_policy", lambda plan: cpu_pool_irq.IRQPolicyCheck((), ())
    )

    result = cpu_pool_monitor.main(
        [
            "--plan-file",
            str(plan_path),
            "--status-file",
            str(status_path),
            "--once",
        ]
    )

    assert result == 0
    assert json.loads(status_path.read_text())["state"] == "ok"


def test_once_command_reports_irq_warning_without_failing(tmp_path, monkeypatch, caplog):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "status.json"
    cpu_pool_state.write_monitor_plan(_plan(), plan_path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(
        cpu_pool_irq,
        "check_irq_policy",
        lambda plan: cpu_pool_irq.IRQPolicyCheck((), ("IRQ 42 effective affinity differs",)),
    )

    result = cpu_pool_monitor.main(
        ["--plan-file", str(plan_path), "--status-file", str(status_path), "--once"]
    )

    assert result == 0
    assert json.loads(status_path.read_text())["warnings"] == [
        "IRQ policy limitation: IRQ 42 effective affinity differs"
    ]
    assert cpu_pool_monitor.plan_valid(status_path) == 1
    assert "IRQ 42 effective affinity differs" in caplog.text
