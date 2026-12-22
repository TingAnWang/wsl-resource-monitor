"""Dashboard-only Orca metadata cache. Slow metadata in the background, fresh trees every tick."""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
import os
import threading
import time

from . import session_monitor
from .sampling import Source

QUERY_SECONDS = 5.0  # per list query, off the sampler thread
VIEWER_SECONDS = 60.0
OUT_OF_DATE = "Orca session identities may be out of date."
EXPIRED = "Orca session metadata expired."
_UNKNOWN = object()


def _clock():
    # Bundle age must include time the machine was suspended, like /proc start
    # times do, so a bundle fetched before a suspend is not fresh after it.
    try:
        time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic
    return partial(time.clock_gettime, time.CLOCK_BOOTTIME)


clock = _clock()  # seconds; the dashboard's clock for every MetadataCache time


@dataclass(frozen=True, slots=True)
class Status:
    """Immutable metadata state for frame publication. Age is computed on read."""

    interval: float
    status: str = "waiting"
    sequence: int = 0
    fetched: float | None = None

    def report(self, now):
        return {"metadata_status": self.status, "metadata_sequence": self.sequence,
                "metadata_age_seconds": None if self.fetched is None else max(0, now - self.fetched),
                "metadata_interval_seconds": self.interval}


class MetadataCache:
    """One lazy worker for Orca metadata, one request in flight and no backlog.

    Only the sampler thread polls, takes bundles and reports observations. The
    worker fills a single handoff slot and holds the condition only for that.
    HTTP threads only store the time of the last snapshot request.
    """

    def __init__(self, orca_cli, optional, session_interval, interval, clock):
        self.orca_cli, self.optional, self.clock = orca_cli, optional, clock
        self.interval = interval
        self.expiry = max(3 * interval, 90.0)
        # Failed refreshes follow the session source's backoff. Its interval
        # also spaces refreshes, so no rule can run the CLI more often than 0.7.1.
        self.source = Source(session_interval)
        self.horizon = session_interval  # seconds until the next observation, see spaced()
        self.status = Status(interval)
        self.bundle = self.fetched = self.latest = None
        self.in_flight = self.urgent = self._late = False
        self.viewed = clock()  # A new dashboard counts as viewed.
        self._wanted = self._local = False
        self._roots = self._last_roots = self._requested = _UNKNOWN
        self._verified = frozenset()
        # When each new agent root has settled (session_monitor.SETTLE). A root the
        # observation withholds for that reason schedules one refresh, at that time.
        self.roots = session_monitor.Roots()
        self._settle, self._scheduled = [], set()
        self._used = None
        self._started = self._stamp = None
        self._condition = threading.Condition()
        self._thread = None
        self._request = False
        self._result = None
        self._owner = session_monitor.QueryOwner()

    def seen(self):
        # HTTP threads: one monotonic store. Never a lock or a probe.
        self.viewed = self.clock()

    def spaced(self, seconds, now):
        """The sampler's next tick is `seconds` away. Rule (a) looks that far ahead, and at least
        one session interval. When ticks become rarer, what the longer view asks for starts now."""
        before, self.horizon = self.horizon, max(self.source.interval, seconds)
        if self.horizon > before:
            self._start(now)

    def poll(self, now):
        """Consume a finished refresh, then start at most one if a rule asks for it."""
        with self._condition:
            result, self._result = self._result, None
        if result is not None:
            self._finish(now, *result)
        self._start(now)

    def _finish(self, now, status, bundle, finished):
        self.in_flight = False
        self.latest = status, bundle
        self.source = self.source.finish(self._started, self._stamp, max(finished, self._started), status, ())
        if status in ("ok", "partial"):
            # A refresh for a local change, different rows, or one that ends the out-of-date
            # warning of the first observation after rare ticks, is observed on the next tick.
            self.urgent |= (self._local or self._late or self._used is None
                            or bundle.rows() != self._used.rows())
            self.bundle, self.fetched, self._roots = bundle, self._started, self._requested
            self.status = Status(self.interval, status, self.status.sequence + 1, self.fetched)
        else:
            self._wanted |= self._local  # Retry a local change after the backoff.
            self.status = Status(self.interval, status, self.status.sequence, self.fetched)

    def _start(self, now):
        if self.in_flight or self._owner.closed or not self.source.due(now):
            return
        age = None if self.fetched is None else now - self.fetched
        viewed = now - self.viewed < VIEWER_SECONDS
        # (a) no bundle that is still usable at the next observation; (c) and (d)
        # set _wanted; a withheld root that has settled; (b) periodic, only while viewed.
        if (age is None or age >= self.expiry - self.horizon or self._wanted
                or any(at <= now for at in self._settle) or viewed and age >= self.interval):
            self._submit(now)

    def _submit(self, now):
        settled = any(at <= now for at in self._settle)
        self._settle = [at for at in self._settle if at > now]  # this refresh serves those roots
        self.in_flight = True
        self._started, self._stamp = now, datetime.now(UTC).isoformat(timespec="milliseconds")
        self._requested, self._local, self._wanted = self._last_roots, self._wanted or settled, False
        with self._condition:
            try:
                if self._thread is None:
                    thread = threading.Thread(target=self._run, name="dashboard-orca", daemon=True)
                    thread.start()
                    self._thread = thread
                self._request = True
                self._condition.notify()
            except RuntimeError:
                self._result = "error", None, now

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._owner.closed or self._request)
                if self._owner.closed:
                    return
                self._request = False
            result = self._fetch()
            with self._condition:
                self._result = result
                self._condition.notify_all()

    def _fetch(self):
        try:
            bundle = session_monitor.fetch_metadata(
                self.orca_cli, optional=self.optional, seconds=QUERY_SECONDS,
                compile_cache=True, owner=self._owner)
        except Exception:  # Never forward exception text.
            return "error", None, self.clock()
        if bundle is None:
            return "unavailable", None, self.clock()
        return bundle.status, bundle, self.clock()

    def take(self, now):
        """Return (bundle, status) for this observation and clear the urgent flag.

        The last good bundle while usable. Otherwise the latest failed attempt's
        bundle, which yields 0.7.1's failure snapshot. Status waiting means no
        attempt has finished. Status expired means the last good bundle is too old.
        """
        self.urgent = False
        if self.bundle is not None and now - self.fetched < self.expiry:
            self._used = self.bundle
            return self.bundle, "ok"
        status, bundle = self.latest or ("waiting", None)
        if status in ("ok", "partial"):
            status, bundle = "expired", None
        self._used = None  # The next good bundle is then observed at once.
        return bundle, status

    def observed(self, raw, sessions, now):
        """Apply rules (c), (d) and settle times to one observation from take().

        The observation ran with self.roots, which lists the roots it withheld
        because the bundle was fetched before they had settled.
        """
        raw = raw if isinstance(raw, dict) else {}
        roots = raw.get("agent_roots")
        verified = frozenset(row["id"] for row in sessions if row["mapping_status"] == "verified")
        if self._roots is _UNKNOWN:
            self._roots = roots  # No census preceded this bundle's fetch.
        changed = roots != (self._requested if self.in_flight else self._roots)
        self._wanted |= changed or bool(self._verified - verified)
        self._last_roots, self._verified = roots, verified
        self._schedule()
        self._start(now)

    def _schedule(self):
        # Exactly one refresh per withheld root, at the moment it settles. One tick
        # of margin, and a clock read after the census, keep it from starting early.
        ledger, at = self.roots, self.clock()
        for key, settled in ledger.waiting.items():
            if key not in self._scheduled:
                self._scheduled.add(key)
                self._settle.append(at + (settled - ledger.ticks + 1) / os.sysconf("SC_CLK_TCK"))
        if ledger.became is not None:
            self._scheduled &= ledger.became.keys()  # forget roots that are gone

    def warnings(self, now):
        old = self.bundle is not None and self._used is self.bundle and now - self.fetched > 2 * self.interval
        # Never set while ticks follow each other at the sampling interval.
        self._late = old and self.horizon > self.source.interval
        return {OUT_OF_DATE} if old else set()

    def close(self):
        with self._condition:
            self._owner.close()  # Stops only the client this cache started.
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
