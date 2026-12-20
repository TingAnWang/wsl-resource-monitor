"""Fault injection for the stop/finish boundary, using real private records and no live services."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from delta_resource import backend, cli, records, runner


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.runtime = self.root / ".runtime"
        self.runtime.mkdir(mode=0o700)
        stack.enter_context(mock.patch.object(backend, "RUNTIME", self.runtime))
        stack.enter_context(mock.patch.object(backend, "CGROUP", self.root))
        self.execute = stack.enter_context(mock.patch.object(
            backend, "_output", side_effect=AssertionError("must never contact systemd")))
        stack.enter_context(mock.patch.object(
            backend, "_observation_output", side_effect=AssertionError("must never contact systemd")))
        self.release_idle_slice = backend.release_idle_slice
        self.release = stack.enter_context(mock.patch.object(backend, "release_idle_slice"))
        self.errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def make(self, result="success", status="0"):
        args = cli.parser().parse_args(["run", "--name", "fixture", "--batch", "--", "ignored"])
        args.command.pop(0)
        job = runner.Job(args, self.root)
        job.started_at = runner.now()
        job.aggregate = "c" * 32
        job.identity = dict(unit=backend.unit_name(job.job_id), cgroup_path=job.path, cgroup_inode=1,
                            invocation_id="b" * 32, aggregate_invocation_id=job.aggregate)
        job.record.event("unit_started", job.identity)
        job.post = dict(service_result=result, exit_code="killed" if status == "KILL" else "exited",
                        exit_status=status)
        return job

    def receipt(self, job):
        return runner.lookup(self.root, job.job_id)["receipt"]

    def launcher_cancel(self, job):
        job.signal(signal.SIGINT, None)
        with backend.manager_lock():
            return runner._dispatch(job.owned(), job.record, job.cancelled)

    def test_latest_verified_request_wins_in_both_orders(self):
        for first, expected, code in (("launcher", "stopped", 143), ("stop", "cancelled", 130)):
            with self.subTest(first=first), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned"):
                job = self.make()
                marker = runner._attempt_file(job.job_id)
                actions = {"launcher": lambda: self.launcher_cancel(job),
                           "stop": lambda: runner.stop(self.root, job.job_id)}
                last = "stop" if first == "launcher" else "launcher"
                actions[first]()
                earlier = marker.read_text()
                actions[last]()
                current = marker.read_text()
                self.assertNotEqual(earlier, current)
                self.assertEqual(job.finish(), code)
                receipt = self.receipt(job)
                self.assertEqual(receipt["outcome"], expected)
                self.assertEqual(receipt["launcher_signal"], signal.SIGINT)
                self.assertEqual(receipt["payload_exit_code"], 0)
                dispatch = receipt["stop_dispatch"]
                self.assertEqual(dispatch["source"], last)
                self.assertEqual(dispatch["request_id"], current)
                self.assertEqual(dispatch["status"], "accepted")
                self.assertIs(dispatch["cleanup_confirmed"], True if last == "stop" else None)
                self.assertFalse(marker.exists())

    def test_newer_external_failure_supersedes_launcher_even_if_log_writes_fail(self):
        cases = ((backend.ControlError("identity changed"), "success", "0", "succeeded", 0),
                 (backend.ManagerError("manager timed out"), "exit-code", "7", "failed", 7),
                 (backend.ManagerError("manager timed out"), "timeout", "0", "timeout", 124),
                 (backend.ControlError("identity changed"), "oom-kill", "KILL", "oom", 137))
        for error, result, status, outcome, code in cases:
            for disk_full in (False, True):
                with self.subTest(result=result, disk_full=disk_full), \
                        mock.patch.object(backend, "check_identity"), \
                        mock.patch.object(backend, "stop_owned") as stop:
                    job = self.make(result, status)
                    previous = self.launcher_cancel(job)
                    stop.side_effect = error
                    with contextlib.ExitStack() as stack:
                        if disk_full:
                            stack.enter_context(mock.patch.object(
                                records, "_write", side_effect=OSError(errno.ENOSPC, "full")))
                        with self.assertRaises(type(error)):
                            runner.stop(self.root, job.job_id)
                    self.assertNotEqual(runner._attempt_file(job.job_id).read_text(), previous["request_id"])
                    if disk_full:
                        self.assertEqual(runner.lookup(self.root, job.job_id)["stop_dispatch"], previous)
                    self.assertEqual(job.finish(), code)
                    receipt = self.receipt(job)
                    self.assertEqual(receipt["outcome"], outcome)
                    self.assertEqual(receipt["systemd_result"], result)
                    uncertain = disk_full or isinstance(error, backend.ManagerError)
                    self.assertEqual(receipt["stop_dispatch"]["status"], "uncertain" if uncertain else "failed")
                    self.assertTrue(receipt["warnings"])

    def test_missing_nonce_or_launch_history_never_reuses_an_older_acceptance(self):
        for damage in ("missing", "log_loss", "wrong"):
            with self.subTest(damage=damage), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned"):
                job = self.make("timeout", "0")
                runner.stop(self.root, job.job_id)
                marker = runner._attempt_file(job.job_id)
                old = marker.read_text()
                if damage == "log_loss":
                    with mock.patch.object(records, "_write", side_effect=OSError(errno.ENOSPC, "full")):
                        self.launcher_cancel(job)
                    self.assertNotEqual(marker.read_text(), old)
                else:
                    self.launcher_cancel(job)
                    if damage == "missing":
                        marker.unlink()
                    else:
                        marker.write_text(old)
                self.assertEqual(job.finish(), 124)
                receipt = self.receipt(job)
                self.assertEqual(receipt["stop_dispatch"]["status"], "uncertain")
                self.assertTrue(receipt["warnings"])

    def test_late_signal_without_dispatch_preserves_systemd_result(self):
        for result, status, code in (("timeout", "0", 124), ("oom-kill", "KILL", 137)):
            job = self.make(result, status)
            job.signal(signal.SIGINT, None)
            self.assertEqual(job.finish(), code)
            self.assertEqual(self.receipt(job)["stop_dispatch"]["status"], "uncertain")
            self.assertTrue(self.receipt(job)["warnings"])

    def test_systemd_timeout_and_oom_take_precedence_over_accepted_control(self):
        for result, status, outcome, code in (("timeout", "0", "timeout", 124),
                                              ("oom-kill", "KILL", "oom", 137)):
            for source in ("launcher", "stop"):
                with self.subTest(result=result, source=source), mock.patch.object(backend, "check_identity"), \
                        mock.patch.object(backend, "stop_owned"):
                    job = self.make(result, status)
                    self.launcher_cancel(job)
                    if source == "stop":
                        runner.stop(self.root, job.job_id)
                    self.assertEqual(job.finish(), code)
                    receipt = self.receipt(job)
                    self.assertEqual(receipt["outcome"], outcome)
                    self.assertEqual(receipt["stop_dispatch"]["source"], source)
                    self.assertEqual(receipt["stop_dispatch"]["status"], "accepted")
                    if source == "launcher":
                        self.assertEqual(receipt["stop_dispatch"]["signal"], signal.SIGINT)

    def test_readonly_runtime_directory_still_invalidates_prior_launcher_nonce(self):
        for result, expected in (("success", 0), ("timeout", 124)):
            with self.subTest(result=result), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned") as stop:
                job = self.make(result)
                previous = self.launcher_cancel(job)
                marker = runner._attempt_file(job.job_id)
                inode = marker.stat().st_ino
                log = job.record.directory / "events.jsonl"
                self.runtime.chmod(0o500)
                log.chmod(0o400)
                try:
                    stop.side_effect = backend.ManagerError("newer stop failed")
                    # A privileged test runner bypasses file permission bits. Model the
                    # same log failure without changing the production access rules.
                    with contextlib.ExitStack() as stack:
                        if os.getuid() == 0:
                            stack.enter_context(mock.patch.object(
                                records, "_write", side_effect=PermissionError("read-only log")))
                        with self.assertRaises(backend.ManagerError):
                            runner.stop(self.root, job.job_id)
                    self.assertEqual(stop.call_count, 2)
                    self.assertEqual(marker.stat().st_ino, inode)
                    self.assertNotEqual(marker.read_text(), previous["request_id"])
                    self.assertEqual(self.runtime.stat().st_mode & 0o777, 0o500)
                    self.assertEqual(log.stat().st_mode & 0o777, 0o400)
                    self.assertEqual(runner.lookup(self.root, job.job_id)["stop_dispatch"], previous)
                finally:
                    self.runtime.chmod(0o700)
                    log.chmod(0o600)
                self.assertEqual(job.finish(), expected)
                self.assertEqual(self.receipt(job)["stop_dispatch"]["status"], "uncertain")
                self.assertTrue(self.receipt(job)["warnings"])

    def test_unsafe_marker_never_overwritten_or_trusted(self):
        for kind in ("symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned") as stop:
                job = self.make("exit-code", "7")
                marker = runner._attempt_file(job.job_id)
                target = self.runtime / ("target-" + kind)
                target.write_text("unrelated")
                if kind == "symlink":
                    marker.symlink_to(target)
                elif kind == "hardlink":
                    os.link(target, marker)
                else:
                    os.mkfifo(marker)
                runner.stop(self.root, job.job_id)
                stop.assert_called_once()
                self.assertEqual(job.finish(), 7)
                self.assertEqual(self.receipt(job)["stop_dispatch"]["status"], "uncertain")
                self.assertTrue(self.receipt(job)["warnings"])
                self.assertTrue(marker.exists())
                self.assertEqual(target.read_text(), "unrelated")

    def test_mismatched_marker_owner_rejected_before_truncation(self):
        marker = self.runtime / "wrong-owner"
        marker.write_text("previous")
        with mock.patch.object(runner.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(backend.ControlError):
                runner._write_attempt(marker, "a" * 32)
        self.assertEqual(marker.read_text(), "previous")

    def test_simultaneous_marker_and_history_failure_remains_stoppable(self):
        job = self.make("timeout")
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned") as stop:
            self.launcher_cancel(job)
            with mock.patch.object(runner, "_write_attempt", side_effect=PermissionError("runtime denied")), \
                    mock.patch.object(records, "_write", side_effect=OSError(errno.ENOSPC, "full")):
                runner.stop(self.root, job.job_id)
            self.assertEqual(stop.call_count, 2)
            self.assertIn("runtime denied", self.errors.getvalue())
            self.assertIn("could not record stop_dispatch", self.errors.getvalue())
        self.assertEqual(job.finish(), 124)
        self.assertEqual(self.receipt(job)["outcome"], "timeout")

    def test_accepted_manager_stop_survives_unconfirmed_cleanup(self):
        job = self.make()
        group = self.root / job.path.lstrip("/")
        group.mkdir(parents=True)
        job.identity["cgroup_inode"] = group.stat().st_ino
        job.record.event("unit_started", job.identity)
        with mock.patch.object(backend, "check_identity") as checks, \
                mock.patch.object(backend, "_output", return_value="") as command:
            with self.assertRaisesRegex(backend.ControlError, "stop accepted, job cleanup unconfirmed"):
                runner.stop(self.root, job.job_id)
            command.assert_called_once()
            self.assertEqual(checks.call_count, 2)
        dispatch = runner.lookup(self.root, job.job_id)["stop_dispatch"]
        self.assertEqual(dispatch["status"], "accepted")
        self.assertFalse(dispatch["cleanup_confirmed"])
        self.assertIn("cgroup.events missing", dispatch["cleanup_warning"])
        self.assertIsNone(self.receipt(job))
        group.rmdir()
        job.cleanup()
        self.assertEqual(job.finish(), 143)
        self.assertEqual(self.receipt(job)["stop_dispatch"], dispatch)
        self.assertIn(dispatch["cleanup_warning"], self.receipt(job)["warnings"])

    def test_slice_requires_unique_zero_owned_and_unused(self):
        path = self.root / backend.SLICE_PATH.lstrip("/")
        path.mkdir(parents=True)
        events = path / "cgroup.events"
        group = {"Id": backend.SLICE, "ActiveState": "active", "Transient": "yes",
                 "Description": backend.SLICE_LABEL, "ControlGroup": backend.SLICE_PATH,
                 "InvocationID": "a" * 32, "RequiredBy": ""}
        with mock.patch.object(backend, "show", return_value=group), \
                mock.patch.object(backend, "_output", return_value="") as command:
            for bad in ("", "populated 0\npopulated 1", "populated 1\npopulated 0",
                        "populated 0\npopulated 0", "populated ?\npopulated 0",
                        "populated=1\npopulated 0", "frozen 0", "populated 2"):
                events.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(backend.ControlError):
                    self.release_idle_slice(group["InvocationID"])
            events.write_text("populated 1\nfrozen 0")
            self.release_idle_slice(group["InvocationID"])
            events.write_text("populated 0\nfrozen 0")
            self.release_idle_slice("b" * 32)
            group["RequiredBy"] = "other.service"
            self.release_idle_slice(group["InvocationID"])
            command.assert_not_called()
            group["RequiredBy"] = ""
            self.release_idle_slice(group["InvocationID"])
            command.assert_called_once_with(backend.SYSTEMCTL, "--user", "stop", "--", backend.SLICE)

    def test_manager_failure_preserves_observed_outcome(self):
        cases = (("success", "0", "succeeded", 0), ("exit-code", "7", "failed", 7),
                 ("timeout", "0", "timeout", 124), ("oom-kill", "KILL", "oom", 137))
        for result, status, outcome, code in cases:
            with self.subTest(result=result), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned", side_effect=backend.ManagerError("dispatch refused")):
                job = self.make(result, status)
                with self.assertRaises(backend.ManagerError):
                    runner.stop(self.root, job.job_id)
                self.assertEqual(job.finish(), code)
                final = self.receipt(job)
                self.assertEqual((final["outcome"], final["systemd_result"]), (outcome, result))
                self.assertEqual(final["payload_exit_code"], None if status == "KILL" else int(status))
                self.assertEqual(final["stop_dispatch"]["status"], "uncertain")
                self.assertIn("dispatch refused", " ".join(final["warnings"]))
                report = (job.record.directory / "REPORT.md").read_text()
                self.assertIn("dispatch refused", report)
                with contextlib.closing(sqlite3.connect(self.root / "index.sqlite3")) as db:
                    row = db.execute("select outcome from runs where job_id = ?", [job.job_id]).fetchone()
                    self.assertEqual(row, (outcome,))

    def test_identity_changed_between_intent_and_dispatch(self):
        job = self.make("exit-code", "7")
        with mock.patch.object(backend, "check_identity", side_effect=[
                None, backend.ControlError("service ended during stop")]) as check:
            with self.assertRaises(backend.ControlError):
                runner.stop(self.root, job.job_id)
            self.assertEqual(check.call_count, 2)
            self.execute.assert_not_called()
        self.assertEqual(job.finish(), 7)
        self.assertEqual(self.receipt(job)["stop_dispatch"]["status"], "failed")

    def test_finish_serializes_with_stop_even_if_cooperative_exit_is_zero(self):
        for accepted in (True, False):
            job = self.make()
            entered, ending, resume = threading.Event(), threading.Event(), threading.Event()

            def dispatch(_job):
                entered.set()
                self.assertTrue(resume.wait(2))
                if not accepted:
                    raise backend.ManagerError("manager timed out")

            def finish():
                ending.set()
                return job.finish()

            with self.subTest(accepted=accepted), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned", side_effect=dispatch), \
                    mock.patch.object(records, "list_runs", side_effect=AssertionError("unrelated log scan")), \
                    ThreadPoolExecutor(2) as pool:
                stopping = pool.submit(runner.stop, self.root, job.job_id)
                self.assertTrue(entered.wait(2))
                finishing = pool.submit(finish)
                self.assertTrue(ending.wait(2))
                try:
                    with self.assertRaises(TimeoutError):
                        finishing.result(timeout=0.08)
                    self.assertIsNone(self.receipt(job))
                finally:
                    resume.set()
                if accepted:
                    stopping.result(timeout=2)
                else:
                    with self.assertRaises(backend.ManagerError):
                        stopping.result(timeout=2)
                self.assertEqual(finishing.result(timeout=2), 143 if accepted else 0)
                final = self.receipt(job)
                self.assertEqual(final["outcome"], "stopped" if accepted else "succeeded")
                self.assertEqual(final["payload_exit_code"], 0)
                self.assertFalse(runner._attempt_file(job.job_id).exists())

    def test_full_disk_does_not_disable_stop_or_skip_recheck(self):
        job = self.make("exit-code", "7")
        with mock.patch.object(backend, "check_identity") as check, \
                mock.patch.object(backend, "confirm_empty") as empty, \
                mock.patch.object(backend, "_output", return_value="") as execute, \
                mock.patch.object(records, "_write", side_effect=OSError(errno.ENOSPC, "full")):
            runner.stop(self.root, job.job_id)
            self.assertEqual(check.call_count, 2)
            execute.assert_called_once()
            empty.assert_called_once()
            self.release.assert_called_once()
        self.assertIn("could not record stop_requested", self.errors.getvalue())
        self.assertIn("could not record stop_dispatch", self.errors.getvalue())
        self.assertEqual(job.finish(), 7)
        self.assertEqual(self.receipt(job)["stop_dispatch"]["status"], "uncertain")

    def test_closeout_releases_manager_lock_before_indexing_siblings(self):
        job = self.make()
        released = threading.Event()

        def rebuild(_state):
            with backend.manager_lock(timeout=0.01):
                released.set()

        with mock.patch.object(records, "rebuild_index", side_effect=rebuild):
            self.assertEqual(job.finish(), 0)
        self.assertTrue(released.is_set())

    def test_open_record_not_required_after_verified_identity_when_logging_fails(self):
        job = self.make()
        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned") as dispatch, \
                mock.patch.object(records.RunRecord, "open", side_effect=OSError(errno.ENOSPC, "full")):
            runner.stop(self.root, job.job_id)
            dispatch.assert_called_once()
        self.assertIn("stop evidence unavailable", self.errors.getvalue())
        self.assertEqual(job.finish(), 0)
        self.assertTrue(self.receipt(job)["warnings"])

    def test_failed_newer_stop_cannot_reuse_older_acceptance(self):
        for damage in ("line_cap", "log_cap", "disk_full", "torn"):
            with self.subTest(damage=damage), mock.patch.object(backend, "check_identity"), \
                    mock.patch.object(backend, "stop_owned") as dispatch:
                job = self.make("timeout", "0")
                runner.stop(self.root, job.job_id)
                prior = runner.lookup(self.root, job.job_id)["stop_dispatch"]
                self.assertEqual(prior["status"], "accepted")
                log = job.record.directory / "events.jsonl"
                dispatch.side_effect = backend.ManagerError("late failure")
                with contextlib.ExitStack() as stack:
                    if damage == "line_cap":
                        encode = records._event_line

                        def oversize(kind, data):
                            if kind.startswith("stop_"):
                                data = {**data, "padding": "x" * records.MAX_EVENT_BYTES}
                            return encode(kind, data)

                        stack.enter_context(mock.patch.object(records, "_event_line", side_effect=oversize))
                    elif damage == "log_cap":
                        stack.enter_context(mock.patch.object(records, "MAX_EVENTS_BYTES", log.stat().st_size + 260))
                    elif damage == "disk_full":
                        stack.enter_context(mock.patch.object(records, "_write", side_effect=OSError(errno.ENOSPC, "full")))
                    else:
                        with log.open("ab") as stream:
                            stream.write(b"bad event\n")
                    with self.assertRaises(backend.ManagerError):
                        runner.stop(self.root, job.job_id)
                if damage != "torn":
                    self.assertEqual(runner.lookup(self.root, job.job_id).get("stop_dispatch"), prior)
                self.assertEqual(job.finish(), 124)
                final = self.receipt(job)
                self.assertEqual(final["outcome"], "timeout")
                self.assertEqual(final["stop_dispatch"]["status"], "uncertain")
                self.assertTrue(final["warnings"])

    def test_damaged_history_never_confirms_stop_even_with_matching_request_id(self):
        job = self.make()
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"):
            runner.stop(self.root, job.job_id)
        with (job.record.directory / "events.jsonl").open("ab") as stream:
            stream.write(b"broken event\n")
        self.assertEqual(job.finish(), 0)
        self.assertIn("incomplete event history", " ".join(self.receipt(job)["warnings"]))

    def test_cleanup_continues_after_access_and_diagnostic_errors(self):
        job = self.make()
        job.client = mock.Mock(returncode=0)
        with mock.patch.object(backend, "confirm_empty", side_effect=[
                PermissionError(errno.EACCES, "read failed"), None]) as empty, \
                mock.patch.object(backend, "stop_owned") as stop, \
                mock.patch.object(records.RunRecord, "event", side_effect=OSError(errno.ENOSPC, "full")), \
                mock.patch.object(self.errors, "write", side_effect=BrokenPipeError()):
            job.cleanup()
        stop.assert_called_once_with(job.owned())
        job.client.wait.assert_called_once_with(timeout=5)
        self.release.assert_called_once_with(job.aggregate)
        self.assertEqual(empty.call_count, 2)
        self.assertEqual(job.finish(), 0)
        self.assertIn("read failed", " ".join(self.receipt(job)["warnings"]))

    def test_unconfirmed_cleanup_leaves_record_open_with_all_failures(self):
        job = self.make()
        job.client = mock.Mock(returncode=None)
        job.client.wait.side_effect = OSError("client wait failed")
        self.release.side_effect = OSError("slice check failed")
        with mock.patch.object(backend, "confirm_empty", side_effect=PermissionError("no read")) as empty, \
                mock.patch.object(backend, "stop_owned", side_effect=backend.ControlError("not owned")):
            with self.assertRaisesRegex(backend.ControlError, "evidence left open"):
                job.cleanup()
        self.assertEqual(empty.call_count, 2)
        self.assertIsNone(self.receipt(job))
        warnings = " ".join(job.warnings)
        for text in ("no read", "not owned", "client wait failed", "slice check failed", "final cleanup"):
            self.assertIn(text, warnings)

    def test_membership_requires_explicit_empty_or_missing_directory(self):
        path = self.root / "fixture.service"
        path.mkdir()
        job = dict(cgroup_path="/fixture.service", cgroup_inode=path.stat().st_ino)
        events = path / "cgroup.events"
        with mock.patch.object(backend, "CGROUP", self.root):
            with self.assertRaisesRegex(backend.ControlError, "missing"):
                backend.confirm_empty(job)
            for text in ("", "populated 1", "populated ?", "populated 1\npopulated 0",
                         "populated 0\npopulated\t1"):
                events.write_text(text)
                with self.assertRaises(backend.ControlError):
                    backend.confirm_empty(job)
            events.write_text("populated 0\nfrozen 0\n")
            backend.confirm_empty(job)
            with self.assertRaises(backend.ControlError):
                backend.confirm_empty({**job, "cgroup_inode": 1})
            events.unlink()

            def remove(*args, **kwargs):
                path.rmdir()
                raise FileNotFoundError

            with mock.patch.object(Path, "read_text", side_effect=remove):
                backend.confirm_empty(job)
            backend.confirm_empty(job)

    def test_deactivating_is_observable_but_not_stoppable(self):
        job = self.make()
        job_data = job.owned()
        path = mock.Mock()
        path.stat.return_value.st_ino = 1
        service = {"Id": job.identity["unit"], "Slice": backend.SLICE, "Transient": "yes",
                   "ActiveState": "deactivating", "ControlGroup": job.path, "InvocationID": "b" * 32,
                   "Description": backend.JOB_LABEL + job.job_id, "KillMode": "control-group",
                   "SendSIGKILL": "yes", "TimeoutStopUSec": "2s", "OOMPolicy": "kill",
                   "Delegate": "no", "Restart": "no"}
        group = {"Id": backend.SLICE, "ActiveState": "active", "Transient": "yes",
                 "Description": backend.SLICE_LABEL, "ControlGroup": backend.SLICE_PATH,
                 "InvocationID": job.aggregate, "Slice": "-.slice", "Delegate": "no"}

        def response(units):
            self.assertEqual(units, [backend.SLICE, service["Id"]])
            return ("\n\n".join("\n".join(f"{k}={v}" for k, v in props.items())
                                for props in (group, service)) + "\n").encode()

        def sample(path, previous, *, inode=None):
            return {"available": True, "tasks_current": 1, "boot_id": job.host["boot_id"],
                    "cgroup_path": path, "cgroup_id": f"0:{inode or 2}"}

        with (mock.patch.object(backend, "show", side_effect=lambda unit: group if unit == backend.SLICE else service),
              mock.patch.object(backend, "_observation_output", response),
              mock.patch.object(backend, "cgroup_path", return_value=path),
              mock.patch.object(cli.monitor, "probe_host", return_value={}),
              mock.patch.object(cli.monitor, "observe_slice", return_value=contextlib.nullcontext(sample))):
            row, = cli.snapshot(self.root, {})["jobs"]
            self.assertEqual(row["status"], "stopping")
            self.assertEqual(row["sample"]["tasks_current"], 1)
            with self.assertRaises(backend.ControlError):
                backend.stop_owned(job_data)
            self.execute.assert_not_called()
            service["InvocationID"] = "f" * 32
            self.assertEqual(cli.snapshot(self.root, {})["jobs"][0]["status"], "stale")

    def test_partial_and_unavailable_samples_keep_last_valid_tables(self):
        job = self.make()
        samples = [
            dict(available=True, cpu_stat={"usage_usec": 5}, memory_events={"oom": 0}, timestamp_utc="t1"),
            dict(available=True, cpu_stat=None, memory_events={"oom": 1}, timestamp_utc="t2"),
            dict(available=True, cpu_stat=None, memory_events=None, timestamp_utc="t3"),
            dict(available=False, reasons={"available": "removed"}, timestamp_utc="t4"),
        ]
        with mock.patch.object(runner.monitor, "sample_job", side_effect=samples):
            for _ in samples:
                job.sample()
        self.assertEqual(job.finish(), 0)
        row = runner.lookup(self.root, job.job_id)
        self.assertEqual(row["sample"], samples[-1])
        final = row["receipt"]
        self.assertEqual((final["last_cpu_stat"], final["last_cpu_stat_at"]), ({"usage_usec": 5}, "t1"))
        self.assertEqual((final["last_memory_events"], final["last_memory_events_at"]), ({"oom": 1}, "t2"))
        self.assertFalse(final["last_sample_available"])
        self.assertEqual(final["unknowns"], {"available": "removed"})
        self.assertEqual(final["peak_usage"]["samples"], 3)

    def test_inconsistent_receipt_visible_in_json_and_plain_status(self):
        job = self.make()
        self.assertEqual(job.finish(), 0)
        path = job.record.directory / "receipt.json"
        receipt = json.loads(path.read_bytes())
        path.chmod(0o600)
        path.write_text(json.dumps({**receipt, "invocation_id": "f" * 32}))
        with mock.patch.object(cli.monitor, "probe_host", return_value={}):
            row, = cli.snapshot(self.root, {})["jobs"]
            self.assertEqual(row["status"], "inconsistent")
            self.assertFalse(row["record_consistent"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.observe(cli.parser().parse_args(["status"]), self.root)
            self.assertIn("inconsistent", out.getvalue())
            self.assertNotIn("succeeded", out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(records, "default_state_dir",
                                                                      return_value=self.root):
                self.assertEqual(cli.main(["report", job.job_id]), 125)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("inconsistent record", self.errors.getvalue())
                self.assertEqual(cli.main(["status", "--json"]), 0)
            original, = json.loads(out.getvalue())["jobs"]
            self.assertEqual(original["status"], "inconsistent")
            self.assertIsNone(original["outcome"])
            self.assertEqual(original["receipt"]["outcome"], "succeeded")
            self.assertIn("succeeded", (job.record.directory / "REPORT.md").read_text())
            with self.assertRaises(backend.ControlError):
                runner.stop(self.root, job.job_id)
