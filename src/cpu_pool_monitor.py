# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Periodically verify the host CPU pool boundaries and record their status."""

import argparse
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import cpu_pool

DEFAULT_PLAN_PATH = Path("/var/lib/microcloud/cpu-pool-plan.json")
DEFAULT_STATUS_PATH = Path("/run/microcloud/cpu-pool-status.json")
CHECK_INTERVAL_SECONDS = 10

logger = logging.getLogger(__name__)


def _checked_at() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def check_once(plan_path: Path) -> dict[str, object]:
    """Verify all current boundaries and return one local status record."""
    plan = None
    details = []
    try:
        plan = cpu_pool.read_monitor_plan(plan_path)
    except cpu_pool.CPUPoolError as exc:
        errors = [str(exc)]
    else:
        errors = []
        try:
            cpu_pool.verify(plan)
        except cpu_pool.CPUPoolError as exc:
            errors.append(str(exc))
            if exc.status:
                details.append(exc.status)
        try:
            limitations = cpu_pool.check_irq_policy(plan)
        except cpu_pool.CPUPoolError as exc:
            errors.append(str(exc))
        else:
            errors.extend(f"IRQ policy limitation: {item}" for item in limitations)

    record: dict[str, object] = {
        "state": "error" if errors else "ok",
        "checked_at": _checked_at(),
    }
    if plan is not None:
        record["profile_name"] = plan.profile_name
        record["profile_version"] = plan.profile_version
    if errors:
        record["errors"] = errors
        record["reason"] = "; ".join(errors)
        if details:
            record.update(details[0])
    return record


def run_monitor(
    plan_path: Path = DEFAULT_PLAN_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
    interval: float = CHECK_INTERVAL_SECONDS,
) -> None:
    """Write a fresh verification record every ``interval`` seconds."""
    if interval <= 0:
        raise ValueError("Monitor interval must be greater than zero")

    last_result = None
    while True:
        started = time.monotonic()
        record = check_once(plan_path)
        cpu_pool.write_json_atomic(status_path, record)
        result = (record["state"], tuple(record.get("errors", ())))
        if result != last_result:
            if record["state"] == "error":
                logger.error("Host CPU pool verification failed: %s", "; ".join(record["errors"]))
            else:
                logger.info(
                    "Host CPU pool verification succeeded for profile %s",
                    record.get("profile_name"),
                )
            last_result = result
        time.sleep(max(0, interval - (time.monotonic() - started)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan-file", type=Path, default=DEFAULT_PLAN_PATH)
    parser.add_argument("--status-file", type=Path, default=DEFAULT_STATUS_PATH)
    parser.add_argument("--interval", type=float, default=CHECK_INTERVAL_SECONDS)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be greater than zero")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.once:
        record = check_once(args.plan_file)
        cpu_pool.write_json_atomic(args.status_file, record)
        if record["state"] == "error":
            logger.error("Host CPU pool verification failed: %s", "; ".join(record["errors"]))
            return 1
        logger.info(
            "Host CPU pool verification succeeded for profile %s",
            record.get("profile_name"),
        )
        return 0

    run_monitor(args.plan_file, args.status_file, args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
