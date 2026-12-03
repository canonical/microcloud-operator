# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for durable CPU-pool transaction transitions."""

import pytest

from cpu_pools.common import CPUPoolError
from cpu_pools.transactions import TransactionStore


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
