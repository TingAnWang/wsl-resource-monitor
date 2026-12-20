"""Offline records and dashboard projection, using disposable private stores only."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from delta_resource import backend, dashboard, records


BOOT = "00000000-1111-2222-3333-444444444444"
LIMITS = {"cpu_percent": 50, "memory_max_bytes": 67108864, "memory_swap_max_bytes": 0, "tasks_max": 12}


def _line(kind, data):
    return records._json({"kind": kind, "timestamp_utc": "2026-12-20T08:00:01Z", "data": data})


def _write(path, data):
    path.write_bytes(data)
    path.chmod(0o600)


def _closed(root, index=1, count=48):
    job_id = f"{index:032x}"
    path = root / job_id
    path.mkdir(mode=0o700)
    unit = backend.unit_name(job_id)
    identity = dict(unit=unit, invocation_id=job_id, cgroup_path=f"{backend.SLICE_PATH}/{unit}",
                    cgroup_inode=index, aggregate_invocation_id="c" * 32)
    manifest = dict(schema=records._RUN, job_id=job_id, host={"boot_id": BOOT}, requested_limits=LIMITS)
    receipt = dict(schema=records._RECEIPT, job_id=job_id, outcome="succeeded", **identity,
                   evidence_files=["manifest.json", "events.jsonl", "receipt.json", "REPORT.md"],
                   requested_limits=LIMITS, verified_limits=LIMITS, started_at="2026-12-20T08:00:00Z",
                   finished_at="2026-12-20T08:01:00Z", last_cpu_stat={"usage_usec": 150000})
    data = _line("unit_started", {**identity, "effective_limits": LIMITS})
    data += _line("sample", {"available": True, "cpu_stat": {"usage_usec": 100},
                             "tasks_current": 3, "local_limits": LIMITS}) * count
    data += _line("sample", {"nested": ["測試", 0, None], "tasks_current": 6})
    data += _line("stop_dispatch", {"invocation_id": job_id, "source": "launcher", "status": "failed"})
    data += _line("finished", {"outcome": "succeeded"})
    _write(path / "events.jsonl", data)
    _write(path / "manifest.json", records._json(manifest))
    _write(path / "receipt.json", records._json(receipt))
    _write(path / "REPORT.md", b"# Fixture\n")
    return path


class HistoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.boot = self.enterContext(patch.object(records, "_boot_id", return_value=BOOT))
        self.cache = records.HistoryCache()
        self.path = _closed(self.root)
        self.log = self.path / "events.jsonl"
        self.receipt = self.path / "receipt.json"
        self.manifest = self.path / "manifest.json"
        self.report = self.path / "REPORT.md"

    def equal_read(self, *, replays=None):
        expected = records.list_runs(self.root)
        with patch.object(records, "_replay", wraps=records._replay) as replay:
            rows = records.list_runs(self.root, cache=self.cache)
        if replays is not None:
            self.assertEqual(replay.call_count, replays)
        self.assertEqual(rows, expected)
        return rows

    def warm(self):
        self.equal_read(replays=1)
        row, = self.equal_read(replays=0)
        return row

    def test_exact_output_detached_data_and_no_writes(self):
        def files():
            return {p.name: p.read_bytes() for p in self.path.iterdir()}
        before = files()
        for n in (1, 0):
            row, = self.equal_read(replays=n)
            row["sample"]["nested"].append(99)
            row["unit_started"]["effective_limits"].clear()
            row["stop_dispatch"].clear()
            row["receipt"].clear()
            row["record_issues"].append("mutated")
        self.equal_read(replays=0)
        self.assertEqual(files(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_same_size_edit_even_with_matching_metadata(self):
        # Simulate a filesystem whose timestamps cannot distinguish these writes.
        original = self.log.stat()
        with patch.object(records, "_stamp", return_value=records._stamp(original)):
            self.warm()
            data = self.log.read_bytes().replace(b'"tasks_current":6', b'"tasks_current":8')
            self.log.write_bytes(data)
            os.utime(self.log, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(self.log.stat().st_size, original.st_size)
            row, = self.equal_read(replays=1)
            self.assertEqual(row["sample"]["tasks_current"], 8)
            self.equal_read(replays=0)

    def test_replacement_truncation_and_disappearance(self):
        self.warm()
        replacement = self.path / "incoming"
        _write(replacement, self.log.read_bytes())
        replacement.replace(self.log)
        self.equal_read(replays=1)  # identical bytes but a different inode
        self.equal_read(replays=0)
        self.log.write_bytes(_line("finished", {}))
        row, = self.equal_read(replays=1)
        self.assertNotIn("sample", row)
        self.assertFalse(self.cache._entries)
        self.log.unlink()
        row, = self.equal_read()
        self.assertIn("missing or unreadable event log", row["record_issues"])

    def test_store_and_job_permissions_rechecked_and_disappearance_pruned(self):
        self.warm()
        self.path.chmod(0o750)
        self.assertEqual(self.equal_read(), [])
        self.assertFalse(self.cache._entries)
        self.path.chmod(0o700)
        self.warm()
        self.root.chmod(0o750)
        with self.assertRaises(PermissionError):
            records.list_runs(self.root, cache=self.cache)
        self.assertFalse(self.cache._entries)
        self.root.chmod(0o700)
        self.warm()
        self.assertEqual(records.list_runs(self.root / "absent", cache=self.cache), [])
        self.assertFalse(self.cache._entries)

    def test_unsafe_log_file_rejected_on_hit(self):
        for kind in ("symlink", "hardlink", "mode", "owner"):
            with self.subTest(kind=kind):
                self.warm()
                moved = self.root / "other"
                real_stat = os.fstat
                with patch.object(os, "fstat", wraps=real_stat) as stat_fd:
                    if kind == "symlink":
                        self.log.rename(moved)
                        self.log.symlink_to(moved)
                    elif kind == "hardlink":
                        os.link(self.log, moved)
                    elif kind == "mode":
                        self.log.chmod(0o640)
                    else:
                        inode = self.log.stat().st_ino
                        def foreign(fd):
                            info = real_stat(fd)
                            if info.st_ino != inode:
                                return info
                            fields = list(info)
                            fields[4] = os.geteuid() + 1
                            return os.stat_result(fields)
                        stat_fd.side_effect = foreign
                    row, = self.equal_read()
                    self.assertNotIn("sample", row)
                    self.assertIn("missing or unreadable event log", row["record_issues"])
                    self.assertFalse(self.cache._entries)
                if kind == "symlink":
                    moved.replace(self.log)
                elif kind == "hardlink":
                    moved.unlink()
                else:
                    self.log.chmod(0o600)

    def test_unstable_bytes_or_name_cannot_publish_old_history(self):
        digest = records.sha256
        for kind in ("overwrite", "replace"):
            with self.subTest(kind=kind):
                self.warm()

                def change(data):
                    if kind == "overwrite":
                        self.log.write_bytes(data + _line("finished", {}))
                    else:
                        other = self.path / "new"
                        _write(other, data)
                        other.replace(self.log)
                    return digest(data)

                with patch.object(records, "sha256", side_effect=change):
                    row, = records.list_runs(self.root, cache=self.cache)
                self.assertNotIn("sample", row)
                self.assertIn("missing or unreadable event log", row["record_issues"])
                self.assertFalse(self.cache._entries)

    def test_changed_documents_and_conflicts_are_rechecked(self):
        self.warm()
        manifest = json.loads(self.manifest.read_bytes())
        self.manifest.write_bytes(records._json({**manifest, "name": "edited"}))
        receipt = json.loads(self.receipt.read_bytes())
        self.receipt.write_bytes(records._json({**receipt, "outcome": "failed"}))
        self.report.write_bytes(b"an updated report\n")
        row, = self.equal_read()
        self.assertEqual((row["name"], row["outcome"]), ("edited", "failed"))
        self.receipt.write_bytes(records._json({**receipt, "invocation_id": "other"}))
        row, = self.equal_read()
        self.assertFalse(row["record_consistent"])
        self.assertIsNone(row["outcome"])
        self.assertFalse(self.cache._entries)
        self.receipt.write_bytes(records._json(receipt))
        self.warm()
        self.manifest.write_bytes(records._json({**manifest, "requested_limits": {}}))
        row, = self.equal_read()
        self.assertIn("receipt does not match the assignment budget", row["record_issues"])
        self.assertFalse(self.cache._entries)

    def test_missing_or_unsafe_primary_evidence_and_report(self):
        for path in (self.report, self.receipt, self.manifest):
            for damage in ("missing", "unsafe"):
                with self.subTest(file=path.name, damage=damage):
                    self.warm()
                    data = path.read_bytes()
                    if damage == "missing":
                        path.unlink()
                    else:
                        path.chmod(0o644)
                    rows = self.equal_read()
                    self.assertFalse(self.cache._entries)
                    if path == self.manifest:
                        self.assertEqual(rows, [])
                    else:
                        self.assertTrue(rows[0]["record_issues"])
                    _write(path, data)

    def test_malformed_torn_oversized_and_capped_logs_are_not_cached(self):
        original = self.log.read_bytes()
        for suffix in (b"{broken}\n", b'{"kind":', b" " * records.MAX_EVENT_BYTES + b"\n",
                       _line("event_truncated", {}), _line("events_truncated", {})):
            with self.subTest(suffix=suffix[:25]):
                self.log.write_bytes(original)
                self.warm()
                self.log.write_bytes(original + suffix)
                for _ in range(2):
                    row, = self.equal_read(replays=1)
                    self.assertTrue(row["record_issues"])
                    self.assertFalse(self.cache._entries)
        self.log.write_bytes(original)
        self.warm()
        with patch.object(records, "MAX_EVENT_BYTES", 128):
            row, = self.equal_read(replays=1)
            self.assertIn("invalid or interrupted event", row["record_issues"])
            self.assertFalse(self.cache._entries)
        self.warm()
        with patch.object(records, "MAX_EVENTS_BYTES", len(original) - 1):
            row, = self.equal_read()
            self.assertNotIn("sample", row)
            self.assertTrue(row["record_issues"])
            self.assertFalse(self.cache._entries)

    def test_live_and_incomplete_jobs_are_always_replayed(self):
        self.warm()
        self.receipt.unlink()
        self.log.write_bytes(self.log.read_bytes().rsplit(b"\n", 2)[0] + b"\n")
        with patch.object(records, "sha256", side_effect=AssertionError("live log hashed")):
            for _ in range(2):
                row, = self.equal_read(replays=1)
                self.assertEqual(row["lifecycle"], "unit_started")
            self.boot.return_value = "different"
            row, = self.equal_read(replays=1)
            self.assertEqual(row["lifecycle"], "stale")
        self.assertFalse(self.cache._entries)

    def test_receipt_without_final_event_still_reports_outcome_but_skips_reuse(self):
        self.warm()
        self.log.write_bytes(self.log.read_bytes().rsplit(b"\n", 2)[0] + b"\n")
        for _ in range(2):
            row, = self.equal_read(replays=1)
            self.assertEqual((row["lifecycle"], row["outcome"]), ("finished", "succeeded"))
            self.assertFalse(self.cache._entries)

    def test_read_run_default_listing_and_closeout_do_not_consult_cache(self):
        self.warm()
        with (patch.object(records, "sha256", side_effect=AssertionError("cache used")),
              patch.object(records, "_replay", wraps=records._replay) as replay):
            self.assertEqual(records.read_run(self.root, self.path.name), records.list_runs(self.root)[0])
            record = records.RunRecord.open(self.root, self.path.name)
            record.finish(json.loads(self.receipt.read_bytes()))
            self.assertEqual(replay.call_count, 3)

    def test_writer_closeout_warms_next_listing_without_changing_evidence_or_index(self):
        self.warm()
        record = records.RunRecord.create(self.root, {"job_id": "second", "requested_limits": LIMITS})
        for i in range(32):
            record.event("sample", {"sequence": i, "detail": "x" * 200})
        self.equal_read(replays=1)
        self.assertNotIn(record.job_id, self.cache._entries)
        record.event("finished", {"outcome": "succeeded"})
        record.finish({"outcome": "succeeded"})

        def contents():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        before = contents()
        self.assertIn(self.root / "index.sqlite3", before)
        self.equal_read(replays=1)
        self.equal_read(replays=0)
        self.assertEqual(contents(), before)

    def test_short_log_and_disabled_or_insufficient_budgets(self):
        for n, size in ((0, 1024), (3, 0), (3, 1)):
            self.cache = records.HistoryCache(max_entries=n, max_bytes=size)
            for _ in range(2):
                self.equal_read(replays=1)
            self.assertEqual(self.cache._bytes, 0)
        for value in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                records.HistoryCache(max_bytes=value)
        self.cache = records.HistoryCache()
        self.log.write_bytes(_line("sample", {"value": 0}) + _line("finished", {}))
        with patch.object(records, "sha256", side_effect=AssertionError("short log hashed")):
            self.equal_read(replays=1)
            self.equal_read(replays=1)
        self.assertFalse(self.cache._entries)

    def test_entry_and_byte_pressure_evict_shorter_logs_without_scan_churn(self):
        self.warm()
        weight = self.cache._bytes
        for kwargs in (dict(max_entries=1), dict(max_bytes=weight + 256)):
            with self.subTest(**kwargs):
                self.cache = records.HistoryCache(**kwargs)
                self.warm()
                longer = _closed(self.root, 2, 80)
                self.equal_read()
                self.assertEqual(list(self.cache._entries), [longer.name])
                self.assertLessEqual(self.cache._bytes, self.cache._max_bytes)
                self.equal_read(replays=1)  # one miss, one hit despite reading the full store
                longer.rename(self.root / (".removed-" + next(iter(kwargs))))
                self.equal_read()
                self.assertNotIn(longer.name, self.cache._entries)

    def test_offscreen_receipt_changes_invalidate_visible_job_on_warm_hit(self):
        visible = _closed(self.root, dashboard.MAX_JOBS + 1)
        for i in range(2, dashboard.MAX_JOBS + 1):
            _closed(self.root, i, 1)
        # An older, identical copy claims the same invocation, then its receipt diverges.
        self.log.write_bytes((visible / "events.jsonl").read_bytes())
        receipt = json.loads((visible / "receipt.json").read_bytes())
        receipt["job_id"] = self.path.name
        self.receipt.write_bytes(records._json(receipt))

        def first():
            rows = self.equal_read()
            self.assertEqual(len(rows), dashboard.MAX_JOBS + 1)
            _, _, jobs, _ = dashboard._controlled({"jobs": rows, "host": {}}, set())
            self.assertEqual(len(jobs), dashboard.MAX_JOBS)
            self.assertNotIn(self.path.name, [job["id"] for job in jobs])
            self.assertEqual(jobs[0]["id"], visible.name)
            return jobs[0]
        self.assertEqual(first()["outcome"], "succeeded")
        self.assertEqual(len(self.cache._entries), 2)
        receipt["last_cpu_stat"]["usage_usec"] += 1
        self.receipt.write_bytes(records._json(receipt))
        row = first()
        self.assertEqual(row["status"], "inconsistent")
        self.assertIsNone(row["outcome"])
        self.assertTrue(all(item is None for item in row["metrics"].values()))

    def test_warm_hit_still_waits_for_shared_job_lock(self):
        self.warm()
        attempted = Event()
        real_lock = fcntl.flock

        def signal(fd, mode):
            if mode == fcntl.LOCK_SH:
                attempted.set()
            return real_lock(fd, mode)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(fcntl, "flock", side_effect=signal):
            fd = os.open(self.path, os.O_DIRECTORY)
            try:
                real_lock(fd, fcntl.LOCK_EX)
                future = pool.submit(records.list_runs, self.root, cache=self.cache)
                self.assertTrue(attempted.wait(timeout=2))
                self.assertFalse(future.done())
                self.log.write_bytes(self.log.read_bytes().replace(b'"tasks_current":6', b'"tasks_current":7'))
            finally:
                os.close(fd)
            self.assertEqual(future.result(timeout=2)[0]["sample"]["tasks_current"], 7)


if __name__ == "__main__":
    unittest.main()
