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


@pytest.mark.parametrize(("installed", "verb"), [(False, "install"), (True, "refresh")])
def test_install_uses_shared_cohort(installed, verb):
    with patch("snap.is_installed", return_value=installed), patch("snap._run") as mock_run:
        snap.install("lxd", "6/stable")

    mock_run.assert_called_once_with(["snap", verb, "lxd", "--channel", "6/stable", "--cohort=+"])


def test_tracked_channels_reads_snapd():
    body = {
        "result": [
            {"name": "microceph", "tracking-channel": "squid/stable"},
            {"name": "sideloaded"},
        ]
    }
    with patch("snap._get_json", return_value=body):
        assert snap.tracked_channels() == {"microceph": "squid/stable", "sideloaded": ""}


def test_ensure_installed_leaves_installed_snaps_alone():
    with (
        patch("snap.is_installed", side_effect=lambda name: name == "lxd"),
        patch("snap.install") as install,
        patch("snap.hold"),
    ):
        snap.ensure_installed({"lxd": "6/stable", "microcloud": "3/stable", "microovn": ""})

    install.assert_called_once_with("microcloud", "3/stable")
