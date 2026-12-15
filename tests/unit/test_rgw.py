# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for Ceph RADOS Gateway (RGW) management."""

import http.server
import threading
from unittest.mock import MagicMock, patch

import ops
import ops.testing
import pytest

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
from rgw import Rgw, UnitRgwState, probe_rgw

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

    def test_enable_is_idempotent_and_reapplies_on_bind_change_or_missing_service(self, harness):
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

    def test_disable_removes_service_and_skips_when_microceph_not_installed(self, harness):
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

    def test_crashed_gateway_is_restarted_on_next_reconcile(self, harness):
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

    def test_status_notes_details_and_real_http_probe(self, harness):
        harness.update_config({"ceph-rgw": True})
        client = FakeMicroCeph()
        rgw = _make_rgw(harness, client, ceph_public="10.0.0.5")

        with patch.object(microcloud, "hostname", return_value="node-1"):
            assert rgw.reconcile(is_orchestrator=True) is None

        assert rgw.status_notes(is_orchestrator=True) == [
            "RGW serves plain HTTP; integrate rgw-certificates"
        ]
        assert rgw.status_details(is_orchestrator=True) == {
            "rgw-bind-address": "10.0.0.5",
            "rgw-ports": "80",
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
