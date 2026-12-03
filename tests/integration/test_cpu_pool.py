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

The CPU test requires the LXD snap with implemented host-cpu-pools spec, an empty ``cpus`` snap option, no
LXD instances, and no existing ``lxdcpu`` quota group or managed drop-in.
The IRQ test requires an IRQ-capable device and no active IRQ manager. On a
single-NUMA-node host where sysfs reports unknown device locality, set
``CPU_POOL_IRQ_DEVICE_NODE`` to that host's sole online node. Opt-ins accept
only ``0`` or ``1``; other values fail explicitly.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import cpu_planner
import cpu_pool
import cpu_pool_monitor
import snap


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
    assert systemd_version >= 261, "Requires systemd 261 or newer for root CPU partitions"
    assert snap.is_installed("lxd"), "Requires the LXD snap"
    assert _run("systemctl", "is-active", "snap.lxd.daemon.service") == "active", (
        "LXD must be active before the test"
    )
    instances = json.loads(_run("lxc", "list", "--format", "json"))
    assert isinstance(instances, list), "LXD returned an invalid instance list"
    assert not instances, "Refusing to restart LXD while instances exist"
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


def _unit_active(unit: str) -> bool:
    result = subprocess.run(
        ["systemctl", "is-active", unit],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode == 0 and result.stdout.strip() == "active"


def _cleanup_lxd_cpu_test(expected_dropin: str) -> None:
    errors: list[str] = []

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

    if _unit_active("snap.lxd.daemon.service"):
        attempt("stop LXD", lambda: _run("snap", "stop", "lxd"))

    if _unit_active("snap.lxd.cpu-pool.scope"):
        attempt(
            "stop LXD CPU pool scope",
            lambda: _run("systemctl", "stop", "snap.lxd.cpu-pool.scope"),
        )

    def unset_cpu_pool() -> None:
        if _configured_lxd_cpu_pool():
            _run("snap", "unset", "lxd", "cpus")

    attempt("restore LXD snap configuration", unset_cpu_pool)

    def remove_quota() -> None:
        if "lxdcpu" in snap.quota_groups():
            _run("snap", "remove-quota", "lxdcpu")

    attempt("remove lxdcpu quota group", remove_quota)

    dropin = cpu_pool._dropin_path("lxdcpu")
    if dropin.exists():
        try:
            if dropin.read_text() != expected_dropin:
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


def test_apply_and_verify_live_cpu_pool() -> None:
    _live_enabled("CPU_POOL_APPLY_LIVE")
    _preflight_lxd_cpu_test()

    topology = cpu_planner.collect_host_topology(
        osd_devices=(),
        ovn_devices=(),
        reserved_cpus=frozenset(),
    )
    plan = cpu_planner.allocate_cpu_pools(
        topology,
        _test_profile(topology),
        components=frozenset({"lxd"}),
    )
    lxd_pool = next(pool for pool in plan.pools if pool.name == "lxd")
    cpu_set = ",".join(
        str(cpu_id) for _, cpu_ids in lxd_pool.cpu_ids_by_numa for cpu_id in cpu_ids
    )
    expected_dropin = cpu_pool._dropin_contents(",".join(map(str, lxd_pool.memory_nodes)))

    try:
        cpu_pool.apply(plan)
        _run("snap", "set", "lxd", f"cpus={cpu_set}")
        _run("systemctl", "restart", "snap.lxd.daemon.service")
        _run("/snap/bin/lxd", "waitready", "--timeout=120", timeout=150)
        cpu_pool.verify(plan)
    finally:
        _cleanup_lxd_cpu_test(expected_dropin)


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
    plan = cpu_planner.allocate_cpu_pools(
        topology, _test_profile(topology), components=frozenset(components)
    )

    device_irqs = cpu_pool._device_irqs(topology.ovn_devices[0], block=False)
    if not device_irqs:
        pytest.skip("No IRQs were found for the configured device")
    rejected_irq = None
    if reject_one:
        assignments, _ = cpu_pool._irq_assignments(plan)
        for irq, requested in assignments.items():
            current = cpu_pool._read_irq_ids(
                cpu_pool._irq_affinity_path(irq, "smp_affinity_list"), f"IRQ {irq} affinity"
            )
            if current != cpu_pool._parse_ids(requested, f"IRQ {irq} planned affinity"):
                rejected_irq = irq
                break
        if rejected_irq is None:
            pytest.skip("No IRQ requires an affinity change")
        write_affinity = cpu_pool._write_irq_affinity

        def reject_one_affinity(irq, affinity):
            if irq == rejected_irq:
                raise cpu_pool.CPUPoolError("Injected unsteerable IRQ") from OSError(
                    errno.EINVAL, "injected rejection"
                )
            write_affinity(irq, affinity)

        monkeypatch.setattr(cpu_pool, "_write_irq_affinity", reject_one_affinity)
    state = cpu_pool.apply_irq_policy(plan)

    try:
        assert {mask.irq for mask in state.masks} == set(device_irqs)
        if rejected_irq is None:
            assert not state.limitations, state.limitations
            assert all(mask.applied for mask in state.masks), "An IRQ affinity was not applied"
        else:
            assert any(mask.irq == rejected_irq and not mask.applied for mask in state.masks)
        verified = cpu_pool.verify_irq_policy(plan, state)
        assert all(
            "migration may be pending" in limitation or "cannot be steered" in limitation
            for limitation in verified.limitations
        ), f"IRQ verification reported an unexpected limitation: {verified.limitations}"
        plan_path = tmp_path / "monitor-plan.json"
        cpu_pool.write_monitor_plan(plan, plan_path, state)
        monkeypatch.setattr(cpu_pool, "verify", lambda plan: None)
        record = cpu_pool_monitor.check_once(plan_path)
        assert record["state"] == "ok", record
        if rejected_irq is not None:
            assert any(
                f"IRQ {rejected_irq} cannot be steered" in warning
                for warning in record["warnings"]
            )
        print(f"Live IRQ monitor warnings: {record.get('warnings', [])}")
    finally:
        cpu_pool.restore_irq_policy(state)

    for mask in state.masks:
        restored = cpu_pool._read_irq_ids(
            cpu_pool._irq_affinity_path(mask.irq, "smp_affinity_list"),
            f"IRQ {mask.irq} affinity after restore",
        )
        previous = cpu_pool._parse_ids(mask.previous, f"previous IRQ {mask.irq} affinity")
        assert restored == previous, f"IRQ {mask.irq} affinity was not restored"
