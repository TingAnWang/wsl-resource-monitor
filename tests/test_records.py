"""Exercise the real local filesystem. No manager, GPU or model access."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from delta_resource import records
from delta_resource.records import RunRecord, default_state_dir, list_runs, read_run, rebuild_index


def _append_series(root, writer):
    record = RunRecord.open(root, "job")
    for i in range(10):
        record.event("sample", {"writer": writer, "n": i, "value": "x" * 4096})


class RecordTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "state"

    def create(self, job_id="job", **extra):
        return RunRecord.create(self.root, {
            "job_id": job_id, "name": "測試", "task": "check data", "profile": "review",
            "requested_limits": {"cpu_percent": 100, "memory_max_bytes": 1024},
            "executable": "/usr/bin/true", "tool_version": "test", **extra,
        })

    def test_location_permissions_and_immutable_manifest(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.base):
            self.assertEqual(default_state_dir(), self.base / ".local/state/wsl-resource")
            os.environ["XDG_STATE_HOME"] = str(self.base)
            self.assertEqual(default_state_dir(), self.base / "wsl-resource")
            os.environ["DELTA_RESOURCE_STATE_DIR"] = str(self.root)
            self.assertEqual(default_state_dir(), self.root)
        record = self.create(parent_id="parent")
        self.assertEqual(record, RunRecord.open(self.root, "job"))
        initial = record.directory / "manifest.json"
        content = initial.read_bytes()
        self.assertEqual(json.loads(content)["schema"], "delta-resource/run-v1")
        with self.assertRaises(FileExistsError):
            self.create(name="edited")
        record.event("warning", {"message": "check"})
        record.finish({"outcome": "failed"})
        self.assertEqual(content, initial.read_bytes())
        self.assertEqual([p.stat().st_mode & 0o777 for p in (self.root, record.directory)], [0o700] * 2)
        for path in [*record.directory.iterdir(), self.root / "index.sqlite3"]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600 if path.name == "events.jsonl" else 0o400)

    def test_missing_store_missing_job_and_incomplete_creation(self):
        self.assertEqual(list_runs(self.root), [])
        with self.assertRaises(FileNotFoundError):
            read_run(self.root, "absent")
        with self.assertRaises(FileNotFoundError):
            RunRecord.open(self.root, "absent")
        self.assertFalse(self.root.exists())
        record = self.create()
        (record.directory / "manifest.json").unlink()
        orphan = self.create("orphan")
        (orphan.directory / "events.jsonl").unlink()
        with self.assertRaises(FileNotFoundError):
            RunRecord.open(self.root, "job")
        with self.assertRaises(FileNotFoundError):
            read_run(self.root, "job")
        with self.assertRaises(FileNotFoundError):
            record.event("sample", {})
        row, = list_runs(self.root)
        self.assertEqual(row["job_id"], "orphan")
        self.assertEqual(row["lifecycle"], "incomplete")
        self.assertTrue(row["record_issues"])
        self.assertFalse((orphan.directory / "events.jsonl").exists())

    def test_invalid_ids_parent_and_schema(self):
        for bad in (None, "", ".", "..", "/tmp", "a/b", "a\\b", "-flag", "a\n", "a\0", "🏷", "a" * 129):
            with self.subTest(job=bad):
                with self.assertRaises(ValueError):
                    self.create(bad)
                with self.assertRaises(ValueError):
                    RunRecord.open(self.root, bad)
                with self.assertRaises(ValueError):
                    read_run(self.root, bad)
        for extra in ({"parent_id": "job"}, {"parent_id": "../bad"}, {"schema": "other"}):
            with self.assertRaises(ValueError):
                self.create(**extra)
        self.assertFalse(self.root.exists())
        record = self.create()
        with self.assertRaises(ValueError):
            record.finish({"job_id": "other", "outcome": "success"})
        with self.assertRaises(ValueError):
            record.finish({"requested_limits": {}, "outcome": "success"})
        self.assertFalse((record.directory / "receipt.json").exists())

    def test_insecure_state_and_symlinked_ancestors(self):
        target = self.base / "outside"
        target.mkdir(mode=0o700)
        self.root.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            self.create()
        with self.assertRaises(OSError):
            RunRecord.create(self.root / "child", {"job_id": "test"})
        self.assertEqual(list(target.iterdir()), [])
        self.root.unlink()
        self.root.mkdir()
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.create()
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)

    def test_symlinked_job_and_replaced_directory(self):
        record = self.create()
        moved = self.base / "outside"
        record.directory.rename(moved)
        record.directory.symlink_to(moved)
        for operation in (lambda: RunRecord.open(self.root, "job"),
                          lambda: read_run(self.root, "job"),
                          lambda: record.event("sample", {}), lambda: record.finish({})):
            with self.assertRaises(OSError):
                operation()
        self.assertEqual(list_runs(self.root), [])
        self.assertEqual((moved / "events.jsonl").read_bytes(), b"")

    def test_unsafe_files_never_written_or_followed(self):
        target = self.base / "external"
        target.write_text("unchanged")
        target.chmod(0o600)
        for name in ("manifest.json", "events.jsonl", "receipt.json", "REPORT.md"):
            with self.subTest(name=name):
                record = self.create(name.split(".")[0])
                file = record.directory / name
                file.unlink(missing_ok=True)
                file.symlink_to(target)
                with self.assertRaises(OSError):
                    RunRecord.open(self.root, record.job_id)
                with self.assertRaises(OSError):
                    if name == "events.jsonl":
                        record.event("sample", {})
                    else:
                        record.finish({"outcome": "success"})
                if name == "events.jsonl":
                    with self.assertRaises(OSError):
                        record.finish({"outcome": "success"})
                self.assertEqual(target.read_text(), "unchanged")
        record = self.create()
        events = record.directory / "events.jsonl"
        events.unlink()
        events.hardlink_to(target)
        with self.assertRaises(ValueError):
            record.event("warning", {})
        self.assertEqual(target.read_text(), "unchanged")

    def test_multiple_processes_append_complete_unique_events(self):
        record = self.create()
        with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context("spawn")) as pool:
            pending = [pool.submit(_append_series, self.root, n) for n in range(3)]
            for result in pending:
                result.result(timeout=20)
        lines = (record.directory / "events.jsonl").read_text().splitlines()
        events = [json.loads(line) for line in lines]
        self.assertEqual(len(events), 30)
        self.assertEqual({(e["data"]["writer"], e["data"]["n"]) for e in events},
                         {(w, i) for w in range(3) for i in range(10)})
        self.assertTrue(all(e["timestamp_utc"].endswith("Z") for e in events))
        self.assertEqual(list_runs(self.root)[0]["sample"], events[-1]["data"])

    def test_replay_identity_stop_request_and_unknown_observation(self):
        record = self.create()
        start = {"unit": "x.service", "invocation_id": "inv", "cgroup_path": "/test",
                 "cgroup_inode": 42, "aggregate_invocation_id": "a", "effective_limits": {"cpu": 90}}
        sample = {"memory_current_bytes": 0, "cpu_percent_one_core": None,
                  "unavailable": {"cpu_percent_one_core": "missing baseline"}}
        record.event("unit_started", start)
        record.event("sample", sample)
        record.event("stop_requested", {})
        record.event("warning", {"unit": "other"})
        row, = list_runs(self.root)
        self.assertEqual(row["lifecycle"], "stop_requested")
        self.assertIsNone(row["receipt"])
        self.assertEqual({k: row[k] for k in start}, start)
        self.assertEqual(row["sample"], sample)
        result = {"verified_limits": {"cpu_percent": 90}, "peak_usage": {"sampled_memory": 0},
                  "warnings": ["measurements incomplete"], "outcome": "stopped"}
        record.event("finished", result)
        self.assertEqual(list_runs(self.root)[0]["lifecycle"], "incomplete")
        record.finish(result)
        row, = list_runs(self.root)
        self.assertEqual(row["lifecycle"], "finished")
        self.assertEqual(row["receipt"]["verified_limits"], result["verified_limits"])
        self.assertEqual(row["requested_limits"]["cpu_percent"], 100)
        report = (record.directory / "REPORT.md").read_text()
        for text in ("Requested budget", "Verified enforcement", "Observed usage",
                     "missing baseline", "measurements incomplete", "測試"):
            self.assertIn(text, report)

    def test_read_run_avoids_sibling_history_and_held_sibling_lock(self):
        sibling = self.create("sibling")
        with (sibling.directory / "events.jsonl").open("ab") as stream:
            stream.write(records._event_line("sample", {"tasks_current": 2}) * 1000)
        target = self.create("target")
        target.event("unit_started", {"invocation_id": "inv"})
        target.event("stop_requested", {"source": "stop"})
        target.event("stop_dispatch", {"invocation_id": "inv", "source": "stop",
                                       "status": "accepted", "request_id": "attempt"})
        expected = next(row for row in list_runs(self.root) if row["job_id"] == target.job_id)
        self.assertEqual(expected["stop_dispatch"]["request_id"], "attempt")
        with ThreadPoolExecutor(max_workers=1) as pool:
            fd = os.open(sibling.directory, os.O_DIRECTORY | os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with patch.object(os, "listdir", side_effect=AssertionError("scanned siblings")):
                    future = pool.submit(read_run, self.root, target.job_id)
                    self.assertEqual(future.result(timeout=2), expected)
            finally:
                os.close(fd)  # Also release the lock if the timeout detects a regression.
        target.finish({"outcome": "stopped", "invocation_id": "inv"})
        self.assertEqual(read_run(self.root, target.job_id),
                         next(row for row in list_runs(self.root) if row["job_id"] == target.job_id))

    def test_finish_rejects_each_overlapping_start_identity_conflict(self):
        record = self.create()
        start = {"unit": "a.service", "invocation_id": "a" * 32, "cgroup_path": "/a",
                 "cgroup_inode": 1, "aggregate_invocation_id": "c" * 32}
        record.event("unit_started", start)
        original = (record.directory / "events.jsonl").read_bytes()
        for key, replacement in (("invocation_id", "b" * 32), ("unit", "b.service"),
                                 ("cgroup_path", "/b"), ("cgroup_inode", 2),
                                 ("cgroup_inode", True), ("aggregate_invocation_id", "d" * 32)):
            with self.subTest(key=key, value=replacement):
                with self.assertRaisesRegex(ValueError, key):
                    record.finish({"outcome": "succeeded", key: replacement})
                self.assertFalse((record.directory / "receipt.json").exists())
                self.assertFalse((record.directory / "REPORT.md").exists())
                self.assertEqual((record.directory / "events.jsonl").read_bytes(), original)
        record.finish({"outcome": "succeeded", **start})
        self.assertTrue(read_run(self.root, record.job_id)["record_consistent"])

    def test_inconsistent_saved_receipt_preserved_and_flagged_by_both_readers(self):
        record = self.create()
        record.event("unit_started", {"unit": "a.service", "invocation_id": "a" * 32,
                                      "cgroup_path": "/a", "cgroup_inode": 1})
        # Reproduce a contradictory closeout written by an older producer.
        receipt = {"job_id": "job", "schema": "delta-resource/receipt-v1", "outcome": "succeeded",
                   "unit": "b.service", "invocation_id": "b" * 32, "cgroup_path": "/b",
                   "cgroup_inode": 2, "verified_limits": {"tasks_max": 32},
                   "requested_limits": {"cpu_percent": 100, "memory_max_bytes": 1024}}
        path = record.directory / "receipt.json"
        path.write_text(json.dumps(receipt))
        path.chmod(0o400)
        before = {p.name: p.read_bytes() for p in record.directory.iterdir()}
        row, = list_runs(self.root)
        self.assertEqual(read_run(self.root, "job"), row)
        self.assertFalse(row["record_consistent"])
        self.assertIsNone(row["outcome"])
        self.assertEqual(row["receipt"], receipt)
        self.assertEqual(row["invocation_id"], "a" * 32)
        for key in ("unit", "invocation_id", "cgroup_path", "cgroup_inode"):
            self.assertIn(f"start/receipt identity conflict for {key}", row["record_issues"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in record.directory.iterdir()})

    def test_launch_failure_without_start_or_invocation_is_consistent(self):
        record = self.create()
        record.finish({"outcome": "launch_failed", "unit": "x.service", "invocation_id": None,
                       "cgroup_inode": None, "cgroup_path": None, "verified_limits": None})
        row = read_run(self.root, record.job_id)
        self.assertTrue(row["record_consistent"])
        self.assertFalse(row["record_issues"])
        self.assertEqual(row["outcome"], "launch_failed")
        self.assertIsNone(row["receipt"]["verified_limits"])

    def test_stop_dispatch_tracks_latest_result_without_changing_lifecycle(self):
        record = self.create()
        record.event("unit_started", {"invocation_id": "current"})
        record.event("stop_requested", {"source": "stop"})
        for status in ("accepted", "failed", "uncertain"):
            with self.subTest(status=status):
                data = {"source": "stop", "invocation_id": "current", "status": status}
                if status != "accepted":
                    data["message"] = "manager unavailable"
                record.event("stop_dispatch", data)
                record.event("sample", {"tasks_current": 2})
                row, = list_runs(self.root)
                self.assertEqual(row["stop_dispatch"], data)
                self.assertEqual(row["lifecycle"], "stop_requested")
                self.assertIsNone(row["receipt"])
        record.event("finished", {"outcome": "failed"})
        row, = list_runs(self.root)
        self.assertEqual(row["stop_dispatch"], data)
        self.assertEqual(row["lifecycle"], "incomplete")
        record.finish({"outcome": "failed"})
        row, = list_runs(self.root)
        self.assertEqual(row["stop_dispatch"], data)
        self.assertEqual(row["lifecycle"], "finished")
        self.assertEqual(row["outcome"], "failed")

    def test_stop_dispatch_cleared_by_new_request_and_invocation(self):
        record = self.create()
        first = {"source": "stop", "invocation_id": "one", "status": "accepted"}
        record.event("unit_started", {"invocation_id": "one"})
        record.event("stop_requested", {"source": "stop"})
        record.event("stop_dispatch", first)
        record.event("stop_requested", {"source": "launcher"})
        self.assertNotIn("stop_dispatch", list_runs(self.root)[0])
        record.event("stop_dispatch", {**first, "source": "launcher"})
        self.assertEqual(list_runs(self.root)[0]["stop_dispatch"]["source"], "launcher")
        record.event("unit_started", {"invocation_id": "two"})
        record.event("stop_dispatch", first)
        row, = list_runs(self.root)
        self.assertNotIn("stop_dispatch", row)
        self.assertEqual(row["lifecycle"], "unit_started")
        second = {**first, "invocation_id": "two", "status": "failed"}
        record.event("stop_dispatch", second)
        record.event("stop_dispatch", first)
        row, = list_runs(self.root)
        self.assertEqual(row["stop_dispatch"], second)
        self.assertEqual(row["lifecycle"], "unit_started")

    def test_stop_dispatch_requires_complete_event_and_known_invocation(self):
        dispatch = {"source": "stop", "invocation_id": "one", "status": "accepted"}
        record = self.create(stop_dispatch=dispatch)
        record.event("stop_dispatch", dispatch)
        self.assertNotIn("stop_dispatch", list_runs(self.root)[0])
        for missing in (None, "", " "):
            record.event("unit_started", {"invocation_id": missing})
            record.event("stop_dispatch", {**dispatch, "invocation_id": missing})
            self.assertNotIn("stop_dispatch", list_runs(self.root)[0])
        record.event("unit_started", {"invocation_id": "one"})
        record.event("stop_requested", {"source": "stop"})
        for field in dispatch:
            record.event("stop_dispatch", {k: v for k, v in dispatch.items() if k != field})
        record.event("stop_dispatch", {**dispatch, "status": "other"})
        with (record.directory / "events.jsonl").open("ab") as stream:
            stream.write(b'{"kind":"stop_dispatch","data":{"status":"accepted"')
        row, = list_runs(self.root)
        self.assertNotIn("stop_dispatch", row)
        self.assertEqual(row["lifecycle"], "stop_requested")
        self.assertIn("invalid or interrupted event", row["record_issues"])

    def test_stop_dispatch_can_be_lost_to_either_cap_with_normal_return(self):
        record = self.create()
        record.event("unit_started", {"invocation_id": "one"})
        record.event("stop_requested", {"source": "stop"})
        data = {"source": "stop", "invocation_id": "one", "status": "accepted"}
        self.assertIsNone(record.event("stop_dispatch", {**data, "message": "x" * records.MAX_EVENT_BYTES}))
        row, = list_runs(self.root)
        self.assertNotIn("stop_dispatch", row)
        self.assertIn("event_truncated", row["record_issues"])
        path = record.directory / "events.jsonl"
        with patch.object(records, "MAX_EVENTS_BYTES", path.stat().st_size + records._MARKER_SPACE):
            self.assertIsNone(record.event("stop_dispatch", data))
            full = path.read_bytes()
            self.assertIsNone(RunRecord.open(self.root, "job").event("stop_dispatch", data))
            self.assertEqual(path.read_bytes(), full)
            row, = list_runs(self.root)
            self.assertNotIn("stop_dispatch", row)
            self.assertIn("events_truncated", row["record_issues"])
            self.assertTrue(row["events_truncated"])
            self.assertEqual(row["lifecycle"], "stop_requested")

    def test_full_log_can_hide_a_later_request_and_its_result(self):
        record = self.create()
        record.event("unit_started", {"invocation_id": "one"})
        record.event("stop_requested", {"source": "stop"})
        first = {"source": "stop", "invocation_id": "one", "status": "accepted"}
        record.event("stop_dispatch", first)
        size = (record.directory / "events.jsonl").stat().st_size
        with patch.object(records, "MAX_EVENTS_BYTES", size + records._MARKER_SPACE):
            record.event("stop_requested", {"source": "stop"})
            record.event("stop_dispatch", {**first, "status": "failed"})
            row, = list_runs(self.root)
        self.assertEqual(row["stop_dispatch"], first)
        self.assertTrue(row["events_truncated"])
        self.assertIn("events_truncated", row["record_issues"])

    def test_previous_boot_incomplete_and_corrupt_siblings(self):
        self.create("old", host={"boot_id": "prior-boot"})
        broken = self.create("broken")
        file = broken.directory / "receipt.json"
        file.write_text('{"schema":')
        file.chmod(0o600)
        self.create("good").finish({"outcome": "ok"})
        rows = {r["job_id"]: r for r in list_runs(self.root)}
        self.assertEqual(rows["old"]["lifecycle"], "stale")
        self.assertEqual(rows["broken"]["lifecycle"], "incomplete")
        self.assertFalse(rows["broken"]["record_consistent"])
        self.assertEqual(rows["good"]["lifecycle"], "finished")
        with self.assertRaises(ValueError):
            broken.finish({"outcome": "ok"})
        self.assertEqual(file.read_text(), '{"schema":')

    def test_torn_event_kept_separate_on_resume(self):
        record = self.create()
        record.event("sample", {"n": 1})
        path = record.directory / "events.jsonl"
        with path.open("ab") as stream:
            stream.write(b'{"kind":"sample","data":')
        row, = list_runs(self.root)
        self.assertTrue(row["record_issues"])
        self.assertEqual(row["sample"]["n"], 1)
        RunRecord.open(self.root, "job").event("sample", {"n": 2})
        row, = list_runs(self.root)
        self.assertEqual(row["sample"]["n"], 2)
        self.assertIn(b'{"kind":"sample","data":\n', path.read_bytes())
        self.assertIn("invalid or interrupted event", row["record_issues"])

    def test_lone_surrogates_in_event_keys_or_values_cannot_replace_good_sample(self):
        record = self.create()
        path = record.directory / "events.jsonl"
        good = {"unavailable": {"x": "missing \U0001F343"}}
        with path.open("ab") as stream:
            for sample in (good, {"unavailable": {"x": "\ud800"}},
                           {"unavailable": {"\udfff": "bad key"}}, {"values": ["\ud800"]}):
                line = {"kind": "sample", "timestamp_utc": "2026-12-20T00:00:00Z",
                        "monotonic_ns": 1, "data": sample}
                stream.write(json.dumps(line).encode() + b"\n")
        original = path.read_bytes()
        row = read_run(self.root, record.job_id)
        self.assertEqual(row["sample"], good)
        self.assertIn("invalid or interrupted event", row["record_issues"])
        json.dumps(row, ensure_ascii=False).encode("utf-8")
        receipt = record.finish({"outcome": "failed"})
        self.assertEqual(json.loads(receipt.read_bytes())["outcome"], "failed")
        report = (record.directory / "REPORT.md").read_text()
        self.assertIn("invalid or interrupted event", report)
        self.assertIn(good["unavailable"]["x"], report)
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_nonfinite_samples_cannot_break_status_or_erase_stop(self):
        record = self.create()
        record.event("sample", {"n": 1})
        record.event("stop_requested", {})
        with (record.directory / "events.jsonl").open("ab") as stream:
            for value in (b"NaN", b"Infinity", b"1e999"):
                stream.write(b'{"kind":"sample","timestamp_utc":"x","data":{"n":' + value + b'}}\n')
        row, = list_runs(self.root)
        json.dumps(row, allow_nan=False)
        self.assertEqual(row["lifecycle"], "stop_requested")
        self.assertEqual(row["sample"]["n"], 1)
        self.assertEqual(row["record_issues"], ["invalid or interrupted event"])

    @patch.object(records, "MAX_EVENTS_BYTES", 2048)
    def test_per_line_and_total_caps_survive_reopen(self):
        record = self.create()
        path = record.directory / "events.jsonl"
        record.event("sample", {"large": "試" * 30000})
        self.assertEqual(json.loads(path.read_bytes())["kind"], "event_truncated")
        for i in range(30):
            record.event("sample", {"i": i, "value": "a" * 100})
        snapshot = path.read_bytes()
        self.assertLessEqual(len(snapshot), records.MAX_EVENTS_BYTES)
        kinds = [json.loads(line)["kind"] for line in snapshot.splitlines()]
        self.assertIn("sample", kinds)
        self.assertEqual(kinds[-1], "events_truncated")
        self.assertEqual(kinds.count("events_truncated"), 1)
        RunRecord.open(self.root, "job").event("sample", {"more": True})
        self.assertEqual(path.read_bytes(), snapshot)
        record.finish({"outcome": "completed"})
        self.assertTrue(list_runs(self.root)[0]["events_truncated"])
        self.assertIn("events_truncated", (record.directory / "REPORT.md").read_text())

    def test_closeout_retry_and_conflict(self):
        record = self.create()
        result = {"outcome": "failed", "payload_exit_code": 8}
        receipt = record.finish(result)
        original = receipt.stat().st_ino, receipt.read_bytes()
        self.assertEqual(RunRecord.open(self.root, "job").finish(result), receipt)
        with self.assertRaises(FileExistsError):
            record.finish({"outcome": "success"})
        with self.assertRaises(FileExistsError):
            record.event("warning", {})
        self.assertEqual((receipt.stat().st_ino, receipt.read_bytes()), original)
        self.assertEqual(json.loads(original[1])["schema"], "delta-resource/receipt-v1")

    def test_interrupted_publication_can_resume(self):
        record = self.create()
        replace = os.replace
        result = {"outcome": "timeout"}
        for filename in ("receipt.json", "REPORT.md"):
            def interrupt(src, dst, **kwargs):
                if dst == filename:
                    raise InterruptedError
                replace(src, dst, **kwargs)

            with patch.object(os, "replace", interrupt), self.assertRaises(InterruptedError):
                record.finish(result)
            self.assertFalse((record.directory / filename).exists())
            self.assertFalse(list(record.directory.glob(".tmp-*")))
        row, = list_runs(self.root)
        self.assertEqual(row["receipt"]["outcome"], "timeout")
        self.assertIn("missing or unreadable report", row["record_issues"])
        record.finish(result)
        self.assertIn("timeout", (record.directory / "REPORT.md").read_text())
        self.assertFalse(list_runs(self.root)[0]["record_issues"])

    def test_render_failure_occurs_after_primary_receipt_and_retry_repairs_report(self):
        record = self.create()
        result = {"outcome": "failed", "payload_exit_code": 7}
        error = UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        with patch.object(records, "_report", side_effect=error), self.assertRaises(UnicodeEncodeError):
            record.finish(result)
        receipt = record.directory / "receipt.json"
        original = receipt.read_bytes()
        self.assertEqual(json.loads(original)["payload_exit_code"], 7)
        self.assertIn("missing or unreadable report", read_run(self.root, "job")["record_issues"])
        record.finish(result)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertIn("failed", (record.directory / "REPORT.md").read_text())

    def test_racing_finish_preserves_one_outcome(self):
        record = self.create()

        def finish(outcome):
            try:
                record.finish({"outcome": outcome})
            except FileExistsError:
                return None
            return outcome

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(filter(None, pool.map(finish, ("cancelled", "timeout"))))
        self.assertEqual(len(winners), 1)
        self.assertEqual(list_runs(self.root)[0]["receipt"]["outcome"], winners[0])
        self.assertIn(winners[0], (record.directory / "REPORT.md").read_text())

    def test_concurrent_jobs_merge_in_derived_history(self):
        jobs = [self.create(f"job-{i}", parent_id="origin") for i in range(3)]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(job.finish, {"outcome": "succeeded"}) for job in jobs]
            for future in futures:
                self.assertTrue(future.result(timeout=5).is_file())
        db = sqlite3.connect((self.root / "index.sqlite3").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        rows = db.execute("SELECT job_id FROM runs WHERE parent_id = 'origin'").fetchall()
        self.assertEqual(sorted(x[0] for x in rows), [job.job_id for job in jobs])

    def test_document_size_limits_and_report_fallback(self):
        with self.assertRaises(ValueError):
            self.create(task="字" * 100000)
        self.assertFalse(self.root.exists())
        record = self.create()
        with self.assertRaises(ValueError):
            record.finish({"outcome": "failed", "warnings": ["字" * 100000]})
        self.assertFalse((record.directory / "receipt.json").exists())
        receipt = record.finish({"outcome": "failed", "warnings": ["字" * 30000]})
        self.assertEqual(len(json.loads(receipt.read_text())["warnings"][0]), 30000)
        self.assertIn("Section exceeds 64 KiB", (record.directory / "REPORT.md").read_text())

    def test_malformed_index_fields_cannot_block_valid_siblings(self):
        with self.assertRaisesRegex(ValueError, "profile"):
            self.create("invalid", profile={})
        with self.assertRaisesRegex(ValueError, "created_at"):
            self.create("invalid", created_at=[])
        damaged = self.create("damaged")
        with self.assertRaisesRegex(ValueError, "finished_at"):
            damaged.finish({"outcome": "failed", "finished_at": {}})
        damaged.finish({"outcome": "succeeded"})
        manifest = damaged.directory / "manifest.json"
        data = json.loads(manifest.read_bytes())
        manifest.chmod(0o600)
        manifest.write_text(json.dumps({**data, "profile": {}}))
        manifest.chmod(0o400)
        valid = self.create("valid")
        valid.finish({"outcome": "succeeded"})
        with self.assertRaisesRegex(ValueError, "profile"):
            read_run(self.root, "damaged")
        path = rebuild_index(self.root)
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT job_id, outcome FROM runs").fetchall(),
                         [("valid", "succeeded")])
        self.assertEqual(json.loads(manifest.read_bytes())["profile"], {})

    def test_index_failure_does_not_lose_evidence_and_rebuild_works(self):
        self.create("parent").finish({"outcome": "failed"})
        index = self.root / "index.sqlite3"
        index.unlink()
        external = self.base / "outside"
        external.write_text("no")
        index.symlink_to(external)
        record = self.create(parent_id="parent")
        with self.assertLogs(records.__name__, level="WARNING"):
            receipt = record.finish({"outcome": "ok"})
        self.assertTrue(receipt.is_file())
        self.assertTrue((record.directory / "REPORT.md").is_file())
        self.assertEqual(external.read_text(), "no")
        self.assertEqual(len(list_runs(self.root)), 2)
        index.unlink()
        self.assertEqual(rebuild_index(self.root), index)
        db = sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        rows = db.execute("SELECT job_id, parent_id, outcome FROM runs ORDER BY job_id").fetchall()
        self.assertEqual(rows, [("job", "parent", "ok"), ("parent", None, "failed")])

    def test_credential_and_command_exclusion(self):
        secret = "DO_NOT_PERSIST"
        record = self.create(env={"USER": secret}, argv=["tool", secret],
                             task="test --password=" + secret)
        record.event("warning", {"environment": {"A": secret}, "nested": [{"api_key": secret}],
                                 "message": "Bearer " + secret, "accessToken": secret,
                                 "clientSecret": secret, "url": "https://" + secret + "@example.org"})
        with self.assertRaises(ValueError):
            record.event("sample", {"dump": {"HOME": "home", "PATH": secret}})
        with self.assertRaises(ValueError):
            record.event("sample", {"cpu": float("nan")})
        record.finish({"outcome": "failed", "warnings": ["access_token=" + secret],
                       "authorization": secret, "args": [secret]})
        for path in [*record.directory.iterdir(), self.root / "index.sqlite3"]:
            self.assertNotIn(secret.encode(), path.read_bytes())


if __name__ == "__main__":
    unittest.main()
