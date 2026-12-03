# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Snap installation helpers for the microcloud charm (deployment mode).

Installs the MicroCloud component snaps at the configured channels using a
shared cohort so that later refreshes stay synchronized across members, then
holds refreshes to avoid uncoordinated auto-updates.
"""

import http.client
import json
import logging
import re
import socket
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import lxd_cluster

logger = logging.getLogger(__name__)

# The defaults of the "snap-channel-<snap>" options. They must match
# charmcraft.yaml, which a unit test checks. An empty channel leaves that snap
# out of the cluster.
DEFAULT_CHANNEL_LXD = "6/stable"
DEFAULT_CHANNEL_MICROCEPH = "tentacle/stable"
DEFAULT_CHANNEL_MICROOVN = "26.03/stable"
DEFAULT_CHANNEL_MICROCLOUD = "3/stable"

DEFAULT_CHANNELS = {
    "lxd": DEFAULT_CHANNEL_LXD,
    "microceph": DEFAULT_CHANNEL_MICROCEPH,
    "microovn": DEFAULT_CHANNEL_MICROOVN,
    "microcloud": DEFAULT_CHANNEL_MICROCLOUD,
}


def channel(config: Mapping[str, Any], name: str) -> str:
    """Return the configured channel for snap ``name``, or "" if it is left out."""
    return str(config.get(f"snap-channel-{name}", DEFAULT_CHANNELS[name]))


def channels(config: Mapping[str, Any]) -> dict[str, str]:
    """Return the configured channel of every snap, by snap name."""
    return {name: channel(config, name) for name in DEFAULT_CHANNELS}


# Microcluster daemons answer GET /core/1.0 on their control socket with the
# version they report to MicroCloud when a system joins a session.
_CONTROL_SOCKETS = {
    "microcloud": "/var/snap/microcloud/common/state/control.socket",
    "microceph": "/var/snap/microceph/common/state/control.socket",
    "microovn": "/var/snap/microovn/common/state/control.socket",
}
_SNAPD_SOCKET = "/run/snapd.socket"


class SnapError(Exception):
    """Raised when a snap operation fails."""


class QuotaCreationError(SnapError):
    """A quota creation failed, with its ownership determined when possible."""

    def __init__(self, message: str, *, created: bool = False):
        super().__init__(message)
        self.created = created


def _cpu_set_quota_command(group: str, cpu_set: str, snap_name: str | None = None) -> list[str]:
    if not re.fullmatch(r"[a-z][a-z0-9-]*", group) or (
        snap_name is not None and not re.fullmatch(r"[a-z][a-z0-9-]*", snap_name)
    ):
        raise SnapError("Invalid snap quota group or snap name")

    cpu_ids = set()
    for item in cpu_set.split(","):
        if not re.fullmatch(r"[0-9]+", item):
            raise SnapError(f"Invalid CPU set: {cpu_set!r}")
        cpu_id = int(item)
        if cpu_id in cpu_ids:
            raise SnapError(f"Invalid CPU set: {cpu_set!r}")
        cpu_ids.add(cpu_id)

    if not cpu_ids:
        raise SnapError("CPU set cannot be empty")

    command = ["snap", "set-quota", f"--cpu-set={cpu_set}", group]
    if snap_name is not None:
        command.append(snap_name)
    return command


def set_cpu_set_quota(group: str, snap_name: str, cpu_set: str) -> None:
    """Add ``snap_name`` to a quota group with the requested CPU set."""
    _run(_cpu_set_quota_command(group, cpu_set, snap_name))


def update_cpu_set_quota(group: str, cpu_set: str) -> None:
    """Update an existing quota group's CPU set without re-adding its snaps."""
    _run(_cpu_set_quota_command(group, cpu_set))


def create_cpu_set_quota(group: str, snap_name: str, cpu_set: str) -> None:
    """Create a quota, preserving proof of a completed change if watching fails."""
    command = _cpu_set_quota_command(group, cpu_set, snap_name)
    command.insert(2, "--no-wait")
    try:
        change_id = _run(command)
    except (SnapError, OSError) as exc:
        raise QuotaCreationError(f"Cannot submit quota creation: {exc}") from exc
    if not re.fullmatch(r"[0-9]+", change_id):
        raise QuotaCreationError(f"Invalid quota change ID: {change_id!r}")

    watch_error = None
    try:
        _run(["snap", "watch", change_id])
    except (SnapError, OSError) as exc:
        watch_error = exc
    try:
        body = _get_json(_SNAPD_SOCKET, f"/v2/changes/{change_id}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise QuotaCreationError(f"Cannot inspect quota change {change_id}: {exc}") from exc
    change = body.get("result") if isinstance(body, dict) else None
    if not isinstance(change, dict):
        raise QuotaCreationError(f"Invalid quota change {change_id} response")
    tasks = change.get("tasks")
    created = (
        change.get("id") == change_id
        and change.get("kind") == "quota-control"
        and change.get("summary") == "Create quota group"
        and change.get("ready") is True
        and change.get("status") == "Done"
        and isinstance(tasks, list)
        and any(
            isinstance(task, dict)
            and task.get("kind") == "quota-control"
            and task.get("summary") == f'Create quota group "{group}"'
            and task.get("status") == "Done"
            for task in tasks
        )
    )
    if not created:
        raise QuotaCreationError(f"Quota change {change_id} did not prove creation of {group}")
    if watch_error is not None:
        raise QuotaCreationError(
            f"Cannot watch completed quota change {change_id}: {watch_error}", created=True
        ) from watch_error


def quota_groups() -> frozenset[str]:
    """Return all snapd quota group names."""
    try:
        body = _get_json(_SNAPD_SOCKET, "/v2/quotas")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot read snap quota groups: {exc}") from exc
    groups = body.get("result") if isinstance(body, dict) else None
    if not isinstance(groups, list):
        raise SnapError("Cannot read snap quota groups: unexpected response from snapd")

    names = set()
    for group in groups:
        name = group.get("group-name") if isinstance(group, dict) else None
        if not isinstance(name, str) or not name:
            raise SnapError("Cannot read snap quota groups: invalid group in response")
        names.add(name)
    return frozenset(names)


def quota_changes_pending() -> bool:
    """Return whether snapd still has a quota change in progress."""
    try:
        body = _get_json(_SNAPD_SOCKET, "/v2/changes?select=in-progress")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot inspect pending snapd changes: {exc}") from exc
    changes = body.get("result") if isinstance(body, dict) else None
    if not isinstance(changes, list):
        raise SnapError("Cannot inspect pending snapd changes: invalid response")
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("kind"), str):
            raise SnapError("Cannot inspect pending snapd changes: invalid change")
        if change["kind"] == "quota-control":
            return True
    return False


def quota_group_matches(group: str, snap_name: str, cpu_set: str) -> bool:
    """Return whether a quota group still has exactly the expected snap and CPU set."""
    try:
        body = _get_json(_SNAPD_SOCKET, "/v2/quotas")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot inspect snap quota group {group}: {exc}") from exc
    groups = body.get("result") if isinstance(body, dict) else None
    if not isinstance(groups, list):
        raise SnapError("Cannot inspect snap quota group: unexpected response from snapd")

    matches = [
        item for item in groups if isinstance(item, dict) and item.get("group-name") == group
    ]
    if not matches:
        return False
    if len(matches) != 1:
        raise SnapError(f"Cannot inspect snap quota group {group}: duplicate group records")

    details = matches[0]
    constraints = details.get("constraints")
    snaps = details.get("snaps")
    subgroups = details.get("subgroups", [])
    if (
        not isinstance(constraints, dict)
        or not isinstance(snaps, list)
        or not isinstance(subgroups, list)
    ):
        raise SnapError(f"Cannot inspect snap quota group {group}: invalid group details")
    cpu_constraint = constraints.get("cpu-set")
    if cpu_constraint is None:
        return False
    cpus = cpu_constraint.get("cpus") if isinstance(cpu_constraint, dict) else None
    if (
        not isinstance(cpus, list)
        or any(type(cpu) is not int or cpu < 0 for cpu in cpus)
        or len(set(cpus)) != len(cpus)
    ):
        raise SnapError(f"Cannot inspect snap quota group {group}: invalid CPU set")
    expected = cpu_set.split(",")
    if not all(re.fullmatch(r"[0-9]+", cpu) for cpu in expected):
        raise SnapError(f"Invalid CPU set: {cpu_set!r}")
    expected_cpus = [int(cpu) for cpu in expected]
    if len(set(expected_cpus)) != len(expected_cpus):
        raise SnapError(f"Invalid CPU set: {cpu_set!r}")
    return set(cpus) == set(expected_cpus) and snaps == [snap_name] and not subgroups


def _run(cmd: list[str]) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise SnapError(
            f"Command {' '.join(cmd)} failed (rc={exc.returncode}): {exc.stderr.strip()}"
        ) from exc


def is_installed(name: str) -> bool:
    """Return True if the named snap is installed."""
    result = subprocess.run(
        ["snap", "list", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def install(name: str, channel: str) -> None:
    """Install (or refresh to) ``name`` at ``channel`` with a shared cohort.

    Idempotent: if already installed, switches it to the requested channel.
    """
    if is_installed(name):
        logger.debug("snap %s already installed; refreshing to %s", name, channel)
        _run(["snap", "refresh", name, "--channel", channel, "--cohort=+"])
    else:
        logger.info("Installing snap %s from %s", name, channel)
        _run(["snap", "install", name, "--channel", channel, "--cohort=+"])


def hold(name: str) -> None:
    """Hold refreshes for the named snap. Best-effort; logs on failure."""
    try:
        _run(["snap", "refresh", "--hold", name])
    except SnapError as exc:
        logger.warning("Cannot hold refreshes for snap %s: %s", name, exc)


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 10) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _get_json(socket_path: str, path: str) -> object:
    connection = _UnixConnection(socket_path)
    try:
        connection.request("GET", path)
        return json.loads(connection.getresponse().read() or b"{}")
    finally:
        connection.close()


def is_installed_checked(name: str) -> bool:
    """Determine snap installation state without treating snapd errors as absence."""
    if name not in DEFAULT_CHANNELS:
        raise SnapError(f"Invalid snap: {name}")
    try:
        body = _get_json(_SNAPD_SOCKET, f"/v2/snaps/{name}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot inspect {name} installation: {exc}") from exc
    if not isinstance(body, dict):
        raise SnapError(f"Cannot establish installed {name} state")
    result = body.get("result")
    if isinstance(result, dict):
        if body.get("status-code") == 404 and result.get("kind") == "snap-not-found":
            return False
        if body.get("status-code") == 200 and result.get("name") == name:
            return True
    raise SnapError(f"Cannot establish installed {name} state")


def component_install_identity(name: str) -> dict[str, Any] | None:
    """Return snapd's identity and configuration for an installed component."""
    if name not in ("microceph", "microovn"):
        raise SnapError(f"Invalid component: {name}")
    try:
        body = _get_json(_SNAPD_SOCKET, f"/v2/snaps/{name}")
        if (
            isinstance(body, dict)
            and body.get("status-code") == 404
            and isinstance(body.get("result"), dict)
            and body["result"].get("kind") == "snap-not-found"
        ):
            return None
        info = body.get("result") if isinstance(body, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("status-code") != 200
            or not isinstance(info, dict)
            or info.get("name") != name
            or info.get("status") != "active"
            or not all(
                isinstance(info.get(key), str) and info[key]
                for key in ("revision", "install-date", "tracking-channel")
            )
        ):
            raise SnapError(f"Cannot establish installed {name} identity")
        config = _get_json(_SNAPD_SOCKET, f"/v2/snaps/{name}/conf")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot inspect {name} installation: {exc}") from exc
    settings = config.get("result") if isinstance(config, dict) else None
    if (
        not isinstance(config, dict)
        or config.get("status-code") != 200
        or not isinstance(settings, dict)
    ):
        raise SnapError(f"Cannot inspect {name} configuration")
    return {
        "revision": info["revision"],
        "install-date": info["install-date"],
        "tracking-channel": info["tracking-channel"],
        "config": settings,
    }


def check_component_uninitialized(name: str) -> None:
    """Refuse to modify a component with persistent or active cluster identity."""
    if name not in ("microceph", "microovn"):
        raise SnapError(f"Invalid component: {name}")
    state = Path(_CONTROL_SOCKETS[name]).parent
    try:
        if not state.is_dir() or any(
            (state / path).exists()
            for path in ("daemon.yaml", "database/db.bin", "cluster.crt", "cluster.key")
        ):
            raise SnapError(f"Cannot establish that {name} is uninitialized")
        truststore = state / "truststore"
        if not truststore.is_dir() or any(truststore.iterdir()):
            raise SnapError(f"Cannot establish that {name} is uninitialized")
        body = _get_json(_CONTROL_SOCKETS[name], "/core/1.0")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot inspect {name} cluster state: {exc}") from exc
    metadata = body.get("metadata") if isinstance(body, dict) else None
    if (
        not isinstance(body, dict)
        or body.get("status_code") != 200
        or not isinstance(metadata, dict)
        or metadata.get("ready") is not False
        or metadata.get("address") != ""
    ):
        raise SnapError(f"Cannot establish that {name} is uninitialized")


def tracked_channels() -> dict[str, str]:
    """Return the channel each installed snap tracks, "" for one that tracks none.

    Raises SnapError if snapd cannot be read.
    """
    try:
        body = _get_json(_SNAPD_SOCKET, "/v2/snaps")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot read the installed snaps: {exc}") from exc
    snaps = body.get("result") if isinstance(body, dict) else None
    if not isinstance(snaps, list):
        raise SnapError("Cannot read the installed snaps: unexpected response from snapd")
    return {str(item["name"]): str(item.get("tracking-channel", "")) for item in snaps}


def _microcluster_version(name: str) -> str:
    try:
        body = _get_json(_CONTROL_SOCKETS[name], "/core/1.0")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SnapError(f"Cannot read the {name} version: {exc}") from exc
    metadata = body.get("metadata") if isinstance(body, dict) else None
    return str(metadata.get("version", "")) if isinstance(metadata, dict) else ""


def service_version(name: str) -> str:
    """Return the version the ``name`` daemon reports, as MicroCloud compares it.

    These are not snap versions: MicroOVN reports only the OVN major version,
    for example, so builds of the same channel match across architectures.

    Raises SnapError if the daemon cannot be read.
    """
    if name == "lxd":
        try:
            return lxd_cluster.server_version()[0]
        except lxd_cluster.LXDClusterError as exc:
            raise SnapError(f"Cannot read the lxd version: {exc}") from exc
    return _microcluster_version(name)


def service_versions(names: list[str]) -> dict[str, str]:
    """Return the reported version of each daemon in ``names`` that answers."""
    versions: dict[str, str] = {}
    for name in names:
        try:
            version = service_version(name)
        except SnapError as exc:
            logger.info("%s", exc)
            continue
        if version:
            versions[name] = version
    return versions


def version_mismatches(own: dict[str, str], wanted: dict[str, str]) -> dict[str, str]:
    """Return {snap: own version} for each snap in ``wanted`` that ``own`` differs on.

    A snap missing from ``own`` counts as differing, reported as "unknown".
    """
    return {
        name: own.get(name, "unknown")
        for name, version in sorted(wanted.items())
        if own.get(name) != version
    }


def ensure_installed(channels: dict[str, str]) -> None:
    """Install and hold each snap in ``channels`` that is not installed yet.

    Unlike :func:`ensure_snaps`, an installed snap is left alone, so a
    revision the operator has pinned by hand stays put.
    """
    for name, channel in channels.items():
        if channel and not is_installed(name):
            install(name, channel)
            hold(name)


def ensure_snaps(channels: dict[str, str]) -> None:
    """Install and hold all snaps described by ``channels``.

    ``channels`` maps snap name -> channel. Entries with an empty/falsy
    channel are skipped entirely (that component is not deployed).

    Raises
    ------
    SnapError
        If installing a required snap fails.
    """
    for name, channel in channels.items():
        if not channel:
            logger.info("Skipping snap %s (no channel configured)", name)
            continue
        install(name, channel)
        hold(name)
