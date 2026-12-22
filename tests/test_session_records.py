"""Disposable evidence only, with no process discovery or service management."""

from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from delta_resource import records, session_records as sr
from delta_resource.session_records import append_observation, render_summary, summarize


def _at(second):
    return f"2026-12-20T08:00:{second:02d}Z"


def _snapshot(second, *, previous=None, delta=None, ticks=100, instance="a", start=80,
              session="one", status="verified", flags=None, reasons=()):
    identity = {"pid": 42, "start_ticks": start, "cgroup_id": "e" * 64}
    row = {
        "session_key": "orca:" + session, "instance_key": instance * 64,
        "agent": "codex", "orca_session_id": session, "terminal_handle": "term_one",
        "terminal_incarnation_id": "incarnation", "execution_host_id": "local",
        "control_mode": "observe_only", "mapping_status": status,
        "mapping_source": "orca_pane_and_procfs",
        "root": {**identity, "uid": os.getuid(), "pid_namespace": 4026},
        "members": [{**identity, "cpu_ticks": ticks, "rss_bytes": 2048, "threads_count": 4}],
        "metrics": {
            "interval_start_monotonic_ns": previous * 10**9 if previous is not None else None,
            "interval_end_monotonic_ns": second * 10**9,
            "interval_seconds": second - previous if previous is not None else None,
            "cpu_percent_one_core": None, "cpu_percent_machine": None, "cpu_delta_seconds": delta,
            "process_count": 1, "threads_count": 4, "rss_bytes_sampled_sum": 2048,
            "gpu_memory_bytes": None,
        },
        "coverage": {"partial": False, "truncated": False, "overlap": False, "inclusive": True,
                     "membership_changed": False, "cpu_reset": False, "reasons": list(reasons),
                     **(flags or {})},
    }
    return {
        "schema": "delta-resource/session-observation-v1", "timestamp_utc": _at(second),
        "monotonic_ns": second * 10**9, "boot_id": "bootA", "sessions": [row],
        "coverage": {"partial": False, "truncated": False, "metadata_complete": True,
                     "census_complete": True, "overlap": False, "logical_cpus": 16,
                     "clock_ticks_per_second": 100}, "warnings": [],
    }


class SessionRecordsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / "private"

    def job(self, name, *, session="one", start=1, end=5, cpu=2_000_000, memory=100,
            invocation=None, path=None, outcome="succeeded", agent="codex", measured=None, **extra):
        initial = {"job_id": name, "host": {"boot_id": "bootA"},
                   "requested_limits": {"wall_seconds": 300, "aggregate": {"cpu_percent": 600}}}
        if session is not None:
            initial["session"] = {
                "schema": "delta-resource/session-v1", "identity_source": "user_declared",
                "session_id": session, "agent": agent, "assignment_id": "task", **extra,
            }
        record = records.RunRecord.create(self.state, initial)
        invocation = invocation or name
        path = path or f"/jobs/{invocation}.service"
        identity = {"unit": path.split("/")[-1], "invocation_id": invocation,
                    "cgroup_path": path, "cgroup_inode": 12, "aggregate_invocation_id": "shared"}
        measured = {"tasks_max": 12} if measured is None else measured
        record.event("unit_started", {**identity, "effective_limits": measured})
        if outcome:
            record.finish({
                **identity, "outcome": outcome, "started_at": _at(start), "finished_at": _at(end),
                "last_cpu_stat": {"usage_usec": cpu}, "last_cpu_stat_at": _at(end),
                "last_sample_at": _at(end), "verified_limits": measured,
                "peak_usage": {"memory_peak_bytes_kernel": memory, "memory_bytes_sampled": memory},
            })
        return record

    def observed(self):
        observed, = summarize(self.state)["observed_sessions"]
        return observed

    def test_absent_state_filter_and_nonmutating_read(self):
        summary = summarize(self.state, "../../other")
        self.assertIn("No matching history", render_summary(summary))
        self.assertFalse(self.state.exists())
        job = self.job("legacy", session=None)
        before = {p.name: p.read_bytes() for p in job.directory.iterdir()}
        append_observation(self.state, _snapshot(1))
        summary = summarize(self.state)
        self.assertEqual(summary["declared_sessions"], [])
        self.assertIsNone(summary["unassigned_jobs"][0]["session_key"])
        self.assertEqual(summarize(self.state, "/tmp/outside")["unassigned_jobs"], [])
        self.assertEqual({p.name: p.read_bytes() for p in job.directory.iterdir()}, before)
        self.assertEqual([job.job_id], [r["job_id"] for r in records.list_runs(self.state)])

    def test_attempts_union_peaks_variations_and_distinct_namespaces(self):
        self.job("a", start=1, end=5, cpu=1_250_000, memory=1024, orca_session_id="one")
        self.job("b", start=3, end=9, cpu=1_500_000, memory=512, agent="claude", outcome="failed")
        append_observation(self.state, _snapshot(1))
        append_observation(self.state, _snapshot(2, previous=1, ticks=150, delta=0.5))
        summary = summarize(self.state)
        declared, = summary["declared_sessions"]
        self.assertEqual(declared["session_key"], "declared:one")
        self.assertEqual(declared["attempts"], 2)
        self.assertEqual(declared["cpu_seconds"], 2.75)
        self.assertEqual(declared["summed_wall_seconds"], 10)
        self.assertEqual(declared["elapsed_union_seconds"], 8)
        self.assertEqual(declared["max_job_peaks"]["memory_peak_bytes_kernel"], 1024)
        self.assertEqual(declared["varying_fields"], ["agent"])
        self.assertIsNone(declared["remaining_budget_seconds"])
        self.assertEqual(declared["jobs"][0]["requested_wall_limit_seconds"], 300)
        self.assertEqual(summary["observed_sessions"][0]["cpu_seconds"], 0.5)
        self.assertNotIn("cpu_seconds", summary)
        self.assertEqual(summarize(self.state, "declared:one")["observed_sessions"], [])
        self.assertEqual(summarize(self.state, "orca:one")["declared_sessions"], [])
        self.assertIn("elapsed union seconds 8", render_summary(summary))
        json.dumps(summary, allow_nan=False)

    def test_same_invocation_counted_once_and_conflicting_duplicates_excluded_before_filter(self):
        self.job("first", invocation="same")
        self.job("copy", invocation="same")
        group, = summarize(self.state)["declared_sessions"]
        self.assertEqual(group["cpu_seconds"], 2)
        self.assertEqual(group["coverage"]["excluded"], {"duplicate_invocation": 1})
        self.job("contradiction", invocation="same", cpu=10)
        group, = summarize(self.state)["declared_sessions"]
        self.assertIsNone(group["cpu_seconds"])
        self.assertEqual(group["coverage"]["excluded"], {"conflicting_invocation": 3})
        self.job("other", invocation="same", session="two")
        group, = summarize(self.state, "declared:two")["declared_sessions"]
        self.assertIsNone(group["elapsed_union_seconds"])
        self.assertIsNone(group["jobs"][0]["outcome"])

    def test_nested_group_never_added_to_its_ancestor(self):
        self.job("outer")
        self.job("inner", path="/jobs/outer.service/inner.service", memory=999, cpu=100_000)
        group, = summarize(self.state)["declared_sessions"]
        self.assertEqual(group["cpu_seconds"], 2)
        self.assertEqual(group["max_job_peaks"]["memory_peak_bytes_kernel"], 100)
        self.assertEqual(group["coverage"]["excluded"], {"included_in_parent_cgroup": 1})

    def test_conflicting_limits_exclude_even_when_usage_agrees(self):
        self.job("first", invocation="same")
        path = self.job("copy", invocation="same").directory / "receipt.json"
        receipt = json.loads(path.read_bytes())
        receipt["verified_limits"]["tasks_max"] = 24
        path.chmod(0o600)
        path.write_text(json.dumps(receipt))
        group, = summarize(self.state)["declared_sessions"]
        self.assertIsNone(group["cpu_seconds"])
        self.assertEqual(group["coverage"]["excluded"], {"conflicting_invocation": 2})

    def test_overlapping_unit_claims_are_excluded_globally_before_filtering(self):
        self.job("a")
        self.job("b", path="/jobs/a.service", end=6)
        self.job("c", path="/jobs/a.service", session="two", start=5, end=8)
        self.job("d", path="/jobs/a.service", session="three", start=8, end=9)
        before = {item: item.read_bytes() for item in self.state.rglob("*") if item.is_file()}
        for key, affected in (("declared:one", 2), ("declared:two", 1)):
            group, = summarize(self.state, key)["declared_sessions"]
            self.assertEqual(group["coverage"]["excluded"], {"conflicting_cgroup_scope": affected})
            self.assertIsNone(group["cpu_seconds"])
            self.assertIsNone(group["elapsed_union_seconds"])
            for job in group["jobs"]:
                self.assertFalse(job["record_consistent"])
                self.assertIn("conflicting_cgroup_scope", job["record_issues"])
                self.assertIsNone(job["outcome"])
        group, = summarize(self.state, "declared:three")["declared_sessions"]
        self.assertEqual(group["cpu_seconds"], 2)
        self.assertEqual(before, {item: item.read_bytes() for item in self.state.rglob("*") if item.is_file()})

    def test_limit_evidence_conflicts_cover_job_aggregate_files_and_types(self):
        limits = {"tasks_max": 12, "cpu_percent": 100, "memory_max_bytes": 8192,
                  "memory_swap_max_bytes": 0, "nice": 1, "wall_seconds": 300,
                  "cgroup_files": {"pids.max": "12", "cpu.max": "100000 100000"},
                  "aggregate": {"tasks_max": 30, "cpu_percent": 600, "memory_max_bytes": 16384,
                                "memory_swap_max_bytes": 0, "cgroup_files": {"pids.max": "30"}}}
        self.job("good", measured=limits)
        cases = (("tasks_max", 888), ("memory_max_bytes", 10), ("memory_swap_max_bytes", 10),
                 ("cpu_percent", 50), ("wall_seconds", 10), ("nice", True),
                 ("cgroup_files", {"pids.max": "42"}), ("aggregate/tasks_max", 100),
                 ("aggregate/cpu_percent", 60), ("aggregate/memory_max_bytes", 10000),
                 ("aggregate/memory_swap_max_bytes", 1), ("aggregate/cgroup_files", {"pids.max": "50"}))
        for index, (field, value) in enumerate(cases):
            path = self.job("case" + str(index), measured=limits).directory / "receipt.json"
            data = json.loads(path.read_bytes())
            target = data["verified_limits"]
            if "/" in field:
                parent, field = field.split("/")
                target = target[parent]
            target[field] = value
            path.chmod(0o600)
            path.write_text(json.dumps(data))
        self.job("budget", measured={**limits, "aggregate": {"cpu_percent": 700}})
        self.job("raw", measured={**limits, "cgroup_files": {"cpu.max": "200000 100000"}})
        before = {p: p.read_bytes() for p in self.state.rglob("receipt.json")}
        group, = summarize(self.state)["declared_sessions"]
        self.assertEqual(group["cpu_seconds"], 2)
        self.assertEqual(group["coverage"]["excluded"], {"conflicting_limits": len(cases) + 2})
        for job in group["jobs"]:
            if job["job_id"] == "good":
                self.assertTrue(job["verified_limits_recorded"])
                continue
            self.assertFalse(job["record_consistent"])
            self.assertFalse(job["verified_limits_recorded"])
            self.assertIn("conflicting_limits", job["record_issues"])
            self.assertIsNone(job["outcome"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("receipt.json")})

    def test_launch_failure_and_no_receipt_cannot_imply_success(self):
        session = {"schema": "delta-resource/session-v1", "identity_source": "user_declared",
                   "session_id": "one"}
        record = records.RunRecord.create(self.state, {"job_id": "failed", "session": session})
        record.finish({"outcome": "launch_failed"})
        open_job = records.RunRecord.create(self.state, {"job_id": "open", "session": session})
        open_job.event("finished", {"outcome": "succeeded"})
        group, = summarize(self.state)["declared_sessions"]
        jobs = {j["job_id"]: j for j in group["jobs"]}
        self.assertEqual(jobs["failed"]["outcome"], "launch_failed")
        self.assertIsNone(jobs["open"]["outcome"])
        self.assertIsNone(group["cpu_seconds"])
        self.assertEqual(group["coverage"]["counted_invocations"], 0)

    def test_missing_partial_corrupt_and_inconsistent_job_evidence(self):
        self.job("invalid", session="../oops")
        self.job("open", outcome=None)
        self.job("partial", cpu=None, memory=None, start=9, end=8)
        corrupt = self.job("corrupt")
        mismatch = self.job("mismatch")
        for record in (corrupt, mismatch):
            path = record.directory / "receipt.json"
            receipt = json.loads(path.read_text())
            path.chmod(0o600)
            path.write_text("{" if record == corrupt else json.dumps({**receipt, "invocation_id": "other"}))
        summary = summarize(self.state)
        group, = summary["declared_sessions"]
        self.assertEqual(group["coverage"]["excluded"], {"no_receipt": 1, "inconsistent_record": 2})
        for key in ("cpu_seconds", "summed_wall_seconds", "elapsed_union_seconds"):
            self.assertIsNone(group[key])
        self.assertIsNone(group["max_job_peaks"]["memory_peak_bytes_kernel"])
        for job in group["jobs"]:
            if job["job_id"] != "partial":
                self.assertIsNone(job["outcome"])
        self.assertIn("invalid_registration", summary["unassigned_jobs"][0]["record_issues"])

    def test_text_shows_memory_in_mib_and_json_keeps_bytes(self):
        self.job("a", start=1, end=5, memory=300 * 1024**2, orca_session_id="one")
        append_observation(self.state, _snapshot(1))
        summary = summarize(self.state)
        declared, = summary["declared_sessions"]
        observed, = summary["observed_sessions"]
        self.assertEqual(declared["max_job_peaks"]["memory_peak_bytes_kernel"], 300 * 1024**2)
        before = json.dumps(summary)
        for sampled, shown in ((478609408, "456.4 MiB"), (0, "0.0 MiB"), (3 * 1024**3, "3072.0 MiB"), (None, "unknown")):
            observed["max_sampled_rss_bytes"] = sampled
            text = render_summary(summary)
            self.assertIn(f"  Peak sampled RSS {shown}  peak processes", text)
            self.assertIn("  Highest single-job kernel memory peak 300.0 MiB (jobs with peak 1)", text)
            self.assertNotIn("bytes", text)
        declared["max_job_peaks"]["memory_peak_bytes_kernel"] = None
        self.assertIn("kernel memory peak unknown (jobs", render_summary(summary))
        self.assertEqual(json.dumps(summarize(self.state)), before)

    def test_baseline_zero_gaps_duplicates_and_overlapping_intervals(self):
        append_observation(self.state, _snapshot(1))
        self.assertIsNone(self.observed()["cpu_seconds"])
        append_observation(self.state, _snapshot(2, previous=1, delta=0))
        self.assertEqual(self.observed()["cpu_seconds"], 0)
        for snapshot in (_snapshot(3, previous=1, ticks=200, delta=1),
                         _snapshot(4, ticks=300), _snapshot(5, previous=4, ticks=350, delta=0.5),
                         _snapshot(5, previous=4, ticks=350, delta=0.5)):
            append_observation(self.state, snapshot)
        group = self.observed()
        self.assertEqual(group["cpu_seconds"], 0.5)
        self.assertEqual(group["covered_interval_seconds"], 2)
        self.assertEqual(group["max_sampled_rss_bytes"], 2048)
        self.assertIsNone(group["gpu_memory_bytes"])
        c = group["coverage"]
        self.assertEqual(c["gap_seconds"], 2)
        self.assertEqual(c["duplicate_intervals"], 1)
        self.assertEqual(c["overlapping_intervals"], 1)

    def test_instance_change_missing_baseline_cpu_reset_churn_and_partial_data(self):
        for snapshot in (_snapshot(1), _snapshot(2, previous=1, delta=1, ticks=200, start=90, instance="b"),
                         _snapshot(3, previous=2, ticks=0, flags={"cpu_reset": True}),
                         _snapshot(4, previous=3, flags={"membership_changed": True}),
                         _snapshot(5, previous=4, delta=1, ticks=200,
                                   flags={"partial": True, "truncated": True}, reasons=["member_limit"])):
            append_observation(self.state, snapshot)
        group = self.observed()
        self.assertIsNone(group["cpu_seconds"])
        c = group["coverage"]
        self.assertTrue(c["identity_changed"])
        self.assertEqual(c["cpu_resets"], 1)
        self.assertEqual(c["membership_changes"], 1)
        self.assertEqual(c["truncated_samples"], 1)
        self.assertGreaterEqual(c["invalid_intervals"], 2)
        self.assertEqual(c["reasons"]["member_limit"], 1)

    def test_member_identity_changes_or_decreasing_counters_invalidate_deltas(self):
        append_observation(self.state, _snapshot(1))
        append_observation(self.state, _snapshot(2, previous=1, delta=1, ticks=0))
        changed = _snapshot(3, previous=2, delta=1, ticks=100)
        changed["sessions"][0]["members"][0]["start_ticks"] += 1
        append_observation(self.state, changed)
        group = self.observed()
        self.assertIsNone(group["cpu_seconds"])
        self.assertEqual(group["coverage"]["invalid_intervals"], 2)

    def test_agy_is_a_supported_agent(self):
        # Antigravity CLI (agy) is a built-in agent name from 0.9.0; its verified rows count.
        for second, previous, delta, ticks in ((10, None, None, 100), (12, 10, 0.5, 150)):
            snapshot = _snapshot(second, previous=previous, delta=delta, ticks=ticks)
            snapshot["sessions"][0]["agent"] = "agy"
            append_observation(self.state, snapshot)
        group, = summarize(self.state)["observed_sessions"]
        self.assertEqual(group["agents"], ["agy"])
        self.assertNotIn("unsupported_agent", group["coverage"]["reasons"])
        self.assertEqual((group["coverage"]["verified_samples"], group["cpu_seconds"]), (2, 0.5))

    def test_instance_digest_cannot_override_changed_binding(self):
        cases = (("terminal_handle", "term_changed"), ("agent", "claude"),
                 ("terminal_incarnation_id", "new_incarnation"), ("terminal_incarnation_id", None),
                 ("root/pid_namespace", 4030), ("root/start_ticks", 81), ("root/pid", 44),
                 ("root/cgroup_id", "b" * 64))
        for index, (field, value) in enumerate(cases):
            with self.subTest(field=field):
                root = self.base / str(index)
                append_observation(root, _snapshot(1))
                second = _snapshot(2, previous=1, delta=1, ticks=200)
                row = second["sessions"][0]
                if field.startswith("root/"):
                    name = field.split("/")[1]
                    row["root"][name] = value
                    if name != "pid_namespace":
                        row["members"][0][name] = value
                else:
                    row[field] = value
                append_observation(root, second)
                observed, = summarize(root, "orca:one")["observed_sessions"]
                self.assertIsNone(observed["cpu_seconds"])
                self.assertEqual(observed["coverage"]["instances"], 2)
                self.assertEqual(observed["coverage"]["invalid_intervals"], 1)
                self.assertIn("instance_key_conflict", observed["coverage"]["reasons"])

    def test_both_endpoints_require_explicit_trusted_coverage(self):
        for index in (0, 1):
            for field in ("metadata_complete", "census_complete", "truncated", "row/truncated", "row/inclusive"):
                for missing in (True, False):
                    with self.subTest(index=index, field=field, missing=missing):
                        with tempfile.TemporaryDirectory() as tmp:
                            pair = [_snapshot(1), _snapshot(2, previous=1, delta=1, ticks=200)]
                            row = pair[index]["sessions"][0] if field.startswith("row/") else pair[index]
                            name = field.split("/")[-1]
                            if missing:
                                del row["coverage"][name]
                            else:
                                row["coverage"][name] = not row["coverage"][name]
                            for sample in pair:
                                append_observation(Path(tmp), sample)
                            observed, = summarize(Path(tmp), "orca:one")["observed_sessions"]
                            self.assertIsNone(observed["cpu_seconds"])
                            self.assertEqual(observed["coverage"]["invalid_intervals"], 1)
                            self.assertTrue(observed["coverage"]["reasons"])

    def test_row_local_truncation_does_not_hide_another_complete_tree(self):
        for sample in (_snapshot(1), _snapshot(2, previous=1, delta=1, ticks=200)):
            sample["coverage"].update(partial=True, truncated=True)
            limited = _snapshot(1, session="limited", instance="b",
                                flags={"partial": True, "truncated": True},
                                reasons=["member_limit"])["sessions"][0]
            limited["terminal_handle"] = "term_limited"
            limited["root"]["pid"] = limited["members"][0]["pid"] = 99
            limited["metrics"] = dict.fromkeys(limited["metrics"])
            sample["sessions"].append(limited)
            append_observation(self.state, sample)
        limited, complete = summarize(self.state)["observed_sessions"]
        self.assertIsNone(limited["cpu_seconds"])
        self.assertIsNone(limited["max_sampled_rss_bytes"])
        self.assertEqual(limited["coverage"]["truncated_samples"], 2)
        self.assertEqual(complete["cpu_seconds"], 1)
        filtered, = summarize(self.state, "orca:one")["observed_sessions"]
        self.assertEqual(filtered, complete)

    def test_duplicate_json_keys_at_every_depth_preserve_bytes_and_other_rows(self):
        for index, token in enumerate((b'"boot_id":"bootA"', b'"mapping_status":"verified"',
                                       b'"pid":42', b'"cpu_ticks":200', b'"process_count":1',
                                       b'"truncated":false', b'"metadata_complete":true')):
            with self.subTest(token=token):
                root = self.base / str(index)
                append_observation(root, _snapshot(1))
                path = append_observation(root, _snapshot(2, previous=1, delta=1, ticks=200))
                first, second = path.read_bytes().splitlines(keepends=True)
                self.assertIn(token, second)
                bad = token.split(b":")[0] + b':"ambiguous",' + token
                corrupt = first + second.replace(token, bad, 1)
                path.write_bytes(corrupt)
                summary = summarize(root)
                self.assertEqual(summary["coverage"]["observation_log"]["malformed_lines"], 1)
                observed, = summary["observed_sessions"]
                self.assertIsNone(observed["cpu_seconds"])
                self.assertEqual(observed["coverage"]["samples"], 1)
                self.assertEqual(path.read_bytes(), corrupt)

    def test_contradictory_interval_and_cross_boot_delta_are_excluded(self):
        append_observation(self.state, _snapshot(1))
        for delta in (1, 2):
            append_observation(self.state, _snapshot(2, previous=1, delta=delta, ticks=200))
        changed = _snapshot(3, previous=2, delta=1, ticks=300)
        changed["boot_id"] = "bootB"
        append_observation(self.state, changed)
        c = self.observed()["coverage"]
        self.assertEqual(c["conflicting_intervals"], 1)
        self.assertEqual(c["invalid_intervals"], 1)
        self.assertEqual(c["measured_intervals"], 0)

    def test_unverified_and_nested_scopes_have_no_combined_total(self):
        snap = _snapshot(1, flags={"overlap": True}, reasons=["nested_overlap"])
        for status in ("remote", "ambiguous", "unavailable", "unmapped", "stale"):
            row = _snapshot(1, session=status, status=status)["sessions"][0]
            snap["sessions"].append(row)
        snap["coverage"].update(partial=True, truncated=True)
        append_observation(self.state, snap)
        summary = summarize(self.state)
        self.assertEqual(summary["coverage"]["observation_log"]["truncated_snapshots"], 1)
        self.assertEqual(len(summary["observed_sessions"]), 6)
        for group in summary["observed_sessions"]:
            if group["session_key"] == "orca:one":
                self.assertTrue(group["coverage"]["overlap"])
            else:
                self.assertIsNone(group["cpu_seconds"])
                self.assertIsNone(group["max_sampled_rss_bytes"])
                self.assertEqual(group["instance_keys"], [])
        self.assertNotIn("cpu_seconds", summary)

    def test_terminal_fallback_and_ephemeral_indexes_never_identify_a_conversation(self):
        for second in (1, 2):
            snapshot = _snapshot(second)
            row = snapshot["sessions"][0]
            row.update(session_key="terminal:term_one", orca_session_id=None,
                       mapping_source="orca_terminal_and_procfs")
            snapshot["sessions"].append({**row, "session_key": "unmapped:1", "terminal_handle": None,
                                         "mapping_status": "unmapped", "mapping_source": "orca_metadata"})
            append_observation(self.state, snapshot)
        terminal, first, second = summarize(self.state)["observed_sessions"]
        self.assertEqual(terminal["identity_scope"], "terminal")
        self.assertEqual(terminal["coverage"]["samples"], 2)
        self.assertNotEqual(first["first_sample_utc"], second["first_sample_utc"])
        for item in (first, second):
            self.assertEqual(item["identity_scope"], "snapshot_placeholder")
            self.assertEqual(item["coverage"]["samples"], 1)
            self.assertEqual(item["instance_keys"], [])
            self.assertIsNone(item["max_sampled_processes"])

    def test_inconsistent_member_totals_and_missing_mapping_are_visible_as_unknowns(self):
        snapshot = _snapshot(1)
        snapshot["sessions"][0]["metrics"].update(rss_bytes_sampled_sum=8192, threads_count=100)
        append_observation(self.state, snapshot)
        append_observation(self.state, _snapshot(3, status="stale"))
        observed = self.observed()
        self.assertEqual(observed["coverage"]["gap_seconds"], 2)
        self.assertEqual(observed["coverage"]["samples_without_cpu"], 2)
        self.assertIsNone(observed["max_sampled_rss_bytes"])
        self.assertIsNone(observed["max_sampled_threads"])
        self.assertEqual(observed["coverage"]["reasons"]["invalid_rss_bytes_sampled_sum"], 1)

    def test_private_allowlist_drops_previews_arguments_environment_and_free_text(self):
        secret = "synthetic-canary"
        snap = _snapshot(1, reasons=["gpu_unattributed", secret])
        row = snap["sessions"][0]
        for item in (snap, snap["coverage"], row, row["coverage"], row["metrics"],
                     row["root"], row["members"][0]):
            item.update(preview=secret, env={"key": secret}, argv=[secret], lastMessage=secret)
        row["metrics"]["gpu_memory_bytes"] = 1234
        snap["warnings"] = [secret]
        path = append_observation(self.state, snap)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for p in (path.parent, self.state):
            self.assertEqual(p.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(secret, path.read_text())
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["warning_count"], 1)
        self.assertEqual(saved["sessions"][0]["members"][0]["cpu_ticks"], 100)
        self.assertIsNone(saved["sessions"][0]["metrics"]["gpu_memory_bytes"])
        self.assertNotIn(secret, json.dumps(summarize(self.state)))
        self.assertEqual(snap["warnings"], [secret])

    def test_reject_malformed_snapshots_and_path_like_keys_without_creating_log(self):
        for field, value in (("session_key", "orca:../../escape"), ("session_key", "terminal:term_other"),
                             ("terminal_handle", None), ("control_mode", "controlled"),
                             ("mapping_source", "unverified"), ("instance_key", "bad")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                snap = _snapshot(1)
                snap["sessions"][0][field] = value
                append_observation(self.state, snap)
        for delta in (float("inf"), float("nan"), -1, False, "0"):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                append_observation(self.state, _snapshot(1, delta=delta))
        with self.assertRaises(ValueError):
            append_observation(self.state, {**_snapshot(1), "sessions": [{}] * 65})
        with self.assertRaises(ValueError):
            append_observation(self.state, {**_snapshot(1), "timestamp_utc": "invalid"})
        self.assertFalse(self.state.exists())

    def test_concurrent_writers_publish_whole_distinct_observations(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            paths = list(pool.map(lambda n: append_observation(self.state, _snapshot(n)), range(1, 23)))
        self.assertEqual(len(set(paths)), 1)
        data = [json.loads(line) for line in paths[0].read_bytes().splitlines()]
        self.assertEqual(sorted(r["monotonic_ns"] for r in data), [n * 10**9 for n in range(1, 23)])
        self.assertEqual(self.observed()["coverage"]["samples"], 22)

    @patch.object(records, "_boot_id", new=lambda: "bootA")
    def test_observation_lock_does_not_block_job_lookup_append_or_list(self):
        job = self.job("active", outcome=None)
        path = append_observation(self.state, _snapshot(1))
        with ThreadPoolExecutor(max_workers=1) as pool, path.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            row = pool.submit(records.read_run, self.state, job.job_id).result(timeout=2)
            self.assertEqual(row["lifecycle"], "unit_started")
            pool.submit(job.event, "stop_requested", {"source": "stop"}).result(timeout=2)
            listed = pool.submit(records.list_runs, self.state).result(timeout=2)
            self.assertEqual(listed[0]["lifecycle"], "stop_requested")

    def test_total_and_single_snapshot_caps_are_explicit_and_bounded(self):
        with patch.object(sr, "MAX_SNAPSHOT_BYTES", 100), self.assertRaisesRegex(ValueError, "snapshot"):
            append_observation(self.state, _snapshot(1))
        path = append_observation(self.state, _snapshot(1))
        size = path.stat().st_size + len(sr._FULL)
        with patch.object(sr, "MAX_LOG_BYTES", size):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "log full"):
                    append_observation(self.state, _snapshot(2))
            self.assertEqual(path.stat().st_size, size)
            coverage = summarize(self.state)["coverage"]["observation_log"]
            self.assertTrue(coverage["log_full"])
            self.assertEqual(coverage["snapshots"], 1)
            self.assertEqual(coverage["malformed_lines"], 0)

    def test_corruption_and_interruption_preserve_valid_lines(self):
        path = append_observation(self.state, _snapshot(1))
        with path.open("ab") as stream:
            stream.write(b'{"partial":true}\nnot json\n\xff\n')
        append_observation(self.state, _snapshot(2, previous=1, delta=1, ticks=200))
        with path.open("ab") as stream:
            stream.write(b'{"schema":')
        before = path.read_bytes()
        summary = summarize(self.state)
        self.assertEqual(summary["coverage"]["observation_log"]["malformed_lines"], 4)
        self.assertEqual(summary["observed_sessions"][0]["cpu_seconds"], 1)
        with self.assertRaisesRegex(ValueError, "interrupted"):
            append_observation(self.state, _snapshot(3))
        self.assertEqual(path.read_bytes(), before)

    def test_failed_writes_do_not_damage_existing_observations(self):
        path = append_observation(self.state, _snapshot(1))
        before = path.read_bytes()
        write = os.write
        for name, effect in (("write", OSError(errno.ENOSPC, "full")),
                             ("write", lambda fd, data: write(fd, data[:7])),
                             ("fsync", OSError(errno.EIO, "failed to sync directory")),
                             ("fsync", [None, OSError(errno.EIO, "failed to sync file")])):
            with self.subTest(operation=name), patch.object(os, name, side_effect=effect):
                with self.assertRaises(OSError):
                    append_observation(self.state, _snapshot(2))
                self.assertEqual(path.read_bytes(), before)
        append_observation(self.state, _snapshot(3))
        self.assertEqual(self.observed()["coverage"]["samples"], 2)

    def test_directory_replaced_while_waiting_is_refused(self):
        path = append_observation(self.state, _snapshot(1))
        before = path.read_bytes()
        archived = self.base / "archived"
        flock = fcntl.flock

        def swap(fd, mode):
            path.parent.rename(archived)
            path.parent.mkdir(mode=0o700)
            path.touch(mode=0o600)
            flock(fd, mode)

        with patch.object(fcntl, "flock", side_effect=swap), self.assertRaisesRegex(ValueError, "replaced"):
            append_observation(self.state, _snapshot(2))
        self.assertEqual((archived / path.name).read_bytes(), before)
        self.assertEqual(path.read_bytes(), b"")

    def test_symlinks_hardlinks_and_foreign_permissions_refused(self):
        outside = self.base / "outside"
        outside.mkdir(mode=0o700)
        self.state.symlink_to(outside)
        with self.assertRaises(OSError):
            append_observation(self.state / "child", _snapshot(1))
        self.state.unlink()
        self.state.mkdir(mode=0o700)
        folder = self.state / sr._FOLDER
        folder.symlink_to(outside)
        with self.assertRaises(OSError):
            append_observation(self.state, _snapshot(1))
        self.assertEqual(list(outside.iterdir()), [])
        folder.unlink()
        folder.mkdir(mode=0o700)
        target = outside / "target"
        target.write_text("protected\n")
        target.chmod(0o600)
        path = folder / sr._LOG
        for link in (path.symlink_to, path.hardlink_to):
            link(target)
            with self.assertRaises((OSError, ValueError)):
                append_observation(self.state, _snapshot(1))
            with self.assertRaises((OSError, ValueError)):
                summarize(self.state)
            path.unlink()
            self.assertEqual(target.read_text(), "protected\n")
        path.touch(mode=0o600)
        for victim in (self.state, folder, path):
            old = victim.stat().st_mode & 0o777
            victim.chmod(0o755)
            with self.assertRaises(PermissionError):
                append_observation(self.state, _snapshot(1))
            victim.chmod(old)


if __name__ == "__main__":
    unittest.main()
