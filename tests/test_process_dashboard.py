"""Generic process discovery integration, with no live process or manager probes."""

from copy import deepcopy
from functools import partial
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

from wsl_resource import cli, dashboard, process_monitor, session_cache, session_monitor

if __package__:
    from . import test_session_monitor as session_fixture
    from .test_dashboard import controlled, PRIVATE
    from .test_session_cli import BUNDLE, fake_metadata, observation, primed, settle
else:
    import test_session_monitor as session_fixture
    from test_dashboard import controlled, PRIVATE
    from test_session_cli import BUNDLE, fake_metadata, observation, primed, settle


def empty_view(complete=True):
    """Census.outline() of an observation with no recognised agent: the view without entries."""
    return process_monitor.CensusView(
        boot_id="boot", scope="user", monotonic_ns=1, boot_ns=10**9, clock_ticks_per_second=100, logical_cpus=4,
        pid_namespace=4026531836, complete=complete, reasons=(), entries=())


def process_frame():
    return {
        "schema": "resource-monitor/process-observation-v1", "scope": "user",
        "boot_id": "00000000-1111-2222-3333-444444444444",
        "coverage": {"partial": False, "truncated": False, "census_complete": True,
                     "total_seen": 8, "sampled": 1, "returned": 1},
        "processes": [{
            "pid": 100, "ppid": 10, "uid": 1000, "process_key": "a" * 64,
            "comm": "worker", "agent_label": "My worker",
            "recognition": {"status": "matched", "source": "custom"},
            "metrics": {"cpu_percent_one_core": 0, "cpu_percent_machine": 0,
                        "rss_bytes": 4096, "threads_count": 2,
                        "read_bytes_per_second": 0, "write_bytes_per_second": None},
            "coverage": {"partial": False},
        }],
    }


class SessionCadence(session_fixture.Fixture):
    """Exercise actual session identity and CPU accounting with a synthetic procfs."""

    def setUp(self):
        super().setUp()
        self.wall = self.enterContext(mock.patch.object(dashboard, "time"))
        self.wall.monotonic.return_value = 10
        # The metadata cache's suspend-aware clock follows the mocked monotonic clock.
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.wall.monotonic.return_value))
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.process_census = self.enterContext(mock.patch.object(process_monitor, "Census")).return_value
        self.generic = self.process_census.observe
        self.generic.return_value = process_frame()
        self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=()))
        self.sessions = self.enterContext(mock.patch.object(
            session_monitor, "probe_sessions", side_effect=partial(session_monitor.probe_sessions, proc_root=self.proc)))
        self.resolve = self.enterContext(mock.patch.object(session_monitor, "_executable",
                                                          wraps=session_monitor._executable))
        self.census = self.enterContext(mock.patch.object(session_monitor, "_census", wraps=session_monitor._census))
        self.enterContext(mock.patch.object(session_monitor, "compile_cache_directory", return_value=None))
        # Boot clock ticks follow the dashboard clock, 1000 s after boot.
        self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", side_effect=lambda: round(
            (self.wall.monotonic.return_value + 1000) * 100)))
        # The Orca source's cadence: without a local session source, as in 0.8.0.
        self.sampler = primed(dashboard.Sampler(self.proc, 2, sys.executable, discovery="auto",
                                                session_sources="orca"), self)

    def tick(self, seconds, *, probe_delay=0):
        self.wall.monotonic.return_value = seconds
        self.clock.return_value = round((seconds + probe_delay) * 10**9)
        settle(self.sampler)
        self.sampler.sample()
        frame = self.sampler.read()
        self.assertNotIn(session_fixture.PRIVATE, json.dumps(frame, allow_nan=False))
        self.assertNotIn(PRIVATE, json.dumps(frame))
        return frame

    def test_auto_probes_once_per_due_tick_with_actual_cpu_interval(self):
        initial = self.tick(10)
        self.assertIsNone(initial["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.node(50, user=810)
        self.assertEqual(self.tick(12)["sessions"], initial["sessions"])
        self.assertEqual(self.tick(14)["sessions"], initial["sessions"])
        current = self.tick(16, probe_delay=1.5)
        self.assertEqual(current["session_sampling"]["sequence"], 2)
        metrics = current["sessions"][0]["metrics"]
        # 750 additional ticks at 100 Hz over 7.5 s, independent of both CLI intervals.
        self.assertEqual((metrics["cpu_percent_one_core"], metrics["cpu_percent_machine"]), (100, 25))
        self.assertEqual((self.jobs.call_count, self.generic.call_count), (4, 4))
        # One metadata fetch serves both observations. Each observation takes a fresh census.
        self.assertEqual((self.resolve.call_count, self.census.call_count), (1, 2))
        self.assertEqual([c.args[1] for c in self.query.call_args_list], ["agent", "terminal"])
        self.assertTrue(all(c.kwargs["seconds"] == 5.0 for c in self.query.call_args_list))
        for c in self.jobs.call_args_list:
            self.assertIs(c.kwargs["include_gpu_processes"], False)
            self.assertIs(c.kwargs["history_cache"], self.sampler._history_cache)
            self.assertTrue(callable(c.kwargs["gpu_probe"]))
        self.node(11, comm="worker", ppid=50, start=40)
        changed = self.tick(22)["sessions"][0]
        self.assertIsNone(changed["metrics"]["cpu_percent_one_core"])
        self.assertEqual(changed["metrics"]["processes"], 2)
        # A restarted root is withheld until metadata fetched after it settled
        # (session_monitor.SETTLE), so the change shows as verified -> unavailable.
        self.node(50, user=840, start=35)
        reused = self.tick(28)
        self.assertNotEqual(reused["sessions"][0]["instance_key"], changed["instance_key"])
        self.assertIsNone(reused["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual([event["kind"] for event in reused["events"]], ["mapping_status"])

    def test_instance_event_survives_base_failures_on_cached_ticks(self):
        first = self.tick(10)
        before = self.sampler._jobs
        self.jobs.side_effect = self.generic.side_effect = OSError(PRIVATE)
        for when in (12, 14):
            cached = self.tick(when)
            self.assertEqual(cached["sampling"]["status"], "error")
            self.assertEqual(cached["sequence"], first["sequence"])
            self.assertEqual(cached["session_sampling"], {**first["session_sampling"], "age_seconds": when - 10,
                                                          "metadata_age_seconds": when - 10})
            self.assertEqual(cached["events"], [])
        self.sessions.assert_called_once()

        self.jobs.side_effect = self.generic.side_effect = None
        self.jobs.return_value = controlled(2)  # advancing job and aggregate counters
        self.jobs.return_value["jobs"][0]["status"] = "stopping"
        self.node(50, start=35, user=100)  # restarted: withheld until it settles
        current = self.tick(16)
        self.assertEqual(current["session_sampling"]["sequence"], 2)
        self.assertNotEqual(current["sessions"][0]["instance_key"], first["sessions"][0]["instance_key"])
        self.assertIsNone(current["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual([(e["scope_id"], e["kind"]) for e in current["events"]], [("orca:main", "mapping_status")])
        # Even comparable counters must not bridge a global gap.
        after = self.sampler._jobs
        changes = list(dashboard._changes(cached, current, before, after))
        self.assertEqual([kind for _, kind, _, _ in changes], ["mapping_status"])
        for sequence in (1, 3):  # repeated or skipped session observation
            gap = {**current, "session_sampling": {**current["session_sampling"], "sequence": sequence}}
            self.assertEqual(list(dashboard._changes(cached, gap, before, after)), [])
        self.assertEqual(self.tick(18)["events"], current["events"])

    def test_restarted_agent_is_verified_with_one_refresh_once_it_settles(self):
        self.assertEqual(self.tick(10)["sessions"][0]["mapping_status"], "verified")
        self.assertEqual(self.query.call_count, 2)
        self.node(50, start=35, user=100)  # a new process in the same pane, fetched metadata predates it
        withheld = self.tick(16)
        self.assertEqual(withheld["sessions"][0]["mapping_status"], "unavailable")
        settle(self.sampler)
        self.assertEqual(self.query.call_count, 4)  # (c) the roots changed: refresh at once
        for when in range(18, 30, 2):
            # Metadata fetched before the root settled at 16 + SETTLE cannot vouch for it.
            self.assertEqual(self.tick(when)["sessions"][0]["mapping_status"], "unavailable")
            settle(self.sampler)
            self.assertEqual(self.query.call_count, 4 if when < 28 else 6)  # one refresh when it settles
        verified = self.tick(30)  # that refresh is observed at once
        self.assertEqual(verified["sessions"][0]["mapping_status"], "verified")
        # verified -> unavailable at the restart, unavailable -> verified now
        self.assertEqual([(e["scope_id"], e["kind"]) for e in verified["events"]], [("orca:main", "mapping_status")] * 2)
        for when in range(32, 50, 2):
            self.assertEqual(self.tick(when)["sessions"][0]["mapping_status"], "verified")
        self.assertEqual(self.query.call_count, 6)

    def test_process_only_success_cannot_bridge_job_events_or_suppress_session_change(self):
        first = self.tick(10)
        before = self.sampler._jobs
        self.jobs.side_effect = OSError(PRIVATE)
        for sequence, when in enumerate((12, 14), 2):
            gap = self.tick(when)
            self.assertEqual(gap["sequence"], sequence)
            self.assertEqual(gap["sampling"]["status"], "partial")
            self.assertTrue(gap["processes"])
            self.assertEqual(gap["jobs"], [])
            self.assertEqual(gap["events"], [])

        self.jobs.side_effect = None
        self.jobs.return_value = controlled(4)
        self.jobs.return_value["jobs"][0]["status"] = "stopping"
        self.node(50, start=35, user=100)
        recovered = self.tick(16)
        self.assertEqual(self.jobs.call_args.args[1], {})
        self.assertEqual([(e["scope_id"], e["kind"]) for e in recovered["events"]], [("orca:main", "mapping_status")])
        # Even comparable rows cannot supply job events with either side missing.
        adjacent = {**recovered, "sequence": first["sequence"] + 1}
        for left, right in ((None, self.sampler._jobs), (before, None)):
            changes = dashboard._changes(first, adjacent, left, right)
            self.assertEqual([kind for _, kind, _, _ in changes], ["mapping_status"])

        self.jobs.return_value = controlled(5)
        job_id = recovered["jobs"][0]["id"]
        later = self.tick(18)["events"][1:]
        self.assertEqual([(e["scope_id"], e["kind"]) for e in later], [
            (job_id, "status"), (job_id, "throttled_periods"), ("aggregate", "throttled_periods")])
        self.assertTrue(all(e["message"].startswith("+1 ") for e in later[1:]))

    def test_optional_client_disappears_then_recovers_without_bridging_rates(self):
        # Failed refreshes keep the last good metadata until it expires (90 s here).
        self.tick(10)
        self.resolve.side_effect = FileNotFoundError(PRIVATE)
        self.assertEqual(self.tick(40)["sessions"][0]["mapping_status"], "verified")  # starts refresh (b)
        kept = self.tick(42)
        self.assertEqual(kept["session_sampling"]["metadata_status"], "unavailable")
        self.assertEqual(kept["session_sampling"]["metadata_age_seconds"], 32)
        self.assertEqual(kept["sessions"][0]["mapping_status"], "verified")
        self.assertIsNotNone(self.sampler._observed)
        failed = self.tick(100)
        settle(self.sampler)
        self.assertEqual(failed["session_sampling"]["status"], "unavailable")
        self.assertEqual(failed["sessions"], [])
        self.assertIsNone(self.sampler._observed)
        self.resolve.side_effect = None
        self.node(50, user=310)
        self.assertEqual(self.tick(112)["session_sampling"]["status"], "unavailable")  # retry starts
        settle(self.sampler)
        self.assertEqual((self.resolve.call_count, self.query.call_count), (4, 4))
        recovered = self.tick(114)  # new metadata is observed at once
        self.assertEqual(recovered["session_sampling"]["status"], "ok")
        self.assertEqual(recovered["session_sampling"]["metadata_status"], "ok")
        self.assertEqual(recovered["events"], [])
        self.assertIsNone(self.sessions.call_args.args[0])
        self.assertIsNone(recovered["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(self.tick(120)["sessions"][0]["metrics"]["cpu_percent_one_core"], 0)

    def test_refresh_timeout_keeps_mapping_and_baseline_while_other_collectors_advance(self):
        self.tick(10)
        self.node(50, user=160)
        self.tick(16)
        fetch = self.query.side_effect
        self.query.side_effect = [TimeoutError(PRIVATE), self.metadata["terminal"]]
        self.tick(40)  # periodic refresh (b) starts in the background
        settle(self.sampler)
        self.query.side_effect = fetch
        failed = self.tick(42)
        self.assertEqual(failed["session_sampling"]["metadata_status"], "error")
        self.assertEqual(failed["session_sampling"]["metadata_sequence"], 1)
        self.assertEqual(failed["sessions"][0]["mapping_status"], "verified")
        self.node(50, user=760)
        cached = self.tick(46)  # retry after the session backoff; observe with the kept bundle
        self.assertEqual(cached["session_sampling"]["status"], "ok")
        self.assertEqual(cached["session_sampling"]["sequence"], 4)
        self.assertEqual(cached["sessions"][0]["metrics"]["cpu_percent_one_core"], 100)
        self.assertEqual(cached["events"], [])
        recovered = self.tick(48)
        self.assertEqual(recovered["session_sampling"]["metadata_status"], "ok")
        self.assertEqual(recovered["session_sampling"]["metadata_sequence"], 2)
        self.assertEqual(self.query.call_count, 6)
        self.assertEqual((self.generic.call_count, self.jobs.call_count), (6, 6))
        self.process_census.reset.assert_not_called()  # the process baseline survives a session failure
        self.assertIn("aggregate", self.jobs.call_args.args[1])


class ProcessDashboardTests(unittest.TestCase):
    def setUp(self):
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.real_sessions = session_monitor.probe_sessions
        self.real_fetch = session_monitor.fetch_metadata
        self.orca = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                       return_value=observation(1)))
        self.fetch = fake_metadata(self)
        self.enterContext(mock.patch.object(session_monitor, "compile_cache_directory", return_value=None))
        self.executable = self.enterContext(mock.patch.object(session_monitor, "_executable",
                                                             side_effect=RuntimeError("missing")))
        self.rules = self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=object()))
        self.census_class = self.enterContext(mock.patch.object(process_monitor, "Census"))
        self.census = self.census_class.return_value
        self.probe = self.census.observe
        self.probe.return_value = process_frame()
        self.census.recognised.return_value = False  # no agent process: no local session row
        self.census.outline.return_value = empty_view()
        self.clock = self.enterContext(mock.patch.object(dashboard.time, "monotonic", return_value=10))
        # The metadata cache's suspend-aware clock follows the mocked monotonic clock.
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.clock.return_value))

    def sampler(self, mode="process", **kwargs):
        return primed(dashboard.Sampler(Path("unused"), 2, discovery=mode, **kwargs), self)

    def test_process_mode_avoids_orca_and_projects_only_individual_observation(self):
        raw = self.probe.return_value
        raw.update(argv=[PRIVATE], environment=PRIVATE, diagnostic=PRIVATE)
        row = raw["processes"][0]
        row.update(argv=[PRIVATE], exe_basename=PRIVATE, limits={"memory_bytes": 10},
                   control_mode="controlled", counters={"secret": PRIVATE})
        row["coverage"]["reasons"] = [PRIVATE]
        sampler = self.sampler(agent_rules="fixture.toml")
        sampler.sample()
        frame = sampler.read()
        self.orca.assert_not_called()
        self.executable.assert_not_called()
        self.rules.assert_called_once_with("fixture.toml")
        self.census_class.assert_called_once_with(rules=self.rules.return_value, scope="user")
        self.probe.assert_called_once_with()
        result, = frame["processes"]
        self.assertEqual(result["control_mode"], "observe_only")
        self.assertNotIn("limits", result)
        self.assertEqual(result["instance_key"], "a" * 64)
        self.assertEqual(result["metrics"]["processes"], 1)
        self.assertEqual(result["metrics"]["memory_bytes"], 4096)
        self.assertEqual(result["metrics"]["tasks"], 2)
        self.assertEqual(result["metrics"]["read_bytes_per_second"], 0)
        self.assertEqual(result["metrics"]["cpu_percent_one_core"], 0)
        self.assertIsNone(result["metrics"]["write_bytes_per_second"])
        self.assertEqual(frame["sessions"], [])
        # No Orca source. session_sampling describes the local session sources, observed every tick.
        self.assertEqual({**frame["session_sampling"], "timestamp_utc": None}, {
            "status": "ok", "sequence": 1, "age_seconds": 0, "timestamp_utc": None,
            "interval_seconds": 2, "warnings": [], "consecutive_failures": 0, "retry_after_seconds": None,
            "metadata_status": "disabled", "metadata_sequence": 0, "metadata_age_seconds": None,
            "metadata_interval_seconds": 30})
        self.assertEqual(frame["session_discovery"]["sources"]["orca"],
                         {"enabled": False, "state": "disabled", "rows": 0})
        self.fetch.assert_not_called()
        self.assertEqual(frame["process_discovery"]["status"], "ok")
        self.assertNotIn(PRIVATE, json.dumps(frame, allow_nan=False))

    def test_auto_without_optional_orca_is_healthy(self):
        self.orca.side_effect = self.real_sessions
        self.fetch.side_effect = self.real_fetch
        with (mock.patch.object(session_monitor, "_query") as query,
              mock.patch.object(session_monitor, "_boot") as boot):
            sampler = self.sampler("auto")
            for t in (10, 12, 14, 16):
                self.clock.return_value = t
                settle(sampler)
                sampler.sample()
            settle(sampler)
            self.assertEqual(self.executable.call_count, 2)
            query.assert_not_called()
            boot.assert_not_called()
        self.assertEqual(sampler.read()["sampling"]["status"], "ok")
        # Orca not installed is a normal state (decision 4): the local sources carry the session list.
        source = sampler.read()["session_sampling"]
        self.assertEqual((source["status"], source["sequence"], source["warnings"]), ("ok", 4, []))
        discovery = sampler.read()["session_discovery"]
        self.assertEqual((discovery["status"], discovery["sources"]["orca"]["state"], discovery["coverage"]),
                         ("ok", "absent", []))
        self.assertEqual(discovery["notes"], ["Orca is not installed."])
        self.assertEqual(self.probe.call_count, 4)
        self.assertEqual(self.jobs.call_count, 4)
        self.assertEqual(len(sampler.read()["processes"]), 1)

    def test_auto_with_orca_keeps_all_three_workload_scopes(self):
        sampler = self.sampler("auto")
        sampler.sample()
        frame = sampler.read()
        self.orca.assert_called_once_with(None, metadata=BUNDLE, roots=sampler._metadata.roots, states={})
        self.fetch.assert_called_once_with(None, optional=True, seconds=5.0, compile_cache=True,
                                           owner=sampler._metadata._owner)
        self.assertEqual(tuple(len(frame[k]) for k in ("jobs", "sessions", "processes")), (1, 1, 1))
        self.assertEqual(frame["processes"][0]["metrics"]["memory_bytes"], 4096)
        self.assertEqual(frame["sessions"][0]["metrics"]["memory_bytes"], 1024)
        self.assertEqual(frame["aggregate"]["metrics"]["memory_bytes"], 4000)

    def test_explicit_missing_orca_reports_partial_but_processes_work(self):
        self.orca.side_effect = self.real_sessions
        self.fetch.side_effect = self.real_fetch
        sampler = self.sampler("auto", orca_cli="/missing/orca")
        sampler.sample()
        frame = sampler.read()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["process_discovery"]["status"], "ok")
        # A configured Orca CLI that is missing is a failure, unlike an optional one.
        self.assertEqual(frame["session_sampling"]["status"], "partial")
        self.assertTrue(any("configured Orca" in w for w in frame["session_sampling"]["warnings"]))
        self.assertEqual(frame["session_discovery"]["sources"]["orca"]["state"], "failing")
        self.assertTrue(any("configured Orca" in w for w in frame["session_discovery"]["coverage"]))
        self.assertTrue(any("configured Orca" in w for w in frame["sampling"]["warnings"]))

    def test_orca_mode_preserves_legacy_and_does_not_load_process_rules(self):
        sampler = self.sampler("orca")
        sampler.sample()
        self.rules.assert_not_called()
        self.census_class.assert_not_called()
        self.orca.assert_called_once()
        self.assertEqual(sampler.read()["process_discovery"]["status"], "disabled")
        self.assertEqual(sampler.read()["processes"], [])
        with self.assertRaises(ValueError):
            self.sampler("orca", agent_rules="fixture.toml")

    def test_bad_rules_fail_before_sampling(self):
        self.rules.side_effect = ValueError("invalid rules")
        with self.assertRaises(ValueError):
            self.sampler(agent_rules="bad.toml")
        self.jobs.assert_not_called()
        self.orca.assert_not_called()
        self.census_class.assert_not_called()

    def test_failed_process_probe_drops_rows_and_breaks_rate_baseline(self):
        raw = process_frame()
        self.probe.side_effect = [raw, RuntimeError(PRIVATE), raw, raw]
        sampler = self.sampler()
        sampler.sample()
        sampler.sample()
        failed = sampler.read()
        self.assertEqual(failed["sequence"], 2)
        self.assertEqual(failed["processes"], [])
        self.assertEqual(failed["process_discovery"]["status"], "unavailable")
        self.assertNotIn(PRIVATE, json.dumps(failed))
        sampler.sample()
        sampler.sample()
        # Only the failure resets the census, so rates never bridge it.
        calls = [call for call in self.census.mock_calls if call not in (mock.call.recognised(), mock.call.outline())]
        self.assertEqual(calls, [mock.call.observe()] * 2 + [mock.call.reset()] + [mock.call.observe()] * 2)
        self.assertEqual(sampler.read()["process_discovery"]["status"], "ok")
        sampler.close()
        self.census.close.assert_called_once_with()

    def test_invalid_census_observation_resets_and_close_releases_census(self):
        self.probe.return_value = {**process_frame(), "boot_id": None}
        sampler = self.sampler()
        sampler.sample()
        self.assertEqual(sampler.read()["process_discovery"]["status"], "unavailable")
        self.census.reset.assert_called_once_with()
        sampler.close()
        sampler.close()  # the run loop and the server both close the sampler
        self.assertEqual(self.census.close.call_count, 2)

    def test_process_success_survives_other_failures_and_all_fail_preserves_age(self):
        self.jobs.side_effect = RuntimeError(PRIVATE)
        self.orca.side_effect = RuntimeError(PRIVATE)
        # The Orca source's own age and retry, without a local session source.
        sampler = self.sampler("auto", orca_cli="/missing/orca", session_sources="orca")
        sampler.sample()
        good = sampler.read()
        self.assertEqual(good["sequence"], 1)
        self.assertEqual(len(good["processes"]), 1)
        self.assertEqual(good["session_sampling"]["status"], "error")
        self.probe.side_effect = RuntimeError(PRIVATE)
        self.clock.return_value = 13
        sampler.sample()
        failed = sampler.read()
        self.assertEqual(failed["sequence"], good["sequence"])
        self.assertEqual(failed["timestamp_utc"], good["timestamp_utc"])
        self.assertEqual(failed["sampling"]["age_seconds"], 3)
        self.assertEqual(failed["sampling"]["status"], "error")
        self.assertEqual(failed["session_sampling"],
                         {**good["session_sampling"], "age_seconds": 3, "retry_after_seconds": 3,
                          "metadata_age_seconds": 3})
        self.assertIsNone(sampler._process_observed)
        self.census.reset.assert_called_once_with()

    def test_duplicate_pid_or_identity_omits_every_claim(self):
        for duplicate_pid in (True, False):
            with self.subTest(duplicate_pid=duplicate_pid):
                raw = process_frame()
                other = deepcopy(raw["processes"][0])
                other.update(process_key="b" * 64) if duplicate_pid else other.update(pid=101)
                raw["processes"].append(other)
                warnings = set()
                rows, info = dashboard._processes(raw, "process", "user", warnings)
                self.assertEqual(rows, [])
                self.assertEqual(info["status"], "partial")
                self.assertEqual(info["returned"], 0)
                self.assertTrue(warnings)

    def test_invalid_numbers_and_ambiguous_labels_do_not_invent_measurements(self):
        raw = process_frame()
        row = raw["processes"][0]
        row["metrics"] = {"cpu_percent_one_core": float("nan"), "cpu_percent_machine": -1,
                          "rss_bytes": True, "threads_count": -1,
                          "read_bytes_per_second": float("inf"), "write_bytes_per_second": False}
        row["recognition"] = {"status": "ambiguous", "source": "custom"}
        row["agent_label"] = PRIVATE
        rows, _ = dashboard._processes(raw, "process", "user", set())
        result, = rows
        self.assertIsNone(result["agent_label"])
        self.assertIsNone(result["recognition_source"])
        self.assertEqual(result["recognition_status"], "ambiguous")
        self.assertTrue(all(v is None for k, v in result["metrics"].items() if k != "processes"))
        self.assertNotIn(PRIVATE, json.dumps(rows, allow_nan=False))

    def test_census_totals_are_forwarded_as_allowlisted_numbers(self):
        raw = process_frame()
        raw["coverage"]["totals"] = {
            "count": 600, "cpu_percent_one_core": 250.5, "rss_bytes": 8 * 2**30, "threads_count": 4000,
            "missing": {"cpu_percent_one_core": 0, "rss_bytes": 0, "threads_count": 0}, "note": PRIVATE}
        raw["coverage"]["omitted"] = {
            "count": 88, "cpu_percent_one_core": None, "rss_bytes": float("nan"), "threads_count": True,
            "missing": {"cpu_percent_one_core": 3, "rss_bytes": -1, "threads_count": PRIVATE}}
        _, info = dashboard._processes(raw, "process", "user", set())
        self.assertEqual(info["totals"], {
            "count": 600, "cpu_percent_one_core": 250.5, "memory_bytes": 8 * 2**30, "tasks": 4000,
            "missing": {"cpu_percent_one_core": 0, "memory_bytes": 0, "tasks": 0}})
        self.assertEqual(info["omitted"], {
            "count": 88, "cpu_percent_one_core": None, "memory_bytes": None, "tasks": None,
            "missing": {"cpu_percent_one_core": 3, "memory_bytes": None, "tasks": None}})
        self.assertNotIn(PRIVATE, json.dumps(info, allow_nan=False))
        # Snapshots without census sums (the reference path, older fixtures) keep null fields.
        _, info = dashboard._processes(process_frame(), "process", "user", set())
        self.assertEqual((info["totals"], info["omitted"]), (None, None))
        self.assertEqual((dashboard._process_discovery("process", "user")["totals"]), None)

    def test_caps_bad_schema_and_scope_cannot_be_projected_as_complete(self):
        for changes in ({"schema": "wrong"}, {"scope": "all-readable"},
                        {"processes": [{}] * 513}, {"processes": None}):
            with self.subTest(changes=list(changes)):
                with self.assertRaises(ValueError):
                    dashboard._processes({**process_frame(), **changes}, "process", "user", set())
        raw = process_frame()
        raw["coverage"].update(truncated=True, census_complete=False, total_seen=5000, sampled=4096)
        rows, info = dashboard._processes(raw, "process", "user", set())
        self.assertEqual(info["status"], "partial")
        self.assertEqual((info["total_seen"], info["sampled"], info["returned"]), (5000, 4096, 1))
        self.assertTrue(info["truncated"])
        self.assertEqual(len(rows), 1)

    def test_same_pid_new_instance_does_not_create_controller_events(self):
        sampler = self.sampler()
        sampler.sample()
        self.probe.return_value = process_frame()
        self.probe.return_value["processes"][0]["process_key"] = "b" * 64
        sampler.sample()
        frame = sampler.read()
        self.assertEqual(frame["processes"][0]["id"], "process:100")
        self.assertEqual(frame["processes"][0]["instance_key"], "b" * 64)
        self.assertFalse(any(e["scope_id"].startswith("process:") for e in frame["events"]))


if __name__ == "__main__":
    unittest.main()
