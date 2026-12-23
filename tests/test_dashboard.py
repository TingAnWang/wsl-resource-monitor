"""Read-only fixture tests. No manager, discovery client, GPUs or payloads."""

import contextlib
from copy import deepcopy
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import socket
import threading
import tomllib
import unittest
from unittest import mock
from urllib.parse import urlsplit

from wsl_resource import alerts, backend, cli, dashboard, session_cache, session_monitor

if __package__:
    from .test_session_cli import BUNDLE, fake_metadata, observation, primed, settle
else:
    from test_session_cli import BUNDLE, fake_metadata, observation, primed, settle


PRIVATE = "opaque-test-secret"
GPU_UUID = "GPU-aaaa1111-2222-3333-4444-555555555555"
JOB_ID = "a" * 32
BOOT = "00000000-1111-2222-3333-444444444444"
UNIT = f"delta-resource-{JOB_ID}.service"
LIMITS = {"cpu_percent": 50, "memory_max_bytes": 67108864, "memory_swap_max_bytes": 0, "tasks_max": 16}


def controlled(tick=1):
    host = {
        "logical_cpus": 4, "cpu_percent_all_cores": 40.5,
        "memory_total_bytes": 10000, "memory_available_bytes": 8000,
        "swap_total_bytes": 2000, "swap_free_bytes": 0,
        "boot_id": BOOT, "kernel": PRIVATE, "reasons": {"anything": PRIVATE},
        "gpu": {"devices": [{"index": 0, "name": "GPU 0", "gpu_uuid": GPU_UUID,
                             "memory_total_bytes": 1024, "memory_used_bytes": 64,
                             "utilization_percent": 0}], "processes": [{"pid": PRIVATE}]},
    }
    identity = {
        "unit": UNIT, "invocation_id": "b" * 32, "cgroup_inode": 456,
        "cgroup_path": f"/{PRIVATE}.slice/{UNIT}", "aggregate_invocation_id": "c" * 32,
    }
    sample = {
        "available": True, "boot_id": BOOT, "cgroup_id": "25:456",
        "cgroup_path": identity["cgroup_path"], "monotonic_ns": tick * 10**9,
        "cpu_usage_usec": tick * 120000, "cpu_percent_one_core": 12.5,
        "cpu_stat": {"usage_usec": tick * 120000, "nr_throttled": 10 + tick,
                     "throttled_usec": 70000 * tick},
        "memory_events": {"oom_kill": 3}, "tasks_current": 16, "memory_current_bytes": 1024,
        "memory_peak_bytes": 2048, "swap_current_bytes": 0, "local_limits": LIMITS.copy(),
        "reasons": {"ignored": PRIVATE}, "argv": [PRIVATE], "pids_limit_hits": 99,
    }
    job = {
        "job_id": JOB_ID, "name": "public label", "host": {"boot_id": BOOT}, **identity,
        "record_consistent": True, "record_issues": [], "status": "running", "receipt": None,
        "unit_started": identity, "sample": sample, "task": PRIVATE, "executable": PRIVATE,
        "session": {"schema": "delta-resource/session-v1", "identity_source": "user_declared",
                    "session_id": "alpha", "assignment_id": PRIVATE, "provider_session_id": PRIVATE},
        "requested_limits": LIMITS.copy(), "status_reason": PRIVATE,
    }
    aggregate = {**deepcopy(sample), "cgroup_id": "25:111", "cgroup_path": f"/{PRIVATE}.slice",
                 "memory_current_bytes": 4000, "memory_peak_bytes": 4096}
    return {"host": host, "aggregate": aggregate, "jobs": [job]}


def completed():
    job = controlled()["jobs"][0]
    job["cgroup_path"] = job["unit_started"]["cgroup_path"] = f"{backend.SLICE_PATH}/{UNIT}"
    readback = {**LIMITS, "cgroup_files": {"cpu.max": "50000 100000", "memory.max": "67108864",
                                         "memory.swap.max": "0", "pids.max": "16"}}
    receipt = {
        **job["unit_started"], "job_id": JOB_ID, "outcome": "timeout",
        "verified_limits": deepcopy(readback), "requested_limits": LIMITS.copy(),
        "peak_usage": {"memory_peak_bytes_kernel": 5678, "memory_bytes_sampled": 5600,
                       "cpu_percent_one_core_sampled": 50, "tasks_sampled": 14},
        "last_cpu_stat": {"usage_usec": 1250000, "nr_throttled": 5, "throttled_usec": 8000},
        "last_memory_events": {"oom_kill": 0}, "warnings": [PRIVATE],
    }
    job["unit_started"]["effective_limits"] = readback
    job.update(receipt=receipt, status="timeout", outcome="timeout", lifecycle="finished")
    return job


def receipt_pair(*, separate_invocations=False):
    first = completed()
    first["receipt"].update(started_at="2026-12-20T08:00:01Z", finished_at="2026-12-20T08:00:05Z")
    second = deepcopy(first)
    second.update(job_id="d" * 32, outcome="succeeded", status="succeeded")
    second["receipt"].update(job_id=second["job_id"], outcome=second["outcome"])
    if separate_invocations:
        for record in (second, second["unit_started"], second["receipt"]):
            record["invocation_id"] = "e" * 32
    return first, second


class Sampling(unittest.TestCase):
    def setUp(self):
        self.jobs = self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.observer = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                            return_value=observation(1)))
        self.fetch = fake_metadata(self)
        self.clock = self.enterContext(mock.patch.object(dashboard, "time"))
        self.clock.monotonic.return_value = 10
        # The metadata cache's suspend-aware clock follows the mocked monotonic clock.
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.clock.monotonic.return_value))
        self.sampler = primed(dashboard.Sampler(Path("unused"), 2, "/fixture/orca"), self)

    def tick(self):
        settle(self.sampler)
        self.sampler.sample()
        frame = self.sampler.read()
        encoded = json.dumps(frame, allow_nan=False)
        self.assertNotIn(PRIVATE, encoded)
        self.assertNotIn(GPU_UUID, encoded)
        return frame

    def test_gpu_projection_is_allowlisted_and_independent_of_workload_rows(self):
        source = self.jobs.return_value
        source.update(jobs=[], aggregate=None)
        self.observer.return_value["sessions"] = []
        gpu = source["host"]["gpu"]
        gpu["processes"] = [{"pid": 101, "gpu_uuid": GPU_UUID, "argv": PRIVATE}]
        item, = gpu["devices"]
        item.update(device_key=PRIVATE, name=GPU_UUID, arguments=PRIVATE, reasons={"probe": PRIVATE},
                    memory_utilization_percent=73, temperature_celsius=44,
                    power_draw_watts=19.50, power_limit_watts=None)
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "ok")
        self.assertEqual(frame["jobs"], [])
        self.assertEqual(frame["sessions"], [])
        self.assertEqual(set(frame["host"]["gpu"]), {"devices"})
        device, = frame["host"]["gpu"]["devices"]
        self.assertRegex(device["device_key"], r"^[0-9a-f]{64}$")
        self.assertEqual(device, {
            "index": 0, "name": "GPU 0", "device_key": device["device_key"],
            "memory_total_bytes": 1024, "memory_used_bytes": 64,
            "utilization_percent": 0, "memory_utilization_percent": 73,
            "temperature_celsius": 44, "power_draw_watts": 19.5, "power_limit_watts": None,
        })

    def test_gpu_keys_follow_uuid_across_reordering_and_renumbering(self):
        rows = self.jobs.return_value["host"]["gpu"]["devices"]
        rows.append({**rows[0], "index": 1, "gpu_uuid": GPU_UUID.replace("aaaa", "bbbb")})
        first, second = self.tick()["host"]["gpu"]["devices"]
        self.assertNotEqual(first["device_key"], second["device_key"])
        rows.reverse()
        for index, row in enumerate(rows):
            row.update(index=index, name="Renamed", gpu_uuid=row["gpu_uuid"].upper())
        other, original = self.tick()["host"]["gpu"]["devices"]
        self.assertEqual(first["device_key"], original["device_key"])
        self.assertEqual(second["device_key"], other["device_key"])

    def test_gpu_unknown_identity_allows_snapshot_but_no_key(self):
        item, = self.jobs.return_value["host"]["gpu"]["devices"]
        for invalid in (None, PRIVATE, True, "GPU-00000000-0000-0000-0000-000000000000",
                        "GPU-aaaa111-12222-3333-4444-555555555555", GPU_UUID + "\n"):
            with self.subTest(uuid=invalid):
                item.update(gpu_uuid=invalid, device_key="untrusted")
                frame = self.tick()
                device, = frame["host"]["gpu"]["devices"]
                self.assertIsNone(device["device_key"])
                self.assertEqual(device["memory_used_bytes"], 64)
                self.assertEqual(frame["sampling"]["status"], "partial")
                self.assertIn("Unidentified", " ".join(frame["sampling"]["warnings"]))

    def test_duplicate_gpu_behind_cap_invalidates_key_and_does_not_hide_others(self):
        rows = self.jobs.return_value["host"]["gpu"]["devices"]
        for i in range(1, dashboard.MAX_DEVICES + 2):
            rows.append({**rows[0], "index": i, "gpu_uuid": GPU_UUID[:-4] + f"{i:04x}"})
        rows.append({**rows[0], "index": 100, "gpu_uuid": GPU_UUID.upper()})
        frame = self.tick()
        devices = frame["host"]["gpu"]["devices"]
        self.assertEqual([d["index"] for d in devices], list(range(1, dashboard.MAX_DEVICES + 1)))
        self.assertEqual(len({d["device_key"] for d in devices}), dashboard.MAX_DEVICES)
        warnings = " ".join(frame["sampling"]["warnings"])
        self.assertIn("duplicate", warnings)
        self.assertIn("at most", warnings)
        self.assertEqual(frame["sampling"]["status"], "partial")

    def test_gpu_optional_gaps_are_distinct_from_device_failure(self):
        gpu = self.jobs.return_value["host"]["gpu"]
        item, = gpu["devices"]
        item.update(memory_utilization_percent=101, temperature_celsius=False,
                    power_draw_watts=float("nan"), power_limit_watts=float("inf"))
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "ok")
        device, = frame["host"]["gpu"]["devices"]
        for key in ("memory_utilization_percent", "temperature_celsius", "power_draw_watts", "power_limit_watts"):
            self.assertIsNone(device[key])
            for row in frame["sessions"] + frame["jobs"]:
                self.assertNotIn(key, row["metrics"])
        item.update(memory_utilization_percent=0, temperature_celsius=0, power_draw_watts=0,
                    power_limit_watts=125.75, memory_used_bytes=2048)
        partial = self.tick()
        self.assertEqual(partial["sampling"]["status"], "partial")
        device, = partial["host"]["gpu"]["devices"]
        self.assertIsNone(device["memory_used_bytes"])
        self.assertEqual(device["memory_utilization_percent"], 0)
        self.assertEqual(device["temperature_celsius"], 0)
        self.assertEqual(device["power_draw_watts"], 0)
        self.assertEqual(device["power_limit_watts"], 125.75)
        gpu.update(devices=None, reasons={"devices": PRIVATE})
        lost = self.tick()
        self.assertEqual(lost["sampling"]["status"], "partial")
        self.assertEqual(lost["host"]["gpu"]["devices"], [])
        self.assertIn("unavailable", " ".join(lost["sampling"]["warnings"]))

    def test_waiting_and_separate_scope_projections(self):
        initial = self.sampler.read()
        self.assertEqual(initial["schema"], "delta-resource/dashboard-v1")
        self.assertEqual(initial["sequence"], 0)
        self.assertIsNone(initial["timestamp_utc"])
        self.assertEqual(initial["sampling"], {
            "status": "waiting", "age_seconds": None, "warnings": [], "span_seconds": None,
            "idle_interval_seconds": 40, "idle_after_seconds": 10, "idle": False})
        self.assertEqual(initial["session_sampling"], {
            "status": "waiting", "sequence": 0, "age_seconds": None, "timestamp_utc": None,
            "interval_seconds": 6, "warnings": [], "consecutive_failures": 0, "retry_after_seconds": None,
            "metadata_status": "waiting", "metadata_sequence": 0, "metadata_age_seconds": None,
            "metadata_interval_seconds": 30})
        raw = self.observer.return_value
        raw["sessions"][0].update(env=PRIVATE, prompt=PRIVATE, preview=PRIVATE, argv=[PRIVATE])
        raw["sessions"][0]["members"][0]["private"] = PRIVATE
        raw["sessions"][0]["coverage"]["reasons"].append(PRIVATE)
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "ok")
        self.assertEqual(frame["events"], [])
        self.assertEqual(frame["host"]["cpu_percent_all_cores"], 40.5)
        self.assertEqual(frame["host"]["gpu"]["devices"][0]["utilization_percent"], 0)
        self.assertNotIn("processes", frame["host"]["gpu"])
        self.assertEqual(frame["aggregate"]["metrics"]["memory_bytes"], 4000)
        job, = frame["jobs"]
        self.assertEqual((job["id"], job["session_id"], job["control_mode"]), (JOB_ID, "alpha", "controlled"))
        self.assertEqual(job["limits_source"], "live_kernel")
        self.assertEqual(job["limits"], {"cpu_percent_one_core": 50, "memory_bytes": 67108864,
                                         "swap_bytes": 0, "tasks": 16})
        self.assertEqual(job["metrics"], {
            "cpu_percent_one_core": 12.5, "cpu_percent_machine": 3.125, "cpu_usage_seconds": 0.12,
            "memory_bytes": 1024, "memory_peak_bytes": 2048, "swap_bytes": 0,
            "tasks": 16, "processes": None, "oom_kills": 3, "throttled_periods": 11,
            "throttled_seconds": 0.07, "pids_limit_hits": None,
        })
        row, = frame["sessions"]
        self.assertEqual((row["id"], row["control_mode"]), ("orca:alpha", "observe_only"))
        self.assertNotIn("members", row)
        self.assertNotIn("root", row)
        self.assertNotIn("limits", row)
        self.assertEqual(row["metrics"]["cpu_percent_machine"], 6.25)
        self.assertEqual(row["metrics"]["cpu_percent_one_core"], 25)
        self.assertEqual(row["metrics"]["memory_bytes"], 1024)
        self.assertEqual(row["metrics"]["tasks"], 2)
        self.assertEqual(row["metrics"]["processes"], 1)
        self.assertIsNone(row["metrics"]["cpu_usage_seconds"])  # no invented lifetime total

    def test_frame_accounts_for_the_monitor_itself_with_real_numbers_only(self):
        self.assertIsNone(self.sampler.read()["monitor"])
        self.clock.monotonic.side_effect = None
        self.clock.monotonic.return_value = 10
        usage = self.tick()["monitor"]
        self.assertEqual(usage.keys(), {"tick_seconds", "cpu_seconds", "children_cpu_seconds", "rss_bytes"})
        self.assertEqual(usage["tick_seconds"], 0)
        self.assertGreater(usage["cpu_seconds"], 0)
        self.assertGreaterEqual(usage["children_cpu_seconds"], 0)
        self.assertGreater(usage["rss_bytes"], 2**20)
        # Counters are cumulative; a live child's reading is added when a source offers one.
        self.sampler._gpu_probe.live_cpu_seconds = lambda: 5.0
        self.clock.monotonic.return_value = 12
        later = self.tick()["monitor"]
        self.assertGreaterEqual(later["cpu_seconds"], usage["cpu_seconds"])
        self.assertGreaterEqual(later["children_cpu_seconds"], usage["children_cpu_seconds"] + 5.0)
        for bad in (-1, float("inf"), "7", None, mock.Mock()):
            with self.subTest(bad=bad):
                self.assertEqual(dashboard._accounting(bad, bad)["tick_seconds"], None)
                self.assertLess(dashboard._accounting(0.5, bad)["children_cpu_seconds"], 2**31)
        # A failed host probe cannot leave a counter for the next interval.
        self.sampler._cpu_window.ticks = (1,) * 8
        self.jobs.side_effect = OSError("private")
        self.sampler.sample()
        self.assertIsNone(self.sampler._cpu_window.ticks)

    def test_accepted_probes_once_with_bounded_private_baselines(self):
        self.observer.return_value["sessions"][0]["preview"] = PRIVATE
        self.tick()
        self.jobs.assert_called_once_with(Path("unused"), {}, include_gpu_processes=False,
                                          history_cache=self.sampler._history_cache, gpu_probe=mock.ANY,
                                          cpu_window=self.sampler._cpu_window)
        self.observer.assert_called_once_with(None, metadata=BUNDLE, roots=self.sampler._metadata.roots,
                                              states={})
        self.fetch.assert_called_once_with("/fixture/orca", optional=False, seconds=5.0, compile_cache=True,
                                           owner=self.sampler._metadata._owner)
        for _ in range(3):
            self.sampler.read()
        self.assertEqual(self.jobs.call_count, 1)
        self.clock.monotonic.return_value = 16
        self.tick()
        previous = self.jobs.call_args.args[1]
        self.assertEqual(set(previous), {JOB_ID, "aggregate"})
        self.assertEqual(previous[JOB_ID]["cpu_usage_usec"], 120000)
        self.assertNotIn("argv", previous[JOB_ID])
        observed = self.observer.call_args.args[0]
        self.assertEqual(observed["sessions"][0]["members"][0]["cpu_ticks"], 75)
        self.assertNotIn(PRIVATE, json.dumps(observed))

    def test_cached_warning_age_and_events_use_independent_source_sequence(self):
        source = self.observer.return_value
        source["warnings"] = [PRIVATE]
        first = self.tick()
        info = first["session_sampling"]
        self.assertEqual((info["sequence"], info["status"], info["age_seconds"]), (1, "partial", 0))
        self.assertEqual(info["timestamp_utc"], first["timestamp_utc"])
        self.assertTrue(info["warnings"])
        source["warnings"] = []
        source["sessions"][0]["instance_key"] = "d" * 64
        for i, when in enumerate((12, 14, 15.999), 2):
            self.clock.monotonic.return_value = when
            cached = self.tick()
            self.assertEqual(cached["sequence"], i)
            self.assertEqual(cached["sampling"]["age_seconds"], 0)
            self.assertEqual(cached["sampling"]["status"], "partial")
            self.assertEqual(cached["sessions"], first["sessions"])
            self.assertEqual(cached["session_sampling"], {**info, "age_seconds": when - 10,
                                                          "metadata_age_seconds": when - 10})
            self.assertEqual(cached["events"], [])
        self.observer.assert_called_once()
        self.clock.monotonic.return_value = 16
        current = self.tick()
        self.assertEqual(current["session_sampling"]["sequence"], 2)
        self.assertEqual(current["session_sampling"]["status"], "ok")
        self.assertEqual(current["session_sampling"]["warnings"], [])
        self.assertEqual(current["sampling"]["status"], "ok")
        self.assertEqual([e["kind"] for e in current["events"]], ["instance"])
        self.clock.monotonic.return_value = 18.25
        self.assertEqual(self.sampler.read()["session_sampling"]["age_seconds"], 2.25)
        self.assertEqual(self.tick()["events"], current["events"])
        self.assertEqual(self.jobs.call_count, 6)
        self.assertEqual(self.observer.call_count, 2)
        self.assertEqual(first["sessions"][0]["instance_key"], "a" * 64)
        self.assertEqual(first["session_sampling"]["age_seconds"], 0)

    def test_source_observation_time_and_frame_publish_together(self):
        first = self.tick()
        self.clock.monotonic.return_value = 16
        while_collecting = []

        def slow(previous, **kwargs):
            self.clock.monotonic.return_value = 17.25
            while_collecting.append(self.sampler.read())
            return observation(2)

        self.observer.side_effect = slow
        current = self.tick()
        old, = while_collecting
        self.assertEqual(old["session_sampling"], {**first["session_sampling"], "age_seconds": 7.25,
                                                   "metadata_age_seconds": 7.25})
        self.assertEqual(old["sequence"], 1)
        self.assertEqual(current["sequence"], 2)
        self.assertEqual(current["session_sampling"]["sequence"], 2)
        self.assertEqual(current["session_sampling"]["age_seconds"], 1.25)

    def test_effective_session_interval_and_delayed_tick_do_not_backfill(self):
        # Long enough metadata that the delayed tick still has a usable bundle.
        self.sampler = primed(dashboard.Sampler(Path("unused"), 9, session_interval=0.1, metadata_interval=100), self)
        for when, expected in ((10, 1), (18.9, 1), (19, 2), (150, 3), (152, 3), (159, 4)):
            self.clock.monotonic.return_value = when
            source = self.tick()["session_sampling"]
            self.assertEqual(source["interval_seconds"], 9)
            self.assertEqual(source["sequence"], expected)
            self.assertEqual(self.observer.call_count, expected)
        for bad in (0, -1, 0.09, float("nan"), float("inf"), True, None, 31536001):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dashboard.Sampler(Path("unused"), 2, session_interval=bad)

    def test_bad_identity_and_incomplete_metadata_cannot_become_a_rate_baseline(self):
        self.tick()
        for when, key in ((16, "boot_id"), (28, "metadata_complete")):
            bad = observation(1)
            if key == "boot_id":
                bad["boot_id"] = None
            else:
                bad["coverage"]["metadata_complete"] = False
            self.clock.monotonic.return_value = when
            self.observer.return_value = bad
            gap = self.tick()
            self.assertEqual(gap["session_sampling"]["status"], "unavailable")
            self.assertEqual(gap["sampling"]["status"], "partial")
            self.assertIsNone(gap["sessions"][0]["instance_key"])
            self.assertTrue(all(v is None for v in gap["sessions"][0]["metrics"].values()))
            self.assertIsNone(self.sampler._observed)
            self.assertEqual(gap["events"], [])
            self.observer.return_value = observation(0)
            self.clock.monotonic.return_value = when + 6
            recovered = self.tick()
            self.assertIsNone(self.observer.call_args.args[0])
            self.assertIsNone(recovered["sessions"][0]["metrics"]["cpu_percent_one_core"])
            self.assertEqual(recovered["events"], [])

    def test_bad_numbers_and_unknown_limits(self):
        source = self.jobs.return_value
        source["host"].update(logical_cpus=0, cpu_percent_all_cores=float("nan"),
                              memory_total_bytes=True, memory_available_bytes=-1)
        source["host"]["gpu"]["devices"][0].update(utilization_percent=101, name="Bearer " + PRIVATE)
        source["jobs"][0].update(name="API_TOKEN=" + PRIVATE)
        source["jobs"][0]["sample"].update(local_limits={"cpu_percent": "max"}, tasks_current=False,
                                           cpu_percent_one_core=float("inf"), memory_current_bytes=2**200)
        source["aggregate"]["available"] = False
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertIsNone(frame["aggregate"])
        self.assertIsNone(frame["host"]["gpu"]["devices"][0]["utilization_percent"])
        for key in ("logical_cpus", "cpu_percent_all_cores", "memory_total_bytes", "memory_available_bytes"):
            self.assertIsNone(frame["host"][key])
        job, = frame["jobs"]
        self.assertEqual(job["limits_source"], "unknown")
        self.assertTrue(all(n is None for n in job["limits"].values()))
        for key in ("cpu_percent_one_core", "cpu_percent_machine", "tasks", "memory_bytes"):
            self.assertIsNone(job["metrics"][key])

    def test_credential_like_identifiers_and_labels_are_withheld(self):
        item = self.jobs.return_value["jobs"][0]
        item["name"] = "task-review"
        item["session"]["session_id"] = "sk-" + PRIVATE
        source = self.observer.return_value["sessions"][0]
        source.update(orca_session_id="ghp_" + PRIVATE, session_key="orca:ghp_" + PRIVATE)
        frame = self.tick()
        self.assertEqual(frame["jobs"][0]["name"], "task-review")
        self.assertIsNone(frame["jobs"][0]["session_id"])
        self.assertEqual(frame["sessions"], [])
        self.assertEqual(frame["sampling"]["status"], "partial")

    def test_partial_session_census_and_baseline(self):
        source = observation(0)
        self.observer.return_value = source
        source["coverage"].update(partial=True, census_complete=False)
        source["warnings"] = [PRIVATE]
        first = self.tick()
        self.assertEqual(first["sampling"]["status"], "partial")
        self.assertIn("census", " ".join(first["sampling"]["warnings"]))
        session, = first["sessions"]
        self.assertIsNone(session["metrics"]["cpu_percent_one_core"])
        self.assertEqual(session["metrics"]["memory_bytes"], 1024)
        self.assertIn("second CPU sample", " ".join(session["coverage"]))
        source["coverage"]["metadata_complete"] = False
        self.clock.monotonic.return_value = 16
        missing, = self.tick()["sessions"]
        self.assertEqual(missing["mapping_status"], "unavailable")
        self.assertFalse(any(missing["metrics"].values()))
        self.assertIsNone(missing["instance_key"])

    def test_session_rows_carry_reason_codes_from_the_fixed_set_only(self):
        source = self.observer.return_value
        source["sessions"][0]["coverage"]["reasons"] += ["metadata_stale", PRIVATE, "cpu_baseline", "metadata_stale"]
        row, = self.tick()["sessions"]
        self.assertIn("metadata_stale", row["reasons"])
        self.assertIn(dashboard._REASONS["metadata_stale"], row["coverage"])
        self.assertEqual(row["reasons"], [code for code in dashboard._REASONS if code in row["reasons"]])
        self.assertEqual(len(row["reasons"]), len(set(row["reasons"])))
        self.assertNotIn(PRIVATE, json.dumps(row))

    def test_unmapped_duplicate_and_truncated_sessions(self):
        source = self.observer.return_value
        source["coverage"].update(partial=True, truncated=True)
        source["sessions"][0].update(mapping_status="ambiguous", mapping_source="orca_metadata")
        row, = self.tick()["sessions"]
        self.assertIsNone(row["metrics"]["tasks"])
        source["sessions"] *= 2
        self.clock.monotonic.return_value = 16
        frame = self.tick()
        self.assertEqual(frame["sessions"], [])
        self.assertIn("truncated", " ".join(frame["sampling"]["warnings"]))

    def test_receipt_preserves_only_historical_counters_and_kernel_peak(self):
        item = completed()
        self.jobs.return_value["jobs"] = [item]
        row, = self.tick()["jobs"]
        self.assertEqual(row["limits_source"], "verified_receipt")
        self.assertEqual(row["limits"]["tasks"], 16)
        self.assertEqual(row["outcome"], "timeout")
        self.assertEqual(row["metrics"]["cpu_usage_seconds"], 1.25)
        self.assertEqual(row["metrics"]["memory_peak_bytes"], 5678)
        self.assertEqual(row["metrics"]["throttled_seconds"], 0.008)
        for key in ("memory_bytes", "swap_bytes", "cpu_percent_one_core", "cpu_percent_machine", "tasks"):
            self.assertIsNone(row["metrics"][key])
        del item["receipt"]["verified_limits"]
        missing, = self.tick()["jobs"]
        self.assertEqual(missing["outcome"], "timeout")
        self.assertEqual(missing["limits_source"], "unknown")
        self.assertIsNone(missing["limits"]["memory_bytes"])

    def test_suppress_unverified_live_and_historical_readings(self):
        for fault in ("inconsistent", "conflict", "invocation", "stale", "cgroup"):
            with self.subTest(fault=fault):
                item = controlled()["jobs"][0] if fault in ("stale", "cgroup") else completed()
                if fault == "inconsistent":
                    item.update(record_consistent=False, record_issues=[PRIVATE])
                elif fault == "conflict":
                    item["receipt"]["verified_limits"]["cgroup_files"]["pids.max"] = "17"
                elif fault == "invocation":
                    item["receipt"]["invocation_id"] = "d" * 32
                elif fault == "stale":
                    item["status"] = "stale"
                else:
                    item["sample"]["cgroup_id"] = "25:999"
                self.jobs.return_value["jobs"] = [item]
                frame = self.tick()
                row, = frame["jobs"]
                self.assertEqual(frame["sampling"]["status"], "partial")
                self.assertIsNone(row["outcome"])
                self.assertTrue(all(n is None for n in row["metrics"].values()))
                self.assertEqual(row["limits_source"], "unknown")
                if fault in ("inconsistent", "conflict"):
                    self.assertFalse(row["record_consistent"])

    def assert_withheld(self, row):
        self.assertIs(row["record_consistent"], False)
        self.assertEqual(row["status"], "inconsistent")
        self.assertIsNone(row["outcome"])
        self.assertIsNone(row["session_id"])
        self.assertEqual(row["limits_source"], "unknown")
        self.assertTrue(all(n is None for n in row["metrics"].values()))
        self.assertTrue(all(n is None for n in row["limits"].values()))
        self.assertIn("withheld", " ".join(row["coverage"]))

    def test_store_conflicts_suppress_both_completed_jobs(self):
        for reason in ("conflicting_invocation", "conflicting_cgroup_scope", "uncertain_scope_reuse"):
            with self.subTest(reason=reason):
                first, second = receipt_pair(separate_invocations=reason != "conflicting_invocation")
                if reason == "uncertain_scope_reuse":
                    del second["receipt"]["started_at"]
                self.jobs.return_value["jobs"] = [first, second]
                frame = self.tick()
                self.assertEqual(frame["sampling"]["status"], "partial")
                self.assertEqual(len(frame["jobs"]), 2)
                for row in frame["jobs"]:
                    self.assert_withheld(row)

    def test_conflicting_sibling_outside_display_cap_still_invalidates_visible_job(self):
        for separate in (False, True):
            with self.subTest(separate_invocations=separate):
                visible, hidden = receipt_pair(separate_invocations=separate)
                hidden["session"]["session_id"] = "another-session"
                fillers = [{"job_id": f"{i:032x}", "status": "stale", "record_consistent": True}
                           for i in range(dashboard.MAX_JOBS - 1)]
                self.jobs.return_value["jobs"] = [hidden, *fillers, visible]
                frame = self.tick()
                self.assertEqual(len(frame["jobs"]), dashboard.MAX_JOBS)
                self.assertNotIn(hidden["job_id"], {r["id"] for r in frame["jobs"]})
                self.assertEqual(frame["jobs"][0]["id"], visible["job_id"])
                self.assert_withheld(frame["jobs"][0])

    def test_unassigned_legacy_sibling_checked_before_job_id_filter(self):
        visible, hidden = receipt_pair()
        hidden.pop("session")
        hidden["job_id"] = hidden["receipt"]["job_id"] = "legacy"
        self.jobs.return_value["jobs"] = [hidden, visible]
        row, = self.tick()["jobs"]
        self.assert_withheld(row)

    def test_adjacent_service_reuse_and_duplicate_preserve_correctly_named_claim(self):
        first, second = receipt_pair(separate_invocations=True)
        second["receipt"].update(started_at=first["receipt"]["finished_at"],
                                 finished_at="2026-12-20T08:00:10Z")
        copy = deepcopy(first)
        copy["job_id"] = copy["receipt"]["job_id"] = "f" * 32
        self.jobs.return_value["jobs"] = [copy, second, first]
        original, adjacent, duplicate = self.tick()["jobs"]
        self.assertEqual(original["outcome"], "timeout")
        self.assertIs(original["record_consistent"], True)
        self.assertEqual(original["limits_source"], "verified_receipt")
        self.assertEqual(original["metrics"]["cpu_usage_seconds"], 1.25)
        self.assertIn("Duplicate", " ".join(original["coverage"]))
        # Both other records claim a service generated for the original ID.
        self.assert_withheld(adjacent)
        self.assert_withheld(duplicate)

    def test_completed_claim_must_match_generated_service_and_invocation_ids(self):
        other = backend.unit_name("e" * 32)
        for changes in ({"unit": other, "cgroup_path": f"{backend.SLICE_PATH}/{other}"},
                        {"cgroup_path": f"/other.slice/{UNIT}"},
                        {"invocation_id": "not-an-invocation"}, {"invocation_id": "f" * 31},
                        {"aggregate_invocation_id": "bad-slice-id"}):
            with self.subTest(changes=changes):
                item = completed()
                for record in (item, item["unit_started"], item["receipt"]):
                    record.update(changes)
                self.jobs.return_value["jobs"] = [item]
                frame = self.tick()
                self.assertEqual(frame["sampling"]["status"], "partial")
                row, = frame["jobs"]
                self.assert_withheld(row)

    def test_launch_failure_without_invocation_retains_outcome_only(self):
        item = completed()
        item.pop("unit_started")
        item.update(receipt={"job_id": JOB_ID, "outcome": "launch_failed"},
                    status="launch_failed", outcome="launch_failed")
        self.jobs.return_value["jobs"] = [item]
        row, = self.tick()["jobs"]
        self.assertEqual(row["outcome"], "launch_failed")
        self.assertIs(row["record_consistent"], True)
        self.assertEqual(row["limits_source"], "unknown")
        self.assertTrue(all(n is None for n in row["metrics"].values()))

    def test_reconciliation_error_withholds_history_and_preserves_live_probe(self):
        item = completed()
        self.jobs.return_value["jobs"] = [item]
        with mock.patch.object(dashboard.session_records, "_deduplicate", side_effect=ValueError(PRIVATE)):
            frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["aggregate"]["metrics"]["tasks"], 16)
        row, = frame["jobs"]
        self.assertIsNone(row["record_consistent"])
        self.assertEqual(row["status"], "unverified")
        self.assertIsNone(row["outcome"])
        self.assertEqual(row["limits_source"], "unknown")
        self.assertTrue(all(n is None for n in row["metrics"].values()))

    def test_live_priority_and_history_cap(self):
        rows = self.jobs.return_value["jobs"]
        for i in range(dashboard.MAX_JOBS + 1):
            rows.append({"job_id": f"{i:032x}", "record_consistent": False})
        frame = self.tick()
        self.assertEqual(len(frame["jobs"]), dashboard.MAX_JOBS)
        self.assertEqual(frame["jobs"][0]["id"], JOB_ID)
        self.assertEqual(frame["jobs"][1]["id"], f"{dashboard.MAX_JOBS:032x}")
        self.assertIn("live first", " ".join(frame["sampling"]["warnings"]))
        self.assertEqual(list(self.sampler._jobs), ["aggregate", JOB_ID])

    def test_event_deltas_identity_reset_and_rollover(self):
        self.sampler._events = dashboard.deque(maxlen=3)
        self.sampler._alerts = None  # An alert is an event too; test_alerts.py has those.
        with mock.patch.object(dashboard, "MAX_EVENTS", 3):
            self.assertEqual(self.tick()["events"], [])
            self.jobs.return_value = controlled(2)
            self.jobs.return_value["jobs"][0]["sample"]["memory_events"]["oom_kill"] = 5
            self.jobs.return_value["aggregate"]["cgroup_id"] = "25:112"
            events = self.tick()["events"]
            self.assertEqual([e["kind"] for e in events], ["throttled_periods", "oom_kills"])
            self.assertTrue(all(e["scope_id"] == JOB_ID for e in events))
            self.assertIn("+2", events[1]["message"])
            self.assertEqual(self.tick()["events"], events)  # identical clock
            self.jobs.return_value = controlled(3)
            self.jobs.return_value["jobs"][0]["sample"]["cpu_stat"]["nr_throttled"] = 0
            self.assertEqual(self.tick()["events"], events)  # counter reset
            self.jobs.return_value = controlled(4)
            self.jobs.return_value["jobs"] = [completed()]
            frame = self.tick()
            self.assertEqual(len(frame["events"]), 3)
            self.assertEqual(len({e["id"] for e in frame["events"]}), 3)
            self.assertIn("timeout", frame["events"][1]["message"])
            self.assertEqual(frame["events"][2]["scope_id"], "aggregate")
            self.assertIn("latest 3", " ".join(frame["sampling"]["warnings"]))

    def test_stall_start_and_collection_time_are_visible_without_refresh(self):
        self.clock.monotonic.return_value = 16
        self.assertEqual(self.sampler.read()["sampling"]["status"], "error")

        def slow(*args, **kwargs):
            self.clock.monotonic.return_value = 19
            return controlled()

        self.jobs.side_effect = slow
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["sampling"]["age_seconds"], 3)
        self.assertIn("interval", " ".join(frame["sampling"]["warnings"]))
        self.clock.monotonic.return_value = 22
        stale = self.sampler.read()
        self.assertEqual(stale["sampling"]["age_seconds"], 6)
        self.assertEqual(stale["sampling"]["status"], "error")
        self.assertEqual(stale["sequence"], frame["sequence"])

    def test_independent_failure_error_and_recovery(self):
        self.jobs.side_effect = OSError(PRIVATE)
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "partial")
        self.assertEqual(frame["jobs"], [])
        self.assertEqual(len(frame["sessions"]), 1)
        self.observer.side_effect = RuntimeError(PRIVATE)
        self.clock.monotonic.return_value = 12
        cached = self.tick()
        self.assertEqual(cached["sampling"]["status"], "error")
        self.assertEqual(cached["sequence"], frame["sequence"])
        self.assertEqual(cached["sessions"], frame["sessions"])
        self.assertEqual(cached["session_sampling"]["sequence"], 1)
        self.assertEqual(cached["session_sampling"]["age_seconds"], 2)
        self.observer.assert_called_once()
        self.clock.monotonic.return_value = 16
        error = self.tick()
        self.assertEqual(error["sampling"]["status"], "error")
        self.assertEqual(error["sampling"]["age_seconds"], 6)
        self.assertEqual(error["sequence"], frame["sequence"])
        self.assertEqual(error["timestamp_utc"], frame["timestamp_utc"])
        self.assertEqual(error["sessions"], [])
        failed = error["session_sampling"]
        self.assertEqual((failed["sequence"], failed["status"], failed["age_seconds"]), (2, "error", 0))
        self.assertTrue(failed["warnings"])
        self.assertIsNone(self.sampler._observed)
        self.jobs.side_effect = None
        self.clock.monotonic.return_value = 18
        partial = self.tick()
        self.assertEqual(partial["sampling"]["status"], "partial")
        self.assertEqual(partial["sessions"], [])
        self.assertEqual(partial["session_sampling"], {**failed, "age_seconds": 2, "retry_after_seconds": 4,
                                                       "metadata_age_seconds": 8})
        self.assertEqual(partial["events"], [])
        self.assertEqual(self.jobs.call_args.args[1], {})
        self.observer.side_effect = None
        self.clock.monotonic.return_value = 22
        recovered = self.tick()
        self.assertEqual(recovered["sampling"]["status"], "ok")
        self.assertEqual(recovered["session_sampling"]["sequence"], 3)
        self.assertEqual(recovered["events"], [])
        self.assertIsNone(self.observer.call_args.args[0])

    def test_orca_metadata_failure_without_host_does_not_publish_empty_success(self):
        self.jobs.side_effect = OSError(PRIVATE)
        self.observer.return_value.update(sessions=[], warnings=[PRIVATE])
        self.observer.return_value["coverage"].update(partial=True, metadata_complete=False)
        frame = self.tick()
        self.assertEqual(frame["sampling"]["status"], "error")
        self.assertIsNone(frame["sampling"]["age_seconds"])
        self.assertEqual(frame["sequence"], 0)
        self.assertEqual(frame["session_sampling"]["status"], "unavailable")
        self.assertEqual(frame["session_sampling"]["sequence"], 1)
        self.assertIsNotNone(frame["session_sampling"]["timestamp_utc"])
        self.assertEqual(frame["session_sampling"]["age_seconds"], 0)


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sampler = dashboard.Sampler(Path("unused"), 2)
        cls.server = dashboard.DashboardServer(cls.sampler, 0)
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = threading.Thread(target=cls.server.serve_forever, args=(0.02,))
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = urlsplit(cls.server.url)
        cls.auth = {"Authorization": "Bearer " + cls.url.fragment.removeprefix("token=")}

    def request(self, target="/api/snapshot", *, headers=None, method="GET", status=200):
        with contextlib.closing(HTTPConnection(self.url.hostname, self.url.port, timeout=2)) as conn:
            conn.request(method, target, headers=headers or {})
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, status)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
            self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
            self.assertNotIn(PRIVATE.encode(), body)
            self.assertNotIn(self.url.fragment.removeprefix("token=").encode(), body)
            if status != 200 and method != "HEAD":
                self.assertLess(len(body), 128)
                self.assertEqual(set(json.loads(body)), {"error"})
            return body

    def raw(self, wire):
        with socket.create_connection(self.server.server_address, timeout=2) as conn:
            conn.sendall(wire)
            return conn.recv(1024).split(b"\r\n", 1)[0]

    def test_exact_static_allowlist_and_packaging(self):
        root = Path(__file__).resolve().parents[1]
        project = tomllib.loads((root / "pyproject.toml").read_text())
        files = project["tool"]["setuptools"]["package-data"]["wsl_resource"]
        self.assertCountEqual(files, ["static/index.html", "static/app.js", "static/style.css"])
        for target, (name, mime) in dashboard._STATIC.items():
            self.assertEqual(self.request(target), (root / "wsl_resource/static" / name).read_bytes())
        for target in ("/index.html", "/../cli.py", "/%2E%2E/cli.py", "/style.css?v=1",
                       f"http://{self.url.netloc}/app.js", "/api/snapshot/", "/static/app.js", "/api/stop"):
            with self.subTest(target=target):
                self.request(target, headers=self.auth, status=404)
        line = self.raw(f"GET //app.js HTTP/1.1\r\nHost: {self.url.netloc}\r\n\r\n".encode())
        self.assertIn(b" 400 ", line)

    def test_loopback_fragment_only_and_cached_api(self):
        self.assertEqual(self.server.server_address, ("127.0.0.1", self.url.port))
        self.assertEqual((self.url.path, self.url.query), ("/", ""))
        self.assertRegex(self.url.fragment, r"^token=[A-Za-z0-9_-]{43}$")
        with dashboard.DashboardServer(self.sampler, 0) as second:
            self.assertNotEqual(self.url.fragment, urlsplit(second.url).fragment)
        with mock.patch.object(cli, "snapshot") as jobs, mock.patch.object(session_monitor, "probe_sessions") as obs:
            response = json.loads(self.request(headers=self.auth))
            self.assertEqual(response["sampling"]["status"], "waiting")
            self.assertEqual(json.loads(self.request(headers=self.auth)), response)
            jobs.assert_not_called()
            obs.assert_not_called()

    def test_auth_required_without_query_or_log_disclosure(self):
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            self.request(status=401)
            self.request(headers={"Authorization": "Bearer " + PRIVATE}, status=401)
            self.request(headers={"Authorization": "Basic " + PRIVATE}, status=401)
            self.request("/api/snapshot?token=" + PRIVATE, status=404)
            self.request("/?" + PRIVATE, status=404)
            duplicate = ("GET /api/snapshot HTTP/1.1\r\nHost: " + self.url.netloc +
                         f"\r\nAuthorization: {self.auth['Authorization']}\r\nAuthorization: {PRIVATE}\r\n\r\n")
            self.assertIn(b" 401 ", self.raw(duplicate.encode()))
        self.assertEqual(logs.getvalue(), "")

    def test_host_and_origin_must_be_unique_and_match(self):
        for headers in ({"Host": "127.0.0.1:0"}, {"Host": "localhost.invalid"},
                        {"Origin": "null"}, {"Origin": "https://" + self.url.netloc},
                        {"Origin": f"http://localhost:{self.url.port}"}, {"Origin": "http://example.org"}):
            self.request(headers={**self.auth, **headers}, status=403)
            self.request("/", headers=headers, status=403)
        for host in (self.url.netloc, f"localhost:{self.url.port}"):
            self.request(headers={**self.auth, "Host": host, "Origin": f"http://{host}"})
        for fields in ("", f"Host: {self.url.netloc}\r\n" * 2,
                       f"Host: {self.url.netloc}\r\n" + f"Origin: http://{self.url.netloc}\r\n" * 2):
            self.assertIn(b" 403 ", self.raw(f"GET / HTTP/1.1\r\n{fields}\r\n".encode()))

    def test_reject_methods_entities_and_excess_headers(self):
        for method in ("POST", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE", "CONNECT", "WHATEVER"):
            self.request(headers=self.auth, method=method, status=405)
        for headers in ({"Transfer-Encoding": "chunked"}, {"Content-Length": "1"}, {"Expect": "100-continue"}):
            self.request(headers={**self.auth, **headers}, status=400)
        block = b"GET / HTTP/1.1\r\nX-Fill: ".ljust(dashboard._MAX_REQUEST, b"x")
        self.assertIn(b" 431 ", self.raw(block))

    def test_failed_serialization_never_returns_a_traceback(self):
        with mock.patch.object(self.sampler, "read", side_effect=ValueError(PRIVATE)):
            self.request(headers=self.auth, status=500)


class DashboardCLI(unittest.TestCase):
    def test_defaults_explicit_options_and_validation(self):
        with mock.patch.object(dashboard, "serve") as serve, mock.patch.object(
                cli.records, "default_state_dir", return_value=Path("unused")):
            self.assertEqual(cli.main(["dashboard"]), 0)
            serve.assert_called_once_with(Path("unused"), port=8765, interval=2, session_interval=6, orca_cli=None,
                                          discovery="auto", process_scope="user", agent_rules=None,
                                          metadata_interval=30, session_sources=None, session_labels=(),
                                          claude_config_dir=None, codex_home=None, idle_interval=40,
                                          alert_rules=alerts.DEFAULTS)
            self.assertEqual(cli.main(["dashboard", "--port", "0", "--interval", "0.5",
                                       "--session-interval", "3.25", "--orca-cli", "./fixture",
                                       "--session-metadata-interval", "45", "--idle-interval", "50"]), 0)
            serve.assert_called_with(Path("unused"), port=0, interval=.5, session_interval=3.25, orca_cli="./fixture",
                                     discovery="auto", process_scope="user", agent_rules=None,
                                     metadata_interval=45, session_sources=None, session_labels=(),
                                     claude_config_dir=None, codex_home=None, idle_interval=50,
                                     alert_rules=alerts.DEFAULTS)
            for option, value in (("--port", "-1"), ("--port", "65536"), ("--port", "1.2"),
                                  ("--interval", "0"), ("--interval", "NaN"), ("--interval", "inf"),
                                  ("--session-interval", "-1"), ("--session-interval", "0.09"),
                                  ("--session-interval", "0"), ("--session-interval", "NaN"),
                                  ("--session-interval", "inf"), ("--session-interval", "31536001"),
                                  ("--session-metadata-interval", "0"), ("--session-metadata-interval", "NaN"),
                                  ("--host", "0.0.0.0"), ("--orca-cli", "orca"), ("--record", "1")):
                with self.subTest(option=option, value=value), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        cli.main(["dashboard", option, value])
                    self.assertEqual(error.exception.code, 2)
            self.assertEqual(serve.call_count, 2)

    def test_printed_url_serves_fixture_and_interrupt_closes_listener(self):
        output = io.StringIO()
        seen = []

        def probe(state_dir, previous, *, include_gpu_processes, history_cache, gpu_probe, cpu_window):
            self.assertFalse(include_gpu_processes)
            self.assertIsInstance(cpu_window, cli.monitor.CpuWindow)
            self.assertIsInstance(history_cache, cli.records.HistoryCache)
            self.assertTrue(callable(gpu_probe))
            # An HTTP request must finish even while the single sampler is
            # inside a probe. A second turn sees the published first result.
            if jobs.call_count > 2:
                raise KeyboardInterrupt
            url = urlsplit(output.getvalue().partition("Open ")[2].split()[0])
            with contextlib.closing(HTTPConnection(url.hostname, url.port, timeout=2)) as conn:
                conn.request("GET", "/api/snapshot",
                             headers={"Authorization": "Bearer " + url.fragment.removeprefix("token=")})
                seen.append(json.loads(conn.getresponse().read()))
            if not previous:
                return controlled()
            raise KeyboardInterrupt

        fetch = fake_metadata(self)
        with (contextlib.redirect_stdout(output),
              mock.patch.object(cli, "snapshot", side_effect=probe) as jobs,
              mock.patch.object(session_monitor, "probe_sessions", return_value=observation(1)) as obs,
              mock.patch.object(dashboard.session_records, "append_observation") as write,
              mock.patch.object(cli.runner, "stop") as stop):
            self.assertEqual(cli.main(["dashboard", "--port", "0", "--interval", "0.1",
                                       "--discovery", "orca"]), 130)
            self.assertEqual(jobs.call_count, 2)
            waiting, frame = seen
            self.assertEqual(waiting["sampling"]["status"], "waiting")
            self.assertEqual(frame["sequence"], 1)
            self.assertIn(frame["sampling"]["status"], ("ok", "partial"))
            self.assertNotIn(PRIVATE, json.dumps(frame))
            # The first tick only starts the metadata worker. It never waits for it.
            self.assertLessEqual(obs.call_count, 1)
            self.assertLessEqual(fetch.call_count, 1)
            write.assert_not_called()
            stop.assert_not_called()
        url = urlsplit(output.getvalue().partition("Open ")[2].split()[0])
        self.assertFalse(any(t.name == "dashboard-http" for t in threading.enumerate()))
        with self.assertRaises(OSError):
            socket.create_connection((url.hostname, url.port), timeout=1).close()
