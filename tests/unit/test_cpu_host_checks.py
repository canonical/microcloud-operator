# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for host CPU enforcement checks."""

from dataclasses import asdict, replace
from pathlib import PurePosixPath

import pytest

from cpu_pools import enforcement, planner, state
from tests.unit.test_cpu_pool import _plan


def test_host_checks_query_local_unix_socket(tmp_path, monkeypatch):
    calls = []
    (tmp_path / "config.yml").write_text(
        "default-remote: other\nremotes:\n  other:\n    addr: https://example.invalid:8443\n"
    )
    monkeypatch.setenv("LXD_CONF", str(tmp_path))

    def get_json(socket, path):
        calls.append((socket, path))
        metadata = {
            "/1.0": {
                "api_extensions": ["server_cpu_pool"],
                "environment": {
                    "cpu_pool": "",
                    "server_name": "local",
                    "server_clustered": False,
                },
            },
            "/1.0/cluster": {"enabled": False},
            "/1.0/instances?all-projects=true": [],
            "/1.0/instances?recursion=2&all-projects=true": [],
        }[path]
        return {"type": "sync", "status_code": 200, "metadata": metadata}

    monkeypatch.setattr(enforcement.snap, "_get_json", get_json)
    monkeypatch.setattr(enforcement, "_run", lambda *args, **kwargs: pytest.fail("used lxc"))
    environment = enforcement._lxd_server()["environment"]
    enforcement._check_lxd_no_workloads()
    assert enforcement._local_lxd_instances(environment) == []
    assert [path for _, path in calls] == [
        "/1.0",
        "/1.0/cluster",
        "/1.0/instances?all-projects=true",
        "/1.0/instances?recursion=2&all-projects=true",
    ]
    assert {socket for socket, _ in calls} == {"/var/snap/lxd/common/lxd/unix.socket"}


@pytest.mark.parametrize(
    "response",
    [{"type": "error", "status_code": 503}, {"type": "sync", "status_code": 200}, []],
)
def test_local_lxd_query_rejects_bad_response(monkeypatch, response):
    monkeypatch.setattr(enforcement.snap, "_get_json", lambda *args: response)
    with pytest.raises(enforcement.CPUPoolError, match="response from local LXD"):
        enforcement._local_lxd_query("/1.0")


def test_local_lxd_query_reports_socket_error(monkeypatch):
    def fail(*args):
        raise OSError("socket unavailable")

    monkeypatch.setattr(enforcement.snap, "_get_json", fail)
    with pytest.raises(enforcement.CPUPoolError, match="socket unavailable"):
        enforcement._local_lxd_query("/1.0")


@pytest.mark.parametrize("failures", [1, 3])
def test_process_churn_rechecks_the_whole_inventory(monkeypatch, failures):
    calls = []

    def check(scope):
        calls.append(scope)
        if len(calls) <= failures:
            raise enforcement._LXDProcessChanged("thread disappeared")

    monkeypatch.setattr(enforcement, "_verify_lxd_instances_once", check)
    monkeypatch.setattr(enforcement.time, "sleep", lambda _: None)
    scope = PurePosixPath("/lxd.scope")
    if failures == 3:
        with pytest.raises(enforcement.CPUPoolError, match="thread disappeared"):
            enforcement._verify_lxd_instances(scope)
    else:
        enforcement._verify_lxd_instances(scope)
    assert len(calls) == failures + (failures < 3)


def test_disappearing_thread_causes_resample(tmp_path, monkeypatch):
    thread = tmp_path / "42" / "task" / "42"
    thread.mkdir(parents=True)
    monkeypatch.setattr(enforcement, "_PROC_ROOT", tmp_path)
    with pytest.raises(enforcement._LXDProcessChanged):
        enforcement._verify_lxd_process(42, "default/test", PurePosixPath("/lxd.scope"))


@pytest.mark.parametrize("recorded", [False, True])
def test_applied_topology_reuses_saved_siblings_when_offline(monkeypatch, recorded):
    plan = _plan()
    core = planner.PhysicalCore(0, None, 0, 0, (0, 1), None, ("offline",))
    topology = replace(plan.topology, cores=(core,))
    plan = replace(plan, topology=topology)
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        if "previous" not in kwargs:
            raise planner.CPUPlannerError("offline siblings are missing")
        return kwargs["previous"]

    monkeypatch.setattr(planner, "collect_host_topology", collect)
    monkeypatch.setattr(enforcement, "_owned_cgroups", lambda _: frozenset())
    data = {"full_plan": enforcement._json_data(asdict(plan))}
    checked_plan = (
        state.monitor_plan_from_data(state.monitor_plan_data(plan)) if recorded else plan
    )
    result = enforcement._collect_applied_topology(checked_plan, data if recorded else None)
    assert result == topology
    assert calls[1]["previous"] == topology


def test_applied_topology_does_not_ignore_history_rejection(monkeypatch):
    plan = _plan()
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        raise planner.CPUPlannerError("different boot" if "previous" in kwargs else "offline")

    monkeypatch.setattr(planner, "collect_host_topology", collect)
    monkeypatch.setattr(enforcement, "_owned_cgroups", lambda _: frozenset())
    with pytest.raises(planner.CPUPlannerError, match="different boot"):
        enforcement._collect_applied_topology(plan)
    assert len(calls) == 2


def test_monitor_upgrade_replaces_owned_template_but_refuses_edits(tmp_path, monkeypatch):
    source = tmp_path / "charm" / "src" / "cpu_pools" / "monitor.service"
    source.parent.mkdir(parents=True)
    source.write_text("original template")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    monkeypatch.setattr(enforcement, "_SYSTEMD_UNIT_DIR", systemd)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return "active"

    monkeypatch.setattr(enforcement, "_run", run)
    charm = tmp_path / "charm"
    enforcement.ensure_monitor("microcloud/0", charm)
    installed = systemd / enforcement._MONITOR_UNIT
    assert installed.read_text() == "original template"
    source.write_text("updated template")
    enforcement.restart_monitor("microcloud/0", charm)
    assert installed.read_text() == "updated template"
    assert commands[-2:] == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "try-restart", "microcloud-cpu-pool-monitor@microcloud-0.service"],
    ]

    installed.write_text("administrator change")
    with pytest.raises(enforcement.CPUPoolError, match="Unowned CPU monitor service"):
        enforcement.restart_monitor("microcloud/0", charm)
    assert installed.read_text() == "administrator change"


def test_monitor_upgrade_recovers_when_reload_fails(tmp_path, monkeypatch):
    source = tmp_path / "charm" / "src" / "cpu_pools" / "monitor.service"
    source.parent.mkdir(parents=True)
    source.write_text("original")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    monkeypatch.setattr(enforcement, "_SYSTEMD_UNIT_DIR", systemd)
    monkeypatch.setattr(enforcement, "_run", lambda *args, **kwargs: "active")
    charm = tmp_path / "charm"
    enforcement.ensure_monitor("microcloud/0", charm)
    source.write_text("updated")

    def fail_reload(command, **kwargs):
        raise enforcement.CPUPoolError("reload failed")

    monkeypatch.setattr(enforcement, "_run", fail_reload)
    with pytest.raises(enforcement.CPUPoolError, match="reload failed"):
        enforcement.restart_monitor("microcloud/0", charm)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return "active"

    monkeypatch.setattr(enforcement, "_run", run)
    enforcement.restart_monitor("microcloud/0", charm)
    assert (systemd / enforcement._MONITOR_UNIT).read_text() == "updated"
    assert commands[0] == ["systemctl", "daemon-reload"]


def test_monitor_upgrade_refuses_unrecorded_template(tmp_path, monkeypatch):
    source = tmp_path / "charm" / "src" / "cpu_pools" / "monitor.service"
    source.parent.mkdir(parents=True)
    source.write_text("updated")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    installed = systemd / enforcement._MONITOR_UNIT
    installed.write_text(
        "[Unit]\n"
        "Description=MicroCloud host CPU pool monitor for Juju unit %i\n"
        "After=local-fs.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "WorkingDirectory=/var/lib/juju/agents/unit-%i/charm/src\n"
        "ExecStart=/usr/bin/python3 -m cpu_pools.monitor\n"
        "Restart=on-failure\n"
        "RestartSec=5s\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    monkeypatch.setattr(enforcement, "_SYSTEMD_UNIT_DIR", systemd)
    monkeypatch.setattr(enforcement, "_run", lambda *args, **kwargs: "active")

    with pytest.raises(enforcement.CPUPoolError, match="Unowned CPU monitor service"):
        enforcement.restart_monitor("microcloud/0", tmp_path / "charm")
    assert installed.read_text() != "updated"


@pytest.mark.parametrize("record_kind", ["invalid", "symlink"])
def test_monitor_upgrade_rejects_untrusted_ownership_record(tmp_path, monkeypatch, record_kind):
    source = tmp_path / "charm" / "src" / "cpu_pools" / "monitor.service"
    source.parent.mkdir(parents=True)
    source.write_text("template")
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    installed = systemd / enforcement._MONITOR_UNIT
    installed.write_text("template")
    record = systemd / ".microcloud-cpu-pool-monitor-template.json"
    if record_kind == "symlink":
        record.symlink_to(installed)
    else:
        record.write_text('{"digests": ["invalid"]}')
    monkeypatch.setattr(enforcement, "_SYSTEMD_UNIT_DIR", systemd)

    with pytest.raises(enforcement.CPUPoolError):
        enforcement.restart_monitor("microcloud/0", tmp_path / "charm")
    assert installed.read_text() == "template"
