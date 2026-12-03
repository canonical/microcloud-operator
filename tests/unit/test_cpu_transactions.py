# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for durable CPU-pool transaction transitions."""

import pytest

from cpu_pools.common import CPUPoolError
from cpu_pools.transactions import MAINTENANCE_PHASES, TransactionStore


def test_maintenance_transitions_are_ordered_and_idempotent(tmp_path):
    store = TransactionStore(tmp_path / "maintenance", "maintenance")
    data = {"phase": "prepared", "target": "unchanged"}
    store.write(data, create=True)
    store.advance(data, "lxd-stopped", MAINTENANCE_PHASES)
    store.advance(data, "lxd-stopped", MAINTENANCE_PHASES)
    assert store.read() == {"phase": "lxd-stopped", "target": "unchanged"}

    for phase in ("prepared", "applied", "unknown"):
        with pytest.raises(CPUPoolError, match="phase"):
            store.advance(data, phase, MAINTENANCE_PHASES)
    assert store.read()["phase"] == "lxd-stopped"
    store.remove()
    store.remove()


def test_transaction_store_refuses_symlinks(tmp_path):
    target = tmp_path / "target"
    target.write_text("untouched")
    path = tmp_path / "maintenance"
    path.symlink_to(target)
    store = TransactionStore(path, "maintenance")

    for operation in (store.read, lambda: store.write({}), store.remove):
        with pytest.raises(CPUPoolError, match="symlink"):
            operation()
    assert target.read_text() == "untouched"


def test_interrupted_transition_can_be_reloaded(tmp_path, monkeypatch):
    store = TransactionStore(tmp_path / "maintenance", "maintenance")
    data = {"phase": "prepared"}
    store.write(data, create=True)

    def fail_sync():
        raise CPUPoolError("injected sync failure")

    monkeypatch.setattr(store, "_sync_directory", fail_sync)
    with pytest.raises(CPUPoolError, match="sync failure"):
        store.advance(data, "lxd-stopped", MAINTENANCE_PHASES)
    assert data["phase"] == "prepared"
    reloaded = TransactionStore(store.path, "maintenance").read()
    assert reloaded["phase"] == "lxd-stopped"
