"""Synthetic procfs and rule files only. No live process, provider or controller.

One census check reads the live /proc of idle children it forks itself; it is opt-in.
"""

import contextlib
import copy
import ctypes
import errno
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wsl_resource import process_monitor as monitor

try:
    from .test_scenarios import switch
except ImportError:
    from test_scenarios import switch


BOOT = "00000000-1111-2222-3333-444444444444"
SECRET = "private-fixture-marker"
ARGV_RULE = """
[[agents]]
id = "worker"
label = "Script worker"
exe = ["node", "nodejs"]
argv_basename = ["tool.js", "run.js"]
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.proc = self.base / "proc"
        self.boot = self.proc / "sys/kernel/random/boot_id"
        self.boot.parent.mkdir(parents=True)
        self.boot.write_text(BOOT)
        self.cfg = self.base / "agents.toml"
        self.enterContext(patch.object(monitor.os, "cpu_count", return_value=4))
        self.enterContext(patch.object(monitor.os, "sysconf", side_effect={
            "SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.__getitem__))
        self.clock = self.enterContext(patch.object(monitor.time, "monotonic_ns", return_value=10**9))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("no subprocesses")))
        self.enterContext(patch("os.kill", side_effect=AssertionError("no signalling")))

    def rules(self, body, builtin=False):
        self.cfg.write_text(f"version = 1\ninclude_builtin = {str(builtin).lower()}\n" + body)
        self.cfg.chmod(0o600)
        return monitor.load_rules(self.cfg)

    def node(self, pid=11, *, comm="app", exe="app", parent=1, start=50, user=90, system=10,
             threads=3, pages=4, read=120, write=500, namespace=7, uid=None):
        directory = self.proc / str(pid)
        (directory / "ns").mkdir(parents=True, exist_ok=True)
        for link, value in (("ns/pid", f"pid:[{namespace}]"), ("exe", f"/{SECRET}/{exe}")):
            path = directory / link
            path.unlink(missing_ok=True)
            path.symlink_to(value)
        fields = ["0"] * 22
        fields[:2] = ["S", str(parent)]
        fields[11:13] = [str(user), str(system)]
        fields[17], fields[19], fields[21] = map(str, (threads, start, pages))
        (directory / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
        uid = os.getuid() if uid is None else uid
        (directory / "status").write_text(f"Name:\t{SECRET}\nUid:" + f"\t{uid}" * 4 + "\n")
        (directory / "io").write_text(f"rchar: 999\nread_bytes: {read}\nwrite_bytes: {write}\n")
        (directory / "cmdline").write_bytes(f"/{SECRET}/node\0/{SECRET}/run.js\0--{SECRET}\0".encode())
        (directory / "environ").write_bytes(f"KEY={SECRET}\0".encode())
        return directory

    def snap(self, previous=None, **kwargs):
        self.clock.return_value += 2 * 10**9
        snap = monitor.probe_processes(previous, proc_root=self.proc, **kwargs)
        self.assertNotIn(SECRET, json.dumps(snap, allow_nan=False))
        self.assertEqual(snap["schema"], "resource-monitor/process-observation-v1")
        self.assertEqual(snap["coverage"]["returned"], len(snap["processes"]))
        for row in snap["processes"]:
            self.assertEqual(row["control_mode"], "observe_only")
            self.assertRegex(row["process_key"], r"^[0-9a-f]{64}$")
            self.assertTrue(row["comm"].isprintable())
            self.assertNotIn("/", row["exe_basename"] or "")
        return snap

    def row(self, *args, **kwargs):
        row, = self.snap(*args, **kwargs)["processes"]
        return row

    def assert_unknown_rates(self, row):
        for key in ("cpu_percent_one_core", "cpu_percent_machine", "read_bytes_per_second",
                    "write_bytes_per_second"):
            self.assertIsNone(row["metrics"][key])


class RecognitionTests(Fixture):
    def test_exact_builtins_without_orca_or_private_reads(self):
        for pid, name in enumerate(("codex", "claude", "gemini", "opencode"), 10):
            self.node(pid, comm=name, exe=name if pid % 2 else "other")
        self.node(20, comm="Codex", exe="codex")
        self.node(21, comm="mycodex", exe="codex-old")
        self.node(22, comm="codex", exe="claude")
        self.node(23, comm="Codex", exe="GEMINI")
        with patch.object(monitor, "_read", wraps=monitor._read) as read:
            snap = self.snap()
        # self/status: the monitor's own NSpid line, once per call (for a denied ns/pid link).
        self.assertEqual({c.args[1] for c in read.call_args_list},
                         {"stat", "status", "boot_id", "io", "self/status"})
        self.assertEqual(snap["coverage"], {
            "partial": False, "truncated": False, "census_complete": True,
            "total_seen": 8, "sampled": 8, "returned": 8, "reasons": [],
        })
        rows = {row["pid"]: row for row in snap["processes"]}
        for pid, name in zip((10, 11, 12, 13, 20), ("codex", "claude", "gemini", "opencode", "codex")):
            self.assertEqual(rows[pid]["agent_label"], name)
            self.assertEqual(rows[pid]["recognition"], {
                "status": "matched", "source": "builtin", "rule_ids": ["builtin." + name]})
        for pid in (21, 23):
            self.assertEqual(rows[pid]["recognition"]["status"], "none")
        self.assertEqual(rows[22]["recognition"]["status"], "ambiguous")
        self.assertIsNone(rows[22]["agent_label"])

    def test_antigravity_cli_is_a_builtin_agent(self):
        self.node(10, comm="agy", exe="other")  # by task name
        self.node(11, comm="node", exe="agy")  # by executable basename
        self.node(12, comm="Agy", exe="agy-cli")  # exact and case-sensitive
        census = monitor.Census(proc_root=self.proc)
        self.addCleanup(census.close)
        for snap in (self.snap(), census.observe()):
            rows = {row["pid"]: row for row in snap["processes"]}
            for pid in (10, 11):
                self.assertEqual(rows[pid]["agent_label"], "agy")
                self.assertEqual(rows[pid]["recognition"], {
                    "status": "matched", "source": "builtin", "rule_ids": ["builtin.agy"]})
            self.assertEqual(rows[12]["recognition"]["status"], "none")
        # Reserved like the other built-in IDs.
        self.cfg.write_text('version = 1\n[[agents]]\nid = "builtin.agy"\nlabel = "Mine"\ncomm = ["x"]\n')
        self.cfg.chmod(0o600)
        with self.assertRaises(ValueError):
            monitor.load_rules(self.cfg)

    def test_packaged_example_and_selector_and_or(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "agents.toml"
        # Source copies may be in a group-writable checkout. Use a private file.
        self.cfg.write_bytes(path.read_bytes())
        self.cfg.chmod(0o600)
        rules = monitor.load_rules(self.cfg)
        self.cfg.unlink()  # validation happens once
        self.node(44, comm="assistant-cli", exe="my-assistant")
        self.node(45, comm="assistant-cli", exe="wrong")
        self.node(46, comm="wrong", exe="my-assistant")
        self.node(47, comm="claude")
        rows = {r["pid"]: r for r in self.snap(rules=rules)["processes"]}
        self.assertEqual(rows[44]["agent_label"], "Local assistant")
        self.assertEqual(rows[44]["recognition"]["source"], "custom")
        self.assertIsNone(rows[45]["agent_label"])
        self.assertIsNone(rows[46]["agent_label"])
        self.assertEqual(rows[47]["agent_label"], "claude")

    def test_custom_literal_and_overlapping_rules(self):
        body = """
[[agents]]
id = "local"
label = "<team & tool>"
comm = ["codex", "test.*"]
"""
        self.node(comm="test123")
        self.assertEqual(self.row(rules=self.rules(body))["recognition"]["status"], "none")
        self.node(comm="test.*")
        self.assertEqual(self.row(rules=self.rules(body))["agent_label"], "<team & tool>")
        self.node(comm="codex")
        row = self.row(rules=self.rules(body, builtin=True))
        self.assertEqual(row["recognition"], {
            "status": "ambiguous", "rule_ids": ["builtin.codex", "local"], "source": None})
        self.assertIsNone(row["agent_label"])
        self.assertEqual(self.row(rules=self.rules(""))["recognition"]["status"], "none")
        many = self.rules("".join(body.replace("local", f"local{i}") for i in range(16)))
        row = self.row(rules=many)
        self.assertEqual(row["recognition"]["status"], "ambiguous")
        self.assertEqual(len(row["recognition"]["rule_ids"]), 8)
        self.assertIn("rule_id_limit", row["coverage"]["reasons"])

    def test_opt_in_arguments_read_only_on_candidate(self):
        rules = self.rules(ARGV_RULE)
        directory = self.node(comm="node", exe="nodejs")
        self.node(12, exe="different")
        with patch.object(monitor, "_read", wraps=monitor._read) as read:
            snap = self.snap(rules=rules)
        files = [c.args[1] for c in read.call_args_list]
        self.assertNotIn("environ", files)
        self.assertEqual(files.count("cmdline"), 1)
        self.assertNotIn("run.js", json.dumps(snap))
        row, unmatched = snap["processes"]
        self.assertEqual(row["agent_label"], "Script worker")
        self.assertEqual(row["recognition"]["rule_ids"], ["worker"])
        self.assertEqual(unmatched["recognition"]["status"], "none")
        cmdline = directory / "cmdline"
        for raw, expected in ((b"node\0/foo/run.js.bak\0", "none"), (b"node\0/foo/run.js", "unavailable"),
                              (b"run.js\0" + b"a" * 8192 + b"\0", "unavailable"), (b"", "unavailable")):
            cmdline.write_bytes(raw)
            result = self.snap(rules=rules)
            row = next(r for r in result["processes"] if r["pid"] == 11)
            self.assertEqual(row["recognition"]["status"], expected)
            self.assertIsNone(row["agent_label"])
        cmdline.unlink()
        self.assertIn("argv_unavailable", self.snap(rules=rules)["processes"][0]["coverage"]["reasons"])

    def test_foreign_scope_and_mixed_credentials_never_read_argv(self):
        rules = self.rules(ARGV_RULE)
        directory = self.node(exe="node")
        uid = os.getuid()
        with (patch.object(monitor.os, "getuid", return_value=uid + 1),
              patch.object(monitor, "_read", wraps=monitor._read) as read):
            self.assertFalse(self.snap(rules=rules)["processes"])
            self.assertEqual({c.args[1] for c in read.call_args_list}, {"boot_id", "self/status"})
            row = self.row(scope="all-readable", rules=rules)
            self.assertEqual(row["uid"], uid)
            self.assertEqual(row["recognition"]["status"], "unavailable")
            self.assertNotIn("cmdline", [c.args[1] for c in read.call_args_list])
        (directory / "status").write_text(f"Uid:\t{uid}\t{uid+1}\t{uid}\t{uid}\n")
        with patch.object(monitor, "_read", wraps=monitor._read) as read:
            self.assertFalse(self.snap(rules=rules)["processes"])
            self.assertIsNone(self.row(scope="all-readable", rules=rules)["agent_label"])
            self.assertNotIn("cmdline", [c.args[1] for c in read.call_args_list])

    def test_special_characters_are_plain_text_and_paths_are_suppressed(self):
        self.node(comm="ok ) < & '")
        self.assertEqual(self.row()["comm"], "ok ) < & '")
        for value in ("\ncontrol", "/a/secret", "bad\x1b[1m", "a" * 65, "\u202eabc"):
            self.node(comm=value)
            row = self.row()
            self.assertEqual(row["comm"], "?")
            self.assertIsNone(row["agent_label"])
            self.assertIn("comm_unavailable", row["coverage"]["reasons"])


class ArgumentAccessTests(Fixture):
    def setUp(self):
        super().setUp()
        self.config = self.rules(ARGV_RULE)
        self.directory = self.node(exe="node")
        self.cmdline = (self.directory / "cmdline").stat()
        self.real_fstat = os.fstat
        self.real_read = os.read

    def refuse_cmdline(self, fd, count):
        self.assertFalse(os.path.samestat(self.real_fstat(fd), self.cmdline))
        return self.real_read(fd, count)

    def change_uid(self, index):
        ids = [os.getuid()] * 4
        ids[index] += 1
        (self.directory / "status").write_text("Uid:\t" + "\t".join(map(str, ids)) + "\n")

    def test_credential_transition_before_access_prevents_open(self):
        identity = monitor._identity

        def change_after_identity(*args):
            result = identity(*args)
            self.change_uid(3)
            return result

        with (patch.object(monitor, "_identity", change_after_identity),
              patch.object(os, "open", wraps=os.open) as opened):
            self.assertFalse(self.snap(rules=self.config)["processes"])
        self.assertNotIn("cmdline", [c.args[0] for c in opened.call_args_list])

    def test_every_uid_is_checked_after_open_in_both_scopes(self):
        real_open = os.open

        def change_on_open(name, *args, **kwargs):
            fd = real_open(name, *args, **kwargs)
            if name == "cmdline":
                self.change_uid(index)
            return fd

        for scope in ("user", "all-readable"):
            for index in range(4):
                self.node(exe="node")
                with (self.subTest(scope=scope, field=index), patch.object(os, "open", change_on_open),
                      patch.object(os, "read", self.refuse_cmdline)):
                    self.assertFalse(self.snap(rules=self.config, scope=scope)["processes"])

    def test_open_file_and_directory_owners_are_checked_before_read(self):
        original_dir = self.directory.stat()
        for target in (original_dir, self.cmdline):
            opened = False

            def wrong_owner(fd):
                nonlocal opened
                info = self.real_fstat(fd)
                opened |= os.path.samestat(info, self.cmdline)
                if opened and os.path.samestat(info, target):
                    values = list(info)
                    values[stat.ST_UID] += 1
                    return os.stat_result(values)
                return info

            with (patch.object(os, "fstat", wrong_owner), patch.object(os, "read", self.refuse_cmdline)):
                rows = self.snap(rules=self.config, scope="all-readable")["processes"]
            self.assertTrue(opened)
            if target is original_dir:
                self.assertFalse(rows)
            else:
                self.assertIsNone(rows[0]["agent_label"])
                self.assertIn("argv_unavailable", rows[0]["coverage"]["reasons"])

    def test_uid_change_during_short_read_stops_further_reads(self):
        reads = []

        def change_after_first_byte(fd, count):
            if not os.path.samestat(self.real_fstat(fd), self.cmdline):
                return self.real_read(fd, count)
            data = self.real_read(fd, 1)
            reads.append(len(data))
            self.change_uid(1)
            return data

        with patch.object(os, "read", change_after_first_byte):
            self.assertFalse(self.snap(rules=self.config)["processes"])
        self.assertEqual(reads, [1])

    def test_change_at_eof_discards_match_even_if_final_uid_is_restored(self):
        status = self.directory / "status"
        original = status.read_bytes()
        storage = monitor._storage

        def change_at_eof(fd, count):
            data = self.real_read(fd, count)
            if not data and os.path.samestat(self.real_fstat(fd), self.cmdline):
                self.change_uid(2)
            return data

        def restore_before_final_check(fd):
            status.write_bytes(original)
            return storage(fd)

        with (patch.object(os, "read", change_at_eof),
              patch.object(monitor, "_storage", restore_before_final_check)):
            row = self.row(rules=self.config)
        self.assertIsNone(row["agent_label"])
        self.assertIn("argv_unavailable", row["coverage"]["reasons"])

    def test_repeated_short_reads_have_a_separate_work_bound(self):
        reads = []

        def one_byte(fd, count):
            if os.path.samestat(self.real_fstat(fd), self.cmdline):
                reads.append(1)
                count = 1
            return self.real_read(fd, count)

        with patch.object(os, "read", one_byte):
            row = self.row(rules=self.config)
        self.assertEqual(len(reads), 8)
        self.assertIsNone(row["agent_label"])
        self.assertIn("argv_unavailable", row["coverage"]["reasons"])


class MeasurementTests(Fixture):
    def test_individual_metrics_and_deltas(self):
        self.node(20, comm="parent", threads=2)
        self.node(21, parent=20, pages=17, threads=9)
        first = self.snap()
        parent, child = first["processes"]
        self.assert_unknown_rates(parent)
        self.assertEqual(parent["coverage"], {"partial": False, "reasons": ["baseline"]})
        self.assertEqual(parent["counters"], {"cpu_ticks": 100, "read_bytes": 120, "write_bytes": 500})
        self.assertEqual(parent["metrics"]["threads_count"], 2)
        self.assertEqual(parent["metrics"]["rss_bytes"], 4 * 4096)
        self.assertEqual(child["ppid"], 20)
        self.node(20, user=350, system=50, read=320, write=4500)
        second = self.snap(first)
        row, idle = second["processes"]
        self.assertEqual(row["process_key"], parent["process_key"])
        self.assertEqual(row["metrics"], {
            "cpu_percent_one_core": 150, "cpu_percent_machine": 37.5, "rss_bytes": 16384,
            "threads_count": 3, "read_bytes_per_second": 100, "write_bytes_per_second": 2000})
        self.assertEqual(idle["metrics"]["cpu_percent_one_core"], 0)
        self.assertEqual(idle["metrics"]["read_bytes_per_second"], 0)
        self.assertFalse(second["coverage"]["partial"])

    def test_missing_and_malformed_counters_affect_only_their_metric(self):
        first = self.node()
        (first / "io").unlink()
        before = self.snap()
        self.assertIsNone(before["processes"][0]["counters"]["read_bytes"])
        self.node(user=190)
        middle = self.snap(before)
        row = middle["processes"][0]
        self.assertEqual(row["metrics"]["cpu_percent_one_core"], 50)
        self.assertIsNone(row["metrics"]["read_bytes_per_second"])
        self.assertIn("read_bytes_baseline_missing", row["coverage"]["reasons"])
        directory = self.node(user="-2", threads=0, pages=2**63, write=700)
        with (directory / "io").open("a") as stream:
            stream.write("read_bytes: 0\n")
        row = self.row(middle)
        self.assertIsNone(row["counters"]["cpu_ticks"])
        self.assertIsNone(row["counters"]["read_bytes"])
        self.assertIsNone(row["metrics"]["cpu_percent_one_core"])
        self.assertIsNone(row["metrics"]["rss_bytes"])
        self.assertIsNone(row["metrics"]["threads_count"])
        self.assertEqual(row["metrics"]["write_bytes_per_second"], 100)
        self.assertTrue(row["coverage"]["partial"])

    def test_reset_and_recovery(self):
        self.node()
        first = self.snap()
        self.node(user=1, read=8, write=1000)
        second = self.snap(first)
        row = second["processes"][0]
        self.assertIsNone(row["metrics"]["cpu_percent_one_core"])
        self.assertIsNone(row["metrics"]["read_bytes_per_second"])
        self.assertEqual(row["metrics"]["write_bytes_per_second"], 250)
        self.assertEqual(set(row["coverage"]["reasons"]), {"cpu_ticks_reset", "read_bytes_reset"})
        self.node(user=101, read=400, write=2)
        recovered = self.row(second)
        self.assertEqual(recovered["metrics"]["cpu_percent_machine"], 12.5)
        self.assertEqual(recovered["metrics"]["read_bytes_per_second"], 196)
        self.assertIsNone(recovered["metrics"]["write_bytes_per_second"])

    def test_reuse_namespace_boot_and_missing_membership(self):
        directory = self.node()
        before = self.snap()
        for changes in ({"start": 60}, {"namespace": 11}):
            self.node(**changes)
            row = self.row(before)
            self.assertNotEqual(row["process_key"], before["processes"][0]["process_key"])
            self.assertIn("instance_changed", row["coverage"]["reasons"])
            self.assert_unknown_rates(row)
        self.node()
        self.boot.write_text("11111111-2222-3333-4444-555555555555")
        self.assert_unknown_rates(self.row(before))
        self.boot.write_text(BOOT)
        directory.rename(self.proc / "gone")
        empty = self.snap(before)
        self.assertEqual(empty["processes"], [])
        self.node()
        self.assert_unknown_rates(self.row(empty))
        self.assert_unknown_rates(self.row(before))

    def test_invalid_previous_and_nonpositive_intervals(self):
        self.node()
        before = self.snap()
        for wrong in ([], {"schema": "other"}, dict(before, monotonic_ns=2**63),
                      dict(before, scope="all-readable"), dict(before, monotonic_ns=False),
                      dict(before, processes=before["processes"] * 2)):
            self.assert_unknown_rates(self.row(wrong))
        self.clock.return_value = before["monotonic_ns"] - 2 * 10**9
        self.assert_unknown_rates(self.row(before))
        damaged = copy.deepcopy(before)
        damaged["processes"][0]["counters"]["cpu_ticks"] = True
        self.assertIsNone(self.row(damaged)["metrics"]["cpu_percent_one_core"])
        row = self.row(dict(before, clock_ticks_per_second=250))
        self.assertIsNone(row["metrics"]["cpu_percent_one_core"])
        self.assertEqual(row["metrics"]["write_bytes_per_second"], 0)
        row = self.row(dict(before, logical_cpus=8))
        self.assertIsNone(row["metrics"]["cpu_percent_machine"])
        self.assertEqual(row["metrics"]["cpu_percent_one_core"], 0)

    def test_identity_is_rechecked_around_reads(self):
        storage = monitor._storage
        directory = self.node()

        def replace():
            directory.rename(self.proc / "gone")
            self.node()

        for mutation in (lambda: self.node(start=51), lambda: self.node(namespace=88),
                         lambda: self.node(uid=os.getuid() + 1), lambda: self.node(exe="new"), replace):
            self.node()

            def churn(fd):
                counters = storage(fd)
                mutation()
                return counters

            with patch.object(monitor, "_storage", side_effect=churn):
                result = self.snap()
            self.assertEqual(result["processes"], [])
            self.assertIn("process_changed", result["coverage"]["reasons"])
            self.assertFalse(result["coverage"]["census_complete"])

    def test_boot_change_or_failure_invalidates_entire_sample(self):
        self.node()
        with patch.object(monitor, "_boot", side_effect=[BOOT, "different"]):
            result = self.snap()
        self.assertEqual(result["processes"], [])
        self.assertIn("boot_changed", result["coverage"]["reasons"])
        self.assertIsNone(result["boot_id"])
        self.boot.write_text(SECRET)
        self.assertIn("boot_unavailable", self.snap()["coverage"]["reasons"])
        self.proc.rename(self.base / SECRET)
        self.assertIn("proc_unavailable", self.snap()["coverage"]["reasons"])

    def test_missing_identity_and_unreadable_counters(self):
        directory = self.node()
        (directory / "exe").unlink()
        (directory / "ns/pid").unlink()
        (directory / "io").unlink()
        (directory / "io").symlink_to(directory / "status")
        row = self.row()
        self.assertIsNone(row["exe_basename"])
        self.assertEqual(row["recognition"]["status"], "unavailable")
        self.assertIn("namespace_unavailable", row["coverage"]["reasons"])
        self.assertIsNone(row["counters"]["write_bytes"])
        (directory / "status").write_text("Uid:\t0\n")
        self.node(22)
        (self.proc / "99").symlink_to(directory)
        (self.proc / "22/stat").write_bytes(b" " * 8200)
        result = self.snap()
        self.assertEqual(result["processes"], [])
        self.assertIn("process_unreadable", result["coverage"]["reasons"])
        self.assertFalse(result["coverage"]["census_complete"])

    def test_denied_reads_do_not_leak_diagnostics(self):
        self.node()
        self.node(12)
        read = monitor._read

        def deny_io(fd, name, *args):
            if name == "io":
                raise PermissionError(SECRET)
            return read(fd, name, *args)

        with patch.object(monitor, "_read", side_effect=deny_io):
            result = self.snap()
        self.assertTrue(result["coverage"]["census_complete"])
        self.assertTrue(result["coverage"]["partial"])
        self.assertEqual(result["coverage"]["reasons"], ["partial_samples"])
        self.assertIsNone(result["processes"][1]["counters"]["read_bytes"])

    def test_row_and_scan_caps_are_explicit(self):
        self.assertEqual((monitor._MAX_PIDS, monitor._MAX_ROWS), (4096, 512))
        for pid in (5, 2, 9, 3):
            self.node(pid)
        self.node(99, comm="codex")
        self.node(42, comm="claude", exe="gemini")
        with patch.object(monitor, "_MAX_ROWS", 3):
            result = self.snap()
            self.assertEqual([r["pid"] for r in result["processes"]], [99, 42, 2])
            self.assertEqual(result["coverage"], {
                "partial": True, "truncated": True, "census_complete": False,
                "total_seen": 6, "sampled": 6, "returned": 3, "reasons": ["row_limit"]})
        with (patch.object(monitor, "_MAX_PIDS", 2),
              patch.object(monitor, "_sample", wraps=monitor._sample) as sample):
            result = self.snap()
            self.assertEqual(sample.call_count, 2)
            self.assertIn("pid_limit", result["coverage"]["reasons"])
            self.assertFalse(result["coverage"]["census_complete"])
        with patch.object(monitor, "_MAX_ENTRIES", 2):
            self.assertIn("directory_limit", self.snap()["coverage"]["reasons"])


class RuleValidationTests(Fixture):
    def test_invalid_config_rejected_without_contents_or_paths(self):
        header = "version = 1\n"
        rule = '[[agents]]\nid = "ok"\nlabel = "Good"\ncomm = ["x"]\n'
        for bad in ("", "version = true", "version = 2", "version = 1.0",
                    header + "unknown = 1", header + "include_builtin = 'yes'",
                    header + "agents = [42]", header + "agents = {}",
                    header + rule + rule, header + rule + "unknown = true",
                    header + rule.replace("ok", "builtin.codex"), header + rule.replace("ok", "a" * 49),
                    header + rule.replace("Good", "z" * 65), header + rule.replace("Good", "\\n"),
                    header + rule.split("comm")[0], header + rule.replace('["x"]', "[]"),
                    header + rule.replace('["x"]', '"bad"'), header + rule.replace('["x"]', "[42]"),
                    header + rule.replace('"x"', '"x/y"'), header + rule.replace('"x"', '"x\\\\y"'),
                    header + rule.replace('"x"', '"' + "x" * 129 + '"'),
                    header + rule.replace('"x"', ",".join(['"x"'] * 17)),
                    header + "".join(rule.replace("ok", f"k{i}") for i in range(33)),
                    header + "#" + "x" * 65536, header + "invalid = " + SECRET):
            self.cfg.write_text(bad)
            self.cfg.chmod(0o600)
            with self.assertRaises(ValueError) as error:
                monitor.load_rules(self.cfg)
            self.assertNotIn(SECRET, str(error.exception))
            self.assertNotIn(str(self.base), str(error.exception))

    def test_unsafe_files_rejected(self):
        self.cfg.write_text("version = 1\n")
        self.cfg.chmod(0o600)
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        alias = self.base / "alias"
        alias.symlink_to(self.cfg)
        link = self.base / "link"
        link.symlink_to(self.base)
        for bad in (self.base, fifo, alias, link / self.cfg.name, self.base / "missing"):
            with self.assertRaises(ValueError):
                monitor.load_rules(bad)
        for mode in (0o620, 0o602):
            self.cfg.chmod(mode)
            with self.assertRaises(ValueError):
                monitor.load_rules(self.cfg)

    def test_invalid_probe_options(self):
        with self.assertRaises(ValueError):
            self.snap(scope="other")
        with self.assertRaises(ValueError):
            self.snap(rules={})


class CensusFixture(Fixture):
    def census(self, **kwargs):
        census = monitor.Census(proc_root=self.proc, **kwargs)
        self.addCleanup(census.close)
        return census

    def observe(self, census):
        self.clock.return_value += 2 * 10**9
        snap = census.observe()
        self.assertNotIn(SECRET, json.dumps(snap, allow_nan=False))
        self.assertEqual(snap["schema"], "resource-monitor/process-observation-v1")
        self.assertEqual(snap["coverage"]["returned"], len(snap["processes"]))
        for row in snap["processes"]:
            self.assertEqual(row["control_mode"], "observe_only")
            self.assertRegex(row["process_key"], r"^[0-9a-f]{64}$")
        for fd in census._open:
            self.assertGreaterEqual(fd, monitor._KEPT_FLOOR)
            self.assertTrue(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)
        self.assertEqual(census.descriptors, len(census._open))
        return snap

    def rows(self, snap):
        return {row["pid"]: row for row in snap["processes"]}

    def long_stat(self, pid, *, comm="app", start=50, user=90, code=4096, args=8192):
        # A 52-field record like Linux 3.5+, with address fields that change on exec.
        fields = ["0"] * 50
        fields[:2] = ["S", "1"]
        fields[11:13] = [str(user), "10"]
        fields[17], fields[19], fields[21] = "3", str(start), "4"
        fields[23:26] = [str(code), str(code + 100), str(code + 200)]
        fields[42:49] = [str(args + n) for n in range(7)]
        (self.proc / str(pid) / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")

    def varied_tree(self):
        self.node(10, comm="codex", exe="codex")
        self.node(11, comm="claude", exe="other")
        self.node(12, comm="codex", exe="claude")  # ambiguous
        self.node(13, comm="node", exe="nodejs")  # argv rule
        (self.node(14, comm="a ) b", pages=9) / "io").unlink()
        directory = self.node(15, comm="bad\x1b[1m", threads=0)
        (directory / "exe").unlink()
        (directory / "ns/pid").unlink()
        (self.node(16) / "status").unlink()  # unreadable
        self.node(17, uid=os.getuid() + 1)  # another user (all-readable only)
        (self.proc / "18").symlink_to(self.proc / "10")
        (self.node(19, write=7) / "io").write_text("read_bytes: 1\nread_bytes: 2\nwrite_bytes: 3\n")
        self.node(20, user=2**64, pages=2**63)


class CensusDifferentialTests(CensusFixture):
    def comparable(self, snap):
        snap = copy.deepcopy(snap)
        for key in ("timestamp_utc", "monotonic_ns"):
            snap.pop(key)
        snap["coverage"].pop("totals", None)
        snap["coverage"].pop("omitted", None)
        return snap

    def test_first_observation_equals_reference_field_for_field(self):
        self.varied_tree()
        for scope in ("user", "all-readable"):
            with self.subTest(scope=scope):
                rules = self.rules(ARGV_RULE, builtin=True)
                reference = monitor.probe_processes(rules=rules, scope=scope, proc_root=self.proc)
                census = self.census(rules=rules, scope=scope)
                first = census.observe()
                self.assertEqual(self.comparable(first), self.comparable(reference))
                self.assertEqual(json.dumps(first["processes"]), json.dumps(reference["processes"]))
                self.assertTrue(first["processes"])
                self.assertIn("process_unreadable", first["coverage"]["reasons"])

    def test_processes_with_several_defects_are_classified_like_the_reference(self):
        uid = os.getuid()
        directory = self.node(11)
        (directory / "stat").unlink()  # stat missing and status UIDs mixed
        (directory / "status").write_text(f"Uid:\t{uid}\t{uid + 1}\t{uid}\t{uid}\n")
        directory = self.node(12)  # status missing and stat naming another PID
        (directory / "status").unlink()
        (directory / "stat").write_text((directory / "stat").read_text().replace("12 (app)", "13 (app)"))
        self.node(14)
        for pids, reasons in (((11,), ["process_unreadable"]), ((12,), ["process_changed"]),
                              ((11, 12), ["process_changed", "process_unreadable"])):
            hidden = {11, 12} - set(pids)
            for pid in hidden:
                (self.proc / str(pid)).rename(self.base / str(pid))
            with self.subTest(pids=pids):
                reference = monitor.probe_processes(proc_root=self.proc)
                census = self.census()
                first = census.observe()
                self.assertEqual(reference["coverage"]["reasons"], reasons)
                self.assertEqual(self.comparable(first), self.comparable(reference))
                self.assertEqual(census.descriptors, 2)  # only the valid process keeps descriptors
            for pid in hidden:
                (self.base / str(pid)).rename(self.proc / str(pid))

    def test_second_observation_matches_reference_rates(self):
        self.node(20, threads=2)
        self.node(21, pages=17)
        census = self.census()
        before = self.observe(census)
        self.node(20, user=350, system=50, read=320, write=4500, threads=4)
        after = self.observe(census)
        self.clock.return_value -= 2 * 10**9
        reference = self.snap(before)
        self.assertEqual(after["processes"], reference["processes"])
        self.assertEqual(self.rows(after)[20]["metrics"]["cpu_percent_one_core"], 150)

    def test_steady_state_reads_only_kept_descriptors(self):
        rules = self.rules(ARGV_RULE)
        self.node(11, exe="node")
        self.node(12)
        census = self.census(rules=rules)
        self.observe(census)
        self.assertEqual(census.descriptors, 4)
        with (patch.object(monitor, "_read", wraps=monitor._read) as read,
              patch.object(monitor, "_sample", wraps=monitor._sample) as sample,
              patch.object(os, "open", wraps=os.open) as opened):
            for _ in range(3):
                self.node(11, exe="node", user=100 + 10 * _)
                snap = self.observe(census)
        sample.assert_not_called()
        self.assertEqual({c.args[1] for c in read.call_args_list}, {"boot_id"})
        self.assertNotIn("cmdline", [c.args[0] for c in opened.call_args_list])
        self.assertEqual(self.rows(snap)[11]["agent_label"], "Script worker")
        self.assertEqual(self.rows(snap)[11]["metrics"]["cpu_percent_one_core"], 5)


class CensusLifecycleTests(CensusFixture):
    def test_exit_and_unlisted_pid_retire_entries(self):
        self.node(11)
        self.node(12)
        census = self.census()
        self.observe(census)
        self.assertEqual(census.descriptors, 4)
        # Plain files stay readable after removal: the listing alone must retire them.
        shutil.rmtree(self.proc / "12")
        snap = self.observe(census)
        self.assertEqual(list(self.rows(snap)), [11])
        self.assertEqual(census.descriptors, 2)
        self.assertEqual(snap["coverage"]["reasons"], [])
        # Listed, then gone before its ownership check.
        real = monitor._pids
        shutil.rmtree(self.proc / "11")
        with patch.object(monitor, "_pids", lambda root, issues: real(root, issues) + [11]):
            snap = self.observe(census)
        self.assertEqual(snap["processes"], [])
        self.assertIn("process_changed", snap["coverage"]["reasons"])
        self.assertEqual(census.descriptors, 0)

    def test_pid_reuse_is_a_new_instance(self):
        self.node(11, start=50)
        census = self.census()
        first = self.rows(self.observe(census))[11]
        self.observe(census)
        (self.proc / "11").rename(self.base / "old")  # the old instance keeps its open files
        self.node(11, start=60, user=500)
        row = self.rows(self.observe(census))[11]
        self.assertNotEqual(row["process_key"], first["process_key"])
        self.assertEqual(row["start_ticks"], 60)
        self.assertIn("instance_changed", row["coverage"]["reasons"])
        self.assert_unknown_rates(row)
        self.assertEqual(census.descriptors, 2)
        # Same directory rewritten with another start time is never the old instance either.
        self.node(11, start=70)
        row = self.rows(self.observe(census))[11]
        self.assertEqual(row["start_ticks"], 70)
        self.assertIn("instance_changed", row["coverage"]["reasons"])
        self.assertEqual(self.rows(self.observe(census))[11]["metrics"]["cpu_percent_one_core"], 0)

    def test_exec_is_detected_from_comm_and_address_fields(self):
        self.node(11, comm="bash", exe="bash")
        self.long_stat(11, comm="bash")
        census = self.census()
        self.assertEqual(self.rows(self.observe(census))[11]["recognition"]["status"], "none")
        self.node(11, comm="codex", exe="codex")
        self.long_stat(11, comm="codex", user=190)
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            row = self.rows(self.observe(census))[11]
        self.assertEqual(sample.call_count, 1)
        self.assertEqual((row["comm"], row["agent_label"]), ("codex", "codex"))
        # Same instance and key: rates continue across the exec, as in the reference.
        self.assertEqual(row["metrics"]["cpu_percent_one_core"], 50)
        # Same name, new address space (for example a re-exec of the same program).
        self.node(11, comm="codex", exe="claude")
        self.long_stat(11, comm="codex", code=8192)
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            row = self.rows(self.observe(census))[11]
        self.assertEqual(sample.call_count, 1)
        self.assertEqual(row["recognition"]["status"], "ambiguous")
        # Losing ptrace access zeroes the address fields: re-identified as well.
        self.node(11, comm="codex", exe="codex")
        self.long_stat(11, comm="codex", code=0, args=0)
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            self.observe(census)
        self.assertEqual(sample.call_count, 1)

    def test_exec_during_identification_is_retried(self):
        self.node(11)
        self.long_stat(11)
        sample = monitor._sample

        def exec_midway(*args):
            result = sample(*args)
            self.long_stat(11, code=12288)
            return result

        census = self.census()
        with patch.object(monitor, "_sample", exec_midway):
            snap = self.observe(census)
        self.assertEqual(snap["processes"], [])
        self.assertIn("process_changed", snap["coverage"]["reasons"])
        self.assertEqual(census.descriptors, 0)
        self.assertEqual(len(self.observe(census)["processes"]), 1)

    def test_periodic_revalidation_reruns_reference_checks(self):
        rules = self.rules(ARGV_RULE)
        directory = self.node(11, comm="node", exe="nodejs")
        census = self.census(rules=rules, revalidate_seconds=8)
        self.assertEqual(self.rows(self.observe(census))[11]["agent_label"], "Script worker")
        (directory / "cmdline").write_bytes(b"node\0other.js\0")
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            rows = [self.rows(self.observe(census))[11] for _ in range(4)]
        # Revalidated once within 8 seconds; the changed argument match hands it to a full identification.
        self.assertEqual(sample.call_count, 1)
        self.assertEqual(rows[-1]["recognition"]["status"], "none")
        self.assertTrue(all(row["metrics"]["cpu_percent_one_core"] == 0 for row in rows))
        # The four-UID rule applies again whenever identity is re-read.
        (directory / "status").write_text(f"Uid:\t{os.getuid()}\t{os.getuid() + 1}\t{os.getuid()}\t{os.getuid()}\n")
        snaps = [self.observe(census) for _ in range(4)]
        self.assertEqual(snaps[-1]["processes"], [])
        self.assertIn("process_unreadable", snaps[-1]["coverage"]["reasons"])
        self.assertEqual(census.descriptors, 0)

    def due_now(self, census):
        for entry in census._entries.values():
            entry.due = 0

    def test_light_revalidation_keeps_descriptors_and_reads_little(self):
        rules = self.rules(ARGV_RULE)
        self.node(11, comm="node", exe="nodejs")  # an argv_basename candidate
        self.node(12)
        census = self.census(rules=rules)
        first = self.rows(self.observe(census))
        kept = set(census._open)
        self.due_now(census)
        self.node(11, comm="node", exe="nodejs", user=190)
        with (patch.object(monitor, "_sample", wraps=monitor._sample) as sample,
              patch.object(monitor, "_read", wraps=monitor._read) as read,
              patch.object(census, "_revalidate", wraps=census._revalidate) as revalidate):
            rows = self.rows(self.observe(census))
        sample.assert_not_called()
        self.assertEqual(revalidate.call_count, 2)
        self.assertEqual(set(census._open), kept)  # no new descriptors
        self.assertEqual([c.args[1] for c in read.call_args_list].count("cmdline"), 1)  # the candidate only
        self.assertEqual(rows[11]["agent_label"], "Script worker")
        self.assertEqual(rows[11]["metrics"]["cpu_percent_one_core"], 50)  # the baseline continues
        for pid in (11, 12):
            self.assertEqual(rows[pid]["process_key"], first[pid]["process_key"])
        self.assertTrue(all(entry.due > self.clock.return_value for entry in census._entries.values()))

    def test_light_revalidation_hands_changes_to_full_identification(self):
        self.node(11)
        quiet = self.node(12)
        (quiet / "io").unlink()
        self.node(13)
        self.long_stat(13)
        census = self.census()
        first = self.rows(self.observe(census))
        self.assertEqual(census.descriptors, 5)
        # 11: another executable with no change the per-sample signature can see.
        (self.proc / "11/exe").unlink()
        (self.proc / "11/exe").symlink_to(f"/{SECRET}/codex")
        # 12: storage counters became readable.
        (quiet / "io").write_text("read_bytes: 5\nwrite_bytes: 6\n")
        # 13: an exec between the two reads of the kept stat.
        namespace, done = monitor._namespace, []

        def exec_midway(directory, *rest):
            if not done and os.readlink(f"/proc/self/fd/{directory}").endswith("/13"):
                done.append(True)
                self.long_stat(13, code=12288)
            return namespace(directory, *rest)

        self.due_now(census)
        with (patch.object(monitor, "_namespace", exec_midway),
              patch.object(monitor, "_sample", wraps=monitor._sample) as sample):
            snap = self.observe(census)
        rows = self.rows(snap)
        self.assertEqual(sorted(c.args[3] for c in sample.call_args_list), [11, 13])
        self.assertEqual(snap["coverage"]["reasons"], ["partial_samples"])
        self.assertEqual((rows[11]["agent_label"], rows[11]["recognition"]["status"]), ("codex", "matched"))
        self.assertEqual(rows[12]["counters"]["read_bytes"], 5)
        self.assertEqual(census._entries[13].signature[1:4], (b"12288", b"12388", b"12488"))
        for pid in (11, 12, 13):
            self.assertEqual(rows[pid]["process_key"], first[pid]["process_key"])
            self.assertIsNotNone(rows[pid]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(census.descriptors, 6)

    def test_revalidation_stays_spread_after_a_gap(self):
        # 300 processes, 2 s ticks, 30 s period: the fair share is 20 revalidations per tick.
        count, fair = 300, 20
        for pid in range(100, 100 + count):
            self.node(pid)
        census = self.census()
        self.observe(census)

        def tick(seconds=2):
            due = {pid: entry.due for pid, entry in census._entries.items()}
            self.clock.return_value += (seconds - 2) * 10**9
            self.observe(census)
            self.assertEqual(len(census._entries), count)
            # Identification and revalidation are the only steps that set a new due time.
            return sum(entry.due != due[pid] for pid, entry in census._entries.items())

        runs = [[tick() for _ in range(30)]]
        for seconds in (45, 61):
            # Every process is overdue after the gap: each is checked once, then spread again.
            self.assertEqual(tick(seconds), count)
            runs.append([tick() for _ in range(45)])
        for ticks in runs:
            self.assertLessEqual(max(ticks), fair * 5 // 4, ticks)
            # Each process exactly once in every window of one period.
            self.assertEqual({sum(ticks[i:i + 15]) for i in range(len(ticks) - 14)}, {count}, ticks)

    def test_ownership_change_in_both_directions(self):
        self.node(11)
        census = self.census()
        self.observe(census)
        uid = os.getuid()
        with patch.object(monitor.os, "getuid", return_value=uid + 1):
            snap = self.observe(census)
        self.assertEqual(snap["processes"], [])
        self.assertEqual(snap["coverage"]["total_seen"], 0)
        self.assertEqual(census.descriptors, 0)
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            row = self.rows(self.observe(census))[11]
        sample.assert_called_once()
        self.assertEqual(row["coverage"]["reasons"], ["baseline"])
        # In all-readable scope a changed owner re-identifies the process.
        wide = self.census(scope="all-readable")
        self.observe(wide)
        real_stat = os.stat

        def other_owner(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == "11":
                values = list(info)
                values[stat.ST_UID] += 1
                return os.stat_result(values)
            return info

        with (patch.object(os, "stat", other_owner),
              patch.object(monitor, "_sample", wraps=monitor._sample) as sample):
            self.observe(wide)
        sample.assert_called_once()

    def test_boot_change_releases_everything(self):
        self.node(11)
        census = self.census()
        self.observe(census)
        self.boot.write_text("11111111-2222-3333-4444-555555555555")
        row = self.rows(self.observe(census))[11]
        self.assertEqual(row["coverage"]["reasons"], ["baseline"])
        with patch.object(monitor, "_boot", side_effect=["11111111-2222-3333-4444-555555555555", "changed"]):
            failed = self.observe(census)
        self.assertEqual((failed["processes"], failed["boot_id"]), ([], None))
        self.assertEqual(census.descriptors, 0)
        self.boot.unlink()
        missing_boot = self.observe(census)
        self.assertIn("boot_unavailable", missing_boot["coverage"]["reasons"])
        self.proc.rename(self.base / "hidden")
        missing_proc = self.observe(census)
        self.assertIn("proc_unavailable", missing_proc["coverage"]["reasons"])
        self.assertEqual(census.descriptors, 0)
        # A failed observation has no sums: unavailable, never zero.
        for snap in (failed, missing_boot, missing_proc):
            self.assertEqual((snap["coverage"]["totals"], snap["coverage"]["omitted"]), (None, None))

    def test_reset_close_and_interrupted_observation(self):
        self.node(11)
        self.node(12)
        census = self.census()
        self.observe(census)
        self.assertIsNotNone(self.rows(self.observe(census))[11]["metrics"]["cpu_percent_one_core"])
        census.reset()
        self.assertEqual(census.descriptors, 0)
        self.assert_unknown_rates(self.rows(self.observe(census))[11])
        for failure in (KeyboardInterrupt, RuntimeError):
            sample = monitor._sample

            def interrupt(root, directory, info, pid, *args):
                if pid == 12:
                    raise failure
                return sample(root, directory, info, pid, *args)

            census.reset()
            with patch.object(monitor, "_sample", interrupt), self.assertRaises(failure):
                self.observe(census)
            self.assertEqual(census.descriptors, 0)
            self.assertEqual(len(self.observe(census)["processes"]), 2)
        with census:
            pass
        self.assertEqual(census.descriptors, 0)
        with self.assertRaises(ValueError):
            census.observe()
        census.reset()
        census.close()

    def test_invalid_options(self):
        for kwargs in ({"scope": "other"}, {"rules": {}}, {"revalidate_seconds": 0},
                       {"revalidate_seconds": True}, {"revalidate_seconds": 3601}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.census(**kwargs)


class CensusViewTests(CensusFixture):
    """The view of every sampled entry (for the local session tiers) and the terminal field."""

    def set_tty(self, pid, value):
        path = self.proc / str(pid) / "stat"
        head, _, tail = path.read_text().rpartition(") ")
        fields = tail.split()
        fields[4] = str(value)  # stat field 7, tty_nr
        path.write_text(head + ") " + " ".join(fields) + "\n")

    def own_namespace(self, value=7):
        (self.proc / "self/ns").mkdir(parents=True, exist_ok=True)
        (self.proc / "self/ns/pid").symlink_to(f"pid:[{value}]")

    def assert_entry_matches_row(self, entry, row):
        self.assertEqual(
            (entry.pid, entry.ppid, entry.start_ticks, entry.process_key, entry.agent_label,
             entry.recognition_status, entry.recognition_source, entry.cpu_percent_one_core,
             entry.cpu_percent_machine, entry.rss_bytes, entry.threads_count, entry.read_bytes,
             entry.write_bytes),
            (row["pid"], row["ppid"], row["start_ticks"], row["process_key"], row["agent_label"],
             row["recognition"]["status"], row["recognition"]["source"],
             row["metrics"]["cpu_percent_one_core"], row["metrics"]["cpu_percent_machine"],
             row["metrics"]["rss_bytes"], row["metrics"]["threads_count"], row["counters"]["read_bytes"],
             row["counters"]["write_bytes"]))

    def test_terminal_decoding(self):
        def encode(major, minor):  # the kernel's new_encode_dev
            return (minor & 0xFF) | (major << 8) | ((minor & ~0xFF) << 12)

        self.assertEqual(encode(136, 21), 34837)  # the value seen for pts/21 on this machine
        cases = {b"0": None, b"34837": "pts/21", str(encode(136, 0)).encode(): "pts/0",
                 str(encode(136, 255)).encode(): "pts/255", str(encode(136, 256)).encode(): "pts/256",
                 str(encode(136, 4095)).encode(): "pts/4095",
                 # tty_nr is printed as an int, so minors from 2**19 up come out negative
                 str(encode(136, 2**19) - 2**32).encode(): "pts/524288",
                 str(encode(136, 2**20 - 1) - 2**32).encode(): "pts/1048575",
                 str(encode(4, 1)).encode(): None,  # /dev/tty1, a virtual console
                 str(encode(5, 0)).encode(): None,  # /dev/tty
                 str(encode(4, 64)).encode(): None,  # /dev/ttyS0
                 str(encode(128, 3)).encode(): None,  # a pty master is never a controlling terminal
                 str(encode(137, 0)).encode(): None,  # never assigned since every pts/N is (136, N)
                 b"": None, b"-": None, b"-0": None, b"+34837": None, b"34837.0": None, b"x": None,
                 str(2**32).encode(): None, b"1" * 11: None, b"-" + b"1" * 11: None}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(monitor._terminal(raw), expected)

    def test_view_lists_every_sampled_process_beyond_the_row_cap(self):
        self.own_namespace()
        self.node(10, comm="claude", exe="claude")
        for pid in range(11, 20):
            self.node(pid, parent=10, start=60 + pid, pages=pid)
        self.set_tty(10, 34837)
        census = self.census()
        self.assertIsNone(census.view())  # before the first observation
        with patch.object(monitor, "_MAX_ROWS", 4):
            self.observe(census)
            for pid in range(11, 20):
                self.node(pid, parent=10, start=60 + pid, pages=pid, user=150 + pid)
            snap = self.observe(census)
        view = census.view()
        self.assertIs(census.view(), view)  # built once per observation
        self.assertEqual(len(snap["processes"]), 4)
        self.assertEqual([entry.pid for entry in view.entries], list(range(10, 20)))
        rows = self.rows(snap)
        for entry in view.entries:
            self.assertIsInstance(entry, monitor.ViewEntry)
            self.assertEqual(entry.pid_namespace, 7)
            self.assertIs(entry.user, True)
            self.assertEqual(entry.terminal, "pts/21" if entry.pid == 10 else None)
            if entry.pid in rows:
                self.assert_entry_matches_row(entry, rows[entry.pid])
            else:
                self.assertEqual(entry.cpu_percent_one_core, (150 + entry.pid - 90) / 2)
                self.assertEqual(entry.rss_bytes, entry.pid * 4096)
        self.assertEqual((view.boot_id, view.scope, view.pid_namespace, view.complete, view.reasons),
                         (BOOT, "user", 7, True, ()))
        self.assertEqual((view.monotonic_ns, view.clock_ticks_per_second, view.logical_cpus),
                         (snap["monotonic_ns"], 100, 4))
        self.assertIsInstance(view.boot_ns, int)
        # The cap changes only the published rows, never the view.
        self.assertIn("row_limit", snap["coverage"]["reasons"])

    def test_view_equals_rows_and_leaves_rows_unchanged(self):
        self.own_namespace()
        self.varied_tree()
        rules = self.rules(ARGV_RULE, builtin=True)
        census, plain = self.census(rules=rules), self.census(rules=rules)
        for tick in range(3):
            self.node(10, comm="codex", exe="codex", user=100 * tick)
            snap, other = self.observe(census), plain.observe()
            view = census.view()
            # Asking for a view changes nothing in the published observation.
            for key in ("processes", "coverage"):
                self.assertEqual(snap[key], other[key])
            # Below the row cap the view holds the published rows, in PID order.
            rows = self.rows(snap)
            self.assertEqual([entry.pid for entry in view.entries], sorted(rows))
            for entry in view.entries:
                self.assert_entry_matches_row(entry, rows[entry.pid])
            self.assertFalse(view.complete)  # process 16 cannot be read
            self.assertIn("process_unreadable", view.reasons)

    def test_view_waits_for_an_observation_in_progress(self):
        # Another thread asking for a view during an observation gets that observation's view
        # once it is complete, never a view of nothing or of a half-recorded observation.
        import threading
        self.own_namespace()
        self.node(11)
        census = self.census()
        self.observe(census)
        first = census.view()
        seen, started = [], threading.Event()

        def ask():
            started.set()
            seen.append(census.view())
        asker = threading.Thread(target=ask)
        real = monitor._boot_clock

        def during_observation():
            asker.start()
            started.wait(5)
            asker.join(0.2)  # still blocked: the observation holds the census
            seen.append("observing" if asker.is_alive() else "returned early")
            return real()
        with patch.object(monitor, "_boot_clock", during_observation):
            self.observe(census)
        asker.join(5)
        self.assertEqual(seen[0], "observing")
        self.assertIs(seen[1], census.view())
        self.assertIsNot(seen[1], first)

    def test_view_is_immutable_and_follows_each_observation(self):
        self.own_namespace()
        self.node(11, threads=2)
        census = self.census()
        self.observe(census)
        first = census.view()
        self.set_tty(11, 34837)
        self.node(11, user=290, threads=5)
        self.set_tty(11, 34837 + 1)  # read through the kept stat descriptor
        self.observe(census)
        second = census.view()
        entry, = first.entries
        self.assertEqual((entry.threads_count, entry.cpu_percent_one_core, entry.terminal), (2, None, None))
        entry, = second.entries
        self.assertEqual((entry.threads_count, entry.cpu_percent_one_core, entry.terminal), (5, 100, "pts/22"))
        with self.assertRaises(AttributeError):
            entry.pid = 12
        with self.assertRaises(Exception):
            second.entries = ()
        census.reset()
        self.assertIsNone(census.view())
        census.close()
        with self.assertRaises(ValueError):
            census.view()

    def test_links_give_the_values_of_the_view(self):
        self.own_namespace()
        self.node(10, comm="claude", exe="claude")
        self.set_tty(10, 34837)
        for pid in range(11, 16):
            self.node(pid, parent=10, start=60 + pid, pages=pid)
        self.node(16, comm="codex", exe="codex", namespace=9)
        census = self.census()
        self.assertIsNone(census.links())  # before the first observation
        for user in (90, 190):
            self.node(12, parent=10, start=72, user=user, pages=12)
            self.observe(census)
            links = census.links()
            made = [links.full(item) for item in links.entries]
            again = links.full(links.entries[0])
            self.assertIs(again, made[0])  # one object per process
            self.assertEqual([(item.pid, item.ppid, item.start_ticks) for item in links.entries],
                             [item[:3] for item in made])
            view = census.view()  # built after the links: they do not need it
            self.assertEqual(tuple(made), view.entries)
            self.assertEqual({type(item) for item in made}, {monitor.ViewEntry})
            self.assertEqual(links.matched(), view.matched())
            self.assertEqual([item.pid for item in view.matched()], [10, 16])
            self.assertEqual([view.full(item) for item in view.entries], made)
            for name in ("boot_id", "scope", "monotonic_ns", "boot_ns", "clock_ticks_per_second", "logical_cpus",
                         "pid_namespace", "complete", "reasons"):
                self.assertEqual(getattr(links, name), getattr(view, name), name)

    def test_links_end_with_their_observation(self):
        # The census reuses its records. Links from an earlier observation refuse to answer; the
        # entries they returned keep their values.
        self.own_namespace()
        self.node(11, comm="claude", exe="claude", threads=2)
        census = self.census()
        steps = {"observe": lambda: self.observe(census), "reset": census.reset, "close": census.close}
        for name, step in steps.items():
            with self.subTest(step=name):
                self.observe(census)
                links = census.links()
                kept, = links.entries
                made, = links.matched()
                before = tuple(made)
                self.node(11, comm="claude", exe="claude", threads=9)
                step()
                for ask in (lambda: links.entries, links.matched, lambda: links.full(kept)):
                    with self.assertRaises(RuntimeError):
                        ask()
                self.assertEqual(tuple(made), before)
                self.node(11, comm="claude", exe="claude", threads=2)
        with self.assertRaises(ValueError):
            census.links()

    def test_links_of_a_failed_observation(self):
        self.own_namespace()
        self.node(11, comm="claude", exe="claude")
        census = self.census()
        self.observe(census)
        (self.proc / "sys/kernel/random/boot_id").write_text("")
        self.observe(census)
        links = census.links()
        self.assertEqual((links.boot_id, links.complete, list(links.entries), links.matched()),
                         (None, False, [], []))
        self.assertEqual(links.reasons, census.view().reasons)

    def test_view_costs_no_read_and_steady_ticks_read_only_kept_descriptors(self):
        self.own_namespace()
        for pid in range(11, 16):
            self.node(pid)
        census = self.census(revalidate_seconds=3600)
        names = ("open", "stat", "fstat", "pread", "read", "readlink", "scandir")
        self.observe(census)
        census.view()
        counts = []
        for _ in range(3):
            with contextlib.ExitStack() as stack:
                calls = {name: stack.enter_context(patch.object(os, name, wraps=getattr(os, name)))
                         for name in names}
                self.observe(census)
                observed = {name: mock.call_count for name, mock in calls.items()}
                links = census.links()
                for item in links.entries:
                    links.full(item)
                census.view()
                self.assertEqual({name: mock.call_count for name, mock in calls.items()}, observed)
            counts.append(observed)
        # Per tick: one by-name stat and one pread of stat and of io per process, the PID
        # listing and the boot ID twice. The own namespace was read once, at first sight.
        self.assertEqual(counts, [counts[0]] * 3)
        self.assertEqual((counts[0]["pread"], counts[0]["stat"], counts[0]["readlink"]), (10, 5, 0))

    def test_namespace_user_scope_and_failed_observations(self):
        uid = os.getuid()
        self.node(11, namespace=7)
        self.node(12, namespace=9)
        (self.node(13) / "ns/pid").unlink()
        self.node(14, uid=uid + 1)
        census, wide = self.census(), self.census(scope="all-readable")
        self.observe(census)
        self.assertIsNone(census.view().pid_namespace)  # no proc/self here
        self.own_namespace(9)
        census.reset()
        self.observe(census)
        view = census.view()
        self.assertEqual(view.pid_namespace, 9)
        self.assertEqual({e.pid: (e.pid_namespace, e.user) for e in view.entries},
                         {11: (7, True), 12: (9, True), 13: (None, True)})
        self.observe(wide)
        self.assertEqual({e.pid: e.user for e in wide.view().entries}, {11: True, 12: True, 13: True, 14: False})
        # Mixed UIDs are outside user scope; revalidation notices a change of the saved UID.
        (self.proc / "12/status").write_text(f"Uid:\t{uid}\t{uid}\t{uid + 1}\t{uid}\n")
        for entry in wide._entries.values():
            entry.due = 0
        self.observe(wide)
        self.assertEqual({e.pid: e.user for e in wide.view().entries}, {11: True, 12: False, 13: True, 14: False})
        # A failed observation gives an empty view without a boot ID.
        with patch.object(monitor, "_boot", side_effect=[BOOT, "changed"]):
            self.observe(census)
        view = census.view()
        self.assertEqual((view.boot_id, view.entries, view.complete, view.pid_namespace, view.boot_ns),
                         (None, (), False, None, None))
        self.proc.rename(self.base / "hidden")
        self.observe(census)
        self.assertEqual((census.view().boot_id, census.view().entries), (None, ()))
        self.assertIn("proc_unavailable", census.view().reasons)

    def deny_namespace(self, pid):
        ns = self.proc / str(pid) / "ns"
        ns.chmod(0o600)  # no search permission: the readlink of ns/pid fails with EACCES
        self.addCleanup(ns.chmod, 0o755)

    def with_status(self, pid, line, uid=None):
        uid = os.getuid() if uid is None else uid
        (self.proc / str(pid) / "status").write_text(f"Name:\t{SECRET}\nUid:" + f"\t{uid}" * 4 + "\n" + line)

    def own_status(self, line):
        (self.proc / "self").mkdir(exist_ok=True)
        (self.proc / "self/status").write_text("Name:\tmonitor\n" + line)

    def namespaces(self, census):
        self.observe(census)
        return {entry.pid: entry.pid_namespace for entry in census.view().entries}

    def test_a_denied_namespace_link_is_inferred_from_nspid(self):
        self.own_namespace(9)
        self.own_status("NSpid:\t4242\n")
        cases = {
            11: "NSpid:\t11\n",  # in the PID namespace of this procfs, like the monitor
            12: "NSpid:\t12\t5\n",  # in a child PID namespace
            13: "NSpid:\t99\n",  # one value, but not its PID
            14: "",  # no line
            15: "NSpid:\t15x\n",  # malformed
            16: "NSpid:\t16\nNSpid:\t16\n",  # repeated
            17: "NSpid:\n",  # empty
            19: "NSpid:\t19\tx\n",  # a malformed value after its PID
        }
        for pid, line in cases.items():
            self.node(pid, comm="codex", exe="codex", namespace=9)
            self.with_status(pid, line)
            self.deny_namespace(pid)
        self.node(18, comm="codex", exe="codex", namespace=9)
        self.with_status(18, "NSpid:\t18\n")
        (self.proc / "18/ns/pid").unlink()  # missing, not denied: stays unknown
        census = self.census()
        rows = self.rows(self.observe(census))
        self.assertEqual({entry.pid: entry.pid_namespace for entry in census.view().entries},
                         {11: 9, **{pid: None for pid in range(12, 20)}})
        # The reference path follows the same rule; the denied link is no gap once inferred.
        reference = self.rows(self.snap())
        for pid in range(11, 20):
            self.assertEqual((rows[pid]["process_key"], rows[pid]["coverage"]["reasons"]),
                             (reference[pid]["process_key"], reference[pid]["coverage"]["reasons"]))
            self.assertEqual("namespace_unavailable" in rows[pid]["coverage"]["reasons"], pid != 11)
        # The monitor's own NSpid line must show one value, and its own link must be readable.
        for line in ("NSpid:\t4242\t1\n", "", "NSpid:\tx\n"):
            self.own_status(line)
            census.reset()
            self.assertIsNone(self.namespaces(census)[11])
            self.assertIn("namespace_unavailable", self.rows(self.snap())[11]["coverage"]["reasons"])
        (self.proc / "self/status").unlink()
        census.reset()
        self.assertIsNone(self.namespaces(census)[11])
        self.own_status("NSpid:\t4242\n")
        (self.proc / "self/ns/pid").unlink()
        census.reset()
        self.assertIsNone(self.namespaces(census)[11])
        self.own_namespace(9)
        census.reset()
        self.assertEqual(self.namespaces(census)[11], 9)

    def test_only_a_denial_lets_nspid_decide(self):
        self.own_namespace(9)
        self.own_status("NSpid:\t4242\n")
        self.node(11, comm="codex", exe="codex", namespace=9)
        self.with_status(11, "NSpid:\t11\n")
        real = os.readlink

        def failing(code):
            def readlink(path, *args, **kwargs):
                if path == "pid":
                    raise OSError(code, os.strerror(code))
                return real(path, *args, **kwargs)
            return readlink

        for code, expected in ((errno.EPERM, 9), (errno.EACCES, 9), (errno.EIO, None),
                               (errno.ENOENT, None), (errno.EINVAL, None)):
            with self.subTest(errno.errorcode[code]), patch.object(monitor.os, "readlink", failing(code)):
                census = self.census()
                row = self.rows(self.observe(census))[11]
                self.assertEqual({e.pid: e.pid_namespace for e in census.view().entries}, {11: expected})
                self.assertEqual("namespace_unavailable" in row["coverage"]["reasons"], expected is None)
                self.assertEqual(self.rows(self.snap())[11]["process_key"], row["process_key"])

    def test_a_process_that_becomes_non_dumpable_keeps_its_key(self):
        self.own_namespace(9)
        self.own_status("NSpid:\t4242\n")
        self.node(11, comm="codex", exe="codex", namespace=9)
        self.with_status(11, "NSpid:\t11\n")
        census = self.census()
        key = self.rows(self.observe(census))[11]["process_key"]
        self.assertEqual(self.rows(self.snap())[11]["process_key"], key)
        self.deny_namespace(11)
        self.assertEqual(self.rows(self.snap())[11]["process_key"], key)
        # The census's periodic recheck reaches the same namespace: no new identification.
        for entry in census._entries.values():
            entry.due = 0
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            rows = self.rows(self.observe(census))
        self.assertEqual((sample.call_count, rows[11]["process_key"]), (0, key))
        self.assertEqual(census.view().entries[0].pid_namespace, 9)
        # A process in a child namespace whose link is denied is rechecked as unknown, and
        # its key keeps the unknown namespace across the recheck as well.
        self.node(12, comm="codex", exe="codex", namespace=9)
        self.with_status(12, "NSpid:\t12\t3\n")
        self.deny_namespace(12)
        first = self.rows(self.observe(census))[12]["process_key"]
        for entry in census._entries.values():
            entry.due = 0
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            rows = self.rows(self.observe(census))
        self.assertEqual((sample.call_count, rows[12]["process_key"]), (0, first))
        self.assertEqual({e.pid: e.pid_namespace for e in census.view().entries}, {11: 9, 12: None})

    def test_capped_listing_makes_the_view_incomplete(self):
        self.own_namespace()
        for pid in range(11, 15):
            self.node(pid)
        census = self.census()
        with patch.object(monitor, "_MAX_PIDS", 3):
            self.observe(census)
        view = census.view()
        self.assertEqual((len(view.entries), view.complete, view.reasons), (3, False, ("pid_limit",)))
        # An exit during the scan is not a gap in the view.
        real = monitor._pids
        with patch.object(monitor, "_pids", lambda root, issues: real(root, issues) + [99]):
            self.observe(census)
        self.assertEqual((census.view().complete, census.view().reasons), (True, ("process_changed",)))


class CensusDescriptorTests(CensusFixture):
    def test_budget_fallback_samples_with_transient_opens(self):
        for pid in (11, 12, 13):
            self.node(pid)
        reference = self.snap()["processes"]
        with patch.object(monitor, "_descriptor_budget", return_value=3):
            census = self.census()
        self.clock.return_value -= 2 * 10**9
        self.assertEqual(self.observe(census)["processes"], reference)
        self.assertEqual(census.descriptors, 2)
        for pid in (11, 12, 13):
            self.node(pid, user=190)
        with patch.object(monitor, "_sample", wraps=monitor._sample) as sample:
            snap = self.observe(census)
        self.assertEqual(sorted(c.args[3] for c in sample.call_args_list), [12, 13])
        self.assertEqual([row["metrics"]["cpu_percent_one_core"] for row in snap["processes"]], [50] * 3)
        # A freed slot is taken by a process that was sampled transiently.
        shutil.rmtree(self.proc / "11")
        self.observe(census)
        self.assertEqual(census.descriptors, 2)
        self.assertIsNotNone(census._entries[12].stat_fd)

    def test_descriptor_exhaustion_falls_back_without_leaks(self):
        for pid in (11, 12):
            self.node(pid)
        census = self.census()
        real, attempts = fcntl.fcntl, []

        def no_high_numbers(fd, command, *args):
            if command == fcntl.F_DUPFD_CLOEXEC:
                attempts.append(fd)
                raise OSError(errno.EMFILE, "exhausted")
            return real(fd, command, *args)

        before = len(os.listdir("/proc/self/fd"))
        with patch.object(fcntl, "fcntl", no_high_numbers):
            for _ in range(2):
                snap = self.observe(census)
        self.assertEqual(len(attempts), 2)  # one failed attempt per observation, not one per process
        self.assertEqual(len(snap["processes"]), 2)
        self.assertEqual(census.descriptors, 0)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        self.assertEqual(census._budget, 0)
        # The budget is lowered for the rest of one observation only.
        self.observe(census)
        self.assertEqual(census.descriptors, 4)
        self.assertEqual(census._budget, census._limit)

    def test_interrupt_while_keeping_or_releasing_leaks_nothing(self):
        self.node(11)
        census = self.census()
        real_close, real_fcntl, armed = os.close, fcntl.fcntl, []

        def dup(fd, command, *args):
            result = real_fcntl(fd, command, *args)
            if command == fcntl.F_DUPFD_CLOEXEC and not armed:
                armed.append(result)
            return result

        def close(fd):
            real_close(fd)
            if len(armed) == 1:  # the temporary descriptor of the first kept one
                armed.append(fd)
                raise KeyboardInterrupt

        before = len(os.listdir("/proc/self/fd"))
        with (patch.object(fcntl, "fcntl", dup), patch.object(os, "close", close),
              self.assertRaises(KeyboardInterrupt)):
            census.observe()
        self.assertEqual(len(armed), 2)
        self.assertEqual((census.descriptors, len(os.listdir("/proc/self/fd"))), (0, before))

        class Interrupting(set):
            def discard(self, fd):
                super().discard(fd)
                raise KeyboardInterrupt

        self.observe(census)
        kept = sorted(census._open)
        census._open = Interrupting(kept)
        try:
            with self.assertRaises(KeyboardInterrupt):
                census._release(kept[0])
        finally:
            census._open = set(census._open)
        self.assertEqual(census._open, set(kept[1:]))
        self.assertEqual(len(os.listdir("/proc/self/fd")), before + len(kept) - 1)

    def test_soft_limit_is_raised_only_as_far_as_needed(self):
        need = monitor._KEPT_FLOOR + 2 * monitor._MAX_PIDS + monitor._KEPT_HEADROOM
        infinity = monitor.resource.RLIM_INFINITY
        for limits, raised, budget in (
                ((1024, 4096), (4096, 4096), 4096 - monitor._KEPT_FLOOR - monitor._KEPT_HEADROOM),
                ((1024, infinity), (need, infinity), 2 * monitor._MAX_PIDS),
                ((1024, 1024), None, 0),
                ((2**20, 2**20), None, 2 * monitor._MAX_PIDS),
                ((infinity, infinity), None, 2 * monitor._MAX_PIDS)):
            with (self.subTest(limits=limits),
                  patch.object(monitor.resource, "getrlimit", return_value=limits),
                  patch.object(monitor.resource, "setrlimit") as setrlimit):
                self.assertEqual(monitor._descriptor_budget(), budget)
                if raised:
                    setrlimit.assert_called_once_with(monitor.resource.RLIMIT_NOFILE, raised)
                else:
                    setrlimit.assert_not_called()
        with (patch.object(monitor.resource, "getrlimit", return_value=(2048, 8192)),
              patch.object(monitor.resource, "setrlimit", side_effect=ValueError)):
            self.assertEqual(monitor._descriptor_budget(), 2048 - monitor._KEPT_FLOOR - monitor._KEPT_HEADROOM)
        with patch.object(monitor.resource, "getrlimit", side_effect=OSError):
            self.assertEqual(monitor._descriptor_budget(), 0)


LOW_LIMIT_CHILD = r"""
import json, os, resource, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from wsl_resource import process_monitor as monitor

SOFT, FILLED = 1600, 1300
with tempfile.TemporaryDirectory() as tmp:
    proc = Path(tmp) / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("00000000-1111-2222-3333-444444444444")
    fields = ["S", "1"] + ["0"] * 15 + ["1", "0", "50", "0", "4"]
    for pid in range(100, 140):
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "stat").write_text(f"{pid} (app) " + " ".join(fields) + "\n")
        (proc / str(pid) / "status").write_text("Uid:" + f"\t{os.getuid()}" * 4 + "\n")
        (proc / str(pid) / "io").write_text("read_bytes: 1\nwrite_bytes: 2\n")
    resource.setrlimit(resource.RLIMIT_NOFILE, (SOFT, SOFT))  # also the hard limit: no raise
    census = monitor.Census(proc_root=proc)
    reference = monitor.probe_processes(proc_root=proc)
    filler = []  # the rest of this process now holds every number below FILLED
    while (fd := os.open(os.devnull, os.O_RDONLY)) < FILLED:
        filler.append(fd)
    os.close(fd)
    snaps = [census.observe() for _ in range(2)]
    result = {
        "budget": census._limit, "kept": census.descriptors, "highest": max(census._open),
        "free": SOFT - (len(os.listdir("/proc/self/fd")) - 1),
        "sampled": [snap["coverage"]["sampled"] for snap in snaps],
        "reasons": sorted(set().union(*(snap["coverage"]["reasons"] for snap in snaps))),
        "transient": sum(entry.stat_fd is None for entry in census._entries.values()),
        "first_equals_reference": snaps[0]["processes"] == reference["processes"],
    }
    for fd in filler:
        os.close(fd)
    census.observe()  # the other descriptors are gone: the census keeps them all again
    result["kept_after_release"] = census.descriptors
    census.close()
print(json.dumps(result))
"""


class CensusDescriptorLimitTests(unittest.TestCase):
    def test_lowered_soft_limit_leaves_headroom_to_the_process(self):
        # A real RLIMIT_NOFILE of 1600 in a child process whose other descriptors
        # already take every number below 1300. The census budget (1600 - 1024 - 256
        # = 320) assumes they stay below 1024, so only the per-descriptor guard keeps
        # 256 numbers free: it keeps numbers below 1344 only (the scan's transient
        # descriptors share that range) and samples the other processes with
        # transient opens. Without the guard it kept 80, up to 1382.
        root = Path(__file__).resolve().parents[1]
        child = subprocess.run([sys.executable, "-B", "-c", LOW_LIMIT_CHILD, str(root)],
                               capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        result = json.loads(child.stdout)
        self.assertEqual(result["budget"], 320)
        self.assertLess(result["highest"], 1600 - monitor._KEPT_HEADROOM)
        self.assertGreaterEqual(result["free"], monitor._KEPT_HEADROOM)
        self.assertTrue(30 <= result["kept"] <= 44 and result["kept"] % 2 == 0, result)
        self.assertEqual((result["sampled"], result["transient"]), ([40, 40], 40 - result["kept"] // 2))
        self.assertTrue(result["first_equals_reference"])
        self.assertEqual(result["kept_after_release"], 80)  # no reset() needed (review P2)
        self.assertFalse({"process_changed", "process_unreadable", "boot_changed"} & set(result["reasons"]))


class CensusSelectionTests(CensusFixture):
    def test_selection_and_totals_above_the_cap(self):
        # 2 agents and 40 other processes; cap 18 leaves 16 slots: 8 by CPU, 4 by RSS,
        # 2 by storage I/O and 2 by lowest PID.
        self.node(900, comm="codex")
        self.node(901, comm="claude")
        others = range(100, 140)
        for pid in others:
            self.node(pid, pages=1)
        census = self.census()
        with patch.object(monitor, "_MAX_ROWS", 18):
            first = self.observe(census)
            totals = first["coverage"]["totals"]
            self.assertEqual((totals["count"], totals["cpu_percent_one_core"]), (42, None))
            self.assertEqual(totals["missing"], {"cpu_percent_one_core": 42, "rss_bytes": 0, "threads_count": 0})
            self.assertEqual(totals["rss_bytes"], 42 * 4096 + 2 * 3 * 4096)
            cpu = {pid: (pid * 7) % 40 for pid in others}  # distinct CPU deltas
            for pid in others:
                self.node(pid, user=90 + cpu[pid], pages=1 + (pid % 9 == 0) * (pid - 90),
                          read=120 + (pid % 5 == 0) * (pid - 100) * 1000)
            snap = self.observe(census)
        pids = [row["pid"] for row in snap["processes"]]
        top_cpu = sorted(others, key=lambda pid: (-cpu[pid], pid))[:8]
        remaining = [pid for pid in others if pid not in top_cpu]
        top_rss = sorted(remaining, key=lambda pid: (-(1 + (pid % 9 == 0) * (pid - 90)), pid))[:4]
        remaining = [pid for pid in remaining if pid not in top_rss]
        top_io = sorted(remaining, key=lambda pid: (-((pid % 5 == 0) * (pid - 100) * 1000), pid))[:2]
        remaining = [pid for pid in remaining if pid not in top_io]
        expected = [900, 901] + sorted(top_cpu + top_rss + top_io + remaining[:2])
        self.assertEqual(pids, expected)
        coverage = snap["coverage"]
        self.assertEqual((coverage["sampled"], coverage["returned"]), (42, 18))
        self.assertTrue(coverage["truncated"])
        self.assertIn("row_limit", coverage["reasons"])
        listed = sum(cpu[pid] for pid in pids if pid in cpu) / 2
        self.assertEqual(coverage["totals"]["count"], 42)
        self.assertAlmostEqual(coverage["totals"]["cpu_percent_one_core"], sum(cpu.values()) / 2)
        self.assertEqual(coverage["omitted"]["count"], 24)
        self.assertAlmostEqual(coverage["omitted"]["cpu_percent_one_core"], sum(cpu.values()) / 2 - listed)
        self.assertEqual(coverage["omitted"]["missing"]["cpu_percent_one_core"], 0)
        self.assertEqual(coverage["totals"]["threads_count"], 42 * 3)

    def test_totals_sum_known_values_and_count_the_missing(self):
        # A total is the exact sum of the values that exist; missing counts the rest, so the
        # sum is a lower bound. Null only when no process has a value.
        self.node(11)
        self.node(12)
        census = self.census()
        first = self.observe(census)["coverage"]["totals"]
        self.assertEqual((first["count"], first["cpu_percent_one_core"]), (2, None))
        self.assertEqual(first["missing"]["cpu_percent_one_core"], 2)
        self.node(11, user=190)
        self.node(12, user=140)
        self.node(13)  # new: no rate yet
        self.node(14, pages=2**63)  # new, and its RSS is out of range
        with patch.object(monitor, "_MAX_ROWS", 2):
            snap = self.observe(census)
        totals, omitted = snap["coverage"]["totals"], snap["coverage"]["omitted"]
        self.assertEqual(totals, {
            "count": 4, "cpu_percent_one_core": 75.0, "rss_bytes": 3 * 4 * 4096, "threads_count": 12,
            "missing": {"cpu_percent_one_core": 2, "rss_bytes": 1, "threads_count": 0}})
        self.assertEqual([row["pid"] for row in snap["processes"]], [11, 12])
        self.assertEqual(omitted, {
            "count": 2, "cpu_percent_one_core": None, "rss_bytes": 4 * 4096, "threads_count": 6,
            "missing": {"cpu_percent_one_core": 2, "rss_bytes": 1, "threads_count": 0}})
        # Nothing to add is an exact zero, not an unknown.
        self.assertEqual(monitor._totals([]), {
            "count": 0, "cpu_percent_one_core": 0, "rss_bytes": 0, "threads_count": 0,
            "missing": {"cpu_percent_one_core": 0, "rss_bytes": 0, "threads_count": 0}})

    def test_agents_alone_can_fill_the_cap(self):
        for pid in (30, 20, 10):
            self.node(pid, comm="codex")
        self.node(15, comm="codex", exe="claude")
        self.node(5)
        with patch.object(monitor, "_MAX_ROWS", 3):
            snap = self.observe(self.census())
        self.assertEqual([row["pid"] for row in snap["processes"]], [10, 20, 30])
        self.assertEqual(snap["coverage"]["omitted"]["count"], 2)


@unittest.skipUnless(switch("LIVE_TESTS") == "1", "opt in to a live /proc census check")
class LiveCensusTests(unittest.TestCase):
    """Idle children forked by this test are the only processes it creates or signals."""

    def setUp(self):
        self.children = []
        self.addCleanup(self.reap)

    def reap(self):
        for pid in self.children:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in self.children:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass

    def fork(self, action=None):
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(writer)
                if os.read(reader, 1) and action:
                    action()
                while True:
                    signal.pause()
            finally:
                os._exit(0)
        os.close(reader)
        self.children.append(pid)
        return pid, writer

    def test_live_first_observation_equals_reference_and_tracks_changes(self):
        libc = ctypes.CDLL(None, use_errno=True)
        idle, _ = self.fork()
        quiet, hide = self.fork(lambda: libc.prctl(4, 0, 0, 0, 0))  # PR_SET_DUMPABLE 0
        execs, go = self.fork(lambda: os.execv("/bin/sleep", ["sleep", "60"]))
        time.sleep(0.2)
        reference = monitor.probe_processes()
        census = monitor.Census()
        self.addCleanup(census.close)
        first = census.observe()
        ours = {row["pid"]: row for row in first["processes"] if row["pid"] in self.children}
        self.assertEqual(set(ours), set(self.children))
        expected = {row["pid"]: row for row in reference["processes"] if row["pid"] in self.children}
        self.assertEqual(ours, expected)
        self.assertGreaterEqual(min(census._open), monitor._KEPT_FLOOR)
        kept = census.descriptors

        os.write(hide, b"x")
        os.write(go, b"x")
        os.kill(idle, signal.SIGKILL)
        os.waitpid(idle, 0)
        self.children.remove(idle)
        time.sleep(0.3)
        rows = {row["pid"]: row for row in census.observe()["processes"]}
        self.assertNotIn(idle, rows)
        self.assertEqual((rows[execs]["comm"], rows[execs]["exe_basename"]), ("sleep", "sleep"))
        self.assertEqual(rows[execs]["process_key"], ours[execs]["process_key"])
        self.assertIsNone(rows[quiet]["counters"]["read_bytes"])  # io needs ptrace access now
        self.assertLessEqual(census.descriptors, kept - 2)


if __name__ == "__main__":
    unittest.main()
