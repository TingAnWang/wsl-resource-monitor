"""Dashboard sampling while nobody looks: pace, wake, peeks, holds, the overdue rule. Faked time."""

import contextlib
import io
import json
from pathlib import Path
import queue
import random
import signal
import socket
import threading
import time
from types import SimpleNamespace
import unittest
from http.client import HTTPConnection
from unittest import mock
from urllib.parse import urlsplit

from wsl_resource import agent_state, alerts, cli, dashboard, session_cache, session_monitor
from wsl_resource.alerts import Rule
from wsl_resource.session_monitor import Metadata

if __package__:
    from .test_dashboard import controlled
    from .test_session_cli import BUNDLE, observation, primed, settle
else:
    from test_dashboard import controlled
    from test_session_cli import BUNDLE, observation, primed, settle

NEW = {"span_seconds", "idle_interval_seconds", "idle_after_seconds", "idle"}
PEEK = ("Dashboard-Peek: 1",)
OVERDUE = "Sampler overdue. No fresh frame available."
OTHER = Metadata(agents=((("orcaSessionId", "other"),),), status="ok", monotonic_ns=1, boot_ticks=2**62)


class Before(dashboard.Sampler):
    """The 0.9.1 loop, reader and viewer mark, word for word, over the probes of this version."""

    def read(self):
        with self._lock:
            frame, sampled = self._frame, self._sampled
            session, gpu, in_flight = self._merged or self._session_source, self._gpu_source, self._gpu_in_flight
            metadata = self._metadata_status
            mode = self._gpu_mode
        now = time_of(dashboard)
        age = None if sampled is None else max(0, now - sampled)
        sampling = {**frame["sampling"], "age_seconds": age}
        # Include collection time. An in-progress first probe can stall too.
        if (now - self._created if age is None else age) > max(5, 2 * self.interval):
            sampling.update(status="error", warnings=[
                "Sampler overdue. No fresh frame available.", *sampling["warnings"]])
        # Metadata ages use the cache's clock, which includes suspended time.
        cache_now = now if self._metadata is None else self._metadata.clock()
        return {**frame, "sampling": sampling,
                "session_sampling": {**session.report(now), **metadata.report(cache_now)},
                "gpu_sampling": {**gpu.report(now), "in_flight": in_flight, "mode": mode,
                                 "probe_timeout_seconds": self._gpu_probe.budget if mode == "stream"
                                 else dashboard.monitor._DASHBOARD_GPU_TIMEOUT}}

    def viewed(self):
        if self._metadata is not None:
            self._metadata.seen()

    def run(self, stopped):
        try:
            while not stopped.is_set():
                start = time_of(dashboard)
                self.sample()
                stopped.wait(max(0, start + self.interval - time_of(dashboard)))
        finally:
            self.close()


class BeforeCache(session_cache.MetadataCache):
    """The 0.9.1 rules for a refresh, its observation and the out-of-date warning."""

    def _finish(self, now, status, bundle, finished):
        self.in_flight = False
        self.latest = status, bundle
        self.source = self.source.finish(self._started, self._stamp, max(finished, self._started), status, ())
        if status in ("ok", "partial"):
            self.urgent |= self._local or self._used is None or bundle.rows() != self._used.rows()
            self.bundle, self.fetched, self._roots = bundle, self._started, self._requested
            self.status = session_cache.Status(self.interval, status, self.status.sequence + 1, self.fetched)
        else:
            self._wanted |= self._local
            self.status = session_cache.Status(self.interval, status, self.status.sequence, self.fetched)

    def _start(self, now):
        if self.in_flight or self._owner.closed or not self.source.due(now):
            return
        age = None if self.fetched is None else now - self.fetched
        viewed = now - self.viewed < session_cache.VIEWER_SECONDS
        if (age is None or age >= self.expiry - self.source.interval or self._wanted
                or any(at <= now for at in self._settle) or viewed and age >= self.interval):
            self._submit(now)

    def warnings(self, now):
        if self.bundle is not None and self._used is self.bundle and now - self.fetched > 2 * self.interval:
            return {session_cache.OUT_OF_DATE}
        return set()


def time_of(module):
    return module.time.monotonic()


class Clock:
    """What the dashboard gets as `time`. Not a Mock: a Mock keeps every call, so a sampler that
    spins while the faked time stands still would fill the memory. Here the test fails. The tests
    read the clock at most about ten times at one moment."""

    def __init__(self, now):
        self.now, self.moment, self.reads = now, None, 0

    def monotonic(self):
        now = self.now()
        self.reads = self.reads + 1 if now == self.moment else 0
        self.moment = now
        if self.reads > 10_000:
            raise AssertionError("the clock was read 10,000 times at one moment: something spins")
        return now


class Gpu:
    """The surface of the GPU probe that a tick uses. It records when it was used."""

    mode, budget, devices, in_flight = "stream", 5.0, None, False

    def __init__(self, world, source):
        self.world, self.source = world, source

    def __call__(self, *, include_gpu_processes):
        self.world.gpu.append((self.world.now, "ask"))

    def collect(self):
        self.world.gpu.append((self.world.now, "collect"))

    def close(self):
        pass


class World:
    """One sampler's run() on a clock that moves only while it waits or probes.

    plan() puts a call at a moment. It runs on the sampler's thread, during the wait or the probe
    that covers this moment. ask() is a viewer's request on a thread of its own, like the server's:
    the sampler goes on once the viewer has its frame or is waiting for one."""

    def __init__(self, start=100.0):
        self.now = self.start = start
        self.plans, self.order = [], 0
        self.ticks, self.gpu, self.fetches, self.events = [], [], [], []
        self.sampler, self.end = None, start
        self.thread = threading.current_thread()
        self.duration = lambda: 0.0
        self.viewers, self.waiting = [], []

    def plan(self, at, call, *args):
        self.order += 1
        self.plans.append((self.start + at, self.order, call, args))
        self.plans.sort(key=lambda plan: plan[:2])

    def _next(self, until):
        """Run the next planned call up to `until`, or move there. True after a call."""
        settle(self.sampler)  # a metadata refresh takes no time
        if not self.sampler._waking:  # a viewer that got its sample reads it before time goes on
            while self.waiting:
                self.waiting.pop().join(5)
        if self.plans and self.plans[0][0] <= until:
            at, _, call, args = self.plans.pop(0)
            self.now = max(self.now, at)
            call(*args)
            settle(self.sampler)
            return True
        self.now = until
        return False

    def advance(self, seconds):
        until = self.now + seconds
        while self._next(until):
            until = max(until, self.now)

    # The stop event that run() gets.
    def is_set(self):
        return self.now >= self.end

    def wait(self, seconds):
        self.advance(seconds)

    def adopt(self, sampler):
        self.sampler, condition = sampler, sampler._changed
        real, self.signals = condition.wait, queue.Queue()

        def wait(timeout=None):
            if threading.current_thread() is not self.thread:
                self.signals.put("waits")  # The lock is held until the real wait gives it up.
                return real(timeout)
            condition._lock.release()  # The sampler's idle wait, one planned call at a time.
            try:
                return self._next(min(self.now + timeout, self.end))
            finally:
                condition._lock.acquire()

        condition.wait = wait
        return sampler

    def run(self, seconds):
        self.end = self.now + seconds
        self.sampler.run(self)
        for viewer in self.viewers:
            viewer.join(5)

    def ask(self, name="viewer"):
        def request():
            self.sampler.viewed()
            self.look(name)
            if threading.current_thread() not in self.waiting:
                self.signals.put("done")

        self.viewers.append(threading.Thread(target=request))
        self.viewers[-1].start()
        signal = self.signals.get(timeout=5)
        if signal == "waits":
            self.waiting.append(self.viewers[-1])
        self.events.append((name + " " + signal, round(self.now - self.start, 6), None))

    def look(self, name="look"):
        self.events.append((name, round(self.now - self.start, 6), self.sampler.read()))

    def named(self, name):
        return [event[1:] for event in self.events if event[0] == name]


class Idle(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.probe = self.enterContext(mock.patch.object(cli, "snapshot", side_effect=self.snapshot))
        self.enterContext(mock.patch.object(session_monitor, "probe_sessions", side_effect=self.orca))
        self.enterContext(mock.patch.object(session_monitor, "fetch_metadata", side_effect=self.fetch))
        self.enterContext(mock.patch.object(dashboard, "_accounting", lambda elapsed, live=0: {
            "tick_seconds": round(elapsed, 6)}))
        self.enterContext(mock.patch.object(dashboard, "time", Clock(lambda: self.world.now)))
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.world.now))
        # The alerts of a frame name their run, which is new for every sampler; here frames are compared.
        self.enterContext(mock.patch.object(dashboard.secrets, "token_hex", return_value="run"))
        stamp = self.enterContext(mock.patch.object(dashboard, "datetime"))
        stamp.now.return_value.isoformat.side_effect = lambda **_: str(round(self.world.now, 6))
        self.answer = lambda: BUNDLE
        self.observed = lambda: observation(1)

    def snapshot(self, *args, gpu_probe, **kwargs):
        world = self.world
        gpu_probe(include_gpu_processes=False)
        world.ticks.append(round(world.now - world.start, 6))
        duration = world.duration()
        if duration is None:
            raise OSError("failed probe")
        world.advance(duration)
        return controlled()

    def orca(self, *args, **kwargs):
        return self.observed()

    def fetch(self, *args, **kwargs):
        self.world.fetches.append(round(self.world.now - self.world.start, 6))
        result = self.answer()
        if isinstance(result, Exception):
            raise result
        return result

    def make(self, kind=dashboard.Sampler, *, interval=2, **options):
        sampler = kind(Path("unused"), interval, "/fixture/orca", **options)
        sampler._gpu_probe = Gpu(self.world, sampler._gpu_source)
        self.addCleanup(sampler.close)
        return primed(self.world.adopt(sampler), self)

    def http(self, *lines, target="/api/snapshot", token="secret"):
        """One request through the real handler, without a server. Returns the status and the JSON body."""
        server = SimpleNamespace(hosts={"127.0.0.1:1"}, assets={"/": ("text/html", b"{}")},
                                 authorization=b"Bearer secret", sampler=self.world.sampler,
                                 limits=SimpleNamespace(read=lambda: {"limits": True}))
        client, connection = socket.socketpair()
        with client, connection:
            head = [f"GET {target} HTTP/1.1", "Host: 127.0.0.1:1", f"Authorization: Bearer {token}", *lines]
            client.sendall("\r\n".join([*head, "", ""]).encode())
            with mock.patch.object(dashboard, "time", time):  # its deadline is on the real clock
                handler = dashboard._Handler
                real = handler.do_GET

                def do_GET(this):
                    with mock.patch.object(dashboard, "time", self.fake):
                        real(this)

                with mock.patch.object(handler, "do_GET", do_GET):
                    handler(connection, None, server)
            connection.shutdown(socket.SHUT_WR)
            reply = b"".join(iter(lambda: client.recv(65536), b""))
        header, _, body = reply.partition(b"\r\n\r\n")
        return int(header.split()[1]), json.loads(body)

    @property
    def fake(self):
        return Clock(lambda: self.world.now)


class Pace(Idle):
    def test_delay_in_each_state(self):
        self.make()
        self.world.run(140)
        # Active for ten seconds after its creation, then one tick per 40 s from the last tick's start.
        self.assertEqual(self.world.ticks, [0, 2, 4, 6, 8, 10, 12, 52, 92, 132])

    def test_the_decision_takes_the_time_and_counts_from_the_last_view(self):
        sampler = self.make()
        sampler.sample()
        self.assertFalse(sampler.pace(110.0))  # ten seconds, not older than ten seconds
        self.assertTrue(sampler.pace(110.001))
        self.assertEqual(sampler._next, 140.0)
        self.world.now = 111.0
        sampler.sample()
        sampler.viewed()
        self.assertFalse(sampler.pace(121.0))
        self.assertTrue(sampler.pace(121.5))
        self.assertEqual(sampler._next, 151.0)  # from the tick's start, whatever its length

    def test_a_longer_interval_waits_five_intervals(self):
        self.make(interval=5)
        self.world.run(120)
        self.assertEqual(self.world.ticks, [0, 5, 10, 15, 20, 25, 30, 70, 110])
        slow = self.make(interval=60)
        self.assertEqual((slow.idle_interval, slow.idle_after), (60, 300))
        for bad in (0, -1, 0.09, float("nan"), float("inf"), True, "off", 31536001):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dashboard.Sampler(Path("unused"), 2, idle_interval=bad)

    def test_a_view_ends_the_idle_wait_with_a_new_frame(self):
        self.make()
        self.world.plan(30, self.world.look, "before")
        self.world.plan(30, self.world.ask)
        self.world.plan(31, self.world.look, "after")
        self.world.run(80)
        self.assertEqual(self.world.ticks[6:], [12, 30, 32, 34, 36, 38, 40, 42])
        (_, before), = self.world.named("before")
        self.assertEqual(self.world.named("viewer waits"), [(30, None)])
        (at, frame), = self.world.named("viewer")
        self.assertEqual((at, frame["sequence"]), (30, before["sequence"] + 1))
        self.assertEqual(frame["sampling"]["status"], "ok")
        self.assertEqual((before["sampling"]["age_seconds"], before["sampling"]["idle"]), (18, True))
        self.assertEqual((frame["sampling"]["age_seconds"], frame["sampling"]["idle"]), (0, False))
        self.assertEqual(frame["sampling"]["span_seconds"], 18)
        (_, after), = self.world.named("after")
        self.assertEqual((after["sequence"], after["sampling"]["idle"]), (frame["sequence"], False))

    def test_a_recent_frame_is_served_and_ticks_go_on_from_it(self):
        self.make()
        self.world.plan(13.5, self.world.ask)
        self.world.run(20)
        self.assertEqual(self.world.named("viewer done"), [(13.5, None)])
        (_, frame), = self.world.named("viewer")
        self.assertEqual((frame["sequence"], frame["sampling"]["age_seconds"]), (7, 1.5))
        self.assertEqual(self.world.ticks[6:], [12, 14, 16, 18])

    def test_a_frame_exactly_one_interval_old_is_not_served(self):
        self.make()
        self.world.plan(14, self.world.ask)
        self.world.run(17)
        self.assertEqual(self.world.named("viewer waits"), [(14, None)])
        self.assertEqual(self.world.ticks[6:], [12, 14, 16])

    def test_a_short_interval_keeps_ten_seconds_before_idle(self):
        sampler = self.make(interval=0.5)
        self.assertEqual(sampler.read()["sampling"]["idle_after_seconds"], 10)
        self.world.run(60)
        self.assertEqual(self.world.ticks[-3:], [10, 10.5, 50.5])

    def test_no_tick_follows_a_stop(self):
        sampler = self.make()
        self.world.plan(5, sampler.stop)  # without the stop event
        self.world.run(10)
        self.assertEqual(self.world.ticks, [0, 2, 4])

    def test_a_request_while_active_never_waits(self):
        self.make()
        self.world.duration = lambda: 1.5  # most of the time a tick is in progress
        for at in range(1, 60):
            self.world.plan(at, self.world.ask)
        self.world.run(60)
        self.assertEqual(self.world.named("viewer waits"), [])
        self.assertEqual(len(self.world.named("viewer done")), 59)
        self.assertEqual(self.world.ticks, list(range(0, 60, 2)))

    def test_a_viewer_during_an_idle_tick_gets_that_tick(self):
        self.make()
        self.world.duration = lambda: 0.5
        self.world.plan(50.25, self.world.ask)
        self.world.plan(50.3, self.world.ask)
        self.world.run(56)
        self.assertEqual(self.world.ticks[-4:], [10, 50, 52, 54])
        self.assertEqual(self.world.named("viewer waits"), [(50.25, None), (50.3, None)])
        for at, frame in self.world.named("viewer"):
            self.assertEqual((at, frame["sequence"], frame["sampling"]["age_seconds"]), (50.5, 7, 0.5))

    def test_a_viewer_between_the_decision_and_the_idle_wait_is_not_lost(self):
        sampler = self.make()
        decide, early = sampler.pace, []

        def pace(now):
            idle = decide(now)
            if idle and not early:
                early.append(self.world.now - self.world.start)
                self.world.now += 3  # the thread was held up here, and a viewer comes
                self.world.ask()
            return idle

        with mock.patch.object(sampler, "pace", pace):
            self.world.run(22)
        self.assertEqual(early, [12])
        self.assertEqual(self.world.named("viewer waits"), [(15, None)])
        self.assertEqual(self.world.ticks[6:], [12, 15, 17, 19, 21])
        (at, frame), = self.world.named("viewer")
        self.assertEqual((at, frame["sampling"]["age_seconds"]), (15, 0))

    def test_the_wait_for_a_sample_is_bounded(self):
        self.assertEqual(dashboard._WAKE_SECONDS, 2.0)
        self.enterContext(mock.patch.object(dashboard, "_WAKE_SECONDS", 0.05))
        self.make()
        self.world.plan(30, self.world.ask)
        stuck = []

        def duration():
            if self.world.now == 130 and not stuck:
                # This tick does not end before the waiting request does.
                viewer, = self.world.viewers
                viewer.join(3)
                stuck.append(viewer.is_alive())
                self.assertFalse(self.world.sampler._lock.locked())
                self.world.now += 3
                self.world.look("due")
                self.world.now += 0.5
                self.world.look("late")
            return 0.0

        self.world.duration = duration
        self.world.run(40)
        self.assertEqual(stuck, [False])
        (at, frame), = self.world.named("viewer")
        # The frame the server has, with its true age.
        self.assertEqual((at, frame["sequence"], frame["sampling"]["age_seconds"]), (30, 7, 18))
        self.assertEqual((frame["sampling"]["status"], frame["sampling"]["idle"]), ("ok", False))
        # The sample was due at the wake.
        self.assertEqual(self.world.named("due")[0][1]["sampling"]["status"], "ok")
        self.assertEqual(self.world.named("late")[0][1]["sampling"]["status"], "error")
        self.assertEqual(self.world.ticks[7:], [30, 33.5, 35.5, 37.5, 39.5])

    def test_a_failed_tick_answers_a_waiting_viewer_too(self):
        self.make()
        self.world.plan(30, self.world.ask)
        failing = {129.0, 130.0}
        self.world.duration = lambda: None if self.world.now in failing else 0.0
        self.observed = lambda: self.fail_orca() if self.world.now in failing else observation(1)
        self.world.run(33)
        (at, frame), = self.world.named("viewer")
        self.assertEqual((at, frame["sequence"], frame["sampling"]["status"]), (30, 7, "error"))
        self.assertEqual(frame["sampling"]["age_seconds"], 18)
        self.assertEqual(self.world.ticks[7:], [30, 32])

    def fail_orca(self):
        raise OSError("failed probe")

    def test_off_is_the_old_pace(self):
        self.make(idle_interval=None)
        for at in (50, 100):
            self.world.plan(at + 0.5, self.world.look)
        self.world.plan(120.5, self.world.ask)
        self.world.run(130)
        self.assertEqual(self.world.ticks, list(range(0, 130, 2)))
        self.assertEqual(self.world.named("viewer waits"), [])
        for _, frame in self.world.named("look") + self.world.named("viewer"):
            self.assertEqual({key: frame["sampling"][key] for key in NEW}, {
                "span_seconds": 2, "idle_interval_seconds": None, "idle_after_seconds": None, "idle": False})


class Holds(Idle):
    def test_a_hold_keeps_sampling_active(self):
        sampler = self.make()
        sampler.hold("recording")
        self.world.plan(61, sampler.release, "recording")
        self.world.run(120)
        self.assertEqual(self.world.ticks, [*range(0, 63, 2), 102])  # idle after the next tick

    def test_a_hold_ends_the_idle_wait(self):
        sampler = self.make()
        self.world.plan(20, sampler.hold, "a")
        self.world.plan(20.5, sampler.hold, "a")  # one claim per name
        self.world.plan(21, sampler.hold, "b")
        self.world.plan(25, sampler.release, "a")
        self.world.plan(29, sampler.release, "unknown")
        self.world.plan(33, sampler.release, "b")
        self.world.run(80)
        self.assertEqual(self.world.ticks[6:], [12, 20, 22, 24, 26, 28, 30, 32, 34, 74])

    def test_a_viewer_after_a_hold_woke_the_sampler_still_waits_for_its_sample(self):
        sampler = self.make()
        self.world.plan(20, lambda: (sampler.hold("a"), self.world.ask()))
        self.world.run(21)
        (_, frame), = self.world.named("viewer")
        self.assertEqual(frame["sampling"]["age_seconds"], 0)


class Peeks(Idle):
    def peek(self, times=1):
        for _ in range(times):
            status, frame = self.http(*PEEK)
            self.assertEqual(status, 200)
        self.events.append((round(self.world.now - self.world.start, 6), frame))

    def test_a_thousand_peeks_change_nothing(self):
        results = []
        for peeks in (0, 1000):
            self.world, self.events = World(), []
            sampler = self.make()
            self.enterContext(mock.patch.object(sampler, "viewed", side_effect=AssertionError("a viewer")))
            for batch in range(10 if peeks else 0):
                # While active, just before the last lease check, and through the idle time.
                self.world.plan((3, 9, 11.9, 12.5, 30, 51.9, 52, 60, 100, 140)[batch], self.peek, peeks // 10)
            self.world.run(200)
            results.append((self.world.ticks, self.world.fetches, self.world.gpu))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], [0, 2, 4, 6, 8, 10, 12, 52, 92, 132, 172])
        self.assertEqual(len(self.events), 10)
        self.assertEqual([frame["sequence"] for _, frame in self.events], [2, 5, 6, 7, 7, 7, 7, 8, 9, 10])
        self.assertEqual([frame["sampling"]["idle"] for _, frame in self.events], [False] * 3 + [True] * 7)

    def test_a_peek_after_a_wake_does_not_wait(self):
        self.make()
        self.events = []
        self.world.plan(30, self.world.ask)
        self.world.plan(30, self.peek)  # the sample the viewer waits for has not started
        self.world.run(31)
        (at, frame), = self.events
        self.assertEqual((at, frame["sequence"], frame["sampling"]["idle"]), (30, 7, False))
        self.assertEqual(self.world.named("viewer")[0][1]["sequence"], 8)

    def test_a_peek_is_answered_when_idle_sampling_is_off(self):
        sampler = self.make(idle_interval=None)
        self.enterContext(mock.patch.object(sampler, "viewed", side_effect=AssertionError("a viewer")))
        sampler.sample()
        status, frame = self.http(*PEEK)
        self.assertEqual((status, frame["sequence"], frame["sampling"]["idle"]), (200, 1, False))

    def test_only_one_header_with_the_value_1_is_a_peek(self):
        sampler = self.make()
        viewed = self.enterContext(mock.patch.object(sampler, "viewed"))
        read = self.enterContext(mock.patch.object(sampler, "read", return_value={"frame": True}))
        for lines in (("Dashboard-Peek: 0",), ("Dashboard-Peek:",), ("Dashboard-Peek: true",),
                      ("Dashboard-Peek: 01",), ("Dashboard-Peek: 1.0",), ("Dashboard-Peek: 1, 1",),
                      ("Dashboard-Peek: 1;",), ("Dashboard-Peek: \xb9",), PEEK * 2,
                      ("Dashboard-Peek: 1", "Dashboard-Peek: 0"), ("Dashboard-Peek: 1", "dashboard-peek:")):
            with self.subTest(lines=lines):
                self.assertEqual(self.http(*lines), (400, {"error": "Bad Request"}))
                # The other checks come first.
                self.assertEqual(self.http(*lines, token="wrong")[0], 401)
                self.assertEqual(self.http(*lines, "Host: 127.0.0.1:1")[0], 403)
                self.assertEqual(self.http(*lines, target="/api/stop")[0], 404)
                # Elsewhere the header means nothing.
                self.assertEqual(self.http(*lines, target="/api/limit-tests"), (200, {"limits": True}))
                self.assertEqual(self.http(*lines, target="/")[0], 200)
        viewed.assert_not_called()
        read.assert_not_called()
        self.assertEqual(self.http(*PEEK, token="wrong")[0], 401)
        self.assertEqual(self.http(*PEEK, target="/api/limit-tests")[0], 200)
        for line in ("Dashboard-Peek: 1", "dashboard-peek: 1", "DASHBOARD-PEEK:1"):
            self.assertEqual(self.http(line), (200, {"frame": True}))
        viewed.assert_not_called()
        self.assertEqual(self.http(), (200, {"frame": True}))
        viewed.assert_called_once_with()
        self.assertEqual(read.call_count, 4)


class Frames(Idle):
    def test_the_four_keys_in_every_state(self):
        sampler = self.make()
        failing = []
        self.world.duration = lambda: None if failing else 0.0
        self.observed = lambda: self.fail("unused") if failing else observation(1)

        def state():
            frame = sampler.read()
            self.assertEqual(frame["schema"], "delta-resource/dashboard-v1")
            self.assertEqual(frame["interval_seconds"], 2)
            sampling = frame["sampling"]
            self.assertEqual(set(sampling), NEW | {"status", "warnings", "age_seconds"})
            self.assertEqual((sampling["idle_interval_seconds"], sampling["idle_after_seconds"]), (40, 10))
            return sampling["status"], sampling["span_seconds"], sampling["idle"]

        self.assertEqual(state(), ("waiting", None, False))
        sampler.sample()
        self.assertEqual(state(), ("ok", None, False))
        self.world.now += 2.5
        sampler.sample()
        self.assertEqual(state(), ("ok", 2.5, False))
        self.world.now += 2
        failing.append(True)
        sampler.sample()  # no fresh frame: the published one keeps its span
        self.assertEqual(state(), ("error", 2.5, False))
        failing.clear()
        self.world.now += 2
        sampler.sample()  # its span reaches back to the start of the last published sample
        self.assertEqual(state(), ("ok", 4, False))
        self.world.now += 9
        self.assertTrue(sampler.pace(self.world.now))
        self.assertEqual(state(), ("ok", 4, True))
        self.world.now += 1
        sampler.hold("test")
        self.assertEqual(state(), ("ok", 4, False))  # waking
        sampler.sample()
        self.assertEqual(state(), ("ok", 10, False))
        self.assertNotIn("sampling", vars(sampler))

    def test_overdue_follows_the_due_time(self):
        self.make()
        for age in (1, 5.5, 39, 42.9, 43.1, 44):
            self.world.plan(12 + age, self.world.look, "age")
        self.world.duration = lambda: 10.0 if self.world.now == 152 else 0.0  # the idle tick is late
        self.world.run(66)
        looks = [(frame["sampling"]["age_seconds"], frame["sampling"]["status"],
                  OVERDUE in frame["sampling"]["warnings"]) for _, frame in self.world.named("age")]
        self.assertEqual([(round(age, 6), *rest) for age, *rest in looks], [
            (1, "ok", False), (5.5, "ok", False), (39, "ok", False), (42.9, "ok", False),
            (43.1, "error", True), (44, "error", True)])

    def test_overdue_after_a_wake_with_a_recent_frame(self):
        sampler = self.make()
        sampler.sample()  # at 100
        self.world.now = 111.0
        sampler.sample()
        self.assertTrue(sampler.pace(111.5))
        self.world.now = 112.0
        sampler.viewed()  # the frame is one second old: ticks go on from it
        self.assertFalse(sampler._waking)
        for now, late in ((116.0, False), (116.01, True)):
            self.world.now = now
            self.assertEqual(OVERDUE in sampler.read()["sampling"]["warnings"], late)

    def test_an_idle_sampler_whose_probes_fail_stays_overdue(self):
        sampler = self.make()
        self.world.duration = lambda: None if self.world.now >= 152 else 0.0
        self.observed = lambda: self.fail_orca() if self.world.now >= 152 else observation(1)
        for at in (50, 53, 56, 70):
            self.world.plan(at, self.world.look)
        self.world.plan(70, self.world.ask)
        self.world.run(71)
        self.assertEqual([(at, frame["sampling"]["status"], OVERDUE in frame["sampling"]["warnings"])
                          for at, frame in self.world.named("look")],
                         [(50, "ok", False), (53, "error", False), (56, "error", True), (70, "error", True)])
        (_, frame), = self.world.named("viewer")
        self.assertIn(OVERDUE, frame["sampling"]["warnings"])  # a wake does not excuse a missed sample
        self.assertEqual(self.world.ticks[6:], [12, 52, 70])
        self.assertTrue(sampler._ended)

    def fail_orca(self):
        raise OSError("failed probe")


class Orca(Idle):
    def ages(self, sampler, stop, step=1.0):
        for at in range(int(stop / step)):
            self.world.plan(at * step, self.world.look, "orca")

    def test_ten_idle_minutes_keep_the_metadata_usable_at_one_refresh_per_80_seconds(self):
        sampler = self.make()
        self.ages(sampler, 700)
        self.world.run(700)
        frames = [frame for _, frame in self.world.named("orca")][1:]
        reports = [frame["session_sampling"] for frame in frames]
        self.assertEqual({report["metadata_status"] for report in reports}, {"ok"})
        self.assertEqual({report["status"] for report in reports}, {"ok", "partial"})
        self.assertNotIn(session_cache.EXPIRED, {text for report in reports for text in report["warnings"]})
        self.assertEqual({len(frame["sessions"]) for frame in frames}, {1})
        # The start-up refresh, one in the viewer minute, then only the keep-alive.
        self.assertEqual(self.world.fetches, [0, 52, 132, 212, 292, 372, 452, 532, 612, 692])
        self.assertEqual(self.world.ticks[6:], list(range(12, 700, 40)))

    def test_the_last_active_tick_looks_as_far_ahead_as_the_idle_wait(self):
        # Nobody viewed for a minute, a hold kept sampling active, and the bundle is 70 s old when the
        # hold ends. At the next tick, 40 s later, it would have expired.
        sampler = self.make()
        sampler.hold("test")
        self.world.plan(60, setattr, sampler._metadata, "viewed", -1000.0)
        self.world.plan(101, sampler.release, "test")
        self.ages(sampler, 200)
        self.world.run(200)
        self.assertEqual(self.world.fetches, [0, 30, 102, 182])
        self.assertNotIn("unavailable", {frame["session_sampling"]["status"]
                                         for _, frame in self.world.named("orca")[1:]})

    def test_a_peek_does_not_renew_the_viewer_minute_and_a_viewer_does(self):
        sampler = self.make()
        self.events = []
        for at in range(20, 300, 7):
            self.world.plan(at, lambda: self.assertEqual(self.http(*PEEK)[0], 200))
        self.world.run(300)
        self.assertEqual(self.world.fetches, [0, 52, 132, 212, 292])
        self.assertEqual(sampler._metadata.viewed, 100)
        self.assertEqual(sampler._viewed, 100)

    def test_an_out_of_date_warning_after_a_wake_ends_with_the_next_tick(self):
        # A bundle is fetched at 52 and at 132. A viewer at 125 finds it 73 s old.
        self.make()
        self.world.plan(125, self.world.ask)
        for at in range(126, 140):
            self.world.plan(at + 0.5, self.world.look)
        for at in range(127, 140, 2):
            self.world.plan(at + 0.25, self.world.ask, "page")
        self.world.run(140)
        (_, first), = self.world.named("viewer")
        self.assertEqual(first["session_sampling"]["warnings"], [session_cache.OUT_OF_DATE])
        self.assertEqual(self.world.fetches, [0, 52, 125])
        self.assertEqual([at for at, frame in self.world.named("look") if frame["session_sampling"]["warnings"]],
                         [126.5])
        # One early observation, then the usual six seconds.
        sequences = [frame["session_sampling"]["sequence"] for _, frame in self.world.named("look")]
        start = sequences[0]
        self.assertEqual([n - start for n in sequences], [0, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 3])


class Alerts(Idle):
    """Alerts while nobody looks. Orca's list says what the agent of the one session reports."""

    KEY = "orca:alpha"

    def setUp(self):
        super().setUp()
        self.word = "working"

    def orca(self, *args, states, **kwargs):
        states[self.KEY] = agent_state.from_orca(self.word)
        return super().orca()

    def say(self, word):
        self.word = word

    def test_a_peek_carries_the_alerts(self):
        self.make()
        self.say("waiting")
        frames = []
        self.world.plan(14, lambda: frames.append(self.http(*PEEK)[1]["alerts"]))
        self.world.plan(60, lambda: frames.append(self.http(*PEEK)[1]["alerts"]))
        self.world.run(60.5)
        early, late = frames
        self.assertEqual(early, alerts.block("run", alerts.DEFAULTS))
        self.assertEqual([alert["scope_id"] for alert in late["active"]], [self.KEY])
        self.assertEqual({**late, "active": []}, early)

    def alert(self):
        """The tick in which the one alert there is began."""
        alert, = self.world.sampler.read()["alerts"]["active"]
        return float(alert["started_utc"]) - self.world.start

    def test_a_pending_alert_ends_the_wait_once_at_its_time(self):
        self.make()
        self.world.plan(40, self.say, "waiting")
        self.world.plan(66.9, self.world.look, "before")
        self.world.run(150)
        # Orca gives no time, so the 15 s count from the tick that saw it.
        self.assertEqual(self.world.ticks[6:], [12, 52, 67, 107, 147])
        self.assertEqual(self.alert(), 67)
        (_, before), = self.world.named("before")
        self.assertEqual((before["sampling"]["idle"], before["alerts"]["active"]), (True, []))
        self.assertEqual(self.world.sampler._holds, set())

    def test_a_wait_that_ends_in_time_asks_for_one_more_sample_only(self):
        self.make()
        self.world.plan(40, self.say, "waiting")
        self.world.plan(60, self.say, "working")
        self.world.run(150)
        self.assertEqual(self.world.ticks[6:], [12, 52, 67, 107, 147])
        self.assertEqual(self.world.sampler.read()["alerts"], alerts.block("run", alerts.DEFAULTS))

    def test_any_pending_time_adds_at_most_one_sample_per_interval_and_a_past_one_adds_none(self):
        for name, pending, gap in (("past", lambda now: now - 5, 40), ("now", lambda now: now, 40),
                                   ("very soon", lambda now: now + 0.5, 2), ("far", lambda now: now + 1e9, 40),
                                   ("half way", lambda now: now + 20, 20), ("none", lambda now: None, 40)):
            with self.subTest(name):
                self.world = World()
                sampler = self.make()
                engine = SimpleNamespace(update=lambda frame, changes, now, stamp, listing: alerts.Update(
                    sampler._frame["alerts"], [], [], pending(now)))
                sampler._alerts = engine
                self.world.run(300)
                idle = self.world.ticks[6:]
                self.assertEqual({b - a for a, b in zip(idle, idle[1:])}, {gap})

    def test_without_an_alert_about_an_agent_the_wait_is_the_old_one(self):
        for rules in (None, (), (Rule("memory", 1, "percent", 15), Rule("job"))):
            with self.subTest(rules):
                self.world = World()
                sampler = self.make(alert_rules=rules)
                self.say("waiting")
                self.world.run(100)
                self.assertEqual(self.world.ticks[6:], [12, 52, 92])
                self.assertIsNone(sampler._watch)
                if rules:  # It could have begun at 15.
                    self.assertEqual(self.alert(), 52)


class Watched:
    """Before the tests of another class: the same with a watch that never finds a change."""

    def make(self, *args, **options):
        sampler = super().make(*args, **options)
        sampler._watch, self.looks = lambda: self.looks.append(self.world.now - self.world.start), []
        return sampler


class WatchedPace(Watched, Pace):
    def test_it_looked_once_per_interval(self):
        self.make()
        self.world.run(60)
        self.assertEqual(self.looks, [*range(14, 52, 2), 54, 56, 58])


class WatchedHolds(Watched, Holds):
    pass


class WatchedPeeks(Watched, Peeks):
    pass


class WatchedFrames(Watched, Frames):
    pass


class Watch(Idle):
    """An agent's record changes while nobody looks."""

    def make(self, **options):
        sampler = super().make(**options)
        self.writes, self.looks = [], []
        self.during = lambda: None

        def changed():
            now = self.world.now - self.world.start
            self.looks.append(now)
            self.assertFalse(sampler._lock.locked())
            self.assertIs(threading.current_thread(), self.world.thread)
            self.assertEqual((sampler._holds, sampler._idle), (set(), True))
            found = any(self.world.ticks[-1] < at <= now for at in self.writes)
            self.during()
            return found

        sampler._watch = changed
        return sampler

    def test_a_change_brings_a_sample_within_one_interval_and_the_dashboard_stays_idle(self):
        self.make()
        self.writes = [20.3]
        self.world.plan(21.9, self.world.look)
        self.world.plan(22.1, self.world.look)
        self.world.run(110)
        self.assertEqual(self.world.ticks[6:], [12, 22, 62, 102])
        (_, before), (_, after) = self.world.named("look")
        self.assertEqual((before["sampling"]["idle"], after["sampling"]["idle"]), (True, True))
        self.assertEqual((after["sequence"], after["sampling"]["span_seconds"]), (before["sequence"] + 1, 10))
        self.assertEqual(after["sampling"]["status"], "ok")
        self.assertEqual(self.looks[:7], [14, 16, 18, 20, 22, 32, 34])  # ten seconds after a find

    def test_a_record_that_changes_every_second_brings_one_sample_in_ten_seconds(self):
        self.make()
        self.writes = [second + 0.5 for second in range(600)]
        self.world.run(600)
        idle = self.world.ticks[6:]
        self.assertEqual(idle, [12, *range(14, 600, 10)])
        self.assertEqual(self.looks, idle[1:])

    def test_a_change_in_the_quiet_ten_seconds_is_found_after_them(self):
        self.make()
        self.writes = [13, 15]
        self.world.run(70)
        self.assertEqual(self.world.ticks[6:], [12, 14, 24, 64])

    def test_a_viewer_during_a_look_wakes_the_sampler_as_ever(self):
        for found in ([], [20]):
            with self.subTest(changed=bool(found)):
                self.world = World()
                self.make()
                self.writes = found
                self.during = lambda: self.world.now - self.world.start == 20 and self.world.ask()
                self.world.run(26)
                self.assertEqual(self.world.named("viewer waits"), [(20, None)])
                (at, frame), = self.world.named("viewer")
                self.assertEqual((at, frame["sampling"]["idle"]), (20, False))
                self.assertEqual(self.world.ticks[6:], [12, 20, 22, 24])
                self.assertEqual(self.looks, [14, 16, 18, 20])

    def test_no_tick_follows_a_stop_during_a_look(self):
        for found in ([], [20]):
            with self.subTest(changed=bool(found)):
                self.world = World()
                sampler = self.make()
                self.writes = found
                self.during = lambda: self.world.now - self.world.start == 20 and sampler.stop()
                self.world.run(60)
                self.assertEqual((self.world.ticks[6:], self.looks[-1]), ([12], 20))

    def test_a_look_that_fails_costs_that_look_alone(self):
        def fail(now):
            if now in failing:
                raise failure

        for failure in (MemoryError(), RuntimeError("text")):
            for failing, ticks in (((20,), [12, 22, 32, 72]), (range(1000), [12, 52, 92])):
                with self.subTest(failure=failure, once=len(failing) == 1):
                    self.world = World()
                    sampler = self.make()
                    self.writes = [19, 31]  # the look at 20 fails; the next one finds the first change
                    self.during = lambda: fail(self.world.now - self.world.start)
                    self.world.run(100)
                    self.assertEqual(self.world.ticks[6:], ticks)
                    self.assertEqual(self.looks[:5], [14, 16, 18, 20, 22])
                    self.assertEqual(sampler.read()["sampling"]["warnings"], [])

    def test_who_watches(self):
        agent = (Rule("waiting", seconds=15),), (Rule("finished", seconds=60),), alerts.DEFAULTS
        for rules in (*agent, None, (), (Rule("memory", 90, "percent", 60), Rule("job"))):
            for mode, sources in (("auto", None), ("auto", ("process-tree",)), ("orca", None)):
                with self.subTest(rules=rules, mode=mode, sources=sources):
                    claude = mode == "auto" and sources is None
                    sampler = dashboard.Sampler(Path("unused"), 2, discovery=mode, session_sources=sources, **(
                        {"claude_config_dir": Path("/unused")} if claude else {}), alert_rules=rules)
                    self.addCleanup(sampler.close)
                    self.assertEqual(sampler._watch is not None, claude and rules in agent)


class Same(Idle):
    """With a viewer polling, or with idle sampling off, 0.9.1 and this version do the same."""

    def drive(self, kind, cache, seed, *, seconds, polls, **options):
        dice, metadata = random.Random(seed), random.Random(-seed)  # one per thread
        self.world = world = World(start=1000 + dice.random())
        self.answer = lambda: BUNDLE  # the refresh before the first tick
        with mock.patch.object(session_cache, "MetadataCache", cache):
            sampler = self.make(kind, **options)
        broken = [(dice.uniform(0, seconds), dice.uniform(2, 20)) for _ in range(3)]
        orca = [(dice.uniform(0, seconds), dice.uniform(20, 100)) for _ in range(2)]

        def during(windows):
            now = world.now - world.start
            return any(at <= now < at + length for at, length in windows)

        def duration():
            if during(broken):
                return None
            return dice.choices((dice.uniform(0.001, 0.3), dice.uniform(1.5, 9)), (30, 1))[0]

        def observed():
            if during(broken):
                raise OSError("failed probe")
            return observation(dice.choice((0, 1, 1, 1)))

        world.duration, self.observed = duration, observed
        self.answer = lambda: OSError("failed CLI") if during(orca) else metadata.choice((BUNDLE, BUNDLE, OTHER))

        def poll():
            sampler.viewed()  # on the sampler's own thread: it could never be woken from a wait
            world.look("poll")

        at = 0.1
        while polls and at < seconds:
            world.plan(at, poll)
            at += dice.uniform(1.5, 3.5) if dice.random() < 0.95 else dice.uniform(4, 9.9)
        if not polls:
            for at in range(1, seconds, 7):
                world.plan(at + 0.3, world.look, "poll")
        if kind is dashboard.Sampler:
            condition = sampler._changed
            condition.wait = mock.Mock(side_effect=AssertionError("somebody waited"))
        world.run(seconds)
        return world

    def compare(self, seed, **options):
        before = self.drive(Before, BeforeCache, seed, idle_interval=None, **options)
        idle = {} if options["polls"] else {"idle_interval": None}
        after = self.drive(dashboard.Sampler, session_cache.MetadataCache, seed, **idle, **options)
        self.assertGreater(len(before.ticks), options["seconds"] / 4)
        for name in ("ticks", "fetches", "gpu"):
            self.assertEqual(getattr(before, name), getattr(after, name))
        old, new = before.named("poll"), after.named("poll")
        self.assertEqual([at for at, _ in old], [at for at, _ in new])
        overdue = 0
        for (at, one), (_, two) in zip(old, new):
            self.assertEqual(set(two["sampling"]) - set(one["sampling"]), NEW)
            self.assertIs(two["sampling"]["idle"], False)
            two = {**two, "sampling": {key: two["sampling"][key] for key in one["sampling"]}}
            self.assertEqual(one, two, at)
            overdue += OVERDUE in one["sampling"]["warnings"]
        return overdue, sum(session_cache.OUT_OF_DATE in frame["session_sampling"]["warnings"] for _, frame in old)

    def test_with_a_viewer_polling(self):
        found = [self.compare(seed, seconds=600, polls=True) for seed in range(12)]
        # The runs reach what they compare: late samples and out-of-date metadata.
        self.assertGreater(sum(overdue for overdue, _ in found), 20)
        self.assertGreater(sum(old for _, old in found), 20)

    def test_with_idle_sampling_off_and_nobody_looking(self):
        for seed in range(4):
            self.compare(100 + seed, seconds=600, polls=False)

    def test_overdue_while_active_is_the_old_comparison_to_the_last_bit(self):
        dice = random.Random(92)
        for interval in (0.1, 0.7, 2, 2.3, 3.1, 60):
            self.world = World()
            sampler = self.make(interval=interval)
            limit = max(5, 2 * interval)
            for _ in range(200):
                self.world.now += dice.uniform(0.1, 100)
                sampler.viewed()
                sampler.sample()
                started = self.world.now
                self.assertFalse(sampler.pace(started))
                edge = started + limit
                for now in (edge - 1e-9, edge, edge + 1e-9, started + dice.uniform(0, 2 * limit)):
                    self.world.now = now
                    old = Before.read(sampler)["sampling"]
                    new = sampler.read()["sampling"]
                    self.assertEqual({key: new[key] for key in old}, old)
                self.world.now = started


class Threads(unittest.TestCase):
    """Real threads and a real server, with a sampler that is idle after its first tick."""

    def setUp(self):
        self.gate, self.sampled = threading.Event(), 0
        self.gate.set()
        self.enterContext(mock.patch.object(cli, "snapshot", side_effect=self.snapshot))
        self.enterContext(mock.patch.object(session_monitor, "fetch_metadata", return_value=BUNDLE))
        self.enterContext(mock.patch.object(session_monitor, "probe_sessions", return_value=observation(1)))

        class Quick(dashboard.Sampler):
            def __init__(this, *args, **kwargs):
                super().__init__(*args, **kwargs)
                this.idle_after = -1.0
                self.sampler = this

        self.quick = Quick

    def snapshot(self, *args, **kwargs):
        self.sampled += 1
        self.gate.wait(10)
        return controlled()

    def until(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.002)

    def start(self):
        sampler = self.quick(Path("unused"), 0.1, "/fixture/orca", idle_interval=300)
        self.addCleanup(sampler.close)
        stopped = threading.Event()
        thread = threading.Thread(target=sampler.run, args=(stopped,), daemon=True)  # a failure ends the run too
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(sampler.stop)
        self.addCleanup(stopped.set)
        self.addCleanup(self.gate.set)
        self.until(lambda: sampler._idle)
        time.sleep(0.12)  # the frame is now older than one interval
        return sampler, stopped, thread

    def serve(self, sampler):
        server = dashboard.DashboardServer(sampler, 0)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.url = urlsplit(server.url)
        return server

    def get(self, results, headers=()):
        with contextlib.closing(HTTPConnection(self.url.hostname, self.url.port, timeout=5)) as conn:
            conn.request("GET", "/api/snapshot", headers={
                "Authorization": "Bearer " + self.url.fragment.removeprefix("token="), **dict(headers)})
            response = conn.getresponse()
            results.append((response.status, json.loads(response.read())))

    def waiting(self, sampler):
        with sampler._lock:
            return len(sampler._changed._waiters)

    def ask(self, count):
        results = []
        threads = [threading.Thread(target=self.get, args=(results,)) for _ in range(count)]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join, 5)
        return results, threads

    def test_eight_waiting_viewers_share_one_sample(self):
        sampler, _, _ = self.start()
        self.serve(sampler)
        self.gate.clear()
        results, threads = self.ask(8)
        self.until(lambda: self.waiting(sampler) == 8)  # every handler slot
        self.assertEqual(results, [])
        self.gate.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual([status for status, _ in results], [200] * 8)
        self.assertEqual({frame["sequence"] for _, frame in results}, {2})
        self.assertLess(max(frame["sampling"]["age_seconds"] for _, frame in results), 2)
        peeked = []
        self.get(peeked, {"Dashboard-Peek": "1"})
        self.assertEqual(peeked[0][0], 200)

    def test_a_stop_ends_the_idle_wait_at_once(self):
        sampler, stopped, thread = self.start()
        self.until(lambda: self.waiting(sampler) == 1)
        started = time.monotonic()
        stopped.set()
        sampler.stop()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.sampled, 1)

    def test_a_stop_ends_waiting_requests_at_once(self):
        sampler, stopped, _ = self.start()
        self.serve(sampler)
        self.gate.clear()
        started = time.monotonic()
        results, threads = self.ask(3)
        self.until(lambda: self.waiting(sampler) == 3)
        sampler.stop()
        for thread in threads:
            thread.join(5)
        self.assertLess(time.monotonic() - started, 1.5)  # not the two seconds of the bound
        self.assertEqual([frame["sequence"] for _, frame in results], [1] * 3)
        self.get(results)  # nor does a later one wait
        self.assertLess(time.monotonic() - started, 1.5)

    def test_a_signal_ends_an_idle_dashboard_at_once(self):
        main = threading.main_thread()
        self.assertIs(threading.current_thread(), main)
        for number, handler in ((signal.SIGINT, signal.default_int_handler), (signal.SIGTERM, signal.SIG_DFL)):
            self.addCleanup(signal.signal, number, signal.signal(number, handler))
        self.enterContext(mock.patch.object(dashboard, "Sampler", self.quick))
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=number):
                self.sampler, times = None, []

                def interrupt():
                    try:
                        self.until(lambda: self.sampler is not None and self.sampler._idle
                                   and self.waiting(self.sampler) == 1)
                        times.append(time.monotonic())
                    finally:
                        signal.pthread_kill(main.ident, number)

                helper = threading.Thread(target=interrupt)
                helper.start()
                self.addCleanup(helper.join, 5)
                with contextlib.redirect_stdout(io.StringIO()):
                    status = cli.main(["dashboard", "--port", "0", "--interval", "0.1", "--discovery", "orca"])
                self.assertEqual(status, 130)
                self.assertLess(time.monotonic() - times[0], 1.5)
                self.assertEqual(self.sampler.idle_interval, 40)

    def test_the_end_of_the_http_loop_ends_an_idle_dashboard(self):
        self.enterContext(mock.patch.object(dashboard, "Sampler", self.quick))

        def loop(server, poll_interval):
            self.until(lambda: self.sampler._idle and self.waiting(self.sampler) == 1)

        started = time.monotonic()
        with mock.patch.object(dashboard.DashboardServer, "serve_forever", loop), \
                mock.patch.object(dashboard.DashboardServer, "shutdown"), \
                contextlib.redirect_stdout(io.StringIO()):
            dashboard.serve(Path("unused"), port=0, interval=0.1, discovery="orca")
        self.assertLess(time.monotonic() - started, 4)


class WatchedThreads(Threads):
    """The same with a real look every interval, that is all the time at 0.1 s."""

    def setUp(self):
        super().setUp()
        self.looks, quick = 0, self.quick

        class Watching(quick):
            def __init__(this, *args, **kwargs):
                super().__init__(*args, **kwargs)
                this._watch = self.look

        self.quick = Watching

    def look(self):
        self.looks += 1

    def test_it_looks_all_the_time_and_does_not_sample(self):
        self.start()
        self.until(lambda: self.looks > 3)
        self.assertEqual(self.sampled, 1)


class Loop(unittest.TestCase):
    def test_the_http_loop_wakes_twice_a_second(self):
        with mock.patch.object(dashboard.DashboardServer, "serve_forever") as loop, \
                mock.patch.object(dashboard.DashboardServer, "shutdown"), \
                mock.patch.object(dashboard.Sampler, "run"), contextlib.redirect_stdout(io.StringIO()):
            dashboard.serve(Path("unused"), port=0, discovery="orca")
        loop.assert_called_once_with(poll_interval=0.5)  # 0.1 in 0.9.1


class Option(unittest.TestCase):
    def run_cli(self, *options):
        with mock.patch.object(dashboard, "serve") as serve, mock.patch.object(
                cli.records, "default_state_dir", return_value=Path("unused")):
            self.assertEqual(cli.main(["dashboard", *options]), 0)
        return serve.call_args.kwargs["idle_interval"]

    def test_default_numbers_and_off(self):
        self.assertEqual(self.run_cli(), 40)
        self.assertEqual(self.run_cli("--idle-interval", "90"), 90)
        self.assertEqual(self.run_cli("--idle-interval", "2"), 2)
        self.assertIsNone(self.run_cli("--idle-interval", "off"))
        self.assertIsNone(self.run_cli("--interval", "60", "--idle-interval", "off"))
        self.assertEqual(self.run_cli("--interval", "60"), 60)  # valid in 0.9.1, so still valid

    def test_serve_gives_the_option_to_the_sampler(self):
        for value in (55, None):
            with mock.patch.object(dashboard, "Sampler", side_effect=RuntimeError("far enough")) as sampler:
                with self.assertRaisesRegex(RuntimeError, "far enough"):
                    dashboard.serve(Path("unused"), port=0, idle_interval=value)
            self.assertEqual(sampler.call_args.kwargs["idle_interval"], value)

    def test_the_api_document_covers_the_interface(self):
        text = (Path(__file__).resolve().parent.parent / "docs" / "DASHBOARD_API.md").read_text(encoding="utf-8")
        for name in (*sorted(NEW), "Dashboard-Peek: 1", "--idle-interval", "--idle-interval off",
                     "Sampler overdue. No fresh frame available."):
            self.assertIn(f"`{name}`", text)

    def test_bad_values_are_refused(self):
        for options in (("1.9",), ("0",), ("-1",), ("NaN",), ("inf",), ("OFF",), ("",), ("none",),
                        ("31536001",), ("40", "--interval", "41")):
            error = io.StringIO()
            with self.subTest(options=options), contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit) as stop:
                    self.run_cli("--idle-interval", *options)
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("argument --idle-interval", error.getvalue())


if __name__ == "__main__":
    unittest.main()
