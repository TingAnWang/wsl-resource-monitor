"""Lock scope of the controller under parallel load. Private records, fake systemd, no live units."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import os
from pathlib import Path
import json
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from delta_resource import backend, cli, records, runner

TREE = Path(__file__).resolve().parents[1]
REAL_RELEASE = backend.release_idle_slice
# A launcher in its own process: it creates the job's control file and keeps holding it
# (before payload release) or lets it go and lives on (after payload release).
LAUNCHER = ("import sys, time; sys.path.insert(0, sys.argv[3]); from pathlib import Path; "
            "from delta_resource import backend; backend.RUNTIME = Path(sys.argv[1]); "
            "lock = backend.control_lock(sys.argv[2], create=True); lock.__enter__(); "
            "print('held', flush=True); "
            "sys.argv[4] == 'after' and (lock.__exit__(None, None, None), print('released', flush=True)); "
            "time.sleep(30)")


class _Fixture(unittest.TestCase):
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
        self.release = stack.enter_context(mock.patch.object(backend, "release_idle_slice"))
        self.errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def make(self, *, launched=True):
        args = cli.parser().parse_args(["run", "--name", "fixture", "--batch", "--", "ignored"])
        args.command.pop(0)
        job = runner.Job(args, self.root)
        job.started_at = runner.now()
        job.aggregate = "c" * 32
        job.identity = dict(unit=backend.unit_name(job.job_id), cgroup_path=job.path, cgroup_inode=1,
                            invocation_id="b" * 32, aggregate_invocation_id=job.aggregate)
        job.record.event("unit_started", job.identity)
        if launched:
            with backend.control_lock(job.job_id, create=True):
                pass  # As Job.start leaves it.
        job.post = dict(service_result="success", exit_code="exited", exit_status="0")
        return job

    def held_elsewhere(self, job_id):
        """True if another open file description holds this job's control lock."""
        try:
            with backend.control_lock(job_id, timeout=0):
                return False
        except backend.ControlError:
            return True

    def manager_free(self):
        try:
            with backend.manager_lock(0):
                return True
        except backend.ControlError:
            return False


class StopOutsideManagerLockTests(_Fixture):
    def test_stop_holds_only_the_job_lock_while_systemd_waits(self):
        job = self.make()
        seen = {}

        def dispatch(_job, **_):
            seen["manager_free"] = self.manager_free()
            seen["job_held"] = self.held_elsewhere(job.job_id)

        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch):
            runner.stop(self.root, job.job_id)
        self.assertEqual(seen, {"manager_free": True, "job_held": True})
        self.release.assert_called_once_with(job.aggregate)
        self.assertTrue(backend.control_path(job.job_id).exists())
        self.assertEqual(job.finish(), 143)
        self.assertFalse(backend.control_path(job.job_id).exists())
        self.assertFalse(runner._attempt_file(job.job_id).exists())

    def test_stop_takes_no_lock_for_slice_release_while_another_job_populates_it(self):
        job = self.make()
        events = self.root / backend.SLICE_PATH.lstrip("/") / "cgroup.events"
        events.parent.mkdir(parents=True)
        for content, locks in (("populated 1\nfrozen 0\n", False), ("populated 0\nfrozen 0\n", True),
                               ("populated 2\n", True), ("populated 1\npopulated 1\n", True), (None, True)):
            with self.subTest(content=content):
                if content is None:
                    events.unlink()
                else:
                    events.write_text(content)
                with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"), \
                        mock.patch.object(backend, "manager_lock", wraps=backend.manager_lock) as lock, \
                        mock.patch.object(backend, "release_idle_slice") as release:
                    runner.stop(self.root, job.job_id)
                self.assertEqual(lock.call_count, int(locks))
                self.assertEqual(release.call_count, int(locks))
                if locks:
                    release.assert_called_once_with(job.aggregate)
        self.assertEqual(job.finish(), 143)

    def test_stop_storm_of_stubborn_jobs_beside_launches(self):
        # Eight jobs that ignore TERM: systemd's stop waits 0.4 s for each. Under one global
        # lock the stops alone would take 3.2 s and every launch would queue behind them.
        jobs = [self.make() for _ in range(8)]
        delay, launch_waits = 0.4, []

        def stubborn(_job, **_):
            time.sleep(delay)

        def launch():
            begun = time.monotonic()
            other = "f" * 31 + str(len(launch_waits) % 10)
            with backend.control_lock(other, create=True), backend.manager_lock(1):
                launch_waits.append(time.monotonic() - begun)
                time.sleep(0.02)

        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=stubborn), \
                ThreadPoolExecutor(12) as pool:
            begun = time.monotonic()
            stops = [pool.submit(runner.stop, self.root, job.job_id) for job in jobs]
            time.sleep(0.05)
            launches = [pool.submit(launch) for _ in range(4)]
            for future in stops + launches:
                future.result(timeout=5)
            elapsed = time.monotonic() - begun
        self.assertLess(elapsed, 4 * delay)
        self.assertLess(max(launch_waits), delay)
        for job in jobs:
            self.assertEqual(job.finish(), 143)
            self.assertEqual(runner.lookup(self.root, job.job_id)["receipt"]["outcome"], "stopped")

    def test_two_stops_of_one_job_are_serialized(self):
        job = self.make()
        inside, peak, entered, resume = [0], [0], threading.Event(), threading.Event()
        guard = threading.Lock()

        def dispatch(_job, **_):
            with guard:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            entered.set()
            resume.wait(2)
            time.sleep(0.05)
            with guard:
                inside[0] -= 1

        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch) as stop, \
                ThreadPoolExecutor(2) as pool:
            first = pool.submit(runner.stop, self.root, job.job_id)
            self.assertTrue(entered.wait(2))
            second = pool.submit(runner.stop, self.root, job.job_id)
            time.sleep(0.15)
            self.assertEqual(stop.call_count, 1)
            resume.set()
            first.result(timeout=3)
            second.result(timeout=3)
        self.assertEqual(peak[0], 1)
        self.assertEqual(job.finish(), 143)

    def test_stop_waits_for_the_launch_to_release_the_payload(self):
        job = self.make()
        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned") as stop, ThreadPoolExecutor(1) as pool:
            with backend.control_lock(job.job_id, create=True), backend.manager_lock():
                stopping = pool.submit(runner.stop, self.root, job.job_id)
                time.sleep(0.2)
                stop.assert_not_called()
            stopping.result(timeout=3)
            stop.assert_called_once()

    def test_launch_takes_job_lock_before_manager_lock(self):
        job = self.make(launched=False)
        order = []

        @contextlib.contextmanager
        def recorder(name):
            order.append(name)
            yield None

        with mock.patch.object(backend, "control_lock", side_effect=lambda *a, **k: recorder("job")), \
                mock.patch.object(backend, "manager_lock",
                                  side_effect=lambda *a, shared=False: recorder(("manager", shared))), \
                mock.patch.object(backend, "check_manager", side_effect=lambda: order.append("check")), \
                mock.patch.object(backend, "_matching_slice", return_value="a" * 32), \
                mock.patch.object(backend, "service_command", side_effect=backend.ControlError("stop")):
            with self.assertRaises(backend.ControlError):
                job.start(None, "unused", "/bin/true")
        self.assertEqual(order, ["check", "job", ("manager", True)])
        self.assertEqual(job.aggregate, "a" * 32)

    def test_cancellation_and_closeout_never_take_the_manager_lock(self):
        job = self.make()
        with mock.patch.object(backend, "manager_lock", side_effect=AssertionError("global lock")), \
                mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"):
            job.signal(signal.SIGTERM, None)
            with backend.job_lock(job.job_id) as held:
                self.assertIsNotNone(held)
                runner._dispatch(job.owned(), job.record, job.cancelled)
            self.assertEqual(job.finish(), 128 + signal.SIGTERM)
        self.assertFalse(backend.control_path(job.job_id).exists())

    def test_watch_dispatches_a_cancellation_under_the_job_lock(self):
        # Job.watch itself, not a copy of its steps: a launcher's cancellation holds the job's
        # control lock while it dispatches, and never the manager lock.
        job = self.make()
        job.post, job.sample = {}, lambda: None
        job.client = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: (job.client.poll() is None and job.client.kill(), job.client.wait(5)))
        seen = {}

        def dispatch(_job, **kwargs):
            seen.update(job_held=self.held_elsewhere(job.job_id), wait=kwargs.get("wait"))
            job.client.kill()  # systemd stops the unit and the client exits.

        job.signal(signal.SIGTERM, None)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, \
                mock.patch.object(backend, "manager_lock", side_effect=AssertionError("global lock")), \
                mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch):
            listener.bind("\0delta-resource-test-" + os.urandom(16).hex())
            listener.listen(2)
            with self.assertRaisesRegex(backend.ControlError, "completion data unavailable"):
                job.watch(listener)
        self.assertEqual(seen, {"job_held": True, "wait": False})
        dispatched = records.read_run(self.root, job.job_id)["stop_dispatch"]
        self.assertEqual((dispatched["source"], dispatched["status"]), ("launcher", "accepted"))
        self.assertEqual(job.finish(), 128 + signal.SIGTERM)
        self.assertFalse(backend.control_path(job.job_id).exists())

    def test_cleanup_retry_stops_under_the_job_lock(self):
        job = self.make()
        job.client = None
        held = {}

        def dispatch(_job, **_):
            held["job"] = self.held_elsewhere(job.job_id)
            held["manager_free"] = self.manager_free()

        with mock.patch.object(backend, "confirm_empty",
                               side_effect=[backend.ControlError("populated"), None]), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch):
            job.cleanup()
        self.assertEqual(held, {"job": True, "manager_free": True})


class MixedVersionAndRecoveryTests(_Fixture):
    def test_job_without_control_file_is_stopped_under_the_manager_lock(self):
        # A launcher of the previous version never creates the file and closes out under
        # the manager lock, so a stop of its job keeps the previous ordering.
        job = self.make(launched=False)
        seen = {}

        def dispatch(_job, **_):
            seen["manager_free"] = self.manager_free()

        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch) as stop, \
                ThreadPoolExecutor(1) as pool:
            with backend.manager_lock():
                stopping = pool.submit(runner.stop, self.root, job.job_id)
                time.sleep(0.2)
                stop.assert_not_called()
            stopping.result(timeout=3)
        self.assertEqual(seen, {"manager_free": False})
        self.assertFalse(backend.control_path(job.job_id).exists())

    def test_fallback_rechecks_for_a_launch_that_created_the_file(self):
        # The stop finds no file and waits for the manager lock. Meanwhile a launch creates
        # the file. Having got the manager lock, the stop must switch to the job lock.
        job = self.make(launched=False)
        seen = {}

        def dispatch(_job, **_):
            seen["job_held"] = self.held_elsewhere(job.job_id)
            seen["manager_free"] = self.manager_free()

        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned", side_effect=dispatch) as stop, \
                ThreadPoolExecutor(1) as pool:
            manager = backend.manager_lock()
            manager.__enter__()
            try:
                stopping = pool.submit(runner.stop, self.root, job.job_id)
                time.sleep(0.15)
                launch = backend.control_lock(job.job_id, create=True)
                launch.__enter__()
            finally:
                manager.__exit__(None, None, None)
            try:
                time.sleep(0.25)
                stop.assert_not_called()
            finally:
                launch.__exit__(None, None, None)
            stopping.result(timeout=3)
        self.assertEqual(seen, {"job_held": True, "manager_free": True})

    def test_closeout_removes_the_file_only_after_the_finished_event(self):
        # While the file exists, every stop waits for this closeout's lock and then sees
        # finished. A file removed earlier would let a stop take the manager lock instead and
        # run beside the closeout before finished is written.
        for launched in (True, False):
            with self.subTest(payload_released=launched):
                job = self.make()
                if not launched:
                    job.started_at = None
                seen = []
                closeout = runner.Job._closeout

                def record(this, dispatch):
                    seen.append(backend.control_path(job.job_id).exists())
                    return closeout(this, dispatch)

                with mock.patch.object(runner.Job, "_closeout", record):
                    job.finish()
                self.assertEqual(seen, [True])
                self.assertEqual(records.read_run(self.root, job.job_id)["last_event"], "finished")
                self.assertFalse(backend.control_path(job.job_id).exists())

    def test_closeout_removes_the_file_while_a_stop_waits(self):
        job = self.make()
        with mock.patch.object(backend, "check_identity"), \
                mock.patch.object(backend, "stop_owned") as stop, ThreadPoolExecutor(1) as pool:
            with backend.job_lock(job.job_id) as held:
                stopping = pool.submit(runner.stop, self.root, job.job_id)
                time.sleep(0.1)
                job.record.event("finished", {"outcome": "succeeded"})
                held.remove()
            with self.assertRaisesRegex(backend.ControlError, "already closing or finished"):
                stopping.result(timeout=3)
            stop.assert_not_called()
        self.assertFalse(backend.control_path(job.job_id).exists())

    def test_killed_holder_leaves_a_file_that_blocks_nothing(self):
        # The holder is not the launcher (for example a stop client): the file names this
        # live process, so it stays for the closeout.
        job = self.make()
        code = ("import sys, time; sys.path.insert(0, sys.argv[3]); from pathlib import Path; "
                "from delta_resource import backend; "
                "backend.RUNTIME = Path(sys.argv[1]); "
                "lock = backend.control_lock(sys.argv[2]); lock.__enter__(); "
                "print('held', flush=True); time.sleep(30)")
        holder = subprocess.Popen([sys.executable, "-I", "-c", code, str(self.runtime), job.job_id,
                                   str(TREE)], stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline(), b"held\n")
            with self.assertRaises(backend.ControlError):
                with backend.job_lock(job.job_id, timeout=0.2):
                    pass
            holder.kill()
            holder.wait(timeout=5)
        finally:
            holder.stdout.close()
            if holder.poll() is None:
                holder.kill()
                holder.wait()
        self.assertTrue(backend.control_path(job.job_id).exists())
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"):
            runner.stop(self.root, job.job_id)
        self.assertEqual(job.finish(), 143)
        self.assertFalse(backend.control_path(job.job_id).exists())

    def test_waits_are_bounded(self):
        job = self.make()
        with backend.control_lock(job.job_id):
            begun = time.monotonic()
            with self.assertRaisesRegex(backend.ControlError, "job control lock"):
                with backend.job_lock(job.job_id, timeout=0.2):
                    pass
            self.assertLess(time.monotonic() - begun, 1)

    def test_failed_launch_closeout_removes_its_file_and_tolerates_errors(self):
        job = self.make()
        job.started_at = None
        self.assertEqual(job.finish(), 125)
        self.assertFalse(backend.control_path(job.job_id).exists())
        other = self.make()
        other.started_at = None
        with mock.patch.object(backend, "control_lock", side_effect=backend.ControlError("lock")):
            self.assertEqual(other.finish(), 125)
        self.assertEqual(runner.lookup(self.root, other.job_id)["receipt"]["outcome"], "launch_failed")

    def test_exclusion_survives_file_removal_and_recreation(self):
        # A launch creates the file and takes both locks; a closeout removes it; stops take
        # whichever lock applies. No two of them may ever be inside at once.
        job_id = "d" * 32
        inside, overlaps, stop_at = [0], [0], time.monotonic() + 1.0
        guard = threading.Lock()

        def section():
            with guard:
                inside[0] += 1
                if inside[0] > 1:
                    overlaps[0] += 1
            time.sleep(0.001)
            with guard:
                inside[0] -= 1

        def launcher():
            while time.monotonic() < stop_at:
                with backend.control_lock(job_id, create=True), backend.manager_lock(5):
                    section()
                with backend.job_lock(job_id, timeout=5) as held:
                    section()
                    if held:
                        held.remove()

        def stopper():
            while time.monotonic() < stop_at:
                with backend.job_lock(job_id, timeout=5):
                    section()

        with ThreadPoolExecutor(6) as pool:
            for future in [pool.submit(launcher) for _ in range(2)] + [pool.submit(stopper) for _ in range(4)]:
                future.result(timeout=20)
        self.assertEqual(overlaps[0], 0)



class StaleControlFileTests(_Fixture):
    """Staleness rule: a control file is stale only if it can be locked without waiting and
    names a launcher that provably no longer exists (another boot, or in this PID namespace
    no such PID or another start time). Missing or malformed content is never proof."""

    def launcher(self, job_id, phase):
        proc = subprocess.Popen([sys.executable, "-I", "-c", LAUNCHER, str(self.runtime), job_id, str(TREE),
                                 phase], stdout=subprocess.PIPE)

        def end():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()
        self.addCleanup(end)
        self.assertEqual(proc.stdout.readline(), b"held\n")
        if phase == "after":
            self.assertEqual(proc.stdout.readline(), b"released\n")
        return proc

    def kill(self, proc):
        proc.kill()
        proc.wait(timeout=5)  # Reaped: its PID no longer names it.

    def files(self, job_id):
        return backend.control_path(job_id).exists(), runner._attempt_file(job_id).exists()

    def release_slice(self):
        """The idle release a last closeout runs under the exclusive manager lock."""
        invocation = "c" * 32
        props = {"Id": backend.SLICE, "ActiveState": "active", "Transient": "yes", "RequiredBy": "",
                 "Description": backend.SLICE_LABEL, "ControlGroup": backend.SLICE_PATH,
                 "InvocationID": invocation}
        with mock.patch.object(backend, "show", return_value=props), \
                mock.patch.object(backend, "_idle", return_value=True), \
                mock.patch.object(backend, "_output") as output, backend.manager_lock():
            REAL_RELEASE(invocation)
        self.assertEqual(output.call_args.args[-1], backend.SLICE)

    def identity(self, pid="self"):
        start = backend._start_time(pid)
        return (f"{os.getpid() if pid == 'self' else pid} {start} {backend.boot_id()} "
                f"{os.stat('/proc/self/ns/pid').st_ino}\n")

    def test_a_launch_creates_its_file_locked_and_naming_its_launcher(self):
        for unnamed in (True, False):  # With O_TMPFILE, and creating it by name without.
            with self.subTest(o_tmpfile=unnamed):
                job_id = os.urandom(16).hex()
                patch = (contextlib.nullcontext() if unnamed
                         else mock.patch.object(backend, "_unnamed_file", return_value=None))
                with patch, backend.control_lock(job_id, create=True) as held:
                    self.assertEqual(backend.control_path(job_id).read_text(), self.identity())
                    self.assertTrue(self.held_elsewhere(job_id))
                    self.assertFalse(held.orphaned())
                    held.remove()

    def test_launcher_killed_before_or_after_payload_release_is_swept_at_slice_release(self):
        for phase in ("before", "after"):
            with self.subTest(killed=phase + " payload release"):
                job_id = os.urandom(16).hex()
                launcher = self.launcher(job_id, phase)
                runner._attempt_file(job_id).write_text("a" * 32)
                # Held (before release) or a live launcher (after): a sweep leaves both files.
                self.release_slice()
                self.assertEqual(self.files(job_id), (True, True))
                self.kill(launcher)
                self.release_slice()
                self.assertEqual(self.files(job_id), (False, False))

    def test_an_orphaned_job_stopped_later_leaves_no_files(self):
        job = self.make(launched=False)
        self.kill(self.launcher(job.job_id, "after"))
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"):
            runner.stop(self.root, job.job_id)
        self.assertEqual(self.files(job.job_id), (False, False))
        dispatch = records.read_run(self.root, job.job_id)["stop_dispatch"]
        self.assertEqual((dispatch["source"], dispatch["status"]), ("stop", "accepted"))
        # A later stop is ordered by the manager lock, as for any job without the file.
        with backend.job_lock(job.job_id) as held:
            self.assertIsNone(held)

    def test_a_stop_keeps_the_file_of_a_live_launcher(self):
        job = self.make(launched=False)
        self.launcher(job.job_id, "after")
        with mock.patch.object(backend, "check_identity"), mock.patch.object(backend, "stop_owned"):
            runner.stop(self.root, job.job_id)
        self.assertEqual(self.files(job.job_id), (True, True))

    def test_staleness_needs_proof(self):
        child = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: (child.kill(), child.wait(5)))
        gone = subprocess.Popen(["/bin/true"])
        gone.wait(5)
        pid, start, boot, namespace = self.identity().split()
        other_boot = ("0" if boot[0] != "0" else "1") + boot[1:]
        child_start = backend._start_time(child.pid)
        cases = {
            "this process": (self.identity(), False),
            "a live child": (f"{child.pid} {child_start} {boot} {namespace}\n", False),
            "recycled PID, other start time": (f"{child.pid} {child_start + 1} {boot} {namespace}\n", True),
            "no such PID": (f"{gone.pid} {start} {boot} {namespace}\n", True),
            "another boot": (f"{pid} {start} {other_boot} {namespace}\n", True),
            "another PID namespace": (f"{gone.pid} {start} {boot} {int(namespace) + 1}\n", False),
            "empty (older build)": ("", False),
            "malformed": ("not a launcher\n", False),
            "no newline": (f"{gone.pid} {start} {boot} {namespace}", False),
            "extra field": (f"{gone.pid} {start} {boot} {namespace} 1\n", False),
            "PID 0": (f"0 {start} {boot} {namespace}\n", False),
        }
        for name, (content, stale) in cases.items():
            with self.subTest(case=name):
                job_id = os.urandom(16).hex()
                path = backend.control_path(job_id)
                path.write_text(content)
                path.chmod(0o600)
                with backend.control_lock(job_id) as held:
                    self.assertEqual(held.orphaned(), stale)
                self.release_slice()
                self.assertEqual(path.exists(), not stale)
        # A stale file that another process holds is in use: the sweep does not wait for it.
        job_id = os.urandom(16).hex()
        backend.control_path(job_id).write_text(f"{gone.pid} {start} {boot} {namespace}\n")
        with backend.control_lock(job_id):
            begun = time.monotonic()
            self.release_slice()
            self.assertLess(time.monotonic() - begun, 0.5)
            self.assertTrue(backend.control_path(job_id).exists())
        self.release_slice()
        self.assertFalse(backend.control_path(job_id).exists())


class FakeSlice:
    """The shared slice as systemd and the kernel would report it. Records any mutation that
    happens while a launch is between its slice check and its payload release."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active, self.invocation, self.limits = False, None, None
        self.members, self.inside, self.violations = set(), 0, []
        self.created = self.stopped = 0

    def pause(self):
        time.sleep(0.0005)

    def show(self, unit=None, timeout=4):
        assert unit == backend.SLICE, unit
        self.pause()
        with self.lock:
            if not self.active:
                return {"Id": backend.SLICE, "ActiveState": "inactive", "InvocationID": "", "RequiredBy": ""}
            return {"Id": backend.SLICE, "ActiveState": "active", "Transient": "yes",
                    "Description": backend.SLICE_LABEL, "ControlGroup": backend.SLICE_PATH,
                    "InvocationID": self.invocation, "RequiredBy": " ".join(sorted(self.members))}

    def read_limits(self, relative, requested):
        assert relative == backend.SLICE_PATH
        with self.lock:
            if not self.active:
                raise FileNotFoundError(relative)
            if self.limits != requested:
                raise backend.ControlError("limits differ")
            return dict(requested)

    def idle(self, props):
        with self.lock:
            return not self.members

    def populated(self):
        with self.lock:
            return bool(self.members)

    def output(self, *command, timeout=4):
        self.pause()
        with self.lock:
            if self.inside:
                self.violations.append(("mutation during a shared launch", command[0]))
            if "StartTransientUnit" in command:
                assert not self.active
                value = lambda key: int(command[command.index(key) + 2])  # noqa: E731
                self.active, self.invocation = True, os.urandom(16).hex()
                self.limits = {"cpu_percent": value("CPUQuotaPerSecUSec") // 10000,
                               "memory_max_bytes": value("MemoryMax"),
                               "memory_swap_max_bytes": value("MemorySwapMax"), "tasks_max": value("TasksMax")}
                self.created += 1
            elif command[-1] == backend.SLICE and "stop" in command:
                self.active, self.invocation, self.limits = False, None, None
                self.stopped += 1
            else:
                raise AssertionError(command)
        return ""

    def patches(self):
        return (mock.patch.object(backend, "show", side_effect=self.show),
                mock.patch.object(backend, "read_limits", side_effect=self.read_limits),
                mock.patch.object(backend, "_idle", side_effect=self.idle),
                mock.patch.object(backend, "slice_populated", side_effect=self.populated),
                mock.patch.object(backend, "_output", side_effect=self.output))


def _limits(tasks):
    return {"cpu_percent": 200, "memory_max_bytes": 1 << 31, "memory_swap_max_bytes": 0, "tasks_max": tasks}


class SharedLaunchTests(_Fixture):
    def setUp(self):
        super().setUp()
        self.fake = FakeSlice()
        for patch in self.fake.patches():
            self.enterContext(patch)
        self.enterContext(mock.patch.object(backend, "release_idle_slice", self.real_release))

    real_release = staticmethod(backend.release_idle_slice)
    real_populated = staticmethod(backend.slice_populated)

    def launch(self, limits, name, hold=0.003, linger=0.0):
        """One launch: shared slice check through payload release, then the job's closeout."""
        with backend.launch_lock(limits) as invocation:
            with self.fake.lock:
                self.fake.inside += 1
                ok = self.fake.active and self.fake.invocation == invocation and self.fake.limits == limits
                self.fake.members.add(name)
            time.sleep(hold)  # systemd-run, gate, verify, first sample, release handshake
            with self.fake.lock:
                ok = ok and self.fake.active and self.fake.invocation == invocation
                self.fake.inside -= 1
        time.sleep(linger)
        with self.fake.lock:
            self.fake.members.discard(name)
        if not backend.slice_populated():
            with backend.manager_lock():
                backend.release_idle_slice(invocation)
        return ok

    def test_every_launch_path_holds_the_lock_until_its_block_ends(self):
        # From the slice check to payload release the slice must not be released or replaced,
        # whether or not systemd has put the new unit in it yet: no exclusive holder may enter.
        # (FakeSlice counts a launch as a member from its check on, so the herd tests alone
        # cannot see a launch that drops the lock early.)
        for path in ("matching slice", "cold start", "exclusive fallback"):
            with self.subTest(path=path):
                if path == "matching slice":
                    with backend.manager_lock():
                        backend.acquire_slice(_limits(64))
                attempts = 0 if path == "exclusive fallback" else backend.LAUNCH_ATTEMPTS
                with mock.patch.object(backend, "LAUNCH_ATTEMPTS", attempts), \
                        backend.launch_lock(_limits(64)) as invocation:
                    self.assertEqual(invocation, self.fake.invocation)
                    self.assertFalse(self.manager_free())
                self.assertTrue(self.manager_free())
                with backend.manager_lock():
                    backend.release_idle_slice(invocation)
                self.assertFalse(self.fake.active)

    def test_turnstile_hint_never_outlasts_the_lock_deadline(self):
        # An unresponsive manager answers the hint's query only when the query times out. The
        # hint holds the turnstile, so its query must end with the launch's lock deadline.
        queries, fake_show = [], self.fake.show

        def show(unit=None, timeout=4):
            queries.append(timeout)
            if len(queries) == 2:  # The hint, after the first shared check found no slice.
                time.sleep(timeout)
                raise backend.ManagerError("systemctl timed out")
            return fake_show(unit)

        begun = time.monotonic()
        with mock.patch.object(backend, "show", side_effect=show), \
                backend.launch_lock(_limits(64), timeout=0.3) as invocation:
            entered = time.monotonic() - begun
        self.assertEqual(invocation, self.fake.invocation)
        self.assertLessEqual(queries[1], 0.3)
        self.assertLess(entered, 1.0)

    def test_shared_mode_excludes_exclusive_only(self):
        with backend.manager_lock(shared=True), backend.manager_lock(0, shared=True):
            with self.assertRaises(backend.ControlError):
                with backend.manager_lock(0):
                    pass
        with backend.manager_lock():
            with self.assertRaises(backend.ControlError):
                with backend.manager_lock(0, shared=True):
                    pass

    def test_launches_into_a_matching_slice_overlap(self):
        with backend.manager_lock():
            backend.acquire_slice(_limits(64))
        peak, guard, counter = [0], threading.Lock(), [0]

        def one(i):
            with backend.launch_lock(_limits(64)):
                with guard:
                    counter[0] += 1
                    peak[0] = max(peak[0], counter[0])
                time.sleep(0.05)
                with guard:
                    counter[0] -= 1

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(one, range(16)))
        self.assertGreater(peak[0], 8)
        self.assertEqual(self.fake.created, 1)

    def test_cold_herd_while_the_slice_is_created_replaced_and_released(self):
        # 64 launches at once into an inactive slice, two limit sets, jobs that end at once
        # or a little later. No slice mutation may overlap any launch's shared section, and
        # each launch must see its own slice unchanged from check to payload release.
        def one(i):
            limits = _limits(64 if i % 8 else 96)
            try:
                return "ok" if self.launch(limits, f"job{i}", linger=0.001 * (i % 5)) else "changed"
            except backend.ControlError as error:
                return str(error)

        for _round in range(3):
            with ThreadPoolExecutor(64) as pool:
                results = list(pool.map(one, range(64)))
            self.assertEqual(self.fake.violations, [])
            self.assertNotIn("changed", results)
            self.assertGreater(results.count("ok"), 48)
            refused = [r for r in results if r != "ok"]
            self.assertTrue(all("refusing to reconfigure" in r for r in refused), refused)
            self.assertFalse(self.fake.active)  # The last closeout released it.
        self.assertGreater(self.fake.created, 1)

    def test_exclusive_waiter_is_not_starved_by_a_stream_of_launches(self):
        with backend.manager_lock():
            backend.acquire_slice(_limits(64))
        stop_at = time.monotonic() + 1.5

        def stream():
            while time.monotonic() < stop_at:
                with backend.launch_lock(_limits(64), timeout=5):
                    time.sleep(0.04)

        with ThreadPoolExecutor(12) as pool:
            streams = [pool.submit(stream) for _ in range(10)]
            time.sleep(0.3)  # Shared holders now overlap continuously.
            begun = time.monotonic()
            with backend.manager_lock(2):
                waited = time.monotonic() - begun
            for future in streams:
                future.result(timeout=10)
        self.assertLess(waited, 0.5)

    def test_previous_version_exclusive_holder_still_excludes_shared_launches(self):
        # 0.7.1 takes the manager lock exclusively and knows nothing of the turnstile.
        code = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
                "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)")
        holder = subprocess.Popen([sys.executable, "-I", "-c", code, str(self.runtime / "delta-resource.lock")],
                                  stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline(), b"held\n")
            with self.assertRaisesRegex(backend.ControlError, "manager lock"):
                with backend.launch_lock(_limits(64), timeout=0.2):
                    pass
        finally:
            holder.kill()
            holder.wait(timeout=5)
            holder.stdout.close()
        with backend.manager_lock():
            backend.acquire_slice(_limits(64))
        with backend.manager_lock(shared=True):
            fd = os.open(self.runtime / "delta-resource.lock", os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

    def test_lost_races_fall_back_to_the_exclusive_path(self):
        with mock.patch.object(backend, "_matching_slice", return_value=None), \
                mock.patch.object(backend, "acquire_slice", return_value="e" * 32) as acquire:
            with backend.launch_lock(_limits(64)) as invocation:
                self.assertEqual(invocation, "e" * 32)
                self.assertFalse(self.manager_free())
                with self.assertRaises(backend.ControlError):
                    with backend.manager_lock(0, shared=True):
                        pass
        self.assertEqual(acquire.call_count, backend.LAUNCH_ATTEMPTS + 1)

    def test_launch_that_finds_the_slice_at_the_turnstile_skips_the_exclusive_wait(self):
        # Another launch created the slice after this one's shared check failed. Past the
        # turnstile, this launch must go back to the shared path instead of waiting for the
        # exclusive lock, which another launch holds shared for 0.5 s.
        checks = []

        def matching(limits, **_):
            checks.append(time.monotonic())
            return None if len(checks) == 1 else "a" * 32

        inside = threading.Event()
        with mock.patch.object(backend, "_matching_slice", side_effect=matching), \
                mock.patch.object(backend, "acquire_slice", side_effect=AssertionError("exclusive path")), \
                ThreadPoolExecutor(1) as pool:
            def launch():
                with backend.launch_lock(_limits(64), timeout=2) as invocation:
                    inside.set()
                    return invocation

            with backend.manager_lock(shared=True):
                begun = time.monotonic()
                future = pool.submit(launch)
                self.assertTrue(inside.wait(0.4))
                waited = time.monotonic() - begun
            self.assertEqual(future.result(timeout=2), "a" * 32)
        self.assertLess(waited, 0.4)
        self.assertEqual(len(checks), 3)  # Shared check, turnstile hint, shared check.

    def test_turnstile_hint_never_replaces_the_exclusive_path(self):
        # No match, or an error such as a foreign active slice: wait for the exclusive lock
        # and run acquire_slice under it, exactly as before.
        for hint in (None, backend.ControlError("unit identity or policy mismatch at Description"),
                     OSError("cgroup unreadable")):
            with self.subTest(hint=hint):
                held = []

                def acquire(limits):
                    held.append(not self.manager_free())
                    return "e" * 32

                with mock.patch.object(backend, "_matching_slice", side_effect=[None, hint, "e" * 32]), \
                        mock.patch.object(backend, "acquire_slice", side_effect=acquire):
                    with backend.launch_lock(_limits(64)) as invocation:
                        self.assertEqual(invocation, "e" * 32)
                self.assertEqual(held, [True])

    def test_cold_start_herd_mostly_takes_the_shared_path(self):
        # 16 launches at once with no slice: one creates it; the rest, once past the
        # turnstile, find it and do not queue for the exclusive lock.
        exclusive, first, barrier = [], threading.local(), threading.Barrier(16)
        real_acquire, real_matching = backend.acquire_slice, backend._matching_slice

        def acquire(limits):
            exclusive.append(1)
            return real_acquire(limits)

        def matching(limits, **query):
            result = real_matching(limits, **query)
            if not getattr(first, "done", False):
                first.done = True
                barrier.wait(5)  # Every launch's first shared check finds no slice.
            return result

        def one(i):
            return self.launch(_limits(64), f"job{i}", hold=0.02, linger=0.05)

        with mock.patch.object(backend, "acquire_slice", side_effect=acquire), \
                mock.patch.object(backend, "_matching_slice", side_effect=matching), \
                ThreadPoolExecutor(16) as pool:
            results = list(pool.map(one, range(16)))
        self.assertEqual(results, [True] * 16)
        self.assertEqual(self.fake.violations, [])
        self.assertEqual(self.fake.created, 1)
        self.assertLessEqual(len(exclusive), 4, exclusive)

    def test_launch_wait_is_bounded_by_one_deadline(self):
        with backend.manager_lock():
            begun = time.monotonic()
            with self.assertRaisesRegex(backend.ControlError, "manager lock"):
                with backend.launch_lock(_limits(64), timeout=0.3):
                    pass
            self.assertLess(time.monotonic() - begun, 0.6)

    def test_polling_backs_off_from_2_to_25_ms(self):
        class Clock:
            now, sleeps = 0.0, []

            def monotonic(self):
                return self.now

            def sleep(self, delay):
                self.sleeps.append(delay)
                self.now += delay

        clock = Clock()
        with backend.manager_lock(), mock.patch.object(backend, "time", clock):
            fd = os.open(self.runtime / "delta-resource.lock", os.O_RDWR)
            try:
                with self.assertRaises(backend.ControlError):
                    backend._flock(fd, backend.fcntl.LOCK_SH, 0.2, "timed out")
            finally:
                os.close(fd)
        self.assertEqual([round(d, 6) for d in clock.sleeps[:7]], [0.002, 0.004, 0.008, 0.016, 0.025, 0.025, 0.025])
        self.assertAlmostEqual(sum(clock.sleeps), 0.2)

    def test_closeout_takes_no_lock_while_another_job_populates_the_slice(self):
        job = runner.Job.__new__(runner.Job)
        job.identity, job.client, job.aggregate, job.warnings = {}, None, "c" * 32, []
        events = self.root / backend.SLICE_PATH.lstrip("/") / "cgroup.events"
        events.parent.mkdir(parents=True)
        with mock.patch.object(backend, "slice_populated", self.real_populated):
            for content, locks in (("populated 1\nfrozen 0\n", False), ("populated 0\nfrozen 0\n", True),
                                   ("populated 2\n", True), ("populated 1\npopulated 1\n", True), (None, True)):
                with self.subTest(content=content):
                    if content is None:
                        events.unlink()
                    else:
                        events.write_text(content)
                    with mock.patch.object(backend, "manager_lock", wraps=backend.manager_lock) as lock, \
                            mock.patch.object(backend, "release_idle_slice") as release:
                        job.cleanup()
                    self.assertEqual(lock.call_count, int(locks))
                    self.assertEqual(release.call_count, int(locks))
                    if locks:
                        release.assert_called_once_with("c" * 32)



class CoalescedIndexTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / "store"
        self.scans = []
        original = records._publish

        def publish(directory, name, data):
            if name == "index.sqlite3":
                self.scans.append(name)
            return original(directory, name, data)

        self.enterContext(mock.patch.object(records, "_publish", side_effect=publish))
        self.marker = self.root / "index.generation.json"

    def record(self, job_id):
        return records.RunRecord.create(self.root, {"job_id": job_id, "name": "fixture"})

    def indexed(self):
        uri = (self.root / "index.sqlite3").as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            return {row[0] for row in db.execute("SELECT job_id FROM runs")}

    def test_simultaneous_finishes_share_rebuilds_and_each_is_indexed_on_return(self):
        for i in range(60):
            self.record(f"old{i}").finish({"outcome": "succeeded"})
        jobs = [self.record(f"job{i}") for i in range(48)]
        self.scans.clear()
        barrier = threading.Barrier(len(jobs))

        def finish(job):
            barrier.wait()
            job.finish({"outcome": "succeeded"})
            return job.job_id in self.indexed()

        with ThreadPoolExecutor(len(jobs)) as pool:
            self.assertTrue(all(pool.map(finish, jobs)))
        self.assertEqual(self.indexed(), {f"old{i}" for i in range(60)} | {job.job_id for job in jobs})
        self.assertLess(len(self.scans), len(jobs) // 3)
        for job in jobs:  # Receipts and reports are unchanged by the coalescing.
            self.assertTrue((job.directory / "receipt.json").is_file())
            self.assertTrue((job.directory / "REPORT.md").is_file())

    def fresh(self):
        records.rebuild_index(self.root)
        since = json.loads(self.marker.read_bytes())["scan_started_ns"] - 1
        self.scans.clear()
        records.rebuild_index(self.root, since=since)
        self.assertEqual(self.scans, [])  # A valid, newer marker: no rebuild.
        return since

    def replace(self, path, data):
        temp = path.with_name(".fixture")
        if isinstance(data, Path):
            temp.symlink_to(data)
        else:
            temp.write_bytes(data)
            temp.chmod(0o400)
        os.replace(temp, path)

    def test_missing_malformed_stale_or_other_boot_marker_forces_a_rebuild(self):
        self.record("a").finish({"outcome": "succeeded"})
        good = json.loads(self.marker.read_bytes())

        def edit(**changes):
            return lambda: self.replace(self.marker, json.dumps({**good, **changes}).encode())

        index = self.root / "index.sqlite3"
        cases = {
            "missing": lambda: self.marker.unlink(),
            "not json": lambda: self.replace(self.marker, b"{not json"),
            "not an object": lambda: self.replace(self.marker, b"[1]"),
            "oversized": lambda: self.replace(self.marker, b" " * 2048 + b"{}"),
            "symlink": lambda: self.replace(self.marker, self.base / "elsewhere"),
            "schema": edit(schema="delta-resource/index-generation-v0"),
            "boolean time": edit(scan_started_ns=True),
            "text time": edit(scan_started_ns="99999999999999999999"),
            "stale": edit(scan_started_ns=0),
            "other boot": edit(boot_id="f" * 36),
            "other index": edit(index_inode=0),
            "index replaced": lambda: self.replace(index, index.read_bytes()),
            "index removed": lambda: index.unlink(),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                since = self.fresh()
                good = json.loads(self.marker.read_bytes())
                damage()
                records.rebuild_index(self.root, since=since)
                self.assertEqual(self.scans, ["index.sqlite3"])
                self.assertEqual(self.indexed(), {"a"})
        with self.subTest("equal time"):
            since = self.fresh() + 1
            records.rebuild_index(self.root, since=since)
            self.assertEqual(self.scans, ["index.sqlite3"])
        with self.subTest("boot unknown"), mock.patch.object(records, "_boot_id", return_value=None):
            records.rebuild_index(self.root)
            self.scans.clear()
            records.rebuild_index(self.root, since=0)
            self.assertEqual(self.scans, ["index.sqlite3"])

    def test_a_receipt_published_after_the_listing_is_never_covered(self):
        # The marker must carry a time from before the store was listed. A closeout whose
        # receipt appeared after that listing has to rebuild itself to be indexed on return.
        for i in range(3):
            self.record(f"old{i}").finish({"outcome": "succeeded"})
        stamp, listdir = [], os.listdir

        def listing(path):
            names = listdir(path)
            if isinstance(path, int) and not stamp:  # The scan lists the store's descriptor.
                stamp.append(time.monotonic_ns())  # A receipt published just after the listing.
            return names

        with mock.patch.object(records.os, "listdir", side_effect=listing):
            records.rebuild_index(self.root)
        self.scans.clear()
        records.rebuild_index(self.root, since=stamp[0])
        self.assertEqual(len(self.scans), 1)

    def test_failed_marker_write_keeps_the_index_and_forces_the_next_rebuild(self):
        self.record("a").finish({"outcome": "succeeded"})
        since = self.fresh()
        original = records._publish

        def no_marker(directory, name, data):
            if name == "index.generation.json":
                raise OSError(28, "No space left on device")
            return original(directory, name, data)

        with mock.patch.object(records, "_publish", side_effect=no_marker), \
                self.assertLogs(records.__name__, level="WARNING"):
            self.record("b").finish({"outcome": "failed"})
        self.assertEqual(self.indexed(), {"a", "b"})
        self.scans.clear()
        records.rebuild_index(self.root, since=since)
        self.assertEqual(self.scans, ["index.sqlite3"])


if __name__ == "__main__":
    unittest.main()
