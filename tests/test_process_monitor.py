"""Synthetic procfs and rule files only. No live process, provider or controller."""

import copy
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from delta_resource import process_monitor as monitor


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
        self.assertEqual({c.args[1] for c in read.call_args_list}, {"stat", "status", "boot_id", "io"})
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
            self.assertEqual({c.args[1] for c in read.call_args_list}, {"boot_id"})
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


if __name__ == "__main__":
    unittest.main()
