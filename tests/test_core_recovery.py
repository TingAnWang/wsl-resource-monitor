"""Fault injection for the stop/finish boundary, using real private records and no live services."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import io
import itertools
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

from delta_resource import backend, cli, records, runner


def _classify_071(post, cancelled=None, stopped=False):
    """runner.classify as released in 0.7.1, the reference for every case 0.8.0 keeps."""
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


_RESULTS = (None, "success", "exit-code", "signal", "core-dump", "timeout", "oom-kill")
_EXITS = ((None, None), ("exited", "0"), ("exited", "3"), ("killed", "TERM"), ("killed", "KILL"),
          ("killed", "INT"), ("dumped", "SEGV"))
GRACE = backend.STOP_SECONDS * 1_000_000_000


class ClassificationMatrixTests(unittest.TestCase):
    """Every combination of systemd result, exit status, stop, cancellation and whether the time
    limit provably expired before the request."""

    def combinations(self):
        for result, (code, status), stopped, cancelled, limit_first in itertools.product(
                _RESULTS, _EXITS, (False, True), (None, signal.SIGINT, signal.SIGTERM), (False, True)):
            post = {k: v for k, v in (("service_result", result), ("exit_code", code),
                                      ("exit_status", status)) if v is not None}
            yield post, stopped, cancelled, limit_first

    def test_only_a_timeout_result_with_a_request_behind_it_changes_label(self):
        changed = 0
        for post, stopped, cancelled, limit_first in self.combinations():
            with self.subTest(post=post, stopped=stopped, cancelled=cancelled, limit_first=limit_first):
                got = runner.classify(post, cancelled, stopped, limit_first)
                before = _classify_071(post, cancelled, stopped)
                if post.get("service_result") == "timeout" and (stopped or cancelled) and not limit_first:
                    changed += 1
                    # Labelled by the request, today's precedence between the two kept.
                    expected = (("cancelled", 128 + cancelled) if cancelled else ("stopped", 143)) + before[2:]
                    self.assertEqual(got, expected)
                    self.assertEqual(before[:2], ("timeout", 124))
                else:
                    self.assertEqual(got, before)
        self.assertEqual(changed, len(_EXITS) * 5)  # Stop, two signals, and both with a stop.

    def test_leftover_labels_only_a_timeout_after_the_main_process_exited(self):
        changed = 0
        for post, stopped, cancelled, limit_first in self.combinations():
            with self.subTest(post=post, stopped=stopped, cancelled=cancelled, limit_first=limit_first):
                got = runner.classify(post, cancelled, stopped, limit_first, leftover=True)
                plain = runner.classify(post, cancelled, stopped, limit_first)
                if (post.get("service_result") == "timeout" and post.get("exit_code") == "exited"
                        and not stopped and not cancelled):
                    changed += 1
                    status = int(post["exit_status"])
                    self.assertEqual(plain[:2], ("timeout", 124))
                    self.assertEqual(got, ("failed", status, status) if status else ("succeeded", 0, 0))
                else:
                    self.assertEqual(got, plain)
        self.assertEqual(changed, 2 * 2)  # Exit 0 and exit 3; limit_first means nothing without a request.

    def test_leftover_processes_killed_by_systemd_are_killed_after_grace(self):
        post = {"service_result": "timeout", "exit_code": "exited", "exit_status": "0"}
        self.assertEqual(runner.enforcement(post, False, None, leftover=True), "killed_after_grace")
        self.assertEqual(runner.enforcement(post, False, None), "unknown")
        # The flag changes nothing unless the main process exited and systemd reported a timeout.
        for other in ({"service_result": "success", "exit_code": "exited", "exit_status": "0"},
                      {"service_result": "exit-code", "exit_code": "exited", "exit_status": "3"},
                      {"service_result": "timeout", "exit_code": "killed", "exit_status": "TERM"}, {}):
            with self.subTest(post=other):
                self.assertEqual(runner.enforcement(other, False, None, leftover=True),
                                 runner.enforcement(other, False, None))

    def test_stop_enforcement_values(self):
        cases = [
            # (post, requested, timing as (L, received) offsets in s or None, expected)
            ({"service_result": "success", "exit_code": "killed", "exit_status": "TERM"}, True, None,
             "exited_within_grace"),  # A well-behaved job stopped.
            ({"service_result": "success", "exit_code": "exited", "exit_status": "0"}, True, None,
             "exited_within_grace"),  # It handled TERM and exited 0.
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "KILL"}, True, None,
             "killed_after_grace"),  # It ignored TERM during a stop or cancellation.
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "KILL"}, False, None,
             "killed_after_grace"),  # It ignored TERM once its time limit stopped it.
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "TERM"}, False, (0, 0.4),
             "exited_within_grace"),  # Time limit; data came before any SIGKILL could follow.
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "TERM"}, False, (0, 2.5),
             "unknown"),  # Time limit, but a descendant may have been killed.
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "TERM"}, False, None,
             "unknown"),
            ({"service_result": "timeout", "exit_code": "killed", "exit_status": "TERM"}, True, (0, 2.5),
             "unknown"),  # Stopped, a descendant ignored TERM and was killed.
            ({"service_result": "timeout", "exit_code": "exited", "exit_status": "0"}, False, (0, 0.1),
             "unknown"),  # It exited by itself and left descendants for systemd to stop.
            ({"service_result": "exit-code", "exit_code": "exited", "exit_status": "1"}, True, (0, 0.1),
             "unknown"),  # A failure result is kept even if systemd also had to kill.
            ({"service_result": "oom-kill", "exit_code": "killed", "exit_status": "KILL"}, True, None, "unknown"),
            ({"service_result": "oom-kill", "exit_code": "killed", "exit_status": "KILL"}, False, None, None),
            ({"service_result": "success", "exit_code": "exited", "exit_status": "0"}, False, None, None),
            ({"service_result": "exit-code", "exit_code": "exited", "exit_status": "3"}, False, None, None),
            ({"service_result": "signal", "exit_code": "killed", "exit_status": "TERM"}, False, (0, 0.1), None),
            ({}, True, None, "unknown"),  # The post-stop data was lost.
            ({}, False, None, "unknown"),
        ]
        for post, requested, timing, expected in cases:
            with self.subTest(post=post, requested=requested, timing=timing):
                bound = timing and (int(timing[0] * 1e9), int(timing[1] * 1e9))
                self.assertEqual(runner.enforcement(post, requested, bound), expected)
        values = {None, "exited_within_grace", "killed_after_grace", "unknown"}
        for post, stopped, cancelled, _ in self.combinations():
            for timing in (None, (0, 1), (0, GRACE)):
                value = runner.enforcement(post, bool(stopped or cancelled), timing)
                self.assertIn(value, values)
                no_stop = post and not (stopped or cancelled) and post.get("service_result") != "timeout"
                self.assertEqual(value is None, bool(no_stop), (post, stopped, cancelled, timing))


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
        with backend.control_lock(job.job_id, create=True):
            pass  # A launch leaves its control lock file for stop, cancellation and closeout.
        job.post = dict(service_result=result, exit_code="killed" if status == "KILL" else "exited",
                        exit_status=status)
        return job

    def receipt(self, job):
        return runner.lookup(self.root, job.job_id)["receipt"]

    def launcher_cancel(self, job):
        job.signal(signal.SIGINT, None)
        with backend.job_lock(job.job_id):
            return runner._dispatch(job.owned(), job.record, job.cancelled)

    def request_at(self, job, offset_s, source):
        """Request a stop or cancellation whose recorded time is offset_s after unit_started."""
        started, _ = records.stop_timing(self.root, job.job_id, job.identity["invocation_id"])
        stamp = started + int(offset_s * 1e9)
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"), \
                mock.patch.object(records.time, "monotonic_ns", return_value=stamp):
            if source == "stop":
                runner.stop(self.root, job.job_id)
            else:
                self.launcher_cancel(job)

    def test_a_request_after_the_time_limit_expired_keeps_the_timeout_label(self):
        wall = None
        for source, label in (("stop", ("stopped", 143)), ("launcher", ("cancelled", 130))):
            for offset, expected in ((+0.001, ("timeout", 124)), (-0.001, label)):
                with self.subTest(source=source, after_the_limit_by=offset):
                    job = self.make("timeout", "KILL")
                    wall = job.limits["wall_seconds"]
                    self.request_at(job, wall + offset, source)
                    self.assertEqual(job.finish(), expected[1])
                    receipt = self.receipt(job)
                    self.assertEqual(receipt["outcome"], expected[0])
                    self.assertEqual((receipt["systemd_result"], receipt["stop_enforcement"]),
                                     ("timeout", "killed_after_grace"))
        # The earliest request decides: a later one after the limit does not prove it came first.
        job = self.make("timeout", "KILL")
        self.request_at(job, wall - 1, "launcher")
        self.request_at(job, wall + 1, "stop")
        self.assertEqual(job.finish(), 143)

    def test_the_evidence_cannot_order_them_without_a_readable_log(self):
        job = self.make("timeout", "KILL")
        self.request_at(job, job.limits["wall_seconds"] + 1, "stop")
        with mock.patch.object(records, "stop_timing", return_value=None):
            self.assertEqual(job.finish(), 143)  # Labelled by the request, raw result kept.
        self.assertEqual(self.receipt(job)["systemd_result"], "timeout")

    def test_stop_timing_reads_the_invocations_earliest_request(self):
        job = self.make()
        invocation = job.identity["invocation_id"]
        started, requested = records.stop_timing(self.root, job.job_id, invocation)
        self.assertIsNone(requested)
        for stamp, data in ((started + 50, {"invocation_id": "e" * 32, "source": "stop"}),
                            (started + 30, {"invocation_id": invocation, "source": "stop"}),
                            (started + 20, {"invocation_id": invocation, "source": "launcher"}),
                            (started + 40, {"invocation_id": invocation, "source": "stop"})):
            with mock.patch.object(records.time, "monotonic_ns", return_value=stamp):
                job.record.event("stop_requested", data)
        self.assertEqual(records.stop_timing(self.root, job.job_id, invocation), (started, started + 20))
        self.assertIsNone(records.stop_timing(self.root, job.job_id, "e" * 32))  # No such start.
        with open(job.record.directory / "events.jsonl", "ab") as log:
            log.write(b'{"torn')
        self.assertIsNone(records.stop_timing(self.root, job.job_id, invocation))

    def test_an_unverified_stop_is_never_reported_as_no_stop(self):
        # The stop process was killed after its request: the label keeps the observed result,
        # and stop_enforcement must not claim that no stop ended the job.
        for post, outcome, force in (
                (dict(service_result="success", exit_code="killed", exit_status="TERM"), "failed",
                 "exited_within_grace"),
                (dict(service_result="timeout", exit_code="killed", exit_status="KILL"), "timeout",
                 "killed_after_grace"),
                (dict(service_result="exit-code", exit_code="exited", exit_status="1"), "failed", "unknown")):
            with self.subTest(post=post):
                job = self.make()
                job.post = post
                job.record.event("stop_requested", {"source": "stop", "invocation_id": job.identity["invocation_id"],
                                                    "request_id": "d" * 32})
                job.finish()
                receipt = self.receipt(job)
                self.assertEqual((receipt["outcome"], receipt["stop_enforcement"]), (outcome, force))
                self.assertEqual(receipt["stop_dispatch"]["status"], "uncertain")

    def test_the_time_limit_force_comes_from_the_timing(self):
        for received, expected in ((0.4, "exited_within_grace"), (2.5, "unknown")):
            with self.subTest(received_after_the_limit=received):
                job = self.make()
                job.post = dict(service_result="timeout", exit_code="killed", exit_status="TERM")
                job.spawned_ns = time.monotonic_ns() - 10**9
                job.post_ns = job.spawned_ns + int((job.limits["wall_seconds"] + received) * 1e9)
                self.assertEqual(job.finish(), 124)
                receipt = self.receipt(job)
                self.assertEqual((receipt["outcome"], receipt["stop_enforcement"]), ("timeout", expected))

    def leftover_job(self, status="0", received=3.0):
        """The main process exited with status; systemd reported "timeout"; the post-stop
        data arrived `received` seconds after the unit's start was requested."""
        job = self.make("timeout", status)
        job.spawned_ns = time.monotonic_ns() - 10**9
        job.post_ns = job.spawned_ns + int(received * 1e9)
        self.assertGreater(job.limits["wall_seconds"], received)
        return job

    def test_a_job_that_exits_and_leaves_processes_behind_is_labelled_by_its_exit(self):
        # No stop, no cancellation, and the unit ended before its time limit can have expired:
        # systemd's "timeout" is the stop grace period running out on what the job left behind.
        for status, outcome in (("0", "succeeded"), ("3", "failed")):
            with self.subTest(status=status):
                job = self.leftover_job(status)
                self.assertEqual(job.finish(), int(status))
                receipt = self.receipt(job)
                self.assertEqual(
                    (receipt["outcome"], receipt["wrapper_exit_code"], receipt["payload_exit_code"],
                     receipt["systemd_result"], receipt["stop_enforcement"]),
                    (outcome, int(status), int(status), "timeout", "killed_after_grace"))
                self.assertTrue(any("left behind" in warning for warning in receipt["warnings"]))

    def test_the_leftover_label_needs_every_piece_of_evidence(self):
        def at_the_limit(job):
            job.post_ns = job.spawned_ns + job.limits["wall_seconds"] * 10**9

        def unmeasured(job):
            job.spawned_ns = None

        def signalled(job):
            job.cancelled = signal.SIGINT  # The launcher was signalled; nothing was dispatched.

        def unverified_stop(job):
            job.record.event("stop_requested", {"source": "stop", "invocation_id": job.identity["invocation_id"],
                                                "request_id": "d" * 32})

        def unreadable_log(job):
            with open(job.record.directory / "events.jsonl", "ab") as log:
                log.write(b'{"torn')

        def killed_main(job):
            job.post = dict(service_result="timeout", exit_code="killed", exit_status="KILL")

        for spoil in (at_the_limit, unmeasured, signalled, unverified_stop, unreadable_log, killed_main):
            with self.subTest(missing=spoil.__name__):
                job = self.leftover_job()
                spoil(job)
                self.assertEqual(job.finish(), 124)
                receipt = self.receipt(job)
                self.assertEqual(receipt["outcome"], "timeout")
                self.assertFalse(any("left behind" in warning for warning in receipt["warnings"]))

    def test_stop_enforcement_is_recorded_and_read_as_unknown_when_absent(self):
        job = self.make()  # A natural exit: no stop ended it.
        self.assertEqual(job.finish(), 0)
        receipt = self.receipt(job)
        self.assertIsNone(receipt["stop_enforcement"])
        events = [json.loads(line) for line in (job.record.directory / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["data"], {"outcome": "succeeded", "stop_enforcement": None})
        self.assertIn('"stop_enforcement": null', (job.record.directory / "REPORT.md").read_text())
        old = {k: v for k, v in receipt.items() if k != "stop_enforcement"}  # As 0.7.1 wrote it.
        manifest = json.loads((job.record.directory / "manifest.json").read_text())
        report = records._report(manifest, old, {"record_issues": []}).decode()
        self.assertIn('"stop_enforcement": "unknown"', report)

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

    def test_oom_takes_precedence_and_a_timeout_result_is_labelled_by_the_request(self):
        # 0.8.0: systemd also reports "timeout" when a stop kills a job that ignores TERM, so
        # an accepted stop or cancellation labels it unless the time limit provably came first.
        for result, status, outcome, code in (("timeout", "KILL", None, None),
                                              ("oom-kill", "KILL", "oom", 137)):
            for source in ("launcher", "stop"):
                with self.subTest(result=result, source=source), mock.patch.object(backend, "check_identity"), \
                        mock.patch.object(backend, "stop_owned"):
                    job = self.make(result, status)
                    self.launcher_cancel(job)
                    if source == "stop":
                        runner.stop(self.root, job.job_id)
                    by_request = {"launcher": ("cancelled", 130), "stop": ("stopped", 143)}[source]
                    self.assertEqual(job.finish(), code or by_request[1])
                    receipt = self.receipt(job)
                    self.assertEqual(receipt["outcome"], outcome or by_request[0])
                    self.assertEqual(receipt["systemd_result"], result)
                    self.assertEqual(receipt["stop_enforcement"],
                                     "killed_after_grace" if result == "timeout" else "unknown")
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
        # The launcher's verified cancellation is the latest retained request: it labels the
        # timeout result (0.8.0). The later stop's request was not recorded.
        self.assertEqual(job.finish(), 130)
        self.assertEqual(self.receipt(job)["outcome"], "cancelled")
        self.assertEqual(self.receipt(job)["systemd_result"], "timeout")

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

        def rebuild(_state, **_):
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
              mock.patch.object(backend, "show_with_slice", side_effect=lambda unit: (service, group)),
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
