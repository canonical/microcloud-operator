# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Thread
from urllib.request import urlopen

import pytest

import cpu_planner
import cpu_pool
import cpu_pool_monitor


@pytest.fixture(autouse=True)
def recorded_topology(monkeypatch):
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda plan: _plan().topology)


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


def test_monitor_reports_topology_and_constraint_changes(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "check_irq_policy", lambda plan: cpu_pool.IRQPolicyCheck((), ()))
    topology = _plan().topology
    constraints = replace(topology.constraints, isolated_cpus=frozenset({0}))
    monkeypatch.setattr(
        cpu_pool,
        "_collect_applied_topology",
        lambda plan: replace(topology, constraints=constraints),
    )

    record = cpu_pool_monitor.check_once(path)

    assert record["state"] == "error"
    assert "topology or constraints changed" in record["reason"]


@pytest.mark.parametrize(
    "error", [cpu_planner.CPUPlannerError("sysfs failure"), OSError("denied")]
)
def test_monitor_reports_topology_collection_failure(tmp_path, monkeypatch, error):
    path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "check_irq_policy", lambda plan: cpu_pool.IRQPolicyCheck((), ()))

    def fail(plan):
        raise error

    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", fail)
    record = cpu_pool_monitor.check_once(path)
    assert record["state"] == "error"
    assert str(error) in record["reason"]


def test_monitor_rejects_missing_topology_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(cpu_pool.monitor_plan_data(_plan())))
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "check_irq_policy", lambda plan: cpu_pool.IRQPolicyCheck((), ()))

    assert "no recorded topology snapshot" in cpu_pool_monitor.check_once(path)["reason"]


def test_monitor_plan_round_trip(tmp_path):
    plan_path = tmp_path / "state" / "plan.json"

    cpu_pool.write_monitor_plan(_plan(), plan_path)
    loaded = cpu_pool.read_monitor_plan(plan_path)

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
    plan_path.write_text('{"schema_version": 2}')

    with pytest.raises(cpu_pool.CPUPoolError, match="Unsupported or invalid"):
        cpu_pool.read_monitor_plan(plan_path)


@pytest.mark.parametrize(
    "masks",
    [
        [{"irq": 42, "previous": "0", "requested": "1", "applied": "false"}],
        [{"irq": 42, "previous": "invalid", "requested": "1", "applied": False}],
        [
            {"irq": 42, "previous": "0", "requested": "1", "applied": False},
            {"irq": 42, "previous": "0", "requested": "1", "applied": True},
        ],
    ],
)
def test_monitor_plan_rejects_invalid_irq_masks(masks):
    data = cpu_pool.monitor_plan_data(_plan())
    data["irq_masks"] = masks

    with pytest.raises(cpu_pool.CPUPoolError):
        cpu_pool.monitor_plan_from_data(data)


def test_check_once_reports_missing_plan(tmp_path):
    record = cpu_pool_monitor.check_once(tmp_path / "missing.json")

    assert record["state"] == "error"
    assert "Cannot read monitored CPU plan" in record["reason"]


def test_check_once_timestamps_before_reading_plan(tmp_path, monkeypatch):
    observed = []
    monkeypatch.setattr(cpu_pool_monitor, "_checked_at", lambda: observed.append("time") or "now")

    def missing(path):
        observed.append("read")
        raise cpu_pool.CPUPoolError("missing plan")

    monkeypatch.setattr(cpu_pool, "read_monitor_data", missing)
    record = cpu_pool_monitor.check_once(tmp_path / "plan.json")
    assert observed == ["time", "read"]
    assert record["checked_at"] == "now"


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


def test_read_status_requires_a_fresh_result_for_the_recorded_profile(tmp_path):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "status.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    record = {
        "state": "ok",
        "checked_at": now.isoformat(),
        "profile_name": "test-profile",
        "profile_version": 1,
        "warnings": ["IRQ cannot be steered"],
    }
    status_path.write_text(json.dumps(record))
    result = cpu_pool_monitor.read_status(plan_path, status_path, now)
    assert result.state == "ok"
    assert result.warnings == ("IRQ cannot be steered",)

    record["profile_version"] = 2
    status_path.write_text(json.dumps(record))
    with pytest.raises(cpu_pool.CPUPoolError, match="has not checked"):
        cpu_pool_monitor.read_status(plan_path, status_path, now)

    record["profile_version"] = 1
    record["checked_at"] = (now - timedelta(seconds=31)).isoformat()
    status_path.write_text(json.dumps(record))
    with pytest.raises(cpu_pool.CPUPoolError, match="stale"):
        cpu_pool_monitor.read_status(plan_path, status_path, now)


def test_verify_status_reports_monitor_errors(tmp_path):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "status.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    status_path.write_text(
        json.dumps(
            {
                "state": "error",
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "profile_name": "test-profile",
                "profile_version": 1,
                "errors": ["LXD partition is invalid"],
            }
        )
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="LXD partition is invalid"):
        cpu_pool_monitor.verify_status(plan_path, status_path)


@pytest.mark.parametrize("old_state", ["missing", "pre-plan", "ok", "error", "equal"])
def test_verify_status_waits_for_check_started_after_setup(tmp_path, monkeypatch, old_state):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "status.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    now = datetime.now(timezone.utc)
    not_before = now - timedelta(seconds=1)
    fresh = {
        "state": "ok",
        "checked_at": now.isoformat(),
        "profile_name": "test-profile",
        "profile_version": 1,
    }
    if old_state != "missing":
        old = dict(fresh, checked_at=(now - timedelta(seconds=2)).isoformat())
        if old_state == "equal":
            old["checked_at"] = not_before.isoformat()
        if old_state in ("pre-plan", "error"):
            old.update(state="error", errors=["old error"])
        if old_state == "pre-plan":
            del old["profile_name"]
            del old["profile_version"]
        status_path.write_text(json.dumps(old))

    sleeps = []

    def publish_fresh(delay):
        sleeps.append(delay)
        status_path.write_text(json.dumps(fresh))

    monkeypatch.setattr(cpu_pool_monitor.time, "sleep", publish_fresh)
    cpu_pool_monitor.verify_status(plan_path, status_path, not_before)
    assert len(sleeps) == 1


def test_verify_status_reports_fresh_monitor_error_without_waiting(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    status_path = tmp_path / "status.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    now = datetime.now(timezone.utc)
    status_path.write_text(
        json.dumps(
            {
                "state": "error",
                "checked_at": now.isoformat(),
                "profile_name": "test-profile",
                "profile_version": 1,
                "errors": ["LXD partition is invalid"],
            }
        )
    )
    sleep = pytest.fail
    monkeypatch.setattr(cpu_pool_monitor.time, "sleep", sleep)

    with pytest.raises(cpu_pool.CPUPoolError, match="LXD partition is invalid"):
        cpu_pool_monitor.verify_status(plan_path, status_path, now - timedelta(seconds=1))


def test_verify_status_times_out_with_monitor_failure(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    monkeypatch.setattr(cpu_pool_monitor, "CHECK_INTERVAL_SECONDS", 0)

    with pytest.raises(
        cpu_pool.CPUPoolError, match="Timed out waiting.*Cannot read CPU pool monitor status"
    ):
        cpu_pool_monitor.verify_status(plan_path, tmp_path / "missing", datetime.now(timezone.utc))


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


def test_check_irq_policy_detects_effective_affinity_drift(tmp_path, monkeypatch):
    irq_root = tmp_path / "proc" / "irq"
    irq_dir = irq_root / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    (irq_dir / "effective_affinity_list").write_text("0-3\n")
    monkeypatch.setattr(cpu_pool, "_IRQ_ROOT", irq_root)
    monkeypatch.setattr(cpu_pool, "_irq_assignments", lambda plan: ({42: "0-1"}, ()))
    monkeypatch.setattr(cpu_pool, "_check_irq_managers", lambda: None)

    check = cpu_pool.check_irq_policy(_plan())

    assert not check.errors
    assert check.warnings == (
        "IRQ 42 effective affinity 0,1,2,3 falls outside requested affinity 0-1; "
        "migration may be pending",
    )


def test_monitor_reports_effective_mismatch_until_it_resolves(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    effective = irq_dir / "effective_affinity_list"
    effective.write_text("2\n")
    monkeypatch.setattr(cpu_pool, "_IRQ_ROOT", irq_dir.parent)
    monkeypatch.setattr(cpu_pool, "_irq_assignments", lambda plan: ({42: "0-1"}, ()))
    monkeypatch.setattr(cpu_pool, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)

    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "ok"
    assert "migration may be pending" in record["warnings"][0]

    effective.write_text("0\n")
    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "ok"
    assert "warnings" not in record

    (irq_dir / "smp_affinity_list").write_text("2\n")
    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "error"
    assert "requested affinity differs" in record["errors"][0]


def test_monitor_reports_unreadable_effective_affinity_as_error(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    monkeypatch.setattr(cpu_pool, "_IRQ_ROOT", irq_dir.parent)
    monkeypatch.setattr(cpu_pool, "_irq_assignments", lambda plan: ({42: "0-1"}, ()))
    monkeypatch.setattr(cpu_pool, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)

    record = cpu_pool_monitor.check_once(plan_path)
    assert record["state"] == "error"
    assert "Cannot verify effective affinity" in record["errors"][0]


def test_check_once_reports_cpu_and_irq_failures(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    cpu_pool.write_monitor_plan(_plan(), plan_path)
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
        return cpu_pool.IRQPolicyCheck(("IRQ 42 cannot be steered",), ())

    monkeypatch.setattr(cpu_pool, "verify", verify)
    monkeypatch.setattr(cpu_pool, "check_irq_policy", verify_irqs)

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
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "check_irq_policy", lambda plan: cpu_pool.IRQPolicyCheck((), ()))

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
    cpu_pool.write_monitor_plan(_plan(), plan_path)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(
        cpu_pool,
        "check_irq_policy",
        lambda plan: cpu_pool.IRQPolicyCheck((), ("IRQ 42 effective affinity differs",)),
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
