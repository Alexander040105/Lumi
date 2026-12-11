"""HTTP helpers, ethical headers, exponential-backoff retries, circuit breaker, and quota estimation."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import requests

from config import ALLOWED_DOMAINS, EndpointSpec, assert_allowed_url

TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Conservative daily free-tier reference budgets for sanity alerts.
DAILY_QUOTA_BUDGETS = {
    "vercel_invocations_daily": 30000,   # ~1M/month Hobby plan
    "supabase_requests_daily": 15000,    # Conservative daily read budget
    "gemini_requests_daily": 50,         # Conservative daily AI budget
}


def build_headers(
    user_agent: str,
    bearer_token: str = "",
    bypass_secret: str = "",
    has_json_body: bool = False,
) -> dict[str, str]:
    """Construct transparent synthetic-monitoring HTTP headers."""
    headers = {
        "User-Agent": user_agent,
        "X-Synthetic-Traffic": "true",
        "Accept": "application/json, text/html;q=0.9",
        "Cache-Control": "no-cache",
    }
    if has_json_body:
        headers["Content-Type"] = "application/json"
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if bypass_secret:
        headers["x-vercel-protection-bypass"] = bypass_secret
    return headers


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Mask sensitive header values for safe console/log output."""
    masked = dict(headers)
    for key in ("Authorization", "x-vercel-protection-bypass"):
        if key in masked and masked[key]:
            masked[key] = "***REDACTED***"
    return masked


class CircuitBreaker:
    """Pause requests for 30 minutes after 5 consecutive failures."""

    def __init__(
        self,
        failure_threshold: int = 5,
        pause_seconds: int = 1800,
        state_file: Path | None = None,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.pause_seconds = pause_seconds
        self.state_file = state_file
        self.consecutive_failures = 0
        self.opened_at: float | None = None
        self.state = "CLOSED"
        self._load()

    def _load(self) -> None:
        if not self.state_file or not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            cb = data.get("circuit_breaker", {})
            self.consecutive_failures = int(cb.get("consecutive_failures", 0))
            self.opened_at = cb.get("opened_at")
            self.state = str(cb.get("state", "CLOSED"))
        except Exception:
            pass

    def save(self) -> None:
        if not self.state_file:
            return
        payload: dict[str, Any] = {}
        if self.state_file.exists():
            try:
                payload = json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
        payload["circuit_breaker"] = {
            "consecutive_failures": self.consecutive_failures,
            "opened_at": self.opened_at,
            "state": self.state,
        }
        self.state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def allow_request(self, now: float | None = None) -> tuple[bool, float]:
        """Return (allowed, remaining_pause_seconds)."""
        ts = now if now is not None else time.time()
        if self.state == "CLOSED":
            return True, 0.0
        if self.state == "OPEN":
            elapsed = ts - (self.opened_at or ts)
            if elapsed >= self.pause_seconds:
                self.state = "HALF_OPEN"
                self.save()
                return True, 0.0
            return False, max(0.0, self.pause_seconds - elapsed)
        return True, 0.0

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None
        self.state = "CLOSED"
        self.save()

    def record_failure(self, now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        self.consecutive_failures += 1
        if self.state == "HALF_OPEN" or self.consecutive_failures >= self.failure_threshold:
            self.state = "OPEN"
            self.opened_at = ts
        self.save()


@dataclass
class RequestResult:
    """Outcome of a single HTTP endpoint check after retries."""

    endpoint_name: str
    method: str
    url: str
    status_code: int
    latency_ms: float
    success: bool
    attempts: int
    error_type: str = ""
    error_message: str = ""


def execute_with_retry(
    session: requests.Session,
    spec: EndpointSpec,
    headers: dict[str, str],
    *,
    max_retries: int = 3,
    backoff_base: float = 1.0,
    allowed_domains: frozenset[str] = ALLOWED_DOMAINS,
    logger: logging.Logger | None = None,
) -> RequestResult:
    """Execute an HTTP request against an allowlisted URL with exponential backoff."""
    url = assert_allowed_url(spec.url, allowed_domains)
    last_status = 0
    last_err_type = ""
    last_err_msg = ""
    last_latency = 0.0

    for attempt in range(1, max_retries + 1):
        started = time.perf_counter()
        try:
            response = session.request(
                method=spec.method,
                url=url,
                headers=headers,
                json=spec.payload,
                timeout=spec.timeout_seconds,
                allow_redirects=True,
            )
            last_latency = (time.perf_counter() - started) * 1000.0
            last_status = response.status_code

            if 200 <= response.status_code < 400:
                return RequestResult(
                    endpoint_name=spec.name,
                    method=spec.method,
                    url=url,
                    status_code=response.status_code,
                    latency_ms=last_latency,
                    success=True,
                    attempts=attempt,
                )

            last_err_type = f"http_{response.status_code}"
            last_err_msg = response.text.strip().replace("\n", " ")[:200]
            if response.status_code not in TRANSIENT_STATUS_CODES:
                break
        except requests.Timeout as exc:
            last_latency = (time.perf_counter() - started) * 1000.0
            last_status = 0
            last_err_type = "timeout"
            last_err_msg = str(exc)
        except requests.RequestException as exc:
            last_latency = (time.perf_counter() - started) * 1000.0
            last_status = 0
            last_err_type = type(exc).__name__
            last_err_msg = str(exc)

        if attempt < max_retries:
            delay = backoff_base * (2 ** (attempt - 1))  # 1s, 2s, 4s
            if logger:
                logger.warning(
                    "Retry %d/%d for %s after %s (sleep %.1fs)",
                    attempt,
                    max_retries,
                    spec.name,
                    last_err_type,
                    delay,
                )
            time.sleep(delay)

    return RequestResult(
        endpoint_name=spec.name,
        method=spec.method,
        url=url,
        status_code=last_status,
        latency_ms=last_latency,
        success=False,
        attempts=attempt,
        error_type=last_err_type,
        error_message=last_err_msg,
    )


def estimate_daily_usage(
    endpoints: Iterable[EndpointSpec],
    interval_seconds: int,
) -> tuple[dict[str, Any], list[str]]:
    """Estimate daily request volume and flag disproportionate or quota-risk endpoints."""
    eps = list(endpoints)
    cycles_per_day = 86400.0 / max(1, interval_seconds)
    per_endpoint: dict[str, int] = {}
    ai_daily = 0
    total_daily = 0

    for ep in eps:
        if not ep.enabled:
            per_endpoint[ep.name] = 0
            continue
        effective_interval = max(interval_seconds, ep.min_interval_seconds)
        count = int(round(86400.0 / effective_interval))
        per_endpoint[ep.name] = count
        total_daily += count
        if ep.category == "conditional_ai":
            ai_daily += count

    warnings: list[str] = []
    if ai_daily > DAILY_QUOTA_BUDGETS["gemini_requests_daily"]:
        warnings.append(
            f"Gemini AI daily estimate ({ai_daily}) exceeds safe threshold ({DAILY_QUOTA_BUDGETS['gemini_requests_daily']}/day)."
        )
    if total_daily > DAILY_QUOTA_BUDGETS["vercel_invocations_daily"]:
        warnings.append(
            f"Total daily requests ({total_daily}) exceed Vercel safe daily threshold ({DAILY_QUOTA_BUDGETS['vercel_invocations_daily']})."
        )
    if total_daily > 0:
        for ep in eps:
            share = per_endpoint[ep.name] / total_daily
            if ep.enabled and ep.category != "always" and share > 0.30:
                warnings.append(
                    f"Conditional endpoint {ep.name} accounts for {share:.0%} of daily traffic."
                )

    summary = {
        "cycles_per_day": round(cycles_per_day, 1),
        "total_daily_requests": total_daily,
        "ai_daily_requests": ai_daily,
        "per_endpoint": per_endpoint,
    }
    return summary, warnings
