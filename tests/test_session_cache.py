"""Dashboard Orca metadata cache: refresh policy, cached observation and worker. No real Orca."""

import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from wsl_resource import cli, dashboard, session_cache, session_monitor, session_records
from wsl_resource.session_monitor import Metadata

if __package__:
    from . import test_session_monitor as fixture
    from .test_dashboard import controlled
    from .test_session_cli import BUNDLE, observation, primed, settle
else:
    import test_session_monitor as fixture
    from test_dashboard import controlled
    from test_session_cli import BUNDLE, observation, primed, settle

PRIVATE = fixture.PRIVATE
ENVELOPE = {kind: json.dumps(fixture.envelope(kind, [])) for kind in ("agent", "terminal")}


def rows(name):
    return Metadata(agents=((("orcaSessionId", name),),), status="ok", monotonic_ns=1, boot_ticks=2**62)


def view(raw_roots="A", verified=("s1",), reasons=()):
    """A cached observation and its projected rows, as _observe_sessions hands them over."""
    raw = {"agent_roots": raw_roots,
           "sessions": [{"coverage": {"reasons": list(reasons)}}]}
    sessions = [{"id": name, "mapping_status": "verified"} for name in verified]
    return raw, sessions


def fake_cli(directory, body):
    """A stand-in Orca CLI. The real one is never run by the suite."""
    path = Path(directory) / "orca"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o700)
    return str(path)


class Policy(unittest.TestCase):
    """Rules (a)-(d), spacing, backoff, staleness and expiry with an injected clock.

    As in the dashboard, a refresh started at one tick is consumed by the next."""

    def setUp(self):
        self.now = 0.0
        self.viewer = True  # a browser polls /api/snapshot every couple of seconds
        self.results = []
        self.gate, self.entered = threading.Event(), threading.Event()
        self.addCleanup(self.gate.set)
        self.fetch = self.enterContext(mock.patch.object(session_monitor, "fetch_metadata",
                                                         side_effect=self.answer))
        self.cache = self.make()

    def make(self, interval=30.0):
        cache = session_cache.MetadataCache("/fixture/orca", False, 6.0, interval, lambda: self.now)
        self.addCleanup(cache.close)
        return cache

    def answer(self, *args, **kwargs):
        result = self.results.pop(0) if self.results else BUNDLE
        if result == "stuck":
            self.entered.set()
            self.gate.wait(10)
            return BUNDLE
        if isinstance(result, Exception):
            raise result
        return result

    def wait(self, cache=None):
        cache = cache or self.cache
        with cache._condition:
            self.assertTrue(cache._condition.wait_for(
                lambda: not cache.in_flight or cache._result is not None, 2))

    def tick(self, now, *changes, cache=None, settle=True):
        """One session tick: poll, take, observe. Returns the bundle and status taken."""
        cache = cache or self.cache
        self.now = now
        if self.viewer:
            cache.seen()
        cache.poll(now)
        self.urgent = cache.urgent
        bundle, status = cache.take(now)
        if bundle is not None:
            cache.observed(*(changes or view()), now)
        if settle:
            self.wait(cache)  # the worker finishes between ticks
        return bundle, status

    def test_first_refresh_then_no_cli_call_on_unchanged_ticks(self):
        self.assertEqual(self.tick(0), (None, "waiting"))  # (a) starts in the background
        self.assertEqual(self.fetch.call_count, 1)
        self.fetch.assert_called_with("/fixture/orca", optional=False, seconds=5.0, compile_cache=True,
                                      owner=self.cache._owner)
        self.assertEqual(self.tick(2), (BUNDLE, "ok"))
        self.assertTrue(self.urgent)  # new rows are observed at once
        self.assertFalse(self.cache.urgent)
        for now in range(6, 30, 6):
            self.assertEqual(self.tick(now), (BUNDLE, "ok"))
            self.assertFalse(self.urgent)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.cache.status.report(29), {
            "metadata_status": "ok", "metadata_sequence": 1, "metadata_age_seconds": 29,
            "metadata_interval_seconds": 30})
        self.assertEqual(self.tick(30), (BUNDLE, "ok"))  # (b) periodic, while viewed
        self.assertEqual(self.fetch.call_count, 2)
        self.tick(36)
        self.assertFalse(self.urgent)  # same rows: no extra observation
        self.assertEqual(self.cache.status.sequence, 2)
        self.assertEqual(self.cache.status.report(36)["metadata_age_seconds"], 6)
        self.assertEqual(self.fetch.call_count, 2)

    def test_periodic_rule_waits_for_a_viewer_but_keeps_the_bundle_usable(self):
        self.viewer, self.now = False, -1000.0
        cache = self.make()  # last viewed long ago
        for now in range(0, 84, 6):
            self.tick(now, cache=cache)
        self.assertEqual(self.fetch.call_count, 1)
        self.tick(84, cache=cache)  # (a) the bundle would expire before the next tick
        self.assertEqual(self.fetch.call_count, 2)
        for now in range(90, 120, 6):
            self.tick(now, cache=cache)
        self.assertEqual(self.fetch.call_count, 2)
        self.now = 120
        cache.seen()  # the first snapshot request after the pause: (b) is due
        self.tick(120, cache=cache)
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(126, cache=cache)
        self.tick(132, cache=cache)
        self.assertEqual(self.fetch.call_count, 3)

    def test_local_changes_refresh_even_without_a_viewer(self):
        self.viewer, self.now = False, -1000.0
        cache = self.make()
        self.tick(0, cache=cache)
        self.tick(6, *view("A"), cache=cache)  # adopts the first census as the baseline
        self.assertEqual(self.fetch.call_count, 1)
        self.tick(12, *view("B"), cache=cache)  # (c) candidate agent roots changed
        self.assertEqual(self.fetch.call_count, 2)
        self.tick(18, *view("B"), cache=cache)
        self.assertTrue(self.urgent)  # a refresh for a local change is observed at once
        self.assertEqual(self.fetch.call_count, 2)
        self.tick(24, *view("B", verified=()), cache=cache)  # (d) a verified session is gone
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(30, *view("B", verified=()), cache=cache)
        self.assertEqual(self.fetch.call_count, 3)
        # The observation withheld a root that settles now: one refresh, a tick of margin later.
        cache.roots.ticks, cache.roots.waiting = 0, {(60, 2000, "term_main", "codex"): 0}
        self.tick(36, *view("B", verified=()), cache=cache)
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(42, *view("B", verified=()), cache=cache)
        self.assertEqual(self.fetch.call_count, 4)

    def test_withheld_root_schedules_one_refresh_when_it_settles(self):
        self.tick(0)
        self.tick(2)  # the first bundle is adopted
        # The observation withholds a new root that settles 10 s after this census.
        self.cache.roots.ticks = 0
        self.cache.roots.waiting = {(60, 2000, "term_main", "codex"): 10 * os.sysconf("SC_CLK_TCK")}
        self.tick(6, *view("B"))  # (c) the roots changed: refresh at once, still too early
        self.assertEqual(self.fetch.call_count, 2)
        for now in (8, 10, 12, 14, 16):  # withheld on every tick, but nothing more until it settles
            self.tick(now, *view("B"))
            self.assertEqual(self.fetch.call_count, 2)
        self.tick(18, *view("B"))
        self.assertEqual(self.fetch.call_count, 3)  # one refresh once it has settled (16.01)
        self.tick(20, *view("B"))
        self.assertTrue(self.urgent)  # and it is observed at once
        for now in range(22, 36, 2):  # still withheld (Orca slower than SETTLE): no second one
            self.tick(now, *view("B"))
        self.assertEqual(self.fetch.call_count, 3)
        self.cache.roots.became = {}  # the root is gone; a new root with the same key could schedule again
        self.tick(36, *view("B"))
        self.assertEqual(self.cache._scheduled, set())

    def test_refreshes_are_spaced_and_never_backlogged(self):
        self.tick(0)
        self.tick(2, *view("A"))
        self.tick(3, *view("B"))
        self.tick(5, *view("B"))
        self.assertEqual(self.fetch.call_count, 1)  # within one session interval of the last start
        self.results = ["stuck"]
        self.tick(6, *view("B"), settle=False)
        self.assertTrue(self.entered.wait(2))
        for now, roots in ((7, "C"), (12, "D"), (20, "E")):
            self.tick(now, *view(roots), settle=False)
        self.assertEqual(self.fetch.call_count, 2)  # one in flight, no queue
        self.gate.set()
        self.wait()
        self.tick(21, *view("E"))  # E differs from B, the roots when the refresh started
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(22, *view("E"))
        self.tick(28, *view("E"))
        self.assertEqual(self.fetch.call_count, 3)

    def test_different_rows_are_observed_on_the_next_tick(self):
        self.results = [rows("one"), rows("one"), rows("two")]
        self.tick(0)
        self.tick(2)
        self.tick(30)
        self.tick(36)
        self.assertFalse(self.urgent)
        self.tick(60)
        self.assertEqual(self.tick(66), (rows("two"), "ok"))
        self.assertTrue(self.urgent)
        self.assertEqual(self.fetch.call_count, 3)

    def test_failed_refresh_keeps_last_bundle_and_backs_off(self):
        failed = Metadata(warnings=("agent metadata timeout",), status="error", monotonic_ns=1, boot_ticks=1)
        self.results = [BUNDLE, failed, None, RuntimeError(PRIVATE), BUNDLE]
        self.tick(0)
        self.tick(2)
        self.tick(30)  # periodic refresh fails
        self.assertEqual(self.tick(32), (BUNDLE, "ok"))  # the cached mapping survives
        self.assertEqual(self.cache.status.report(32), {
            "metadata_status": "error", "metadata_sequence": 1, "metadata_age_seconds": 32,
            "metadata_interval_seconds": 30})
        self.tick(35)
        self.assertEqual(self.fetch.call_count, 2)
        self.tick(36)  # retry after 6 s
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(37)
        self.assertEqual(self.cache.status.status, "unavailable")  # optional client gone
        self.tick(47)
        self.assertEqual(self.fetch.call_count, 3)
        self.tick(48)  # then 12 s
        self.tick(49)
        self.assertEqual(self.cache.status.status, "error")
        self.assertNotIn(PRIVATE, json.dumps(self.cache.status.report(49)))
        self.tick(71)
        self.assertEqual(self.fetch.call_count, 4)
        self.tick(72)  # then 24 s
        self.tick(73)
        self.assertEqual((self.fetch.call_count, self.cache.status.status, self.cache.status.sequence), (5, "ok", 2))
        self.assertEqual(self.cache.status.report(73)["metadata_age_seconds"], 1)

    def test_staleness_warning_then_failure_like_today(self):
        failed = Metadata(warnings=("agent metadata timeout",), status="error")
        self.results = [BUNDLE] + [failed] * 4
        self.tick(0)
        self.tick(2)
        for now in (30, 36, 42, 48, 54):
            self.tick(now)
        self.assertEqual(self.tick(60), (BUNDLE, "ok"))
        self.assertEqual(self.cache.warnings(60), set())
        self.tick(61)
        self.assertEqual(self.cache.warnings(61), {session_cache.OUT_OF_DATE})
        self.tick(72)
        self.assertEqual(self.tick(89), (BUNDLE, "ok"))
        self.assertEqual(self.tick(90), (failed, "error"))  # max(3 x 30, 90): 0.7.1's failure output
        self.assertEqual(self.cache.warnings(90), set())
        self.assertEqual(self.fetch.call_count, 5)
        self.tick(120)  # 72 + 48
        self.assertEqual(self.fetch.call_count, 6)
        self.assertEqual(self.tick(121), (BUNDLE, "ok"))
        self.assertTrue(self.urgent)
        self.assertEqual(self.cache.expiry, 90)
        self.assertEqual(self.make(45).expiry, 135)

    def test_slow_refresh_lets_the_bundle_expire(self):
        self.tick(0)
        self.tick(2)
        self.results = ["stuck"]
        for now in range(30, 90, 6):
            self.assertEqual(self.tick(now, settle=False), (BUNDLE, "ok"))
            self.assertTrue(self.entered.wait(2))
        self.assertEqual(self.cache.warnings(84), {session_cache.OUT_OF_DATE})
        self.assertEqual(self.cache.status.status, "ok")
        self.assertEqual(self.tick(90, settle=False), (None, "expired"))
        self.assertEqual(self.fetch.call_count, 2)
        self.gate.set()
        self.wait()
        self.assertEqual(self.tick(91), (BUNDLE, "ok"))
        self.assertTrue(self.urgent)

    def test_failed_bundle_reproduces_fresh_failure_until_one_succeeds(self):
        failed = Metadata(warnings=("agent metadata timeout",), status="error")
        self.results = [failed, None]
        self.tick(0)
        self.assertEqual(self.tick(1), (failed, "error"))
        self.tick(6)
        self.assertEqual(self.tick(7), (None, "unavailable"))
        self.assertEqual(self.cache.status.sequence, 0)

    def test_worker_that_cannot_start_reports_an_error(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError(PRIVATE)):
            self.cache.poll(0)
        self.cache.poll(1)
        self.assertEqual(self.cache.status.status, "error")
        self.assertFalse(self.cache.in_flight)
        self.fetch.assert_not_called()

    def test_close_with_a_stuck_refresh_is_bounded(self):
        self.results = ["stuck"]
        self.cache.poll(0)
        self.assertTrue(self.entered.wait(2))
        started = time.monotonic()
        self.cache.close()
        self.assertLess(time.monotonic() - started, 1.5)
        self.cache.poll(30)
        self.assertEqual(self.fetch.call_count, 1)  # never another refresh after close


class CachedObservation(fixture.Fixture):
    """The cached path applies every procfs check. Metadata can only make rows late."""

    def bundle(self, ticks=None):
        with contextlib.ExitStack() as stack:
            if ticks is not None:
                stack.enter_context(mock.patch.object(session_monitor.time, "clock_gettime_ns",
                                                      return_value=ticks * 10**7))
            return session_monitor.fetch_metadata(sys.executable)

    def pair(self, bundle, previous=(None, None)):
        fresh = session_monitor.probe_sessions(previous[0], proc_root=self.proc, orca_cli=sys.executable)
        cached = session_monitor.probe_sessions(previous[1], proc_root=self.proc, metadata=bundle)
        self.assertNotIn(PRIVATE, json.dumps(cached))
        return fresh, cached

    def same(self, fresh, cached):
        extra = {key: cached.pop(key) for key in ("metadata_monotonic_ns", "agent_roots")}
        cached["timestamp_utc"] = fresh["timestamp_utc"]
        self.assertEqual(cached, fresh)
        return extra

    def test_cached_observation_matches_fresh_and_recorder_drops_additions(self):
        bundle = self.bundle()
        self.assertEqual(self.query.call_count, 2)
        previous = (None, None)
        steps = [lambda: None,
                 lambda: self.node(11, comm="child", ppid=50, user=90),
                 lambda: self.node(50, user=400),
                 lambda: self.node(50, uid=os.getuid() + 1),
                 lambda: self.node(50, group="/other.scope"),
                 lambda: self.namespace(50, ns=300),
                 lambda: self.node(50, start=31)]
        for step in steps:
            step()
            fresh, cached = self.pair(bundle, previous)
            cached["timestamp_utc"] = fresh["timestamp_utc"]
            filtered = session_records._snapshot(cached)
            extra = self.same(fresh, cached)
            self.assertEqual(extra["metadata_monotonic_ns"], bundle.monotonic_ns)
            self.assertRegex(extra["agent_roots"], "^[0-9a-f]{64}$")
            self.assertEqual(filtered, session_records._snapshot(fresh))
            previous = (fresh, cached)
            self.clock.return_value += 2 * 10**9
        self.assertEqual(self.query.call_count, 2 + 2 * len(steps))  # only the fresh path ran the CLI
        self.assertTrue(all(c.kwargs == {} for c in self.query.call_args_list[2:]))

    def test_session_commands_keep_the_fresh_synchronous_path(self):
        self.snap()
        self.assertEqual([(c.args[1], c.kwargs) for c in self.query.call_args_list],
                         [("agent", {}), ("terminal", {})])
        self.assertNotIn("metadata_monotonic_ns", self.snap())

    def test_failed_bundle_matches_fresh_failure(self):
        self.query.side_effect = TimeoutError(PRIVATE)
        bundle = self.bundle()
        self.assertEqual(bundle.status, "error")
        self.assertEqual(bundle.warnings, ("agent metadata timeout", "terminal metadata timeout"))
        self.same(*self.pair(bundle))

    def test_bundle_status(self):
        self.assertEqual(self.bundle().status, "ok")
        self.metadata["agent"]["result"]["hostScope"]["omittedHostIds"] = ["remote"]
        self.assertEqual(self.bundle().status, "partial")
        self.query.side_effect = ValueError(PRIVATE)
        self.assertEqual(self.bundle().status, "error")
        with mock.patch.object(session_monitor, "_executable", side_effect=OSError):
            self.assertEqual(session_monitor.fetch_metadata(sys.executable).status, "unavailable")
            self.assertIsNone(session_monitor.fetch_metadata(sys.executable, optional=True))
        self.assertEqual(session_monitor.fetch_metadata(sys.executable).monotonic_ns, self.clock.return_value)

    def observe(self, bundle, previous, roots, ticks):
        """A cached observation whose census ends at the given boot clock tick."""
        with mock.patch.object(session_monitor, "_boot_ticks", return_value=ticks):
            return session_monitor.probe_sessions(previous, proc_root=self.proc, metadata=bundle, roots=roots)

    def test_new_process_in_the_same_terminal_waits_until_it_settles(self):
        self.assertEqual(session_monitor.SETTLE, 10.0)
        roots = session_monitor.Roots()
        # The root started at tick 30 and is in the first census, so it counts from its start.
        early = self.observe(self.bundle(ticks=1029), None, roots, 1100)
        self.assertIn("metadata_stale", early["sessions"][0]["coverage"]["reasons"])
        self.assertEqual(roots.waiting, {(50, 30, "term_main", "codex"): 1030})
        first = self.observe(self.bundle(ticks=1030), early, roots, 1200)
        self.assertEqual(first["sessions"][0]["root"]["pid"], 50)
        self.assertEqual(roots.waiting, {})
        # The agent exits and a new one starts in the same terminal with the same identity.
        # Orca registers its session a moment later, so metadata fetched after the start
        # can still name the previous session. The new root counts from the census that saw it.
        for name in ("stat", "status", "cgroup", "environ", "ns/pid"):
            (self.proc / "50" / name).unlink()
        self.node(60, start=2000)
        withheld = self.observe(self.bundle(ticks=2100), first, roots, 2200)
        row = withheld["sessions"][0]
        self.assertEqual(row["mapping_status"], "unavailable")
        self.assertIn("metadata_stale", row["coverage"]["reasons"])
        self.assertIsNone(row["root"])
        self.assertIsNone(row["instance_key"])
        self.assertEqual(row["members"], [])
        self.assertIsNone(row["metrics"]["process_count"])
        self.assertEqual(roots.waiting, {(60, 2000, "term_main", "codex"): 3200})
        self.assertEqual(roots.became, {(60, 2000, "term_main", "codex"): 2200})
        early = self.observe(self.bundle(ticks=3199), withheld, roots, 3300)
        self.assertIn("metadata_stale", early["sessions"][0]["coverage"]["reasons"])
        newer = self.bundle(ticks=3200)
        fresh = session_monitor.probe_sessions(withheld, proc_root=self.proc, orca_cli=sys.executable)
        cached = self.observe(newer, withheld, roots, 3400)
        self.assertEqual(cached["sessions"][0]["root"]["pid"], 60)
        self.assertEqual(cached["sessions"][0]["mapping_status"], "verified")
        self.same(fresh, cached)

    def test_exec_in_an_older_shell_counts_from_first_sight(self):
        roots = session_monitor.Roots()
        self.node(50, comm="bash")  # a shell in the terminal since tick 30
        bundle = self.bundle(ticks=5000)
        shell = self.observe(bundle, None, roots, 5100)
        self.assertEqual(shell["sessions"][0]["mapping_status"], "unmapped")
        self.node(50)  # exec: the same PID and start time, now an agent
        execd = self.observe(bundle, shell, roots, 5200)
        self.assertIn("metadata_stale", execd["sessions"][0]["coverage"]["reasons"])
        self.assertEqual(roots.waiting, {(50, 30, "term_main", "codex"): 6200})
        late = self.observe(self.bundle(ticks=6199), execd, roots, 6300)
        self.assertEqual(late["sessions"][0]["mapping_status"], "unavailable")
        settled = self.observe(self.bundle(ticks=6200), late, roots, 6400)
        self.assertEqual(settled["sessions"][0]["mapping_status"], "verified")

    def test_without_a_record_every_root_counts_from_its_start(self):
        for ticks, status in ((1029, "unavailable"), (1030, "verified")):
            snapshot = session_monitor.probe_sessions(None, proc_root=self.proc, metadata=self.bundle(ticks))
            self.assertEqual(snapshot["sessions"][0]["mapping_status"], status)

    def test_unknown_fetch_time_vouches_for_no_root(self):
        bundle = self.bundle()
        unknown = Metadata(bundle.agents, bundle.terminals, status="ok", monotonic_ns=1, boot_ticks=None)
        row = self.pair(unknown)[1]["sessions"][0]
        self.assertEqual(row["mapping_status"], "unavailable")
        self.assertIn("metadata_stale", row["coverage"]["reasons"])

    def test_candidate_root_digest(self):
        bundle = self.bundle()

        def roots():
            return session_monitor.probe_sessions(None, proc_root=self.proc, metadata=bundle)["agent_roots"]

        base = roots()
        self.node(50, user=900)
        self.node(11, comm="child", ppid=50)
        self.node(12, ppid=11)  # an agent below the root in the same terminal
        outside = self.node(13, comm="claude")
        (outside / "environ").write_bytes(b"PATH=/bin\0")  # an agent outside every Orca terminal
        self.assertEqual(roots(), base)
        other = self.node(70, "other")
        self.assertNotEqual(roots(), base)
        (other / "stat").unlink()
        self.assertEqual(roots(), base)
        self.node(50, start=31)  # the same PID restarted
        self.assertNotEqual(roots(), base)
        self.node(50)
        hidden = self.node(80, "hidden")
        (hidden / "environ").chmod(0)
        if os.geteuid() != 0:
            self.assertNotEqual(roots(), base)  # unreadable identity counts as a candidate

    def test_cached_observation_without_eligible_rows_still_takes_a_census(self):
        bundle = Metadata(status="ok", monotonic_ns=1, boot_ticks=2**62)
        snapshot = session_monitor.probe_sessions(None, proc_root=self.proc, metadata=bundle)
        self.assertEqual(snapshot["sessions"], [])
        self.assertFalse(snapshot["coverage"]["census_complete"])
        self.assertIsNotNone(snapshot["agent_roots"])


class Client(unittest.TestCase):
    """The real subprocess path with a stand-in CLI."""

    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())

    def test_compile_cache_reaches_only_the_dashboard_client(self):
        record = Path(self.dir) / "env"
        script = fake_cli(self.dir, f'echo "${{NODE_COMPILE_CACHE-none}}" >> {record}\n'
                                    f"echo '{ENVELOPE['agent']}'\n")
        with mock.patch.dict(os.environ, NODE_COMPILE_CACHE="/inherited", NODE_OPTIONS="--require=x"):
            session_monitor._query(script, "agent")
            session_monitor._query(script, "agent", cache="/private/cache")
        self.assertEqual(record.read_text().split(), ["none", "/private/cache"])

    def test_close_kills_only_the_client_it_started(self):
        marker = Path(self.dir) / "pid"
        script = fake_cli(self.dir, f"echo $$ > {marker}.tmp && mv {marker}.tmp {marker}\nexec sleep 30\n")
        bystander = subprocess.Popen(["sleep", "30"])
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        cache = session_cache.MetadataCache(script, False, 6.0, 30.0, time.monotonic)
        with mock.patch.object(session_monitor, "compile_cache_directory", return_value=None):
            cache.poll(time.monotonic())
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            pid = int(marker.read_text())
            started = time.monotonic()
            cache.close()
            self.assertLess(time.monotonic() - started, 1.5)
            cache._thread.join(2)
        self.assertFalse(cache._thread.is_alive())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)  # killed and reaped by its own query
        self.assertIsNone(bystander.poll())
        self.assertEqual(cache._result[0], "error")


class Ticks(unittest.TestCase):
    """The sampler thread never waits for the Orca CLI."""

    def test_tick_is_not_delayed_by_a_sleeping_cli(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        script = fake_cli(directory, "exec sleep 3\n")
        self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.enterContext(mock.patch.object(session_monitor, "compile_cache_directory", return_value=None))
        sampler = dashboard.Sampler(Path("unused"), 0.1, script, session_interval=0.1)
        self.addCleanup(sampler.close)
        durations = []
        for _ in range(3):
            started = time.monotonic()
            sampler.sample()
            durations.append(time.monotonic() - started)
            time.sleep(0.1)
        self.assertTrue(sampler._metadata.in_flight)
        self.assertLess(max(durations), 1.0)
        frame = sampler.read()
        self.assertEqual(frame["session_sampling"]["metadata_status"], "waiting")
        self.assertEqual(frame["sessions"], [])
        started = time.monotonic()
        sampler.close()
        self.assertLess(time.monotonic() - started, 1.5)


class Frames(unittest.TestCase):
    """Staleness and expiry reach the frame. Process discovery has no cache."""

    def setUp(self):
        self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.observer = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                            return_value=observation(1)))
        self.fetch = self.enterContext(mock.patch.object(session_monitor, "fetch_metadata", return_value=BUNDLE))
        self.clock = self.enterContext(mock.patch.object(dashboard, "time"))
        self.clock.monotonic.return_value = 10
        # The metadata cache's suspend-aware clock follows the mocked monotonic clock.
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.clock.monotonic.return_value))
        self.sampler = primed(dashboard.Sampler(Path("unused"), 2, "/fixture/orca"), self)

    def tick(self, now):
        self.clock.monotonic.return_value = now
        settle(self.sampler)
        self.sampler.sample()
        return self.sampler.read()["session_sampling"]

    def test_out_of_date_warning_then_expiry(self):
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def stuck(*args, **kwargs):
            entered.set()
            gate.wait(10)
            return BUNDLE

        self.assertEqual(self.tick(10)["status"], "ok")
        self.fetch.side_effect = stuck
        self.clock.monotonic.return_value = 40
        self.sampler.sample()  # (b) starts a refresh that does not return
        self.assertTrue(entered.wait(2))
        for now in (46, 52, 58, 64, 70):
            self.clock.monotonic.return_value = now
            self.sampler.sample()
            self.assertEqual(self.sampler.read()["session_sampling"]["status"], "ok")
        self.observer.reset_mock()
        self.clock.monotonic.return_value = 76
        self.sampler.sample()
        report = self.sampler.read()["session_sampling"]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["warnings"], [session_cache.OUT_OF_DATE])
        self.assertEqual((report["metadata_status"], report["metadata_age_seconds"]), ("ok", 66))
        self.observer.assert_called_once_with(mock.ANY, metadata=BUNDLE, roots=self.sampler._metadata.roots,
                                              states={})
        self.clock.monotonic.return_value = 100
        self.sampler.sample()
        report = self.sampler.read()["session_sampling"]
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["warnings"], [session_cache.EXPIRED])
        self.assertIsNone(self.sampler._observed)
        self.assertEqual(self.sampler.read()["sessions"], [])
        gate.set()
        late = self.tick(101)  # the late refresh is observed on the next base tick
        self.assertEqual(late["metadata_sequence"], 2)
        self.assertEqual(late["status"], "partial")  # age counts from the fetch start (40)
        self.assertEqual(late["warnings"], [session_cache.OUT_OF_DATE])
        self.assertEqual(self.fetch.call_count, 2)  # nobody viewed the dashboard since 10
        self.sampler.viewed()
        self.tick(107)  # (b) resumes with the first request
        current = self.tick(113)
        self.assertEqual((current["status"], current["metadata_sequence"]), ("ok", 3))

    def test_option_is_at_least_the_session_interval(self):
        sampler = dashboard.Sampler(Path("unused"), 2, session_interval=40, metadata_interval=30)
        self.addCleanup(sampler.close)
        self.assertEqual(sampler.read()["session_sampling"]["metadata_interval_seconds"], 40)
        self.assertEqual(sampler._metadata.expiry, 120)
        for bad in (0, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                dashboard.Sampler(Path("unused"), 2, metadata_interval=bad)


class Suspend(unittest.TestCase):
    """Bundle age includes suspended time: the cache runs on CLOCK_BOOTTIME, not the monotonic clock."""

    def setUp(self):
        self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.enterContext(mock.patch.object(session_monitor, "probe_sessions", return_value=observation(1)))
        self.fetch = self.enterContext(mock.patch.object(session_monitor, "fetch_metadata", return_value=BUNDLE))
        self.clock = self.enterContext(mock.patch.object(dashboard, "time"))
        self.clock.monotonic.return_value = 10
        self.boot = 1000.0
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.boot))
        self.sampler = primed(dashboard.Sampler(Path("unused"), 2, "/fixture/orca"), self)

    def test_clock_includes_suspended_time_where_available(self):
        with mock.patch.object(session_cache.time, "clock_gettime", return_value=5.0) as boot:
            self.assertEqual(session_cache._clock()(), 5.0)
        boot.assert_called_with(time.CLOCK_BOOTTIME)
        with mock.patch.object(session_cache.time, "clock_gettime", side_effect=OSError):
            self.assertIs(session_cache._clock(), time.monotonic)
        with mock.patch.object(session_cache, "time", mock.Mock(spec=["monotonic", "clock_gettime"])) as fake:
            self.assertIs(session_cache._clock(), fake.monotonic)  # no CLOCK_BOOTTIME on this platform

    def test_a_bundle_fetched_before_a_suspend_is_not_fresh_after_it(self):
        self.assertIs(self.sampler._metadata.clock, session_cache.clock)
        self.sampler.sample()
        self.assertEqual(self.sampler.read()["session_sampling"]["metadata_age_seconds"], 0)
        # Ten minutes of suspend: the boot clock advances, the monotonic clock does not.
        self.clock.monotonic.return_value = 12
        self.boot += 600
        settle(self.sampler)
        self.sampler.sample()
        report = self.sampler.read()["session_sampling"]
        self.assertEqual(report["metadata_age_seconds"], 600)
        settle(self.sampler)
        self.assertEqual(self.fetch.call_count, 2)  # (a) the bundle would expire: refresh at once
        self.clock.monotonic.return_value = 14
        self.sampler.sample()
        report = self.sampler.read()["session_sampling"]
        self.assertEqual((report["metadata_sequence"], report["metadata_age_seconds"]), (2, 0))


class Viewer(unittest.TestCase):
    """Only an authenticated snapshot request marks the dashboard as viewed."""

    def test_snapshot_requests_mark_the_dashboard_viewed(self):
        sampler = mock.Mock(**{"read.return_value": {}})
        server = dashboard.DashboardServer(sampler, 0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = urlsplit(server.url)
        auth = {"Authorization": "Bearer " + url.fragment.removeprefix("token=")}

        def get(target, headers):
            with contextlib.closing(HTTPConnection(url.hostname, url.port, timeout=2)) as conn:
                conn.request("GET", target, headers=headers)
                return conn.getresponse().status

        self.assertEqual(get("/api/snapshot", {}), 401)
        self.assertEqual(get("/", {}), 200)
        self.assertEqual(get("/api/limit-tests", auth), 200)
        sampler.viewed.assert_not_called()
        self.assertEqual(get("/api/snapshot", auth), 200)
        sampler.viewed.assert_called_once_with()

    def test_seen_is_a_plain_store(self):
        cache = session_cache.MetadataCache(None, True, 6.0, 30.0, lambda: 123.0)
        with cache._condition:  # a held lock cannot delay the HTTP thread
            cache.seen()
        self.assertEqual(cache.viewed, 123.0)
        process = dashboard.Sampler(Path("unused"), 2, discovery="process")
        process.viewed()
        self.assertIsNone(process._metadata)


class CompileCache(unittest.TestCase):
    """A private directory for the dashboard's Node compile cache, or none."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home.chmod(0o700)
        self.env = self.enterContext(mock.patch.dict(os.environ, HOME=str(self.home)))
        os.environ.pop("XDG_CACHE_HOME", None)
        os.environ.pop("WSL_RESOURCE_ORCA_COMPILE_CACHE", None)
        self.target = self.home / ".cache/wsl-resource/orca-cli"

    def resolve(self):
        return session_monitor.compile_cache_directory()

    def test_creates_private_directories(self):
        self.assertEqual(self.resolve(), str(self.target))
        for path in (self.home / ".cache", self.target.parent, self.target):
            info = path.lstat()
            self.assertTrue(stat.S_ISDIR(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(self.resolve(), str(self.target))

    def test_absolute_xdg_cache_home_only(self):
        xdg = self.home / "xdg"
        os.environ["XDG_CACHE_HOME"] = str(xdg)
        self.assertEqual(self.resolve(), str(xdg / "wsl-resource/orca-cli"))
        os.environ["XDG_CACHE_HOME"] = "relative/cache"
        self.assertEqual(self.resolve(), str(self.target))
        self.assertFalse((self.home / "relative").exists())

    def test_disabled_by_environment(self):
        os.environ["WSL_RESOURCE_ORCA_COMPILE_CACHE"] = "0"
        self.assertIsNone(self.resolve())
        self.assertFalse((self.home / ".cache").exists())

    def test_repairs_mode_of_own_directory(self):
        self.target.mkdir(parents=True, mode=0o755)
        self.target.chmod(0o755)
        self.assertEqual(self.resolve(), str(self.target))
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)

    def test_never_follows_links(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir(mode=0o755)
        (self.home / ".cache").mkdir(mode=0o700)
        (self.home / ".cache/wsl-resource").symlink_to(elsewhere)
        self.assertIsNone(self.resolve())
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(stat.S_IMODE(elsewhere.stat().st_mode), 0o755)
        (self.home / ".cache/wsl-resource").unlink()
        self.target.parent.mkdir(mode=0o700)
        self.target.symlink_to(elsewhere)
        self.assertIsNone(self.resolve())
        self.assertEqual(stat.S_IMODE(elsewhere.stat().st_mode), 0o755)
        self.target.unlink()
        self.target.write_text("")
        self.assertIsNone(self.resolve())

    def test_rejects_shared_base_and_foreign_owner(self):
        base = self.home / ".cache"
        base.mkdir(mode=0o700)
        base.chmod(0o777)
        self.assertIsNone(self.resolve())
        self.assertFalse(self.target.parent.exists())
        base.chmod(0o700)
        with mock.patch.object(session_monitor.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertIsNone(self.resolve())
        self.assertFalse(self.target.parent.exists())

    def test_unusable_home_runs_without_a_cache(self):
        (self.home / ".cache").write_text("")
        self.assertIsNone(self.resolve())
        with mock.patch.object(Path, "home", side_effect=RuntimeError):
            self.assertIsNone(self.resolve())


if __name__ == "__main__":
    unittest.main()
