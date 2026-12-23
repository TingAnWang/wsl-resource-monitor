"""Local session rows in dashboard frames: the merge with the Orca path, session_discovery, the
settings and the statuses of rule 13. Fake census views, fake Orca observations and fixture
Claude records in temporary directories only."""

import contextlib
from copy import deepcopy
from functools import partial
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from wsl_resource import cli, dashboard, process_monitor, session_cache, session_monitor
from wsl_resource import session_sources as ss

if __package__:
    from .test_dashboard import PRIVATE, controlled
    from .test_local_sessions import HZ, NS, entry, view
    from .test_process_dashboard import process_frame
    from .test_session_cli import fake_metadata, observation, primed, settle
else:
    from test_dashboard import PRIVATE, controlled
    from test_local_sessions import HZ, NS, entry, view
    from test_process_dashboard import process_frame
    from test_session_cli import fake_metadata, observation, primed, settle

MACHINE = "0123456789abcdef0123456789abcdef"
SID = "f49729d1-0a3c-4d1e-9b2a-7c5e8d9f0a1b"
CANARY = "canary-label-Vb3"
NOW_TICKS = 10000
ROW_FIELDS = {"id", "instance_key", "agent", "name", "mapping_status", "control_mode", "metrics", "coverage",
              "reasons"}


def start_for(age):
    return NOW_TICKS - round(age * HZ)


class FakeCensus:
    """process_monitor.Census as the sampler uses it: observe(), recognised(), links() (here a full
    view, which has the same interface), outline(), reset(), close()."""

    def __init__(self):
        self.raw = process_frame()
        self.raw["coverage"]["reasons"] = []  # the census's issue codes
        self.entries = []
        self.failing = False
        self.complete = True
        self.views = 0

    def observe(self):
        if self.failing:
            raise RuntimeError(PRIVATE)
        return deepcopy(self.raw)

    def recognised(self):
        return None if self.failing else any(e.recognition_status == "matched" for e in self.entries)

    def links(self):
        self.views += 1
        return view(self.entries, complete=self.complete)

    def outline(self):
        return view((), complete=self.complete)

    def reset(self):
        pass

    def close(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.config = self.base / "claude"
        (self.config / "sessions").mkdir(parents=True)
        self.config.chmod(0o700)
        (self.config / "sessions").chmod(0o700)
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.real_sessions = session_monitor.probe_sessions
        self.real_fetch = session_monitor.fetch_metadata
        self.orca = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                       return_value=observation(1)))
        self.fetch = fake_metadata(self)
        self.enterContext(mock.patch.object(session_monitor, "compile_cache_directory", return_value=None))
        self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=()))
        self.census = FakeCensus()
        self.enterContext(mock.patch.object(process_monitor, "Census", lambda **kwargs: self.census))
        self.clock = self.enterContext(mock.patch.object(dashboard.time, "monotonic", return_value=10))
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.clock.return_value))
        # The fixture's PID namespace and machine, so that fixture records verify.
        self.enterContext(mock.patch.object(ss, "SessionSources", partial(
            ss.SessionSources, namespace=NS, machine=MACHINE, proc_root=str(self.base / "proc"))))

    def orca_absent(self):
        """Auto discovery with no Orca CLI installed."""
        self.orca.side_effect = self.real_sessions
        self.fetch.side_effect = self.real_fetch
        self.enterContext(mock.patch.object(session_monitor, "_executable", side_effect=RuntimeError("missing")))

    def sampler(self, mode="auto", **options):
        options.setdefault("claude_config_dir", self.config)
        return primed(dashboard.Sampler(Path("unused"), 2, discovery=mode, **options), self)

    def record(self, pid, start, sid=SID, **fields):
        data = {"pid": pid, "sessionId": sid, "procStart": str(start), "pidDomain": f"linux:{MACHINE}:pid:[{NS}]",
                "name": CANARY, "cwd": "/home/someone/" + CANARY, **fields}
        path = self.config / "sessions" / f"{pid}.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def tick(self, sampler, seconds=None):
        self.clock.return_value = self.clock.return_value + 2 if seconds is None else seconds
        settle(sampler)
        sampler.sample()
        frame = sampler.read()
        text = json.dumps(frame, allow_nan=False)
        self.assertNotIn(PRIVATE, text)
        return frame

    def agents(self):
        """A verified Claude root with a child, and a Gemini root with no session identity."""
        claude = entry(4242, start=start_for(60), agent="claude", terminal="pts/3", cpu=10.0, rss=1000, threads=4)
        child = entry(4243, 4242, start=start_for(50), cpu=None, rss=500, threads=2)
        gemini = entry(5000, start=start_for(40), agent="gemini", cpu=1.0, rss=300, threads=1)
        self.record(4242, claude.start_ticks)
        self.census.entries = [claude, child, gemini, entry(6000)]
        return claude, gemini


class LocalRows(Base):
    def test_local_rows_when_orca_is_not_installed(self):
        self.orca_absent()
        claude, gemini = self.agents()
        sampler = self.sampler()
        first = self.tick(sampler)
        frame = self.tick(sampler)
        # Orca absent is a normal state (decision 4): nothing is partial for that alone.
        self.assertEqual({key: frame["sampling"][key] for key in ("status", "warnings", "age_seconds")},
                         {"status": "ok", "warnings": [], "age_seconds": 0})
        sampling = frame["session_sampling"]
        self.assertEqual((sampling["status"], sampling["sequence"], sampling["warnings"],
                          sampling["interval_seconds"], sampling["retry_after_seconds"]),
                         ("ok", first["session_sampling"]["sequence"] + 1, [], 2, None))
        verified, tree = frame["sessions"]
        self.assertLessEqual(ROW_FIELDS, set(verified))
        self.assertEqual({key: verified[key] for key in ROW_FIELDS - {"metrics", "instance_key"}}, {
            "id": f"claude:{SID}", "agent": "claude", "name": "claude f49729d1-0a3", "mapping_status": "verified",
            "control_mode": "observe_only", "coverage": ["Some processes have no CPU rate yet; CPU is a lower bound."],
            "reasons": ["partial_baseline"]})
        self.assertRegex(verified["instance_key"], "^[0-9a-f]{64}$")
        self.assertEqual({key: verified["metrics"][key] for key in
                          ("cpu_percent_one_core", "cpu_percent_machine", "memory_bytes", "tasks", "processes")},
                         {"cpu_percent_one_core": 10.0, "cpu_percent_machine": 2.5, "memory_bytes": 1500,
                          "tasks": 6, "processes": 2})
        self.assertTrue(all(verified["metrics"][key] is None for key in dashboard._METRICS
                            if key not in ("cpu_percent_one_core", "cpu_percent_machine", "memory_bytes", "tasks",
                                           "processes")))
        self.assertEqual({key: verified[key] for key in ("source", "evidence", "root_pid", "terminal", "age_seconds",
                                                         "nested_agents", "missing")},
                         {"source": "agent_file", "evidence": "claude_session_file", "root_pid": 4242,
                          "terminal": "pts/3", "age_seconds": 60.0, "nested_agents": 0,
                          "missing": {"cpu_percent_one_core": 1, "memory_bytes": 0, "tasks": 0}})
        self.assertNotIn("labels", verified)
        self.assertNotIn("sessions_count", verified)
        # A row without session identity is still measured, and its generated name holds the PID only.
        self.assertEqual((tree["id"], tree["name"], tree["mapping_status"], tree["source"], tree["evidence"],
                          tree["reasons"], tree["metrics"]["memory_bytes"]),
                         (f"tree:gemini:{gemini.process_key[:32]}", "gemini pid 5000", "unmapped", "process_tree",
                          "process_tree", ["no_session_identity"], 300))
        self.assertRegex(tree["instance_key"], "^[0-9a-f]{64}$")
        discovery = frame["session_discovery"]
        self.assertEqual(discovery, {
            "status": "ok",
            "sources": {"orca": {"enabled": True, "state": "absent", "rows": 0},
                        "claude": {"enabled": True, "state": "working", "rows": 1},
                        "codex": {"enabled": False, "state": "disabled", "rows": 0},
                        "process_tree": {"enabled": True, "state": "working", "rows": 1}},
            "rows": 2,
            "roots": {"seen": 2, "shown": 2, "orca": 0, "settling": 0, "held": 0, "hidden": 0, "truncated": 0,
                      "invalid": 0, "nested": 0, "excluded": 0},
            "labels": [], "notes": ["Orca is not installed."], "coverage": [],
            "failure_codes": sorted((dashboard._ORCA_FAILURES | ss.FAILURES) & dashboard._REASONS.keys()),
            "settle_seconds": 3, "hold_seconds": 30})
        self.assertNotIn(CANARY, json.dumps(frame))
        # A new root: a neutral event once it is shown.
        late = entry(7000, start=start_for(10), agent="gemini")
        self.census.entries.append(late)
        events = self.tick(sampler)["events"]
        self.assertEqual([(e["scope_id"], e["message"], e["severity"]) for e in events],
                         [(f"tree:gemini:{late.process_key[:32]}", "First observed as unmapped", "info")])

    def test_local_rows_are_refreshed_every_tick(self):
        self.orca_absent()
        self.agents()
        sampler = self.sampler()
        self.tick(sampler)
        before = self.census.views
        self.census.entries[0] = self.census.entries[0]._replace(rss_bytes=5000)
        frame = self.tick(sampler)
        self.assertEqual(self.census.views, before + 1)
        self.assertEqual(frame["sessions"][0]["metrics"]["memory_bytes"], 5500)
        # Nothing recognised: no view is built at all.
        self.census.entries = [entry(6000)]
        frame = self.tick(sampler)
        self.assertEqual((self.census.views, frame["sessions"]), (before + 1, []))
        self.assertEqual(frame["session_discovery"]["sources"]["claude"]["state"], "idle")

    def test_orca_and_local_rows_together(self):
        claude, _ = self.agents()
        orca_root = entry(101, start=20, agent="codex")  # the root of the Orca fixture's verified row
        self.census.entries.append(orca_root)
        sampler = self.sampler()
        frame = self.tick(sampler)
        self.assertEqual(frame["sampling"]["status"], "ok")
        self.assertEqual([(row["id"], row["source"]) for row in frame["sessions"]],
                         [("orca:alpha", "orca"), (f"claude:{SID}", "agent_file"),
                          (frame["sessions"][2]["id"], "process_tree")])
        orca = frame["sessions"][0]
        self.assertEqual((orca["evidence"], orca["root_pid"], orca["mapping_status"]),
                         ("orca_pane_and_procfs", 101, "verified"))
        self.assertNotIn("terminal", orca)
        discovery = frame["session_discovery"]
        self.assertEqual({name: (source["state"], source["rows"]) for name, source in discovery["sources"].items()},
                         {"orca": ("working", 1), "claude": ("working", 1), "codex": ("disabled", 0),
                          "process_tree": ("working", 1)})
        self.assertEqual((discovery["roots"]["orca"], discovery["roots"]["shown"]), (1, 2))
        self.assertEqual(frame["session_sampling"]["metadata_status"], "ok")

    def test_a_young_root_waits_for_orca_and_asks_for_an_early_look(self):
        young = entry(4242, start=start_for(10), agent="claude")
        self.record(4242, young.start_ticks)
        self.census.entries = [young]
        sampler = self.sampler()
        frame = self.tick(sampler)
        self.assertEqual(frame["sessions"][0]["id"], "orca:alpha")
        self.assertEqual(len(frame["sessions"]), 1)
        self.assertEqual(frame["session_discovery"]["roots"]["held"], 1)
        self.assertIn("1 agent process is held while Orca may still report it.",
                      frame["session_discovery"]["notes"])
        self.assertTrue(sampler._metadata.urgent)
        self.assertEqual(frame["sampling"]["status"], "ok")

    def test_roots_wait_while_orca_first_result_is_pending(self):
        # Decision 5 as corrected: while Orca's first refresh runs, every root of an agent Orca can
        # report is held, whatever its age, for a bounded wait; others are shown.
        young, old = entry(4242, start=start_for(10), agent="claude"), entry(4300, start=start_for(40), agent="claude")
        gemini_like = entry(4400, start=start_for(40), agent="agy")  # not an agent Orca reports
        self.record(4242, young.start_ticks)
        self.census.entries = [young, old, gemini_like]
        gate = threading.Event()
        self.fetch.side_effect = lambda *args, **kwargs: gate.wait(5) and None
        sampler = dashboard.Sampler(Path("unused"), 2, discovery="auto", claude_config_dir=self.config)
        self.addCleanup(sampler.close)
        self.addCleanup(gate.set)  # runs first: the refresh ends before close() joins it
        sampler.sample()
        frame = sampler.read()
        discovery = frame["session_discovery"]
        self.assertEqual((discovery["sources"]["orca"]["state"], discovery["roots"]["held"]), ("waiting", 2))
        self.assertEqual([row["root_pid"] for row in frame["sessions"]], [4400])
        self.assertIn("Waiting for the first Orca observation.", discovery["notes"])
        self.assertIn("2 agent processes are held while Orca may still report them.", discovery["notes"])

    def test_orca_partial_still_claims_its_roots(self):
        # An Orca observation with a diagnostic warning (status partial) still reports its rows:
        # their roots get no local row, so no agent is listed twice.
        self.agents()
        self.census.entries.append(entry(101, start=20, agent="codex"))  # the Orca row's root
        partial_observation = observation(1)
        partial_observation["warnings"] = ["A diagnostic."]
        self.orca.return_value = partial_observation
        frame = self.tick(self.sampler())
        self.assertEqual(frame["session_sampling"]["status"], "partial")
        self.assertEqual(frame["session_discovery"]["sources"]["orca"]["state"], "working")
        self.assertEqual([row["root_pid"] for row in frame["sessions"]], [101, 4242, 5000])
        self.assertEqual([row["source"] for row in frame["sessions"]][0], "orca")
        self.assertEqual(frame["session_discovery"]["roots"]["orca"], 1)

    def test_local_failure_with_orca_working_is_partial(self):
        # The local tier failed but Orca rows are listed: session discovery is partial, not
        # unavailable (with Orca absent or failing it is unavailable).
        self.agents()
        self.census.failing = True
        frame = self.tick(self.sampler())
        discovery = frame["session_discovery"]
        self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"]), ("partial", "working"))
        self.assertEqual([row["id"] for row in frame["sessions"]], ["orca:alpha"])

    def test_orca_failing(self):
        self.agents()
        self.orca.side_effect = RuntimeError(PRIVATE)
        sampler = self.sampler()
        frame = self.tick(sampler)
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertIn("Orca session probe failed.", frame["sampling"]["warnings"])
        sampling = frame["session_sampling"]
        self.assertEqual((sampling["status"], sampling["warnings"]), ("partial", ["Orca session probe failed."]))
        discovery = frame["session_discovery"]
        self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"], discovery["coverage"]),
                         ("partial", "failing", ["Orca session probe failed."]))
        self.assertEqual([row["source"] for row in frame["sessions"]], ["agent_file", "process_tree"])

    def test_process_discovery_has_no_orca(self):
        self.agents()
        sampler = self.sampler("process")
        frame = self.tick(sampler)
        self.orca.assert_not_called()
        self.fetch.assert_not_called()
        self.assertEqual(frame["session_discovery"]["sources"]["orca"], {"enabled": False, "state": "disabled",
                                                                         "rows": 0})
        self.assertEqual(frame["session_discovery"]["notes"], [])
        self.assertEqual((frame["session_sampling"]["status"], frame["session_sampling"]["metadata_status"]),
                         ("ok", "disabled"))
        self.assertEqual(len(frame["sessions"]), 2)

    def test_orca_discovery_frames_are_as_before(self):
        sampler = self.sampler("orca", claude_config_dir=None)
        frame = self.tick(sampler)
        self.assertEqual(frame["session_sampling"]["interval_seconds"], 6)
        self.assertEqual(frame["sessions"][0]["source"], "orca")
        self.assertEqual({name: source["state"] for name, source in frame["session_discovery"]["sources"].items()},
                         {"orca": "working", "claude": "disabled", "codex": "disabled", "process_tree": "disabled"})
        self.assertIsNone(frame["session_discovery"]["roots"])

    def test_only_source_an_absent_orca(self):
        # Decision 4 of the contract's section 12: with Orca the only source and not installed,
        # session_discovery stays unavailable, with the neutral note and nothing amber, whether
        # the list says so (--session-sources orca) or the mode does (--discovery orca).
        self.orca_absent()
        for mode, options in (("auto", {"session_sources": "orca"}), ("orca", {})):
            with self.subTest(mode=mode):
                frame = self.tick(self.sampler(mode, claude_config_dir=None, **options))
                discovery = frame["session_discovery"]
                self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"], discovery["notes"],
                                  discovery["coverage"]), ("unavailable", "absent", ["Orca is not installed."], []))
                self.assertEqual(frame["sampling"]["status"], "ok")
                self.assertEqual(frame["session_sampling"]["status"], "unavailable")
        # A configured CLI that is missing stays a failure in either mode.
        for mode in ("auto", "orca"):
            with self.subTest(mode=mode, configured=True):
                frame = self.tick(self.sampler(mode, claude_config_dir=None, session_sources="orca",
                                               orca_cli="/missing/orca"))
                self.assertEqual(frame["session_discovery"]["sources"]["orca"]["state"], "failing")
                self.assertEqual(frame["sampling"]["status"], "partial")

    def test_labels_only_in_the_labels_object(self):
        self.orca_absent()
        claude, gemini = self.agents()
        for pid, start in ((4242, claude.start_ticks), (5000, gemini.start_ticks)):
            directory = self.base / "proc" / str(pid)
            directory.mkdir(parents=True)
            fields = ["0"] * 22
            fields[0], fields[19] = "S", str(start)
            (directory / "stat").write_text(f"{pid} (x) " + " ".join(fields))
            (directory / "cwd").symlink_to(f"/home/someone/{CANARY}-{pid}")
        off = self.tick(self.sampler())
        self.assertNotIn(CANARY, json.dumps(off))
        sampler = self.sampler(session_labels=("directory", "name"))
        frame = self.tick(sampler)
        verified, tree = frame["sessions"]
        self.assertEqual(verified["labels"], {"directory": f"{CANARY}-4242", "name": CANARY})
        self.assertEqual(tree["labels"], {"directory": f"{CANARY}-5000"})
        self.assertEqual(frame["session_discovery"]["labels"], ["directory", "name"])
        stripped = deepcopy(frame)
        for row in stripped["sessions"]:
            del row["labels"]
        self.assertNotIn(CANARY, json.dumps(stripped))
        self.assertNotIn(CANARY, verified["name"] + tree["name"])


class Settings(Base):
    def test_conflicts_are_usage_errors(self):
        for mode, options, message in (
                ("orca", {"session_sources": "claude", "claude_config_dir": None}, "require auto or process"),
                ("process", {"session_sources": "orca,claude"}, "requires auto or orca discovery"),
                ("auto", {"session_sources": "orca", "session_labels": ("directory",), "claude_config_dir": None},
                 "--session-labels requires"),
                ("orca", {"claude_config_dir": "/fixture"}, "--claude-config-dir requires"),
                ("auto", {"codex_home": "/fixture"}, "--codex-home requires")):
            with self.subTest(mode=mode, options=options), self.assertRaisesRegex(ValueError, message):
                dashboard.Sampler(Path("unused"), 2, discovery=mode, **options)
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            self.assertEqual(cli.main(["dashboard", "--discovery", "orca", "--session-sources", "claude"]), 125)
        self.assertIn("require auto or process discovery", error.getvalue())
        for option, value in (("--session-sources", "orca,gemini"), ("--session-sources", ""),
                              ("--session-labels", "cwd"), ("--claude-config-dir", ""), ("--codex-home", "")):
            with self.subTest(option=option, value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    cli.main(["dashboard", option, value])
                self.assertEqual(raised.exception.code, 2)

    def test_options_reach_the_sampler_and_startup_output_names_the_sources(self):
        with mock.patch.object(dashboard, "serve") as serve, mock.patch.object(
                cli.records, "default_state_dir", return_value=Path("unused")):
            cli.main(["dashboard", "--session-sources", "claude,codex", "--session-labels", "name",
                      "--claude-config-dir", "/fixture/claude", "--codex-home", "~/fixture"])
        self.assertEqual({key: serve.call_args.kwargs[key] for key in (
            "session_sources", "session_labels", "claude_config_dir", "codex_home")},
            {"session_sources": ("claude", "codex"), "session_labels": ("name",),
             "claude_config_dir": "/fixture/claude", "codex_home": "~/fixture"})
        output = io.StringIO()
        with mock.patch.object(dashboard, "DashboardServer") as server, \
                mock.patch.object(dashboard.Sampler, "run"), contextlib.redirect_stdout(output):
            server.return_value.__enter__.return_value.url = "http://127.0.0.1:1/#token=fixture"
            dashboard.serve(Path("unused"), port=0, discovery="process", session_labels=("directory",),
                            claude_config_dir=str(self.config))
        self.assertEqual(output.getvalue().splitlines(), [
            "Open http://127.0.0.1:1/#token=fixture",
            "Copy the whole link, including the part after #. Without that part the page shows no data.",
            "Session sources: claude, process-tree; labels: directory",
            "Alerts: waiting 15 s, finished 60 s, job, memory 90% for 60 s"])


class Statuses(Base):
    """The rows of the statuses table (rule 13) for the local tiers; test_dashboard_statuses.py has
    the process and Orca rows."""

    def frame(self, mode="process", **options):
        return self.tick(self.sampler(mode, **options))

    def test_local_census_failure(self):
        self.orca_absent()
        self.agents()
        self.census.failing = True
        frame = self.frame("auto")
        self.assertEqual(frame["session_sampling"]["status"], "error")
        self.assertIn("The process census was unavailable; local sessions are not shown.",
                      frame["session_discovery"]["coverage"])
        self.assertEqual(frame["session_discovery"]["status"], "unavailable")
        self.census.failing, self.census.complete = False, False
        frame = self.frame("auto")
        self.assertEqual(frame["session_sampling"]["status"], "partial")
        self.assertIn("The process census was incomplete; local sessions may be missing.",
                      frame["session_sampling"]["warnings"])
        # The same with no recognised agent, when no view is built: an agent may be among the
        # processes the census missed (rule 13: a real failure is never ok).
        self.census.entries, views = [entry(6000)], self.census.views
        frame = self.frame("auto")
        self.assertEqual(self.census.views, views)
        self.assertEqual((frame["session_sampling"]["status"], frame["session_discovery"]["status"]),
                         ("partial", "partial"))
        self.assertIn("The process census was incomplete; local sessions may be missing.",
                      frame["session_discovery"]["coverage"])

    def test_local_evidence_failures_are_partial(self):
        self.orca_absent()
        claude, _ = self.agents()
        (self.config / "sessions" / "4242.json").write_text("[1]")  # complete JSON, unsupported shape
        frame = self.frame("auto")
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["session_sampling"]["warnings"],
                         ["A session record of a running agent has an unsupported format."])
        self.assertEqual(frame["session_discovery"]["sources"]["claude"]["state"], "failing")
        self.assertEqual(frame["sessions"][0]["reasons"], ["partial_baseline", "agent_file_unsupported"])
        # Two roots claiming one session: a failure, and a warning event.
        self.record(4242, claude.start_ticks)
        twin = entry(4300, start=start_for(30), agent="claude")
        self.record(4300, twin.start_ticks)
        self.census.entries.append(twin)
        sampler = self.sampler("auto")
        self.tick(sampler)
        self.census.entries.append(entry(4400, start=start_for(20), agent="claude"))
        self.record(4400, start_for(20))
        frame = self.tick(sampler)
        self.assertIn("Two agent processes claim the same session.", frame["session_sampling"]["warnings"])
        self.assertEqual({e["severity"] for e in frame["events"]}, {"warning"})

    def test_expected_local_gaps_are_notes(self):
        self.orca_absent()
        settling = entry(4242, start=start_for(1), agent="claude")
        outside = entry(4300, start=start_for(50), agent="codex", user=False)
        self.census.entries = [settling, outside, entry(4400, start=start_for(50), agent="gemini")]
        frame = self.frame("auto", session_sources="claude")
        self.assertEqual((frame["sampling"]["status"], frame["session_sampling"]["status"]), ("ok", "ok"))
        self.assertEqual(frame["session_discovery"]["notes"], [
            "1 new agent process is settling; a row appears once it is 3 seconds old.",
            "1 agent process has no session identity and the process-tree source is off.",
            "1 agent process is outside the user scope or the monitor's PID namespace."])
        self.assertEqual(frame["sessions"], [])
        # Decision 3 of the contract's section 12: grammatical for every count.
        self.census.entries = [settling, settling._replace(pid=4243), outside, outside._replace(pid=4301),
                               entry(4400, start=start_for(50), agent="gemini"),
                               entry(4401, start=start_for(50), agent="opencode"),
                               entry(4402, 4400, start=start_for(40), agent="codex"),
                               entry(4403, 4401, start=start_for(40), agent="codex")]
        frame = self.frame("auto", session_sources="claude")
        self.assertEqual(frame["session_discovery"]["notes"], [
            "2 new agent processes are settling; a row appears once they are 3 seconds old.",
            "2 agent processes have no session identity and the process-tree source is off.",
            "2 agent processes run inside other agents' process trees and count in those rows.",
            "2 agent processes are outside the user scope or the monitor's PID namespace."])
        self.census.entries = self.census.entries[:1] + self.census.entries[4:5] + self.census.entries[6:7]
        frame = self.frame("auto", session_sources="claude")
        self.assertIn("1 agent process runs inside another agent's process tree and counts in that row.",
                      frame["session_discovery"]["notes"])

    def test_durations_and_failure_codes(self):
        # Decisions 1 and 2 of the contract's section 12: the durations the server applies, with a
        # local source on, and the server's list of failure codes in every frame.
        self.orca_absent()
        frame = self.frame("auto")
        discovery = frame["session_discovery"]
        self.assertEqual((discovery["settle_seconds"], discovery["hold_seconds"]),
                         (ss.SETTLE_SECONDS, ss.ORCA_HOLD_SECONDS))
        self.assertEqual(discovery["failure_codes"], sorted(discovery["failure_codes"]))
        self.assertEqual(set(discovery["failure_codes"]), {
            "agent_file_unreadable", "agent_file_unsupported", "census_incomplete", "cpu_count_unavailable",
            "cpu_reset", "identity_conflict", "member_limit", "metadata_incomplete", "missing_counters",
            "unreadable_identity"})
        # Every listed code is one a frame can carry (with a sentence); no expected-gap code is listed.
        self.assertLessEqual(set(discovery["failure_codes"]), set(dashboard._REASONS))
        for code in ("no_session_identity", "agent_file_settling", "agent_file_stale", "pid_namespace_mismatch",
                     "multiple_sessions", "nested_overlap", "partial_baseline", "member_changed", "metadata_stale"):
            self.assertNotIn(code, discovery["failure_codes"])
        orca_only = self.tick(self.sampler("orca", claude_config_dir=None))["session_discovery"]
        self.assertEqual(orca_only["failure_codes"], discovery["failure_codes"])
        self.assertNotIn("settle_seconds", orca_only)
        self.assertNotIn("hold_seconds", orca_only)


class OldPage(Base):
    """A page against frames with local rows (tests/test_dashboard_compat.js): this tree's page, or the
    unchanged 0.8.0 page when DASHBOARD_STATIC names the static directory of a 0.8.0 tree."""

    def test_old_page_shows_local_rows(self):
        node = shutil.which("node")
        if not node or int(subprocess.check_output(
                [node, "-p", "process.versions.node.split('.')[0]"], timeout=5)) < 18:
            self.skipTest("Optional JavaScript checks require Node.js 18+")
        self.orca_absent()
        self.agents()
        sampler = self.sampler()
        frames = [self.tick(sampler) for _ in range(3)]
        names = [row["name"] for row in frames[-1]["sessions"]]
        self.assertEqual(names, ["claude f49729d1-0a3", "gemini pid 5000"])
        path = self.base / "frames.json"
        path.write_text(json.dumps({"frames": frames, "expect": {
            "status": "Connected", "names": names, "absent": [CANARY], "sampling": "ok"}}))
        run = subprocess.run([node, "--test", str(Path(__file__).with_name("test_dashboard_compat.js"))],
                             capture_output=True, text=True, timeout=30, env={**os.environ, "DASHBOARD_FRAMES": str(path)})
        self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-2000:])


class Documents(unittest.TestCase):
    """The documents name every reason code, setting, source state and frame field the server emits."""

    def test_documents_cover_the_frame_additions_and_settings(self):
        root = Path(__file__).resolve().parent.parent
        api = (root / "docs" / "DASHBOARD_API.md").read_text(encoding="utf-8")
        guide = (root / "docs" / "DASHBOARD.md").read_text(encoding="utf-8")
        observations = (root / "docs" / "SESSION_OBSERVATIONS.md").read_text(encoding="utf-8")
        for code in dashboard._REASONS:
            self.assertIn(f"`{code}`", api)
        for option in ("--session-sources", "--session-labels", "--claude-config-dir", "--codex-home"):
            self.assertIn(option, api)
            self.assertIn(option, guide)
        for name in ("session_discovery", "source", "evidence", "root_pid", "terminal", "age_seconds",
                     "nested_agents", "missing", "sessions_count", "labels", "notes", "expected_gaps",
                     "not_returned", "exited_during_scan", "readings_withheld", "rate_pending",
                     "disabled", "waiting", "working", "idle", "absent", "failing",
                     "seen", "shown", "settling", "held", "hidden", "truncated", "invalid", "nested", "excluded",
                     "settle_seconds", "hold_seconds", "failure_codes"):
            self.assertIn(f"`{name}`", api)
        for anchor in ("## Local session rows", "### Session discovery", "### Expected gaps and failures"):
            self.assertIn(anchor, api)
        self.assertIn("## Local session sources", observations)
        self.assertIn("the agent's own statement", observations)
        self.assertIn("### Agent sessions without Orca", guide)


if __name__ == "__main__":
    unittest.main()
