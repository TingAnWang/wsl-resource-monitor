"""Dashboard retry tests using fake time, synthetic procfs and private temporary records."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, patch

from delta_resource import dashboard, monitor, process_monitor, records, sampling, session_cache, session_monitor

if __package__:
    from . import test_monitor as host_fixture
    from .test_dashboard import GPU_UUID, PRIVATE, completed, controlled
    from .test_process_dashboard import empty_view, process_frame
    from .test_session_cli import BUNDLE, fake_metadata, observation, primed, settle
else:
    import test_monitor as host_fixture
    from test_dashboard import GPU_UUID, PRIVATE, completed, controlled
    from test_process_dashboard import empty_view, process_frame
    from test_session_cli import BUNDLE, fake_metadata, observation, primed, settle


def oneshot(source, clock, project, interval):
    return sampling.GpuProbe(source, clock, project)


class Schedule(unittest.TestCase):
    def test_delay_growth_cap_and_reset_for_short_and_long_intervals(self):
        for interval, delays in ((2, [2, 4, 8, 16, 32, 60, 60]), (6, [6, 12, 24, 48, 60, 60]),
                                 (90, [90, 90]), (0.1, [0.1 * 2**n for n in range(10)] + [60])):
            source = sampling.Source(interval)
            for index, delay in enumerate(delays, 1):
                source = source.finish(0, "fixture", 0, "error", [])
                self.assertEqual((source.sequence, source.failures, source.retry_at), (index, index, delay))
                self.assertFalse(source.due(delay / 2))
                self.assertTrue(source.due(delay))
            saturated = replace(source, failures=2**31 - 1).finish(0, "fixture", 0, "unavailable", [])
            self.assertEqual(saturated.failures, 2**31 - 1)
            self.assertEqual(saturated.retry_at, max(60, interval))
            for status in ("ok", "partial"):
                recovered = saturated.finish(100, "fixture", 100, status, [])
                self.assertIsNone(recovered.retry_at)
                self.assertEqual(recovered.failures, 0)
                self.assertTrue(recovered.due(100 + interval))

    def test_overrun_has_no_immediate_retry_and_no_catch_up_burst(self):
        source = sampling.Source(2).finish(10, "fixture", 13, "error", [])
        self.assertEqual(source.report(13)["age_seconds"], 3)
        self.assertEqual(source.report(13)["retry_after_seconds"], 2)
        self.assertFalse(source.due(14))
        self.assertTrue(source.due(15))
        self.assertEqual(source.report(900)["retry_after_seconds"], 0)
        disabled = sampling.Source(2, "disabled")
        self.assertFalse(disabled.due(900))
        skip = sampling.GpuProbe(disabled, lambda: 900, dashboard._gpu_devices)
        with patch.object(monitor, "_gpu") as driver:
            skip(include_gpu_processes=False)
            driver.assert_not_called()
        self.assertEqual(skip.source, disabled)


class DashboardFixture(host_fixture.Fixture):
    """Run the real sampler, CLI snapshot, host hook, device projection and cache integration."""

    def setUp(self):
        super().setUp()
        self.state = self.root.parent / "private"
        self.clock = self.enterContext(patch.object(dashboard, "time"))
        self.clock.monotonic.return_value = 0
        # The metadata cache's suspend-aware clock follows the mocked monotonic clock.
        self.enterContext(patch.object(session_cache, "clock", lambda: self.clock.monotonic.return_value))
        self.enterContext(patch.object(monitor.time, "sleep"))
        self.cpu = self.enterContext(patch.object(monitor, "_host_cpu_percent", return_value=25.0))
        self.enterContext(patch.object(records, "_boot_id", return_value="fixture"))
        self.listed = self.enterContext(patch.object(records, "list_runs", wraps=records.list_runs))
        self.host = self.enterContext(patch.object(monitor, "probe_host", wraps=monitor.probe_host))
        self.real_gpu = monitor._gpu
        self.gpu = self.enterContext(patch.object(monitor, "_gpu", return_value=controlled()["host"]["gpu"]))
        self.orca = self.enterContext(patch.object(session_monitor, "probe_sessions", return_value=observation(1)))
        self.fetch = fake_metadata(self)
        self.census = self.enterContext(patch.object(process_monitor, "Census")).return_value
        self.processes = self.census.observe
        self.processes.return_value = process_frame()
        self.census.recognised.return_value = False  # no agent process: no local session row
        self.census.outline.return_value = empty_view()
        self.enterContext(patch.object(process_monitor, "load_rules", return_value=()))
        # These cases cover the one-shot fallback. test_gpu_stream.py covers the stream.
        self.enterContext(patch.object(dashboard, "GpuStream", oneshot))
        self.sampler = self.new_sampler()

    def new_sampler(self, mode="auto"):
        # These cases cover the Orca source's own schedule: without a local session source,
        # session_sampling is that source, as in 0.8.0. test_session_dashboard.py covers the merge.
        sources = None if mode == "process" else "orca"
        return primed(dashboard.Sampler(self.state, 2, discovery=mode, session_sources=sources), self)

    def tick(self, now):
        self.clock.monotonic.return_value = now
        settle(self.sampler)
        self.sampler.sample()
        result = self.sampler.read()
        self.assertNotIn(PRIVATE, json.dumps(result, allow_nan=False))
        return result


class AsyncDashboard(DashboardFixture):
    """Drive a real single worker with explicitly gated fake subprocesses."""

    def setUp(self):
        super().setUp()
        self.gpu.side_effect = self.real_gpu
        self.which.return_value = "/fixture/nvidia-smi"
        self.worker = self.sampler._gpu_probe

    def blocked_child(self, output=host_fixture._DEVICE):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        child = Mock(returncode=0)

        def communicate(*, timeout):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("fixture barrier exceeded")
            if output is None:
                raise subprocess.TimeoutExpired(PRIVATE, timeout)
            return output, None

        child.communicate.side_effect = communicate
        return child, entered, release

    def finish_at(self, when, release):
        self.clock.monotonic.return_value = when
        release.set()
        self.wait_for_gpu(self.sampler)

    def test_late_result_keeps_its_own_time_and_rows_across_healthy_and_failed_base_ticks(self):
        first, entered, release = self.blocked_child()
        second, entered_again, release_again = self.blocked_child(host_fixture._DEVICE.replace(b"34\n", b"0\n"))
        third = host_fixture.GpuTests.child(host_fixture._DEVICE.replace(b"34\n", b"72\n"))
        self.popen.side_effect = [first, second, third]
        dates = self.enterContext(patch.object(sampling, "datetime"))
        dates.now.side_effect = lambda zone: datetime.fromtimestamp(1700000000 + self.clock.monotonic(), zone)
        waiting = self.sampler.read()["gpu_sampling"]
        self.assertFalse(waiting["in_flight"])
        self.assertEqual(waiting["probe_timeout_seconds"], 5.0)
        pending = self.tick(0)
        self.assertTrue(entered.wait(1))
        thread = self.worker._thread
        self.assertTrue(thread.is_alive())
        self.assertEqual(pending["gpu_sampling"], {**waiting, "in_flight": True})
        self.assertEqual(pending["gpu_sampling"]["status"], "waiting")
        self.assertIsNone(pending["gpu_sampling"]["timestamp_utc"])
        self.assertIsNone(pending["gpu_sampling"]["age_seconds"])
        self.assertEqual(pending["host"]["gpu"]["devices"], [])
        self.assertGreater(first.communicate.call_args.kwargs["timeout"], 2.805)
        during = self.tick(2)
        self.assertEqual(during["gpu_sampling"], pending["gpu_sampling"])
        self.assertEqual(during["sequence"], 2)
        self.assertEqual(during["host"]["cpu_percent_all_cores"], 25)
        self.assertEqual(len(during["processes"]), 1)
        self.assertEqual((self.host.call_count, self.listed.call_count, self.processes.call_count), (2, 2, 2))
        self.popen.assert_called_once()

        self.finish_at(2.805, release)
        # HTTP reads cannot drain the handoff slot, trigger retries or relabel old frames.
        for _ in range(3):
            self.assertEqual(self.sampler.read()["gpu_sampling"], pending["gpu_sampling"])
        first_public = self.tick(4)
        self.assertTrue(entered_again.wait(1))
        source = first_public["gpu_sampling"]
        self.assertEqual(source["sequence"], 1)
        self.assertEqual(source["timestamp_utc"], datetime.fromtimestamp(1700000000, UTC).isoformat(timespec="milliseconds"))
        self.assertEqual(source["age_seconds"], 4)
        self.assertTrue(source["in_flight"])
        self.assertEqual(first_public["host"]["gpu"]["devices"][0]["utilization_percent"], 34)
        retained = self.tick(6)
        self.assertEqual(retained["gpu_sampling"], {**source, "age_seconds": 6})
        self.assertEqual(retained["host"]["gpu"], first_public["host"]["gpu"])
        self.assertEqual(retained["session_sampling"]["sequence"], 2)
        self.assertEqual(self.popen.call_count, 2)
        self.listed.side_effect = self.processes.side_effect = OSError(PRIVATE)
        held = self.tick(8)
        self.assertEqual(held["sequence"], retained["sequence"])
        self.assertEqual(held["sampling"]["status"], "error")
        self.assertEqual(held["host"]["gpu"], first_public["host"]["gpu"])
        self.finish_at(8.1, release_again)
        # Force a third answer to arrive during the tick that publishes the second.
        self.cpu.side_effect = lambda *readings: self.wait_for_gpu(self.sampler) or 25.0
        later = self.tick(10)
        self.assertEqual(later["sequence"], held["sequence"] + 1)
        self.assertEqual(later["gpu_sampling"]["sequence"], 2)
        self.assertEqual(later["gpu_sampling"]["age_seconds"], 6)
        self.assertEqual(later["host"]["gpu"]["devices"][0]["utilization_percent"], 0)
        # No callback on this tick. A ready result must still be consumed.
        self.host.side_effect = OSError(PRIVATE)
        last = self.tick(12)
        self.assertEqual(last["gpu_sampling"]["sequence"], 3)
        self.assertEqual(last["gpu_sampling"]["age_seconds"], 2)
        self.assertFalse(last["gpu_sampling"]["in_flight"])
        self.assertEqual(last["host"]["gpu"]["devices"][0]["utilization_percent"], 72)
        self.assertEqual(self.tick(14)["sequence"], last["sequence"])
        self.assertEqual(self.popen.call_count, 3)
        self.assertIs(thread, self.worker._thread)
        self.assertEqual(first_public["host"]["gpu"]["devices"][0]["utilization_percent"], 34)

    def test_late_timeout_keeps_previous_result_until_failure_then_reaps_during_cooldown(self):
        expired, entered, release = self.blocked_child(output=None)
        expired.wait.return_value = expired.poll.return_value = None
        ready = host_fixture.GpuTests.child(host_fixture._DEVICE)
        partial = host_fixture.GpuTests.child(host_fixture._DEVICE.replace(b"34\n", b"N/A\n"))
        self.popen.side_effect = [ready, expired, partial]
        self.cpu.side_effect = lambda *readings: self.wait_for_gpu(self.sampler) or 25.0
        prior = self.tick(0)
        self.cpu.side_effect = None
        pending = self.tick(2)
        self.assertTrue(entered.wait(1))
        self.assertEqual(pending["gpu_sampling"], {**prior["gpu_sampling"], "in_flight": True, "age_seconds": 2})
        self.assertEqual(self.tick(4)["host"]["gpu"], prior["host"]["gpu"])
        self.assertEqual(self.tick(6)["gpu_sampling"]["sequence"], 1)
        self.finish_at(7, release)
        expired.kill.assert_called_once_with()
        expired.stdout.close.assert_called_once_with()
        expired.wait.assert_called_once_with(timeout=0)
        self.assertIsNone(monitor._GPU_PENDING.thread)
        failed = self.tick(8)
        self.assertEqual(failed["host"]["gpu"]["devices"], [])
        self.assertEqual(failed["gpu_sampling"]["status"], "error")
        self.assertEqual(failed["gpu_sampling"]["sequence"], 2)
        self.assertEqual(failed["gpu_sampling"]["age_seconds"], 6)
        self.assertEqual(failed["gpu_sampling"]["retry_after_seconds"], 1)
        self.assertFalse(failed["gpu_sampling"]["in_flight"])
        self.cpu.side_effect = lambda *readings: self.wait_for_gpu(self.sampler) or 25.0
        busy = self.tick(10)
        self.assertEqual(busy["gpu_sampling"]["consecutive_failures"], 2)
        self.assertIn("pending", busy["gpu_sampling"]["warnings"][0])
        self.assertEqual(self.popen.call_count, 2)
        expired.poll.return_value = -9
        old_polls = expired.poll.call_count
        self.sampler.read()
        self.assertEqual(expired.poll.call_count, old_polls)
        cooldown = self.tick(12)
        self.assertIsNone(monitor._GPU_PENDING)
        self.assertEqual(self.popen.call_count, 2)
        self.assertEqual(cooldown["gpu_sampling"]["sequence"], busy["gpu_sampling"]["sequence"])
        resumed = self.tick(14)
        self.assertEqual(resumed["gpu_sampling"]["status"], "partial")
        self.assertEqual(resumed["gpu_sampling"]["consecutive_failures"], 0)
        self.assertIsNone(resumed["gpu_sampling"]["retry_after_seconds"])
        self.assertIsNone(resumed["host"]["gpu"]["devices"][0]["utilization_percent"])
        self.assertEqual(self.popen.call_count, 3)

    def test_shutdown_cancels_only_owned_query_and_stops_worker_without_fallback(self):
        child, entered, release = self.blocked_child()
        self.popen.return_value = child

        def kill():
            child.returncode = -9
            release.set()

        child.kill.side_effect = kill
        stopped = Mock()
        stopped.is_set.side_effect = [False, True]
        stopped.wait.side_effect = lambda _: self.assertTrue(entered.wait(1))
        self.sampler.run(stopped)
        child.kill.assert_called_once_with()
        self.assertFalse(self.worker._thread.is_alive())
        self.assertFalse(monitor._GPU_LOCK.locked())
        self.sampler.close()
        self.tick(8)
        self.popen.assert_called_once()

    def test_other_dashboard_cannot_launch_or_cancel_while_this_owner_is_busy(self):
        child, entered, release = self.blocked_child()
        self.popen.return_value = child
        self.tick(0)
        self.assertTrue(entered.wait(1))
        other = self.new_sampler()
        with patch.object(self, "sampler", other):
            self.cpu.side_effect = lambda *readings: self.wait_for_gpu(other) or 25.0
            busy = self.tick(2)
        self.assertEqual(busy["gpu_sampling"]["status"], "error")
        self.assertIn("pending", busy["gpu_sampling"]["warnings"][0])
        other.close()
        self.assertFalse(other._gpu_probe._thread.is_alive())
        child.kill.assert_not_called()
        self.popen.assert_called_once()
        self.finish_at(3, release)
        self.host.side_effect = OSError(PRIVATE)
        recovered = self.tick(4)
        self.assertEqual(recovered["gpu_sampling"]["status"], "ok")
        self.assertEqual(recovered["gpu_sampling"]["sequence"], 1)
        self.assertEqual(recovered["host"]["gpu"]["devices"][0]["utilization_percent"], 34)

    def test_shutdown_is_bounded_during_process_creation_and_late_child_is_retired(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        child = Mock(returncode=None)
        child.wait.return_value = -9

        def starting(*args, **kwargs):
            entered.set()
            release.wait(3)
            return child

        self.popen.side_effect = starting
        self.tick(0)
        self.assertTrue(entered.wait(1))
        before = time.monotonic()
        self.sampler.close()
        self.assertLess(time.monotonic() - before, 1.5)
        release.set()
        self.worker._thread.join(timeout=1)
        self.assertFalse(self.worker._thread.is_alive())
        self.assertFalse(monitor._GPU_LOCK.locked())
        child.communicate.assert_not_called()
        child.kill.assert_called_once_with()
        child.stdout.close.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=0)
        self.assertIsNone(monitor._GPU_PENDING)

    def test_worker_start_failure_is_bounded_and_recoverable(self):
        self.popen.return_value = host_fixture.GpuTests.child(host_fixture._DEVICE)
        with patch.object(threading.Thread, "start", side_effect=RuntimeError(PRIVATE)):
            failed = self.tick(0)
        self.popen.assert_not_called()
        self.assertEqual(failed["gpu_sampling"]["status"], "error")
        self.assertFalse(failed["gpu_sampling"]["in_flight"])
        self.assertEqual(failed["gpu_sampling"]["retry_after_seconds"], 2)
        self.cpu.side_effect = lambda *readings: self.wait_for_gpu(self.sampler) or 25.0
        recovered = self.tick(2)
        self.assertEqual(recovered["gpu_sampling"]["status"], "ok")
        self.assertEqual(recovered["gpu_sampling"]["consecutive_failures"], 0)
        self.popen.assert_called_once()


class DashboardBackoff(DashboardFixture):
    def setUp(self):
        super().setUp()
        # Complete the fast mocked device query during the host CPU window
        # to get deterministic virtual timing. Async tests below omit this.
        self.cpu.side_effect = lambda *readings: self.wait_for_gpu(self.sampler) or 25.0

    def test_host_cpu_fake_answers_both_window_forms(self):
        # A sample less than 50 ms of real time after the previous one reads the host CPU twice
        # (one argument); a later one measures from the previous sample's reading (two). On a
        # loaded machine two fixture ticks can be that far apart, so the fake must answer both.
        with patch.object(monitor, "_CPU_WINDOW_NS", 0):
            self.assertEqual([self.tick(when)["host"]["cpu_percent_all_cores"] for when in (0, 2)], [25, 25])

    def test_repeated_outages_preserve_host_jobs_processes_and_log_bytes(self):
        record = records.RunRecord.create(self.state, {"job_id": "a" * 32})
        record.event("sample", {"cpu_usage_usec": 123})
        record.finish({"outcome": "failed"})
        files = [record.directory / name for name in ("manifest.json", "receipt.json", "REPORT.md", "events.jsonl")]
        before = [file.read_bytes() for file in files]
        self.gpu.side_effect = self.orca.side_effect = TimeoutError(PRIVATE)
        gpu_attempts, session_attempts = [], []
        for index, when in enumerate(range(0, 32, 2), 1):
            frame = self.tick(when)
            self.assertEqual(frame["sequence"], index)
            self.assertEqual(frame["sampling"]["status"], "partial")
            self.assertEqual(frame["host"]["cpu_percent_all_cores"], 25)
            self.assertEqual(frame["host"]["memory_available_bytes"], 1200 * 1024)
            self.assertEqual(frame["host"]["gpu"]["devices"], [])
            self.assertEqual((len(frame["jobs"]), len(frame["processes"]), len(frame["sessions"])), (1, 1, 0))
            self.assertEqual(frame["events"], [])
            for name, instants, probe in (("gpu", gpu_attempts, self.gpu), ("session", session_attempts, self.orca)):
                info = frame[name + "_sampling"]
                if info["sequence"] > len(instants):
                    instants.append(when)
                self.assertEqual(info["sequence"], probe.call_count)
                self.assertEqual(info["consecutive_failures"], len(instants))
                self.assertEqual(info["age_seconds"], when - instants[-1])
                self.assertTrue(info["warnings"])
                self.assertEqual(info["status"], "error")
        self.assertEqual(gpu_attempts, [0, 2, 6, 14, 30])
        self.assertEqual(session_attempts, [0, 6, 18])
        self.assertEqual((self.host.call_count, self.listed.call_count, self.processes.call_count), (16, 16, 16))
        self.assertTrue(all(c.kwargs["cache"] is self.sampler._history_cache for c in self.listed.call_args_list))
        self.assertTrue(all(c.kwargs == {"include_gpu_processes": False,
                                         "dashboard": self.sampler._gpu_probe._driver}
                            for c in self.gpu.call_args_list))
        self.assertEqual([file.read_bytes() for file in files], before)

    def test_missing_driver_and_optional_cli_age_without_phantom_attempts(self):
        self.gpu.side_effect = self.real_gpu
        self.fetch.return_value = None  # optional Orca CLI missing
        self.fetch.reset_mock()
        self.sampler = self.new_sampler()
        self.tick(0)
        failed = self.tick(2)
        cached = self.tick(4)
        self.assertEqual(cached["gpu_sampling"], {**failed["gpu_sampling"], "age_seconds": 2, "retry_after_seconds": 2})
        self.assertEqual(self.which.call_count, 2)
        self.popen.assert_not_called()
        second = self.tick(6)
        self.clock.monotonic.return_value = 9
        read = self.sampler.read()
        for key, delay in (("gpu_sampling", 5), ("session_sampling", 9)):
            self.assertEqual(read[key]["status"], "unavailable")
            self.assertEqual(read[key], {**second[key], "age_seconds": 3, "retry_after_seconds": delay})
            self.assertIsNotNone(datetime.fromisoformat(read[key]["timestamp_utc"]).tzinfo)
            read[key]["warnings"].append(PRIVATE)
            self.assertNotIn(PRIVATE, self.sampler.read()[key]["warnings"])
        settle(self.sampler)
        self.assertEqual((self.gpu.call_count, self.fetch.call_count, self.orca.call_count), (3, 2, 0))
        self.gpu.side_effect = None
        self.fetch.return_value = BUNDLE
        self.orca.return_value = observation(0)
        # The tick only starts the refresh. The next base tick observes the new metadata.
        self.assertEqual(self.tick(1000)["session_sampling"]["status"], "unavailable")
        resumed = self.tick(1002)
        self.assertEqual((self.gpu.call_count, self.fetch.call_count, self.orca.call_count), (5, 3, 1))
        self.assertEqual(resumed["session_sampling"]["status"], "ok")
        self.assertEqual(resumed["gpu_sampling"]["status"], "ok")
        self.assertIsNone(self.orca.call_args.args[0])
        self.assertIsNone(resumed["sessions"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(resumed["events"], [])

    def test_partial_success_resets_both_schedules_without_zero_filling(self):
        self.gpu.side_effect = self.orca.side_effect = TimeoutError(PRIVATE)
        for when in (0, 2, 6, 14):
            self.tick(when)
        self.orca.side_effect = None
        self.orca.return_value = observation(0)
        # A failure reason (rule 13): a neutral one alone, such as cpu_baseline, leaves it ok.
        self.orca.return_value["sessions"][0]["coverage"]["reasons"].append("missing_counters")
        self.orca.return_value["coverage"]["partial"] = True
        partial = self.tick(18)
        self.assertEqual(partial["session_sampling"]["status"], "partial")
        self.assertEqual(partial["session_sampling"]["consecutive_failures"], 0)
        self.assertIsNone(partial["session_sampling"]["retry_after_seconds"])
        self.assertIsNone(self.orca.call_args.args[0])
        self.assertEqual(partial["gpu_sampling"]["consecutive_failures"], 4)
        self.orca.side_effect = TimeoutError(PRIVATE)
        self.assertEqual(self.tick(24)["session_sampling"]["retry_after_seconds"], 6)
        self.gpu.side_effect = None
        self.gpu.return_value["devices"][0]["utilization_percent"] = None
        sample = self.tick(30)
        self.assertEqual(sample["gpu_sampling"]["status"], "partial")
        self.assertIsNone(sample["gpu_sampling"]["retry_after_seconds"])
        self.assertEqual(sample["gpu_sampling"]["consecutive_failures"], 0)
        row, = sample["host"]["gpu"]["devices"]
        self.assertIsNone(row["utilization_percent"])
        self.assertEqual(row["memory_used_bytes"], 64)
        self.gpu.side_effect = OSError(PRIVATE)
        failed = self.tick(32)
        self.assertEqual(failed["gpu_sampling"]["consecutive_failures"], 1)
        self.assertEqual(failed["gpu_sampling"]["retry_after_seconds"], 2)
        self.assertEqual(failed["host"]["gpu"]["devices"], [])

    def test_unusable_device_rows_and_malformed_responses_back_off_without_private_diagnostics(self):
        valid = controlled()["host"]["gpu"]["devices"][0]
        self.gpu.side_effect = [
            {"devices": [valid, valid]},  # duplicate claims leave no usable identity
            {"devices": None, "reasons": {"devices": PRIVATE}},
            {"devices": [{"index": PRIVATE}, valid]},
        ]
        self.assertEqual(self.tick(0)["gpu_sampling"]["status"], "unavailable")
        self.assertEqual(self.tick(2)["gpu_sampling"]["retry_after_seconds"], 4)
        self.assertEqual(self.tick(4)["host"]["gpu"]["devices"], [])
        recovered = self.tick(6)
        self.assertEqual(recovered["gpu_sampling"]["status"], "partial")
        self.assertEqual(recovered["gpu_sampling"]["consecutive_failures"], 0)
        self.assertEqual(recovered["host"]["gpu"]["devices"][0]["utilization_percent"], 0)

    def test_index_alone_neither_refreshes_empty_frame_nor_clears_cooldown(self):
        self.sampler = self.new_sampler("orca")
        self.orca.side_effect = self.listed.side_effect = OSError(PRIVATE)
        fields = monitor._DEVICE_FIELDS + monitor._EXTRA_FIELDS
        invalid = monitor._gpu_rows(b"0, ???, N/A, bad, bad, bad, bad, bad, bad, bad\n", fields)
        self.gpu.return_value = {"devices": invalid}
        first, second, skipped = (self.tick(t) for t in (0, 2, 4))
        for frame in (first, second, skipped):
            self.assertEqual(frame["sequence"], 0)
            self.assertIsNone(frame["timestamp_utc"])
            self.assertEqual(frame["host"]["gpu"]["devices"], [])
            self.assertEqual(frame["gpu_sampling"]["status"], "unavailable")
        self.assertEqual(self.gpu.call_count, 2)
        self.assertEqual(second["gpu_sampling"]["consecutive_failures"], 2)
        self.assertEqual(skipped["gpu_sampling"], {
            **second["gpu_sampling"], "age_seconds": 2, "retry_after_seconds": 2})
        self.gpu.return_value = {"devices": [
            {"index": 0, "name": "/" + PRIVATE}, {"index": 1, "name": GPU_UUID},
            {"index": 2, "temperature_celsius": 0},
        ]}
        recovered = self.tick(6)
        self.assertEqual(recovered["sequence"], 1)
        self.assertEqual(recovered["gpu_sampling"]["status"], "partial")
        self.assertEqual(recovered["gpu_sampling"]["consecutive_failures"], 0)
        device, = recovered["host"]["gpu"]["devices"]
        self.assertEqual(device["temperature_celsius"], 0)
        self.assertIsNone(device["utilization_percent"])
        self.assertIsNone(device["device_key"])

    def test_identity_name_or_one_valid_reading_each_support_partial_gpu_observation(self):
        fields = monitor._DEVICE_FIELDS[3:] + monitor._EXTRA_FIELDS
        for tick, (key, value) in enumerate([
            ("gpu_uuid", GPU_UUID), ("name", "Display GPU"), ("memory_total_bytes", 1024),
            *((field, 0) for field in fields[1:]),
        ]):
            with self.subTest(key=key):
                self.gpu.return_value = {"devices": [{"index": 0, key: value}]}
                frame = self.tick(2 * tick)
                self.assertEqual(frame["gpu_sampling"]["status"], "partial")
                self.assertIsNone(frame["gpu_sampling"]["retry_after_seconds"])
                device, = frame["host"]["gpu"]["devices"]
                self.assertEqual(device["device_key"] is not None, key == "gpu_uuid")
                self.assertEqual(device["name"], value if key == "name" else "GPU 0")
                for field in fields:
                    self.assertEqual(device[field], value if field == key else None)

    def test_gpu_attempt_stays_fresh_when_other_probes_make_the_frame_overdue(self):
        def slow_orca(*args, **kwargs):
            self.clock.monotonic.return_value += 4
            raise TimeoutError(PRIVATE)

        def slow_store(*args, **kwargs):
            self.clock.monotonic.return_value += 1.25
            return []

        self.orca.side_effect = slow_orca
        self.listed.side_effect = slow_store
        frame = self.tick(0)
        self.assertEqual(frame["sampling"]["status"], "error")
        self.assertEqual(frame["sampling"]["age_seconds"], 5.25)
        self.assertEqual(frame["gpu_sampling"]["status"], "ok")
        self.assertEqual(frame["gpu_sampling"]["age_seconds"], 1.25)
        self.assertEqual(frame["host"]["gpu"]["devices"][0]["utilization_percent"], 0)

    def test_failed_listing_is_a_gap_but_real_empty_listing_supports_first_observation(self):
        for outcome in ("timeout", "oom", "failed"):
            with self.subTest(outcome=outcome):
                self.clock.monotonic.return_value = 0
                self.sampler = self.new_sampler("orca")
                job = completed()
                job["receipt"]["outcome"] = job["status"] = job["outcome"] = outcome
                self.listed.side_effect = [[job], OSError(PRIVATE), [job], [], [job]]
                first, failed, resumed, empty, new = (self.tick(t) for t in (0, 2, 4, 6, 8))
                self.assertEqual([f["sequence"] for f in (first, failed, resumed)], [1, 2, 3])
                self.assertEqual(failed["gpu_sampling"]["sequence"], 2)
                self.assertEqual(failed["host"]["gpu"]["devices"][0]["utilization_percent"], 0)
                self.assertEqual(failed["sampling"]["status"], "partial")
                self.assertEqual(failed["jobs"], [])
                self.assertEqual(first["jobs"], resumed["jobs"])
                self.assertEqual(resumed["jobs"][0]["status"], outcome)
                self.assertEqual(resumed["events"], [])
                self.assertEqual(empty["jobs"], [])
                self.assertEqual(empty["sampling"]["status"], "ok")
                event, = new["events"]
                self.assertEqual(event["message"], f"First observed as {outcome}")
                self.assertEqual(event["severity"], "error")

    def test_driver_timeout_pending_child_blocks_overlap_through_backoff(self):
        self.gpu.side_effect = self.real_gpu
        self.which.return_value = "/fixture/nvidia-smi"
        child = self.popen.return_value
        child.communicate.side_effect = subprocess.TimeoutExpired(PRIVATE, 1)
        child.wait.return_value = child.poll.return_value = None
        first = self.tick(0)
        self.assertEqual(first["gpu_sampling"]["status"], "error")
        self.assertIn("timed out", first["gpu_sampling"]["warnings"][0])
        self.assertIsNone(monitor._GPU_PENDING.thread)
        child.wait.assert_called_once_with(timeout=0)
        busy = self.tick(2)
        self.assertIn("pending", busy["gpu_sampling"]["warnings"][0])
        child.poll.return_value = -9
        self.assertEqual(self.tick(4)["gpu_sampling"]["sequence"], 2)
        self.assertIsNone(monitor._GPU_PENDING)
        child.kill.assert_called_once_with()
        self.popen.assert_called_once()
        ready = Mock(returncode=0)
        ready.communicate.return_value = (host_fixture._DEVICE, None)
        self.popen.return_value = ready
        resumed = self.tick(6)
        self.assertEqual(self.popen.call_count, 2)
        self.assertEqual(resumed["gpu_sampling"]["consecutive_failures"], 0)
        self.assertEqual(resumed["host"]["gpu"]["devices"][0]["utilization_percent"], 34)
        self.assertTrue(all(c.args[0][1] == monitor._HOST_DEVICE_QUERY for c in self.popen.call_args_list))

    def test_asymmetric_failures_keep_independent_baselines(self):
        self.orca.side_effect = OSError(PRIVATE)
        frames = [self.tick(t) for t in (0, 2, 4, 6, 8, 10, 12)]
        self.assertEqual([f["gpu_sampling"]["sequence"] for f in frames], list(range(1, 8)))
        self.assertEqual([f["session_sampling"]["sequence"] for f in frames], [1, 1, 1, 2, 2, 2, 2])
        self.census.reset.assert_not_called()
        self.orca.side_effect = None
        self.gpu.side_effect = OSError(PRIVATE)
        for when in (14, 16, 18, 20, 22, 24):
            frame = self.tick(when)
        self.assertEqual(frame["gpu_sampling"]["consecutive_failures"], 3)
        self.assertEqual(frame["session_sampling"]["status"], "ok")
        self.assertEqual(frame["session_sampling"]["sequence"], 4)
        self.assertIsNotNone(self.orca.call_args.args[0])

    def test_global_error_can_publish_failed_attempt_without_advancing_other_sources(self):
        good = self.tick(0)
        self.gpu.side_effect = self.listed.side_effect = self.processes.side_effect = OSError(PRIVATE)
        failed = self.tick(2)
        self.assertEqual(failed["sampling"]["status"], "error")
        self.assertEqual(failed["timestamp_utc"], good["timestamp_utc"])
        self.assertEqual(failed["sequence"], good["sequence"])
        self.assertEqual(failed["session_sampling"]["sequence"], 1)
        self.assertEqual(failed["gpu_sampling"]["sequence"], 2)
        self.assertEqual(failed["host"]["gpu"]["devices"], [])
        self.assertTrue(good["host"]["gpu"]["devices"])
        self.assertIsNone(self.sampler._process_observed)
        self.gpu.side_effect = None
        resumed = self.tick(4)
        self.assertEqual(resumed["sequence"], good["sequence"] + 1)
        self.assertEqual(resumed["sampling"]["status"], "partial")
        self.assertIsNone(resumed["host"]["cpu_percent_all_cores"])
        self.assertTrue(resumed["host"]["gpu"]["devices"])

    def test_independent_instances_disabled_mode_and_atomic_publication(self):
        self.orca.side_effect = self.gpu.side_effect = OSError(PRIVATE)
        self.tick(0)
        prior = self.tick(2)
        other = self.new_sampler("process")
        self.assertIsNot(other._history_cache, self.sampler._history_cache)
        with patch.object(self, "sampler", other):
            other.sample()
        self.assertEqual(other.read()["gpu_sampling"]["consecutive_failures"], 1)
        # Process discovery has no Orca source; session_sampling describes the local sources.
        self.assertEqual(other.read()["session_sampling"]["metadata_status"], "disabled")
        self.assertEqual(other.read()["session_discovery"]["sources"]["orca"],
                         {"enabled": False, "state": "disabled", "rows": 0})
        self.assertIsNone(other.read()["session_sampling"]["retry_after_seconds"])
        self.orca.assert_called_once()
        self.assertEqual(self.sampler.read(), prior)
        captured = []

        def collect(**kwargs):
            self.clock.monotonic.return_value += 1
            captured.append(self.sampler.read())
            return controlled()["host"]["gpu"]

        self.gpu.side_effect = collect
        result = self.tick(6)
        self.assertEqual(captured[0]["gpu_sampling"]["sequence"], 2)
        self.assertEqual(captured[0]["gpu_sampling"]["retry_after_seconds"], 0)
        self.assertEqual(result["gpu_sampling"]["sequence"], 3)
        self.assertEqual(result["gpu_sampling"]["age_seconds"], 1)
        self.assertIsNone(result["gpu_sampling"]["retry_after_seconds"])


if __name__ == "__main__":
    unittest.main()
