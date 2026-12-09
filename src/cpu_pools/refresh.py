# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Coordinate CPU-managed snap refreshes and their verification."""

import fcntl
import http.client
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import UUID

import snap

from .common import CPUPoolError
from .transactions import TransactionStore

_MARKER = Path("/var/lib/microcloud/cpu-pool-refresh-pending")
_LOCK = Path("/var/lib/microcloud/cpu-pool-refresh.lock")
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_TIMEOUT = 600


@dataclass(frozen=True)
class _RefreshState:
    boot_id: str
    names: tuple[str, ...]
    channels: dict[str, str]
    phase: str


@contextmanager
def _lock() -> Iterator[int]:
    """Keep the lock in an interrupted snap client until that client exits."""
    try:
        _LOCK.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK.open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CPUPoolError("A CPU-managed snap refresh is still running") from exc
            yield lock.fileno()
    except OSError as exc:
        raise CPUPoolError(f"Cannot lock CPU-managed snap refresh: {exc}") from exc


def _boot_id() -> str:
    try:
        return str(UUID(_BOOT_ID.read_text().strip()))
    except (OSError, UnicodeError, ValueError) as exc:
        raise CPUPoolError(f"Cannot read boot ID for CPU-managed snap refresh: {exc}") from exc


def _state() -> _RefreshState | None:
    try:
        mode = _MARKER.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CPUPoolError(f"Cannot inspect CPU-managed snap refresh marker: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise CPUPoolError(f"Invalid CPU-managed snap refresh marker: {_MARKER}")
    data = TransactionStore(_MARKER, "refresh").read()
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or not isinstance(data.get("boot_id"), str)
        or data.get("phase") not in ("pending", "completed")
        or not isinstance(data.get("names"), list)
        or not data["names"]
        or any(
            not isinstance(name, str) or name not in snap.DEFAULT_CHANNELS
            for name in data["names"]
        )
        or len(set(data["names"])) != len(data["names"])
        or not isinstance(data.get("channels"), dict)
        or not set(data["channels"]) <= set(snap.DEFAULT_CHANNELS)
        or any(not isinstance(channel, str) for channel in data["channels"].values())
        or any(not data["channels"].get(name) for name in data["names"])
    ):
        raise CPUPoolError("Invalid CPU-managed snap refresh state")
    try:
        boot_id = str(UUID(data["boot_id"]))
    except ValueError as exc:
        raise CPUPoolError("Invalid CPU-managed snap refresh boot ID") from exc
    return _RefreshState(boot_id, tuple(data["names"]), data["channels"], data["phase"])


def _write_state(state: _RefreshState, *, create: bool = False) -> None:
    TransactionStore(_MARKER, "refresh").write(
        {"schema_version": 1, **asdict(state)}, create=create
    )


def _snapd_changes_pending() -> bool:
    try:
        body = snap._get_json(snap._SNAPD_SOCKET, "/v2/changes?select=in-progress")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise CPUPoolError(f"Cannot inspect pending snapd changes: {exc}") from exc
    changes = (
        body.get("result") if isinstance(body, dict) and body.get("status-code") == 200 else None
    )
    if not isinstance(changes, list) or any(not isinstance(change, dict) for change in changes):
        raise CPUPoolError("Cannot inspect pending snapd changes: invalid response")
    return bool(changes)


def refresh(names: list[str], channels: dict[str, str]) -> None:
    """Refresh managed snaps and persist proof that all clients succeeded."""
    with _lock() as lock_fd:
        if _state() is not None:
            raise CPUPoolError("Previous CPU-managed snap refresh still requires verification")
        if (
            not names
            or len(set(names)) != len(names)
            or not set(channels) <= set(snap.DEFAULT_CHANNELS)
            or any(not isinstance(channel, str) for channel in channels.values())
            or any(name not in channels or not channels[name] for name in names)
        ):
            raise CPUPoolError("Invalid CPU-managed snap refresh inputs")
        state = _RefreshState(_boot_id(), tuple(names), channels.copy(), "pending")
        _write_state(state, create=True)
        _refresh(state, lock_fd)


def _refresh(state: _RefreshState, lock_fd: int) -> None:
    for name in state.names:
        try:
            subprocess.run(
                ["snap", "refresh", name, "--channel", state.channels[name], "--cohort=+"],
                capture_output=True,
                text=True,
                check=True,
                pass_fds=(lock_fd,),
                timeout=_TIMEOUT,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise snap.SnapError(f"Cannot refresh {name}: {exc}") from exc
        snap.hold(name)
    _write_state(replace(state, phase="completed"))


def verify_pending(verify: Callable[[], None]) -> None:
    """Run verification before clearing a successfully completed refresh."""
    if _state() is None:
        return
    with _lock():
        # A killed client may have sent a request that snapd has not registered yet.
        state = _state()
        if state is None:
            return
        if state.phase != "completed":
            raise CPUPoolError(
                "Snap refresh completion is unknown; operator recovery is required "
                f"(refresh marker: {_MARKER})"
            )
        if _snapd_changes_pending():
            raise CPUPoolError("A snapd change is still running")
        verify()
        TransactionStore(_MARKER, "refresh").remove()


def require_pending() -> None:
    """Reject recovery when no valid refresh transaction exists."""
    if _state() is None:
        raise CPUPoolError("No CPU-managed snap refresh requires recovery")


def recover(verify: Callable[[dict[str, str]], None]) -> None:
    """Retry an interrupted refresh after reboot and verify the resulting policy."""
    with _lock() as lock_fd:
        state = _state()
        if state is None:
            raise CPUPoolError("No CPU-managed snap refresh requires recovery")
        if state.phase == "pending":
            boot_id = _boot_id()
            if boot_id == state.boot_id:
                raise CPUPoolError(
                    "Reboot the host before recovering the interrupted snap refresh"
                )
            try:
                subprocess.run(
                    [
                        "snap",
                        "refresh",
                        "--hold",
                        *(name for name, channel in state.channels.items() if channel),
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    pass_fds=(lock_fd,),
                    timeout=_TIMEOUT,
                )
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                raise snap.SnapError(f"Cannot hold managed snap refreshes: {exc}") from exc
            if _snapd_changes_pending():
                raise CPUPoolError("A snapd change is still running")
            state = replace(state, boot_id=boot_id)
            _write_state(state)
            _refresh(state, lock_fd)
        if _snapd_changes_pending():
            raise CPUPoolError("A snapd change is still running")
        verify(state.channels)
        TransactionStore(_MARKER, "refresh").remove()
