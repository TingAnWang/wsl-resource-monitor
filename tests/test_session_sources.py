"""The local session merge (session_sources) on fake census views, fake Orca claims and fixture
Claude records in temporary directories. Nothing here reads an agent directory of this machine."""

import dataclasses
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from delta_resource import agent_evidence as ae
from delta_resource import local_sessions
from delta_resource import process_monitor
from delta_resource import session_sources as ss

try:
    from .test_local_sessions import BOOT, HZ, NS, REFERENCE, census_of, entry, plain, random_tables, view
except ImportError:
    from test_local_sessions import BOOT, HZ, NS, REFERENCE, census_of, entry, plain, random_tables, view

MACHINE = "0123456789abcdef0123456789abcdef"
SID = "f49729d1-0a3c-4d1e-9b2a-7c5e8d9f0a1b"
SID2 = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
CANARY_NAME = "canary-name-Kq7"
CANARY_DIR = "canary-dir-Zr4"
NOW_TICKS = 10000  # the fixture view's boot clock: 100 s after boot, 100 ticks a second


def start_for(age):
    return NOW_TICKS - round(age * HZ)


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.config = self.base / "claude"
        (self.config / "sessions").mkdir(parents=True, mode=0o700)
        self.config.chmod(0o700)
        self.proc = self.base / "proc"
        self.proc.mkdir()
        self.now = 1000.0

    def sources(self, sources=ss.DEFAULT_SOURCES, **options):
        options.setdefault("claude_config_dir", self.config)
        result = ss.SessionSources(sources, namespace=NS, machine=MACHINE, proc_root=str(self.proc), **options)
        self.addCleanup(result.close)
        return result

    def record(self, pid, start, sid=SID, **fields):
        data = {"pid": pid, "sessionId": sid, "procStart": str(start), "cwd": "/home/someone/" + CANARY_DIR,
                "pidDomain": f"linux:{MACHINE}:pid:[{NS}]", "name": CANARY_NAME, "status": "busy", **fields}
        path = self.config / "sessions" / f"{pid}.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def process(self, pid, start, cwd="/home/someone/" + CANARY_DIR):
        """A fake /proc/PID with a stat line and a cwd link, for the directory label."""
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        fields = ["0"] * 22
        fields[0], fields[19] = "S", str(start)
        (directory / "stat").write_text(f"{pid} (claude) " + " ".join(fields) + "\n")
        (directory / "cwd").unlink(missing_ok=True)
        (directory / "cwd").symlink_to(cwd)

    def observe(self, sources, entries, orca=None, advance=2.0, **view_options):
        self.now += advance
        return sources.observe(view(entries, **view_options), orca, self.now)


class Settings(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ss.parse_sources("process-tree, orca,claude"), ("orca", "claude", "process-tree"))
        self.assertEqual(ss.parse_labels("name,directory"), ("directory", "name"))
        self.assertEqual(ss.parse_labels("none"), ())
        for bad in ("", "orca,,claude", "orca,orca", "gemini", "process_tree"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ss.parse_sources(bad)
        for bad in ("", "cwd", "name,name"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ss.parse_labels(bad)

    def test_defaults_fit_every_discovery_mode(self):
        self.assertEqual(ss.resolve("auto"), (("orca", "claude", "process-tree"), ()))
        self.assertEqual(ss.resolve("process"), (("claude", "process-tree"), ()))
        self.assertEqual(ss.resolve("orca"), (("orca",), ()))
        self.assertEqual(ss.resolve("auto", "claude,process-tree", "directory"),
                         (("claude", "process-tree"), ("directory",)))
        self.assertEqual(ss.resolve("process", "codex", (), codex_home="/fixture/codex"), (("codex",), ()))

    def test_explicit_conflicts_are_refused(self):
        for args, options, message in (
                (("orca", "claude"), {}, "require auto or process discovery"),
                (("orca", "orca,process-tree"), {}, "require auto or process discovery"),
                (("process", "orca,claude"), {}, "requires auto or orca discovery"),
                (("orca", None, "directory"), {}, "--session-labels requires a local session source"),
                (("auto", "orca", "directory"), {}, "--session-labels requires a local session source"),
                (("auto", "process-tree", "name"), {}, "name requires the claude session source"),
                (("orca", None), {"claude_config_dir": "/fixture"}, "--claude-config-dir requires"),
                (("auto", None), {"codex_home": "/fixture"}, "--codex-home requires"),
                (("bogus", None), {}, "unsupported")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                ss.resolve(*args, **options)


class Hierarchy(Fixture):
    def test_agent_record_tree_and_nesting(self):
        sources = self.sources()
        claude = entry(100, start=start_for(60), agent="claude", terminal="pts/3", cpu=10.0, rss=1000, threads=4)
        shell = entry(101, 100, start=start_for(50), cpu=2.0, rss=200, threads=1)
        nested = entry(102, 101, start=start_for(40), agent="codex", cpu=None, rss=300, threads=2)
        gemini = entry(200, start=start_for(30), agent="gemini")
        self.record(100, claude.start_ticks)
        result = self.observe(sources, [claude, shell, nested, gemini, entry(300), entry(301, 300)])
        self.assertTrue(result.available)
        verified, tree = result.rows  # oldest root first
        self.assertEqual(
            (verified.key, verified.source, verified.evidence, verified.mapping_status, verified.session_id,
             verified.reasons, verified.pid, verified.terminal, verified.age_seconds, verified.nested_agents),
            (f"claude:{SID}", "agent_file", "claude_session_file", "verified", SID, ("partial_baseline",), 100,
             "pts/3", 60.0, 1))
        self.assertEqual(verified.instance_key,
                         local_sessions.instance_key(BOOT, claude.process_key, verified.key, "agent_file"))
        # Measurements over the whole tree, the nested agent included; its missing rate makes a lower bound.
        self.assertEqual((verified.measured, verified.process_count, verified.cpu_percent_one_core,
                          verified.rss_bytes, verified.threads_count, verified.missing.cpu_percent_one_core),
                         (True, 3, 12.0, 1500, 7, 1))
        self.assertEqual((tree.key, tree.source, tree.evidence, tree.mapping_status, tree.session_id, tree.reasons),
                         (f"tree:gemini:{gemini.process_key[:32]}", "process_tree", "process_tree", "unmapped", None,
                          ("no_session_identity",)))
        self.assertEqual(tree.instance_key,
                         local_sessions.instance_key(BOOT, gemini.process_key, tree.key, "process_tree"))
        self.assertEqual((tree.measured, tree.process_count, tree.cpu_percent_one_core), (True, 1, 2.0))
        self.assertEqual(result.roots, {"seen": 2, "shown": 2, "orca": 0, "settling": 0, "held": 0, "hidden": 0,
                                        "truncated": 0, "invalid": 0, "nested": 1, "excluded": 0})
        self.assertEqual((result.reasons, result.failures, result.request_orca, result.overlaps),
                         ((), set(), False, frozenset()))
        self.assertEqual(result.states, {"claude": "working", "codex": "disabled", "process_tree": "working"})

    def test_process_tree_off_hides_rows_without_identity(self):
        sources = self.sources(("claude",))
        claude = entry(100, start=start_for(60), agent="claude")
        other = entry(110, start=start_for(60), agent="claude")
        self.record(100, claude.start_ticks)
        result = self.observe(sources, [claude, other, entry(120, start=start_for(60), agent="opencode")])
        self.assertEqual([row.key for row in result.rows], [f"claude:{SID}"])
        self.assertEqual((result.roots["shown"], result.roots["hidden"]), (1, 2))
        self.assertEqual(result.states["process_tree"], "disabled")

    def test_codex_is_consulted_only_when_switched_on(self):
        root = entry(100, start=start_for(60), agent="codex")
        off = self.sources()
        self.assertNotIn("codex", off._evidence.adapters)
        row, = self.observe(off, [root]).rows
        self.assertEqual((row.mapping_status, row.reasons), ("unmapped", ("no_session_identity",)))
        on = self.sources(("codex", "process-tree"), codex_home=self.base / "codex")
        self.assertEqual(set(on._evidence.adapters), {"codex"})
        tree_only = self.sources(("process-tree",))
        self.assertIsNone(tree_only._evidence)
        self.assertEqual(self.observe(tree_only, [root]).states,
                         {"claude": "disabled", "codex": "disabled", "process_tree": "working"})

    def test_reason_codes_on_rows_and_states(self):
        cases = (
            # (case, record fields, reason on the row, Claude source state, a failure under rule 13)
            ("stale", {"procStart": "12345"}, "agent_file_stale", "working", False),
            ("namespace", {"pidDomain": f"linux:{MACHINE}:pid:[1]"}, "pid_namespace_mismatch", "working", False),
            ("other os", {"pidDomain": "darwin:abc"}, "pid_namespace_mismatch", "working", False),
            ("unsupported", {"sessionId": "not-a-uuid"}, "agent_file_unsupported", "failing", True),
            ("unreadable", None, "agent_file_unreadable", "failing", True),
            ("no record", "none", "no_session_identity", "working", False),
        )
        for label, fields, code, state, failure in cases:
            with self.subTest(label):
                sources = self.sources()
                root = entry(100, start=start_for(60), agent="claude")
                path = self.config / "sessions" / "100.json"
                path.unlink(missing_ok=True)
                if fields is None:
                    path.write_bytes(b"{\"pid\": 100, ")  # torn, and never good before: unreadable
                    path.chmod(0o600)
                elif fields != "none":
                    self.record(100, root.start_ticks, **fields)
                row, = self.observe(sources, [root]).rows
                self.assertEqual((row.mapping_status, row.reasons, row.key, row.source),
                                 ("unmapped", (code,), f"tree:claude:{root.process_key[:32]}", "process_tree"))
                result = self.observe(sources, [root])
                self.assertEqual(result.states["claude"], state)
                self.assertEqual(code in result.failures, failure)

    def test_missing_claude_directory_is_absent_not_failing(self):
        sources = self.sources(claude_config_dir=self.base / "no-such-dir")
        result = self.observe(sources, [entry(100, start=start_for(60), agent="claude")])
        self.assertEqual((result.rows[0].reasons, result.states["claude"], result.failures),
                         (("no_session_identity",), "absent", set()))
        self.assertEqual(self.observe(sources, [entry(300)]).states["claude"], "idle")

    def test_missing_codex_home_is_absent(self):
        # Decision 6 of the contract's section 12: the Codex source reads absent when its home
        # directory does not exist, as Orca does when it is not installed.
        root = entry(100, start=start_for(60), agent="codex")
        sources = self.sources(("codex", "process-tree"), codex_home=self.base / "no-codex")
        result = self.observe(sources, [root])
        self.assertEqual((result.rows[0].reasons, result.states["codex"], result.failures),
                         (("no_session_identity",), "absent", set()))
        self.assertEqual(self.observe(sources, [entry(300)]).states["codex"], "idle")
        (self.base / "codex").mkdir()
        present = self.sources(("codex", "process-tree"), codex_home=self.base / "codex")
        self.assertEqual(self.observe(present, [root]).states["codex"], "working")

    def test_unsafe_claude_directory_fails(self):
        self.config.chmod(0o777)
        self.addCleanup(self.config.chmod, 0o700)
        result = self.observe(self.sources(), [entry(100, start=start_for(60), agent="claude")])
        self.assertEqual((result.rows[0].reasons, result.states["claude"]),
                         (("agent_file_unreadable",), "failing"))
        self.assertIn("agent_file_unreadable", result.failures)

    def test_conflict_across_roots(self):
        sources = self.sources()
        first = entry(100, start=start_for(60), agent="claude")
        second = entry(200, start=start_for(50), agent="claude")
        self.record(100, first.start_ticks)
        self.record(200, second.start_ticks)  # the same session ID
        rows = self.observe(sources, [first, second]).rows
        self.assertEqual([(row.mapping_status, row.source, row.session_id, row.reasons) for row in rows],
                         [("ambiguous", "agent_file", None, ("identity_conflict",))] * 2)
        self.assertEqual([row.key for row in rows], [f"tree:claude:{first.process_key[:32]}",
                                                     f"tree:claude:{second.process_key[:32]}"])
        self.assertIn("identity_conflict", self.observe(sources, [first, second]).failures)
        self.record(200, second.start_ticks, sid=SID2)
        rows = self.observe(sources, [first, second]).rows
        self.assertEqual([row.key for row in rows], [f"claude:{SID}", f"claude:{SID2}"])

    def test_multiple_sessions_from_one_process(self):
        sources = self.sources(("codex", "process-tree"), codex_home=self.base / "codex")
        root = entry(100, start=start_for(60), agent="codex")
        several = ae.Evidence(ae.AMBIGUOUS, None, ae.CODEX_ROLLOUT_DESCRIPTOR, ae.MULTIPLE_SESSIONS, 3)
        with mock.patch.object(sources._evidence, "observe", return_value={(100, root.start_ticks): several}):
            row, = self.observe(sources, [root]).rows
        self.assertEqual((row.mapping_status, row.source, row.evidence, row.sessions_count, row.reasons, row.key),
                         ("ambiguous", "agent_file", "codex_rollout_descriptor", 3, ("multiple_sessions",),
                          f"tree:codex:{root.process_key[:32]}"))
        self.assertTrue(row.measured)
        one = ae.Evidence(ae.VERIFIED, "019a0000-0000-7000-8000-000000000001", ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1)
        with mock.patch.object(sources._evidence, "observe", return_value={(100, root.start_ticks): one}):
            row, = self.observe(sources, [root]).rows
        self.assertEqual((row.key, row.sessions_count), ("codex:019a0000-0000-7000-8000-000000000001", None))

    def test_settle_rule_applies_to_every_agent(self):
        sources = self.sources()
        for agent in ("claude", "agy", "unknown", "gemini"):
            with self.subTest(agent=agent):
                young = entry(100, start=start_for(2.9), agent=agent)
                result = self.observe(sources, [young])
                self.assertEqual((result.rows, result.roots["settling"]), ((), 1))
                self.assertEqual(len(self.observe(sources, [young._replace(start_ticks=start_for(3))]).rows), 1)

    def test_malformed_root_and_failing_evidence(self):
        sources = self.sources()
        good = entry(100, start=start_for(60), agent="claude")
        bad = entry(200, start=0, agent="claude")  # start ticks 0: no usable identity
        result = self.observe(sources, [good, bad])
        self.assertEqual(([row.pid for row in result.rows], result.roots["invalid"]), ([100], 1))
        self.assertIn("invalid_root", result.reasons)
        self.assertIn("invalid_root", result.failures)
        # The adapter refuses a malformed root with ValueError: rows fall back to their trees.
        with mock.patch.object(sources._evidence, "observe", side_effect=ValueError("bad root " + CANARY_NAME)):
            result = self.observe(sources, [good])
        row, = result.rows
        self.assertEqual((row.mapping_status, row.reasons, result.reasons), ("unmapped", ("no_session_identity",),
                                                                          ("evidence_failed",)))
        self.assertEqual(result.states["claude"], "failing")
        self.assertNotIn(CANARY_NAME, repr(result))

    def test_the_evidence_gets_the_roots_own_pid_namespace(self):
        # Contract section 7: the root's namespace comes from its own census entry, not from the
        # view (the monitor's namespace). The tree tier admits only roots in the monitor's
        # namespace today; should it ever admit another, a record must not verify against it.
        sources = self.sources()
        root = entry(100, start=start_for(60), agent="claude")
        self.record(100, root.start_ticks)
        real = local_sessions.local_trees

        def elsewhere(census_view):
            trees = real(census_view)
            moved = tuple(dataclasses.replace(tree, entry=tree.entry._replace(pid_namespace=NS + 1))
                          for tree in trees.roots)
            return dataclasses.replace(trees, roots=moved)

        self.assertEqual(self.observe(sources, [root]).rows[0].key, f"claude:{SID}")
        with mock.patch.object(ss.local_sessions, "local_trees", elsewhere):
            row, = self.observe(sources, [root]).rows
        self.assertEqual((row.mapping_status, row.reasons), ("unmapped", ("pid_namespace_mismatch",)))

    def test_caps(self):
        sources = self.sources(("process-tree",))
        roots = [entry(1000 + i, start=start_for(90 - i), agent="gemini") for i in range(70)]
        result = self.observe(sources, roots)
        self.assertEqual((len(result.rows), result.roots["seen"], result.roots["truncated"]), (64, 70, 6))
        self.assertIn("row_limit", result.reasons)
        self.assertIn("row_limit", result.failures)
        # A tree over its member cap is not measured.
        root = entry(5000, start=start_for(95), agent="gemini")
        members = [entry(5001 + i, 5000, start=start_for(90)) for i in range(130)]
        row, = self.observe(sources, [root, *members]).rows
        self.assertEqual((row.measured, row.reasons), (False, ("no_session_identity", "member_limit")))
        self.assertIn("member_limit", self.observe(sources, [root, *members]).failures)

    def test_unusable_view(self):
        sources = self.sources()
        result = sources.observe(None, None, self.now)
        self.assertEqual((result.available, result.rows, result.reasons), (False, (), ("census_unavailable",)))
        self.assertEqual(result.states, {"claude": "failing", "codex": "disabled", "process_tree": "failing"})
        incomplete = self.observe(sources, [entry(100, start=start_for(60), agent="gemini")], complete=False)
        row, = incomplete.rows
        self.assertEqual((row.measured, "census_incomplete" in incomplete.failures), (False, True))


class OrcaHierarchy(Fixture):
    def claims(self, state="working", verified=None, waiting=(), terminal=None, ticks=NOW_TICKS):
        return ss.OrcaClaims(state, verified or {}, frozenset(waiting), terminal or {}, ticks)

    def test_roots_orca_reports_get_no_local_row(self):
        sources = self.sources()
        a = entry(100, start=start_for(60), agent="claude")
        b = entry(200, start=start_for(60), agent="codex")
        c = entry(300, start=start_for(60), agent="claude")
        self.record(300, c.start_ticks)
        orca = self.claims(verified={(100, a.start_ticks): "orca:alpha"}, waiting={(200, b.start_ticks)})
        result = self.observe(sources, [a, b, c], orca)
        self.assertEqual([row.pid for row in result.rows], [300])
        self.assertEqual((result.roots["orca"], result.roots["shown"]), (2, 1))
        # Orca not working: every root is local again.
        self.assertEqual(len(self.observe(sources, [a, b, c], None).rows), 3)

    def test_member_limit_only_for_trees_orca_does_not_claim(self):
        # A claimed tree's member limit is on its Orca row already: the local tier reports
        # member_limit only for the trees it does not leave to Orca (any of them, row or not).
        big = entry(100, start=start_for(90), agent="claude")
        members = [entry(1000 + i, 100, start=start_for(80)) for i in range(local_sessions.MAX_MEMBERS + 2)]
        small = entry(200, start=start_for(90), agent="codex")
        held = entry(300, start=start_for(10), agent="claude")
        held_members = [entry(3000 + i, 300, start=start_for(9)) for i in range(local_sessions.MAX_MEMBERS + 2)]
        claimed = self.claims(verified={(100, big.start_ticks): "orca:big"})
        cases = (
            ([big, *members, small], claimed, False),  # the only truncated tree is claimed
            ([big, *members, small], self.claims(), True),  # not claimed: it is a local row
            ([big, *members, small], None, True),  # Orca off
            ([big, *members, held, *held_members], self.claims(verified=claimed.verified, ticks=None), True),
        )
        for entries, orca, expected in cases:
            with self.subTest(entries=len(entries), orca=orca):
                result = self.observe(self.sources(), entries, orca)
                self.assertEqual("member_limit" in result.reasons, expected)
                self.assertEqual("member_limit" in result.failures, expected)
        # An unclaimed root's nested tree left no budget by the claimed trees: still reported.
        outer = entry(50, start=start_for(99), agent="claude")
        inner = entry(51, 50, start=start_for(98), agent="codex")
        claimed_roots, claimed_members, verified = [], [], {}
        for index in range(local_sessions.MAX_TOTAL_MEMBERS // local_sessions.MAX_MEMBERS):
            pid = 10000 + index * 1000
            claimed_roots.append(entry(pid, start=start_for(97), agent="claude"))
            claimed_members += [entry(pid + 1 + i, pid, start=start_for(96)) for i in range(local_sessions.MAX_MEMBERS)]
            verified[pid, claimed_roots[-1].start_ticks] = f"orca:{index}"
        result = self.observe(self.sources(), [outer, inner, entry(52, 51, start=start_for(97)),
                                               *claimed_roots, *claimed_members], self.claims(verified=verified))
        row, = result.rows
        self.assertEqual((row.pid, row.nested_agents, "member_limit" in row.reasons), (50, 1, False))
        self.assertIn("member_limit", result.reasons)
        # The held root's tree is truncated and has no row: still reported.
        result = self.observe(self.sources(), [big, *members, held, *held_members],
                              self.claims(verified=claimed.verified, ticks=None))
        self.assertEqual((result.roots["orca"], result.roots["held"], len(result.rows)), (1, 1, 0))

    def test_orca_claims_from_an_observation_and_its_roots_ledger(self):
        snapshot = {"sessions": [
            {"session_key": "orca:alpha", "mapping_status": "verified", "root": {"pid": 100, "start_ticks": 7}},
            {"session_key": "orca:beta", "mapping_status": "unavailable", "root": None},
            {"session_key": "orca:gamma", "mapping_status": "verified", "root": {"pid": 0, "start_ticks": 7}},
            # A cached observation can degrade a verified row and keep its root: no claim then.
            {"session_key": "orca:delta", "mapping_status": "unavailable", "root": {"pid": 101, "start_ticks": 7}},
            {"session_key": "orca:epsilon", "mapping_status": "stale", "root": {"pid": 102, "start_ticks": 7}},
        ]}
        roots = SimpleNamespace(became={(200, 8, "term_1", "codex"): 900, (300, 9, "", "claude"): 950},
                                waiting={(200, 8, "term_1", "codex"): 1900}, ticks=1000)
        claims = ss.orca_claims(snapshot, roots)
        self.assertEqual(claims, ss.OrcaClaims("working", {(100, 7): "orca:alpha"}, frozenset({(200, 8)}),
                                               {(200, 8): 900}, 1000))
        self.assertEqual(ss.orca_claims(snapshot), ss.OrcaClaims("working", {(100, 7): "orca:alpha"}))
        self.assertEqual(ss.orca_claims(None).verified, {})

    def test_young_roots_wait_for_orca(self):
        sources = self.sources()
        root = entry(100, start=start_for(5), agent="claude")
        agy = entry(200, start=start_for(5), agent="agy")  # not an agent Orca reports
        self.record(100, root.start_ticks)
        # Orca's first result is pending: every root of an agent Orca can report is held, whatever
        # its age (for a bounded wait, see the next test).
        result = self.observe(sources, [root, agy, entry(300, start=start_for(95), agent="codex")], ss.WAITING)
        self.assertEqual(([row.pid for row in result.rows], result.roots["held"]), ([200], 2))
        # Orca has not looked since the root started: held, and an early look is asked for once.
        unseen = self.claims(ticks=root.start_ticks + 50)
        first = self.observe(sources, [root, agy], unseen)
        second = self.observe(sources, [root, agy], unseen)
        self.assertEqual((first.roots["held"], first.request_orca, second.request_orca), (1, True, False))
        # Seen outside every Orca terminal: shown at once.
        seen = self.claims(ticks=root.start_ticks + HZ)
        self.assertEqual([row.key for row in self.observe(sources, [root], seen).rows], [f"claude:{SID}"])
        # Inside an Orca terminal: held while Orca may still confirm it, at most ORCA_HOLD_SECONDS.
        terminal = self.claims(terminal={(100, root.start_ticks): NOW_TICKS - 29 * HZ}, ticks=NOW_TICKS)
        self.assertEqual(self.observe(sources, [root], terminal).roots["held"], 1)
        late = self.claims(terminal={(100, root.start_ticks): NOW_TICKS - 31 * HZ}, ticks=NOW_TICKS)
        self.assertEqual(len(self.observe(sources, [root], late).rows), 1)
        # Not seen, but older than the hold: shown.
        old = entry(100, start=start_for(31), agent="claude")
        self.assertEqual(len(self.observe(sources, [old], self.claims(ticks=None)).rows), 1)
        # A root that has gone is forgotten: the record of early looks stays bounded.
        self.observe(sources, [], unseen)
        self.assertEqual(sources._asked, set())

    def test_start_up_shows_no_local_row_for_an_agent_orca_reports(self):
        # While Orca's first result is pending every root of an agent Orca can report is held,
        # whatever its age, so a healthy start never shows an agent first as a local row and then
        # as its Orca row (a flip between tiers, contract section 6, decision 2).
        sources = self.sources()
        old = entry(100, start=start_for(90), agent="claude")
        young = entry(200, start=start_for(5), agent="codex")
        agy = entry(300, start=start_for(90), agent="agy")  # not an agent Orca reports
        self.record(100, old.start_ticks)
        for _ in range(3):
            result = self.observe(sources, [old, young, agy], ss.WAITING)
            self.assertEqual(([row.pid for row in result.rows], result.roots["held"], result.request_orca),
                             ([300], 2, False))
        # The census was unavailable for a tick: the wait goes on, its count too.
        self.now += 2.0
        self.assertFalse(sources.observe(None, ss.WAITING, self.now).available)
        claimed = self.claims(verified={(100, old.start_ticks): "orca:a", (200, young.start_ticks): "orca:b"})
        result = self.observe(sources, [old, young, agy], claimed)
        self.assertEqual(([row.pid for row in result.rows], result.roots["orca"], result.roots["held"]),
                         ([300], 2, 0))

    def test_the_wait_for_orcas_first_result_is_bounded(self):
        # Decision 5: no hold lasts for ever. The pending first result holds for at most
        # ORCA_HOLD_SECONDS from the first observation that found it pending.
        sources = self.sources()
        old = entry(100, start=start_for(90), agent="claude")
        self.record(100, old.start_ticks)

        def held_for(count, orca=ss.WAITING):
            """The pids shown in count observations 2 s apart, all with Orca pending."""
            return [[row.pid for row in self.observe(sources, [old], orca).rows] for _ in range(count)]

        # 15 observations: 0, 2, ..., 28 s after the wait began: held; at 30 s: shown.
        self.assertEqual(held_for(15), [[]] * 15)
        self.assertEqual(held_for(2), [[100], [100]])
        # A pending period ends when Orca is off or absent (None) or works; a later one counts anew.
        for between in (None, self.claims(ticks=NOW_TICKS)):
            with self.subTest(between=between):
                self.assertEqual(held_for(1, between), [[100]])
                self.assertEqual(held_for(15), [[]] * 15)
                self.assertEqual(held_for(1), [[100]])
        # Without a recognised root the count runs on all the same (observe_census's shortcut).
        sources = self.sources()
        self.observe(sources, [], ss.WAITING, advance=0)
        self.observe(sources, [], ss.WAITING, advance=30)
        self.assertEqual([row.pid for row in self.observe(sources, [old], ss.WAITING, advance=0).rows], [100])

    def test_unknown_age_waits_only_for_orcas_first_result(self):
        # A root whose age cannot be read (no boot clock reading) is held while Orca's first
        # result is pending, within that wait's bound, and never on age while Orca works.
        sources = self.sources()
        young = entry(200, start=start_for(29), agent="codex")
        result = self.observe(sources, [young], ss.WAITING, boot_ns=None)
        self.assertEqual(([row.pid for row in result.rows], result.roots["held"]), ([], 1))
        result = self.observe(sources, [young], ss.WAITING, advance=30, boot_ns=None)
        self.assertEqual(([row.pid for row in result.rows], result.roots["held"]), ([200], 0))
        for orca in (self.claims(ticks=None), self.claims(ticks=1),
                     self.claims(terminal={(200, young.start_ticks): 1}, ticks=NOW_TICKS)):
            with self.subTest(orca=orca):
                result = self.observe(sources, [young], orca, boot_ns=None)
                self.assertEqual(([row.pid for row in result.rows], result.roots["held"], result.request_orca),
                                 ([200], 0, False))
                self.assertIsNone(result.rows[0].age_seconds)

    def test_while_orca_works_a_hold_never_outlasts_the_roots_own_age(self):
        # Orca working, but its census has never run (no tick) or ran before the roots started:
        # only a root younger than ORCA_HOLD_SECONDS is held.
        sources = self.sources()
        old = entry(100, start=start_for(31), agent="claude")
        young = entry(200, start=start_for(29), agent="codex")
        self.record(100, old.start_ticks)
        for ticks in (None, NOW_TICKS - 40 * HZ):
            with self.subTest(ticks=ticks):
                result = self.observe(sources, [old, young], self.claims(ticks=ticks))
                self.assertEqual(([row.pid for row in result.rows], result.roots["held"]), ([100], 1))

    def test_overlap_with_an_orca_tree_in_either_direction(self):
        sources = self.sources()
        outer = entry(100, start=start_for(90), agent="claude")
        shell = entry(101, 100, start=start_for(80))
        orca_root = entry(102, 101, start=start_for(70), agent="codex")
        inner = entry(103, 102, start=start_for(60), agent="gemini")
        other = entry(200, start=start_for(60), agent="gemini")
        self.record(100, outer.start_ticks)
        orca = self.claims(verified={(102, orca_root.start_ticks): "orca:alpha"})
        # The Orca root is a member of the local tree: the local row overlaps it.
        result = self.observe(sources, [outer, shell, orca_root, inner, other], orca)
        overlapping, separate = result.rows
        self.assertEqual((overlapping.key, overlapping.reasons), (f"claude:{SID}", ("nested_overlap",)))
        self.assertEqual((separate.pid, separate.reasons), (200, ("no_session_identity",)))
        self.assertEqual(result.overlaps, frozenset({"orca:alpha"}))
        # A local root below an Orca root (the Orca root itself not recognised by the census).
        plain = entry(102, 101, start=start_for(70))
        orca = self.claims(verified={(101, shell.start_ticks): "orca:beta"})
        result = self.observe(sources, [shell._replace(ppid=1), plain, inner], orca)
        row, = result.rows
        self.assertEqual((row.pid, row.reasons, result.overlaps), (103, ("no_session_identity", "nested_overlap"),
                                                                  frozenset({"orca:beta"})))

    def test_a_younger_process_is_not_the_parent_of_a_local_root(self):
        # The parent PID of the local root names a process younger than the root: another process
        # now has that number, so its Orca row does not overlap. From the view and from the
        # parent links of a census alike.
        inner = entry(103, 102, start=start_for(60), agent="gemini")
        for age, overlap in ((61, True), (60, True), (59, False)):
            above = entry(102, start=start_for(age))
            orca = self.claims(verified={(102, above.start_ticks): "orca:beta"})
            table = view([above, inner])
            with census_of(table) as census:
                results = {"view": self.sources().observe(table, orca, self.now),
                           "links": self.sources().observe_census(census, orca, self.now)}
            for name, result in results.items():
                with self.subTest(age=age, entries=name):
                    row, = result.rows
                    self.assertEqual((row.pid, "nested_overlap" in row.reasons, result.overlaps),
                                     (103, overlap, frozenset({"orca:beta"} if overlap else ())))


class Labels(Fixture):
    def test_labels_off_read_and_keep_nothing(self):
        sources = self.sources()
        root = entry(100, start=start_for(60), agent="claude")
        self.record(100, root.start_ticks)
        self.process(100, root.start_ticks)
        self.assertIsNone(sources._directories)
        with mock.patch.object(ss.os, "readlink", side_effect=AssertionError("cwd read")):
            result = self.observe(sources, [root])
        row, = result.rows
        self.assertEqual((row.mapping_status, row.labels), ("verified", {}))
        text = repr(result) + repr(row.tree) + json.dumps(row.labels)
        for canary in (CANARY_NAME, CANARY_DIR):
            self.assertNotIn(canary, text)
        evidence = sources._evidence.observe([SimpleNamespace(pid=100, start_ticks=root.start_ticks,
                                                              agent="claude", age_seconds=60)], self.now)
        self.assertIsNone(evidence[100, root.start_ticks].name)

    def test_labels_on_only_in_the_labels_object(self):
        sources = self.sources(labels=("directory", "name"))
        root = entry(100, start=start_for(60), agent="claude")
        tree = entry(200, start=start_for(60), agent="gemini")
        self.record(100, root.start_ticks)
        self.process(100, root.start_ticks)
        self.process(200, tree.start_ticks, cwd="/srv/" + CANARY_DIR + "-2/")
        result = self.observe(sources, [root, tree])
        verified, unmapped = result.rows
        self.assertEqual(verified.labels, {"directory": CANARY_DIR, "name": CANARY_NAME})
        self.assertEqual(unmapped.labels, {"directory": CANARY_DIR + "-2"})  # no name without identity
        self.assertNotIn(CANARY_DIR, repr(result))
        self.assertNotIn(CANARY_NAME, repr(result))
        for row in result.rows:
            for name in ("key", "instance_key", "reasons", "terminal", "session_id", "source", "evidence"):
                self.assertNotIn("canary", json.dumps(getattr(row, name)))

    def test_directory_is_read_pinned_and_cached_per_instance(self):
        sources = self.sources(labels=("directory",))
        root = entry(100, start=start_for(60), agent="gemini")
        self.process(100, root.start_ticks)
        reads = mock.patch.object(ss.os, "readlink", wraps=os.readlink)
        with reads as readlink:
            self.assertEqual(self.observe(sources, [root], advance=1).rows[0].labels, {"directory": CANARY_DIR})
            self.process(100, root.start_ticks, cwd="/elsewhere/moved")
            self.assertEqual(self.observe(sources, [root], advance=29).rows[0].labels, {"directory": CANARY_DIR})
            self.assertEqual(readlink.call_count, 1)
            self.assertEqual(self.observe(sources, [root], advance=1.5).rows[0].labels, {"directory": "moved"})
            self.assertEqual(readlink.call_count, 2)
        # Another instance at the same PID: the link is not read for the wrong process.
        reused = root._replace(start_ticks=root.start_ticks + 1, process_key="f" * 64)
        self.assertEqual(self.observe(sources, [reused]).rows[0].labels, {})
        # Unsafe or unusable names give no label.
        for target in ("/home/x/" + "a" * 65, "/home/x/tab\there", "relative/path"):
            with self.subTest(target=target):
                self.process(100, root.start_ticks, cwd=target)
                fresh = self.sources(labels=("directory",))
                self.assertEqual(self.observe(fresh, [root]).rows[0].labels, {})
        # A process of another owner is never read.
        fresh = self.sources(labels=("directory",))
        with mock.patch.object(ss.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.observe(fresh, [root]).rows[0].labels, {})


class FakeCensus:
    def __init__(self, recognised, census_view=None):
        self.answer, self.census_view, self.views = recognised, census_view, 0

    def recognised(self):
        return self.answer

    def links(self):
        self.views += 1
        return self.census_view

    def outline(self):
        return None if self.census_view is None else dataclasses.replace(self.census_view, entries=())


class CheapCheck(Fixture):
    def test_no_view_without_a_recognised_agent(self):
        sources = self.sources()
        census = FakeCensus(False, view([entry(100), entry(101, 100)]))
        result = sources.observe_census(census, None, self.now)
        self.assertEqual((census.views, result.available, result.rows, result.failures), (0, True, (), set()))
        self.assertEqual(result.states, {"claude": "idle", "codex": "disabled", "process_tree": "working"})
        census = FakeCensus(True, view([entry(100, start=start_for(60), agent="gemini")]))
        self.assertEqual((len(sources.observe_census(census, None, self.now).rows), census.views), (1, 1))
        census = FakeCensus(None)
        result = sources.observe_census(census, None, self.now)
        self.assertEqual((census.views, result.available, result.reasons), (0, False, ("census_unavailable",)))

    def test_the_shortcut_equals_the_full_path(self):
        # Without a recognised agent observe_census builds no view; its result is still exactly
        # that of observe() over the full view, gaps of the census included (rule 13: an
        # incomplete census is a failure whether or not an agent was found).
        rng = random.Random(13)
        statuses = ("none", "ambiguous", "excluded")
        for case in range(400):
            pids = sorted(rng.sample(range(2, 400), rng.randint(0, 12)))
            entries = [entry(pid, rng.choice([1, *pids[:index]]) if index else 1, status=rng.choice(statuses),
                             user=rng.random() < 0.8, ns=rng.choice((NS, NS, NS + 1)))
                       for index, pid in enumerate(pids)]
            census_view = view(entries, complete=rng.random() < 0.6, ns=rng.choice((NS, NS, NS, None)),
                               boot=rng.choice((BOOT, BOOT, BOOT, "")))
            orca = rng.choice((None, ss.OrcaClaims("working", {}, frozenset(), {}, 5),
                               ss.OrcaClaims("unavailable", {}, frozenset(), {}, None)))
            with self.subTest(case=case):
                full, cheap = self.sources(), self.sources()
                census = FakeCensus(False, census_view)
                expected = full.observe(census_view, orca, self.now)
                result = cheap.observe_census(census, orca, self.now)
                self.assertEqual(census.views, 0)
                self.assertEqual(result, expected)
                if not census_view.complete and census_view.boot_id:
                    self.assertEqual(result.reasons, ("census_incomplete",))

    def test_a_census_gives_the_rows_of_the_reference_path(self):
        # 0.9.0 gave observe() the full view and built its trees with REFERENCE. observe_census on
        # a census with the same table gives the same rows (each with its tree), sums, reasons,
        # counts, states and overlaps, without building the view. Orca's claims are random: roots
        # and other processes of the table, deep ancestors included.
        rng = random.Random(92)
        met = dict.fromkeys(("rows", "claimed", "held", "overlap", "member_limit", "row_limit", "invalid"), 0)
        for case, shape, table in random_tables(220, seed=93):
            idents = [(item.pid, item.start_ticks) for item in table.entries]
            chosen = rng.sample(idents, min(len(idents), rng.choice((0, 1, 5, 40))))
            orca = rng.choice((None, ss.WAITING, ss.OrcaClaims(
                "working", {ident: f"orca:{index}" for index, ident in enumerate(chosen)},
                frozenset(rng.sample(idents, min(len(idents), 2))),
                {ident: rng.randrange(NOW_TICKS) for ident in chosen}, rng.choice((None, 500, 9000)))))
            with self.subTest(case=case, shape=shape), census_of(table) as census:
                old, new = (self.sources(("process-tree",)) for _ in range(2))
                with mock.patch.object(ss.local_sessions, "local_trees", REFERENCE):
                    expected = old.observe(table if table.boot_id else None, orca, self.now)
                with mock.patch.object(process_monitor.Census, "view", side_effect=AssertionError("a full view")):
                    result = new.observe_census(census, orca, self.now)
                self.assertEqual(plain(result), plain(expected))
                self.assertEqual(new._asked, old._asked)
            for name, true in (("rows", result.rows), ("claimed", result.roots["orca"]),
                               ("held", result.roots["held"]), ("overlap", result.overlaps),
                               ("invalid", result.roots["invalid"]),
                               *((code, code in result.reasons) for code in ("member_limit", "row_limit"))):
                met[name] += bool(true)
        self.assertGreaterEqual(min(count for name, count in met.items() if name != "invalid"), 5, met)

    def test_close_is_idempotent(self):
        sources = self.sources(labels=("directory",))
        root = entry(100, start=start_for(60), agent="gemini")
        self.process(100, root.start_ticks)
        self.observe(sources, [root])
        self.assertIsNotNone(sources._directories._proc)
        sources.close()
        sources.close()
        self.assertIsNone(sources._directories._proc)


if __name__ == "__main__":
    unittest.main()
