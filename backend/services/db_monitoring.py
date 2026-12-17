from collections import Counter
from dataclasses import dataclass, field
import logging
import os
from threading import Lock, local
from time import perf_counter

from pymongo import monitoring

from services.performance_metrics import TimingSummary


logger = logging.getLogger(__name__)
DEFAULT_SLOW_COMMAND_MS = 100
COMMAND_NAMES = frozenset({
    "aggregate", "count", "delete", "distinct", "find", "findandmodify",
    "getmore", "insert", "ping", "update",
})
CHECKOUT_FAILURE_REASONS = frozenset({"timeout", "poolClosed", "connectionError"})


@dataclass
class PoolUsage:
    capacity: int
    ready: set[int] = field(default_factory=set)
    checked_out: set[int] = field(default_factory=set)


class MongoPerformanceMonitor(monitoring.CommandListener, monitoring.ConnectionPoolListener):
    """Collect bounded summaries from synchronous PyMongo listener callbacks."""

    def __init__(self, slow_command_ms: int):
        self.slow_command_ms = slow_command_ms
        self._lock = Lock()
        self._checkout = local()
        self._pools: dict[tuple[str, int], PoolUsage] = {}
        self._closed = False
        self._peak_pool_utilization = 0.0
        self._commands: dict[tuple[str, str], TimingSummary] = {}
        self._slow_commands = Counter()
        self._checkout_failures = Counter()
        self._checkout_success = TimingSummary()
        self._checkout_failure = TimingSummary()
        self._ping: dict[str, TimingSummary] = {}
        self._pool_clears = 0

    def started(self, _event):
        pass

    def succeeded(self, event):
        self._observe_command(event, "ok")

    def failed(self, event):
        self._observe_command(event, "failed")

    def _observe_command(self, event, outcome: str):
        name = event.command_name.lower()
        key = (name if name in COMMAND_NAMES else "other", outcome)
        milliseconds = event.duration_micros / 1000
        with self._lock:
            timing = self._commands.get(key)
            if timing is None:
                timing = self._commands[key] = TimingSummary()
            timing.observe(milliseconds)
            if milliseconds >= self.slow_command_ms:
                self._slow_commands[key] += 1

    def observe_ping(self, outcome: str, milliseconds: float):
        with self._lock:
            timing = self._ping.get(outcome)
            if timing is None:
                timing = self._ping[outcome] = TimingSummary()
            timing.observe(milliseconds)

    def pool_created(self, event):
        with self._lock:
            if not self._closed:
                self._pools[event.address] = PoolUsage(event.options.get("maxPoolSize", 100))

    def pool_ready(self, _event):
        pass

    def pool_cleared(self, _event):
        with self._lock:
            self._pool_clears += 1

    def pool_closed(self, event):
        with self._lock:
            self._pools.pop(event.address, None)

    def connection_created(self, _event):
        pass

    def connection_ready(self, event):
        with self._lock:
            pool = self._pools.get(event.address)
            if pool is not None:
                pool.ready.add(event.connection_id)

    def connection_closed(self, event):
        with self._lock:
            pool = self._pools.get(event.address)
            if pool is not None:
                pool.ready.discard(event.connection_id)
                pool.checked_out.discard(event.connection_id)

    def connection_check_out_started(self, _event):
        # PyMongo 4.5 emits start and completion synchronously on the checkout thread.
        self._checkout.started_at = perf_counter()

    def _checkout_milliseconds(self):
        started_at = getattr(self._checkout, "started_at", None)
        self._checkout.started_at = None
        return (perf_counter() - started_at) * 1000 if started_at is not None else None

    def connection_check_out_failed(self, event):
        elapsed = self._checkout_milliseconds()
        reason = event.reason if event.reason in CHECKOUT_FAILURE_REASONS else "other"
        with self._lock:
            self._checkout_failures[reason] += 1
            if elapsed is not None:
                self._checkout_failure.observe(elapsed)

    def connection_checked_out(self, event):
        elapsed = self._checkout_milliseconds()
        with self._lock:
            if elapsed is not None:
                self._checkout_success.observe(elapsed)
            pool = self._pools.get(event.address)
            if pool is not None:
                pool.checked_out.add(event.connection_id)
                if pool.capacity:
                    self._peak_pool_utilization = max(
                        self._peak_pool_utilization, len(pool.checked_out) / pool.capacity
                    )

    def connection_checked_in(self, event):
        with self._lock:
            pool = self._pools.get(event.address)
            if pool is not None:
                pool.checked_out.discard(event.connection_id)

    def close_client(self):
        # PyMongo 4.5 client shutdown resets pools without emitting PoolClosed.
        with self._lock:
            self._closed = True
            self._pools.clear()

    def snapshot(self):
        """Reset window counters while retaining current pool gauges."""
        with self._lock:
            pools = self._pools.values()
            gauges = {
                "pools": len(self._pools),
                "ready_connections": sum(len(pool.ready) for pool in pools),
                "checked_out": sum(len(pool.checked_out) for pool in pools),
                "pool_capacity": sum(pool.capacity for pool in pools),
                "peak_single_pool_utilization_pct": round(self._peak_pool_utilization * 100, 2),
            }
            self._peak_pool_utilization = max(
                (len(pool.checked_out) / pool.capacity for pool in pools if pool.capacity),
                default=0.0,
            )
            commands, self._commands = self._commands, {}
            slow, self._slow_commands = self._slow_commands, Counter()
            failures, self._checkout_failures = self._checkout_failures, Counter()
            success_time, self._checkout_success = self._checkout_success, TimingSummary()
            failure_time, self._checkout_failure = self._checkout_failure, TimingSummary()
            ping, self._ping = self._ping, {}
            clears, self._pool_clears = self._pool_clears, 0
        return {
            **gauges,
            "commands": [
                {"command": name, "outcome": outcome, "slow": slow[(name, outcome)], **timing.summary()}
                for (name, outcome), timing in commands.items()
            ],
            "slow_threshold_ms": self.slow_command_ms,
            "checkout_ok": success_time.summary(),
            "checkout_failed": failure_time.summary(),
            "checkout_failures_by_reason": dict(failures),
            "ping_wall": {outcome: timing.summary() for outcome, timing in ping.items()},
            "pool_clears": clears,
        }

    def report(self):
        logger.info("mongo_performance_summary %s", self.snapshot())


def configure_mongo_monitor():
    if os.getenv("MONGODB_PERFORMANCE_MONITORING_ENABLED", "").strip().lower() != "true":
        return None
    try:
        threshold = int(os.getenv("MONGODB_SLOW_COMMAND_MS", str(DEFAULT_SLOW_COMMAND_MS)))
        if not 1 <= threshold <= 60_000:
            raise ValueError
    except ValueError:
        logger.warning("Invalid MongoDB slow command threshold; using the default")
        threshold = DEFAULT_SLOW_COMMAND_MS
    return MongoPerformanceMonitor(threshold)
