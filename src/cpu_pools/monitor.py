# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Periodically verify the host CPU pool boundaries and record their status."""

import argparse
import json
import logging
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from . import enforcement as cpu_pool
from . import irq, state

DEFAULT_PLAN_PATH = Path("/var/lib/microcloud/cpu-pool-plan.json")
DEFAULT_STATUS_PATH = Path("/run/microcloud/cpu-pool-status.json")
METRICS_ENABLED_PATH = Path("/var/lib/microcloud/cpu-pool-metrics-enabled")
CHECK_INTERVAL_SECONDS = 10
METRICS_HOST = "127.0.0.1"
METRICS_PORT = 9494
METRICS_STALE_AFTER_SECONDS = 3 * CHECK_INTERVAL_SECONDS
METRIC_NAME = "microcloud_host_cpu_plan_valid"

logger = logging.getLogger(__name__)


def _checked_at() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def check_once(plan_path: Path) -> dict[str, object]:
    """Verify all current boundaries and return one local status record."""
    plan = None
    details = []
    warnings = []
    try:
        plan = state.read_monitor_plan(plan_path)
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
            irq_check = irq.check_irq_policy(plan)
        except cpu_pool.CPUPoolError as exc:
            errors.append(str(exc))
        else:
            errors.extend(f"IRQ policy limitation: {item}" for item in irq_check.errors)
            warnings.extend(f"IRQ policy limitation: {item}" for item in irq_check.warnings)

    record: dict[str, object] = {
        "state": "error" if errors else "ok",
        "checked_at": _checked_at(),
    }
    if plan is not None:
        record["profile_name"] = plan.profile_name
        record["profile_version"] = plan.profile_version
    if warnings:
        record["warnings"] = warnings
    if errors:
        record["errors"] = errors
        record["reason"] = "; ".join(errors)
        if details:
            record.update(details[0])
    return record


def plan_valid(status_path: Path, now: datetime | None = None) -> int:
    """Return 1 only when the status file reports a recent successful check."""
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return 0

    if not isinstance(status, dict) or status.get("state") != "ok":
        return 0

    checked_at = status.get("checked_at")
    if not isinstance(checked_at, str):
        return 0

    try:
        checked = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if checked.tzinfo is None:
        return 0

    now = now or datetime.now(timezone.utc)
    age = (now - checked.astimezone(timezone.utc)).total_seconds()
    return int(0 <= age <= METRICS_STALE_AFTER_SECONDS)


def metrics_payload(status_path: Path, now: datetime | None = None) -> bytes:
    """Render the CPU plan health gauge in Prometheus text format."""
    value = plan_valid(status_path, now)
    return (
        f"# HELP {METRIC_NAME} Whether the latest host CPU plan check found no errors.\n"
        f"# TYPE {METRIC_NAME} gauge\n"
        f"{METRIC_NAME} {value}\n"
    ).encode()


class _MetricsHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_metrics_server(
    status_path: Path, address: tuple[str, int] = (METRICS_HOST, METRICS_PORT)
) -> ThreadingHTTPServer:
    """Create the local Prometheus endpoint serving the current status file."""

    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/metrics":
                self.send_error(404)
                return

            body = metrics_payload(status_path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            logger.debug("Metrics request: " + format, *args)

    return _MetricsHTTPServer(address, MetricsHandler)


def enable_metrics() -> None:
    """Allow the monitor to expose metrics while a COS relation exists."""
    METRICS_ENABLED_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_ENABLED_PATH.touch(exist_ok=True)


def disable_metrics() -> None:
    """Disable the metrics endpoint when the COS relation is removed."""
    METRICS_ENABLED_PATH.unlink(missing_ok=True)


def _sync_metrics_server(
    server: ThreadingHTTPServer | None, status_path: Path
) -> ThreadingHTTPServer | None:
    if not METRICS_ENABLED_PATH.exists():
        if server is not None:
            server.shutdown()
            server.server_close()
        return None

    if server is None:
        try:
            server = create_metrics_server(status_path)
        except OSError:
            logger.exception("Cannot start host CPU pool metrics endpoint")
            return None
        Thread(target=server.serve_forever, name="cpu-pool-metrics", daemon=True).start()

    return server


def run_monitor(
    plan_path: Path = DEFAULT_PLAN_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
    interval: float = CHECK_INTERVAL_SECONDS,
) -> None:
    """Write a fresh verification record every ``interval`` seconds."""
    if interval <= 0:
        raise ValueError("Monitor interval must be greater than zero")

    last_result = None
    metrics_server = None
    try:
        while True:
            started = time.monotonic()
            metrics_server = _sync_metrics_server(metrics_server, status_path)
            record = check_once(plan_path)
            state.write_json_atomic(status_path, record)
            result = (
                record["state"],
                tuple(record.get("errors", ())),
                tuple(record.get("warnings", ())),
            )
            if result != last_result:
                if record["state"] == "error":
                    logger.error(
                        "Host CPU pool verification failed: %s", "; ".join(record["errors"])
                    )
                if record.get("warnings"):
                    logger.warning("Host CPU pool limitations: %s", "; ".join(record["warnings"]))
                if record["state"] == "ok" and not record.get("warnings"):
                    logger.info(
                        "Host CPU pool verification succeeded for profile %s",
                        record.get("profile_name"),
                    )
                last_result = result
            time.sleep(max(0, interval - (time.monotonic() - started)))
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()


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
        state.write_json_atomic(args.status_file, record)
        if record["state"] == "error":
            logger.error("Host CPU pool verification failed: %s", "; ".join(record["errors"]))
            if record.get("warnings"):
                logger.warning("Host CPU pool limitations: %s", "; ".join(record["warnings"]))
            return 1
        if record.get("warnings"):
            logger.warning("Host CPU pool limitations: %s", "; ".join(record["warnings"]))
        else:
            logger.info(
                "Host CPU pool verification succeeded for profile %s",
                record.get("profile_name"),
            )
        return 0

    run_monitor(args.plan_file, args.status_file, args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
