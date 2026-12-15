# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for Ceph RADOS Gateway (RGW) management."""

import http.server
import threading
from unittest.mock import MagicMock, patch

import ops
import ops.testing
import pytest

import cluster_relation
import lxd_cluster
import microcloud
import snap
from cluster import ClusterCoordinator
from cluster_relation import ClusterRelation
from microceph_api import (
    MicroCephAPIError,
    MicroCephAPIUnavailableError,
)
from network import UnitNetwork
from problems import Transient
from rgw import (
    _APP_KEY_ENDPOINT,
    _APP_KEY_PINNED_UNIT,
    _APP_KEY_POOL_PRESENT,
    _UNIT_KEY_STATE,
    POOL_NAME,
    Rgw,
    UnitRgwState,
    format_unit_endpoint,
    probe_rgw,
    validate_endpoint,
)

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

_CONFIG = """
options:
  orchestrator:
    type: boolean
    default: true
  snap-channel-microceph:
    type: string
    default: "tentacle/candidate"
  ceph-rgw:
    type: boolean
    default: false
  ceph-rgw-endpoint:
    type: string
    default: ""
"""


class FakeMicroCeph:
    """In-memory MicroCeph control socket for RGW state-machine tests."""

    def __init__(self, caps: set[str] | None = None) -> None:
        self.caps: set[str] = {"placement-rgw", "rgw-bind-address"} if caps is None else set(caps)
        self.rgw_members: set[str] = set()
        self.enabled_calls: list[dict] = []
        self.disabled_count: int = 0
        self.fail_enable: Exception | None = None
        self.fail_caps: Exception | None = None
        self.fail_services: Exception | None = None

    def capabilities(self) -> set[str]:
        if self.fail_caps is not None:
            raise self.fail_caps
        return set(self.caps)

    def has_rgw(self, member_name: str) -> bool:
        if self.fail_services is not None:
            raise self.fail_services
        return member_name in self.rgw_members

    def enable_rgw(self, **kwargs) -> None:
        if self.fail_enable is not None:
            raise self.fail_enable
        self.enabled_calls.append(kwargs)
        self.rgw_members.add(microcloud.hostname())

    def disable_rgw(self) -> None:
        self.disabled_count += 1
        self.rgw_members.discard(microcloud.hostname())


class FakeLXDPools:
    """In-memory LXD cephobject storage pool state for unit tests."""

    def __init__(self, member_names: list[str] | None = None) -> None:
        self.member_names = list(member_names or ["node-1"])
        self.pools: dict[str, dict] = {}
        self.buckets: dict[str, list[str]] = {}
        self.created_calls: list[tuple[str, list[str], str, str]] = []
        self.updated_calls: list[tuple[str, dict[str, str]]] = []
        self.deleted_calls: list[str] = []

    def members(self) -> list[lxd_cluster.Member]:
        return [
            lxd_cluster.Member(
                name=name, status="Online", failure_domain="default", architecture="x86_64"
            )
            for name in self.member_names
        ]

    def storage_pool(self, name: str) -> dict | None:
        pool = self.pools.get(name)
        if pool is None:
            return None
        return {**pool, "config": dict(pool.get("config") or {})}

    def create_cephobject_pool(
        self, name: str, member_names: list[str], endpoint: str, cert_file: str = ""
    ) -> None:
        self.created_calls.append((name, list(member_names), endpoint, cert_file))
        config = {"cephobject.radosgw.endpoint": endpoint}
        if cert_file:
            config["cephobject.radosgw.endpoint_cert_file"] = cert_file
        self.pools[name] = {
            "name": name,
            "driver": "cephobject",
            "status": "Created",
            "locations": list(member_names),
            "config": config,
        }

    def update_storage_pool_config(self, name: str, changes: dict[str, str]) -> None:
        self.updated_calls.append((name, dict(changes)))
        config = self.pools[name]["config"]
        for key, value in changes.items():
            if value:
                config[key] = value
            else:
                config.pop(key, None)

    def storage_pool_buckets(self, name: str) -> list[str]:
        return list(self.buckets.get(name, []))

    def delete_storage_pool(self, name: str) -> None:
        if self.buckets.get(name):
            raise lxd_cluster.StoragePoolInUseError("The storage pool is currently in use")
        self.deleted_calls.append(name)
        self.pools.pop(name, None)


def _make_rgw(
    harness: ops.testing.Harness,
    client: FakeMicroCeph,
    *,
    ceph_public: str = "fd00:400::10",
    probe_ok: bool = True,
) -> Rgw:
    charm = harness.charm
    network = MagicMock(spec=UnitNetwork)
    network.space_address.side_effect = lambda space: ceph_public if space == "ceph-public" else ""
    return Rgw(
        charm,
        ClusterCoordinator(charm),
        ClusterRelation(charm),
        network,
        client=client,  # type: ignore[arg-type]
        probe=lambda *args, **kwargs: probe_ok,
    )


@pytest.fixture
def fake_lxd():
    fake = FakeLXDPools()
    with (
        patch.object(lxd_cluster, "members", side_effect=fake.members),
        patch.object(lxd_cluster, "storage_pool", side_effect=fake.storage_pool),
        patch.object(
            lxd_cluster, "create_cephobject_pool", side_effect=fake.create_cephobject_pool
        ),
        patch.object(
            lxd_cluster, "update_storage_pool_config", side_effect=fake.update_storage_pool_config
        ),
        patch.object(lxd_cluster, "storage_pool_buckets", side_effect=fake.storage_pool_buckets),
        patch.object(lxd_cluster, "delete_storage_pool", side_effect=fake.delete_storage_pool),
    ):
        yield fake


@pytest.fixture
def harness():
    h = ops.testing.Harness(ops.CharmBase, meta=_META, config=_CONFIG)
    h.add_relation("cluster", "microcloud")
    h.set_leader(True)
    h.begin()
    yield h
    h.cleanup()


class TestRgwService:
    def test_config_blocking_conditions(self, harness):
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client)
        assert rgw.config_problem(is_orchestrator=True) is None

        harness.update_config({"ceph-rgw": True})
        assert rgw.config_problem(is_orchestrator=False) == (
            "ceph-rgw is only supported on the orchestrator application"
        )

        harness.update_config({"snap-channel-microceph": ""})
        assert rgw.config_problem(is_orchestrator=True) == "ceph-rgw needs MicroCeph"

        harness.update_config(
            {
                "snap-channel-microceph": "tentacle/candidate",
                "ceph-rgw-endpoint": "ftp://s3.example.com",
            }
        )
        assert rgw.config_problem(is_orchestrator=True) == (
            "ceph-rgw-endpoint must be an http or https URL"
        )

    def test_blocks_when_microceph_lacks_required_capabilities(self, harness):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph(caps={"placement-rgw"})
        rgw = _make_rgw(harness, client)

        problem = rgw.reconcile(is_orchestrator=True)
        assert problem == (
            "ceph-rgw needs MicroCeph with placement-rgw and rgw-bind-address "
            "(tentacle/candidate or later)"
        )
        assert not client.enabled_calls

    def test_enable_is_idempotent_and_reapplies_on_bind_change_or_missing_service(
        self, harness, fake_lxd
    ):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client, ceph_public="fd00:400::10")

        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
            assert client.enabled_calls == [{"bind_address": "fd00:400::10", "port": 80}]
            assert rgw._own_state() == UnitRgwState(bind_address="fd00:400::10", ports=[80])

            # Identical reconcile is a no-op.
            assert rgw.reconcile(is_orchestrator=True) is None
            assert len(client.enabled_calls) == 1

            # Service record gone -> re-enables.
            client.rgw_members.clear()
            assert rgw.reconcile(is_orchestrator=True) is None
            assert len(client.enabled_calls) == 2

            # Bind address changed -> updates in place.
            rgw._network.space_address.side_effect = (  # type: ignore[attr-defined]
                lambda space: "fd00:400::20" if space == "ceph-public" else ""
            )
            assert rgw.reconcile(is_orchestrator=True) is None
            assert client.enabled_calls[-1] == {"bind_address": "fd00:400::20", "port": 80}

    def test_disable_removes_service_and_skips_when_microceph_not_installed(
        self, harness, fake_lxd
    ):
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client)

        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(snap, "is_installed", return_value=False),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
            assert client.disabled_count == 0

        harness.update_config({"ceph-rgw": True})
        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert "node-1" in client.rgw_members

        harness.update_config({"ceph-rgw": False})
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(snap, "is_installed", return_value=True),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert client.disabled_count == 1
        assert rgw._own_state() is None
        assert POOL_NAME not in fake_lxd.pools

    def test_microceph_errors_distinguish_transient_from_blocked(self, harness):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client)

        client.fail_enable = MicroCephAPIUnavailableError("socket gone")
        with patch.object(microcloud, "hostname", return_value="node-1"):
            problem = rgw.reconcile(is_orchestrator=True)
        assert isinstance(problem, Transient)

        client.fail_enable = MicroCephAPIError("bad frontend")
        with patch.object(microcloud, "hostname", return_value="node-1"):
            problem = rgw.reconcile(is_orchestrator=True)
        assert problem is not None and not isinstance(problem, Transient)
        assert "bad frontend" in problem

    def test_crashed_gateway_is_restarted_on_next_reconcile(self, harness, fake_lxd):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph()
        alive = [True]
        rgw = _make_rgw(harness, client)
        rgw._probe = lambda *args, **kwargs: alive[0]

        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
            assert len(client.enabled_calls) == 1
            assert rgw.health_problem(is_orchestrator=True) is None

            # Gateway dies while still listed in MicroCeph service records.
            alive[0] = False
            assert rgw.health_problem(is_orchestrator=True) == "RGW is not serving"
            assert rgw.reconcile(is_orchestrator=True) is None
            assert len(client.enabled_calls) == 2

    def test_status_notes_details_and_real_http_probe(self, harness, fake_lxd):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client, ceph_public="10.0.0.5")

        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None

        assert rgw.status_notes(is_orchestrator=True) == [
            "RGW serves plain HTTP; integrate rgw-certificates",
            "RGW endpoint is one unit; set ceph-rgw-endpoint for HA",
        ]
        assert rgw.status_details(is_orchestrator=True) == {
            "rgw-bind-address": "10.0.0.5",
            "rgw-ports": "80",
            "rgw-endpoint": "http://10.0.0.5",
        }

        class _Ok(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Ok)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            assert probe_rgw("127.0.0.1", tls=False, port=port, timeout=2.0) is True
            assert probe_rgw("127.0.0.1", tls=True, port=port, timeout=2.0) is False
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)
        assert probe_rgw("127.0.0.1", tls=False, port=port, timeout=1.0) is False


class TestRgwPool:
    def test_endpoint_validation_and_ipv6_formatting(self):
        assert validate_endpoint("") == ("", None)
        assert validate_endpoint("https://s3.example.com") == ("https://s3.example.com", None)
        assert validate_endpoint("http://[fd00:400::10]:8080") == (
            "http://[fd00:400::10]:8080",
            None,
        )
        for bad in (
            "s3.example.com",
            "ftp://s3.example.com",
            "https://user:pw@s3.example.com",
            "http://bad host",
        ):
            assert validate_endpoint(bad)[1] == "ceph-rgw-endpoint must be an http or https URL"

        assert format_unit_endpoint("10.0.0.5", tls=False) == "http://10.0.0.5"
        assert format_unit_endpoint("fd00:400::10", tls=True) == "https://[fd00:400::10]"

    def test_pool_waits_for_all_units_pins_endpoint_and_fails_over(self, harness, fake_lxd):
        rel_id = harness.model.get_relation("cluster").id
        harness.add_relation_unit(rel_id, "microcloud/1")
        harness.set_planned_units(2)
        fake_lxd.member_names = ["node-1", "node-2", "member-1"]
        harness.update_config({"ceph-rgw": True})

        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client, ceph_public="fd00:400::10")

        # Only leader is serving so far -> pool waits for peer unit.
        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert POOL_NAME not in fake_lxd.pools

        # Peer reports serving -> pool is created on every LXD member (including member apps).
        harness.update_relation_data(
            rel_id,
            "microcloud/1",
            {_UNIT_KEY_STATE: UnitRgwState(bind_address="fd00:400::11", ports=[80]).to_json()},
        )
        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None

        assert POOL_NAME in fake_lxd.pools
        assert fake_lxd.pools[POOL_NAME]["locations"] == ["node-1", "node-2", "member-1"]
        assert fake_lxd.pools[POOL_NAME]["config"]["cephobject.radosgw.endpoint"] == (
            "http://[fd00:400::10]"
        )

        # Keep existing pinned choice even when pinned to microcloud/1.
        harness.update_relation_data(rel_id, "microcloud", {_APP_KEY_PINNED_UNIT: "microcloud/1"})
        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert fake_lxd.pools[POOL_NAME]["config"]["cephobject.radosgw.endpoint"] == (
            "http://[fd00:400::11]"
        )

        # Pinned unit disappears from goal-state (Juju 4 removal) -> pool fails over to microcloud/0.
        harness.set_planned_units(1)
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(cluster_relation, "goal_state_units", return_value={"microcloud/0"}),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
        app_data = harness.get_relation_data(rel_id, "microcloud")
        assert app_data[_APP_KEY_PINNED_UNIT] == "microcloud/0"
        assert fake_lxd.pools[POOL_NAME]["config"]["cephobject.radosgw.endpoint"] == (
            "http://[fd00:400::10]"
        )

        # Setting an explicit shared endpoint clears single-unit pin and updates pool.
        harness.update_config({"ceph-rgw-endpoint": "http://s3.example.com"})
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(cluster_relation, "goal_state_units", return_value={"microcloud/0"}),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
        app_data = harness.get_relation_data(rel_id, "microcloud")
        assert _APP_KEY_PINNED_UNIT not in app_data
        assert app_data[_APP_KEY_ENDPOINT] == "http://s3.example.com"
        assert fake_lxd.pools[POOL_NAME]["config"]["cephobject.radosgw.endpoint"] == (
            "http://s3.example.com"
        )

    def test_disable_blocks_while_buckets_exist_and_non_leader_waits_for_pool_removal(
        self, harness, fake_lxd
    ):
        rel_id = harness.model.get_relation("cluster").id
        harness.update_config({"ceph-rgw": True, "ceph-rgw-endpoint": "http://s3.example.com"})
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client)

        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert POOL_NAME in fake_lxd.pools

        # Bucket present -> leader blocks and keeps RGW running.
        fake_lxd.buckets[POOL_NAME] = ["/1.0/storage-pools/remote-objects/buckets/b1?project=p1"]
        harness.update_config({"ceph-rgw": False})
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(snap, "is_installed", return_value=True),
        ):
            problem = rgw.reconcile(is_orchestrator=True)
        assert problem == "remote-objects has buckets; delete them before disabling RGW"
        assert client.disabled_count == 0
        assert harness.get_relation_data(rel_id, "microcloud")[_APP_KEY_POOL_PRESENT] == "true"

        # Non-leader also waits while pool_present is set.
        harness.set_leader(False)
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(snap, "is_installed", return_value=True),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert client.disabled_count == 0

        # Once buckets are removed, leader deletes pool and disables RGW.
        harness.set_leader(True)
        fake_lxd.buckets[POOL_NAME] = []
        with (
            patch.object(microcloud, "hostname", return_value="node-1"),
            patch.object(snap, "is_installed", return_value=True),
        ):
            assert rgw.reconcile(is_orchestrator=True) is None
        assert POOL_NAME not in fake_lxd.pools
        assert client.disabled_count == 1
        assert _APP_KEY_POOL_PRESENT not in harness.get_relation_data(rel_id, "microcloud")

    def test_lxd_create_cephobject_pool_resumes_partial_pending_and_handles_in_use_delete(self):
        # Simulate pool already Pending on node-1; node-2 still needs pending + final create.
        responses = [
            {"name": POOL_NAME, "status": "Pending", "locations": ["node-1"]},
            None,
            None,
        ]
        with patch.object(lxd_cluster, "_query", side_effect=responses) as query:
            lxd_cluster.create_cephobject_pool(
                POOL_NAME,
                ["node-1", "node-2"],
                "https://s3.example.com",
                cert_file="/var/snap/lxd/common/microcloud/rgw-ca.crt",
            )
        assert query.call_args_list[1].args == (
            "/1.0/storage-pools?target=node-2",
            "POST",
            {"name": POOL_NAME, "driver": "cephobject"},
        )
        assert query.call_args_list[2].args == (
            "/1.0/storage-pools",
            "POST",
            {
                "name": POOL_NAME,
                "driver": "cephobject",
                "config": {
                    "cephobject.radosgw.endpoint": "https://s3.example.com",
                    "cephobject.radosgw.endpoint_cert_file": "/var/snap/lxd/common/microcloud/rgw-ca.crt",
                },
            },
        )

        with (
            patch.object(
                lxd_cluster,
                "_query",
                side_effect=lxd_cluster.LXDClusterError("The storage pool is currently in use"),
            ),
            pytest.raises(lxd_cluster.StoragePoolInUseError),
        ):
            lxd_cluster.delete_storage_pool(POOL_NAME)
