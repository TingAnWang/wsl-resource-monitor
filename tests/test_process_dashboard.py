"""Generic process discovery integration, with no live process or manager probes."""

from copy import deepcopy
from functools import partial
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

from delta_resource import cli, dashboard, process_monitor, session_monitor

if __package__:
    from . import test_session_monitor as session_fixture
    from .test_dashboard import controlled, PRIVATE
    from .test_session_cli import observation
else:
    import test_session_monitor as session_fixture
    from test_dashboard import controlled, PRIVATE
    from test_session_cli import observation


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
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.generic = self.enterContext(mock.patch.object(process_monitor, "probe_processes",
                                                          return_value=process_frame()))
        self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=()))
        self.sessions = self.enterContext(mock.patch.object(
            session_monitor, "probe_sessions", side_effect=partial(session_monitor.probe_sessions, proc_root=self.proc)))
        self.resolve = self.enterContext(mock.patch.object(session_monitor, "_executable",
                                                          wraps=session_monitor._executable))
        self.census = self.enterContext(mock.patch.object(session_monitor, "_census", wraps=session_monitor._census))
        self.sampler = dashboard.Sampler(self.proc, 2, sys.executable, discovery="auto")

    def tick(self, seconds, *, probe_delay=0):
        self.wall.monotonic.return_value = seconds
        self.clock.return_value = round((seconds + probe_delay) * 10**9)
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
        self.assertEqual((self.resolve.call_count, self.census.call_count), (2, 2))
        self.assertEqual([c.args[1] for c in self.query.call_args_list], ["agent", "terminal"] * 2)
        for c in self.jobs.call_args_list:
            self.assertIs(c.kwargs["include_gpu_processes"], False)
            self.assertIs(c.kwargs["history_cache"], self.sampler._history_cache)
            self.assertTrue(callable(c.kwargs["gpu_probe"]))
        self.node(11, comm="worker", ppid=50, start=40)
        changed = self.tick(22)["sessions"][0]
        self.assertIsNone(changed["metrics"]["cpu_percent_one_core"])
        self.assertEqual(changed["metrics"]["processes"], 2)
        self.node(50, user=840, start=35)
        reused = self.tick(28)
        self.assertNotEqual(reused["sessions"][0]["instance_key"], changed["instance_key"])
        self.assertIsNone(reused["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual([event["kind"] for event in reused["events"]], ["instance"])

    def test_instance_event_survives_base_failures_on_cached_ticks(self):
        first = self.tick(10)
        before = self.sampler._jobs
        self.jobs.side_effect = self.generic.side_effect = OSError(PRIVATE)
        for when in (12, 14):
            cached = self.tick(when)
            self.assertEqual(cached["sampling"]["status"], "error")
            self.assertEqual(cached["sequence"], first["sequence"])
            self.assertEqual(cached["session_sampling"], {**first["session_sampling"], "age_seconds": when - 10})
            self.assertEqual(cached["events"], [])
        self.sessions.assert_called_once()

        self.jobs.side_effect = self.generic.side_effect = None
        self.jobs.return_value = controlled(2)  # advancing job and aggregate counters
        self.jobs.return_value["jobs"][0]["status"] = "stopping"
        self.node(50, start=35, user=100)
        current = self.tick(16)
        self.assertEqual(current["session_sampling"]["sequence"], 2)
        self.assertNotEqual(current["sessions"][0]["instance_key"], first["sessions"][0]["instance_key"])
        self.assertIsNone(current["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual([(e["scope_id"], e["kind"]) for e in current["events"]], [("orca:main", "instance")])
        # Even comparable counters must not bridge a global gap.
        after = self.sampler._jobs
        changes = list(dashboard._changes(cached, current, before, after))
        self.assertEqual([kind for _, kind, _, _ in changes], ["instance"])
        for sequence in (1, 3):  # repeated or skipped session observation
            gap = {**current, "session_sampling": {**current["session_sampling"], "sequence": sequence}}
            self.assertEqual(list(dashboard._changes(cached, gap, before, after)), [])
        self.assertEqual(self.tick(18)["events"], current["events"])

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
        self.assertEqual([(e["scope_id"], e["kind"]) for e in recovered["events"]], [("orca:main", "instance")])
        # Even comparable rows cannot supply job events with either side missing.
        adjacent = {**recovered, "sequence": first["sequence"] + 1}
        for left, right in ((None, self.sampler._jobs), (before, None)):
            changes = dashboard._changes(first, adjacent, left, right)
            self.assertEqual([kind for _, kind, _, _ in changes], ["instance"])

        self.jobs.return_value = controlled(5)
        job_id = recovered["jobs"][0]["id"]
        later = self.tick(18)["events"][1:]
        self.assertEqual([(e["scope_id"], e["kind"]) for e in later], [
            (job_id, "status"), (job_id, "throttled_periods"), ("aggregate", "throttled_periods")])
        self.assertTrue(all(e["message"].startswith("+1 ") for e in later[1:]))

    def test_optional_client_disappears_then_recovers_without_bridging_rates(self):
        self.tick(10)
        self.resolve.side_effect = FileNotFoundError(PRIVATE)
        failed = self.tick(16)
        self.assertEqual(failed["session_sampling"]["status"], "unavailable")
        self.assertEqual(failed["sessions"], [])
        self.assertIsNone(self.sampler._observed)
        self.resolve.side_effect = None
        self.node(50, user=310)
        self.assertEqual(self.tick(18)["session_sampling"],
                         {**failed["session_sampling"], "age_seconds": 2, "retry_after_seconds": 4})
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(self.query.call_count, 2)
        recovered = self.tick(22)
        self.assertEqual(recovered["session_sampling"]["status"], "ok")
        self.assertEqual(recovered["events"], [])
        self.assertIsNone(self.sessions.call_args.args[0])
        self.assertIsNone(recovered["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(self.tick(28)["sessions"][0]["metrics"]["cpu_percent_one_core"], 0)

    def test_timeout_clears_session_baseline_and_other_collectors_keep_advancing(self):
        self.tick(10)
        fetch = self.query.side_effect
        self.query.side_effect = [TimeoutError(PRIVATE), self.metadata["terminal"]]
        failed = self.tick(16)
        self.assertEqual(failed["session_sampling"]["status"], "unavailable")
        self.assertEqual(failed["sessions"][0]["mapping_status"], "unavailable")
        self.assertEqual(self.census.call_count, 1)
        self.query.side_effect = fetch
        cached = self.tick(18)
        self.assertEqual(cached["session_sampling"]["sequence"], 2)
        self.assertEqual(cached["sequence"], 3)
        self.assertEqual(cached["events"], [])
        self.assertTrue(cached["session_sampling"]["warnings"])
        self.assertEqual(self.query.call_count, 4)
        self.assertEqual(self.generic.call_count, 3)
        self.assertIsNotNone(self.generic.call_args.args[0])
        self.assertEqual(self.jobs.call_count, 3)
        self.assertIn("aggregate", self.jobs.call_args.args[1])
        recovered = self.tick(22)
        self.assertEqual(recovered["events"], [])
        self.assertIsNone(recovered["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(recovered["session_sampling"]["status"], "ok")


class ProcessDashboardTests(unittest.TestCase):
    def setUp(self):
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.real_sessions = session_monitor.probe_sessions
        self.orca = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                       return_value=observation(1)))
        self.executable = self.enterContext(mock.patch.object(session_monitor, "_executable",
                                                             side_effect=RuntimeError("missing")))
        self.rules = self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=object()))
        self.probe = self.enterContext(mock.patch.object(process_monitor, "probe_processes",
                                                        return_value=process_frame()))
        self.clock = self.enterContext(mock.patch.object(dashboard.time, "monotonic", return_value=10))

    def sampler(self, mode="process", **kwargs):
        return dashboard.Sampler(Path("unused"), 2, discovery=mode, **kwargs)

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
        self.probe.assert_called_once_with(None, rules=self.rules.return_value, scope="user")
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
        self.assertEqual(frame["session_sampling"], {
            "status": "disabled", "sequence": 0, "age_seconds": None, "timestamp_utc": None,
            "interval_seconds": 6, "warnings": [], "consecutive_failures": 0, "retry_after_seconds": None})
        self.assertEqual(frame["process_discovery"]["status"], "ok")
        self.assertNotIn(PRIVATE, json.dumps(frame, allow_nan=False))

    def test_auto_without_optional_orca_is_healthy(self):
        self.orca.side_effect = self.real_sessions
        sampler = self.sampler("auto")
        with (mock.patch.object(session_monitor, "_query") as query,
              mock.patch.object(session_monitor, "_boot") as boot):
            for t in (10, 12, 14, 16):
                self.clock.return_value = t
                sampler.sample()
            self.assertEqual(self.executable.call_count, 2)
            query.assert_not_called()
            boot.assert_not_called()
        self.assertEqual(sampler.read()["sampling"]["status"], "ok")
        source = sampler.read()["session_sampling"]
        self.assertEqual((source["status"], source["sequence"]), ("unavailable", 2))
        self.assertTrue(source["warnings"])
        self.assertEqual(self.probe.call_count, 4)
        self.assertEqual(self.jobs.call_count, 4)
        self.assertEqual(len(sampler.read()["processes"]), 1)

    def test_auto_with_orca_keeps_all_three_workload_scopes(self):
        sampler = self.sampler("auto")
        sampler.sample()
        frame = sampler.read()
        self.orca.assert_called_once_with(None, orca_cli=None, optional=True)
        self.assertEqual(tuple(len(frame[k]) for k in ("jobs", "sessions", "processes")), (1, 1, 1))
        self.assertEqual(frame["processes"][0]["metrics"]["memory_bytes"], 4096)
        self.assertEqual(frame["sessions"][0]["metrics"]["memory_bytes"], 1024)
        self.assertEqual(frame["aggregate"]["metrics"]["memory_bytes"], 4000)

    def test_explicit_missing_orca_reports_partial_but_processes_work(self):
        self.orca.side_effect = self.real_sessions
        sampler = self.sampler("auto", orca_cli="/missing/orca")
        sampler.sample()
        frame = sampler.read()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["process_discovery"]["status"], "ok")
        self.assertEqual(frame["session_sampling"]["status"], "unavailable")
        self.assertTrue(any("configured Orca" in w for w in frame["sampling"]["warnings"]))

    def test_orca_mode_preserves_legacy_and_does_not_load_process_rules(self):
        sampler = self.sampler("orca")
        sampler.sample()
        self.rules.assert_not_called()
        self.probe.assert_not_called()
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
        self.probe.assert_not_called()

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
        previous = [call.args[0] for call in self.probe.call_args_list]
        self.assertEqual(previous, [None, raw, None, raw])
        self.assertEqual(sampler.read()["process_discovery"]["status"], "ok")

    def test_process_success_survives_other_failures_and_all_fail_preserves_age(self):
        self.jobs.side_effect = RuntimeError(PRIVATE)
        self.orca.side_effect = RuntimeError(PRIVATE)
        sampler = self.sampler("auto", orca_cli="/missing/orca")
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
                         {**good["session_sampling"], "age_seconds": 3, "retry_after_seconds": 3})
        self.assertIsNone(sampler._process_observed)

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
