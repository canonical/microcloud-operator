# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the "lxd_dpu" relation with the DPUs in this unit's host."""

import base64
import json
import subprocess
from datetime import datetime, timezone
from unittest.mock import patch

import ops
import ops.testing
import pytest

import lxd_cluster
from dpu_relation import DPURelation

_META = """
name: microcloud
provides:
  dpus:
    interface: lxd_dpu
"""

_CLUSTER = "fd2b:5d1a:7c93:101::10"


def _token(
    name="node-1-dpu-0",
    expires_at="2026-12-10T18:00:00.123456789Z",
    address=f"[{_CLUSTER}]:8443",
):
    data = {
        "client_name": name,
        "secret": "s3cr3t",
        "expires_at": expires_at,
        "addresses": [address],
    }
    return base64.b64encode(json.dumps(data).encode()).decode()


class FakeLXD:
    """Constituents and join tokens of the local LXD member."""

    def __init__(self):
        self.constituents: list[lxd_cluster.Constituent] = []
        self.issued: list[str] = []
        self.removed: list[str] = []
        self.conflicts: set[str] = set()
        self.token_address: str = f"[{_CLUSTER}]:8443"

    def trust(self, name, member="node-1", reachable=True):
        self.constituents.append(
            lxd_cluster.Constituent(name, member, "[fd2b::15]:8443", True, reachable)
        )

    def remove_constituent(self, name):
        self.removed.append(name)
        self.constituents = [c for c in self.constituents if c.name != name]

    def add_constituent(self, name):
        if name in self.conflicts:
            raise lxd_cluster.ConstituentConflictError(f'A constituent named "{name}" exists')
        self.issued.append(name)
        return _token(name, address=self.token_address)


@pytest.fixture
def lxd():
    fake = FakeLXD()
    with (
        patch.object(lxd_cluster, "constituents", side_effect=lambda: list(fake.constituents)),
        patch.object(lxd_cluster, "add_constituent", side_effect=fake.add_constituent),
        patch.object(lxd_cluster, "remove_constituent", side_effect=fake.remove_constituent),
    ):
        yield fake


@pytest.fixture
def harness():
    harness = ops.testing.Harness(ops.CharmBase, meta=_META)
    harness.begin()
    yield harness
    harness.cleanup()


def _relate(harness, *dpus):
    rel_id = harness.add_relation("dpus", "microcloud-dpu")
    for index, data in enumerate(dpus):
        unit = f"microcloud-dpu/{index}"
        harness.add_relation_unit(rel_id, unit)
        harness.update_relation_data(rel_id, unit, data)
    return rel_id


def _dpu(name="node-1-dpu-0", host="node-1", **extra):
    return {"name": name, "host": host, "address": "[fd2b::15]:8443", **extra}


def _local(harness, rel_id):
    return harness.get_relation_data(rel_id, harness.charm.unit)


def _tokens(harness, rel_id):
    return json.loads(_local(harness, rel_id).get("tokens", "{}"))


def test_publishes_the_member_and_cluster_address(harness, lxd):
    rel_id = _relate(harness)

    DPURelation(harness.charm).reconcile("node-1", _CLUSTER)

    assert _local(harness, rel_id) == {"member": "node-1", "cluster-address": _CLUSTER}


def test_pairs_units_from_multiple_applications_and_cleans_up_only_the_removed_one(harness, lxd):
    first = _relate(harness, _dpu())
    second = harness.add_relation("dpus", "dpus-b")
    harness.add_relation_unit(second, "dpus-b/0")
    harness.update_relation_data(second, "dpus-b/0", _dpu("node-1-dpu-1"))
    relation = DPURelation(harness.charm)
    relation.reconcile("node-1", _CLUSTER)

    assert _tokens(harness, first).keys() == {"microcloud-dpu/0"}
    assert _tokens(harness, second).keys() == {"dpus-b/0"}

    harness.remove_relation(first)
    assert relation.pending_cleanup()
    relation.reconcile("node-1", _CLUSTER)
    assert not relation.pending_cleanup()
    assert lxd.removed == ["node-1-dpu-0"]
    assert _tokens(harness, second).keys() == {"dpus-b/0"}


def test_an_unbound_cluster_binding_publishes_no_cluster_address(harness, lxd):
    rel_id = _relate(harness)
    harness.update_relation_data(
        rel_id, harness.charm.unit.name, {"member": "node-1", "cluster-address": "10.0.0.10"}
    )

    DPURelation(harness.charm).reconcile("node-1", "")

    assert _local(harness, rel_id) == {"member": "node-1"}


def test_issues_a_token_in_a_secret_granted_to_that_dpu_only(harness, lxd):
    rel_id = _relate(harness, _dpu(), _dpu("node-1-dpu-1"))

    DPURelation(harness.charm).reconcile("node-1", _CLUSTER)

    assert lxd.issued == ["node-1-dpu-0", "node-1-dpu-1"]
    tokens = _tokens(harness, rel_id)
    secret = harness.model.get_secret(label="lxd-dpu-token-node-1-dpu-0")
    assert secret.get_info().id == tokens["microcloud-dpu/0"]
    assert secret.get_content(refresh=True) == {"token": _token("node-1-dpu-0")}
    assert secret.get_info().expires == datetime(
        2026, 12, 10, 18, 0, 0, 123456, tzinfo=timezone.utc
    )
    assert harness.get_secret_grants(tokens["microcloud-dpu/0"], rel_id) == {"microcloud-dpu/0"}


def test_skips_dpus_of_other_members(harness, lxd):
    rel_id = _relate(harness, _dpu("node-2-dpu-0", host="node-2"))

    DPURelation(harness.charm).reconcile("node-1", _CLUSTER)

    assert lxd.issued == []
    assert "tokens" not in _local(harness, rel_id)


def test_a_pending_token_is_not_issued_again(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)

    dpus.reconcile("node-1", _CLUSTER)

    assert lxd.issued == ["node-1-dpu-0"]
    assert list(_tokens(harness, rel_id)) == ["microcloud-dpu/0"]


def test_a_pending_token_is_revoked_and_reissued_when_pairing_address_changes(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    old_secret_id = _tokens(harness, rel_id)["microcloud-dpu/0"]

    lxd.token_address = "10.22.2.10:8443"
    dpus.reconcile("node-1", "10.22.2.10")

    assert lxd.removed == ["node-1-dpu-0"]
    assert lxd.issued == ["node-1-dpu-0", "node-1-dpu-0"]
    new_secret_id = _tokens(harness, rel_id)["microcloud-dpu/0"]
    assert new_secret_id != old_secret_id
    with pytest.raises(ops.SecretNotFoundError):
        harness.model.get_secret(id=old_secret_id).get_content()
    new_token = harness.model.get_secret(id=new_secret_id).get_content(refresh=True)["token"]
    assert lxd_cluster.token_addresses(new_token) == ["10.22.2.10:8443"]
    assert _local(harness, rel_id)["cluster-address"] == "10.22.2.10"


def test_changing_pairing_address_does_not_remove_an_already_trusted_constituent(harness, lxd):
    _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    lxd.trust("node-1-dpu-0")

    lxd.token_address = "10.22.2.10:8443"
    dpus.reconcile("node-1", "10.22.2.10")

    assert lxd.removed == []
    assert lxd.issued == ["node-1-dpu-0"]


def test_a_joined_dpu_has_its_secret_removed(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    secret_id = _tokens(harness, rel_id)["microcloud-dpu/0"]
    lxd.trust("node-1-dpu-0")
    harness.update_relation_data(rel_id, "microcloud-dpu/0", {"joined": "true"})

    assert dpus.reconcile("node-1", _CLUSTER) == []
    assert "tokens" not in _local(harness, rel_id)
    with pytest.raises(ops.SecretNotFoundError):
        harness.model.get_secret(id=secret_id).get_content()


def test_a_trusted_dpu_keeps_its_secret_until_it_reports_joined(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    lxd.trust("node-1-dpu-0")

    dpus.reconcile("node-1", _CLUSTER)

    assert list(_tokens(harness, rel_id)) == ["microcloud-dpu/0"]


def _joined(harness, lxd, *dpus):
    """Relate DPUs and take each through a successful join."""
    rel_id = _relate(harness, *dpus)
    relation = DPURelation(harness.charm)
    relation.reconcile("node-1", _CLUSTER)
    for index, data in enumerate(dpus):
        lxd.trust(data["name"])
        harness.update_relation_data(rel_id, f"microcloud-dpu/{index}", {"joined": "true"})
    relation.reconcile("node-1", _CLUSTER)
    return rel_id, relation


def test_a_departed_dpu_has_its_constituent_removed(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu(), _dpu("node-1-dpu-1"))

    harness.remove_relation_unit(rel_id, "microcloud-dpu/1")
    dpus.reconcile("node-1", _CLUSTER)

    assert lxd.removed == ["node-1-dpu-1"]
    assert [c.name for c in lxd.constituents] == ["node-1-dpu-0"]


def test_a_dpu_departing_with_a_pending_token_has_it_removed(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)

    harness.remove_relation_unit(rel_id, "microcloud-dpu/0")
    dpus.reconcile("node-1", _CLUSTER)

    assert "tokens" not in _local(harness, rel_id)
    with pytest.raises(ops.SecretNotFoundError):
        harness.model.get_secret(label="lxd-dpu-token-node-1-dpu-0")


def test_removing_the_relation_removes_every_constituent(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu(), _dpu("node-1-dpu-1"))

    harness.remove_relation(rel_id)
    assert dpus.pending_cleanup()
    dpus.reconcile("node-1", _CLUSTER)

    assert sorted(lxd.removed) == ["node-1-dpu-0", "node-1-dpu-1"]
    assert not dpus.pending_cleanup()


def test_removing_the_relation_continues_after_one_removal_fails(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu(), _dpu("node-1-dpu-1"))
    harness.remove_relation(rel_id)

    def remove(name):
        if name == "node-1-dpu-0":
            raise lxd_cluster.LXDClusterError("boom")
        lxd.remove_constituent(name)

    with patch.object(lxd_cluster, "remove_constituent", side_effect=remove):
        notes = dpus.reconcile("node-1", _CLUSTER)

    assert notes == ["cannot remove DPU node-1-dpu-0"]
    assert lxd.removed == ["node-1-dpu-1"]
    assert dpus.pending_cleanup()

    assert dpus.reconcile("node-1", _CLUSTER) == []
    assert lxd.removed == ["node-1-dpu-1", "node-1-dpu-0"]
    assert not dpus.pending_cleanup()


def test_a_dpu_that_forgot_its_pairing_is_paired_again(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu())

    # refresh-pairing on the DPU clears joined.
    harness.update_relation_data(rel_id, "microcloud-dpu/0", {"joined": ""})
    dpus.reconcile("node-1", _CLUSTER)

    assert lxd.removed == ["node-1-dpu-0"]
    assert lxd.issued == ["node-1-dpu-0", "node-1-dpu-0"]
    assert list(_tokens(harness, rel_id)) == ["microcloud-dpu/0"]


def test_a_dpu_removed_in_lxd_is_not_paired_again(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu())

    lxd.constituents.clear()
    notes = dpus.reconcile("node-1", _CLUSTER)

    assert notes == ["DPU node-1-dpu-0 not in LXD; run refresh-pairing on microcloud-dpu/0"]
    assert lxd.issued == ["node-1-dpu-0"]
    assert "tokens" not in _local(harness, rel_id)


def test_a_renamed_dpu_has_its_old_constituent_removed(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu())

    harness.update_relation_data(
        rel_id, "microcloud-dpu/0", {"name": "node-1-dpu-9", "joined": ""}
    )
    dpus.reconcile("node-1", _CLUSTER)

    assert lxd.removed == ["node-1-dpu-0"]
    assert lxd.issued[-1] == "node-1-dpu-9"


def test_a_lost_token_is_recovered_from_its_secret(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    secret_id = _tokens(harness, rel_id)["microcloud-dpu/0"]
    # A hook issued the token, then failed before it recorded the secret.
    harness.update_relation_data(rel_id, harness.charm.unit.name, {"tokens": ""})
    lxd.conflicts.add("node-1-dpu-0")

    dpus.reconcile("node-1", _CLUSTER)

    assert _tokens(harness, rel_id) == {"microcloud-dpu/0": secret_id}


def test_an_lxd_error_on_one_dpu_does_not_stop_the_others(harness, lxd):
    rel_id, dpus = _joined(harness, lxd, _dpu(), _dpu("node-1-dpu-1"))
    for index in (0, 1):
        harness.update_relation_data(rel_id, f"microcloud-dpu/{index}", {"joined": ""})

    def remove(name):
        if name == "node-1-dpu-0":
            raise lxd_cluster.LXDClusterError("boom")
        lxd.remove_constituent(name)

    with patch.object(lxd_cluster, "remove_constituent", side_effect=remove):
        notes = dpus.reconcile("node-1", _CLUSTER)

    assert list(_tokens(harness, rel_id)) == ["microcloud-dpu/1"]
    assert notes == ["cannot pair DPU node-1-dpu-0"]


def test_a_taken_name_is_skipped(harness, lxd):
    lxd.conflicts.add("node-1-dpu-0")
    rel_id = _relate(harness, _dpu())

    notes = DPURelation(harness.charm).reconcile("node-1", _CLUSTER)

    assert "tokens" not in _local(harness, rel_id)
    assert notes == ["DPU name node-1-dpu-0 is taken"]


def test_an_unreachable_dpu_is_reported(harness, lxd):
    _, dpus = _joined(harness, lxd, _dpu(), _dpu("node-1-dpu-1"))
    lxd.constituents[1].reachable = False

    assert dpus.reconcile("node-1", _CLUSTER) == ["DPU node-1-dpu-1 unreachable"]


def test_two_dpus_with_one_name_get_one_token(harness, lxd):
    rel_id = _relate(harness, _dpu(), _dpu())

    notes = DPURelation(harness.charm).reconcile("node-1", _CLUSTER)

    assert notes == ["DPUs microcloud-dpu/0 and microcloud-dpu/1 share a name"]
    assert lxd.issued == ["node-1-dpu-0"]
    assert list(_tokens(harness, rel_id)) == ["microcloud-dpu/0"]


def test_an_expired_token_is_dropped_and_issued_again(harness, lxd):
    rel_id = _relate(harness, _dpu())
    dpus = DPURelation(harness.charm)
    dpus.reconcile("node-1", _CLUSTER)
    secret = harness.model.get_secret(id=_tokens(harness, rel_id)["microcloud-dpu/0"])

    assert dpus.expired(secret)
    assert "tokens" not in _local(harness, rel_id)

    dpus.reconcile("node-1", _CLUSTER)
    assert lxd.issued == ["node-1-dpu-0", "node-1-dpu-0"]


def test_remove_constituent_ignores_a_missing_one():
    error = lxd_cluster.LXDClusterError("lxc query DELETE ... failed: Error: Not Found")

    with patch.object(lxd_cluster, "_query", side_effect=error):
        lxd_cluster.remove_constituent("node-1-dpu-0")


@pytest.mark.parametrize(
    "stderr",
    [
        'Error: A constituent named "node-1-dpu-0" already exists',
        'Error: A constituent token for "node-1-dpu-0" is already pending',
    ],
)
def test_add_constituent_reports_a_conflict(stderr):
    error = subprocess.CalledProcessError(1, ["lxc"], "", stderr)

    with (
        patch("subprocess.run", side_effect=error),
        pytest.raises(lxd_cluster.ConstituentConflictError),
    ):
        lxd_cluster.add_constituent("node-1-dpu-0")


@pytest.mark.parametrize("token", ["not base64!", base64.b64encode(b"{}").decode()])
def test_token_expiry_rejects_a_bad_token(token):
    with pytest.raises(lxd_cluster.LXDClusterError):
        lxd_cluster.token_expiry(token)
