# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read and validate Linux sysfs values."""

import re
from pathlib import Path

from .models import CPUPlannerError


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError as exc:
        raise CPUPlannerError(f"Cannot read {path}: {exc}") from exc


def _ids(value: str, source: str, *, empty: bool = False) -> frozenset[int]:
    if not value:
        if empty:
            return frozenset()
        raise CPUPlannerError(f"Empty CPU or node list in {source}")
    result: set[int] = set()
    for item in value.split(","):
        if not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", item):
            raise CPUPlannerError(f"Invalid CPU or node list in {source}: {value!r}")
        bounds = item.split("-")
        first, last = int(bounds[0]), int(bounds[-1])
        if first > last:
            raise CPUPlannerError(f"Descending range in {source}: {item!r}")
        ids = set(range(first, last + 1))
        if result & ids:
            raise CPUPlannerError(f"Duplicate IDs in {source}: {item!r}")
        result.update(ids)
    return frozenset(result)


def _read_ids(path: Path, *, empty: bool = False) -> frozenset[int]:
    return _ids(_read(path), str(path), empty=empty)


def _number(path: Path) -> int:
    value = _read(path)
    if not re.fullmatch(r"[0-9]+", value):
        raise CPUPlannerError(f"Invalid non-negative integer in {path}: {value!r}")
    return int(value)
