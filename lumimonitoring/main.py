"""Core HTTP monitoring client and CLI entrypoint for Lumi Monitoring."""

from __future__ import annotations

import argparse
import logging
import random
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests

from config import EndpointSpec, MonitorConfig
from logger import append_csv_record, format_report, setup_logger
import scheduler as sched
from utils import CircuitBreaker, build_headers, estimate_daily_usage, execute_with_retry, redact_headers

_RUNNING = True


def _stop_handler(_signum: int, _frame: object) -> None:
    global _RUNNING
    _RUNNING = False


def run_dry_run(cfg: MonitorConfig, endpoints: list[EndpointSpec], interval: int) -> int:
    """Print planned requests, redacted headers, and daily quota estimates without sending."""
    usage, warnings = estimate_daily_usage(endpoints, interval)
    sample_headers = redact_headers(
        build_headers(cfg.user_agent, cfg.bearer_token, cfg.vercel_bypass_secret)
    )
    print("=== Lumi Monitoring Dry-Run ===")
    print(f"Allowed Domains : {', '.join(sorted(cfg.allowed_domains))}")
    print(f"Cycle Interval  : {interval}s (jitter 0-{cfg.jitter_max_seconds}s)")
    print(f"Headers         : {sample_headers}")
    print("\nPlanned Endpoints:")
    for ep in endpoints:
        status = "ENABLED" if ep.enabled else "SKIPPED (requires explicit approval flag)"
        print(f"  - [{status}] {ep.name}: {ep.method} {ep.url} (timeout={ep.timeout_seconds}s, min_interval={ep.min_interval_seconds}s)")
    print(f"\nEstimated Daily Volume: {usage['total_daily_requests']} req/day ({usage['cycles_per_day']} cycles/day, AI={usage['ai_daily_requests']}/day)")
    for w in warnings:
        print(f"WARNING: {w}")
    return 0


def run_cycle(
    cfg: MonitorConfig,
    endpoints: list[EndpointSpec],
    breaker: CircuitBreaker,
    logger: logging.Logger,
    force_conditional: bool = False,
) -> int:
    """Execute one monitoring cycle across due endpoints."""
    allowed, pause_rem = breaker.allow_request()
    if not allowed:
        logger.warning("Circuit breaker OPEN; skipping cycle (%.0fs remaining).", pause_rem)
        return 1

    state = sched.load_schedule_state(cfg.state_file)
    now = time.time()
    failures = 0

    with requests.Session() as session:
        for ep in endpoints:
            if not ep.enabled:
                continue
            if ep.category != "always" and not force_conditional:
                if not sched.is_endpoint_due(ep.name, ep.min_interval_seconds, state, now):
                    logger.debug("Skipping %s (hourly cap not reached).", ep.name)
                    continue

            headers = build_headers(
                cfg.user_agent,
                cfg.bearer_token if ep.requires_auth else "",
                cfg.vercel_bypass_secret,
                has_json_body=ep.payload is not None,
            )
            res = execute_with_retry(
                session, ep, headers,
                max_retries=cfg.max_retries, backoff_base=cfg.retry_backoff_base,
                allowed_domains=cfg.allowed_domains, logger=logger,
            )
            if res.success:
                breaker.record_success()
                state["endpoint_last_run"][ep.name] = time.time()
                logger.info("OK   %-26s %s %.1fms (attempts=%d)", ep.name, res.status_code, res.latency_ms, res.attempts)
            else:
                failures += 1
                breaker.record_failure()
                logger.error("FAIL %-26s status=%s err=%s %s", ep.name, res.status_code, res.error_type, res.error_message)

            append_csv_record(
                cfg.csv_file,
                endpoint_name=res.endpoint_name, method=res.method, url=res.url,
                status_code=res.status_code, latency_ms=res.latency_ms,
                success=res.success, attempts=res.attempts,
                error_type=res.error_type, error_message=res.error_message,
                circuit_state=breaker.state,
            )
            if breaker.state == "OPEN":
                logger.error("Circuit breaker tripped OPEN after %d consecutive failures.", breaker.consecutive_failures)
                break

    state["last_cycle_at"] = time.time()
    sched.save_schedule_state(cfg.state_file, state)
    return 0 if failures == 0 else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Lumi legitimate synthetic traffic monitor")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single monitoring cycle and exit")
    mode.add_argument("--loop", action="store_true", help="Run continuously on the configured interval")
    mode.add_argument("--report", action="store_true", help="Print telemetry report from monitor_log.csv")
    mode.add_argument("--install-task", action="store_true", help="Register Windows Task Scheduler job")
    mode.add_argument("--start-task", action="store_true", help="Register (if needed) and start background task")
    mode.add_argument("--stop", action="store_true", help="Stop any running background --loop process")
    mode.add_argument("--uninstall-task", action="store_true", help="Stop monitor and remove Windows Task Scheduler job")
    mode.add_argument("--task-status", action="store_true", help="Inspect Windows Task Scheduler status")
    parser.add_argument("--interval", type=int, default=None, help="Override interval in seconds (default: 900)")
    parser.add_argument("--dry-run", action="store_true", help="Print planned requests without sending traffic")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = MonitorConfig.from_env()
    interval = max(60, args.interval) if args.interval is not None else cfg.interval_seconds
    endpoints = cfg.build_endpoints()

    if args.install_task:
        ok, msg = sched.register_task(Path(__file__), interval_minutes=max(1, interval // 60))
        print(msg)
        return 0 if ok else 1
    if args.start_task:
        ok, msg = sched.register_task(Path(__file__), interval_minutes=max(1, interval // 60))
        print(msg)
        if not ok:
            return 1
        ok2, msg2 = sched.start_task()
        print(msg2)
        return 0 if ok2 else 1
    if args.stop:
        ok, msg = sched.stop_running_loop(cfg.lock_file)
        print(msg)
        return 0 if ok else 1
    if args.uninstall_task:
        _, stop_msg = sched.stop_running_loop(cfg.lock_file)
        ok, msg = sched.unregister_task()
        print(f"{stop_msg}\n{msg}".strip())
        return 0 if ok else 1
    if args.task_status:
        ok, msg = sched.query_task()
        print(msg)
        return 0 if ok else 1
    if args.report:
        _, warnings = estimate_daily_usage(endpoints, interval)
        print(format_report(cfg.csv_file, quota_warnings=warnings))
        return 0
    if args.dry_run:
        return run_dry_run(cfg, endpoints, interval)

    logger = setup_logger(cfg.log_file, cfg.log_level)
    breaker = CircuitBreaker(cfg.circuit_breaker_threshold, cfg.circuit_breaker_pause_seconds, cfg.state_file)
    if not args.loop:
        return run_cycle(cfg, endpoints, breaker, logger)

    if not sched.acquire_instance_lock(cfg.lock_file):
        logger.warning("Another Lumi Monitoring --loop instance is already running; exiting.")
        return 0

    signal.signal(signal.SIGINT, _stop_handler)
    signal.signal(signal.SIGTERM, _stop_handler)
    logger.info("Starting Lumi Monitoring loop (interval=%ds, jitter=0-%ds)", interval, cfg.jitter_max_seconds)
    try:
        while _RUNNING:
            if sched.needs_catch_up(sched.load_schedule_state(cfg.state_file), interval):
                run_cycle(cfg, endpoints, breaker, logger)
            sleep_for = interval + random.uniform(0, cfg.jitter_max_seconds)
            deadline = time.time() + sleep_for
            while _RUNNING and time.time() < deadline:
                time.sleep(min(5.0, max(0.1, deadline - time.time())))
    finally:
        sched.release_instance_lock(cfg.lock_file)
        logger.info("Lumi Monitoring loop stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
