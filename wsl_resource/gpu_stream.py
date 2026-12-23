"""Dashboard GPU readings from one long-lived nvidia-smi loop child.

Only the dashboard uses this module. CLI commands keep the one-shot query.

Only the sampler thread changes the state below. Each child has one reader
thread, which owns the pipe and fills a single replaceable sample slot.

  idle       No child. Before the first attempt, or after a failure until the
             Source retry time. ``in_flight`` is false.
  starting   A child runs but has not published a sample since this (re)start.
             ``in_flight`` is true, as for a pending one-shot query.
  streaming  The child has published a sample. ``in_flight`` is false. Each
             collect() publishes at most the newest complete sample, once.
  failed     A published failure (a gap) stops the child and returns to idle
             under the Source backoff. A child that has not exited is retained
             and polled. No child starts while one is unconfirmed.
  oneshot    The 0.7.1 GpuProbe. The stream is retried after 60 s, then after
             twice as long each time, up to an hour, while retries fail.

Failures: no complete sample within the budget after a start or the previous
sample, invalid output, an unusable sample and the child's own exit. Every
(re)start begins with the extended query. If a query is rejected (exit status 2
before any sample), the next lower query starts at once within the same attempt:
the basic query led by power.draw, then the plain basic query. A degraded loop
child is retired after a bounded lifetime, which doubles up to an hour, and the
stream restarts from the extended query. The lifetime resets once the extended
query publishes a usable sample. A start that
ends without a usable sample because its child exited by itself (not by a
signal), or two such starts in a row for any reason, make the next due attempt
a one-shot trial. A usable trial result selects one-shot mode. Otherwise the
stream resumes and the count starts again. A stream retry from one-shot mode
that ends without a usable sample publishes nothing: one-shot mode resumes once
the retry's child is confirmed, or the usual pending failure follows after the
budget.
"""

import contextlib
from datetime import UTC, datetime
import os
import re
import shutil
import signal
import subprocess
import threading
import time

from . import monitor
from .sampling import GpuProbe

# On the WSL driver a utilization read is answered only for about 0.35 s after
# a power read. A one-shot process gets that from its own start-up. A loop must
# read power first in every iteration, so the extended query leads with an
# extra power.draw. The reader checks that lead column and drops it. The
# published power.draw is the one in its usual place.
_EXTENDED = monitor._HOST_DEVICE_QUERY.replace("=", "=count,power.draw,", 1)
# Fallbacks for a driver that rejects a field. The basic query keeps the power
# read first where the driver accepts power.draw. Without it, a loop loses
# utilization in some rows on this driver (9 of 24 rows measured).
_BASIC_POWER = monitor._DEVICE_QUERY.replace("=", "=count,power.draw,", 1)
_BASIC = monitor._DEVICE_QUERY.replace("=", "=count,", 1)
_QUERIES = (_EXTENDED, _BASIC_POWER, _BASIC)  # Levels 0, 1 and 2.
_REJECTED = 2  # nvidia-smi's exit status for an invalid argument, such as an unknown field.
_UPGRADE_FIRST = 60.0  # Lifetime of a degraded loop child before the extended query is retried.
_UPGRADE_MAX = 3600.0
_LEAD = re.compile(rb"[0-9]{1,10}(?:\.[0-9]{1,9})?|\[?[A-Za-z][A-Za-z /]{0,30}\]?")  # Watts or a marker like [N/A].
_MAX_LINE = 4096  # Bytes in one CSV row. A real device row is far shorter.
_MAX_DEVICES = 64  # Rows in one sample.
_READ_SIZE = 65536
# A kill takes effect only when the child's current driver call returns. On
# this WSL driver a killed loop child was reaped up to 1.44 s later (20 closes
# at random phases), so close() waits up to 2 s for it.
_CLOSE_WAIT = 2.0
_REAP_POLL = 0.05
_TICKS = os.sysconf("SC_CLK_TCK")
_TIMEOUT = "GPU query timed out."
_INVALID = "GPU query returned invalid data."
_PENDING = "Previous GPU query is still pending."
_MISSING = "The nvidia-smi command is unavailable."


def _stamp():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _spawn(command):
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}, bufsize=0)


@contextlib.contextmanager
def _interrupts_held():
    """Hold SIGINT and SIGTERM while a child is spawned and tracked.

    The dashboard maps both to KeyboardInterrupt on the main thread. Raised
    between the spawn and the tracking, it would leave a child that close()
    never kills. A held signal is raised again once the child is tracked.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # Python runs signal handlers on the main thread only.
        return
    held, saved = [], {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            if signal.getsignal(signum) is not None:  # None: a handler Python cannot restore.
                saved[signum] = signal.signal(signum, lambda number, frame: held.append(number))
        yield
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)
        for signum in held:
            signal.raise_signal(signum)


def _reap_later(child):
    """Reap a child that outlived close()'s bound, so a process that lives on keeps no zombie."""
    def reap():
        while child.poll() is None:
            time.sleep(_REAP_POLL)

    try:
        threading.Thread(target=reap, name="dashboard-gpu-reaper", daemon=True).start()
    except Exception:
        pass  # Process exit hands the child to init.


def _cpu_seconds(pid):
    with open(f"/proc/{pid}/stat", "rb") as stat:
        fields = stat.read(4096).rpartition(b")")[2].split()
    return (int(fields[11]) + int(fields[12])) / _TICKS


class _Child:
    """One loop child. Its reader alone reads and closes the pipe."""

    def __init__(self, process, level, started, clock):
        self.process = process
        self.level = level
        self.basic = level > 0  # Without the extended fields.
        self.lead = level < 2  # Led by an extra power.draw column.
        self.clock = clock
        self.condition = threading.Condition()
        self.sample = None  # The newest unpublished (arrival, timestamp, rows).
        self.last = started  # Start, then arrival of the newest complete sample.
        self.samples = 0
        self.invalid = False
        self.partial = False  # An incomplete group was discarded since the last sample.
        self.ended = False  # End of output reached and the pipe closed.
        self.published = False
        self.cpu = 0.0
        self.accounted = False
        self.thread = None
        self._reaping = threading.Lock()
        self._group, self._size = [], 0

    def start(self):
        thread = threading.Thread(target=self._read, name="dashboard-gpu-stream", daemon=True)
        thread.start()
        self.thread = thread

    def abandon(self):
        """The reader never started. Close the pipe here instead."""
        try:
            self.process.stdout.close()
        except Exception:
            pass
        self.ended = True

    def _read(self):
        fields = monitor._DEVICE_FIELDS + (() if self.basic else monitor._EXTRA_FIELDS)
        pending = b""
        try:
            descriptor = self.process.stdout.fileno()
            while chunk := os.read(descriptor, _READ_SIZE):
                if self.invalid:
                    continue  # Drain without buffering until the sampler stops the child.
                *lines, pending = (pending + chunk).split(b"\n")
                try:
                    if len(pending) > _MAX_LINE:
                        raise ValueError("overlong GPU row")
                    for line in lines:
                        self._line(line, fields)
                except Exception:  # Never keep or forward driver output.
                    pending = b""
                    with self.condition:
                        self.invalid = True
                        self.condition.notify_all()
        except Exception:
            self.invalid = True
        finally:
            try:
                self.process.stdout.close()
            except Exception:
                pass
            with self.condition:
                self.ended = True
                self.condition.notify_all()

    def _line(self, line, fields):
        line = line.removesuffix(b"\r")
        if not line.strip():
            return
        head, comma, rest = line.partition(b",")
        if len(line) > _MAX_LINE or not comma:
            raise ValueError("invalid GPU loop row")
        count = monitor._uint(head.strip().decode("ascii"))
        if self.lead:
            lead, comma, rest = rest.partition(b",")
            if not comma or not _LEAD.fullmatch(lead.strip()):
                raise ValueError("invalid GPU loop row")
        rows = monitor._gpu_rows(rest, fields)
        if not 0 < count <= _MAX_DEVICES or len(rows) != 1 or type(rows[0]["index"]) is not int:
            raise ValueError("invalid GPU loop row")
        row, group = rows[0], self._group
        if group and (count != self._size or row["index"] <= group[-1]["index"]):
            # nvidia-smi prints the rows of one iteration in increasing index
            # order, so a changed count or a repeated or lower index starts the
            # next iteration. Never publish an incomplete group, and never
            # merge rows of two iterations. Resynchronize here.
            group.clear()
            with self.condition:
                self.partial = True
                self.condition.notify_all()
        self._size = count
        group.append(row)
        if len(group) == count:
            self._group = []
            rows = monitor._basic_rows(group) if self.basic else group
            arrival, stamp = self.clock(), _stamp()
            with self.condition:
                self.sample = (arrival, stamp, rows)
                self.last = arrival
                self.samples += 1
                self.partial = False
                self.condition.notify_all()

    def take(self):
        with self.condition:
            sample, self.sample = self.sample, None
        return sample

    def poll(self):
        """Reap without blocking. Read CPU time first: a zombie still reports it."""
        with self._reaping:
            return self._poll()

    def _poll(self):
        if self.process.returncode is None:
            self._read_cpu()
            try:
                self.process.poll()
            except Exception:
                pass
        return self.process.returncode

    def live_cpu(self):
        # After reaping, the PID can belong to another process.
        with self._reaping:
            if self.process.returncode is not None:
                return 0.0
            self._read_cpu()
            return self.cpu

    def _read_cpu(self):
        try:
            self.cpu = _cpu_seconds(self.process.pid)
        except Exception:
            pass  # Keep the previous reading.

    def kill(self):
        # Only this source's own child, and never once its PID is released:
        # no other thread can reap it between the check and the signal.
        with self._reaping:
            if self._poll() is None:
                try:
                    self.process.kill()
                except Exception:
                    pass

    def confirmed(self):
        return self.poll() is not None and self.ended

    def join(self, timeout):
        if self.thread is not None:
            self.thread.join(timeout=timeout)


class GpuStream:
    """The GpuProbe consumer surface, backed by one long-lived loop child."""

    mode = "stream"

    def __init__(self, source, clock, project, interval, *, spawn=_spawn):
        self.source = source
        self.clock = clock
        self.project = project
        self.devices = None
        self.in_flight = False
        # A quarter of the sampling interval. Each extended iteration also waits
        # about 1 s on the driver's power read, so rows arrive every period plus
        # about 1 s. At the default 2 s interval each tick has a fresh reading.
        self.period = min(max(interval / 4, 0.25), 5.0)
        # The one-shot budget. Long periods need room for one late sample.
        self.budget = max(monitor._DASHBOARD_GPU_TIMEOUT, 2 * self.period)
        self._spawn = spawn
        self._lock = threading.Lock()
        self._closed = False
        self._child = None
        self._retained = None
        self._failure = None
        self._usable = False  # The current start has published a usable sample.
        self._barren = 0  # Consecutive starts without a usable sample.
        self._trial = False
        self._upgrade_delay = _UPGRADE_FIRST
        self._upgrade_at = None  # When a degraded loop child is retired.
        self._planned = None  # When a child was retired for an upgrade or a failed retry.
        self._retrying = False  # A stream retry from one-shot mode is in progress.
        self._resume = False  # A failed retry returns to one-shot mode once its child is confirmed.
        self._probe_active = False
        self._oneshot = GpuProbe(source, clock, project)
        self._reaped = 0.0

    def __call__(self, *, include_gpu_processes):
        # Host hook, as for GpuProbe. collect() takes the projection.
        if self.devices is None:
            self.devices = []
        now = self.clock()
        if self._resume:
            if self._retained is None:
                self._resume, self._probe_active = False, True
                self._upgrade_at = now + self._upgrade_delay
            elif now - self._planned > self.budget:
                self._resume, self.mode = False, "stream"  # The pending rule takes over.
        if self._probe_active and self.mode == "oneshot" and not self._oneshot.in_flight \
                and not self._closed and self._upgrade_at is not None and now >= self._upgrade_at:
            # Retry the stream. One-shot mode stays reported until it publishes.
            self._probe_active, self._retrying = False, True
            self._upgrade_at, self._upgrade_delay = None, min(2 * self._upgrade_delay, _UPGRADE_MAX)
        if self._probe_active:
            self._call_oneshot(include_gpu_processes)
        elif not self._resume and not self._closed and self._child is None and self._failure is None:
            if self.source.due(now, every_tick=True):
                self._attempt(now, include_gpu_processes)
        return {"scope": "driver", "devices": None, "reasons": {"devices": "observed separately"}}

    def _attempt(self, now, include_gpu_processes):
        if self._retained is not None:
            if self._planned is not None and now - self._planned <= self.budget:
                return  # A planned restart waits for the retired child, without a gap.
            self._failure = self._failed(now, "error", _PENDING)
        elif self._trial:
            self._probe_active = True
            self._call_oneshot(include_gpu_processes)
        else:
            self._usable = False
            self._start(now, level=0)
            self.in_flight = self._child is not None
        self._planned = None

    def collect(self):
        """Publish at most one completion: the newest sample or one failure."""
        if self._probe_active:
            return self._collect_oneshot()
        self._poll_retained()
        result, child = None, self._child
        if child is not None:
            try:
                now = self.clock()
                result = self._observe(child, now)
                if self._child is child and self._upgrade_due(child, now):
                    # A degraded child has served its lifetime. Retry the extended query.
                    self._retire(child)
                    self._planned, self._upgrade_at = now, None
                    self._upgrade_delay = min(2 * self._upgrade_delay, _UPGRADE_MAX)
            except Exception:
                result = self._stop(child, self.clock(), "error", "GPU query failed.")
        if result is None:
            result, self._failure = self._failure, None
        if result is not None and self._retrying:
            self._retrying = False
            if result[0].status in ("ok", "partial"):
                self.mode = "stream"
            else:  # A failed retry from one-shot mode publishes nothing.
                result, self._resume, self._planned = None, True, self.clock()
                self._barren, self._trial = 0, False
        if result is not None:
            self.source, self.devices = result
        self.in_flight = self._child is not None and not self._child.published

    def _observe(self, child, now):
        # Read the flags first. The reader publishes its last sample before it ends.
        ended, invalid = child.ended, child.invalid
        sample = child.take()
        if sample is not None:
            return self._reading(child, now, *sample)
        if ended:
            code = child.poll()
            if code is None:
                # The pipe closes a few milliseconds before the exit status can
                # be reaped. Wait for the status, within the budget.
                if now - child.last <= self.budget:
                    return None
                return self._stop(child, now, "unavailable")
            if code == _REJECTED and child.level < len(_QUERIES) - 1 and not self._usable:
                # Some drivers reject the whole query for one unknown field.
                # Any other exit is a failure, never a reason to degrade.
                self._retire(child)
                self._start(now, level=child.level + 1)
                return None
            return self._stop(child, now, "unavailable", alone=code >= 0)  # Negative: a signal.
        if invalid and (child.level == len(_QUERIES) - 1 or self._usable):
            return self._stop(child, now, "error", _INVALID)
        # An extended query's rejection text waits for its exit status or the budget.
        if now - child.last > self.budget:
            return self._stop(child, now, "error", _INVALID if invalid or child.partial else _TIMEOUT)
        return None

    def _upgrade_due(self, child, now):
        return (child.level > 0 and child.published and not child.ended
                and self._upgrade_at is not None and now >= self._upgrade_at)

    def _reading(self, child, now, arrival, stamp, rows):
        warnings = set()
        devices = self.project({"devices": rows}, warnings)
        if not devices:
            return self._stop(child, now, "unavailable", warnings=warnings, started=arrival, stamp=stamp)
        child.published = self._usable = True
        self._barren = 0
        if not child.level:
            self._upgrade_delay, self._upgrade_at = _UPGRADE_FIRST, None
        elif self._upgrade_at is None:
            self._upgrade_at = arrival + self._upgrade_delay
        # A stream reading starts when its last row arrives. This replaces the
        # one-shot query start, and each sample is published at most once.
        return self.source.finish(arrival, stamp, arrival, "partial" if warnings else "ok", warnings), devices

    def _stop(self, child, now, status, warning=None, *, warnings=(), started=None, stamp=None, alone=False):
        """Publish a gap, stop the child and count a start that never became usable."""
        self._retire(child)
        if not self._usable:
            self._barren += 1
            self._trial = alone or self._barren >= 2
        return self._failed(now, status, warning, warnings=warnings, started=started, stamp=stamp)

    def _failed(self, now, status, warning=None, *, warnings=(), started=None, stamp=None):
        # A failure carries no reading. It is stamped when it was observed.
        warnings = {warning} if warning else set(warnings)
        if not warnings:
            self.project({}, warnings)
        started = now if started is None else started
        return self.source.finish(started, stamp or _stamp(), now, status, warnings), []

    def _start(self, now, *, level):
        """Launch one loop child. A failure becomes the next published attempt."""
        if self._retained is not None:
            self._failure = self._failed(now, "error", _PENDING)
            return
        executable = shutil.which("nvidia-smi", path=monitor._NVIDIA_SMI_PATH)
        if not executable:
            self._failure = self._failed(now, "unavailable", _MISSING)
            return
        command = [executable, _QUERIES[level], "--format=csv,noheader,nounits",
                   "-lms", str(round(self.period * 1000))]
        monitor._poll_pending_gpu()
        with self._lock, _interrupts_held():
            if self._closed:
                return
            # One GPU child per process: never overlap a one-shot child, even a retained one.
            if not monitor._GPU_LOCK.acquire(blocking=False):
                self._failure = self._failed(now, "error", _PENDING)
                return
            try:
                if monitor._GPU_PENDING is not None:
                    self._failure = self._failed(now, "error", _PENDING)
                    return
                process = self._spawn(command)
            except OSError:
                self._failure = self._failed(now, "unavailable", _MISSING)
                return
            except Exception:
                self._failure = self._failed(now, "error", "GPU query failed.")
                return
            finally:
                monitor._GPU_LOCK.release()
            child = self._child = _Child(process, level, now, self.clock)  # Tracked before its reader starts.
            try:
                child.start()
            except Exception:
                child.abandon()
                self._retire(child)
                self._failure = self._failed(now, "error", "GPU worker unavailable.")

    def _retire(self, child):
        # Kill before untracking: an interrupt in between leaves the child to close().
        child.kill()
        if not self._confirm(child):
            self._retained = child  # Polled at each collect(). Blocks the next start.
        if child is self._child:
            self._child = None

    def _confirm(self, child):
        if not child.confirmed():
            return False
        if not child.accounted:
            child.accounted = True
            self._reaped += child.cpu
        return True

    def _poll_retained(self):
        if self._retained is not None and self._confirm(self._retained):
            self._retained = None

    def _call_oneshot(self, include_gpu_processes):
        probe = self._oneshot
        if not probe.in_flight:
            probe.source, probe.devices = self.source, self.devices
        probe(include_gpu_processes=include_gpu_processes)
        self.in_flight = probe.in_flight

    def _collect_oneshot(self):
        probe = self._oneshot
        before = probe.source
        probe.collect()
        if probe.source is not before:
            self.source, self.devices = probe.source, probe.devices
            if self.mode == "stream":  # The trial has an answer.
                self._probe_active = self._trial = False
                self._barren = 0
                if probe.source.status in ("ok", "partial"):
                    self.mode, self._probe_active = "oneshot", True
                    self._upgrade_at = self.clock() + self._upgrade_delay
        self.in_flight = probe.in_flight

    def live_cpu_seconds(self):
        """User plus system CPU seconds of this source's unreaped children, or 0.0.

        Reaped children are already in RUSAGE_CHILDREN. One-shot children are not tracked here.
        """
        try:
            return float(sum(child.live_cpu() for child in (self._child, self._retained) if child is not None))
        except Exception:
            return 0.0

    def cpu_seconds(self):
        """The live part plus the stream children this source has reaped."""
        return self.live_cpu_seconds() + self._reaped

    def close(self):
        """Kill every tracked child and wait for it within a bound. Safe to call again.

        Children stay tracked until confirmed, so a call cut short by an
        interrupt leaves them to the next call, which kills without waiting.
        """
        with self._lock:
            first, self._closed = not self._closed, True
        deadline = time.monotonic() + (_CLOSE_WAIT if first else 0.0)
        children = [child for child in (self._child, self._retained) if child is not None]
        if len(children) == 2 and children[0] is children[1]:
            del children[1]
        for child in children:
            child.kill()
        unconfirmed = None
        for child in children:
            child.join(max(0.0, deadline - time.monotonic()))
            # On WSL the pipe can close well before the killed child is reapable.
            while not self._confirm(child) and time.monotonic() < deadline:
                time.sleep(0.01)
            if not self._confirm(child):
                unconfirmed = child  # Unconfirmed after the bounded wait.
                if first:
                    _reap_later(child)
        self._child, self._retained = None, unconfirmed
        self._oneshot.close()
