"""Dashboard-local retry schedules. No threads, probes on read, or persistent state."""

from dataclasses import dataclass
from datetime import UTC, datetime

from . import monitor


@dataclass(frozen=True, slots=True)
class Source:
    """One immutable attempt. Only an actual probe can advance its sequence."""

    interval: float
    status: str = "waiting"
    sequence: int = 0
    timestamp: str | None = None
    started: float | None = None
    warnings: tuple[str, ...] = ()
    failures: int = 0
    retry_at: float | None = None

    def due(self, now, *, every_tick=False):
        if self.status == "disabled":
            return False
        if self.retry_at is not None:
            return now >= self.retry_at
        return every_tick or self.started is None or now >= self.started + self.interval

    def finish(self, started, timestamp, finished, status, warnings):
        failures, retry_at = 0, None
        if status in ("unavailable", "error"):
            failures = min(self.failures + 1, 2**31 - 1)
            # Even the shortest supported interval (0.1 s) reaches 60 s
            # within ten doublings. Never exponentiate an unbounded count.
            delay = min(max(60.0, self.interval), self.interval * 2 ** min(failures - 1, 10))
            retry_at = started + delay
            if finished >= retry_at:  # A slow failure exhausted its own retry window.
                retry_at = finished + delay
        return Source(self.interval, status, self.sequence + 1, timestamp, started,
                      tuple(sorted(warnings)), failures, retry_at)

    def report(self, now):
        return {
            "sequence": self.sequence, "timestamp_utc": self.timestamp, "interval_seconds": self.interval,
            "status": self.status, "warnings": list(self.warnings),
            "age_seconds": None if self.started is None else max(0, now - self.started),
            "consecutive_failures": self.failures,
            "retry_after_seconds": None if self.retry_at is None else max(0, self.retry_at - now),
        }


class GpuProbe:
    """One synchronous host callback. Keep only projected rows for publication."""

    def __init__(self, source, clock, project):
        self.source = source
        self.clock = clock
        self.project = project
        self.devices = None  # The host may fail before calling us.

    def __call__(self, *, include_gpu_processes):
        started = self.clock()
        # Healthy GPU readings follow the base tick, even if the preceding
        # Orca query varied in duration. Only failed attempts impose a delay.
        if not self.source.due(started, every_tick=True):
            self.devices = []
            return {"scope": "driver", "devices": None, "reasons": {"devices": "GPU retry deferred"}}
        timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        warnings = set()
        try:
            raw = monitor._gpu(include_gpu_processes=include_gpu_processes)
            self.devices = self.project(raw, warnings)
            if self.devices:
                status = "partial" if warnings else "ok"
            else:
                # Never forward driver output or arbitrary exception text.
                reason = raw.get("reasons", {}).get("devices")
                if reason == "nvidia-smi timed out":
                    status, warnings = "error", {"GPU query timed out."}
                elif reason == "GPU probe busy":
                    status, warnings = "error", {"Previous GPU query is still pending."}
                elif reason in ("nvidia-smi unavailable", "cannot run nvidia-smi"):
                    status, warnings = "unavailable", {"The nvidia-smi command is unavailable."}
                elif reason == "invalid nvidia-smi output":
                    status, warnings = "error", {"GPU query returned invalid data."}
                else:
                    status = "unavailable"
        except Exception:
            self.devices = []
            status, warnings = "error", {"GPU query failed."}
            raw = {"scope": "driver", "devices": None, "reasons": {"devices": "GPU query failed"}}
        self.source = self.source.finish(started, timestamp, self.clock(), status, warnings)
        return raw
