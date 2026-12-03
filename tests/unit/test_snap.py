# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import snap


def test_default_channels_match_charmcraft_yaml():
    charmcraft = yaml.safe_load((Path(__file__).parents[2] / "charmcraft.yaml").read_text())
    options = charmcraft["config"]["options"]

    assert {
        name: options[f"snap-channel-{name}"]["default"] for name in snap.DEFAULT_CHANNELS
    } == snap.DEFAULT_CHANNELS


def test_channel_falls_back_to_the_default():
    assert snap.channel({}, "microceph") == snap.DEFAULT_CHANNEL_MICROCEPH


def test_an_empty_channel_leaves_the_snap_out():
    assert snap.channel({"snap-channel-microovn": ""}, "microovn") == ""
    assert not snap.channel({"snap-channel-microceph": ""}, "microceph")


def test_channels_lists_every_snap():
    channels = snap.channels({"snap-channel-lxd": "5.21/stable"})

    assert channels == {**snap.DEFAULT_CHANNELS, "lxd": "5.21/stable"}


def test_set_cpu_set_quota_uses_snapd_quota_command():
    with patch.object(snap, "_run") as run:
        snap.set_cpu_set_quota("lxdcpu", "lxd", "2,3,4,5,10,11,12,13")

    run.assert_called_once_with(
        ["snap", "set-quota", "--cpu-set=2,3,4,5,10,11,12,13", "lxdcpu", "lxd"]
    )


def test_update_cpu_set_quota_does_not_readd_snap_to_group():
    with patch.object(snap, "_run") as run:
        snap.update_cpu_set_quota("lxdcpu", "2,3,4")

    run.assert_called_once_with(["snap", "set-quota", "--cpu-set=2,3,4", "lxdcpu"])


@pytest.mark.parametrize(
    ("group", "snap_name", "cpu_set"),
    [
        ("../group", "lxd", "0"),
        ("lxdcpu", "lxd", ""),
        ("lxdcpu", "lxd", "4-2"),
        ("lxdcpu", "lxd", "0,0"),
    ],
)
def test_set_cpu_set_quota_rejects_invalid_values(group, snap_name, cpu_set):
    with pytest.raises(snap.SnapError):
        snap.set_cpu_set_quota(group, snap_name, cpu_set)


def _quota_change(status="Done", *, summary="Create quota group", ready=True):
    return {
        "result": {
            "id": "42",
            "kind": "quota-control",
            "summary": summary,
            "ready": ready,
            "status": status,
            "tasks": [
                {
                    "kind": "quota-control",
                    "summary": 'Create quota group "lxdcpu"',
                    "status": status,
                }
            ],
        }
    }


def test_quota_creation_tracks_completed_change_if_watch_fails():
    with (
        patch.object(snap, "_run", side_effect=["42", snap.SnapError("watch failed")]),
        patch.object(snap, "_get_json", return_value=_quota_change()),
        pytest.raises(snap.QuotaCreationError, match="watch failed") as error,
    ):
        snap.create_cpu_set_quota("lxdcpu", "lxd", "2,3")
    assert error.value.created


@pytest.mark.parametrize(
    "change",
    [
        _quota_change("Error"),
        _quota_change("Doing", ready=False),
        _quota_change(summary="Update quota group"),
    ],
)
def test_quota_creation_does_not_claim_ambiguous_change(change):
    with (
        patch.object(snap, "_run", side_effect=["42", snap.SnapError("watch failed")]),
        patch.object(snap, "_get_json", return_value=change),
        pytest.raises(snap.QuotaCreationError) as error,
    ):
        snap.create_cpu_set_quota("lxdcpu", "lxd", "2,3")
    assert not error.value.created


def test_uninitialized_component_rejects_persistent_cluster_identity(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "truststore").mkdir()
    monkeypatch.setitem(snap._CONTROL_SOCKETS, "microceph", str(state / "control.socket"))
    monkeypatch.setattr(
        snap,
        "_get_json",
        lambda *args: {"status_code": 200, "metadata": {"ready": False, "address": ""}},
    )
    snap.check_component_uninitialized("microceph")
    (state / "daemon.yaml").write_text("name: external\n")
    with pytest.raises(snap.SnapError, match="uninitialized"):
        snap.check_component_uninitialized("microceph")


def test_component_identity_requires_a_definitive_snapd_response(monkeypatch):
    monkeypatch.setattr(
        snap,
        "_get_json",
        lambda *args: {"status-code": 404, "result": {"kind": "snap-not-found"}},
    )
    assert snap.component_install_identity("microceph") is None
    monkeypatch.setattr(snap, "_get_json", lambda *args: {"status-code": 500, "result": {}})
    with pytest.raises(snap.SnapError, match="identity"):
        snap.component_install_identity("microceph")


def test_checked_snap_installation_requires_a_definitive_snapd_response(monkeypatch):
    monkeypatch.setattr(
        snap, "_get_json", lambda *args: {"status-code": 404, "result": {"kind": "snap-not-found"}}
    )
    assert not snap.is_installed_checked("microcloud")
    monkeypatch.setattr(
        snap, "_get_json", lambda *args: {"status-code": 200, "result": {"name": "microcloud"}}
    )
    assert snap.is_installed_checked("microcloud")
    monkeypatch.setattr(snap, "_get_json", lambda *args: {"status-code": 500, "result": {}})
    with pytest.raises(snap.SnapError, match="Cannot establish"):
        snap.is_installed_checked("microcloud")


def test_quota_groups_reads_group_names_from_snapd():
    response = {
        "result": [{"group-name": "cephcpu"}, {"group-name": "lxdcpu"}],
    }
    with patch.object(snap, "_get_json", return_value=response) as get_json:
        groups = snap.quota_groups()

    get_json.assert_called_once_with(snap._SNAPD_SOCKET, "/v2/quotas")
    assert groups == frozenset({"cephcpu", "lxdcpu"})


def test_quota_group_matches_exact_cpu_set_and_snap_membership():
    response = {
        "result": [
            {
                "group-name": "lxdcpu",
                "constraints": {"cpu-set": {"cpus": [2, 3]}},
                "snaps": ["lxd"],
                "subgroups": [],
            }
        ]
    }
    with patch.object(snap, "_get_json", return_value=response):
        assert snap.quota_group_matches("lxdcpu", "lxd", "2,3")
        assert snap.quota_group_matches("lxdcpu", "lxd", "3,2")
        assert not snap.quota_group_matches("lxdcpu", "lxd", "2,4")


def test_quota_group_does_not_match_if_other_snaps_or_subgroups_exist():
    response = {
        "result": [
            {
                "group-name": "lxdcpu",
                "constraints": {"cpu-set": {"cpus": [2, 3]}},
                "snaps": ["lxd", "other"],
                "subgroups": ["child"],
            }
        ]
    }
    with patch.object(snap, "_get_json", return_value=response):
        assert not snap.quota_group_matches("lxdcpu", "lxd", "2,3")


@pytest.mark.parametrize("cpus", ["2,3", [2, True], [2, 2], [2, -1]])
def test_quota_group_rejects_malformed_cpu_set(cpus):
    response = {
        "result": [
            {
                "group-name": "lxdcpu",
                "constraints": {"cpu-set": {"cpus": cpus}},
                "snaps": ["lxd"],
            }
        ]
    }
    with patch.object(snap, "_get_json", return_value=response):
        with pytest.raises(snap.SnapError, match="invalid CPU set"):
            snap.quota_group_matches("lxdcpu", "lxd", "2,3")


@pytest.mark.parametrize(
    ("changes", "pending"),
    [([], False), ([{"kind": "install-snap"}], False), ([{"kind": "quota-control"}], True)],
)
def test_quota_changes_pending(changes, pending):
    with patch.object(snap, "_get_json", return_value={"result": changes}):
        assert snap.quota_changes_pending() is pending


def test_quota_changes_pending_requires_definitive_response():
    with (
        patch.object(snap, "_get_json", return_value={"result": {}}),
        pytest.raises(snap.SnapError, match="invalid response"),
    ):
        snap.quota_changes_pending()
