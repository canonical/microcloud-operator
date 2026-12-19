# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import errno
import os
import stat
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest

from cpu_pools import enforcement as cpu_pool
from cpu_pools import irq as cpu_pool_irq
from cpu_pools import monitor as cpu_pool_monitor
from cpu_pools import planner as cpu_planner
from cpu_pools import state as cpu_pool_state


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
    (possible_cpus.parent / "online").write_text("0-7\n")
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
    topology = cpu_planner.HostTopology("amd64", (), (), "", (), (), constraints, (), ())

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
    return cgroup_root


def test_apply_sets_snap_quota_groups_and_owned_slice_dropins(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "_SYSTEMD_UNIT_DIR", tmp_path)
    events = []

    def run(command):
        events.append(("run", command))
        return ""

    def set_quota(*args, **kwargs):
        events.append(("quota", args))

    with (
        patch.object(cpu_pool.snap, "quota_groups", return_value=frozenset()),
        patch.object(cpu_pool.snap, "set_cpu_set_quota", side_effect=set_quota) as set_quota_mock,
        patch.object(cpu_pool, "_run", side_effect=run) as run_mock,
    ):
        cpu_pool.apply(_plan())

    assert set_quota_mock.call_args_list == [
        call("cephcpu", "microceph", "0,1", group_exists=False),
        call("ovncpu", "microovn", "4,5", group_exists=False),
        call("lxdcpu", "lxd", "2,3", group_exists=False),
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
        cpu_pool._parse_ids(mask.previous, "previous IRQ affinity") == frozenset(range(8))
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


def test_apply_irq_policy_records_managed_irq_with_custom_affinity_as_limitation(
    tmp_path, monkeypatch
):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (irq_root / "42/smp_affinity_list").write_text("2\n")
    write_affinity = cpu_pool_irq._write_irq_affinity

    def write(irq, affinity):
        if irq == 42:
            raise cpu_pool.CPUPoolError("Cannot set affinity") from OSError(errno.EIO, "managed")
        write_affinity(irq, affinity)

    monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", write)

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert any("IRQ 42 cannot be steered" in limitation for limitation in state.limitations)
    assert {mask.irq for mask in state.masks if mask.applied} == {40, 41}
    assert (irq_root / "42/smp_affinity_list").read_text().strip() == "2"


def test_apply_irq_policy_steers_driver_spread_irq_at_its_affinity_hint(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (irq_root / "42/smp_affinity_list").write_text("2\n")
    (irq_root / "42/affinity_hint").write_text("00000004\n")

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    mask = next(mask for mask in state.masks if mask.irq == 42)
    assert mask.applied
    assert mask.previous == "2"


def test_apply_irq_policy_does_not_record_requested_mask_as_original(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    (irq_root / "40/smp_affinity_list").write_text("0-1\n")

    state = cpu_pool_irq.apply_irq_policy(_irq_plan())

    assert next(mask for mask in state.masks if mask.irq == 40).previous == "0,1,2,3,4,5,6,7"


def test_irq_policy_can_be_reapplied_and_restored_after_reboot(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    state = cpu_pool_irq.apply_irq_policy(plan)
    stale = cpu_pool_irq.IRQMask(99, "0-7", "0-1", True, state.masks[0].sources)
    saved = replace(state, masks=(*state.masks, stale))
    for irq in (40, 41, 42):
        (irq_root / f"{irq}/smp_affinity_list").write_text("0-7\n")

    reapplied = cpu_pool_irq.apply_irq_policy(plan, saved)

    assert {mask.irq for mask in reapplied.masks} == {40, 41, 42}
    assert all(mask.applied for mask in reapplied.masks)
    for irq in (40, 41, 42):
        (irq_root / f"{irq}/smp_affinity_list").write_text("0-7\n")
    cpu_pool_irq.restore_irq_policy(plan, saved)


def test_irq_checks_ignore_irqbalance_when_there_is_nothing_to_steer(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    plan = replace(plan, topology=replace(plan.topology, osd_devices=(), ovn_devices=()))

    def run(command):
        if command[-1] == "irqbalance.service":
            return "ActiveState=active\nUnitFileState=enabled"
        return "ActiveState=inactive\nUnitFileState=disabled"

    monkeypatch.setattr(cpu_pool_irq, "_run", run)

    assert cpu_pool_irq.check_irq_policy(plan) == cpu_pool_irq.IRQPolicyCheck((), ())
    assert cpu_pool_irq.verify_irq_policy(plan, cpu_pool_irq.IRQPolicyState((), ())).masks == ()


def test_verify_irq_policy_treats_empty_effective_affinity_as_inactive(tmp_path, monkeypatch):
    irq_root = _prepare_irq_files(tmp_path, monkeypatch)
    plan = _irq_plan()
    state = cpu_pool_irq.apply_irq_policy(plan)
    (irq_root / "42/effective_affinity_list").write_text("\n")

    verified = cpu_pool_irq.verify_irq_policy(plan, state)

    assert any("IRQ 42 has no effective affinity" in item for item in verified.limitations)


def test_irq_inventory_follows_bond_and_bridge_to_backing_devices(tmp_path, monkeypatch):
    _prepare_irq_files(tmp_path, monkeypatch)
    net = tmp_path / "sys/class/net"
    for name in ("bond0", "br0"):
        (net / name).mkdir()
    (net / "bond0/lower_eth0").symlink_to(net / "eth0")
    (net / "br0/brif").mkdir()
    (net / "br0/brif/bond0").touch()
    plan = _irq_plan()
    for name in ("bond0", "br0"):
        topology = replace(plan.topology, ovn_devices=(cpu_planner.Device(name, 1),))
        inventory = cpu_pool_irq._irq_inventory(replace(plan, topology=topology))
        assert {assignment.irq for assignment in inventory.assignments} == {40, 41, 42}
