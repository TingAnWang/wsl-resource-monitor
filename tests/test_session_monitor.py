"""Offline Orca metadata and procfs fixtures. No real sessions or services."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from delta_resource import session_monitor as monitor


BOOT = "00000000-1111-2222-3333-444444444444"
PRIVATE = "fixture-private-preview"


def envelope(kind, rows):
    return {"ok": True, "result": {
        "hostScope": {"hostIds": ["local"], "omittedHostIds": []},
        "truncated": False, kind + "s": rows,
    }}


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name)
        self.boot = self.proc / "sys/kernel/random/boot_id"
        self.boot.parent.mkdir(parents=True)
        self.boot.write_text(BOOT)
        self.namespace("self")
        self.agents, self.terminals = [], []
        self.metadata = {"agent": envelope("agent", self.agents),
                         "terminal": envelope("terminal", self.terminals)}
        self.add_session("main")
        self.node(50)
        self.query = self.enterContext(patch.object(
            monitor, "_query", side_effect=lambda _, kind, **options: self.metadata[kind]))
        self.enterContext(patch.object(monitor.os, "cpu_count", return_value=4))
        self.enterContext(patch.object(monitor.os, "sysconf", side_effect={
            "SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.__getitem__))
        self.clock = self.enterContext(patch.object(monitor.time, "monotonic_ns", return_value=10**9))

    def namespace(self, pid, ns=200):
        path = self.proc / str(pid) / "ns/pid"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.symlink_to(f"pid:[{ns}]")

    def add_session(self, name):
        self.agents.append({
            "agent": "codex", "kind": "terminal", "orcaSessionId": name,
            "hostId": "local", "paneKey": "tab:" + name, "worktreeId": "tree",
            "state": "done", "title": PRIVATE, "lastMessage": PRIVATE,
        })
        self.terminals.append({
            "handle": "term_" + name, "tabId": "tab", "leafId": name,
            "executionHostId": "local", "incarnationId": "inc_" + name,
            "connected": True, "verdict": "live", "agentIdentity": "codex",
            "worktreeId": "tree", "preview": PRIVATE,
        })

    def node(self, pid, name="main", *, ppid=1, start=30, user=60, system=4,
             rss=5, threads=3, comm="codex", group="/init.scope", uid=None):
        d = self.proc / str(pid)
        self.namespace(pid)
        fields = ["0"] * 22
        fields[0], fields[1] = "S", str(ppid)
        fields[11:13] = [str(user), str(system)]
        fields[17], fields[19], fields[21] = str(threads), str(start), str(rss)
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
        uid = os.getuid() if uid is None else uid
        (d / "status").write_text("Uid:" + f"\t{uid}" * 4 + "\n")
        (d / "cgroup").write_text("0::" + group + "\n")
        (d / "environ").write_bytes((
            f"VALUE={PRIVATE}\0ORCA_TERMINAL_HANDLE=term_{name}\0"
            f"ORCA_PANE_KEY=tab:{name}\0ORCA_WORKTREE_ID=tree\0").encode())
        return d

    def snap(self, previous=None):
        self.clock.return_value += 2 * 10**9
        result = monitor.probe_sessions(previous, proc_root=self.proc, orca_cli=sys.executable)
        self.assertNotIn(PRIVATE, json.dumps(result, allow_nan=False))
        self.assertNotIn(PRIVATE, monitor.render_status(result))
        for row in result["sessions"]:
            self.assertIsNone(row["metrics"]["gpu_memory_bytes"])
            self.assertEqual(row["control_mode"], "observe_only")
        return result

    def row(self, previous=None):
        return self.snap(previous)["sessions"][0]

    def unknown(self, reason):
        row = self.row()
        self.assertIn(reason, row["coverage"]["reasons"])
        self.assertIsNone(row["instance_key"])
        self.assertIsNone(row["root"])
        self.assertEqual(row["members"], [])
        self.assertIsNone(row["metrics"]["process_count"])
        self.assertIsNone(row["metrics"]["rss_bytes_sampled_sum"])


class TreeTests(Fixture):
    def test_deltas_and_rss(self):
        self.node(11, comm="client ) task", ppid=50, threads=2, rss=2)
        self.node(21, comm="child", ppid=11, rss=4)
        self.node(22, comm="unrelated", rss=100)
        first = self.snap()
        row = first["sessions"][0]
        self.assertEqual(row["session_key"], "orca:main")
        self.assertEqual(row["root"]["pid"], 50)
        self.assertEqual(row["mapping_status"], "verified")
        self.assertEqual(row["metrics"]["process_count"], 3)
        self.assertEqual(row["metrics"]["threads_count"], 8)
        self.assertEqual(row["metrics"]["rss_bytes_sampled_sum"], 11 * 4096)
        self.assertIsNone(row["metrics"]["cpu_percent_one_core"])
        self.assertIsNone(row["metrics"]["cpu_delta_seconds"])
        self.assertEqual(row["members"][0]["cpu_ticks"], 64)
        self.assertNotIn("/init.scope", json.dumps(first))
        self.node(50, user=150)
        self.node(11, comm="client ) task", ppid=50, system=14)
        self.node(21, comm="child", ppid=11, user=260)
        second = self.snap(first)
        metrics = second["sessions"][0]["metrics"]
        self.assertEqual(metrics["interval_start_monotonic_ns"], first["monotonic_ns"])
        self.assertEqual(metrics["interval_end_monotonic_ns"], second["monotonic_ns"])
        self.assertEqual(metrics["interval_seconds"], 2)
        self.assertEqual(metrics["cpu_delta_seconds"], 3)
        self.assertEqual(metrics["cpu_percent_one_core"], 150)
        self.assertEqual(metrics["cpu_percent_machine"], 37.5)
        self.assertEqual(self.row(second)["metrics"]["cpu_delta_seconds"], 0)
        self.assertIn("observe only", monitor.render_status(second))
        self.assertIn("150.0", monitor.render_status(second))

    def test_agent_parent_is_above_numerically_lower_pid(self):
        self.node(11, ppid=50)
        self.assertEqual(self.row()["root"]["pid"], 50)
        self.node(80)
        self.unknown("multiple_roots")
        self.node(80, comm="claude")
        self.unknown("identity_conflict")

    def test_unrelated_shared_cgroup_does_not_imply_ownership(self):
        self.node(20, name="other")
        self.assertEqual(self.row()["metrics"]["process_count"], 1)
        self.node(50, comm="codex-code-mode")
        self.unknown("no_local_root")

    def test_nested_sessions_are_inclusive(self):
        self.add_session("worker")
        self.node(70, name="worker", ppid=50)
        self.node(20, comm="child", ppid=70)
        sample = self.snap()
        self.assertTrue(sample["coverage"]["overlap"])
        self.assertEqual([r["metrics"]["process_count"] for r in sample["sessions"]], [3, 2])
        for row in sample["sessions"]:
            self.assertTrue(row["coverage"]["overlap"])
            self.assertIn("nested_overlap", row["coverage"]["reasons"])

    def test_changed_instance_rejects_cpu(self):
        first = self.snap()
        for mutation in (lambda: self.node(50, start=31),
                         lambda: self.node(50, group="/other"),
                         lambda: self.terminals[0].update(incarnationId="other"),
                         lambda: self.boot.write_text("99999999-1111-2222-3333-444444444444")):
            mutation()
            after = self.snap(first)
            a, b = first["sessions"][0], after["sessions"][0]
            self.assertEqual(a["session_key"], b["session_key"])
            self.assertNotEqual(a["instance_key"], b["instance_key"])
            self.assertIsNone(b["metrics"]["cpu_delta_seconds"])
            self.assertIn("instance_changed", b["coverage"]["reasons"])
            first = after

    def test_counter_reset_and_recovery(self):
        first = self.snap()
        self.node(50, user=59)
        second = self.snap(first)
        row = second["sessions"][0]
        self.assertTrue(row["coverage"]["cpu_reset"])
        self.assertIsNone(row["metrics"]["cpu_delta_seconds"])
        self.node(50, user=60)
        self.assertEqual(self.row(second)["metrics"]["cpu_delta_seconds"], 0.01)

    def test_churn_and_child_pid_reuse(self):
        before = self.snap()
        for change in (lambda: self.node(80, ppid=50, comm="sh"),
                       lambda: self.node(80, ppid=50, comm="sh", start=90),
                       lambda: self.node(80, ppid=50, comm="sh", start=90, group="/moved"),
                       lambda: shutil.rmtree(self.proc / "80")):
            change()
            after = self.snap(before)
            row = after["sessions"][0]
            self.assertTrue(row["coverage"]["membership_changed"])
            self.assertIsNone(row["metrics"]["cpu_percent_one_core"])
            self.assertIsNone(row["metrics"]["cpu_delta_seconds"])
            before = after

    def test_reparenting_and_mid_read_change(self):
        self.node(21, ppid=50, comm="sh")
        original = monitor._sample

        def move_child(proc, item, *args):
            if item.pid == 21:
                self.node(21, comm="sh", ppid=1)
            return original(proc, item, *args)

        with patch.object(monitor, "_sample", side_effect=move_child):
            row = self.row()
            self.assertIn("member_changed", row["coverage"]["reasons"])
            self.assertIsNone(row["metrics"]["process_count"])
        with patch.object(monitor, "_cgroup", side_effect=["old", "new"]):
            self.unknown("root_changed")

    def test_invalid_clock_and_missing_baseline(self):
        first = self.snap()
        first["monotonic_ns"] += 2 * 10**9
        self.assertIn("invalid_interval", self.row(first)["coverage"]["reasons"])
        del first["sessions"][0]["members"][0]["cpu_ticks"]
        self.assertIn("partial_baseline", self.row(first)["coverage"]["reasons"])
        self.assertIsNone(self.row({"sessions": None})["metrics"]["cpu_delta_seconds"])

    def test_missing_counters_are_unknown(self):
        before = self.snap()
        self.node(50, user="?", rss=-1, threads=0)
        row = self.row(before)
        self.assertIn("missing_counters", row["coverage"]["reasons"])
        for key in ("cpu_percent_one_core", "threads_count", "rss_bytes_sampled_sum"):
            self.assertIsNone(row["metrics"][key])
        self.assertEqual(row["metrics"]["process_count"], 1)

    def test_namespace_and_uid(self):
        self.namespace(50, 300)
        self.unknown("pid_namespace_mismatch")
        self.node(50, uid=os.getuid() + 1)
        with patch.object(monitor, "_environment") as env:
            self.unknown("unreadable_identity")
            env.assert_not_called()
        self.node(50)
        with patch.object(os, "getuid", return_value=os.getuid() + 1), \
                patch.object(monitor, "_environment") as env:
            self.unknown("no_local_root")
            env.assert_not_called()

    def test_proc_access_and_identity_gaps(self):
        with patch.object(monitor, "_environment", side_effect=PermissionError):
            self.unknown("unreadable_identity")
        with patch.object(os, "scandir", side_effect=PermissionError):
            self.unknown("census_incomplete")
        with patch.object(monitor, "_boot", side_effect=[BOOT, None]):
            self.unknown("boot_unavailable")
        (self.proc / "50/cgroup").unlink()
        self.unknown("root_changed")
        self.boot.write_text("bad")
        self.unknown("boot_unavailable")

    def test_bounded_tree_and_census(self):
        self.node(12, ppid=50, comm="sh")
        with patch.object(monitor, "_MAX_MEMBERS", 1):
            limited = self.snap()
            self.assertTrue(limited["coverage"]["truncated"])
            row = limited["sessions"][0]
            self.assertEqual(len(row["members"]), 1)
            self.assertIsNone(row["metrics"]["rss_bytes_sampled_sum"])
            self.assertIsNone(self.row(limited)["metrics"]["cpu_delta_seconds"])
        for bound in ("_MAX_PIDS", "_MAX_ROOTS"):
            with patch.object(monitor, bound, 0):
                self.assertTrue(self.snap()["coverage"]["truncated"])
                self.unknown("census_incomplete")

    def test_total_member_limit_and_foreign_child_namespace(self):
        self.add_session("worker")
        self.node(70, name="worker")
        with patch.object(monitor, "_MAX_TOTAL_MEMBERS", 1):
            sample = self.snap()
            self.assertTrue(sample["coverage"]["truncated"])
            self.assertIsNone(sample["sessions"][1]["root"])
            self.assertEqual(sum(len(r["members"]) for r in sample["sessions"]), 1)
        self.node(80, ppid=50, comm="nested")
        self.namespace(80, 301)
        row = self.row()
        self.assertIn("pid_namespace_mismatch", row["coverage"]["reasons"])
        self.assertIsNone(row["metrics"]["process_count"])

    def test_unknown_cpu_count_preserves_one_core_rate(self):
        previous = self.snap()
        self.node(50, user=80)
        with patch.object(monitor.os, "cpu_count", return_value=None):
            row = self.row(previous)
        self.assertEqual(row["metrics"]["cpu_percent_one_core"], 10)
        self.assertIsNone(row["metrics"]["cpu_percent_machine"])
        self.assertIn("cpu_count_unavailable", row["coverage"]["reasons"])

    def test_unreadable_second_root_cannot_be_ignored(self):
        self.node(80)
        (self.proc / "80/environ").unlink()
        self.unknown("unreadable_identity")
        (self.proc / "80/stat").write_text("incomplete")
        self.unknown("census_incomplete")


class MetadataTests(Fixture):
    def test_without_session_id(self):
        for agents in (self.agents, []):
            self.agents[0].pop("orcaSessionId", None)
            self.metadata["agent"] = envelope("agent", agents)
            row = self.row()
            self.assertEqual(row["session_key"], "terminal:term_main")
            self.assertEqual(row["mapping_source"], "orca_terminal_and_procfs")
            self.assertIsNone(row["orca_session_id"])

    def test_pane_worktree_and_incarnation_conflicts(self):
        self.terminals[0]["worktreeId"] = "different"
        self.unknown("identity_conflict")
        self.terminals[0]["worktreeId"] = "tree"
        path = self.proc / "50/environ"
        original = path.read_bytes()
        for data in (original + b"ORCA_TERMINAL_INCARNATION_ID=old\0",
                     original.replace(b"tab:main", b"other:main"),
                     original + b"ORCA_SESSION_ID=old\0",
                     original + b"ORCA_EXECUTION_HOST_ID=another\0"):
            path.write_bytes(data)
            self.unknown("identity_conflict")
        path.write_bytes(original + b"ORCA_TERMINAL_HANDLE=duplicate\0")
        self.unknown("unreadable_identity")

    def test_duplicate_panes_handles_and_ids(self):
        self.agents.append(self.agents[0].copy())
        self.unknown("identity_conflict")
        self.agents.pop()
        self.terminals.append(self.terminals[0].copy())
        self.unknown("identity_conflict")
        self.terminals[1]["leafId"] = "different"
        self.unknown("identity_conflict")

    def test_chat_remote_inactive_and_unsupported(self):
        self.agents[0]["kind"] = "chat"
        self.unknown("pane_unmatched")
        self.agents[0].update(kind="terminal", hostId="remote")
        self.unknown("nonlocal_host")
        self.agents[0]["hostId"] = "local"
        self.terminals[0]["executionHostId"] = "remote"
        self.unknown("nonlocal_host")
        self.terminals[0].update(executionHostId="local", connected=False)
        self.unknown("terminal_inactive")
        self.terminals[0].update(connected=True, verdict="sleeping")
        self.unknown("terminal_inactive")
        self.agents[0]["agent"] = "other"
        self.unknown("unsupported_agent")

    def test_only_remote_sleeping_or_chat_skips_process_scan(self):
        with patch.object(monitor, "_census") as scan:
            self.agents[0]["state"] = "sleeping"
            self.unknown("terminal_inactive")
            self.agents[0]["hostId"] = "remote"
            self.unknown("nonlocal_host")
            self.agents[0].update(kind="chat", hostId="local")
            self.unknown("pane_unmatched")
            scan.assert_not_called()

    def test_fresh_metadata_with_a_roots_ledger_changes_only_the_ledger(self):
        # sessions monitor with local sources passes a ledger: Orca's census then also runs
        # without an eligible row, and the snapshot is that of the same observation without it.
        def probe(**options):
            with patch.object(monitor, "_boot_ticks", return_value=5000):
                result = monitor.probe_sessions(None, proc_root=self.proc, orca_cli=sys.executable, **options)
            result.pop("timestamp_utc")
            return result

        roots = monitor.Roots()
        self.assertEqual(probe(roots=roots), probe())
        self.assertEqual((roots.became, roots.ticks, roots.waiting), ({(50, 30, "term_main", "codex"): 30}, 5000, {}))
        self.agents[0]["state"] = "sleeping"
        with patch.object(monitor, "_census", wraps=monitor._census) as scan:
            self.assertEqual(probe(roots=roots), probe())
        scan.assert_called_once()
        self.assertEqual(roots.became, {(50, 30, "term_main", "codex"): 30})

    def test_handle_in_streamed_environment_and_oversize(self):
        path = self.proc / "50/environ"
        path.write_bytes(b"FILLER=" + b"x" * 4080 + b"\0" + path.read_bytes())
        self.assertEqual(self.row()["mapping_status"], "verified")
        path.write_bytes(b"X=" + b"x" * 131072 + b"\0")
        self.unknown("unreadable_identity")

    def test_invalid_id_is_not_displayed(self):
        self.agents[0]["orcaSessionId"] = "\x1b[31m" + PRIVATE
        self.unknown("identity_conflict")

    def test_truncation_or_uncertain_metadata_disables_mapping(self):
        for error in ({"truncated": True}, {"totalCount": 2}, {"nextCursor": "more"},
                      {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["peer"]}}):
            with patch.dict(self.metadata["terminal"]["result"], error):
                self.unknown("metadata_incomplete")
        self.metadata["agent"]["_meta"] = {"runtimeId": "previous"}
        self.unknown("metadata_incomplete")

    def test_missing_cli_and_corrupt_metadata(self):
        self.query.side_effect = ValueError(PRIVATE)
        snapshot = self.snap()
        self.assertFalse(snapshot["coverage"]["metadata_complete"])
        self.assertEqual(snapshot["sessions"], [])
        self.query.side_effect = None
        for output in (None, {"ok": False}, {"ok": True, "result": {}}, [PRIVATE]):
            self.query.return_value = output
            self.assertTrue(self.snap()["warnings"])
        self.query.reset_mock()
        snapshot = monitor.probe_sessions(orca_cli="orca", proc_root=self.proc)
        self.assertFalse(snapshot["coverage"]["metadata_complete"])
        self.query.assert_not_called()

    def test_resolve_once_per_pair_and_skip_unusable_optional_cli_before_procfs(self):
        with (patch.object(monitor, "_executable", wraps=monitor._executable) as resolve,
              patch.object(monitor.os, "access", return_value=False) as access,
              patch.object(monitor, "_boot", wraps=monitor._boot) as boot):
            self.assertIsNone(monitor.probe_sessions(proc_root=self.proc, orca_cli=sys.executable, optional=True))
            self.query.assert_not_called()
            boot.assert_not_called()
            resolve.assert_called_once_with(sys.executable)
            access.assert_called_once_with(str(Path(sys.executable).resolve()), os.X_OK)
            self.assertTrue(self.snap()["coverage"]["metadata_complete"])
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(self.query.call_count, 2)
            self.assertEqual(self.query.call_args_list[0].args[0], self.query.call_args_list[1].args[0])
            self.assertFalse(monitor.probe_sessions(proc_root=self.proc, orca_cli=object())[
                "coverage"]["metadata_complete"])
            self.assertEqual(self.query.call_count, 2)

    def test_malformed_row_and_caps(self):
        self.terminals.append({"handle": [PRIVATE]})
        self.unknown("metadata_incomplete")
        self.terminals.pop()
        self.add_session("next")
        with patch.object(monitor, "_MAX_ROWS", 1):
            snapshot = self.snap()
            self.assertEqual(len(snapshot["sessions"]), 1)
            self.assertTrue(snapshot["coverage"]["truncated"])
            self.assertIsNone(snapshot["sessions"][0]["instance_key"])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cli = Path(tmp.name) / "fixture cli"

    def program(self, body):
        self.cli.write_text(f"#!{sys.executable}\nimport sys, os\n" + body)
        self.cli.chmod(0o700)

    def test_fixed_command_and_environment(self):
        self.program(
            'assert sys.argv[1:] == ["agent", "list", "--environment", "local", "--json"]\n'
            'assert "ORCA_PAIRING_CODE" not in os.environ\n'
            'print("{}")\n')
        with patch.dict(os.environ, {"ORCA_PAIRING_CODE": PRIVATE, "ORCA_CLI_COMMAND": str(self.cli)}):
            self.assertEqual(monitor._executable(None), str(self.cli))
            self.assertEqual(monitor._query(str(self.cli), "agent"), {})

    def test_deadline_and_byte_limit(self):
        self.program("import time\ntime.sleep(2)\n")
        with patch.object(monitor, "_CLI_SECONDS", 0.1):
            with self.assertRaises(TimeoutError):
                monitor._query(str(self.cli), "terminal")
        self.program('print("a" * 64)\n')
        with patch.object(monitor, "_OUTPUT_BYTES", 32):
            with self.assertRaises(OverflowError):
                monitor._query(str(self.cli), "agent")

    def test_cli_failure_never_leaks_output(self):
        for command in ('print("bad format")', 'print(\'{"ok":false,"ok":true}\')', 'sys.exit(3)'):
            self.program(f'print("{PRIVATE}", file=sys.stderr)\n{command}\n')
            snapshot = monitor.probe_sessions(orca_cli=self.cli)
            self.assertFalse(snapshot["coverage"]["metadata_complete"])
            self.assertNotIn(PRIVATE, json.dumps(snapshot))


if __name__ == "__main__":
    unittest.main()
