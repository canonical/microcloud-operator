# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Persist CPU-pool transactions independently of live host controls."""

import json
import os
from pathlib import Path

from .common import CPUPoolError
from .state import write_json_atomic

MAINTENANCE_PHASES = (
    "prepared",
    "lxd-stopped",
    "old-irqs-restored",
    "irqs-applied",
    "applied",
)


class TransactionStore:
    """Durably store one CPU-pool transaction."""

    def __init__(self, path: Path, label: str):
        self.path = path
        self.label = label

    def _check_path(self) -> None:
        if self.path.is_symlink():
            raise CPUPoolError(f"CPU pool {self.label} state is a symlink: {self.path}")

    def _sync_directory(self) -> None:
        try:
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise CPUPoolError(f"Cannot sync CPU pool state directory: {exc}") from exc

    def read(self) -> object:
        """Read a transaction; callers validate the specific schema."""
        self._check_path()
        try:
            return json.loads(self.path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CPUPoolError(f"Cannot read CPU pool {self.label} state: {exc}") from exc

    def write(self, data: dict, *, create: bool = False) -> None:
        """Atomically persist state and make its directory entry durable."""
        self._check_path()
        write_json_atomic(self.path, data, overwrite=not create)
        self._sync_directory()

    def advance(self, data: dict, phase: str, phases: tuple[str, ...]) -> None:
        """Persist a forward transition; retries never move a phase backwards."""
        current = data.get("phase")
        if current not in phases or phase not in phases:
            raise CPUPoolError(f"Invalid CPU pool {self.label} phase")
        current_index, next_index = phases.index(current), phases.index(phase)
        if next_index not in (current_index, current_index + 1):
            raise CPUPoolError(
                f"Invalid CPU pool {self.label} phase transition: {current} to {phase}"
            )
        if next_index > current_index:
            updated = {**data, "phase": phase}
            self.write(updated)
            data["phase"] = phase
        else:
            self.write(data)

    def remove(self) -> None:
        """Remove an existing transaction; repeated removal is safe."""
        self._check_path()
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            raise CPUPoolError(f"Cannot remove CPU pool {self.label} state: {exc}") from exc
        if self.path.parent.exists():
            self._sync_directory()
