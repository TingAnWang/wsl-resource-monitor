"""Session records of 0.9.0: local session rows, and compatibility with 0.8.0 in both directions.

The 0.8.0 recorder is the file delta_resource/session_records.py of commit 3d3ddfa (0.8.0 as
published), kept below compressed and checked by its SHA-256, so these tests run the code that
wrote and read 0.8.0 records, also from a release bundle without the repository's history.
Disposable state directories only; no process discovery.
"""

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zlib

from wsl_resource import session_records as sr

try:
    from .test_session_records import _at, _snapshot as orca_snapshot
except ImportError:
    from test_session_records import _at, _snapshot as orca_snapshot

RECORDER_0_8_0_SHA256 = "f92dbabdee955adbadf4e4e7c5d929424fce7068249786920eee0ca36cbc410e"
SID_A = "f49729d1-0a3c-4d1e-9b2a-7c5e8d9f0a1b"
SID_B = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
TREE = "tree:claude:" + "0123456789abcdef" * 2
LOCAL_PREFIXES = ("claude:", "codex:", "tree:")


def recorder_080():
    """The 0.8.0 module, executed from its exact source as wsl_resource._session_records_080
    (its relative imports resolve to this package's records and session_identity, which 0.9.0
    has not changed)."""
    source = zlib.decompress(base64.b64decode("".join(RECORDER_0_8_0)))
    if hashlib.sha256(source).hexdigest() != RECORDER_0_8_0_SHA256:
        raise AssertionError("the frozen 0.8.0 recorder changed")
    name = "wsl_resource._session_records_080"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_loader(name, loader=None)
        module = importlib.util.module_from_spec(spec)
        module.__package__ = "wsl_resource"
        exec(compile(source, "session_records@3d3ddfa.py", "exec"), module.__dict__)
        sys.modules[name] = module
    return module


def local(key, end, *, start=None, rate=None, status=None, agent="claude", pid=4242, ticks=9000,
          instance="c", terminal="pts/3", measured=True, missing_cpu=0, reasons=(), count=None):
    """A local session row as session_monitor.local_row writes it. end and start in seconds."""
    prefix = key.partition(":")[0]
    if status is None:
        status = "unmapped" if prefix == "tree" else "verified"
    source = "process_tree" if status == "unmapped" else "agent_file"
    evidence = {"process_tree": "process_tree"}.get(source) or (
        "claude_session_file" if agent == "claude" else "codex_rollout_descriptor")
    metrics = dict.fromkeys(("cpu_percent_one_core", "cpu_percent_machine", "rss_bytes_sampled_sum",
                             "threads_count", "process_count"))
    if measured:
        metrics.update(cpu_percent_one_core=rate, cpu_percent_machine=None if rate is None else rate / 4,
                       rss_bytes_sampled_sum=4096, threads_count=12, process_count=3)
    metrics.update(interval_start_monotonic_ns=None if start is None else start * 10**9,
                   interval_end_monotonic_ns=end * 10**9,
                   interval_seconds=None if start is None else float(end - start))
    return {
        "session_key": key, "instance_key": instance * 64, "agent": agent, "source": source,
        "evidence": evidence, "mapping_status": status, "control_mode": "observe_only",
        "root": {"pid": pid, "start_ticks": ticks}, "terminal": terminal, "age_seconds": 61.5,
        "nested_agents": 0, "sessions_count": count, "reasons": list(reasons), "measured": measured,
        "metrics": metrics,
        "missing": {"cpu_percent_one_core": missing_cpu, "rss_bytes": 0, "threads_count": 0} if measured else None,
    }


def discovery(rows, *, orca="working", census=None, previous=None, roots=None):
    counts = {"orca": 0, "claude": 0, "codex": 0, "process_tree": 0}
    for row in rows:
        counts["claude" if row["source"] == "agent_file" else "process_tree"] += 1
    return {
        "status": "ok", "rows": len(rows), "labels": [], "reasons": [], "notes": ["Orca is not installed."],
        "coverage": [], "roots": roots or {name: 0 for name in sr._ROOT_COUNTS},
        "sources": {"orca": {"enabled": orca != "disabled", "state": orca, "rows": counts["orca"]},
                    "claude": {"enabled": True, "state": "working", "rows": counts["claude"]},
                    "codex": {"enabled": False, "state": "disabled", "rows": 0},
                    "process_tree": {"enabled": True, "state": "working", "rows": counts["process_tree"]}},
        "census_monotonic_ns": census, "interval_start_monotonic_ns": previous,
    }


def merged(second, rows, base=None, **options):
    """A 0.9.0 snapshot: the Orca part (an Orca snapshot, or the empty one of an absent Orca)
    with local_sessions and session_discovery."""
    if base is None:
        base = {"schema": "delta-resource/session-observation-v1", "timestamp_utc": _at(second),
                "monotonic_ns": second * 10**9, "boot_id": "bootA", "sessions": [],
                "coverage": {"partial": False, "truncated": False, "metadata_complete": False,
                             "census_complete": False, "overlap": False, "logical_cpus": 16,
                             "clock_ticks_per_second": 100}, "warnings": []}
        options.setdefault("orca", "absent")
    return {**base, "local_sessions": list(rows), "session_discovery": discovery(rows, **options)}


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / "private"

    def store(self, name):
        return self.base / name

    def lines(self, state, name="observations.jsonl"):
        return (state / ".session-observations" / name).read_bytes().splitlines(keepends=True)


class Compatibility(Store):
    """0.9.0 reads every 0.8.0 record; 0.8.0 never misreads a 0.9.0 record."""

    def orca_frames(self):
        # Two Orca sessions over three snapshots: a measured interval, a terminal fallback and an
        # unmapped placeholder, as 0.8.0 recorded them.
        frames = [orca_snapshot(10), orca_snapshot(12, previous=10, delta=0.5, ticks=150),
                  orca_snapshot(14, previous=12, delta=0.25, ticks=175)]
        terminal = json.loads(json.dumps(frames[1]["sessions"][0]))
        terminal.update(session_key="terminal:term_two", orca_session_id=None, terminal_handle="term_two",
                        mapping_status="unmapped", mapping_source="orca_metadata", instance_key=None,
                        root=None, members=[])
        unmapped = {**terminal, "session_key": "unmapped:1", "terminal_handle": None}
        frames[1]["sessions"] += [terminal, unmapped]
        return frames

    def test_records_of_080_are_read_by_090(self):
        old = recorder_080()
        state = self.store("written-by-080")
        for frame in self.orca_frames():
            old.append_observation(state, frame)
        log = state / ".session-observations" / "observations.jsonl"
        with log.open("ab") as stream:
            stream.write(b'{"schema":"delta-resource/session-observation-v1"}\n')  # malformed
        expected = old.summarize(state)
        current = sr.summarize(state)
        self.assertEqual(len(current["observed_sessions"]), 3)
        for before, after in zip(expected["observed_sessions"], current["observed_sessions"], strict=True):
            self.assertEqual(after.pop("sources"), ["orca"])  # the one additive field
            self.assertEqual(after, before)
        self.assertEqual(current["coverage"]["observation_log"], expected["coverage"]["observation_log"])
        self.assertEqual(current["coverage"]["observation_log"]["malformed_lines"], 1)
        group = next(g for g in current["observed_sessions"] if g["session_key"] == "orca:one")
        self.assertEqual((group["cpu_seconds"], group["coverage"]["measured_intervals"]), (0.75, 2))
        for key in ("orca:one", "terminal:term_two"):
            self.assertEqual(sr.summarize(state, key)["observed_sessions"][0]["session_key"], key)
        # 0.9.0 keeps appending to a log that 0.8.0 wrote, and both read the whole of it.
        sr.append_observation(state, merged(16, [local("claude:" + SID_A, 16)], base=orca_snapshot(16)))
        self.assertEqual(old.summarize(state)["coverage"]["observation_log"]["snapshots"], 4)
        self.assertIn("claude:" + SID_A, [g["session_key"] for g in sr.summarize(state)["observed_sessions"]])

    def test_records_of_090_are_never_misread_by_080(self):
        old = recorder_080()
        frames = self.orca_frames()
        reference, current = self.store("orca-by-080"), self.store("merged-by-090")
        local_rows = [
            [local("claude:" + SID_A, 10, rate=None), local(TREE, 10, pid=5000, ticks=9100, instance="d")],
            [local("claude:" + SID_A, 12, start=10, rate=50.0), local(TREE, 12, start=10, rate=5.0, pid=5000,
                                                                     ticks=9100, instance="d")],
            [local("claude:" + SID_A, 14, start=12, rate=25.0, missing_cpu=1)],
        ]
        for frame, rows in zip(frames, local_rows):
            old.append_observation(reference, frame)
            sr.append_observation(current, merged(0, rows, base=frame))
        # Orca absent: the empty Orca part with local rows only.
        sr.append_observation(current, merged(16, [local("claude:" + SID_A, 16, start=14, rate=10.0)]))
        written = self.lines(current)
        self.assertEqual(len(written), 4)
        # Line by line, 0.8.0 replays each 0.9.0 snapshot as the Orca snapshot alone.
        for line, original in zip(written, self.lines(reference)):
            data = json.loads(line)
            self.assertEqual(data["schema"], "delta-resource/session-observation-v1")
            self.assertTrue(data["local_sessions"])
            self.assertEqual(old._snapshot(data, replay=True), old._snapshot(json.loads(original), replay=True))
        absent = old._snapshot(json.loads(written[3]), replay=True)
        self.assertEqual((absent["sessions"], absent["warning_count"]), ([], 0))
        self.assertFalse(absent["coverage"]["partial"])
        # The 0.8.0 report: the Orca history exactly as from 0.8.0's own records, no local key,
        # nothing malformed, and the snapshot without Orca counted as an empty, healthy one.
        before, after = old.summarize(reference), old.summarize(current)
        self.assertEqual(after["observed_sessions"], before["observed_sessions"])
        self.assertFalse([g for g in after["observed_sessions"] if g["session_key"].startswith(LOCAL_PREFIXES)])
        log = after["coverage"]["observation_log"]
        self.assertEqual((log["snapshots"], log["malformed_lines"], log["warnings"], log["partial_snapshots"]),
                         (4, 0, 0, 0))
        self.assertEqual(before["coverage"]["observation_log"]["snapshots"], 3)
        # And 0.9.0 reads both the Orca history and the local sessions of the same file.
        keys = [g["session_key"] for g in sr.summarize(current)["observed_sessions"]]
        self.assertEqual(keys, sorted(["claude:" + SID_A, "orca:one", "terminal:term_two", "unmapped:1", TREE]))

    def test_frozen_recorder_is_the_published_one(self):
        recorder_080()  # raises when the SHA-256 differs
        for name in ("append_observation", "summarize", "_snapshot"):
            self.assertTrue(callable(getattr(recorder_080(), name)))


class LocalHistory(Store):
    """Local session keys in the report: their source, roots, intervals and lower-bound CPU."""

    def record(self, *snapshots, state=None):
        for snapshot in snapshots:
            sr.append_observation(state or self.state, snapshot)
        return state or self.state

    def group(self, key, state=None):
        summary = sr.summarize(state or self.state, key)
        group, = summary["observed_sessions"]
        return group

    def test_cpu_counts_intervals_with_both_ends_recorded(self):
        key = "claude:" + SID_A
        self.record(*(merged(s, [local(key, s, start=s - 2, rate=50.0)]) for s in (10, 12, 14, 16)))
        group = self.group(key)
        self.assertEqual((group["identity_scope"], group["sources"], group["evidence"], group["agents"]),
                         ("claude_session", ["agent_file"], ["claude_session_file"], ["claude"]))
        self.assertEqual((group["roots"], group["terminals"]), ([{"pid": 4242, "start_ticks": 9000}], ["pts/3"]))
        # The first interval starts before the key was recorded: not counted.
        self.assertEqual(group["cpu_seconds"], 3.0)
        self.assertTrue(group["cpu_seconds_lower_bound"])
        c = group["coverage"]
        self.assertEqual((c["measured_intervals"], c["unpaired_intervals"], c["gaps"], c["gap_seconds"]),
                         (3, 1, 0, 0.0))
        self.assertEqual((group["covered_interval_seconds"], c["samples"], c["verified_samples"],
                          c["measured_samples"], c["instances"]), (6.0, 4, 4, 4, 1))
        self.assertEqual((group["max_sampled_rss_bytes"], group["max_sampled_processes"],
                          group["max_sampled_threads"]), (4096, 3, 12))
        text = sr.render_summary(sr.summarize(self.state))
        self.assertIn(f"{key}  claude_session  source agent_file (claude_session_file)  instances 1", text)
        self.assertIn("root PIDs 4242  terminals pts/3", text)
        self.assertIn("CPU seconds 3.0 (lower bound)", text)
        self.assertIn("  Peak sampled RSS 0.0 MiB  peak processes 3  peak threads 12", text)

    def test_missing_sample_unmeasured_rows_and_pending_members(self):
        key = "claude:" + SID_A
        self.record(merged(10, [local(key, 10)]), merged(12, [local(key, 12, start=10, rate=50.0, missing_cpu=1)]),
                    merged(14, [local(key, 14, start=12, measured=False)]),
                    merged(18, [local(key, 18, start=16, rate=50.0)]))  # the sample at 16 is missing
        group = self.group(key)
        c = group["coverage"]
        self.assertEqual(group["cpu_seconds"], 1.0)
        self.assertEqual((c["measured_intervals"], c["intervals_with_unmeasured_members"], c["unpaired_intervals"],
                          c["samples_without_cpu"], c["measured_samples"]), (1, 1, 1, 2, 3))
        self.assertEqual((c["gaps"], c["gap_seconds"]), (1, 6.0))

    def test_a_new_session_id_or_a_new_key_is_a_new_session(self):
        # /clear: the same process, a new session ID. A tree-only row that later gains its ID.
        first, second = "claude:" + SID_A, "claude:" + SID_B
        self.record(merged(10, [local(TREE, 10, reasons=["agent_file_settling"], instance="f")]),
                    merged(12, [local(first, 12, start=10, rate=40.0)]),
                    merged(14, [local(first, 14, start=12, rate=40.0)]),
                    merged(16, [local(second, 16, start=14, rate=40.0, instance="e")]),
                    merged(18, [local(second, 18, start=16, rate=40.0, instance="e")]))
        summary = sr.summarize(self.state)
        groups = {g["session_key"]: g for g in summary["observed_sessions"]}
        self.assertEqual(set(groups), {TREE, first, second})
        for group in groups.values():
            self.assertEqual(group["roots"], [{"pid": 4242, "start_ticks": 9000}])
            self.assertEqual(group["coverage"]["instances"], 1)
        self.assertEqual(groups[TREE]["identity_scope"], "process_tree")
        self.assertEqual(groups[TREE]["sources"], ["process_tree"])
        self.assertEqual(groups[TREE]["coverage"]["reasons"], {"agent_file_settling": 1})
        # Each key counts only its own intervals; the switch-over interval belongs to neither.
        self.assertEqual((groups[first]["cpu_seconds"], groups[second]["cpu_seconds"]), (0.8, 0.8))
        text = sr.render_summary(sr.summarize(self.state, second))
        self.assertIn("CPU seconds 0.8 (lower bound)  measured intervals 1  covered seconds 2.0", text)
        self.assertEqual(groups[second]["coverage"]["unpaired_intervals"], 1)

    def test_a_second_recorder_is_never_counted_twice(self):
        key = "codex:" + SID_A
        rows = lambda s, start: [local(key, s, start=start, rate=100.0, agent="codex")]  # noqa: E731
        self.record(*(merged(s, rows(s, s - 2)) for s in (10, 12, 14)))
        self.record(*(merged(s, rows(s, s - 2)) for s in (11, 13)))  # another monitor, half a tick later
        group = self.group(key)
        self.assertEqual((group["identity_scope"], group["evidence"]), ("codex_thread", ["codex_rollout_descriptor"]))
        self.assertEqual(group["cpu_seconds"], 4.0)
        self.assertEqual(group["coverage"]["overlapping_intervals"], 1)

    def test_ambiguous_and_tree_rows_keep_their_reasons_and_counts(self):
        tree = "tree:codex:" + "ab" * 16
        self.record(merged(10, [local(tree, 10, status="ambiguous", agent="codex", reasons=["multiple_sessions"],
                                      count=3, instance="a")]),
                    merged(12, [local(tree, 12, start=10, rate=20.0, agent="codex")]))
        group = self.group(tree)
        self.assertEqual(group["sources"], ["agent_file", "process_tree"])
        self.assertEqual(group["coverage"]["mapping_statuses"], {"ambiguous": 1, "unmapped": 1})
        self.assertEqual(group["coverage"]["reasons"], {"multiple_sessions": 1})
        # The source changed, so the instance key changed: no interval spans the two.
        self.assertEqual((group["cpu_seconds"], group["coverage"]["instances"]), (None, 2))
        self.assertEqual(group["coverage"]["unpaired_intervals"], 1)

    def test_writer_refuses_rows_it_never_produces(self):
        good = local("claude:" + SID_A, 12, start=10, rate=1.0)
        bad = [
            {**good, "session_key": "claude:not-a-uuid"},
            {**good, "session_key": "tree:claude:short"},
            {**good, "agent": "codex"},
            {**good, "session_key": TREE},  # verified with a tree key
            {**good, "mapping_status": "unmapped"},
            {**good, "evidence": "process_tree"},
            {**good, "source": "orca"},
            {**good, "agent": "bash"},
            {**good, "terminal": "/dev/pts/3"},
            {**good, "root": {"pid": 0, "start_ticks": 1}},
            {**good, "metrics": {**good["metrics"], "interval_seconds": 5.0}},
            {**good, "metrics": {**good["metrics"], "cpu_percent_one_core": float("nan")}},
            {**good, "measured": False},
            {**good, "missing": None},
            {**good, "sessions_count": 2},
            {**good, "control_mode": "control"},
            {**good, "labels": {"directory": "project"}},
            {**good, "instance_key": None},
            # Found by mutation testing (review): each is accepted when one condition is dropped.
            {**good, "agent": "codex", "evidence": "codex_rollout_descriptor"},  # a codex row under claude:
            {**local(TREE, 12, start=10, rate=1.0), "agent": "gemini"},  # tree:claude: with another agent
            {**good, "metrics": {**good["metrics"], "process_count": 0}},  # measured without a process
        ]
        for row in bad:
            with self.subTest(row={k: v for k, v in row.items() if good.get(k) != v}):
                with self.assertRaises(ValueError):
                    sr.append_observation(self.state, merged(12, [row]))
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, merged(12, [good, good]))  # one key, two rows
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, {**merged(12, [good]), "session_discovery": None})
        snapshot = merged(12, [good])
        snapshot["session_discovery"]["labels"] = ["directory"]
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, snapshot)
        # The root counts are a closed set: a count this recorder does not know is refused, not dropped.
        for change in ({"some_future_count": 0}, None):
            snapshot = merged(12, [good])
            roots = snapshot["session_discovery"]["roots"]
            roots.update(change) if change else roots.pop("held")
            with self.subTest(roots=change), self.assertRaises(ValueError):
                sr.append_observation(self.state, snapshot)
        # session_discovery without local_sessions is not an Orca-only snapshot.
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, {k: v for k, v in merged(12, [good]).items() if k != "local_sessions"})
        self.assertFalse(self.state.exists())

    def test_codes_the_recorder_does_not_know_are_not_saved(self):
        # Saved rows keep fixed reason codes only: a code from elsewhere is left out, not refused.
        key = "claude:" + SID_A
        snapshot = merged(10, [local(key, 10, reasons=["agent_file_settling", "some_future_code"])])
        snapshot["session_discovery"]["reasons"] = ["census_incomplete", "some_future_code"]
        self.record(snapshot)
        data = json.loads(self.lines(self.state)[0])
        self.assertEqual(data["local_sessions"][0]["reasons"], ["agent_file_settling"])
        self.assertEqual(data["session_discovery"]["reasons"], ["census_incomplete"])
        self.assertEqual(self.group(key)["coverage"]["reasons"], {"agent_file_settling": 1})

    def test_gaps_duplicates_conflicts_and_many_roots(self):
        key = "claude:" + SID_A
        # Recorded at 10, 12, 16 and 18: the interval ending at 16 starts at an unrecorded 14.
        self.record(merged(10, [local(key, 10)]), merged(12, [local(key, 12, start=10, rate=50.0)]),
                    merged(16, [local(key, 16, start=14, rate=50.0)]), merged(18, [local(key, 18, start=16, rate=50.0)]))
        c = self.group(key)["coverage"]
        self.assertEqual((c["measured_intervals"], c["unpaired_intervals"], c["gaps"], c["gap_seconds"]), (2, 1, 1, 4.0))
        # The same line twice (one interval, one rate) is a duplicate, counted once.
        state = self.store("duplicate")
        line = merged(12, [local(key, 12, start=10, rate=50.0)])
        self.record(merged(10, [local(key, 10)]), line, line, state=state)
        group = self.group(key, state)
        self.assertEqual((group["cpu_seconds"], group["coverage"]["duplicate_intervals"]), (1.0, 1))
        # Two rates for one interval of one instance contradict each other: neither counts.
        state = self.store("conflict")
        self.record(merged(10, [local(key, 10)]), line, merged(12, [local(key, 12, start=10, rate=25.0)]), state=state)
        group = self.group(key, state)
        self.assertEqual((group["cpu_seconds"], group["coverage"]["conflicting_intervals"]), (None, 1))
        # More than eight root processes under one key: eight are listed, the text counts the rest.
        state = self.store("roots")
        self.record(*(merged(10 + n, [local(key, 10 + n, pid=100 + n, instance="0123456789"[n])]) for n in range(10)),
                    state=state)
        group = self.group(key, state)
        self.assertEqual((len(group["roots"]), group["coverage"]["root_processes"]), (8, 10))
        self.assertIn("root PIDs 100, 101, 102, 103, 104, 105, 106, 107 and 2 more",
                      sr.render_summary(sr.summarize(state)))

    def test_reader_skips_a_line_with_an_invalid_local_row(self):
        key = "claude:" + SID_A
        self.record(merged(10, [local(key, 10)]))
        line = json.dumps(merged(12, [{**local(key, 12), "evidence": "process_tree"}], base=orca_snapshot(12)))
        with (self.state / ".session-observations" / "observations.jsonl").open("a") as stream:
            stream.write(line + "\n")
        summary = sr.summarize(self.state)
        self.assertEqual(summary["coverage"]["observation_log"]["malformed_lines"], 1)
        self.assertEqual([g["session_key"] for g in summary["observed_sessions"]], [key])

    def test_records_keep_no_sentence_and_no_label(self):
        key = "claude:" + SID_A
        snapshot = merged(10, [local(key, 10)])
        snapshot["session_discovery"]["notes"] = ["Orca is not installed."]
        snapshot["session_discovery"]["coverage"] = ["The process census was incomplete."]
        self.record(snapshot)
        data = json.loads(self.lines(self.state)[0])
        self.assertNotIn("notes", data["session_discovery"])
        self.assertNotIn("coverage", data["session_discovery"])
        self.assertNotIn(b"installed", self.lines(self.state)[0])
        self.assertEqual(set(data["local_sessions"][0]), {
            "session_key", "instance_key", "agent", "source", "evidence", "mapping_status", "control_mode",
            "root", "terminal", "age_seconds", "nested_agents", "sessions_count", "reasons", "measured",
            "metrics", "missing"})


class ReportedStates(Store):
    """agent_state, which snapshots of 0.10.0 carry on every row, is not recorded."""

    # The line that delta_resource/session_records.py of tag v0.9.2 wrote from the snapshot below
    # without the key, and from the same snapshot with it.
    LINE_0_9_2 = (3353, "d9c2e1da80189cde6d0403513a0cc1c776a4c1e5b7e3357be8ffe708bb372d13")

    def test_a_record_of_rows_with_a_state_is_the_record_of_0_9_2(self):
        snapshot = merged(12, [local("claude:" + SID_A, 12, start=10, rate=25.0), local(TREE, 12, pid=77)],
                          base=orca_snapshot(12, previous=10, delta=0.5))
        snapshot["sessions"][0]["root"]["uid"] = 1000
        stated = json.loads(json.dumps(snapshot))
        stated["sessions"][0]["agent_state"] = {"state": "busy", "source": "orca_agent_list", "age_seconds": None}
        for row, state in zip(stated["local_sessions"],
                              ({"state": "waiting", "source": "claude_session_file", "age_seconds": 40.0}, None)):
            row["agent_state"] = state
        for name, data in (("without", snapshot), ("with", stated)):
            with self.subTest(name=name):
                sr.append_observation(self.store(name), data)
                line, = self.lines(self.store(name))
                self.assertNotIn(b"agent_state", line)
                self.assertEqual((len(line), hashlib.sha256(line).hexdigest()), self.LINE_0_9_2)


CANARY_DIR = "canary-dir-Zr4"
CANARY_NAME = "canary name Kq7"


class Labels(Store):
    """--session-labels: labels go to their own file with a header sentence, and the report says so."""

    def labelled(self, second, start=None, rate=None, **labels):
        row = local("claude:" + SID_A, second, start=start, rate=rate)
        row["labels"] = labels or {"directory": CANARY_DIR, "name": CANARY_NAME}
        snapshot = merged(second, [row])
        snapshot["session_discovery"]["labels"] = ["directory", "name"]
        return snapshot

    def test_labelled_file_header_rows_and_report(self):
        path = sr.append_observation(self.state, self.labelled(10), labels=True)
        sr.append_observation(self.state, self.labelled(12, start=10, rate=50.0), labels=True)
        self.assertEqual(path.name, "labelled-observations.jsonl")
        self.assertFalse((self.state / ".session-observations" / "observations.jsonl").exists())
        header, *lines = self.lines(self.state, path.name)
        self.assertEqual(json.loads(header), {"schema": "delta-resource/session-log-labels-v1",
                                              "labels": ["directory", "name"], "notice": sr.LABEL_NOTICE})
        self.assertIn("This file contains session labels", sr.LABEL_NOTICE)
        self.assertEqual(len(lines), 2)
        self.assertEqual((path.stat().st_mode & 0o777), 0o600)
        # Canaries only inside the rows' labels.
        for line in lines:
            data = json.loads(line)
            self.assertEqual(data["local_sessions"][0].pop("labels"), {"directory": CANARY_DIR, "name": CANARY_NAME})
            self.assertNotIn("canary", json.dumps(data))
        summary = sr.summarize(self.state)
        self.assertEqual(summary["label_notice"], sr.REPORT_LABEL_NOTICE)
        group, = summary["observed_sessions"]
        self.assertEqual(group.pop("labels"), {"directory": [CANARY_DIR], "name": [CANARY_NAME]})
        self.assertEqual(group["cpu_seconds"], 1.0)
        self.assertNotIn("canary", json.dumps({**summary, "observed_sessions": [group]}))
        log = summary["coverage"]["labelled_observation_log"]
        self.assertEqual((log["present"], log["snapshots"], log["malformed_lines"], log["unsupported"]),
                         (True, 2, 0, False))
        text = sr.render_summary(sr.summarize(self.state))
        first, *rest = text.splitlines()
        self.assertEqual(first, sr.REPORT_LABEL_NOTICE)
        self.assertEqual([line for line in rest if "canary" in line],
                         [f"  Label directory: {CANARY_DIR}", f"  Label name: {CANARY_NAME}"])
        # 0.8.0 never opens the labelled file.
        old = recorder_080().summarize(self.state)
        self.assertEqual((old["observed_sessions"], old["coverage"]["observation_log"]["present"]), ([], False))

    def test_both_files_in_one_report_and_the_notice_only_with_labels(self):
        sr.append_observation(self.state, merged(8, [local("claude:" + SID_B, 8, instance="e")]))
        sr.append_observation(self.state, self.labelled(10), labels=True)
        keys = [g["session_key"] for g in sr.summarize(self.state)["observed_sessions"]]
        self.assertEqual(keys, sorted(["claude:" + SID_A, "claude:" + SID_B]))
        unlabelled = sr.summarize(self.state, "claude:" + SID_B)
        self.assertIsNone(unlabelled["label_notice"])
        self.assertNotIn("labels", unlabelled["observed_sessions"][0])
        self.assertFalse(sr.render_summary(unlabelled).startswith("This report"))

    def test_labels_are_refused_in_the_unlabelled_file(self):
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, self.labelled(10))
        self.assertFalse(self.state.exists())
        line = json.dumps(self.labelled(10)) + "\n"
        sr.append_observation(self.state, merged(8, [local("claude:" + SID_B, 8)]))
        with (self.state / ".session-observations" / "observations.jsonl").open("a") as stream:
            stream.write(line)
        summary = sr.summarize(self.state)
        self.assertEqual(summary["coverage"]["observation_log"]["malformed_lines"], 1)
        self.assertIsNone(summary["label_notice"])
        self.assertNotIn("canary", json.dumps(summary) + sr.render_summary(summary))

    def test_labels_are_validated(self):
        for labels in ({"directory": "a/b"}, {"directory": "x" * 65}, {"directory": ""}, {"cwd": "x"},
                       {"directory": "bad\x1b[2J"}, {"directory": 5}):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                sr.append_observation(self.state, self.labelled(10, **labels), labels=True)
        row = local(TREE, 10)
        row["labels"] = {"name": CANARY_NAME}  # a session name only on a verified Claude row
        snapshot = merged(10, [row])
        with self.assertRaises(ValueError):
            sr.append_observation(self.state, snapshot, labels=True)
        row["labels"] = {"directory": CANARY_DIR}
        sr.append_observation(self.state, snapshot, labels=True)
        self.assertEqual(sr.summarize(self.state)["observed_sessions"][0]["labels"], {"directory": [CANARY_DIR]})

    def test_every_distinct_label_value_is_listed(self):
        sr.append_observation(self.state, self.labelled(10, directory="beta"), labels=True)
        sr.append_observation(self.state, self.labelled(12, directory="alpha"), labels=True)
        group, = sr.summarize(self.state)["observed_sessions"]
        self.assertEqual(group["labels"], {"directory": ["alpha", "beta"]})
        self.assertIn("  Label directory: alpha; beta", sr.render_summary(sr.summarize(self.state)))

    def test_a_labelled_file_without_its_header_is_neither_read_nor_extended(self):
        folder = self.state / ".session-observations"
        folder.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o700)
        path = folder / "labelled-observations.jsonl"
        path.write_bytes(json.dumps(self.labelled(10)).encode() + b"\n")
        path.chmod(0o600)
        summary = sr.summarize(self.state)
        self.assertTrue(summary["coverage"]["labelled_observation_log"]["unsupported"])
        self.assertEqual(summary["observed_sessions"], [])
        with self.assertRaisesRegex(ValueError, "unsupported labelled"):
            sr.append_observation(self.state, self.labelled(12), labels=True)
        self.assertIn("unsupported=True", sr.render_summary(summary))


# delta_resource/session_records.py at 3d3ddfa, zlib-compressed and base64-encoded. Check with
# git show 3d3ddfa:delta_resource/session_records.py | sha256sum
RECORDER_0_8_0 = (
    "eNrlfW2T28aR8Pf9FTBSdSJkLrWrcpwLK3SdIsmOLopWJcnny8OwUFgS3IUFAjwA1Gq92f9+/TI90zMAuHLO3x5XRVkCMz09"
    "Pd093T09jTiO3zbFp6zLo31Tr/O2jerLNm/gSVFXbZRVm6jJs81pXZW3UQvv4XGUrdf1oeqK6ira1k20rquuqcsy30Q/Q+9Z"
    "HMcnJ9um3sEbeLpmUMVuXzdd9Bx75s002uTb7FB2m2LdSWN48bkri0tpa57ssiq7yhtutQFcu2KXSxv5PY3w31/qKj8xb7br"
    "qivlR1HLXz+3dSV/77LuWv6uWx5gD88UDm9Vk8bCbrusM3OcRfbtum427VTIlBabHIjU3Z6cnPzt2X+nry9+SP/89w8v30eL"
    "6Pzb6HF0fvb0G/N/1OD9m2dv3//l4oNt9fvzp/I+/f7i9YuX7+BhPDPwT/VKxVH0u+ji0LUwaNRd51FzqKJXL6KrJtvtsmZ2"
    "gsNjb91phrQoYwD+4+vX8PLy0V3crq/zXRbP401edtlpk7f1oVnnT2TQsr463R7K8vTTeXz/j+rRSfr++V9e/u0Zwh7poobE"
    "Xifpqxcv33x49f0rmk+Tz9b1bl+U+aSJl89O/192+svZ6R/Tlfp7drq6O5ueP/3DfZycpC9e/fDy/Yde1+x0C21Xd99+Q63e"
    "vXz2/uINkhGW6Ze8avNugpwZwX+7vMuAcbK0qBBAmQP/H6r2sMeFzDcpsFvVRRUQp15nZXpdt10ETLsrKvgF/wBLfwKJyao8"
    "PVTARECzDQGWJU+BdbclsHa0hpEPrR6oqlMG29Q1sCDIQAEv6FcLWKC4ZZfwwLIPAr6EtzBW9ikrSnwbYfN0fZ1VVyB2u3x3"
    "mTfhz7LYFTBAAatQXaVrFrw2Wu8P6WXW5mUBskJIV8DO1Tq3/YvqU1YWG0C6w4UrqQssa94Z0O11sbetq7xFmtWf8qbM9gQR"
    "29N4Hsp7AFllu7zdZzAY4EWUi66gMTTruqa4PAAkoGvTFUAfQdItF+BZ5iewirN2XxbdJMF1vvgp/f71sx9wpSex6RtPo7gD"
    "EViDdtjgD4Md/glLUR5aWED8YWeGP/qTQ0Z6GLjFT9aYIPPC60eCBAD986s3L169+YHAir74mN9iK2I+at6sYcpWmdCwwoSA"
    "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"
    "sutQ3mqVnPwvVXPpFw=="
)
