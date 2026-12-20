"""Coordinate a verified launch, sampling, cancellation and a durable closeout."""

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from uuid import uuid4

from . import __version__, backend, config, monitor, records, session_identity
from .backend import ControlError


def now():
    return datetime.now(UTC).isoformat()


def lookup(state_dir, job_id):
    backend.unit_name(job_id)
    return records.read_run(state_dir, job_id)


def _notice(text):
    # A broken stderr must not prevent a stop or subsequent cleanup attempts.
    try:
        print(f"delta-resource: {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _stop_event(record, kind, data):
    try:
        record.event(kind, data)
    except (OSError, ValueError) as error:
        message = f"could not record {kind}: {error}"
        _notice(message)
        return message
    return None


def _attempt_file(job_id):
    # The latest request must remain distinguishable even if the entire evidence store
    # runs out of space. This short-lived nonce lives in the locked, private runtime dir.
    return backend.RUNTIME / (backend.unit_name(job_id) + ".stop")


def _check_attempt(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ControlError("stop request ID must be a single-link regular file owned by this UID")


@contextmanager
def _attempt_fd(path, flags):
    # Do not truncate before validating the open file. O_NONBLOCK also avoids hanging
    # on a substituted FIFO. The parent directory is private and manager_lock is held.
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        _check_attempt(os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def _remove_attempt(path):
    try:
        _check_attempt(path.lstat())
        path.unlink()
    except FileNotFoundError:
        pass


def _write_attempt(path, request_id):
    raw = request_id.encode("ascii")
    try:
        # In-place invalidation still works if the runtime directory has become
        # read-only. Even a subsequent short write leaves the old ID unusable.
        with _attempt_fd(path, os.O_WRONLY) as fd:
            os.ftruncate(fd, 0)
            if os.write(fd, raw) != len(raw):
                raise OSError("incomplete stop request ID")
        return
    except FileNotFoundError:
        pass
    except PermissionError:
        # A read-only marker can instead be replaced in a writable directory.
        _remove_attempt(path)
    with _attempt_fd(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
        if os.write(fd, raw) != len(raw):
            raise OSError("incomplete stop request ID")


def _dispatch(job, record, signum=None):
    """Caller holds manager_lock and verified identity. stop_owned rechecks before signalling."""
    data = {"source": "launcher" if signum else "stop", "invocation_id": job["invocation_id"],
            "request_id": uuid4().hex}
    if signum:
        data["signal"] = signum
    # Both sources replace the same nonce under the same manager lock. Never use a
    # launcher's in-memory copy as a fallback for a missing or newer attempt.
    try:
        _write_attempt(_attempt_file(job["job_id"]), data["request_id"])
    except (OSError, ControlError) as error:
        _notice(f"cannot save stop request ID, acceptance will be unverified: {error}")
    warning = _stop_event(record, "stop_requested", data) if record else None
    try:
        # A launcher must stay available for the service's post-stop callback.
        if signum:
            backend.stop_owned(job, wait=False)
        else:
            backend.stop_owned(job)
    except (OSError, ValueError, ControlError) as error:
        # A manager timeout can occur before or after it receives the command.
        status = "failed" if type(error) is ControlError else "uncertain"
        message = f"stop dispatch {status}: {error}"
        if warning:
            message += f" ({warning})"
        if record:
            _stop_event(record, "stop_dispatch", {**data, "status": status, "message": message})
        raise
    # Command acceptance and the later cgroup observation are independent facts.
    # A nonblocking launcher dispatch must keep servicing the post-stop callback.
    dispatch = {**data, "status": "accepted", "cleanup_confirmed": None}
    if warning:
        dispatch["message"] = warning
    if not signum:
        try:
            backend.confirm_empty(job)
            dispatch["cleanup_confirmed"] = True
        except (OSError, ValueError, ControlError) as error:
            dispatch["cleanup_confirmed"] = False
            dispatch["cleanup_warning"] = f"stop accepted, job cleanup unconfirmed: {error}"
    if record:
        _stop_event(record, "stop_dispatch", dispatch)
    if dispatch["cleanup_confirmed"] is False:
        if record:
            _stop_event(record, "warning", {"message": dispatch["cleanup_warning"]})
        raise ControlError(dispatch["cleanup_warning"])
    return dispatch


def stop(state_dir, job_id):
    with backend.manager_lock():
        job = lookup(state_dir, job_id)
        if job.get("last_event") == "finished":
            raise ControlError("job is already closing or finished")
        backend.check_identity(job)
        try:
            record = records.RunRecord.open(state_dir, job_id)
        except (OSError, ValueError) as error:
            _notice(f"stop evidence unavailable: {error}")
            record = None
        dispatch = _dispatch(job, record)
        # A capped event log may have dropped a write without raising an exception.
        try:
            saved = lookup(state_dir, job_id).get("stop_dispatch") or {}
            if saved.get("request_id") != dispatch["request_id"] or saved.get("status") != "accepted":
                _notice("stop accepted, but evidence of the dispatch was not retained")
        except (OSError, ValueError, ControlError) as error:
            _notice(f"stop accepted, could not verify the recorded dispatch: {error}")
        try:
            backend.release_idle_slice(job["aggregate_invocation_id"])
        except (OSError, ValueError, ControlError) as error:
            message = f"stop accepted, aggregate cleanup unconfirmed: {error}"
            _notice(message)
            if record:
                _stop_event(record, "warning", {"message": message})


def classify(post, cancelled=None, stopped=False):
    """Preserve actual exit information separately from the wrapper's exit convention."""
    result, code, status = (post.get(k) for k in ("service_result", "exit_code", "exit_status"))
    exit_code = int(status) if code == "exited" and status and status.isdecimal() else None
    sig = getattr(signal, "SIG" + (status or ""), None) if code in ("killed", "dumped") else None
    if result == "oom-kill":
        return "oom", 137, exit_code
    if result == "timeout":
        return "timeout", 124, exit_code
    if cancelled:
        return "cancelled", 128 + cancelled, exit_code
    if stopped:
        return "stopped", 143, exit_code
    if exit_code == 0 and result == "success":
        return "succeeded", 0, 0
    if exit_code or sig:
        return "failed", exit_code or 128 + sig, exit_code
    return "unknown", 125, exit_code


@contextmanager
def peer(listener, expected_path, phase):
    """Validate the peer's local credentials and actual cgroup while it waits on the socket."""
    with listener.accept()[0] as conn:
        conn.settimeout(2)
        pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or Path(f"/proc/{pid}/cgroup").read_text().strip() != "0::" + expected_path:
            raise ControlError("unexpected helper identity")
        with conn.makefile("rb") as stream:
            info = json.loads(stream.readline(2048))
        if (not isinstance(info, dict) or info.get("phase") != phase or
                not isinstance(info.get("invocation_id"), str)):
            raise ControlError("unexpected helper phase")
        yield conn, pid, info


class Job:
    def __init__(self, args, state_dir):
        session = session_identity.from_args(args)
        self.args = args
        self.limits = config.requested_limits(args)
        self.state_dir = state_dir
        self.job_id = uuid4().hex
        self.pty = not args.batch and all(os.isatty(fd) for fd in (0, 1, 2))
        self.host = {"boot_id": backend.boot_id(), "kernel": os.uname().release}
        self.record = records.RunRecord.create(state_dir, {
            "schema": "delta-resource/run-v1", "created_at": now(), "job_id": self.job_id,
            "name": args.name, "task": args.task, "parent_id": args.parent,
            "profile": args.profile, "requested_limits": self.limits, "host": self.host,
            "executable": args.command[0], "tool_version": __version__,
            "io_mode": "pty" if self.pty else "pipe",
            **({"session": session} if session is not None else {}),
        })
        self.path = backend.SLICE_PATH + "/" + backend.unit_name(self.job_id)
        self.identity = {}
        self.aggregate = self.client = self.started_at = self.cancelled = None
        self.last = None
        self.counters = dict.fromkeys(("last_cpu_stat", "last_cpu_stat_at",
                                      "last_memory_events", "last_memory_events_at"))
        self.last_observation = None
        self.post = {}
        self.warnings = []
        self.peaks = dict.fromkeys(("memory_peak_bytes_kernel", "memory_bytes_sampled",
                                    "swap_bytes_sampled", "tasks_sampled", "cpu_percent_one_core_sampled"))
        self.peaks["samples"] = 0

    def signal(self, signum, frame):
        # No locks, I/O or exceptions while a record or service transition is in progress.
        self.cancelled = self.cancelled or signum

    def warn(self, text):
        self.warnings.append(text)
        _notice(text)
        try:
            self.record.event("warning", {"message": text})
        except (OSError, ValueError):
            pass

    def sample(self):
        sample = monitor.sample_job(self.path, self.last)
        self.last_observation = sample
        if not sample["available"]:
            self.record.event("sample", sample)
            return
        self.last = sample
        for field in ("cpu_stat", "memory_events"):
            table = sample.get(field)
            if isinstance(table, dict) and any(value is not None for value in table.values()):
                self.counters["last_" + field] = table
                self.counters["last_" + field + "_at"] = sample.get("timestamp_utc")
        self.peaks["samples"] += 1
        for key, field in (
            ("memory_peak_bytes_kernel", "memory_peak_bytes"),
            ("memory_bytes_sampled", "memory_current_bytes"), ("swap_bytes_sampled", "swap_current_bytes"),
            ("tasks_sampled", "tasks_current"), ("cpu_percent_one_core_sampled", "cpu_percent_one_core"),
        ):
            value = sample.get(field)
            if value is not None and (self.peaks[key] is None or self.peaks[key] < value):
                self.peaks[key] = value
        self.record.event("sample", sample)

    def start(self, listener, address, executable):
        with backend.manager_lock():
            backend.check_manager()
            self.aggregate = backend.acquire_slice(self.limits["aggregate"])
            command = backend.service_command(self.job_id, self.limits, self.pty, address)
            self.client = subprocess.Popen(command)
            end = time.monotonic() + 6
            while not select.select([listener], [], [], 0.1)[0]:
                if self.client.poll() is not None or self.cancelled or time.monotonic() > end:
                    raise ControlError("service did not reach the launch gate")
            with peer(listener, self.path, "start") as (conn, pid, info):
                self.identity = backend.verify(self.job_id, info["invocation_id"], pid,
                                               self.limits, self.aggregate)
                self.record.event("unit_started", self.identity)
                self.sample()
                mask = next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                            if line.startswith("Umask:"))
                request = json.dumps({
                    "argv": self.args.command, "executable": executable, "cwd": os.getcwd(),
                    "env": config.environment(self.job_id, self.limits), "umask": int(mask, 8),
                }).encode()
                if self.cancelled:
                    raise ControlError("cancelled before payload release")
                conn.sendall(request)
                conn.shutdown(socket.SHUT_WR)
                # CLOEXEC closes the gate's only socket on success. On failure it sends errno.
                if error := conn.recv(32):
                    raise ControlError("exec failed: " + os.strerror(int(error)))
                self.started_at = now()
                self.record.event("payload_released", {"started_at": self.started_at})

    def owned(self):
        return {"job_id": self.job_id, "host": self.host, **self.identity}

    def watch(self, listener):
        interval = max(1, self.limits["wall_seconds"] / 3600)
        next_sample = time.monotonic() + interval
        deadline = time.monotonic() + self.limits["wall_seconds"] + 8
        stopping = False
        while self.client.poll() is None:
            if time.monotonic() > deadline:
                raise ControlError("service completion was not confirmed by the deadline")
            if self.cancelled and not stopping and not self.post:
                stopping = True
                try:
                    with backend.manager_lock():
                        backend.check_identity(self.owned())
                        _dispatch(self.owned(), self.record, self.cancelled)
                except (OSError, ValueError, ControlError) as error:
                    # Natural exit can win the race with cancellation. Still accept its callback.
                    self.warn(f"launcher cancellation unconfirmed: {error}")
                deadline = time.monotonic() + 7
            if select.select([listener], [], [], 0.1)[0]:
                with peer(listener, self.path, "post") as (conn, _, info):
                    if info.get("invocation_id") != self.identity["invocation_id"]:
                        raise ControlError("post-stop invocation mismatch")
                    self.post = info
                    self.sample()
                    conn.sendall(b"1")
                deadline = time.monotonic() + 5
            elif time.monotonic() >= next_sample:
                self.sample()
                next_sample = time.monotonic() + interval
        if not self.post:
            raise ControlError("systemd completion data unavailable")

    def cleanup(self):
        # Closing the listener prevents a pending gate from starting on a failed launch.
        if self.identity:
            try:
                backend.confirm_empty(self.identity)
            except (ControlError, OSError, ValueError) as error:
                self.warn(f"initial cleanup check failed: {error}")
                try:
                    with backend.manager_lock():
                        backend.stop_owned(self.owned())
                except (ControlError, OSError, ValueError) as retry_error:
                    self.warn(f"could not confirm stop immediately: {retry_error}")
        if self.client:
            try:
                try:
                    self.client.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Only the child systemd-run client. Never signal a workload by a numeric PID.
                    self.warn("systemd-run client did not exit in time")
                    self.client.kill()
                    self.client.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as error:
                self.warn(f"systemd-run client cleanup unconfirmed: {error}")
        if self.aggregate:
            try:
                with backend.manager_lock():
                    backend.release_idle_slice(self.aggregate)
            except (ControlError, OSError, ValueError) as error:
                self.warn(f"aggregate cleanup unconfirmed: {error}")
        if self.identity:
            # Leave the record open for a verified retry if a service is still populated.
            try:
                backend.confirm_empty(self.identity, timeout=4)
            except (ControlError, OSError, ValueError) as error:
                self.warn(f"final cleanup unconfirmed: {error}")
                raise ControlError("job evidence left open because exit could not be confirmed") from error

    def finish(self):
        if self.started_at:
            # Stop holds this lock through its last dispatch event. After confirmed exit
            # and the finished event no further verified stop can target this invocation.
            with backend.manager_lock():
                row = lookup(self.state_dir, self.job_id)
                attempt = _attempt_file(self.job_id)
                receipt = self._closeout(self._stop_result(row, attempt))
                try:
                    _remove_attempt(attempt)
                except (OSError, ControlError) as error:
                    _notice(f"could not remove temporary stop request ID: {error}")
        else:
            receipt = self._closeout(None)
        # The derived index may need sibling locks. Never hold the user manager lock here.
        self.record.finish(receipt)
        return receipt["wrapper_exit_code"]

    def _stop_result(self, row, attempt):
        request_id = None
        try:
            with _attempt_fd(attempt, os.O_RDONLY) as fd:
                request_id = os.read(fd, 33).decode("ascii")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, ControlError) as error:
            request_id = ""
            self.warn(f"stop request ID could not be verified: {error}")
        dispatch = row.get("stop_dispatch") or {}
        damaged = row.get("events_truncated") or row.get("record_issues")
        if damaged:
            self.warn("incomplete event history, stop requests or results may be missing")
        if not (request_id is not None or dispatch or self.cancelled
                or row.get("lifecycle") == "stop_requested"):
            return None
        if (damaged or not request_id or not backend.HEX_ID.fullmatch(request_id)
                or request_id != dispatch.get("request_id")
                or row.get("lifecycle") != "stop_requested"
                or (dispatch.get("message") and dispatch.get("status") == "accepted")
                or dispatch.get("source") not in ("launcher", "stop")
                or (dispatch.get("source") == "launcher" and dispatch.get("signal") not in
                    (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT))
                or dispatch.get("invocation_id") != self.identity.get("invocation_id")):
            self.warn("latest stop dispatch unverified, preserving the observed service result")
            return {"status": "uncertain", "invocation_id": self.identity.get("invocation_id")}
        for field in ("message", "cleanup_warning"):
            if dispatch.get(field):
                self.warn(dispatch[field])
        return dispatch

    def _closeout(self, dispatch):
        accepted = (dispatch or {}).get("status") == "accepted"
        stopped = accepted and dispatch.get("source") == "stop"
        cancelled = self.cancelled if not self.started_at else None
        if accepted and dispatch["source"] == "launcher":
            cancelled = dispatch["signal"]
        outcome, code, payload_code = classify(self.post, cancelled, stopped)
        if not self.started_at and not self.cancelled:
            outcome, code, payload_code = "launch_failed", 125, None
        receipt = {
            "schema": "delta-resource/receipt-v1", "job_id": self.job_id,
            "started_at": self.started_at, "finished_at": now(), "outcome": outcome,
            "payload_exit_code": payload_code, "systemd_result": self.post.get("service_result"),
            "systemd_exit_code": self.post.get("exit_code"), "systemd_exit_status": self.post.get("exit_status"),
            "wrapper_exit_code": code, "systemd_run_exit_code": self.client.returncode if self.client else None,
            "unit": backend.unit_name(self.job_id), "invocation_id": self.identity.get("invocation_id"),
            "cgroup_path": self.identity.get("cgroup_path"), "cgroup_inode": self.identity.get("cgroup_inode"),
            "aggregate_invocation_id": self.aggregate, "requested_limits": self.limits,
            "verified_limits": self.identity.get("effective_limits"), "peak_usage": self.peaks,
            **self.counters,
            "last_sample_at": (self.last_observation or {}).get("timestamp_utc"),
            "last_sample_available": (self.last_observation or {}).get("available"),
            "launcher_signal": self.cancelled, "stop_dispatch": dispatch,
            "warnings": self.warnings,
            "unknowns": (self.last_observation or {}).get("reasons",
                        (self.last_observation or {}).get("unavailable")),
        }
        try:
            self.record.event("finished", {"outcome": outcome})
        except (OSError, ValueError) as error:
            self.warn(f"could not record finished event: {error}")
        return receipt

    def run(self):
        handlers = {sig: signal.signal(sig, self.signal)
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)}
        try:
            print(f"delta-resource job {self.job_id}", file=sys.stderr, flush=True)
            try:
                executable = config.executable(self.args.command[0])
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    address = "delta-resource-" + uuid4().hex
                    listener.bind("\0" + address)
                    listener.listen(2)
                    self.start(listener, address, executable)
                    self.watch(listener)
            except (ControlError, ValueError, OSError) as error:
                self.warn(str(error))
            finally:
                self.cleanup()
            return self.finish()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
