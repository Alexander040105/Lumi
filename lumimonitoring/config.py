"""Configuration, domain allowlist, and endpoint schedule definitions for Lumi Monitoring."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

# Load local .env file without overriding explicit shell environment variables.
load_dotenv(dotenv_path=ENV_FILE, override=False)

# Strict explicit allowlist of user-owned Lumi domains.
ALLOWED_DOMAINS: frozenset[str] = frozenset(
    {
        "lumi-frontend-xi.vercel.app",
        "lumi-backend-ten.vercel.app",
    }
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    return max(minimum, value)


def assert_allowed_url(url: str, allowed_domains: frozenset[str] = ALLOWED_DOMAINS) -> str:
    """Validate that a target URL uses HTTPS and belongs to the explicit domain allowlist."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        raise ValueError(f"Disallowed URL scheme {parsed.scheme!r} for {url!r}; only https is permitted.")
    hostname = (parsed.hostname or "").lower()
    if hostname not in allowed_domains:
        raise ValueError(
            f"Domain {hostname!r} is not in ALLOWED_DOMAINS ({sorted(allowed_domains)}). "
            "Refusing to target non-allowlisted domain."
        )
    return url.strip()


@dataclass(frozen=True)
class EndpointSpec:
    """Definition of a single monitored endpoint and its rate/timeout policy."""

    name: str
    method: str
    url: str
    timeout_seconds: int = 20
    min_interval_seconds: int = 900
    category: str = "always"  # "always" | "conditional_ai" | "conditional_write"
    enabled: bool = True
    payload: dict[str, Any] | None = None
    requires_auth: bool = False
    notes: str = ""


@dataclass(frozen=True)
class MonitorConfig:
    """Runtime configuration loaded from environment variables."""

    frontend_url: str
    backend_url: str
    bearer_token: str
    vercel_bypass_secret: str
    user_agent: str
    interval_seconds: int
    jitter_max_seconds: int
    standard_timeout_seconds: int
    ai_timeout_seconds: int
    max_retries: int
    retry_backoff_base: float
    circuit_breaker_threshold: int
    circuit_breaker_pause_seconds: int
    conditional_min_interval_seconds: int
    enable_ai_endpoint: bool
    enable_write_endpoints: bool
    log_level: str
    log_file: Path = field(default_factory=lambda: BASE_DIR / "monitor.log")
    csv_file: Path = field(default_factory=lambda: BASE_DIR / "monitor_log.csv")
    state_file: Path = field(default_factory=lambda: BASE_DIR / "monitor_state.json")
    lock_file: Path = field(default_factory=lambda: BASE_DIR / "monitor.lock")
    allowed_domains: frozenset[str] = ALLOWED_DOMAINS

    @classmethod
    def from_env(cls) -> "MonitorConfig":
        """Build and validate configuration from `.env` and environment variables."""
        frontend_url = assert_allowed_url(
            os.getenv("LUMI_FRONTEND_URL", "https://lumi-frontend-xi.vercel.app/ecosim")
        )
        backend_url = assert_allowed_url(
            os.getenv("LUMI_BACKEND_URL", "https://lumi-backend-ten.vercel.app").rstrip("/")
        )
        return cls(
            frontend_url=frontend_url,
            backend_url=backend_url,
            bearer_token=os.getenv("LUMI_BEARER_TOKEN", "").strip(),
            vercel_bypass_secret=os.getenv("VERCEL_PROTECTION_BYPASS", "").strip(),
            user_agent=os.getenv(
                "MONITOR_USER_AGENT",
                "LumiMonitor/1.0 (+https://lumi-frontend-xi.vercel.app; synthetic-monitoring)",
            ).strip(),
            interval_seconds=_env_int("MONITOR_INTERVAL_SECONDS", 900, minimum=60),
            jitter_max_seconds=_env_int("MONITOR_JITTER_MAX_SECONDS", 60, minimum=0),
            standard_timeout_seconds=_env_int("STANDARD_TIMEOUT_SECONDS", 20, minimum=1),
            ai_timeout_seconds=_env_int("AI_TIMEOUT_SECONDS", 60, minimum=5),
            max_retries=_env_int("MAX_RETRIES", 3, minimum=1),
            retry_backoff_base=1.0,
            circuit_breaker_threshold=_env_int("CIRCUIT_BREAKER_THRESHOLD", 5, minimum=1),
            circuit_breaker_pause_seconds=_env_int("CIRCUIT_BREAKER_PAUSE_SECONDS", 1800, minimum=60),
            conditional_min_interval_seconds=_env_int("CONDITIONAL_INTERVAL_SECONDS", 3600, minimum=3600),
            enable_ai_endpoint=_env_bool("ENABLE_AI_ENDPOINT", False),
            enable_write_endpoints=_env_bool("ENABLE_WRITE_ENDPOINTS", False),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )

    def build_endpoints(self) -> list[EndpointSpec]:
        """Return configured endpoints with explicit allowlist validation and approval gates."""
        backend = self.backend_url.rstrip("/")
        endpoints = [
            EndpointSpec(
                name="backend_health",
                method="GET",
                url=assert_allowed_url(f"{backend}/api/v1/health", self.allowed_domains),
                timeout_seconds=self.standard_timeout_seconds,
                min_interval_seconds=self.interval_seconds,
                category="always",
                enabled=True,
                notes="Backend liveness probe (maps to FastAPI /api/v1/health)",
            ),
            EndpointSpec(
                name="backend_energy_data",
                method="GET",
                url=assert_allowed_url(f"{backend}/api/v1/energyhub/overview", self.allowed_domains),
                timeout_seconds=self.standard_timeout_seconds,
                min_interval_seconds=self.interval_seconds,
                category="always",
                enabled=True,
                notes="Read-only energy overview data (EnergyHub)",
            ),
            EndpointSpec(
                name="backend_municipalities",
                method="GET",
                url=assert_allowed_url(f"{backend}/api/v1/ecosim/municipalities", self.allowed_domains),
                timeout_seconds=self.standard_timeout_seconds,
                min_interval_seconds=self.interval_seconds,
                category="always",
                enabled=True,
                notes="Read-only municipality lookup list",
            ),
            EndpointSpec(
                name="frontend_ecosim",
                method="GET",
                url=assert_allowed_url(self.frontend_url, self.allowed_domains),
                timeout_seconds=self.standard_timeout_seconds,
                min_interval_seconds=self.interval_seconds,
                category="always",
                enabled=True,
                notes="Frontend page load check",
            ),
            EndpointSpec(
                name="conditional_ecosim_ai",
                method="POST",
                url=assert_allowed_url(
                    f"{backend}/api/v1/ecosim/?include_ai=true&use_rag=false",
                    self.allowed_domains,
                ),
                timeout_seconds=self.ai_timeout_seconds,
                min_interval_seconds=self.conditional_min_interval_seconds,
                category="conditional_ai",
                enabled=self.enable_ai_endpoint,
                payload={
                    "house_name": "LumiMonitorSyntheticCheck",
                    "municipality": "Quezon City",
                    "electricity_rate": 11.5,
                    "current_electricity_bill": 3500.0,
                    "desired_savings": 0.5,
                    "mode": "municipality",
                },
                requires_auth=False,
                notes="Conditional AI endpoint (<= 1/hr; requires ENABLE_AI_ENDPOINT=true)",
            ),
            EndpointSpec(
                name="conditional_simulations_write",
                method="POST",
                url=assert_allowed_url(f"{backend}/api/v1/simulations", self.allowed_domains),
                timeout_seconds=self.standard_timeout_seconds,
                min_interval_seconds=self.conditional_min_interval_seconds,
                category="conditional_write",
                enabled=self.enable_write_endpoints and bool(self.bearer_token),
                payload={
                    "house_name": "LumiMonitorSyntheticCheck",
                    "municipality": "Quezon City",
                    "monthly_bill": 3500.0,
                    "electricity_rate": 11.5,
                    "desired_savings": 0.5,
                },
                requires_auth=True,
                notes="Conditional write endpoint (<= 1/hr; requires ENABLE_WRITE_ENDPOINTS=true and LUMI_BEARER_TOKEN)",
            ),
        ]
        return endpoints
