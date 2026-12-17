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


def test_each_snap_has_a_file_resource():
    charmcraft = yaml.safe_load((Path(__file__).parents[2] / "charmcraft.yaml").read_text())

    assert {
        name: resource["type"] for name, resource in charmcraft["resources"].items()
    } == dict.fromkeys(snap.DEFAULT_CHANNELS, "file")


@pytest.mark.parametrize(("revision", "verb"), [("", "install"), ("38611", "refresh")])
def test_install_uses_shared_cohort(revision, verb):
    with patch("snap.revision", return_value=revision), patch("snap._run") as mock_run:
        snap.install("lxd", "6/stable")

    mock_run.assert_called_once_with(["snap", verb, "lxd", "--channel", "6/stable", "--cohort=+"])


def test_install_replaces_a_revision_that_came_from_a_file():
    """snapd refuses to refresh one to a channel unless it is told to."""
    with patch("snap.revision", return_value="x1"), patch("snap._run") as mock_run:
        snap.install("lxd", "6/stable")

    mock_run.assert_called_once_with(
        ["snap", "refresh", "lxd", "--channel", "6/stable", "--cohort=+", "--amend"]
    )


def test_revision_reads_snap_list():
    listing = "Name  Version  Rev  Tracking  Publisher  Notes\nlxd  6.9  x2  6/stable  -  -\n"
    with patch("snap.subprocess.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = listing
        assert snap.revision("lxd") == "x2"
        run.return_value.returncode = 1
        run.return_value.stdout = ""
        assert snap.revision("lxd") == ""


def test_runs_file_compares_the_installed_revision_with_the_file(tmp_path):
    (tmp_path / "lxd_x1.snap").write_bytes(b"a build")
    same = tmp_path / "same.snap"
    same.write_bytes(b"a build")
    other = tmp_path / "other.snap"
    other.write_bytes(b"another build")

    with patch("snap._SNAPD_SNAPS", tmp_path):
        with patch("snap.revision", return_value="x1"):
            assert snap.runs_file("lxd", same)
            assert not snap.runs_file("lxd", other)
        # A revision whose file cannot be read, and a snap that is not installed.
        with patch("snap.revision", return_value="38611"):
            assert not snap.runs_file("lxd", same)
        with patch("snap.revision", return_value=""):
            assert not snap.runs_file("lxd", same)


def test_install_file_installs_the_channel_revision_first():
    """A file alone gets none of the interface connections the store grants."""
    path = Path("/resources/microovn.snap")
    with (
        patch("snap.runs_file", return_value=False),
        patch("snap.revision", return_value=""),
        patch("snap._run") as mock_run,
    ):
        snap.install_file("microovn", "26.03/stable", path)

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["snap", "install", "microovn", "--channel", "26.03/stable", "--cohort=+"],
        ["snap", "install", "--dangerous", "/resources/microovn.snap"],
    ]


def test_install_file_goes_over_an_installed_revision():
    path = Path("/resources/microovn.snap")
    with (
        patch("snap.runs_file", return_value=False),
        patch("snap.revision", return_value="1193"),
        patch("snap._run") as mock_run,
    ):
        snap.install_file("microovn", "26.03/stable", path)

    mock_run.assert_called_once_with(
        ["snap", "install", "--dangerous", "/resources/microovn.snap"]
    )


def test_install_file_leaves_the_file_it_already_runs():
    with patch("snap.runs_file", return_value=True), patch("snap._run") as mock_run:
        snap.install_file("microovn", "26.03/stable", Path("/resources/microovn.snap"))

    mock_run.assert_not_called()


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
        snap.ensure_installed({"lxd": "6/stable", "microcloud": "3/stable", "microovn": ""}, {})

    install.assert_called_once_with("microcloud", "3/stable")


def test_ensure_installed_installs_an_attached_file_over_an_installed_snap():
    files = {"lxd": Path("/resources/lxd.snap"), "microovn": Path("/resources/microovn.snap")}
    with (
        patch("snap.is_installed", return_value=True),
        patch("snap.install") as install,
        patch("snap.install_file") as install_file,
        patch("snap.hold") as hold,
    ):
        snap.ensure_installed({"lxd": "6/stable", "microcloud": "3/stable", "microovn": ""}, files)

    install_file.assert_called_once_with("lxd", "6/stable", Path("/resources/lxd.snap"))
    install.assert_not_called()
    hold.assert_called_once_with("lxd")


def test_ensure_snaps_installs_a_file_where_one_is_attached():
    """And leaves a snap with no channel out, whether or not it has a file."""
    files = {"lxd": Path("/resources/lxd.snap"), "microovn": Path("/resources/microovn.snap")}
    with (
        patch("snap.install") as install,
        patch("snap.install_file") as install_file,
        patch("snap.hold") as hold,
    ):
        snap.ensure_snaps({"lxd": "6/stable", "microcloud": "3/stable", "microovn": ""}, files)

    install_file.assert_called_once_with("lxd", "6/stable", Path("/resources/lxd.snap"))
    install.assert_called_once_with("microcloud", "3/stable")
    assert [call.args[0] for call in hold.call_args_list] == ["lxd", "microcloud"]


def test_services_parses_snap_services_output():
    stdout = (
        "Service         Startup   Current   Notes\n"
        "microovn.bird   enabled   active    -\n"
        "microovn.daemon disabled  inactive  -\n"
    )
    with patch("subprocess.run") as run:
        run.return_value.stdout = stdout
        assert snap.services("microovn") == {
            "microovn.bird": (True, True),
            "microovn.daemon": (False, False),
        }

    with patch("subprocess.run", side_effect=OSError("no snap")), pytest.raises(snap.SnapError):
        snap.services("microovn")


_CONNECTIONS = (
    "Interface  Plug                Slot        Notes\n"
    "block-devices  microceph:block-devices  :block-devices  -\n"
    "{dm_crypt}\n"
)


@pytest.mark.parametrize(
    ("line", "connected"),
    [
        ("dm-crypt  microceph:dm-crypt  :dm-crypt  manual", True),
        ("dm-crypt  microceph:dm-crypt  -  -", False),
        ("", False),
    ],
)
def test_plug_connected(line, connected):
    with patch("snap._run", return_value=_CONNECTIONS.format(dm_crypt=line)) as run:
        assert snap.plug_connected("microceph:dm-crypt") is connected
    run.assert_called_once_with(["snap", "connections", "microceph"])
