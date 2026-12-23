"""Offline fixed-plan, controller and cleanup fixtures. No service or load is started."""

import copy
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from wsl_resource import backend, config, limit_tests as limits, monitor, records, runner
from wsl_resource import _limit_payload as payload


REQUEST = "a" * 32
PRIVATE = "fixture-private-never-emit"
BOOT = "00000000-1111-2222-3333-444444444444"


class Controller:
    """Fake the independent launcher and systemd, keeping real records and cgroup limit reads."""

    def __init__(self, fixture, state, mode, ordinal):
        self.f = fixture
        self.state = state
        self.mode = mode
        self.pid = 100 + ordinal
        self.job_id = f"{ordinal:032x}"
        self.returncode = None
        self.unit = backend.unit_name(self.job_id)
        self.path = backend.SLICE_PATH + "/" + self.unit
        self.group = fixture.group / self.unit
        self.group.mkdir(parents=True)
        self.invocation = f"{ordinal + 256:032x}"
        desired = payload.requested(mode)
        self.record = records.RunRecord.create(state, {
            "job_id": self.job_id, "name": mode, "requested_limits": desired, "host": {"boot_id": BOOT}})
        for directory, requested in ((self.group, desired), (fixture.group, desired["aggregate"])):
            for name, value in {
                "cpu.max": f"{requested['cpu_percent'] * 1000} 100000",
                "memory.max": requested["memory_max_bytes"], "memory.swap.max": 0,
                "pids.max": requested["tasks_max"], "pids.events": "max 0",
                "cgroup.procs": "", "cgroup.events": "populated 1",
            }.items():
                (directory / name).write_text(str(value))
        fixture.active[self.unit] = self
        self.identity = backend.verify(self.job_id, self.invocation, self.pid + 1000, desired, fixture.slice_id)
        self.record.event("unit_started", self.identity)
        self.record.event("payload_released", {"started_at": "fixture"})
        payload.publish(state / "assigned", {"job_id": self.job_id})
        ready = {"job_id": self.job_id, "mode": mode, "inode": self.group.stat().st_ino,
                 "slice_inode": fixture.group.stat().st_ino,
                 "identity": {"pid": self.pid + 1000, "cgroup": "0::" + self.path, "start_ticks": 10},
                 "unit": backend.read_limits(self.path, desired),
                 "aggregate": backend.read_limits(backend.SLICE_PATH, desired["aggregate"])}
        if fixture.fault == "helper":
            ready["unit"]["tasks_max"] = 99
        if fixture.fault == "stale":
            ready["inode"] += 1
        if fixture.fault == "kernel":
            (self.group / "memory.max").write_text("max")
        if fixture.fault != "not_ready":
            payload.publish(state / "ready", ready)

    def release(self):
        self.f.assertEqual(payload.read(self.state.parent / "go")[self.mode], self.job_id)
        self.f.releases.append(self.mode)
        payload.publish(self.state / "running", {"job_id": self.job_id})
        if self.mode in ("stop", "cancel", "cpu"):
            payload.publish(self.state / "burned", {"start": 10, "finish": 13.2})
        elif self.mode == "tasks":
            payload.publish(self.state / "attempt", {"before": 0, "after": 1, "failure": errno.EAGAIN,
                                                    "current": 8, "children": 7})
        elif self.mode == "timeout":
            payload.publish(self.state / "descendant", {"pid": 5, "sid": 5, "ignores_term": True})
        self.f.released.set()

    def poll(self):
        if (self.returncode is None and (self.state / "running").exists()
                and self.mode not in ("stop", "cancel") and self.f.fault != "wait"):
            self.finish()
        return self.returncode

    def wait(self, timeout):
        if self.poll() is None:
            raise subprocess.TimeoutExpired("fixture", timeout)
        return self.returncode

    def finish(self, action=None):
        outcome, result, code, value = {
            "memory": ("oom", "oom-kill", 137, None), "timeout": ("timeout", "timeout", 124, None),
            "stop": ("stopped", "success", 143, 0), "cancel": ("cancelled", "success", 130, 0),
            "abort": ("cancelled", "success", 143, 0),
        }.get(action or self.mode, ("succeeded", "success", 0, 0))
        self.returncode = code
        self.f.active.pop(self.unit)
        shutil.rmtree(self.group)
        if not self.f.active:
            shutil.rmtree(self.f.group)
        if self.f.fault == "lost":
            self.returncode = -9
            return
        receipt = {**self.identity, "started_at": "fixture", "outcome": outcome,
                   "systemd_result": result, "payload_exit_code": value, "wrapper_exit_code": code,
                   "systemd_run_exit_code": 1 if self.mode in ("memory", "timeout") else 0, "warnings": [],
                   "systemd_exit_code": "killed" if value is None else "exited", "systemd_exit_status": "KILL",
                   "verified_limits": self.identity["effective_limits"], "last_cpu_stat": {"usage_usec": 125000},
                   "peak_usage": {"memory_peak_bytes_kernel": self.pid * 1024},
                   "last_memory_events": {"max": 4, "oom": 1, "oom_kill": 1},
                   "launcher_signal": 2 if self.mode == "cancel" else None}
        if self.mode in ("stop", "cancel"):
            receipt["stop_dispatch"] = {"status": "accepted", "invocation_id": self.invocation,
                                        "source": "stop" if self.mode == "stop" else "launcher"}
        if self.f.fault == "wrong_result":
            receipt["systemd_result"] = PRIVATE
        if self.f.fault == "no_kill":
            receipt["last_memory_events"]["oom_kill"] = 0
        if self.f.fault == "missing":
            receipt["last_memory_events"] = None
        self.record.event("finished", {"outcome": outcome})
        self.record.finish(receipt)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.root = self.runtime / "wsl-resource-limit-tests"
        self.group = self.runtime / "cg" / backend.SLICE_PATH.lstrip("/")
        self.slice_id = "b" * 32
        self.active, self.launchers, self.fds = {}, [], {}
        self.releases = []
        self.fault = None
        self.released = threading.Event()
        self.patch(backend, "RUNTIME", self.runtime)
        self.patch(backend, "CGROUP", self.runtime / "cg")
        self.patch(backend, "boot_id", lambda: BOOT)
        self.patch(records, "_boot_id", lambda: BOOT)
        self.patch(backend, "check_manager", Mock())
        self.patch(backend, "show", self.show)
        self.patch(backend, "show_with_slice", self.show_with_slice)
        self.patch(backend, "_output", self.command)
        self.patch(os, "getpriority", lambda *_: 10)
        self.patch(os, "access", lambda *_: True)
        self.patch(os, "pidfd_open", self.fd)
        self.patch(os, "kill", Mock(side_effect=AssertionError("no numeric signals")))
        self.patch(os, "fork", Mock(side_effect=AssertionError("no payload work")))
        self.patch(signal, "pidfd_send_signal", self.signal)
        self.patch(limits, "_exited", self.exited)
        self.patch(limits, "_track", lambda identity, group: self.fd(identity["pid"]))
        self.patch(limits, "_memory_margin", Mock(return_value=1024))
        self.patch(monitor, "sample_job", self.sample)
        self.patch(subprocess, "Popen", self.launch)
        self.patch(runner, "stop", self.stop)
        read = payload.read

        def read_marker(path):
            if path.name == "running" and not path.exists():
                next(job for job in self.active.values() if job.state == path.parent).release()
            return read(path)

        self.patch(payload, "read", read_marker)
        self.server = limits.LimitTests()
        self.addCleanup(self.server.close)

    def patch(self, obj, name, replacement):
        return self.enterContext(patch.object(obj, name, replacement))

    def command(self, *args, **kwargs):
        if "list-units" in args:
            return "\n".join(self.active)
        if "get-property" in args:
            job, = (j for j in self.active.values() if j.job_id in args[-3])
            return f"t {payload.PLANS[job.mode][3] * 1000000}"
        raise AssertionError("unexpected manager mutation")

    def show_with_slice(self, unit):
        aggregate = self.show(backend.SLICE)
        return self.show(unit), aggregate

    def show(self, unit, timeout=4):
        if unit == backend.SLICE:
            if not self.active:
                return {"ActiveState": "inactive", "ControlGroup": "", "RequiredBy": ""}
            return dict(ActiveState="active", Id=unit, Description=backend.SLICE_LABEL, Transient="yes",
                        ControlGroup=backend.SLICE_PATH, InvocationID=self.slice_id,
                        RequiredBy=" ".join(self.active))
        job = self.active[unit]
        return dict(Id=unit, ActiveState="active", Transient="yes", Slice=backend.SLICE,
                    ControlGroup=job.path, Description=backend.JOB_LABEL + job.job_id,
                    InvocationID=job.invocation, MainPID=str(job.pid + 1000), KillMode="control-group",
                    TimeoutStopUSec="2s", SendSIGKILL="yes", OOMPolicy="kill", Delegate="no", Restart="no")

    def launch(self, command, *, cwd, env, **kwargs):
        self.assertEqual(command[-2:], ["launch", cwd.name])
        self.assertEqual(env["WSL_RESOURCE_STATE_DIR"], str(cwd))
        self.assertEqual(env["DELTA_RESOURCE_STATE_DIR"], str(cwd))
        self.assertNotIn("ORCA_TERMINAL_HANDLE", env)
        self.assertEqual(cwd.stat().st_mode & 0o777, 0o700)
        job = Controller(self, cwd, cwd.name, len(self.launchers) + 1)
        self.launchers.append(job)
        return job

    def fd(self, pid):
        fd = os.open(os.devnull, os.O_RDONLY)
        self.fds[fd] = pid
        return fd

    def exited(self, fd, *args):
        return self.fds[fd] not in {job.pid + 1000 for job in self.active.values()}

    def signal(self, fd, sig):
        job, = (j for j in self.active.values() if j.pid == self.fds[fd])
        if sig == signal.SIGINT:
            self.assertEqual(job.mode, "cancel")
            job.finish()
        else:
            self.assertEqual(sig, signal.SIGTERM)
            job.finish("abort")

    def stop(self, state, job_id):
        job = self.active[backend.unit_name(job_id)]
        self.assertEqual(job.state, state)
        self.assertEqual(job.mode, "stop")
        job.finish()

    def sample(self, path, previous=None):
        info = backend.cgroup_path(path).stat()
        desired = limits._GROUP if path == backend.SLICE_PATH else payload.limits(
            *payload.PLANS[self.active[Path(path).name].mode][:3])
        rate = 60 if path == backend.SLICE_PATH else 32
        rate = {"contention": 5, "over": 90}.get(self.fault, rate)
        if self.fault == "moderate":
            rate = 40 if path == backend.SLICE_PATH else 20
        throttled = previous and self.fault not in ("moderate", "over")
        return dict(available=True, local_limits=desired, effective_limits=desired,
                    cgroup_id=f"{info.st_dev}:{info.st_ino}", boot_id=BOOT,
                    memory_events={"max": 0, "oom": 0, "oom_kill": 0},
                    monotonic_ns=4200000000 if previous else 1000000000,
                    cpu_percent_one_core=rate if previous else None,
                    cpu_stat=dict(nr_throttled=32 if throttled else 0,
                                  throttled_usec=1000000 if throttled else 0))

    def complete(self, mode="cpu", key=REQUEST):
        code, initial = self.server.start(mode, key)
        self.assertEqual(code, 202)
        self.assertEqual(initial["state"], "running")
        self.server._thread.join(2)
        self.assertFalse(self.server._thread.is_alive())
        result = self.server.read()
        self.assertNotIn(PRIVATE, json.dumps(result, allow_nan=False))
        self.assertTrue(result["finished_at"])
        return result

    def test_all_five_with_six_private_assignments_and_receipts(self):
        result = self.complete("all")
        self.assertEqual(result["summary"]["passed"], 5, result)
        self.assertEqual(self.releases, ["cpu", "memory", "tasks", "timeout", "stop", "cancel"])
        self.assertEqual(result["cleanup"]["status"], "verified")
        self.assertFalse(self.active)
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(result["cases"][-1]["metrics"], {"cpu_seconds": 0.25, "memory_peak_bytes": 106 * 1024})
        for row in result["cases"]:
            self.assertGreater(len(row["checks"]), 5)
            self.assertTrue(all(c["passed"] and set(c) == {"label", "expected", "observed", "passed"}
                                for c in row["checks"]))

    def test_zero_swap_and_exact_limits_reach_real_parser(self):
        for mode in payload.PLANS:
            state = self.runtime / mode
            state.mkdir(mode=0o700)
            fake = Mock(job_id="d" * 32)
            fake.run.return_value = 0
            with patch.object(runner, "Job", return_value=fake) as launch:
                self.assertEqual(payload._launch(state, mode), 0)
                args = launch.call_args.args[0]
                self.assertTrue(args.batch)
                self.assertEqual(config.requested_limits(args), payload.requested(mode))
                self.assertEqual(args.command[-2:], ["payload", mode])
                self.assertEqual(args.command[1:4], ["-I", "-S", "-B"])
                self.assertEqual(args.group_swap_mib, 0)
                self.assertEqual(args.swap_mib, 0)

    def test_foreign_unit_or_unknown_slice_refuses_launch(self):
        for i, state in enumerate(("active", "failed", None)):
            with patch.object(backend, "show", return_value={"ActiveState": state}):
                result = self.complete(key=str(i) * 32)
            self.assertEqual(result["state"], "blocked")
        with patch.object(backend, "_output", return_value="delta-resource-foreign.service"):
            self.assertEqual(self.complete()["state"], "blocked")
        self.group.mkdir(parents=True)
        self.assertEqual(self.complete(key="c" * 32)["state"], "blocked")
        self.assertFalse(self.launchers)

    def test_unavailable_manager_pidfds_and_missing_memory_refuse(self):
        for i, check in enumerate((
                patch.object(backend, "check_manager", side_effect=backend.ControlError(PRIVATE)),
                patch.object(os, "pidfd_open", side_effect=PermissionError(PRIVATE)),
                patch.object(limits, "_memory_margin", side_effect=limits._Blocked("Memory unavailable.")))):
            with check:
                result = self.complete("all", str(i) * 32)
            self.assertEqual(result["state"], "blocked")
            self.assertEqual(result["summary"]["not_run"], 5)
        self.assertFalse(self.launchers)

    def test_uid_exclusion_and_prior_evidence(self):
        with limits._exclusive():
            result = self.complete("all")
        self.assertEqual(result["state"], "blocked")
        leftover = self.root / "private"
        leftover.mkdir()
        self.assertEqual(self.complete(key="3" * 32)["state"], "blocked")
        self.assertTrue(leftover.is_dir())
        self.assertFalse(self.launchers)

    def test_cancellation_at_release_never_publishes_go(self):
        def cancel_at_gate():
            if self.active:
                self.server.cancel(self.server.read()["run_id"])
            return 1024

        with patch.object(limits, "_memory_margin", side_effect=cancel_at_gate):
            result = self.complete("shared")
        self.assertFalse(self.releases)
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertEqual(result["cleanup"]["status"], "verified")
        self.assertEqual(len(self.launchers), 2)
        self.assertFalse(self.active)

    def test_cancellation_during_preflight_does_not_create_assignments(self):
        def cancel_now():
            self.server.cancel(self.server.read()["run_id"])
            return 1024

        with patch.object(limits, "_memory_margin", side_effect=cancel_now):
            result = self.complete("all")
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertEqual(result["cleanup"]["status"], "not_needed")
        self.assertFalse(self.launchers)
        self.assertFalse(list(self.root.iterdir()))

    def test_stale_helper_never_approves_load_or_becomes_recovery_target(self):
        self.fault = "stale"
        with patch.object(backend, "stop_owned") as stop:
            result = self.complete()
        self.assertFalse(self.releases)
        self.assertEqual(result["summary"]["inconclusive"], 1)
        stop.assert_not_called()

    def test_close_during_running_work_checks_owned_cleanup(self):
        self.fault = "wait"
        self.server.start("all", REQUEST)
        self.assertTrue(self.released.wait(1))
        self.server.close()
        result = self.server.read()
        self.assertFalse(self.active)
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertEqual(result["summary"]["not_run"], 4)
        self.assertEqual(result["cleanup"]["status"], "verified")
        self.assertEqual(self.server.start("cpu", "f" * 32), (409, None))

    def test_missing_pre_release_readback_never_loads(self):
        for i, fault in enumerate(("kernel", "helper")):
            self.fault = fault
            result = self.complete("all", str(i) * 32)
            self.assertEqual(result["summary"]["inconclusive"], 1)
            self.assertEqual(result["summary"]["not_run"], 4)
            self.assertEqual(result["cleanup"]["status"], "verified")
            self.assertFalse(self.releases)
        with patch.object(limits, "_memory_margin", side_effect=[None, limits._Blocked("Low memory.")]):
            self.fault = None
            result = self.complete()
        self.assertFalse(self.releases)
        self.assertEqual(result["summary"]["inconclusive"], 1)

    def test_lost_controller_is_unverified_and_preserves_private_store(self):
        self.fault = "lost"
        result = self.complete("all")
        self.assertEqual(result["summary"]["passed"], 0)
        self.assertEqual(result["summary"]["inconclusive"], 1)
        self.assertEqual(result["cleanup"]["status"], "unverified")
        work = self.root / result["run_id"]
        self.assertEqual(work.stat().st_mode & 0o777, 0o700)
        self.assertEqual((work / "status.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(payload.read(work / "status.json"), result)
        self.assertEqual(self.complete(key="3" * 32)["state"], "blocked")
        self.assertEqual(len(self.launchers), 1)

    def test_cleanup_failure_cannot_look_successful(self):
        with patch.object(backend, "confirm_empty", side_effect=OSError(PRIVATE)):
            result = self.complete("all")
        self.assertEqual(result["cleanup"]["status"], "unverified")
        self.assertEqual(result["summary"]["passed"], 0)
        self.assertEqual(len(self.launchers), 1)
        self.assertTrue((self.root / result["run_id"]).is_dir())

    def test_unknown_client_exit_with_empty_cgroup_retains_evidence(self):
        finish = records.RunRecord.finish

        def unresolved(record, receipt):
            receipt["systemd_run_exit_code"] = None
            return finish(record, receipt)

        with patch.object(records.RunRecord, "finish", unresolved):
            result = self.complete("all")
        self.assertEqual(result["cleanup"]["status"], "unverified")
        self.assertEqual(result["summary"]["inconclusive"], 1)
        self.assertEqual(result["summary"]["passed"], 0)
        self.assertEqual(self.releases, ["cpu"])
        self.assertTrue((self.root / result["run_id"] / "status.json").exists())
        self.assertFalse(self.active)

    def test_prestart_unresolved_client_warning_retains_evidence(self):
        def incomplete(command, *, cwd, **kwargs):
            record = records.RunRecord.create(cwd, {"job_id": REQUEST, "name": "cpu",
                "requested_limits": payload.requested("cpu"), "host": {"boot_id": BOOT}})
            payload.publish(cwd / "assigned", {"job_id": REQUEST})
            record.finish({"outcome": "launch_failed", "started_at": None, "wrapper_exit_code": 125,
                           "systemd_run_exit_code": None,
                           "warnings": ["systemd-run client cleanup unconfirmed: " + PRIVATE]})
            return Mock(pid=123, returncode=125, **{"poll.return_value": 125})

        with (patch.object(subprocess, "Popen", side_effect=incomplete),
              patch.object(signal, "pidfd_send_signal") as send):
            result = self.complete()
        send.assert_not_called()
        self.assertEqual(result["cleanup"]["status"], "unverified")
        self.assertTrue((self.root / result["run_id"] / "status.json").exists())
        self.assertFalse(self.releases)

    def test_client_code_type_and_conflicting_warnings(self):
        for value in (False, True, 0.0, "1", None):
            self.assertFalse(limits._client_finished({"unit_started": {}}, {"systemd_run_exit_code": value}))
        self.assertFalse(limits._client_finished({}, {"systemd_run_exit_code": 0,
                         "warnings": ["systemd-run client cleanup unconfirmed: " + PRIVATE]}))
        self.assertTrue(limits._client_finished({}, {"systemd_run_exit_code": None, "started_at": None}))

    def test_outcome_evidence_and_cpu_saturation_floor(self):
        for i, (mode, fault, expected) in enumerate((
                ("memory", "wrong_result", "failed"), ("memory", "no_kill", "failed"),
                ("memory", "missing", "inconclusive"), ("cpu", "contention", "inconclusive"),
                ("cpu", "over", "failed"))):
            with self.subTest(fault=fault):
                self.fault = fault
                result = self.complete(mode, str(i) * 32)
                self.assertEqual(result["summary"][expected], 1, result)
                self.assertEqual(result["cleanup"]["status"], "verified")
                self.assertFalse(result["summary"]["passed"])

    def test_replay_capacity_and_detached_results(self):
        with patch.object(limits, "_MAX_REQUESTS", 1):
            result = self.complete()
            expected = copy.deepcopy(result)
            result["cases"][0]["checks"].clear()
            self.assertEqual(self.server.read(), expected)
            self.assertEqual(self.server.start("memory", "3" * 32), (429, None))
            self.assertEqual(self.server.start("cpu", REQUEST), (200, expected))
            self.assertEqual(self.server.start("tasks", REQUEST), (409, None))
            self.assertEqual(len(self.launchers), 1)

    def test_moderate_contention_without_throttle_is_inconclusive(self):
        self.fault = "moderate"
        for mode, rate, key in (("cpu", 20, "1"), ("shared", 40, "2")):
            result = self.complete(mode, key * 32)
            row = next(row for row in result["cases"] if row["id"] == mode)
            self.assertEqual(row["status"], "inconclusive", result)
            checks = {c["label"]: c for c in row["checks"]}
            self.assertEqual(checks["CPU % of one logical CPU"]["observed"], rate)
            self.assertEqual(checks["Increase in nr_throttled"]["observed"], 0)
            self.assertEqual(result["cleanup"]["status"], "verified")

    def test_cancel_while_waiting_for_readiness(self):
        self.fault = "not_ready"
        entered = threading.Event()
        original = limits._Job.wait_for

        def wait(job, name, seconds):
            if name == "ready":
                entered.set()
            return original(job, name, seconds)

        with patch.object(limits._Job, "wait_for", wait):
            _, frame = self.server.start("cpu", REQUEST)
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.server.cancel(frame["run_id"])[0], 202)
            self.server._thread.join(2)
        result = self.server.read()
        self.assertEqual(result["summary"]["cancelled"], 1)
        self.assertEqual(result["cleanup"]["status"], "verified")
        self.assertFalse(self.releases)


class PayloadTests(unittest.TestCase):
    def test_unexpected_cgroup_rejects_before_kernel_read(self):
        with patch.object(payload, "_identity", return_value={"cgroup": "0::/other"}), \
                patch.object(backend, "read_limits") as reader:
            with self.assertRaises(backend.ControlError):
                payload._inside("cpu", REQUEST)
            reader.assert_not_called()

    def test_second_kernel_readback_required_before_task_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with (patch.dict(os.environ, WSL_RESOURCE_JOB_ID=REQUEST),
                  patch.object(payload, "_inside", side_effect=[{"inode": 4}, {"inode": 5}]),
                  patch.object(payload, "_wait", return_value={"tasks": REQUEST}),
                  patch.object(payload, "_tasks") as work):
                self.assertEqual(payload._payload(state, "tasks"), 125)
                self.assertFalse((state / "running").exists())
                work.assert_not_called()

    def test_job_id_comes_from_the_new_name_and_then_the_old_one(self):
        new, old = "a" * 32, "b" * 32
        for env, expected in (({"WSL_RESOURCE_JOB_ID": new, "DELTA_RESOURCE_JOB_ID": old}, new),
                              ({"WSL_RESOURCE_JOB_ID": new}, new), ({"DELTA_RESOURCE_JOB_ID": old}, old)):
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(payload, "_inside", side_effect=backend.ControlError) as inside:
                with self.assertRaises(backend.ControlError):
                    payload._payload(Path("/nonexistent"), "cpu")
                inside.assert_called_once_with("cpu", expected)
        with patch.dict(os.environ, clear=True), self.assertRaises(KeyError):
            payload._payload(Path("/nonexistent"), "cpu")

    def test_memory_margin_boundaries(self):
        for value in ("MemAvailable: 524287 kB", "MemAvailable: 999999 B", "bad", "MemAvailable: 1 kB"):
            with patch.object(Path, "read_text", return_value=value):
                with self.assertRaises(limits._Blocked):
                    limits._memory_margin()
        with patch.object(Path, "read_text", return_value="MemAvailable: 524288 kB"):
            limits._memory_margin()


if __name__ == "__main__":
    unittest.main()
