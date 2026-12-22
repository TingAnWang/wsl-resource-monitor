"""Offline session CLI checks. Discovery, payloads and manager calls are never live."""

import argparse
import contextlib
import dataclasses
import errno
import functools
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

import delta_resource
from delta_resource import backend, cli, records, runner, session_identity, session_monitor, session_records
from delta_resource import process_monitor, session_sources

try:
    from .test_capabilities import agent_directory_guard
    from .test_local_sessions import BOOT, NS, entry, view
    from .test_session_record_compat import recorder_080
    from .test_session_sources import CANARY_DIR, CANARY_NAME, MACHINE, SID, SID2
except ImportError:
    from test_capabilities import agent_directory_guard
    from test_local_sessions import BOOT, NS, entry, view
    from test_session_record_compat import recorder_080
    from test_session_sources import CANARY_DIR, CANARY_NAME, MACHINE, SID, SID2

REAL_CENSUS = process_monitor.Census
# The fixture sets the status wait to 0; the shipped value, read before any test patches it.
SHIPPED_STATUS_RATE_SECONDS = session_monitor.STATUS_RATE_SECONDS

# The Orca source alone: the 0.8.0 session commands, which these tests describe.
ORCA_ONLY = ("--session-sources", "orca")

# A dashboard metadata bundle whose fetch postdates every fixture process.
BUNDLE = session_monitor.Metadata(monotonic_ns=1, boot_ticks=2**62)


def fake_metadata(test, bundle=BUNDLE):
    """Dashboard fixtures never run an Orca CLI or create a real compile cache."""
    return test.enterContext(mock.patch.object(session_monitor, "fetch_metadata", return_value=bundle))


def settle(sampler):
    """Fixture barrier: let a running metadata refresh finish. Production ticks never wait."""
    cache = sampler._metadata
    if cache is not None:
        with cache._condition:
            if not cache._condition.wait_for(lambda: not cache.in_flight or cache._result is not None, 2):
                raise AssertionError("metadata worker did not finish")


def primed(sampler, test=None):
    """Finish one refresh before the first tick, like a dashboard that is already running.

    Closing at cleanup joins the worker, so it cannot reach a later test's mocks."""
    if test is not None:
        test.addCleanup(sampler.close)
    if sampler._metadata is not None:
        sampler._metadata.poll(sampler._metadata.clock())
        settle(sampler)
    return sampler


def observation(tick):
    end = (tick + 1) * 10**9
    identity = {"pid": 101, "start_ticks": 20, "cgroup_id": "b" * 64}
    return {
        "schema": "delta-resource/session-observation-v1", "monotonic_ns": end,
        "timestamp_utc": f"2026-12-20T00:00:0{tick}Z", "boot_id": "00000000-1111-2222-3333-444444444444",
        "sessions": [{
            "session_key": "orca:alpha", "instance_key": "a" * 64, "orca_session_id": "alpha",
            "agent": "codex", "control_mode": "observe_only", "execution_host_id": "local",
            "terminal_handle": "term_123", "terminal_incarnation_id": "term_inst_1",
            "mapping_status": "verified", "mapping_source": "orca_pane_and_procfs",
            "root": {**identity, "uid": os.geteuid(), "pid_namespace": 400},
            "members": [{**identity, "cpu_ticks": 50 + 25 * tick, "threads_count": 2, "rss_bytes": 1024}],
            "metrics": {"cpu_percent_one_core": 25.0 if tick else None,
                        "cpu_percent_machine": 6.25 if tick else None,
                        "cpu_delta_seconds": 0.25 if tick else None,
                        "interval_seconds": 1.0 if tick else None,
                        "interval_start_monotonic_ns": end - 10**9 if tick else None,
                        "interval_end_monotonic_ns": end, "rss_bytes_sampled_sum": 1024,
                        "process_count": 1, "threads_count": 2, "gpu_memory_bytes": None},
            "coverage": {"partial": False, "truncated": False, "inclusive": True, "overlap": False,
                         "cpu_reset": False, "membership_changed": False,
                         "reasons": ["gpu_unattributed"] if tick else ["gpu_unattributed", "cpu_baseline"]},
        }],
        "coverage": {"logical_cpus": 4, "clock_ticks_per_second": 100,
                     "truncated": False, "overlap": False,
                     "partial": False, "census_complete": True, "metadata_complete": True},
        "warnings": [],
    }


class Clock:
    def __init__(self):
        self.elapsed = 0

    def monotonic(self):
        return self.elapsed

    def sleep(self, duration):
        self.elapsed += duration


class FakeCensus:
    """A process census that returns fixed views (FakeCensus.planned, taken in order) and never
    reads /proc. Without views it observes one boot with no process at all."""

    instances = []
    planned = []

    def __init__(self, **_options):
        self.views = FakeCensus.planned
        self.latest = None
        self.closed = False
        self.observed = 0
        FakeCensus.instances.append(self)

    def observe(self):
        if self.closed:
            raise ValueError("process census is closed")
        self.observed += 1
        item = self.views.pop(0) if self.views else empty_view(self.observed)
        if isinstance(item, BaseException):
            self.latest = None
            raise item
        self.latest = item
        return {"boot_id": item.boot_id, "monotonic_ns": item.monotonic_ns}

    def recognised(self):
        if self.closed:
            raise ValueError("process census is closed")
        if self.latest is None or not self.latest.boot_id:
            return None
        return any(entry.recognition_status == "matched" for entry in self.latest.entries)

    def view(self):
        return self.latest

    def reset(self):
        self.latest = None

    def close(self):
        self.closed = True


def empty_view(tick=1):
    from delta_resource.process_monitor import CensusView
    return CensusView(boot_id="00000000-1111-2222-3333-444444444444", scope="user", monotonic_ns=tick * 10**9,
                      boot_ns=100 * 10**9, clock_ticks_per_second=100, logical_cpus=4, pid_namespace=4026531836,
                      complete=True, reasons=(), entries=())


class SessionFixture(unittest.TestCase):
    def setUp(self):
        # Neither this machine's agent directories nor its /proc: fixtures only.
        self.enterContext(agent_directory_guard(proc_scans=True))
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private"
        self.enterContext(mock.patch.object(records, "default_state_dir", return_value=self.state))
        self.enterContext(mock.patch.object(cli, "time", Clock()))
        # The local session sources never read this machine: a fake census, and agent
        # directories in a temporary directory.
        agents = self.state.with_name("agents")
        self.enterContext(mock.patch.dict(os.environ, ORCA_TERMINAL_HANDLE="caller-only",
                                          ORCA_SESSION_ID="outside", API_KEY="private-value",
                                          CLAUDE_CONFIG_DIR=str(agents / "claude"),
                                          CODEX_HOME=str(agents / "codex")))
        from delta_resource import process_monitor
        FakeCensus.instances, FakeCensus.planned = [], []
        self.enterContext(mock.patch.object(process_monitor, "Census", FakeCensus))
        self.enterContext(mock.patch.object(session_monitor, "STATUS_RATE_SECONDS", 0))
        self.enterContext(mock.patch("subprocess.Popen", side_effect=AssertionError("no live commands")))
        self.enterContext(mock.patch("os.kill", side_effect=AssertionError("no signals")))
        self.enterContext(mock.patch.object(backend, "_output", side_effect=AssertionError("no manager")))
        self.enterContext(mock.patch.object(backend, "manager_lock", side_effect=contextlib.nullcontext))
        self.enterContext(mock.patch.object(backend, "boot_id", return_value="test-boot"))
        self.enterContext(mock.patch.object(records, "_boot_id", return_value="test-boot"))
        self.enterContext(mock.patch.object(cli.monitor, "probe_host", return_value={}))
        self.launch = self.enterContext(mock.patch.object(runner.Job, "run", autospec=True, return_value=0))

    def command(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(args))
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def job(self, *options):
        self.command("run", "--name", "one-attempt", *options, "--", "fixture",
                     "--session-id", "payload-argument")
        return self.launch.call_args.args[0]


class SessionCLI(SessionFixture):
    def setUp(self):
        super().setUp()
        self.discovery = SimpleNamespace(probe_sessions=mock.Mock(return_value=observation(0)),
                                         render_status=mock.Mock(return_value="Existing agents (observation only)"))
        self.history = SimpleNamespace(
            append_observation=mock.Mock(return_value=self.state / "observations.jsonl"),
            summarize=mock.Mock(return_value={"declared_sessions": [], "observed_sessions": [],
                                              "unassigned_jobs": [], "coverage": {}}),
            render_summary=mock.Mock(return_value="Declared jobs and separate observations"),
        )
        self.enterContext(mock.patch.object(delta_resource, "session_monitor", self.discovery, create=True))
        self.enterContext(mock.patch.object(delta_resource, "session_records", self.history, create=True))

    def test_full_immutable_declaration_and_separate_parent_fields(self):
        session = {"session_id": "review.1", "agent": "Reviewer 甲", "model": "model-v1",
                   "provider_session_id": "conversation-a", "effort": "high",
                   "assignment_id": "task_123", "parent_session_id": "team-1",
                   "orca_session_id": "orca-id", "terminal_handle": "term_explicit"}
        flags = [item for key, value in session.items() for item in ("--" + key.replace("_", "-"), value)]
        job = self.job("--parent", "job_parent", *flags)
        path = job.record.directory / "manifest.json"
        original = path.read_bytes()
        manifest = json.loads(original)
        self.assertEqual(manifest["session"], {**session, "identity_source": "user_declared",
                                               "schema": "delta-resource/session-v1"})
        self.assertEqual(manifest["parent_id"], "job_parent")
        self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        self.assertEqual(job.args.command, ["fixture", "--session-id", "payload-argument"])
        for value in (b"private-value", b"caller-only", b"payload-argument", b"outside"):
            self.assertNotIn(value, original)
        job.record.finish({"outcome": "launch_failed"})
        self.assertEqual(original, path.read_bytes())
        report, _ = self.command("report", job.job_id)
        self.assertIn("user_declared", report)
        self.assertIn("conversation-a", report)

    def test_multiple_attempts_and_legacy_constructor(self):
        self.assertIsNone(session_identity.from_args(argparse.Namespace()))
        legacy = self.job("--parent", "existing")
        row = records.read_run(self.state, legacy.job_id)
        self.assertNotIn("session", row)
        self.assertEqual(row["parent_id"], "existing")
        one, two = [self.job("--session-id", "stable") for _ in range(2)]
        self.assertNotEqual(one.job_id, two.job_id)
        for job in (one, two):
            declaration = records.read_run(self.state, job.job_id)["session"]
            self.assertEqual(declaration, {"schema": "delta-resource/session-v1",
                                           "session_id": "stable", "identity_source": "user_declared"})

    def test_registration_rejects_invalid_or_conflicting_input_before_creating_state(self):
        for field in ("--agent", "--model", "--effort", "--assignment-id", "--parent-session-id",
                      "--provider-session-id", "--orca-session-id", "--terminal-handle"):
            with self.subTest(field=field):
                _, error = self.command("run", "--name", "x", field, "hidden", "--", "fixture", expected=2)
                self.assertIn("--session-id", error)
                self.assertNotIn("hidden", error)
        for value in ("", " ", "a" * 129, ".", "..", "../other", "dir/file", r"dir\file",
                      "orca:spoof", "\u202eevil", "line\nbreak", "bad\x1b[2J"):
            with self.subTest(value=value):
                self.command("run", "--name", "x", "--session-id", value, "--", "fixture", expected=2)
        for extra in (("--session-id", "other"), ("--parent-session-id", "alpha"),
                      ("--parent-session-id", "dir/path"), ("--provider-session-id", r"a\b"),
                      ("--agent", "codex", "--agent", "other"), ("--model", "m" * 129),
                      ("--effort", "\x1b[31m"), ("--terminal-handle", ""),
                      ("--assignment-id", " "), ("--agent", " extra")):
            with self.subTest(extra=extra):
                self.command("run", "--name", "x", "--session-id", "alpha", *extra,
                             "--", "fixture", expected=2)
        self.assertFalse(self.state.exists())
        self.launch.assert_not_called()

    def test_validator_rejects_untrusted_metadata(self):
        declaration = session_identity.from_args(SimpleNamespace(session_id="a" * 128))
        for bad in (None, [], {}, {"session_id": "x"}, {**declaration, "agent": float("inf")},
                    {**declaration, "identity_source": "verified"}, {**declaration, "schema": "unknown"},
                    {**declaration, "args": ["private"]}, {**declaration, "model": None}):
            with self.assertRaises(ValueError):
                session_identity.validate(bad)

    def test_normal_job_views_show_declarations_without_renaming_or_merging_attempts(self):
        legacy = self.job()
        out, _ = self.command("status")
        self.assertNotIn("Declared sessions", out)
        ids = []
        for _ in range(2):
            job = self.job("--session-id", "alpha", "--agent", "codex", "--assignment-id", "task-1")
            ids.append(job.job_id)
        for args in (("status",), ("monitor", "--duration", "0.1")):
            out, _ = self.command(*args)
            self.assertEqual(out.count("declared:alpha"), 2)
            self.assertIn("agent codex", out)
            self.assertIn("assignment task-1", out)
            self.assertIn(legacy.job_id, out)
        data = json.loads(self.command("status", "--json")[0])
        self.assertEqual(len(data["jobs"]), 3)
        rows = {row["job_id"]: row for row in data["jobs"]}
        self.assertNotIn("session", rows[legacy.job_id])
        for job_id in ids:
            self.assertEqual(rows[job_id]["name"], "one-attempt")
            self.assertEqual(rows[job_id]["session"]["session_id"], "alpha")
        self.discovery.probe_sessions.assert_not_called()

    def test_labels_and_observations_never_authorize_stop(self):
        label = "a" * 32
        job = self.job("--session-id", label, "--terminal-handle", "term_123",
                       "--orca-session-id", "orca-1", "--provider-session-id", "provider-1")
        self.assertNotEqual(label, job.job_id)
        with mock.patch.object(backend, "stop_owned") as stop:
            for value in (label, "declared:" + label, "orca:orca-1", "term_123", "provider-1", "1234"):
                self.command("stop", value, expected=125)
            self.command("sessions", "stop", label, expected=2)
            stop.assert_not_called()
        self.assertEqual(records.read_run(self.state, job.job_id)["lifecycle"], "created")
        self.discovery.probe_sessions.assert_not_called()

    def test_status_one_probe_explicit_cli_and_no_persistence(self):
        out, _ = self.command("sessions", "status", "--orca-cli", "/bin/example orca", "--json", *ORCA_ONLY)
        self.assertEqual(json.loads(out), observation(0))
        self.discovery.probe_sessions.assert_called_once_with(None, orca_cli="/bin/example orca")
        self.discovery.render_status.assert_not_called()
        self.history.append_observation.assert_not_called()
        self.assertFalse(self.state.exists())
        out, _ = self.command("sessions", "status", *ORCA_ONLY)
        self.assertIn("observation only", out)
        self.discovery.render_status.assert_called_once_with(observation(0))

    def test_monitor_interval_previous_frame_and_explicit_recording(self):
        frames = [observation(0), observation(1)]
        self.discovery.probe_sessions.side_effect = frames
        out, err = self.command("sessions", "monitor", "--json", "--record", "--duration", "2",
                                "--interval", "1", "--orca-cli", "/cli", *ORCA_ONLY)
        self.assertEqual([json.loads(line) for line in out.splitlines()], frames)
        self.assertIs(self.discovery.probe_sessions.call_args_list[1].args[0], frames[0])
        self.assertEqual(self.discovery.probe_sessions.call_args_list,
                         [mock.call(None, orca_cli="/cli"), mock.call(frames[0], orca_cli="/cli")])
        self.assertEqual(self.history.append_observation.call_args_list,
                         [mock.call(self.state, frame) for frame in frames])
        self.assertEqual(err.count("observations.jsonl"), 1)
        self.assertEqual(cli.time.elapsed, 1)

    def test_monitor_interrupt_leaves_agents_alone_and_does_not_record_by_default(self):
        self.discovery.probe_sessions.side_effect = [observation(0), KeyboardInterrupt()]
        with mock.patch.object(backend, "stop_owned") as stop:
            out, err = self.command("sessions", "monitor", *ORCA_ONLY, expected=130)
            self.assertIn("observation only", out)
            self.assertEqual(err, "")
            stop.assert_not_called()
        self.history.append_observation.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_invalid_options_and_timing_rejected(self):
        for extra in (("monitor", "--interval", "nan"), ("monitor", "--interval", "-1"),
                      ("monitor", "--duration", "inf"), ("monitor", "--duration", "0.09"),
                      ("monitor", "--duration", "31536001"), ("status", "--record"),
                      ("status", "--duration", "1"), ("report", "--orca-cli", "/somewhere"),
                      ("monitor", "--rec"), ("report", "--record"), ()):
            with self.subTest(extra=extra):
                self.command("sessions", *extra, expected=2)
        self.discovery.probe_sessions.assert_not_called()
        self.history.append_observation.assert_not_called()

    def test_record_failure_and_cap_are_visible(self):
        for error in (OSError(errno.ENOSPC, "disk full"), ValueError("observation log truncated")):
            self.history.append_observation.side_effect = error
            out, err = self.command("sessions", "monitor", "--record", "--json", "--duration", "1",
                                    *ORCA_ONLY, expected=125)
            self.assertEqual(out, "")
            self.assertIn("could not record session observation", err)
            self.assertIn(str(error), err)

    def test_report_exact_filter_and_separate_groups_without_discovery(self):
        summary = {"declared_sessions": [{"session_key": "declared:alpha", "jobs": 2}],
                   "observed_sessions": [{"session_key": "orca:alpha", "gpu_memory_bytes": None}],
                   "unassigned_jobs": [], "coverage": {"partial": True}}
        self.history.summarize.return_value = summary
        out, _ = self.command("sessions", "report", "--json")
        self.assertEqual(json.loads(out), summary)
        self.history.summarize.assert_called_once_with(self.state, session_key=None)
        self.history.render_summary.assert_not_called()
        out, _ = self.command("sessions", "report", "declared:alpha")
        self.assertIn("separate observations", out)
        self.history.summarize.assert_called_with(self.state, session_key="declared:alpha")
        self.history.render_summary.assert_called_once_with(summary)
        self.command("sessions", "report", "orca:alpha", "--json")
        self.history.summarize.assert_called_with(self.state, session_key="orca:alpha")
        self.history.append_observation.assert_not_called()
        self.discovery.probe_sessions.assert_not_called()
        self.assertFalse(self.state.exists())


class SessionIntegration(SessionFixture):
    """Exercise real renderers, immutable job evidence, observation storage and grouping."""

    def test_invalid_stored_declaration_is_flagged_without_rendering_it(self):
        records.RunRecord.create(self.state, {
            "job_id": "c" * 32, "name": "damaged", "session": {
                "schema": session_identity.SCHEMA, "identity_source": session_identity.SOURCE,
                "session_id": "bad\x1b[2J"},
        })
        table, _ = self.command("status")
        self.assertIn("invalid declaration", table)
        self.assertNotIn("\x1b", table)
        history = json.loads(self.command("sessions", "report", "--json")[0])
        self.assertEqual(history["declared_sessions"], [])
        row, = history["unassigned_jobs"]
        self.assertIn("invalid_registration", row["record_issues"])

    def test_recording_interrupt_retains_only_the_completed_baseline(self):
        from delta_resource import session_monitor

        with mock.patch.object(session_monitor, "probe_sessions", side_effect=[observation(0), KeyboardInterrupt()]):
            out, _ = self.command("sessions", "monitor", "--record", "--json", *ORCA_ONLY, expected=130)
        self.assertEqual(json.loads(out), observation(0))
        history = json.loads(self.command("sessions", "report", "orca:alpha", "--json")[0])
        row, = history["observed_sessions"]
        self.assertIsNone(row["cpu_seconds"])
        self.assertEqual(row["coverage"]["samples"], 1)
        self.assertEqual(row["coverage"]["measured_intervals"], 0)

    def test_missing_discovery_coverage_at_either_endpoint_invalidates_cpu(self):
        from delta_resource import session_monitor

        for endpoint in (0, 1):
            for flag in ("truncated", "metadata_complete", "census_complete"):
                with self.subTest(endpoint=endpoint, flag=flag):
                    frames = [observation(0), observation(1)]
                    del frames[endpoint]["coverage"][flag]
                    store = self.state / f"missing-{endpoint}-{flag}"
                    with mock.patch.object(records, "default_state_dir", return_value=store), \
                            mock.patch.object(session_monitor, "probe_sessions", side_effect=frames):
                        self.command("sessions", "monitor", "--record", "--interval", "1", "--duration", "2", *ORCA_ONLY)
                        data = json.loads(self.command("sessions", "report", "orca:alpha", "--json")[0])
                    observed, = data["observed_sessions"]
                    self.assertIsNone(observed["cpu_seconds"])
                    self.assertIsNone(observed["covered_interval_seconds"])
                    self.assertEqual(observed["coverage"]["measured_intervals"], 0)
                    self.assertEqual(observed["coverage"]["invalid_intervals"], 1)

    def test_record_and_replay_separate_attempts_and_observed_intervals(self):
        from delta_resource import session_monitor

        self.job()
        for index in (1, 2):
            job = self.job("--session-id", "alpha", "--orca-session-id", "alpha")
            identity = {"unit": backend.unit_name(job.job_id), "invocation_id": str(index) * 32,
                        "cgroup_path": job.path, "cgroup_inode": 100 + index}
            job.record.event("unit_started", identity)
            job.record.finish({**identity, "outcome": "succeeded",
                               "started_at": f"2026-12-20T00:00:0{index}Z",
                               "finished_at": f"2026-12-20T00:00:0{index+2}Z",
                               "last_cpu_stat": {"usage_usec": 500000}})
        with mock.patch.object(session_monitor, "probe_sessions", side_effect=[observation(0), observation(1)]):
            out, err = self.command("sessions", "monitor", "--record", "--interval", "1", "--duration", "2",
                                    *ORCA_ONLY)
        self.assertIn("orca:alpha", out)
        self.assertIn(str(self.state), err)
        data = json.loads(self.command("sessions", "report", "--json")[0])
        self.assertEqual(len(data["unassigned_jobs"]), 1)
        group, = data["declared_sessions"]
        self.assertEqual(group["session_key"], "declared:alpha")
        self.assertEqual(group["attempts"], 2)
        self.assertEqual(group["cpu_seconds"], 1.0)
        self.assertEqual(group["summed_wall_seconds"], 4.0)
        self.assertEqual(group["elapsed_union_seconds"], 3.0)
        observed, = data["observed_sessions"]
        self.assertEqual(observed["session_key"], "orca:alpha")
        self.assertEqual(observed["cpu_seconds"], 0.25)
        self.assertEqual(observed["covered_interval_seconds"], 1.0)
        self.assertEqual(observed["coverage"]["measured_intervals"], 1)
        self.assertEqual(observed["coverage"]["invalid_intervals"], 0)
        self.assertIsNone(observed["gpu_memory_bytes"])
        for key, other in (("declared:alpha", "orca:alpha"), ("orca:alpha", "declared:alpha")):
            report, _ = self.command("sessions", "report", key)
            self.assertIn(key, report)
            self.assertNotIn(other, report)
        with mock.patch.object(backend, "stop_owned") as stop:
            self.command("stop", "orca:alpha", expected=125)
            self.command("stop", "101", expected=125)
            stop.assert_not_called()

    def test_record_refuses_substituted_store_and_report_does_not_create_it(self):
        from delta_resource import session_monitor

        data = json.loads(self.command("sessions", "report", "--json")[0])
        self.assertEqual(data["observed_sessions"], [])
        self.assertFalse(self.state.exists())
        target = self.state.with_name("other")
        target.mkdir(mode=0o700)
        self.state.symlink_to(target)
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)):
            out, err = self.command("sessions", "monitor", "--record", "--json", "--duration", "1",
                                    *ORCA_ONLY, expected=125)
        self.assertEqual(out, "")
        self.assertIn("could not record session observation", err)
        self.assertEqual(list(target.iterdir()), [])


def start(age, now=100):
    """Start ticks of a process that is age seconds old when the boot clock reads now seconds."""
    return round((now - age) * 100)


def census(entries, second, *, now=100):
    """A fake census view taken at monotonic second `second`, its boot clock at now seconds."""
    return dataclasses.replace(view(entries, boot_ns=now * 10**9), monotonic_ns=second * 10**9)


class LocalSessionCommands(SessionFixture):
    """sessions status, monitor and report with local sources: fake census views, fake Orca
    observations and fixture Claude records in temporary directories. No real Orca CLI: HOME and
    PATH name empty temporary directories."""

    def setUp(self):
        super().setUp()
        agents = self.state.with_name("agents")
        self.claude = agents / "claude"
        (self.claude / "sessions").mkdir(parents=True)
        for path in (agents, self.claude, self.claude / "sessions"):
            path.chmod(0o700)
        self.proc = agents.with_name("proc")
        self.proc.mkdir()
        home = agents.with_name("home")
        home.mkdir()
        self.enterContext(mock.patch.dict(os.environ, HOME=str(home), PATH=str(home)))
        os.environ.pop("ORCA_CLI_COMMAND", None)
        self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", return_value=10**12))
        real, self.made = session_sources.SessionSources, []

        def sources(*args, **options):
            self.made.append(real(*args, namespace=NS, machine=MACHINE, proc_root=str(self.proc), **options))
            return self.made[-1]

        self.enterContext(mock.patch.object(session_sources, "SessionSources", sources))

    def plan(self, *views):
        FakeCensus.planned = list(views)

    def record(self, pid, start_ticks, sid=SID, **fields):
        data = {"pid": pid, "sessionId": sid, "procStart": str(start_ticks), "cwd": "/home/someone/" + CANARY_DIR,
                "pidDomain": f"linux:{MACHINE}:pid:[{NS}]", "name": CANARY_NAME, "status": "busy", **fields}
        path = self.claude / "sessions" / f"{pid}.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def process(self, pid, start_ticks):
        """A fake /proc/PID with a stat line and a cwd link, for the directory label."""
        directory = self.proc / str(pid)
        directory.mkdir()
        fields = ["0"] * 22
        fields[0], fields[19] = "S", str(start_ticks)
        (directory / "stat").write_text(f"{pid} (claude) " + " ".join(fields) + "\n")
        (directory / "cwd").symlink_to("/home/someone/" + CANARY_DIR)

    def claude_root(self, pid=300, age=60, cpu=10.0, **options):
        root = entry(pid, start=start(age), agent="claude", terminal="pts/3", cpu=cpu, rss=2 * 1024**2,
                     threads=4, **options)
        self.record(pid, root.start_ticks)
        self.process(pid, root.start_ticks)
        return root

    def files(self):
        return b"".join(path.read_bytes() for path in sorted(self.state.rglob("*")) if path.is_file())

    def test_status_merges_orca_and_local_rows_with_a_rate(self):
        claude = self.claude_root()
        child = entry(301, 300, start=start(50), cpu=2.0, rss=1024**2)
        orca_root = entry(101, start=20, agent="codex", cpu=5.0)  # the verified root of observation()
        gemini = entry(400, start=start(45), agent="gemini", cpu=1.0)
        entries = [claude, child, orca_root, gemini]
        self.plan(census(entries, 1), census(entries, 2))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)) as probe:
            out, err = self.command("sessions", "status")
        self.assertEqual(probe.call_args.kwargs, {"orca_cli": None, "optional": True, "roots": None})
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("Local sessions   "))
        self.assertEqual(lines[1], "Sources: orca, claude, process-tree; labels: none")
        self.assertEqual(lines[2].split(), ["SESSION", "SOURCE", "TERMINAL", "AGENT", "MAPPING", "PID", "CPU%/1",
                                            "CPU%/VM", "RSS", "MiB", "PROCS", "THREADS", "GPU", "MiB", "NOTES"])
        rows = {line.split()[0]: line.split() for line in lines[3:6]}
        self.assertEqual(rows["orca:alpha"][1:6], ["orca", "123", "codex", "verified", "101"])
        self.assertEqual(rows[f"claude:{SID}"][1:12],
                         ["agent_file", "pts/3", "claude", "verified", "300", "12.0", "3.00", "3.0", "2", "5", "?"])
        tree = f"tree:gemini:{gemini.process_key[:32]}"
        self.assertEqual(rows[tree][1:7], ["process_tree", "-", "gemini", "unmapped", "400", "1.0"])
        self.assertEqual(rows[tree][-1], "no_session_identity")
        self.assertNotIn("Warning", out)
        self.assertNotIn("Orca is not installed", out)
        census_ = FakeCensus.instances[0]
        self.assertEqual((census_.observed, census_.closed, self.made[0]._closed), (2, True, True))
        # JSON: the Orca snapshot of 0.8.0 with two additive fields.
        self.plan(census(entries, 1), census(entries, 2))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)):
            data = json.loads(self.command("sessions", "status", "--json")[0])
        self.assertEqual({key: data[key] for key in observation(0)}, observation(0))
        local = {row["session_key"]: row for row in data["local_sessions"]}
        self.assertEqual(set(local), {f"claude:{SID}", tree})
        row = local[f"claude:{SID}"]
        self.assertEqual((row["source"], row["evidence"], row["terminal"], row["root"]["pid"]),
                         ("agent_file", "claude_session_file", "pts/3", 300))
        self.assertEqual((row["metrics"]["interval_seconds"], row["metrics"]["cpu_percent_one_core"]), (1.0, 12.0))
        discovery = data["session_discovery"]
        self.assertEqual((discovery["status"], discovery["rows"], discovery["notes"], discovery["coverage"]),
                         ("ok", 3, [], []))
        self.assertEqual({name: item["state"] for name, item in discovery["sources"].items()},
                         {"orca": "working", "claude": "working", "codex": "disabled", "process_tree": "working"})
        self.assertEqual((discovery["roots"]["orca"], discovery["roots"]["shown"]), (1, 2))

    def test_status_on_a_machine_without_orca(self):
        root = self.claude_root()
        self.plan(census([root], 1), census([root], 2))
        out, err = self.command("sessions", "status")
        self.assertEqual(err, "")
        self.assertIn(f"claude:{SID}", out)
        self.assertIn("\nOrca is not installed.\n", out)
        self.assertNotIn("Warning", out)
        self.plan(census([root], 1), census([root], 2))
        data = json.loads(self.command("sessions", "status", "--json")[0])
        discovery = data["session_discovery"]
        self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"], data["sessions"],
                          data["warnings"]), ("ok", "absent", [], []))
        self.assertEqual(discovery["notes"], ["Orca is not installed."])
        # Asked for by path, a missing Orca CLI is a failure as in 0.8.0: warnings, exit code 0.
        out, _ = self.command("sessions", "status", "--orca-cli", str(self.proc / "orca"))
        self.assertIn("Warning: agent metadata unavailable or invalid", out)
        self.assertNotIn("Orca is not installed", out)
        # The Orca source alone on that machine: the 0.8.0 command and its warnings.
        out, _ = self.command("sessions", "status", *ORCA_ONLY)
        self.assertIn("Local Orca", out)
        self.assertIn("Warning:", out)
        # Without local agents, an empty table and the note; no Orca query was possible.
        self.plan()
        out, _ = self.command("sessions", "status")
        self.assertIn("No session rows available.\nOrca is not installed.\n", out)

    def test_one_shot_settles_new_roots_and_holds_none_for_orca(self):
        young = self.claude_root(pid=310, age=2)
        recent = entry(320, start=start(10), agent="claude", terminal="pts/4", cpu=1.0)  # no record
        views = [census([young, recent], 1), census([young, recent], 2)]
        self.plan(*views)
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)):
            out, _ = self.command("sessions", "status")
        self.assertIn("1 new agent process is settling; a row appears once it is 3 seconds old.", out)
        self.assertFalse([line for line in out.splitlines() if line.startswith("claude:")])
        self.assertNotIn("held", out)
        tree, = [line.split() for line in out.splitlines() if line.startswith("tree:claude:")]
        self.assertEqual(tree[1:6], ["process_tree", "pts/4", "claude", "unmapped", "320"])
        self.assertNotIn("Warning", out)

    # Found by mutation testing (review): behaviours of the observer that no test checked.

    def test_discovery_status_combines_the_orca_and_local_states(self):
        root = self.claude_root()
        # Orca working, the local tier failing: partial, one fixed sentence, no exception text.
        self.plan(census([root], 1), census([root], 2))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)), \
                mock.patch.object(session_sources, "orca_claims", side_effect=RuntimeError("private detail")):
            out, err = self.command("sessions", "status", "--json")
        discovery = json.loads(out)["session_discovery"]
        self.assertEqual((discovery["status"], discovery["reasons"], discovery["coverage"]),
                         ("partial", ["failed"], ["Local session discovery failed."]))
        self.assertNotIn("private detail", out + err)
        # Orca failing, the local tier working: partial.
        failing = observation(0)
        failing["coverage"]["metadata_complete"] = False
        failing["warnings"] = ["agent metadata unavailable or invalid"]
        self.plan(census([root], 1), census([root], 2))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=failing):
            discovery = json.loads(self.command("sessions", "status", "--json")[0])["session_discovery"]
        self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"], discovery["coverage"]),
                         ("partial", "failing", []))

    def test_a_failed_or_bootless_census_observation_has_no_interval(self):
        root = self.claude_root()
        bootless = dataclasses.replace(census([root], 4), boot_id="")
        self.plan(census([root], 1), OSError(errno.EIO, "private detail"), census([root], 3), bootless,
                  census([root], 5))
        out, _ = self.command("sessions", "monitor", "--json", "--interval", "1", "--duration", "5")
        frames = [json.loads(line)["session_discovery"] for line in out.splitlines()]
        self.assertEqual([(d["interval_start_monotonic_ns"], d["census_monotonic_ns"]) for d in frames],
                         [(None, 10**9), (None, None), (None, 3 * 10**9), (None, None), (None, 5 * 10**9)])
        self.assertEqual([d["status"] for d in frames], ["ok", "unavailable", "ok", "unavailable", "ok"])
        self.assertNotIn("private detail", out)

    def test_an_orca_root_inside_a_local_tree_marks_both_rows(self):
        claude = self.claude_root(age=99.9)  # started before the Orca root below (start ticks 10 < 20)
        orca_root = entry(101, 300, start=20, agent="codex", cpu=5.0)  # observation()'s verified root
        self.plan(census([claude, orca_root], 1), census([claude, orca_root], 2))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=observation(0)):
            data = json.loads(self.command("sessions", "status", "--json")[0])
        orca_row, = data["sessions"]
        local, = data["local_sessions"]
        self.assertIn("nested_overlap", orca_row["coverage"]["reasons"])
        self.assertTrue(orca_row["coverage"]["overlap"])
        self.assertEqual((data["coverage"]["overlap"], data["coverage"]["partial"]), (True, True))
        self.assertIn("nested_overlap", local["reasons"])
        self.assertEqual(observation(0)["sessions"][0]["coverage"]["reasons"], ["gpu_unattributed", "cpu_baseline"])

    def test_monitor_gives_each_young_agent_a_fresh_hold_ledger(self):
        old = self.claude_root(age=90)
        young = lambda now: entry(320, start=start(5, now), agent="gemini", cpu=1.0)  # noqa: E731
        self.plan(census([old, young(101)], 1, now=101), census([old], 2, now=140),
                  census([old, young(141)], 3, now=141))
        seen = []

        def probe(previous, **options):
            roots = options["roots"]
            seen.append(None if roots is None else (roots.became, roots.ticks))
            if roots is not None:
                roots.ticks = 777  # what Orca's census would leave in the ledger
            return observation(len(seen) - 1)

        with mock.patch.object(session_monitor, "probe_sessions", side_effect=probe):
            self.command("sessions", "monitor", "--json", "--interval", "1", "--duration", "3")
        self.assertEqual(seen, [(None, None), None, (None, None)])

    def test_young_orca_agents_counts_orca_agent_families_only(self):
        young_agy = entry(330, start=start(5), agent="agy")
        young_claude = entry(331, start=start(5), agent="claude")
        old_claude = entry(332, start=start(60), agent="claude")
        cases = ((view([young_agy, old_claude]), False), (view([young_claude]), True), (view([old_claude]), False),
                 (view([old_claude], hz=0), True), (view([old_claude], boot_ns=None), True))
        for census_view, expected in cases:
            with self.subTest(entries=[e.pid for e in census_view.entries], hz=census_view.clock_ticks_per_second):
                self.assertIs(session_monitor._young_orca_agents(census_view), expected)

    def test_discovery_counts_rows_by_source(self):
        observer = session_monitor.SessionObserver(("claude", "codex", "process-tree"))
        self.addCleanup(observer.close)
        rows = [{"source": "agent_file", "evidence": "codex_rollout_descriptor"},
                {"source": "agent_file", "evidence": "claude_session_file"},
                {"source": "process_tree", "evidence": "process_tree"}]
        roots = dict.fromkeys(session_records._ROOT_COUNTS, 0)
        local = session_sources.LocalSessions(True, (), roots, (), {"claude": "working", "codex": "working",
                                                                     "process_tree": "working"})
        discovery = observer._discovery({"sessions": []}, "disabled", local, rows)
        self.assertEqual({name: item["rows"] for name, item in discovery["sources"].items()},
                         {"orca": 0, "claude": 1, "codex": 1, "process_tree": 1})

    def test_local_row_projection(self):
        missing = SimpleNamespace(cpu_percent_one_core=0, rss_bytes=0, threads_count=0)
        row = SimpleNamespace(key=f"tree:claude:{'0' * 32}", instance_key="a" * 64, agent="claude",
                              source="process_tree", evidence="process_tree", mapping_status="unmapped", pid=300,
                              start_ticks=9000, terminal=None, age_seconds=61.26, nested_agents=0,
                              sessions_count=None, reasons=("member_limit",), measured=False, missing=missing,
                              cpu_percent_one_core=40.0, cpu_percent_machine=10.0, rss_bytes=4096, threads_count=3,
                              process_count=2, labels={})
        # A tree that was not walked whole publishes no sums: they would undercount silently.
        projected = session_monitor.local_row(row, None, 5 * 10**9)
        self.assertEqual({key: projected["metrics"][key] for key in session_monitor._LOCAL_METRICS},
                         dict.fromkeys(session_monitor._LOCAL_METRICS))
        self.assertEqual((projected["missing"], projected["age_seconds"], projected["metrics"]["interval_seconds"]),
                         (None, 61.3, None))
        self.assertNotIn("labels", projected)
        projected = session_monitor.local_row(SimpleNamespace(**{**vars(row), "measured": True}), 3 * 10**9, 5 * 10**9)
        self.assertEqual((projected["metrics"]["cpu_percent_one_core"], projected["metrics"]["process_count"],
                          projected["metrics"]["interval_seconds"], projected["missing"]),
                         (40.0, 2, 2.0, {"cpu_percent_one_core": 0, "rss_bytes": 0, "threads_count": 0}))
        # The recorder accepts what the projection writes for an unmeasured tree.
        snapshot = {**observation(0), "sessions": [], "local_sessions": [session_monitor.local_row(row, None, 5 * 10**9)],
                    "session_discovery": {"status": "partial", "rows": 1, "roots": None, "labels": [], "reasons": [],
                                          "sources": {name: {"enabled": True, "state": "working", "rows": 0}
                                                      for name in ("orca", "claude", "codex", "process_tree")},
                                          "census_monotonic_ns": 5 * 10**9, "interval_start_monotonic_ns": None}}
        session_records.append_observation(self.state, snapshot)

    def test_notes_are_grammatical_for_every_count(self):
        observer = session_monitor.SessionObserver(("claude", "process-tree"))
        self.addCleanup(observer.close)
        names = ("settling", "held", "hidden", "nested", "excluded")
        for count in (1, 2):
            roots = dict.fromkeys(session_records._ROOT_COUNTS, 0) | dict.fromkeys(names, count)
            states = {"claude": "idle", "codex": "disabled", "process_tree": "working"}
            local = session_sources.LocalSessions(True, (), roots, (), states)
            notes = observer._discovery({"sessions": []}, "disabled", local, [])["notes"]
            self.assertEqual(notes, [
                "1 new agent process is settling; a row appears once it is 3 seconds old.",
                "1 agent process is held while Orca may still report it.",
                "1 agent process has no session identity and the process-tree source is off.",
                "1 agent process runs inside another agent's process tree and counts in that row.",
                "1 agent process is outside the user scope or the monitor's PID namespace.",
            ] if count == 1 else [
                "2 new agent processes are settling; a row appears once they are 3 seconds old.",
                "2 agent processes are held while Orca may still report them.",
                "2 agent processes have no session identity and the process-tree source is off.",
                "2 agent processes run inside other agents' process trees and count in those rows.",
                "2 agent processes are outside the user scope or the monitor's PID namespace.",
            ])

    def test_monitor_holds_roots_that_orca_may_still_report(self):
        young = [entry(320, start=start(10, now), agent="claude", terminal="pts/4", cpu=None if now == 100 else 1.0)
                 for now in (100, 101)]
        older = entry(320, start=start(10), agent="claude", terminal="pts/4", cpu=1.0)  # 35 s old at now=125
        agy = [entry(330, start=start(10, now), agent="agy", cpu=None if now == 100 else 1.0) for now in (100, 101)]
        self.plan(census([young[0], agy[0]], 1), census([young[1], agy[1]], 2, now=101),
                  census([older, agy[0]], 3, now=125))
        with mock.patch.object(session_monitor, "probe_sessions", side_effect=[observation(0), observation(1),
                                                                               observation(2)]) as probe:
            out, _ = self.command("sessions", "monitor", "--json", "--interval", "1", "--duration", "3")
        frames = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(frames), 3)
        # A young Orca agent in the census: Orca's own census runs too, so the hold knows Orca's
        # terminals. Once every such agent is older than the hold, it does not.
        ledgers = [call.kwargs["roots"] for call in probe.call_args_list]
        self.assertIsInstance(ledgers[0], session_monitor.Roots)
        self.assertIs(ledgers[1], ledgers[0])
        self.assertIsNone(ledgers[2])
        held = [frame["session_discovery"]["roots"]["held"] for frame in frames]
        keys = [[row["session_key"].split(":")[1] for row in frame["local_sessions"]] for frame in frames]
        self.assertEqual(held, [1, 1, 0])
        # agy is not an Orca agent: never held. The first frame has no rate.
        self.assertEqual(keys, [["agy"], ["agy"], ["claude", "agy"]])
        self.assertIsNone(frames[0]["local_sessions"][0]["metrics"]["interval_seconds"])
        self.assertEqual(frames[1]["local_sessions"][0]["metrics"]["interval_seconds"], 1.0)
        self.assertIn("1 agent process is held while Orca may still report it.",
                      frames[0]["session_discovery"]["notes"])
        # Orca failing: nothing is left to it, so nothing is held.
        failing = observation(1)
        failing["coverage"]["metadata_complete"] = False
        failing["warnings"] = ["agent metadata unavailable or invalid"]
        self.plan(census([young[0]], 1))
        with mock.patch.object(session_monitor, "probe_sessions", return_value=failing):
            out, _ = self.command("sessions", "monitor", "--duration", "1")
        self.assertIn("tree:claude:", out)
        self.assertIn("Warning: agent metadata unavailable or invalid", out)

    def test_orca_census_runs_only_while_a_root_may_be_held(self):
        # Long-running agents only: Orca's census is not run for the hold. A young agent later
        # gets a fresh ledger, which counts it from its own start.
        old = self.claude_root(age=90)
        young = entry(320, start=start(5, 103), agent="gemini", cpu=1.0)
        self.plan(census([old], 1), census([old], 2, now=101), census([old, young], 3, now=103))
        seen = []

        def probe(previous, **options):
            roots = options["roots"]
            seen.append(None if roots is None else (roots.became, roots.ticks))
            return observation(len(seen) - 1)

        with mock.patch.object(session_monitor, "probe_sessions", side_effect=probe):
            out, _ = self.command("sessions", "monitor", "--json", "--interval", "1", "--duration", "3")
        self.assertEqual(seen, [None, None, (None, None)])
        frames = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([frame["session_discovery"]["roots"]["held"] for frame in frames], [0, 0, 1])
        self.assertEqual([len(frame["local_sessions"]) for frame in frames], [1, 1, 1])

    def test_monitor_records_local_rows_and_report_shows_their_history(self):
        roots = [self.claude_root(cpu=None)] + [entry(300, start=start(60), agent="claude", terminal="pts/3",
                                                       cpu=50.0, rss=2 * 1024**2, threads=4)] * 2
        gemini = entry(400, start=start(45), agent="gemini", cpu=10.0)
        self.plan(*(census([root, gemini], second) for second, root in enumerate(roots, 1)))
        out, err = self.command("sessions", "monitor", "--record", "--interval", "1", "--duration", "3")
        self.assertEqual(out.count("Local sessions"), 3)
        self.assertIn("observations.jsonl", err)
        self.assertEqual(err.count("wsl-resource recording observations in "), 1)
        log = self.state / ".session-observations" / "observations.jsonl"
        lines = log.read_bytes().splitlines()
        self.assertEqual(len(lines), 3)
        first = json.loads(lines[0])
        self.assertEqual(first["sessions"], [])
        self.assertEqual({row["session_key"].partition(":")[0] for row in first["local_sessions"]}, {"claude", "tree"})
        self.assertNotIn("notes", first["session_discovery"])
        data = json.loads(self.command("sessions", "report", "--json")[0])
        groups = {group["session_key"]: group for group in data["observed_sessions"]}
        tree = f"tree:gemini:{gemini.process_key[:32]}"
        self.assertEqual(set(groups), {f"claude:{SID}", tree})
        claude = groups[f"claude:{SID}"]
        self.assertEqual((claude["sources"], claude["roots"], claude["terminals"], claude["cpu_seconds"]),
                         (["agent_file"], [{"pid": 300, "start_ticks": start(60)}], ["pts/3"], 1.0))
        self.assertEqual(claude["coverage"]["measured_intervals"], 2)
        self.assertEqual((groups[tree]["sources"], groups[tree]["cpu_seconds"]), (["process_tree"], 0.2))
        for key, other in ((f"claude:{SID}", tree), (tree, f"claude:{SID}")):
            text, _ = self.command("sessions", "report", key)
            self.assertIn(key + "  ", text)
            self.assertNotIn(other, text)
        text, _ = self.command("sessions", "report")
        self.assertIn(f"claude:{SID}  claude_session  source agent_file (claude_session_file)", text)
        self.assertIn(f"{tree}  process_tree  source process_tree (process_tree)", text)
        self.assertIn("root PIDs 300  terminals pts/3", text)
        # As in 0.8.0, a key that names no recorded session is an empty report.
        data = json.loads(self.command("sessions", "report", f"claude:{SID2}", "--json")[0])
        self.assertEqual(data["observed_sessions"], [])
        # The 0.8.0 reader reads the same file: three snapshots without Orca rows, nothing malformed.
        old = recorder_080().summarize(self.state)
        self.assertEqual(old["observed_sessions"], [])
        self.assertEqual((old["coverage"]["observation_log"]["snapshots"],
                          old["coverage"]["observation_log"]["malformed_lines"]), (3, 0))

    def test_labels_off_leave_no_trace_and_on_appear_only_as_labels(self):
        root = self.claude_root()
        self.plan(census([root], 1), census([root], 2))
        out, err = self.command("sessions", "monitor", "--record", "--json", "--interval", "1", "--duration", "2")
        report = self.command("sessions", "report")[0] + self.command("sessions", "report", "--json")[0]
        self.assertEqual(self.made[0].labels, ())
        for text in (out, err, report, self.files().decode()):
            self.assertNotIn("canary", text)
        self.assertNotIn("This report contains session labels", report)
        self.assertFalse((self.state / ".session-observations" / "labelled-observations.jsonl").exists())
        # On: a column each in the table, the labels field in JSON and records, the notice in the report.
        self.plan(census([root], 1), census([root], 2))
        out, _ = self.command("sessions", "status", "--session-labels", "directory,name")
        self.assertIn("Sources: orca, claude, process-tree; labels: directory, name", out)
        header, row = [line for line in out.splitlines() if line.startswith(("SESSION", "claude:"))]
        self.assertEqual(header.split()[-2:], ["DIRECTORY", "NAME"])
        self.assertEqual(row.split()[-2:], [CANARY_DIR, CANARY_NAME])
        self.plan(census([root], 1), census([root], 2))
        out, err = self.command("sessions", "monitor", "--record", "--json", "--session-labels", "directory,name",
                                "--interval", "1", "--duration", "2")
        self.assertIn("labelled-observations.jsonl", err)
        for line in out.splitlines():
            frame = json.loads(line)
            row, = frame["local_sessions"]
            self.assertEqual(row.pop("labels"), {"directory": CANARY_DIR, "name": CANARY_NAME})
            self.assertNotIn("canary", json.dumps(frame))
            self.assertEqual(frame["session_discovery"]["labels"], ["directory", "name"])
        path = self.state / ".session-observations" / "labelled-observations.jsonl"
        header, *lines = path.read_bytes().splitlines()
        self.assertEqual(json.loads(header)["notice"], session_records.LABEL_NOTICE)
        self.assertEqual(len(lines), 2)
        for line in lines:
            row, = json.loads(line)["local_sessions"]
            self.assertEqual(row.pop("labels"), {"directory": CANARY_DIR, "name": CANARY_NAME})
            self.assertNotIn(b"canary", json.dumps(row).encode())
        # Only the labelled file holds a label; the unlabelled file is unchanged.
        self.assertNotIn(b"canary", (self.state / ".session-observations" / "observations.jsonl").read_bytes())
        text, _ = self.command("sessions", "report")
        self.assertEqual(text.splitlines()[0], session_records.REPORT_LABEL_NOTICE)
        self.assertEqual([line for line in text.splitlines() if "canary" in line],
                         [f"  Label directory: {CANARY_DIR}", f"  Label name: {CANARY_NAME}"])
        data = json.loads(self.command("sessions", "report", "--json")[0])
        self.assertEqual(data["label_notice"], session_records.REPORT_LABEL_NOTICE)
        group, = data["observed_sessions"]
        self.assertEqual(group.pop("labels"), {"directory": [CANARY_DIR], "name": [CANARY_NAME]})
        self.assertNotIn("canary", json.dumps(data))

    def test_option_conflicts_and_usage_errors(self):
        for args, code, message in (
                (("--session-sources", "claude", "--orca-cli", "/x/orca"), 125, "--orca-cli requires the orca"),
                (("--session-sources", "process-tree", "--session-labels", "name"), 125, "requires the claude"),
                (("--session-sources", "orca", "--session-labels", "directory"), 125, "requires a local session"),
                (("--session-sources", "orca", "--claude-config-dir", "/x"), 125, "requires the claude session"),
                (("--session-sources", "claude", "--codex-home", "/x"), 125, "requires the codex session"),
                (("--session-sources", "bogus"), 2, "--session-sources"),
                (("--session-labels", "cwd"), 2, "--session-labels"),
                (("--codex-home", "a\tb"), 2, "--codex-home: provide a directory path"),
                (("--claude-config-dir", ""), 2, "--claude-config-dir: provide a directory path"),
        ):
            for action in ("status", "monitor"):
                with self.subTest(args=args, action=action):
                    out, err = self.command("sessions", action, *args, expected=code)
                    self.assertEqual(out, "")
                    self.assertIn(message, err)
        self.assertEqual(FakeCensus.instances, [])

    def test_every_exit_path_closes_the_census_and_the_sources(self):
        root = self.claude_root()
        cases = (
            ("interrupt", [census([root], 1), KeyboardInterrupt()], ("monitor", "--interval", "1"), 130),
            ("record failure", [census([root], 1)], ("monitor", "--record", "--duration", "1"), 125),
            ("census failure", [OSError(errno.EMFILE, "private detail")] * 2, ("status",), 0),
        )
        for name, views, args, code in cases:
            with self.subTest(name):
                FakeCensus.instances, self.made[:] = [], []
                self.plan(*views)
                if name == "record failure":
                    self.state.mkdir(mode=0o755, exist_ok=True)
                    self.state.chmod(0o755)
                out, err = self.command("sessions", *args, expected=code)
                self.assertTrue(FakeCensus.instances[0].closed)
                self.assertTrue(self.made[0]._closed)
                self.assertNotIn("private detail", out + err)
                if name == "census failure":
                    self.assertIn("Warning: The process census was unavailable; local sessions are not shown.", out)
                    self.assertIn("Orca is not installed.", out)
                if name == "record failure":
                    self.assertIn("could not record session observation", err)

    def test_one_shot_waits_for_a_rate_and_a_monitor_never_waits(self):
        self.assertEqual(SHIPPED_STATUS_RATE_SECONDS, 1.0)  # SESSIONS.md: "one second apart"
        with mock.patch.object(session_monitor, "STATUS_RATE_SECONDS", 1.0):
            for repeating, observed, slept in ((False, 2, [0.75]), (True, 1, [])):
                with self.subTest(repeating=repeating):
                    FakeCensus.instances = []
                    observer = session_monitor.SessionObserver(("claude",), repeating=repeating)
                    clock, sleeps = iter([10.0, 10.25, 11.0, 11.0, 11.0]), []
                    observer.monotonic, observer.sleep = lambda: next(clock), sleeps.append
                    with observer:
                        observer.observe()
                    self.assertEqual((FakeCensus.instances[0].observed, sleeps), (observed, slept))
                    self.assertTrue(FakeCensus.instances[0].closed)

    def test_a_real_census_releases_its_descriptors_on_ctrl_c(self):
        # A real process census over a fixture /proc keeps descriptors for its processes while the
        # monitor runs. Ctrl-C between ticks, or during the next observation, releases all of them.
        proc = self.proc
        (proc / "sys/kernel/random").mkdir(parents=True)
        (proc / "sys/kernel/random/boot_id").write_text(BOOT + "\n")
        (proc / "self/ns").mkdir(parents=True)
        (proc / "self/ns/pid").symlink_to(f"pid:[{NS}]")
        for pid, parent, comm in ((300, 1, "claude"), (301, 300, "bash"), (302, 301, "sleep")):
            directory = proc / str(pid)
            (directory / "ns").mkdir(parents=True)
            (directory / "ns/pid").symlink_to(f"pid:[{NS}]")
            (directory / "exe").symlink_to(f"/usr/bin/{comm}")
            fields = ["0"] * 22
            fields[:2] = ["S", str(parent)]
            fields[17], fields[19], fields[21] = "2", "50", "4"
            (directory / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
            (directory / "status").write_text("Uid:" + f"\t{os.getuid()}" * 4 + "\n")
        self.enterContext(mock.patch.object(process_monitor, "Census",
                                            functools.partial(REAL_CENSUS, proc_root=str(proc))))

        def descriptors():
            return len(os.listdir("/proc/self/fd"))

        class Interrupting(Clock):
            def sleep(self, duration):
                raise KeyboardInterrupt

        for where in ("between ticks", "in the census"):
            with self.subTest(where):
                baseline = descriptors()
                kept = []
                original = REAL_CENSUS.observe

                def observe(census):
                    if kept:  # the second observation
                        if where == "in the census":
                            raise KeyboardInterrupt
                    result = original(census)
                    kept.append(census.descriptors)
                    return result

                clock = Interrupting() if where == "between ticks" else Clock()
                with mock.patch.object(cli, "time", clock), mock.patch.object(REAL_CENSUS, "observe", observe):
                    self.command("sessions", "monitor", "--interval", "1", expected=130)
                self.assertEqual(kept[0], 3)  # one kept descriptor for each of the three processes
                self.assertEqual(descriptors(), baseline)
