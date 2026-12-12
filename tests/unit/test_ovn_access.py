# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Test the MicroCloud side of DPU-supplied OVN access."""

import contextlib
import http.server
import json
import socketserver
import threading
from unittest.mock import patch

import ops
import pytest
from ops.testing import Harness

import bgp
import lxd_cluster
from cluster import MODE_MEMBER, ClusterCoordinator
from dpu_relation import DPURelation
from ovn_access import (
    CLEAR_CHANNEL,
    DPU_CONFLICT,
    HOST_CONFLICT,
    MEMBER_SOURCE,
    STOP_SERVICES,
    OVNAccess,
)
from problems import Transient

_META = """
name: microcloud
peers:
  cluster:
    interface: microcloud_cluster
provides:
  dpus:
    interface: lxd_dpu
"""
_NB = "ssl:[fd00::3]:6641,ssl:[fd00::4]:6641"
_SB = "ssl:[fd00::3]:6642,ssl:[fd00::4]:6642"
_CREDS = {
    "ca-cert": "cluster CA",
    "client-cert": "client certificate",
    "client-key": "private key",
}
_WANT = {
    "network.ovn.northbound_connection": _NB,
    "network.ovn.ca_cert": _CREDS["ca-cert"],
    "network.ovn.client_cert": _CREDS["client-cert"],
    "network.ovn.client_key": _CREDS["client-key"],
}


@pytest.fixture
def access():
    harness = Harness(
        ops.CharmBase,
        meta=_META,
        config="""
options:
  snap-channel-microovn:
    type: string
    default: ""
""",
    )
    harness.set_leader(True)
    harness.begin()
    harness.add_relation("cluster", "microcloud")
    charm = harness.charm
    yield harness, OVNAccess(charm, DPURelation(charm), ClusterCoordinator(charm))
    harness.cleanup()


@pytest.fixture
def lxd_config(monkeypatch):
    config = {"core.https_address": "[::]:8443"}

    def patch_config(changes):
        for key, value in changes.items():
            if value:
                config[key] = value
            else:
                config.pop(key, None)

    monkeypatch.setattr(lxd_cluster, "server_config", lambda: config.copy())
    monkeypatch.setattr(lxd_cluster, "server_version", lambda: ("6.9", set()))
    monkeypatch.setattr(lxd_cluster, "update_server_config_via_socket", patch_config)
    return config


def _provider(harness, app="dpus-a", *, credentials=_CREDS, grant=True, northbound=_NB):
    rel_id = harness.add_relation("dpus", app)
    secret_id = harness.add_model_secret(app, credentials)
    if grant:
        harness.grant_secret(secret_id, "microcloud")
    harness.update_relation_data(
        rel_id, app, {"ovn-northbound": northbound, "ovn-southbound": _SB, "ovn-client": secret_id}
    )
    return rel_id, secret_id


def test_formation_blocks_before_installing_a_host_microovn(access):
    harness, ovn = access
    harness.update_config({"snap-channel-microovn": "latest/edge"})
    assert ovn.before_formation() is None

    harness.add_relation("dpus", "dpus-a")
    assert ovn.before_formation() == CLEAR_CHANNEL


def test_formation_permits_bird_but_blocks_other_active_services(access):
    harness, ovn = access
    harness.add_relation("dpus", "dpus-a")
    with (
        patch.object(bgp, "installed", return_value=True),
        patch.object(bgp, "services", return_value={bgp.BIRD_SERVICE: (True, True)}) as services,
    ):
        assert ovn.before_formation() is None
        services.return_value["microovn.daemon"] = (False, True)
        assert ovn.before_formation() == STOP_SERVICES


def test_leader_configures_keeps_and_rotates_access(access, lxd_config):
    harness, ovn = access
    _, secret_id = _provider(harness)
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT

    with patch.object(lxd_cluster, "update_server_config_via_socket") as update:
        assert ovn.reconcile() is None
        update.assert_not_called()

    harness.set_secret_content(secret_id, _CREDS | {"client-key": "rotated key"})
    assert ovn.reconcile() is None
    assert lxd_config["network.ovn.client_key"] == "rotated key"


def test_member_application_leader_leaves_cluster_wide_config_to_orchestrator(access, lxd_config):
    harness, ovn = access
    ClusterCoordinator(harness.charm).record_cluster_mode(MODE_MEMBER)
    _provider(harness)

    assert ovn.reconcile() == MEMBER_SOURCE
    assert lxd_config == {"core.https_address": "[::]:8443"}


def test_relation_break_unsets_only_ovn_keys(access, lxd_config):
    harness, ovn = access
    rel_id, _ = _provider(harness)
    assert ovn.reconcile() is None

    harness.remove_relation(rel_id)
    assert ovn.reconcile() is None
    assert lxd_config == {"core.https_address": "[::]:8443"}


def test_southbound_is_applied_after_upgrade_and_unset_on_relation_break(
    access, lxd_config, monkeypatch
):
    harness, ovn = access
    rel_id, _ = _provider(harness)
    assert ovn.reconcile() is None
    key = "network.ovn.southbound_connection"
    assert key not in lxd_config

    monkeypatch.setattr(
        lxd_cluster, "server_version", lambda: ("6.9", {"network_ovn_southbound_connection"})
    )
    assert ovn.reconcile() is None
    assert lxd_config[key] == _SB

    harness.remove_relation(rel_id)
    assert ovn.reconcile() is None
    assert lxd_config == {"core.https_address": "[::]:8443"}


def test_pairing_only_relation_does_not_remove_operator_settings(access, lxd_config):
    harness, ovn = access
    lxd_config.update(_WANT)
    rel_id = harness.add_relation("dpus", "dpus-a")
    assert ovn.reconcile() is None
    harness.remove_relation(rel_id)
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT


def test_waits_until_secret_is_granted_and_complete(access, lxd_config):
    harness, ovn = access
    _, secret_id = _provider(
        harness, grant=False, credentials={"ca-cert": "CA", "client-cert": "certificate"}
    )
    assert isinstance(ovn.reconcile(), Transient)
    harness.grant_secret(secret_id, "microcloud")
    assert isinstance(ovn.reconcile(), Transient)
    assert _WANT.keys().isdisjoint(lxd_config)

    harness.set_secret_content(secret_id, _CREDS)
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT


def test_a_non_leader_leaves_the_settings_until_elected(access, lxd_config):
    harness, ovn = access
    harness.set_leader(False)
    _provider(harness)
    assert ovn.reconcile() is None
    assert _WANT.keys().isdisjoint(lxd_config)

    harness.set_leader(True)
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT


@pytest.mark.parametrize("provider_ready", [False, True])
def test_local_conflict_requires_an_ovn_source(access, lxd_config, provider_ready):
    harness, ovn = access
    _provider(harness, northbound=_NB if provider_ready else "")
    with (
        patch.object(bgp, "installed", return_value=True),
        patch.object(bgp, "services", return_value={"microovn.daemon": (True, True)}),
    ):
        assert ovn.reconcile() == (HOST_CONFLICT if provider_ready else None)
    assert _WANT.keys().isdisjoint(lxd_config)


def test_leader_checks_microovn_on_its_peers(access, lxd_config):
    harness, ovn = access
    source_id, _ = _provider(harness)
    rel = harness.model.get_relation("cluster")
    harness.add_relation_unit(rel.id, "microcloud/1")

    harness.update_relation_data(rel.id, "microcloud/1", {"ovn-host-services": "99:clear"})
    assert isinstance(ovn.reconcile(), Transient)
    harness.update_relation_data(
        rel.id, "microcloud/1", {"ovn-host-services": f"{source_id}:conflict"}
    )
    assert ovn.reconcile() == HOST_CONFLICT
    assert _WANT.keys().isdisjoint(lxd_config)

    harness.update_relation_data(
        rel.id, "microcloud/1", {"ovn-host-services": f"{source_id}:clear"}
    )
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT


def test_duplicate_ovn_sources_block_even_if_one_secret_is_pending(access, lxd_config):
    harness, ovn = access
    _provider(harness)
    other, _ = _provider(harness, "dpus-b", grant=False)
    assert ovn.reconcile() == DPU_CONFLICT
    assert _WANT.keys().isdisjoint(lxd_config)

    harness.remove_relation(other)
    assert ovn.reconcile() is None
    assert {key: lxd_config[key] for key in _WANT} == _WANT


@pytest.mark.parametrize("code", [200, 400, 503])
def test_config_patch_sends_the_key_to_lxd_over_its_unix_socket(tmp_path, monkeypatch, code):
    sock_path = str(tmp_path / "lxd.sock")
    monkeypatch.setattr(lxd_cluster, "_LXD_SOCKET", sock_path)
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_PATCH(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers["Content-Type"], json.loads(raw)))
            self.send_response_only(code)
            self.end_headers()
            with contextlib.suppress(BrokenPipeError):
                self.wfile.write(_CREDS["client-key"].encode())

    with socketserver.UnixStreamServer(sock_path, Handler) as server:
        worker = threading.Thread(target=server.handle_request, daemon=True)
        worker.start()
        if code == 200:
            lxd_cluster.update_server_config_via_socket(_WANT)
        else:
            error = (
                lxd_cluster.LXDClusterUnavailableError
                if code == 503
                else lxd_cluster.LXDClusterError
            )
            with pytest.raises(error, match=f"HTTP {code}") as raised:
                lxd_cluster.update_server_config_via_socket(_WANT)
            assert _CREDS["client-key"] not in str(raised.value)
        worker.join(timeout=3)

    assert requests == [("/1.0", "application/json", {"config": _WANT})]
