"""Rotating file logging, append-only CSV telemetry, and CLI report generation."""

from __future__ import annotations

import csv
import logging
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
LOG_BACKUP_COUNT = 3

CSV_HEADERS = [
    "timestamp_utc",
    "endpoint_name",
    "method",
    "url",
    "status_code",
    "latency_ms",
    "success",
    "attempts",
    "error_type",
    "error_message",
    "circuit_state",
]


def setup_logger(log_file: Path, level: str = "INFO") -> logging.Logger:
    """Configure rotating file logger (5MB x 3) and UTF-8 console output."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("lumimonitoring")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream = sys.stdout
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    console_handler = logging.StreamHandler(stream)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger


def append_csv_record(
    csv_file: Path,
    *,
    endpoint_name: str,
    method: str,
    url: str,
    status_code: int,
    latency_ms: float,
    success: bool,
    attempts: int,
    error_type: str,
    error_message: str,
    circuit_state: str,
    timestamp_utc: str | None = None,
) -> None:
    """Append a single telemetry row to monitor_log.csv (creating headers if needed)."""
    csv_file.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_file.exists() or csv_file.stat().st_size == 0
    ts = timestamp_utc or datetime.now(timezone.utc).isoformat(timespec="seconds")

    with csv_file.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(CSV_HEADERS)
        writer.writerow(
            [
                ts,
                endpoint_name,
                method,
                url,
                status_code,
                round(latency_ms, 2),
                str(success).lower(),
                attempts,
                error_type,
                error_message[:250],
                circuit_state,
            ]
        )


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile on a pre-sorted list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + frac * (sorted_values[high] - sorted_values[low])


def format_report(csv_file: Path, quota_warnings: Iterable[str] = ()) -> str:
    """Build a human-readable summary report from monitor_log.csv."""
    if not csv_file.exists() or csv_file.stat().st_size == 0:
        return f"No telemetry recorded yet at {csv_file}. Run --once first."

    by_endpoint: dict[str, list[dict[str, str]]] = defaultdict(list)
    errors: Counter[str] = Counter()
    total_rows = 0
    total_ok = 0

    with csv_file.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            total_rows += 1
            ep = row.get("endpoint_name", "unknown")
            by_endpoint[ep].append(row)
            ok = row.get("success", "").lower() == "true"
            if ok:
                total_ok += 1
            else:
                code = row.get("status_code", "0")
                err_type = row.get("error_type", "unknown") or "unknown"
                errors[f"HTTP {code} ({err_type})"] += 1

    if total_rows == 0:
        return f"CSV file {csv_file} contains no data rows yet."

    overall_rate = (total_ok / total_rows) * 100.0
    lines = [
        "=== Lumi Monitoring Telemetry Report ===",
        f"CSV Source      : {csv_file}",
        f"Total Requests  : {total_rows} (Success: {total_ok}, Failed: {total_rows - total_ok}, Rate: {overall_rate:.1f}%)",
        "",
        f"{'Endpoint':<30} {'Count':>6} {'Success%':>9} {'p50(ms)':>9} {'p95(ms)':>9} {'Max(ms)':>9}",
        "-" * 78,
    ]

    for ep in sorted(by_endpoint):
        rows = by_endpoint[ep]
        ep_ok = sum(1 for r in rows if r.get("success", "").lower() == "true")
        latencies = sorted(
            float(r["latency_ms"])
            for r in rows
            if r.get("latency_ms") and float(r["latency_ms"]) > 0
        )
        p50 = _percentile(latencies, 50)
        p95 = _percentile(latencies, 95)
        mx = max(latencies) if latencies else 0.0
        rate = (ep_ok / len(rows)) * 100.0
        lines.append(
            f"{ep:<30} {len(rows):>6} {rate:>8.1f}% {p50:>9.1f} {p95:>9.1f} {mx:>9.1f}"
        )

    lines.append("")
    lines.append("Error Summary:")
    if errors:
        for label, count in errors.most_common():
            lines.append(f"  - {label}: {count}")
    else:
        lines.append("  - None recorded")

    warnings = list(quota_warnings)
    if warnings:
        lines.append("")
        lines.append("Quota Warnings:")
        for w in warnings:
            lines.append(f"  - {w}")

    return "\n".join(lines)
