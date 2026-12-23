"""Dashboard-local retry schedules and a single asynchronous GPU observer."""

from dataclasses import dataclass
from datetime import UTC, datetime
import threading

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
    """One lazy dashboard worker, one outstanding request and no backlog.

    Only the sampler changes the public source/rows pair. The worker uses the
    condition for a single handoff slot, never while running the driver.
    """

    mode = "oneshot"

    def __init__(self, source, clock, project):
        self.source = source
        self.clock = clock
        self.project = project
        self.devices = None
        self.in_flight = False
        self._condition = threading.Condition()
        self._thread = None
        self._request = None
        self._result = None
        self._driver = monitor._DashboardQuery()

    def __call__(self, *, include_gpu_processes):
        # Host hook. The sampler takes the safe projection separately, after
        # the other sources have had a chance to run.
        if self.devices is None:
            self.devices = []
        if not self.in_flight and self.source.due(self.clock(), every_tick=True):
            with self._condition:
                if not self._driver.closed:
                    self.in_flight = True
                    try:
                        self._submit()
                    except RuntimeError:
                        now = self.clock()
                        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
                        self._result = (self.source.finish(now, stamp, now, "error",
                                                           ["GPU worker unavailable."]), [])
        return {"scope": "driver", "devices": None, "reasons": {"devices": "observed separately"}}

    def _submit(self):
        if self._thread is None:
            thread = threading.Thread(target=self._run, name="dashboard-gpu", daemon=True)
            thread.start()
            self._thread = thread
        self._request = self.source
        self._condition.notify()

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._driver.closed or self._request is not None)
                if self._driver.closed:
                    return
                request = self._request
            result = self._observe(request)
            with self._condition:
                self._request = None
                self._result = result
                self._condition.notify_all()

    def collect(self):
        """Consume a completion at most once. A pending request keeps the previous rows."""
        with self._condition:
            if self._result is not None:
                self.source, self.devices = self._result
                self._result = None
                self.in_flight = False

    def close(self):
        with self._condition:
            if self._driver.closed:
                return
            self._driver.close()
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
        monitor._poll_pending_gpu()

    def _observe(self, source):
        started = self.clock()
        timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        warnings = set()
        try:
            raw = monitor._gpu(include_gpu_processes=False, dashboard=self._driver)
            devices = self.project(raw, warnings)
            if devices:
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
            devices = []
            status, warnings = "error", {"GPU query failed."}
        return source.finish(started, timestamp, self.clock(), status, warnings), devices
