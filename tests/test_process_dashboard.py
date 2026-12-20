"""Generic process discovery integration, with no live process or manager probes."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest import mock

from delta_resource import cli, dashboard, process_monitor, session_monitor

if __package__:
    from .test_dashboard import controlled, PRIVATE
    from .test_session_cli import observation
else:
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


class ProcessDashboardTests(unittest.TestCase):
    def setUp(self):
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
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
        self.assertEqual(frame["process_discovery"]["status"], "ok")
        self.assertNotIn(PRIVATE, json.dumps(frame, allow_nan=False))

    def test_auto_without_optional_orca_is_healthy(self):
        sampler = self.sampler("auto")
        sampler.sample()
        self.orca.assert_not_called()
        self.assertEqual(sampler.read()["sampling"]["status"], "ok")
        self.assertEqual(len(sampler.read()["processes"]), 1)

    def test_auto_with_orca_keeps_all_three_workload_scopes(self):
        self.executable.side_effect = None
        self.executable.return_value = "/fixture/orca"
        with mock.patch.object(dashboard.os, "access", return_value=True):
            sampler = self.sampler("auto")
            sampler.sample()
        frame = sampler.read()
        self.orca.assert_called_once_with(None, orca_cli=None)
        self.assertEqual(tuple(len(frame[k]) for k in ("jobs", "sessions", "processes")), (1, 1, 1))
        self.assertEqual(frame["processes"][0]["metrics"]["memory_bytes"], 4096)
        self.assertEqual(frame["sessions"][0]["metrics"]["memory_bytes"], 1024)
        self.assertEqual(frame["aggregate"]["metrics"]["memory_bytes"], 4000)

    def test_explicit_missing_orca_reports_partial_but_processes_work(self):
        sampler = self.sampler("auto", orca_cli="/missing/orca")
        sampler.sample()
        frame = sampler.read()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["process_discovery"]["status"], "ok")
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
        self.probe.side_effect = RuntimeError(PRIVATE)
        self.clock.return_value = 13
        sampler.sample()
        failed = sampler.read()
        self.assertEqual(failed["sequence"], good["sequence"])
        self.assertEqual(failed["timestamp_utc"], good["timestamp_utc"])
        self.assertEqual(failed["sampling"]["age_seconds"], 3)
        self.assertEqual(failed["sampling"]["status"], "error")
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
