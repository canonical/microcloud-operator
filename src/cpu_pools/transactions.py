# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Persist CPU-pool transactions independently of live host controls."""

import json
import os
from pathlib import Path

from .common import CPUPoolError
from .state import write_json_atomic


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

    def remove(self) -> None:
        """Remove an existing transaction; repeated removal is safe."""
        self._check_path()
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            raise CPUPoolError(f"Cannot remove CPU pool {self.label} state: {exc}") from exc
        if self.path.parent.exists():
            self._sync_directory()
