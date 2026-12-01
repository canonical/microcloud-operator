# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for telling transient problems from ones that need an operator."""

import ops

from problems import Transient, problem_status


def test_a_transient_problem_waits():
    assert problem_status(Transient("Cannot read MicroCloud members")) == ops.WaitingStatus(
        "Cannot read MicroCloud members"
    )


def test_any_other_problem_blocks():
    assert problem_status("bad option") == ops.BlockedStatus("bad option")


def test_a_transient_problem_waits_within_its_limit():
    status = problem_status(Transient("Cannot read MicroCloud members"), lasted=60, limit=420)

    assert status == ops.WaitingStatus("Cannot read MicroCloud members")


def test_a_transient_problem_blocks_once_it_outlasts_its_limit():
    status = problem_status(Transient("Cannot read MicroCloud members"), lasted=421.7, limit=420)

    assert status == ops.BlockedStatus("Cannot read MicroCloud members (for 421s)")
