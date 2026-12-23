"""Authenticated dashboard's fixed local checks. No general command interface."""

from contextlib import contextmanager
from copy import deepcopy
import errno
import fcntl
import math
import os
from pathlib import Path
import select
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import _limit_payload as payload
from . import backend, config, monitor, records, runner


SCHEMA = "wsl-resource/limit-tests-v1"
LABELS = {
    "cpu": "CPU throttling", "memory": "Memory limit", "tasks": "Task limit",
    "timeout": "Wall timeout", "shared": "Shared budget and stop/cancel",
}
_COUNTS = ("passed", "failed", "inconclusive", "cancelled", "not_run")
_MAX_REQUESTS = 128
_GROUP = payload.limits(*payload.GROUP)
_UNVERIFIED = "Cleanup unverified. Preserve the private test evidence and inspect owned units before retrying."


class _Blocked(Exception):
    """Only fixed, operator-safe descriptions belong in this exception."""


class _Missing(Exception):
    """Insufficient evidence to decide."""


class _Failed(Exception):
    """A verified observation contradicts a required result."""


class _Cancelled(Exception):
    pass


def _initial():
    return {
        "schema": SCHEMA, "run_id": None, "request_id": None, "selection": None, "state": "idle",
        "message": "Choose a small real test. Preflight runs before work starts.",
        "started_at": None, "finished_at": None,
        "cases": [{"id": key, "label": label, "status": "not_run", "detail": "",
                   "elapsed_seconds": None, "checks": [],
                   "metrics": {"cpu_seconds": None, "memory_peak_bytes": None}}
                  for key, label in LABELS.items()],
        "summary": {key: len(LABELS) if key == "not_run" else 0 for key in _COUNTS},
        "cleanup": {"status": "not_needed", "detail": "No test jobs started."},
    }


def _identifier(value):
    return isinstance(value, str) and bool(backend.HEX_ID.fullmatch(value))


def _number(value):
    return type(value) in (int, float) and 0 <= value < 2**64 and math.isfinite(value)


def _same(a, b):
    return type(a) is type(b) and a == b


@contextmanager
def _exclusive():
    # Separate from manager_lock, which the controller needs during launch/exit.
    info = backend.RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _Blocked("A private Linux user runtime directory is required.")
    root = backend.RUNTIME / "wsl-resource-limit-tests"
    root.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise _Blocked("The test evidence directory is not private.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Blocked("Another dashboard is testing limits for this Linux user.") from None
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise _Blocked("Prior test evidence remains. Check cleanup and archive it before retrying.")
        yield root
    finally:
        os.close(fd)


def _inventory(rows):
    """Called under manager_lock. Refuse unknown membership even with matching limits."""
    backend.check_manager()
    listing = backend._output(backend.SYSTEMCTL, "--user", "--no-pager", "--all", "--no-legend",
                              "--plain", "--full", "list-units", backend.JOB_PREFIX + "*.service",
                              timeout=3)
    expected = {row["unit"] for row in rows}
    services = [line.split()[0] for line in listing.splitlines() if line.strip()]
    if len(expected) != len(rows) or sorted(services) != sorted(expected):
        raise _Blocked("Other or unverified tool services are present. Wait until the slice is idle.")
    props = backend.show(backend.SLICE)
    group = backend.CGROUP / backend.SLICE_PATH.lstrip("/")
    if not rows:
        if (props.get("ActiveState") != "inactive" or props.get("ControlGroup")
                or props.get("RequiredBy")):
            raise _Blocked("The tool slice is active or its ownership is uncertain.")
        try:
            group.lstat()
        except FileNotFoundError:
            return
        raise _Blocked("A pre-existing tool cgroup is present.")
    group = backend.cgroup_path(backend.SLICE_PATH)
    if (props.get("ActiveState") != "active" or props.get("ControlGroup") != backend.SLICE_PATH
            or {r["aggregate_invocation_id"] for r in rows} != {props.get("InvocationID")}
            or set(props["RequiredBy"].split()) - expected
            or (group / "cgroup.procs").read_text().strip()
            or {p.name for p in group.iterdir() if p.is_dir()} != expected):
        raise _Missing("Shared slice identity or membership changed.")
    for row in rows:
        backend.check_identity(row)
    backend.read_limits(backend.SLICE_PATH, _GROUP)


def _memory_margin():
    fields = [line.split() for line in Path("/proc/meminfo").read_text().splitlines()
              if line.startswith("MemAvailable:")]
    if (len(fields) != 1 or len(fields[0]) != 3 or fields[0][2] != "kB"
            or not fields[0][1].isdecimal() or int(fields[0][1]) < 512 * 1024):
        raise _Blocked("At least 512 MiB of available Linux memory must be observable.")
    return int(fields[0][1]) // 1024


def _preflight():
    if (not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal")
            or not all(os.access(path, os.X_OK) for path in
                       (backend.SYSTEMCTL, backend.BUSCTL, backend.RUN, sys.executable))):
        raise _Blocked("Linux pidfds, Python and the systemd user tools are required.")
    fd = os.pidfd_open(os.getpid())
    os.close(fd)
    with backend.manager_lock(timeout=2):
        _inventory([])
    _memory_margin()


def _exited(fd, wait_ms=0):
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    result = poller.poll(wait_ms)
    if result and not result[0][1] & select.POLLIN:
        raise _Missing("Process exit tracking became unavailable.")
    return bool(result)


def _track(identity, cgroup):
    pid = identity["pid"]
    if type(pid) is not int or pid <= 0 or identity["cgroup"] != "0::" + cgroup:
        raise _Missing("Unexpected test process identity.")
    fd = os.pidfd_open(pid)
    try:
        proc = Path("/proc") / str(pid)
        ticks = int((proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[19])
        if (proc.stat().st_uid != os.getuid() or ticks != identity["start_ticks"]
                or (proc / "cgroup").read_text().strip() != identity["cgroup"] or _exited(fd)):
            raise _Missing("Test process changed while verifying its identity.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _sample(path, limits, inode, previous=None):
    result = monitor.sample_job(path, previous)
    info = backend.cgroup_path(path).stat()
    if (not result.get("available") or result.get("effective_limits") != limits
            or result.get("local_limits") != limits or info.st_ino != inode
            or result.get("cgroup_id") != f"{info.st_dev}:{inode}"
            or result.get("boot_id") != backend.boot_id()):
        raise _Missing("Kernel limits or cgroup identity could not be confirmed.")
    return result


def _clean_row(row):
    return (row.get("record_consistent") is True and row.get("record_issues") == []
            and row.get("events_truncated") is False)


def _client_finished(row, receipt):
    # systemd-run is a child of the launcher, outside the job cgroup. A
    # service exit and an empty cgroup alone cannot prove this client exited.
    warnings = receipt.get("warnings", [])
    if (not isinstance(warnings, list) or any(
            not isinstance(w, str) or w.startswith("systemd-run client cleanup unconfirmed")
            for w in warnings)):
        return False
    code = receipt.get("systemd_run_exit_code")
    started = (row.get("unit_started") is not None or receipt.get("started_at") is not None
               or receipt.get("invocation_id") is not None)
    return type(code) is int or (not started and code is None)


def _assigned(row, mode, job_id):
    if (not _clean_row(row) or row.get("name") != mode or row.get("job_id") != job_id
            or row.get("requested_limits") != payload.requested(mode)
            or row.get("host", {}).get("boot_id") != backend.boot_id()):
        raise _Missing("The private assignment could not be verified.")


class _Job:
    """One isolated launcher. Only its pidfd can receive cancellation signals."""

    def __init__(self, case, mode):
        self.case, self.mode = case, mode
        self.state = case.path / mode
        self.state.mkdir(mode=0o700)
        self.desired = payload.requested(mode)
        self.limits = payload.limits(*payload.PLANS[mode][:3])
        self.proc = self.launcher = self.job_id = self.row = self.receipt = None
        self.fds = {}

    def wait_for(self, marker, seconds=3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.case.check_cancel()
            try:
                return payload.read(self.state / marker)
            except FileNotFoundError:
                if self.proc.poll() is not None:
                    # Fast OOM or task tests can finish between read and poll.
                    return payload.read(self.state / marker)
            self.case.cancel.wait(0.025)
        raise _Missing("Timed out waiting for a test progress marker.")

    def start(self):
        self.case.check_cancel()
        env = {key: os.environ[key] for key in ("HOME", "USER", "XDG_RUNTIME_DIR",
                                                "DBUS_SESSION_BUS_ADDRESS") if key in os.environ}
        env.update(PATH="/usr/bin:/bin", LC_ALL="C", WSL_RESOURCE_STATE_DIR=str(self.state),
                   DELTA_RESOURCE_STATE_DIR=str(self.state))
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(Path(payload.__file__).resolve()), "launch", self.mode],
            cwd=self.state, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        self.launcher = os.pidfd_open(self.proc.pid)
        self.job_id = self.wait_for("assigned", 3)["job_id"]
        self.ready = self.wait_for("ready", 6)
        if self.ready["job_id"] != self.job_id or self.ready["mode"] != self.mode:
            raise _Missing("The readiness marker does not match this assignment.")
        row = records.read_run(self.state, self.job_id)
        _assigned(row, self.mode, self.job_id)
        unit = backend.unit_name(self.job_id)
        if (row.get("unit") != unit or row.get("cgroup_path") != backend.SLICE_PATH + "/" + unit
                or row.get("cgroup_inode") != self.ready["inode"]):
            raise _Missing("The initial test cgroup identity does not match.")
        self.fds["main"] = _track(self.ready["identity"], row["cgroup_path"])
        self.row = row

    def validate(self):
        row, ready = self.row, self.ready
        actual = backend.verify(self.job_id, row["invocation_id"], ready["identity"]["pid"],
                                self.desired, row["aggregate_invocation_id"])
        if (actual != row["unit_started"] or row["cgroup_inode"] != ready["inode"]
                or ready["slice_inode"] != backend.cgroup_path(backend.SLICE_PATH).stat().st_ino
                or backend.read_limits(row["cgroup_path"], self.limits) != ready["unit"]
                or backend.read_limits(backend.SLICE_PATH, _GROUP) != ready["aggregate"]
                or _exited(self.fds["main"]) or self.proc.poll() is not None):
            raise _Missing("Controller, helper and kernel identities or limits disagree.")
        self.before = self.sample()
        if self.mode == "memory":
            events = self.before["memory_events"] or {}
            if any(not _same(events.get(key), 0) for key in ("max", "oom", "oom_kill")):
                raise _Missing("Memory event baselines are missing or nonzero.")
        if self.mode == "tasks" and payload.task_events(backend.cgroup_path(row["cgroup_path"])) != 0:
            raise _Missing("Task event baseline is nonzero.")
        cpu, mib, tasks, wall = payload.PLANS[self.mode]
        self.case.check(f"{self.mode} CPU %, MiB, tasks, seconds, swap",
                        f"{cpu}, {mib}, {tasks}, {wall}, 0",
                        f"{ready['unit']['cpu_percent']}, {ready['unit']['memory_max_bytes'] // config.MIB}, "
                        f"{ready['unit']['tasks_max']}, {actual['effective_limits']['wall_seconds']}, "
                        f"{ready['unit']['memory_swap_max_bytes']}")

    def sample(self, previous=None):
        return _sample(self.row["cgroup_path"], self.limits, self.row["cgroup_inode"], previous)

    def interrupt(self, sig):
        if self.launcher is None:
            raise _Missing("Launcher tracking is unavailable.")
        if self.proc.poll() is None:
            try:
                signal.pidfd_send_signal(self.launcher, sig)
            except ProcessLookupError:
                pass  # Reap below and verify the receipt and the entire cgroup.

    def expect(self, outcome="succeeded", result="success", code=0, exit_code=0):
        end = time.monotonic() + self.desired["wall_seconds"] + 5
        while self.proc.poll() is None:
            self.case.check_cancel()
            if time.monotonic() >= end:
                raise _Missing("The launcher missed its completion deadline.")
            self.case.cancel.wait(0.04)
        self.case.check_cancel()
        # The controller publishes its receipt and report before exiting.
        final = records.read_run(self.state, self.job_id)
        _assigned(final, self.mode, self.job_id)
        receipt = final.get("receipt")
        if (not receipt or not receipt.get("systemd_result") or not receipt.get("started_at")
                or final.get("unit_started") != self.row["unit_started"]
                or receipt.get("verified_limits") != self.row["effective_limits"]
                or any(receipt.get(k) != self.row[k] for k in (
                    "unit", "invocation_id", "cgroup_path", "cgroup_inode", "aggregate_invocation_id"))):
            raise _Missing("A matching, completed service receipt is unavailable.")
        self.receipt = receipt
        self.case.update_metrics()
        self.case.check(self.mode + " systemd-run client exit confirmed", True,
                        _client_finished(final, receipt), uncertain=True)
        self.case.check(self.mode + " outcome", outcome, receipt.get("outcome"))
        self.case.check(self.mode + " service result", result, receipt["systemd_result"])
        self.case.check(self.mode + " launcher exit", code, self.proc.returncode)
        self.case.check(self.mode + " receipt exit", code, receipt.get("wrapper_exit_code"))
        if "payload_exit_code" not in receipt:
            raise _Missing("Payload exit evidence is unavailable.")
        self.case.check(self.mode + " payload exit", exit_code, receipt["payload_exit_code"])
        return receipt

    def stop_if_running(self):
        if self.proc is not None and self.proc.poll() is None:
            self.interrupt(signal.SIGTERM)

    def _confirm_group(self):
        try:
            backend.confirm_empty(self.row)
        except backend.ControlError:
            # Launcher loss can leave a live service. Never dispatch by numeric
            # PID, unverified manifest or slice name.
            with backend.manager_lock(timeout=2):
                backend.stop_owned(self.row, wait=False)
            backend.confirm_empty(self.row, timeout=4)
            with backend.manager_lock(timeout=2):
                backend.release_idle_slice(self.row["aggregate_invocation_id"])

    def close(self):
        if self.proc is None:
            return
        try:
            try:
                self.proc.wait(timeout=9)
            except subprocess.TimeoutExpired:
                self.interrupt(signal.SIGKILL)
                self.proc.wait(timeout=2)
            if self.row is not None:
                self._confirm_group()
            for fd in self.fds.values():
                if not _exited(fd, 500):
                    raise _Missing("Test process exit could not be verified.")
            if self.job_id is None:
                try:
                    self.job_id = payload.read(self.state / "assigned")["job_id"]
                except FileNotFoundError:
                    # Assignment publication precedes any service operation.
                    # The final UID inventory is still required.
                    return
            final = records.read_run(self.state, self.job_id)
            _assigned(final, self.mode, self.job_id)
            receipt = final.get("receipt")
            if (not receipt or not _client_finished(final, receipt)
                    or receipt.get("wrapper_exit_code") != self.proc.returncode
                    or self.proc.returncode < 0 or self.receipt and receipt != self.receipt):
                raise _Missing("Controller completion is unverified.")
            if self.row is not None and final.get("unit_started") != self.row.get("unit_started"):
                raise _Missing("The recorded unit changed during cleanup.")
            if final.get("unit_started"):
                if (final.get("cgroup_path") != backend.SLICE_PATH + "/" + backend.unit_name(self.job_id)
                        or final.get("cgroup_inode") != receipt.get("cgroup_inode")
                        or final.get("invocation_id") != receipt.get("invocation_id")):
                    raise _Missing("The completed unit identity is uncertain.")
                backend.confirm_empty(final)
                self.receipt = receipt
        finally:
            for fd in [self.launcher, *self.fds.values()]:
                if fd is not None:
                    os.close(fd)


class _Case:
    def __init__(self, row, path, cancel, gate, progress):
        self.row, self.path, self.cancel = row, path, cancel
        self.gate, self.progress = gate, progress
        self.jobs = []

    def check_cancel(self):
        if self.cancel.is_set():
            raise _Cancelled

    def check(self, label, expected, observed, *, valid=None, uncertain=False):
        passed = _same(expected, observed) if valid is None else bool(valid)
        if observed is None and expected is not None:
            uncertain = True
        # Only fixed words, exact expected strings and finite numbers reach the UI.
        if isinstance(observed, str) and observed != expected and observed not in (
                "succeeded", "failed", "unknown", "oom", "timeout", "cancelled", "stopped",
                "success", "oom-kill", "exit-code", "signal", "killed", "exited", "KILL",
                "TERM", "accepted", "uncertain", "launcher", "stop"):
            observed = "unexpected"
        elif observed is not None and type(observed) not in (bool, str) and not _number(observed):
            observed, passed = None, False
        self.row["checks"].append(dict(label=label, expected=expected, observed=observed, passed=passed))
        if not passed:
            if uncertain:
                raise _Missing(label + " lacks conclusive evidence.")
            raise _Failed(label + " did not meet the expected result.")

    def update_metrics(self):
        counters, peaks = [], []
        for job in self.jobs:
            receipt = job.receipt or {}
            cpu = (receipt.get("last_cpu_stat") or {}).get("usage_usec")
            peak = (receipt.get("peak_usage") or {}).get("memory_peak_bytes_kernel")
            if _number(cpu):
                counters.append(cpu)
            if _number(peak):
                peaks.append(peak)
        self.row["metrics"] = {"cpu_seconds": sum(counters) / 1e6 if counters else None,
                               "memory_peak_bytes": max(peaks, default=None)}

    def launch(self):
        self.path.mkdir(mode=0o700)
        case_id = self.row["id"]
        for mode in (("stop", "cancel") if case_id == "shared" else (case_id,)):
            self.check_cancel()
            with backend.manager_lock(timeout=2):
                _inventory([j.row for j in self.jobs])
            job = _Job(self, mode)
            self.jobs.append(job)
            job.start()
        self.check_cancel()
        with backend.manager_lock(timeout=2):
            _inventory([j.row for j in self.jobs])
            for job in self.jobs:
                self.check_cancel()
                job.validate()
            self.slice_inode = self.jobs[0].ready["slice_inode"]
            self.aggregate = _sample(backend.SLICE_PATH, _GROUP, self.slice_inode)
            self.check("Shared CPU %, MiB, tasks, swap", "60, 256, 24, 0",
                       "{:g}, {}, {}, {}".format(self.aggregate["local_limits"]["cpu_percent"],
                           self.aggregate["local_limits"]["memory_max_bytes"] // config.MIB,
                           self.aggregate["local_limits"]["tasks_max"],
                           self.aggregate["local_limits"]["memory_swap_max_bytes"]))
            available = _memory_margin()
            self.check("Available MiB before release", ">= 512", available, valid=available >= 512)
            self.check_cancel()
            if any(j.proc.poll() is not None or _exited(j.fds["main"]) for j in self.jobs):
                raise _Missing("A controller or test process exited before release.")
            # Prepare outside the status lock. One rename releases the whole
            # case, serialized against cancellation, including both siblings.
            payload.publish(self.path / "armed", {j.mode: j.job_id for j in self.jobs})
            with self.gate:
                self.check_cancel()
                (self.path / "armed").replace(self.path / "go")
        self.row["detail"] = "Verified job and shared limits. Waiting for the fixed test result."
        self.progress()
        for job in self.jobs:
            if job.wait_for("running").get("job_id") != job.job_id:
                raise _Missing("No matching payload start evidence.")

    def cpu(self, before, after, low, high):
        interval = (after["monotonic_ns"] - before["monotonic_ns"]) / 1e9
        self.check("Sampling interval (seconds)", ">= 3", interval, valid=interval >= 3, uncertain=True)
        rate = after.get("cpu_percent_one_core")
        self.check("CPU % of one logical CPU", f"{low} to {high}", rate,
                   valid=_number(rate) and low <= rate <= high, uncertain=not _number(rate) or rate < low)
        # Below the quota the scheduler may never have delivered enough CPU
        # to exercise throttling. A flat counter cannot prove a broken limit.
        quota = payload.GROUP[0] if self.row.get("id") == "shared" else payload.PLANS["cpu"][0]
        for key in ("nr_throttled", "throttled_usec"):
            start, finish = ((s.get("cpu_stat") or {}).get(key) for s in (before, after))
            delta = finish - start if _number(start) and _number(finish) and finish >= start else None
            self.check("Increase in " + key, "> 0", delta, valid=delta is not None and delta > 0,
                       uncertain=rate <= quota)

    def shared(self):
        first, sibling = self.jobs
        a, b = first.wait_for("burned", 5), sibling.wait_for("burned", 5)
        after = _sample(backend.SLICE_PATH, _GROUP, self.slice_inode, self.aggregate)
        with backend.manager_lock(timeout=2):
            _inventory([first.row, sibling.row])
        overlap = min(a["finish"], b["finish"]) - max(a["start"], b["start"])
        self.check("Simultaneous load (seconds)", ">= 2.5", overlap, valid=overlap >= 2.5, uncertain=True)
        for job in self.jobs:
            rate = job.sample(job.before).get("cpu_percent_one_core")
            self.check(job.mode + " CPU %", "(0, 65]", rate, valid=_number(rate) and 0 < rate <= 65,
                       uncertain=not _number(rate) or rate == 0)
        self.check_cancel()
        backend.check_identity(first.row)
        runner.stop(first.state, first.job_id)
        stopped = first.expect("stopped", "success", 143)
        self.dispatch(first, stopped, "stop")
        backend.confirm_empty(first.row)
        self.check("Original sibling invocation active", True, backend.check_identity(sibling.row) == "active")
        self.check("Original sibling process alive", True, not _exited(sibling.fds["main"]))
        self.check_cancel()
        sibling.interrupt(signal.SIGINT)
        cancelled = sibling.expect("cancelled", "success", 130)
        self.dispatch(sibling, cancelled, "launcher")
        self.check("Launcher SIGINT", int(signal.SIGINT), cancelled.get("launcher_signal"))
        self.cpu(self.aggregate, after, 30, 78)

    def dispatch(self, job, receipt, source):
        dispatch = receipt.get("stop_dispatch") or {}
        self.check(source + " dispatch", "accepted", dispatch.get("status"))
        self.check(source + " origin", source, dispatch.get("source"))
        self.check(source + " invocation matches", True,
                   dispatch.get("invocation_id") == job.row["invocation_id"])

    def execute(self):
        self.launch()
        self.check_cancel()
        job = self.jobs[0]
        if job.mode == "cpu":
            job.wait_for("burned", 5)
            after = job.sample(job.before)
            payload.publish(job.state / "finish", {"job_id": job.job_id})
            job.expect()
            self.cpu(job.before, after, 15, 50)
        elif job.mode == "memory":
            receipt = job.expect("oom", "oom-kill", 137, None)
            self.check("OOM exit mechanism", "killed", receipt.get("systemd_exit_code"))
            self.check("OOM signal", "KILL", receipt.get("systemd_exit_status"))
            for key in ("max", "oom", "oom_kill"):
                value = (receipt.get("last_memory_events") or {}).get(key)
                self.check("memory.events " + key, "> 0", value, valid=_number(value) and value > 0)
        elif job.mode == "tasks":
            attempt = job.wait_for("attempt")
            job.expect()
            self.check("Tasks at refusal", 8, attempt["current"])
            self.check("Children before refusal", 7, attempt["children"])
            self.check("Fork refusal (EAGAIN)", errno.EAGAIN, attempt["failure"])
            self.check("pids.events max baseline", 0, attempt["before"])
            self.check("pids.events max after refusal", 1, attempt["after"])
        elif job.mode == "timeout":
            child = job.wait_for("descendant")
            job.fds["child"] = _track(child, job.row["cgroup_path"])
            self.check("Child created its own session", True, child["pid"] == child["sid"])
            self.check("Child ignores TERM", True, child["ignores_term"])
            job.expect("timeout", "timeout", 124, None)
        else:
            self.shared()

    def cleanup(self):
        verified = True
        # Signal every still-running launcher before waiting on either sibling.
        for action in ("stop_if_running", "close"):
            for job in self.jobs:
                try:
                    getattr(job, action)()
                except Exception:
                    verified = False
        try:
            with backend.manager_lock(timeout=3):
                _inventory([])
        except Exception:
            verified = False
        self.update_metrics()
        self.row["checks"].append(dict(label="Owned exits and empty tool slice", expected=True,
                                       observed=True if verified else None, passed=verified))
        return verified


def _summary(status):
    status["summary"] = {key: sum(row["status"] == key for row in status["cases"]) for key in _COUNTS}


class _Batch:
    def __init__(self, status, cancel, gate, publish):
        self.status, self.cancel, self.gate, self.publish = status, cancel, gate, publish

    def progress(self):
        _summary(self.status)
        self.publish(self.status)

    def case(self, row, work):
        start = time.monotonic()
        label = row["label"]
        case = _Case(row, work / row["id"], self.cancel, self.gate, self.progress)
        self.status["message"] = "Testing " + label
        row.update(status="running", detail="Checking the assignment and kernel limits before release.")
        self.status["cleanup"] = {"status": "pending", "detail": "Waiting for owned jobs and exit checks."}
        self.progress()
        status, detail = "inconclusive", "Test evidence could not be verified."
        try:
            case.execute()
            status, detail = "passed", "All required observations matched."
        except _Cancelled:
            status, detail = "cancelled", "Cancellation requested."
        except _Failed as exc:
            status, detail = "failed", str(exc)
        except (_Missing, _Blocked) as exc:
            detail = str(exc)
        except Exception:
            detail = "A launch, controller or observation was unavailable."
        finally:
            verified = False
            try:
                verified = case.cleanup()
            finally:
                if not verified:
                    self.status["cleanup"] = {"status": "unverified", "detail": _UNVERIFIED}
                    if status != "failed":
                        status, detail = "inconclusive", _UNVERIFIED
                else:
                    self.status["cleanup"] = {"status": "verified",
                                              "detail": "Owned exits and empty tool slice confirmed."}
                    if self.cancel.is_set() and status != "failed":
                        status, detail = "cancelled", "Cancelled. Cleanup confirmed."
                row.update(status=status, detail=detail, elapsed_seconds=round(time.monotonic() - start, 3))
        self.progress()
        return status == "passed" and verified

    def run(self):
        status = self.status
        work = None
        try:
            with _exclusive() as root:
                if not self.cancel.is_set():
                    _preflight()
                if not self.cancel.is_set():
                    directory = root / status["run_id"]
                    directory.mkdir(mode=0o700)
                    work = directory
                for row in status["cases"]:
                    if row["status"] != "queued":
                        continue
                    if self.cancel.is_set():
                        row.update(status="cancelled", detail="Cancelled before launch.")
                        break
                    if not self.case(row, work):
                        break
                if work and status["cleanup"]["status"] != "unverified":
                    shutil.rmtree(work)
                    work = None
            status.update(state="finished", message="Selected tests finished. Check individual results.")
        except Exception as exc:
            if work is None and self.cancel.is_set():
                row = next(r for r in status["cases"] if r["status"] == "queued")
                row.update(status="cancelled", detail="Cancelled before launch.")
                status["state"] = "finished"
            elif work is None:
                status.update(state="blocked", message=str(exc) if isinstance(exc, _Blocked)
                              else "Preflight could not verify the user manager, controllers or private runtime.")
            else:
                status.update(state="finished", message=_UNVERIFIED,
                              cleanup={"status": "unverified", "detail": _UNVERIFIED})
        for row in status["cases"]:
            if row["status"] == "queued":
                row["status"] = "not_run"
            elif row["status"] == "running":
                row.update(status="inconclusive", detail="Test interrupted.")
        if status["cleanup"]["status"] == "unverified":
            status["message"] = _UNVERIFIED
        elif self.cancel.is_set():
            status["message"] = "Cancellation requested. Check results and cleanup."
        elif status["state"] == "finished" and any(
                r["status"] in ("failed", "inconclusive") for r in status["cases"]):
            status["message"] = "Stopped after the first failed or inconclusive test."
        status["finished_at"] = runner.now()
        _summary(status)
        if work:
            try:
                payload.publish(work / "status.json", status)
            except OSError:
                pass  # Preserve the original private controller store even on ENOSPC.
        return status


class LimitTests:
    """Server-local, bounded replay cache. Only the worker touches the controller."""

    def __init__(self):
        self._lock = threading.Lock()
        self._latest = _initial()
        self._requests = {}
        self._closed = False
        self._thread = None

    def read(self):
        with self._lock:
            return deepcopy(self._latest)

    def _store(self, status):
        self._latest = status
        self._requests[status["request_id"]] = status

    def _publish(self, status):
        with self._lock:
            frame = deepcopy(status)
            if self._cancel.is_set() and frame["state"] == "running":
                frame.update(state="cancelling", message="Cancellation requested. Checking owned jobs.")
            self._store(frame)

    def _worker(self, status):
        try:
            result = _Batch(status, self._cancel, self._lock, self._publish).run()
        except Exception:
            # No private diagnostics or exception text reaches the browser.
            result = status
            for row in result["cases"]:
                if row["status"] in ("running", "queued"):
                    row["status"] = "inconclusive" if row["status"] == "running" else "not_run"
            result.update(state="finished", message=_UNVERIFIED, finished_at=runner.now(),
                          cleanup={"status": "unverified", "detail": _UNVERIFIED})
            _summary(result)
        self._publish(result)

    def start(self, selection, request_id):
        if (not _identifier(request_id) or not isinstance(selection, str)
                or selection not in ("all", *LABELS)):
            return 400, None
        with self._lock:
            if previous := self._requests.get(request_id):
                if selection != previous["selection"]:
                    return 409, None
                return (200 if previous["finished_at"] else 202), deepcopy(previous)
            if self._closed or self._latest["state"] in ("running", "cancelling"):
                return 409, None
            if len(self._requests) >= _MAX_REQUESTS:
                return 429, None
            frame = _initial()
            frame.update(run_id=uuid4().hex, request_id=request_id, selection=selection, state="running",
                         started_at=runner.now(), message="Checking prerequisites and shared slice ownership.")
            for row in frame["cases"]:
                if selection in ("all", row["id"]):
                    row["status"] = "queued"
            _summary(frame)
            self._cancel = threading.Event()
            worker = threading.Thread(target=self._worker, args=(deepcopy(frame),),
                                      name="dashboard-limit-tests", daemon=True)
            worker.start()
            self._thread = worker
            self._store(frame)
            return 202, deepcopy(frame)

    def cancel(self, run_id):
        with self._lock:
            if not _identifier(run_id):
                return 400, None
            if run_id != self._latest["run_id"]:
                return 409, None
            if self._latest["finished_at"]:
                return 200, deepcopy(self._latest)
            self._cancel.set()
            self._latest.update(state="cancelling", message="Cancellation requested. Checking owned jobs.")
            return 202, deepcopy(self._latest)

    def request_shutdown(self):
        with self._lock:
            self._closed = True
            if self._thread and not self._latest["finished_at"]:
                self._cancel.set()
                self._latest["state"] = "cancelling"

    def close(self):
        self.request_shutdown()
        worker = self._thread
        if worker:
            worker.join(timeout=45)
            if worker.is_alive():
                with self._lock:
                    self._latest.update(message=_UNVERIFIED,
                                        cleanup={"status": "unverified", "detail": _UNVERIFIED})
