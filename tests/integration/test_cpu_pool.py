# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Live tests for CPU and IRQ enforcement; no Juju model is needed.

The CPU test changes the LXD snap's ``cpus`` option, creates the LXD snap
quota group, and restarts LXD. The IRQ test temporarily changes affinity for
IRQs belonging to one configured network device. Both are disabled by default
and must only be run on a disposable host.

    sudo -A env CPU_POOL_APPLY_LIVE=1 PYTHONPATH=src \
        .tox/integration/bin/pytest tests/integration/test_cpu_pool.py -k cpu
    sudo -A env CPU_POOL_IRQ_LIVE=1 CPU_POOL_IRQ_DEVICE=enp5s0 PYTHONPATH=src \
        .tox/integration/bin/pytest tests/integration/test_cpu_pool.py -k irq
    sudo -A env CPU_POOL_APPLY_LIVE=1 CPU_POOL_HOTPLUG_LIVE=1 PYTHONPATH=src \
        .tox/integration/bin/pytest tests/integration/test_cpu_pool.py -k replan_after_cpu_hotplug
    sudo -A env CPU_POOL_APPLY_LIVE=1 CPU_POOL_MAINTENANCE_LIVE=1 PYTHONPATH=src \
        .tox/integration/bin/pytest tests/integration/test_cpu_pool.py -k maintenance

The CPU test requires the LXD snap with implemented host-cpu-pools spec, an empty ``cpus`` snap option, no
instances in any project, an unclustered LXD daemon, and no existing ``lxdcpu``
quota group or managed drop-in. It verifies the CPU-pool scope and discovered
cgroup descendants; runtime membership inspection is added in PR 131.
The IRQ test requires an IRQ-capable device and no active IRQ manager. On a
single-NUMA-node host where sysfs reports unknown device locality, set
``CPU_POOL_IRQ_DEVICE_NODE`` to that host's sole online node. Opt-ins accept
only ``0`` or ``1``; other values fail explicitly.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import traceback
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import snap
from cpu_pools import enforcement as cpu_pool
from cpu_pools import irq as cpu_pool_irq
from cpu_pools import monitor as cpu_pool_monitor
from cpu_pools import planner as cpu_planner
from cpu_pools import state as cpu_pool_state
from cpu_pools.planner import profiles as cpu_profiles
from cpu_pools.planner.allocation import _allocate_cpu_pools
from cpu_pools.planner.profiles import _requirements


@pytest.fixture(scope="module", autouse=True)
def report_resources() -> Iterator[None]:
    """Avoid creating the shared Juju model for these host-only tests."""
    yield


def _live_enabled(name: str) -> None:
    value = os.environ.get(name, "0")
    if value == "0":
        pytest.skip(f"requires {name}=1 on a disposable host")
    if value != "1":
        raise AssertionError(f"{name} must be 0 or 1, got {value!r}")


def _run(*command: str, timeout: int = 120) -> str:
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=timeout
    ).stdout.strip()


def _lxd_cpu_pool() -> str:
    response = json.loads(_run("lxc", "query", "/1.0"))
    assert isinstance(response, dict), "LXD returned invalid environment information"
    extensions = response.get("api_extensions")
    assert isinstance(extensions, list), "LXD returned no API extension list"
    assert "server_cpu_pool" in extensions, (
        "The installed LXD build must include server_cpu_pool API extension"
    )
    environment = response.get("environment")
    assert isinstance(environment, dict), "LXD returned no environment information"
    return str(environment.get("cpu_pool", ""))


def _lxd_environment() -> dict[str, object]:
    response = json.loads(_run("lxc", "query", "/1.0"))
    assert isinstance(response, dict), "LXD returned invalid environment information"
    environment = response.get("environment")
    assert isinstance(environment, dict), "LXD returned no environment information"
    return environment


def _configured_lxd_cpu_pool() -> str:
    config = json.loads(_run("snap", "get", "-d", "lxd"))
    assert isinstance(config, dict), "Snap returned invalid LXD configuration"
    return str(config.get("cpus", ""))


def _preflight_lxd_cpu_test() -> None:
    assert os.geteuid() == 0, "Run this live test as root"
    assert Path("/sys/fs/cgroup/cgroup.controllers").is_file(), "Requires cgroup v2"
    assert "cpuset" in Path("/sys/fs/cgroup/cgroup.controllers").read_text().split(), (
        "Requires the cgroup v2 cpuset controller"
    )
    systemd_version = int(_run("systemctl", "--version").splitlines()[0].split()[1])
    assert snap.is_installed("lxd"), "Requires the LXD snap"
    assert _run("systemctl", "is-active", "snap.lxd.daemon.service") == "active", (
        "LXD must be active before the test"
    )
    environment = _lxd_environment()
    assert environment.get("server_clustered") is False, (
        "Refusing to restart a clustered LXD daemon"
    )
    instances = json.loads(_run("lxc", "list", "--all-projects", "--format", "json"))
    assert isinstance(instances, list), "LXD returned an invalid instance list"
    assert not instances, "Refusing to restart LXD while instances exist in any project"
    assert not _lxd_cpu_pool(), "Refusing to overwrite an existing LXD CPU pool"
    assert not _configured_lxd_cpu_pool(), (
        "Refusing to overwrite an existing LXD snap cpus setting"
    )
    assert "lxdcpu" not in snap.quota_groups(), (
        "Refusing to overwrite an existing lxdcpu snap quota group"
    )
    assert not cpu_pool._dropin_path("lxdcpu").exists(), (
        "Refusing to overwrite an existing LXD CPU-pool drop-in"
    )
    guard, _ = cpu_pool._lxd_socket_guard()
    assert not guard.parent.is_symlink() and not guard.is_symlink() and not guard.exists(), (
        "Refusing to overwrite an existing LXD socket guard"
    )
    if systemd_version < 261:
        pytest.skip(
            f"Requires systemd 261 or newer for root CPU partitions; found {systemd_version}"
        )


def _test_profile(topology: cpu_planner.HostTopology) -> cpu_planner.CPUProfile:
    cores = [core for core in topology.cores if not core.exclusions]
    assert cores, "No eligible CPU cores are available for the test profile"
    sockets = {core.socket for core in cores}
    return cpu_planner.CPUProfile(
        name="cpu-pool-enforcement-integration-test",
        version=1,
        architecture=topology.architecture,
        cpu_model=dict(topology.cpu_models).get("model name", "test"),
        sockets=len(sockets),
        cores_per_socket=len(cores) // len(sockets),
        threads_per_core=len(cores[0].cpu_ids),
        numa_nodes=len(topology.constraints.online_nodes),
        groups=(
            cpu_planner.CPURequirement("housekeeping", 1),
            cpu_planner.CPURequirement("lxd", 1, 50),
            cpu_planner.CPURequirement("microceph", 1, 25),
            cpu_planner.CPURequirement("microovn", 1, 25),
        ),
    )


def _test_plan(
    topology: cpu_planner.HostTopology, components: frozenset[str]
) -> cpu_planner.CPUPlan:
    profile = _test_profile(topology)
    return _allocate_cpu_pools(topology, profile, _requirements(profile, components))


def _lxd_cpu_set(plan: cpu_planner.CPUPlan) -> str:
    return next(spec.cpu_set for spec in cpu_pool._pool_specs(plan) if spec.name == "lxd")


def _unit_active(unit: str) -> bool:
    result = subprocess.run(
        ["systemctl", "is-active", unit],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode == 0 and result.stdout.strip() == "active"


def _cleanup_lxd_cpu_test(
    expected_dropin: str, expected_cpu_set: str | frozenset[str], *other_expected_dropins: str
) -> None:
    errors: list[str] = []
    expected_cpu_sets = (
        frozenset({expected_cpu_set}) if isinstance(expected_cpu_set, str) else expected_cpu_set
    )

    def attempt(description: str, action: Callable[[], object]) -> None:
        try:
            action()
        except (
            OSError,
            snap.SnapError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            ValueError,
        ) as exc:
            errors.append(f"{description}: {exc}")

    instances = json.loads(_run("lxc", "list", "--all-projects", "--format", "json"))
    assert isinstance(instances, list), "LXD returned an invalid instance list"
    assert not instances, "Refusing to alter LXD CPU settings while instances exist"

    dropin = cpu_pool._dropin_path("lxdcpu")
    configured_cpu_set = _configured_lxd_cpu_pool()
    server_cpu_set = _lxd_cpu_pool()
    if configured_cpu_set and configured_cpu_set not in expected_cpu_sets:
        errors.append("refusing to unset an LXD snap cpus value changed by another owner")
    if server_cpu_set and server_cpu_set not in expected_cpu_sets:
        errors.append("refusing to unset an LXD CPU pool changed by another owner")
    if dropin.is_symlink() or (
        dropin.exists() and dropin.read_text() not in (expected_dropin, *other_expected_dropins)
    ):
        errors.append(f"refusing to remove changed drop-in {dropin}")
    quota_groups = snap.quota_groups()
    if "lxdcpu" in quota_groups and not any(
        snap.quota_group_matches("lxdcpu", "lxd", cpu_set) for cpu_set in expected_cpu_sets
    ):
        errors.append("refusing to remove an lxdcpu quota group changed by another owner")
    if errors:
        raise AssertionError("Refusing unsafe live-test cleanup: " + "; ".join(errors))

    try:
        _run("snap", "stop", "lxd")
        lxd_state = _run(
            "systemctl", "show", "--property=LoadState,ActiveState", "snap.lxd.daemon.service"
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AssertionError(
            f"Refusing unsafe live-test cleanup: cannot stop or inspect LXD: {exc}"
        ) from exc
    if set(lxd_state.splitlines()) != {"LoadState=loaded", "ActiveState=inactive"}:
        raise AssertionError(f"Refusing unsafe live-test cleanup: LXD is not stopped: {lxd_state}")

    if _unit_active("snap.lxd.cpu-pool.scope"):
        attempt(
            "stop LXD CPU pool scope",
            lambda: _run("systemctl", "stop", "snap.lxd.cpu-pool.scope"),
        )

    def unset_cpu_pool() -> None:
        current = _configured_lxd_cpu_pool()
        if current in expected_cpu_sets:
            _run("snap", "unset", "lxd", "cpus")

    attempt("restore LXD snap configuration", unset_cpu_pool)

    def remove_quota() -> None:
        if "lxdcpu" in snap.quota_groups():
            _run("snap", "remove-quota", "lxdcpu")

    attempt("remove lxdcpu quota group", remove_quota)

    if dropin.exists() or dropin.is_symlink():
        try:
            if dropin.is_symlink() or dropin.read_text() not in (
                expected_dropin,
                *other_expected_dropins,
            ):
                errors.append(f"refusing to remove changed drop-in {dropin}")
            else:
                dropin.unlink()
        except OSError as exc:
            errors.append(f"remove drop-in {dropin}: {exc}")

    try:
        if (
            dropin.parent.is_dir()
            and not dropin.parent.is_symlink()
            and not any(dropin.parent.iterdir())
        ):
            dropin.parent.rmdir()
    except OSError as exc:
        errors.append(f"remove empty drop-in directory {dropin.parent}: {exc}")

    attempt("reload systemd", lambda: _run("systemctl", "daemon-reload"))

    def start_lxd() -> None:
        if not _unit_active("snap.lxd.daemon.service"):
            _run("snap", "start", "lxd")
        _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)

    attempt("start LXD", start_lxd)

    if errors:
        raise AssertionError("Failed to restore live CPU test state: " + "; ".join(errors))

    assert not _lxd_cpu_pool(), "LXD CPU pool API state was not restored"
    assert not _configured_lxd_cpu_pool(), "LXD snap cpus setting was not restored"
    assert "lxdcpu" not in snap.quota_groups(), "LXD snap quota group was not removed"
    assert not dropin.exists(), "LXD CPU-pool drop-in was not removed"
    assert _run("systemctl", "is-active", "snap.lxd.daemon.service") == "active"


def _cleanup_lxd_maintenance(guard_dir_existed: bool) -> None:
    """Restore the test-owned socket guard before the regular LXD cleanup."""
    if cpu_pool._maintenance_path().exists():
        _run("systemctl", "stop", "snap.lxd.daemon.service")
        cpu_pool._restore_lxd_socket(cpu_pool._read_maintenance())
    guard, _ = cpu_pool._lxd_socket_guard()
    assert not guard.exists() and not guard.is_symlink(), "LXD socket guard was not restored"
    if not guard_dir_existed and guard.parent.exists():
        guard.parent.rmdir()
    _run("systemctl", "restart", "snap.lxd.daemon.service")
    _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)


def _assert_lxd_socket_stopped() -> None:
    assert cpu_pool._lxd_socket_state() == ("disabled", "inactive")
    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot query local LXD"):
        cpu_pool._local_lxd_query("/1.0")
    assert not _unit_active("snap.lxd.daemon.service")


def _assert_lxd_socket_inhibited() -> None:
    _assert_lxd_socket_stopped()
    _run("systemctl", "start", "snap.lxd.daemon.unix.socket")
    assert cpu_pool._lxd_socket_state() == ("disabled", "inactive")
    with pytest.raises(cpu_pool.CPUPoolError, match="Cannot query local LXD"):
        cpu_pool._local_lxd_query("/1.0")
    assert not _unit_active("snap.lxd.daemon.service")


@pytest.mark.parametrize("failure", ["stop", "active", "not-loaded", "status"])
def test_cleanup_refuses_to_change_settings_without_confirmed_lxd_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    dropin = tmp_path / "50-microcloud-cpu-pool.conf"
    dropin.write_text("test-owned drop-in")
    commands: list[tuple[str, ...]] = []

    def run(*command: str, timeout: int = 120) -> str:
        commands.append(command)
        if command[:2] == ("lxc", "list"):
            return "[]"
        if command == ("snap", "stop", "lxd"):
            if failure == "stop":
                raise subprocess.CalledProcessError(1, command)
            return ""
        if command == (
            "systemctl",
            "show",
            "--property=LoadState,ActiveState",
            "snap.lxd.daemon.service",
        ):
            if failure == "status":
                raise subprocess.CalledProcessError(1, command)
            if failure == "active":
                return "LoadState=loaded\nActiveState=active"
            return "LoadState=not-found\nActiveState=inactive"
        raise AssertionError(f"Unexpected cleanup command: {command}")

    monkeypatch.setattr(cpu_pool, "_dropin_path", lambda group: dropin)
    monkeypatch.setattr(snap, "quota_groups", lambda: frozenset({"lxdcpu"}))
    monkeypatch.setattr(snap, "quota_group_matches", lambda group, name, cpus: True)
    monkeypatch.setitem(globals(), "_run", run)
    monkeypatch.setitem(globals(), "_lxd_cpu_pool", lambda: "2,3")
    monkeypatch.setitem(globals(), "_configured_lxd_cpu_pool", lambda: "2,3")
    monkeypatch.setitem(globals(), "_unit_active", lambda unit: True)

    with pytest.raises(AssertionError, match="Refusing unsafe live-test cleanup:"):
        _cleanup_lxd_cpu_test("test-owned drop-in", "2,3")

    assert dropin.read_text() == "test-owned drop-in"
    assert ("snap", "stop", "lxd") in commands
    assert not any(
        command[:2] in {("snap", "unset"), ("snap", "remove-quota")} for command in commands
    )


@pytest.mark.parametrize("current,accepted", [("4,5", True), ("6,7", False)])
def test_cleanup_accepts_only_known_maintenance_cpu_sets(tmp_path, monkeypatch, current, accepted):
    dropin = tmp_path / "dropin"
    dropin.write_text("test-owned drop-in")
    commands = []

    def run(*command, **kwargs):
        commands.append(command)
        if command[:2] == ("lxc", "list"):
            return "[]"
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(cpu_pool, "_dropin_path", lambda group: dropin)
    monkeypatch.setattr(snap, "quota_groups", lambda: frozenset({"lxdcpu"}))
    monkeypatch.setattr(snap, "quota_group_matches", lambda group, name, cpus: cpus == current)
    monkeypatch.setitem(globals(), "_run", run)
    monkeypatch.setitem(globals(), "_lxd_cpu_pool", lambda: current)
    monkeypatch.setitem(globals(), "_configured_lxd_cpu_pool", lambda: current)

    with pytest.raises(AssertionError, match="Refusing unsafe live-test cleanup"):
        _cleanup_lxd_cpu_test("test-owned drop-in", frozenset({"2,3", "4,5"}))
    assert (("snap", "stop", "lxd") in commands) is accepted
    assert dropin.read_text() == "test-owned drop-in"


def test_apply_and_verify_live_cpu_pool() -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()

    topology = cpu_planner.collect_host_topology(
        osd_devices=(),
        ovn_devices=(),
        reserved_cpus=frozenset(),
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    lxd_pool = next(pool for pool in plan.pools if pool.name == "lxd")
    cpu_set = ",".join(
        str(cpu_id) for _, cpu_ids in lxd_pool.cpu_ids_by_numa for cpu_id in cpu_ids
    )
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, lxd_pool.memory_nodes)))

    try:
        cpu_pool.apply(plan)
        try:
            _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)
        except subprocess.CalledProcessError as exc:
            raise AssertionError(f"LXD did not become ready: {exc.stderr.strip()}") from exc
        _run("snap", "set", "lxd", f"cpus={cpu_set}")
        _run("systemctl", "restart", "snap.lxd.daemon.service")
        _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)
        cpu_pool.verify(plan)
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, cpu_set)


def test_initial_cpu_setup_live(tmp_path, monkeypatch) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")

    try:
        cpu_pool.apply_initial_setup(plan)
        assert cpu_pool.verify_recorded_setup(frozenset({"lxd"}), (), ())
        profile = replace(
            _test_profile(topology),
            architecture={"x86_64": "amd64", "aarch64": "arm64"}.get(
                topology.architecture, topology.architecture
            ),
            validated_components=(frozenset({"lxd"}),),
        )
        monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (profile,))
        proposed = cpu_pool.replan(frozenset({"lxd"}), (), ())
        assert cpu_pool._pool_specs(proposed) == cpu_pool._pool_specs(plan)
        status_path = tmp_path / "status.json"
        cpu_pool.write_json_atomic(status_path, cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH))
        status = cpu_pool_monitor.read_status(cpu_pool._PLAN_PATH, status_path)
        assert status.state == "ok", status.errors
        cpu_pool_monitor.verify_status(cpu_pool._PLAN_PATH, status_path)
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


def test_replan_after_cpu_hotplug_live(tmp_path, monkeypatch) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _live_enabled("CPU_POOL_HOTPLUG_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    cpu_id = next((cpu for _, cpus in pool.cpu_ids_by_numa for cpu in cpus if cpu != 0), None)
    if cpu_id is None:
        pytest.skip("The test LXD pool has no CPU that can be offlined")
    online = Path(f"/sys/devices/system/cpu/cpu{cpu_id}/online")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    profile = replace(
        _test_profile(topology),
        architecture={"x86_64": "amd64", "aarch64": "arm64"}.get(
            topology.architecture, topology.architecture
        ),
        validated_components=(frozenset({"lxd"}),),
    )
    monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (profile,))

    try:
        cpu_pool.apply_initial_setup(plan)
        try:
            online.write_text("0")
            proposed = cpu_pool.replan(frozenset({"lxd"}), (), ())
            assert any(
                cpu_id in core.cpu_ids and "offline" in core.exclusions
                for core in proposed.excluded_cores
            )
            assert cpu_pool._pool_specs(proposed) != cpu_pool._pool_specs(plan)
            assert _configured_lxd_cpu_pool() == _lxd_cpu_set(plan)
        finally:
            online.write_text("1")
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


@pytest.mark.parametrize("interrupt_completion", [False, True])
def test_apply_and_complete_maintenance_live(tmp_path, monkeypatch, interrupt_completion) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _live_enabled("CPU_POOL_MAINTENANCE_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    profile = replace(
        _test_profile(topology),
        architecture={"x86_64": "amd64", "aarch64": "arm64"}.get(
            topology.architecture, topology.architecture
        ),
        validated_components=(frozenset({"lxd"}),),
    )
    monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (profile,))
    plan = _allocate_cpu_pools(topology, profile, _requirements(profile, frozenset({"lxd"})))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    proposed_dropins = []
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    guard_dir_existed = cpu_pool._lxd_socket_guard()[0].parent.exists()
    socket_before = cpu_pool._lxd_socket_state()
    assert socket_before == ("enabled", "active")

    expected_cpu_sets = {_lxd_cpu_set(plan)}
    maintenance_started = False
    try:
        cpu_pool.apply_initial_setup(plan)
        changed_profile = replace(
            profile,
            groups=tuple(
                replace(requirement, percent=25) if requirement.name == "lxd" else requirement
                for requirement in profile.groups
            ),
        )
        monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (changed_profile,))
        proposed = cpu_pool.replan(frozenset({"lxd"}), (), ())
        assert cpu_pool._pool_specs(proposed) != cpu_pool._pool_specs(plan)
        expected_cpu_sets.add(_lxd_cpu_set(proposed))
        proposed_pool = next(pool for pool in proposed.pools if pool.name == "lxd")
        proposed_dropins.append(
            cpu_pool._dropin_contents(",".join(map(str, proposed_pool.memory_nodes)))
        )

        original_set_quotas = cpu_pool._set_maintenance_quotas

        def set_quotas_with_client(specs):
            _assert_lxd_socket_inhibited()
            original_set_quotas(specs)
            _assert_lxd_socket_inhibited()

        maintenance_started = True
        with monkeypatch.context() as patch:
            patch.setattr(cpu_pool, "_set_maintenance_quotas", set_quotas_with_client)
            pending = cpu_pool.apply_maintenance(frozenset({"lxd"}), (), ())
        assert pending.profile_name == changed_profile.name
        assert json.loads(cpu_pool._PLAN_PATH.read_text())["setup_state"] == "maintenance"
        assert not _unit_active("snap.lxd.daemon.service")
        _assert_lxd_socket_stopped()
        assert not cpu_pool.complete_maintenance(frozenset({"lxd"}), (), ())
        assert not _unit_active("snap.lxd.daemon.service")
        with pytest.raises(cpu_pool.CPUPoolError, match="not recorded as verified"):
            cpu_pool.verify_existing_setup()

        _run("systemctl", "start", "snap.lxd.daemon.unix.socket")
        _run("systemctl", "start", "snap.lxd.daemon.service")
        _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)
        if interrupt_completion:
            with monkeypatch.context() as patch:
                patch.setattr(
                    cpu_pool,
                    "_remove_maintenance",
                    lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
                )
                with pytest.raises(KeyboardInterrupt):
                    cpu_pool.complete_maintenance(frozenset({"lxd"}), (), ())
            assert json.loads(cpu_pool._PLAN_PATH.read_text())["setup_state"] == "verified"
            assert cpu_pool.maintenance_pending()
        assert cpu_pool.complete_maintenance(frozenset({"lxd"}), (), ())
        assert json.loads(cpu_pool._PLAN_PATH.read_text())["setup_state"] == "verified"
        assert not cpu_pool.maintenance_pending()
        assert cpu_pool._lxd_socket_state() == socket_before
        assert cpu_pool.verify_recorded_setup(frozenset({"lxd"}), (), ())
        assert cpu_pool._local_lxd_query("/1.0")
    finally:
        if maintenance_started:
            _cleanup_lxd_maintenance(guard_dir_existed)
        _cleanup_lxd_cpu_test(expected_dropin, frozenset(expected_cpu_sets), *proposed_dropins)


@pytest.mark.parametrize("failure", ["partial", "interrupted", "guard-release"])
def test_maintenance_recovers_after_partial_apply_live(tmp_path, monkeypatch, failure) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _live_enabled("CPU_POOL_MAINTENANCE_LIVE")
    _preflight_lxd_cpu_test()
    components = frozenset({"lxd"})
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    profile = replace(
        _test_profile(topology),
        architecture={"x86_64": "amd64", "aarch64": "arm64"}.get(
            topology.architecture, topology.architecture
        ),
        validated_components=(components,),
    )
    monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (profile,))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    guard_dir_existed = cpu_pool._lxd_socket_guard()[0].parent.exists()
    plan = _allocate_cpu_pools(topology, profile, _requirements(profile, components))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    proposed_dropins = []
    expected_cpu_sets = {_lxd_cpu_set(plan)}
    set_quotas = cpu_pool._set_maintenance_quotas
    maintenance_started = False

    def fail_after_quota(specs):
        set_quotas(specs)
        if failure == "interrupted":
            os.kill(os.getpid(), signal.SIGKILL)
        raise cpu_pool.CPUPoolError("injected partial maintenance failure")

    try:
        cpu_pool.apply_initial_setup(plan)
        changed_profile = replace(
            profile,
            groups=tuple(
                replace(requirement, percent=25) if requirement.name == "lxd" else requirement
                for requirement in profile.groups
            ),
        )
        monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (changed_profile,))
        proposed = cpu_pool.replan(components, (), ())
        assert cpu_pool._pool_specs(proposed) != cpu_pool._pool_specs(plan)
        expected_cpu_sets.add(_lxd_cpu_set(proposed))
        proposed_pool = next(pool for pool in proposed.pools if pool.name == "lxd")
        proposed_dropins.append(
            cpu_pool._dropin_contents(",".join(map(str, proposed_pool.memory_nodes)))
        )

        maintenance_started = True
        if failure == "partial":
            with monkeypatch.context() as patch:
                patch.setattr(cpu_pool, "_set_maintenance_quotas", fail_after_quota)
                with pytest.raises(cpu_pool.CPUPoolError, match="injected partial"):
                    cpu_pool.apply_maintenance(components, (), ())
        elif failure == "interrupted":
            pid = os.fork()
            if pid == 0:
                try:
                    cpu_pool._set_maintenance_quotas = fail_after_quota
                    cpu_pool.apply_maintenance(components, (), ())
                except BaseException:
                    traceback.print_exc()
                    os._exit(70)
                os._exit(71)
            _, status = os.waitpid(pid, 0)
            assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, status
        else:
            with monkeypatch.context() as patch:
                patch.setattr(
                    cpu_pool,
                    "_release_lxd_socket_guard",
                    lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
                )
                with pytest.raises(KeyboardInterrupt):
                    cpu_pool.apply_maintenance(components, (), ())

        assert cpu_pool.maintenance_pending()
        assert not _unit_active("snap.lxd.daemon.service")
        _assert_lxd_socket_inhibited()
        assert cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH)["state"] == "error"
        if failure == "guard-release":
            assert not cpu_pool.complete_maintenance(components, (), ())
        else:
            cpu_pool.apply_maintenance(components, (), ())
        assert cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH)["state"] == "error"
        _run("systemctl", "start", "snap.lxd.daemon.unix.socket")
        _run("systemctl", "start", "snap.lxd.daemon.service")
        _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)
        assert cpu_pool.complete_maintenance(components, (), ())
        assert cpu_pool.verify_recorded_setup(components, (), ())
        assert not cpu_pool.maintenance_pending()
    finally:
        if maintenance_started:
            _cleanup_lxd_maintenance(guard_dir_existed)
        _cleanup_lxd_cpu_test(expected_dropin, frozenset(expected_cpu_sets), *proposed_dropins)


def test_maintenance_refuses_changed_owned_control_live(tmp_path, monkeypatch) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _live_enabled("CPU_POOL_MAINTENANCE_LIVE")
    _preflight_lxd_cpu_test()
    components = frozenset({"lxd"})
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    profile = replace(
        _test_profile(topology),
        architecture={"x86_64": "amd64", "aarch64": "arm64"}.get(
            topology.architecture, topology.architecture
        ),
        validated_components=(components,),
    )
    monkeypatch.setattr(cpu_profiles, "_CPU_PROFILES", (profile,))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    plan = _allocate_cpu_pools(topology, profile, _requirements(profile, components))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    path = cpu_pool._dropin_path("lxdcpu")

    try:
        cpu_pool.apply_initial_setup(plan)
        original_option = _configured_lxd_cpu_pool()
        conflicting_contents = expected_dropin + "# external change\n"
        path.write_text(conflicting_contents)
        try:
            with pytest.raises(cpu_pool.CPUPoolError, match="ownership"):
                cpu_pool.apply_maintenance(components, (), ())
            assert path.read_text() == conflicting_contents
            assert _configured_lxd_cpu_pool() == original_option
            assert _unit_active("snap.lxd.daemon.service")
            assert not cpu_pool.maintenance_pending()
        finally:
            path.write_text(expected_dropin)
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


def test_initial_cpu_setup_rollback_live(tmp_path, monkeypatch) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")

    def fail_verification(plan):
        raise cpu_pool.CPUPoolError("injected verification failure")

    monkeypatch.setattr(cpu_pool, "verify", fail_verification)
    try:
        with pytest.raises(cpu_pool.CPUPoolError, match="injected verification failure") as error:
            cpu_pool.apply_initial_setup(plan)
        assert "recovery incomplete" not in str(error.value)
        assert not _configured_lxd_cpu_pool()
        assert not _lxd_cpu_pool()
        assert "lxdcpu" not in snap.quota_groups()
        assert not cpu_pool._dropin_path("lxdcpu").exists()
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


def test_initial_cpu_setup_retries_unresolved_quota_rollback_live(tmp_path, monkeypatch) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    create_quota = snap.create_cpu_set_quota
    pending_changes = snap.quota_changes_pending

    def fail_after_creation(*args):
        create_quota(*args)
        raise snap.QuotaCreationError("injected unresolved quota outcome")

    monkeypatch.setattr(snap, "create_cpu_set_quota", fail_after_creation)
    monkeypatch.setattr(snap, "quota_changes_pending", lambda: True)
    try:
        with pytest.raises(cpu_pool.CPUPoolError, match="recovery incomplete"):
            cpu_pool.apply_initial_setup(plan)
        assert "lxdcpu" in snap.quota_groups()
        assert cpu_pool._recovery_path().exists()
        monkeypatch.setattr(snap, "quota_changes_pending", pending_changes)
        cpu_pool.recover_initial_setup()
        assert "lxdcpu" not in snap.quota_groups()
        assert not cpu_pool._recovery_path().exists()
        assert not cpu_pool._dropin_path("lxdcpu").exists()
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


@pytest.mark.parametrize("interrupt", ["quota", "lxd-option", "irq", "recovery", "verified"])
def test_interrupted_initial_cpu_setup_live(tmp_path, monkeypatch, interrupt) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    if interrupt == "irq":
        _live_enabled("CPU_POOL_IRQ_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    device = os.environ.get("CPU_POOL_IRQ_DEVICE", "").strip()
    if interrupt == "irq":
        assert device, "Set CPU_POOL_IRQ_DEVICE to an IRQ-capable network interface"
        assert len(topology.constraints.online_nodes) == 1, "Requires a single NUMA node"
        topology = replace(
            topology,
            ovn_devices=(
                cpu_planner.Device(device, next(iter(topology.constraints.online_nodes))),
            ),
        )
    plan = _test_plan(topology, frozenset({"lxd"}))
    assignments = cpu_pool_irq._irq_inventory(plan).by_irq()
    original_irqs = {
        irq: cpu_pool_irq._read_irq_ids(
            cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list"), f"IRQ {irq} affinity"
        )
        for irq in assignments
    }
    if interrupt == "irq" and not any(
        original_irqs[irq]
        != cpu_pool._parse_ids(assignment.requested, f"IRQ {irq} planned affinity")
        for irq, assignment in assignments.items()
    ):
        pytest.skip("No IRQ requires an affinity change")
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    if interrupt == "irq":

        def collect_applied(plan):
            current = cpu_planner.collect_host_topology(
                osd_devices=(),
                ovn_devices=(),
                reserved_cpus=frozenset(),
                owned_cgroups=cpu_pool._owned_cgroups(plan),
            )
            return replace(current, ovn_devices=topology.ovn_devices)

        monkeypatch.setattr(cpu_pool, "_collect_applied_topology", collect_applied)

    try:
        pid = os.fork()
        if pid == 0:
            try:

                def terminate():
                    os.kill(os.getpid(), signal.SIGKILL)

                if interrupt == "quota":
                    real_create = snap.create_cpu_set_quota

                    def create_then_interrupt(*args):
                        real_create(*args)
                        terminate()

                    snap.create_cpu_set_quota = create_then_interrupt
                elif interrupt in ("lxd-option", "recovery"):
                    real_run = cpu_pool._run

                    def set_then_interrupt(command, **kwargs):
                        result = real_run(command, **kwargs)
                        if command[:3] == ["snap", "set", "lxd"]:
                            terminate()
                        return result

                    cpu_pool._run = set_then_interrupt
                elif interrupt == "irq":
                    real_write = cpu_pool_irq._write_irq_affinity

                    def write_then_interrupt(irq, affinity):
                        real_write(irq, affinity)
                        terminate()

                    cpu_pool_irq._write_irq_affinity = write_then_interrupt
                else:
                    real_write_json = cpu_pool.write_json_atomic

                    def persist_then_interrupt(path, data, **kwargs):
                        real_write_json(path, data, **kwargs)
                        if path == cpu_pool._PLAN_PATH:
                            terminate()

                    cpu_pool.write_json_atomic = persist_then_interrupt
                cpu_pool.apply_initial_setup(plan)
            except BaseException:
                traceback.print_exc()
                os._exit(70)
            os._exit(71)

        _, status = os.waitpid(pid, 0)
        assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, status
        assert cpu_pool._journal_path().exists()
        if interrupt == "recovery":
            pid = os.fork()
            if pid == 0:
                try:
                    real_run = cpu_pool._run

                    def remove_then_interrupt(command, **kwargs):
                        result = real_run(command, **kwargs)
                        if command[:2] == ["snap", "remove-quota"]:
                            os.kill(os.getpid(), signal.SIGKILL)
                        return result

                    cpu_pool._run = remove_then_interrupt
                    cpu_pool.recover_initial_setup()
                except BaseException:
                    traceback.print_exc()
                    os._exit(70)
                os._exit(71)
            _, status = os.waitpid(pid, 0)
            assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, status
            assert cpu_pool._journal_path().exists()
        cpu_pool.recover_initial_setup()
        assert not cpu_pool._journal_path().exists()
        if interrupt == "verified":
            assert cpu_pool.verify_recorded_setup(frozenset({"lxd"}), (), ())
        else:
            assert not cpu_pool._PLAN_PATH.exists()
            assert not _configured_lxd_cpu_pool()
            assert not _lxd_cpu_pool()
            assert "lxdcpu" not in snap.quota_groups()
            for irq, original in original_irqs.items():
                path = cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list")
                assert cpu_pool_irq._read_irq_ids(path, str(path)) == original
        cpu_pool.recover_initial_setup()
    finally:
        try:
            if cpu_pool._journal_path().exists():
                cpu_pool.recover_initial_setup()
        finally:
            _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


@pytest.mark.parametrize("case", ["success", "unsteerable", "rollback"])
def test_initial_cpu_setup_checks_live_irq_affinity(tmp_path, monkeypatch, case) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _live_enabled("CPU_POOL_IRQ_LIVE")
    _preflight_lxd_cpu_test()
    device = os.environ.get("CPU_POOL_IRQ_DEVICE", "").strip()
    assert device, "Set CPU_POOL_IRQ_DEVICE to an IRQ-capable network interface"
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    nodes = topology.constraints.online_nodes
    assert len(nodes) == 1, "This test requires a single NUMA node"
    topology = replace(topology, ovn_devices=(cpu_planner.Device(device, next(iter(nodes))),))
    plan = _test_plan(topology, frozenset({"lxd"}))
    assignments = {
        assignment.irq: assignment.requested
        for assignment in cpu_pool_irq._irq_inventory(plan).assignments
    }
    if not assignments:
        pytest.skip("No IRQs were found for the configured device")
    if case == "unsteerable":
        rejected_irq = next(
            (
                irq
                for irq, requested in assignments.items()
                if cpu_pool_irq._read_irq_ids(
                    cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list"),
                    f"IRQ {irq} affinity",
                )
                != cpu_pool._parse_ids(requested, f"IRQ {irq} planned affinity")
            ),
            None,
        )
        if rejected_irq is None:
            pytest.skip("No IRQ requires an affinity change")
        write_affinity = cpu_pool_irq._write_irq_affinity

        def reject_one_affinity(irq, affinity):
            if irq == rejected_irq:
                raise cpu_pool.CPUPoolError("Injected unsteerable IRQ") from OSError(
                    errno.EINVAL, "injected rejection"
                )
            write_affinity(irq, affinity)

        monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", reject_one_affinity)
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    apply_irq_policy = cpu_pool.apply_irq_policy
    states = []

    def apply_irqs(plan):
        state = apply_irq_policy(plan)
        states.append(state)
        return state

    def collect_applied(plan):
        collected = cpu_planner.collect_host_topology(
            osd_devices=(),
            ovn_devices=(),
            reserved_cpus=frozenset(),
            owned_cgroups=cpu_pool._owned_cgroups(plan),
        )
        return replace(
            collected,
            ovn_devices=topology.ovn_devices,
            architecture="changed" if case == "rollback" else collected.architecture,
        )

    monkeypatch.setattr(cpu_pool, "_collect_applied_topology", collect_applied)
    monkeypatch.setattr(cpu_pool, "apply_irq_policy", apply_irqs)
    try:
        if case == "rollback":
            with pytest.raises(
                cpu_pool.CPUPoolError, match="topology or constraints changed"
            ) as e:
                cpu_pool.apply_initial_setup(plan)
            assert "recovery incomplete" not in str(e.value)
            for mask in states[0].masks:
                path = cpu_pool_irq._irq_affinity_path(mask.irq, "smp_affinity_list")
                assert cpu_pool_irq._read_irq_ids(path, str(path)) == cpu_pool._parse_ids(
                    mask.previous, f"IRQ {mask.irq} previous affinity"
                )
        else:
            cpu_pool.apply_initial_setup(plan)
            assert cpu_pool.verify_recorded_setup(frozenset({"lxd"}), (), (device,))
            if case == "unsteerable":
                assert any(
                    mask.irq == rejected_irq and not mask.applied for mask in states[0].masks
                )
                record = cpu_pool_monitor.check_once(cpu_pool._PLAN_PATH)
                assert record["state"] == "ok", record
                assert any(
                    f"IRQ {rejected_irq} cannot be steered" in warning
                    for warning in record["warnings"]
                )
    finally:
        try:
            if states:
                cpu_pool_irq.restore_irq_policy(plan, states[0])
        finally:
            _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


@pytest.mark.parametrize("failure", ["quota-watch", "topology"])
def test_initial_cpu_setup_changed_state_rollback_live(tmp_path, monkeypatch, failure) -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()
    topology = cpu_planner.collect_host_topology(
        osd_devices=(), ovn_devices=(), reserved_cpus=frozenset()
    )
    plan = _test_plan(topology, frozenset({"lxd"}))
    pool = next(pool for pool in plan.pools if pool.name == "lxd")
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, pool.memory_nodes)))
    monkeypatch.setattr(cpu_pool, "_PLAN_PATH", tmp_path / "plan.json")
    if failure == "quota-watch":
        real_run = snap._run

        def fail_watch(command):
            if command[:2] == ["snap", "watch"]:
                real_run(command)
                raise snap.SnapError("injected watch failure")
            return real_run(command)

        monkeypatch.setattr(snap, "_run", fail_watch)
        expected = "injected watch failure"
    else:
        real_collect = cpu_pool._collect_applied_topology
        monkeypatch.setattr(
            cpu_pool,
            "_collect_applied_topology",
            lambda plan: replace(real_collect(plan), architecture="changed"),
        )
        expected = "topology or constraints changed"
    try:
        with pytest.raises(cpu_pool.CPUPoolError, match=expected) as error:
            cpu_pool.apply_initial_setup(plan)
        assert "recovery incomplete" not in str(error.value)
        assert not cpu_pool._PLAN_PATH.exists()
        assert not _configured_lxd_cpu_pool()
        assert not _lxd_cpu_pool()
        assert "lxdcpu" not in snap.quota_groups()
        assert not cpu_pool._dropin_path("lxdcpu").exists()
    finally:
        _cleanup_lxd_cpu_test(expected_dropin, _lxd_cpu_set(plan))


@pytest.mark.parametrize("with_microovn", [False, True])
@pytest.mark.parametrize("reject_one", [False, True])
def test_apply_verify_and_restore_live_irq_policy(
    tmp_path, monkeypatch, with_microovn, reject_one
) -> None:
    _live_enabled("CPU_POOL_IRQ_LIVE")
    assert os.geteuid() == 0, "Run this live test as root"
    device = os.environ.get("CPU_POOL_IRQ_DEVICE", "").strip()
    assert device, "Set CPU_POOL_IRQ_DEVICE to an IRQ-capable network interface"

    device_node = os.environ.get("CPU_POOL_IRQ_DEVICE_NODE")
    if device_node is None:
        topology = cpu_planner.collect_host_topology(
            osd_devices=(),
            ovn_devices=(device,),
            reserved_cpus=frozenset(),
        )
    else:
        topology = cpu_planner.collect_host_topology(
            osd_devices=(),
            ovn_devices=(),
            reserved_cpus=frozenset(),
        )
        online_nodes = topology.constraints.online_nodes
        assert len(online_nodes) == 1, (
            "CPU_POOL_IRQ_DEVICE_NODE is only allowed on a single-NUMA-node host"
        )
        assert device_node.isdecimal(), "CPU_POOL_IRQ_DEVICE_NODE must be a NUMA node ID"
        node = int(device_node)
        assert node in online_nodes, f"NUMA node {node} is not online"
        topology = replace(topology, ovn_devices=(cpu_planner.Device(device, node),))

    components = {"lxd"}
    if with_microovn:
        components.add("microovn")
    plan = _test_plan(topology, frozenset(components))

    device_irqs = cpu_pool_irq._device_irqs(topology.ovn_devices[0], block=False)
    if not device_irqs:
        pytest.skip("No IRQs were found for the configured device")
    inventory = cpu_pool_irq._irq_inventory(plan)
    original_affinities = {
        assignment.irq: cpu_pool_irq._read_irq_ids(
            cpu_pool_irq._irq_affinity_path(assignment.irq, "smp_affinity_list"),
            f"IRQ {assignment.irq} affinity",
        )
        for assignment in inventory.assignments
    }
    default_affinity = cpu_pool_irq._read_default_irq_affinity()
    custom_affinities = {
        assignment.irq
        for assignment in inventory.assignments
        if original_affinities[assignment.irq]
        not in (
            default_affinity,
            cpu_pool._parse_ids(assignment.requested, f"IRQ {assignment.irq} planned affinity"),
        )
    }
    if custom_affinities:
        with pytest.raises(cpu_pool.CPUPoolError, match="custom affinity with no known owner"):
            cpu_pool_irq.apply_irq_policy(plan)
        assert all(
            cpu_pool_irq._read_irq_ids(
                cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list"),
                f"IRQ {irq} affinity after conflict",
            )
            == affinity
            for irq, affinity in original_affinities.items()
        ), "Refusing custom affinity changed one or more IRQ masks"
        pytest.skip(
            "Verified that custom IRQ affinities are preserved; no safe IRQs remain to steer"
        )

    rejected_irq = None
    if reject_one:
        for assignment in inventory.assignments:
            irq = assignment.irq
            current = cpu_pool_irq._read_irq_ids(
                cpu_pool_irq._irq_affinity_path(irq, "smp_affinity_list"), f"IRQ {irq} affinity"
            )
            if current != cpu_pool._parse_ids(assignment.requested, f"IRQ {irq} planned affinity"):
                rejected_irq = irq
                break
        if rejected_irq is None:
            pytest.skip("No IRQ requires an affinity change")
        write_affinity = cpu_pool_irq._write_irq_affinity

        def reject_one_affinity(irq, affinity):
            if irq == rejected_irq:
                raise cpu_pool.CPUPoolError("Injected unsteerable IRQ") from OSError(
                    errno.EINVAL, "injected rejection"
                )
            write_affinity(irq, affinity)

        monkeypatch.setattr(cpu_pool_irq, "_write_irq_affinity", reject_one_affinity)
    state = cpu_pool_irq.apply_irq_policy(plan)

    try:
        assert {mask.irq for mask in state.masks} == set(device_irqs)
        if rejected_irq is None:
            assert not state.limitations, state.limitations
            assert all(mask.applied for mask in state.masks), "An IRQ affinity was not applied"
        else:
            assert any(mask.irq == rejected_irq and not mask.applied for mask in state.masks)
        verified = cpu_pool_irq.verify_irq_policy(plan, state)
        assert all(
            "migration may be pending" in limitation or "cannot be steered" in limitation
            for limitation in verified.limitations
        ), f"IRQ verification reported an unexpected limitation: {verified.limitations}"
        plan_path = tmp_path / "monitor-plan.json"
        cpu_pool_state.write_monitor_plan(plan, plan_path, state)
        monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
        monkeypatch.setattr(cpu_pool, "_collect_applied_topology", lambda _: plan.topology)
        record = cpu_pool_monitor.check_once(plan_path)
        assert record["state"] == "ok", record
        if rejected_irq is not None:
            assert any(
                f"IRQ {rejected_irq} cannot be steered" in warning
                for warning in record["warnings"]
            )
        print(f"Live IRQ monitor warnings: {record.get('warnings', [])}")
    finally:
        cpu_pool_irq.restore_irq_policy(plan, state)

    for mask in state.masks:
        restored = cpu_pool_irq._read_irq_ids(
            cpu_pool_irq._irq_affinity_path(mask.irq, "smp_affinity_list"),
            f"IRQ {mask.irq} affinity after restore",
        )
        previous = cpu_pool._parse_ids(mask.previous, f"previous IRQ {mask.irq} affinity")
        assert restored == previous, f"IRQ {mask.irq} affinity was not restored"
