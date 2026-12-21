"""Read-only snapshot fixtures. No live manager, workload, GPU or user store."""

from collections import Counter
from copy import deepcopy
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from delta_resource import backend, cli, monitor, records


BOOT = "11111111-2222-3333-4444-555555555555"
SLICE_ID = "a" * 32


def _block(props):
    return "\n".join(f"{key}={value}" for key, value in props.items())


def _write(group, files):
    group.mkdir(parents=True, exist_ok=True)
    for name, value in files.items():
        (group / name).write_text(f"{value}\n")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.slice = self.root / backend.SLICE_PATH.lstrip("/")
        self.props = {
            backend.SLICE: dict(Id=backend.SLICE, Description=backend.SLICE_LABEL,
                                InvocationID=SLICE_ID, ActiveState="active", Transient="yes",
                                Slice="-.slice", ControlGroup=backend.SLICE_PATH, Delegate="no")
        }
        self.limits = {"cpu.max": "75000 100000", "memory.swap.max": 0,
                       "memory.max": "max", "pids.max": 40}
        self.counters = {"cpu.stat": "usage_usec 300000", "memory.events": "oom 0\noom_kill 1",
                         "memory.current": 123, "memory.peak": 444,
                         "memory.swap.current": 0, "pids.current": 2}
        parent = self.root
        for part in backend.SLICE_PATH.split("/")[1:]:
            parent /= part
            _write(parent, self.limits)
        _write(self.slice, self.counters)
        _write(self.slice.parent, {"memory.max": 1024, "pids.max": 20})
        self.jobs = []
        self.add_jobs(2)
        self.calls = Counter()
        self.requests = []
        self.enterContext(patch.object(backend, "CGROUP", self.root))
        self.enterContext(patch.object(backend, "boot_id", lambda: BOOT))
        self.enterContext(patch.object(backend, "_output", self.show))
        self.enterContext(patch.object(backend, "_observation_output", self.reply))
        self.enterContext(patch.object(monitor, "_CGROUP_ROOT", self.root))
        self.enterContext(patch.object(monitor, "_boot_id", lambda: BOOT))
        self.enterContext(patch.object(monitor, "_timestamp", lambda: "2026-01-01T00:00:02Z"))
        self.enterContext(patch.object(monitor.time, "monotonic_ns", lambda: 2_000_000_000))
        self.enterContext(patch.object(monitor, "probe_host", return_value={"boot_id": BOOT}))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("no live client")))
        read = monitor._file

        def counted(fd, name):
            self.calls["limits" if name in self.limits else "usage"] += 1
            return read(fd, name)

        self.enterContext(patch.object(monitor, "_file", counted))

    def add_jobs(self, count):
        while len(self.jobs) < count:
            number = len(self.jobs) + 1
            key = f"{number:032x}"
            unit = backend.unit_name(key)
            path = f"{backend.SLICE_PATH}/{unit}"
            group = self.slice / unit
            _write(group, self.limits | self.counters | {
                "cpu.stat": f"usage_usec {100000 + number}", "memory.current": number,
                "cpu.max": "100000 100000", "pids.max": 25 + number,
            })
            info = group.stat()
            identity = dict(unit=unit, invocation_id=key, aggregate_invocation_id=SLICE_ID,
                            cgroup_path=path, cgroup_inode=info.st_ino)
            baseline = dict(available=True, cgroup_path=path, boot_id=BOOT, monotonic_ns=1_000_000_000,
                            cpu_usage_usec=number, cgroup_id=f"{info.st_dev}:{info.st_ino}")
            self.jobs.append(dict(job_id=key, host={"boot_id": BOOT}, unit_started=identity,
                                  sample=baseline, **identity))
            self.props[unit] = dict(Id=unit, Description=backend.JOB_LABEL + key, Slice=backend.SLICE,
                                    Transient="yes", ActiveState="active", ControlGroup=path,
                                    InvocationID=key, KillMode="control-group", SendSIGKILL="yes",
                                    TimeoutStopUSec="2s", OOMPolicy="kill", Delegate="no", Restart="no")

    def show(self, *command):
        self.assertEqual(command[0], backend.SYSTEMCTL)
        self.assertIn("show", command)
        self.calls["manager"] += 1
        # As systemctl show: one block per unit, in request order.
        return "\n\n".join(_block(self.props[unit]) for unit in command[command.index("--") + 1:])

    def reply(self, units):
        self.assertEqual(units[0], backend.SLICE)
        self.assertLessEqual(len(units), 1 + backend.OBSERVATION_BATCH_SIZE)
        self.requests.append(tuple(units))
        self.calls["manager"] += 1
        # Exercise matching by Id, including the slice in a different position.
        return ("\n\n".join(_block(self.props[name]) for name in reversed(units)) + "\n").encode()

    def snapshot(self, jobs=None, previous=None):
        rows = deepcopy(self.jobs if jobs is None else jobs)
        with patch.object(records, "list_runs", return_value=rows) as listing:
            result = cli.snapshot(self.root, previous or {})
        listing.assert_called_once_with(self.root)
        return result

    def compare(self, count, previous=None):
        self.add_jobs(count)
        rows = deepcopy(self.jobs[:count])
        self.calls.clear()
        self.requests.clear()
        aggregate = cli._observe_fresh(cli._candidates(rows), previous or {})
        fresh = dict(self.calls)
        self.assertTrue(all(len(units) == 2 for units in self.requests))
        self.calls.clear()
        self.requests.clear()
        actual = self.snapshot(self.jobs[:count], previous)
        self.assertEqual(actual, {"host": {"boot_id": BOOT}, "jobs": rows, "aggregate": aggregate})
        return fresh, dict(self.calls)

    def test_identical_results_and_bounded_counts(self):
        self.assertIsNone(self.snapshot([])["aggregate"])
        self.assertFalse(self.calls)
        for n in (1, 2, 4, 32, 65):
            with self.subTest(n=n):
                fresh, observed = self.compare(n)
                self.assertEqual(fresh, {"manager": 2 * n, "limits": 20 * n + 16, "usage": 6 * (n + 1)})
                if n == 1:
                    self.assertEqual(observed, fresh)
                    self.assertEqual(self.requests, [(backend.SLICE, self.jobs[0]["unit"])] * 2)
                else:
                    chunks = (n - 1) // backend.OBSERVATION_BATCH_SIZE + 1
                    self.assertEqual(observed, {"manager": 2 * chunks, "limits": 4 * n + 32,
                                                "usage": 6 * (n + 1)})
                    self.assertLess(observed["manager"], fresh["manager"])
                    self.assertLess(observed["limits"], fresh["limits"])

    def test_individual_and_shared_readers_match_independent_control_and_counter_reads(self):
        # Check both paths against the original one-unit-at-a-time primitives.
        self.props[self.jobs[0]["unit"]]["ActiveState"] = "deactivating"
        for count in (1, 2):
            jobs = self.jobs[:count]
            reference = deepcopy(jobs)
            for job in reference:
                state = backend.check_identity(job, observing=True)
                job["sample"] = monitor.sample_job(job["cgroup_path"], job["sample"])
                job["status"] = "stopping" if state == "deactivating" else "running"
            aggregate = monitor.sample_job(backend.SLICE_PATH)
            for individual in (True, False):
                with self.subTest(count=count, individual=individual):
                    rows = deepcopy(jobs)
                    result = (cli._observe_fresh(rows, {}) if individual
                              else cli._observe_batches((rows,), {}))
                    self.assertEqual((rows, result), (reference, aggregate))
            with patch.object(backend, "OBSERVATION_BATCH_SIZE", 1):
                frame = self.snapshot(jobs)
                self.assertEqual((frame["jobs"], frame["aggregate"]), (reference, aggregate))

    def test_baselines_stopping_missing_controllers_and_detached_reasons(self):
        first, second = self.jobs
        self.props[second["unit"]]["ActiveState"] = "deactivating"
        (self.slice / "pids.max").unlink()
        (self.slice.parent / "memory.max").write_text("malformed")
        (self.slice / first["unit"] / "memory.peak").unlink()
        info = self.slice.stat()
        previous = {second["job_id"]: first["sample"],
                    "aggregate": first["sample"] | {"cgroup_path": backend.SLICE_PATH,
                                                     "cgroup_id": f"{info.st_dev}:{info.st_ino}",
                                                     "cpu_usage_usec": 100000}}
        self.compare(2, previous)
        result = self.snapshot(previous=previous)
        a, b = result["jobs"]
        self.assertEqual((a["status"], b["status"]), ("running", "stopping"))
        self.assertEqual(a["sample"]["cpu_percent_one_core"], 10)
        self.assertEqual(result["aggregate"]["cpu_percent_one_core"], 20)
        self.assertIsNone(b["sample"]["cpu_percent_one_core"])
        self.assertIsNone(a["sample"]["effective_limits"]["tasks_max"])
        self.assertIn("ancestor_limits.tasks_max", a["sample"]["reasons"])
        self.assertIn("local_limits.tasks_max", result["aggregate"]["reasons"])
        a["sample"]["reasons"].clear()
        self.assertTrue(b["sample"]["reasons"])
        self.assertTrue(result["aggregate"]["reasons"])

    def test_every_record_and_policy_checked_individually(self):
        first, second = self.jobs
        for damage in ({"host": {"boot_id": "other"}}, {"unit": "*.service"}, {"job_id": "-h"},
                       {"cgroup_path": second["cgroup_path"]}, {"cgroup_inode": second["cgroup_inode"]},
                       {"cgroup_inode": True}, {"invocation_id": "c" * 32},
                       {"aggregate_invocation_id": "f" * 32}):
            with self.subTest(damage=damage):
                self.requests.clear()
                result = self.snapshot([first | damage, second])
                bad, good = result["jobs"]
                self.assertEqual((bad["status"], good["status"]), ("stale", "running"))
                self.assertNotIn("sample", bad)
                self.assertEqual(good["sample"]["memory_current_bytes"], 2)
                if {"host", "unit", "job_id", "cgroup_path"} & damage.keys():
                    self.assertNotIn(first["unit"], self.requests[0])
        for key in ("Slice", "Description", "Transient", "ControlGroup", "InvocationID", "KillMode",
                    "SendSIGKILL", "TimeoutStopUSec", "OOMPolicy", "Delegate", "Restart", "ActiveState"):
            with self.subTest(key=key), patch.dict(self.props[first["unit"]], {key: "unexpected"}):
                self.compare(2)
                bad, good = self.snapshot()["jobs"]
                self.assertEqual((bad["status"], good["status"]), ("stale", "running"))
                self.assertNotIn("sample", bad)

    def test_malformed_replies_never_supply_partial_authority(self):
        units = [backend.SLICE, *(job["unit"] for job in self.jobs)]
        data = self.reply(units)
        a, b, c = data[:-1].split(b"\n\n")
        malformed = (
            b"", data[:-1], data[:-5], bytes(backend._OBSERVATION_BYTES + 1) + b"\n",
            data.replace(a + b"\n\n", b""), data.replace(c, b""), data.replace(a, b),
            data.replace(b, c), data.replace(a, a + b"\n\n" + b),
            data.replace(a, a + b"\nId=" + units[2].encode()),
            data.replace(b, b + b"\nRestart=no"), data.replace(c, c + b"\nOther=abc"),
            data.replace(b"Restart=no\n", b"", 1), data.replace(b"Transient=yes", b"bad", 1),
            data.replace(units[2].encode(), b"unexpected.service", 1),
            data.replace(b"Delegate=no", b"Delegate=\x00", 1), data + b"\xff\n",
        )
        for index, invalid in enumerate(malformed):
            with self.subTest(case=index), patch.object(backend, "_observation_output", return_value=invalid):
                self.no_samples(self.snapshot(), "unverified")
        with patch.object(backend, "_observation_output", side_effect=[data, data[:-1]]):
            self.no_samples(self.snapshot(), "unverified")
        for invalid in ([], [self.jobs[0]] * 2, self.jobs * backend.OBSERVATION_BATCH_SIZE):
            with self.assertRaises(backend.ManagerError):
                backend.observe_units(invalid)

    def no_samples(self, frame, status):
        self.assertIsNone(frame["aggregate"])
        for job in frame["jobs"]:
            self.assertEqual(job["status"], status)
            self.assertTrue(job["status_reason"])
            self.assertNotIn("sample", job)

    def during_observation(self, change, *, at=2):
        self.requests.clear()

        def respond(units):
            if len(self.requests) + 1 == at:
                change()
            return self.reply(units)

        with patch.object(backend, "_observation_output", respond):
            return self.snapshot()

    def test_service_exit_replacement_or_deactivation_during_observation(self):
        props = self.props[self.jobs[0]["unit"]]
        for change, expected in (({"ActiveState": "inactive"}, "stale"),
                                 ({"InvocationID": "e" * 32}, "stale"),
                                 ({"ActiveState": "deactivating"}, "stopping")):
            with self.subTest(change=change), patch.dict(props):
                result = self.during_observation(lambda: props.update(change))
                first, second = result["jobs"]
                self.assertEqual((first["status"], second["status"]), (expected, "running"))
                self.assertEqual("sample" in first, expected == "stopping")
                self.assertTrue(result["aggregate"]["available"])
        result = self.during_observation(lambda: shutil.rmtree(self.slice / props["Id"]))
        first, second = result["jobs"]
        self.assertEqual((first["status"], second["status"]), ("unverified", "running"))
        self.assertNotIn("sample", first)

    def test_inode_or_symlink_swap_after_identity_check(self):
        check = backend.check_observation
        group = self.slice / self.jobs[0]["unit"]
        old = self.root / "original"

        def swap(*args):
            state = check(*args)
            if not old.exists():
                group.rename(old)
                if symlink:
                    group.symlink_to(old, target_is_directory=True)
                else:
                    shutil.copytree(old, group)
            return state

        for symlink in (True, False):
            with self.subTest(symlink=symlink), patch.object(backend, "check_observation", swap):
                self.calls.clear()
                first, second = self.snapshot()["jobs"]
                self.assertNotIn("sample", first)
                self.assertEqual(first["status"], "unverified")
                self.assertEqual(second["status"], "running")
                self.assertEqual(self.calls["usage"], 12)  # Only the good sibling and aggregate.
                if symlink:
                    group.unlink()
                else:
                    shutil.rmtree(group)
                old.rename(group)

    def test_fresh_path_cannot_publish_another_inode(self):
        group = self.slice / self.jobs[0]["unit"]
        old = self.root / "original"
        read = monitor.sample_job

        def swap(path, previous):
            group.rename(old)
            shutil.copytree(old, group)
            return read(path, previous)

        with patch.object(monitor, "sample_job", swap):
            self.no_samples(self.snapshot(self.jobs[:1]), "unverified")
        self.assertTrue(old.exists())

    def test_fresh_rejects_replacement_aggregate_even_if_path_is_restored(self):
        old = self.root / "old.slice"
        read = monitor.sample_job
        observed = []

        def swap(path, previous):
            result = read(path, previous)
            observed.append(result["memory_current_bytes"])
            if path != backend.SLICE_PATH:
                self.slice.rename(old)
                _write(self.slice, self.limits | self.counters | {"memory.current": 9999})
            else:
                self.slice.rename(self.root / "replacement")
                old.rename(self.slice)
            return result

        with patch.object(monitor, "sample_job", swap):
            self.no_samples(self.snapshot(self.jobs[:1]), "unverified")
        self.assertEqual(observed, [1, 9999])
        result = self.snapshot(self.jobs[:1])
        self.assertEqual(result["aggregate"]["memory_current_bytes"], 123)
        self.assertEqual(result["jobs"][0]["status"], "running")

    def test_lone_job_rechecks_manager_after_reading_both_groups(self):
        job = self.jobs[0]
        for unit in (backend.SLICE, job["unit"]):
            with self.subTest(unit=unit), patch.dict(self.props[unit]):
                self.requests.clear()
                read = monitor.sample_job

                def change(path, previous):
                    result = read(path, previous)
                    if path == backend.SLICE_PATH:
                        self.props[unit]["InvocationID"] = "e" * 32
                    return result

                with patch.object(monitor, "sample_job", change):
                    self.no_samples(self.snapshot([job]), "stale")
                self.assertEqual(self.requests, [(backend.SLICE, job["unit"])] * 2)

    def test_symlink_loop_does_not_hide_healthy_sibling(self):
        group = self.slice / self.jobs[0]["unit"]
        group.rename(self.root / "original")
        group.symlink_to(group)
        self.no_samples(self.snapshot(self.jobs[:1]), "stale")
        first, second = self.snapshot()["jobs"]
        self.assertEqual((first["status"], second["status"]), ("stale", "running"))
        self.assertNotIn("sample", first)

    def test_changed_shared_hierarchy_rejects_even_unchanged_leaves(self):
        def replace():
            old = self.slice.with_name("old.slice")
            self.slice.rename(old)
            _write(self.slice, self.limits | self.counters)
            for job in self.jobs:
                (old / job["unit"]).rename(self.slice / job["unit"])

        result = self.during_observation(replace)
        self.no_samples(result, "unverified")
        self.assertIn("shared cgroup identity changed", result["jobs"][0]["status_reason"])

    def test_shared_changes_and_recovery_are_snapshot_local(self):
        def different_slice():
            self.props[backend.SLICE]["InvocationID"] = "d" * 32

        with patch.dict(self.props[backend.SLICE]):
            self.no_samples(self.during_observation(different_slice), "stale")
        with patch.dict(self.props[backend.SLICE], {"Description": "unowned"}):
            self.no_samples(self.snapshot(), "stale")
        with patch.object(monitor, "_boot_id", side_effect=[BOOT, "another boot", BOOT]):
            self.no_samples(self.snapshot(), "stale")
        with patch.object(backend, "boot_id", return_value=BOOT) as boot:
            changed = self.during_observation(lambda: setattr(boot, "return_value", "another boot"))
            self.no_samples(changed, "stale")
        with patch.object(backend, "boot_id", return_value="another boot"):
            self.requests.clear()
            self.no_samples(self.snapshot(), "stale")
            self.assertFalse(self.requests)
        changed = self.during_observation(lambda: _write(self.slice.parent, {"pids.max": 3}))
        self.no_samples(changed, "unverified")
        self.assertIn("shared cgroup limits changed", changed["jobs"][0]["status_reason"])
        self.requests.clear()
        recovered = self.snapshot()
        self.assertEqual(len(self.requests), 2)
        for row in recovered["jobs"]:
            self.assertEqual(row["sample"]["effective_limits"]["tasks_max"], 3)
        self.add_jobs(backend.OBSERVATION_BATCH_SIZE + 1)
        self.no_samples(self.during_observation(different_slice, at=3), "stale")

    def test_cross_chunk_boot_contradiction_invalidates_earlier_jobs(self):
        self.add_jobs(3)
        with patch.object(backend, "OBSERVATION_BATCH_SIZE", 2):
            with (patch.object(backend, "boot_id", return_value=BOOT) as local,
                  patch.object(monitor, "_boot_id", return_value=BOOT) as sampled):
                def switch():
                    local.return_value = sampled.return_value = "new-boot"

                self.no_samples(self.during_observation(switch, at=3), "stale")
                self.assertEqual(len(self.requests), 3)
            # A contradictory leaf alone also invalidates the shared reading.
            with patch.object(monitor, "_boot_id", side_effect=[BOOT, BOOT, BOOT, "new-boot"]):
                self.no_samples(self.snapshot(), "stale")
            with patch.object(monitor, "probe_host", return_value={"boot_id": "other"}):
                self.no_samples(self.snapshot(), "stale")
            # A historical mismatch on a stable boot affects only that row.
            rows = deepcopy(self.jobs)
            rows[-1]["host"]["boot_id"] = "old-boot"
            frame = self.snapshot(rows)
            self.assertEqual([j["status"] for j in frame["jobs"]], ["running", "running", "stale"])
            self.assertNotIn("sample", frame["jobs"][-1])
            self.assertEqual(frame["aggregate"]["memory_current_bytes"], 123)
            self.assertTrue(all(j["status"] == "running" for j in self.snapshot()["jobs"]))

    def test_descriptors_released_on_partial_open_failure_interruption_and_success(self):
        def count():
            return len(os.listdir("/proc/self/fd"))

        baseline = count()
        with monitor.observe_slice(backend.SLICE_PATH) as sample:
            self.assertGreater(count(), baseline)
            with self.assertRaises(ValueError):
                sample(backend.USER_GROUP, None)
            with self.assertRaises(ValueError):
                sample(self.jobs[0]["cgroup_path"], None)
        with self.assertRaises(ValueError):
            sample(backend.SLICE_PATH, None)
        self.assertEqual(count(), baseline)
        with patch.object(monitor, "_counters", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.snapshot()
        self.assertEqual(count(), baseline)
        with patch.object(backend, "_observation_output", side_effect=[
            self.reply([backend.SLICE, *(job["unit"] for job in self.jobs)]),
            backend.ManagerError("unit observation timed out"),
        ]):
            self.no_samples(self.snapshot(), "unverified")
        self.assertEqual(count(), baseline)
        for _ in range(3):
            self.assertTrue(self.snapshot()["aggregate"]["available"])
        self.assertEqual(count(), baseline)
        self.slice.rename(self.root / "missing")
        self.no_samples(self.snapshot(), "unverified")
        self.assertEqual(count(), baseline)

    def test_control_and_runner_sampling_remain_independent(self):
        job = self.jobs[0]
        self.assertTrue(self.snapshot()["aggregate"]["available"])
        self.props[job["unit"]]["InvocationID"] = "f" * 32
        self.calls.clear()
        with self.assertRaisesRegex(backend.ControlError, "InvocationID"):
            backend.stop_owned(job)
        with self.assertRaisesRegex(backend.ControlError, "InvocationID"):
            backend.verify(job["job_id"], job["invocation_id"], 1, {}, SLICE_ID)
        self.assertEqual(self.calls["manager"], 2)  # One query each for unit and slice.
        with monitor.observe_slice(backend.SLICE_PATH):
            _write(self.slice, {"pids.max": 2})
            self.assertEqual(monitor.sample_job(job["cgroup_path"])["effective_limits"]["tasks_max"], 2)
            _write(self.slice, self.limits)
        self.assertEqual(self.calls["limits"], 32 + 20)
        self.assertEqual(len(self.requests), 2)

    def test_mixed_real_records_preserve_every_file_byte(self):
        state = self.root / "store"
        for job in self.jobs:
            run = records.RunRecord.create(state, {"job_id": job["job_id"], "host": job["host"]})
            run.event("unit_started", job["unit_started"])
            run.event("sample", job["sample"])
        finished = records.RunRecord.create(state, {"job_id": "b" * 32})
        finished.event("sample", {"available": False, "note": "x" * 12000})
        finished.event("finished", {"outcome": "succeeded"})
        finished.finish({"outcome": "succeeded"})
        partial = records.RunRecord.create(state, {"job_id": "c" * 32})
        with (partial.directory / "events.jsonl").open("ab") as stream:
            stream.write(b'{"interrupted":')

        def files():
            return {p.relative_to(state): p.read_bytes() for p in state.rglob("*") if p.is_file()}

        original = files()
        cache = records.HistoryCache()
        with patch.object(records, "_boot_id", return_value=BOOT):
            baseline = cli.snapshot(state, {})
            self.assertCountEqual([r["status"] for r in baseline["jobs"]],
                                  ["succeeded", "incomplete", "running", "running"])
            for _ in range(2):
                self.assertEqual(cli.snapshot(state, {}, history_cache=cache), baseline)
                self.assertEqual(files(), original)
        self.assertTrue(all(len(units) == 3 for units in self.requests))


class HookAndPipeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(backend, "_OBSERVATION_PENDING", None))
        self.enterContext(patch.object(backend, "_OBSERVATION_LOCK", threading.Lock()))

    def test_default_and_supplied_probe_and_cache(self):
        callback = Mock(return_value={"devices": None, "reasons": {"devices": "not available"}})
        cache = object()
        with (tempfile.TemporaryDirectory() as directory, patch.object(monitor, "_PROC", Path(directory)),
              patch.object(monitor, "_CGROUP_ROOT", Path(directory)), patch.object(monitor, "_gpu") as gpu,
              patch.object(records, "list_runs", return_value=[]) as listing):
            result = cli.snapshot(directory, {}, include_gpu_processes=False, history_cache=cache,
                                  gpu_probe=callback)
            self.assertIs(result["host"]["gpu"], callback.return_value)
            listing.assert_called_once_with(directory, cache=cache)
            callback.assert_called_once_with(include_gpu_processes=False)
            gpu.assert_not_called()
            cli.snapshot(directory, {})
            gpu.assert_called_once_with(include_gpu_processes=True)
            listing.assert_called_with(directory)

    def test_bounded_command_deadline_failure_and_cleanup(self):
        units = [backend.SLICE, backend.unit_name("3" * 32)]
        for mode in ("success", "nonzero", "overflow", "timeout", "wait_timeout"):
            with self.subTest(mode=mode):
                read_fd, write_fd = os.pipe()
                with os.fdopen(write_fd, "wb") as writer:
                    writer.write(b"test\n")
                process = Mock(stdout=os.fdopen(read_fd, "rb"))
                running = mode in ("overflow", "timeout", "wait_timeout")
                process.poll.return_value = None if running else 0
                process.wait.return_value = 1 if mode == "nonzero" else 0
                if mode == "wait_timeout":
                    process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 4), 0]
                limit = 4 if mode == "overflow" else 65536
                with (patch.object(subprocess, "Popen", return_value=process) as popen,
                      patch.object(backend, "_OBSERVATION_BYTES", limit),
                      patch.object(backend.time, "monotonic", side_effect=[0, 5] if mode == "timeout" else None,
                                   return_value=0)):
                    if mode == "success":
                        self.assertEqual(backend._observation_output(units), b"test\n")
                    else:
                        with self.assertRaises(backend.ManagerError):
                            backend._observation_output(units)
                command, = popen.call_args.args
                self.assertEqual(command[:5], [backend.SYSTEMCTL, "--user", "--no-pager", "show", "--all"])
                self.assertEqual(command[-3:], ["--", *units])
                self.assertNotIn("RequiredBy", command[5])
                self.assertTrue(process.stdout.closed)
                if running:
                    process.kill.assert_called_once_with()
                    process.wait.assert_called_with(timeout=0.25)
                else:
                    process.kill.assert_not_called()

    def test_pending_client_blocks_launch_until_polled_and_reaped(self):
        units = [backend.SLICE, backend.unit_name("3" * 32)]
        baseline = len(os.listdir("/proc/self/fd"))
        clients = []

        def launch(*args, **kwargs):
            if clients:
                self.assertTrue(clients[0].stdout.closed)
                self.assertEqual(clients[0].poll.return_value, -9)
                self.assertIsNone(backend._OBSERVATION_PENDING)
            rd, wr = os.pipe()
            with os.fdopen(wr, "wb") as output:
                output.write(b"private output\n" if not clients else b"fresh\n")
            proc = Mock(stdout=os.fdopen(rd, "rb"))
            clients.append(proc)
            if len(clients) == 1:
                proc.poll.return_value = None
                proc.wait.side_effect = subprocess.TimeoutExpired("private command", 0.25)
            else:
                proc.wait.return_value = proc.poll.return_value = 0
            return proc

        with patch.object(subprocess, "Popen", side_effect=launch) as popen:
            for attempt in range(4):
                with self.assertRaisesRegex(backend.ManagerError, "cleanup pending") as error:
                    backend._observation_output(units)
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(popen.call_count, 1)
                pending, = clients
                self.assertIs(backend._OBSERVATION_PENDING, pending)
                pending.kill.assert_called_once_with()
                pending.wait.assert_called_with(timeout=0.25)
                self.assertEqual(pending.wait.call_count, 2)
                self.assertTrue(pending.stdout.closed)
                self.assertEqual(len(os.listdir("/proc/self/fd")), baseline)
            pending.poll.return_value = -9
            calls = pending.poll.call_count
            self.assertEqual(backend._observation_output(units), b"fresh\n")
            self.assertGreater(pending.poll.call_count, calls)
            self.assertEqual(popen.call_count, 2)
            self.assertIsNone(backend._OBSERVATION_PENDING)
            self.assertTrue(clients[-1].stdout.closed)
            self.assertEqual(len(os.listdir("/proc/self/fd")), baseline)

    def test_in_flight_client_and_cleanup_errors_do_not_allow_overlap(self):
        units = [backend.SLICE, backend.unit_name("3" * 32)]
        with patch.object(subprocess, "Popen") as popen:
            with backend._OBSERVATION_LOCK, self.assertRaisesRegex(backend.ManagerError, "in progress"):
                backend._observation_output(units)
            popen.assert_not_called()
            rd, wr = os.pipe()
            os.close(wr)
            proc = popen.return_value
            proc.stdout = os.fdopen(rd, "rb")
            proc.poll.side_effect = OSError("private poll")
            proc.kill.side_effect = OSError("private signal")
            proc.wait.side_effect = OSError("private wait")
            for _ in range(2):
                with self.assertRaisesRegex(backend.ManagerError, "cleanup pending") as error:
                    backend._observation_output(units)
                self.assertNotIn("private", str(error.exception))
            self.assertTrue(proc.stdout.closed)
            proc.kill.assert_called_once_with()
            proc.wait.assert_called_with(timeout=0.25)
            self.assertEqual(popen.call_count, 1)
            self.assertIs(backend._OBSERVATION_PENDING, proc)
