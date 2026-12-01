# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Problems the charm reports, and which of them need an operator.

Most problems need an operator: a bad option, a missing relation, LXD refusing
a change. A cluster that does not answer usually does not: while any member
joins, MicroCloud and LXD on the other members cannot answer for a moment, and
the next hook tries again. Those are reported as waiting, until they outlast the
time a join can take.
"""

import ops


class Transient(str):
    """A problem that clears without an operator, such as a cluster that does not answer."""


def problem_status(problem: str, lasted: float = 0, limit: float | None = None) -> ops.StatusBase:
    """Return the status to report ``problem`` with.

    A transient problem waits until it has lasted ``limit`` seconds, then blocks:
    a stopped daemon or a lost quorum does not clear on its own.
    """
    if not isinstance(problem, Transient):
        return ops.BlockedStatus(problem)
    if limit is None or lasted < limit:
        return ops.WaitingStatus(problem)
    return ops.BlockedStatus(f"{problem} (for {int(lasted)}s)")
