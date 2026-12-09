# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for microcloud charm."""

import json

# Stub out the cos_agent library so we don't need the full charm SDK installed
# during unit tests — the library is tested separately.
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

_cos_agent_stub = ModuleType("charms.grafana_agent.v0.cos_agent")


class _FakeCOSAgentProvider:
    def __init__(self, charm, **kwargs):
        self._charm = charm
        self._scrape_configs_fn = kwargs.get("scrape_configs")

    def _on_refresh(self, *_):
        pass


_cos_agent_stub.COSAgentProvider = _FakeCOSAgentProvider
sys.modules.setdefault("charms", ModuleType("charms"))
sys.modules.setdefault("charms.grafana_agent", ModuleType("charms.grafana_agent"))
sys.modules.setdefault("charms.grafana_agent.v0", ModuleType("charms.grafana_agent.v0"))
sys.modules["charms.grafana_agent.v0.cos_agent"] = _cos_agent_stub

# Stub out the loki_push_api library for the same reason.
_loki_push_api_stub = ModuleType("charms.loki_k8s.v1.loki_push_api")


class _FakeLokiPushApiConsumer:
    def __init__(self, charm, **kwargs):
        self._charm = charm
        self.loki_endpoints = []


_loki_push_api_stub.LokiPushApiConsumer = _FakeLokiPushApiConsumer
sys.modules.setdefault("charms.loki_k8s", ModuleType("charms.loki_k8s"))
sys.modules.setdefault("charms.loki_k8s.v1", ModuleType("charms.loki_k8s.v1"))
sys.modules["charms.loki_k8s.v1.loki_push_api"] = _loki_push_api_stub

# Now import the modules under test.
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import session
from ceph_mgr import CephMgrPrometheus
from cluster_relation import ClusterRelation
from failure_domains import FailureDomains
from network import UnitNetwork
from observability import Observability
from ovn_exporter import OVNExporter


def _no_member_relations():
    relations = MagicMock(spec=ClusterRelation)
    relations.members_relations.return_value = []
    return relations


def test_cpu_refresh_lock_survives_interrupted_parent(monkeypatch):
    import os
    import subprocess

    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import refresh as cpu_pool_refresh

    memory_fd = os.memfd_create("cpu-refresh-lock")
    lock_path = f"/proc/self/fd/{memory_fd}"
    path = MagicMock()
    path.open.side_effect = lambda *args: os.fdopen(os.open(lock_path, os.O_RDWR), "a")
    monkeypatch.setattr(cpu_pool_refresh, "_LOCK", path)
    child = None
    try:
        with cpu_pool_refresh._lock() as lock_fd:
            child = subprocess.Popen(
                [sys.executable, "-c", "print('ready', flush=True); input()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                pass_fds=(lock_fd,),
            )
            assert child.stdout.readline().strip() == "ready"

        with pytest.raises(cpu_pool.CPUPoolError, match="still running"):
            with cpu_pool_refresh._lock():
                pass
        child.stdin.write("\n")
        child.stdin.flush()
        assert child.wait(timeout=10) == 0
        with cpu_pool_refresh._lock():
            pass
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            child.stdin.close()
            child.stdout.close()
        os.close(memory_fd)


@pytest.fixture
def interrupted_cpu_refresh(tmp_path, monkeypatch):
    from cpu_pools import refresh

    marker = tmp_path / "refresh-pending"
    boot = tmp_path / "boot-id"
    boot.write_text("11111111-1111-4111-8111-111111111111\n")
    monkeypatch.setattr(refresh, "_MARKER", marker)
    monkeypatch.setattr(refresh, "_LOCK", tmp_path / "refresh.lock")
    monkeypatch.setattr(refresh, "_BOOT_ID", boot)
    state = refresh._RefreshState(
        boot.read_text().strip(),
        ("lxd",),
        {"lxd": "6/stable", "microcloud": "3/stable"},
        "pending",
    )
    refresh._write_state(state, create=True)
    return refresh, marker, boot


def test_cpu_refresh_recovery_requires_reboot_and_verifies_before_removal(
    interrupted_cpu_refresh, monkeypatch
):
    from cpu_pools.common import CPUPoolError

    refresh, marker, boot = interrupted_cpu_refresh

    def run_command(command, **kwargs):
        if command[2] == "lxd":
            state = refresh._state()
            assert state.phase == "pending"
            assert state.boot_id == boot.read_text().strip()

    run = MagicMock(side_effect=run_command)
    monkeypatch.setattr(refresh.subprocess, "run", run)
    hold = MagicMock()
    monkeypatch.setattr(refresh.snap, "hold", hold)
    monkeypatch.setattr(refresh, "_snapd_changes_pending", lambda: False)
    verify = MagicMock()

    with pytest.raises(CPUPoolError, match="Reboot the host"):
        refresh.recover(verify)
    run.assert_not_called()
    assert refresh._state().phase == "pending"

    boot.write_text("22222222-2222-4222-8222-222222222222\n")

    def check_verification(channels):
        assert channels == {"lxd": "6/stable", "microcloud": "3/stable"}
        assert refresh._state().phase == "completed"
        assert run.call_args_list[0].args[0] == ["snap", "refresh", "--hold", "lxd", "microcloud"]
        assert run.call_args_list[1].args[0] == [
            "snap",
            "refresh",
            "lxd",
            "--channel",
            "6/stable",
            "--cohort=+",
        ]

    refresh.recover(check_verification)
    assert not marker.exists()
    assert all(call.kwargs["pass_fds"] for call in run.call_args_list)
    hold.assert_called_once_with("lxd")


def test_cpu_refresh_recovery_waits_for_snapd_changes(interrupted_cpu_refresh, monkeypatch):
    from cpu_pools.common import CPUPoolError

    refresh, marker, boot = interrupted_cpu_refresh
    boot.write_text("22222222-2222-4222-8222-222222222222\n")
    monkeypatch.setattr(refresh.subprocess, "run", MagicMock())
    monkeypatch.setattr(refresh, "_snapd_changes_pending", lambda: True)
    with pytest.raises(CPUPoolError, match="snapd change is still running"):
        refresh.recover(MagicMock())
    assert marker.exists()
    assert refresh._state().boot_id == "11111111-1111-4111-8111-111111111111"


def test_cpu_refresh_recovery_hold_failure_preserves_transaction(
    interrupted_cpu_refresh, monkeypatch
):
    import subprocess

    import snap

    refresh, marker, boot = interrupted_cpu_refresh
    boot.write_text("22222222-2222-4222-8222-222222222222\n")
    monkeypatch.setattr(
        refresh.subprocess,
        "run",
        MagicMock(side_effect=subprocess.CalledProcessError(1, "snap refresh --hold")),
    )
    with pytest.raises(snap.SnapError, match="Cannot hold managed snap refreshes"):
        refresh.recover(MagicMock())
    assert marker.exists()
    assert refresh._state().boot_id == "11111111-1111-4111-8111-111111111111"


def test_cpu_refresh_recovery_requires_another_reboot_after_interrupted_retry(
    interrupted_cpu_refresh, monkeypatch
):
    import subprocess

    import snap
    from cpu_pools.common import CPUPoolError

    refresh, marker, boot = interrupted_cpu_refresh
    boot.write_text("22222222-2222-4222-8222-222222222222\n")
    run = MagicMock(side_effect=[None, subprocess.TimeoutExpired("snap", 600)])
    monkeypatch.setattr(refresh.subprocess, "run", run)
    monkeypatch.setattr(refresh, "_snapd_changes_pending", lambda: False)
    with pytest.raises(snap.SnapError, match="Cannot refresh lxd"):
        refresh.recover(MagicMock())
    assert refresh._state().boot_id == boot.read_text().strip()
    assert refresh._state().phase == "pending"
    with pytest.raises(CPUPoolError, match="Reboot the host"):
        refresh.recover(MagicMock())
    assert marker.exists()


def test_cpu_refresh_recovery_retries_verification_without_refreshing_again(
    interrupted_cpu_refresh, monkeypatch
):
    from cpu_pools.common import CPUPoolError

    refresh, marker, boot = interrupted_cpu_refresh
    boot.write_text("22222222-2222-4222-8222-222222222222\n")
    run = MagicMock()
    monkeypatch.setattr(refresh.subprocess, "run", run)
    monkeypatch.setattr(refresh.snap, "hold", MagicMock())
    monkeypatch.setattr(refresh, "_snapd_changes_pending", lambda: False)
    with pytest.raises(CPUPoolError, match="CPU verification failed"):
        refresh.recover(MagicMock(side_effect=CPUPoolError("CPU verification failed")))
    assert refresh._state().phase == "completed"
    run.reset_mock()
    refresh.recover(MagicMock())
    run.assert_not_called()
    assert not marker.exists()


def test_cpu_refresh_recovery_rejects_invalid_marker(interrupted_cpu_refresh, monkeypatch):
    from cpu_pools.common import CPUPoolError

    refresh, marker, _ = interrupted_cpu_refresh
    marker.write_text('{"schema_version": 1, "phase": "pending"}')
    run = MagicMock()
    monkeypatch.setattr(refresh.subprocess, "run", run)
    with pytest.raises(CPUPoolError, match="Invalid CPU-managed snap refresh state"):
        refresh.recover(MagicMock())
    run.assert_not_called()
    assert marker.exists()


def test_cpu_refresh_recovery_rejects_symlink_and_missing_marker(
    interrupted_cpu_refresh, monkeypatch
):
    from cpu_pools.common import CPUPoolError

    refresh, marker, _ = interrupted_cpu_refresh
    marker.unlink()
    with pytest.raises(CPUPoolError, match="No CPU-managed snap refresh"):
        refresh.recover(MagicMock())
    marker.symlink_to(marker.parent / "other")
    with pytest.raises(CPUPoolError, match="Invalid CPU-managed snap refresh marker"):
        refresh.recover(MagicMock())


def test_cpu_refresh_recovery_fails_closed_when_boot_id_unavailable(
    interrupted_cpu_refresh, monkeypatch
):
    from cpu_pools.common import CPUPoolError

    refresh, marker, boot = interrupted_cpu_refresh
    boot.unlink()
    run = MagicMock()
    monkeypatch.setattr(refresh.subprocess, "run", run)
    with pytest.raises(CPUPoolError, match="Cannot read boot ID"):
        refresh.recover(MagicMock())
    run.assert_not_called()
    assert marker.exists()


@pytest.mark.parametrize("setup_complete", [True, False])
def test_recover_cpu_refresh_action_verifies_unclustered_host(monkeypatch, setup_complete):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import refresh

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: False)
    check = MagicMock()
    monkeypatch.setattr(cpu_pool, "check_lxd_no_workloads", check)
    monkeypatch.setattr(cpu_pool, "ensure_monitor", MagicMock())
    monkeypatch.setattr(UnitNetwork, "ovn_uplink_interface", lambda self: ("", None))
    monkeypatch.setattr(MicroCloudCharm, "_storage_ceph_paths", lambda self: ([], None))
    verify = MagicMock()
    monkeypatch.setattr(MicroCloudCharm, "_verify_cpu_refresh", verify)
    monkeypatch.setattr(refresh, "require_pending", MagicMock())
    monkeypatch.setattr(refresh, "recover", lambda callback: callback({"lxd": "6/stable"}))
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ops.testing.State(
        stored_states=[
            ops.testing.StoredState(
                owner_path=MicroCloudCharm.handle_kind,
                content={"cpu_setup_complete": setup_complete, "cpu_clustered": False},
            )
        ]
    )
    result = ctx.run(ctx.on.action("recover-cpu-refresh"), state)
    check.assert_called_once()
    verify.assert_called_once()
    assert ctx.action_results["state"] == "verified-awaiting-reconciliation"
    assert isinstance(result.unit_status, ops.testing.BlockedStatus)


@pytest.mark.parametrize("clustered,initialized", [(True, False), (False, True)])
def test_recover_cpu_refresh_action_refuses_clustered_units(monkeypatch, clustered, initialized):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import refresh

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: initialized)
    recover = MagicMock()
    monkeypatch.setattr(refresh, "recover", recover)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ops.testing.State(
        stored_states=[
            ops.testing.StoredState(
                owner_path=MicroCloudCharm.handle_kind,
                content={"cpu_setup_complete": True, "cpu_clustered": clustered},
            )
        ]
    )
    with pytest.raises(ops.testing.ActionFailed, match="requires an unclustered unit"):
        ctx.run(ctx.on.action("recover-cpu-refresh"), state)
    recover.assert_not_called()


def test_recover_cpu_refresh_action_reports_recovery_failure(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import refresh

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: False)
    monkeypatch.setattr(cpu_pool, "check_lxd_no_workloads", MagicMock())
    monkeypatch.setattr(cpu_pool, "ensure_monitor", MagicMock())
    monkeypatch.setattr(UnitNetwork, "ovn_uplink_interface", lambda self: ("", None))
    monkeypatch.setattr(MicroCloudCharm, "_storage_ceph_paths", lambda self: ([], None))
    monkeypatch.setattr(refresh, "require_pending", MagicMock())
    monkeypatch.setattr(
        refresh, "recover", MagicMock(side_effect=cpu_pool.CPUPoolError("Reboot the host"))
    )
    ctx = ops.testing.Context(MicroCloudCharm)
    with pytest.raises(ops.testing.ActionFailed, match="Reboot the host"):
        ctx.run(ctx.on.action("recover-cpu-refresh"), ops.testing.State())
    assert not ctx.action_results


def test_recover_cpu_refresh_action_without_transaction_does_not_change_host(
    monkeypatch, tmp_path
):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import refresh

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: False)
    monkeypatch.setattr(refresh, "_MARKER", tmp_path / "missing")
    ensure_monitor = MagicMock()
    monkeypatch.setattr(cpu_pool, "ensure_monitor", ensure_monitor)
    ctx = ops.testing.Context(MicroCloudCharm)
    with pytest.raises(ops.testing.ActionFailed, match="No CPU-managed snap refresh"):
        ctx.run(ctx.on.action("recover-cpu-refresh"), ops.testing.State())
    ensure_monitor.assert_not_called()


def test_cpu_monitor_upgrade_and_removal_events(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm

    restart = MagicMock()
    remove = MagicMock()
    monkeypatch.setattr("charm.cpu_pool.restart_monitor", restart)
    monkeypatch.setattr("charm.cpu_pool.remove_monitor", remove)
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", lambda self: None)
    monkeypatch.setattr(Observability, "teardown", lambda self, **kwargs: None)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(ctx.on.upgrade_charm(), ops.testing.State())
    restart.assert_called_once()
    assert restart.call_args.args[0] == "microcloud/0"
    ctx.run(ctx.on.remove(), state)
    remove.assert_called_once()
    assert remove.call_args.args[0] == "microcloud/0"


def test_cpu_metrics_enabled_before_failed_planning(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import monitor as cpu_pool_monitor

    def reconcile(charm):
        try:
            charm._ensure_host_cpu_setup({}, {}, lambda channels: None)
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(cpu_pool, "ensure_monitor", MagicMock())
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", MagicMock())
    monkeypatch.setattr(
        MicroCloudCharm, "_host_cpu_inputs", lambda *args: (frozenset(), (), (), ())
    )
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr(
        "charm.cpu_planner.collect_host_topology",
        MagicMock(side_effect=cpu_pool.CPUPoolError("planning failed")),
    )
    refreshed = MagicMock()
    monkeypatch.setattr(MicroCloudCharm, "_cos_agent_refresh", refreshed)
    relation = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(ctx.on.config_changed(), ops.testing.State(relations={relation}))
    assert state.unit_status.message == "planning failed"
    assert cpu_pool_monitor.METRICS_ENABLED_PATH.exists()
    refreshed.assert_called_once()

    def check_jobs(charm):
        jobs = charm._scrape_configs()
        charm.unit.status = ops.ActiveStatus(
            "cpu" if any(job["job_name"] == "microcloud-host-cpu-pool" for job in jobs) else "none"
        )

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", check_jobs)
    monkeypatch.setattr("observability.snap.is_installed", lambda name: False)
    state = ctx.run(ctx.on.config_changed(), state)
    assert state.unit_status.message == "cpu"


def test_cpu_metrics_relation_removal_does_not_restart_endpoint(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import monitor as cpu_pool_monitor

    def attempted(charm):
        charm._stored.cpu_monitor_attempted = True

    relation = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    original_reconcile = MicroCloudCharm._reconcile
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", attempted)
    state = ctx.run(ctx.on.config_changed(), ops.testing.State(relations={relation}))
    cpu_pool_monitor.enable_metrics()
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", original_reconcile)
    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: True)
    monkeypatch.setattr(MicroCloudCharm, "_check_cluster_mode", lambda *args: None)
    monkeypatch.setattr(UnitNetwork, "ovn_uplink_interface", lambda self: ("", "test stop"))
    monkeypatch.setattr(
        Observability, "teardown", lambda self, **kwargs: cpu_pool_monitor.disable_metrics()
    )
    ctx.run(ctx.on.relation_broken(relation), state)
    assert not cpu_pool_monitor.METRICS_ENABLED_PATH.exists()


def test_cpu_metrics_stay_enabled_when_another_cos_relation_remains(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import monitor as cpu_pool_monitor

    def reconcile(charm):
        if charm._cos_related():
            cpu_pool_monitor.enable_metrics()

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    teardown = MagicMock()
    monkeypatch.setattr(Observability, "teardown", teardown)
    first = ops.testing.Relation("cos-agent")
    second = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    ctx.run(ctx.on.relation_broken(first), ops.testing.State(relations={first, second}))
    assert cpu_pool_monitor.METRICS_ENABLED_PATH.exists()
    teardown.assert_not_called()


def test_cpu_metrics_flag_failure_blocks_reconcile(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm

    def attempted(charm):
        charm._stored.cpu_monitor_attempted = True

    relation = ops.testing.Relation("cos-agent")
    peer = ops.testing.PeerRelation("cluster", local_unit_data={"microcloud-ready": "true"})
    orchestrator = ops.testing.Relation(
        "orchestrator", local_unit_data={"microcloud-ready": "true"}
    )
    ctx = ops.testing.Context(MicroCloudCharm)
    original_reconcile = MicroCloudCharm._reconcile
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", attempted)
    state = ctx.run(
        ctx.on.config_changed(), ops.testing.State(relations={relation, peer, orchestrator})
    )
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", original_reconcile)
    monkeypatch.setattr(
        "charm.cpu_pool_monitor.enable_metrics",
        MagicMock(side_effect=OSError("read-only filesystem")),
    )
    state = ctx.run(ctx.on.config_changed(), state)
    assert state.unit_status.message == "Host CPU pool metrics: read-only filesystem"
    assert "microcloud-ready" not in state.get_relation(peer.id).local_unit_data
    assert "microcloud-ready" not in state.get_relation(orchestrator.id).local_unit_data


@pytest.mark.parametrize("enabled", [False, True])
def test_cpu_pool_opt_in_selects_deployment_path(monkeypatch, enabled):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    installs = MagicMock()
    managed = MagicMock()

    def reconcile(charm):
        try:
            charm._prepare_host_cpu_setup({"lxd": "6/stable"}, {}, installs)
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_ensure_host_cpu_setup", managed)
    monkeypatch.setattr(cpu_pool, "has_initial_setup_state", lambda: False)
    monkeypatch.setattr("charm.snap.is_installed_checked", lambda name: False)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(), ops.testing.State(config={"enable-host-cpu-pools": enabled})
    )
    if enabled:
        managed.assert_called_once()
        installs.assert_not_called()
    else:
        installs.assert_called_once_with({"lxd": "6/stable"})
        managed.assert_not_called()
        from dataclasses import replace

        state = ctx.run(
            ctx.on.config_changed(), replace(state, config={"enable-host-cpu-pools": True})
        )
        assert "after deployment has started" in state.unit_status.message
        managed.assert_not_called()


def test_cpu_pool_disabling_does_not_abandon_started_setup(monkeypatch):
    from dataclasses import replace

    import ops.testing

    from charm import MicroCloudCharm

    managed = MagicMock()

    def reconcile(charm):
        charm._prepare_host_cpu_setup({}, {}, lambda channels: None)

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_ensure_host_cpu_setup", managed)
    monkeypatch.setattr("charm.snap.is_installed_checked", lambda name: False)
    monkeypatch.setattr("charm.cpu_pool.has_initial_setup_state", lambda: True)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(), ops.testing.State(config={"enable-host-cpu-pools": True})
    )
    ctx.run(ctx.on.config_changed(), replace(state, config={"enable-host-cpu-pools": False}))
    assert managed.call_count == 2


def test_cpu_pool_can_be_disabled_after_unvalidated_planning(monkeypatch):
    from dataclasses import replace

    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    installs = MagicMock()
    remove_monitor = MagicMock()
    refresh = MagicMock()

    def reconcile(charm):
        try:
            charm._prepare_host_cpu_setup({}, {}, installs)
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    def fail_planning(charm, *args):
        charm._expect_cpu_monitor()
        raise cpu_pool.CPUPoolError("unvalidated profile")

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_ensure_host_cpu_setup", fail_planning)
    monkeypatch.setattr(MicroCloudCharm, "_cos_agent_refresh", refresh)
    monkeypatch.setattr(cpu_pool, "remove_monitor", remove_monitor)
    monkeypatch.setattr(cpu_pool, "has_initial_setup_state", lambda: False)
    monkeypatch.setattr("charm.snap.is_installed_checked", lambda name: False)
    relation = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(),
        ops.testing.State(relations={relation}, config={"enable-host-cpu-pools": True}),
    )
    assert state.unit_status.message == "unvalidated profile"
    ctx.run(ctx.on.config_changed(), replace(state, config={"enable-host-cpu-pools": False}))
    remove_monitor.assert_called_once()
    installs.assert_called_once()
    assert refresh.call_count == 2


def test_cancelling_cpu_setup_precedes_metrics_and_existing_cluster_checks(monkeypatch):
    from dataclasses import replace

    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import monitor as cpu_pool_monitor

    original_reconcile = MicroCloudCharm._reconcile

    def attempted(charm):
        charm._stored.cpu_setup_mode = "enabled"
        charm._stored.cpu_monitor_attempted = True

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", attempted)
    relation = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(),
        ops.testing.State(relations={relation}, config={"enable-host-cpu-pools": True}),
    )
    monkeypatch.setattr(MicroCloudCharm, "_reconcile", original_reconcile)
    remove = MagicMock()
    enable = MagicMock(side_effect=OSError("read-only filesystem"))
    monkeypatch.setattr(cpu_pool, "remove_monitor", remove)
    monkeypatch.setattr(cpu_pool, "has_initial_setup_state", lambda: False)
    monkeypatch.setattr(cpu_pool_monitor, "enable_metrics", enable)
    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: True)
    monkeypatch.setattr(MicroCloudCharm, "_check_cluster_mode", lambda *args: None)
    monkeypatch.setattr(UnitNetwork, "ovn_uplink_interface", lambda self: ("", "test stop"))
    state = ctx.run(
        ctx.on.config_changed(), replace(state, config={"enable-host-cpu-pools": False})
    )
    assert state.unit_status.message == "test stop"
    remove.assert_called_once()
    enable.assert_not_called()


def test_cpu_pool_disabled_refuses_interrupted_setup(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    installs = MagicMock()

    def reconcile(charm):
        try:
            charm._prepare_host_cpu_setup({}, {}, installs)
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(cpu_pool, "has_initial_setup_state", lambda: True)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(ctx.on.config_changed(), ops.testing.State())
    assert "enable host CPU pools to recover" in state.unit_status.message
    installs.assert_not_called()


def test_cpu_pool_cannot_be_enabled_after_microcloud_was_installed(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    managed = MagicMock()

    def reconcile(charm):
        try:
            charm._prepare_host_cpu_setup({}, {}, lambda channels: None)
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_ensure_host_cpu_setup", managed)
    monkeypatch.setattr(cpu_pool, "has_initial_setup_state", lambda: False)
    monkeypatch.setattr("charm.snap.is_installed_checked", lambda name: True)
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(), ops.testing.State(config={"enable-host-cpu-pools": True})
    )
    assert "after MicroCloud has been installed" in state.unit_status.message
    managed.assert_not_called()


def test_cpu_pool_opt_in_blocks_unvalidated_profile_before_install(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool
    from cpu_pools import planner as cpu_planner

    installs = MagicMock()

    def reconcile(charm):
        try:
            charm._prepare_host_cpu_setup({"lxd": "6/stable"}, {}, installs)
        except (cpu_pool.CPUPoolError, cpu_planner.CPUPlannerError) as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(
        MicroCloudCharm, "_host_cpu_inputs", lambda *args: (frozenset(), (), (), ())
    )
    monkeypatch.setattr(cpu_pool, "ensure_monitor", MagicMock())
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", MagicMock())
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr("charm.snap.is_installed_checked", lambda name: False)
    monkeypatch.setattr(cpu_planner, "collect_host_topology", lambda **kwargs: object())
    monkeypatch.setattr(
        cpu_planner,
        "validated_cpu_plan",
        MagicMock(side_effect=cpu_planner.CPUPlannerError("unvalidated profile")),
    )
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(
        ctx.on.config_changed(), ops.testing.State(config={"enable-host-cpu-pools": True})
    )
    assert state.unit_status.message == "unvalidated profile"
    installs.assert_not_called()


def test_unmanaged_host_does_not_advertise_cpu_monitor(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm

    def check_jobs(charm):
        jobs = charm._scrape_configs()
        charm.unit.status = ops.ActiveStatus(
            "cpu" if any(job["job_name"] == "microcloud-host-cpu-pool" for job in jobs) else "none"
        )

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", check_jobs)
    monkeypatch.setattr("observability.snap.is_installed", lambda name: False)
    relation = ops.testing.Relation("cos-agent")
    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(ctx.on.config_changed(), ops.testing.State(relations={relation}))
    assert state.unit_status.message == "none"


# ---------------------------------------------------------------------------
# logging (Loki) relation handlers
# ---------------------------------------------------------------------------


class TestLokiRelationHandlers:
    def _make_charm_stub(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._observability = MagicMock(spec=Observability)
        stub._loki_consumer = MagicMock()
        return stub

    def test_joined_points_lxd_at_the_published_endpoints(self):
        from charm import MicroCloudCharm

        stub = self._make_charm_stub()
        MicroCloudCharm._on_loki_push_api_endpoint_joined(stub, MagicMock())
        stub._observability.ensure_loki.assert_called_once_with(stub._loki_consumer.loki_endpoints)

    def test_departed_repoints_lxd_at_a_remaining_endpoint(self):
        from charm import MicroCloudCharm

        stub = self._make_charm_stub()
        stub._loki_consumer.loki_endpoints = [{"url": "http://otelcol-1:3500/loki/api/v1/push"}]
        MicroCloudCharm._on_loki_push_api_endpoint_departed(stub, MagicMock())
        stub._observability.ensure_loki.assert_called_once_with(
            [{"url": "http://otelcol-1:3500/loki/api/v1/push"}]
        )
        stub._observability.teardown_loki.assert_not_called()

    def test_departed_stops_lxd_streaming_logs_when_no_endpoint_is_left(self):
        from charm import MicroCloudCharm

        stub = self._make_charm_stub()
        stub._loki_consumer.loki_endpoints = []
        MicroCloudCharm._on_loki_push_api_endpoint_departed(stub, MagicMock())
        stub._observability.teardown_loki.assert_called_once()
        stub._observability.ensure_loki.assert_not_called()

    def test_broken_stops_lxd_streaming_logs(self):
        from charm import MicroCloudCharm

        stub = self._make_charm_stub()
        stub._loki_consumer.loki_endpoints = [{"url": "http://otelcol-1:3500/loki/api/v1/push"}]
        MicroCloudCharm._on_loki_push_api_endpoint_broken(stub, MagicMock())
        stub._observability.teardown_loki.assert_called_once()


# ---------------------------------------------------------------------------
# ceph_mgr tests
# ---------------------------------------------------------------------------


class TestCephMgrPrometheus:
    def test_default_port(self):
        ceph = CephMgrPrometheus()
        assert ceph.port == 9283

    def test_custom_port(self):
        ceph = CephMgrPrometheus(port=9284)
        assert ceph.port == 9284

    def test_is_mgr_active_true(self):
        ceph = CephMgrPrometheus()
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = (
            "Service              Startup  Current  Notes\n"
            "microceph.daemon     enabled  active   -\n"
            "microceph.mgr        enabled  active   -\n"
            "microceph.mon        enabled  active   -\n"
        )
        with patch("subprocess.run", return_value=mock_result):
            assert ceph.is_mgr_active() is True

    def test_is_mgr_active_false_when_not_installed(self):
        ceph = CephMgrPrometheus()
        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stdout = ""
        with patch("subprocess.run", return_value=mock_result):
            assert ceph.is_mgr_active() is False

    def test_is_mgr_active_false_when_inactive(self):
        ceph = CephMgrPrometheus()
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "microceph.mgr        enabled  inactive  -\n"
        with patch("subprocess.run", return_value=mock_result):
            assert ceph.is_mgr_active() is False

    def test_ensure_enabled_skips_when_no_mgr(self):
        ceph = CephMgrPrometheus()
        with patch.object(ceph, "is_mgr_active", return_value=False):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                mock_ceph.assert_not_called()

    def test_ensure_enabled_calls_ceph_commands(self):
        ceph = CephMgrPrometheus(port=9283)
        with patch.object(ceph, "is_mgr_active", return_value=True):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                calls = [str(c) for c in mock_ceph.call_args_list]
                assert any("enable" in c for c in calls)
                assert any("server_addr" in c for c in calls)
                assert any("server_port" in c for c in calls)

    def test_ensure_enabled_skips_rbd_stats_pools_when_empty(self):
        ceph = CephMgrPrometheus(port=9283)
        with patch.object(ceph, "is_mgr_active", return_value=True):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                calls = [str(c) for c in mock_ceph.call_args_list]
                assert not any("rbd_stats_pools" in c for c in calls)

    def test_ensure_enabled_sets_rbd_stats_pools_when_configured(self):
        ceph = CephMgrPrometheus(port=9283, rbd_stats_pools="pool1,pool2")
        with patch.object(ceph, "is_mgr_active", return_value=True):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                calls = [str(c) for c in mock_ceph.call_args_list]
                assert any("rbd_stats_pools" in c and "pool1,pool2" in c for c in calls)

    def test_ensure_enabled_excludes_perf_counters_by_default(self):
        ceph = CephMgrPrometheus(port=9283)
        with patch.object(ceph, "is_mgr_active", return_value=True):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                calls = [str(c) for c in mock_ceph.call_args_list]
                assert any("exclude_perf_counters" in c and "True" in c for c in calls)

    def test_ensure_enabled_includes_perf_counters_when_enabled(self):
        ceph = CephMgrPrometheus(port=9283, enable_perf_metrics=True)
        with patch.object(ceph, "is_mgr_active", return_value=True):
            with patch.object(ceph, "_ceph") as mock_ceph:
                ceph.ensure_enabled()
                calls = [str(c) for c in mock_ceph.call_args_list]
                assert any("exclude_perf_counters" in c and "False" in c for c in calls)


# ---------------------------------------------------------------------------
# ovn_exporter tests
# ---------------------------------------------------------------------------


class TestOVNExporter:
    def test_default_channel(self):
        ovn = OVNExporter()
        assert ovn.channel == "latest/edge"

    def test_custom_channel(self):
        ovn = OVNExporter(channel="1/stable")
        assert ovn.channel == "1/stable"

    def test_is_healthy_not_installed(self):
        ovn = OVNExporter()
        with patch.object(ovn, "_is_installed", return_value=False):
            ok, reason = ovn.is_healthy()
            assert ok is False
            assert "not installed" in reason

    def test_is_healthy_missing_connection(self):
        ovn = OVNExporter()
        with (
            patch.object(ovn, "_is_installed", return_value=True),
            patch.object(
                ovn,
                "_missing_connections",
                return_value=[("ovn-exporter:ovn-chassis", "microovn:ovn-chassis")],
            ),
            patch.object(ovn, "_is_service_active", return_value=True),
        ):
            ok, reason = ovn.is_healthy()
            assert ok is False
            assert "Missing snap connections" in reason

    def test_is_healthy_service_inactive(self):
        ovn = OVNExporter()
        with (
            patch.object(ovn, "_is_installed", return_value=True),
            patch.object(ovn, "_missing_connections", return_value=[]),
            patch.object(ovn, "_is_service_active", return_value=False),
        ):
            ok, reason = ovn.is_healthy()
            assert ok is False
            assert "not active" in reason

    def test_is_healthy_all_ok(self):
        ovn = OVNExporter()
        with (
            patch.object(ovn, "_is_installed", return_value=True),
            patch.object(ovn, "_missing_connections", return_value=[]),
            patch.object(ovn, "_is_service_active", return_value=True),
        ):
            ok, reason = ovn.is_healthy()
            assert ok is True
            assert reason == ""

    def test_remove_noop_when_not_installed(self):
        ovn = OVNExporter()
        with patch.object(ovn, "_is_installed", return_value=False):
            with patch("ovn_exporter._run") as mock_run:
                ovn.remove()
                mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# preseed YAML generation
# ---------------------------------------------------------------------------


class TestPreseed:
    def _inputs(self, **overrides):
        from preseed import PreseedInputs, SystemEntry

        base = {
            "initiator_address": "10.0.0.1",
            "session_passphrase": "secret",
            "systems": [
                SystemEntry(name="node1", address="10.0.0.1"),
                SystemEntry(name="node2", address="10.0.0.2"),
            ],
        }
        base.update(overrides)
        return PreseedInputs(**base)

    def test_unicast_systems_have_addresses(self):
        from preseed import build_preseed

        doc = build_preseed(self._inputs())
        assert doc["initiator_address"] == "10.0.0.1"
        assert "lookup_subnet" not in doc
        assert doc["systems"][0] == {"name": "node1", "address": "10.0.0.1"}
        assert doc["systems"][1]["address"] == "10.0.0.2"

    def test_passphrase_present(self):
        from preseed import build_preseed

        doc = build_preseed(self._inputs())
        assert doc["session_passphrase"] == "secret"

    def test_ceph_section_included(self):
        from preseed import build_preseed

        doc = build_preseed(
            self._inputs(with_ceph=True, ceph_cephfs=True, ceph_public_network="10.0.0.0/24")
        )
        assert doc["ceph"]["cephfs"] is True
        assert doc["ceph"]["public_network"] == "10.0.0.0/24"

    def test_ceph_omitted_when_disabled(self):
        from preseed import build_preseed

        doc = build_preseed(self._inputs(with_ceph=False, ceph_cephfs=True))
        assert "ceph" not in doc

    def test_ovn_uplink_section(self):
        from preseed import SystemEntry, build_preseed

        doc = build_preseed(
            self._inputs(
                systems=[
                    SystemEntry(name="node1", address="10.0.0.1", ovn_uplink_interface="eth1"),
                    SystemEntry(name="node2", address="10.0.0.2", ovn_uplink_interface="eth2"),
                ],
                with_ovn=True,
                ovn_ipv4_gateway="192.0.2.1/24",
            )
        )
        assert doc["ovn"]["ipv4_gateway"] == "192.0.2.1/24"
        assert doc["systems"][0]["ovn_uplink_interface"] == "eth1"
        assert doc["systems"][1]["ovn_uplink_interface"] == "eth2"

    def test_ovn_omitted_without_interface(self):
        from preseed import build_preseed

        doc = build_preseed(self._inputs(with_ovn=True))
        assert "ovn" not in doc
        assert "ovn_uplink_interface" not in doc["systems"][0]

    def test_storage_direct_paths(self):
        from preseed import SystemEntry, build_preseed

        doc = build_preseed(
            self._inputs(
                systems=[
                    SystemEntry(
                        name="node1",
                        address="10.0.0.1",
                        storage_local_path="/dev/nvme0n1",
                        storage_ceph_paths=["/dev/nvme1n1", "/dev/nvme2n1"],
                        storage_wipe=True,
                    ),
                    SystemEntry(name="node2", address="10.0.0.2"),
                ],
                with_ceph=True,
            )
        )
        assert doc["systems"][0]["storage"]["local"] == {
            "path": "/dev/nvme0n1",
            "wipe": True,
        }
        assert doc["systems"][0]["storage"]["ceph"] == [
            {"path": "/dev/nvme1n1", "wipe": True},
            {"path": "/dev/nvme2n1", "wipe": True},
        ]
        assert "storage" not in doc["systems"][1]

    def test_storage_without_wipe(self):
        from preseed import SystemEntry, build_preseed

        doc = build_preseed(
            self._inputs(
                systems=[
                    SystemEntry(
                        name="node1",
                        address="10.0.0.1",
                        storage_local_path="/dev/nvme0n1",
                    ),
                ],
            )
        )
        assert doc["systems"][0]["storage"]["local"] == {"path": "/dev/nvme0n1"}

    def test_storage_wipe_is_on_by_default(self):
        import yaml

        charmcraft = yaml.safe_load((Path(__file__).parents[2] / "charmcraft.yaml").read_text())
        assert charmcraft["config"]["options"]["storage-wipe"]["default"] is True

    def test_storage_options_follow_the_system_that_owns_the_disks(self):
        from preseed import SystemEntry, build_preseed

        doc = build_preseed(
            self._inputs(
                systems=[
                    SystemEntry(
                        name="orchestrator",
                        address="10.0.0.1",
                        storage_ceph_paths=["/dev/sdb"],
                        storage_wipe=True,
                    ),
                    SystemEntry(
                        name="member",
                        address="10.0.0.2",
                        storage_local_path="/dev/sdc",
                        storage_ceph_paths=["/dev/sdd"],
                        storage_encrypt=True,
                    ),
                ],
                with_ceph=True,
            )
        )

        assert doc["systems"][0]["storage"]["ceph"] == [{"path": "/dev/sdb", "wipe": True}]
        assert doc["systems"][1]["storage"] == {
            "local": {"path": "/dev/sdc", "encrypt": True},
            "ceph": [{"path": "/dev/sdd", "encrypt": True}],
        }

    def test_storage_omitted_without_paths(self):
        from preseed import build_preseed

        doc = build_preseed(self._inputs())
        assert "storage" not in doc["systems"][0]

    def test_lookup_timeout_included_when_set(self):
        from preseed import build_preseed

        assert "lookup_timeout" not in build_preseed(self._inputs())
        assert build_preseed(self._inputs(lookup_timeout=300))["lookup_timeout"] == 300

    def test_render_produces_yaml(self):
        import yaml

        from preseed import render

        text = render(self._inputs())
        parsed = yaml.safe_load(text)
        assert parsed["initiator_address"] == "10.0.0.1"


# ---------------------------------------------------------------------------
# snap installation helpers
# ---------------------------------------------------------------------------


class TestSnap:
    def test_ensure_snaps_skips_empty_channel(self):
        import snap

        with patch("snap.install") as mock_install, patch("snap.hold") as mock_hold:
            snap.ensure_snaps({"lxd": "6/stable", "microceph": "", "microcloud": "3/stable"})
            installed = [c.args[0] for c in mock_install.call_args_list]
            assert "microceph" not in installed
            assert "lxd" in installed
            assert "microcloud" in installed
            assert mock_hold.call_count == 2

    def test_install_uses_cohort(self):
        import snap

        with patch("snap.is_installed", return_value=False):
            with patch("snap._run") as mock_run:
                snap.install("lxd", "6/stable")
                mock_run.assert_called_once_with(
                    ["snap", "install", "lxd", "--channel", "6/stable", "--cohort=+"]
                )

    def test_install_refreshes_when_present(self):
        import snap

        with patch("snap.is_installed", return_value=True):
            with patch("snap._run") as mock_run:
                snap.install("lxd", "6/stable")
                mock_run.assert_called_once_with(
                    ["snap", "refresh", "lxd", "--channel", "6/stable", "--cohort=+"]
                )


# ---------------------------------------------------------------------------
# membership validation
# ---------------------------------------------------------------------------


class TestMembershipValidation:
    def test_consistent(self):
        from cluster import validate_membership

        problems = validate_membership({"node1", "node2"}, {"node1", "node2"})
        assert problems == []

    def test_member_without_juju_unit_blocks(self):
        from cluster import validate_membership

        problems = validate_membership({"node1"}, {"node1", "node2"})
        assert any("node2" in p and "not deployed as a Juju unit" in p for p in problems)

    def test_juju_unit_not_a_member_blocks(self):
        from cluster import validate_membership

        problems = validate_membership({"node1", "node3"}, {"node1"})
        assert any("node3" in p and "not a MicroCloud member" in p for p in problems)


# ---------------------------------------------------------------------------
# ClusterCoordinator: per-unit OVN uplink interface / underlay IP
# ---------------------------------------------------------------------------


class TestClusterCoordinatorOvnFields:
    def _harness(self):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
peers:
  cluster:
    interface: microcloud-peer
""",
        )
        harness.begin()
        return harness

    def test_peer_systems_includes_ovn_fields(self):
        from cluster import ClusterCoordinator, PeerSystem

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            harness.add_relation_unit(rel_id, "test-charm/1")

            coordinator.publish_identity(
                "node0",
                "10.0.0.1",
                ovn_uplink_interface="eth0",
                ovn_underlay_ip="10.0.1.1",
                storage_local_path="/dev/nvme0n1",
                storage_ceph_paths=["/dev/nvme1n1", "/dev/nvme2n1"],
            )
            harness.update_relation_data(
                rel_id,
                "test-charm/1",
                {
                    "microcloud-name": "node1",
                    "microcloud-address": "10.0.0.2",
                    "microcloud-ovn-uplink-interface": "eth1",
                    "microcloud-ovn-underlay-ip": "10.0.1.2",
                    "microcloud-storage-local-path": "/dev/nvme0n1",
                    "microcloud-storage-ceph-paths": '["/dev/nvme1n1"]',
                },
            )

            systems = coordinator.peer_systems()
            assert (
                PeerSystem(
                    name="node0",
                    address="10.0.0.1",
                    ovn_uplink_interface="eth0",
                    ovn_underlay_ip="10.0.1.1",
                    storage_local_path="/dev/nvme0n1",
                    storage_ceph_paths=["/dev/nvme1n1", "/dev/nvme2n1"],
                )
                in systems
            )
            assert (
                PeerSystem(
                    name="node1",
                    address="10.0.0.2",
                    ovn_uplink_interface="eth1",
                    ovn_underlay_ip="10.0.1.2",
                    storage_local_path="/dev/nvme0n1",
                    storage_ceph_paths=["/dev/nvme1n1"],
                )
                in systems
            )

            members = coordinator.all_members()
            assert ("node0", "10.0.0.1") in members
            assert ("node1", "10.0.0.2") in members
        finally:
            harness.cleanup()

    def test_peer_systems_defaults_empty_ovn_fields(self):
        from cluster import ClusterCoordinator, PeerSystem

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            harness.add_relation("cluster", "test-charm")

            coordinator.publish_identity("node0", "10.0.0.1")

            assert coordinator.peer_systems() == [PeerSystem(name="node0", address="10.0.0.1")]
        finally:
            harness.cleanup()


class TestClusterCoordinatorLoopbackAddresses:
    def _harness(self):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
peers:
  cluster:
    interface: microcloud-peer
""",
        )
        harness.begin()
        return harness

    def test_addresses_are_published_with_the_identity(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            harness.add_relation_unit(rel_id, "test-charm/1")
            harness.update_relation_data(
                rel_id,
                "test-charm/1",
                {
                    "microcloud-name": "node1",
                    "microcloud-address": "fd00:2::2",
                    "microcloud-loopback-addresses": '{"fd00:3::/64": "fd00:3::2"}',
                },
            )

            coordinator.publish_identity(
                "node0", "fd00:2::1", loopback_addresses={"fd00:3::/64": "fd00:3::1"}
            )

            by_name = {system.name: system for system in coordinator.peer_systems()}
            assert by_name["node0"].loopback_addresses == {"fd00:3::/64": "fd00:3::1"}
            assert by_name["node1"].loopback_addresses == {"fd00:3::/64": "fd00:3::2"}
        finally:
            harness.cleanup()

    def test_missing_or_malformed_addresses_are_empty(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            for unit, raw in (
                ("test-charm/1", None),
                ("test-charm/2", "[1, 2"),
                ("test-charm/3", "[]"),
            ):
                harness.add_relation_unit(rel_id, unit)
                data = {"microcloud-name": unit[-1], "microcloud-address": f"fd00:2::{unit[-1]}"}
                if raw is not None:
                    data["microcloud-loopback-addresses"] = raw
                harness.update_relation_data(rel_id, unit, data)

            assert [system.loopback_addresses for system in coordinator.peer_systems()] == [{}] * 3
        finally:
            harness.cleanup()

    def test_published_ready_follows_publish_ready(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            assert not coordinator.published_ready()
            harness.add_relation("cluster", "test-charm")
            assert not coordinator.published_ready()
            coordinator.publish_ready()
            assert coordinator.published_ready()
        finally:
            harness.cleanup()


class TestUnreachablePeer:
    NETWORK = "fd00:3::/64"

    def _check(self, derived, systems, answers=True):
        import ipaddress

        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.derived_addresses.return_value = {
            ipaddress.IPv6Network(network): ipaddress.IPv6Address(address)
            for network, address in derived.items()
        }
        stub._coordinator = MagicMock()
        stub._coordinator.peer_systems.return_value = systems
        with (
            patch("charm.microcloud.hostname", return_value="node0"),
            patch("charm.loopback.reachable", return_value=answers) as reachable,
        ):
            return MicroCloudCharm._unreachable_peer(stub), reachable

    def _system(self, name, addresses):
        from cluster import PeerSystem

        return PeerSystem(name=name, address="fd00:2::9", loopback_addresses=addresses)

    def test_nothing_to_wait_for_without_derived_addresses(self):
        waiting, reachable = self._check({}, [self._system("node1", {self.NETWORK: "fd00:3::2"})])
        assert waiting is None
        reachable.assert_not_called()

    def test_each_peer_is_pinged_from_this_units_address_in_the_same_network(self):
        systems = [
            self._system("node0", {self.NETWORK: "fd00:3::1"}),
            self._system("node1", {self.NETWORK: "fd00:3::2"}),
            self._system("node2", {self.NETWORK: "fd00:3::3", "fd00:4::/64": "fd00:4::3"}),
        ]
        waiting, reachable = self._check({self.NETWORK: "fd00:3::1"}, systems)

        assert waiting is None
        assert [call.args for call in reachable.call_args_list] == [
            ("fd00:3::1", "fd00:3::2"),
            ("fd00:3::1", "fd00:3::3"),
        ]

    def test_peers_are_checked_in_name_order(self):
        systems = [
            self._system("node2", {self.NETWORK: "fd00:3::3"}),
            self._system("node1", {self.NETWORK: "fd00:3::2"}),
        ]
        waiting, _ = self._check({self.NETWORK: "fd00:3::1"}, systems, answers=False)
        assert waiting == "Waiting for node1 to answer on fd00:3::2"

    def test_a_peer_that_does_not_answer_is_named(self):
        systems = [self._system("node1", {self.NETWORK: "fd00:3::2"})]
        waiting, _ = self._check({self.NETWORK: "fd00:3::1"}, systems, answers=False)
        assert waiting == "Waiting for node1 to answer on fd00:3::2"


# ---------------------------------------------------------------------------
# _preseed_inputs (ceph public/internal network only derived with Ceph disks)
# ---------------------------------------------------------------------------


class TestPreseedInputs:
    def _sessions(self, config: dict, cidrs: dict):
        network = MagicMock(spec=UnitNetwork)
        network.space_cidr.side_effect = lambda name: cidrs.get(name, "")
        return session.JoinSessions(
            relations=_no_member_relations(),
            unit=MagicMock(),
            coordinator=MagicMock(),
            network=network,
            config=config,
            charm_dir=Path("/charm"),
            stored=SimpleNamespace(),
            hold_status=MagicMock(),
        )

    def test_ceph_networks_omitted_without_ceph_storage_disks(self):
        sessions = self._sessions(
            config={"snap-channel-microceph": "squid/stable"},
            cidrs={"ceph-public": "10.42.0.0/24", "ceph-internal": "10.42.1.0/24"},
        )

        inputs = sessions._preseed_inputs("10.0.0.1", "secret", [])

        assert inputs.ceph_public_network == ""
        assert inputs.ceph_internal_network == ""
        # Regardless of a resolvable binding (e.g. Juju's default-space
        # fallback for an endpoint that was never explicitly --bind-ed),
        # the network must not be looked up at all without Ceph disks -
        # "microcloud preseed" would otherwise reject the whole document.
        sessions._network.space_cidr.assert_not_called()

    def test_ceph_networks_derived_with_ceph_storage_disks(self):
        from preseed import SystemEntry

        sessions = self._sessions(
            config={"snap-channel-microceph": "squid/stable"},
            cidrs={"ceph-public": "10.42.0.0/24", "ceph-internal": "10.42.1.0/24"},
        )

        systems = [
            SystemEntry(name="node1", address="10.0.0.1", storage_ceph_paths=["/dev/nvme1n1"])
        ]
        inputs = sessions._preseed_inputs("10.0.0.1", "secret", systems)

        assert inputs.ceph_public_network == "10.42.0.0/24"
        assert inputs.ceph_internal_network == "10.42.1.0/24"

    def test_ovn_is_in_the_preseed_with_a_microovn_channel(self):
        sessions = self._sessions(config={"snap-channel-microovn": "latest/edge"}, cidrs={})

        assert sessions._preseed_inputs("10.0.0.1", "secret", []).with_ovn is True

    def test_ovn_is_left_out_with_bgp_uplinks(self):
        sessions = self._sessions(
            config={"snap-channel-microovn": "latest/edge", "bgp-uplinks": "eth1,eth2"},
            cidrs={},
        )

        assert sessions._preseed_inputs("10.0.0.1", "secret", []).with_ovn is False


class TestEnsureBGP:
    def _stub(self, config: dict, derived: dict):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub.config = config
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.derived_addresses.return_value = derived
        stub._bgp_uplinks.side_effect = lambda: MicroCloudCharm._bgp_uplinks(stub)
        return stub

    def test_nothing_to_do_without_uplinks(self):
        from charm import MicroCloudCharm

        stub = self._stub({}, {})
        with patch("charm.bgp.ensure") as ensure:
            assert MicroCloudCharm._ensure_bgp(stub) is None
        ensure.assert_not_called()

    def test_uplinks_need_a_microovn_channel(self):
        from charm import MicroCloudCharm

        stub = self._stub({"bgp-uplinks": "eth1", "snap-channel-microovn": ""}, {})
        assert "snap-channel-microovn" in MicroCloudCharm._ensure_bgp(stub)

    def test_renders_from_the_derived_address(self):
        import ipaddress

        from charm import MicroCloudCharm

        network = ipaddress.IPv6Network("fd2b:5d1a:7c93:6::/64")
        stub = self._stub(
            {"bgp-uplinks": "eth1,eth2", "snap-channel-microovn": "latest/edge"},
            {network: ipaddress.IPv6Address("fd2b:5d1a:7c93:6:0:1:0:7")},
        )
        with patch("charm.bgp.ensure", return_value=None) as ensure:
            assert MicroCloudCharm._ensure_bgp(stub) is None

        conf = ensure.call_args.args[0]
        assert "router id 0.0.0.7;" in conf
        assert "local as 4200000007;" in conf
        assert 'interface "eth1"' in conf and 'interface "eth2"' in conf


# ---------------------------------------------------------------------------
# _storage_local_path / _storage_ceph_paths (device paths from Juju storage)
# ---------------------------------------------------------------------------


class TestStoragePaths:
    def _harness(self):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
storage:
  local:
    type: block
    multiple:
      range: 0-1
  ceph:
    type: block
    multiple:
      range: 0-
""",
            config="""
options:
  ceph-osd-architectures:
    type: string
    default: "amd64"
""",
        )
        harness.begin()
        return harness

    def test_local_path_empty_when_unattached(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            assert MicroCloudCharm._storage_local_path(harness.charm) == ""
        finally:
            harness.cleanup()

    def test_ceph_paths_empty_when_unattached(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            assert MicroCloudCharm._storage_ceph_paths(harness.charm) == ([], None)
        finally:
            harness.cleanup()

    def test_local_path_returns_attached_device(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            harness.add_storage("local", count=1, attach=True)
            location = harness.charm.model.storages["local"][0].location
            assert MicroCloudCharm._storage_local_path(harness.charm) == str(location)
        finally:
            harness.cleanup()

    def test_ceph_paths_returns_all_attached_devices(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            harness.add_storage("ceph", count=3, attach=True)
            with patch("platform.machine", return_value="x86_64"):
                paths, problem = MicroCloudCharm._storage_ceph_paths(harness.charm)
            assert problem is None
            assert len(paths) == 3
            assert all(path for path in paths)
        finally:
            harness.cleanup()

    def test_ceph_paths_blocks_on_disallowed_architecture(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            harness.add_storage("ceph", count=1, attach=True)
            with patch("platform.machine", return_value="aarch64"):
                paths, problem = MicroCloudCharm._storage_ceph_paths(harness.charm)
            assert paths == []
            assert problem == (
                "Ceph storage attached but arm64 is not in ceph-osd-architectures "
                "(amd64); detach it"
            )
        finally:
            harness.cleanup()

    def test_ceph_paths_disallowed_architecture_without_storage(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            with patch("platform.machine", return_value="aarch64"):
                assert MicroCloudCharm._storage_ceph_paths(harness.charm) == ([], None)
        finally:
            harness.cleanup()

    def test_ceph_paths_allows_configured_architectures(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            harness.update_config({"ceph-osd-architectures": "amd64, arm64"})
            harness.add_storage("ceph", count=2, attach=True)
            with patch("platform.machine", return_value="aarch64"):
                paths, problem = MicroCloudCharm._storage_ceph_paths(harness.charm)
            assert problem is None
            assert len(paths) == 2
        finally:
            harness.cleanup()

    def test_ceph_paths_empty_config_allows_no_architecture(self):
        from charm import MicroCloudCharm

        harness = self._harness()
        try:
            harness.update_config({"ceph-osd-architectures": ""})
            harness.add_storage("ceph", count=1, attach=True)
            with patch("platform.machine", return_value="x86_64"):
                paths, problem = MicroCloudCharm._storage_ceph_paths(harness.charm)
            assert paths == []
            assert problem == (
                "Ceph storage attached but amd64 is not in ceph-osd-architectures "
                "(empty); detach it"
            )
        finally:
            harness.cleanup()


class TestStorageProblem:
    def _check(
        self,
        *,
        local="",
        ceph=(),
        microceph="tentacle/stable",
        cephfs=False,
        found=None,
        error=None,
    ):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub.config = {"snap-channel-microceph": microceph, "ceph-cephfs": cephfs}
        stub._storage_local_path.return_value = local
        stub._storage_ceph_paths.return_value = (list(ceph), None)
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.lxd_cluster.own_name", return_value="member1"),
            patch("charm.storage_health.problems", return_value=found or []) as problems,
        ):
            if error:
                problems.side_effect = error
            return MicroCloudCharm._storage_problem(stub), problems

    def test_a_unit_without_storage_is_not_checked(self):
        problem, problems = self._check()
        assert problem is None
        problems.assert_not_called()

    def test_ceph_disks_are_not_expected_without_microceph(self):
        problem, problems = self._check(ceph=["/dev/sdc"], microceph="")
        assert problem is None
        problems.assert_not_called()

    def test_storage_in_place_is_no_problem(self):
        problem, problems = self._check(local="/dev/sdb3", ceph=["/dev/sdc", "/dev/sdd"])
        assert problem is None
        problems.assert_called_once_with(
            "node1", "member1", local=True, ceph_disks=2, cephfs=False
        )

    def test_cephfs_is_passed_on(self):
        _, problems = self._check(ceph=["/dev/sdc"], cephfs=True)
        problems.assert_called_once_with(
            "node1", "member1", local=False, ceph_disks=1, cephfs=True
        )

    def test_missing_storage_is_listed(self):
        problem, _ = self._check(
            ceph=["/dev/sdc"],
            found=["0 of 1 Ceph disks on node1 are in MicroCeph", 'no "remote" storage pool'],
        )
        assert problem == (
            "Cluster formed without storage: 0 of 1 Ceph disks on node1 are in MicroCeph; "
            'no "remote" storage pool'
        )

    def test_storage_that_cannot_be_read_is_reported(self):
        import storage_health

        problem, _ = self._check(
            ceph=["/dev/sdc"], error=storage_health.StorageHealthError("microceph is down")
        )
        assert problem == "Cannot check the storage of node1: microceph is down"


# ---------------------------------------------------------------------------
# microcloud CLI wrappers
# ---------------------------------------------------------------------------


class TestMicroCloudWrappers:
    def test_is_initialized_false_when_snap_absent(self):
        import microcloud

        with patch("microcloud.is_snap_installed", return_value=False):
            assert microcloud.is_initialized() is False

    def test_is_initialized_true_on_exit_zero(self):
        import microcloud

        with patch("microcloud.is_snap_installed", return_value=True):
            with patch("microcloud.subprocess.run", return_value=MagicMock(returncode=0)):
                assert microcloud.is_initialized() is True

    def test_is_initialized_false_on_nonzero(self):
        import microcloud

        with patch("microcloud.is_snap_installed", return_value=True):
            with patch(
                "microcloud.subprocess.run",
                return_value=MagicMock(returncode=1, stderr="uninitialized"),
            ):
                assert microcloud.is_initialized() is False

    def test_list_members_parses_json(self):
        import microcloud

        payload = json.dumps(
            [
                {"name": "node1", "address": "10.0.0.1:9443", "status": "ONLINE"},
                {"name": "node2", "address": "10.0.0.2:9443", "status": "ONLINE"},
            ]
        )
        with patch(
            "microcloud.subprocess.run", return_value=MagicMock(returncode=0, stdout=payload)
        ):
            members = microcloud.list_members()
        assert [m.name for m in members] == ["node1", "node2"]
        assert members[0].address == "10.0.0.1:9443"

    def test_list_members_raises_on_error(self):
        import microcloud

        with patch(
            "microcloud.subprocess.run", return_value=MagicMock(returncode=1, stderr="boom")
        ):
            with pytest.raises(microcloud.MicroCloudError):
                microcloud.list_members()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


class TestHeldStatus:
    def test_held_status_is_not_overwritten(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._network.derived_addresses.return_value = {}
        stub._ensure_bgp.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._cos_related.return_value = False
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()
        stub._sessions = MagicMock()

        def deploy(*args):
            stub._status_held = True

        stub._reconcile_deploy.side_effect = deploy
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.microcloud.is_initialized", return_value=False),
        ):
            _reconcile_orchestrator(stub)

        stub._set_status.assert_not_called()

    def test_an_unusable_network_option_blocks(self):
        import ops

        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = (
            "ceph-public-network: '10.0.0.0/24' is not an IPv6 /64 or /56"
        )
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()

        MicroCloudCharm._reconcile(stub)

        assert stub.unit.status == ops.BlockedStatus(
            "ceph-public-network: '10.0.0.0/24' is not an IPv6 /64 or /56"
        )
        stub._coordinator.publish_identity.assert_not_called()

    def test_a_loopback_problem_blocks(self):
        import ops

        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()

        with patch("charm.loopback.ensure", return_value="Cannot put addresses on lo: boom"):
            MicroCloudCharm._reconcile(stub)

        assert stub.unit.status == ops.BlockedStatus("Cannot put addresses on lo: boom")
        stub._coordinator.publish_identity.assert_not_called()

    def test_status_set_when_nothing_is_held(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._network.derived_addresses.return_value = {}
        stub._ensure_bgp.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._cos_related.return_value = False
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()
        stub._sessions = MagicMock()
        stub._reconcile_deploy.return_value = None
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.microcloud.is_initialized", return_value=False),
        ):
            _reconcile_orchestrator(stub)

        stub._set_status.assert_called_once_with(initialized=False)


# ---------------------------------------------------------------------------
# Join sessions
# ---------------------------------------------------------------------------


class TestSessionCoordinator:
    """The join session the leader publishes on the peer relation."""

    def _harness(self):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
peers:
  cluster:
    interface: microcloud-peer
""",
        )
        harness.set_leader(True)
        harness.begin()
        return harness

    def test_session_round_trips(self):
        from cluster import ClusterCoordinator, JoinSession

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            harness.add_relation("cluster", "test-charm")
            assert coordinator.session() is None

            opened = JoinSession(
                id="abc", address="10.0.0.1", systems=["node1", "node2"], deadline=123.0
            )
            coordinator.publish_session(opened)
            assert coordinator.session() == opened

            coordinator.publish_session(None)
            assert coordinator.session() is None
        finally:
            harness.cleanup()

    def test_only_the_leader_publishes_a_session(self):
        from cluster import ClusterCoordinator, JoinSession

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            harness.add_relation("cluster", "test-charm")
            harness.set_leader(False)

            coordinator.publish_session(JoinSession("abc", "10.0.0.1", ["node1"], 1.0))

            assert coordinator.session() is None
        finally:
            harness.cleanup()

    def test_malformed_session_is_ignored(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            harness.update_relation_data(rel_id, "test-charm", {"join-session": '{"id": 1}'})

            assert coordinator.session() is None
        finally:
            harness.cleanup()


class TestSession:
    """Starting and following join session workers."""

    @pytest.fixture(autouse=True)
    def _state_dir(self, tmp_path):
        with patch("session.STATE_DIR", tmp_path):
            yield tmp_path

    def test_start_hands_the_document_to_a_detached_worker(self, _state_dir):
        import subprocess

        import session

        worker = MagicMock(pid=42)
        with (
            patch("session.subprocess.Popen", return_value=worker) as popen,
            patch("session.stop") as stop,
            patch.dict("os.environ", {"JUJU_CONTEXT_ID": "microcloud/0-hook-1", "PATH": "/bin"}),
        ):
            pid = session.start(
                "abc",
                "passphrase: secret\n",
                "microcloud/0",
                Path("/charm"),
                retry_until=123.5,
                replacing=7,
            )

        assert pid == 42
        stop.assert_called_once_with(7)
        assert popen.call_args.args[0] == [
            "/usr/bin/python3",
            "/charm/src/join_session.py",
            "abc",
            str(_state_dir / "session.json"),
            "123.5",
            "microcloud/0",
            "/charm",
        ]

        kwargs = popen.call_args.kwargs
        assert kwargs["stdin"] == subprocess.PIPE
        # The hook's own output must not be inherited, or Juju waits on it.
        assert kwargs["stdout"] not in (None, subprocess.PIPE)
        assert kwargs["start_new_session"] is True
        # juju-exec refuses to run from what looks like a hook context.
        assert "JUJU_CONTEXT_ID" not in kwargs["env"]
        assert kwargs["env"]["PATH"] == "/bin"

        worker.stdin.write.assert_called_once_with("passphrase: secret\n")
        worker.stdin.close.assert_called_once()
        assert "secret" not in "".join(p.read_text() for p in _state_dir.iterdir())

    def test_session_passphrase_is_the_sessions_own(self):
        import session

        passphrase = session.session_passphrase("secret", "abc")

        assert passphrase == session.session_passphrase("secret", "abc")
        assert passphrase != session.session_passphrase("secret", "abd")
        assert passphrase != session.session_passphrase("other", "abc")
        assert "secret" not in passphrase

    def test_session_passphrase_is_empty_without_a_secret(self):
        """One derived from the session ID alone could be guessed."""
        import session

        assert session.session_passphrase("", "abc") == ""

    def test_start_failure_raises(self):
        import session

        with (
            patch("session.subprocess.Popen", side_effect=OSError("no python3")),
            pytest.raises(session.SessionError),
        ):
            session.start("abc", "doc", "microcloud/0", Path("/charm"))

    def test_result_waits_for_the_worker(self, _state_dir):
        import session

        assert session.result("abc") is None

        (_state_dir / "session.json").write_text(
            json.dumps({"id": "abc", "rc": 1, "output": "Error: boom\n"})
        )
        assert session.result("abc") == (1, "Error: boom\n")

    def test_result_ignores_another_session(self, _state_dir):
        import session

        (_state_dir / "session.json").write_text(json.dumps({"id": "abc", "rc": 0}))

        assert session.result("def") is None

    def test_clear_forgets_the_result(self, _state_dir):
        import session

        (_state_dir / "session.json").write_text(json.dumps({"id": "abc", "rc": 0}))

        session.clear()

        assert session.result("abc") is None

    def test_is_running_only_matches_a_worker(self):
        import session

        assert session.is_running(0) is False
        with patch(
            "session.Path.read_bytes", return_value=b"/usr/bin/python3\0x/join_session.py\0"
        ):
            assert session.is_running(42) is True
        # A reused PID belongs to something else.
        with patch("session.Path.read_bytes", return_value=b"/usr/sbin/sshd\0"):
            assert session.is_running(42) is False
        with patch("session.Path.read_bytes", side_effect=FileNotFoundError):
            assert session.is_running(42) is False

    def test_stop_terminates_only_a_running_worker(self):
        import signal

        import session

        with patch("session.is_running", return_value=True), patch("session.os.killpg") as kill:
            session.stop(42)
        kill.assert_called_once_with(42, signal.SIGTERM)

        with patch("session.is_running", return_value=False), patch("session.os.killpg") as kill:
            session.stop(42)
        kill.assert_not_called()


class TestJoinSessionWorker:
    """The background worker itself."""

    def _run(self, tmp_path, attempts, now):
        import join_session

        results = [MagicMock(returncode=rc, stdout=out, stderr="") for rc, out in attempts]
        result_file = tmp_path / "session.json"
        with (
            patch("join_session.subprocess.run", side_effect=results) as run,
            patch("join_session.time.time", side_effect=now),
            patch("join_session.time.sleep") as sleep,
        ):
            rc = join_session.run("abc", "doc", str(result_file), retry_until=100.0)
        return rc, json.loads(result_file.read_text()), run, sleep

    def test_retries_until_the_session_opens(self, tmp_path):
        rc, data, run, sleep = self._run(
            tmp_path,
            attempts=[(1, "No active session\n"), (1, "No active session\n"), (0, "joined\n")],
            now=[10.0, 20.0, 30.0],
        )

        assert rc == 0
        assert data == {
            "id": "abc",
            "rc": 0,
            "output": "No active session\nNo active session\njoined\n",
        }
        assert run.call_count == 3
        assert all(c.kwargs["input"] == "doc" for c in run.call_args_list)
        assert run.call_args.args[0] == ["microcloud", "preseed"]
        assert sleep.call_count == 2

    def test_gives_up_at_the_deadline(self, tmp_path):
        rc, data, run, _ = self._run(
            tmp_path,
            attempts=[(1, "No active session\n"), (1, "No active session\n")],
            now=[50.0, 150.0],
        )

        assert rc == 1
        assert data["rc"] == 1
        assert run.call_count == 2

    def test_dispatches_join_session_ended(self):
        import join_session

        with patch("join_session.subprocess.run") as run:
            join_session.dispatch("microcloud/0", "/charm")

        run.assert_called_once_with(
            [
                "/usr/bin/juju-exec",
                "-u",
                "microcloud/0",
                "JUJU_DISPATCH_PATH=hooks/join_session_ended /charm/dispatch",
            ],
            check=False,
        )


class TestGrowCoordinator:
    """Peer relation state the leader uses to tell forming from growing."""

    def _harness(self):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
peers:
  cluster:
    interface: microcloud-peer
""",
        )
        harness.set_leader(True)
        harness.begin()
        return harness

    def _publish(self, harness, rel_id, unit, name, address, initialized):
        harness.add_relation_unit(rel_id, unit)
        harness.update_relation_data(
            rel_id,
            unit,
            {
                "microcloud-name": name,
                "microcloud-address": address,
                "microcloud-initialized": "true" if initialized else "false",
            },
        )

    def test_pending_systems_excludes_clustered_units(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            self._publish(harness, rel_id, "test-charm/1", "node1", "10.0.0.1", True)
            self._publish(harness, rel_id, "test-charm/2", "node2", "10.0.0.2", False)

            assert {s.name for s in coordinator.pending_systems()} == {"node2"}
        finally:
            harness.cleanup()

    def test_membership_overrides_lagging_flags(self):
        """A unit that has just joined still publishes "false" until its next hook."""
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            self._publish(harness, rel_id, "test-charm/1", "node1", "10.0.0.1", False)
            self._publish(harness, rel_id, "test-charm/2", "node2", "10.0.0.2", False)

            pending = coordinator.pending_systems({"node0", "node1"})
            assert {s.name for s in pending} == {"node2"}
        finally:
            harness.cleanup()

    def test_all_ready_for_pending_units_ignores_members(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            # A member of a cluster formed outside Juju, which never reports ready.
            self._publish(harness, rel_id, "test-charm/1", "node1", "10.0.0.1", True)
            self._publish(harness, rel_id, "test-charm/2", "node2", "10.0.0.2", False)
            pending = [system for system in coordinator.peer_systems() if system.name == "node2"]

            assert coordinator.all_ready(pending) is False

            harness.update_relation_data(rel_id, "test-charm/2", {"microcloud-ready": "true"})
            assert coordinator.all_ready(pending) is True
        finally:
            harness.cleanup()

    def test_any_initialized(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            self._publish(harness, rel_id, "test-charm/1", "node1", "10.0.0.1", False)
            assert coordinator.any_initialized() is False

            self._publish(harness, rel_id, "test-charm/2", "node2", "10.0.0.2", True)
            assert coordinator.any_initialized() is True
        finally:
            harness.cleanup()


def test_cpu_setup_does_not_apply_a_plan_after_topology_changes(tmp_path, monkeypatch):
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    stub = MagicMock(spec=MicroCloudCharm)
    stub.unit.name = "microcloud/0"
    stub._network = MagicMock(spec=UnitNetwork)
    stub._network.configured_network.return_value = None
    stub._network.binding_network.return_value = None
    stub._bgp_uplinks.return_value = []
    stub._host_cpu_inputs.side_effect = lambda channels, system: MicroCloudCharm._host_cpu_inputs(
        stub, channels, system
    )
    initial, changed, plan = object(), object(), object()
    install = MagicMock()
    with (
        patch("charm.cpu_pool.ensure_monitor"),
        patch("charm.cpu_pool.verify_recorded_setup", return_value=False),
        patch("charm.cpu_planner.collect_host_topology", side_effect=[initial, changed]),
        patch("charm.cpu_planner.validated_cpu_plan", return_value=plan),
        patch("charm.snap.is_installed", return_value=False),
        patch("charm.cpu_pool.apply_initial_setup") as apply,
        pytest.raises(cpu_pool.CPUPoolError, match="changed during snap install"),
    ):
        MicroCloudCharm._ensure_host_cpu_setup(
            stub,
            {"lxd": "6/stable"},
            {"ovn_uplink_interface": "", "storage_ceph_paths": []},
            install,
        )
    install.assert_called_once()
    apply.assert_not_called()


def test_cpu_setup_missing_verified_plan_blocks_later_hook(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    topology = object()

    def reconcile(charm):
        try:
            charm._ensure_host_cpu_setup(
                {"lxd": "6/stable"},
                {"ovn_uplink_interface": "", "storage_ceph_paths": []},
                lambda channels: None,
            )
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))
        else:
            charm.unit.status = ops.ActiveStatus()

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_bgp_uplinks", lambda self: [])
    monkeypatch.setattr(UnitNetwork, "binding_network", lambda self, binding: None)
    monkeypatch.setattr(UnitNetwork, "configured_network", lambda self, binding: None)
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    verify_status = MagicMock()
    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", verify_status)
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    applied_at = []
    apply = MagicMock(side_effect=lambda plan: applied_at.append(datetime.now(timezone.utc)))
    monkeypatch.setattr(cpu_pool, "apply_initial_setup", apply)
    monkeypatch.setattr("charm.cpu_planner.collect_host_topology", lambda **kwargs: topology)
    monkeypatch.setattr("charm.cpu_planner.validated_cpu_plan", lambda *args, **kwargs: object())
    monkeypatch.setattr("snap.is_installed", lambda name: False)

    ctx = ops.testing.Context(MicroCloudCharm)
    first = ctx.run(ctx.on.config_changed(), ops.testing.State())
    assert isinstance(first.unit_status, ops.testing.ActiveStatus)
    assert verify_status.call_args.args[2] >= applied_at[0]
    second = ctx.run(ctx.on.config_changed(), first)
    assert isinstance(second.unit_status, ops.testing.BlockedStatus)
    assert "verified CPU pool plan is missing" in second.unit_status.message
    apply.assert_called_once()


def test_status_action_reports_cpu_monitor_error(monkeypatch):
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    def reconcile(charm):
        charm._stored.cpu_setup_complete = True

    def read_status(*args):
        raise cpu_pool.CPUPoolError("monitor status is stale")

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr("charm.cpu_pool_monitor.read_status", read_status)
    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: False)
    monkeypatch.setattr(MicroCloudCharm, "_is_orchestrator", lambda self: False)

    ctx = ops.testing.Context(MicroCloudCharm)
    state = ctx.run(ctx.on.config_changed(), ops.testing.State())
    ctx.run(ctx.on.action("status"), state)
    assert ctx.action_results["cpu-pool-monitor-state"] == "unverified"
    assert "monitor status is stale" in ctx.action_results["cpu-pool-monitor-error"]


@pytest.mark.parametrize("bgp_mode", [False, True])
def test_cpu_inputs_distinguish_ovn_placement_from_network_irqs(monkeypatch, bgp_mode):
    from charm import MicroCloudCharm

    stub = MagicMock()
    stub._bgp_uplinks.return_value = ["fabric0"] if bgp_mode else []
    stub._network.configured_network.side_effect = lambda name: name == "ovn-underlay"
    names = {
        "cluster": "management0",
        "ceph-public": "storage0",
        "ceph-internal": "storage1",
    }
    stub._network.binding_network.side_effect = lambda name: SimpleNamespace(
        interfaces=[SimpleNamespace(name=names[name])]
    )
    monkeypatch.setattr(
        "charm.cpu_planner.physical_network_devices", lambda names: tuple(sorted(names))
    )
    components, osds, ovn, network = MicroCloudCharm._host_cpu_inputs(
        stub,
        {"lxd": "6/stable", "microceph": "latest/stable", "microovn": "latest/stable"},
        {"ovn_uplink_interface": "uplink0", "storage_ceph_paths": ["/dev/sda"]},
    )
    assert components == frozenset({"lxd", "microceph", "microovn"})
    assert osds == ("/dev/sda",)
    if bgp_mode:
        assert ovn == ()
        assert network == ("fabric0", "management0", "storage0", "storage1")
    else:
        assert ovn == ("management0", "uplink0")
        assert network == ("management0", "storage0", "storage1", "uplink0")


def test_cpu_inputs_ignore_stale_ovn_uplink_when_microovn_disabled(monkeypatch):
    from charm import MicroCloudCharm

    stub = MagicMock()
    stub._bgp_uplinks.return_value = []
    stub._network.binding_network.return_value = SimpleNamespace(
        interfaces=[SimpleNamespace(name="management0")]
    )
    monkeypatch.setattr("charm.cpu_planner.physical_network_devices", lambda names: names)
    _, _, ovn, network = MicroCloudCharm._host_cpu_inputs(
        stub,
        {"lxd": "6/stable"},
        {"ovn_uplink_interface": "missing0", "storage_ceph_paths": []},
    )
    assert ovn == ()
    assert network == ("management0",)


@pytest.mark.parametrize("socket_was_active", [False, True])
def test_apply_cpu_plan_action_reports_pending_restart(monkeypatch, socket_was_active):
    import ops

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    stub = MagicMock()
    stub._stored = SimpleNamespace(cpu_setup_complete=True, cpu_proposed_plan="")
    stub._cluster_channels.return_value = {"lxd": "6/stable"}
    stub._network.ovn_uplink_interface.return_value = ("", None)
    stub._storage_ceph_paths.return_value = ([], None)
    stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
    event = MagicMock()
    plan = SimpleNamespace(profile_name="test")

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: True)
    monkeypatch.setattr(cpu_pool, "apply_maintenance", lambda *args: plan)
    monkeypatch.setattr(cpu_pool, "maintenance_socket_was_active", lambda: socket_was_active)
    monkeypatch.setattr(cpu_pool, "monitor_plan_data", lambda _: {"pools": []})

    MicroCloudCharm._on_apply_cpu_plan(stub, event)

    stub._coordinator.withdraw_ready.assert_called_once()
    stub._relations.publish_member.assert_called_once_with({}, ready=False)
    assert stub.unit.status == ops.BlockedStatus("CPU pool maintenance is awaiting verification")
    event.set_results.assert_called_once()
    assert event.set_results.call_args.args[0]["state"] == "applied-awaiting-service-restart"
    assert event.set_results.call_args.args[0]["socket-start-required"] is socket_was_active
    event.fail.assert_not_called()


def test_apply_cpu_plan_action_reports_maintenance_failure(monkeypatch):
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    stub = MagicMock()
    stub._stored = SimpleNamespace(cpu_setup_complete=True, cpu_proposed_plan="")
    stub._cluster_channels.return_value = {"lxd": "6/stable"}
    stub._network.ovn_uplink_interface.return_value = ("", None)
    stub._storage_ceph_paths.return_value = ([], None)
    stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
    event = MagicMock()

    monkeypatch.setattr("charm.microcloud.is_initialized", lambda: True)
    monkeypatch.setattr(
        cpu_pool,
        "apply_maintenance",
        MagicMock(side_effect=cpu_pool.CPUPoolError("service still running")),
    )

    MicroCloudCharm._on_apply_cpu_plan(stub, event)

    event.fail.assert_called_once_with("service still running")
    event.set_results.assert_not_called()


def test_cpu_setup_retries_interrupted_recovery_before_install(monkeypatch):
    import ops
    import ops.testing

    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    recovered = [False]
    installs = []

    def recover():
        if not recovered[0]:
            raise cpu_pool.CPUPoolError("Interrupted CPU setup requires recovery")

    def reconcile(charm):
        try:
            charm._ensure_host_cpu_setup(
                {"lxd": "6/stable"},
                {"ovn_uplink_interface": "", "storage_ceph_paths": []},
                lambda channels: installs.append(channels),
            )
        except cpu_pool.CPUPoolError as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))
        else:
            charm.unit.status = ops.ActiveStatus()

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_bgp_uplinks", lambda self: [])
    monkeypatch.setattr(UnitNetwork, "binding_network", lambda self, binding: None)
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", recover)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: True)
    ctx = ops.testing.Context(MicroCloudCharm)
    first = ctx.run(ctx.on.config_changed(), ops.testing.State())
    assert isinstance(first.unit_status, ops.testing.BlockedStatus)
    assert not installs
    recovered[0] = True
    second = ctx.run(ctx.on.update_status(), first)
    assert isinstance(second.unit_status, ops.testing.ActiveStatus)
    assert installs == [{"lxd": "6/stable"}]


def test_cpu_setup_does_not_refresh_snaps_when_monitor_is_unverified(monkeypatch):
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    stub = MagicMock(spec=MicroCloudCharm)
    stub.unit.name = "microcloud/0"
    stub._stored = SimpleNamespace(cpu_setup_owned_snaps={}, cpu_setup_complete=True)
    stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
    install = MagicMock()
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: True)
    monkeypatch.setattr(cpu_pool, "clear_component_installs", lambda: None)

    def unverified(*args):
        raise cpu_pool.CPUPoolError("monitor status is stale")

    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", unverified)
    with pytest.raises(cpu_pool.CPUPoolError, match="monitor status is stale"):
        MicroCloudCharm._ensure_host_cpu_setup(stub, {"lxd": "6/stable"}, {}, install)
    install.assert_not_called()


@pytest.mark.parametrize("failure", ["install", "install_after", "apply"])
def test_cpu_setup_retries_charm_owned_components_across_hooks(tmp_path, monkeypatch, failure):
    import ops
    import ops.testing

    import snap
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    channels = {"lxd": "6/stable", "microceph": "tentacle/stable", "microovn": "26.03/stable"}
    installed = {}
    attempts = []
    initial = object()

    def install(one):
        name = next(iter(one))
        attempts.append(name)
        if failure == "install" and name == "microovn" and attempts.count(name) == 1:
            raise snap.SnapError("injected install failure")
        if name in ("microceph", "microovn"):
            installed[name] = {"revision": "1", "install-date": name, "config": {}}
        if failure == "install_after" and name == "microovn" and attempts.count(name) == 1:
            raise snap.SnapError("injected failure after installation")

    applies = []

    def apply(plan):
        applies.append(plan)
        if failure == "apply" and len(applies) == 1:
            raise cpu_pool.CPUPoolError("injected apply failure")

    def reconcile(charm):
        try:
            charm._ensure_host_cpu_setup(
                channels, {"ovn_uplink_interface": "", "storage_ceph_paths": []}, install
            )
        except (cpu_pool.CPUPoolError, snap.SnapError) as exc:
            charm.unit.status = ops.BlockedStatus(str(exc))
        else:
            charm.unit.status = ops.ActiveStatus()

    monkeypatch.setattr(MicroCloudCharm, "_reconcile", reconcile)
    monkeypatch.setattr(MicroCloudCharm, "_bgp_uplinks", lambda self: [])
    monkeypatch.setattr(UnitNetwork, "binding_network", lambda self, binding: None)
    monkeypatch.setattr(UnitNetwork, "configured_network", lambda self, binding: None)
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr(cpu_pool, "apply_initial_setup", apply)
    monkeypatch.setattr("charm.cpu_planner.collect_host_topology", lambda **kwargs: initial)
    monkeypatch.setattr("charm.cpu_planner.validated_cpu_plan", lambda *args, **kwargs: object())
    monkeypatch.setattr(snap, "is_installed", lambda name: False)
    monkeypatch.setattr(snap, "component_install_identity", lambda name: installed.get(name))
    monkeypatch.setattr(snap, "check_component_uninitialized", lambda name: None)
    monkeypatch.setattr(snap, "install", lambda name, channel: install({name: channel}))
    monkeypatch.setattr(snap, "hold", lambda name: None)

    ctx = ops.testing.Context(MicroCloudCharm)
    first = ctx.run(ctx.on.config_changed(), ops.testing.State())
    assert isinstance(first.unit_status, ops.testing.BlockedStatus)
    second = ctx.run(ctx.on.config_changed(), first)
    assert isinstance(second.unit_status, ops.testing.ActiveStatus)
    assert attempts.count("microceph") == 2


@pytest.mark.parametrize("installed_before_interrupt", [False, True])
def test_cpu_setup_recovers_component_install_after_hook_interruption(
    tmp_path, monkeypatch, installed_before_interrupt
):
    import snap
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr(cpu_pool, "apply_initial_setup", lambda plan: None)
    topology = object()
    monkeypatch.setattr("charm.cpu_planner.collect_host_topology", lambda **kwargs: topology)
    monkeypatch.setattr("charm.cpu_planner.validated_cpu_plan", lambda *args, **kwargs: object())
    monkeypatch.setattr(snap, "is_installed", lambda name: False)
    monkeypatch.setattr(snap, "check_component_uninitialized", lambda name: None)
    installed = {}
    identity = {"revision": "1", "install-date": "now", "tracking-channel": "stable", "config": {}}
    monkeypatch.setattr(snap, "component_install_identity", lambda name: installed.get(name))
    holds = []
    monkeypatch.setattr(snap, "hold", lambda name: holds.append(name))
    attempts = []

    def install_component(name, channel):
        attempts.append(name)
        if len(attempts) == 1:
            if installed_before_interrupt:
                installed[name] = identity
            raise KeyboardInterrupt
        installed[name] = identity

    monkeypatch.setattr(snap, "install", install_component)

    def charm_stub():
        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.name = "microcloud/0"
        stub._stored = SimpleNamespace(cpu_setup_owned_snaps={}, cpu_setup_complete=False)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.binding_network.return_value = None
        stub._network.configured_network.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._host_cpu_inputs.side_effect = lambda channels, system: (
            MicroCloudCharm._host_cpu_inputs(stub, channels, system)
        )
        return stub

    channels = {"lxd": "6/stable", "microceph": "stable"}
    system = {"ovn_uplink_interface": "", "storage_ceph_paths": []}
    with pytest.raises(KeyboardInterrupt):
        MicroCloudCharm._ensure_host_cpu_setup(charm_stub(), channels, system, lambda _: None)
    assert cpu_pool.pending_component_installs() == {"microceph"}

    MicroCloudCharm._ensure_host_cpu_setup(charm_stub(), channels, system, lambda _: None)
    assert len(attempts) == (1 if installed_before_interrupt else 2)
    assert holds == ["microceph"]
    assert not cpu_pool.pending_component_installs()


def test_cpu_setup_recovers_lxd_only_install_after_hook_interruption(tmp_path, monkeypatch):
    import snap
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "recover_initial_setup", lambda: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr(cpu_pool, "apply_initial_setup", lambda plan: None)
    monkeypatch.setattr("charm.cpu_pool_monitor.verify_status", lambda *args: None)
    topology = object()
    monkeypatch.setattr("charm.cpu_planner.collect_host_topology", lambda **kwargs: topology)
    monkeypatch.setattr("charm.cpu_planner.validated_cpu_plan", lambda *args, **kwargs: object())
    monkeypatch.setattr(snap, "is_installed", lambda name: False)
    installed = set()
    monkeypatch.setattr(snap, "is_installed_checked", lambda name: name in installed)
    attempts = []

    def install(channels):
        assert cpu_pool.has_initial_setup_state()
        name = next(iter(channels))
        attempts.append(name)
        installed.add(name)
        if name == "microcloud" and attempts.count(name) == 1:
            raise KeyboardInterrupt

    def new_hook(enabled=True):
        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.name = "microcloud/0"
        stub.charm_dir = tmp_path
        stub.config = {"enable-host-cpu-pools": enabled}
        stub._stored = SimpleNamespace(
            cpu_setup_mode="", cpu_setup_complete=False, cpu_setup_owned_snaps={}
        )
        stub._cancel_cpu_setup.side_effect = lambda: MicroCloudCharm._cancel_cpu_setup(stub)
        stub._ensure_host_cpu_setup.side_effect = lambda *args: (
            MicroCloudCharm._ensure_host_cpu_setup(stub, *args)
        )
        stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
        return stub

    channels = {"lxd": "6/stable", "microcloud": "3/stable"}
    with pytest.raises(KeyboardInterrupt):
        MicroCloudCharm._prepare_host_cpu_setup(new_hook(), channels, {}, install)

    assert cpu_pool.has_initial_setup_state()
    assert not cpu_pool.pending_component_installs()
    with pytest.raises(cpu_pool.CPUPoolError, match="enable host CPU pools to recover"):
        MicroCloudCharm._prepare_host_cpu_setup(new_hook(enabled=False), channels, {}, install)

    MicroCloudCharm._prepare_host_cpu_setup(new_hook(), channels, {}, install)
    assert attempts == ["lxd", "microcloud", "lxd", "microcloud"]
    assert not cpu_pool.has_initial_setup_state()


@pytest.mark.parametrize("change", ["preexisting", "replaced", "removed"])
def test_cpu_setup_refuses_preexisting_or_changed_component(monkeypatch, change):
    import snap
    from charm import MicroCloudCharm
    from cpu_pools import enforcement as cpu_pool

    stub = MagicMock(spec=MicroCloudCharm)
    stub.unit.name = "microcloud/0"
    stub._stored = SimpleNamespace(
        cpu_setup_owned_snaps={"microceph": {"revision": "old"}}
        if change != "preexisting"
        else {},
        cpu_setup_complete=False,
    )
    stub._network = MagicMock(spec=UnitNetwork)
    stub._network.configured_network.return_value = None
    stub._network.binding_network.return_value = None
    stub._bgp_uplinks.return_value = []
    stub._host_cpu_inputs.side_effect = lambda channels, system: MicroCloudCharm._host_cpu_inputs(
        stub, channels, system
    )
    monkeypatch.setattr(cpu_pool, "ensure_monitor", lambda *args: None)
    monkeypatch.setattr(cpu_pool, "verify_recorded_setup", lambda *args: False)
    monkeypatch.setattr("charm.cpu_planner.collect_host_topology", lambda **kwargs: object())
    monkeypatch.setattr("charm.cpu_planner.validated_cpu_plan", lambda *args, **kwargs: object())
    monkeypatch.setattr(snap, "is_installed", lambda name: False)
    monkeypatch.setattr(
        snap,
        "component_install_identity",
        lambda name: None if change == "removed" else {"revision": "new"},
    )
    install = MagicMock()

    with pytest.raises(cpu_pool.CPUPoolError, match="cannot be safely adopted|disappeared"):
        MicroCloudCharm._ensure_host_cpu_setup(
            stub,
            {"lxd": "6/stable", "microceph": "tentacle/stable"},
            {"ovn_uplink_interface": "", "storage_ceph_paths": []},
            install,
        )
    install.assert_not_called()


class TestGrowCharm:
    """Forming and growing the cluster through join sessions."""

    @staticmethod
    def _system(name, address, initialized=False):
        from cluster import PeerSystem

        return PeerSystem(name=name, address=address, initialized=initialized)

    def _stub(self, *, leader, systems=(), current=None):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = leader
        stub.unit.name = "microcloud/0"
        stub.charm_dir = Path("/charm")
        stub.config = {"session-timeout": 300}
        stub._status_held = False
        stub._stored = SimpleNamespace(
            session_failures=0, cpu_setup_complete=False, cpu_clustered=False
        )
        stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
        stub._cluster_channels.return_value = {"lxd": "6/stable"}
        stub._relations = MagicMock()
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.bind_address.return_value = "10.0.0.1"
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._network.derived_addresses.return_value = {}
        stub._ensure_bgp.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._hold_status.side_effect = lambda status: setattr(stub.unit, "status", status)
        coordinator = stub._coordinator = MagicMock()
        coordinator.peer_systems.return_value = list(systems)
        coordinator.all_ready.return_value = True
        coordinator.any_initialized.return_value = False
        coordinator.session.return_value = current
        stub._sessions = MagicMock()
        stub._sessions.lead = MagicMock(return_value=None)
        stub._sessions.join = MagicMock(return_value=None)
        return stub

    def _current(self, address="10.0.0.1", deadline=2000.0):
        from cluster import JoinSession

        return JoinSession(id="abc", address=address, systems=["node1"], deadline=deadline)

    # ---- _reconcile_deploy ----

    def _deploy(self, stub, *, initialized, pending, uplink_problem=None):
        from charm import MicroCloudCharm

        coordinator = stub._coordinator
        coordinator.all_identities_published.return_value = True
        coordinator.ensure_passphrase.return_value = "secret"
        coordinator.all_members.return_value = [("node0", "10.0.0.1"), ("node1", "10.0.0.2")]
        stub._sessions.lead.return_value = None
        stub._sessions.join.return_value = None
        stub._network.ovn_uplink_interface.return_value = ("enp9s0", None)
        stub._network.missing_uplink_interface.return_value = uplink_problem
        stub._prepare_host_cpu_setup.side_effect = lambda channels, system, install: install(
            channels
        )

        with (
            patch("charm.snap.ensure_snaps") as ensure_snaps,
            patch("charm.microcloud.waitready", return_value=True),
        ):
            problem = MicroCloudCharm._reconcile_deploy(stub, initialized, pending)
        return problem, ensure_snaps

    def test_an_uplink_nic_that_is_missing_blocks_the_deploy(self):
        """A cluster formed with an unknown uplink has no external network at all."""
        stub = self._stub(leader=True)
        stub.config = {"snap-channel-microovn": "24.03/stable"}

        problem, _ = self._deploy(
            stub,
            initialized=False,
            pending=[],
            uplink_problem="ovn-uplink-interface 'eth99' does not exist on node1; interfaces: []",
        )

        assert problem is not None
        assert "does not exist" in problem
        stub._sessions.lead.assert_not_called()

    def test_a_worker_of_an_earlier_session_is_stopped_whatever_blocks_the_deploy(self):
        """A unit kept from its session by a prerequisite must not leave one dialing."""
        current = self._current()
        stub = self._stub(leader=False, current=current)
        stub.config = {"snap-channel-microovn": "24.03/stable"}

        problem, _ = self._deploy(stub, initialized=False, pending=[], uplink_problem="missing")

        assert problem == "missing"
        stub._sessions.stand_down.assert_called_once_with(current)
        stub._sessions.join.assert_not_called()

    def test_the_uplink_nic_is_not_checked_without_microovn(self):
        """With MicroOVN off the name never reaches the preseed, so a stale value is harmless."""
        stub = self._stub(leader=True)
        stub.config = {"snap-channel-microovn": ""}

        problem, _ = self._deploy(
            stub,
            initialized=False,
            pending=[],
            uplink_problem="ovn-uplink-interface 'eth99' does not exist on node1; interfaces: []",
        )

        assert problem is None
        stub._network.missing_uplink_interface.assert_not_called()
        stub._sessions.lead.assert_called_once()

    def test_a_unit_waits_until_its_peers_answer(self):
        import ops

        stub = self._stub(leader=False)
        stub._coordinator.published_ready.return_value = False
        stub._unreachable_peer.return_value = "Waiting for node1 to answer on fd00:3::2"

        problem, _ = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        assert stub.unit.status == ops.WaitingStatus("Waiting for node1 to answer on fd00:3::2")
        stub._coordinator.publish_ready.assert_not_called()
        stub._sessions.join.assert_not_called()

    def test_a_unit_is_ready_once_its_peers_answer(self):
        stub = self._stub(leader=False)
        stub._coordinator.published_ready.return_value = False
        stub._unreachable_peer.return_value = None

        self._deploy(stub, initialized=False, pending=[])

        stub._coordinator.publish_ready.assert_called_once()
        stub._sessions.join.assert_called_once()

    def test_a_ready_unit_does_not_check_its_peers_again(self):
        stub = self._stub(leader=False)
        stub._coordinator.published_ready.return_value = True

        self._deploy(stub, initialized=False, pending=[])

        stub._unreachable_peer.assert_not_called()
        stub._coordinator.publish_ready.assert_called_once()

    def test_a_clustered_leader_does_not_wait_for_peers(self):
        stub = self._stub(leader=True)
        stub._coordinator.published_ready.return_value = False

        self._deploy(stub, initialized=True, pending=[])

        stub._unreachable_peer.assert_not_called()
        stub._sessions.lead.assert_called_once()

    def test_clustered_leader_does_not_refresh_snaps(self):
        """Refreshing here would upgrade the leader ahead of the rest of the cluster."""
        stub = self._stub(leader=True)
        pending = [self._system("node1", "10.0.0.2")]

        problem, ensure_snaps = self._deploy(stub, initialized=True, pending=pending)

        assert problem is None
        ensure_snaps.assert_not_called()
        stub._sessions.lead.assert_called_once_with(True, pending, "secret")

    def _with_install_channels(self, stub, *, formed, recorded):
        from charm import MicroCloudCharm

        stub.config = {"session-timeout": 300, "snap-channel-microcloud": "3/edge"}
        stub._coordinator.any_initialized.return_value = formed
        stub._coordinator.snap_channels.return_value = recorded
        stub._snap_channels.side_effect = lambda: MicroCloudCharm._snap_channels(stub)
        stub._install_channels.side_effect = lambda: MicroCloudCharm._install_channels(stub)

    def test_a_unit_joining_a_formed_cluster_installs_its_channels(self):
        """Not this unit's config, which may have changed since the cluster formed."""
        stub = self._stub(leader=False)
        cluster = {"lxd": "6/stable", "microceph": "", "microovn": "", "microcloud": "3/stable"}
        self._with_install_channels(stub, formed=True, recorded=cluster)

        problem, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        ensure_snaps.assert_called_once_with(cluster)

    def test_a_unit_waits_for_the_cluster_channels_to_be_recorded(self):
        stub = self._stub(leader=False)
        self._with_install_channels(stub, formed=True, recorded=None)

        problem, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        ensure_snaps.assert_not_called()
        assert stub.unit.status.message == "Waiting for the cluster's snap channels"
        stub._sessions.join.assert_not_called()

    def test_units_forming_the_cluster_install_the_configured_channels(self):
        stub = self._stub(leader=True)
        self._with_install_channels(stub, formed=False, recorded=None)

        _, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert ensure_snaps.call_args.args[0]["microcloud"] == "3/edge"
        stub._coordinator.snap_channels.assert_not_called()

    def test_unclustered_joiner_installs_snaps_and_joins(self):
        stub = self._stub(leader=False)

        problem, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        ensure_snaps.assert_called_once()
        stub._coordinator.publish_ready.assert_called_once()
        stub._sessions.join.assert_called_once_with("secret")
        stub._sessions.lead.assert_not_called()

    def test_cpu_setup_failure_blocks_orchestrator_readiness(self):
        from charm import MicroCloudCharm
        from cpu_pools import enforcement as cpu_pool

        stub = self._stub(leader=True)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._prepare_host_cpu_setup.side_effect = cpu_pool.CPUPoolError("unvalidated profile")
        problem = MicroCloudCharm._reconcile_deploy(stub, False, [])

        assert problem == "Host CPU setup: unvalidated profile"
        stub._coordinator.publish_ready.assert_not_called()
        stub._sessions.lead.assert_not_called()

    # ---- _reconcile ----

    def _reconcile(self, stub, *, initialized, members):
        from microcloud import Member

        stub._cos_related.return_value = False
        stub._reconcile_observe_only.return_value = None
        stub._reconcile_deploy.return_value = None
        stub._failure_domains = MagicMock(spec=FailureDomains)
        stub._failure_domains.reconcile.return_value = None
        stub._sessions.pending.side_effect = lambda initialized: session.JoinSessions(
            stub.unit,
            stub._coordinator,
            stub._network,
            stub.config,
            stub.charm_dir,
            stub._stored,
            stub._hold_status,
            _no_member_relations(),
        ).pending(initialized)

        with (
            patch("charm.microcloud.hostname", return_value="node0"),
            patch("charm.microcloud.is_initialized", return_value=initialized),
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch(
                "charm.microcloud.list_members",
                return_value=[Member(name, "") for name in members],
            ) as list_members,
        ):
            _reconcile_orchestrator(stub)
        return list_members

    def _lagging_coordinator(self, stub, systems, current=None):
        """Coordinator whose published flags all still read "not clustered"."""
        from cluster import ClusterCoordinator

        def pending_systems(members=None):
            if members is None:
                return list(systems)
            return [system for system in systems if system.name not in members]

        stub._coordinator = MagicMock(spec=ClusterCoordinator)
        stub._coordinator.pending_systems.side_effect = pending_systems
        stub._coordinator.session.return_value = current

    def test_missing_previously_verified_cpu_plan_withdraws_readiness(self):
        import ops

        stub = self._stub(leader=True)
        stub._stored.cpu_setup_complete = True
        with patch("charm.cpu_pool.has_recorded_setup", return_value=False):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert isinstance(stub.unit.status, ops.BlockedStatus)
        assert "verified CPU pool plan is missing" in stub.unit.status.message
        stub._coordinator.withdraw_ready.assert_called_once()
        stub._reconcile_observe_only.assert_not_called()

    def test_existing_unmanaged_unit_cannot_enable_cpu_pools(self):
        stub = self._stub(leader=True)
        stub.config["enable-host-cpu-pools"] = True
        with patch("charm.cpu_pool.has_recorded_setup", return_value=False):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert "existing unmanaged member" in stub.unit.status.message
        stub._coordinator.withdraw_ready.assert_called_once()
        stub._reconcile_observe_only.assert_not_called()

    def test_initialized_unit_with_empty_setup_intent_is_blocked(self):
        stub = self._stub(leader=True)
        with (
            patch("charm.cpu_pool.has_recorded_setup", return_value=False),
            patch("charm.cpu_pool.has_initial_setup_state", return_value=True),
        ):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert "Interrupted CPU setup" in stub.unit.status.message
        stub._coordinator.withdraw_ready.assert_called_once()
        stub._reconcile_observe_only.assert_not_called()

    def test_monitor_error_withdraws_clustered_unit_readiness(self):
        import ops

        from cpu_pools import enforcement as cpu_pool

        stub = self._stub(leader=True)
        with (
            patch("charm.cpu_pool.recover_interrupted_setup"),
            patch("charm.cpu_pool.has_recorded_setup", return_value=True),
            patch("charm.cpu_pool.verify_recorded_setup", return_value=True),
            patch("charm.cpu_pool.clear_component_installs"),
            patch("charm.cpu_pool.ensure_monitor"),
            patch(
                "charm.cpu_pool_monitor.verify_status",
                side_effect=cpu_pool.CPUPoolError("CPU pool monitor: invalid partition"),
            ),
        ):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert isinstance(stub.unit.status, ops.BlockedStatus)
        assert "invalid partition" in stub.unit.status.message
        stub._coordinator.withdraw_ready.assert_called_once()
        stub._relations.publish_member.assert_called_once_with({}, ready=False)
        stub._reconcile_observe_only.assert_not_called()

    def test_initialized_cpu_setup_is_verified_once_with_current_inputs(self):
        stub = self._stub(leader=True)
        components = frozenset({"lxd"})
        stub._cluster_channels.return_value = {"lxd": "6/stable"}
        stub._host_cpu_inputs.return_value = (
            components,
            ("/dev/sda",),
            ("eth0",),
            ("eth0", "eth1"),
        )
        with (
            patch("charm.cpu_pool.recover_interrupted_setup"),
            patch("charm.cpu_pool.has_recorded_setup", return_value=True),
            patch("charm.cpu_pool.verify_recorded_setup", return_value=True) as verify,
            patch("charm.cpu_pool.clear_component_installs"),
            patch("charm.cpu_pool.ensure_monitor"),
            patch("charm.cpu_pool_monitor.verify_status"),
        ):
            self._reconcile(stub, initialized=True, members=["node0"])

        verify.assert_called_once_with(components, ("/dev/sda",), ("eth0",), ("eth0", "eth1"))

    def test_completed_maintenance_waits_for_a_new_monitor_check(self):
        from datetime import datetime, timezone

        stub = self._stub(leader=True)
        stub._stored.cpu_setup_complete = True
        stub._cluster_channels.return_value = {"lxd": "6/stable"}
        stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
        completed_at = []

        def complete(*args):
            completed_at.append(datetime.now(timezone.utc))
            return True

        with (
            patch("charm.cpu_pool.recover_interrupted_setup"),
            patch("charm.cpu_pool.maintenance_pending", return_value=True),
            patch("charm.cpu_pool.complete_maintenance", side_effect=complete),
            patch("charm.cpu_pool.ensure_monitor"),
            patch("charm.cpu_pool_monitor.verify_status") as verify,
        ):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert verify.call_args.args[2] >= completed_at[0]

    def test_component_drift_reports_a_proposal_without_applying_it(self):
        import json

        from cpu_pools import enforcement as cpu_pool

        stub = self._stub(leader=True)
        stub._stored.cpu_setup_complete = True
        proposal = object()
        with (
            patch("charm.cpu_pool.recover_interrupted_setup"),
            patch("charm.cpu_pool.has_recorded_setup", return_value=True),
            patch(
                "charm.cpu_pool.verify_recorded_setup",
                side_effect=cpu_pool.CPUPoolError("CPU pool component set changed"),
            ),
            patch("charm.cpu_pool.replan", return_value=proposal) as replan,
            patch("charm.cpu_pool.monitor_plan_data", return_value={"pools": ["new"]}),
            patch("charm.cpu_pool.apply_initial_setup") as apply,
        ):
            self._reconcile(stub, initialized=True, members=["node0"])

        assert json.loads(stub._stored.cpu_proposed_plan) == {"pools": ["new"]}
        assert "component set changed" in stub.unit.status.message
        replan.assert_called_once()
        apply.assert_not_called()
        stub._coordinator.withdraw_ready.assert_called_once()

    def test_unavailable_existing_member_does_not_enter_deploy_mode(self):
        import ops

        stub = self._stub(leader=True)
        stub._stored.cpu_clustered = True
        self._reconcile(stub, initialized=False, members=[])

        assert isinstance(stub.unit.status, ops.BlockedStatus)
        assert "MicroCloud is unavailable" in stub.unit.status.message
        stub._reconcile_deploy.assert_not_called()

    def test_clustered_leader_observes_once_every_unit_is_a_member(self):
        """Lagging flags right after a bootstrap must not start a new session."""
        systems = [self._system("node1", "10.0.0.2"), self._system("node2", "10.0.0.3")]
        stub = self._stub(leader=True)
        self._lagging_coordinator(stub, systems)

        self._reconcile(stub, initialized=True, members=["node0", "node1", "node2"])

        stub._reconcile_observe_only.assert_called_once()
        stub._reconcile_deploy.assert_not_called()

    def test_clustered_leader_initiates_for_units_missing_from_membership(self):
        node1 = self._system("node1", "10.0.0.2")
        node2 = self._system("node2", "10.0.0.3")
        stub = self._stub(leader=True)
        self._lagging_coordinator(stub, [node1, node2])

        self._reconcile(stub, initialized=True, members=["node0", "node1"])

        stub._reconcile_deploy.assert_called_once_with(True, [node2])
        stub._reconcile_observe_only.assert_not_called()

    def test_clustered_leader_follows_its_session_to_the_end(self):
        """Every unit is a member, but the published session still needs clearing."""
        stub = self._stub(leader=True)
        self._lagging_coordinator(stub, [], current=self._current())

        self._reconcile(stub, initialized=True, members=["node0", "node1"])

        stub._reconcile_deploy.assert_called_once_with(True, [])

    def test_clustered_non_leader_observes_without_reading_membership(self):
        stub = self._stub(leader=False)
        self._lagging_coordinator(stub, [self._system("node1", "10.0.0.2")])

        list_members = self._reconcile(stub, initialized=True, members=[])

        list_members.assert_not_called()
        stub._reconcile_observe_only.assert_called_once()
        stub._reconcile_deploy.assert_not_called()

    def test_unreadable_membership_blocks(self):
        import ops

        import microcloud

        stub = self._stub(leader=True)
        self._lagging_coordinator(stub, [self._system("node1", "10.0.0.2")])
        stub._sessions.pending.side_effect = lambda initialized: session.JoinSessions(
            stub.unit,
            stub._coordinator,
            stub._network,
            stub.config,
            stub.charm_dir,
            stub._stored,
            stub._hold_status,
            _no_member_relations(),
        ).pending(initialized)

        with (
            patch("charm.microcloud.hostname", return_value="node0"),
            patch("charm.microcloud.is_initialized", return_value=True),
            patch(
                "charm.microcloud.list_members",
                side_effect=microcloud.MicroCloudError("boom"),
            ),
        ):
            _reconcile_orchestrator(stub)

        assert isinstance(stub.unit.status, ops.BlockedStatus)
        stub._reconcile_deploy.assert_not_called()
        stub._reconcile_observe_only.assert_not_called()


class TestJoinSessions:
    """JoinSessions helper in session.py."""

    def _sessions(self, *, leader=True, coordinator=None, network=None, config=None, stored=None):
        import ops

        unit = MagicMock(spec=ops.Unit)
        unit.is_leader.return_value = leader
        unit.name = "microcloud/0"
        coordinator = coordinator or MagicMock()
        network = network or MagicMock(spec=UnitNetwork)
        config = config if config is not None else {"session-timeout": 300}
        charm_dir = Path("/charm")
        stored = stored or SimpleNamespace(session_failures=0, worker_pid=0, worker_session="")
        hold_status = MagicMock()
        return session.JoinSessions(
            relations=_no_member_relations(),
            unit=unit,
            coordinator=coordinator,
            network=network,
            config=config,
            charm_dir=charm_dir,
            stored=stored,
            hold_status=hold_status,
        )

    def test_pending_clustered_leader_reads_microcloud_members(self):
        from microcloud import Member

        coordinator = MagicMock()
        coordinator.pending_systems.return_value = ["pending"]
        sessions = self._sessions(leader=True, coordinator=coordinator)

        with patch(
            "session.microcloud.list_members",
            return_value=[Member("node0", ""), Member("node1", "")],
        ) as list_members:
            pending = sessions.pending(initialized=True)

        assert pending == ["pending"]
        list_members.assert_called_once()
        coordinator.pending_systems.assert_called_once_with({"node0", "node1"})

    def test_pending_unclustered_leader_uses_published_flags(self):
        coordinator = MagicMock()
        coordinator.pending_systems.return_value = ["pending"]
        sessions = self._sessions(leader=True, coordinator=coordinator)

        with patch("session.microcloud.list_members") as list_members:
            pending = sessions.pending(initialized=False)

        assert pending == ["pending"]
        list_members.assert_not_called()
        coordinator.pending_systems.assert_called_once_with()

    def test_pending_clustered_non_leader_uses_published_flags(self):
        coordinator = MagicMock()
        coordinator.pending_systems.return_value = ["pending"]
        sessions = self._sessions(leader=False, coordinator=coordinator)

        with patch("session.microcloud.list_members") as list_members:
            pending = sessions.pending(initialized=True)

        assert pending == ["pending"]
        list_members.assert_not_called()
        coordinator.pending_systems.assert_called_once_with()

    # ---- join ----

    @staticmethod
    def _system(name, address, initialized=False):
        from cluster import PeerSystem

        return PeerSystem(name=name, address=address, initialized=initialized)

    def _current(self, address="10.0.0.1", deadline=2000.0):
        from cluster import JoinSession

        return JoinSession(id="abc", address=address, systems=["node1"], deadline=deadline)

    def _joiner(self, systems=(), current=None):
        import ops

        coordinator = MagicMock()
        coordinator.peer_systems.return_value = list(systems)
        coordinator.session.return_value = current

        network = MagicMock(spec=UnitNetwork)
        network.bind_address.return_value = "10.0.0.2"

        unit = MagicMock(spec=ops.Unit)
        unit.status = None
        unit.is_leader.return_value = False
        unit.name = "microcloud/1"

        def hold(status):
            unit.status = status

        sessions = session.JoinSessions(
            relations=_no_member_relations(),
            unit=unit,
            coordinator=coordinator,
            network=network,
            config={"session-timeout": 300},
            charm_dir=Path("/charm"),
            stored=SimpleNamespace(session_failures=0, worker_pid=0, worker_session=""),
            hold_status=hold,
        )
        sessions._worker_running = MagicMock(return_value=False)
        sessions._start_worker = MagicMock()
        sessions._preseed_inputs = MagicMock(
            side_effect=lambda address, passphrase, entries: (
                address,
                passphrase,
                [entry.name for entry in entries],
            )
        )
        return sessions

    def _join(self, sessions, *, hostname="node1", running=False, outcome=None):
        with (
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.microcloud.hostname", return_value=hostname),
            patch("session.result", return_value=outcome),
        ):
            sessions._worker_running.return_value = running
            problem = sessions.join("secret")
        return problem, sessions._start_worker

    def test_joiner_waits_without_a_session(self):
        import ops

        sessions = self._joiner()

        problem, start = self._join(sessions)

        assert problem is None
        start.assert_not_called()
        assert isinstance(sessions._unit.status, ops.WaitingStatus)

    def test_joiner_not_listed_waits_for_the_next_session(self):
        sessions = self._joiner(current=self._current())

        problem, start = self._join(sessions, hostname="node7")

        assert problem is None
        start.assert_not_called()
        assert "next join session" in sessions._unit.status.message

    def test_former_leader_does_not_dial_its_own_session(self):
        """A leader that lost leadership mid-session is still that session's initiator."""
        sessions = self._joiner(current=self._current(address="10.0.0.2"))

        problem, start = self._join(sessions)

        assert problem is None
        start.assert_not_called()
        assert "this unit opened" in sessions._unit.status.message

    def test_joiner_dials_in_the_background_with_exactly_the_listed_systems(self):
        import ops

        from cluster import JoinSession

        systems = [
            self._system("node0", "10.0.0.1", initialized=True),
            self._system("node1", "10.0.0.2"),
            self._system("node2", "10.0.0.3"),
        ]
        current = JoinSession("abc", "10.0.0.1", ["node1", "node2"], 2000.0)
        sessions = self._joiner(systems=systems, current=current)

        problem, start = self._join(sessions)

        assert problem is None
        start.assert_called_once_with(
            "abc",
            ("10.0.0.1", session.session_passphrase("secret", "abc"), ["node1", "node2"]),
            retry_until=2000.0,
        )
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)

    def test_joiner_follows_its_attempt_without_restarting_it(self):
        import ops

        sessions = self._joiner(current=self._current())

        problem, start = self._join(sessions, running=True)

        assert problem is None
        start.assert_not_called()
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)

    def test_joiner_reports_a_successful_attempt_while_services_finish_joining(self):
        import ops

        sessions = self._joiner(current=self._current())

        problem, start = self._join(sessions, outcome=(0, "Successfully joined\n"))

        assert problem is None
        start.assert_not_called()
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)
        assert "Joined" in sessions._unit.status.message

    def test_joiner_waits_for_the_next_session_after_a_failed_attempt(self):
        """The attempt already retried until the deadline; the leader opens the next session."""
        import ops

        sessions = self._joiner(current=self._current())

        problem, start = self._join(sessions, outcome=(1, "Error: No active session\n"))

        assert problem is None
        start.assert_not_called()
        assert isinstance(sessions._unit.status, ops.WaitingStatus)
        assert "Error: No active session" in sessions._unit.status.message

    def test_joiner_blocks_when_the_attempt_cannot_start(self):
        sessions = self._joiner(current=self._current())
        with (
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.microcloud.hostname", return_value="node1"),
            patch("session.result", return_value=None),
        ):
            sessions._start_worker.side_effect = session.SessionError("no worker")
            problem = sessions.join("secret")

        assert problem == "no worker"

    # ---- lead: opening a session ----

    def _leader(self, systems=(), current=None):
        import ops

        coordinator = MagicMock()
        coordinator.peer_systems.return_value = list(systems)
        coordinator.all_ready.return_value = True
        coordinator.any_initialized.return_value = False
        coordinator.session.return_value = current

        network = MagicMock(spec=UnitNetwork)
        network.bind_address.return_value = "10.0.0.1"

        unit = MagicMock(spec=ops.Unit)
        unit.status = None
        unit.is_leader.return_value = True
        unit.name = "microcloud/0"

        stored = SimpleNamespace(session_failures=0, worker_pid=0, worker_session="")

        def hold(status):
            unit.status = status

        sessions = session.JoinSessions(
            relations=_no_member_relations(),
            unit=unit,
            coordinator=coordinator,
            network=network,
            config={"session-timeout": 300},
            charm_dir=Path("/charm"),
            stored=stored,
            hold_status=hold,
        )
        sessions._worker_running = MagicMock(return_value=False)
        sessions._start_worker = MagicMock()
        sessions.pending = MagicMock(return_value=[])
        sessions._preseed_inputs = MagicMock(
            side_effect=lambda address, passphrase, entries: (
                address,
                passphrase,
                [entry.name for entry in entries],
            )
        )
        return sessions

    def _lead(
        self,
        sessions,
        *,
        initialized,
        pending,
        running=False,
        outcome=None,
        now=1000.0,
        ceph=True,
        pending_after=None,
    ):
        """Run ``lead``.

        ``pending_after`` is the membership read again once a session has
        ended, which defaults to ``pending``.
        """
        sessions.pending.return_value = pending if pending_after is None else pending_after
        with (
            patch("session.snap.is_installed", return_value=ceph),
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.result", return_value=outcome),
            patch("session.clear") as clear,
            patch("session.time.time", return_value=now),
            patch("session.microcloud.hostname", return_value="node0"),
            patch("session.microcloud.is_initialized", return_value=initialized),
        ):
            sessions._worker_running.return_value = running
            problem = sessions.lead(initialized, pending, "secret")
        return problem, sessions._start_worker, clear

    def test_unclustered_leader_forms_the_cluster_with_every_unit(self):
        import ops

        systems = [self._system("node0", "10.0.0.1"), self._system("node1", "10.0.0.2")]
        sessions = self._leader(systems=systems)

        problem, start, _ = self._lead(sessions, initialized=False, pending=systems)

        assert problem is None
        session_id, document = start.call_args.args
        passphrase = session.session_passphrase("secret", session_id)
        assert document == ("10.0.0.1", passphrase, ["node0", "node1"])

        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert opened.id == session_id
        assert opened.address == "10.0.0.1"
        assert opened.systems == ["node0", "node1"]
        assert opened.deadline > 1000.0 + 300
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)
        assert "Forming" in sessions._unit.status.message

    def test_joiner_dials_with_the_passphrase_its_session_was_opened_with(self):
        """A worker left over from an earlier session holds another passphrase."""
        systems = [self._system("node0", "10.0.0.1"), self._system("node1", "10.0.0.2")]
        leader = self._leader(systems=systems)
        _, opening, _ = self._lead(leader, initialized=False, pending=systems)
        opened = leader._coordinator.publish_session.call_args.args[0]
        joiner = self._joiner(systems=systems, current=opened)

        _, dialing = self._join(joiner)

        passphrase = opening.call_args.args[1][1]
        assert dialing.call_args.args[1][1] == passphrase
        assert passphrase != session.session_passphrase("secret", "an-earlier-session")

    _WIPE = {"session-timeout": 300, "storage-wipe": True, "storage-encrypt": True}

    def test_initiator_takes_wipe_and_encrypt_of_its_own_units_from_the_config(self):
        """What a unit published lags behind a config change until its next hook."""
        node1 = self._system("node1", "10.0.0.2")
        sessions = self._leader(systems=[node1])
        sessions._config = self._WIPE
        sessions._preseed_inputs = MagicMock(side_effect=lambda *args: args[2])

        _, start, _ = self._lead(sessions, initialized=True, pending=[node1])

        [entry] = start.call_args.args[1]
        assert (entry.name, entry.storage_wipe, entry.storage_encrypt) == ("node1", True, True)

    def test_joiner_takes_wipe_and_encrypt_of_its_own_units_from_the_config(self):
        sessions = self._joiner(
            systems=[self._system("node1", "10.0.0.2")], current=self._current()
        )
        sessions._config = self._WIPE
        sessions._preseed_inputs = MagicMock(side_effect=lambda *args: args[2])

        _, start = self._join(sessions)

        [entry] = start.call_args.args[1]
        assert (entry.name, entry.storage_wipe, entry.storage_encrypt) == ("node1", True, True)

    def test_leader_still_reports_forming_once_it_has_joined(self):
        """The leader is clustered well before the joiners it lists have finished."""
        from cluster import JoinSession

        current = JoinSession("abc", "10.0.0.1", ["node0", "node1"], 2000.0)
        sessions = self._leader(current=current)

        self._lead(sessions, initialized=True, pending=[], running=True)

        assert "Forming" in sessions._unit.status.message

    def test_clustered_leader_lists_only_pending_units(self):
        """Leaving the initiator out of "systems" is what makes it an add."""
        node0 = self._system("node0", "10.0.0.1", initialized=True)
        node1 = self._system("node1", "10.0.0.2")
        sessions = self._leader(systems=[node0, node1])

        problem, start, _ = self._lead(sessions, initialized=True, pending=[node1])

        assert problem is None
        session_id, document = start.call_args.args
        passphrase = session.session_passphrase("secret", session_id)
        assert document == ("10.0.0.1", passphrase, ["node1"])
        assert sessions._coordinator.publish_session.call_args.args[0].systems == ["node1"]
        assert "Joining 1 unit(s)" in sessions._unit.status.message

    def test_clustered_leader_without_microceph_blocks_instead_of_adding(self):
        """MicroCloud's preseed panics adding systems to a cluster without MicroCeph."""
        sessions = self._leader()

        problem, start, _ = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            ceph=False,
        )

        assert problem is not None
        assert "MicroCeph" in problem
        assert "1 unit(s)" in problem
        start.assert_not_called()
        sessions._coordinator.publish_session.assert_not_called()

    def test_forming_a_cluster_does_not_need_microceph(self):
        systems = [self._system("node0", "10.0.0.1"), self._system("node1", "10.0.0.2")]
        sessions = self._leader(systems=systems)

        problem, start, _ = self._lead(sessions, initialized=False, pending=systems, ceph=False)

        assert problem is None
        start.assert_called_once()

    def test_clustered_leader_only_waits_for_joining_units_to_be_ready(self):
        """Members of a cluster formed outside Juju never report ready."""
        pending = [self._system("node1", "10.0.0.2")]
        sessions = self._leader()

        self._lead(sessions, initialized=True, pending=pending)

        sessions._coordinator.all_ready.assert_called_once_with(pending)

    def test_leader_waits_for_every_unit_to_be_ready(self):
        import ops

        sessions = self._leader()
        sessions._coordinator.all_ready.return_value = False

        problem, start, _ = self._lead(
            sessions, initialized=False, pending=[self._system("node0", "10.0.0.1")]
        )

        assert problem is None
        start.assert_not_called()
        assert isinstance(sessions._unit.status, ops.WaitingStatus)

    def test_unclustered_leader_does_not_take_over_an_existing_cluster(self):
        """It would bootstrap a second cluster rather than add to the first."""
        sessions = self._leader()
        sessions._coordinator.any_initialized.return_value = True

        problem, start, _ = self._lead(
            sessions, initialized=False, pending=[self._system("node0", "10.0.0.1")]
        )

        assert problem is not None
        assert "node0" in problem
        start.assert_not_called()

    def test_failure_to_start_the_session_blocks(self):
        sessions = self._leader()

        with (
            patch("session.snap.is_installed", return_value=True),
            patch("session.render", side_effect=lambda inputs: inputs),
        ):
            sessions._start_worker.side_effect = session.SessionError("no worker")
            problem = sessions.lead(True, [self._system("node1", "10.0.0.2")], "secret")

        assert problem == "no worker"
        sessions._coordinator.publish_session.assert_not_called()

    def test_nothing_to_do_without_pending_units(self):
        sessions = self._leader()

        problem, start, _ = self._lead(sessions, initialized=True, pending=[])

        assert problem is None
        start.assert_not_called()
        assert sessions._unit.status is None

    # ---- lead: following a published session ----

    def test_session_in_progress_is_left_alone(self):
        import ops

        sessions = self._leader(current=self._current())

        problem, start, clear = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            running=True,
        )

        assert problem is None
        start.assert_not_called()
        clear.assert_not_called()
        sessions._coordinator.publish_session.assert_not_called()
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)

    def test_result_counts_even_while_the_worker_is_still_running(self):
        """The hook the worker fires once it is done runs while the worker waits on it."""
        sessions = self._leader(current=self._current())

        problem, start, clear = self._lead(
            sessions, initialized=True, pending=[], running=True, outcome=(0, "")
        )

        assert problem is None
        clear.assert_called_once()
        sessions._coordinator.publish_session.assert_called_once_with(None)

    def test_successful_session_is_cleared_and_the_next_one_opened(self):
        node2 = self._system("node2", "10.0.0.3")
        sessions = self._leader(current=self._current())

        problem, start, clear = self._lead(
            sessions, initialized=True, pending=[node2], outcome=(0, "MicroCloud is ready\n")
        )

        assert problem is None
        clear.assert_called_once()
        assert sessions._coordinator.publish_session.call_args_list[0].args == (None,)
        session_id, document = start.call_args.args
        passphrase = session.session_passphrase("secret", session_id)
        assert document == ("10.0.0.1", passphrase, ["node2"])

    def test_membership_is_read_again_once_a_session_ends(self):
        """The session's result can land after this hook read the membership."""
        sessions = self._leader(current=self._current())

        problem, start, clear = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            outcome=(0, "MicroCloud is ready\n"),
            pending_after=[],
        )

        assert problem is None
        clear.assert_called_once()
        sessions.pending.assert_called_once_with(True)
        sessions._coordinator.publish_session.assert_called_once_with(None)
        start.assert_not_called()

    def test_unreadable_membership_after_a_session_blocks(self):
        import microcloud

        sessions = self._leader(current=self._current())
        sessions.pending.side_effect = microcloud.MicroCloudError("boom")

        problem, start, _ = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            outcome=(0, ""),
        )

        assert problem == "Cannot read MicroCloud members: boom"
        start.assert_not_called()

    _REACHED_OUT = 'Searching for joining systems\nError: System "node1" hasn\'t reached out\n'

    def test_failed_session_is_retried_from_the_same_hook(self):
        """Nothing else wakes the leader once it has cleared its session."""
        import ops

        sessions = self._leader(current=self._current())

        problem, start, clear = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            outcome=(1, self._REACHED_OUT),
        )

        assert problem is None
        clear.assert_called_once()
        assert sessions._coordinator.publish_session.call_args_list[0].args == (None,)
        start.assert_called_once()
        assert sessions._stored.session_failures == 1
        assert isinstance(sessions._unit.status, ops.MaintenanceStatus)
        assert "hasn't reached out" in sessions._unit.status.message

    def test_sessions_that_keep_failing_block(self):
        sessions = self._leader(current=self._current())
        sessions._stored.session_failures = 2

        problem, start, clear = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node1", "10.0.0.2")],
            outcome=(1, self._REACHED_OUT),
        )

        assert problem == 'Join session failed: Error: System "node1" hasn\'t reached out'
        clear.assert_called_once()
        sessions._coordinator.publish_session.assert_called_once_with(None)
        start.assert_not_called()

    def test_successful_session_resets_the_failure_count(self):
        sessions = self._leader(current=self._current())
        sessions._stored.session_failures = 2

        self._lead(sessions, initialized=True, pending=[], outcome=(0, ""))

        assert sessions._stored.session_failures == 0

    def test_new_leader_ignores_its_own_attempt_at_a_previous_leaders_session(self):
        """Its local result and worker are from dialling in, not from the session itself."""
        import ops

        sessions = self._leader(current=self._current(address="10.0.0.9", deadline=2000.0))

        problem, start, clear = self._lead(
            sessions,
            initialized=True,
            pending=[self._system("node2", "10.0.0.3")],
            running=False,
            outcome=(0, "Successfully joined"),
            now=1000.0,
        )

        assert problem is None
        start.assert_not_called()
        clear.assert_not_called()
        sessions._coordinator.publish_session.assert_not_called()
        assert isinstance(sessions._unit.status, ops.WaitingStatus)

    def test_waits_for_a_previous_leaders_session_to_end(self):
        import ops

        sessions = self._leader(current=self._current(address="10.0.0.9", deadline=2000.0))

        problem, start, clear = self._lead(
            sessions, initialized=True, pending=[self._system("node1", "10.0.0.2")], now=1000.0
        )

        assert problem is None
        start.assert_not_called()
        clear.assert_not_called()
        assert isinstance(sessions._unit.status, ops.WaitingStatus)

    def test_takes_over_once_a_previous_leaders_session_has_ended(self):
        sessions = self._leader(current=self._current(address="10.0.0.9", deadline=2000.0))

        problem, start, _ = self._lead(
            sessions, initialized=True, pending=[self._system("node1", "10.0.0.2")], now=2001.0
        )

        assert problem is None
        assert sessions._coordinator.publish_session.call_args_list[0].args == (None,)
        opened = sessions._coordinator.publish_session.call_args_list[1].args[0]
        assert opened.address == "10.0.0.1"
        start.assert_called_once()

    def test_own_session_that_vanished_is_replaced(self):
        """E.g. the leader rebooted mid-session and lost it without a result."""
        sessions = self._leader(current=self._current())

        problem, start, _ = self._lead(
            sessions, initialized=True, pending=[self._system("node1", "10.0.0.2")]
        )

        assert problem is None
        start.assert_called_once()


class TestSessionWorkerHelpers:
    """The charm's bookkeeping for its one join session worker."""

    def _sessions(self, pid=0, session_id=""):
        import ops

        unit = MagicMock(spec=ops.Unit)
        unit.name = "microcloud/0"
        stored = SimpleNamespace(worker_pid=pid, worker_session=session_id)
        return session.JoinSessions(
            relations=_no_member_relations(),
            unit=unit,
            coordinator=MagicMock(),
            network=MagicMock(spec=UnitNetwork),
            config={},
            charm_dir=Path("/charm"),
            stored=stored,
            hold_status=MagicMock(),
        )

    def test_worker_for_another_session_is_not_running(self):
        sessions = self._sessions(pid=42, session_id="old")
        with patch("session.is_running", return_value=True):
            assert sessions._worker_running("abc") is False
            assert sessions._worker_running("old") is True

    def test_start_worker_replaces_the_previous_one(self):
        sessions = self._sessions(pid=42, session_id="old")
        with patch("session.start", return_value=99) as start:
            sessions._start_worker("abc", "doc", retry_until=5.0)

        start.assert_called_once_with(
            "abc", "doc", "microcloud/0", Path("/charm"), retry_until=5.0, replacing=42
        )
        assert (sessions._stored.worker_pid, sessions._stored.worker_session) == (99, "abc")

    def test_stand_down_stops_the_worker_and_forgets_it(self):
        sessions = self._sessions(pid=42, session_id="old")
        with patch("session.stop") as stop:
            sessions.stand_down(None)

        stop.assert_called_once_with(42)
        assert (sessions._stored.worker_pid, sessions._stored.worker_session) == (0, "")

    def test_stand_down_stops_a_worker_of_an_earlier_session(self):
        """Its attempts would count against the session that is published now."""
        sessions = self._sessions(pid=42, session_id="old")
        current = session.JoinSession("abc", "10.0.0.1", ["node2"], 2000.0)
        with patch("session.stop") as stop:
            sessions.stand_down(current)

        stop.assert_called_once_with(42)
        assert (sessions._stored.worker_pid, sessions._stored.worker_session) == (0, "")

    def test_stand_down_keeps_the_worker_of_the_published_session(self):
        sessions = self._sessions(pid=42, session_id="abc")
        current = session.JoinSession("abc", "10.0.0.1", ["node1"], 2000.0)
        with patch("session.stop") as stop:
            sessions.stand_down(current)

        stop.assert_not_called()
        assert (sessions._stored.worker_pid, sessions._stored.worker_session) == (42, "abc")

    def test_stand_down_without_a_worker_does_nothing(self):
        sessions = self._sessions()
        with patch("session.stop") as stop:
            sessions.stand_down(None)

        stop.assert_not_called()


# ---------------------------------------------------------------------------
# Failure domains
# ---------------------------------------------------------------------------


def _reconcile_orchestrator(stub):
    """Run _reconcile on a stub of an orchestrator unit, through its real steps."""
    from charm import MicroCloudCharm

    stub._check_cluster_mode.return_value = None
    stub._is_orchestrator.return_value = True
    stub._reconcile_orchestrator.side_effect = lambda initialized: (
        MicroCloudCharm._reconcile_orchestrator(stub, initialized)
    )
    stub._reconcile_clustered.side_effect = lambda initialized: (
        MicroCloudCharm._reconcile_clustered(stub, initialized)
    )
    stub._sessions.has_member_candidates.return_value = False
    MicroCloudCharm._reconcile(stub)


def _member(name, domain="zone-1", roles=(), status="Online", arch="x86_64"):
    from lxd_cluster import Member

    return Member(
        name=name, status=status, failure_domain=domain, architecture=arch, roles=list(roles)
    )


class TestLxdCluster:
    """LXD cluster members and their failure domains."""

    def test_members_parses_the_cluster_member_list(self):
        import lxd_cluster

        payload = json.dumps(
            [
                {
                    "server_name": "node1",
                    "status": "Online",
                    "failure_domain": "zone-1",
                    "architecture": "x86_64",
                    "roles": ["database-leader", "database-voter"],
                }
            ]
        )
        with patch("lxd_cluster.subprocess.run", return_value=MagicMock(stdout=payload)) as run:
            [member] = lxd_cluster.members()

        assert run.call_args.args[0] == [
            "lxc",
            "query",
            "-X",
            "GET",
            "/1.0/cluster/members?recursion=1",
        ]
        assert member.name == "node1"

    @pytest.mark.parametrize(
        ("payload", "clustered"), [({"enabled": True}, True), ({"enabled": False}, False)]
    )
    def test_is_clustered_reads_the_cluster_state(self, payload, clustered):
        import lxd_cluster

        with patch(
            "lxd_cluster.subprocess.run", return_value=MagicMock(stdout=json.dumps(payload))
        ) as run:
            assert lxd_cluster.is_clustered() is clustered

        assert run.call_args.args[0] == ["lxc", "query", "-X", "GET", "/1.0/cluster"]

    def test_set_failure_domain_writes_back_the_whole_member(self):
        """LXD empties any writable field left out, and refuses a member without groups."""
        import lxd_cluster

        member = {
            "server_name": "node1",
            "config": {"scheduler.instance": "all"},
            "description": "rack 4",
            "groups": ["default", "gpu"],
            "roles": ["database-voter", "database-leader", "control-plane"],
            "failure_domain": "default",
            "status": "Online",
        }
        with patch(
            "lxd_cluster.subprocess.run",
            side_effect=[MagicMock(stdout=json.dumps(member)), MagicMock(stdout="")],
        ) as run:
            lxd_cluster.set_failure_domain("node1", "zone-2")

        put = run.call_args_list[1].args[0]
        assert put[:4] == ["lxc", "query", "-X", "PUT"]
        assert put[-1] == "/1.0/cluster/members/node1"
        assert json.loads(put[5]) == {
            "config": {"scheduler.instance": "all"},
            "description": "rack 4",
            "groups": ["default", "gpu"],
            "roles": ["control-plane"],
            "failure_domain": "zone-2",
        }

    def test_set_failure_domain_keeps_the_legacy_database_role(self):
        """Older LXD refuses a PUT that drops or adds "database", so it is written back as read."""
        import lxd_cluster

        member = {"groups": ["default"], "roles": ["database", "database-standby"]}
        with patch(
            "lxd_cluster.subprocess.run",
            side_effect=[MagicMock(stdout=json.dumps(member)), MagicMock(stdout="")],
        ) as run:
            lxd_cluster.set_failure_domain("node1", "zone-2")

        assert json.loads(run.call_args_list[1].args[0][5])["roles"] == ["database"]

    def test_failed_query_raises(self):
        import subprocess

        import lxd_cluster

        with (
            patch(
                "lxd_cluster.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, "lxc", stderr="Error: not clustered"),
            ),
            pytest.raises(lxd_cluster.LXDClusterError, match="not clustered"),
        ):
            lxd_cluster.members()

    def test_render_table(self):
        import lxd_cluster

        table = lxd_cluster.render_table(
            [
                _member("node-02", "zone-2", ["database-voter", "control-plane"]),
                _member("node-01", "zone-1", ["database-leader", "control-plane"]),
                _member("node-10", "zone-3", [], arch="aarch64"),
            ]
        )

        assert table.splitlines() == [
            "NAME     ROLES                          FAILURE DOMAIN  ARCHITECTURE",
            "node-01  database-leader,control-plane  zone-1          x86_64",
            "node-02  database-voter,control-plane   zone-2          x86_64",
            "node-10  -                              zone-3          aarch64",
        ]


class TestFailureDomains:
    """How the charm uses this unit's zone and LXD failure domain."""

    def _stub(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub.config = {}
        stub._failure_domains = MagicMock(spec=FailureDomains)
        stub._failure_domains.reconcile.return_value = None
        stub._sessions = MagicMock()
        return stub

    def _reconcile(self, stub, *, initialized=True, lxd_clustered=True, session="open"):

        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._network.derived_addresses.return_value = {}
        stub._ensure_bgp.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._coordinator = MagicMock()
        stub._coordinator.session.return_value = session
        stub._relations = MagicMock()
        if session is None:
            stub._open_session.return_value = None
        stub._reconcile_deploy.return_value = None
        stub._reconcile_observe_only.return_value = None
        stub._cos_related.return_value = False

        def hold(status):
            stub.unit.status = status
            stub._status_held = True

        stub._hold_status.side_effect = hold
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.microcloud.is_initialized", side_effect=[initialized, True]),
            patch("charm.lxd_cluster.is_clustered", return_value=lxd_clustered),
        ):
            _reconcile_orchestrator(stub)

    def test_a_clustered_unit_missing_its_storage_blocks(self):
        import ops

        stub = self._stub()
        stub._sessions.pending.return_value = []
        stub._storage_problem.return_value = "Cluster formed without storage: boom"

        self._reconcile(stub, session=None)

        assert stub.unit.status == ops.BlockedStatus("Cluster formed without storage: boom")

    @pytest.mark.parametrize("pending, session", [(["node2"], None), ([], "open")])
    def test_storage_is_not_checked_while_a_join_is_in_flight(self, pending, session):
        """MicroCloud adds the disks after the systems have joined."""
        stub = self._stub()
        stub._sessions.pending.return_value = pending

        self._reconcile(stub, session=session)

        stub._storage_problem.assert_not_called()

    @pytest.mark.parametrize("initialized", [True, False])
    def test_only_a_unit_clustered_when_the_hook_starts_sets_its_failure_domain(self, initialized):
        """A join finishing in the background may not have brought LXD in yet."""
        stub = self._stub()

        self._reconcile(stub, initialized=initialized)

        assert stub._failure_domains.reconcile.called is initialized

    @pytest.mark.parametrize(("systems", "reconciled"), [(["node1"], False), (["node2"], True)])
    def test_a_unit_listed_in_the_open_session_waits_to_set_its_failure_domain(
        self, systems, reconciled
    ):
        """LXD reads as clustered before its join has ended."""
        stub = self._stub()
        stub._open_session.return_value = MagicMock(systems=systems)

        self._reconcile(stub)

        assert stub._failure_domains.reconcile.called is reconciled

    def _await_stub(self, *, since=0.0, session=None, now=1000.0):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._status_held = False
        stub.config = {"session-timeout": 300}
        stub._stored = SimpleNamespace(lxd_join_since=since)
        stub._coordinator = MagicMock()
        stub._coordinator.session.return_value = session
        stub._hold_status.side_effect = lambda status: setattr(stub.unit, "status", status)
        with patch("charm.time.time", return_value=now):
            stub._open_session.side_effect = stub._coordinator.session
            problem = MicroCloudCharm._await_lxd_join(stub)
        return stub, problem

    def test_await_lxd_join_waits_while_a_session_is_open(self):
        """The initiator is still working; LXD joins at the end of it."""
        import ops

        from cluster import JoinSession

        session = JoinSession(id="abc", address="10.0.0.1", systems=["node1"], deadline=2000.0)
        stub, problem = self._await_stub(since=1.0, session=session, now=100000.0)

        assert problem is None
        assert stub.unit.status == ops.WaitingStatus("Waiting for LXD to join the cluster")

    def test_await_lxd_join_restarts_the_clock_while_a_session_runs(self):
        """Otherwise a long session eats the grace and the next hook blocks for nothing."""
        from cluster import JoinSession

        session = JoinSession(id="abc", address="10.0.0.1", systems=["node1"], deadline=2000.0)
        stub, _ = self._await_stub(since=1.0, session=session, now=100000.0)

        assert stub._stored.lxd_join_since == 100000.0

    def test_await_lxd_join_waits_inside_the_grace(self):
        import ops

        stub, problem = self._await_stub(since=900.0, now=1000.0)

        assert problem is None
        assert stub.unit.status == ops.WaitingStatus("Waiting for LXD to join the cluster")

    def test_await_lxd_join_starts_the_clock_on_the_first_hook(self):
        stub, problem = self._await_stub(since=0.0, now=1000.0)

        assert problem is None
        assert stub._stored.lxd_join_since == 1000.0

    def test_await_lxd_join_reports_a_bootstrap_that_stopped_part_way(self):
        """Growth cannot fix this: it needs the LXD that never arrived."""
        stub, problem = self._await_stub(since=1000.0, now=1000.0 + 421)

        assert problem is not None
        assert "MicroCloud is initialized but LXD has not joined after 421s" in problem
        assert "join-session.log" in problem
        stub._hold_status.assert_not_called()

    def test_waits_for_lxd_to_join_before_setting_the_failure_domain(self):
        """MicroCloud reports a joiner clustered before the initiator has added its LXD."""
        stub = self._stub()
        stub._await_lxd_join.return_value = None

        self._reconcile(stub, lxd_clustered=False)

        stub._failure_domains.reconcile.assert_not_called()
        stub._await_lxd_join.assert_called_once()

    def test_unreadable_lxd_cluster_blocks(self):
        import ops

        import lxd_cluster

        stub = self._stub()
        stub.unit.is_leader.return_value = False
        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.network_options_problem.return_value = None
        stub._network.derived_addresses.return_value = {}
        stub._ensure_bgp.return_value = None
        stub._bgp_uplinks.return_value = []
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._coordinator = MagicMock()
        stub._reconcile_observe_only.return_value = None
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.microcloud.is_initialized", return_value=True),
            patch(
                "charm.lxd_cluster.is_clustered", side_effect=lxd_cluster.LXDClusterError("boom")
            ),
        ):
            _reconcile_orchestrator(stub)

        assert stub.unit.status == ops.BlockedStatus("Cannot read the LXD cluster: boom")
        stub._failure_domains.reconcile.assert_not_called()

    def _set_status(self, *, leader, warning="control-plane: rack2 has 1 online role holder"):
        from charm import MicroCloudCharm
        from control_plane import ControlPlane

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = leader
        stub._cos_related.return_value = False
        stub._control_plane = MagicMock(spec=ControlPlane)
        stub._control_plane.coverage_warning.return_value = warning
        stub._is_orchestrator.return_value = True
        MicroCloudCharm._set_status(stub, initialized=True)
        return stub

    def test_the_leader_appends_the_control_plane_warning(self):
        import ops

        stub = self._set_status(leader=True)

        assert stub.unit.status == ops.ActiveStatus(
            "Cluster ready; control-plane: rack2 has 1 online role holder"
        )

    def test_the_leader_without_a_warning_is_just_ready(self):
        import ops

        stub = self._set_status(leader=True, warning=None)

        assert stub.unit.status == ops.ActiveStatus("Cluster ready")

    def test_only_the_leader_checks_control_plane_coverage(self):
        import ops

        stub = self._set_status(leader=False)

        stub._control_plane.coverage_warning.assert_not_called()
        assert stub.unit.status == ops.ActiveStatus("Cluster ready")

    def _status_action(self, *, mode_side_effect=None):
        from charm import MicroCloudCharm
        from control_plane import ControlPlane
        from microcloud import Member

        stub = MagicMock(spec=MicroCloudCharm)
        stub._control_plane = MagicMock(spec=ControlPlane)
        stub._control_plane.mode.return_value = "inactive (0 of 3 role holders)"
        stub._control_plane.mode.side_effect = mode_side_effect
        stub._is_orchestrator.return_value = True
        stub._coordinator = MagicMock()
        stub._coordinator.cluster_mode.return_value = "orchestrator"
        stub.unit.is_leader.return_value = False
        event = MagicMock()
        cluster = [_member("node1", "zone-1")]
        with (
            patch("charm.microcloud.is_initialized", return_value=True),
            patch("charm.lxd_cluster.members", return_value=cluster),
            patch("charm.microcloud.list_members", return_value=[Member("node1", "10.0.0.1")]),
        ):
            MicroCloudCharm._on_status_action(stub, event)

        stub._control_plane.mode.assert_called_once_with(cluster)
        return event.set_results.call_args.args[0]

    def test_status_action_renders_the_member_table(self):
        results = self._status_action()

        assert results["members"].splitlines()[1].split() == ["node1", "-", "zone-1", "x86_64"]
        assert results["control-plane-mode"] == "inactive (0 of 3 role holders)"
        assert json.loads(results["microcloud-members"])[0]["name"] == "node1"

    def test_status_action_keeps_the_member_table_when_the_mode_is_unreadable(self):
        import lxd_cluster

        results = self._status_action(mode_side_effect=lxd_cluster.LXDClusterError("boom"))

        assert "members" in results
        assert "control-plane-mode" not in results
        assert results["control-plane-mode-error"] == "boom"


# ---------------------------------------------------------------------------
# Orchestrator and member applications
# ---------------------------------------------------------------------------


def _relation(app, relation_id=7):
    relation = MagicMock()
    relation.id = relation_id
    relation.app.name = app
    return relation


class TestClusterMode:
    def _stub(self, *, orchestrator, recorded="", leader=True, config=None):
        from charm import MicroCloudCharm
        from cluster_relation import ClusterRelation

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = leader
        stub.config = {"snap-channel-microceph": "tentacle/stable", **(config or {})}
        stub._orchestrator_option.return_value = orchestrator
        stub._is_orchestrator.side_effect = lambda: MicroCloudCharm._is_orchestrator(stub)
        stub._coordinator = MagicMock()
        # The leader's record is read back, as from the peer databag.
        stub._coordinator.cluster_mode.return_value = recorded
        stub._coordinator.record_cluster_mode.side_effect = lambda mode: setattr(
            stub._coordinator.cluster_mode, "return_value", mode
        )
        stub._coordinator.any_initialized.return_value = False
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.members_relations.return_value = []
        stub._relations.orchestrator_relation.return_value = None
        stub._relations.remote_role.return_value = ""
        return stub

    def _check(self, stub, initialized=False):
        from charm import MicroCloudCharm

        return MicroCloudCharm._check_cluster_mode(stub, initialized)

    @pytest.mark.parametrize("orchestrator", [True, False])
    def test_leader_records_the_mode_until_the_cluster_forms(self, orchestrator):
        stub = self._stub(orchestrator=orchestrator, recorded="member")

        assert self._check(stub) is None
        stub._relations.publish_role.assert_called_once_with(orchestrator)
        if orchestrator:
            stub._coordinator.record_cluster_mode.assert_called_once_with("orchestrator")
        else:
            stub._coordinator.record_cluster_mode.assert_not_called()

    def test_an_unformed_application_is_a_member_by_default(self):
        stub = self._stub(orchestrator=False)

        assert self._check(stub) is None
        stub._coordinator.record_cluster_mode.assert_called_once_with("member")

    def test_a_cluster_that_formed_with_no_mode_recorded_is_not_pinned_as_a_member(self):
        """Such as one refreshed from a revision that recorded no mode.

        The option's default would otherwise rule out orchestrator=true for good.
        """
        stub = self._stub(orchestrator=False)

        assert self._check(stub, initialized=True) is None
        stub._coordinator.record_cluster_mode.assert_not_called()

    def test_a_cluster_that_formed_with_no_mode_recorded_can_be_the_orchestrator(self):
        stub = self._stub(orchestrator=True)

        assert self._check(stub, initialized=True) is None
        stub._coordinator.record_cluster_mode.assert_called_once_with("orchestrator")

    def test_a_formed_cluster_related_to_an_orchestrator_is_a_member(self):
        stub = self._stub(orchestrator=False)
        stub._relations.orchestrator_relation.return_value = _relation("main")

        assert self._check(stub, initialized=True) is None
        stub._coordinator.record_cluster_mode.assert_called_once_with("member")

    def test_the_mode_is_recorded_before_a_problem_of_this_unit_blocks(self):
        """The application's other units wait for the leader to record it."""
        import ops

        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", "no uplink for node0")
        stub._check_cluster_mode.return_value = None
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()

        with patch("charm.microcloud.is_initialized", return_value=False):
            MicroCloudCharm._reconcile(stub)

        stub._check_cluster_mode.assert_called_once_with(False)
        assert stub.unit.status == ops.BlockedStatus("no uplink for node0")

    def test_mode_cannot_change_after_the_cluster_formed(self):
        stub = self._stub(orchestrator=False, recorded="orchestrator")

        problem = self._check(stub, initialized=True)

        assert problem == (
            "orchestrator cannot change after the cluster formed (formed as orchestrator)"
        )
        stub._coordinator.record_cluster_mode.assert_not_called()

    def test_a_changed_option_keeps_publishing_the_role_the_cluster_formed_as(self):
        stub = self._stub(orchestrator=False, recorded="orchestrator")

        assert self._check(stub, initialized=True).startswith("orchestrator cannot change")
        stub._relations.publish_role.assert_called_once_with(True)

    @pytest.mark.parametrize(
        ("recorded", "option", "expected"),
        [
            ("orchestrator", False, True),
            ("member", True, False),
            ("", True, True),
            ("", False, False),
        ],
    )
    def test_the_recorded_mode_decides_over_the_option(self, recorded, option, expected):
        """So a changed option is not acted on, here or in any other hook."""
        from charm import MicroCloudCharm

        stub = self._stub(orchestrator=option, recorded=recorded)

        assert MicroCloudCharm._is_orchestrator(stub) is expected

    def test_orchestrator_rejects_the_orchestrator_endpoint(self):
        stub = self._stub(orchestrator=True)
        stub._relations.orchestrator_relation.return_value = _relation("main")

        assert self._check(stub) == "orchestrator endpoint needs orchestrator=false"

    def test_member_rejects_the_members_endpoint(self):
        stub = self._stub(orchestrator=False)
        stub._relations.members_relations.return_value = [_relation("arm")]

        assert self._check(stub) == "members endpoint needs orchestrator=true"

    def test_orchestrator_rejects_another_orchestrator_on_members(self):
        stub = self._stub(orchestrator=True)
        stub._relations.members_relations.return_value = [_relation("other")]
        stub._relations.remote_role.return_value = "true"

        assert self._check(stub) == "other on members has orchestrator=true"

    def test_member_rejects_a_remote_that_is_no_orchestrator(self):
        stub = self._stub(orchestrator=False)
        stub._relations.orchestrator_relation.return_value = _relation("arm")
        stub._relations.remote_role.return_value = "false"

        assert self._check(stub) == "arm on orchestrator has orchestrator=false"

    def test_members_relation_needs_microceph(self):
        stub = self._stub(orchestrator=True, config={"snap-channel-microceph": ""})
        stub._relations.members_relations.return_value = [_relation("arm")]

        assert self._check(stub) == "members relation needs MicroCeph (snap-channel-microceph)"


class TestMemberReconcile:
    _SYSTEM = {
        "name": "arm0",
        "address": "10.0.1.1",
        "ovn_uplink_interface": "",
        "ovn_underlay_ip": "",
        "storage_local_path": "",
        "storage_ceph_paths": [],
        "initialized": False,
    }

    def _stub(self, *, facts=None, relation=True, mode="member"):
        from charm import MicroCloudCharm
        from cluster_relation import ClusterRelation, OrchestratorFacts

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = False
        stub._hold_status.side_effect = lambda status: setattr(stub.unit, "status", status)
        stub._coordinator = MagicMock()
        stub._coordinator.cluster_mode.return_value = mode
        stub._network = MagicMock(spec=UnitNetwork)
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._prepare_host_cpu_setup.side_effect = lambda channels, system, install: install(
            channels
        )
        stub._relations.orchestrator_relation.return_value = (
            _relation("main") if relation else None
        )
        stub._relations.facts.return_value = (
            facts
            or OrchestratorFacts(
                snap_channels={"lxd": "6/stable", "microcloud": "3/stable"},
                service_versions={"lxd": "6.9"},
                initialized=True,
                storage=[],
            )
            if relation
            else None
        )
        stub._relations.passphrase.return_value = "secret"
        stub._match_service_versions.side_effect = lambda *args: (
            MicroCloudCharm._match_service_versions(stub, *args)
        )
        stub._member_storage_problem.side_effect = MicroCloudCharm._member_storage_problem
        stub._member_prerequisites.side_effect = lambda *args: (
            MicroCloudCharm._member_prerequisites(stub, *args)
        )
        stub._sessions = MagicMock()
        stub._sessions.join_member.return_value = None
        return stub

    def _reconcile(self, stub, system=None, versions=None):
        from charm import MicroCloudCharm

        with (
            patch("charm.snap.ensure_installed") as ensure_installed,
            patch(
                "charm.snap.service_versions",
                return_value=versions or {"lxd": "6.9", "microcloud": "3.2"},
            ),
            patch("charm.snap.install") as install,
            patch("charm.snap.hold"),
            patch("charm.microcloud.waitready", return_value=True),
        ):
            problem = MicroCloudCharm._reconcile_member(stub, False, system or self._SYSTEM)
        return problem, ensure_installed, install

    def test_waits_for_the_orchestrator_relation(self):
        stub = self._stub(relation=False)

        problem, ensure_installed, _ = self._reconcile(stub)

        assert problem is None
        ensure_installed.assert_not_called()
        assert "Waiting for orchestrator relation" in stub.unit.status.message
        # A worker still dialing a session of the removed relation is stopped.
        stub._sessions.stand_down.assert_called_once_with(None)

    def test_installs_the_orchestrator_channels_and_joins(self):
        stub = self._stub()

        problem, ensure_installed, install = self._reconcile(stub)

        assert problem is None
        ensure_installed.assert_called_once_with({"lxd": "6/stable", "microcloud": "3/stable"})
        install.assert_not_called()
        stub._relations.publish_member.assert_any_call({}, ready=True)
        stub._sessions.join_member.assert_called_once()

    def test_cpu_setup_failure_withdraws_member_readiness(self):
        from cpu_pools import enforcement as cpu_pool

        stub = self._stub()
        stub._prepare_host_cpu_setup.side_effect = cpu_pool.CPUPoolError("unvalidated profile")
        problem, _, _ = self._reconcile(stub)

        assert problem == "Host CPU setup: unvalidated profile"
        stub._relations.publish_member.assert_any_call({}, ready=False)
        stub._sessions.join_member.assert_not_called()

    def test_only_a_worker_of_the_published_session_is_kept(self):
        """Also when a prerequisite keeps this unit from reaching that session."""
        from cluster_relation import OrchestratorFacts

        opened = session.JoinSession("abc", "10.0.0.1", ["arm1"], 2000.0, relation_id=7)
        stub = self._stub(facts=OrchestratorFacts(session=opened))

        problem, _, _ = self._reconcile(stub)

        assert problem is None
        assert stub.unit.status.message == "Waiting for the orchestrator"
        stub._sessions.stand_down.assert_called_once_with(opened)
        stub._sessions.join_member.assert_not_called()

    def test_waits_for_an_address_without_being_listed(self):
        """The orchestrator cannot list a unit that has no address."""
        stub = self._stub()

        problem, ensure_installed, _ = self._reconcile(
            stub, system={**self._SYSTEM, "address": ""}
        )

        assert problem is None
        assert stub.unit.status.message == "Waiting for an address on the cluster binding"
        stub._relations.publish_member.assert_any_call({}, ready=False)
        ensure_installed.assert_not_called()
        stub._sessions.join_member.assert_not_called()

    def test_refreshes_differing_snaps_and_blocks_while_they_still_differ(self):
        stub = self._stub()

        problem, _, install = self._reconcile(stub, versions={"lxd": "6.10", "microcloud": "3.2"})

        install.assert_called_once_with("lxd", "6/stable")
        assert (
            problem == "service versions differ from the orchestrator: lxd 6.10 (orchestrator 6.9)"
        )
        stub._sessions.join_member.assert_not_called()

    @pytest.mark.parametrize(
        "refresh_result", ["success", "error", "timeout", "interrupted", "completed_interrupted"]
    )
    def test_refresh_rechecks_cpu_enforcement_and_waits_for_a_new_monitor_result(
        self, refresh_result
    ):
        from contextlib import nullcontext
        from datetime import datetime, timezone
        from subprocess import CalledProcessError, TimeoutExpired

        from charm import MicroCloudCharm
        from cpu_pools import enforcement as cpu_pool

        stub = self._stub()
        stub._stored = SimpleNamespace(cpu_setup_complete=True, cpu_setup_owned_snaps={})
        stub._host_cpu_inputs.return_value = (frozenset({"lxd"}), (), (), ())
        stub._prepare_host_cpu_setup.side_effect = lambda *args: (
            MicroCloudCharm._ensure_host_cpu_setup(stub, *args)
        )
        stub._verify_cpu_after_refresh.side_effect = lambda *args: (
            MicroCloudCharm._verify_cpu_after_refresh(stub, *args)
        )
        stub._verify_cpu_refresh.side_effect = lambda *args: MicroCloudCharm._verify_cpu_refresh(
            stub, *args
        )
        state = {
            "drift": False,
            "fresh": False,
            "version": "6.10",
            "marker": None,
            "client_running": False,
        }
        refresh_finished = []

        def lock():
            if state["client_running"]:
                raise cpu_pool.CPUPoolError("A CPU-managed snap refresh is still running")
            return nullcontext(42)

        def refresh(*args, **kwargs):
            assert state["marker"].phase == "pending"
            assert kwargs["pass_fds"] == (42,)
            assert kwargs["timeout"] == 600
            state["drift"] = True
            state["version"] = "6.9"
            refresh_finished.append(datetime.now(timezone.utc))
            if refresh_result == "error":
                raise CalledProcessError(1, args[0])
            if refresh_result == "interrupted":
                raise KeyboardInterrupt
            if refresh_result == "timeout":
                raise TimeoutExpired(args[0], kwargs["timeout"])

        def write_marker(marker, *, create=False):
            state["marker"] = marker
            if marker.phase == "completed" and refresh_result == "completed_interrupted":
                raise KeyboardInterrupt

        def verify_setup(*args):
            if state["drift"]:
                raise cpu_pool.CPUPoolError("service cgroup changed")
            return True

        def verify_monitor(*args):
            if len(args) == 3:
                assert args[2] >= refresh_finished[0]
                if not state["fresh"]:
                    raise cpu_pool.CPUPoolError("monitor has not checked since refresh")

        with (
            patch("charm.cpu_pool.ensure_monitor"),
            patch("charm.cpu_pool.recover_initial_setup"),
            patch("charm.cpu_pool.clear_component_installs"),
            patch("charm.cpu_pool.verify_recorded_setup", side_effect=verify_setup),
            patch("charm.cpu_pool_monitor.verify_status", side_effect=verify_monitor),
            patch("charm.cpu_pool_refresh._lock", side_effect=lock),
            patch("charm.cpu_pool_refresh._write_state", side_effect=write_marker),
            patch("charm.cpu_pool_refresh._state", side_effect=lambda: state["marker"]),
            patch("charm.cpu_pool_refresh._boot_id", return_value="test-boot"),
            patch("charm.cpu_pool_refresh.TransactionStore") as store,
            patch(
                "charm.snap._get_json", return_value={"status-code": 200, "result": []}
            ) as changes,
            patch("charm.snap.ensure_installed"),
            patch(
                "charm.snap.service_versions",
                side_effect=lambda names: {"lxd": state["version"], "microcloud": "3.2"},
            ),
            patch("charm.cpu_pool_refresh.subprocess.run", side_effect=refresh),
            patch("charm.snap.hold"),
            patch("charm.microcloud.waitready", return_value=True),
        ):
            store.return_value.remove.side_effect = lambda: state.update(marker=None)
            if refresh_result in ("interrupted", "completed_interrupted"):
                with pytest.raises(KeyboardInterrupt):
                    MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
                # Juju rolls back StoredState on a failed hook, but not the marker.
                stub._stored = SimpleNamespace(cpu_setup_complete=True, cpu_setup_owned_snaps={})
            else:
                problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
                if refresh_result in ("error", "timeout"):
                    assert problem.startswith("Snap refresh: Cannot refresh lxd:")
                else:
                    assert problem == "Host CPU setup: service cgroup changed"
                stub._relations.publish_member.assert_any_call({}, ready=False)
            stub._sessions.join_member.assert_not_called()

            if refresh_result != "success":
                state["client_running"] = True
                problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
                assert problem == "Host CPU setup: A CPU-managed snap refresh is still running"
                assert state["marker"] is not None
                state["client_running"] = False
                problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
                if refresh_result in ("error", "timeout", "interrupted"):
                    assert problem.startswith("Host CPU setup: Snap refresh completion is unknown")
                    state["drift"] = False
                    state["fresh"] = True
                    changes.return_value = {"status-code": 200, "result": []}
                    problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
                    assert problem.startswith("Host CPU setup: Snap refresh completion is unknown")
                    assert state["marker"].phase == "pending"
                    stub._sessions.join_member.assert_not_called()
                    store.return_value.remove.assert_not_called()
                    return
                assert problem == "Host CPU setup: service cgroup changed"
                stub._sessions.join_member.assert_not_called()

            state["drift"] = False
            changes.return_value = {"status-code": 200, "result": [{"kind": "refresh-snap"}]}
            problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
            assert problem == "Host CPU setup: A snapd change is still running"
            assert state["marker"]
            stub._sessions.join_member.assert_not_called()

            changes.return_value = {"status-code": 200, "result": []}
            problem = MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM)
            assert problem == "Host CPU setup: monitor has not checked since refresh"
            stub._sessions.join_member.assert_not_called()

            state["fresh"] = True
            assert MicroCloudCharm._reconcile_member(stub, False, self._SYSTEM) is None
            assert state["marker"] is None
            stub._relations.publish_member.assert_any_call({}, ready=True)
            stub._sessions.join_member.assert_called_once()

    @pytest.mark.parametrize(
        "response",
        [{}, {"status-code": 500, "result": []}, {"status-code": 200, "result": [None]}],
    )
    def test_invalid_snapd_changes_response_blocks_verification(self, response):
        from cpu_pools import enforcement as cpu_pool
        from cpu_pools.refresh import _snapd_changes_pending

        with (
            patch("charm.snap._get_json", return_value=response),
            pytest.raises(cpu_pool.CPUPoolError, match="invalid response"),
        ):
            _snapd_changes_pending()

    def test_waits_for_a_daemon_that_has_not_reported_a_version(self):
        """A daemon that does not answer yet is waited for, not refreshed."""
        stub = self._stub()

        problem, _, install = self._reconcile(stub, versions={"lxd": "6.9"})

        assert problem is None
        install.assert_not_called()
        assert stub.unit.status.message == (
            "Waiting for the microcloud daemon(s) to report a version"
        )
        stub._relations.publish_member.assert_any_call({}, service_versions={"lxd": "6.9"})
        stub._relations.publish_member.assert_any_call({}, ready=False)
        stub._sessions.join_member.assert_not_called()

    @pytest.mark.parametrize(
        ("storage", "local", "ceph", "problem"),
        [
            (
                ["local"],
                "",
                [],
                "the cluster has a local pool; attach local storage",
            ),
            ([], "/dev/sdb", [], "local storage attached but the cluster has no local pool"),
            (
                ["local"],
                "/dev/sdb",
                ["/dev/sdc"],
                "ceph storage attached but the cluster has no Ceph pools",
            ),
            (["ceph", "local"], "/dev/sdb", ["/dev/sdc"], None),
        ],
    )
    def test_storage_must_match_the_cluster_pools(self, storage, local, ceph, problem):
        from cluster_relation import OrchestratorFacts

        stub = self._stub(
            facts=OrchestratorFacts(
                snap_channels={"lxd": "6/stable"}, initialized=True, storage=storage
            )
        )
        system = {**self._SYSTEM, "storage_local_path": local, "storage_ceph_paths": ceph}

        assert self._reconcile(stub, system=system, versions={})[0] == problem

    def test_excluded_after_repeated_failed_sessions(self):
        from cluster_relation import JoinFailures, OrchestratorFacts

        stub = self._stub(
            facts=OrchestratorFacts(
                snap_channels={"lxd": "6/stable"},
                initialized=True,
                storage=[],
                failures=JoinFailures(3, "Error: boom", {"arm0": "sig"}),
            )
        )

        assert self._reconcile(stub, versions={})[0] == (
            "excluded after 3 failed join sessions: Error: boom"
        )
        # Still ready: a unit added after the exclusion changes the candidate
        # set, which is what resets the count on the orchestrator.
        stub._relations.publish_member.assert_any_call({}, ready=True)
        stub._sessions.join_member.assert_not_called()
        # Its worker would otherwise keep dialing until its session's deadline.
        stub._sessions.stand_down.assert_called_once_with(None)

    def test_a_failed_prerequisite_withdraws_ready(self):
        stub = self._stub()

        problem, _, _ = self._reconcile(stub, versions={"lxd": "6.10", "microcloud": "3.2"})

        assert problem
        stub._relations.publish_member.assert_any_call({}, ready=False)

    def test_waits_for_the_cluster_storage_before_ready(self):
        from cluster_relation import OrchestratorFacts

        stub = self._stub(
            facts=OrchestratorFacts(snap_channels={"lxd": "6/stable"}, initialized=True)
        )
        system = {**self._SYSTEM, "storage_local_path": "/dev/sdb"}

        assert self._reconcile(stub, system=system, versions={})[0] is None
        assert stub.unit.status.message == "Waiting for the cluster's storage pools"
        stub._relations.publish_member.assert_any_call({}, ready=False)

    def test_waits_for_the_leader_to_record_the_mode_before_ready(self):
        stub = self._stub(mode="")

        assert self._reconcile(stub)[0] is None
        assert "record the cluster mode" in stub.unit.status.message
        stub._sessions.join_member.assert_not_called()

    def test_clustered_member_of_another_microcloud_blocks(self):
        from charm import MicroCloudCharm
        from cluster_relation import OrchestratorFacts

        stub = self._stub(facts=OrchestratorFacts(fingerprint="aaaa"))
        with (
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="bbbb"),
        ):
            problem = MicroCloudCharm._reconcile_member_clustered(stub)

        assert problem == "already a member of another MicroCloud"

    def test_status_notes_a_removed_orchestrator_relation(self):
        from charm import MicroCloudCharm

        stub = self._stub(relation=False)
        stub._is_orchestrator.return_value = False
        stub._cos_related.return_value = False
        stub.unit.is_leader.return_value = False

        MicroCloudCharm._set_status(stub, initialized=True)

        assert stub.unit.status.message == "Cluster ready; orchestrator relation removed"

    def test_status_of_a_cluster_that_formed_with_no_mode_recorded(self):
        from charm import MicroCloudCharm

        stub = self._stub(relation=False, mode="")
        stub._is_orchestrator.return_value = False
        stub._cos_related.return_value = False
        stub.unit.is_leader.return_value = False

        MicroCloudCharm._set_status(stub, initialized=True)

        assert stub.unit.status.message == (
            "Cluster ready; no orchestrator relation, set orchestrator=true"
        )

    def test_a_joined_member_application_checks_only_its_own_units(self):
        from charm import MicroCloudCharm
        from cluster import PeerSystem
        from microcloud import Member

        stub = self._stub(relation=False)
        stub._relations.facts.return_value = None
        stub.unit.is_leader.return_value = True
        stub._coordinator.peer_systems.return_value = [
            PeerSystem("arm0", "10.0.1.1", initialized=True)
        ]
        members = [Member("arm0", ""), Member("node0", "")]

        with patch("charm.microcloud.list_members", return_value=members):
            assert MicroCloudCharm._reconcile_member_clustered(stub) is None


class TestPublishToMembers:
    _CONFIGURED = {
        "lxd": "6/stable",
        "microceph": "tentacle/stable",
        "microovn": "",
        "microcloud": "3/stable",
    }

    def _stub(self, *, any_initialized=False, session=None):
        from charm import MicroCloudCharm
        from cluster_relation import ClusterRelation

        stub = MagicMock(spec=MicroCloudCharm)
        stub.config = {"session-timeout": 300}
        stub._publish_facts.side_effect = lambda *args: MicroCloudCharm._publish_facts(stub, *args)
        stub._snap_channels.return_value = dict(self._CONFIGURED)
        stub._cluster_channels.side_effect = lambda initialized: MicroCloudCharm._cluster_channels(
            stub, initialized
        )
        stub._coordinator = MagicMock()
        stub._coordinator.any_initialized.return_value = any_initialized
        stub._coordinator.session.return_value = session
        stub._coordinator.joined_units.return_value = {}
        stub._coordinator.grant_passphrase.return_value = {7: "secret:1"}
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.members_relations.return_value = [_relation("arm")]
        return stub

    def _publish(
        self, stub, initialized, *, tracked=None, versions=None, clustered=True, held_back=False
    ):
        from charm import MicroCloudCharm

        with (
            patch("charm.snap.tracked_channels", **(tracked or {"return_value": {}})),
            patch(
                "charm.snap.service_versions",
                return_value=versions if versions is not None else {"lxd": "6.9"},
            ) as service_versions,
            patch("charm.lxd_cluster.is_clustered", return_value=clustered),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="abcd"),
            patch("charm.lxd_cluster.storage_pool_kinds", return_value=["local"]),
        ):
            MicroCloudCharm._publish_to_members(stub, initialized, held_back=held_back)
        self.service_versions = service_versions
        return stub._relations.publish_facts.call_args.kwargs

    def test_before_the_cluster_forms_publishes_the_configured_channels(self):
        versions = dict.fromkeys(["lxd", "microceph", "microcloud"], "1")

        facts = self._publish(self._stub(), False, versions=versions)

        assert facts["snap_channels"] == self._CONFIGURED
        assert facts["service_versions"] == versions
        assert facts["initialized"] is False

    def test_a_clustered_leader_publishes_the_channels_its_snaps_track(self):
        """A channel edited on a formed cluster must not reach new member units."""
        tracked = {
            "lxd": "6/stable",
            "microceph": "squid/stable",
            "microovn": "26.03/stable",
            "microcloud": "",
            "core24": "latest/stable",
        }

        facts = self._publish(self._stub(), True, tracked={"return_value": tracked})

        assert facts["snap_channels"] == {
            "lxd": "6/stable",
            "microceph": "squid/stable",
            "microovn": "26.03/stable",
            "microcloud": "3/stable",
        }

    def test_a_snap_the_cluster_does_not_run_gets_no_channel(self):
        tracked = {"lxd": "6/stable", "microcloud": "3/stable"}

        facts = self._publish(self._stub(), True, tracked={"return_value": tracked})

        assert facts["snap_channels"]["microceph"] == ""

    def test_unreadable_channels_stay_as_published(self):
        import snap

        facts = self._publish(
            self._stub(), True, tracked={"side_effect": snap.SnapError("no snapd")}
        )

        assert facts["snap_channels"] is None
        assert facts["service_versions"] is None
        self.service_versions.assert_not_called()

    def test_an_unclustered_leader_keeps_what_the_cluster_published(self):
        """Leadership can move to a unit that has not joined the cluster yet."""
        facts = self._publish(self._stub(any_initialized=True), False)

        assert facts["initialized"] is True
        assert facts["snap_channels"] is None
        assert facts["service_versions"] is None
        assert facts["fingerprint"] is None
        assert facts["storage"] is None
        self.service_versions.assert_not_called()

    def test_storage_pools_wait_for_the_session_to_end(self):
        """During bootstrap LXD is clustered, but the pools do not exist yet."""
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)

        facts = self._publish(self._stub(session=opened), True)

        assert facts["storage"] is None
        assert facts["fingerprint"] == "abcd"

    def test_storage_pools_are_published_with_no_session_open(self):
        assert self._publish(self._stub(), True)["storage"] == ["local"]

    def test_what_a_session_held_back_is_published_without_reading_the_rest_again(self):
        stub = self._stub()

        facts = self._publish(stub, True, held_back=True)

        assert (facts["fingerprint"], facts["storage"]) == ("abcd", ["local"])
        assert facts["snap_channels"] is None
        assert facts["service_versions"] is None
        assert facts["secret_id"] is None
        self.service_versions.assert_not_called()
        stub._cluster_channels.assert_not_called()
        stub._coordinator.grant_passphrase.assert_not_called()

    def _reconcile_ending_session(self, *, sessions, problem=None, initialized=False):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = True
        stub._coordinator = MagicMock()
        stub._coordinator.session.side_effect = sessions
        stub._sessions = MagicMock()
        stub._sessions.pending.return_value = []
        stub._sessions.has_member_candidates.return_value = False
        stub._reconcile_deploy.return_value = problem
        with patch("charm.microcloud.is_initialized", return_value=True):
            result = MicroCloudCharm._reconcile_orchestrator(stub, initialized)
        return stub, result

    def test_the_hook_that_ends_a_session_publishes_again(self):
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)

        stub, result = self._reconcile_ending_session(sessions=[opened, opened, None])

        assert result is True
        # The session formed the cluster, so nothing published before it stands.
        assert stub._publish_to_members.call_args_list == [
            call(False),
            call(True, held_back=False),
        ]

    def test_the_hook_that_ends_a_grow_session_publishes_what_was_held_back(self):
        opened = session.JoinSession("abc", "10.0.0.1", ["node1"], 2000.0)

        stub, _ = self._reconcile_ending_session(sessions=[opened, opened, None], initialized=True)

        assert stub._publish_to_members.call_args_list == [
            call(True),
            call(True, held_back=True),
        ]

    def test_a_blocked_session_end_still_publishes_again(self):
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)

        stub, result = self._reconcile_ending_session(
            sessions=[opened, opened, None], problem="Join session failed: boom"
        )

        assert result is False
        assert stub._publish_to_members.call_count == 2

    def test_a_session_still_open_is_not_published_again(self):
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)

        stub, _ = self._reconcile_ending_session(sessions=[opened, opened, opened])

        stub._publish_to_members.assert_called_once_with(False)

    def test_the_secret_id_is_published_only_where_it_was_granted(self):
        stub = self._stub()
        assert self._publish(stub, True)["secret_id"] == "secret:1"

        stub = self._stub()
        stub._coordinator.grant_passphrase.return_value = {}
        assert self._publish(stub, True)["secret_id"] is None

    def test_a_partial_version_set_is_not_published(self):
        tracked = {"lxd": "6/stable", "microcloud": "3/stable"}

        facts = self._publish(self._stub(), True, tracked={"return_value": tracked})

        assert facts["service_versions"] is None


class TestMembershipAcrossApplications:
    def _validate(self, member, *, cluster="aaaa", names=("node0",)):
        from charm import MicroCloudCharm
        from cluster_relation import ClusterRelation

        stub = MagicMock(spec=MicroCloudCharm)
        stub.unit.is_leader.return_value = True
        stub._coordinator = MagicMock()
        stub._coordinator.all_members.return_value = [("node0", "10.0.0.1")]
        stub._coordinator.joined_units.return_value = {}
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.members_relations.return_value = [_relation("arm")]
        stub._relations.member_systems.return_value = [member]
        stub._relations.published_fingerprint.return_value = cluster
        stub._sessions = MagicMock()
        stub._sessions.member_names.return_value = set(names)
        return MicroCloudCharm._reconcile_observe_only(stub)

    @staticmethod
    def _member(fingerprint):
        from cluster import PeerSystem
        from cluster_relation import MemberSystem

        return MemberSystem(
            "arm/0",
            PeerSystem("arm0", "10.0.1.1", initialized=True),
            fingerprint=fingerprint,
        )

    def test_a_member_unit_clustered_elsewhere_does_not_block_the_leader(self):
        assert self._validate(self._member("bbbb")) is None

    def test_a_member_unit_of_this_cluster_that_left_it_blocks_the_leader(self):
        assert self._validate(self._member("aaaa")) == (
            "Juju unit on 'arm0' is not a MicroCloud member"
        )

    def test_a_member_unit_with_no_fingerprint_does_not_block_the_leader(self):
        """It is clustered elsewhere, and its LXD has not joined or cannot be read."""
        assert self._validate(self._member("")) is None

    def test_no_member_unit_is_expected_before_this_cluster_has_a_fingerprint(self):
        assert self._validate(self._member("aaaa"), cluster="") is None

    def test_a_joined_member_unit_is_fine(self):
        assert self._validate(self._member("aaaa"), names=("node0", "arm0")) is None


class TestJoinedUnits:
    def _publish(self, *, relations, joined, initialized=True):
        from charm import MicroCloudCharm
        from cluster_relation import ClusterRelation

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._coordinator.joined_units.return_value = joined
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.members_relations.return_value = relations
        MicroCloudCharm._publish_to_members(stub, initialized)
        return stub

    def test_kept_in_sync_after_the_last_relation_is_gone(self):
        stub = self._publish(relations=[], joined={"arm0": "arm/0"})

        stub._sync_joined_units.assert_called_once_with([])
        stub._publish_facts.assert_not_called()

    def test_a_standalone_application_does_not_read_the_members(self):
        stub = self._publish(relations=[], joined={})

        stub._sync_joined_units.assert_not_called()

    def test_not_synced_by_an_unclustered_leader(self):
        stub = self._publish(relations=[], joined={"arm0": "arm/0"}, initialized=False)

        stub._sync_joined_units.assert_not_called()

    def test_a_removed_member_of_a_detached_application_is_dropped(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._coordinator.joined_units.return_value = {"arm0": "arm/0", "arm1": "arm/1"}
        stub._sessions = MagicMock()
        stub._sessions.member_names.return_value = {"arm1"}

        MicroCloudCharm._sync_joined_units(stub, [])

        stub._coordinator.record_joined_units.assert_called_once_with({"arm1": "arm/1"})

    def test_drops_scaled_down_units_and_keeps_detached_applications(self):
        from charm import MicroCloudCharm
        from cluster import PeerSystem
        from cluster_relation import ClusterRelation, MemberSystem

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._coordinator.joined_units.return_value = {
            "arm0": "arm/0",
            "arm1": "arm/1",
            "gpu0": "gpu/0",
            "gone": "arm/9",
        }
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.member_systems.return_value = [
            MemberSystem("arm/2", PeerSystem("arm2", "10.0.1.3"))
        ]
        stub._relations.member_units.return_value = ["arm/0", "arm/2"]
        stub._sessions = MagicMock()
        stub._sessions.member_names.return_value = {"node0", "arm0", "arm1", "arm2", "gpu0"}

        MicroCloudCharm._sync_joined_units(stub, [_relation("arm")])

        stub._coordinator.record_joined_units.assert_called_once_with(
            {"arm0": "arm/0", "arm2": "arm/2", "gpu0": "gpu/0"}
        )


class TestClusterChannels:
    """The orchestrator leader records the channels the cluster runs."""

    def _harness(self, leader=True):
        import ops.testing

        harness = ops.testing.Harness(
            ops.testing.CharmBase,
            meta="""
name: test-charm
peers:
  cluster:
    interface: microcloud-peer
""",
        )
        harness.set_leader(leader)
        harness.begin()
        return harness

    def test_round_trip(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            harness.add_relation("cluster", "test-charm")
            assert coordinator.snap_channels() is None
            coordinator.record_snap_channels({"microcloud": "3/stable", "microceph": ""})
            assert coordinator.snap_channels() == {"microcloud": "3/stable", "microceph": ""}
        finally:
            harness.cleanup()

    def test_only_the_leader_records(self):
        from cluster import ClusterCoordinator

        harness = self._harness(leader=False)
        try:
            coordinator = ClusterCoordinator(harness.charm)
            harness.add_relation("cluster", "test-charm")
            coordinator.record_snap_channels({"microcloud": "3/stable"})
            assert coordinator.snap_channels() is None
        finally:
            harness.cleanup()

    def test_malformed_data_reads_as_unrecorded(self):
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            harness.update_relation_data(rel_id, "test-charm", {"snap-channels": "{not json"})
            assert coordinator.snap_channels() is None
            harness.update_relation_data(rel_id, "test-charm", {"snap-channels": "[]"})
            assert coordinator.snap_channels() is None
        finally:
            harness.cleanup()

    def test_the_leader_records_what_its_snaps_track(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._sessions = MagicMock()
        stub._cluster_channels.return_value = {"microcloud": "3/candidate"}
        MicroCloudCharm._record_cluster_channels(stub)
        stub._cluster_channels.assert_called_once_with(True)
        stub._coordinator.record_snap_channels.assert_called_once_with(
            {"microcloud": "3/candidate"}
        )

    def test_unreadable_snaps_leave_the_record_alone(self):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._sessions = MagicMock()
        stub._cluster_channels.return_value = None
        MicroCloudCharm._record_cluster_channels(stub)
        stub._coordinator.record_snap_channels.assert_not_called()

    @pytest.mark.parametrize(
        "leader,initialized,records",
        [
            (True, True, True),
            (True, False, False),
            (False, True, False),
        ],
    )
    def test_only_a_clustered_leader_records(self, leader, initialized, records):
        from charm import MicroCloudCharm

        stub = MagicMock(spec=MicroCloudCharm)
        stub._coordinator = MagicMock()
        stub._sessions = MagicMock()
        stub.unit.is_leader.return_value = leader
        stub._coordinator.session.return_value = None
        stub._sessions.pending.return_value = []
        stub._sessions.has_member_candidates.return_value = False
        stub._reconcile_observe_only.return_value = None
        stub._reconcile_deploy.return_value = None
        MicroCloudCharm._reconcile_orchestrator(stub, initialized)
        assert stub._record_cluster_channels.called is records
