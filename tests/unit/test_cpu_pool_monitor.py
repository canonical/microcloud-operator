# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json

import pytest

import cpu_planner
import cpu_pool
import cpu_pool_monitor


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


def test_check_irq_policy_detects_effective_affinity_drift(tmp_path, monkeypatch):
    irq_root = tmp_path / "proc" / "irq"
    irq_dir = irq_root / "42"
    irq_dir.mkdir(parents=True)
    (irq_dir / "smp_affinity_list").write_text("0-1\n")
    (irq_dir / "effective_affinity_list").write_text("0-3\n")
    monkeypatch.setattr(cpu_pool, "_IRQ_ROOT", irq_root)
    monkeypatch.setattr(cpu_pool, "_irq_assignments", lambda plan: ({42: "0-1"}, ()))
    monkeypatch.setattr(cpu_pool, "_check_irq_managers", lambda: None)

    limitations = cpu_pool.check_irq_policy(_plan())

    assert limitations == (
        "IRQ 42 effective affinity 0,1,2,3 falls outside requested affinity 0-1",
    )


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
        return ("IRQ 42 cannot be steered",)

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
    monkeypatch.setattr(cpu_pool, "check_irq_policy", lambda plan: ())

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
