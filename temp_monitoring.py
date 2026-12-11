\"\"\"Main Monitoring Framework for Lumi Endpoints.\"\"\"\

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

import redis.asyncio as redis
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

load_dotenv()

CIRCUIT_BREAKER_FAILURES = 5
READ_INTERVAL = 15 * 60  # 15 minutes
WRITE_INTERVAL = 60 * 60  # 1 hour
REDIS_URL = "rediss://default:guest@localhost:6379"


class MonitoringFramework:
    \"\"\"
    Main monitoring framework that orchestrates circuit breaker,
    retry logic, and health checks.
    
    Supports read-only operations (every 15min) and write-heavy
    operations (hourly scheduling).
    
    Example usage:
        monitor = MonitoringFramework()
        
        monitor.register_endpoint(
            endpoint="https://api.example.com/health",
            schedule_type="read-only",
            max_fails=5,
            recover_timeout=30 * 60
        )
    \"\"\"\

    def __init__(self, redis_url: str = REDIS_URL):
        self.redis_url = redis_url
        
        # Store endpoints with monitoring configuration
        self.endpoints = {}
        
        # Metrics tracking
        self.total_checks = 0
        self.passed_checks = 0
        self.failed_checks = 0
        
    async def register_endpoint(
        self, 
        endpoint: str,
        schedule_type: str = "read-only",
        max_fails: int = 5,
        recover_timeout: int = 30 * 60
    ) -> None:
        \"\"\"Register an endpoint for monitoring.\"\"\"
        if schedule_type == "read-only":
            interval = READ_INTERVAL
        elif schedule_type == "write-heavy":
            interval = WRITE_INTERVAL
        else:
            raise ValueError(f"Unknown schedule type: {schedule_type}")
        
        self.endpoints[endpoint] = {
            "circuit_breaker": CircuitBreaker(failures_threshold=max_fails),
            "schedule_type": schedule_type,
            "interval": interval,
            "last_check_time": time.time(),
            "next_check_time": time.time() + interval,
        }
        
        logger.info("[%s] Endpoint registered: schedule=%s", 
                   endpoint, schedule_type)

    async def check_endpoint(self, endpoint: str) -> HealthCheckResult:
        \"\"\"Check an endpoint with circuit breaker.\"\"\"
        if endpoint not in self.endpoints:
            logger.warning("Endpoint not registered")
        
        # Get or create the circuit breaker
        if endpoint not in self.endpoints:
            cb = CircuitBreaker(failures_threshold=CIRCUIT_BREAKER_FAILURES)
        else:
            cb = self.endpoints[endpoint].get("circuit_breaker")
        
        try:
            state = cb.get_state()
            can_proceed = await cb.allow_request()
            
            if not can_proceed:
                logger.warning(
                    "Circuit is OPEN - skipping endpoint check for %s",
                    endpoint
                )
                
        except Exception as e:
            logger.error("Health check failed for %s: %s", 
                        endpoint, e)
        
        return HealthCheckResult(passed=False, message=str(e))


class ScheduledMonitor(MonitoringFramework):
    \"\"\"Scheduled monitoring framework.\"\"\"

    def __init__(self):
        super().__init__()

    async def run(self) -> None:
        \"\"\"Main scheduler loop.\"\"\"
        try:
            while True:
                now = time.time()
                
                for endpoint, config in self.endpoints.items():
                    next_check_time = config["next_check_time"]
                    interval = config["interval"]
                    
                    if now >= next_check_time:
                        await self._execute_endpoint_check(endpoint)
                        
                        timestamp = time.time()
                        config["last_check_time"] = timestamp
                        config["next_check_time"] = timestamp + interval
                        
                await asyncio.sleep(10)
                
        except asyncio.CancelledError:
            logger.info("Monitor stopped")


class CircuitBreaker:
    \"\"\"Circuit breaker for failure handling.\"\"\"

    def __init__(self, failures_threshold: int = 5):
        self.failure_threshold = failures_threshold
        self.failure_count = 0
        self.state = "CLOSED"
        
    async def record_success(self) -> None:
        self.failure_count = 0
        
    async def record_failure(self) -> None:
        self.failure_count += 1
        
    async def allow_request(self) -> bool:
        \"\"\"Check if request should be allowed.\"\"\"
        now = time.time()
        
        # CLOSED state - always allow
        if self.state == "CLOSED":
            return True
            
        # OPEN state - reject all requests
        if self.state == "OPEN":
            return False
            
        # HALF_OPEN state - allow limited traffic
        return True

    def get_state(self) -> str:
        \"\"\"Get current circuit breaker state.\"\"\"
        return self.state


@dataclass
class HealthCheckResult:
    \"\"\"Result of a health check operation.\"\"\"
    passed: bool = True
    message: str = ""
    timestamp: float = 0.0
    latency_ms: float = 0.0
