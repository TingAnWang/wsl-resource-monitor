"""Offline cgroup, procfs and nvidia-smi fixtures. No real jobs or GPU commands."""

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from delta_resource import cli, dashboard, monitor, sampling, session_monitor


_UUID = "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_DEVICE = f'0, {_UUID}, "Test, GPU", 8192, 640, 34\n'.encode()


def _write(directory, values):
    for name, value in values.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{value}\n")


class Fixture(unittest.TestCase):
    def wait_for_gpu(self, sampler):
        # A fixture barrier for tests that need the worker's answer before the
        # next frame. Production collection and HTTP reads never wait for it.
        probe = sampler._gpu_probe
        with probe._condition:
            self.assertTrue(probe._condition.wait_for(
                lambda: not probe.in_flight or probe._result is not None, timeout=2))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "cgroup"
        self.proc = Path(tmp.name) / "proc"
        self.group = self.root / "pool.slice" / "job.service"
        self.path = "/pool.slice/job.service"
        self.enterContext(patch.object(monitor, "_CGROUP_ROOT", self.root))
        self.enterContext(patch.object(monitor, "_PROC", self.proc))
        self.which = self.enterContext(patch.object(shutil, "which", return_value=None))
        self.popen = self.enterContext(patch.object(subprocess, "Popen"))
        self.enterContext(patch.object(monitor, "_GPU_LOCK", threading.Lock()))
        self.enterContext(patch.object(monitor, "_GPU_PENDING", None))
        _write(self.proc, {
            "sys/kernel/random/boot_id": "11111111-2222-3333-4444-555555555555",
            "1/comm": "systemd",
            "stat": "cpu 10 1 4 20 8 1 2 10 7 1",
            "loadavg": "0.1 0.2 0.3 3/512 2048",
            "meminfo": "MemTotal: 2048 kB\nMemAvailable: 1200 kB\nSwapTotal: 512 kB\nSwapFree: 0 kB",
        })
        _write(self.root, {"cgroup.controllers": "cpu memory pids"})
        _write(self.group.parent, {
            "cpu.max": "75000 50000",
            "memory.max": "max",
            "memory.swap.max": 0,
            "pids.max": 32,
        })
        _write(self.group, {
            "cpu.max": "200000 100000",
            "memory.max": 2**30,
            "memory.swap.max": "max",
            "pids.max": "max",
            "cpu.stat": "usage_usec 1500000\nnr_throttled 12\nthrottled_usec 175\nnr_periods 51",
            "memory.events": "high 3\noom 2\noom_kill 1\noom_group_kill 0",
            "memory.current": 2**20,
            "memory.peak": 8 * 2**20,
            "memory.swap.current": 0,
            "pids.current": 9,
        })

    def sample(self, previous=None, ns=1_000_000_000):
        with patch.object(monitor.time, "monotonic_ns", return_value=ns):
            return monitor.sample_job(self.path, previous)


class JobTests(Fixture):
    def test_live_readings_and_tighter_ancestors(self):
        snapshot = self.sample()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["memory_current_bytes"], 2**20)
        self.assertEqual(snapshot["memory_peak_bytes"], 8 * 2**20)
        self.assertEqual(snapshot["tasks_current"], 9)
        self.assertEqual(snapshot["swap_current_bytes"], 0)
        self.assertEqual(snapshot["memory_events"]["oom_kill"], 1)
        self.assertEqual(snapshot["cpu_stat"]["nr_throttled"], 12)
        self.assertEqual(snapshot["cpu_stat"]["throttled_usec"], 175)
        self.assertEqual(snapshot["cpu_usage_usec"], 1_500_000)
        self.assertIsNone(snapshot["cpu_percent_one_core"])
        self.assertIn("cpu_percent_one_core", snapshot["reasons"])
        self.assertEqual(snapshot["unavailable"], snapshot["reasons"])
        self.assertEqual(snapshot["local_limits"]["cpu_percent"], 200)
        self.assertEqual(snapshot["local_limits"]["tasks_max"], "max")
        self.assertEqual(snapshot["effective_limits"], {
            "cpu_percent": 150, "memory_max_bytes": 2**30,
            "memory_swap_max_bytes": 0, "tasks_max": 32,
        })
        self.assertIsNotNone(datetime.fromisoformat(snapshot["timestamp_utc"]).tzinfo)
        json.dumps(snapshot, allow_nan=False)
        self.assertNotIn("gpu", snapshot)
        self.popen.assert_not_called()

    def test_cpu_interval_can_exceed_one_core_and_observe_zero(self):
        first = self.sample()
        _write(self.group, {"cpu.stat": "usage_usec 2250000"})
        with patch.object(monitor.time, "monotonic_ns", return_value=1_500_000_000):
            second = monitor.sample_job(str(self.group), first)
        self.assertEqual(second["cpu_percent_one_core"], 150.0)
        self.assertEqual(first["cpu_usage_usec"], 1_500_000)
        self.assertIsNone(second["cpu_stat"]["nr_throttled"])
        self.assertIn("cpu_stat.nr_throttled", second["reasons"])
        with patch.object(monitor.time, "monotonic_ns", return_value=2_000_000_000):
            third = monitor.sample_job(self.path.lstrip("/"), second)
        self.assertEqual(third["cpu_percent_one_core"], 0.0)

    def test_invalid_cpu_baselines_and_counter_reset_are_unknown(self):
        first = self.sample()
        for change in (
            {"monotonic_ns": 2_000_000_000}, {"monotonic_ns": 3_000_000_000},
            {"monotonic_ns": -1}, {"monotonic_ns": 0.5}, {"cpu_usage_usec": True},
            {"cpu_usage_usec": None}, {"cpu_usage_usec": "0"}, {"cpu_usage_usec": -1},
            {"boot_id": "old"}, {"cgroup_path": "/other.slice"}, {"cgroup_id": None},
            {"available": False},
        ):
            with self.subTest(change=change):
                result = self.sample(first | change, 2_000_000_000)
                self.assertIsNone(result["cpu_percent_one_core"])
                self.assertIn("cpu_percent_one_core", result["reasons"])
        _write(self.group, {"cpu.stat": "usage_usec 1"})
        result = self.sample(first, 2_000_000_000)
        self.assertIsNone(result["cpu_percent_one_core"])
        self.assertIn("reset", result["reasons"]["cpu_percent_one_core"])

    def test_disappearance_then_replacement_with_same_name(self):
        first = self.sample()
        backup = self.group.with_name("old.service")
        self.group.rename(backup)
        gone = self.sample(first)
        self.assertFalse(gone["available"])
        self.assertIn("available", gone["reasons"])
        for key in ("memory_current_bytes", "memory_peak_bytes", "tasks_current", "cpu_stat",
                    "memory_events", "cpu_usage_usec", "cpu_percent_one_core", "effective_limits"):
            self.assertIsNone(gone[key])
        shutil.copytree(backup, self.group)
        replacement = self.sample(first, 2_000_000_000)
        self.assertNotEqual(replacement["cgroup_id"], first["cgroup_id"])
        self.assertIsNone(replacement["cpu_percent_one_core"])

    def test_removal_during_sampling_discards_partial_values(self):
        original = monitor._limits

        def remove(*args):
            result = original(*args)
            shutil.rmtree(self.group)
            return result

        with patch.object(monitor, "_limits", remove):
            result = self.sample()
        self.assertFalse(result["available"])
        self.assertIsNone(result["cpu_usage_usec"])
        self.assertIsNone(result["memory_current_bytes"])

    def test_unsupported_files_preserve_other_measurements(self):
        for filename in ("memory.peak", "memory.swap.current", "cpu.stat", "memory.events"):
            (self.group / filename).unlink()
        (self.group.parent / "pids.max").unlink()
        (self.proc / "sys/kernel/random/boot_id").unlink()
        snapshot = self.sample()
        self.assertTrue(snapshot["available"])
        for key in ("memory_peak_bytes", "swap_current_bytes", "cpu_stat", "memory_events",
                    "cpu_usage_usec", "boot_id"):
            self.assertIsNone(snapshot[key])
            self.assertIn(key, snapshot["reasons"])
        self.assertIsNone(snapshot["effective_limits"]["tasks_max"])
        self.assertIn("effective_limits.tasks_max", snapshot["reasons"])
        self.assertEqual(snapshot["local_limits"]["tasks_max"], "max")
        self.assertEqual(snapshot["memory_current_bytes"], 2**20)

    def test_malformed_values_are_not_coerced_to_usage(self):
        _write(self.group, {
            "cpu.stat": "usage_usec 4\nusage_usec 6",
            "memory.events": "oom_kill -1", "memory.current": "1.2",
            "memory.peak": "9" * 5000, "pids.current": "no",
            "cpu.max": "1000 0", "memory.max": "-1",
        })
        sample = self.sample()
        for key in ("cpu_usage_usec", "cpu_stat", "memory_events", "memory_current_bytes",
                    "memory_peak_bytes", "tasks_current"):
            self.assertIsNone(sample[key])
        self.assertIsNone(sample["effective_limits"]["cpu_percent"])
        self.assertIsNone(sample["effective_limits"]["memory_max_bytes"])
        self.assertEqual(sample["effective_limits"]["memory_swap_max_bytes"], 0)
        json.dumps(sample, allow_nan=False)

    def test_reject_traversal_absolute_escape_and_symlinks(self):
        (self.root / "redirect.slice").symlink_to(self.proc, target_is_directory=True)
        (self.group.parent / "link.service").symlink_to(self.group, target_is_directory=True)
        paths = ("", ".", "..", "/etc", "//pool.slice/job.service", "a\0b",
                 "pool.slice/../proc", "/pool.slice/./job.service", f"{self.root}/../proc",
                 str(self.proc), f"{self.root}-extra/job.service", "redirect.slice/1",
                 "/pool.slice/link.service")
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ValueError):
                monitor.sample_job(path)
        # Even a trusted filename must not follow an external symlink.
        (self.group / "pids.current").unlink()
        (self.group / "pids.current").symlink_to(self.proc / "meminfo")
        with self.assertRaises(ValueError):
            self.sample()


class HostTests(Fixture):
    def test_host_resources_and_cpu_ticks_without_double_counting_guest(self):
        def update(*, include_gpu_processes):
            self.assertTrue(include_gpu_processes)
            # 40 ticks elapsed, including 10 idle, 5 iowait and 5 stolen.
            _write(self.proc, {"stat": "cpu 20 1 14 30 13 1 2 15 9 2"})
            return {"devices": None}

        with patch.object(monitor, "_gpu", update), patch.object(monitor.time, "sleep"):
            host = monitor.probe_host()
        self.assertTrue(host["systemd_pid1"])
        self.assertTrue(host["cgroup_v2"])
        self.assertEqual(host["controllers"], ["cpu", "memory", "pids"])
        self.assertEqual(host["cpu_percent_all_cores"], 50.0)
        self.assertEqual(host["tasks_current"], 512)
        self.assertEqual(host["memory_total_bytes"], 2048 * 1024)
        self.assertEqual(host["memory_available_bytes"], 1200 * 1024)
        self.assertEqual(host["swap_total_bytes"], 512 * 1024)
        self.assertEqual(host["swap_free_bytes"], 0)
        json.dumps(host, allow_nan=False)

    def test_missing_or_invalid_host_counters(self):
        (self.root / "cgroup.controllers").unlink()
        (self.proc / "1/comm").unlink()
        _write(self.proc, {"meminfo": "MemTotal: -80 kB", "loadavg": "wrong"})
        with patch.object(monitor.time, "sleep"):
            host = monitor.probe_host()
        for key in ("controllers", "systemd_pid1", "cpu_percent_all_cores", "tasks_current",
                    "swap_free_bytes", "memory_total_bytes", "memory_available_bytes"):
            self.assertIsNone(host[key])
            self.assertIn(key, host["reasons"])
        self.assertIsNone(host["gpu"]["devices"])
        self.assertIsNone(host["gpu"]["processes"])
        self.popen.assert_not_called()

    def test_host_cpu_decreasing_iowait_invalidates_window(self):
        ticks = [(0, 0, 0, 0, 2, 0, 0, 0), (10, 0, 0, 2, 1, 0, 0, 0)]
        with patch.object(monitor, "_host_ticks", side_effect=ticks), patch.object(monitor.time, "sleep"):
            host = monitor.probe_host()
        self.assertIsNone(host["cpu_percent_all_cores"])

    def test_cpu_window_averages_since_previous_probe_without_sleeping(self):
        window = monitor.CpuWindow()
        # user, nice, system, idle, iowait, irq, softirq, steal
        first, short, second, third = ((0, 0, 0, 100, 0, 0, 0, 0), (5, 0, 0, 105, 0, 0, 0, 0),
                                       (30, 0, 10, 160, 0, 0, 0, 0), (30, 0, 10, 260, 0, 0, 0, 0))
        with (patch.object(monitor, "_host_ticks", side_effect=[first, short, second, third]) as ticks,
              patch.object(monitor.time, "sleep") as sleep):
            initial = monitor.probe_host(cpu_window=window)
            self.assertEqual(initial["cpu_percent_all_cores"], 50.0)  # short window: 5 busy of 10
            self.assertEqual(sleep.call_count, 1)
            self.assertEqual((window.ticks, window.monotonic_ns), (first, initial["monotonic_ns"]))
            window.monotonic_ns -= 2_000_000_000
            later = monitor.probe_host(cpu_window=window)
            # 40 busy of 100 ticks since the first probe began. No second reading, no sleep.
            self.assertEqual(later["cpu_percent_all_cores"], 40.0)
            self.assertEqual(later["cpu_interval_ns"], later["monotonic_ns"] - window_start(initial))
            self.assertEqual((sleep.call_count, ticks.call_count), (1, 3))
            window.monotonic_ns -= 2_000_000_000
            idle = monitor.probe_host(cpu_window=window)
            self.assertEqual(idle["cpu_percent_all_cores"], 0.0)
            self.assertEqual((sleep.call_count, ticks.call_count), (1, 4))
        self.assertEqual((window.ticks, window.monotonic_ns), (third, idle["monotonic_ns"]))
        self.assertNotIn("cpu_percent_all_cores", idle["reasons"])

    def test_cpu_window_needs_same_boot_a_real_gap_and_valid_counters(self):
        window = monitor.CpuWindow()
        rows = iter([(0, 0, 0, 10, 0, 0, 0, 0), (1, 0, 0, 19, 0, 0, 0, 0),     # first probe, short window
                     (2, 0, 0, 28, 0, 0, 0, 0), (4, 0, 0, 36, 0, 0, 0, 0),     # too soon, short window again
                     (6, 0, 0, 44, 0, 0, 0, 0), (9, 0, 0, 51, 0, 0, 0, 0),     # another boot, short window
                     (0, 0, 0, 1, 0, 0, 0, 0)])                               # counters went backwards
        with patch.object(monitor, "_host_ticks", side_effect=lambda: next(rows)), \
                patch.object(monitor.time, "sleep") as sleep:
            self.assertEqual(monitor.probe_host(cpu_window=window)["cpu_percent_all_cores"], 10.0)
            # Less than the minimum window since the previous probe.
            self.assertEqual(monitor.probe_host(cpu_window=window)["cpu_percent_all_cores"], 20.0)
            window.monotonic_ns -= 2_000_000_000
            window.boot_id = "00000000-0000-4000-8000-000000000001"
            self.assertEqual(monitor.probe_host(cpu_window=window)["cpu_percent_all_cores"], 30.0)
            self.assertEqual(sleep.call_count, 3)
            window.monotonic_ns -= 2_000_000_000
            backwards = monitor.probe_host(cpu_window=window)
            self.assertIsNone(backwards["cpu_percent_all_cores"])
            self.assertIn("cpu_percent_all_cores", backwards["reasons"])
            self.assertEqual(sleep.call_count, 3)
        # The latest valid reading still starts the next interval.
        self.assertEqual(window.ticks, (0, 0, 0, 1, 0, 0, 0, 0))

    def test_cpu_window_is_cleared_by_an_unreadable_counter_or_boot(self):
        window = monitor.CpuWindow()
        with patch.object(monitor.time, "sleep"):
            monitor.probe_host(cpu_window=window)
            self.assertIsNotNone(window.ticks)
            (self.proc / "stat").unlink()
            failed = monitor.probe_host(cpu_window=window)
        self.assertIsNone(failed["cpu_percent_all_cores"])
        self.assertEqual((window.ticks, window.monotonic_ns, window.boot_id), (None, None, None))
        _write(self.proc, {"stat": "cpu 20 1 14 30 13 1 2 15 9 2"})
        with patch.object(monitor.time, "sleep"), patch.object(monitor, "_boot_id", side_effect=OSError(5, "gone")):
            monitor.probe_host(cpu_window=window)
        self.assertIsNone(window.ticks)


def window_start(host):
    return host["monotonic_ns"] - 2_000_000_000


class GpuTests(Fixture):
    def setUp(self):
        super().setUp()
        self.which.return_value = "/usr/lib/wsl/lib/nvidia-smi"

    @staticmethod
    def child(output, rc=0):
        child = Mock(returncode=rc)
        child.communicate.return_value = (output, None)
        return child

    def test_dashboard_only_skips_compute_query_and_preserves_extended_sensors(self):
        data = _DEVICE.rstrip() + b", 0, 51, 28.5, N/A\n"
        dashboard_child, default_child = self.child(data), self.child(data)
        self.popen.side_effect = [dashboard_child, default_child, self.child(f"{_UUID}, 42, 23\n".encode())]
        with (patch.object(cli.records, "list_runs", return_value=[]) as listing,
              patch.object(session_monitor, "probe_sessions", side_effect=OSError),
              patch.object(session_monitor, "fetch_metadata", return_value=None),
              patch.object(monitor.time, "sleep"),
              patch.object(dashboard, "GpuStream", lambda *args: sampling.GpuProbe(*args[:3]))):
            sampler = dashboard.Sampler(self.root, 2)
            self.addCleanup(sampler.close)
            listing.side_effect = lambda *a, **kw: self.wait_for_gpu(sampler) or []
            sampler.sample()
            gpu = sampler.read()["host"]["gpu"]
            self.assertEqual(self.popen.call_count, 1)
            self.assertEqual(set(gpu), {"devices"})
            row, = gpu["devices"]
            self.assertEqual((row["temperature_celsius"], row["memory_utilization_percent"],
                              row["power_draw_watts"], row["power_limit_watts"]), (51, 0, 28.5, None))
            default = cli.snapshot(self.root, {})["host"]["gpu"]
        self.assertGreater(dashboard_child.communicate.call_args.kwargs["timeout"], 1.0)
        self.assertLessEqual(dashboard_child.communicate.call_args.kwargs["timeout"], 5.0)
        self.assertLessEqual(default_child.communicate.call_args.kwargs["timeout"], 1.0)
        self.assertEqual(default["processes"][0]["pid"], 42)
        self.assertEqual([c.args[0][1] for c in self.popen.call_args_list],
                         [monitor._HOST_DEVICE_QUERY, monitor._HOST_DEVICE_QUERY, monitor._PROCESS_QUERY])

    def test_device_only_retries_basic_once_with_shared_deadline(self):
        fallback = self.child(_DEVICE)
        self.popen.side_effect = [self.child(b"", rc=1), fallback]
        with patch.object(monitor.time, "monotonic", side_effect=[10, 10.05, 10.1, 10.2, 10.5, 10.6, 10.75]):
            gpu = monitor._gpu(include_gpu_processes=False)
        self.assertEqual([c.args[0][1] for c in self.popen.call_args_list],
                         [monitor._HOST_DEVICE_QUERY, monitor._DEVICE_QUERY])
        fallback.communicate.assert_called_once_with(timeout=0.25)
        self.assertNotIn("processes", gpu)
        self.assertNotIn("processes", gpu["reasons"])
        self.assertEqual(gpu["devices"][0]["utilization_percent"], 34)
        self.assertTrue(all(gpu["devices"][0][field] is None for field in monitor._EXTRA_FIELDS))

    def test_dashboard_extended_and_fallback_share_five_seconds(self):
        extended, fallback = self.child(b"", rc=1), self.child(_DEVICE)
        self.popen.side_effect = [extended, fallback]
        with patch.object(monitor.time, "monotonic", side_effect=[10, 10, 10, 10, 14, 14, 14.75]):
            gpu = monitor._gpu(include_gpu_processes=False, dashboard=monitor._DashboardQuery())
        extended.communicate.assert_called_once_with(timeout=5.0)
        fallback.communicate.assert_called_once_with(timeout=0.25)
        self.assertEqual(self.popen.call_count, 2)
        self.assertIsNone(gpu["devices"][0]["temperature_celsius"])

    def test_dashboard_late_launch_cannot_extend_budget_or_leave_a_pipe_unowned(self):
        expired = self.child(_DEVICE, rc=None)
        expired.stdout.close.side_effect = [OSError(), OSError(), None]
        expired.wait.return_value = -9
        self.popen.side_effect = [expired, self.child(_DEVICE)]
        owner = monitor._DashboardQuery()
        with patch.object(monitor.time, "monotonic", side_effect=[10, 10, 10, 15.1]):
            result = monitor._gpu(include_gpu_processes=False, dashboard=owner)
        self.assertIn("timed out", result["reasons"]["devices"])
        expired.communicate.assert_not_called()
        expired.kill.assert_called_once_with()
        expired.wait.assert_called_once_with(timeout=0)
        self.assertIs(monitor._GPU_PENDING.process, expired)
        with patch.object(monitor, "_GPU_LOCK") as busy:
            busy.acquire.return_value = False
            monitor._poll_pending_gpu()
            busy.acquire.assert_called_once_with(blocking=False)
            busy.release.assert_not_called()
        still_busy = monitor._gpu(include_gpu_processes=False, dashboard=owner)
        self.assertIn("busy", still_busy["reasons"]["devices"])
        self.popen.assert_called_once()
        monitor._poll_pending_gpu()
        self.assertIsNone(monitor._GPU_PENDING)
        self.assertEqual(expired.stdout.close.call_count, 3)
        fresh = monitor._gpu(include_gpu_processes=False, dashboard=owner)
        self.assertEqual(fresh["devices"][0]["utilization_percent"], 34)

    def test_device_only_unavailable_timeout_and_pending_do_not_spawn_extra_children(self):
        self.which.return_value = None
        missing = monitor._gpu(include_gpu_processes=False)
        self.assertIsNone(missing["devices"])
        self.popen.assert_not_called()
        self.which.return_value = "/fixture/nvidia-smi"
        child = self.child(b"", rc=None)
        child.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
        child.poll.return_value = child.wait.return_value = None
        self.popen.return_value = child
        timeout = monitor._gpu(include_gpu_processes=False)
        self.finish_reaper()
        pending = monitor._gpu(include_gpu_processes=False)
        self.assertIn("timed out", timeout["reasons"]["devices"])
        self.assertIn("busy", pending["reasons"]["devices"])
        child.kill.assert_called_once_with()
        self.popen.assert_called_once()
        child.poll.return_value = -9
        self.popen.return_value = self.child(_DEVICE)
        fresh = monitor._gpu(include_gpu_processes=False)
        self.assertEqual(fresh["devices"][0]["utilization_percent"], 34)
        self.assertEqual(self.popen.call_count, 2)
        for gpu in (missing, timeout, pending, fresh):
            self.assertNotIn("processes", gpu)
            self.assertNotIn("processes", gpu["reasons"])

    def test_device_and_compute_rows_are_driver_scoped(self):
        device = self.child(_DEVICE)
        processes = self.child(f"{_UUID}, 42, 23\n{_UUID}, 58, [N/A]\n".encode())
        self.popen.side_effect = [device, processes]
        host = monitor.probe_host()
        gpu = host["gpu"]
        self.assertEqual(gpu["scope"], "driver")
        self.assertEqual(gpu["devices"][0]["name"], "Test, GPU")
        self.assertEqual(gpu["devices"][0]["memory_used_bytes"], 640 * 2**20)
        self.assertEqual(gpu["devices"][0]["utilization_percent"], 34)
        self.assertEqual(gpu["processes"][0]["pid"], 42)
        self.assertEqual(gpu["processes"][0]["memory_used_bytes"], 23 * 2**20)
        self.assertIsNone(gpu["processes"][1]["memory_used_bytes"])
        self.assertIn("memory_used_bytes", gpu["processes"][1]["reasons"])
        self.assertEqual(self.popen.call_count, 2)
        for call, child in zip(self.popen.call_args_list, (device, processes)):
            self.assertIsInstance(call.args[0], list)
            self.assertFalse(call.kwargs.get("shell", False))
            self.assertEqual(call.kwargs["env"], {"LC_ALL": "C"})
            self.assertLessEqual(child.communicate.call_args.kwargs["timeout"], 1.0)
        json.dumps(host, allow_nan=False)

    def test_job_uses_no_pid_inference_or_per_job_device_totals(self):
        self.popen.return_value = self.child(_DEVICE)
        result = monitor.sample_job(self.path, include_gpu=True)
        gpu = result["gpu"]
        self.assertEqual(gpu["scope"], "driver")
        self.assertEqual(gpu["devices"][0]["memory_used_bytes"], 640 * 2**20)
        self.assertIsNone(gpu["job_memory_used_bytes"])
        self.assertIn("job_memory_used_bytes", gpu["reasons"])
        self.assertNotIn("processes", gpu)
        self.popen.assert_called_once()
        self.assertEqual(self.popen.call_args.args[0][1], monitor._DEVICE_QUERY)
        self.assertFalse(set(monitor._EXTRA_FIELDS).intersection(gpu["devices"][0]))

    def test_host_gpu_optional_readings_keep_units_zero_and_missing_values(self):
        data = (f'0, {_UUID}, "Test, GPU", 8151, 0, 0, 37, 44, 19.50, [N/A]\n'
                "1, N/A, Other, 512, 128, 100, 0, 0, 0.00, 110.25\n").encode()
        self.popen.side_effect = [self.child(data), self.child(b"")]
        gpu = monitor._gpu()
        self.assertEqual(self.popen.call_count, 2)
        self.assertEqual(self.popen.call_args_list[0].args[0][1],
                         "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,"
                         "utilization.memory,temperature.gpu,power.draw,power.limit")
        first, second = gpu["devices"]
        self.assertEqual(first["name"], "Test, GPU")
        self.assertEqual(first["memory_total_bytes"], 8151 * 2**20)
        self.assertEqual(first["memory_used_bytes"], 0)
        self.assertEqual(first["utilization_percent"], 0)
        self.assertEqual(first["memory_utilization_percent"], 37)
        self.assertEqual(first["temperature_celsius"], 44)
        self.assertEqual(first["power_draw_watts"], 19.5)
        self.assertIsNone(first["power_limit_watts"])
        self.assertEqual(first["reasons"], {"power_limit_watts": "unsupported GPU field"})
        for field in ("memory_utilization_percent", "temperature_celsius", "power_draw_watts"):
            self.assertEqual(second[field], 0)
        self.assertEqual(second["power_limit_watts"], 110.25)
        self.assertIsNone(gpu["processes"])
        self.assertEqual(gpu["reasons"]["processes"], "no rows reported")

    def test_unusable_optional_values_leave_the_complete_base_row(self):
        for extra in ("N/A, [Not Supported], [Unknown], [Not Available]",
                      "101, 256, NaN, +Inf", "-1, -5, -3.2, 1e6",
                      "1.2, 30 C, 10.2W, 99999999999", "12, 45"):
            with self.subTest(extra=extra):
                raw = f"0, {_UUID}, GPU, 8192, 640, 34, {extra}\n".encode()
                self.popen.side_effect = [self.child(raw), self.child(b"")]
                gpu = monitor._gpu()
                row, = gpu["devices"]
                self.assertEqual(row["memory_used_bytes"], 640 * 2**20)
                self.assertEqual(row["utilization_percent"], 34)
                for key in monitor._EXTRA_FIELDS:
                    self.assertIsNone(row[key])
                    self.assertIn(key, row["reasons"])
                json.dumps(gpu, allow_nan=False)

    def test_unrecognized_extended_query_retries_once_with_remaining_device_budget(self):
        rejected = self.child(b"untrusted driver diagnostic", rc=2)
        fallback = self.child(_DEVICE)
        processes = self.child(b"")
        self.popen.side_effect = [rejected, fallback, processes]
        clock = [10, 10.05, 10.1, 10.2, 10.5, 10.6, 10.75, 11.1, 11.2, 11.3]
        with patch.object(monitor.time, "monotonic", side_effect=clock):
            gpu = monitor._gpu()
        self.assertEqual([call.args[0][1] for call in self.popen.call_args_list],
                         [monitor._HOST_DEVICE_QUERY, monitor._DEVICE_QUERY, monitor._PROCESS_QUERY])
        fallback.communicate.assert_called_once_with(timeout=0.25)
        row, = gpu["devices"]
        self.assertEqual(row["utilization_percent"], 34)
        for field in monitor._EXTRA_FIELDS:
            self.assertIsNone(row[field])
            self.assertEqual(row["reasons"][field], "extended GPU query failed")
        self.assertNotIn("untrusted", json.dumps(gpu))

    def test_no_retry_or_process_probe_after_device_budget_expires(self):
        self.popen.return_value = self.child(b"", rc=2)
        with patch.object(monitor.time, "monotonic", side_effect=[5, 5.1, 5.2, 5.3, 6]):
            gpu = monitor._gpu()
        self.popen.assert_called_once()
        self.assertIsNone(gpu["devices"])
        self.assertIn("timed out", gpu["reasons"]["devices"])
        self.assertIn("skipped", gpu["reasons"]["processes"])
        self.assertFalse(monitor._GPU_LOCK.locked())

    def test_base_query_timeout_reaps_only_the_fallback_and_skips_processes(self):
        rejected = self.child(b"", rc=2)
        fallback = self.child(b"", rc=None)
        fallback.communicate.side_effect = subprocess.TimeoutExpired("nvidia-smi", 1.0)
        fallback.wait.return_value = -9
        self.popen.side_effect = [rejected, fallback]
        gpu = monitor._gpu()
        self.assertIsNone(gpu["devices"])
        self.assertIn("skipped", gpu["reasons"]["processes"])
        self.assertEqual(self.popen.call_count, 2)
        self.finish_reaper()
        rejected.kill.assert_not_called()
        fallback.kill.assert_called_once_with()
        fallback.stdout.close.assert_called_once_with()
        fallback.wait.assert_called_once_with(timeout=monitor._GPU_TIMEOUT)

    def finish_reaper(self):
        thread = monitor._GPU_PENDING.thread
        if thread is not None:
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())

    def test_fallback_cleanup_faults_block_overlap_then_recover(self):
        for fault in ("start", "kill", "close", "wait", "poll", "combined"):
            with self.subTest(fault=fault):
                rejected = self.child(b"", rc=2)
                expired = self.child(b"", rc=None)
                recovered = self.child(_DEVICE)
                self.popen.reset_mock()
                self.popen.side_effect = [rejected, expired, recovered]
                expired.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
                expired.wait.side_effect = subprocess.TimeoutExpired("fixture", 0)
                expired.poll.return_value = None
                if fault in ("kill", "combined"):
                    expired.kill.side_effect = PermissionError()
                if fault in ("close", "combined"):
                    expired.stdout.close.side_effect = [OSError(), None]
                if fault in ("wait", "combined"):
                    expired.wait.side_effect = OSError()
                if fault in ("poll", "combined"):
                    expired.poll.side_effect = OSError()

                if fault in ("start", "combined"):
                    with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
                        gpu = monitor._gpu()
                    expired.wait.assert_called_once_with(timeout=0)
                else:
                    gpu = monitor._gpu()
                    self.finish_reaper()
                    expired.wait.assert_called_once_with(timeout=monitor._GPU_TIMEOUT)
                self.assertIsNone(gpu["devices"])
                self.assertIn("timed out", gpu["reasons"]["devices"])
                self.assertIn("skipped", gpu["reasons"]["processes"])
                rejected.kill.assert_not_called()
                expired.kill.assert_called_once_with()
                expired.stdout.close.assert_called_once_with()
                self.assertFalse(monitor._GPU_LOCK.locked())

                # A free lock or a finished reaper alone does not mean the
                # driver exited. Subsequent observations cannot spawn helpers.
                with patch.object(threading.Thread, "start") as start:
                    self.assertIn("busy", monitor._gpu()["reasons"]["devices"])
                    self.assertIn("busy", monitor._gpu(job=True)["reasons"]["devices"])
                    start.assert_not_called()
                self.assertEqual(self.popen.call_count, 2)
                self.assertIs(monitor._GPU_PENDING.process, expired)
                if fault in ("close", "combined"):
                    self.assertEqual(expired.stdout.close.call_count, 2)
                if fault in ("poll", "combined"):
                    self.assertEqual(expired.wait.call_args.kwargs["timeout"], 0)

                expired.poll.side_effect = None
                expired.poll.return_value = 0
                fresh = monitor._gpu(job=True)
                self.assertEqual(fresh["devices"][0]["utilization_percent"], 34)
                self.assertIsNone(monitor._GPU_PENDING)
                self.assertEqual(self.popen.call_count, 3)
                expired.kill.assert_called_once_with()
                recovered.kill.assert_not_called()

    def test_recovery_uses_remaining_budget_or_defers_the_new_probe(self):
        for after_poll in (9.7, 10.0):
            with self.subTest(after_poll=after_poll):
                expired = self.child(b"", rc=None)
                expired.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
                expired.wait.side_effect = OSError()
                expired.poll.return_value = -9
                fresh = self.child(_DEVICE)
                self.popen.reset_mock()
                self.popen.side_effect = [expired, fresh]
                with patch.object(threading.Thread, "start", side_effect=RuntimeError()):
                    monitor._gpu(job=True)
                with patch.object(monitor.time, "monotonic", side_effect=[9, after_poll, 9.75]):
                    result = monitor._gpu(job=True)
                self.assertIsNone(monitor._GPU_PENDING)
                if after_poll == 10.0:
                    self.assertIn("busy", result["reasons"]["devices"])
                    self.popen.assert_called_once()
                    result = monitor._gpu(job=True)
                else:
                    fresh.communicate.assert_called_once_with(timeout=0.25)
                self.assertEqual(result["devices"][0]["utilization_percent"], 34)

    def test_interrupt_survives_cleanup_failures_and_pending_child_is_retained(self):
        child = self.child(b"", rc=None)
        child.communicate.side_effect = KeyboardInterrupt()
        child.kill.side_effect = OSError()
        child.stdout.close.side_effect = OSError()
        child.wait.side_effect = [OSError(), -9]
        child.poll.side_effect = OSError()
        self.popen.side_effect = [child, self.child(_DEVICE)]
        with patch.object(threading.Thread, "start", side_effect=RuntimeError()):
            with self.assertRaises(KeyboardInterrupt):
                monitor._gpu()
        self.assertFalse(monitor._GPU_LOCK.locked())
        self.assertIs(monitor._GPU_PENDING.process, child)
        child.wait.assert_called_once_with(timeout=0)
        self.assertEqual(monitor._gpu(job=True)["devices"][0]["utilization_percent"], 34)
        self.assertIsNone(monitor._GPU_PENDING)
        child.kill.assert_called_once_with()

    def test_missing_reaper_thread_preserves_host_readings_until_gpu_recovers(self):
        expired = self.child(b"", rc=None)
        expired.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
        expired.wait.side_effect = subprocess.TimeoutExpired("fixture", 0)
        expired.poll.side_effect = [None, -9]
        self.popen.side_effect = [self.child(b"", rc=2), expired, self.child(_DEVICE), self.child(b"")]
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")) as start, \
                patch.object(monitor.time, "sleep"):
            timeout = monitor.probe_host()
            pending = monitor.probe_host()
            self.assertEqual(self.popen.call_count, 2)
            fresh = monitor.probe_host()
        for host in (timeout, pending, fresh):
            self.assertEqual(host["memory_total_bytes"], 2048 * 1024)
            self.assertEqual(host["tasks_current"], 512)
        self.assertIn("timed out", timeout["gpu"]["reasons"]["devices"])
        self.assertIn("busy", pending["gpu"]["reasons"]["devices"])
        self.assertEqual(fresh["gpu"]["devices"][0]["memory_used_bytes"], 640 * 2**20)
        self.assertEqual(self.popen.call_count, 4)
        start.assert_called_once_with()

    def test_explicit_device_zero_vs_unsupported_and_no_process_rows(self):
        data = (f"0, {_UUID}, A, 8000, 0, 0\n"
                "1, N/A, B, [N/A], [Not Supported], N/A\n").encode()
        self.popen.side_effect = [self.child(data), self.child(b"")]
        gpu = monitor._gpu()
        first, second = gpu["devices"]
        for key in ("memory_used_bytes", "utilization_percent"):
            self.assertEqual(first[key], 0)
            self.assertIsNone(second[key])
            self.assertIn(key, second["reasons"])
        self.assertIsNone(second["memory_total_bytes"])
        self.assertIsNone(gpu["processes"])
        self.assertIn("no rows", gpu["reasons"]["processes"])

    def test_nonzero_exit_and_malformed_csv_never_report_zero(self):
        for output in (b"warning", b"0,1,2", b'0,"bad,quote', b"\xff"):
            with self.subTest(output=output):
                self.popen.side_effect = [self.child(output), self.child(b"0,0,0", rc=9)]
                gpu = monitor._gpu()
                self.assertIsNone(gpu["devices"])
                self.assertIsNone(gpu["processes"])
                self.assertIn("invalid", gpu["reasons"]["devices"])
                self.assertIn("exited 9", gpu["reasons"]["processes"])

    def test_invalid_gpu_numbers_and_process_ids(self):
        self.popen.side_effect = [
            self.child(b"-4, bogus, X, 500, 501, 101\n1, bogus, Y, 0, NaN, 1.5\n"),
            self.child(b"unknown, -1, -2\nunknown, 0, 1e10\n"),
        ]
        gpu = monitor._gpu()
        for row in gpu["devices"]:
            for key in ("gpu_uuid", "memory_used_bytes", "utilization_percent"):
                self.assertIsNone(row[key])
        for row in gpu["processes"]:
            self.assertIsNone(row["pid"])
            self.assertIsNone(row["memory_used_bytes"])
        json.dumps(gpu, allow_nan=False)

    def test_timeout_skips_process_query_and_reaps_without_blocking(self):
        self.enterContext(patch.object(monitor, "_GPU_TIMEOUT", 0.05))
        child = self.popen.return_value
        child.communicate.side_effect = subprocess.TimeoutExpired("nvidia-smi", 1.0)
        release = threading.Event()
        child.poll.return_value = None

        def delayed_wait(*, timeout):
            if not release.wait(timeout):
                raise subprocess.TimeoutExpired("fixture", timeout)
            return -9

        child.wait.side_effect = delayed_wait
        try:
            gpu = monitor._gpu()
            self.assertIsNone(gpu["devices"])
            self.assertIn("timed out", gpu["reasons"]["devices"])
            self.assertIsNone(gpu["processes"])
            self.assertIn("skipped", gpu["reasons"]["processes"])
            child.kill.assert_called_once_with()
            child.stdout.close.assert_called_once_with()
            # A second sampling cycle cannot pile up another blocked driver command.
            second = monitor._gpu()
            self.assertIsNone(second["devices"])
            self.assertIn("busy", second["reasons"]["devices"])
            self.popen.assert_called_once()
        finally:
            release.set()
            self.finish_reaper()
        child.wait.assert_called_once_with(timeout=0.05)
        child.poll.return_value = -9
        self.popen.return_value = self.child(_DEVICE)
        self.assertEqual(monitor._gpu(job=True)["devices"][0]["utilization_percent"], 34)

    def test_cleanup_wait_and_query_share_one_deadline(self):
        self.popen.return_value = self.child(_DEVICE)
        with patch.object(monitor.time, "monotonic", side_effect=[9.0, 9.7, 9.75]):
            gpu = monitor._gpu(job=True)
        self.assertEqual(gpu["devices"][0]["memory_used_bytes"], 640 * 2**20)
        self.popen.return_value.communicate.assert_called_once_with(timeout=0.25)

    def test_failed_start_releases_lock_and_preserves_other_query(self):
        self.popen.side_effect = [PermissionError(), self.child(f"{_UUID}, 7, 15".encode())]
        gpu = monitor._gpu()
        self.assertIsNone(gpu["devices"])
        self.assertIn("cannot run", gpu["reasons"]["devices"])
        self.assertEqual(gpu["processes"][0]["pid"], 7)


class RenderTests(Fixture):
    def test_snapshot_is_plain_text_and_uses_unknown_marker(self):
        snapshot = self.sample()
        job = {"sample": snapshot, "job_id": "a0123", "name": "one\n\x1b[31m", "lifecycle": "unit_started"}
        host = {"wsl": True, "cpu_percent_all_cores": 16,
                "gpu": {"devices": [{"name": "GPU", "memory_total_bytes": 2**30}]}}
        table = monitor.render_status([job], host)
        self.assertIn("WSL", table)
        self.assertIn("GPU (shared)", table)
        self.assertIn("VRAM ?/1024 MiB", table)
        self.assertNotIn("\x1b", table)
        self.assertEqual(len(table.splitlines()), 4)
        self.assertIn("a0123", table)
        self.assertIn("unit_started", table)
        self.assertIn("?", table.splitlines()[-1])
        self.assertIn("8.0", table.splitlines()[-1])
        self.assertIn("12", table.splitlines()[-1])
        self.popen.assert_not_called()

    def test_conflicting_receipt_cannot_project_success_or_usage(self):
        row = {"job_id": "bad", "record_consistent": False, "receipt": {"outcome": "succeeded"},
               "status": "succeeded", "sample": {"available": True, "tasks_current": 999}}
        original = json.dumps(row, sort_keys=True)
        table = monitor.render_status([row])
        self.assertIn("inconsistent", table)
        self.assertNotIn("succeeded", table)
        self.assertNotIn("999", table)
        self.assertEqual(json.dumps(row, sort_keys=True), original)

    def test_incomplete_and_finished_records(self):
        self.assertIn("No jobs", monitor.render_status([]))
        table = monitor.render_status([
            {"job_id": "old", "lifecycle": "stale", "receipt": None, "sample": None},
            {"job_id": "done", "receipt": {"outcome": "success"}, "sample": {"available": False}},
            {"job_id": "gone", "sample": {"available": False, "tasks_current": 999}},
        ])
        self.assertIn("stale", table)
        self.assertIn("success", table)
        self.assertIn("unavailable", table)
        self.assertNotIn("999", table)
