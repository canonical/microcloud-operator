# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import errno
import hashlib
import json
import os
import stat
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest

from cpu_pools import enforcement as cpu_pool
from cpu_pools import irq as cpu_pool_irq
from cpu_pools import monitor as cpu_pool_monitor
from cpu_pools import planner as cpu_planner
from cpu_pools import state as cpu_pool_state


def test_ensure_monitor_installs_and_starts_template(tmp_path, monkeypatch):
    charm_dir = tmp_path / "charm"
    (charm_dir / "src" / "cpu_pools").mkdir(parents=True)
    (charm_dir / "src" / "cpu_pools" / "monitor.service").write_text("owned template")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", systemd)
    commands = []

    def run(command):
        commands.append(command)
        return "active" if command[1] == "is-active" else ""

    monkeypatch.setattr(cpu_pool, "_run", run)
    cpu_pool.ensure_monitor("microcloud/2", charm_dir)
    assert (systemd / cpu_pool._MONITOR_UNIT).read_text() == "owned template"
    assert commands == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "microcloud-cpu-pool-monitor@microcloud-2.service"],
        ["systemctl", "is-active", "microcloud-cpu-pool-monitor@microcloud-2.service"],
    ]


@pytest.mark.parametrize(
    ("operation", "command"),
    [
        (lambda unit, charm: cpu_pool.restart_monitor(unit, charm), ["systemctl", "try-restart"]),
        (lambda unit, charm: cpu_pool.remove_monitor(unit), ["systemctl", "disable", "--now"]),
    ],
)
def test_monitor_lifecycle_only_affects_this_unit(tmp_path, monkeypatch, operation, command):
    charm_dir = tmp_path / "charm"
    (charm_dir / "src" / "cpu_pools").mkdir(parents=True)
    source = charm_dir / "src" / "cpu_pools" / "monitor.service"
    source.write_text("owned template")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    template = systemd / cpu_pool._MONITOR_UNIT
    template.write_text(source.read_text())
    (systemd / ".microcloud-cpu-pool-monitor-template.json").write_text(
        json.dumps({"digests": [hashlib.sha256(template.read_bytes()).hexdigest()]})
    )
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", systemd)
    commands = []
    monkeypatch.setattr(cpu_pool, "_run", lambda cmd: commands.append(cmd))

    operation("microcloud/2", charm_dir)

    assert commands == [command + ["microcloud-cpu-pool-monitor@microcloud-2.service"]]
    assert template.exists()


@pytest.mark.parametrize(
    "operation",
    [
        lambda unit, charm: cpu_pool.restart_monitor(unit, charm),
        lambda unit, charm: cpu_pool.remove_monitor(unit),
    ],
)
def test_monitor_lifecycle_refuses_unowned_template(tmp_path, monkeypatch, operation):
    charm_dir = tmp_path / "charm"
    (charm_dir / "src" / "cpu_pools").mkdir(parents=True)
    (charm_dir / "src" / "cpu_pools" / "monitor.service").write_text("owned")
    (tmp_path / cpu_pool._MONITOR_UNIT).write_text("different")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    with patch.object(cpu_pool, "_run") as run:
        with pytest.raises(cpu_pool.CPUPoolError, match="Unowned CPU monitor service"):
            operation("microcloud/0", charm_dir)
    run.assert_not_called()


@pytest.mark.parametrize(
    "operation",
    [
        lambda unit, charm: cpu_pool.restart_monitor(unit, charm),
        lambda unit, charm: cpu_pool.remove_monitor(unit),
    ],
)
def test_monitor_lifecycle_ignores_absent_template(tmp_path, monkeypatch, operation):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    with patch.object(cpu_pool, "_run") as run:
        operation("microcloud/0", tmp_path)
    run.assert_not_called()


@pytest.mark.parametrize(
    "suffix", ["", ".transaction", ".recovery", ".components", ".maintenance"]
)
def test_initial_setup_state_detects_interrupted_or_recorded_policy(tmp_path, monkeypatch, suffix):
    path = tmp_path / "plan.json"
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", path)
    assert not cpu_pool.has_initial_setup_state()
    path.with_name(path.name + suffix).touch()
    assert cpu_pool.has_initial_setup_state()


def test_initial_setup_intent_preserves_existing_component_intents(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    cpu_pool.record_initial_setup_intent()
    assert cpu_pool.has_initial_setup_state()
    assert not cpu_pool.pending_component_installs()

    cpu_pool.record_component_install("microceph")
    cpu_pool.record_initial_setup_intent()
    assert cpu_pool.pending_component_installs() == {"microceph"}


@pytest.mark.parametrize("contents", ['{"schema_version": 1, "components": ["invalid"]}', "bad"])
def test_initial_setup_intent_rejects_invalid_existing_state(tmp_path, monkeypatch, contents):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    cpu_pool._component_installs_path().write_text(contents)
    with pytest.raises(cpu_pool.CPUPoolError, match="CPU pool component state"):
        cpu_pool.record_initial_setup_intent()


def test_initial_setup_intent_rejects_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    cpu_pool._component_installs_path().symlink_to(tmp_path / "missing")

    with pytest.raises(cpu_pool.CPUPoolError, match="component state is a symlink"):
        cpu_pool.record_initial_setup_intent()


@pytest.mark.parametrize(
    "contents,removed",
    [("original", True), ("updated", True), ("external", False), ("symlink", False)],
)
def test_live_cleanup_preserves_external_dropin(tmp_path, monkeypatch, contents, removed):
    from tests.integration import test_cpu_pool

    dropin = tmp_path / "slice.d" / "test.conf"
    dropin.parent.mkdir()
    if contents == "symlink":
        dropin.symlink_to(tmp_path / "missing")
    else:
        dropin.write_text(contents)
    monkeypatch.setattr(cpu_pool, "_dropin_path", lambda name: dropin)
    monkeypatch.setattr(test_cpu_pool, "_unit_active", lambda unit: False)
    monkeypatch.setattr(test_cpu_pool, "_configured_lxd_cpu_pool", lambda: "")
    monkeypatch.setattr(test_cpu_pool, "_lxd_cpu_pool", lambda: "")
    monkeypatch.setattr(test_cpu_pool.snap, "quota_groups", lambda: frozenset())

    def run(*args, **kwargs):
        if args[:2] == ("lxc", "list"):
            return "[]"
        if args[:2] == ("systemctl", "show"):
            return "LoadState=loaded\nActiveState=inactive"
        return "active" if args[:2] == ("systemctl", "is-active") else ""

    monkeypatch.setattr(test_cpu_pool, "_run", run)

    if removed:
        test_cpu_pool._cleanup_lxd_cpu_test("original", "2,3", "updated")
        assert not dropin.exists()
    else:
        with pytest.raises(AssertionError, match="refusing to remove changed drop-in"):
            test_cpu_pool._cleanup_lxd_cpu_test("original", "2,3", "updated")
        if contents == "symlink":
            assert dropin.is_symlink()
        else:
            assert dropin.read_text() == "external"


def _irq_plan():
    plan = _plan()
    constraints = replace(
        plan.topology.constraints,
        online_cpus=frozenset(range(8)),
    )
    topology = replace(
        plan.topology,
        constraints=constraints,
        osd_devices=(cpu_planner.Device("/dev/test-osd", 0),),
        ovn_devices=(cpu_planner.Device("eth0", 1),),
        network_devices=(cpu_planner.Device("eth0", 1),),
    )
    housekeeping = replace(
        plan.pools[0],
        cpu_ids_by_numa=((0, (0, 1)), (1, (6, 7))),
    )
    return replace(plan, topology=topology, pools=(housekeeping, *plan.pools[1:]))


def _prepare_irq_files(tmp_path, monkeypatch):
    sysfs_root = tmp_path / "sys"
    devices = sysfs_root / "devices"
    possible_cpus = devices / "system/cpu/possible"
    possible_cpus.parent.mkdir(parents=True)
    possible_cpus.write_text("0-7\n")
    (possible_cpus.parent / "present").write_text("0-7\n")
    block_device = devices / "pci0000:00" / "0000:01:00.0" / "virtio0" / "block" / "sda"
    block_device.mkdir(parents=True)
    block_controller = block_device.parents[2]
    (block_controller / "class").write_text("0x010000\n")
    block_irq_dir = block_controller / "msi_irqs"
    block_irq_dir.mkdir()
    (block_irq_dir / "40").touch()
    (block_irq_dir / "41").touch()

    bridge = devices / "pci0000:00" / "0000:00:01.0"
    bridge.mkdir(parents=True)
    (bridge / "class").write_text("0x060400\n")
    (bridge / "msi_irqs").mkdir()
    (bridge / "msi_irqs" / "99").touch()
    network_controller = bridge / "0000:02:00.0"
    network_controller.mkdir()
    (network_controller / "class").write_text("0x020000\n")
    network_device = network_controller / "virtio1"
    network_device.mkdir()
    network_irq_dir = network_controller / "msi_irqs"
    network_irq_dir.mkdir()
    (network_irq_dir / "42").touch()

    (sysfs_root / "dev/block").mkdir(parents=True)
    (sysfs_root / "dev/block/8:0").symlink_to(block_device)
    network_link = sysfs_root / "class/net/eth0/device"
    network_link.parent.mkdir(parents=True)
    network_link.symlink_to(network_device)
    monkeypatch.setattr(cpu_pool_irq, "_SYSFS_ROOT", sysfs_root)

    proc_root = tmp_path / "proc"
    irq_root = proc_root / "irq"
    (irq_root / "default_smp_affinity_list").parent.mkdir(parents=True)
    (irq_root / "default_smp_affinity_list").write_text("0-7\n")
    for irq in (40, 41, 42):
        irq_dir = irq_root / str(irq)
        irq_dir.mkdir()
        (irq_dir / "smp_affinity_list").write_text("0-7\n")
        (irq_dir / "effective_affinity_list").write_text("0-7\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_root)
    monkeypatch.setattr(cpu_pool_irq, "_PROC_ROOT", proc_root)

    def run(command):
        if "--property=ActiveState,UnitFileState" in command:
            return "ActiveState=inactive\nUnitFileState=disabled"
        return "disabled" if "--property=UnitFileState" in command else "inactive"

    monkeypatch.setattr(cpu_pool_irq, "_run", run)

    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if str(path) == "/dev/test-osd":
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 0))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(cpu_pool_irq.os, "stat", fake_stat)
    return irq_root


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
    topology = cpu_planner.HostTopology("amd64", (), "", (), (), constraints, (), (), ())

    def pool(name, node, cpus, memory_nodes):
        return cpu_planner.CPUPool(
            name,
            (),
            ((node, cpus),) if cpus else (),
            memory_nodes,
        )

    return cpu_planner.CPUPlan(
        "test",
        1,
        topology,
        (
            pool("housekeeping", 0, (6, 7), ()),
            pool("lxd", 0, (2, 3), (0,)),
            pool("microceph", 0, (0, 1), (0,)),
            pool("microovn", 1, (4, 5), (1,)),
        ),
        (),
        0,
        0,
    )


def test_replan_uses_recorded_siblings_if_current_topology_is_incomplete(tmp_path, monkeypatch):
    plan = _plan()
    cache = cpu_planner.CacheDomain(3, (0, 1))
    core = cpu_planner.PhysicalCore(0, 0, 0, 0, (0, 1), cache, ())
    constraints = replace(
        plan.topology.constraints,
        present_cpus=frozenset({0, 1}),
        online_cpus=frozenset({0, 1}),
        allowed_cpus=frozenset({0, 1}),
    )
    topology = replace(
        plan.topology,
        cpu_models=(("model name", "Test CPU"),),
        boot_id="32b5eeb0-4b89-400e-8e38-0ddc91b65a59",
        cores=(core,),
        cache_domains=(cache,),
        constraints=constraints,
        ovn_devices=(cpu_planner.Device("eth0", 0, (1, "/sys/net/eth0", "/sys/dev/eth0")),),
        network_devices=(
            cpu_planner.Device("eth0", 0, (1, "/sys/net/eth0", "/sys/dev/eth0")),
            cpu_planner.Device("mgmt0", 0, (2, "/sys/net/mgmt0", "/sys/dev/mgmt0")),
        ),
    )
    plan = replace(plan, topology=topology)
    path = tmp_path / "plan.json"
    data = cpu_pool.monitor_plan_data(plan, cpu_pool_irq.IRQPolicyState((), ()))
    data.update(setup_state="verified", full_plan=cpu_pool._json_data(asdict(plan)))
    cpu_pool.write_json_atomic(path, data)
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", path)
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    for spec in cpu_pool._pool_specs(plan):
        dropin = cpu_pool._dropin_path(spec.quota_group)
        dropin.parent.mkdir(parents=True)
        dropin.write_text(cpu_pool._dropin_contents(spec.memory_nodes))
    monkeypatch.setattr(
        cpu_pool.snap, "quota_groups", lambda: frozenset({"lxdcpu", "cephcpu", "ovncpu"})
    )
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: True)
    monkeypatch.setattr(cpu_pool, "_run", lambda command: "")
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        if "previous" not in kwargs:
            raise cpu_planner.CPUPlannerError("offline siblings are missing")
        return plan.topology

    monkeypatch.setattr(cpu_planner, "collect_host_topology", collect)
    monkeypatch.setattr(cpu_planner, "validated_cpu_plan", lambda topology, **kwargs: plan)

    assert (
        cpu_pool.replan(
            frozenset({"lxd", "microceph", "microovn"}), (), ("eth0",), ("eth0", "mgmt0")
        )
        == plan
    )
    assert calls[0]["ovn_devices"] == ("eth0",)
    assert calls[0]["network_devices"] == ("eth0", "mgmt0")
    assert calls[1]["previous"] == plan.topology


@pytest.mark.parametrize("network_value", ["missing", None])
def test_recorded_topology_rejects_missing_irq_inventory(network_value):
    plan = _plan()
    nic = cpu_planner.Device("eth0", 0, (5, "/sys/net/eth0", "/sys/dev/eth0"))
    plan = replace(plan, topology=replace(plan.topology, ovn_devices=(nic,)))
    data = {"full_plan": cpu_pool._json_data(asdict(plan))}
    topology = data["full_plan"]["topology"]
    if network_value == "missing":
        del topology["network_devices"]
    else:
        topology["network_devices"] = network_value
    with pytest.raises(cpu_pool.CPUPoolError, match="network IRQ devices"):
        cpu_pool._recorded_topology(data)


def test_applied_topology_recollects_irq_only_network_devices(monkeypatch):
    plan = _plan()
    ovn = cpu_planner.Device("ovn0", 0)
    management = cpu_planner.Device("mgmt0", 1)
    plan = replace(
        plan,
        topology=replace(plan.topology, ovn_devices=(ovn,), network_devices=(ovn, management)),
    )
    monitor_plan = cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(plan))
    calls = []
    monkeypatch.setattr(cpu_pool, "_owned_cgroups", lambda _: frozenset())
    monkeypatch.setattr(
        cpu_planner,
        "collect_host_topology",
        lambda **kwargs: calls.append(kwargs) or plan.topology,
    )
    cpu_pool._collect_applied_topology(monitor_plan)
    assert calls[0]["ovn_devices"] == ("ovn0",)
    assert calls[0]["network_devices"] == ("ovn0", "mgmt0")


def test_recorded_setup_checks_both_network_inventories(tmp_path, monkeypatch):
    ovn = cpu_planner.Device("ovn0", 0)
    management = cpu_planner.Device("mgmt0", 1)
    plan = _plan()
    plan = replace(
        plan,
        topology=replace(plan.topology, ovn_devices=(ovn,), network_devices=(ovn, management)),
    )
    path = tmp_path / "plan.json"
    data = cpu_pool.monitor_plan_data(plan, cpu_pool_irq.IRQPolicyState((), ()))
    data.update(
        setup_state="verified",
        full_plan=cpu_pool._json_data(asdict(plan)),
        topology_snapshot=cpu_pool._snapshot_data(plan.topology),
    )
    cpu_pool.write_json_atomic(path, data)
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", path)
    monkeypatch.setattr(cpu_pool, "verify", lambda _: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda _: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda _: None)
    monkeypatch.setattr(
        cpu_pool_irq, "check_irq_policy", lambda _: cpu_pool_irq.IRQPolicyCheck((), ())
    )
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda *args: plan.topology)
    components = frozenset({"lxd", "microceph", "microovn"})
    assert cpu_pool.verify_recorded_setup(components, (), ("ovn0",), ("ovn0", "mgmt0"))
    for ovn_nics, network_nics in (
        (("ovn0",), ("ovn0",)),
        (("mgmt0",), ("ovn0", "mgmt0")),
    ):
        with pytest.raises(cpu_pool.CPUPoolError, match="device inputs changed"):
            cpu_pool.verify_recorded_setup(components, (), ovn_nics, network_nics)


def test_replan_refuses_changed_owned_controls(tmp_path, monkeypatch):
    plan = _plan()
    path = tmp_path / "plan.json"
    data = cpu_pool.monitor_plan_data(plan, cpu_pool_irq.IRQPolicyState((), ()))
    data.update(setup_state="verified", full_plan=cpu_pool._json_data(asdict(plan)))
    cpu_pool.write_json_atomic(path, data)
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", path)
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    monkeypatch.setattr(
        cpu_pool.snap, "quota_groups", lambda: frozenset({"lxdcpu", "cephcpu", "ovncpu"})
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot inspect CPU controls"):
        cpu_pool.replan(frozenset({"lxd", "microceph", "microovn"}), (), ())


def test_ensure_monitor_installs_package_service_file(tmp_path, monkeypatch):
    charm_dir = tmp_path / "charm"
    source = charm_dir / "src" / "cpu_pools" / "monitor.service"
    source.parent.mkdir(parents=True)
    source.write_text("monitor service")
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", systemd_dir)
    commands = []
    monkeypatch.setattr(
        cpu_pool, "_run", lambda command, **kwargs: commands.append(command) or "active"
    )

    cpu_pool.ensure_monitor("microcloud/0", charm_dir)

    assert (systemd_dir / cpu_pool._MONITOR_UNIT).read_text() == "monitor service"
    assert ["systemctl", "daemon-reload"] in commands
    assert [
        "systemctl",
        "enable",
        "--now",
        "microcloud-cpu-pool-monitor@microcloud-0.service",
    ] in commands


def test_initial_setup_persists_only_after_verification(tmp_path, monkeypatch):
    plan = _plan()
    path = tmp_path / "plan.json"
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", path)
    calls = []
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: calls.append("preflight"))
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: calls.append("apply"))
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: calls.append(command[0]))
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: calls.append("verify"))
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: calls.append("quotas"))
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: calls.append("verify-lxd"))
    state = cpu_pool_irq.IRQPolicyState((), ())
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", lambda plan: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda plan: plan.topology)

    cpu_pool.apply_initial_setup(plan)

    data = json.loads(path.read_text())
    assert data["setup_state"] == "verified"
    assert data["full_plan"]["profile_name"] == plan.profile_name
    assert calls.index("verify") > calls.index("apply")
    assert calls.index("verify-lxd") > calls.index("verify")


def test_initial_setup_records_and_reports_unsteerable_irqs(tmp_path, monkeypatch, caplog):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda *args: plan.topology)
    monkeypatch.setattr(
        cpu_pool_irq,
        "_irq_inventory",
        lambda plan: cpu_pool_irq.IRQInventory(
            (cpu_pool_irq.IRQAssignment(42, "0,1", ("controller",)),), ()
        ),
    )
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool_irq, "_read_default_irq_affinity", lambda: frozenset(range(8)))
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    requested = irq_dir / "smp_affinity_list"
    requested.write_text("0-7\n")
    (irq_dir / "effective_affinity_list").write_text("2\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})

    def reject_affinity(irq, affinity):
        raise cpu_pool.CPUPoolError("Cannot set IRQ affinity") from OSError(
            errno.EINVAL, "unsteerable"
        )

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", reject_affinity)

    cpu_pool.apply_initial_setup(plan)

    data = json.loads(cpu_pool._PLAN_PATH.read_text())
    assert any("IRQ 42 cannot be steered" in item for item in data["irq_limitations"])
    assert data["irq_masks"][0]["applied"] is False
    assert "IRQ 42 cannot be steered" in caplog.text
    components = frozenset({"lxd", "microceph", "microovn"})
    assert cpu_pool.verify_recorded_setup(components, (), ())
    record = cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH)
    assert record["state"] == "ok"
    assert any("IRQ 42 cannot be steered" in item for item in record["warnings"])

    requested.write_text("3\n")
    with pytest.raises(cpu_pool.CPUPoolError, match="affinity changed outside"):
        cpu_pool.verify_recorded_setup(components, (), ())
    record = cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH)
    assert record["state"] == "error"
    assert "affinity changed outside" in record["reason"]


@pytest.mark.parametrize("change", ["architecture", "allowed", "unowned-parent"])
def test_initial_setup_rolls_back_if_applied_topology_changed(tmp_path, monkeypatch, change):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    state = cpu_pool_irq.IRQPolicyState((), ())
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", lambda plan: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    restored = []
    monkeypatch.setattr(
        cpu_pool_irq, "restore_irq_policy", lambda plan, state: restored.append(state)
    )
    topology = plan.topology
    if change == "architecture":
        topology = replace(topology, architecture="changed")
    elif change == "allowed":
        topology = replace(
            topology, constraints=replace(topology.constraints, allowed_cpus=frozenset({9}))
        )
    else:
        topology = replace(
            topology,
            constraints=replace(topology.constraints, parent_effective_cpus=frozenset({9})),
        )
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda plan: topology)

    with pytest.raises(cpu_pool.CPUPoolError, match="topology or constraints changed"):
        cpu_pool.apply_initial_setup(plan)

    assert restored == [state]
    assert not cpu_pool._PLAN_PATH.exists()


def test_initial_setup_allows_parent_effective_change_for_owned_cpus(tmp_path, monkeypatch):
    plan = _plan()
    constraints = replace(plan.topology.constraints, parent_effective_cpus=frozenset({2, 6}))
    plan = replace(plan, topology=replace(plan.topology, constraints=constraints))
    applied = replace(
        plan.topology,
        constraints=replace(constraints, parent_effective_cpus=frozenset({6})),
    )
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    state = cpu_pool_irq.IRQPolicyState((), ())
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", lambda plan: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda plan: applied)

    cpu_pool.apply_initial_setup(plan)

    assert json.loads(cpu_pool._PLAN_PATH.read_text())["setup_state"] == "verified"


def test_initial_setup_restores_lxd_after_verification_failure(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    commands = []
    option = [""]

    def run(command, **kwargs):
        commands.append(command)
        if command[:3] == ["snap", "set", "lxd"]:
            option[0] = command[3].removeprefix("cpus=")
        if command[:3] == ["snap", "unset", "lxd"]:
            option[0] = ""
        return ""

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: option[0])
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})

    def fail(plan):
        raise cpu_pool.CPUPoolError("invalid partition")

    monkeypatch.setattr(cpu_pool, "verify", fail)
    with pytest.raises(cpu_pool.CPUPoolError, match="invalid partition"):
        cpu_pool.apply_initial_setup(plan)

    assert ["snap", "unset", "lxd", "cpus"] in commands
    assert ["systemctl", "start", "snap.lxd.daemon.service"] in commands
    assert not cpu_pool._PLAN_PATH.exists()


def test_initial_setup_refuses_preexisting_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset({"lxdcpu"}))
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    with pytest.raises(cpu_pool.CPUPoolError, match="Existing CPU pool control for lxdcpu"):
        cpu_pool.apply_initial_setup(_plan())


def test_recording_plan_does_not_replace_an_existing_file(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text("external")
    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot write CPU pool state"):
        cpu_pool.write_json_atomic(path, {"setup_state": "verified"}, overwrite=False)
    assert path.read_text() == "external"


def test_initial_setup_does_not_remove_changed_quota_on_rollback(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset({"lxdcpu"}))
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: False)
    commands = []
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: commands.append(command) or "")

    def apply(
        plan, *, created_dropins, attempted_groups, uncertain_groups, journal, transaction_id
    ):
        path = cpu_pool._dropin_path("lxdcpu")
        path.parent.mkdir(parents=True)
        path.write_text(cpu_pool._dropin_contents("0"))
        created_dropins.append(path)
        attempted_groups.append("lxdcpu")
        raise cpu_pool.CPUPoolError("injected failure")

    monkeypatch.setattr(cpu_pool, "apply", apply)
    with pytest.raises(cpu_pool.CPUPoolError, match="recovery incomplete.*changed outside"):
        cpu_pool.apply_initial_setup(plan)
    assert not any(command[:2] == ["snap", "remove-quota"] for command in commands)
    assert cpu_pool._dropin_path("lxdcpu").exists()


def test_initial_setup_removes_proven_quota_after_watch_failure(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    groups = set()
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset(groups))
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: True)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ["snap", "remove-quota"]:
            groups.remove(command[2])
        return ""

    def create(group, name, cpus):
        groups.add(group)
        raise cpu_pool.snap.QuotaCreationError("watch failed", created=True)

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool.snap, "create_cpu_set_quota", create)
    with pytest.raises(cpu_pool.CPUPoolError, match="watch failed") as error:
        cpu_pool.apply_initial_setup(plan)
    assert "recovery incomplete" not in str(error.value)
    assert ["snap", "remove-quota", "cephcpu"] in commands
    assert not groups
    assert not cpu_pool._dropin_path("cephcpu").exists()


def test_initial_setup_keeps_dropin_when_quota_outcome_is_uncertain(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset())
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: True)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")

    def create(*args):
        raise cpu_pool.snap.QuotaCreationError("change still running")

    monkeypatch.setattr(cpu_pool.snap, "create_cpu_set_quota", create)
    with pytest.raises(cpu_pool.CPUPoolError, match="recovery incomplete.*still in progress"):
        cpu_pool.apply_initial_setup(_plan())
    assert cpu_pool._dropin_path("cephcpu").exists()
    assert cpu_pool._recovery_path().exists()


@pytest.mark.parametrize("changed", [False, True])
def test_retry_uncertain_quota_rollback_after_snapd_recovers(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    groups = set()
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset(groups))
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: not changed)
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: True)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ["snap", "remove-quota"]:
            groups.remove(command[2])
        return ""

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(
        cpu_pool.snap,
        "create_cpu_set_quota",
        lambda *args: (_ for _ in ()).throw(cpu_pool.snap.QuotaCreationError("unavailable")),
    )
    with pytest.raises(cpu_pool.CPUPoolError, match="recovery incomplete"):
        cpu_pool.apply_initial_setup(_plan())
    groups.add("cephcpu")
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: False)

    if changed:
        with pytest.raises(cpu_pool.CPUPoolError, match="Cannot safely recover"):
            cpu_pool.recover_initial_setup()
        assert groups == {"cephcpu"}
        assert cpu_pool._recovery_path().exists()
    else:
        cpu_pool.recover_initial_setup()
        assert not groups
        assert not cpu_pool._dropin_path("cephcpu").exists()
        assert not cpu_pool._recovery_path().exists()


def test_setup_accepts_irq_warning_but_rejects_later_error(tmp_path, monkeypatch, caplog):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda *args: _plan().topology)
    warning = "IRQ 42 effective affinity falls outside requested affinity"
    state = cpu_pool_irq.IRQPolicyState((), (warning,))
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", lambda plan: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    check = [cpu_pool_irq.IRQPolicyCheck((), (warning,))]
    monkeypatch.setattr(cpu_pool_irq, "check_irq_policy", lambda plan, irq_masks=None: check[0])

    cpu_pool.apply_initial_setup(plan)
    assert cpu_pool.verify_recorded_setup(frozenset({"lxd", "microceph", "microovn"}), (), ())
    assert warning in caplog.text
    assert json.loads(cpu_pool._PLAN_PATH.read_text())["irq_limitations"] == [warning]

    check[0] = cpu_pool_irq.IRQPolicyCheck(("IRQ 42 requested affinity differs",), ())
    with pytest.raises(cpu_pool.CPUPoolError, match="requested affinity differs"):
        cpu_pool.verify_recorded_setup(frozenset({"lxd", "microceph", "microovn"}), (), ())


def test_initial_setup_rolls_back_on_irq_error(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    state = cpu_pool_irq.IRQPolicyState((), ())
    restored = []
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", lambda plan: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    monkeypatch.setattr(
        cpu_pool_irq, "restore_irq_policy", lambda plan, state: restored.append(state)
    )
    monkeypatch.setattr(
        cpu_pool_irq,
        "check_irq_policy",
        lambda plan, irq_masks=None: cpu_pool_irq.IRQPolicyCheck(
            ("Cannot verify effective affinity",), ()
        ),
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot verify effective affinity"):
        cpu_pool.apply_initial_setup(plan)

    assert restored == [state]
    assert not cpu_pool._PLAN_PATH.exists()


@pytest.mark.parametrize("during_apply", [False, True])
def test_initial_setup_reports_irq_restore_failure(tmp_path, monkeypatch, during_apply):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "apply", lambda plan, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: "")
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    monkeypatch.setattr(
        cpu_pool_irq,
        "_irq_inventory",
        lambda plan: cpu_pool_irq.IRQInventory(
            (cpu_pool_irq.IRQAssignment(42, "1", ("controller",)),), ()
        ),
    )
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    affinity = irq_dir / "smp_affinity_list"
    affinity.write_text("0\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    state = cpu_pool_irq.IRQPolicyState(
        (cpu_pool_irq.IRQMask(42, "0", "1", True, ("controller",)),), ()
    )

    def apply_irqs(plan, previous=None):
        affinity.write_text("1\n")
        if during_apply:
            raise cpu_pool.CPUPoolError("injected IRQ apply failure")
        return state

    monkeypatch.setattr(cpu_pool, "apply_irq_policy", apply_irqs)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda plan, state: state)
    monkeypatch.setattr(cpu_pool_irq, "restore_irq_policy", lambda plan, state: None)
    monkeypatch.setattr(
        cpu_pool_irq,
        "check_irq_policy",
        lambda plan, irq_masks=None: cpu_pool_irq.IRQPolicyCheck(("injected IRQ failure",), ()),
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="recovery incomplete.*IRQ 42.*not restored"):
        cpu_pool.apply_initial_setup(plan)

    assert not cpu_pool._PLAN_PATH.exists()


def test_initial_setup_waits_for_lxd_after_removing_created_quota(tmp_path, monkeypatch):
    plan = _plan()
    plan = replace(plan, pools=tuple(pool for pool in plan.pools if pool.name != "microceph"))
    plan = replace(plan, pools=tuple(pool for pool in plan.pools if pool.name != "microovn"))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "_lxd_server", lambda: {"environment": {"cpu_pool": ""}})
    monkeypatch.setattr(cpu_pool, "_check_lxd_safe_for_setup", lambda: None)
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: False)
    groups = set()
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset(groups))
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: True)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ["snap", "remove-quota"]:
            groups.remove(command[2])
        return "not-found" if "--property=LoadState" in command else ""

    def create(group, name, cpus):
        groups.add(group)
        raise cpu_pool.snap.QuotaCreationError("watch failed", created=True)

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool.snap, "create_cpu_set_quota", create)
    with pytest.raises(cpu_pool.CPUPoolError, match="watch failed") as error:
        cpu_pool.apply_initial_setup(plan)
    assert "recovery incomplete" not in str(error.value)
    assert ["systemctl", "start", "snap.lxd.daemon.service"] in commands
    assert ["lxd", "waitready", "--timeout=120"] in commands


@pytest.mark.parametrize("interrupt", ["dropin", "quota", "option", "irq", "rollback", "plan"])
def test_interrupted_initial_setup_recovers(tmp_path, monkeypatch, interrupt):
    plan = _plan()
    plan = replace(plan, pools=tuple(p for p in plan.pools if p.name in ("housekeeping", "lxd")))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    monkeypatch.setattr(cpu_pool, "check_initial_controls", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "check_lxd_no_workloads", lambda: None)
    monkeypatch.setattr(cpu_pool, "_check_lxd_safe_for_setup", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda cpus: None)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda plan: plan.topology)
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)
    monkeypatch.setattr(cpu_pool_irq, "_read_default_irq_affinity", lambda: frozenset(range(8)))
    inventory = cpu_pool_irq.IRQInventory(
        (cpu_pool_irq.IRQAssignment(42, "6,7", ("controller",)),), ()
    )
    monkeypatch.setattr(cpu_pool_irq, "_irq_inventory", lambda plan: inventory)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    affinity = irq_dir / "smp_affinity_list"
    affinity.write_text("0-7\n")
    (irq_dir / "effective_affinity_list").write_text("6-7\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    groups = set()
    option = [""]
    service = ["active"]
    fired = [False]
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset(groups))
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: False)
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: True)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: option[0])

    def run(command, **kwargs):
        if "--property=ActiveState" in command:
            return service[0]
        if command[:3] == ["snap", "set", "lxd"]:
            option[0] = command[3].removeprefix("cpus=")
            if interrupt == "option" and not fired[0]:
                fired[0] = True
                raise KeyboardInterrupt
        elif command[:3] == ["snap", "unset", "lxd"]:
            option[0] = ""
        elif command[:2] == ["snap", "remove-quota"]:
            groups.remove(command[2])
        elif command[:2] == ["systemctl", "stop"] and command[-1] == "snap.lxd.daemon.service":
            service[0] = "inactive"
            if interrupt == "rollback" and not fired[0]:
                fired[0] = True
                raise KeyboardInterrupt
        elif command[:2] == ["systemctl", "start"]:
            service[0] = "active"
        return "not-found" if "--property=LoadState" in command else ""

    def create(group, name, cpus):
        groups.add(group)
        if interrupt == "quota" and not fired[0]:
            fired[0] = True
            raise KeyboardInterrupt

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool.snap, "create_cpu_set_quota", create)
    real_link = os.link

    def link(source, destination):
        real_link(source, destination)
        if interrupt == "dropin" and destination == cpu_pool._dropin_path("lxdcpu"):
            fired[0] = True
            raise KeyboardInterrupt

    monkeypatch.setattr(cpu_pool.os, "link", link)
    real_irq_write = cpu_pool_irq._write_irq_affinity

    def write_irq(irq, cpus):
        real_irq_write(irq, cpus)
        if interrupt == "irq" and not fired[0]:
            fired[0] = True
            raise KeyboardInterrupt

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write_irq)
    real_write_json = cpu_pool.write_json_atomic

    def write_json(path, data, **kwargs):
        real_write_json(path, data, **kwargs)
        if interrupt == "plan" and path == cpu_pool._PLAN_PATH:
            fired[0] = True
            raise KeyboardInterrupt

    monkeypatch.setattr(cpu_pool, "write_json_atomic", write_json)
    if interrupt == "rollback":
        monkeypatch.setattr(
            cpu_pool,
            "verify",
            lambda plan: (_ for _ in ()).throw(cpu_pool.CPUPoolError("injected failure")),
        )

    with pytest.raises(KeyboardInterrupt):
        cpu_pool.apply_initial_setup(plan)
    assert fired[0]
    assert cpu_pool._journal_path().exists()
    if interrupt == "plan":
        monkeypatch.setattr(cpu_pool, "verify_existing_setup", lambda: True)

    cpu_pool.recover_initial_setup()
    assert not cpu_pool._journal_path().exists()
    if interrupt == "plan":
        assert cpu_pool._PLAN_PATH.exists()
        assert groups == {"lxdcpu"}
        assert option[0] == "2,3"
        assert affinity.read_text().strip() == "6,7"
    else:
        assert not cpu_pool._PLAN_PATH.exists()
        assert not groups
        assert not option[0]
        assert cpu_pool._parse_ids(affinity.read_text().strip(), "restored IRQ") == frozenset(
            range(8)
        )
        assert service[0] == "active"
        assert not cpu_pool._dropin_path("lxdcpu").exists()
        if cpu_pool._dropin_path("lxdcpu").parent.exists():
            assert not list(cpu_pool._dropin_path("lxdcpu").parent.iterdir())
    cpu_pool.recover_initial_setup()


def test_interrupted_setup_does_not_change_initialized_host(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    transaction = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "plan": cpu_pool.monitor_plan_data(plan),
        "groups": [],
        "dropins": [],
        "lxd_option": False,
        "lxd_stopping": False,
        "irq_masks": [],
    }
    cpu_pool._write_transaction(transaction, create=True)
    with pytest.raises(cpu_pool.CPUPoolError, match="initialized host requires maintenance"):
        cpu_pool.recover_interrupted_setup(allow_rollback=False)
    assert cpu_pool._journal_path().exists()


def test_maintenance_pending_accepts_missing_plan_and_reads_maintenance_state(
    tmp_path, monkeypatch
):
    plan_path = tmp_path / "plan.json"
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", plan_path)

    assert not cpu_pool.maintenance_pending()

    plan_path.write_text(json.dumps({"setup_state": "maintenance"}))
    assert cpu_pool.maintenance_pending()


def test_maintenance_resume_accepts_a_target_quota_created_before_interruption(
    tmp_path, monkeypatch
):
    plan = _plan()
    old_plan = replace(plan, pools=plan.pools[:2])
    old = cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(old_plan))
    target = cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(plan))
    old_specs = {spec.quota_group: spec for spec in cpu_pool._pool_specs(old)}
    target_specs = {spec.quota_group: spec for spec in cpu_pool._pool_specs(target)}
    groups = frozenset({"lxdcpu", "cephcpu"})
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: groups)

    def quota_matches(group, snap_name, cpus):
        return any(
            group in specs and (specs[group].snap_name, specs[group].cpu_set) == (snap_name, cpus)
            for specs in (old_specs, target_specs)
        )

    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", quota_matches)
    monkeypatch.setattr(cpu_pool, "_run", lambda _: "")
    for group, spec in (old_specs | target_specs).items():
        if group in groups:
            path = cpu_pool._dropin_path(group)
            path.parent.mkdir(parents=True, exist_ok=True)
            target_spec = target_specs.get(group) or spec
            path.write_text(cpu_pool._dropin_contents(target_spec.memory_nodes))

    validated_old, validated_target = cpu_pool._validate_owned_maintenance_controls(
        old, target, interrupted=True
    )

    assert set(validated_old) == {"lxdcpu"}
    assert set(validated_target) == {"lxdcpu", "cephcpu", "ovncpu"}


def test_maintenance_does_not_adopt_a_target_quota_without_transaction(tmp_path, monkeypatch):
    plan = _plan()
    old_plan = replace(plan, pools=plan.pools[:2])
    old = cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(old_plan))
    target = cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(plan))
    target_specs = {spec.quota_group: spec for spec in cpu_pool._pool_specs(target)}
    groups = frozenset({"lxdcpu", "cephcpu"})
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: groups)
    monkeypatch.setattr(
        cpu_pool.snap,
        "quota_group_matches",
        lambda group, snap_name, cpus: (
            group in groups
            and (target_specs[group].snap_name, target_specs[group].cpu_set) == (snap_name, cpus)
        ),
    )
    monkeypatch.setattr(cpu_pool, "_run", lambda _: "")
    for group in groups:
        path = cpu_pool._dropin_path(group)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cpu_pool._dropin_contents(target_specs[group].memory_nodes))

    with pytest.raises(cpu_pool.CPUPoolError, match="Unowned CPU pool control"):
        cpu_pool._validate_owned_maintenance_controls(old, target)


def test_apply_maintenance_restores_irqs_using_recorded_full_plan(tmp_path, monkeypatch):
    plan = _plan()
    ovn = cpu_planner.Device("ovn0", 0, (1, "/sys/net/ovn0", "/sys/dev/ovn0"))
    management = cpu_planner.Device("mgmt0", 1, (2, "/sys/net/mgmt0", "/sys/dev/mgmt0"))
    plan = replace(
        plan,
        topology=replace(plan.topology, ovn_devices=(ovn,), network_devices=(ovn, management)),
    )
    plan_path = tmp_path / "plan.json"
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", plan_path)
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    data = cpu_pool.monitor_plan_data(plan, cpu_pool_irq.IRQPolicyState((), ()))
    data.update(
        setup_state="verified",
        full_plan=cpu_pool._json_data(asdict(plan)),
        topology_snapshot=cpu_pool._snapshot_data(plan.topology),
    )
    cpu_pool.write_json_atomic(plan_path, data)
    specs = {spec.quota_group: spec for spec in cpu_pool._pool_specs(plan)}
    calls = []
    monkeypatch.setattr(cpu_pool, "replan", lambda *args: calls.append(args) or plan)
    monkeypatch.setattr(cpu_pool.snap, "is_installed", lambda _: True)
    monkeypatch.setattr(
        cpu_pool,
        "_validate_owned_maintenance_controls",
        lambda *args, **kwargs: (specs, specs),
    )
    monkeypatch.setattr(cpu_pool, "_require_snap_services_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_check_lxd_instances_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(cpu_pool, "_require_lxd_scope_empty", lambda: None)
    monkeypatch.setattr(cpu_pool, "_set_maintenance_dropins", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_set_maintenance_quotas", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_verify_stopped_plan", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_remove_obsolete_maintenance_controls", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda _: plan.topology)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "2,3")
    monkeypatch.setattr(cpu_pool, "_lxd_socket_state", lambda: ("enabled", "active"))

    def inhibit(transaction):
        assert cpu_pool._read_maintenance()["lxd_socket"] == {
            "enabled": True,
            "active": True,
        }

    monkeypatch.setattr(cpu_pool, "_inhibit_lxd_socket", inhibit)
    active_states = iter(("active", "inactive"))
    monkeypatch.setattr(
        cpu_pool,
        "_run",
        lambda command, **kwargs: (
            next(active_states) if "--property=ActiveState" in command else ""
        ),
    )
    restored = []
    monkeypatch.setattr(
        cpu_pool_irq,
        "restore_irq_policy",
        lambda restored_plan, state: restored.append((restored_plan, state)),
    )
    monkeypatch.setattr(cpu_pool_irq, "apply_irq_policy", lambda _, state: state)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda _, state: state)
    monkeypatch.setattr(
        cpu_pool_irq, "_irq_inventory", lambda _: cpu_pool_irq.IRQInventory((), ())
    )

    components = frozenset({"lxd", "microceph", "microovn"})
    cpu_pool.apply_maintenance(components, (), ("ovn0",), ("ovn0", "mgmt0"))

    assert calls == [(components, (), ("ovn0",), ("ovn0", "mgmt0"))]
    assert restored[0][0] == plan
    assert isinstance(restored[0][0], cpu_planner.CPUPlan)
    assert json.loads(plan_path.read_text())["setup_state"] == "maintenance"
    assert json.loads(cpu_pool._maintenance_path().read_text())["phase"] == "applied"


@pytest.mark.parametrize("enabled,active", [(True, True), (False, False), (False, True)])
def test_maintenance_inhibits_and_restores_socket(tmp_path, monkeypatch, enabled, active):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    socket = {"enabled": enabled, "active": active}
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[1] == "daemon-reload":
            return ""
        if command[1] == "show":
            prop = command[2]
            return {
                "--property=LoadState": "loaded",
                "--property=UnitFileState": "enabled" if socket["enabled"] else "disabled",
                "--property=ActiveState": "active" if socket["active"] else "inactive",
            }[prop]
        socket[
            {"enable": "enabled", "disable": "enabled", "start": "active", "stop": "active"}[
                command[1]
            ]
        ] = command[1] in ("enable", "start")
        return ""

    monkeypatch.setattr(cpu_pool, "_run", run)
    transaction = {"lxd_socket": dict(socket)}
    cpu_pool._inhibit_lxd_socket(transaction)
    assert socket == {"enabled": False, "active": False}
    guard, contents = cpu_pool._lxd_socket_guard()
    assert guard.read_text() == contents
    assert f"ConditionPathExists=!{cpu_pool._maintenance_path()}\n" in contents
    cpu_pool._inhibit_lxd_socket(transaction)
    cpu_pool._restore_lxd_socket(transaction)
    assert socket == transaction["lxd_socket"]
    assert not guard.exists()


@pytest.mark.parametrize(
    "path", ["relative/plan", "/bad path/plan", "/bad%p/plan", "/bad\npath/plan", '/bad"/plan']
)
def test_maintenance_rejects_unsafe_socket_guard_path(tmp_path, monkeypatch, path):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", Path(path))
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    with patch.object(cpu_pool, "_run") as run:
        with pytest.raises(cpu_pool.CPUPoolError, match="Cannot safely represent"):
            cpu_pool._inhibit_lxd_socket({"lxd_socket": {"enabled": True, "active": True}})
    run.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_maintenance_refuses_foreign_socket_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    guard, _ = cpu_pool._lxd_socket_guard()
    guard.parent.mkdir()
    guard.write_text("external")
    transaction = {"lxd_socket": {"enabled": True, "active": True}}
    with patch.object(cpu_pool, "_run") as run:
        with pytest.raises(cpu_pool.CPUPoolError, match="changed outside"):
            cpu_pool._inhibit_lxd_socket(transaction)
    run.assert_not_called()
    assert guard.read_text() == "external"


def _maintenance_completion_fixture(tmp_path, monkeypatch, plan=None):
    plan = plan or _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    data = cpu_pool.monitor_plan_data(plan, cpu_pool_irq.IRQPolicyState((), ()))
    data.update(
        setup_state="maintenance",
        full_plan=cpu_pool._json_data(asdict(plan)),
        topology_snapshot=cpu_pool._snapshot_data(plan.topology),
    )
    cpu_pool.write_json_atomic(cpu_pool._PLAN_PATH, data)
    transaction = {
        "schema_version": 1,
        "phase": "applied",
        "old_plan": data,
        "target_plan": cpu_pool.monitor_plan_data(plan),
        "target_full_plan": cpu_pool._json_data(asdict(plan)),
        "new_irq_masks": [],
        "lxd_socket": {"enabled": True, "active": True},
    }
    cpu_pool._write_maintenance(transaction, create=True)
    monkeypatch.setattr(cpu_pool, "_run", lambda *args, **kwargs: "active")
    monkeypatch.setattr(cpu_pool, "_lxd_socket_state", lambda: ("disabled", "active"))
    monkeypatch.setattr(cpu_pool, "_check_lxd_instances_stopped", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "verify", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_verify_quota_groups", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_option", lambda *args: None)
    monkeypatch.setattr(cpu_pool_irq, "verify_irq_policy", lambda _, state: state)
    monkeypatch.setattr(
        cpu_pool_irq, "check_irq_policy", lambda *args: cpu_pool_irq.IRQPolicyCheck((), ())
    )
    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda _: plan.topology)
    monkeypatch.setattr(cpu_pool, "_restore_lxd_socket", lambda _: None)
    return plan, transaction


def test_complete_maintenance_retains_irq_only_devices_and_identity(tmp_path, monkeypatch):
    ovn = cpu_planner.Device("ovn0", 0, (1, "/sys/net/ovn0", "/sys/dev/ovn0"))
    management = cpu_planner.Device("mgmt0", 1, (2, "/sys/net/mgmt0", "/sys/dev/mgmt0"))
    plan = _plan()
    plan = replace(
        plan,
        topology=replace(plan.topology, ovn_devices=(ovn,), network_devices=(ovn, management)),
    )
    _maintenance_completion_fixture(tmp_path, monkeypatch, plan)
    components = frozenset({"lxd", "microceph", "microovn"})
    with pytest.raises(cpu_pool.CPUPoolError, match="device inputs changed"):
        cpu_pool.complete_maintenance(components, (), ("ovn0",), ("ovn0",))
    assert cpu_pool.complete_maintenance(components, (), ("ovn0",), ("ovn0", "mgmt0"))
    verified = json.loads(cpu_pool._PLAN_PATH.read_text())
    assert cpu_pool._recorded_cpu_plan(verified) == plan
    assert verified["network_devices"] == [
        {"name": "ovn0", "numa_node": 0},
        {"name": "mgmt0", "numa_node": 1},
    ]


def test_interrupted_maintenance_rejects_irq_inventory_changes(tmp_path, monkeypatch):
    ovn = cpu_planner.Device("ovn0", 0)
    management = cpu_planner.Device("mgmt0", 1)
    plan = _plan()
    plan = replace(
        plan,
        topology=replace(plan.topology, ovn_devices=(ovn,), network_devices=(ovn, management)),
    )
    _, transaction = _maintenance_completion_fixture(tmp_path, monkeypatch, plan)
    transaction["phase"] = "prepared"
    cpu_pool._write_maintenance(transaction)
    with pytest.raises(cpu_pool.CPUPoolError, match="Device inputs changed"):
        cpu_pool.apply_maintenance(
            frozenset({"lxd", "microceph", "microovn"}), (), ("ovn0",), ("ovn0",)
        )


def test_complete_maintenance_recovers_after_verified_write(tmp_path, monkeypatch):
    plan, _ = _maintenance_completion_fixture(tmp_path, monkeypatch)
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    with monkeypatch.context() as patch:
        patch.setattr(
            cpu_pool, "_remove_maintenance", lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        )
        with pytest.raises(KeyboardInterrupt):
            cpu_pool.complete_maintenance(components, (), ())

    assert cpu_pool.maintenance_pending()
    assert json.loads(cpu_pool._PLAN_PATH.read_text())["setup_state"] == "verified"
    assert cpu_pool.complete_maintenance(components, (), ())
    assert not cpu_pool.maintenance_pending()
    assert not cpu_pool.complete_maintenance(components, (), ())


def test_complete_maintenance_requires_explicit_daemon_restart(tmp_path, monkeypatch):
    plan, _ = _maintenance_completion_fixture(tmp_path, monkeypatch)
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    monkeypatch.setattr(cpu_pool, "_run", lambda *args, **kwargs: "inactive")
    monkeypatch.setattr(
        cpu_pool, "_check_lxd_instances_stopped", lambda *args: pytest.fail("LXD API called")
    )
    assert not cpu_pool.complete_maintenance(components, (), ())
    assert cpu_pool.maintenance_pending()


def test_complete_maintenance_releases_guard_after_interrupted_apply(tmp_path, monkeypatch):
    plan, _ = _maintenance_completion_fixture(tmp_path, monkeypatch)
    guard, contents = cpu_pool._lxd_socket_guard()
    guard.parent.mkdir(parents=True)
    guard.write_text(contents)
    monkeypatch.setattr(cpu_pool, "_run", lambda *args, **kwargs: "inactive")
    monkeypatch.setattr(cpu_pool, "_lxd_socket_state", lambda: ("disabled", "inactive"))
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    assert not cpu_pool.complete_maintenance(components, (), ())
    assert not guard.exists()
    assert cpu_pool.maintenance_pending()


def test_complete_maintenance_requires_socket_before_daemon(tmp_path, monkeypatch):
    plan, _ = _maintenance_completion_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cpu_pool, "_lxd_socket_state", lambda: ("disabled", "inactive"))
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    with pytest.raises(cpu_pool.CPUPoolError, match="socket before starting the daemon"):
        cpu_pool.complete_maintenance(components, (), ())
    assert cpu_pool.maintenance_pending()


@pytest.mark.parametrize("setup_state", ["maintenance", "verified"])
def test_complete_maintenance_rejects_mismatched_target(tmp_path, monkeypatch, setup_state):
    plan, transaction = _maintenance_completion_fixture(tmp_path, monkeypatch)
    data = json.loads(cpu_pool._PLAN_PATH.read_text())
    data["setup_state"] = setup_state
    cpu_pool.write_json_atomic(cpu_pool._PLAN_PATH, data)
    transaction["target_plan"]["profile_name"] = "different"
    cpu_pool._write_maintenance(transaction)
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    with pytest.raises(cpu_pool.CPUPoolError):
        cpu_pool.complete_maintenance(components, (), ())
    assert cpu_pool.maintenance_pending()


def test_complete_maintenance_rechecks_live_state_after_verified_write(tmp_path, monkeypatch):
    plan, _ = _maintenance_completion_fixture(tmp_path, monkeypatch)
    data = json.loads(cpu_pool._PLAN_PATH.read_text())
    data["setup_state"] = "verified"
    cpu_pool.write_json_atomic(cpu_pool._PLAN_PATH, data)
    monkeypatch.setattr(
        cpu_pool, "verify", lambda _: (_ for _ in ()).throw(cpu_pool.CPUPoolError("drift"))
    )
    components = frozenset(pool.name for pool in plan.pools if pool.name != "housekeeping")
    with pytest.raises(cpu_pool.CPUPoolError, match="drift"):
        cpu_pool.complete_maintenance(components, (), ())
    assert cpu_pool.maintenance_pending()


def test_require_snap_services_stopped_accepts_exited_unit_without_processes(
    tmp_path, monkeypatch
):
    cgroup = tmp_path / "service"
    cgroup.mkdir()
    (cgroup / "cgroup.procs").write_text("")
    monkeypatch.setattr(cpu_pool.snap, "is_installed", lambda _: True)
    monkeypatch.setattr(
        cpu_pool, "_systemd_units_for_snap", lambda _: ("snap.lxd.workaround.service",)
    )
    monkeypatch.setattr(cpu_pool, "_cgroup_path", lambda _, __: cgroup)
    monkeypatch.setattr(
        cpu_pool,
        "_run",
        lambda command: {
            "--property=ActiveState": "active",
            "--property=SubState": "exited",
            "--property=MainPID": "0",
            "--property=ControlGroup": "/system.slice/snap.lxd.workaround.service",
        }[command[2]],
    )

    cpu_pool._require_snap_services_stopped(("lxd",))


def test_require_snap_services_stopped_rejects_process_in_exited_unit_cgroup(
    tmp_path, monkeypatch
):
    cgroup = tmp_path / "service"
    cgroup.mkdir()
    (cgroup / "cgroup.procs").write_text("123\n")
    monkeypatch.setattr(cpu_pool.snap, "is_installed", lambda _: True)
    monkeypatch.setattr(
        cpu_pool, "_systemd_units_for_snap", lambda _: ("snap.lxd.workaround.service",)
    )
    monkeypatch.setattr(cpu_pool, "_cgroup_path", lambda _, __: cgroup)
    monkeypatch.setattr(
        cpu_pool,
        "_run",
        lambda command: {
            "--property=ActiveState": "active",
            "--property=SubState": "exited",
            "--property=MainPID": "0",
            "--property=ControlGroup": "/system.slice/snap.lxd.workaround.service",
        }[command[2]],
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="Processes remain"):
        cpu_pool._require_snap_services_stopped(("lxd",))


def test_lxd_scope_path_accepts_an_unloaded_empty_scope(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    (root / "system.slice/snap.lxdcpu.slice").mkdir(parents=True)
    monkeypatch.setattr(cpu_pool, "_CGROUP_ROOT", root)
    monkeypatch.setattr(
        cpu_pool,
        "_run",
        lambda command: {
            ("--property=LoadState", "snap.lxd.cpu-pool.scope"): "not-found",
            ("--property=LoadState", "snap.lxdcpu.slice"): "loaded",
            ("--property=ControlGroup", "snap.lxdcpu.slice"): "/system.slice/snap.lxdcpu.slice",
        }[(command[2], command[-1])],
    )

    assert cpu_pool._lxd_scope_path() is None


def test_check_lxd_instances_stopped_rejects_running_instance(monkeypatch):
    plan = _plan()
    monkeypatch.setattr(
        cpu_pool,
        "_lxd_server",
        lambda: {
            "environment": {"server_name": "host", "server_clustered": True, "cpu_pool": "2,3"}
        },
    )
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "2,3")
    monkeypatch.setattr(
        cpu_pool,
        "_local_lxd_query",
        lambda _: [
            {
                "location": "host",
                "project": "default",
                "name": "vm",
                "status_code": 103,
                "state": {"status_code": 103, "pid": 123},
            }
        ],
    )

    with pytest.raises(cpu_pool.CPUPoolError, match="not confirmed stopped"):
        cpu_pool._check_lxd_instances_stopped(
            cpu_pool.monitor_plan_from_data(cpu_pool.monitor_plan_data(plan))
        )


@pytest.mark.parametrize("instance_type,status", [("container", 103), ("virtual-machine", 110)])
def test_verify_lxd_instance_runtime_membership(tmp_path, monkeypatch, instance_type, status):
    scope = "/system.slice/snap.lxdcpu.slice/snap.lxd.cpu-pool.scope"
    monkeypatch.setattr(cpu_pool, "_PROC_ROOT", tmp_path)
    namespace = tmp_path / "123" / "ns"
    namespace.mkdir(parents=True)
    (namespace / "pid").touch()
    thread = tmp_path / "123" / "task" / "123"
    thread.mkdir(parents=True)
    cgroup = thread / "cgroup"
    cgroup.write_text(f"0::{scope}/lxd/instance\n")
    instance = {
        "location": "none",
        "project": "default",
        "name": "workload",
        "type": instance_type,
        "status_code": status,
        "state": {"status_code": status, "pid": 123},
    }
    monkeypatch.setattr(
        cpu_pool,
        "_lxd_server",
        lambda: {"environment": {"server_name": "host", "server_clustered": False}},
    )
    monkeypatch.setattr(cpu_pool, "_local_lxd_query", lambda _: [instance])
    monkeypatch.setattr(
        cpu_pool, "_container_processes", lambda containers: {"default/workload": {123}}
    )

    cpu_pool._verify_lxd_instances(cpu_pool.PurePosixPath(scope))

    cgroup.write_text("0::/system.slice/other.scope\n")
    with pytest.raises(cpu_pool.CPUPoolError, match="outside its CPU pool scope"):
        cpu_pool._verify_lxd_instances(cpu_pool.PurePosixPath(scope))


def test_container_process_discovery_includes_nested_pid_namespaces(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_PROC_ROOT", tmp_path)
    for pid in (1, 123, 456, 789):
        namespace = tmp_path / str(pid) / "ns"
        namespace.mkdir(parents=True)
        (namespace / "pid").touch()
    host = tmp_path / "1/ns/pid"
    container = tmp_path / "123/ns/pid"
    nested = tmp_path / "456/ns/pid"
    other = tmp_path / "789/ns/pid"
    parents = {nested.stat().st_ino: container, other.stat().st_ino: host}

    def parent_namespace(fd, request):
        assert request == 0xB702
        return os.open(parents[os.fstat(fd).st_ino], os.O_RDONLY)

    monkeypatch.setattr(cpu_pool.fcntl, "ioctl", parent_namespace)
    processes = cpu_pool._container_processes({cpu_pool._namespace_key(container): "default/test"})

    assert processes == {"default/test": {123, 456}}


def test_lxd_option_normalizes_single_numeric_cpu_id(monkeypatch):
    monkeypatch.setattr(cpu_pool, "_read_json_command", lambda _: {"cpus": 3})

    assert cpu_pool._lxd_option() == "3"


def test_interrupted_setup_does_not_accept_different_recorded_irq_state(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    transaction = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "plan": cpu_pool.monitor_plan_data(plan),
        "groups": [],
        "dropins": [],
        "lxd_option": True,
        "lxd_stopping": False,
        "irq_masks": [
            {
                "irq": 42,
                "previous": "0",
                "requested": "6,7",
                "applied": True,
                "sources": ["controller"],
                "settle_until": None,
            }
        ],
    }
    cpu_pool._write_transaction(transaction, create=True)
    state = cpu_pool_irq.IRQPolicyState(
        (cpu_pool_irq.IRQMask(42, "1", "6,7", True, ("controller",)),), ()
    )
    cpu_pool.write_json_atomic(cpu_pool._PLAN_PATH, cpu_pool.monitor_plan_data(plan, state))
    with pytest.raises(cpu_pool.CPUPoolError, match="IRQ policy differs"):
        cpu_pool.recover_initial_setup()
    assert cpu_pool._journal_path().exists()


def test_recovery_rechecks_running_lxd_after_interrupted_rollback(tmp_path, monkeypatch):
    plan = _plan()
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    transaction = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "plan": cpu_pool.monitor_plan_data(plan),
        "groups": [],
        "dropins": [],
        "lxd_option": True,
        "lxd_stopping": True,
        "irq_masks": [],
    }
    cpu_pool._write_transaction(transaction, create=True)
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return "active" if "--property=ActiveState" in command else ""

    def refuse():
        raise cpu_pool.CPUPoolError("LXD has instances")

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool, "check_lxd_no_workloads", refuse)
    with pytest.raises(cpu_pool.CPUPoolError, match="LXD has instances"):
        cpu_pool.recover_initial_setup()
    assert cpu_pool._journal_path().exists()
    assert not any(command[:2] == ["systemctl", "stop"] for command in commands)


@pytest.mark.parametrize(
    "conflict", ["pending", "quota", "unexpected-quota", "dropin", "irq", "identity"]
)
def test_interrupted_setup_preserves_conflicting_controls(tmp_path, monkeypatch, conflict):
    plan = _plan()
    plan = replace(plan, pools=tuple(p for p in plan.pools if p.name in ("housekeeping", "lxd")))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path / "systemd")
    monkeypatch.setattr(cpu_pool.snap, "quota_changes_pending", lambda: conflict == "pending")
    monkeypatch.setattr(cpu_pool.snap, "quota_groups", lambda: frozenset({"lxdcpu"}))
    monkeypatch.setattr(cpu_pool.snap, "quota_group_matches", lambda *args: conflict != "quota")
    inventory = cpu_pool_irq.IRQInventory(
        (
            cpu_pool_irq.IRQAssignment(
                42, "6,7", ("replacement" if conflict == "identity" else "controller",)
            ),
        ),
        (),
    )
    monkeypatch.setattr(cpu_pool_irq, "_irq_inventory", lambda plan: inventory)
    monkeypatch.setattr(cpu_pool_irq, "_check_irq_managers", lambda: None)
    irq_dir = tmp_path / "irq" / "42"
    irq_dir.mkdir(parents=True)
    affinity = irq_dir / "smp_affinity_list"
    affinity.write_text("3\n" if conflict == "irq" else "0\n")
    monkeypatch.setattr(cpu_pool_irq, "_IRQ_ROOT", irq_dir.parent)
    dropin = cpu_pool._dropin_path("lxdcpu")
    dropin.parent.mkdir(parents=True)
    dropin.write_text("changed" if conflict == "dropin" else cpu_pool._dropin_contents("0"))
    transaction = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "plan": cpu_pool.monitor_plan_data(plan),
        "groups": [] if conflict == "unexpected-quota" else ["lxdcpu"],
        "dropins": ["lxdcpu"],
        "lxd_option": False,
        "lxd_stopping": False,
        "irq_masks": [
            {
                "irq": 42,
                "previous": "0",
                "requested": "6,7",
                "applied": True,
                "sources": ["controller"],
                "settle_until": None,
            }
        ],
    }
    cpu_pool._write_transaction(transaction, create=True)
    commands = []
    monkeypatch.setattr(cpu_pool, "_lxd_option", lambda: "")
    monkeypatch.setattr(cpu_pool, "check_lxd_no_workloads", lambda: None)
    monkeypatch.setattr(cpu_pool, "_run", lambda command, **kwargs: commands.append(command) or "")

    with pytest.raises(cpu_pool.CPUPoolError):
        cpu_pool.recover_initial_setup()
    assert cpu_pool._journal_path().exists()
    assert dropin.exists()
    assert not any(
        command[:2] in (["systemctl", "stop"], ["snap", "remove-quota"]) for command in commands
    )


def _prepare_verification(
    tmp_path,
    monkeypatch,
    *,
    partition="root",
    cpu_set="0-1",
    service_ok=True,
    service_cpus=None,
    service_memory_nodes=None,
):
    cgroup_root = tmp_path / "cgroup"
    systemd_dir = tmp_path / "systemd"
    monkeypatch.setattr(cpu_pool, "_CGROUP_ROOT", cgroup_root)
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", systemd_dir)
    group_values = {
        "cephcpu": ("0-1", "0"),
        "ovncpu": ("4-5", "1"),
        "lxdcpu": ("2-3", "0"),
    }
    snap_names = {"cephcpu": "microceph", "ovncpu": "microovn", "lxdcpu": "lxd"}

    for quota_group, (cpus, nodes) in group_values.items():
        slice_dir = cgroup_root / "system.slice" / f"snap.{quota_group}.slice"
        slice_dir.mkdir(parents=True)
        (slice_dir / "cpuset.cpus.partition").write_text(partition)
        (slice_dir / "cpuset.cpus.effective").write_text(
            cpu_set if quota_group == "cephcpu" else cpus
        )
        (slice_dir / "cpuset.cpus.exclusive.effective").write_text(cpus)
        (slice_dir / "cpuset.mems.effective").write_text(nodes)
        service_dir = slice_dir / f"snap.{snap_names[quota_group]}.daemon.service"
        service_dir.mkdir()
        service_nodes = (
            service_memory_nodes
            if snap_names[quota_group] == "microceph" and service_memory_nodes is not None
            else nodes
        )
        service_cpu_set = (
            service_cpus
            if snap_names[quota_group] == "microceph" and service_cpus is not None
            else cpus
        )
        (service_dir / "cpuset.cpus.effective").write_text(service_cpu_set)
        (service_dir / "cpuset.mems.effective").write_text(service_nodes)

    scope_dir = cgroup_root / "system.slice" / "snap.lxdcpu.slice" / "snap.lxd.cpu-pool.scope"
    scope_dir.mkdir()
    (scope_dir / "cpuset.cpus.effective").write_text("2-3")
    (scope_dir / "cpuset.mems.effective").write_text("0")
    (scope_dir / "cgroup.controllers").write_text("cpuset")
    (scope_dir / "cgroup.subtree_control").write_text("cpuset")
    (scope_dir / "lxd").mkdir()
    (scope_dir / "lxd" / "cpuset.cpus.effective").write_text("2")
    (scope_dir / "lxd" / "cpuset.mems.effective").write_text("0")

    for quota_group, snap_name, nodes in (
        ("cephcpu", "microceph", "0"),
        ("ovncpu", "microovn", "1"),
        ("lxdcpu", "lxd", "0"),
    ):
        dropin = systemd_dir / f"snap.{quota_group}.slice.d" / cpu_pool._DROPIN_NAME
        dropin.parent.mkdir(parents=True)
        dropin.write_text(cpu_pool._dropin_contents(nodes))

    def run(command):
        if "list-units" in command:
            snap_name = command[-1].split(".")[1]
            services = f"snap.{snap_name}.daemon.service loaded active running"
            if snap_name == "lxd":
                services += "\nsnap.lxd.workaround.service loaded active exited"
            return services
        if "--property=ActiveState,UnitFileState" in command:
            return "ActiveState=inactive\nUnitFileState=disabled"
        if "--property=MainPID" in command:
            return "0"
        unit = command[-1]
        if unit.endswith(".slice"):
            return f"/system.slice/{unit}"
        if unit == "snap.lxd.cpu-pool.scope":
            return "/system.slice/snap.lxdcpu.slice/snap.lxd.cpu-pool.scope"
        if unit == "snap.lxd.workaround.service":
            return ""
        snap_name = unit.split(".")[1]
        quota_group = {"microceph": "cephcpu", "microovn": "ovncpu", "lxd": "lxdcpu"}[snap_name]
        if not service_ok:
            return f"/system.slice/snap.{snap_name}.daemon.service"
        return f"/system.slice/snap.{quota_group}.slice/snap.{snap_name}.daemon.service"

    monkeypatch.setattr(cpu_pool, "_run", run)
    monkeypatch.setattr(cpu_pool, "_verify_lxd_instances", lambda _: None)
    return cgroup_root


def test_apply_sets_snap_quota_groups_and_owned_slice_dropins(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    events = []

    def run(command):
        events.append(("run", command))
        return ""

    def set_quota(*args):
        events.append(("quota", args))

    with (
        patch.object(cpu_pool.snap, "quota_groups", return_value=frozenset()),
        patch.object(cpu_pool.snap, "set_cpu_set_quota", side_effect=set_quota) as set_quota_mock,
        patch.object(cpu_pool, "_run", side_effect=run) as run_mock,
    ):
        cpu_pool.apply(_plan())

    assert set_quota_mock.call_args_list == [
        call("cephcpu", "microceph", "0,1"),
        call("ovncpu", "microovn", "4,5"),
        call("lxdcpu", "lxd", "2,3"),
    ]
    assert (
        tmp_path / "snap.cephcpu.slice.d" / cpu_pool._DROPIN_NAME
    ).read_text() == cpu_pool._dropin_contents("0")
    assert (
        tmp_path / "snap.ovncpu.slice.d" / cpu_pool._DROPIN_NAME
    ).read_text() == cpu_pool._dropin_contents("1")
    reload_index = events.index(("run", ["systemctl", "daemon-reload"]))
    quota_index = events.index(("quota", ("cephcpu", "microceph", "0,1")))
    assert reload_index < quota_index
    assert run_mock.call_count == 4


def test_apply_refuses_to_overwrite_an_unowned_dropin(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    dropin = tmp_path / "snap.cephcpu.slice.d" / cpu_pool._DROPIN_NAME
    dropin.parent.mkdir()
    dropin.write_text("[Slice]\nCPUSetPartition=root\n")

    with (
        patch.object(cpu_pool.snap, "quota_groups", return_value=frozenset()),
        patch.object(cpu_pool.snap, "set_cpu_set_quota") as set_quota,
        pytest.raises(cpu_pool.CPUPoolError, match="Unowned systemd drop-in"),
    ):
        cpu_pool.apply(_plan())

    set_quota.assert_not_called()


def test_apply_refuses_to_mutate_an_existing_unowned_quota_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    with (
        patch.object(cpu_pool.snap, "quota_groups", return_value=frozenset()),
        patch.object(cpu_pool.snap, "set_cpu_set_quota") as set_quota,
        patch.object(
            cpu_pool,
            "_run",
            return_value="/etc/systemd/system/snap.cephcpu.slice",
        ),
        pytest.raises(cpu_pool.CPUPoolError, match="Unowned systemd slice already exists"),
    ):
        cpu_pool.apply(_plan())

    set_quota.assert_not_called()


def test_apply_refuses_to_mutate_an_existing_unowned_snap_quota_group(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    with (
        patch.object(cpu_pool.snap, "quota_groups", return_value=frozenset({"cephcpu"})),
        patch.object(cpu_pool.snap, "set_cpu_set_quota") as set_quota,
        pytest.raises(cpu_pool.CPUPoolError, match="Unowned snap quota group"),
    ):
        cpu_pool.apply(_plan())

    set_quota.assert_not_called()


def test_verify_checks_partition_effective_sets_and_service_membership(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch)

    cpu_pool.verify(_plan())


def test_verify_rejects_a_slice_that_is_not_a_root_partition(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch, partition="member")

    with pytest.raises(cpu_pool.CPUPoolError, match="not a valid root partition"):
        cpu_pool.verify(_plan())


def test_verify_rejects_a_service_outside_its_quota_slice(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch, service_ok=False)

    with pytest.raises(cpu_pool.CPUPoolError, match="outside its CPU quota slice"):
        cpu_pool.verify(_plan())


def test_verify_rejects_a_service_with_different_effective_memory_nodes(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch, service_memory_nodes="1")

    with pytest.raises(cpu_pool.CPUPoolError, match="service.*effective memory nodes differ"):
        cpu_pool.verify(_plan())


def test_verify_rejects_a_service_with_different_effective_cpus(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch, service_cpus="0-2")

    with pytest.raises(cpu_pool.CPUPoolError, match="Service .* effective CPUs differ"):
        cpu_pool.verify(_plan())


@pytest.mark.parametrize(
    "parent_controllers,service_exists", [("memory pids", True), ("cpuset", True), ("", False)]
)
def test_verify_service_inherits_memory_nodes_only_without_cpuset_delegation(
    tmp_path, monkeypatch, parent_controllers, service_exists
):
    root = _prepare_verification(tmp_path, monkeypatch)
    slice_dir = root / "system.slice" / "snap.cephcpu.slice"
    service_dir = slice_dir / "snap.microceph.daemon.service"
    (service_dir / "cpuset.cpus.effective").unlink()
    (service_dir / "cpuset.mems.effective").unlink()
    (slice_dir / "cgroup.subtree_control").write_text(parent_controllers)
    if service_exists:
        (service_dir / "cgroup.events").write_text("populated 1\n")
    else:
        service_dir.rmdir()

    if service_exists and "cpuset" not in parent_controllers:
        cpu_pool.verify(_plan())
    else:
        with pytest.raises(
            cpu_pool.CPUPoolError, match="Cannot inspect effective CPU sets for service"
        ):
            cpu_pool.verify(_plan())


def test_verify_rejects_an_effective_cpu_set_that_differs_from_the_plan(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch, cpu_set="0-2")

    with pytest.raises(cpu_pool.CPUPoolError, match="effective CPU set differs") as exc:
        cpu_pool.verify(_plan())

    assert exc.value.status == {
        "group": "microceph",
        "reason": "effective CPU set differs from plan",
        "desired_cpus": "0,1",
        "effective_cpus": "0,1,2",
    }


def test_verify_rejects_lxd_scope_outside_its_quota_slice(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch)
    run = cpu_pool._run

    def run_outside_scope(command):
        if command[-1] == "snap.lxd.cpu-pool.scope":
            return "/system.slice/snap.lxd.cpu-pool.scope"
        return run(command)

    monkeypatch.setattr(cpu_pool, "_run", run_outside_scope)

    with pytest.raises(cpu_pool.CPUPoolError, match="LXD CPU pool scope is outside"):
        cpu_pool.verify(_plan())


def test_verify_rejects_lxd_descendant_outside_its_cpu_pool(tmp_path, monkeypatch):
    _prepare_verification(tmp_path, monkeypatch)
    descendant = (
        tmp_path
        / "cgroup"
        / "system.slice"
        / "snap.lxdcpu.slice"
        / "snap.lxd.cpu-pool.scope"
        / "lxd"
        / "cpuset.cpus.effective"
    )
    descendant.write_text("0")

    with pytest.raises(cpu_pool.CPUPoolError, match="exceeds its CPU pool boundary"):
        cpu_pool.verify(_plan())


def test_apply_irq_policy_uses_housekeeping_cpus_local_to_each_device(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert {mask.irq: mask.requested for mask in state.masks} == {
        40: "0,1",
        41: "0,1",
        42: "6,7",
    }
    assert all(
        cpu_pool_irq._parse_ids(mask.previous, "previous IRQ affinity") == frozenset(range(8))
        for mask in state.masks
    )
    assert all(mask.applied for mask in state.masks)
    assert all(mask.sources for mask in state.masks)
    assert not state.limitations
    assert 99 not in {mask.irq for mask in state.masks}
    assert cpu_pool_irq._read_irq_ids(
        irq_root / "40/smp_affinity_list", "test IRQ affinity"
    ) == frozenset({0, 1})
    assert cpu_pool_irq._read_irq_ids(
        irq_root / "42/smp_affinity_list", "test IRQ affinity"
    ) == frozenset({6, 7})


@pytest.mark.parametrize("with_microceph", [False, True])
def test_network_irq_policy_without_microovn(tmp_path, monkeypatch, with_microceph):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    pools = tuple(
        pool
        for pool in plan.pools
        if pool.name != "microovn" and (with_microceph or pool.name != "microceph")
    )
    topology = plan.topology if with_microceph else replace(plan.topology, osd_devices=())
    plan = replace(plan, pools=pools, topology=topology)

    state = cpu_pool_irq.apply_irq_policy(plan)

    assert {mask.irq for mask in state.masks} == ({40, 41, 42} if with_microceph else {42})
    assert cpu_pool_irq._read_irq_ids(irq_root / "42/smp_affinity_list", "IRQ 42") == {6, 7}
    (irq_root / "42/effective_affinity_list").write_text("6\n")
    monitor_plan = cpu_pool_state.monitor_plan_from_data(
        cpu_pool_state.monitor_plan_data(plan, state)
    )
    assert not cpu_pool_irq.check_irq_policy(monitor_plan).errors
    (irq_root / "42/smp_affinity_list").write_text("0\n")
    assert any(
        "IRQ 42 requested affinity differs" in error
        for error in cpu_pool_irq.check_irq_policy(monitor_plan).errors
    )


def test_verify_irq_policy_accepts_matching_effective_affinity(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())
    for irq, affinity in ((40, "0"), (41, "1"), (42, "6")):
        (irq_root / str(irq) / "effective_affinity_list").write_text(f"{affinity}\n")

    verified = cpu_pool_irq.verify_irq_policy(_irq_plan(), state)

    assert not verified.limitations


def test_verify_irq_policy_reports_effective_affinity_mismatch(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())
    (irq_root / "40/effective_affinity_list").write_text("0-1\n")
    (irq_root / "41/effective_affinity_list").write_text("0-1\n")
    (irq_root / "42/effective_affinity_list").write_text("0\n")

    verified = cpu_pool_irq.verify_irq_policy(_irq_plan(), state)

    assert (
        "IRQ 42 effective affinity 0 falls outside requested affinity 6,7; migration may be pending"
        in (verified.limitations)
    )


def test_verify_irq_policy_rejects_effective_affinity_after_settling_period(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    state = replace(
        state,
        masks=tuple(
            replace(mask, settle_until=expired) if mask.irq == 42 else mask for mask in state.masks
        ),
    )
    (irq_root / "42/effective_affinity_list").write_text("0\n")

    with pytest.raises(cpu_pool.CPUPoolError, match="after the settling period"):
        cpu_pool_irq.verify_irq_policy(_irq_plan(), state)


def test_restore_irq_policy_restores_previous_masks(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    cpu_pool_irq.restore_irq_policy(_irq_plan(), state)

    assert all(
        cpu_pool_irq._read_irq_ids(irq_root / str(irq) / "smp_affinity_list", "test IRQ affinity")
        == frozenset(range(8))
        for irq in (40, 41, 42)
    )


@pytest.mark.parametrize("reuse_irq", [False, True])
def test_irq_policy_rejects_removed_or_reused_irq_ids(tmp_path, monkeypatch, reuse_irq):
    _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    state = cpu_pool_irq.apply_irq_policy(plan)
    network_irq = (
        cpu_pool_irq._SYSFS_ROOT / "devices/pci0000:00/0000:00:01.0/0000:02:00.0/msi_irqs/42"
    )
    network_irq.unlink()
    if reuse_irq:
        block_irq = (
            cpu_pool_irq._SYSFS_ROOT / "devices/pci0000:00/0000:01:00.0/virtio0/block/sda"
        ).parents[2] / "msi_irqs/42"
        block_irq.touch()

    with pytest.raises(cpu_pool.CPUPoolError, match="mapping changed|controller mapping changed"):
        cpu_pool_irq.verify_irq_policy(plan, state)


def test_restore_irq_policy_refuses_reused_irq_id(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    state = cpu_pool_irq.apply_irq_policy(plan)
    network_irq = (
        cpu_pool_irq._SYSFS_ROOT / "devices/pci0000:00/0000:00:01.0/0000:02:00.0/msi_irqs/42"
    )
    network_irq.unlink()
    block_controller = (
        cpu_pool_irq._SYSFS_ROOT / "devices/pci0000:00/0000:01:00.0/virtio0/block/sda"
    ).parents[2]
    (block_controller / "msi_irqs/42").touch()

    with pytest.raises(cpu_pool.CPUPoolError, match="controller mapping changed"):
        cpu_pool_irq.restore_irq_policy(plan, state)


def test_apply_irq_policy_blocks_irqbalance(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)

    def run(command):
        if command[-1] == "irqbalance.service":
            return "ActiveState=active\nUnitFileState=disabled"
        return "ActiveState=inactive\nUnitFileState=disabled"

    monkeypatch.setattr(cpu_pool_irq, "_run", run)

    with pytest.raises(cpu_pool.CPUPoolError, match="Conflicting IRQ manager"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())


@pytest.mark.parametrize("output", ["", "ActiveState=inactive"])
def test_irq_policy_rejects_incomplete_manager_state(monkeypatch, output):
    monkeypatch.setattr(cpu_pool_irq, "_run", lambda command: output)

    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot inspect IRQ manager service state"):
        cpu_pool_irq._check_irq_managers()


def test_apply_irq_policy_blocks_enabled_tuned_manager(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)

    def run(command):
        if command[-1] == "tuned.service":
            return "ActiveState=inactive\nUnitFileState=enabled"
        return "ActiveState=inactive\nUnitFileState=disabled"

    monkeypatch.setattr(cpu_pool_irq, "_run", run)

    with pytest.raises(cpu_pool.CPUPoolError, match="tuned.service"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())


def test_apply_irq_policy_blocks_running_manager_process(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)
    proc_root = cpu_pool_irq._PROC_ROOT
    process = proc_root / "123"
    process.mkdir()
    (process / "comm").write_text("irqbalance\n")

    with pytest.raises(cpu_pool.CPUPoolError, match="process is running"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())


def test_apply_irq_policy_blocks_custom_system_wide_affinity(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (irq_root / "default_smp_affinity_list").write_text("0-3\n")

    with pytest.raises(cpu_pool.CPUPoolError, match="system-wide IRQ affinity"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert (irq_root / "40/smp_affinity_list").read_text().strip() == "0-7"


def test_apply_irq_policy_refuses_custom_irq_affinity_without_known_owner(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (irq_root / "42/smp_affinity_list").write_text("2\n")

    with pytest.raises(cpu_pool.CPUPoolError, match="custom affinity with no known owner"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert (irq_root / "40/smp_affinity_list").read_text().strip() == "0-7"
    assert (irq_root / "42/smp_affinity_list").read_text().strip() == "2"


def test_apply_irq_policy_accepts_default_clipped_to_present_cpus(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (cpu_pool_irq._SYSFS_ROOT / "devices/system/cpu/present").write_text("0-6\n")
    for irq in (40, 41, 42):
        (irq_root / str(irq) / "smp_affinity_list").write_text("0-6\n")

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert all(
        cpu_pool._parse_ids(mask.previous, "previous") == set(range(7)) for mask in state.masks
    )


def test_apply_irq_policy_still_rejects_subset_of_present_cpus(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (cpu_pool_irq._SYSFS_ROOT / "devices/system/cpu/present").write_text("0-6\n")
    (irq_root / "42/smp_affinity_list").write_text("0-5\n")

    with pytest.raises(cpu_pool.CPUPoolError, match="custom affinity with no known owner"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert (irq_root / "42/smp_affinity_list").read_text().strip() == "0-5"


def test_apply_irq_policy_reports_unsteerable_irq(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from OSError(
                errno.EINVAL, "managed IRQ"
            )
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert any("IRQ 42 cannot be steered" in limitation for limitation in state.limitations)
    assert not next(mask for mask in state.masks if mask.irq == 42).applied


def test_monitor_reports_unsteerable_irq_without_hiding_drift(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from OSError(
                errno.EINVAL, "managed IRQ"
            )
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())
    for irq in (40, 41):
        (irq_root / str(irq) / "effective_affinity_list").write_text("0\n")
    verified = cpu_pool_irq.verify_irq_policy(_irq_plan(), state)
    assert not any("requested affinity differs" in item for item in verified.limitations)

    plan_path = tmp_path / "plan.json"
    cpu_pool_state.write_monitor_plan(_irq_plan(), plan_path, state)
    monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_topology", lambda plan, data: None)
    result = cpu_pool_monitor.check_once(plan_path)
    assert result["state"] == "ok"
    assert any("IRQ 42 cannot be steered" in item for item in result["warnings"])

    (irq_root / "42/smp_affinity_list").write_text("6-7\n")
    result = cpu_pool_monitor.check_once(plan_path)
    assert result["state"] == "error"
    assert "IRQ 42 affinity changed" in result["reason"]


def test_apply_irq_policy_reports_read_only_managed_irq(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    affinity_path = irq_root / "42/smp_affinity_list"
    affinity_path.chmod(0o444)
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from PermissionError(
                errno.EPERM, "read-only affinity"
            )
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert any("IRQ 42 cannot be steered" in limitation for limitation in state.limitations)
    assert not next(mask for mask in state.masks if mask.irq == 42).applied


def test_restore_irq_policy_does_not_overwrite_an_unapplied_irq(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from OSError(
                errno.EINVAL, "managed IRQ"
            )
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)
    state = cpu_pool_irq.apply_irq_policy(_irq_plan())
    (irq_root / "42/smp_affinity_list").write_text("6-7\n")
    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write_affinity)

    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot fully restore IRQ policy"):
        cpu_pool_irq.restore_irq_policy(_irq_plan(), state)

    assert cpu_pool_irq._read_irq_ids(
        irq_root / "42/smp_affinity_list", "test IRQ affinity"
    ) == frozenset({6, 7})


def test_apply_irq_policy_rolls_back_after_unexpected_write_failure(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from PermissionError(
                errno.EPERM, "unexpected permission failure"
            )
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)

    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot apply IRQ policy"):
        cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert all(
        cpu_pool_irq._read_irq_ids(irq_root / str(irq) / "smp_affinity_list", "test IRQ affinity")
        == frozenset(range(8))
        for irq in (40, 41)
    )


def test_reapplying_irq_policy_rolls_back_to_entry_affinities(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    previous = cpu_pool_irq.apply_irq_policy(plan)
    housekeeping = replace(plan.pools[0], cpu_ids_by_numa=((0, (2, 3)), (1, (6, 7))))
    updated = replace(plan, pools=(housekeeping, *plan.pools[1:]))
    write_affinity = cpu_pool_irq._write_irq_affinity

    def fail_second_irq(irq, affinity):
        if irq == 41 and affinity == "2,3":
            raise cpu_pool.CPUPoolError("Cannot set affinity")
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", fail_second_irq)
    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot apply IRQ policy"):
        cpu_pool_irq.apply_irq_policy(updated, previous)

    assert cpu_pool_irq._read_irq_ids(irq_root / "40/smp_affinity_list", "IRQ 40") == {0, 1}
    assert cpu_pool_irq._read_irq_ids(irq_root / "41/smp_affinity_list", "IRQ 41") == {0, 1}

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write_affinity)
    reapplied = cpu_pool_irq.apply_irq_policy(updated, previous)
    cpu_pool_irq.restore_irq_policy(updated, reapplied)
    assert cpu_pool_irq._read_irq_ids(irq_root / "40/smp_affinity_list", "IRQ 40") == set(range(8))
