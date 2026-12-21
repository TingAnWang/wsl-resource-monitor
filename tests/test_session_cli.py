"""Offline session CLI checks. Discovery, payloads and manager calls are never live."""

import argparse
import contextlib
import errno
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

import delta_resource
from delta_resource import backend, cli, records, runner, session_identity, session_monitor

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


class SessionFixture(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private"
        self.enterContext(mock.patch.object(records, "default_state_dir", return_value=self.state))
        self.enterContext(mock.patch.object(cli, "time", Clock()))
        self.enterContext(mock.patch.dict(os.environ, ORCA_TERMINAL_HANDLE="caller-only",
                                          ORCA_SESSION_ID="outside", API_KEY="private-value"))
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
        out, _ = self.command("sessions", "status", "--orca-cli", "/bin/example orca", "--json")
        self.assertEqual(json.loads(out), observation(0))
        self.discovery.probe_sessions.assert_called_once_with(None, orca_cli="/bin/example orca")
        self.discovery.render_status.assert_not_called()
        self.history.append_observation.assert_not_called()
        self.assertFalse(self.state.exists())
        out, _ = self.command("sessions", "status")
        self.assertIn("observation only", out)
        self.discovery.render_status.assert_called_once_with(observation(0))

    def test_monitor_interval_previous_frame_and_explicit_recording(self):
        frames = [observation(0), observation(1)]
        self.discovery.probe_sessions.side_effect = frames
        out, err = self.command("sessions", "monitor", "--json", "--record", "--duration", "2",
                                "--interval", "1", "--orca-cli", "/cli")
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
            out, err = self.command("sessions", "monitor", expected=130)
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
                                    expected=125)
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
            out, _ = self.command("sessions", "monitor", "--record", "--json", expected=130)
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
                        self.command("sessions", "monitor", "--record", "--interval", "1", "--duration", "2")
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
            out, err = self.command("sessions", "monitor", "--record", "--interval", "1", "--duration", "2")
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
                                    expected=125)
        self.assertEqual(out, "")
        self.assertIn("could not record session observation", err)
        self.assertEqual(list(target.iterdir()), [])
