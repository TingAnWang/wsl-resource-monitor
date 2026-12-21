"""Dashboard GPU stream tests with fake loop children, a fake clock and a fake nvidia-smi. No GPU."""

from functools import partial
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import Mock, patch

from delta_resource import dashboard, gpu_stream, monitor, sampling

if __package__:
    from . import test_sampling_backoff as backoff
else:
    import test_sampling_backoff as backoff

PRIVATE = "private-driver-text"
EXTENDED = ("--query-gpu=count,power.draw,index,uuid,name,memory.total,memory.used,utilization.gpu,"
            "utilization.memory,temperature.gpu,power.draw,power.limit")
BASIC_POWER = "--query-gpu=count,power.draw,index,uuid,name,memory.total,memory.used,utilization.gpu"
BASIC = "--query-gpu=count,index,uuid,name,memory.total,memory.used,utilization.gpu"


def device(index, utilization, *, basic=False):
    text = f"{index}, GPU-aaaaaaaa-bbbb-cccc-dddd-{index + 1:012x}, Test GPU, 8192, 640, {utilization}"
    return text + ("" if basic else ", 3, 45, 20.5, 80")


def row(index, utilization, count=1, *, basic=False, lead=None):
    # The extended and basic-power stream queries lead with an extra power.draw column.
    lead = "21.25" if lead is None and not basic else lead
    return f"{count}, " + ("" if lead is None else f"{lead}, ") + device(index, utilization, basic=basic) + "\n"


class FakeProcess:
    """A pipe that the test writes, and a kill that the test can make ineffective."""

    pid = 0  # /proc/0/stat does not exist.

    def __init__(self, args, *, dies=True, reapable=True):
        self.args = args
        reader, self.writer = os.pipe()
        self.stdout = os.fdopen(reader, "rb", buffering=0)
        self.returncode = self.code = None
        self.dies = dies
        self.reapable = reapable  # False: the pipe closed, but the exit status is not reapable yet.
        self.kills = 0

    def write(self, text):
        os.write(self.writer, text.encode())

    def exit(self, code):
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None
        if self.code is None:
            self.code = code

    def kill(self):
        self.kills += 1
        if self.dies:
            self.exit(-9)

    def poll(self):
        if self.returncode is None and self.reapable:
            self.returncode = self.code
        return self.returncode


class StreamFixture(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.children, self.plan = [], []
        self.which = self.enterContext(patch.object(shutil, "which", return_value="/fixture/nvidia-smi"))
        self.enterContext(patch.object(monitor, "_GPU_LOCK", threading.Lock()))
        self.enterContext(patch.object(monitor, "_GPU_PENDING", None))
        self.enterContext(patch.object(gpu_stream, "_stamp", lambda: f"t{self.now}"))
        self.oneshot = self.enterContext(patch.object(monitor, "_gpu"))
        self.stream = self.new(2)

    def spawn(self, command):
        options = self.plan.pop(0) if self.plan else {}
        if isinstance(options, BaseException):
            raise options
        child = FakeProcess(command, **options)
        self.addCleanup(child.exit, 0)  # Unblock any reader left by a failing assertion.
        self.children.append(child)
        return child

    def new(self, interval):
        stream = gpu_stream.GpuStream(sampling.Source(interval), lambda: self.now, dashboard._gpu_devices,
                                      interval, spawn=self.spawn)
        self.addCleanup(stream.close)
        return stream

    def tick(self, now):
        # The sampler's order: collect, host hook, then collect if nothing was published.
        self.now = now
        before = self.stream.source
        self.stream.collect()
        self.stream(include_gpu_processes=False)
        if self.stream.source is before:
            self.stream.collect()
        return self.stream.source

    def wait(self, predicate, child=None):
        child = child or self.stream._child
        with child.condition:
            self.assertTrue(child.condition.wait_for(lambda: predicate(child), timeout=2))

    def emit(self, at, *rows):
        self.now = at
        child = self.stream._child
        expected = child.samples + 1
        child.process.write("".join(rows))
        self.wait(lambda c: c.samples >= expected or c.invalid)

    def end(self, process, code):
        process.exit(code)
        child = self.stream._child
        if child is not None and child.process is process:
            self.wait(lambda c: c.ended)
        else:
            self.assertTrue(process.writer is None)

    def wait_oneshot(self):
        # Until the worker's answer is ready or the sampler has already taken it.
        probe = self.stream._oneshot
        with probe._condition:
            self.assertTrue(probe._condition.wait_for(
                lambda: not probe.in_flight or probe._result is not None, timeout=2))

    def utilization(self):
        return [device["utilization_percent"] for device in self.stream.devices]


class StreamStates(StreamFixture):
    def test_period_budget_and_command_follow_the_interval(self):
        for interval, period, budget in ((0.1, 0.25, 5), (0.5, 0.25, 5), (2, 0.5, 5), (10, 2.5, 5),
                                         (16, 4, 8), (20, 5, 10), (60, 5, 10)):
            stream = self.new(interval)
            self.assertEqual((stream.period, stream.budget), (period, budget))
        self.tick(0)
        self.assertEqual(self.children[0].args, ["/fixture/nvidia-smi", EXTENDED, "--format=csv,noheader,nounits",
                                                 "-lms", "500"])
        self.assertEqual(gpu_stream._EXTENDED, EXTENDED)
        self.assertEqual(monitor._HOST_DEVICE_QUERY, EXTENDED.replace("count,power.draw,", ""))  # One-shot unchanged.
        self.assertEqual(self.which.call_args.kwargs, {"path": "/usr/lib/wsl/lib:/usr/bin:/usr/local/bin"})

    def test_normal_rows_publish_the_newest_sample_once_with_its_arrival_time(self):
        self.assertEqual(self.stream.mode, "stream")
        waiting = self.tick(0)
        self.assertEqual((waiting.status, waiting.sequence), ("waiting", 0))
        self.assertTrue(self.stream.in_flight)
        self.assertEqual(self.stream.devices, [])
        self.assertEqual(self.tick(0.2), waiting)
        self.emit(0.4, row(0, 10))
        first = self.tick(2)
        self.assertEqual((first.status, first.sequence, first.started, first.timestamp), ("ok", 1, 0.4, "t0.4"))
        self.assertFalse(self.stream.in_flight)
        self.assertEqual(self.utilization(), [10])
        self.emit(2.5, row(0, 20))
        self.emit(3.5, row(0, 30))
        second = self.tick(4)
        self.assertEqual((second.sequence, second.started), (2, 3.5))
        self.assertEqual(self.utilization(), [30])  # 20 was superseded, never published.
        self.assertIs(self.tick(4.9), second)  # Nothing new: cached rows, no new attempt.
        self.assertEqual(self.utilization(), [30])
        self.emit(5, row(0, 0))
        zero = self.tick(6)
        self.assertEqual((zero.status, zero.sequence), ("ok", 3))
        self.assertEqual(self.utilization(), [0])  # A measured zero stays a zero.
        self.emit(6.5, row(0, "[N/A]"))
        unsupported = self.tick(8)
        self.assertEqual(unsupported.status, "partial")
        self.assertEqual(self.utilization(), [None])
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.children[0].kills, 0)

    def test_multi_gpu_rows_are_grouped_by_count_and_increasing_index(self):
        self.tick(0)
        self.emit(0.5, row(0, 10, 2), row(1, 11, 2))
        self.tick(2)
        self.assertEqual([d["index"] for d in self.stream.devices], [0, 1])
        self.assertEqual(self.utilization(), [10, 11])
        self.assertEqual(len({d["device_key"] for d in self.stream.devices}), 2)
        # A changed count starts a new group. The old incomplete one is dropped.
        self.emit(2.5, row(0, 50, 2), row(0, 60, 1))
        self.tick(4)
        self.assertEqual(self.utilization(), [60])
        self.assertEqual(self.stream.source.status, "ok")

    def test_a_missing_row_never_merges_two_iterations(self):
        # Review concern 4: iteration B loses one row. Rows of B and C must never form one reading.
        for lost, kept in ((0, 1), (1, 0)):
            with self.subTest(lost=lost):
                self.stream = self.new(2)
                self.tick(0)
                self.emit(0.5, row(0, 10, 2), row(1, 11, 2))
                self.assertEqual(self.tick(2).status, "ok")
                child = self.stream._child
                child.process.write(row(kept, 20 + kept, 2))  # Iteration B without GPU `lost`.
                self.emit(3.5, row(0, 30, 2), row(1, 31, 2))  # Iteration C.
                self.assertEqual(self.tick(4).sequence, 2)
                self.assertEqual(self.utilization(), [30, 31])
                self.assertEqual(child.samples, 2)
        # Rows out of index order are not one iteration either.
        child.process.write(row(1, 41, 2) + row(0, 40, 2))
        self.wait(lambda c: c.partial)
        self.assertEqual(child.samples, 2)

    def test_partial_groups_are_never_published_and_only_partial_groups_are_invalid(self):
        self.tick(0)
        self.emit(0.5, row(0, 1, 2), row(0, 2, 2), row(1, 3, 2))
        self.tick(2)
        self.assertEqual(self.utilization(), [2, 3])
        child = self.stream._child
        child.process.write(row(0, 4, 2) + row(0, 5, 2))
        self.wait(lambda c: c.partial)
        self.assertEqual(self.tick(4).sequence, 1)
        failed = self.tick(6)
        self.assertEqual((failed.status, failed.warnings, failed.sequence), ("error", (gpu_stream._INVALID,), 2))
        self.assertEqual(self.stream.devices, [])
        self.assertEqual(self.children[0].kills, 1)

    def test_stall_is_a_gap_then_the_stream_restarts_under_backoff(self):
        self.tick(0)
        self.emit(0.5, row(0, 10))
        self.tick(2)
        self.assertIs(self.tick(5.4), self.stream.source)
        self.assertEqual(self.stream.source.sequence, 1)
        reader = self.stream._child
        failed = self.tick(5.6)
        self.assertEqual((failed.status, failed.warnings), ("error", (gpu_stream._TIMEOUT,)))
        self.assertEqual((failed.sequence, failed.started, failed.timestamp), (2, 5.6, "t5.6"))
        self.assertEqual(failed.report(5.6)["retry_after_seconds"], 2)
        self.assertEqual(self.stream.devices, [])
        self.assertFalse(self.stream.in_flight)
        stalled = self.children[0]
        self.assertEqual(stalled.kills, 1)
        reader.join(2)  # The kill closes the pipe. Exit is confirmed at the next poll.
        self.assertIs(self.tick(7), failed)
        self.assertEqual(len(self.children), 1)
        self.assertIs(self.tick(7.6), failed)
        self.assertIsNone(self.stream._retained)
        self.assertEqual(len(self.children), 2)
        self.assertTrue(self.stream.in_flight)
        self.assertEqual(self.children[1].args[1], EXTENDED)
        self.emit(8, row(0, 20))
        recovered = self.tick(9.6)
        self.assertEqual((recovered.status, recovered.sequence, recovered.failures), ("ok", 3, 0))
        self.assertIsNone(recovered.retry_at)
        self.assertEqual(self.stream._barren, 0)

    def test_slow_first_row_stays_in_flight_within_the_budget(self):
        for when in (0, 2, 4):
            source = self.tick(when)
            self.assertEqual((source.status, source.sequence), ("waiting", 0))
            self.assertTrue(self.stream.in_flight)
        self.emit(4.9, row(0, 10))
        late = self.tick(6)  # Past the budget, but a complete sample arrived first.
        self.assertEqual((late.status, late.started), ("ok", 4.9))
        self.stream = self.new(2)
        for when in (0, 2, 4):
            self.tick(when)
        failed = self.tick(6)
        self.assertEqual((failed.status, failed.warnings), ("error", (gpu_stream._TIMEOUT,)))
        self.assertEqual(self.stream._barren, 1)
        self.assertFalse(self.stream._trial)

    def test_exit_after_readings_publishes_the_last_sample_then_a_gap(self):
        self.tick(0)
        self.emit(0.5, row(0, 10))
        self.tick(2)
        first = self.children[0]
        self.emit(2.5, row(0, 20))
        self.end(first, 1)
        self.assertEqual(self.tick(4).sequence, 2)
        self.assertEqual(self.utilization(), [20])
        failed = self.tick(6)
        self.assertEqual((failed.status, failed.warnings), ("unavailable", ("Shared GPU readings are unavailable.",)))
        self.assertEqual(self.stream.devices, [])
        self.assertIsNone(self.stream._child)
        self.assertIsNone(self.stream._retained)
        self.assertFalse(self.stream._trial)  # It had produced usable readings.
        self.assertEqual(first.kills, 0)
        self.tick(8)
        self.assertEqual([c.args[1] for c in self.children], [EXTENDED, EXTENDED])

    def test_garbage_or_overlong_output_while_streaming_is_invalid(self):
        for garbage in (f"{PRIVATE}\n".encode(), b"x" * 5000, b"1, 0, too, few\n", b"1, \xff\n",
                        ("0" + row(0, 1)[1:]).encode(), ("65" + row(0, 1)[1:]).encode(),
                        row(0, 1).replace(" 0,", " [N/A],", 1).encode(),
                        # A missing or malformed lead power column.
                        row(0, 1, basic=True).encode(), b"1\n", b"1, 21.25\n",
                        *(row(0, 1, lead=lead).encode() for lead in ("", "12abc", "-1", "GPU-1", '"x', "1.2.3"))):
            with self.subTest(garbage=garbage[:20]):
                self.stream = self.new(2)
                self.tick(0)
                self.emit(0.5, row(0, 10))
                self.tick(2)
                child = self.stream._child
                os.write(child.process.writer, garbage)
                self.wait(lambda c: c.invalid)
                failed = self.tick(4)
                self.assertEqual((failed.status, failed.warnings), ("error", (gpu_stream._INVALID,)))
                self.assertNotIn(PRIVATE, json.dumps(failed.report(4)))
                self.assertEqual(child.process.kills, 1)
                self.assertEqual(self.stream.devices, [])

    def test_lead_power_column_is_checked_then_dropped_and_never_published(self):
        self.tick(0)
        for when, lead in ((0.5, "99.5"), (2.5, "[N/A]"), (4.5, "[Unknown Error]"), (6.5, "0")):
            with self.subTest(lead=lead):
                self.emit(when, row(0, 40, lead=lead))
                source = self.tick(when + 1.5)
                self.assertEqual(source.status, "ok")
                device, = self.stream.devices
                # The published power is the in-place column, never the lead.
                self.assertEqual((device["index"], device["utilization_percent"], device["power_draw_watts"],
                                  device["power_limit_watts"], device["temperature_celsius"]), (0, 40, 20.5, 80, 45))
        self.assertEqual(self.children[0].kills, 0)

    def test_legacy_rejection_steps_down_the_basic_loops_in_the_same_attempt(self):
        self.tick(0)
        extended = self.children[0]
        extended.write(f'Field "power.limit" is not a valid field to query. {PRIVATE}\n')
        self.wait(lambda c: c.invalid)
        self.assertEqual(self.tick(0.5).sequence, 0)  # Rejection text alone waits for the exit status.
        self.assertEqual(extended.kills, 0)
        self.end(extended, 2)
        self.assertEqual(self.tick(2).sequence, 0)
        self.assertTrue(self.stream.in_flight)
        powered = self.children[1]
        self.assertEqual(powered.args[1], BASIC_POWER)  # The power read stays first.
        powered.write(f'Field "power.draw" is not a valid field to query. {PRIVATE}\n')
        self.wait(lambda c: c.invalid)
        self.assertEqual(self.tick(2.5).sequence, 0)  # A lower level remains: wait for the status.
        self.end(powered, 2)
        self.assertEqual(self.tick(2.6).sequence, 0)
        basic = self.children[2]
        self.assertEqual(basic.args[1], BASIC)
        self.emit(2.8, row(0, 30, basic=True))
        result = self.tick(4)
        self.assertEqual((result.status, result.sequence, result.failures), ("ok", 1, 0))
        reading, = self.stream.devices
        self.assertEqual(reading["utilization_percent"], 30)
        self.assertTrue(all(reading[field] is None for field in monitor._EXTRA_FIELDS))
        rows = monitor._basic_rows(monitor._gpu_rows(device(0, 30, basic=True).encode(), monitor._DEVICE_FIELDS))
        self.assertEqual(rows[0]["reasons"]["temperature_celsius"], "extended GPU query failed")
        basic.write(row(0, 31, basic=True, lead="21.25"))  # The plain basic query has no lead column.
        self.wait(lambda c: c.invalid)
        self.assertEqual(self.tick(6).warnings, (gpu_stream._INVALID,))

    def test_basic_loop_led_by_power_publishes_basic_rows(self):
        self.tick(0)
        self.end(self.children[0], 2)
        self.tick(1)
        self.emit(1.5, row(0, 30, basic=True, lead="13.5"))
        self.assertEqual(self.tick(2).status, "ok")
        reading, = self.stream.devices
        self.assertEqual((reading["utilization_percent"], reading["power_draw_watts"]), (30, None))

    def test_only_a_rejection_selects_a_basic_loop(self):
        # Review concern 1: a transient error status or a kill before the first row is a failure
        # under the Source backoff, and the retry starts from the extended query again.
        for code in (1, 9, 15, 255, -9):
            with self.subTest(code=code):
                self.stream = self.new(2)
                first = len(self.children)
                self.tick(0)
                self.end(self.children[first], code)
                failed = self.tick(2)
                self.assertEqual((failed.status, failed.sequence), ("unavailable", 1))
                self.assertEqual(len(self.children), first + 1)
                self.assertIsNone(self.stream._child)

    def test_a_degraded_loop_is_retired_and_the_extended_query_retried_on_a_bounded_backoff(self):
        # Review concern 1: a basic loop is never kept for the process lifetime.
        now, lifetimes = 0, []
        self.tick(now)
        for restart in range(8):
            self.end(self.children[-1], 2)  # Extended rejected.
            self.tick(now + 0.2)
            degraded = self.children[-1]
            self.assertEqual(degraded.args[1], BASIC_POWER)
            self.emit(now + 0.5, row(0, restart, basic=True, lead="9"))
            self.assertEqual(self.tick(now + 1).status, "ok")
            started, now = now + 0.5, now + 1
            while self.stream._child is not None and self.stream._child.process is degraded:
                self.assertLess(now, 20000)
                now += 2
                self.emit(now - 0.5, row(0, 50, basic=True, lead="9"))
                self.tick(now)
            lifetimes.append(now - started)
            if self.stream._retained is not None:
                self.stream._retained.join(2)  # The kill closes the pipe. Exit is confirmed at the next poll.
            self.assertEqual(degraded.kills, 1)
            self.assertEqual(self.stream.source.failures, 0)  # A planned restart is not a failure.
            self.tick(now + 0.1)
            self.assertEqual(self.children[-1].args[1], EXTENDED)
            self.assertTrue(self.stream.in_flight)
        self.assertEqual([round(t / 60) for t in lifetimes], [1, 2, 4, 8, 16, 32, 60, 60])
        # A usable extended reading resets the lifetime of the next degraded loop.
        self.emit(now + 0.5, row(0, 1))
        self.assertEqual(self.tick(now + 2).status, "ok")
        self.assertEqual((self.stream._upgrade_delay, self.stream._upgrade_at), (60, None))

    def test_a_planned_restart_waits_for_the_retired_child_without_a_gap(self):
        self.tick(0)
        self.end(self.children[0], 2)
        self.plan.append({"dies": False})
        self.tick(0.2)
        degraded = self.children[1]
        self.emit(0.5, row(0, 5, basic=True, lead="9"))
        published = self.tick(1)
        self.emit(61, row(0, 6, basic=True, lead="9"))
        # Lifetime over: the last reading is published, then the kill lands in a driver call.
        self.assertEqual(self.tick(61.5).sequence, 2)
        self.assertIs(self.stream._retained.process, degraded)
        for when in (62, 63, 66.5):
            self.assertEqual(self.tick(when).sequence, 2)  # Cached, no gap, no second child.
            self.assertEqual(len(self.children), 2)
            self.assertFalse(self.stream.in_flight)
        degraded.exit(-9)
        self.stream._retained.join(2)
        self.assertEqual(self.tick(66.6).sequence, 2)
        self.assertEqual(self.children[2].args[1], EXTENDED)
        self.assertTrue(self.stream.in_flight)
        # A retired child that outlives the budget is the usual pending failure.
        self.end(self.children[2], 2)
        self.plan.append({"dies": False})
        self.tick(67)
        self.emit(67.5, row(0, 7, basic=True, lead="9"))
        self.tick(69)
        stuck = self.children[3]
        now = 69
        while self.stream._retained is None:
            self.assertLess(now, 1000)
            now += 2
            self.emit(now - 0.5, row(0, 8, basic=True, lead="9"))
            self.tick(now)
        self.assertEqual(self.tick(now + 5).sequence, self.stream.source.sequence)
        busy = self.tick(now + 5.1)
        self.assertEqual((busy.status, busy.warnings), ("error", (gpu_stream._PENDING,)))
        stuck.exit(-9)
        self.stream._retained.join(2)
        self.assertIs(published.status, "ok")

    def test_end_of_output_waits_for_the_exit_status_within_the_budget(self):
        # Review concern 2: on the real driver a rejected query's pipe closes 1-3 ms before
        # its exit status can be reaped. That must not count as an exit without a status.
        self.plan.append({"reapable": False})
        self.tick(0)
        extended = self.children[0]
        extended.write(f'Field "power.limit" is not a valid field to query. {PRIVATE}\n')
        self.end(extended, 2)
        self.assertEqual(self.tick(0.1).sequence, 0)  # No gap, no basic child, no trial yet.
        self.assertEqual((len(self.children), self.stream._trial, extended.kills), (1, False, 0))
        self.assertTrue(self.stream.in_flight)
        extended.reapable = True
        self.assertEqual(self.tick(2).sequence, 0)
        self.assertEqual([c.args[1] for c in self.children], [EXTENDED, BASIC_POWER])
        self.assertFalse(self.stream._trial)
        self.emit(2.5, row(0, 30, basic=True, lead="[N/A]"))
        self.assertEqual(self.tick(4).status, "ok")
        # A status that never becomes reapable is a gap once the budget is spent, not a trial.
        self.stream = self.new(2)
        self.plan.append({"reapable": False})
        self.tick(10)
        self.end(self.children[2], 1)
        self.assertEqual(self.tick(14.9).sequence, 0)
        failed = self.tick(15.1)
        self.assertEqual((failed.status, failed.sequence), ("unavailable", 1))
        self.assertFalse(self.stream._trial)
        self.assertIs(self.stream._retained.process, self.children[2])
        self.children[2].reapable = True

    def test_missing_command_spawn_failure_and_reader_start_failure(self):
        self.which.return_value = None
        missing = self.tick(0)
        self.assertEqual((missing.status, missing.warnings), ("unavailable", (gpu_stream._MISSING,)))
        self.assertEqual(self.children, [])
        self.which.return_value = "/fixture/nvidia-smi"
        self.plan.append(FileNotFoundError(PRIVATE))
        failed = self.tick(2)
        self.assertEqual((failed.status, failed.warnings, failed.failures), ("unavailable", (gpu_stream._MISSING,), 2))
        with patch.object(threading.Thread, "start", side_effect=RuntimeError(PRIVATE)):
            worker = self.tick(6)
        self.assertEqual((worker.status, worker.warnings), ("error", ("GPU worker unavailable.",)))
        child = self.children[0]
        self.assertEqual(child.kills, 1)
        self.assertTrue(child.stdout.closed)
        self.assertIsNone(self.stream._retained)
        self.assertEqual(self.stream._barren, 0)
        self.tick(14)
        self.assertEqual(len(self.children), 2)
        self.emit(14.5, row(0, 1))
        self.assertEqual(self.tick(16).status, "ok")

    def test_one_shot_child_of_this_process_blocks_a_stream_start(self):
        pending = Mock(close_pending=True)
        pending.finished.return_value = False
        with patch.object(monitor, "_GPU_PENDING", pending):
            busy = self.tick(0)
        self.assertEqual((busy.status, busy.warnings), ("error", (gpu_stream._PENDING,)))
        self.assertEqual(self.children, [])
        with monitor._GPU_LOCK:
            self.assertEqual(self.tick(2).sequence, 2)
        self.assertEqual(self.children, [])


class StreamShutdown(StreamFixture):
    def test_shutdown_during_a_read_is_bounded_and_reaps_the_child(self):
        self.tick(0)
        child = self.stream._child
        child.process.write(row(0, 1)[:9])
        before = time.monotonic()
        self.stream.close()
        self.assertLess(time.monotonic() - before, 1.5)
        self.assertEqual(child.process.kills, 1)
        child.join(2)  # Usually done inside close(). A starved reader leaves the child retained.
        self.stream.collect()
        self.assertFalse(child.thread.is_alive())
        self.assertIsNone(self.stream._retained)
        self.stream.close()
        self.stream(include_gpu_processes=False)
        self.stream.collect()
        self.assertEqual(len(self.children), 1)

    def test_kill_without_effect_is_retained_and_blocks_a_second_child(self):
        self.plan.append({"dies": False})
        self.tick(0)
        self.emit(0.5, row(0, 10))
        self.tick(2)
        stuck = self.children[0]
        self.assertEqual(self.tick(6).warnings, (gpu_stream._TIMEOUT,))
        self.assertIs(self.stream._retained.process, stuck)
        for when in (8, 12):
            busy = self.tick(when)
            self.assertEqual((busy.status, busy.warnings), ("error", (gpu_stream._PENDING,)))
        self.assertEqual((busy.failures, len(self.children), stuck.kills), (3, 1, 1))
        self.assertFalse(self.stream.in_flight)
        self.assertIs(self.tick(19), busy)  # Backoff: no attempt and no extra kill.
        stuck.exit(-9)
        self.stream._retained.join(2)  # Deterministic: this child ignored the kill.
        self.tick(20)
        self.assertIsNone(self.stream._retained)
        self.assertEqual(len(self.children), 2)
        self.assertEqual(self.stream._barren, 0)  # Pending attempts are not starts.

    def test_close_waits_out_a_kill_that_lands_in_a_driver_call(self):
        # On the real driver a killed loop child was reaped up to 1.44 s later. close() waits for it.
        self.assertEqual(gpu_stream._CLOSE_WAIT, 2.0)
        self.plan.append({"dies": False})
        self.tick(0)
        child = self.stream._child
        late = threading.Timer(0.3, child.process.exit, (-9,))
        self.addCleanup(late.cancel)
        late.start()
        before = time.monotonic()
        self.stream.close()
        self.assertLess(time.monotonic() - before, 1.9)
        self.assertIsNone(self.stream._retained)
        self.assertEqual(child.process.returncode, -9)

    def test_close_with_a_child_that_ignores_kill_returns_at_its_bound_and_reaps_later(self):
        self.enterContext(patch.object(gpu_stream, "_CLOSE_WAIT", 0.3))
        self.plan.append({"dies": False})
        self.tick(0)
        child = self.stream._child
        before = time.monotonic()
        self.stream.close()
        self.assertLess(time.monotonic() - before, 1.3)
        self.assertIs(self.stream._retained, child)
        self.assertTrue(child.thread.is_alive())
        child.process.exit(-9)
        deadline = time.monotonic() + 2
        while child.process.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(child.process.returncode, -9)  # Reaped in the background, without a collect().
        child.join(2)
        self.stream.collect()
        self.assertIsNone(self.stream._retained)

    def test_an_interrupt_during_the_spawn_never_leaves_an_untracked_child(self):
        # Review concern 5. serve() maps SIGTERM, like SIGINT, to KeyboardInterrupt on the main thread.
        for number in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, number, signal.signal(number, signal.default_int_handler))
        spawn = self.spawn
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=signum):
                self.stream = self.new(2)

                def interrupted(command):
                    child = spawn(command)
                    signal.raise_signal(signum)  # Arrives right after the fork.
                    return child

                with patch.object(self.stream, "_spawn", interrupted), self.assertRaises(KeyboardInterrupt):
                    self.tick(0)
                child = self.children[-1]
                self.assertIs(self.stream._child.process, child)
                self.stream.close()
                self.assertEqual((child.kills, child.code), (1, -9))
                self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_an_interrupt_while_retiring_leaves_the_child_tracked(self):
        self.tick(0)
        self.emit(0.5, row(0, 1))
        self.tick(2)
        child = self.stream._child.process
        with patch.object(gpu_stream._Child, "kill", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.tick(8)  # A stall. The interrupt arrives before the kill.
        self.assertIs(self.stream._child.process, child)
        self.stream.close()
        self.assertEqual((child.kills, child.code), (1, -9))

    def test_an_interrupted_close_leaves_its_children_to_the_next_call(self):
        self.tick(0)
        child = self.stream._child.process
        kill, calls = gpu_stream._Child.kill, []

        def interrupted(tracked):
            calls.append(tracked)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return kill(tracked)

        with patch.object(gpu_stream._Child, "kill", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.stream.close()
            self.assertIsNone(child.code)
            before = time.monotonic()
            self.stream.close()
        self.assertLess(time.monotonic() - before, 0.4)  # A repeated call kills without waiting.
        self.assertEqual((child.kills, child.code), (1, -9))

    def test_kill_and_reaping_never_interleave(self):
        # The background reaper and a later close() can poll the same child from two threads.
        self.tick(0)
        child = self.stream._child
        reaping = []
        poll = child.process.poll

        def tracked_poll():
            reaping.append(child._reaping.locked())
            return poll()

        child.process.poll = tracked_poll
        child.process.kill = lambda: reaping.append(child._reaping.locked())
        child.kill()
        self.assertEqual(reaping, [True, True])

    def test_live_cpu_counts_only_unreaped_children(self):
        self.assertEqual(self.stream.live_cpu_seconds(), 0.0)
        cpu = self.enterContext(patch.object(gpu_stream, "_cpu_seconds", return_value=0.25))
        self.tick(0)
        first = self.children[0]
        self.assertEqual(self.stream.live_cpu_seconds(), 0.25)
        self.assertIsInstance(self.stream.live_cpu_seconds(), float)
        self.emit(0.5, row(0, 1))
        self.end(first, 1)
        cpu.return_value = 0.5  # Read while the exited child still awaits reaping.
        self.assertEqual(self.tick(2).status, "ok")
        self.assertEqual(self.tick(4).status, "unavailable")
        self.assertIsNone(self.stream._child)
        self.assertEqual(self.stream.live_cpu_seconds(), 0.0)
        self.assertEqual(self.stream.cpu_seconds(), 0.5)
        cpu.side_effect = OSError(PRIVATE)
        self.tick(6)
        self.assertEqual(self.stream.live_cpu_seconds(), 0.0)  # Unreadable: the last reading of a new child.
        self.assertEqual(self.stream.cpu_seconds(), 0.5)
        cpu.assert_called_with(0)


class OneShotFallback(StreamFixture):
    def setUp(self):
        super().setUp()
        self.answer = {"devices": monitor._gpu_rows(device(0, 77).encode(),
                                                    monitor._DEVICE_FIELDS + monitor._EXTRA_FIELDS)}
        self.release = threading.Event()
        self.release.set()
        self.addCleanup(self.release.set)

        def query(**kwargs):
            self.assertTrue(self.release.wait(2))
            return self.answer

        self.oneshot.side_effect = query

    def test_loop_exiting_by_itself_falls_back_to_a_working_oneshot(self):
        self.tick(0)
        self.end(self.children[0], 2)
        self.tick(2)  # Extended rejected: basic loop led by power in the same attempt.
        self.end(self.children[1], 2)
        self.tick(3)  # Rejected too: the plain basic loop in the same attempt.
        self.end(self.children[2], 2)
        failed = self.tick(4)
        self.assertEqual((failed.status, failed.sequence), ("unavailable", 1))
        self.assertTrue(self.stream._trial)
        self.assertEqual(self.stream.mode, "stream")
        self.release.clear()
        trial = self.tick(6)
        self.assertIs(trial, failed)
        self.assertTrue(self.stream.in_flight)
        self.assertEqual(self.stream.mode, "stream")
        self.release.set()
        self.wait_oneshot()
        result = self.tick(8)
        self.assertEqual((result.status, result.sequence, result.failures), ("ok", 2, 0))
        self.assertEqual(self.stream.mode, "oneshot")
        self.assertEqual(self.utilization(), [77])
        self.assertEqual(self.oneshot.call_args.kwargs, {"include_gpu_processes": False,
                                                          "dashboard": self.stream._oneshot._driver})
        for when in (10, 12, 14):
            self.tick(when)
            self.wait_oneshot()
        self.assertGreaterEqual(self.stream.source.sequence, 4)
        self.assertEqual(len(self.children), 3)
        self.assertEqual(self.oneshot.call_count, 4)
        self.assertEqual(self.stream.mode, "oneshot")

    def oneshot_mode(self):
        """One transient exit before the first row, then a working trial: one-shot mode at 6 s."""
        self.tick(0)
        self.end(self.children[0], 1)
        self.assertEqual(self.tick(2).status, "unavailable")
        self.assertTrue(self.stream._trial)
        self.tick(4)
        self.wait_oneshot()
        self.assertEqual(self.tick(6).status, "ok")
        self.assertEqual(self.stream.mode, "oneshot")
        return 6

    def until_stream_retry(self, now):
        count = len(self.children)
        while len(self.children) == count:
            self.assertLess(now, 10000)
            now += 2
            self.tick(now)
            if self.stream._probe_active:
                self.wait_oneshot()
        return now

    def test_oneshot_mode_retries_the_stream_after_a_bounded_delay(self):
        # Review concern 3: one transient failure and one working trial no longer select one-shot for good.
        now = self.until_stream_retry(self.oneshot_mode())
        self.assertEqual(now, 66)
        calls = self.oneshot.call_count
        self.assertEqual((self.children[-1].args[1], self.stream.mode), (EXTENDED, "oneshot"))
        self.assertTrue(self.stream.in_flight)
        self.emit(66.5, row(0, 12))
        result = self.tick(68)
        self.assertEqual((result.status, self.stream.mode, self.utilization()), ("ok", "stream", [12]))
        self.assertEqual(self.oneshot.call_count, calls)
        self.assertEqual((self.stream._upgrade_delay, self.stream._upgrade_at), (60, None))

    def test_a_failed_stream_retry_publishes_nothing_and_doubles_the_delay(self):
        now, retries = self.oneshot_mode(), []
        for _ in range(3):
            now = self.until_stream_retry(now)
            retries.append(now)
            before = self.stream.source
            self.end(self.children[-1], 1)
            self.assertIs(self.tick(now + 0.5), before)  # No gap: one-shot mode resumes.
            self.assertEqual(self.stream.mode, "oneshot")
            self.assertTrue(self.stream._probe_active)
            self.assertFalse(self.stream._trial)
            now += 0.5
        self.assertEqual([b - a for a, b in zip(retries, retries[1:])], [120.5, 240.5])
        self.assertEqual(self.stream._upgrade_delay, 480)
        self.stream._upgrade_delay = 3000
        now = self.until_stream_retry(now)
        self.assertEqual(self.stream._upgrade_delay, gpu_stream._UPGRADE_MAX)

    def test_a_failed_retry_whose_child_lingers_takes_the_pending_rule(self):
        now = self.oneshot_mode()
        self.plan.append({"dies": False})
        now = self.until_stream_retry(now)
        lingering = self.children[-1]
        before = self.stream.source
        self.assertIs(self.tick(now + 5.5), before)  # Timed out, killed, not confirmed: nothing published.
        self.assertIs(self.stream._retained.process, lingering)
        calls = self.oneshot.call_count
        self.assertIs(self.tick(now + 8), before)  # No one-shot child beside the unconfirmed one.
        self.assertEqual(self.oneshot.call_count, calls)
        busy = self.tick(now + 11)
        self.assertEqual((busy.status, busy.warnings, self.stream.mode), ("error", (gpu_stream._PENDING,), "stream"))
        lingering.exit(-9)
        self.stream._retained.join(2)

    def test_a_kill_before_the_first_row_is_not_an_exit_by_itself(self):
        for code in (0, 1):  # A status, even zero, is an exit by itself.
            with self.subTest(code=code):
                self.stream = self.new(2)
                self.tick(0)
                self.end(self.children[-1], code)
                self.tick(2)
                self.assertTrue(self.stream._trial)
        self.stream = self.new(2)
        self.children.clear()
        self.tick(0)
        self.end(self.children[0], -9)
        self.assertEqual(self.tick(2).status, "unavailable")
        self.assertEqual((self.stream._barren, self.stream._trial), (1, False))
        self.tick(4)
        self.end(self.children[1], -9)
        self.tick(8)
        self.assertEqual((self.stream._barren, self.stream._trial), (2, True))

    def test_two_barren_starts_need_a_working_oneshot_and_a_failed_trial_resumes(self):
        for start in (0, 8):
            self.tick(start)
            reader = self.stream._child
            failed = self.tick(start + 6)
            self.assertEqual(failed.warnings, (gpu_stream._TIMEOUT,))
            reader.join(2)
        self.assertTrue(self.stream._trial)
        self.assertEqual(len(self.children), 2)
        self.answer = {"devices": None, "reasons": {"devices": "nvidia-smi timed out"}}
        self.tick(30)
        self.wait_oneshot()
        trial = self.tick(32)
        self.assertEqual((trial.status, trial.warnings, trial.failures), ("error", (gpu_stream._TIMEOUT,), 3))
        self.assertEqual(self.stream.mode, "stream")
        self.assertFalse(self.stream._trial)
        self.tick(46)
        self.assertEqual(len(self.children), 3)
        self.emit(46.5, row(0, 5))
        self.assertEqual(self.tick(48).status, "ok")
        self.assertEqual(self.stream.mode, "stream")


class SamplerWiring(backoff.DashboardFixture):
    """The real sampler with the stream, fake children and fake time."""

    def setUp(self):
        super().setUp()
        self.which.return_value = "/fixture/nvidia-smi"
        self.cpu.side_effect = None
        self.children = []
        self.enterContext(patch.object(dashboard, "GpuStream", partial(gpu_stream.GpuStream, spawn=self.spawn)))
        self.sampler = self.new_sampler()
        self.gpu.side_effect = AssertionError("the stream never calls the one-shot query")

    def spawn(self, command):
        child = FakeProcess(command)
        self.addCleanup(child.exit, 0)
        self.children.append(child)
        return child

    def emit(self, at, text):
        self.clock.monotonic.return_value = at
        child = self.sampler._gpu_probe._child
        expected = child.samples + 1
        child.process.write(text)
        with child.condition:
            self.assertTrue(child.condition.wait_for(lambda: child.samples >= expected, timeout=2))

    def test_frames_report_mode_budget_and_one_reading_per_frame(self):
        waiting = self.sampler.read()["gpu_sampling"]
        self.assertEqual((waiting["mode"], waiting["probe_timeout_seconds"], waiting["in_flight"]),
                         ("stream", 5.0, False))
        pending = self.tick(0)
        self.assertEqual(pending["gpu_sampling"], {**waiting, "in_flight": True})
        self.assertEqual(pending["host"]["gpu"]["devices"], [])
        self.emit(0.5, row(0, 10))
        self.emit(1.5, row(0, 20))
        first = self.tick(2)
        self.assertEqual((first["gpu_sampling"]["sequence"], first["gpu_sampling"]["age_seconds"]), (1, 0.5))
        self.assertFalse(first["gpu_sampling"]["in_flight"])
        self.assertEqual(first["host"]["gpu"]["devices"][0]["utilization_percent"], 20)
        for _ in range(3):  # Reads never consume or relabel a reading.
            self.assertEqual(self.sampler.read()["gpu_sampling"], first["gpu_sampling"])
        cached = self.tick(4)
        self.assertEqual(cached["gpu_sampling"], {**first["gpu_sampling"], "age_seconds": 2.5})
        self.assertEqual(cached["host"]["gpu"], first["host"]["gpu"])
        self.emit(4.5, row(0, 30))
        self.listed.side_effect = self.processes.side_effect = OSError(backoff.PRIVATE)
        only_gpu = self.tick(6)  # A fresh GPU reading alone still advances the frame.
        self.assertEqual(only_gpu["sequence"], cached["sequence"] + 1)
        self.assertEqual(only_gpu["host"]["gpu"]["devices"][0]["utilization_percent"], 30)
        self.gpu.assert_not_called()
        self.assertEqual(len(self.children), 1)
        self.sampler.close()
        self.assertEqual(self.children[0].kills, 1)

    def test_stall_publishes_a_gap_and_a_long_interval_reports_its_budget(self):
        self.tick(0)
        self.emit(0.5, row(0, 10))
        self.tick(2)
        held = self.tick(6)
        self.assertEqual(held["gpu_sampling"]["status"], "error")
        self.assertIn("timed out", held["gpu_sampling"]["warnings"][0])
        self.assertEqual(held["host"]["gpu"]["devices"], [])
        self.assertEqual(held["gpu_sampling"]["retry_after_seconds"], 2)
        slow = dashboard.Sampler(self.state, 30, discovery="auto")
        self.addCleanup(slow.close)
        self.assertEqual(slow.read()["gpu_sampling"]["probe_timeout_seconds"], 10)


_FAKE = """\
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ), "pid": os.getpid()}) + "\\n")
with open(os.path.join(here, "plan.json")) as file:
    plan = json.load(file)
query = sys.argv[1]
for field in plan.get("reject", ()):
    if field in query:
        print(f'Field "{field}" is not a valid field to query.', flush=True)
        sys.exit(2)
period = int(sys.argv[sys.argv.index("-lms") + 1]) / 1000
count, n = plan["gpus"], 0
while True:
    for index in range(count):
        line = f"{index}, GPU-aaaaaaaa-bbbb-cccc-dddd-{index + 1:012x}, Fake GPU, 8192, 640, {n % 100}"
        if "power.limit" in query:
            line += ", 3, 45, 20.5, 80"
        if query.startswith("--query-gpu=count,power.draw,"):
            line = "[N/A], " + line
        print(f"{count}, {line}")
    sys.stdout.flush()
    n += 1
    time.sleep(period)
"""


class FakeExecutable(unittest.TestCase):
    """End to end with a real child process and real time."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.script = self.root / "nvidia-smi"
        self.script.write_text(f"#!{sys.executable} -I\n" + _FAKE)
        self.script.chmod(0o700)
        self.enterContext(patch.object(shutil, "which", return_value=str(self.script)))
        self.enterContext(patch.object(monitor, "_GPU_LOCK", threading.Lock()))
        self.enterContext(patch.object(monitor, "_GPU_PENDING", None))

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def run_stream(self, plan, interval=0.5, readings=2):
        (self.root / "plan.json").write_text(json.dumps(plan))
        stream = gpu_stream.GpuStream(sampling.Source(interval), time.monotonic, dashboard._gpu_devices, interval)
        self.addCleanup(stream.close)
        published, deadline = [], time.monotonic() + 8
        while len(published) < readings and time.monotonic() < deadline:
            before = stream.source
            stream.collect()
            stream(include_gpu_processes=False)
            if stream.source is before:
                stream.collect()
            if stream.source is not before:
                published.append((stream.source, stream.devices))
            time.sleep(0.05)
        return stream, published

    def test_real_child_streams_groups_and_dies_on_close(self):
        stream, published = self.run_stream({"gpus": 2})
        self.assertEqual([source.status for source, _ in published], ["ok", "ok"])
        self.assertEqual([len(devices) for _, devices in published], [2, 2])
        self.assertLess(published[0][0].started, published[1][0].started)
        call, = self.calls()
        self.assertEqual(call["argv"], [EXTENDED, "--format=csv,noheader,nounits", "-lms", "250"])
        self.assertNotIn("PATH", call["env"])
        child = stream._child
        self.assertEqual(call["pid"], child.process.pid)
        live = stream.live_cpu_seconds()
        self.assertIsInstance(live, float)
        self.assertGreaterEqual(live, 0.0)
        before = time.monotonic()
        stream.close()
        self.assertLess(time.monotonic() - before, 1.5)
        child.join(2)  # Usually done inside close(). A starved reader leaves the child retained.
        stream.collect()
        self.assertEqual(child.process.returncode, -9)
        self.assertIsNone(stream._retained)
        self.assertEqual(stream.live_cpu_seconds(), 0.0)
        self.assertGreaterEqual(stream.cpu_seconds(), live)  # The final reading, taken before reaping.

    def test_real_legacy_driver_rejection_switches_to_the_basic_loop(self):
        stream, published = self.run_stream({"gpus": 1, "reject": ["power.limit"]}, readings=1)
        (source, devices), = published
        self.assertEqual((source.status, source.sequence), ("ok", 1))
        self.assertIsNone(devices[0]["temperature_celsius"])
        self.assertEqual([call["argv"][0] for call in self.calls()], [EXTENDED, BASIC_POWER])
        self.assertEqual(stream.mode, "stream")
        stream.close()
        (self.root / "calls.jsonl").unlink()
        stream, published = self.run_stream({"gpus": 1, "reject": ["power"]}, readings=1)
        self.assertEqual([source.status for source, _ in published], ["ok"])
        self.assertEqual([call["argv"][0] for call in self.calls()], [EXTENDED, BASIC_POWER, BASIC])


if __name__ == "__main__":
    unittest.main()
