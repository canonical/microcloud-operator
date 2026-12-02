# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Shared CPU pool parsing, errors and system commands."""

import re
import subprocess

_SNAP_GROUPS = {
    "microceph": ("cephcpu", "microceph"),
    "microovn": ("ovncpu", "microovn"),
    "lxd": ("lxdcpu", "lxd"),
}
_ID_RANGE = re.compile(r"([0-9]+)(?:-([0-9]+))?")


class CPUPoolError(Exception):
    """Raised when a host CPU pool cannot be applied or verified."""

    def __init__(self, message: str, *, status: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status


def _format_ids(ids: tuple[int, ...], source: str) -> str:
    if not ids or any(type(cpu_id) is not int or cpu_id < 0 for cpu_id in ids):
        raise CPUPoolError(f"Invalid or empty {source}")
    ordered = sorted(ids)
    if len(set(ordered)) != len(ordered):
        raise CPUPoolError(f"Duplicate IDs in {source}")
    return ",".join(map(str, ordered))


def _parse_ids(value: str, source: str) -> frozenset[int]:
    ids: set[int] = set()
    for item in value.split(","):
        match = _ID_RANGE.fullmatch(item)
        if match is None:
            raise CPUPoolError(f"Invalid ID set in {source}: {value!r}")
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if last < first or any(cpu_id in ids for cpu_id in range(first, last + 1)):
            raise CPUPoolError(f"Invalid ID set in {source}: {value!r}")
        ids.update(range(first, last + 1))
    if not ids:
        raise CPUPoolError(f"Empty ID set in {source}")
    return frozenset(ids)


def _run(command: list[str], *, timeout: int = 30) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=timeout
        )
        return result.stdout.strip()
    except FileNotFoundError as exc:
        raise CPUPoolError(f"Command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CPUPoolError(f"Command timed out: {' '.join(command)}") from exc
    except subprocess.CalledProcessError as exc:
        raise CPUPoolError(
            f"Command {' '.join(command)} failed (rc={exc.returncode}): {exc.stderr.strip()}"
        ) from exc
