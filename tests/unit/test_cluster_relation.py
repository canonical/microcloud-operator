# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the "microcloud_cluster" relation and member join sessions."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import ops
import ops.testing
import pytest

import session
from ceph_client import CephClientConfig
from cluster import ClusterCoordinator, JoinSession, PeerSystem, identity_fields
from cluster_relation import (
    ClusterRelation,
    JoinFailures,
    MemberSystem,
    OrchestratorFacts,
    _set,
    candidate_signatures,
    goal_state_units,
)
from network import UnitNetwork

_META = """
name: microcloud
peers:
  cluster:
    interface: microcloud-peer
provides:
  members:
    interface: microcloud_cluster
requires:
  orchestrator:
    interface: microcloud_cluster
    limit: 1
"""


class _Databag(dict):
    """Counts writes and, like Juju, drops a key that is set to ""."""

    writes = 0

    def __setitem__(self, key, value):
        self.writes += 1
        if value == "":
            super().pop(key, None)
        else:
            super().__setitem__(key, value)


def _harness(app="microcloud"):
    harness = ops.testing.Harness(ops.CharmBase, meta=_META.replace("microcloud\n", f"{app}\n", 1))
    harness.set_leader(True)
    harness.begin()
    return harness


def _member_data(name, address, *, ready=True, versions=None, initialized=False):
    data = identity_fields(name, address, initialized=initialized)
    if ready:
        data["microcloud-ready"] = "true"
    data["service-versions"] = json.dumps(versions or {"lxd": "6.9"})
    return data


class TestClusterRelation:
    def test_member_reads_the_facts_the_orchestrator_published(self):
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        relations = ClusterRelation(orchestrator.charm)
        relation = relations.members_relation(rel_id)
        opened = JoinSession("abc", "10.0.0.1", ["arm0"], 2000.0, relation_id=rel_id)
        relations.publish_role(True)
        ceph_config = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11]",
            ipv4=False,
            ipv6=True,
        )
        relations.publish_facts(
            relation,
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable"},
            service_versions={"lxd": "6.9"},
            initialized=True,
            fingerprint="abcd",
            storage=["local", "ceph"],
            secret_id="secret:123",
            session_timeout=600,
            ceph_client=ceph_config,
            ceph_secret_id="secret:ceph-1",
        )
        relations.publish_session(relation, opened)
        relations.record_failures(relation, JoinFailures(1, "boom", {"arm0": "sig"}))
        published = dict(relation.data[orchestrator.charm.app])

        member = _harness("arm")
        member_rel = member.add_relation("orchestrator", "microcloud", app_data=published)
        facts = ClusterRelation(member.charm).facts()

        assert ClusterRelation.remote_role(member.model.get_relation("orchestrator", member_rel))
        assert facts == OrchestratorFacts(
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable"},
            service_versions={"lxd": "6.9"},
            initialized=True,
            fingerprint="abcd",
            storage=["ceph", "local"],
            ceph_client=ceph_config,
            ceph_secret_id="secret:ceph-1",
            secret_id="secret:123",
            session=opened,
            session_timeout=600,
            failures=JoinFailures(1, "boom", {"arm0": "sig"}),
        )

    def test_grant_ceph_keyring_creates_grants_and_updates_on_rotation(self):
        orchestrator = _harness()
        orchestrator.add_relation("cluster", "microcloud")
        rel_id = orchestrator.add_relation("members", "arm")
        coordinator = ClusterCoordinator(orchestrator.charm)
        relations = ClusterRelation(orchestrator.charm)
        members = relations.members_relations()

        granted = coordinator.grant_ceph_keyring(members, "KEY_V1==")
        secret_id = granted[rel_id]
        assert secret_id
        secret = orchestrator.model.get_secret(id=secret_id)
        assert secret.get_content(refresh=True) == {"keyring": "KEY_V1=="}

        # Rotating the key updates the existing secret rather than creating a second one.
        granted_again = coordinator.grant_ceph_keyring(members, "KEY_V2==")
        assert granted_again == {rel_id: secret_id}
        assert secret.get_content(refresh=True) == {"keyring": "KEY_V2=="}

    @staticmethod
    def _refuse_reads(harness, rel_id):
        """Make relation-get on ``rel_id`` fail as Juju 4 does once it is being removed."""
        real = harness._backend.relation_get

        def relation_get(relation_id, *args, **kwargs):
            if relation_id == rel_id:
                raise ops.ModelError("ERROR permission denied (unauthorized access)")
            return real(relation_id, *args, **kwargs)

        return patch.object(harness._backend, "relation_get", side_effect=relation_get)

    def test_a_members_relation_being_removed_is_skipped(self):
        orchestrator = _harness()
        kept = orchestrator.add_relation("members", "arm")
        going = orchestrator.add_relation("members", "rogue")
        relations = ClusterRelation(orchestrator.charm)

        with self._refuse_reads(orchestrator, going):
            assert [r.id for r in relations.members_relations()] == [kept]
            relations.publish_role(True)

        assert orchestrator.get_relation_data(kept, "microcloud")["orchestrator"] == "true"

    def test_an_orchestrator_relation_being_removed_is_none(self):
        member = _harness("arm")
        rel_id = member.add_relation("orchestrator", "microcloud")
        relations = ClusterRelation(member.charm)

        with self._refuse_reads(member, rel_id):
            assert relations.orchestrator_relation() is None
            relations.publish_role(False)

    def test_a_peer_relation_being_removed_is_none(self):
        """As when the whole application is removed, from another relation's hook."""
        harness = _harness("rogue")
        rel_id = harness.add_relation("cluster", "rogue")
        harness.add_relation_unit(rel_id, "rogue/1")
        harness.update_relation_data(
            rel_id, "rogue/1", identity_fields("rogue1", "10.0.2.2", initialized=True)
        )
        coordinator = ClusterCoordinator(harness.charm)

        with self._refuse_reads(harness, rel_id):
            assert coordinator.relation is None
            assert coordinator.peer_systems() == []
            assert not coordinator.any_initialized()
            assert coordinator.cluster_mode() == ""
            coordinator.record_cluster_mode("orchestrator")

    def test_values_this_hook_could_not_read_stay_as_published(self):
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        relations = ClusterRelation(orchestrator.charm)
        relation = relations.members_relation(rel_id)
        facts = {
            "snap_channels": {"lxd": "6/stable"},
            "initialized": True,
            "session_timeout": 300,
        }
        relations.publish_facts(
            relation,
            **facts,
            service_versions={"lxd": "6.9"},
            fingerprint="abcd",
            storage=["local"],
            secret_id="secret:1",
        )
        relations.publish_facts(
            relation,
            snap_channels=None,
            service_versions=None,
            initialized=True,
            fingerprint=None,
            storage=None,
            secret_id=None,
            session_timeout=300,
        )

        data = relation.data[orchestrator.charm.app]
        assert data["snap-channels"] == '{"lxd": "6/stable"}'
        assert data["service-versions"] == '{"lxd": "6.9"}'
        assert data["cluster-fingerprint"] == "abcd"
        assert data["cluster-storage"] == '["local"]'
        assert data["session-passphrase-secret-id"] == "secret:1"

    def test_clear_ceph_client_removes_keys_while_none_preserves_them(self):
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        relations = ClusterRelation(orchestrator.charm)
        relation = relations.members_relation(rel_id)
        ceph_config = CephClientConfig(
            fsid="a2f5dde8-b470-4a84-8826-4a52abe373ab",
            monitors="[fd2b:5d1a:7c93:400::11]",
            ipv4=False,
            ipv6=True,
        )
        relations.publish_facts(
            relation,
            snap_channels={"lxd": "6/stable"},
            service_versions={"lxd": "6.9"},
            initialized=True,
            fingerprint="abcd",
            storage=["ceph", "local"],
            secret_id="secret:1",
            session_timeout=300,
            ceph_client=ceph_config,
            ceph_secret_id="secret:ceph-1",
        )
        data = relation.data[orchestrator.charm.app]
        assert "ceph-client-config" in data
        assert data["ceph-client-secret-id"] == "secret:ceph-1"

        # Passing None without clear_ceph_client leaves previously published values intact.
        relations.publish_facts(
            relation,
            snap_channels=None,
            service_versions=None,
            initialized=True,
            fingerprint=None,
            storage=None,
            secret_id=None,
            session_timeout=300,
            ceph_client=None,
            ceph_secret_id=None,
        )
        assert "ceph-client-config" in data
        assert data["ceph-client-secret-id"] == "secret:ceph-1"

        # Passing clear_ceph_client=True explicitly removes both keys.
        relations.publish_facts(
            relation,
            snap_channels=None,
            service_versions=None,
            initialized=True,
            fingerprint=None,
            storage=["local"],
            secret_id=None,
            session_timeout=300,
            clear_ceph_client=True,
        )
        assert "ceph-client-config" not in data
        assert "ceph-client-secret-id" not in data
        assert data["cluster-storage"] == '["local"]'

    def test_set_writes_only_on_change(self):
        """Also for "", which Juju drops, so it never reads back as stored."""
        data = _Databag()

        for _ in range(2):
            _set(data, "name", "arm0")
            _set(data, "uplink", "")
            _set(data, "fingerprint", None)

        assert data == {"name": "arm0"}
        assert data.writes == 1

        _set(data, "name", "")
        assert data == {}

    def test_member_systems_and_units(self):
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        orchestrator.add_relation_unit(rel_id, "arm/0")
        orchestrator.add_relation_unit(rel_id, "arm/1")
        orchestrator.update_relation_data(
            rel_id, "arm/0", _member_data("arm0", "10.0.1.1", versions={"lxd": "6.9"})
        )
        orchestrator.update_relation_data(rel_id, "arm/1", {"microcloud-name": "arm1"})
        relations = ClusterRelation(orchestrator.charm)
        relation = relations.members_relation(rel_id)

        assert relations.member_units(relation) is None
        orchestrator.update_relation_data(rel_id, "arm", {"units": '["arm/0", "arm/1"]'})

        assert relations.member_units(relation) == ["arm/0", "arm/1"]
        assert relations.member_systems(relation) == [
            MemberSystem(
                unit="arm/0",
                system=PeerSystem(name="arm0", address="10.0.1.1"),
                ready=True,
                service_versions={"lxd": "6.9"},
            )
        ]

    def test_member_systems_lists_one_unit_per_name(self):
        """Two units publishing the same hostname count once, as peers do."""
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        for unit in ("arm/0", "arm/1"):
            orchestrator.add_relation_unit(rel_id, unit)
        orchestrator.update_relation_data(rel_id, "arm/1", _member_data("arm0", "10.0.1.2"))
        orchestrator.update_relation_data(rel_id, "arm/0", _member_data("arm0", "10.0.1.1"))
        relations = ClusterRelation(orchestrator.charm)

        systems = relations.member_systems(relations.members_relation(rel_id))

        assert [(member.unit, member.system.address) for member in systems] == [
            ("arm/0", "10.0.1.1")
        ]

    def test_member_systems_leave_out_units_the_member_leader_no_longer_lists(self):
        """Juju 4.0.16 keeps a unit removed with --force in the relation, databag and all."""
        orchestrator = _harness()
        rel_id = orchestrator.add_relation("members", "arm")
        for index in range(2):
            orchestrator.add_relation_unit(rel_id, f"arm/{index}")
            orchestrator.update_relation_data(
                rel_id, f"arm/{index}", _member_data(f"arm{index}", f"10.0.1.{index + 1}")
            )
        relations = ClusterRelation(orchestrator.charm)
        relation = relations.members_relation(rel_id)

        def names():
            return [member.system.name for member in relations.member_systems(relation)]

        assert names() == ["arm0", "arm1"]

        orchestrator.update_relation_data(rel_id, "arm", {"units": '["arm/0"]'})
        assert names() == ["arm0"]


class TestGoalState:
    def test_the_units_goal_state_lists_are_returned(self):
        state = {"units": {"arm/0": {"status": "active"}, "arm/2": {"status": "waiting"}}}
        stdout = json.dumps({**state, "relations": {}})
        with patch("cluster_relation.subprocess.run", return_value=SimpleNamespace(stdout=stdout)):
            assert goal_state_units() == {"arm/0", "arm/2"}

    @pytest.mark.parametrize(
        ("present", "published"),
        [
            ({"arm/0", "arm/2"}, ["arm/0", "arm/2"]),
            # This unit is always listed, however goal-state reads.
            ({"arm/1"}, ["arm/0", "arm/1"]),
        ],
    )
    def test_the_member_leader_leaves_out_units_juju_removed(self, present, published):
        member = _harness(app="arm")
        rel_id = member.add_relation("orchestrator", "microcloud")
        relations = ClusterRelation(member.charm)

        with patch("cluster_relation.goal_state_units", return_value=present):
            relations.publish_units(["arm/0", "arm/1", "arm/2"])

        assert json.loads(member.get_relation_data(rel_id, "arm")["units"]) == published


def _candidate(
    name,
    address="10.0.1.1",
    *,
    versions=None,
    ready=True,
    initialized=False,
    microceph_member=True,
):
    return MemberSystem(
        unit=f"arm/{name[-1]}",
        system=PeerSystem(name=name, address=address, initialized=initialized),
        ready=ready,
        service_versions=versions or {"lxd": "6.9"},
        microceph_member=microceph_member,
    )


class TestMemberSessions:
    def _sessions(self, *, members=(), failures=None, current=None):
        unit = MagicMock(spec=ops.Unit)
        unit.status = None
        unit.is_leader.return_value = True
        unit.name = "microcloud/0"
        coordinator = MagicMock()
        coordinator.session.return_value = current
        network = MagicMock(spec=UnitNetwork)
        network.bind_address.return_value = "10.0.0.1"
        relation = MagicMock()
        relation.id = 7
        relation.app.name = "arm"
        relations = MagicMock(spec=ClusterRelation)
        relations.members_relations.return_value = [relation]
        relations.members_relation.return_value = relation
        relations.member_systems.return_value = list(members)
        relations.published_service_versions.return_value = {"lxd": "6.9"}
        relations.failures.return_value = failures or JoinFailures()

        def hold(status):
            unit.status = status

        sessions = session.JoinSessions(
            unit=unit,
            coordinator=coordinator,
            network=network,
            config={"session-timeout": 300},
            charm_dir=Path("/charm"),
            stored=SimpleNamespace(session_failures=0, worker_pid=0, worker_session=""),
            hold_status=hold,
            relations=relations,
        )
        sessions._worker_running = MagicMock(return_value=False)
        sessions._start_worker = MagicMock()
        sessions.pending = MagicMock(return_value=[])
        sessions._preseed_inputs = MagicMock(
            side_effect=lambda address, passphrase, entries: [entry.name for entry in entries]
        )
        return sessions, relations, relation

    def test_candidates_are_ready_new_units_on_the_published_versions(self):
        members = [
            _candidate("arm0"),
            _candidate("arm1", ready=False),
            _candidate("arm2", versions={"lxd": "6.8"}),
            _candidate("arm3", initialized=True),
            _candidate("arm4"),
        ]
        sessions, _, relation = self._sessions(members=members)

        candidates, _ = sessions.member_candidates(relation, {"node0", "arm4"})

        assert [member.system.name for member in candidates] == ["arm0"]

    def test_non_microceph_member_matches_versions_without_microceph(self):
        members = [
            _candidate(
                "arm0",
                versions={"lxd": "6.9", "microcloud": "3.4"},
                microceph_member=False,
            ),
            _candidate(
                "arm1",
                versions={"lxd": "6.9", "microcloud": "3.4"},
                microceph_member=True,
            ),
            _candidate(
                "arm2",
                versions={"lxd": "6.8", "microcloud": "3.4"},
                microceph_member=False,
            ),
        ]
        sessions, relations, relation = self._sessions(members=members)
        relations.published_service_versions.return_value = {
            "lxd": "6.9",
            "microcloud": "3.4",
            "microceph": "20.2.1",
        }

        candidates, _ = sessions.member_candidates(relation, {"node0"})

        assert [member.system.name for member in candidates] == ["arm0"]

    def test_join_member_without_microceph_renders_preseed_without_ceph(self):
        sessions, _, _ = self._sessions()
        opened = JoinSession("sid", "10.0.0.1", ["arm0"], 2000.0, relation_id=7)
        facts = OrchestratorFacts(
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable"},
            session=opened,
        )
        own = PeerSystem(name="arm0", address="10.0.1.1", storage_ceph_paths=["/dev/sdb"])

        with (
            patch("session.microcloud.hostname", return_value="arm0"),
            patch("session.result", return_value=None),
        ):
            problem = sessions.join_member("pass", facts, own, microceph_member=False)

        assert problem is None
        document = sessions._start_worker.call_args.args[1]
        assert "ceph:" not in document
        assert "/dev/sdb" not in document

    def test_failures_exclude_the_same_candidates_and_reset_when_fixed(self):
        members = [_candidate("arm0")]
        failures = JoinFailures(count=3, error="boom", candidates=candidate_signatures(members))
        sessions, relations, relation = self._sessions(members=members, failures=failures)

        assert sessions.member_candidates(relation, set()) == ([], failures)

        for field, value in (
            ("address", "10.0.1.9"),
            ("ovn_uplink_interface", "eth9"),
            ("ovn_underlay_ip", "10.9.9.9"),
            ("storage_local_path", "/dev/sdb"),
            ("storage_ceph_paths", ["/dev/sdc"]),
            ("storage_wipe", True),
            ("storage_encrypt", True),
        ):
            fixed = _candidate("arm0")
            setattr(fixed.system, field, value)
            relations.member_systems.return_value = [fixed]
            candidates, reset = sessions.member_candidates(relation, set())
            assert [member.system.name for member in candidates] == ["arm0"], field
            assert reset == JoinFailures(candidates=candidate_signatures([fixed])), field

    def test_a_listed_unit_withdrawing_ready_keeps_the_failures(self):
        """A unit that keeps dropping out must not keep the limit from being reached."""
        both = [_candidate("arm0"), _candidate("arm1", address="10.0.1.2")]
        failures = JoinFailures(count=2, error="boom", candidates=candidate_signatures(both))
        unready = _candidate("arm1", address="10.0.1.2", ready=False)
        sessions, _, relation = self._sessions(members=[both[0], unready], failures=failures)

        candidates, kept = sessions.member_candidates(relation, set())

        assert [member.system.name for member in candidates] == ["arm0"]
        assert kept == failures

    def test_exclusion_holds_while_only_some_listed_units_stay_ready(self):
        both = [_candidate("arm0"), _candidate("arm1", address="10.0.1.2")]
        failures = JoinFailures(count=3, error="boom", candidates=candidate_signatures(both))
        unready = _candidate("arm1", address="10.0.1.2", ready=False)
        sessions, _, relation = self._sessions(members=[both[0], unready], failures=failures)

        assert sessions.member_candidates(relation, set()) == ([], failures)

    def test_removing_a_listed_unit_resets_the_failures(self):
        """Removing the broken unit gives the units that remain another chance."""
        both = [_candidate("arm0"), _candidate("arm1", address="10.0.1.2")]
        failures = JoinFailures(count=3, error="boom", candidates=candidate_signatures(both))
        sessions, _, relation = self._sessions(members=[both[0]], failures=failures)

        candidates, reset = sessions.member_candidates(relation, set())

        assert [member.system.name for member in candidates] == ["arm0"]
        assert reset == JoinFailures(candidates=candidate_signatures([both[0]]))

    def test_clustered_leader_opens_one_session_per_members_relation(self):
        sessions, relations, relation = self._sessions(members=[_candidate("arm0")])

        with (
            patch("session.microcloud.list_members", return_value=[]),
            patch("session.snap.is_installed", return_value=True),
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.time.time", return_value=1000.0),
        ):
            problem = sessions.lead(True, [], "secret")

        assert problem is None
        _, document = sessions._start_worker.call_args.args
        assert document == ["arm0"]
        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert opened.relation_id == 7
        assert opened.systems == ["arm0"]
        relations.publish_session.assert_called_once_with(relation, opened)
        assert "Joining 1 unit(s) of arm" in sessions._unit.status.message

    def _lead(self, sessions, pending, *, outcome=None):
        sessions.pending.return_value = pending
        with (
            patch("session.microcloud.list_members", return_value=[]),
            patch("session.microcloud.is_initialized", return_value=True),
            patch("session.microcloud.hostname", return_value="node0"),
            patch("session.snap.is_installed", return_value=True),
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.result", return_value=outcome),
            patch("session.clear"),
            patch("session.time.time", return_value=1000.0),
        ):
            return sessions.lead(True, pending, "secret")

    def test_a_peer_that_is_not_ready_does_not_hold_member_units_up(self):
        sessions, _, _ = self._sessions(members=[_candidate("arm0")])
        sessions._coordinator.all_ready.return_value = False

        assert self._lead(sessions, [PeerSystem("node1", "10.0.0.2")]) is None

        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert (opened.relation_id, opened.systems) == (7, ["arm0"])

    def test_peers_that_are_ready_are_listed_before_member_units(self):
        sessions, _, _ = self._sessions(members=[_candidate("arm0")])

        assert self._lead(sessions, [PeerSystem("node1", "10.0.0.2")]) is None

        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert (opened.relation_id, opened.systems) == (None, ["node1"])

    def test_peer_sessions_that_keep_failing_do_not_hold_member_units_up(self):
        """Neither in the hook that counts the last failure, nor in later ones."""
        pending = [PeerSystem("node1", "10.0.0.2")]
        current = JoinSession("abc", "10.0.0.1", ["node1"], 2000.0)
        sessions, _, _ = self._sessions(members=[_candidate("arm0")], current=current)
        sessions._stored.session_failures = 2

        assert self._lead(sessions, pending, outcome=(1, "Error: boom\n")) is None

        assert sessions._stored.session_failures == 3
        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert (opened.relation_id, opened.systems) == (7, ["arm0"])

        sessions, _, _ = self._sessions(members=[_candidate("arm0")])
        sessions._stored.session_failures = 3

        assert self._lead(sessions, pending) is None

        opened = sessions._coordinator.publish_session.call_args.args[0]
        assert (opened.relation_id, opened.systems) == (7, ["arm0"])

    def test_a_member_session_keeps_the_storage_options_its_units_published(self):
        """They are that application's options, not the orchestrator's."""
        member = _candidate("arm0")
        member.system.storage_encrypt = True
        sessions, _, _ = self._sessions(members=[member])
        sessions._config = {"session-timeout": 300, "storage-wipe": True}
        sessions._preseed_inputs = MagicMock(side_effect=lambda *args: args[2])

        assert self._lead(sessions, []) is None

        [entry] = sessions._start_worker.call_args.args[1]
        assert (entry.name, entry.storage_wipe, entry.storage_encrypt) == ("arm0", False, True)

    @pytest.mark.parametrize(
        ("outcome", "count"),
        [((1, "Error: boom\n"), 2), ((0, "ok\n"), 0), (None, 2)],
    )
    def test_member_session_outcome_counts_against_its_relation(self, outcome, count):
        current = JoinSession("abc", "10.0.0.1", ["arm0"], 2000.0, relation_id=7)
        sessions, relations, relation = self._sessions(
            current=current, failures=JoinFailures(1, "earlier", {"arm0": "sig"})
        )

        with (
            patch("session.result", return_value=outcome),
            patch("session.clear"),
            patch("session.microcloud.is_initialized", return_value=True),
            patch("session.microcloud.list_members", return_value=[]),
        ):
            problem = sessions.lead(True, [], "secret")

        assert problem is None
        assert sessions._stored.session_failures == 0
        relations.publish_session.assert_called_with(relation, None)
        recorded = relations.record_failures.call_args_list[0].args[1]
        assert recorded.count == count
        if count:
            assert recorded.candidates == {"arm0": "sig"}
            assert recorded.error == (
                "Error: boom" if outcome else "the join session ended without a result"
            )

    def test_an_orchestrator_session_with_no_result_counts_as_failed(self):
        current = JoinSession("abc", "10.0.0.1", ["node1"], 2000.0)
        sessions, _, _ = self._sessions(current=current)
        sessions._stored.session_failures = 2

        with (
            patch("session.result", return_value=None),
            patch("session.clear"),
            patch("session.microcloud.is_initialized", return_value=True),
            patch("session.microcloud.list_members", return_value=[]),
        ):
            problem = sessions.lead(True, [], "secret")

        assert problem == "Join session failed: the join session ended without a result"
        assert sessions._stored.session_failures == 3

    def test_member_renders_only_its_own_entry_with_the_orchestrator_settings(self):
        sessions, _, _ = self._sessions()
        facts = OrchestratorFacts(
            snap_channels={"lxd": "6/stable", "microceph": "tentacle/stable", "microovn": ""},
            session=JoinSession("abc", "10.0.0.1", ["arm0", "arm1"], 2000.0, relation_id=7),
            session_timeout=600,
        )
        own = PeerSystem(name="arm0", address="10.0.1.1")

        with (
            patch("session.render", side_effect=lambda inputs: inputs),
            patch("session.result", return_value=None),
            patch("session.microcloud.hostname", return_value="arm0"),
        ):
            problem = sessions.join_member("secret", facts, own)

        assert problem is None
        _, inputs = sessions._start_worker.call_args.args
        assert [system.name for system in inputs.systems] == ["arm0"]
        assert inputs.initiator_address == "10.0.0.1"
        assert inputs.session_passphrase == session.session_passphrase("secret", "abc")
        assert inputs.session_timeout == 600
        assert inputs.with_ceph and not inputs.with_ovn


class TestPassphrase:
    def _coordinator(self, secret):
        charm = MagicMock()
        charm.unit.is_leader.return_value = True
        charm.model.get_relation.return_value = MagicMock(data=MagicMock())
        coordinator = ClusterCoordinator(charm)
        coordinator._leader_ensure_secret = MagicMock(return_value=secret)
        return coordinator

    def test_grants_every_relation_while_ensuring_the_secret_once(self):
        secret = MagicMock(id="secret:1")
        coordinator = self._coordinator(secret)
        relations = [SimpleNamespace(id=7), SimpleNamespace(id=8)]

        assert coordinator.grant_passphrase(relations) == {7: "secret:1", 8: "secret:1"}

        coordinator._leader_ensure_secret.assert_called_once()
        assert secret.grant.call_count == 2

    def test_a_failed_grant_only_leaves_out_its_own_relation(self):
        secret = MagicMock(id="secret:1")
        secret.grant.side_effect = [ops.ModelError("denied"), None]
        coordinator = self._coordinator(secret)

        relations = [SimpleNamespace(id=7), SimpleNamespace(id=8)]

        assert coordinator.grant_passphrase(relations) == {8: "secret:1"}
