# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for microcloud charm."""

import json

# Stub out the cos_agent library so we don't need the full charm SDK installed
# during unit tests — the library is tested separately.
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import ops
import pytest

_cos_agent_stub = ModuleType("charms.grafana_agent.v0.cos_agent")


def _charm_stub():
    """Return a MicroCloudCharm stub that reconciles and reports problems as the charm does."""
    from charm import MicroCloudCharm

    stub = MagicMock(spec=MicroCloudCharm)
    stub.config = {}
    stub._snap_files.return_value = {}
    stub._dpus = MagicMock()
    stub._dpus.relations.return_value = []
    stub._ovn_access = MagicMock()
    stub._ovn_access.before_formation.return_value = None
    stub._ovn_access.reconcile.return_value = None
    stub._check_microceph_mode.return_value = None
    stub._is_microceph_member.return_value = True
    stub._stored.transient_since = 0.0
    stub._stored.dpu_agent_address = ""
    stub._reconcile_dpu_agent_address.return_value = None
    stub._reconcile_unit.side_effect = lambda: MicroCloudCharm._reconcile_unit(stub)
    stub._problem_status.side_effect = lambda problem: MicroCloudCharm._problem_status(
        stub, problem
    )
    return stub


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

import lxd_cluster
import session
from ceph_mgr import CephMgrPrometheus
from cluster_relation import ClusterRelation
from failure_domains import FailureDomains
from network import UnitNetwork
from problems import Transient


def _no_member_relations():
    relations = MagicMock(spec=ClusterRelation)
    relations.members_relations.return_value = []
    return relations


# ---------------------------------------------------------------------------
# ceph_mgr tests
# ---------------------------------------------------------------------------


class TestCephMgrPrometheus:
    def test_is_mgr_active_parses_snap_services(self):
        ceph = CephMgrPrometheus()
        active = MagicMock(
            returncode=0,
            stdout=(
                "Service              Startup  Current  Notes\n"
                "microceph.daemon     enabled  active   -\n"
                "microceph.mgr        enabled  active   -\n"
            ),
        )
        with patch("subprocess.run", return_value=active):
            assert ceph.is_mgr_active() is True

        inactive = MagicMock(returncode=0, stdout="microceph.mgr        enabled  inactive  -\n")
        with patch("subprocess.run", return_value=inactive):
            assert ceph.is_mgr_active() is False

    def test_ensure_enabled_inverts_perf_metrics_and_handles_rbd_pools(self):
        default = CephMgrPrometheus(port=9283)
        with patch.object(default, "is_mgr_active", return_value=True):
            with patch.object(default, "_ceph") as mock_ceph:
                default.ensure_enabled()
        args = [c.args for c in mock_ceph.call_args_list]
        assert ("config", "set", "mgr", "mgr/prometheus/exclude_perf_counters", "True") in args
        assert not any("mgr/prometheus/rbd_stats_pools" in a for a in args)

        custom = CephMgrPrometheus(
            port=9284, rbd_stats_pools="pool1,pool2", enable_perf_metrics=True
        )
        with patch.object(custom, "is_mgr_active", return_value=True):
            with patch.object(custom, "_ceph") as mock_ceph:
                custom.ensure_enabled()
        args = [c.args for c in mock_ceph.call_args_list]
        assert ("config", "set", "mgr", "mgr/prometheus/exclude_perf_counters", "False") in args
        assert (
            "config",
            "set",
            "mgr",
            "mgr/prometheus/rbd_stats_pools",
            "pool1,pool2",
        ) in args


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


# ---------------------------------------------------------------------------
# membership validation
# ---------------------------------------------------------------------------


class TestMembershipValidation:
    def test_consistent(self):
        from cluster import validate_membership

        assert validate_membership({"node1", "node2"}, {"node1", "node2"}) == []

    def test_member_without_juju_unit_blocks(self):
        from cluster import validate_membership

        problems = validate_membership({"node1"}, {"node1", "node2"})
        assert any("node2" in p and "not deployed as a Juju unit" in p for p in problems)

    def test_juju_unit_not_a_member_blocks(self):
        from cluster import validate_membership

        problems = validate_membership({"node1", "node3"}, {"node1"})
        assert any("node3" in p and "not a MicroCloud member" in p for p in problems)

    def test_known_units_may_be_members_without_being_expected(self):
        from cluster import validate_membership

        problems = validate_membership({"node0"}, {"node0", "arm0", "rogue"}, known={"arm0"})
        assert problems == ["MicroCloud member 'rogue' is not deployed as a Juju unit"]


# ---------------------------------------------------------------------------
# ClusterCoordinator
# ---------------------------------------------------------------------------


class TestClusterCoordinator:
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

    def test_peer_systems_round_trips_identity_fields(self):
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
                loopback_addresses={"fd00:3::/64": "fd00:3::1"},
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
                    "microcloud-loopback-addresses": '{"fd00:3::/64": "fd00:3::2"}',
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
                    loopback_addresses={"fd00:3::/64": "fd00:3::1"},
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
                    loopback_addresses={"fd00:3::/64": "fd00:3::2"},
                )
                in systems
            )
            assert set(coordinator.all_members()) == {("node0", "10.0.0.1"), ("node1", "10.0.0.2")}
        finally:
            harness.cleanup()

    def test_session_and_channels_round_trip_and_ignore_malformed_data(self):
        from cluster import ClusterCoordinator, JoinSession

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")

            opened = JoinSession(
                id="abc", address="10.0.0.1", systems=["node1", "node2"], deadline=123.0
            )
            coordinator.publish_session(opened)
            assert coordinator.session() == opened
            coordinator.publish_session(None)
            assert coordinator.session() is None

            coordinator.record_snap_channels({"microcloud": "3/stable", "microceph": ""})
            assert coordinator.snap_channels() == {"microcloud": "3/stable", "microceph": ""}

            harness.update_relation_data(
                rel_id, "test-charm", {"join-session": '{"id": 1}', "snap-channels": "[]"}
            )
            assert coordinator.session() is None
            assert coordinator.snap_channels() is None
        finally:
            harness.cleanup()

    def test_pending_systems_excludes_clustered_units_and_overrides_lagging_flags(self):
        """A unit that has just joined still publishes "false" until its next hook."""
        from cluster import ClusterCoordinator

        harness = self._harness()
        try:
            coordinator = ClusterCoordinator(harness.charm)
            rel_id = harness.add_relation("cluster", "test-charm")
            self._publish(harness, rel_id, "test-charm/1", "node1", "10.0.0.1", True)
            self._publish(harness, rel_id, "test-charm/2", "node2", "10.0.0.2", False)
            self._publish(harness, rel_id, "test-charm/3", "node3", "10.0.0.3", False)

            assert {s.name for s in coordinator.pending_systems()} == {"node2", "node3"}
            assert {s.name for s in coordinator.pending_systems({"node1", "node2"})} == {"node3"}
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


class TestUnreachablePeer:
    NETWORK = "fd00:3::/64"

    def _check(self, derived, systems, answers=True):
        import ipaddress

        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.service_addresses.return_value = {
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

    def test_each_peer_is_pinged_from_this_units_address_in_the_same_network(self):
        systems = [
            self._system("node0", {self.NETWORK: "fd00:3::1"}),
            self._system("node1", {self.NETWORK: "fd00:3::2"}),
            self._system("node2", {self.NETWORK: "fd00:3::3", "fd00:4::/64": "fd00:4::3"}),
        ]
        waiting, reachable = self._check({self.NETWORK: "fd00:3::1"}, systems)

        assert waiting is None
        assert [c.args for c in reachable.call_args_list] == [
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


# ---------------------------------------------------------------------------
# _storage_ceph_paths (OSD architecture allowlist) & _storage_problem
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
    def _check(self, *, ceph=(), microceph="tentacle/stable", error=None):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub.config = {"snap-channel-microceph": microceph, "ceph-cephfs": False}
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = (list(ceph), None)
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.lxd_cluster.own_name", return_value="member1"),
            patch("charm.snap.is_installed", return_value=bool(microceph)),
            patch("charm.storage_health.problems", return_value=[]) as problems,
        ):
            if error:
                problems.side_effect = error
            return MicroCloudCharm._storage_problem(stub), problems

    def test_ceph_disks_are_not_expected_without_microceph(self):
        problem, problems = self._check(ceph=["/dev/sdc"], microceph="")
        assert problem is None
        problems.assert_not_called()

    def test_storage_that_cannot_be_read_is_reported_as_transient(self):
        import storage_health

        problem, _ = self._check(
            ceph=["/dev/sdc"], error=storage_health.StorageHealthError("microceph is down")
        )
        assert problem == "Cannot check the storage of node1: microceph is down"
        assert isinstance(problem, Transient)


# ---------------------------------------------------------------------------
# Provisioned service addresses
# ---------------------------------------------------------------------------


class TestProvisionedServiceAddresses:
    def test_host_microovn_conflict_withdraws_readiness_before_formation(self):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub._coordinator = MagicMock()
        stub._relations = MagicMock()
        stub._sessions = MagicMock()
        stub._ovn_access.before_formation.return_value = "DPUs run OVN"
        with patch("charm.microcloud.is_initialized", return_value=False):
            MicroCloudCharm._reconcile(stub)

        assert stub.unit.status == ops.BlockedStatus("DPUs run OVN")
        stub._coordinator.publish_ready.assert_called_once_with(ready=False)
        stub._relations.publish_member.assert_called_once_with({}, ready=False)
        stub._sessions.stand_down.assert_called_once_with(None)
        stub._reconcile_orchestrator.assert_not_called()
        stub._reconcile_member.assert_not_called()

    def test_provisioned_addresses_pass_to_peers(self):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub._network = MagicMock(spec=UnitNetwork)
        stub._coordinator = MagicMock()
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.resolve_service_networks.return_value = None
        stub._network.service_addresses.return_value = {"fd00:101::/64": "fd00:101::cafe"}
        stub._network.bind_address.return_value = "fd00:101::cafe"
        stub._storage_ceph_paths.return_value = ([], None)
        stub._check_cluster_mode.return_value = "Awaiting cluster"
        with patch("charm.microcloud.is_initialized", return_value=False):
            MicroCloudCharm._reconcile(stub)
        published = stub._coordinator.publish_identity.call_args.kwargs
        assert published["loopback_addresses"] == {"fd00:101::/64": "fd00:101::cafe"}
        assert published["address"] == "fd00:101::cafe"


# ---------------------------------------------------------------------------
# Join sessions
# ---------------------------------------------------------------------------


class TestSession:
    """Starting and following join session workers."""

    @pytest.fixture(autouse=True)
    def _state_dir(self, tmp_path):
        with patch("session.STATE_DIR", tmp_path):
            yield tmp_path

    def test_start_hands_the_document_to_a_detached_worker(self, _state_dir):
        import subprocess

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
        passphrase = session.session_passphrase("secret", "abc")

        assert passphrase == session.session_passphrase("secret", "abc")
        assert passphrase != session.session_passphrase("secret", "abd")
        assert passphrase != session.session_passphrase("other", "abc")
        assert "secret" not in passphrase
        # One derived from the session ID alone could be guessed.
        assert session.session_passphrase("", "abc") == ""

    def test_result_matches_session_id_and_clears(self, _state_dir):
        assert session.result("abc") is None

        (_state_dir / "session.json").write_text(
            json.dumps({"id": "abc", "rc": 1, "output": "Error: boom\n"})
        )
        assert session.result("def") is None
        assert session.result("abc") == (1, "Error: boom\n")

        session.clear()
        assert session.result("abc") is None

    def test_is_running_only_matches_a_worker(self):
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


class TestSnapFiles:
    def test_an_attached_file_is_taken_and_an_empty_or_missing_one_is_not(self, tmp_path):
        from charm import MicroCloudCharm

        build = tmp_path / "lxd.snap"
        build.write_bytes(b"a build")
        placeholder = tmp_path / "microceph.snap"
        placeholder.write_bytes(b"")

        def fetch(name):
            if name == "lxd":
                return build
            if name == "microceph":
                return placeholder
            if name == "microovn":
                raise NameError(name)
            raise ops.ModelError(f"resource {name} not found")

        stub = _charm_stub()
        stub.model.resources.fetch.side_effect = fetch

        assert MicroCloudCharm._snap_files(stub) == {"lxd": build}


class TestGrowCharm:
    """Forming and growing the cluster through join sessions."""

    @staticmethod
    def _system(name, address, initialized=False):
        from cluster import PeerSystem

        return PeerSystem(name=name, address=address, initialized=initialized)

    def _stub(self, *, leader, systems=(), current=None):
        stub = _charm_stub()
        stub.unit.is_leader.return_value = leader
        stub.unit.name = "microcloud/0"
        stub.charm_dir = Path("/charm")
        stub.config = {"session-timeout": 300}
        stub._status_held = False
        stub._stored = SimpleNamespace(session_failures=0, transient_since=0.0)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.bind_address.return_value = "10.0.0.1"
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.resolve_service_networks.return_value = None
        stub._network.service_addresses.return_value = {}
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
        ensure_snaps.assert_called_once_with(cluster, {})

    def test_a_unit_installs_the_snap_files_attached_to_it(self):
        stub = self._stub(leader=False)
        cluster = {"lxd": "6/stable", "microceph": "", "microovn": "", "microcloud": "3/stable"}
        self._with_install_channels(stub, formed=True, recorded=cluster)
        stub._snap_files.return_value = {"lxd": Path("/resources/lxd.snap")}

        problem, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        ensure_snaps.assert_called_once_with(cluster, {"lxd": Path("/resources/lxd.snap")})

    def test_a_unit_waits_for_the_cluster_channels_to_be_recorded(self):
        stub = self._stub(leader=False)
        self._with_install_channels(stub, formed=True, recorded=None)

        problem, ensure_snaps = self._deploy(stub, initialized=False, pending=[])

        assert problem is None
        ensure_snaps.assert_not_called()
        assert stub.unit.status.message == "Waiting for the cluster's snap channels"
        stub._sessions.join.assert_not_called()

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

    def test_unreadable_membership_waits(self):
        """MicroCloud cannot answer while a member joins, so this needs no operator."""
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

        assert stub.unit.status == ops.WaitingStatus("Cannot read MicroCloud members: boom")
        stub._reconcile_deploy.assert_not_called()
        stub._reconcile_observe_only.assert_not_called()


class TestJoinSessions:
    """JoinSessions state machine in session.py."""

    @staticmethod
    def _system(name, address, initialized=False):
        from cluster import PeerSystem

        return PeerSystem(name=name, address=address, initialized=initialized)

    def _current(self, address="10.0.0.1", deadline=2000.0):
        from cluster import JoinSession

        return JoinSession(id="abc", address=address, systems=["node1"], deadline=deadline)

    def _joiner(self, systems=(), current=None):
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

    # ---- lead: opening and following a session ----

    def _leader(self, systems=(), current=None):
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

    def test_initiator_takes_wipe_and_encrypt_of_its_own_units_from_the_config(self):
        """What a unit published lags behind a config change until its next hook."""
        node1 = self._system("node1", "10.0.0.2")
        sessions = self._leader(systems=[node1])
        sessions._config = {"session-timeout": 300, "storage-wipe": True, "storage-encrypt": True}
        sessions._preseed_inputs = MagicMock(side_effect=lambda *args: args[2])

        _, start, _ = self._lead(sessions, initialized=True, pending=[node1])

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

    def test_session_in_progress_is_left_alone(self):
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

        problem, _, clear = self._lead(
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

    _REACHED_OUT = 'Searching for joining systems\nError: System "node1" hasn\'t reached out\n'

    def test_failed_session_is_retried_from_the_same_hook(self):
        """Nothing else wakes the leader once it has cleared its session."""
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


# ---------------------------------------------------------------------------
# LXD cluster & clustered reconciliation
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
    return lxd_cluster.Member(
        name=name, status=status, failure_domain=domain, architecture=arch, roles=list(roles)
    )


class TestLxdCluster:
    """LXD cluster members and their failure domains."""

    def test_set_failure_domain_writes_back_the_whole_member(self):
        """LXD empties any writable field left out, and refuses a member without groups."""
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
        member = {"groups": ["default"], "roles": ["database", "database-standby"]}
        with patch(
            "lxd_cluster.subprocess.run",
            side_effect=[MagicMock(stdout=json.dumps(member)), MagicMock(stdout="")],
        ) as run:
            lxd_cluster.set_failure_domain("node1", "zone-2")

        assert json.loads(run.call_args_list[1].args[0][5])["roles"] == ["database"]

    @pytest.mark.parametrize(
        ("method", "error", "unavailable"),
        [
            # LXD answers, but cannot reach its leader while a member joins.
            (
                "GET",
                "Error: Failed getting the address of the cluster leader: "
                "context deadline exceeded",
                True,
            ),
            (
                "GET",
                'Error: Get "http://unix.socket/1.0": dial unix '
                "/var/snap/lxd/common/lxd/unix.socket: connect: connection refused",
                True,
            ),
            ("PUT", "Error: denied", False),
        ],
    )
    def test_a_failed_query_is_classified_by_its_error(self, method, error, unavailable):
        import subprocess

        failure = subprocess.CalledProcessError(1, "lxc", stderr=error)
        with (
            patch("lxd_cluster.subprocess.run", side_effect=failure),
            pytest.raises(lxd_cluster.LXDClusterError) as raised,
        ):
            lxd_cluster._query("/1.0", method=method)
        assert isinstance(raised.value, lxd_cluster.LXDClusterUnavailableError) is unavailable

    def test_a_query_that_times_out_is_unavailable(self):
        import subprocess

        with (
            patch("lxd_cluster.subprocess.run", side_effect=subprocess.TimeoutExpired("lxc", 30)),
            pytest.raises(lxd_cluster.LXDClusterUnavailableError, match="timed out"),
        ):
            lxd_cluster.update_server_config({"core.proxy_http": ""})

    def test_render_table(self):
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


class TestClusteredReconcile:
    """Ordering and timing invariants once a unit has joined MicroCloud."""

    def _stub(self):
        stub = _charm_stub()
        stub._failure_domains = MagicMock(spec=FailureDomains)
        stub._failure_domains.reconcile.return_value = None
        stub._sessions = MagicMock()
        return stub

    def _reconcile(self, stub, *, initialized=True, lxd_clustered=True, session="open"):
        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.resolve_service_networks.return_value = None
        stub._network.service_addresses.return_value = {}
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._coordinator = MagicMock()
        stub._coordinator.session.return_value = session
        if session is None:
            stub._open_session.return_value = None
        stub._reconcile_deploy.return_value = None
        stub._reconcile_observe_only.return_value = None
        stub._cos_related.return_value = False
        stub._ensure_lxd_proxy.return_value = None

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

    @pytest.mark.parametrize("pending, session", [(["node2"], None), ([], "open")])
    def test_storage_is_not_checked_while_a_join_is_in_flight(self, pending, session):
        """MicroCloud adds the disks after the systems have joined."""
        stub = self._stub()
        stub._sessions.pending.return_value = pending

        self._reconcile(stub, session=session)

        stub._storage_problem.assert_not_called()

    @pytest.mark.parametrize("lxd_clustered", [True, False])
    def test_ovn_access_waits_for_lxd_to_cluster(self, lxd_clustered):
        stub = self._stub()

        self._reconcile(stub, lxd_clustered=lxd_clustered)

        assert stub._ovn_access.reconcile.called is lxd_clustered

    def test_dpu_reconcile_runs_before_ovn_access(self):
        stub = self._stub()
        order = []
        stub._reconcile_dpu_agent_address.side_effect = lambda: order.append("dpu_agent_address")
        stub._reconcile_dpus.side_effect = lambda: order.append("dpus")
        stub._ovn_access.reconcile.side_effect = lambda: order.append("ovn")

        self._reconcile(stub)

        assert order == ["dpu_agent_address", "dpus", "ovn"]

    def test_transient_ovn_wait_does_not_hide_blocking_problem(self):
        stub = self._stub()
        stub._failure_domains.reconcile.return_value = "failure domain error"
        stub._ovn_access.reconcile.return_value = Transient("waiting")

        self._reconcile(stub)

        assert stub.unit.status == ops.BlockedStatus("failure domain error")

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

    def test_await_lxd_join_waits_and_restarts_clock_while_a_session_is_open(self):
        """Otherwise a long session eats the grace and the next hook blocks for nothing."""
        from cluster import JoinSession

        opened = JoinSession(id="abc", address="10.0.0.1", systems=["node1"], deadline=2000.0)
        stub, problem = self._await_stub(since=1.0, session=opened, now=100000.0)

        assert problem is None
        assert stub.unit.status == ops.WaitingStatus("Waiting for LXD to join the cluster")
        assert stub._stored.lxd_join_since == 100000.0

    def test_await_lxd_join_starts_clock_and_waits_inside_the_grace(self):
        stub, problem = self._await_stub(since=0.0, now=1000.0)

        assert problem is None
        assert stub._stored.lxd_join_since == 1000.0
        assert stub.unit.status == ops.WaitingStatus("Waiting for LXD to join the cluster")

    def test_await_lxd_join_reports_a_bootstrap_that_stopped_part_way(self):
        """Growth cannot fix this: it needs the LXD that never arrived."""
        stub, problem = self._await_stub(since=1000.0, now=1000.0 + 421)

        assert problem is not None
        assert "MicroCloud is initialized but LXD has not joined after 421s" in problem
        assert "join-session.log" in problem
        stub._hold_status.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (lxd_cluster.LXDClusterUnavailableError, ops.WaitingStatus),
            (lxd_cluster.LXDClusterError, ops.BlockedStatus),
        ],
    )
    def test_unreadable_lxd_cluster(self, error, status):
        """A failed read waits for the next hook; any other failure blocks."""
        stub = self._stub()
        stub.unit.is_leader.return_value = False
        stub._status_held = False
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", None)
        stub._network.resolve_service_networks.return_value = None
        stub._network.service_addresses.return_value = {}
        stub._storage_local_path.return_value = ""
        stub._storage_ceph_paths.return_value = ([], None)
        stub._coordinator = MagicMock()
        stub._reconcile_observe_only.return_value = None
        with (
            patch("charm.microcloud.hostname", return_value="node1"),
            patch("charm.microcloud.is_initialized", return_value=True),
            patch("charm.lxd_cluster.is_clustered", side_effect=error("boom")),
        ):
            _reconcile_orchestrator(stub)

        assert stub.unit.status == status("Cannot read the LXD cluster: boom")
        stub._failure_domains.reconcile.assert_not_called()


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

        stub = _charm_stub()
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
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.ovn_uplink_interface.return_value = ("", "no uplink for node0")
        stub._check_cluster_mode.return_value = None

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
        stub._relations.publish_role.assert_called_once_with(True)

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
        from cluster_relation import OrchestratorFacts

        stub = _charm_stub()
        stub.unit.is_leader.return_value = False
        stub._hold_status.side_effect = lambda status: setattr(stub.unit, "status", status)
        stub._coordinator = MagicMock()
        stub._coordinator.cluster_mode.return_value = mode
        stub._coordinator.microceph_member.return_value = True
        stub._is_microceph_member.side_effect = lambda: MicroCloudCharm._is_microceph_member(stub)
        stub._sync_ceph_client.side_effect = lambda *args, **kwargs: (
            MicroCloudCharm._sync_ceph_client(stub, *args, **kwargs)
        )
        stub._network = MagicMock(spec=UnitNetwork)
        stub._relations = MagicMock(spec=ClusterRelation)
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

    def test_installs_the_orchestrator_channels_and_joins(self):
        stub = self._stub()

        problem, ensure_installed, install = self._reconcile(stub)

        assert problem is None
        ensure_installed.assert_called_once_with({"lxd": "6/stable", "microcloud": "3/stable"}, {})
        install.assert_not_called()
        stub._relations.publish_member.assert_any_call({}, ready=True)
        stub._sessions.join_member.assert_called_once()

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

    def test_refreshes_differing_snaps_and_blocks_while_they_still_differ(self):
        stub = self._stub()

        problem, _, install = self._reconcile(stub, versions={"lxd": "6.10", "microcloud": "3.2"})

        install.assert_called_once_with("lxd", "6/stable")
        assert (
            problem == "service versions differ from the orchestrator: lxd 6.10 (orchestrator 6.9)"
        )
        stub._relations.publish_member.assert_any_call({}, ready=False)
        stub._sessions.join_member.assert_not_called()

    def test_a_snap_from_an_attached_file_is_not_refreshed_when_its_version_differs(self):
        """The file is what the unit was told to run, so it blocks instead."""
        stub = self._stub()
        stub._snap_files.return_value = {"lxd": Path("/resources/lxd.snap")}

        problem, ensure_installed, install = self._reconcile(
            stub, versions={"lxd": "6.10", "microcloud": "3.2"}
        )

        ensure_installed.assert_called_once_with(
            {"lxd": "6/stable", "microcloud": "3/stable"}, {"lxd": Path("/resources/lxd.snap")}
        )
        install.assert_not_called()
        assert (
            problem == "service versions differ from the orchestrator: lxd 6.10 (orchestrator 6.9)"
        )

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

    def test_a_clustered_member_with_another_certificate_waits(self):
        """LXD reports itself clustered while a join is still writing its certificate."""
        from charm import MicroCloudCharm
        from cluster_relation import OrchestratorFacts

        stub = self._stub(facts=OrchestratorFacts(fingerprint="aaaa"))
        with (
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="bbbb"),
        ):
            problem = MicroCloudCharm._reconcile_member_clustered(stub)

        assert isinstance(problem, Transient)
        assert problem == (
            "LXD does not have this MicroCloud's certificate: "
            "still joining, or a member of another MicroCloud"
        )

    def test_non_microceph_member_syncs_ceph_client_and_joins_without_microceph(self):
        from ceph_client import CephClientConfig
        from cluster_relation import OrchestratorFacts

        ceph_cfg = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11]",
            ipv4=False,
            ipv6=True,
        )
        facts = OrchestratorFacts(
            snap_channels={
                "lxd": "6/stable",
                "microcloud": "3/stable",
                "microceph": "tentacle/stable",
            },
            service_versions={"lxd": "6.9", "microcloud": "3.2", "microceph": "20.2.1"},
            initialized=True,
            storage=["ceph", "cephfs"],
            ceph_client=ceph_cfg,
            ceph_secret_id="secret:ceph-1",
        )
        stub = self._stub(facts=facts)
        stub.config = {"snap-channel-microceph": ""}
        stub._coordinator.microceph_member.return_value = False
        stub._relations.ceph_keyring.return_value = "KEY=="

        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_files,
        ):
            problem, ensure_installed, _ = self._reconcile(stub)

        assert problem is None
        ensure_installed.assert_called_once_with({"lxd": "6/stable", "microcloud": "3/stable"}, {})
        sync_files.assert_called_once_with(ceph_cfg, "KEY==")
        stub._relations.publish_member.assert_any_call({}, ready=True)
        assert stub._sessions.join_member.call_args.kwargs["microceph_member"] is False

    def test_non_microceph_member_waits_for_ceph_client_config_when_ceph_pools_exist(self):
        from cluster_relation import OrchestratorFacts

        facts = OrchestratorFacts(
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable"},
            service_versions={"lxd": "6.9", "microceph": "20.2.1"},
            initialized=True,
            storage=["ceph"],
        )
        stub = self._stub(facts=facts)
        stub.config = {"snap-channel-microceph": ""}
        stub._coordinator.microceph_member.return_value = False

        with patch("charm.snap.is_installed", return_value=False):
            problem, _, _ = self._reconcile(stub, versions={"lxd": "6.9"})

        assert problem is None
        assert stub.unit.status == ops.WaitingStatus("Waiting for Ceph client configuration")
        stub._relations.publish_member.assert_any_call({}, ready=False)
        stub._sessions.join_member.assert_not_called()

    def test_non_microceph_member_skips_ceph_client_when_cluster_has_no_ceph_pools(self):
        from cluster_relation import OrchestratorFacts

        facts = OrchestratorFacts(
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable"},
            service_versions={"lxd": "6.9", "microceph": "20.2.1"},
            initialized=True,
            storage=[],
        )
        stub = self._stub(facts=facts)
        stub.config = {"snap-channel-microceph": ""}
        stub._coordinator.microceph_member.return_value = False

        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_files,
        ):
            problem, _, _ = self._reconcile(stub, versions={"lxd": "6.9"})

        assert problem is None
        sync_files.assert_not_called()
        stub._sessions.join_member.assert_called_once()

    @pytest.mark.parametrize(
        ("config", "system_patch", "microceph_installed", "expected"),
        [
            (
                {"snap-channel-microceph": ""},
                {"storage_ceph_paths": ["/dev/sdb"]},
                False,
                "ceph storage attached but MicroCeph is disabled on this application",
            ),
            (
                {"snap-channel-microceph": "", "ceph-internal-network": "fd00:3::/64"},
                {},
                False,
                "ceph-internal-network cannot be set when MicroCeph is disabled",
            ),
            (
                {"snap-channel-microceph": ""},
                {},
                True,
                "microceph snap is installed while snap-channel-microceph is empty; "
                "remove it before joining",
            ),
        ],
    )
    def test_non_microceph_member_guards(
        self, config, system_patch, microceph_installed, expected
    ):
        stub = self._stub()
        stub.config = config
        stub._coordinator.microceph_member.return_value = False
        system = {**self._SYSTEM, **system_patch}

        with patch("charm.snap.is_installed", return_value=microceph_installed):
            problem, ensure_installed, _ = self._reconcile(stub, system=system)

        assert problem == expected
        ensure_installed.assert_not_called()
        stub._sessions.join_member.assert_not_called()

    def test_clustered_non_microceph_member_syncs_monitor_updates_and_preserves_files_on_detach(
        self,
    ):
        from ceph_client import CephClientConfig
        from charm import MicroCloudCharm
        from cluster_relation import OrchestratorFacts

        ceph_cfg = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11],[fd2b:5d1a:7c93:400::12]",
            ipv4=False,
            ipv6=True,
        )
        stub = self._stub(
            facts=OrchestratorFacts(
                fingerprint="aaaa", ceph_client=ceph_cfg, ceph_secret_id="secret:ceph-1"
            )
        )
        stub.config = {"snap-channel-microceph": ""}
        stub._coordinator.microceph_member.return_value = False
        stub._relations.ceph_keyring.return_value = "KEY=="

        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_files,
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="aaaa"),
        ):
            assert MicroCloudCharm._reconcile_member_clustered(stub) is None

        sync_files.assert_called_once_with(ceph_cfg, "KEY==")

        # Removing the orchestrator relation leaves /etc/ceph untouched.
        stub._relations.facts.return_value = None
        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_detached,
        ):
            assert MicroCloudCharm._reconcile_member_clustered(stub) is None
        sync_detached.assert_not_called()

        # When cluster storage becomes local-only, stale Ceph files are not rewritten.
        stub._relations.facts.return_value = OrchestratorFacts(
            fingerprint="aaaa",
            storage=["local"],
            ceph_client=ceph_cfg,
            ceph_secret_id="secret:ceph-1",
        )
        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_local_only,
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="aaaa"),
        ):
            assert MicroCloudCharm._reconcile_member_clustered(stub) is None
        sync_local_only.assert_not_called()

    def test_secret_changed_event_triggers_reconcile_on_ceph_key_rotation(self):
        from charm import MicroCloudCharm

        harness = ops.testing.Harness(MicroCloudCharm)
        harness.begin()
        rel_id = harness.add_relation("orchestrator", "microcloud")
        secret_id = harness.add_user_secret({"keyring": "OLD-KEY=="})
        harness.grant_secret(secret_id, "microcloud")
        harness.update_relation_data(
            rel_id,
            "microcloud",
            {"orchestrator": "true", "ceph-client-secret-id": secret_id},
        )
        with patch.object(harness.charm, "_reconcile") as reconcile:
            harness.set_secret_content(secret_id, {"keyring": "NEW-KEY=="})

        reconcile.assert_called_once_with()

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


class TestMicroCephModePinning:
    def test_blocks_when_microceph_toggled_after_cluster_formed(self):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub.config = {"snap-channel-microceph": ""}
        stub.unit.is_leader.return_value = True
        stub._coordinator = MagicMock()
        stub._coordinator.microceph_member.return_value = True
        stub._coordinator.any_initialized.return_value = True

        problem = MicroCloudCharm._check_microceph_mode(stub, True)

        assert problem == (
            "snap-channel-microceph cannot change between enabled and disabled "
            "after the cluster formed"
        )
        stub._coordinator.record_microceph_member.assert_not_called()

    def test_upgraded_formed_cluster_pins_from_installed_snap(self):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub.config = {"snap-channel-microceph": ""}
        stub.unit.is_leader.return_value = True
        stub._coordinator = MagicMock()
        stub._coordinator.microceph_member.return_value = None
        stub._coordinator.any_initialized.return_value = True

        with patch("charm.snap.is_installed", return_value=True):
            assert MicroCloudCharm._check_microceph_mode(stub, True) is None

        stub._coordinator.record_microceph_member.assert_called_once_with(True)

    @pytest.mark.parametrize(
        ("installed", "member", "conf_exists", "expected"),
        [
            (True, True, False, "member"),
            (False, False, True, "client"),
            (False, False, False, "none"),
        ],
    )
    def test_microceph_mode_reporting(self, tmp_path, installed, member, conf_exists, expected):
        from charm import MicroCloudCharm

        if conf_exists:
            (tmp_path / "ceph.conf").write_text("[global]\n")
        stub = _charm_stub()
        stub._is_microceph_member.return_value = member
        with (
            patch("charm.snap.is_installed", return_value=installed),
            patch("charm.ceph_client.HOST_CEPH_DIR", tmp_path),
        ):
            assert MicroCloudCharm._microceph_mode(stub) == expected


class TestPublishToMembers:
    _CONFIGURED = {
        "lxd": "6/stable",
        "microceph": "tentacle/stable",
        "microovn": "",
        "microcloud": "3/stable",
    }

    def _stub(self, *, any_initialized=False, session=None):
        from charm import MicroCloudCharm

        stub = _charm_stub()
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
        stub._coordinator.grant_ceph_keyring.return_value = {7: "secret:ceph-1"}
        stub._relations = MagicMock(spec=ClusterRelation)
        stub._relations.members_relations.return_value = [_relation("arm")]
        stub._relations.published_storage.return_value = None
        return stub

    def _publish(
        self,
        stub,
        initialized,
        *,
        tracked=None,
        initialized_daemons=None,
        versions=None,
        clustered=True,
        held_back=False,
        storage=None,
        microceph_installed=True,
        ceph_client_result=None,
    ):
        from charm import MicroCloudCharm

        ceph_patch = (
            patch("charm.ceph_client.read_microceph_client", **ceph_client_result)
            if ceph_client_result is not None
            else patch("charm.ceph_client.read_microceph_client")
        )
        daemon_init = (
            (lambda name: name in initialized_daemons)
            if initialized_daemons is not None
            else (lambda name: True)
        )
        with (
            patch("charm.snap.tracked_channels", **(tracked or {"return_value": {}})),
            patch("charm.snap.is_daemon_initialized", side_effect=daemon_init),
            patch("charm.snap.is_installed", return_value=microceph_installed),
            patch(
                "charm.snap.service_versions",
                return_value=versions if versions is not None else {"lxd": "6.9"},
            ) as service_versions,
            patch("charm.lxd_cluster.is_clustered", return_value=clustered),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="abcd"),
            patch(
                "charm.lxd_cluster.storage_pool_kinds",
                return_value=storage if storage is not None else ["local"],
            ),
            ceph_patch as read_ceph,
        ):
            MicroCloudCharm._publish_to_members(stub, initialized, held_back=held_back)
        self.service_versions = service_versions
        self.read_ceph = read_ceph
        return stub._relations.publish_facts.call_args.kwargs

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

    def test_a_dpu_cluster_does_not_inherit_the_host_bird_snap(self):
        stub = self._stub()
        stub._dpus.relations.return_value = [object()]
        facts = self._publish(
            stub,
            True,
            tracked={"return_value": {"lxd": "6/stable", "microovn": "latest/edge"}},
        )

        assert facts["snap_channels"]["microovn"] == ""
        self.service_versions.assert_called_once_with(["lxd"])
        assert facts["storage"] == ["local"]

    def test_a_snap_the_cluster_does_not_run_gets_no_channel(self):
        tracked = {"lxd": "6/stable", "microcloud": "3/stable"}

        facts = self._publish(self._stub(), True, tracked={"return_value": tracked})

        assert facts["snap_channels"]["microceph"] == ""

    def test_a_bird_only_microovn_snap_gets_no_channel(self):
        """A MicroOVN snap installed for BIRD only (no daemon.yaml) is not published."""
        tracked = {
            "lxd": "6/stable",
            "microceph": "tentacle/stable",
            "microovn": "latest/edge",
            "microcloud": "latest/edge",
        }
        versions = {"lxd": "6.10", "microceph": "20.2.1", "microcloud": "4.0"}

        facts = self._publish(
            self._stub(),
            True,
            tracked={"return_value": tracked},
            initialized_daemons={"lxd", "microceph", "microcloud"},
            versions=versions,
        )

        assert facts["snap_channels"]["microovn"] == ""
        assert facts["service_versions"] == versions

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

    def test_a_partial_version_set_is_not_published(self):
        tracked = {"lxd": "6/stable", "microcloud": "3/stable"}

        facts = self._publish(self._stub(), True, tracked={"return_value": tracked})

        assert facts["service_versions"] is None

    def test_publishes_ceph_client_config_and_secret_when_ceph_pools_exist(self):
        from ceph_client import CephClientConfig

        config = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11]",
            ipv4=False,
            ipv6=True,
        )
        stub = self._stub()

        facts = self._publish(
            stub,
            True,
            storage=["ceph", "cephfs"],
            ceph_client_result={"return_value": (config, "KEY==")},
        )

        assert facts["ceph_client"] == config
        assert facts["ceph_secret_id"] == "secret:ceph-1"
        stub._coordinator.grant_ceph_keyring.assert_called_once()

    def test_refreshes_ceph_client_config_even_when_held_back(self):
        """A grow session that just ended may have added a new Ceph monitor."""
        from ceph_client import CephClientConfig

        config = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11],[fd2b:5d1a:7c93:400::12]",
            ipv4=False,
            ipv6=True,
        )

        facts = self._publish(
            self._stub(),
            True,
            held_back=True,
            storage=["ceph"],
            ceph_client_result={"return_value": (config, "KEY==")},
        )

        assert facts["ceph_client"] == config
        assert facts["ceph_secret_id"] == "secret:ceph-1"

    def test_skips_ceph_client_config_without_ceph_pools(self):
        facts = self._publish(self._stub(), True, storage=["local"])

        assert facts["ceph_client"] is None
        assert facts["ceph_secret_id"] is None
        assert facts["clear_ceph_client"] is True
        self.read_ceph.assert_not_called()

    def test_unreadable_ceph_client_config_leaves_published_values_intact(self):
        from ceph_client import CephClientError

        stub = self._stub()
        facts = self._publish(
            stub,
            True,
            storage=["ceph"],
            ceph_client_result={"side_effect": CephClientError("missing ceph.conf")},
        )

        assert facts["ceph_client"] is None
        assert facts["ceph_secret_id"] is None
        assert facts["clear_ceph_client"] is False
        stub._coordinator.grant_ceph_keyring.assert_not_called()

    def test_unknown_storage_leaves_published_ceph_client_values_intact(self):
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)
        facts = self._publish(self._stub(session=opened), True)

        assert facts["storage"] is None
        assert facts["ceph_client"] is None
        assert facts["ceph_secret_id"] is None
        assert facts["clear_ceph_client"] is False

    def test_ceph_client_relation_data_cleared_only_when_storage_has_no_ceph(self):
        """Full state transition against a real relation databag and member reconcile."""
        from ceph_client import CephClientConfig, CephClientError
        from charm import MicroCloudCharm
        from cluster_relation import OrchestratorFacts

        config = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11]",
            ipv4=False,
            ipv6=True,
        )
        meta = "name: microcloud\nprovides:\n  members:\n    interface: microcloud_cluster\n"
        harness = ops.testing.Harness(ops.CharmBase, meta=meta)
        harness.set_leader(True)
        harness.begin()
        rel_id = harness.add_relation("members", "arm")
        real_relations = ClusterRelation(harness.charm)
        relation = real_relations.members_relation(rel_id)

        stub = self._stub()
        stub._relations = real_relations
        stub._coordinator.grant_passphrase.return_value = {rel_id: "secret:1"}
        stub._coordinator.grant_ceph_keyring.return_value = {rel_id: "secret:ceph-1"}
        data = relation.data[harness.charm.app]

        def publish(*, storage, ceph_result=None, open_session=None):
            stub._coordinator.session.return_value = open_session
            ceph_patch = (
                patch("charm.ceph_client.read_microceph_client", **ceph_result)
                if ceph_result is not None
                else patch("charm.ceph_client.read_microceph_client")
            )
            with (
                patch("charm.snap.tracked_channels", return_value={"lxd": "6/stable"}),
                patch("charm.snap.is_daemon_initialized", return_value=True),
                patch("charm.snap.is_installed", return_value=True),
                patch("charm.snap.service_versions", return_value={"lxd": "6.9"}),
                patch("charm.lxd_cluster.is_clustered", return_value=True),
                patch("charm.lxd_cluster.certificate_fingerprint", return_value="abcd"),
                patch("charm.lxd_cluster.storage_pool_kinds", return_value=storage),
                ceph_patch,
            ):
                MicroCloudCharm._publish_to_members(stub, True)

        # 1. Cluster initially publishes Ceph.
        publish(storage=["ceph", "local"], ceph_result={"return_value": (config, "KEY==")})
        assert "ceph-client-config" in data
        assert data["ceph-client-secret-id"] == "secret:ceph-1"

        # 2. Ceph config read fails while pools remain -> previous values stay.
        publish(
            storage=["ceph", "local"],
            ceph_result={"side_effect": CephClientError("temporary failure")},
        )
        assert "ceph-client-config" in data
        assert data["ceph-client-secret-id"] == "secret:ceph-1"

        # 3. Storage is unknown during an open session -> previous values stay.
        opened = session.JoinSession("abc", "10.0.0.1", ["node0"], 2000.0)
        publish(
            storage=["local"],
            open_session=opened,
            ceph_result={"side_effect": CephClientError("unreadable")},
        )
        assert "ceph-client-config" in data
        assert data["ceph-client-secret-id"] == "secret:ceph-1"

        # 4. Storage is known to be local-only -> config and secret ID are removed.
        publish(storage=["local"])
        assert "ceph-client-config" not in data
        assert "ceph-client-secret-id" not in data
        assert data["cluster-storage"] == '["local"]'

        # 5. Member reconciles after storage becomes local-only -> stale files not written.
        member_stub = _charm_stub()
        member_stub.unit.is_leader.return_value = False
        member_stub.config = {"snap-channel-microceph": ""}
        member_stub._coordinator = MagicMock()
        member_stub._coordinator.microceph_member.return_value = False
        member_stub._is_microceph_member.side_effect = lambda: (
            MicroCloudCharm._is_microceph_member(member_stub)
        )
        member_stub._sync_ceph_client.side_effect = lambda f, *, required: (
            MicroCloudCharm._sync_ceph_client(member_stub, f, required=required)
        )
        member_stub._relations = MagicMock(spec=ClusterRelation)
        member_stub._relations.facts.return_value = OrchestratorFacts(
            fingerprint="abcd",
            storage=["local"],
            ceph_client=None,
            ceph_secret_id="",
        )
        with (
            patch("charm.snap.is_installed", return_value=False),
            patch("charm.ceph_client.sync_host_files") as sync_files,
            patch("charm.lxd_cluster.is_clustered", return_value=True),
            patch("charm.lxd_cluster.certificate_fingerprint", return_value="abcd"),
        ):
            assert MicroCloudCharm._reconcile_member_clustered(member_stub) is None
        sync_files.assert_not_called()


class TestMembershipAcrossApplications:
    def _validate(self, member, *, cluster="aaaa", names=("node0",)):
        from charm import MicroCloudCharm

        stub = _charm_stub()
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


class TestJoinedUnits:
    def test_a_removed_member_of_a_detached_application_is_dropped(self):
        from charm import MicroCloudCharm

        stub = _charm_stub()
        stub._coordinator = MagicMock()
        stub._coordinator.joined_units.return_value = {"arm0": "arm/0", "arm1": "arm/1"}
        stub._sessions = MagicMock()
        stub._sessions.member_names.return_value = {"arm1"}

        MicroCloudCharm._sync_joined_units(stub, [])

        stub._coordinator.record_joined_units.assert_called_once_with({"arm1": "arm/1"})

    def test_drops_scaled_down_units_and_keeps_detached_applications(self):
        from charm import MicroCloudCharm
        from cluster import PeerSystem
        from cluster_relation import MemberSystem

        stub = _charm_stub()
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


class TestTransientProblems:
    """A transient problem waits across hooks, until it outlasts a join."""

    @staticmethod
    def _hook(stub, problem, now):
        from charm import MicroCloudCharm

        def reconcile_unit():
            if problem:
                stub.unit.status = stub._problem_status(problem)

        stub._reconcile_unit.side_effect = reconcile_unit
        with patch("charm.time.time", return_value=now):
            MicroCloudCharm._reconcile(stub)

    def test_a_lasting_transient_problem_blocks(self):
        stub = _charm_stub()
        stub.config = {"session-timeout": 300}
        problem = Transient("Cannot read MicroCloud members: boom")

        self._hook(stub, problem, now=1000.0)
        assert stub.unit.status == ops.WaitingStatus(problem)

        # session-timeout plus the session grace, measured from the first hook.
        self._hook(stub, problem, now=1000.0 + 300 + session.SESSION_GRACE)
        assert stub.unit.status == ops.BlockedStatus(f"{problem} (for 420s)")

    def test_a_hook_without_a_transient_problem_restarts_the_clock(self):
        stub = _charm_stub()
        stub.config = {"session-timeout": 300}
        problem = Transient("Cannot read MicroCloud members: boom")

        self._hook(stub, problem, now=1000.0)
        self._hook(stub, None, now=1100.0)
        assert stub._stored.transient_since == 0.0

        self._hook(stub, problem, now=1500.0)
        assert stub.unit.status == ops.WaitingStatus(problem)


# ---------------------------------------------------------------------------
# dpus relation
# ---------------------------------------------------------------------------


class TestDPUs:
    def _stub(self):
        from charm import MicroCloudCharm
        from dpu_relation import DPURelation

        stub = MagicMock(spec=MicroCloudCharm)
        stub._dpus = MagicMock(spec=DPURelation)
        stub._network = MagicMock(spec=UnitNetwork)
        stub._network.bind_address.return_value = "fd2b:5d1a:7c93:101::10"
        stub._network.dpu_agent_address.return_value = ""
        stub._stored.dpu_agent_address = ""
        return stub

    def test_pairs_dpus_with_the_provisioned_cluster_address(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        model = MagicMock(spec=ops.Model)
        model.get_binding.return_value.network.bind_address = "10.0.0.1"
        stub._network = UnitNetwork(
            model,
            {"microcloud-internal-network": "fd00:101::/64"},
        )
        address = "fd00:101::cafe"
        lo = {
            "ifname": "lo",
            "addr_info": [
                {"family": "inet6", "scope": "global", "local": address, "prefixlen": 128}
            ],
        }
        with patch("loopback._run", return_value=json.dumps([lo])):
            assert stub._network.resolve_service_networks() is None
        with (
            patch.object(lxd_cluster, "own_name", return_value="node-1"),
            patch.object(lxd_cluster, "server_config", return_value={}),
        ):
            assert MicroCloudCharm._reconcile_dpus(stub) is None
        stub._dpus.reconcile.assert_called_once_with("node-1", address)

    def test_pairs_dpus_with_dpu_agent_network_address_when_configured(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._network.dpu_agent_address.return_value = "10.22.2.10"
        with (
            patch.object(lxd_cluster, "own_name", return_value="node-1"),
            patch.object(
                lxd_cluster,
                "server_config",
                return_value={lxd_cluster.DPU_AGENT_ADDRESS_KEY: "10.22.2.10:8443"},
            ),
        ):
            assert MicroCloudCharm._reconcile_dpus(stub) is None
        stub._dpus.reconcile.assert_called_once_with("node-1", "10.22.2.10")

    @pytest.mark.parametrize(
        ("lxd_value", "expected_ip"),
        [("10.22.2.99:9443", "10.22.2.99"), ("[fd00:cafe::99]:8443", "fd00:cafe::99")],
    )
    def test_publishes_effective_lxd_dpu_agent_address_when_option_is_unset(
        self, lxd_value, expected_ip
    ):
        from charm import MicroCloudCharm

        stub = self._stub()
        with (
            patch.object(lxd_cluster, "own_name", return_value="node-1"),
            patch.object(
                lxd_cluster,
                "server_config",
                return_value={lxd_cluster.DPU_AGENT_ADDRESS_KEY: lxd_value},
            ),
        ):
            assert MicroCloudCharm._reconcile_dpus(stub) is None
        stub._dpus.reconcile.assert_called_once_with("node-1", expected_ip)

    def test_an_lxd_error_does_not_block_the_unit(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._dpus.reconcile.side_effect = lxd_cluster.LXDClusterError("Not Found")
        with (
            patch.object(lxd_cluster, "own_name", return_value="node-1"),
            patch.object(lxd_cluster, "server_config", return_value={}),
        ):
            assert MicroCloudCharm._reconcile_dpus(stub) is None
        assert stub._dpu_notes == ["cannot pair DPUs; see juju debug-log"]

    @pytest.mark.parametrize(
        ("ip", "expected"),
        [("10.22.2.10", "10.22.2.10:8443"), ("fd2b:5d1a:7c93::10", "[fd2b:5d1a:7c93::10]:8443")],
    )
    def test_sets_core_dpu_agent_address_on_lxd(self, ip, expected):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._network.dpu_agent_address.return_value = ip
        with (
            patch.object(
                lxd_cluster,
                "server_version",
                return_value=("6.7", {lxd_cluster.DPU_AGENT_ADDRESS_EXTENSION}),
            ),
            patch.object(lxd_cluster, "server_config", return_value={}),
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            assert MicroCloudCharm._reconcile_dpu_agent_address(stub) is None
        update.assert_called_once_with({lxd_cluster.DPU_AGENT_ADDRESS_KEY: expected})
        assert stub._stored.dpu_agent_address == expected

    def test_core_dpu_agent_address_is_idempotent(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._network.dpu_agent_address.return_value = "10.22.2.10"
        with (
            patch.object(
                lxd_cluster,
                "server_version",
                return_value=("6.7", {lxd_cluster.DPU_AGENT_ADDRESS_EXTENSION}),
            ),
            patch.object(
                lxd_cluster,
                "server_config",
                return_value={lxd_cluster.DPU_AGENT_ADDRESS_KEY: "10.22.2.10:8443"},
            ),
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            assert MicroCloudCharm._reconcile_dpu_agent_address(stub) is None
        update.assert_not_called()

    def test_blocks_when_lxd_lacks_core_dpu_agent_address_extension(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._network.dpu_agent_address.return_value = "10.22.2.10"
        with (
            patch.object(lxd_cluster, "server_version", return_value=("6.7", set())),
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            problem = MicroCloudCharm._reconcile_dpu_agent_address(stub)
        assert problem is not None
        assert lxd_cluster.DPU_AGENT_ADDRESS_KEY in problem
        update.assert_not_called()

    def test_unsets_core_dpu_agent_address_only_if_charm_applied_it(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        stub._stored.dpu_agent_address = "10.22.2.10:8443"
        with (
            patch.object(
                lxd_cluster,
                "server_config",
                return_value={lxd_cluster.DPU_AGENT_ADDRESS_KEY: "10.22.2.10:8443"},
            ),
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            assert MicroCloudCharm._reconcile_dpu_agent_address(stub) is None
        update.assert_called_once_with({lxd_cluster.DPU_AGENT_ADDRESS_KEY: ""})
        assert stub._stored.dpu_agent_address == ""

        # A manual operator override is left alone when clearing the option.
        stub._stored.dpu_agent_address = "10.22.2.10:8443"
        with (
            patch.object(
                lxd_cluster,
                "server_config",
                return_value={lxd_cluster.DPU_AGENT_ADDRESS_KEY: "10.22.2.99:9443"},
            ),
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            assert MicroCloudCharm._reconcile_dpu_agent_address(stub) is None
        update.assert_not_called()
        assert stub._stored.dpu_agent_address == ""

    def test_unset_option_with_no_prior_value_does_not_call_lxd(self):
        from charm import MicroCloudCharm

        stub = self._stub()
        with (
            patch.object(lxd_cluster, "server_version") as version,
            patch.object(lxd_cluster, "server_config") as config,
            patch.object(lxd_cluster, "update_server_config") as update,
        ):
            assert MicroCloudCharm._reconcile_dpu_agent_address(stub) is None
        version.assert_not_called()
        config.assert_not_called()
        update.assert_not_called()

    def test_lxd_unavailable_returns_transient(self):
        from charm import MicroCloudCharm
        from problems import Transient

        stub = self._stub()
        stub._network.dpu_agent_address.return_value = "10.22.2.10"
        with patch.object(
            lxd_cluster,
            "server_version",
            side_effect=lxd_cluster.LXDClusterUnavailableError("timeout"),
        ):
            problem = MicroCloudCharm._reconcile_dpu_agent_address(stub)
        assert isinstance(problem, Transient)
