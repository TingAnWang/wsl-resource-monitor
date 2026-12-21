"""Event-driven supervision: one poll over the launch listener, the client's pidfd and the
signal wake-up pipe. Real child processes and sockets, fake systemd, no live units."""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import uuid4

from delta_resource import backend, cli, records, runner

INVOCATION = "b" * 32


class CountingPoll:
    """select.poll with a record of every wait: (requested ms, ready descriptors, start, end)."""

    def __init__(self, before=None):
        self.real, self.calls, self.before = select.poll(), [], before

    def register(self, *args):
        return self.real.register(*args)

    def unregister(self, fd):
        return self.real.unregister(fd)

    def poll(self, timeout):
        if self.before:
            before, self.before = self.before, None
            before()
        begun = time.monotonic()
        ready = self.real.poll(timeout)
        self.calls.append((timeout, {fd for fd, _ in ready}, begun, time.monotonic()))
        return ready


class _Supervision(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.address = "delta-resource-test-" + uuid4().hex
        self.listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        self.listener.bind("\0" + self.address)
        self.listener.listen(2)
        self.errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.dispatched, self.accepted, self.samples = [], [], []
        self.polls = []
        stack.enter_context(mock.patch.object(backend, "job_lock", lambda job_id, timeout=12: contextlib.nullcontext()))
        stack.enter_context(mock.patch.object(backend, "check_identity"))
        stack.enter_context(mock.patch.object(runner, "_dispatch", side_effect=self.dispatch))
        stack.enter_context(mock.patch.object(runner, "peer", self.peer))
        self.on_post = None

    def spawn(self):
        """Stands in for `systemd-run --wait`: a real child that lives until it is killed."""
        child = subprocess.Popen(["/bin/sleep", "30"])

        def reap():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        self.addCleanup(reap)
        return child

    def job(self, wall=60):
        job = runner.Job.__new__(runner.Job)
        job.job_id, job.limits, job.cancelled, job.post = "f" * 32, {"wall_seconds": wall}, None, {}
        job.identity, job.path, job.record, job.warnings = {"invocation_id": INVOCATION}, "/x", mock.Mock(), []
        job.wakeup, job.client, job.host = None, self.spawn(), {}
        job.sample = lambda: self.samples.append(time.monotonic())
        return job

    def dispatch(self, job, record, signum=None):
        # systemd stops the unit, the post-stop callback is skipped and the client exits.
        self.dispatched.append((time.monotonic(), signum))
        self.current.client.kill()

    @contextlib.contextmanager
    def peer(self, listener, expected_path, phase):
        conn = listener.accept()[0]
        with conn:
            self.accepted.append(time.monotonic())
            yield conn, 0, {"invocation_id": INVOCATION, "phase": phase}
        if self.on_post:
            self.on_post()

    def gate(self, delay=0.0):
        """Connect as the post-stop gate does and wait for the acknowledgement."""
        def connect():
            time.sleep(delay)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(3)
                conn.connect("\0" + self.address)
                self.connected = time.monotonic()
                self.ack = conn.recv(1)
        thread = threading.Thread(target=connect)
        thread.start()
        self.addCleanup(thread.join, 5)
        return thread

    def at(self, delay, action):
        timer = threading.Timer(delay, action)
        timer.start()
        self.addCleanup(timer.cancel)

    @contextlib.contextmanager
    def handled(self, job, wakeup=True):
        """Signal handling as Job.run installs it."""
        previous = signal.signal(signal.SIGTERM, job.signal)
        try:
            if wakeup:
                with runner._signal_wakeup() as job.wakeup:
                    yield
            else:
                yield
        finally:
            job.wakeup = None
            signal.signal(signal.SIGTERM, previous)

    @contextlib.contextmanager
    def counting(self, before=None):
        poller = CountingPoll(before)
        self.polls.append(poller)
        with mock.patch.object(runner.select, "poll", return_value=poller):
            yield poller

    def watch(self, job):
        self.current = job
        try:
            job.watch(self.listener)
        except backend.ControlError as error:
            return str(error)
        return None


class WatchWakeupTests(_Supervision):
    def test_signal_during_a_long_wait_dispatches_at_once(self):
        job = self.job()
        sent = []
        self.at(0.3, lambda: (sent.append(time.monotonic()), os.kill(os.getpid(), signal.SIGTERM)))
        with self.handled(job), self.counting() as poller:
            self.assertEqual(self.watch(job), "systemd completion data unavailable")
        (when, signum), = self.dispatched
        self.assertEqual(signum, signal.SIGTERM)
        self.assertLess(when - sent[0], 0.05)
        # One wait that the signal ended, one that the client's exit ended. No idle wake-ups.
        self.assertEqual(len(poller.calls), 2, poller.calls)
        self.assertEqual(self.samples, [])

    def test_signal_between_the_flag_check_and_the_wait_is_not_missed(self):
        job = self.job()
        raised = []

        def late_signal():
            raised.append(time.monotonic())
            signal.raise_signal(signal.SIGTERM)

        with self.handled(job), self.counting(before=late_signal) as poller:
            self.watch(job)
        (when, _), = self.dispatched
        self.assertLess(when - raised[0], 0.05)
        self.assertEqual(len(poller.calls[0][1]), 1)  # The wake-up pipe ended the first wait.
        self.assertLess(poller.calls[0][3] - poller.calls[0][2], 0.05)

    def test_client_exit_wakes_the_wait(self):
        job = self.job()
        killed = []
        self.at(0.3, lambda: (killed.append(time.monotonic()), job.client.kill()))
        with self.handled(job), self.counting() as poller:
            self.assertEqual(self.watch(job), "systemd completion data unavailable")
            ended = time.monotonic()
        self.assertLess(ended - killed[0], 0.05)
        self.assertEqual(len(poller.calls), 1, poller.calls)

    def test_listener_connection_wakes_the_wait(self):
        job = self.job()
        gate = self.gate(delay=0.3)
        self.on_post = job.client.kill
        with self.handled(job), self.counting() as poller:
            self.assertIsNone(self.watch(job))
        gate.join(5)
        self.assertEqual(self.ack, b"1")
        self.assertLess(self.accepted[0] - self.connected, 0.05)
        self.assertEqual(job.post["invocation_id"], INVOCATION)
        self.assertEqual(len(self.samples), 1)  # The sample taken with the post-stop data.
        self.assertEqual(len(poller.calls), 2, poller.calls)

    def test_signal_and_post_stop_callback_together_lose_neither(self):
        job = self.job()
        caller = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(caller.close)

        def both():
            caller.connect("\0" + self.address)
            signal.raise_signal(signal.SIGTERM)

        self.on_post = job.client.kill
        with self.handled(job), self.counting(before=both) as poller:
            self.assertIsNone(self.watch(job))
        self.assertEqual(len(poller.calls[0][1]), 2)  # Listener and wake-up pipe in one wait.
        self.assertEqual(caller.recv(1), b"1")
        self.assertEqual(job.post["invocation_id"], INVOCATION)
        # As before: the callback arrived, so no stop is dispatched, and the signal is kept.
        self.assertEqual(job.cancelled, signal.SIGTERM)
        self.assertEqual(self.dispatched, [])

    def test_client_exit_and_post_stop_callback_together_lose_neither(self):
        job = self.job()
        caller = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(caller.close)

        def both():
            caller.connect("\0" + self.address)
            job.client.kill()
            os.waitid(os.P_PID, job.client.pid, os.WEXITED | os.WNOWAIT)  # Exited, not reaped.

        with self.handled(job), self.counting(before=both) as poller:
            self.assertIsNone(self.watch(job))
        self.assertEqual(len(poller.calls), 1)
        self.assertEqual(len(poller.calls[0][1]), 2)  # Listener and pidfd in one wait.
        self.assertEqual(job.post["invocation_id"], INVOCATION)
        self.assertIsNotNone(job.client.returncode)

    def test_repeated_signals_dispatch_once(self):
        job = self.job()
        self.current = job
        sent = []

        def dispatch(_job, record, signum=None):
            self.dispatched.append((time.monotonic(), signum))
            self.at(0.2, job.client.kill)

        def burst():
            for _ in range(5):
                sent.append(time.monotonic())
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.01)

        self.at(0.1, burst)
        with self.handled(job), mock.patch.object(runner, "_dispatch", side_effect=dispatch), \
                self.counting() as poller:
            self.watch(job)
        self.assertEqual(len(self.dispatched), 1)
        self.assertLess(self.dispatched[0][0] - sent[0], 0.05)
        self.assertLess(len(poller.calls), 12)


class CancellationBesideAStopTests(_Supervision):
    """P1: an external stop holds the job lock while systemd stops a job that ignores TERM,
    and the launcher receives a signal. The launcher must keep serving the post-stop callback,
    whose data names the result, instead of waiting for the lock."""

    def held_lock(self, release_after):
        """The job lock as a stop holding it for release_after seconds leaves it."""
        free_at = time.monotonic() + release_after
        tries = []

        @contextlib.contextmanager
        def job_lock(job_id, timeout=12):
            tries.append(timeout)
            end = time.monotonic() + timeout
            while time.monotonic() < free_at:  # Polls as backend._flock does.
                if time.monotonic() >= end:
                    raise backend.LockBusy("timed out acquiring the job control lock")
                time.sleep(0.005)
            yield None
        return mock.patch.object(backend, "job_lock", job_lock), tries

    def test_the_post_stop_data_is_served_while_a_stop_holds_the_job_lock(self):
        job = self.job()
        job.cancelled = signal.SIGTERM  # Arrived as the stop began.
        patch, tries = self.held_lock(2.0)
        self.on_post = job.client.kill  # The unit is gone once the callback returns.
        begun = time.monotonic()
        self.gate(delay=0.2)
        with patch:
            self.assertIsNone(self.watch(job))
        # The post-stop gate waits only 1 s for its acknowledgement.
        self.assertLess(self.accepted[0] - begun, 1.0)
        self.assertEqual(self.ack, b"1")
        self.assertEqual(job.post["invocation_id"], INVOCATION)
        self.assertEqual(self.dispatched, [])  # The stop ended the job; nothing left to cancel.
        self.assertTrue(tries and set(tries) == {0}, tries)

    def test_the_cancellation_follows_once_the_stop_releases_the_lock(self):
        job = self.job()
        job.cancelled = signal.SIGTERM
        patch, tries = self.held_lock(0.3)
        begun = time.monotonic()
        with patch:
            self.assertEqual(self.watch(job), "systemd completion data unavailable")
        (when, signum), = self.dispatched
        self.assertEqual(signum, signal.SIGTERM)
        self.assertTrue(0.3 <= when - begun < 0.45, when - begun)
        self.assertEqual(set(tries), {0})
        self.assertNotIn("cancellation unconfirmed", self.errors.getvalue())

    def test_the_cancellation_gives_up_at_the_lock_deadline(self):
        job = self.job()
        job.cancelled = signal.SIGTERM
        patch, _ = self.held_lock(30)
        begun = time.monotonic()
        self.at(0.6, job.client.kill)
        with patch, mock.patch.object(runner, "CANCEL_LOCK_SECONDS", 0.3):
            self.assertEqual(self.watch(job), "systemd completion data unavailable")
        self.assertEqual(self.dispatched, [])
        self.assertIn("launcher cancellation unconfirmed: timed out acquiring the job control lock",
                      self.errors.getvalue())
        self.assertLess(time.monotonic() - begun, 1.0)


class CadenceAndDeadlineTests(_Supervision):
    """A fake clock: each wait advances it by the requested timeout, at least 1 ms, as poll does."""

    def clocked(self, job, script=None):
        clock = {"now": 1000.0}
        waits = []

        class Waiter:
            def __init__(self, listener, client, wakeup=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def __call__(self, timeout):
                waits.append(timeout)
                clock["now"] += max(timeout, 0.001)
                return bool(script and script(clock["now"], job))

        fake_time = mock.Mock(monotonic=lambda: clock["now"])
        job.sample = lambda: self.samples.append(clock["now"])
        job.client = mock.Mock(returncode=None)
        job.client.poll.return_value = None
        return clock, waits, mock.patch.multiple(runner, _Waiter=Waiter, time=fake_time)

    def test_samples_keep_their_cadence_and_the_deadline_wakes_the_wait(self):
        for wall, interval in ((60, 1), (7200, 2), (36000, 10)):
            with self.subTest(wall=wall):
                self.samples.clear()
                job = self.job(wall)
                clock, waits, patches = self.clocked(job)
                with patches:
                    self.assertEqual(self.watch(job), "service completion was not confirmed by the deadline")
                deadline = 1000.0 + wall + 8
                expected = [1000.0 + interval * k for k in range(1, int((wall + 8) / interval) + 1)]
                self.assertEqual([round(t, 6) for t in self.samples], [round(t, 6) for t in expected])
                self.assertGreater(clock["now"], deadline)
                self.assertLess(clock["now"] - deadline, 0.0021)
                # One wait per sample plus the deadline, never a 10 Hz tick.
                self.assertLessEqual(len(waits), len(expected) + 3)
                self.assertTrue(all(timeout <= interval for timeout in waits))

    def test_post_stop_and_cancellation_deadlines_are_unchanged(self):
        for cancel, budget in ((False, 5), (True, 7)):
            with self.subTest(cancel=cancel):
                self.samples.clear()
                job = self.job(3600)
                self.current = job
                marks = {}

                def script(now, job):
                    if now >= 1010 and "post" not in marks and not cancel:
                        marks["post"] = now
                        return True
                    if now >= 1010 and cancel and "signal" not in marks:
                        marks["signal"] = now
                        job.cancelled = signal.SIGTERM
                    return False

                clock, waits, patches = self.clocked(job, script)
                with patches, mock.patch.object(runner, "peer") as peer, \
                        mock.patch.object(runner, "_dispatch") as dispatch:
                    peer.return_value.__enter__.return_value = mock.Mock(), 0, {"invocation_id": INVOCATION}
                    self.assertEqual(self.watch(job), "service completion was not confirmed by the deadline")
                start = marks["signal" if cancel else "post"]
                self.assertGreater(clock["now"] - start, budget)
                self.assertLess(clock["now"] - start, budget + 0.01)
                self.assertEqual(dispatch.call_count, int(cancel))


class GateWaitTests(_Supervision):
    def start(self, job):
        self.current = job
        job.limits, job.pty = {"aggregate": {}}, False
        job.client = None
        with mock.patch.object(backend, "check_manager"), \
                mock.patch.object(backend, "control_lock", lambda *a, **k: contextlib.nullcontext()), \
                mock.patch.object(backend, "launch_lock", lambda *a, **k: contextlib.nullcontext("a" * 32)), \
                mock.patch.object(backend, "service_command", return_value=["/bin/sleep", "30"]):
            try:
                job.start(self.listener, self.address, "/bin/true")
            except backend.ControlError as error:
                return str(error)
            finally:
                if job.client is not None:
                    self.addCleanup(lambda: (job.client.poll() is None and job.client.kill(),
                                             job.client.wait(5)))

    def gate_peer(self, listener, expected_path, phase):
        self.accepted.append(time.monotonic())
        raise backend.ControlError("reached the gate")

    def test_gate_connection_ends_the_wait(self):
        job = self.job()
        self.gate(delay=0.3)
        with self.handled(job), self.counting() as poller, \
                mock.patch.object(runner, "peer", self.gate_peer):
            self.assertEqual(self.start(job), "reached the gate")
        self.assertLess(self.accepted[0] - self.connected, 0.05)
        self.assertEqual(len(poller.calls), 1)

    def test_client_exit_or_signal_ends_the_wait(self):
        for cause in ("exit", "signal"):
            with self.subTest(cause=cause):
                job = self.job()
                when = []

                def act():
                    when.append(time.monotonic())
                    if cause == "exit":
                        self.current.client.kill()
                    else:
                        os.kill(os.getpid(), signal.SIGTERM)

                self.at(0.3, act)
                with self.handled(job), self.counting() as poller:
                    self.assertEqual(self.start(job), "service did not reach the launch gate")
                    ended = time.monotonic()
                self.assertLess(ended - when[0], 0.05)
                self.assertEqual(len(poller.calls), 1)

    def test_gate_deadline_is_unchanged(self):
        job = self.job()
        clock = {"now": 50.0}
        waits = []

        class Waiter:
            def __init__(self, *args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def __call__(self, timeout):
                waits.append(timeout)
                clock["now"] += max(timeout, 0.001)
                return False

        with mock.patch.multiple(runner, _Waiter=Waiter, time=mock.Mock(monotonic=lambda: clock["now"])):
            self.assertEqual(self.start(job), "service did not reach the launch gate")
        self.assertGreater(clock["now"], 56.0)
        self.assertLess(clock["now"], 56.01)
        self.assertLessEqual(len(waits), 2)


class FallbackTests(_Supervision):
    def test_without_pidfd_or_wake_up_pipe_every_wait_is_bounded(self):
        for missing in ("pidfd", "wakeup", "both"):
            with self.subTest(missing=missing):
                job = self.job()
                killed = []
                self.at(0.3, lambda: (killed.append(time.monotonic()), job.client.kill()))
                no_pidfd = mock.patch.object(runner.os, "pidfd_open", side_effect=OSError(errno.ENOSYS, "absent"))
                with self.handled(job, wakeup=missing == "pidfd"), \
                        (no_pidfd if missing != "wakeup" else contextlib.nullcontext()), \
                        self.counting() as poller:
                    self.assertEqual(self.watch(job), "systemd completion data unavailable")
                    ended = time.monotonic()
                self.assertLess(ended - killed[0], 0.1 + 0.05)
                self.assertTrue(all(timeout <= 100 for timeout, *_ in poller.calls))
                self.assertGreaterEqual(len(poller.calls), 3)

    def test_signal_is_handled_within_the_previous_bound_without_a_wake_up_pipe(self):
        job = self.job()
        sent = []
        self.at(0.3, lambda: (sent.append(time.monotonic()), os.kill(os.getpid(), signal.SIGTERM)))
        with self.handled(job, wakeup=False), self.counting():
            self.watch(job)
        (when, _), = self.dispatched
        self.assertLess(when - sent[0], 0.1 + 0.05)

    def test_closed_wake_up_pipe_falls_back_to_bounded_waits(self):
        job = self.job()
        read, write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.addCleanup(os.close, read)
        os.write(write, b"\x0f")
        os.close(write)
        with runner._Waiter(self.listener, job.client, read) as wait:
            self.assertFalse(wait(5))
            self.assertIsNone(wait.wakeup)
            begun = time.monotonic()
            self.assertFalse(wait(5))
            self.assertLess(time.monotonic() - begun, 0.15)

    def test_mock_client_without_a_pid_uses_the_bounded_wait(self):
        with runner._Waiter(self.listener, mock.Mock(), None) as wait:
            self.assertIsNone(wait.pidfd)
            begun = time.monotonic()
            self.assertFalse(wait(5))
            self.assertLess(time.monotonic() - begun, 0.15)


class SignalWakeupTests(unittest.TestCase):
    def test_previous_descriptor_is_restored_and_the_pipe_closed(self):
        before = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(before)
        with runner._signal_wakeup() as read:
            self.assertIsInstance(read, int)
            current = signal.set_wakeup_fd(-1)
            signal.set_wakeup_fd(current)
            self.assertNotEqual(current, before)
        self.assertEqual(signal.set_wakeup_fd(before), before)
        with self.assertRaises(OSError):
            os.fstat(read)

    def test_outside_the_main_thread_waits_are_bounded(self):
        seen = []

        def other():
            with runner._signal_wakeup() as read:
                seen.append(read)
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(5)
        self.assertEqual(seen, [None])

    def test_handlers_stay_flag_only(self):
        job = runner.Job.__new__(runner.Job)
        job.cancelled = None
        with mock.patch.object(runner, "_notice", side_effect=AssertionError("I/O in a handler")):
            job.signal(signal.SIGTERM, None)
            job.signal(signal.SIGINT, None)
        self.assertEqual(job.cancelled, signal.SIGTERM)


class LowQuotaWarningTests(unittest.TestCase):
    """At a per-job CPU quota below 2% the launcher warns once on stderr; nothing else changes."""

    def launch(self, cpu):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = root / ".runtime"
        runtime.mkdir(mode=0o700)
        self.enterContext(mock.patch.object(backend, "RUNTIME", runtime))
        args = cli.parser().parse_args(["run", "--name", "quota", "--batch", "--cpu-percent", str(cpu),
                                        "--", "/bin/true"])
        args.command.pop(0)
        job = runner.Job(args, root)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), \
                mock.patch.object(runner.Job, "start", side_effect=backend.ControlError("fixture stop")):
            code = job.run()
        receipt = records.read_run(root, job.job_id)["receipt"]
        return code, stderr.getvalue(), receipt

    def test_warning_below_two_percent_only(self):
        quiet_code, quiet, quiet_receipt = self.launch(2)
        code, err, receipt = self.launch(1)
        warning = [line for line in err.splitlines() if "CPU quota" in line]
        self.assertEqual(warning, ["wsl-resource: warning: at a per-job CPU quota of 1%, "
                                   "short jobs may end with an unknown result (use 2% or more)"])
        self.assertNotIn("CPU quota", quiet)
        self.assertEqual(code, quiet_code)
        self.assertEqual(receipt["warnings"], quiet_receipt["warnings"])
        self.assertEqual(receipt["outcome"], quiet_receipt["outcome"])
        self.assertNotIn("CPU quota", json.dumps(receipt))


if __name__ == "__main__":
    unittest.main()
