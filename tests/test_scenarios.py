"""Offline failure injection and explicitly gated, short WSL scenario tests."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
import posix
from pathlib import Path
import runpy
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from wsl_resource import backend, cli, config, monitor, records, runner


def switch(name, default=None):
    """The test switch WSL_RESOURCE_<name>, or else DELTA_RESOURCE_<name>, its name up to 0.9.2.

    For every test module. It is defined here because this file also runs alone inside a job.
    """
    return os.environ.get("WSL_RESOURCE_" + name) or os.environ.get("DELTA_RESOURCE_" + name, default)


LIVE = switch("SCENARIO_TESTS") == "1"
TOOL = ROOT / "bin/wsl-resource"
MIB = 2**20
GROUP = (60, 256, 24)
# CPU percent of one logical CPU, memory MiB, tasks, service runtime seconds.
PLANS = {
    "success": (40, 96, 12, 10),
    "nonzero": (40, 96, 12, 10),
    "cpu": (35, 96, 12, 12),
    "oom": (40, 64, 12, 12),
    "pids": (40, 96, 8, 12),
    "timeout": (40, 96, 12, 5),
    "setsid": (40, 96, 12, 10),
    "lost": (40, 96, 12, 14),
    "stop": (50, 96, 12, 18),
    "cancel": (50, 96, 12, 18),
}


def _options(mode):
    cpu, memory, tasks, wall = PLANS[mode]
    return ["run", "--batch", "--name", mode, "--wall-seconds", str(wall),
            "--cpu-percent", str(cpu), "--memory-mib", str(memory), "--tasks", str(tasks),
            "--swap-mib", "0", "--group-swap-mib", "0", "--group-cpu-percent", str(GROUP[0]),
            "--group-memory-mib", str(GROUP[1]), "--group-tasks", str(GROUP[2]), "--"]


def _limits(cpu, memory, tasks):
    return {"cpu_percent": cpu, "memory_max_bytes": memory * MIB,
            "memory_swap_max_bytes": 0, "tasks_max": tasks}


def _allow_only(services, aggregate, children, owned):
    """The runner never adopts an existing slice, even one with matching limits."""
    expected = {row["unit"] for row in owned}
    if services != expected or children != expected:
        raise backend.ControlError("other or unverified Delta units or cgroups")
    if not owned:
        if aggregate.get("ActiveState") != "inactive" or aggregate.get("ControlGroup"):
            raise backend.ControlError("pre-existing or uncertain aggregate")
    elif (aggregate.get("ActiveState") != "active"
          or aggregate.get("ControlGroup") != backend.SLICE_PATH
          or {row["aggregate_invocation_id"] for row in owned} != {aggregate.get("InvocationID")}
          or set(aggregate["RequiredBy"].split()) - expected):
        raise backend.ControlError("aggregate membership or invocation changed")


class Checks(unittest.TestCase):
    """Keep exact comparisons available to the report writer, including on failure."""

    def setUp(self):
        self.checks = []
        self.details = {}

    def check(self, field, expected, observed, *, valid=None):
        okay = (observed == expected) if valid is None else valid
        self.checks.append(dict(field=field, expected=expected, observed=observed, passed=okay))
        self.assertTrue(okay, f"{field} expected {expected!r}, observed {observed!r}")

    def inconclusive(self, reason):
        self.skipTest(f"inconclusive: {reason}")


class Offline(Checks):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.err = stack.enter_context(redirect_stderr(io.StringIO()))
        # Real private records and manager locks. All cgroups, manager commands,
        # service clients and the launch socket peer are fixtures.
        runtime = self.state / ".runtime"
        runtime.mkdir(mode=0o700)
        cg = self.state / ".cg"
        stack.enter_context(patch.object(backend, "RUNTIME", runtime))
        stack.enter_context(patch.object(backend, "CGROUP", cg))
        stack.enter_context(patch.object(monitor, "_CGROUP_ROOT", cg))
        stack.enter_context(patch.object(subprocess, "run", side_effect=AssertionError("offline")))
        self.client = stack.enter_context(patch.object(subprocess, "Popen"))
        self.client.return_value.poll.return_value = None
        stack.enter_context(patch.object(os, "getpriority", return_value=10))
        stack.enter_context(patch.object(backend, "show", side_effect=self.show))
        stack.enter_context(patch.object(backend, "show_with_slice", side_effect=self.show_with_slice))
        self.commands = []
        stack.enter_context(patch.object(backend, "_output", side_effect=self.manager))
        args = cli.parser().parse_args([*_options("success"), "fixture"])
        args.command.pop(0)
        self.job = runner.Job(args, self.state)
        self.path = cg / self.job.path.lstrip("/")
        self.path.mkdir(parents=True)
        (self.path.parent / "cgroup.procs").write_text("")
        self.controllers = self.path.parent.parent / "cgroup.controllers"
        self.controllers.write_text("cpu pids memory")
        self.slice_id = "a" * 32
        self.invocation = "b" * 32
        self.pid = 123456
        self.conn = Mock()
        self.conn.recv.return_value = b""
        peer = stack.enter_context(patch.object(runner, "peer"))
        peer.return_value.__enter__.return_value = self.conn, self.pid, {"invocation_id": self.invocation}
        waiter = MagicMock(return_value=True)  # The launch gate connects at once.
        waiter.__enter__.return_value = waiter
        stack.enter_context(patch.object(runner, "_Waiter", return_value=waiter))
        for directory, cpu, memory, tasks in (
            (self.path, "40000 100000", "100663296", "12"),
            (self.path.parent, "60000 100000", "268435456", "24"),
        ):
            for key, value in {"cpu.max": cpu, "memory.max": memory, "memory.swap.max": "0",
                               "pids.max": tasks, "cgroup.events": "populated 1",
                               "memory.current": "512", "cpu.stat": "usage_usec 12345",
                               "memory.events": "oom 0\noom_kill 0"}.items():
                (directory / key).write_text(value)

    def show_with_slice(self, unit):
        aggregate = self.show(backend.SLICE)
        return self.show(unit), aggregate

    def show(self, name=None, timeout=4):
        if not name:
            return {"ControlGroup": backend.USER_GROUP}
        if name == backend.SLICE:
            return dict(Id=name, ActiveState="active", Transient="yes", ControlGroup=backend.SLICE_PATH,
                        InvocationID=self.slice_id, Description=backend.SLICE_LABEL,
                        RequiredBy=backend.unit_name(self.job.job_id))
        return dict(Id=name, Slice=backend.SLICE, ActiveState="active", Transient="yes",
                    ControlGroup=self.job.path, InvocationID=self.invocation, MainPID=str(self.pid),
                    Description=backend.JOB_LABEL + self.job.job_id, KillMode="control-group",
                    TimeoutStopUSec="2s", SendSIGKILL="yes", OOMPolicy="kill", Delegate="no", Restart="no")

    def manager(self, *command, **kw):
        if command[-1] == "RuntimeMaxUSec":
            return "t 10000000"
        if "stop" in command and command[-1] == backend.unit_name(self.job.job_id):
            self.commands.append(command[-1])
            (self.path / "cgroup.events").write_text("populated 0")
            return ""
        raise AssertionError("unexpected management command")

    def start(self):
        with patch.object(config, "environment", return_value={}):
            self.job.start(Mock(), "test", "/fixture")

    def test_conflicting_or_unowned_aggregate(self):
        active = self.show(backend.SLICE)
        inactive = {"ActiveState": "inactive", "ControlGroup": ""}
        _allow_only(set(), inactive, set(), [])
        for name, services, props, children in (
            ("active", set(), active, set()), ("unknown", set(), {}, set()),
            ("competing unit", {"foreign.service"}, inactive, set()),
            ("unexplained cgroup", set(), inactive, {"orphan.service"}),
        ):
            with self.assertRaises(backend.ControlError):
                _allow_only(services, props, children, [])
            self.check(name, 0, self.client.call_count)
        with self.assertRaises(backend.ControlError):
            backend.acquire_slice(_limits(50, 256, 24))
        self.check("manager mutations", [], self.commands)

    def test_missing_controllers_and_wrong_readback_never_release(self):
        for controller in ("cpu", "memory", "pids"):
            self.controllers.write_text(" ".join(sorted(backend.REQUIRED - {controller})))
            with self.assertRaisesRegex(backend.ControlError, controller):
                self.start()
            self.check(f"no {controller}, service starts", 0, self.client.call_count)
        self.controllers.write_text("cpu memory pids")
        for scope, directory in (("unit", self.path), ("aggregate", self.path.parent)):
            for name in ("cpu.max", "memory.max", "memory.swap.max", "pids.max"):
                path = directory / name
                desired = path.read_text()
                path.write_text("max")
                with self.assertRaises(backend.ControlError):
                    self.start()
                self.check(f"{scope} {name} requested {desired}, actual max, releases",
                           0, self.conn.sendall.call_count)
                path.write_text(desired)
        self.start()
        self.check("positive control releases", 1, self.conn.sendall.call_count)

    def test_stale_boot_invocation_inode_and_pid(self):
        self.pid += 1
        with self.assertRaises(backend.ControlError):
            self.start()
        self.check("wrong gate MainPID, releases", 0, self.conn.sendall.call_count)
        self.pid -= 1
        self.start()
        for key, value in (("host", {"boot_id": "previous"}), ("invocation_id", "c" * 32),
                           ("cgroup_inode", 0), ("aggregate_invocation_id", "d" * 32)):
            with self.assertRaises(backend.ControlError):
                backend.stop_owned(self.job.owned() | {key: value})
            self.check(f"stale {key}, dispatched units", [], self.commands)

    def test_second_gate_rejects_changed_limits_and_foreign_units(self):
        self.start()
        parent = self.path.parent.parent
        while parent != backend.CGROUP:
            for filename in ("cpu.max", "memory.max", "memory.swap.max", "pids.max"):
                (parent / filename).write_text("max 100000" if filename == "cpu.max" else "max")
            parent = parent.parent
        self.tmp = self.state
        service = _Service(self, "success")
        service.row = records.read_run(self.state, self.job.job_id)
        service.ready = dict(hidden=True, identity={"pid": self.pid}, kernel={
            "unit": backend.read_limits(self.job.path, service.expected),
            "aggregate": backend.read_limits(backend.SLICE_PATH, _limits(*GROUP)),
        })
        unit = service.row["unit"]
        with patch.object(subprocess, "run") as listing:
            listing.return_value.stdout = unit + " loaded active running fixture\n"
            _inventory([service.row])
            service.validate()
            listing.return_value.stdout += "delta-resource-other.service loaded active running other\n"
            with self.assertRaises(backend.ControlError):
                _inventory([service.row])
        (self.path.parent / "memory.max").write_text("max")
        with self.assertRaises(backend.ControlError):
            service.validate()
        self.check("second gate workload release", False, (service.state / "go").exists())
        with patch.object(sys.modules[__name__], "LIVE", False):
            with self.assertRaises(backend.ControlError):
                _check_inside("success", self.job.job_id)

    def test_launcher_killed_before_release(self):
        # SIGKILL of the sole launch writer leaves EOF after the gate hello.
        # Exercise the real gate entry point with no socket, process or exec.
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("3i", self.pid, os.getuid(), os.getgid())
        conn.recv.return_value = b""
        with patch("_socket.socket", return_value=conn), patch.object(posix, "execve") as execute, \
                patch.object(posix, "_exit", side_effect=sys.exit), \
                patch.object(sys, "argv", ["_gate.py", "fixture", "start"]), \
                patch.dict(posix.environ, {b"INVOCATION_ID": self.invocation.encode()}):
            with self.assertRaises(SystemExit) as exc:
                runpy.run_module("wsl_resource._gate", run_name="__main__")
        self.check("hello sent before EOF", 1, conn.sendall.call_count)
        self.check("gate exit", 125, exc.exception.code)
        self.check("exec attempts", 0, execute.call_count)

    def test_missing_and_denied_counters(self):
        self.start()
        (self.path / "cpu.stat").unlink()
        (self.path / "cgroup.events").unlink()
        original = os.open

        def denied(name, *args, **kw):
            if name == "memory.events":
                raise PermissionError(errno.EACCES, "fixture read denied")
            return original(name, *args, **kw)

        with patch.object(os, "open", side_effect=denied):
            self.job.sample()
        partial = self.job.last_observation
        self.check("unreadable counters", [None, None], [partial["cpu_stat"], partial["memory_events"]])
        self.details["counter_errors"] = partial["reasons"]
        with self.assertRaises(backend.ControlError):
            backend.confirm_empty(self.job.identity)
        self.check("missing cgroup.events, still present", True, self.path.is_dir())
        with patch.object(Path, "read_text", side_effect=PermissionError(errno.EACCES, "denied")):
            with self.assertRaises((PermissionError, backend.ControlError)):
                backend.confirm_empty(self.job.identity)
        (self.path / "cgroup.events").write_text("populated 0")
        self.check("explicit zero accepted", None, backend.confirm_empty(self.job.identity))
        self.job.post = dict(service_result="success", exit_code="exited", exit_status="0")
        self.job.client.returncode = 0
        self.job.finish()
        receipt = records.read_run(self.state, self.job.job_id)["receipt"]
        self.check("last valid CPU counter", 12345, receipt["last_cpu_stat"]["usage_usec"])
        self.check("last valid OOM counter", 0, receipt["last_memory_events"]["oom_kill"])

    def test_logging_enospc_keeps_verified_stop(self):
        self.start()
        with patch.object(records, "_write", side_effect=OSError(errno.ENOSPC, "disk full")), \
                patch.object(backend, "check_identity", wraps=backend.check_identity) as checks:
            runner.stop(self.state, self.job.job_id)
        self.check("identity checks", 2, checks.call_count)
        self.check("verified manager commands", [self.job.identity["unit"]], self.commands)
        self.check("audit gap reported", True, "disk full" in self.err.getvalue())
        self.job.client.returncode = 7
        self.job.post = dict(service_result="exit-code", exit_code="exited", exit_status="7")
        self.check("wrapper", 7, self.job.finish())
        receipt = records.read_run(self.state, self.job.job_id)["receipt"]
        self.check("outcome", "failed", receipt["outcome"])
        self.check("dispatch", "uncertain", receipt["stop_dispatch"]["status"])

    def test_log_cap_cannot_resurrect_prior_stop(self):
        self.start()
        runner.stop(self.state, self.job.job_id)
        prior = records.read_run(self.state, self.job.job_id)["stop_dispatch"]
        self.check("initial dispatch", "accepted", prior["status"])
        log = self.job.record.directory / "events.jsonl"
        with patch.object(records, "MAX_EVENTS_BYTES", log.stat().st_size + 256), \
                patch.object(backend, "stop_owned", side_effect=backend.ManagerError("timeout")):
            with self.assertRaises(backend.ManagerError):
                runner.stop(self.state, self.job.job_id)
        row = records.read_run(self.state, self.job.job_id)
        self.check("event cap visible", True, row["events_truncated"])
        self.job.post = dict(service_result="timeout", exit_code="exited", exit_status="0")
        self.job.client.returncode = 1
        self.check("wrapper", 124, self.job.finish())
        receipt = records.read_run(self.state, self.job.job_id)["receipt"]
        self.check("service outcome", "timeout", receipt["outcome"])
        self.check("newest dispatch", "uncertain", receipt["stop_dispatch"]["status"])
        self.check("audit warning", True, bool(receipt["warnings"]))

    def test_corrupt_events_and_conflicting_receipt(self):
        self.start()
        damaged = (b'{"kind":"sample","timestamp_utc":"t","data":{"bad":"\\ud800"}}\n'
                   b'{"interrupted":')
        log = self.job.record.directory / "events.jsonl"
        with log.open("ab") as stream:
            stream.write(damaged)
        row = records.read_run(self.state, self.job.job_id)
        self.check("valid sample retained", 12345, row["sample"]["cpu_usage_usec"])
        self.check("issues before finish", True, bool(row["record_issues"]))
        self.job.post = dict(service_result="success", exit_code="exited", exit_status="0")
        self.job.client.returncode = 0
        self.job.finish()
        path = self.job.record.directory / "receipt.json"
        data = json.loads(path.read_bytes()) | {"invocation_id": "e" * 32}
        path.chmod(0o600)
        path.write_text(json.dumps(data))
        with patch.object(monitor, "probe_host", return_value={}), redirect_stdout(io.StringIO()) as out, \
                patch.dict(os.environ, WSL_RESOURCE_STATE_DIR="", DELTA_RESOURCE_STATE_DIR=str(self.state)):
            row, = cli.snapshot(self.state, {})["jobs"]
            self.check("status", "inconsistent", row["status"])
            self.check("verified outcome", None, row["outcome"])
            self.check("report exit", 125, cli.main(["report", self.job.job_id]))
            self.check("no false success", False, "succeeded" in out.getvalue())
        self.check("malformed bytes retained", True, damaged in log.read_bytes())

    def test_gpu_observation_and_visibility(self):
        gpu = b"0,GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee,Fixture,8192,8180,99\n"
        with patch.object(shutil, "which", return_value="/fixture/nvidia-smi"), \
                patch.object(monitor, "_query", side_effect=[
                    gpu, b"", b"0,N/A,Fixture,8192,N/A,[N/A]\n", b"",
                    subprocess.TimeoutExpired("fixture", 1), gpu,
                ]) as query:
            high = monitor.probe_host()["gpu"]
            missing = monitor.probe_host()["gpu"]
            timeout = monitor.probe_host()["gpu"]
            context = monitor.sample_job(self.job.path, include_gpu=True)["gpu"]
        self.check("high device utilization", 99, high["devices"][0]["utilization_percent"])
        self.check("device usage bytes", 8180 * MIB, high["devices"][0]["memory_used_bytes"])
        self.check("empty compute rows", None, high["processes"])
        self.check("N/A", [None, None], [missing["devices"][0][k]
                                       for k in ("utilization_percent", "memory_used_bytes")])
        self.check("timeout", [None, None], [timeout["devices"], timeout["processes"]])
        self.check("skipped process query on timeout", 6, query.call_count)
        self.check("device usage not attributed", None, context["job_memory_used_bytes"])
        self.details.update(device_scope=high["scope"], warnings=timeout["reasons"],
                            gpu_quota="unsupported", host_pressure_backoff="observation only")
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="2"):
            for policy, expected in (("hide", ""), ("inherit", "2")):
                env = config.environment(self.job.job_id, self.job.limits | {"gpu_visibility": policy})
                self.check(f"{policy} CUDA visibility", expected, env["CUDA_VISIBLE_DEVICES"])

    def test_exit_137_is_not_oom_proof(self):
        ordinary = dict(service_result="exit-code", exit_code="exited", exit_status="137")
        oom = dict(service_result="oom-kill", exit_code="killed", exit_status="KILL")
        self.check("ordinary 137", ("failed", 137, 137), runner.classify(ordinary))
        self.check("reported OOM kill", ("oom", 137, None), runner.classify(oom))
        timeout = dict(service_result="timeout", exit_code="exited", exit_status="0")
        for source, control, label in (("stop", {"stopped": True}, ("stopped", 143, 0)),
                                       ("cancel", {"cancelled": signal.SIGINT}, ("cancelled", 130, 0))):
            # 0.8.0: a timeout result is labelled by the request unless the limit came first.
            self.check(source + " and timeout", label, runner.classify(timeout, **control))
            self.check(source + " after the time limit", ("timeout", 124, 0),
                       runner.classify(timeout, **control, limit_first=True))
            self.check(source + " and OOM", ("oom", 137, None), runner.classify(oom, **control))


def _inventory(owned):
    """Caller holds the manager lock. Compare the whole UID, not just this store."""
    backend.check_manager()
    listing = subprocess.run([
        backend.SYSTEMCTL, "--user", "--no-pager", "--all", "--no-legend", "--plain", "--full",
        "list-units", backend.JOB_PREFIX + "*.service",
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3, check=True,
        env={**os.environ, "LC_ALL": "C", "SYSTEMD_COLORS": "0", "SYSTEMD_URLIFY": "0"})
    services = {line.split()[0] for line in listing.stdout.splitlines() if line.strip()}
    group = backend.CGROUP / backend.SLICE_PATH.lstrip("/")
    try:
        children = {child.name for child in group.iterdir() if child.is_dir()}
        if not owned or (group / "cgroup.procs").read_text().strip():
            raise backend.ControlError("unexpected slice cgroup or direct members")
    except FileNotFoundError:
        children = set()
    aggregate = backend.show(backend.SLICE)
    _allow_only(services, aggregate, children, owned)
    for row in owned:
        backend.check_identity(row)
    if owned:
        backend.read_limits(backend.SLICE_PATH, _limits(*GROUP))
    return dict(services=sorted(services), children=sorted(children), slice_state=aggregate["ActiveState"])


def _self_identity():
    return dict(pid=os.getpid(), sid=os.getsid(0),
                start_ticks=Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
                cgroup=Path("/proc/self/cgroup").read_text().strip())


def _publish(path, **info):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(info, allow_nan=False))
    tmp.replace(path)


def _wait_file(path, seconds, process=None):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            if process is not None and process.poll() is not None:
                # A fast OOM can finish between the first read and poll.
                if path.exists():
                    continue
                raise RuntimeError(f"launcher exited {process.returncode} before {path.name}")
        time.sleep(0.02)
    raise TimeoutError(f"deadline waiting for {path.name}")


def _check_inside(mode, job_id):
    relative = backend.SLICE_PATH + "/" + backend.unit_name(job_id)
    if not LIVE or _self_identity()["cgroup"] != "0::" + relative:
        raise backend.ControlError("scenario payload outside its opted-in job")
    return dict(unit=backend.read_limits(relative, _limits(*PLANS[mode][:3])),
                aggregate=backend.read_limits(backend.SLICE_PATH, _limits(*GROUP)))


def _pids_trial(group):
    def events():
        return int(dict(line.split() for line in (group / "pids.events").read_text().splitlines())["max"])

    before = events()
    children = []
    read_fd, write_fd = os.pipe()
    failure = None
    try:
        for _ in range(16):
            try:
                pid = os.fork()
            except OSError as exc:
                failure = exc.errno
                break
            if pid == 0:
                try:
                    os.close(write_fd)
                    select.select([read_fd], [], [], 4)
                finally:
                    os._exit(0)
            children.append(pid)
        return dict(children=len(children), failure=failure, before=before, after=events(),
                    current=int((group / "pids.current").read_text()))
    finally:
        os.close(write_fd)
        os.close(read_fd)
        for pid in children:
            os.waitpid(pid, 0)


def _payload(mode):
    """Only the real launcher calls this path. Wait for independent observer approval."""
    job_id = os.environ["DELTA_RESOURCE_JOB_ID"]
    state = Path(os.environ["DELTA_RESOURCE_STATE_DIR"])
    limits = _check_inside(mode, job_id)
    if mode in ("stop", "cancel", "lost"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    _publish(state / "ready", job_id=job_id, identity=_self_identity(), kernel=limits,
             hidden=all(os.environ.get(key) == value for key, value in config.GPU_HIDE.items()))
    go = _wait_file(state / "go", 8)
    if go.get("job_id") != job_id or _check_inside(mode, job_id) != limits:
        return 125
    _publish(state / "running", mode=mode)
    if mode in ("cpu", "stop", "cancel"):
        start = time.monotonic()
        end = start + 3.2
        while time.monotonic() < end:
            pass
        _publish(state / "burned", start=start, finish=time.monotonic())
        if mode == "cpu":
            _wait_file(state / "finish", 4)
        else:
            time.sleep(16)
    elif mode == "oom":
        blocks = []
        for _ in range(12):
            block = bytearray(10 * MIB)
            for offset in range(0, len(block), 4096):
                block[offset] = 1
            blocks.append(block)
        return 63  # A surviving allocation is a failed scenario, never simulated OOM.
    elif mode == "pids":
        group = backend.cgroup_path(backend.SLICE_PATH + "/" + backend.unit_name(job_id))
        _publish(state / "attempt", **_pids_trial(group))
    elif mode in ("timeout", "setsid"):
        if os.fork() == 0:
            try:
                os.setsid()
                if mode == "timeout":
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                _publish(state / "descendant", **_self_identity(),
                         ignores_term=signal.getsignal(signal.SIGTERM) == signal.SIG_IGN)
                time.sleep(16)
            finally:
                os._exit(0)
        if mode == "setsid":
            _wait_file(state / "finish", 5)
        else:
            time.sleep(16)
    elif mode == "lost":
        time.sleep(16)
    elif mode == "nonzero":
        return 17
    return 0


def _exited_or_empty(identity):
    """Independent cleanup evidence. A lost counter alone never proves removal."""
    folder = backend.CGROUP / identity["cgroup_path"].lstrip("/")
    try:
        inode = folder.stat().st_ino
        lines = (folder / "cgroup.events").read_text().splitlines()
        same = inode == identity["cgroup_inode"] == folder.stat().st_ino
    except FileNotFoundError:
        try:
            folder.stat()
        except FileNotFoundError:
            return "removed"
        return "counter missing"
    if not same:
        return "inode changed"
    rows = [s.split() for s in lines if s.split()[:1] == ["populated"]]
    return "empty" if rows == [["populated", "0"]] else "possibly populated"


class _Service:
    """One launcher child, one private store, no numeric PID signalling."""

    def __init__(self, case, mode):
        self.case, self.mode = case, mode
        self.state = case.tmp / mode
        self.state.mkdir(mode=0o700)
        self.cpu, self.memory, self.tasks, self.wall = PLANS[mode]
        self.expected = _limits(self.cpu, self.memory, self.tasks)
        self.info = case.details[mode] = dict(requested=self.expected, aggregate=_limits(*GROUP),
                                             wall_seconds=self.wall, released=False)
        self.proc = self.row = None
        self.fds = {}
        self.env = {**os.environ, "WSL_RESOURCE_STATE_DIR": str(self.state), "DELTA_RESOURCE_STATE_DIR": str(self.state)}

    def start(self):
        with (self.state / "diagnostic").open("wb") as stderr:
            self.proc = subprocess.Popen([
                str(TOOL), *_options(self.mode), sys.executable, "-I", "-S", "-B",
                str(Path(__file__).resolve()), "--payload", self.mode,
            ], env=self.env, cwd=self.state, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=stderr)
        self.ready = _wait_file(self.state / "ready", 6, self.proc)
        self.row = records.read_run(self.state, self.ready["job_id"])
        self.info.update(job_id=self.row["job_id"], unit=self.row.get("unit"),
                         invocation=self.row.get("invocation_id"), kernel=self.ready["kernel"],
                         aggregate_invocation=self.row.get("aggregate_invocation_id"),
                         verified=self.row.get("effective_limits"), cgroup_inode=self.row.get("cgroup_inode"))
        self.track("main", self.ready["identity"])

    def track(self, name, identity):
        pid = identity["pid"]
        self.fds[name] = os.pidfd_open(pid)
        self.info[name] = identity
        path = Path("/proc") / str(pid)
        ticks = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
        if (ticks != identity["start_ticks"]
                or (path / "cgroup").read_text().strip() != identity["cgroup"]
                or identity["cgroup"] != "0::" + self.row["cgroup_path"]
                or select.select([self.fds[name]], [], [], 0)[0]):
            raise backend.ControlError("process identity unavailable or changed")

    def validate(self):
        # No load until all three views (manifest, parent and child) agree.
        row = self.row
        desired = row["requested_limits"]
        if (not row["record_consistent"] or row["record_issues"] or row["name"] != self.mode
                or not self.ready["hidden"] or desired["wall_seconds"] != self.wall
                or desired["aggregate"] != _limits(*GROUP)
                or any(desired[k] != v for k, v in self.expected.items())):
            raise backend.ControlError("inconsistent assignment, evidence or visibility")
        observed = backend.verify(row["job_id"], row["invocation_id"], self.ready["identity"]["pid"],
                                  desired, row["aggregate_invocation_id"])
        if observed != row["unit_started"]:
            raise backend.ControlError("live invocation or enforcement differs from launch")
        for level, where, limits in (("unit", row["cgroup_path"], self.expected),
                                     ("aggregate", backend.SLICE_PATH, _limits(*GROUP))):
            if backend.read_limits(where, limits) != self.ready["kernel"][level]:
                raise backend.ControlError("kernel and in-job limit readings disagree")
        self.before = monitor.sample_job(row["cgroup_path"])
        self.info["baseline"] = self.before
        if not self.before["available"] or self.before["effective_limits"] != self.expected:
            raise backend.ControlError("incomplete or tighter ancestor limits")
        if self.mode == "oom":
            events = self.before["memory_events"] or {}
            if any(events.get(field) != 0 for field in ("max", "oom", "oom_kill")):
                raise backend.ControlError("OOM baseline missing or nonzero")
        if self.mode == "pids":
            text = (backend.cgroup_path(row["cgroup_path"]) / "pids.events").read_text()
            if "max 0" not in text.splitlines():
                raise backend.ControlError("pids.events baseline missing or nonzero")

    def mark(self, name):
        _publish(self.state / name, job_id=self.row["job_id"])

    def read(self, name, seconds=3):
        data = _wait_file(self.state / name, seconds, self.proc)
        self.info[name] = data
        return data

    def stop(self):
        backend.check_identity(self.row)
        result = subprocess.run([str(TOOL), "stop", self.row["job_id"]], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
        self.case.check(self.mode + " stop client exit", 0, result.returncode)

    def empty(self):
        result = _exited_or_empty(self.row)
        self.case.check(self.mode + " cgroup cleanup", "removed or populated 0", result,
                        valid=result in ("removed", "empty"))
        backend.confirm_empty(self.row)
        for name, fd in self.fds.items():
            self.case.check(f"{self.mode} {name} pidfd exited", True,
                            bool(select.select([fd], [], [], 0.5)[0]))

    def expect(self, outcome="succeeded", result="success", code=0, payload=0):
        wrapper = self.proc.wait(timeout=self.wall + 5)
        final = records.read_run(self.state, self.row["job_id"])
        receipt = final["receipt"]
        self.info["receipt"] = receipt
        self.info["exit"] = wrapper
        self.empty()
        self.case.check(self.mode + " record consistency", True, final["record_consistent"])
        self.case.check(self.mode + " record issues", [], final["record_issues"])
        if not receipt or not receipt.get("systemd_result"):
            self.case.inconclusive(self.mode + " missing service result")
        self.case.check(self.mode + " verified limits", self.row["effective_limits"], receipt["verified_limits"])
        self.case.check(self.mode + " outcome, systemd, client, receipt exit, payload",
                        [outcome, result, code, code, payload],
                        [receipt["outcome"], receipt["systemd_result"], wrapper,
                         receipt["wrapper_exit_code"], receipt["payload_exit_code"]])
        return receipt

    def cleanup(self):
        try:
            if self.proc and self.proc.poll() is None:
                # Only our own unreaped launcher child. It performs identity-checked cancellation.
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=9)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
            if not self.row:
                rows = records.list_runs(self.state)
                if len(rows) == 1 and rows[0].get("unit_started"):
                    self.row = rows[0]
            if not self.row:
                return
            if _exited_or_empty(self.row) not in ("removed", "empty"):
                try:
                    self.stop()
                except (OSError, backend.ControlError, subprocess.SubprocessError) as exc:
                    self.info["cleanup_warning"] = str(exc)
                backend.confirm_empty(self.row, timeout=self.wall + 3)
            self.empty()
            with backend.manager_lock():
                backend.release_idle_slice(self.row["aggregate_invocation_id"])
                # SIGKILL can prevent the launcher's normal nonce cleanup.
                latest = records.read_run(self.state, self.row["job_id"])
                nonce = (latest.get("stop_dispatch") or {}).get("request_id")
                if nonce:
                    path = runner._attempt_file(self.row["job_id"])
                    try:
                        with runner._attempt_fd(path, os.O_RDONLY) as fd:
                            if os.read(fd, 33) == nonce.encode("ascii"):
                                runner._remove_attempt(path)
                    except FileNotFoundError:
                        pass
        finally:
            for fd in self.fds.values():
                os.close(fd)


@unittest.skipUnless(LIVE, "requires WSL_RESOURCE_SCENARIO_TESTS=1")
class Live(Checks):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="delta-scenarios-", dir="/tmp"))
        self.actors = []
        self.addCleanup(self.cleanup)
        self.preflight_done = False
        try:
            if not LIVE or not hasattr(os, "pidfd_open"):
                self.inconclusive("live opt-in or pidfd support missing")
            with backend.manager_lock(timeout=2):
                self.details["preflight"] = _inventory([])
            self.preflight_done = True
        except (backend.ControlError, subprocess.SubprocessError, ValueError, OSError, KeyError) as exc:
            self.inconclusive(f"preflight refused: {exc}")

    def launch(self, *modes):
        if (len(modes) != 1 and modes != ("stop", "cancel")) or self.actors:
            self.fail("only the fixed sibling pair may overlap")
        try:
            for mode in modes:
                if self.actors:
                    with backend.manager_lock(timeout=2):
                        _inventory([self.actors[0].row])
                service = _Service(self, mode)
                self.actors.append(service)
                service.start()
            with backend.manager_lock(timeout=2):
                self.details["before_go"] = _inventory([s.row for s in self.actors])
                for service in self.actors:
                    service.validate()
                self.aggregate = monitor.sample_job(backend.SLICE_PATH)
                self.details["aggregate_before"] = self.aggregate
                if self.aggregate["effective_limits"] != _limits(*GROUP):
                    self.inconclusive("aggregate not independently bounded")
                available = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                                 if line.startswith("MemAvailable:") and line.endswith(" kB"))
                if available < 512 * 1024:
                    self.inconclusive("test safety margin below 512 MiB available")
                for service in self.actors:
                    service.mark("go")
                    service.info["released"] = True
        except (RuntimeError, subprocess.SubprocessError, ValueError, OSError, KeyError, StopIteration) as exc:
            self.inconclusive(f"workload verification or launch failed: {exc}")
        for service in self.actors:
            service.read("running")
        return self.actors

    def cleanup(self):
        # ExitStack runs all callbacks even when cleanup of one member fails.
        try:
            with ExitStack() as stack:
                for service in self.actors:
                    stack.callback(service.cleanup)
            if self.preflight_done:
                with backend.manager_lock(timeout=3):
                    final = _inventory([])
                self.check("final UID inventory", dict(services=[], children=[], slice_state="inactive"), final)
        except BaseException:
            self.details["retained_state"] = str(self.tmp)
            print(f"Cleanup unverified, retained private state {self.tmp}", file=sys.stderr)
            raise
        else:
            shutil.rmtree(self.tmp)

    def test_success(self):
        job, = self.launch("success")
        job.expect()

    def test_nonzero(self):
        job, = self.launch("nonzero")
        job.expect("failed", "exit-code", 17, 17)

    def test_oom(self):
        job, = self.launch("oom")
        receipt = job.expect("oom", "oom-kill", 137, None)
        last = receipt.get("last_memory_events") or {}
        for key in ("max", "oom", "oom_kill"):
            if last.get(key) is None:
                self.inconclusive("unobserved memory.events " + key)
            self.check("memory.events " + key, "> 0", last[key], valid=last[key] > 0)
        self.check("OOM exit mechanism", "killed", receipt["systemd_exit_code"])

    def test_pids(self):
        job, = self.launch("pids")
        attempt = job.read("attempt")
        job.expect()
        self.check("fork errno", errno.EAGAIN, attempt["failure"])
        self.check("tasks at failure", 8, attempt["current"])
        self.check("successful children", 7, attempt["children"])
        self.check("pids.events max increase", 1, attempt["after"] - attempt["before"])

    def descendant(self, mode):
        job, = self.launch(mode)
        data = job.read("descendant")
        job.track("child", data)
        self.check("new session leader", data["pid"], data["sid"])
        self.check("child ignores TERM", mode == "timeout", data["ignores_term"])
        if mode == "setsid":
            job.mark("finish")
            job.expect()
        else:
            job.expect("timeout", "timeout", 124, None)

    def test_wall_timeout_ignoring_term(self):
        self.descendant("timeout")

    def test_natural_exit_setsid(self):
        self.descendant("setsid")

    def test_lost_launcher_recovery(self):
        job, = self.launch("lost")
        job.proc.kill()
        self.check("launcher killed after release", -signal.SIGKILL, job.proc.wait(timeout=3))
        self.check("still owned and active", "active", backend.check_identity(job.row))
        job.stop()  # New CLI process, surviving systemd unit, original private store.
        job.empty()
        row = records.read_run(job.state, job.row["job_id"])
        self.check("recovery dispatch", "accepted", row["stop_dispatch"]["status"])
        self.check("receipt absent after launcher death", None, row["receipt"])
        self.details["service_result"] = None

    def cpu_evidence(self, name, before, after, minimum, maximum):
        rate = after.get("cpu_percent_one_core")
        self.details[name + "_after"] = after
        if rate is None:
            self.inconclusive("CPU delta unavailable")
        elapsed = (after["monotonic_ns"] - before["monotonic_ns"]) / 1e9
        self.check(name + " sampling interval seconds", ">= 3", elapsed, valid=elapsed >= 3)
        if rate < minimum:
            self.inconclusive(f"{name} observed {rate}% below the saturation floor {minimum}%")
        self.check(name + " CPU % of one logical core", [minimum, maximum], rate, valid=rate <= maximum)
        for key in ("nr_throttled", "throttled_usec"):
            pair = [(s.get("cpu_stat") or {}).get(key) for s in (before, after)]
            if None in pair:
                self.inconclusive("missing throttle evidence " + key)
            self.check(name + " " + key, "increase", pair, valid=pair[1] > pair[0])

    def test_cpu(self):
        job, = self.launch("cpu")
        job.read("burned", 5)
        after = monitor.sample_job(job.row["cgroup_path"], job.before)
        job.mark("finish")
        job.expect()
        self.cpu_evidence("unit", job.before, after, 15, 50)

    def test_contention_stop_isolation_cancel(self):
        first, sibling = self.launch("stop", "cancel")
        a, b = first.read("burned", 5), sibling.read("burned", 5)
        after = monitor.sample_job(backend.SLICE_PATH, self.aggregate)
        overlap = min(a["finish"], b["finish"]) - max(a["start"], b["start"])
        self.check("burner overlap seconds", ">= 2.5", overlap, valid=overlap >= 2.5)
        for service in (first, sibling):
            sample = monitor.sample_job(service.row["cgroup_path"], service.before)
            service.info["after"] = sample
            rate = sample["cpu_percent_one_core"]
            if rate is None:
                self.inconclusive("member rate unavailable")
            self.check(service.mode + " CPU %", "(0,65]", rate, valid=0 < rate <= 65)
        first.stop()
        stopped = first.expect("stopped", "success", 143, 0)
        self.check("external stop accepted", "accepted", stopped["stop_dispatch"]["status"])
        self.check("surviving sibling identity", "active", backend.check_identity(sibling.row))
        self.check("sibling original PID still live", [], select.select([sibling.fds["main"]], [], [], 0)[0])
        sibling.proc.send_signal(signal.SIGINT)
        cancelled = sibling.expect("cancelled", "success", 130, 0)
        self.check("cancellation source", "launcher", cancelled["stop_dispatch"]["source"])
        self.cpu_evidence("aggregate", self.aggregate, after, 30, 78)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--payload":
        sys.exit(_payload(sys.argv[2]))
    unittest.main()
