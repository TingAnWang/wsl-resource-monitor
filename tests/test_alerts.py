"""The alert engine: what begins, what ends, what is kept and what a sentence may hold. Made-up frames
and a plain number as the time. Then the engine in the dashboard's frames, events and terminal, over
fixture records in temporary directories."""

import contextlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import random
import re
import socket
import tempfile
import termios
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from wsl_resource import agent_state, alerts, cli, dashboard, monitor, process_monitor, session_monitor
from wsl_resource import session_sources as ss
from wsl_resource.alerts import Rule

if __package__:
    from . import test_agent_state as states  # the module: its tests must not run here again
    from .test_dashboard import JOB_ID, completed, controlled
    from .test_dashboard_idle import Clock
    from .test_local_sessions import HZ, entry
    from .test_session_dashboard import (
        CANARY as LABEL, NOW_TICKS, NS, SID as RECORD_SID, Base as DashboardFixture, start_for)
else:
    import test_agent_state as states
    from test_dashboard import JOB_ID, completed, controlled
    from test_dashboard_idle import Clock
    from test_local_sessions import HZ, entry
    from test_session_dashboard import (
        CANARY as LABEL, NOW_TICKS, NS, SID as RECORD_SID, Base as DashboardFixture, start_for)

REAL_CENSUS = process_monitor.Census

GIB = 2**30
CLAUDE, ORCA = "claude_session_file", "orca_agent_list"
SID = "f49729d1-90ab-4cde-8f01-23456789abcd"
KEY = f"claude:{SID}"
JOB = "a1" * 16
CANARY = "canary-Zq7"  # in every made-up text: none of it may reach a sentence


def key(number, prefix="claude"):
    return f"{prefix}:{number:08x}-0000-4000-8000-000000000000"


def row(state=None, age=None, *, id=KEY, source=CLAUDE, **fields):
    """A session row as the dashboard projects it, with the texts that must stay out of a sentence."""
    kind = {"orca": "orca", "tree": "process_tree"}.get(id.partition(":")[0], "agent_file")
    return {"id": id, "agent": "claude", "name": f"claude {CANARY}", "terminal": "pts/3", "source": kind,
            "evidence": "claude_session_file", "root_pid": 4242, "mapping_status": "verified",
            "labels": {"name": CANARY, "directory": CANARY}, "metrics": {"memory_bytes": 5 * GIB},
            "agent_state": None if state is None else {"state": state, "source": source, "age_seconds": age},
            **fields}


def host(memory=50, swap=0, **fields):
    """memory and swap in use, in percent; None: no reading."""
    used = {"memory": memory, "swap": swap}
    return {"memory_total_bytes": 100 * GIB, "swap_total_bytes": 100 * GIB,
            "memory_available_bytes": None if memory is None else round((100 - used["memory"]) * GIB),
            "swap_free_bytes": None if swap is None else round((100 - used["swap"]) * GIB),
            "gpu": {"devices": []}, **fields}


def discovery(**states):
    names = ("orca", "claude", "codex", "process_tree")
    return {"sources": {name: {"state": states.get(name, "working")} for name in names}}


def utc(now):
    return datetime(2026, 12, 23, tzinfo=UTC) + timedelta(seconds=now)


def record(now):
    """A time as job records have it."""
    return utc(now).isoformat().replace("+00:00", "Z")


class Case(unittest.TestCase):
    def setUp(self):
        self.start(*alerts.DEFAULTS)

    def start(self, *rules):
        self.engine = alerts.Engine(rules, "run-1")
        self.began, self.ended = [], []

    @staticmethod
    def stamp(now):
        return f"T{now}"

    def at(self, now, *rows, changes=(), jobs=(), listing=(), sources=None, stamp=None, **readings):
        """One frame at a time in seconds. Returns the update; begins and ends are also collected as
        (time, rule, scope ID)."""
        frame = {"host": host(**readings), "sessions": list(rows), "jobs": list(jobs),
                 "session_discovery": sources or discovery()}
        before = json.dumps(frame)
        update = self.engine.update(frame, changes, 1000.0 + now, stamp or self.stamp(now), listing)
        self.assertEqual(json.dumps(frame), before)  # the caller's frame is left alone
        self.began += [(now, alert["rule"], alert["scope_id"]) for alert in update.began]
        self.ended += [(now, alert["rule"], alert["scope_id"]) for alert in update.ended]
        if update.due is not None:
            self.assertGreater(update.due, 1000.0 + now)
        return update

    def due(self, update):
        return None if update.due is None else round(update.due - 1000, 6)


class Waiting(Case):
    def test_it_counts_from_the_states_own_time(self):
        update = self.at(0, row("waiting", 4.0))
        self.assertEqual((update.began, self.due(update)), ([], 11.2))  # 11 s and the rounding of ages
        self.assertEqual(self.at(10.9, row("waiting", 14.9)).began, [])
        alert, = self.at(11.2, row("waiting", 15.2)).began
        self.assertEqual(alert, {
            "id": 1, "rule": "waiting", "scope": "session", "scope_id": KEY, "started_utc": "T11.2",
            "ended_utc": None, "value": None, "limit": None, "repeat": False,
            "message": "claude f49729d1 (pts/3) is waiting for you."})

    def test_a_dashboard_started_late_alerts_at_once(self):
        update = self.at(0, row("waiting", 7200.0))
        self.assertEqual(self.began, [(0, "waiting", KEY)])
        self.assertIsNone(update.due)
        self.assertEqual(update.block["active"], update.began)

    def test_a_state_without_a_time_counts_from_the_first_call_that_saw_it(self):
        orca = row("waiting", id=key(1, "orca"), source=ORCA)
        self.at(0)
        self.assertEqual(self.due(self.at(2, orca)), 17)
        self.at(16.9, orca)
        self.assertEqual(self.began, [])
        self.at(17, orca)
        self.assertEqual(self.began, [(17, "waiting", key(1, "orca"))])

    def test_the_time_it_names_is_never_early_and_one_call_is_enough(self):
        rng = random.Random(1)
        for _ in range(2000):
            limit = rng.choice([0.1, 0.25, 1, 15, 15.05, 600])
            self.start(Rule("waiting", seconds=limit))
            since, now = 1_766_400_000_000 + rng.randrange(1000), rng.uniform(0, limit)

            def seen(now):  # the age as the row has it, rounded and in whole milliseconds
                state = agent_state.AgentState("waiting", CLAUDE, since)
                return row("waiting", agent_state.project(state, since + int(now * 1000))["age_seconds"])

            update = self.at(now, seen(now))
            if update.began:
                self.assertGreaterEqual(now, limit - 0.051)
                continue
            self.assertGreaterEqual(update.due - 1000, limit)
            self.assertLess(update.due - 1000, limit + 0.3)
            self.assertEqual(len(self.at(update.due - 1000, seen(update.due - 1000)).began), 1)

    def test_it_ends_with_the_first_other_state(self):
        for state in ("busy", "idle", "background", "other"):
            with self.subTest(state=state):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("waiting", 20.0))
                update = self.at(2, row(state, 1.0))
                self.assertEqual(self.ended, [(2, "waiting", KEY)])
                self.assertEqual(update.began, [])  # nor is it a finished turn
                self.assertEqual(update.block["active"], [])
                self.assertEqual([(a["id"], a["started_utc"], a["ended_utc"]) for a in update.block["recent"]],
                                 [(1, "T0", "T2")])

    def test_one_alert_whatever_reports_the_state(self):
        # The agent's own record, Orca's word without a time, the record again with the time it had.
        steps = [row("waiting", 20.0), row("waiting", source=ORCA), row("waiting", 24.0), row("waiting", 26.0),
                 row("waiting", source=ORCA), row("waiting", source=ORCA, root_pid=5)]
        for now, step in enumerate(steps):
            update = self.at(now * 2, step)
        self.assertEqual((self.began, self.ended), ([(0, "waiting", KEY)], []))
        self.assertEqual(len(update.block["active"]), 1)
        self.at(12, row("busy", source=ORCA))
        self.assertEqual(self.ended, [(12, "waiting", KEY)])

    def test_a_change_of_source_before_it_begins(self):
        self.at(0, row("waiting", source=ORCA))
        # The record has a time: from now on that one counts.
        self.assertEqual(self.due(self.at(10, row("waiting", 3.0))), 22.2)
        self.at(15, row("waiting", 8.0))
        self.assertEqual(self.began, [])
        # Without one it is the first call that saw the state, and not the one that saw the source.
        self.at(16, row("waiting", source=ORCA))
        self.assertEqual(self.began, [(16, "waiting", KEY)])

    def test_a_missing_state_neither_begins_nor_ends_it(self):
        self.at(0, row("waiting", source=ORCA))
        update = self.at(20, row())
        self.assertEqual((self.began, update.due), ([], None))
        self.at(22, row("waiting", source=ORCA))
        self.at(24, row())
        self.at(81, row())
        self.assertEqual((self.began, self.ended), ([(22, "waiting", KEY)], []))
        self.at(82, row())  # 60 s after the last reading
        self.assertEqual(self.ended, [(82, "waiting", KEY)])

    def test_a_row_without_a_state_never_matches(self):
        for now in range(0, 400, 20):
            update = self.at(now, row())
        self.assertEqual((self.began, update.block["active"], self.engine._tracked), ([], [], {}))

    def test_a_row_that_is_gone_ends_it_and_nothing_is_kept(self):
        self.at(0, row("waiting", 20.0), row("busy", 5.0, id=key(2)))
        self.assertEqual(len(self.engine._tracked), 2)
        self.at(2)
        self.assertEqual(self.ended, [(2, "waiting", KEY)])
        self.assertEqual(self.engine._tracked, {})

    def test_a_row_is_not_gone_while_its_source_cannot_say_so(self):
        for id, source, state in ((KEY, "claude", "failing"), (key(1, "orca"), "orca", "failing"),
                                  (key(1, "orca"), "orca", "absent"), (key(1, "orca"), "orca", "waiting")):
            with self.subTest(source=source, state=state):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("waiting", 20.0, id=id))
                self.at(2, sources=discovery(**{source: state}))
                self.at(59, sources=discovery(**{source: state}))
                self.assertEqual(self.ended, [])
                self.at(59.5, row("waiting", 79.5, id=id))
                self.assertEqual(len(self.began), 1)
                self.at(61, sources=discovery(**{source: state}))
                self.at(119.5, sources=discovery(**{source: state}))
                self.assertEqual(self.ended, [(119.5, "waiting", id)])
                self.assertEqual(self.engine._tracked, {})


class CodexRow(Case):
    def test_only_the_codex_source_can_say_that_a_codex_row_is_gone(self):
        codex = row("waiting", 60.0, id=key(1, "codex"), agent="codex", evidence="codex_rollout_descriptor")
        for sources, ends in (({"codex": "failing"}, []), ({"claude": "failing"}, [(2, "waiting", codex["id"])])):
            with self.subTest(sources):
                self.start(*alerts.DEFAULTS)
                self.at(0, codex)
                self.at(2, sources=discovery(**sources))
                self.assertEqual(self.ended, ends)


class AnotherWait(Case):
    """An agent that is answered and waits again between two samples: both of them say `waiting`."""

    @staticmethod
    def stamp(now):
        return utc(now).isoformat(timespec="milliseconds")

    def wait(self, now, since=None, **options):
        """A sample of a wait that began at `since` by the agent's own time, None for Orca's word."""
        return self.at(now, row("waiting", source=ORCA) if since is None else
                       row("waiting", round(now - since, 1)), **options)

    def numbers(self):
        return [(alert["id"], alert["repeat"]) for alert in self.engine._active.values()]

    def test_the_first_alert_ends_and_the_second_begins_after_its_own_time(self):
        self.wait(0, -20)
        update = self.wait(10, 8)
        self.assertEqual((self.ended, self.began, update.block["active"]),
                         ([(10, "waiting", KEY)], [(0, "waiting", KEY)], []))
        self.assertEqual(self.due(update), 23.2)
        self.wait(22, 8)
        self.assertEqual(len(self.began), 1)
        self.wait(23.2, 8)
        self.assertEqual((self.began[1:], self.numbers()), ([(23.2, "waiting", KEY)], [(2, True)]))
        self.wait(40, 8)
        self.assertEqual((len(self.began), len(self.ended)), (2, 1))

    def test_both_in_one_frame_when_the_second_wait_has_lasted_long_enough(self):
        self.wait(0, -20)
        update = self.wait(40, 22)
        self.assertEqual([[alert["id"] for alert in alerts] for alerts in (
            update.ended, update.began, update.block["active"], update.block["recent"])], [[1], [2], [2], [1]])
        self.assertEqual(self.numbers(), [(2, True)])

    def test_a_repeat_only_within_60_seconds(self):
        self.start(Rule("waiting", seconds=100))
        self.wait(0, -100)
        self.wait(10, 9)
        self.wait(110, 9)
        self.assertEqual(self.numbers(), [(2, False)])

    def test_a_pending_wait_counts_from_the_new_time(self):
        self.assertEqual(self.due(self.wait(0, -10)), 5.2)
        self.assertEqual(self.due(self.wait(4, 3)), 18.2)
        self.wait(5.2, 3)
        self.assertEqual(self.began, [])
        self.assertEqual(self.due(self.wait(6)), 19)  # Orca's word: from the first sample of this wait
        self.wait(18.2, 3)
        self.assertEqual((self.began, self.ended, self.numbers()), ([(18.2, "waiting", KEY)], [], [(1, False)]))

    def test_the_same_wait(self):
        for title, times in {"0.5 s later": (-20, -19.5, -19.5), "1 s later": (-20, -19, -19),
                             "30 s back": (-20, -50, -50), "30 s back and forward": (-20, -50, -20, -50, -19.5),
                             "no time": (None, None, None, None), "a time after none": (None, None, 1, 1),
                             "Orca's list and back": (-20, None, None, -20, None, -20)}.items():
            with self.subTest(title):
                self.start(*alerts.DEFAULTS)
                for number, since in enumerate(times):
                    self.wait(number * 20, since)
                self.assertEqual((len(self.began), self.ended), (1, []))
        for title, times in {"1.1 s later": (-20, -18.9), "over Orca's word": (-20, None, 30),
                             "after a move back": (-20, -50, -18)}.items():
            with self.subTest(title):
                self.start(*alerts.DEFAULTS)
                for number, since in enumerate(times):
                    self.wait(number * 25, since)
                self.assertEqual((len(self.began), len(self.ended)), (2, 1))

    def test_a_busy_between_makes_no_difference_to_what_follows(self):
        self.wait(0, -20)
        self.at(2, row("busy", 1.0))
        self.wait(20, 4)
        self.wait(22, 4)
        self.assertEqual(self.began, [(0, "waiting", KEY), (20, "waiting", KEY)])

    def test_a_busy_between_ends_the_comparison_with_the_wait_before_it(self):
        self.wait(0, -20)
        self.at(2, row("busy", 1.0))
        self.wait(4, -50)  # a time before that of the first wait
        self.wait(24, -40)  # later than the second wait's and still before the first one's
        self.assertEqual((self.began, self.ended), ([(at, "waiting", KEY) for at in (0, 4, 24)],
                                                    [(at, "waiting", KEY) for at in (2, 24)]))

    def test_slow_samples_and_a_clock_that_was_set_are_no_new_wait(self):
        # The frame's time is that of the sample's start, the age is read later: up to 9 s here.
        for slow in ((0,), (1,), (0, 2), (1, 2)):
            with self.subTest(slow=slow):
                self.start(*alerts.DEFAULTS)
                for number in range(4):
                    now = number * 20
                    self.wait(now, -20, stamp=self.stamp(now - 9 * (number in slow)))
                self.assertEqual((len(self.began), self.ended), (1, []))
        # The wall clock is set by some seconds: the frame's time and the ages move with it.
        for step in (-15, 15):
            with self.subTest(step=step):
                self.start(*alerts.DEFAULTS)
                self.wait(0, -20)
                for now in (20, 40):
                    self.at(now, row("waiting", now + 20.0 + step), stamp=self.stamp(now + step))
                self.assertEqual((len(self.began), self.ended), (1, []))

    def test_rounded_ages_and_uneven_samples(self):
        rng, now = random.Random(4), 0.0
        for _ in range(3000):
            self.at(now, row("waiting", round(now + 20 + rng.uniform(-0.05, 0.05), 1)),
                    stamp=self.stamp(now - rng.uniform(0, 0.6)))
            now += rng.uniform(0.5, 40)
        self.assertEqual((len(self.began), self.ended), (1, []))


class NewKey(Case):
    """An agent whose row has another key than before: inside Orca it is Orca's row while Orca works."""

    ORCA_KEY = key(7, "orca")

    def test_an_active_alert_goes_on(self):
        first, = self.at(0, row("waiting", 20.0)).began
        before = self.engine._block
        published = json.dumps(before)
        update = self.at(2, row("waiting", 22.0, id=self.ORCA_KEY, terminal=None))
        self.assertEqual((update.began, update.ended), ([], []))
        self.assertEqual(update.block["active"], [{**first, "scope_id": self.ORCA_KEY}])  # the rest is as it was
        self.assertEqual(json.dumps(before), published)
        self.assertIs(self.at(4, row("waiting", 24.0, id=self.ORCA_KEY)).block, update.block)
        self.at(6, row("waiting", 26.0))  # and back
        self.at(8, row("busy", 1.0, id=self.ORCA_KEY))
        self.assertEqual((self.began, self.ended), ([(0, "waiting", KEY)], [(8, "waiting", self.ORCA_KEY)]))
        self.assertEqual([at for at in self.engine._tracked], [("waiting", self.ORCA_KEY)])

    def test_a_pending_wait_goes_on(self):
        self.at(0, row("waiting", source=ORCA))
        self.assertEqual(self.due(self.at(6, row("waiting", source=ORCA, id=self.ORCA_KEY))), 15)
        self.at(15, row("waiting", source=ORCA))
        self.assertEqual(self.began, [(15, "waiting", KEY)])
        self.at(16, row("waiting", 0.5, id=self.ORCA_KEY))  # its first own time: the same wait
        self.at(40, row("waiting", 2.0))  # begun later: another one
        self.assertEqual(self.ended, [(40, "waiting", KEY)])

    def test_a_turn_goes_on(self):
        for age in (None, 30.0):
            with self.subTest(age=age):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("busy", age))
                self.at(35, row("busy", age and age + 35, id=self.ORCA_KEY))
                self.at(61, row("idle", age and 0.0))
                self.at(63, row("idle", age and 2.0, id=self.ORCA_KEY))
                self.assertEqual(self.began, [(61, "finished", KEY)])

    def test_what_does_not_follow_from_the_state_before(self):
        for title, second, third in (("another source", row("busy", id=self.ORCA_KEY, source=ORCA),
                                      row("idle", id=self.ORCA_KEY, source=ORCA)),
                                     ("another process", row("busy", 80.0, id=self.ORCA_KEY),
                                      row("idle", 0.0, id=self.ORCA_KEY, root_pid=9))):
            with self.subTest(title):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("busy", 60.0))
                self.at(20, second)
                self.at(22, third)
                self.assertEqual(self.began, [])

    def test_a_repeat_whatever_the_key(self):
        self.at(0, row("waiting", 20.0))
        self.at(2, row("busy", 1.0))
        self.at(4, row("busy", 3.0, id=self.ORCA_KEY))
        self.at(30, row("waiting", 15.0, id=self.ORCA_KEY))
        self.assertEqual([alert["repeat"] for alert in self.engine._active.values()], [True])

    def test_the_last_end_counts_when_both_keys_have_one(self):
        self.at(0, row("waiting", 20.0), row("waiting", 20.0, id=key(8), root_pid=8))
        self.at(2, row("idle", 1.0), row("waiting", 22.0, id=key(8), root_pid=8))  # nothing is kept of the first
        self.at(4, row("waiting", 20.0, id=self.ORCA_KEY), row("busy", 1.0, id=key(8), root_pid=8))
        self.at(6, row("busy", 1.0, id=self.ORCA_KEY))
        self.at(8, row("busy", 3.0))
        self.assertEqual(self.engine._ends, {("waiting", key(8)): 1004.0, ("waiting", KEY): 1006.0})
        self.assertEqual(list(self.engine._ends.values()), [1004.0, 1006.0])  # oldest first
        self.at(63, row("waiting", 15.0))
        self.assertEqual([alert["repeat"] for alert in self.engine._active.values()], [True])

    def test_the_memory_of_an_agent(self):
        self.start(Rule("session-memory", 4 * GIB, "bytes", 60))
        self.at(0, row())
        self.at(40, row(id=self.ORCA_KEY))
        self.at(60, row())
        self.at(62, row(id=self.ORCA_KEY))
        self.assertEqual((self.began, self.ended), ([(60, "session-memory", KEY)], []))
        self.at(64, row(metrics={"memory_bytes": GIB}))
        self.assertEqual(self.ended, [(64, "session-memory", KEY)])

    def test_only_when_it_is_certainly_the_same_agent(self):
        new = row("waiting", 22.0, id=self.ORCA_KEY)
        failing = discovery(claude="failing", orca="failing")
        for title, before, after in (
                ("another process", [row("waiting", 20.0)], [{**new, "root_pid": 9}]),
                ("no process", [row("waiting", 20.0)], [{**new, "root_pid": None}]),
                ("no process before", [row("waiting", 20.0, root_pid=None)], [new]),
                ("a process that is none", [row("waiting", 20.0, root_pid=0)], [{**new, "root_pid": 0}]),
                ("another family", [row("waiting", 20.0)], [{**new, "agent": "codex"}]),
                ("the row is still there", [row("waiting", 20.0)], [row(), new]),
                ("it is there without a process, and another row is gone",
                 [row("waiting", 20.0), row("busy", 1.0, id=key(9), root_pid=9)], [row(root_pid=None), new]),
                ("another row has the process", [row("waiting", 20.0)], [new, row("idle", 1.0, id=key(8))]),
                ("so has one without a lasting key", [row("waiting", 20.0)], [new, row(id="unmapped:1")]),
                ("two rows had it", [row("waiting", 20.0), row("waiting", 20.0, id=key(8))], [new])):
            for rows in (after, after[::-1]):
                with self.subTest(title, first=rows[0]["id"]):
                    self.start(*alerts.DEFAULTS)
                    self.at(0, *before)
                    count = len(self.began)
                    self.at(2, *rows, sources=failing)
                    self.assertEqual(self.began[count:], [(2, "waiting", self.ORCA_KEY)])
                    self.assertEqual(self.ended, [])
        for title, family in (("no family before", ("unknown", "claude")), ("none now", ("claude", None))):
            with self.subTest(title):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("waiting", 20.0, agent=family[0]))
                self.at(2, {**new, "agent": family[1]})
                self.assertEqual((len(self.began), self.ended), (1, []))

    def test_the_new_rows_source_says_when_it_is_gone(self):
        for silent, ends in (("claude", [(4, "waiting", self.ORCA_KEY)]), ("orca", [])):
            with self.subTest(silent=silent):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("waiting", 20.0))
                self.at(2, row("waiting", 22.0, id=self.ORCA_KEY))
                self.at(4, sources=discovery(**{silent: "failing"}))
                self.assertEqual(self.ended, ends)

    def test_process_0_is_no_process(self):
        self.at(0, row("busy", 80.0))
        self.at(2, row("idle", 1.0, root_pid=0))  # as without one: not another process
        self.assertEqual(self.began, [(2, "finished", KEY)])

    def test_a_key_that_is_already_known(self):
        self.at(0, row("waiting", 20.0), row("busy", 5.0, id=self.ORCA_KEY, root_pid=9))
        self.at(2, row("waiting", 22.0, id=self.ORCA_KEY), sources=discovery(claude="failing"))
        self.assertEqual(self.began, [(0, "waiting", KEY), (2, "waiting", self.ORCA_KEY)])

    def test_many_at_once_in_any_order(self):
        """All agents change their keys in the same frame, some back and forth: nothing begins and nothing ends."""
        rng = random.Random(5)
        agents = [(number + 1, [key(number), key(number, "orca")]) for number in range(40)]
        self.at(0, *(row("waiting", 20.0, id=keys[0], root_pid=root) for root, keys in agents))
        order = [alert["id"] for alert in self.engine._block["active"]]
        for now in range(2, 60, 2):
            rows = [row("waiting", 20.0 + now, id=rng.choice(keys), root_pid=root) for root, keys in agents]
            rng.shuffle(rows)
            block = self.at(now, *rows, sources=discovery(claude="failing", orca="failing")).block
            self.assertEqual([alert["id"] for alert in block["active"]], order)
            self.assertEqual({alert["scope_id"] for alert in block["active"]}, {each["id"] for each in rows})
        self.assertEqual((len(self.began), self.ended, len(self.engine._tracked)), (40, [], 40))


class Finished(Case):
    def test_a_long_enough_turn_that_was_seen(self):
        for state in ("idle", "background"):
            with self.subTest(state=state):
                self.start(*alerts.DEFAULTS)
                self.at(0, row("busy", 10.0))
                update = self.at(52, row(state, 2.0))  # busy from -10 to 50
                alert, = update.began
                self.assertEqual((alert["rule"], alert["started_utc"], alert["ended_utc"], alert["message"]),
                                 ("finished", "T52", "T52", "claude f49729d1 (pts/3) has finished its turn."))
                self.assertEqual((update.ended, update.block["active"], update.block["recent"]), ([], [], [alert]))
                self.at(54, row(state, 4.0))
                self.at(56, row("idle", 1.0))
                self.assertEqual(len(self.began), 1)

    def test_a_shorter_turn_by_the_states_own_times(self):
        self.at(0, row("busy", 10.0))
        self.at(52, row("idle", 2.1))
        self.at(100, row("busy", 0.0))
        self.at(260, row("idle", 101.0))  # it ended long before it was seen
        self.assertEqual(self.began, [])

    def test_a_row_first_seen_idle(self):
        self.at(0, row("idle", 5.0))
        self.at(2, row("background", 1.0))
        self.at(90, row("idle", 1.0))
        self.assertEqual((self.began, self.engine._tracked), ([], {}))

    def test_waiting_after_busy_is_not_finished_nor_is_what_follows(self):
        self.at(0, row("busy", 300.0))
        self.at(2, row("waiting", 1.0))
        self.at(4, row("idle", 1.0))
        self.at(10, row("busy", 300.0))
        self.at(12, row("other", 1.0))
        self.at(14, row("idle", 1.0))
        self.assertEqual(self.began, [])

    def test_without_times_from_first_sight_to_first_sight(self):
        for end, began in ((59, 0), (60, 1)):
            with self.subTest(end=end):
                self.start(*alerts.DEFAULTS)
                for now in (0, 30, 58):
                    self.at(now, row("busy", id=key(1, "orca"), source=ORCA))
                self.at(end, row("idle", id=key(1, "orca"), source=ORCA))
                self.assertEqual(len(self.began), began)

    def test_the_source_must_be_the_same(self):
        busy, idle = row("busy", 600.0), row("idle", source=ORCA)
        self.at(0, busy)
        self.at(2, idle)  # the record was unreadable: Orca's older word
        self.at(4, idle)
        self.assertEqual(self.began, [])
        self.at(6, row("busy", 606.0))
        self.at(8, row("idle", 1.0))  # both from the record
        self.assertEqual(self.began, [(8, "finished", KEY)])
        self.start(*alerts.DEFAULTS)
        self.at(0, row("busy", source=ORCA))
        self.at(100, row("busy", source=ORCA))
        self.at(102, row("idle", 1.0))
        self.assertEqual(self.began, [])

    def test_a_change_of_source_forgets_what_was_seen(self):
        self.at(0, row("busy", 600.0))
        self.at(2, row("busy", source=ORCA))
        self.at(4, row("idle", source=ORCA))  # Orca's own busy was seen for two seconds
        self.at(6, row("idle", 1.0))
        self.assertEqual(self.began, [])

    def test_orcas_waiting_between_two_words_of_the_record(self):
        self.at(0, row("busy", 600.0))
        self.at(2, row("waiting", source=ORCA))
        self.at(20, row("waiting", source=ORCA))
        self.at(22, row("busy", 622.0))
        self.at(30, row("idle", 1.0))
        self.assertEqual([rule for _, rule, _ in self.began], ["waiting", "finished"])

    def test_another_process_under_the_same_session(self):
        self.at(0, row("busy", 600.0))
        self.at(2, row("idle", 1.0, root_pid=4343))  # ended while busy, and resumed
        self.assertEqual(self.began, [])
        self.at(4, row("busy", 80.0, root_pid=4343))
        self.at(5, row("busy", 81.0, root_pid=None))
        self.at(6, row("idle", 1.0, root_pid=4343))
        self.assertEqual(self.began, [(6, "finished", KEY)])

    def test_a_new_busy_time_is_a_new_turn(self):
        self.at(0, row("busy", 600.0))
        self.at(2, row("busy", 1.0))  # a short idle between two samples was not seen
        self.at(4, row("idle", 1.0))
        self.assertEqual(self.began, [])

    def test_a_missing_state_between(self):
        self.at(0, row("busy", 600.0))
        self.at(2, row())
        self.at(4, row("idle", 1.0))
        self.assertEqual(self.began, [(4, "finished", KEY)])
        self.at(100, row("busy", 600.0))
        self.at(110, row())
        self.at(160, row())  # 60 s without a reading: forgotten
        self.at(162, row("idle", 1.0))
        self.assertEqual(len(self.began), 1)

    def test_a_long_interval_between_two_readings_is_not_a_missing_one(self):
        self.at(0, row("busy", 600.0))
        self.at(300, row("idle", 1.0))
        self.assertEqual(self.began, [(300, "finished", KEY)])

    def test_each_rule_alone(self):
        self.start(Rule("finished", seconds=60))
        self.at(0, row("waiting", 100.0))
        self.at(2, row("busy", 100.0))
        self.assertIsNone(self.at(4, row("idle", 1.0)).due)
        self.assertEqual(self.began, [(4, "finished", KEY)])
        self.start(Rule("waiting", seconds=15))
        self.at(0, row("busy", 100.0))
        self.at(2, row("idle", 1.0))
        self.at(4, row("waiting", 100.0))
        self.assertEqual(self.began, [(4, "waiting", KEY)])
        self.start(Rule("job"))
        self.at(0, row("busy", 100.0))
        self.assertEqual(self.engine._tracked, {})


class Jobs(Case):
    """A job in these tests: ID: (status, created at) or (status, created at, record_consistent)."""

    SENTENCES = {
        "failed": "A controlled job failed.", "timeout": "A controlled job timed out.",
        "oom": "A controlled job was stopped for memory.",
        "launch_failed": "A controlled job could not be started.",
        "inconsistent": "The record of a controlled job contradicts itself."}
    LONG_AGO = -100_000

    def start(self, *rules):
        super().start(*rules)
        self.before = None

    @staticmethod
    def stamp(now):
        return utc(now).isoformat(timespec="milliseconds")

    def list(self, now, jobs, **options):
        """One frame after a job listing, with the changes that the dashboard finds against the frame before."""
        rows = [{"id": id, "name": CANARY, "status": status, "record_consistent": (*more, True)[0]}
                for id, (status, _, *more) in jobs.items()]
        records = [{"job_id": id, "created_at": record(at) if type(at) in (int, float) else at, "status": CANARY}
                   for id, (_, at, *_) in jobs.items()]
        before, self.before = self.before, {row["id"]: row["status"] for row in rows}
        changes = [(id, "status", CANARY, "error" if status in alerts._JOBS else "info")
                   for id, status in self.before.items() if before is not None and before.get(id) != status]
        return self.at(now, jobs=rows, **{"changes": changes, "listing": records, **options})

    def test_every_error_of_a_job_and_its_sentence(self):
        for status, message in self.SENTENCES.items():
            with self.subTest(status=status):
                self.start(*alerts.DEFAULTS)
                self.assertEqual(self.list(0, {JOB: ("running", self.LONG_AGO)}).began, [])
                update = self.list(2, {JOB: (status, self.LONG_AGO)})
                alert, = update.began
                self.assertEqual(alert, {
                    "id": 1, "rule": "job", "scope": "job", "scope_id": JOB, "started_utc": self.stamp(2),
                    "ended_utc": self.stamp(2), "value": None, "limit": None, "repeat": False, "message": message})
                self.assertEqual((update.block["active"], update.block["recent"]), ([], [alert]))

    def test_nothing_else(self):
        jobs = {JOB: ("running", self.LONG_AGO)}
        self.list(0, jobs)
        self.list(2, jobs, changes=[(JOB, "throttled_periods", "", "warning")])
        self.list(4, jobs, changes=[("aggregate", "oom_kills", "", "error")])  # its jobs have the same kill
        self.list(6, jobs, changes=[(KEY, "mapping_status", "verified → unavailable", "error")])
        self.list(8, {}, changes=[(JOB, "status", "running → failed", "error")])  # not in this frame
        self.list(10, {JOB: ("succeeded", self.LONG_AGO)})
        self.list(12, {JOB: ("stopped", self.LONG_AGO)})
        self.assertEqual(self.began, [])

    def test_one_alert_for_a_job_in_a_frame_and_a_repeat_after_it(self):
        kill, status = (JOB, "oom_kills", "", "error"), (JOB, "status", "", "error")
        for changes in ([kill, status], [status, kill]):
            self.start(*alerts.DEFAULTS)
            self.list(0, {JOB: ("running", 0)})
            self.list(2, {JOB: ("oom", 0)}, changes=changes)
            self.assertEqual(self.began, [(2, "job", JOB)])
        # The kill is counted while the job still runs. Its final status follows.
        self.start(*alerts.DEFAULTS)
        self.list(0, {JOB: ("running", 0)})
        first, = self.list(2, {JOB: ("running", 0)}, changes=[kill]).began
        second, = self.list(4, {JOB: ("oom", 0)}).began
        self.assertEqual((first["message"], second["message"]), (self.SENTENCES["oom"],) * 2)
        self.assertEqual((first["repeat"], second["repeat"]), (False, True))

    def test_a_job_that_came_and_failed_between_two_samples(self):
        for status in self.SENTENCES:
            with self.subTest(status=status):
                self.start(*alerts.DEFAULTS)
                self.list(0, {})
                job = {JOB: (status, 25)}
                self.assertEqual(self.list(40, job).began[0]["message"], self.SENTENCES[status])
                self.list(80, job)
                self.list(120, {})  # out of the list of jobs, and in again
                self.list(160, job)
                self.assertEqual(self.began, [(40, "job", JOB)])

    def test_an_old_record_that_moves_into_the_list(self):
        unusable = (None, 25, "", "yesterday", "2026-12-23", "2026-13-23T00:00:25Z", "2026-12-23T00:00:25",
                    "2026-12-23T00:00:25+08:00", record(25) + " ", record(25) * 1000, [record(25)], True)
        for created in (self.LONG_AGO, -1, 0, 40 + 61, 10**9, *(at for at in unusable if at != 25)):
            with self.subTest(created=str(created)[:40]):
                self.start(*alerts.DEFAULTS)
                self.list(0, {})
                self.list(40, {JOB: ("failed", created)})
                self.list(80, {JOB: ("failed", created)})
                self.assertEqual(self.began, [])
        for created in (0.001, 25, 40, 41):  # the records are read a moment after the frame's time
            with self.subTest(created=created):
                self.start(*alerts.DEFAULTS)
                self.list(0, {})
                self.list(40, {JOB: ("failed", created)})
                self.assertEqual(self.began, [(40, "job", JOB)])

    def test_the_first_listing_of_a_dashboard(self):
        self.list(0, {JOB: ("failed", self.LONG_AGO)})
        self.list(2, {JOB: ("failed", self.LONG_AGO)})
        self.start(*alerts.DEFAULTS)  # also if the caller called it a change
        self.list(0, {JOB: ("failed", 0)}, changes=[(JOB, "status", "", "error")])
        self.assertEqual(self.began, [])

    def test_a_job_seen_before_in_another_status(self):
        other = "b" * 32
        self.list(0, {JOB: ("running", self.LONG_AGO), other: ("failed", self.LONG_AGO)})
        self.list(2, {})
        self.list(4, {JOB: ("failed", self.LONG_AGO), other: ("failed", self.LONG_AGO)})
        self.assertEqual(self.began, [(4, "job", JOB)])  # it failed out of sight; the other one had failed
        self.list(6, {JOB: ("inconsistent", self.LONG_AGO), other: ("failed", self.LONG_AGO)})
        self.assertEqual(self.began[1:], [(6, "job", JOB)])

    def test_a_record_that_could_not_be_checked_says_nothing(self):
        def seen(first, created, consistent):
            self.start(*alerts.DEFAULTS)
            self.list(0, {})
            self.list(40, {JOB: (first, created)})
            self.list(80, {JOB: ("unverified", created, consistent)})
            self.list(120, {JOB: ("failed", created)})
            return [now for now, *_ in self.began]

        self.assertEqual(seen("failed", self.LONG_AGO, None), [])
        self.assertEqual(seen("running", self.LONG_AGO, None), [120])
        self.assertEqual(seen("unverified", 25, True), [120])  # it ran, without readings
        for created, began in ((self.LONG_AGO, []), (25, [80])):
            self.start(*alerts.DEFAULTS)
            self.list(0, {})
            self.list(40, {JOB: ("unverified", created, None)})
            self.list(80, {JOB: ("failed", created)})
            self.assertEqual([now for now, *_ in self.began], began)

    def test_a_failed_listing_is_no_listing(self):
        self.list(0, {})
        self.at(2, listing=None)
        self.list(4, {JOB: ("failed", 1)})
        self.assertEqual(self.began, [(4, "job", JOB)])
        self.assertEqual(self.engine.update({}, (), 1006.0, "no time", ()).began, [])
        self.list(8, {"b" * 32: ("failed", 7)})  # nothing to compare with
        self.assertEqual(len(self.began), 1)

    def test_what_failed_while_the_listing_did(self):
        """The dashboard makes no job events in the first frame after a failed listing."""
        ran, old, new, before = ("b" * 32, "c" * 32, "d" * 32, "e" * 32)
        jobs = {JOB: ("failed", self.LONG_AGO), ran: ("running", self.LONG_AGO)}
        self.list(0, jobs)
        for now in (40, 80):
            self.at(now, listing=None)
        jobs |= {ran: ("oom", self.LONG_AGO), old: ("failed", self.LONG_AGO), new: ("timeout", 79),
                 before: ("failed", -1)}
        update = self.list(120, jobs, changes=())
        self.assertEqual([(alert["scope_id"], alert["message"]) for alert in update.began],
                         [(ran, self.SENTENCES["oom"]), (new, self.SENTENCES["timeout"])])
        self.at(160, listing=None)
        self.list(200, jobs, changes=())
        self.assertEqual(len(self.began), 2)

    def test_what_is_remembered_is_bounded(self):
        self.list(0, {JOB: ("running", self.LONG_AGO)})
        for number in range(40):
            self.list(2 + number, {f"{number * 64 + n:032x}": ("failed", self.LONG_AGO) for n in range(64)})
            self.assertLessEqual(len(self.engine._jobs_seen), alerts.MAX_JOBS)
        self.assertEqual(len(self.engine._jobs_seen), alerts.MAX_JOBS)
        self.list(50, {JOB: ("failed", self.LONG_AGO)})  # forgotten, so it counts as old
        self.assertEqual(self.began, [])
        self.start(Rule("memory", 90, "percent", 60))
        self.list(0, {JOB: ("running", 0)})
        self.assertEqual(self.engine._jobs_seen, {})

    def test_the_statuses_are_those_the_dashboard_calls_errors(self):
        running = {"id": JOB, "status": "running", "metrics": {}}
        before = {"sequence": 1, "sampling": {"status": "ok"}, "jobs": [running], "sessions": [],
                  "session_sampling": {"sequence": 0, "status": "ok"}, "aggregate": None}
        errors = set()
        for status in (*dashboard._OUTCOMES, *dashboard._LIVE, "inconsistent", "unavailable", "incomplete", "stale",
                       "unverified"):
            after = {**before, "sequence": 2, "jobs": [{**running, "status": status}]}
            errors |= {status for *_, severity in dashboard._changes(before, after, {}, {}) if severity == "error"}
        self.assertEqual(errors, set(alerts._JOBS))


class Numbers(Case):
    def test_it_begins_after_the_whole_duration_at_the_limit(self):
        self.assertEqual(self.due(self.at(0, memory=90)), 60)
        self.assertEqual(self.due(self.at(40, memory=97)), 60)
        update = self.at(60, memory=90.04)
        alert, = update.began
        self.assertEqual(alert, {
            "id": 1, "rule": "memory", "scope": "host", "scope_id": None, "started_utc": "T60", "ended_utc": None,
            "value": 90.0, "limit": 90, "repeat": False, "message": "The machine is short of memory."})
        self.assertIsNone(update.due)

    def test_every_reading_between_counts(self):
        self.at(0, memory=95)
        self.assertIsNone(self.at(30, memory=89.9).due)
        self.assertEqual(self.due(self.at(32, memory=95)), 92)
        self.at(60, memory=95)
        self.at(91.9, memory=95)
        self.assertEqual(self.began, [])
        self.at(92, memory=95)
        self.assertEqual(self.began, [(92, "memory", None)])

    def test_it_ends_only_below_95_percent_of_the_limit(self):
        self.at(0, memory=95)
        self.at(60, memory=95)
        for now, value in ((62, 89), (64, 86), (66, 85.5), (68, 90), (70, 85.5)):
            self.assertEqual(self.at(now, memory=value).ended, [])
        update = self.at(72, memory=85.4)
        self.assertEqual(self.ended, [(72, "memory", None)])
        alert, = update.block["recent"]
        self.assertEqual((alert["value"], alert["started_utc"], alert["ended_utc"]), (95.0, "T60", "T72"))
        self.at(74, memory=89)
        self.at(200, memory=89)
        self.assertEqual(len(self.began), 1)

    def test_a_missing_reading(self):
        self.at(0, memory=95)
        update = self.at(59, memory=None)
        self.assertIsNone(update.due)  # there is nothing to wait for
        self.at(61, memory=None)
        self.assertEqual((self.began, self.engine._tracked), ([], {}))  # 60 s without a reading
        self.at(62, memory=95)
        self.at(100, memory=None)
        self.at(121, memory=95)
        self.assertEqual(self.began, [])
        self.at(122, memory=95)
        self.assertEqual(self.began, [(122, "memory", None)])
        self.at(124, memory=None)
        self.at(181.9, memory=None)
        self.assertEqual(self.ended, [])
        update = self.at(182, memory=None)
        self.assertEqual(self.ended, [(182, "memory", None)])
        self.assertEqual(update.block["active"], [])

    def test_readings_that_make_no_sense_are_missing(self):
        for fields in ({"memory_total_bytes": 0}, {"memory_total_bytes": None}, {"memory_available_bytes": 101 * GIB},
                       {"memory_available_bytes": -1}, {"memory_total_bytes": "1"}, {"memory_available_bytes": 0.0},
                       {"memory_available_bytes": False}, {"swap_total_bytes": 0, "swap_free_bytes": 0}):
            self.start(Rule("memory", 1, "percent", 0.1), Rule("swap", 1, "percent", 0.1))
            for now in range(3):
                self.engine.update({"host": {**host(0, 0), **fields}}, (), now, "")
            self.assertEqual(self.engine._tracked, {})

    def test_swap(self):
        self.start(Rule("swap", 50, "percent", 10))
        self.at(0, swap=50, memory=99)
        alert, = self.at(10, swap=60, memory=99).began
        self.assertEqual((alert["rule"], alert["scope"], alert["scope_id"], alert["value"], alert["message"]),
                         ("swap", "host", None, 60.0, "The machine is short of swap."))

    def test_the_memory_of_one_session(self):
        self.start(Rule("session-memory", 4 * GIB, "bytes", 10))
        other = row(id="tree:codex:" + "b" * 32, agent="codex", terminal=None, metrics={"memory_bytes": 4 * GIB})
        small = row(id=key(3), metrics={"memory_bytes": 4 * GIB - 1})
        self.at(0, row(), other, small)
        update = self.at(10, row(), other, small)
        self.assertEqual([(alert["scope"], alert["scope_id"], alert["value"], alert["limit"], alert["message"])
                          for alert in update.began], [
            ("session", KEY, 5 * GIB, 4 * GIB,
             "claude f49729d1 (pts/3) has reached the memory limit set for alerts."),
            ("session", other["id"], 4 * GIB, 4 * GIB, "codex has reached the memory limit set for alerts.")])
        self.at(12, row(metrics={"memory_bytes": None}), row(id=other["id"], metrics={"memory_bytes": int(3.8 * GIB)}))
        self.assertEqual(self.ended, [(12, "session-memory", other["id"])])
        self.at(14)
        self.assertEqual((self.ended[1:], self.engine._tracked), ([(14, "session-memory", KEY)], {}))

    def test_each_gpu_for_itself(self):
        self.start(Rule("gpu-memory", 80, "percent", 10))

        def gpus(*used):
            return {"devices": [{"index": n, "device_key": None if n > 1 else f"{n}" * 64, "memory_total_bytes": 100,
                                 "memory_used_bytes": value} for n, value in enumerate(used)]}

        self.at(0, gpu=gpus(80, 79, 99))
        self.at(8, gpu=gpus(80, 80, 99))
        update = self.at(10, gpu=gpus(90, 80, 99))  # the third has no key: two samples cannot be compared
        alert, = update.began
        self.assertEqual((alert["scope"], alert["scope_id"], alert["value"], alert["message"], self.due(update)),
                         ("host", None, 90.0, "A GPU is short of memory.", 18))
        alert, = self.at(18, gpu=gpus(76, 80, 99)).began
        self.assertIs(alert["repeat"], False)  # another device
        self.at(20, gpu={"devices": []})  # a failed probe is no reading
        self.assertEqual(self.ended, [])
        self.at(78, gpu={"devices": []})
        self.assertEqual([now for now, *_ in self.ended], [78, 78])

    def test_a_rule_that_is_off_is_not_judged(self):
        self.start(Rule("job"))
        for now in (0, 100, 200):
            self.at(now, row("waiting", 500.0), memory=100, swap=100)
        self.assertEqual((self.began, self.engine._tracked), ([], {}))


class Failures(Case):
    """Calls that raise after some of the rules were judged. The next one that returns tells what they did."""

    def fail(self, now, *rows, part="_sweep", **options):
        if isinstance(now, str):  # unittest's own: every assertion that does not hold calls it with its text
            super().fail(now)
        with mock.patch.object(alerts.Engine, part, side_effect=MemoryError), self.assertRaises(MemoryError):
            self.at(now, *rows, **options)

    def test_what_began_and_what_ended(self):
        self.at(0, row("waiting", 20.0), row("busy", 80.0, id=key(2), root_pid=2))
        published = self.engine._block
        copy = json.dumps(published)
        self.fail(2, row("busy", 1.0), row("idle", 0.0, id=key(2), root_pid=2), memory=95)
        self.fail(62, row("busy", 61.0), row("idle", 60.0, id=key(2), root_pid=2), memory=95)
        self.assertEqual((json.dumps(published), len(self.began)), (copy, 1))
        update = self.at(64, row("busy", 63.0), row("idle", 62.0, id=key(2), root_pid=2), memory=95)
        self.assertEqual([(alert["rule"], alert["started_utc"], alert["ended_utc"]) for alert in update.began],
                         [("finished", "T2", "T2"), ("memory", "T62", None)])
        self.assertEqual([(alert["id"], alert["ended_utc"]) for alert in update.ended], [(1, "T2")])
        self.assertEqual([alert["id"] for alert in update.block["active"]], [3])
        self.assertEqual([alert["id"] for alert in update.block["recent"]], [2, 1])
        after = self.at(66, row("busy", 65.0), memory=95)
        self.assertEqual((after.began, after.ended), ([], []))
        self.assertIs(after.block, update.block)

    def test_an_alert_that_is_over_before_it_could_be_told(self):
        for now, failing in ((4, True), (6, False)):  # it ends in a call that fails too, or in the one that tells
            with self.subTest(failing=failing):
                self.start(*alerts.DEFAULTS)
                self.fail(0, row("waiting", 20.0))
                if failing:
                    self.fail(now, row("busy", 1.0))
                update = self.at(6, row("busy", 1.0 if now == 6 else 3.0))
                alert, = update.began  # one alert that has its end: it makes one event, not an end before its begin
                self.assertEqual((alert["id"], alert["started_utc"], alert["ended_utc"]), (1, "T0", f"T{now}"))
                self.assertEqual((update.ended, update.block["active"], update.block["recent"]), ([], [], [alert]))

    def test_an_alert_whose_row_has_another_key_before_it_could_be_told(self):
        self.fail(0, row("waiting", 20.0))
        update = self.at(2, row("waiting", 22.0, id=NewKey.ORCA_KEY))
        self.assertEqual([alert["scope_id"] for alert in update.began], [NewKey.ORCA_KEY])
        self.assertEqual(update.began, update.block["active"])

    def test_a_new_key_in_a_call_that_fails(self):
        self.at(0, row("waiting", 20.0))
        self.fail(2, row("waiting", 22.0, id=NewKey.ORCA_KEY))
        update = self.at(4, row("waiting", 24.0, id=NewKey.ORCA_KEY))
        self.assertEqual((update.began, update.ended), ([], []))
        self.assertEqual([alert["scope_id"] for alert in update.block["active"]], [NewKey.ORCA_KEY])

    def test_a_job(self):
        jobs = {"id": JOB_ID, "status": "failed", "record_consistent": True}
        self.at(0, jobs=[{**jobs, "status": "running"}])
        self.fail(2, jobs=[jobs], changes=[(JOB_ID, "status", "Now failed", "error")])
        update = self.at(4, jobs=[jobs])
        self.assertEqual([(alert["rule"], alert["started_utc"]) for alert in update.began], [("job", "T2")])

    def test_one_failure_while_an_alert_ends_does_not_stop_the_engine(self):
        for now in (0, 60):
            self.at(now, memory=95)
        self.assertEqual(self.began, [(60, "memory", None)])
        self.fail(62, part="_end", memory=50)  # what was kept of it is gone, the alert is still active
        self.at(64, memory=50)  # raises, and so does every call until the memory is at the limit again
        self.at(66, row("waiting", 20.0), memory=50)
        self.assertEqual((self.began[1:], self.ended), ([(66, "waiting", KEY)], [(64, "memory", None)]))

    def test_a_failure_right_after_an_alert_ended(self):
        """The other half of the same step: the alert is over, and what was kept of it is still there."""
        class Failing(dict):
            def pop(self, *args):
                raise MemoryError

        for now in (0, 60):
            self.at(now, memory=95)
        kept = self.engine._tracked
        self.engine._tracked = Failing(kept)
        with self.assertRaises(MemoryError):
            self.at(62, memory=50)
        self.engine._tracked = kept
        update = self.at(64, memory=50)
        self.assertEqual((self.ended, update.block["active"], kept), ([(64, "memory", None)], [], {}))

    def test_an_alert_that_could_not_end_is_as_it_was(self):
        for now in (0, 60):
            self.at(now, memory=95)
        self.fail(62, part="_end", memory=50)
        self.at(64, memory=88)  # below the limit and above the 95% of it that end an alert
        self.assertEqual((self.ended, len(self.engine._active)), ([], 1))
        self.at(66, memory=50)
        self.assertEqual(self.ended, [(66, "memory", None)])

    def test_an_active_alert_of_which_nothing_is_kept_stops_nothing(self):
        for memory, ends in ((95, []), (50, [(62, "memory", None)])):
            with self.subTest(memory=memory):
                self.start(*alerts.DEFAULTS)
                for now in (0, 60):
                    self.at(now, memory=95)
                self.engine._tracked.clear()  # however that came about
                self.at(62, row("waiting", 20.0), memory=memory)
                self.assertEqual((self.began[1:], self.ended), ([(62, "waiting", KEY)], ends))

    def test_an_engine_that_always_fails_keeps_little(self):
        for now in range(0, 1200, 2):
            self.fail(now, *(row("waiting", 15.0, id=key(number), root_pid=number + 1) for number in range(100)
                             if (now // 2 + number) % 2))
        self.assertLessEqual(max(len(self.engine._began), len(self.engine._ended)), 64 + 100)


class Lists(Case):
    def waits(self, now, *numbers):
        return self.at(now, *(row("waiting", 100.0 + now, id=key(number), root_pid=number + 1) for number in numbers))

    def test_a_repeat_within_60_seconds_of_the_last_end(self):
        self.waits(0, 1, 2)
        self.waits(10)
        first, second = self.waits(70, 1).began + self.waits(70.5, 2).began
        self.assertEqual((first["repeat"], second["repeat"]), (True, False))  # 60 s, and more than 60 s
        self.waits(80)
        self.at(81, row("busy", 100.0, id=key(1)))
        finished, = self.at(82, row("idle", 0.0, id=key(1))).began
        self.assertIs(finished["repeat"], False)  # another rule

    def test_ids_rise_and_a_published_block_never_changes(self):
        first = self.waits(0, 1, 2).block
        copy = json.dumps(first)
        self.assertIs(self.waits(2, 1, 2).block, first)
        second = self.waits(4, 2, 3).block
        self.assertEqual(json.dumps(first), copy)
        self.assertEqual([alert["id"] for alert in second["active"]], [2, 3])
        self.assertEqual([alert["id"] for alert in second["recent"]], [1])
        third = self.waits(6).block
        self.assertEqual([alert["id"] for alert in third["recent"]], [3, 2, 1])  # newest first

    def test_the_64_that_began_last_are_active_and_the_cut_ones_end_as_usual(self):
        self.waits(0, *range(60))
        block = self.waits(2, *range(70)).block
        self.assertEqual([alert["id"] for alert in block["active"]], list(range(7, 71)))  # oldest first
        block = self.waits(4, *range(1, 70)).block  # one that was cut ends
        self.assertEqual([(alert["id"], alert["ended_utc"]) for alert in block["recent"]], [(1, "T4")])
        self.assertEqual([alert["id"] for alert in block["active"]], list(range(7, 71)))
        block = self.waits(6, *range(1, 60)).block  # what was cut comes back when there is room
        self.assertEqual([alert["id"] for alert in block["active"]], list(range(2, 61)))
        block = self.waits(8).block
        self.assertEqual([alert["id"] for alert in block["recent"]], [*range(60, 1, -1), *range(70, 65, -1)])
        self.assertEqual(block["active"], [])

    def test_the_block_of_a_new_run(self):
        self.assertEqual(alerts.block("x", alerts.DEFAULTS), {
            "status": "on", "run": "x", "active": [], "recent": [], "rules": [
                {"rule": "waiting", "limit": None, "unit": None, "seconds": 15},
                {"rule": "finished", "limit": None, "unit": None, "seconds": 60},
                {"rule": "job", "limit": None, "unit": None, "seconds": None},
                {"rule": "memory", "limit": 90, "unit": "percent", "seconds": 60}]})
        self.assertEqual(alerts.block("x", None), {
            "status": "off", "run": "x", "rules": [], "active": [], "recent": []})
        self.assertEqual(self.at(0).block, alerts.block("run-1", alerts.DEFAULTS))


class Sentences(Case):
    def sentence(self, **fields):
        self.start(*alerts.DEFAULTS)
        alert, = self.at(0, row("waiting", 60.0, **fields)).began
        return alert["message"]

    def test_who_waits(self):
        long = f"orca:{SID}"
        for fields, words in (
                ({}, "claude f49729d1 (pts/3)"),
                ({"id": long, "agent": "codex", "terminal": None}, "codex f49729d1"),
                ({"agent": "unknown"}, "An agent f49729d1 (pts/3)"),
                ({"id": "orca:fix-the-login-bug"}, "claude (pts/3)"),
                ({"id": "orca:deadbeef"}, "claude (pts/3)"),
                ({"id": "terminal:" + SID}, "claude (pts/3)"),
                ({"terminal": "pts/12345678"}, "claude f49729d1"),
                ({"terminal": f"pts/3 {CANARY}"}, "claude f49729d1"),
                ({"terminal": "pts/3\n"}, "claude f49729d1"),
                ({"terminal": "pts/٣"}, "claude f49729d1"),
                ({"agent": ["claude"], "terminal": {"a": 1}}, "An agent f49729d1")):
            with self.subTest(fields=fields):
                self.assertEqual(self.sentence(**fields), words + " is waiting for you.")

    def test_the_families_are_those_of_the_dashboard(self):
        self.assertEqual(set(alerts._AGENTS), set(dashboard._AGENTS))

    def test_what_describes_the_rules(self):
        self.assertEqual(alerts.describe(alerts.DEFAULTS), "waiting 15 s, finished 60 s, job, memory 90% for 60 s")
        self.assertEqual(alerts.describe((Rule("session-memory", 4 * GIB, "bytes", 2.5),)),
                         "session-memory 4096 MiB for 2.5 s")
        self.assertEqual(alerts.describe((Rule("waiting", seconds=31536000),)), "waiting 31536000 s")
        self.assertEqual((alerts.describe(()), alerts.describe(None)), ("no rule is on", "off"))


class Options(unittest.TestCase):
    def rules(self, *options):
        with mock.patch.object(dashboard, "serve") as serve, mock.patch.object(
                cli.records, "default_state_dir", return_value=Path("unused")):
            self.assertEqual(cli.main(["dashboard", *options]), 0)
        return serve.call_args.kwargs["alert_rules"]

    def test_defaults(self):
        self.assertEqual(self.rules(), alerts.DEFAULTS)
        self.assertEqual([tuple(rule) for rule in alerts.DEFAULTS], [
            ("waiting", None, None, 15), ("finished", None, None, 60), ("job", None, None, None),
            ("memory", 90, "percent", 60)])

    def test_every_rule(self):
        for text, rule in {
                "waiting=5": ("waiting", None, None, 5), "finished=0.5": ("finished", None, None, 0.5),
                "job=on": ("job", None, None, None), "memory=80": ("memory", 80, "percent", 60),
                "memory=100/1.5": ("memory", 100, "percent", 1.5), "swap=1/31536000": ("swap", 1, "percent", 31536000),
                "session-memory=16": ("session-memory", 16 * 2**20, "bytes", 60),
                "session-memory=8192/10": ("session-memory", 8 * GIB, "bytes", 10),
                "gpu-memory=95/20": ("gpu-memory", 95, "percent", 20)}.items():
            with self.subTest(text=text):
                rules = {tuple(found) for found in self.rules("--alert", text)}
                others = {tuple(other) for other in alerts.DEFAULTS if other.rule != rule[0]}
                self.assertEqual(rules, others | {rule})

    def test_the_last_one_for_a_name_wins(self):
        rules = self.rules("--alert", "swap=50", "--alert", "waiting=5", "--alert", "memory=off", "--alert",
                           "swap=60/5", "--alert=waiting=off", "--alert", "memory=70")
        self.assertEqual([tuple(rule) for rule in rules], [
            ("finished", None, None, 60), ("job", None, None, None), ("memory", 70, "percent", 60),
            ("swap", 60, "percent", 5)])
        self.assertEqual(self.rules(*(f"--alert={name}=off" for name in alerts.RULES)), ())

    def test_all_off(self):
        self.assertIsNone(self.rules("--alerts", "off"))
        self.assertIsNone(self.rules("--alert", "waiting=5", "--alerts", "off", "--alert", "swap=50"))

    def test_what_does_not_fit_is_refused(self):
        bad = ["", "=", "waiting", "waiting=", "Waiting=5", " waiting=5", "remind=5", "waiting=on", "waiting=0",
               "waiting=-1", "waiting=nan", "waiting=inf", "waiting=5/60", "waiting=31536001", "finished=OFF",
               "job=", "job=1", "job=yes", "job=on/5",
               "memory=on", "memory=0", "memory=101", "memory=90%", "memory=9.5",
               "memory=90/", "memory=90/0", "memory=/60", "memory=90/60/60", "memory=90/off", "swap=\u0665",
               "session-memory=15", "session-memory=1073741825", "session-memory=4GiB", "session-memory=4G",
               "gpu-memory=", "gpu-memory=1e2"]
        for option, value in [("--alert", value) for value in bad] + [
                ("--alerts", value) for value in ("on", "", "waiting=5", "OFF")]:
            error = io.StringIO()
            with self.subTest(option=option, value=value), contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit) as stop:
                    self.rules(option, value)
                self.assertEqual(stop.exception.code, 2)
                self.assertIn(f"argument {option}: ", error.getvalue())

    def test_the_start_up_output_names_the_rules_that_are_on(self):
        for rules, words in ((alerts.DEFAULTS, "waiting 15 s, finished 60 s, job, memory 90% for 60 s"),
                             ((), "no rule is on"), (None, "off")):
            output = io.StringIO()
            with mock.patch.object(dashboard.DashboardServer, "serve_forever"), \
                    mock.patch.object(dashboard.DashboardServer, "shutdown"), \
                    mock.patch.object(dashboard.Sampler, "run"), contextlib.redirect_stdout(output):
                dashboard.serve(Path("unused"), port=0, discovery="orca", alert_rules=rules)
            self.assertEqual(output.getvalue().splitlines()[-1], f"Alerts: {words}")


class Document(unittest.TestCase):
    """docs/DASHBOARD_API.md says what is built."""

    TEXT = (Path(__file__).resolve().parent.parent / "docs/DASHBOARD_API.md").read_text(encoding="utf-8")
    RULES = TEXT.partition("\n### Alert rules\n")[2].partition("\n### ")[0]

    def test_names_sentences_and_rules(self):
        engine = alerts.Engine((Rule("waiting", seconds=1),), "run")
        alert, = engine.update({"sessions": [row("waiting", 1)]}, (), 1, "now").began
        for name in (*alert, *alerts.block("run", ()), "--alerts off", "--alert NAME=VALUE", "Ended: "):
            self.assertRegex(self.TEXT, f"[`|, ]{re.escape(name)}`")
        who = {"waiting", "finished", "session-memory"}
        for rule, words in alerts._SENTENCES.items():
            self.assertIn(f"`{words.format('claude f49729d1 (pts/3)') if rule in who else words}`", self.RULES)
        for words in alerts._JOBS.values():
            self.assertIn(f"`{words}`", self.RULES)

    def test_the_defaults_and_the_limits(self):
        self.assertIn(f"`Alerts: {alerts.describe(alerts.DEFAULTS)}`", self.TEXT)
        for rule, default in (("waiting", "15"), ("finished", "60"), ("job", "on"), ("memory", "90/60"),
                              ("swap", "off"), ("session-memory", "off"), ("gpu-memory", "off")):
            line, = re.findall(rf"^\| `{rule}` \| `[^`]+` \| .*$", self.RULES, re.M)
            self.assertEqual(line.split(" | ")[2], f"`{default}`")
            settings = [cli._alert(f"{rule}={default}")]
            self.assertEqual(alerts.chosen(settings), alerts.DEFAULTS)
        self.assertIn(f"the list of {dashboard.MAX_JOBS} jobs", self.RULES)
        self.assertEqual((alerts.MAX_LISTED, alerts.REPEAT_SECONDS, alerts.MISSING_SECONDS, alerts._END_PERCENT,
                          dashboard.WATCH_SECONDS), (64, 60, 60, 95, 10))
        for words in ("At most 64", "at most 60 seconds before", "After 60 seconds without a reading",
                      "ends below 95% of it", "at most once in 10 seconds",
                      f"more than {alerts._SAME_WAIT:.0f} second later"):
            self.assertIn(words, self.TEXT)
        guide = (Path(__file__).resolve().parent.parent / "docs/DASHBOARD.md").read_text(encoding="utf-8")
        self.assertIn(f"record of a Claude session, at most once in {dashboard.WATCH_SECONDS:.0f} seconds", guide)


class Hostile(Case):
    """Frames whose rows hold anything: nothing is raised, nothing gets through, nothing grows."""

    ALL = (Rule("waiting", seconds=0.5), Rule("finished", seconds=1), Rule("job"), Rule("memory", 50, "percent", 1),
           Rule("swap", 50, "percent", 1), Rule("session-memory", 1000, "bytes", 1),
           Rule("gpu-memory", 50, "percent", 1))
    WORDS = re.compile(
        r"(The machine is short of (memory|swap)|A GPU is short of memory|"
        r"A controlled job (failed|timed out|was stopped for memory|could not be started)|"
        r"The record of a controlled job contradicts itself|"
        r"(codex|claude|gemini|opencode|agy|An agent)( [0-9a-f]{8})?( \(pts/[0-9]{1,7}\))? "
        r"(is waiting for you|has finished its turn|has reached the memory limit set for alerts))\.")

    ATOMS = (
        None, True, False, 0, -1, 1, 0.5, -0.0, 1e308, float("nan"), float("inf"), -float("inf"), 2**53, 2**64,
        10**400, -10**400, "", CANARY, CANARY * 1000, "\0\x1b[31m" + CANARY, "\ud800", "busy", "idle", "waiting",
        "claude", KEY, KEY + "\n", "unmapped:0", f"claude:{CANARY}/../x", f"orca:{CANARY}", b"x", object())

    def value(self, rng, depth=0):
        kind = rng.randrange(8)
        if kind > 1 or depth > 3:
            return rng.choice(self.ATOMS)
        inner = [self.value(rng, depth + 1) for _ in range(rng.randrange(3))]
        return inner if kind else dict(zip(("state", CANARY), inner))

    def mix(self, rng, fields, chance=0.12):
        """Some of the fields replaced by any value, some left out, now and then something else altogether."""
        if rng.random() < 0.02:
            return self.value(rng)
        return {name: self.value(rng) if rng.random() < chance else value for name, value in fields.items()
                if rng.random() > 0.03}

    def frame(self, rng, ids):
        def some_row():
            state = self.mix(rng, {"state": rng.choice(agent_state.STATES), "source": rng.choice((CLAUDE, ORCA)),
                                   "age_seconds": rng.choice((None, 0.0, 0.4, 3.0, 9e9))})
            base = row(id=ids(rng), root_pid=rng.randrange(3), metrics=self.mix(
                rng, {"memory_bytes": rng.choice((10, 1000, 10**6))}))
            return self.mix(rng, {**base, "agent_state": state})

        devices = [self.mix(rng, {"device_key": f"{rng.choice((rng.randrange(8), rng.getrandbits(256))):064x}",
                                  "memory_total_bytes": 100, "memory_used_bytes": rng.randrange(40, 120)})
                   for _ in range(rng.randrange(20))]
        sources = {name: self.mix(rng, {"state": rng.choice(("working", "failing", "waiting", "absent"))})
                   for name in ("orca", "claude", "codex", "process_tree")}
        return self.mix(rng, {
            "host": self.mix(rng, {**host(rng.randrange(101), rng.randrange(101)),
                                   "gpu": self.mix(rng, {"devices": devices})}),
            "sessions": [some_row() for _ in range(rng.choice((0, 3, 64, 128, 600)))],
            "jobs": [self.mix(rng, {"id": rng.choice((JOB, "c" * 32, CANARY)), "name": CANARY,
                                    "status": rng.choice((*alerts._JOBS, CANARY))}) for _ in range(3)],
            "session_discovery": self.mix(rng, {"sources": sources})}, 0.02)

    def test_six_hundred_frames(self):
        rng, now, kinds, longest = random.Random(20261223), 0.0, set(), 0
        self.start(*self.ALL)
        few = [key(n, prefix) for n in range(40) for prefix in ("claude", "orca", "codex")]
        for number in range(600):
            now += rng.choice((0.0, 0.1, 0.3, 1, 5))
            new = number % 100 > 80  # now and then every row of every frame is one never seen before
            frame = self.frame(rng, lambda rng: key(rng.getrandbits(32)) if new else rng.choice(few))
            changes = [(rng.choice((JOB, "c" * 32, CANARY, KEY)), rng.choice(("status", "oom_kills")), CANARY,
                        rng.choice(("error", "warning")))]
            listing = [self.mix(rng, {"job_id": rng.choice((JOB, "c" * 32)), "created_at": record(now - 0.05)})
                       for _ in range(3)]
            update = self.engine.update(frame, changes, now, utc(now).isoformat(), rng.choice((listing, listing, None)))
            text = json.dumps(update.block, allow_nan=False)
            self.assertNotIn("canary", text.replace(f'"scope_id": "orca:{CANARY}"', ""))
            for alert in (*update.began, *update.ended, *update.block["active"], *update.block["recent"]):
                self.assertRegex(alert["message"], self.WORDS)
                self.assertIsNotNone(self.WORDS.fullmatch(alert["message"]))
                self.assertLessEqual(len(alert["message"]), 200)
                kinds.add(alert["rule"])
            if update.due is not None:
                self.assertGreater(update.due, now)
            self.assertLessEqual(max(len(update.block["active"]), len(update.block["recent"])), 64)
            self.assertLessEqual(len(self.engine._active), len(self.engine._tracked))
            self.assertLessEqual(len(self.engine._tracked), alerts.MAX_TRACKED)
            self.assertLessEqual(len(self.engine._ends), alerts.MAX_ENDS)
            self.assertLessEqual(set(self.engine._jobs_seen), {JOB, "c" * 32})
            self.assertLessEqual(set(self.engine._jobs_seen.values()), {*alerts._JOBS, "", "unverified"})
            self.assertLess(len(text), 64 * 2 * 500)
            longest = max(longest, len(self.engine._tracked))
        self.assertEqual(kinds, set(alerts.RULES))  # the frames reach every rule
        self.assertGreater(longest, 300)
        # Whatever came before, some calm minutes later nothing is left but the last 64.
        for calm in (60, 200):
            update = self.engine.update({"host": host(0), "session_discovery": discovery()}, (), now + calm, "T")
        self.assertEqual((self.engine._tracked, self.engine._active, self.engine._ends, update.block["active"]),
                         ({}, {}, {}, []))
        self.assertEqual(len(update.block["recent"]), 64)

    def test_nothing_grows_while_no_source_can_say_that_a_row_is_gone(self):
        self.start(*self.ALL)
        silent = discovery(claude="failing")
        for number in range(200):  # 64 new rows in each frame, all in one minute
            rows = [row("waiting", 60.0, id=key(number * 64 + n)) for n in range(64)]
            update = self.at(number * 0.1, *rows, sources=silent)
            self.assertLessEqual(len(self.engine._tracked), alerts.MAX_TRACKED)
            self.assertEqual([alert["scope_id"] for alert in update.block["active"]], [r["id"] for r in rows])
        self.assertLessEqual(len(self.engine._ends), alerts.MAX_ENDS)

    def test_a_row_listed_twice_counts_once(self):
        self.at(0, row("waiting", 60.0), row("idle", 1.0))
        self.at(2, row("waiting", 62.0), row("idle", 3.0))
        self.assertEqual((self.began, self.ended), ([(0, "waiting", KEY)], []))


class Records(DashboardFixture):
    """A sampler over one Claude agent's real record, with nobody looking."""

    WALL = 1_766_400_000_000

    def setUp(self):
        super().setUp()
        self.orca_absent()
        self.wall = self.enterContext(mock.patch.object(ss, "wall_ms", side_effect=lambda: (
            self.WALL + round(self.clock.return_value * 1000))))
        self.agent = entry(4242, start=start_for(60), agent="claude", terminal="pts/3", cpu=1.0, rss=1000, threads=2)
        self.census.entries = [self.agent]
        self.told = []

    def reports(self, status, since):
        """The agent writes its record: status, begun at `since` on the sampler's clock."""
        begun = self.WALL + round(since * 1000)
        self.record(4242, self.agent.start_ticks, status=status, statusUpdatedAt=begun)
        # Two writes of a test can fall into one tick of the kernel's clock for file times.
        os.utime(self.config / "sessions/4242.json", ns=(begun * 10**6,) * 2)

    def memory(self, percent):
        frame = controlled()
        frame["host"].update(memory_total_bytes=1000, memory_available_bytes=round(1000 - percent * 10))
        self.jobs.return_value = frame

    def make(self, **options):
        return self.sampler(tell=lambda began: self.told.extend(alert["message"] for alert in began), **options)

    def run_idle(self, seconds, writes, after):
        """The sampler's own loop with nobody looking. The clock moves only while it waits, and stops where
        the agent writes: (moment, status). after(frame) follows every sample."""
        writes = list(writes)

        def wait(seconds):
            until = self.clock.return_value + seconds
            if writes and writes[0][0] <= until:
                until, status = writes.pop(0)
                self.reports(status, until)
            self.clock.return_value = until

        def sample():
            real()
            after(sampler.read())

        self.clock.return_value = 0
        self.reports("idle", -60)
        self.enterContext(mock.patch.object(dashboard, "time", Clock(lambda: self.clock.return_value)))
        sampler = self.make()
        real, sampler.sample, sampler._changed.wait = sampler.sample, sample, wait
        sampler.run(SimpleNamespace(is_set=lambda: self.clock.return_value >= seconds, wait=wait))


class Frames(Records):
    """The sampler's frames with that record, host readings and jobs."""

    def kinds(self, frame):
        return [(event["scope_id"], event["message"], event["severity"]) for event in frame["events"]
                if event["kind"] == "alert"]

    def test_a_waiting_agent_from_its_record_to_the_events(self):
        sampler = self.make(session_labels=("directory", "name"))
        self.assertEqual(sampler.read()["alerts"]["status"], "on")
        self.reports("waiting", 10)
        frame = self.tick(sampler, 12)
        self.assertEqual(frame["alerts"], alerts.block(frame["alerts"]["run"], alerts.DEFAULTS))
        frame = self.tick(sampler, 26)
        self.assertEqual(frame["sessions"][0]["labels"]["name"], LABEL)
        id, words = f"claude:{RECORD_SID}", "claude f49729d1 (pts/3) is waiting for you."
        alert, = frame["alerts"]["active"]
        self.assertEqual((alert["scope_id"], alert["message"], alert["started_utc"]),
                         (id, words, frame["timestamp_utc"]))
        self.assertEqual(self.kinds(frame), [(id, words, "warning")])
        self.assertEqual(frame["events"][-1]["timestamp_utc"], frame["timestamp_utc"])
        self.assertEqual(len({event["id"] for event in frame["events"]}), len(frame["events"]))
        self.reports("busy", 28)
        frame = self.tick(sampler, 30)
        self.assertEqual(frame["alerts"]["active"], [])
        self.assertEqual([a["ended_utc"] for a in frame["alerts"]["recent"]], [frame["timestamp_utc"]])
        self.reports("shell", 95)
        frame = self.tick(sampler, 96)
        done = "claude f49729d1 (pts/3) has finished its turn."
        self.assertEqual(self.kinds(frame), [
            (id, words, "warning"), (id, f"Ended: {words}", "info"), (id, done, "info")])  # one for a turn's end
        self.assertEqual(self.told, [words, done])
        self.assertNotIn(LABEL, json.dumps([frame["alerts"], frame["events"], self.told]))
        # Nothing new: the same alerts, no further event, no further line.
        again = self.tick(sampler, 98)
        self.assertEqual((again["alerts"], self.kinds(again), len(self.told)), (frame["alerts"], self.kinds(frame), 2))

    def test_answered_and_asked_again_between_two_samples(self):
        sampler = self.make()
        self.reports("waiting", 10)
        self.tick(sampler, 26)
        self.reports("waiting", 37)
        self.assertEqual(self.tick(sampler, 40)["alerts"]["active"], [])
        frame = self.tick(sampler, 53)
        alert, = frame["alerts"]["active"]
        self.assertEqual((alert["id"], alert["repeat"], alert["started_utc"]), (2, True, frame["timestamp_utc"]))
        words = "claude f49729d1 (pts/3) is waiting for you."
        self.assertEqual([text for _, text, _ in self.kinds(frame)], [words, f"Ended: {words}", words])
        self.assertEqual(self.told, [words, words])

    def test_two_waits_in_one_frame_are_told_in_their_order(self):
        # Seen late, as while nobody looks: the first is over and the second is already 15 s old.
        self.enterContext(mock.patch.object(dashboard, "datetime", SimpleNamespace(  # both clocks go together
            now=lambda zone: utc(self.clock.return_value), fromisoformat=datetime.fromisoformat)))
        sampler = self.make()
        self.reports("waiting", 10)
        self.tick(sampler, 26)
        self.reports("waiting", 37)
        frame = self.tick(sampler, 60)
        words = "claude f49729d1 (pts/3) is waiting for you."
        self.assertEqual([text for _, text, _ in self.kinds(frame)], [words, f"Ended: {words}", words])
        self.assertEqual([(alert["id"], alert["ended_utc"] is None) for kind in ("active", "recent")
                          for alert in frame["alerts"][kind]], [(2, True), (1, False)])

    def test_a_job_and_the_memory_of_the_machine(self):
        sampler = self.make()
        self.memory(95)
        self.tick(sampler, 10)
        self.jobs.return_value["jobs"] = [completed()]
        frame = self.tick(sampler, 40)
        self.assertEqual(self.kinds(frame), [(JOB_ID, "A controlled job timed out.", "error")])
        frame = self.tick(sampler, 70)
        alert, = frame["alerts"]["active"]
        self.assertEqual((alert["rule"], alert["value"], alert["limit"]), ("memory", 95.0, 90))
        self.memory(50)
        frame = self.tick(sampler, 72)
        self.assertEqual(self.kinds(frame)[1:], [
            ("host", "The machine is short of memory.", "warning"),
            ("host", "Ended: The machine is short of memory.", "info")])
        self.assertEqual([alert["rule"] for alert in frame["alerts"]["recent"]], ["memory", "job"])

    def listings(self):
        """show(now, *jobs): one sample whose job records are these, in the order they were created; a job
        is (number, outcome or None while it runs, created at). Returns (events of jobs, alerts that began)."""
        self.enterContext(mock.patch.object(dashboard, "datetime", SimpleNamespace(
            now=lambda zone: utc(self.clock.return_value), fromisoformat=datetime.fromisoformat)))
        sampler = self.make()

        def show(now, *jobs):
            rows = []
            for number, outcome, created in jobs:
                row = controlled()["jobs"][0] if outcome is None else completed()
                if outcome is not None:
                    row["receipt"]["outcome"] = row["status"] = row["outcome"] = outcome
                row["created_at"] = record(created)
                text = json.dumps(row).replace(row["invocation_id"], f"{number + 2**64:032x}")
                rows.append(json.loads(text.replace(JOB_ID, f"{number:032x}")))
            self.jobs.return_value["jobs"] = rows
            known = {event["id"] for event in sampler.read()["events"]}
            events = [event for event in self.tick(sampler, now)["events"] if event["id"] not in known]
            return [[(int(event["scope_id"], 16), event["message"]) for event in events
                     if event["scope_id"] != "aggregate" and (event["kind"] == "alert") is alert]
                    for alert in (False, True)]

        return show

    def test_a_job_that_failed_long_ago_moves_into_the_list(self):
        show = self.listings()
        later = [(number, "succeeded", number) for number in range(3, 3 + dashboard.MAX_JOBS - 1)]
        self.assertEqual(show(1000, (1, None, 1), (2, "failed", 2), *later), [[], []])
        # The running job fails and leaves the list. The old one takes its place.
        self.assertEqual(show(1002, (1, "failed", 1), (2, "failed", 2), *later),
                         [[(2, "First observed as failed")], []])
        # Later there is room for both. The first one was seen running.
        self.assertEqual(show(1004, (1, "failed", 1), (2, "failed", 2), *later[1:]),
                         [[(1, "First observed as failed")], [(1, "A controlled job failed.")]])
        self.assertEqual(show(1006, (1, "failed", 1), (2, "failed", 2), *later[1:]), [[], []])

    def test_new_and_old_failures_from_the_records_to_the_events(self):
        show = self.listings()
        old = (1, "failed", 10), (2, "launch_failed", 20)
        self.assertEqual(show(1000, *old, (3, None, 30)), [[], []])  # a dashboard that just started
        self.assertEqual(show(1002, *old, (3, None, 30)), [[], []])
        self.assertEqual(show(1004, *old, (3, "failed", 30)),
                         [[(3, "running → failed")], [(3, "A controlled job failed.")]])
        # Two that came and failed between two samples, 40 s apart, and one from another time.
        new = (4, "launch_failed", 1010), (5, "oom", 1043.9), (6, "failed", 1003.9)
        self.assertEqual(show(1044, *old, (3, "failed", 30), *new), [
            [(6, "First observed as failed"), (5, "First observed as oom"), (4, "First observed as launch_failed")],
            [(5, "A controlled job was stopped for memory."), (4, "A controlled job could not be started.")]])
        self.assertEqual(show(1046, *old, (3, "failed", 30), *new), [[], []])

    def test_jobs_that_failed_while_the_listing_did(self):
        """The first frame after a failed listing has no job events. The alerts do not need them."""
        show = self.listings()
        show(2, (1, "failed", -1000), (2, None, -1000))
        for now in (4, 6):
            self.jobs.side_effect = OSError("failed")
            self.assertEqual(show(now), [[], []])
        self.jobs.side_effect = None
        jobs = (1, "failed", -1000), (2, "oom", -1000), (3, "failed", 5), (4, "timeout", -1)
        self.assertEqual(show(8, *jobs), [[], [(3, "A controlled job failed."),
                                               (2, "A controlled job was stopped for memory.")]])
        self.assertEqual(show(10, *jobs), [[], []])

    def test_an_alert_ends_when_no_sample_succeeds_any_more(self):
        sampler = self.make()
        self.memory(95)
        self.tick(sampler, 10)
        self.reports("waiting", 10)
        self.assertEqual(len(self.tick(sampler, 70)["alerts"]["active"]), 2)
        self.jobs.side_effect, self.census.failing = OSError("failed"), True
        for now in (72, 129):
            frame = self.tick(sampler, now)
            self.assertEqual((frame["sampling"]["status"], len(frame["alerts"]["active"])), ("error", 2))
        frame = self.tick(sampler, 130)
        self.assertEqual((frame["sequence"], frame["alerts"]["active"]), (2, []))
        self.assertEqual([text.partition(":")[0] for _, text, _ in self.kinds(frame)[2:]], ["Ended", "Ended"])
        self.assertNotEqual(frame["alerts"]["recent"][0]["ended_utc"], None)

    def histories(self, **options):
        """Ten frames through every kind of moment, without their times and their own cost."""
        self.clock.return_value = 10
        self.reports("busy", 5)
        self.memory(50)
        self.census.failing = False
        self.jobs.side_effect = None
        sampler, frames = self.make(**options), []
        for number in range(10):
            if number == 5:
                self.jobs.return_value["jobs"] = [completed()]
            self.jobs.side_effect = OSError("failed") if number in (7, 8) else None
            self.census.failing = number == 8
            frame = deepcopy(self.tick(sampler))
            for name in ("timestamp_utc", "monitor"):
                del frame[name]
            for name in ("session_sampling", "gpu_sampling"):
                del frame[name]["timestamp_utc"]
            for event in frame["events"]:
                del event["timestamp_utc"]
            frames.append(frame)
        return [frame.pop("alerts") for frame in frames], frames

    def test_off_and_nothing_to_report_differ_from_each_other_by_the_key_alone(self):
        quiet = (Rule("waiting", seconds=15), Rule("memory", 90, "percent", 60))
        on, with_alerts = self.histories(alert_rules=quiet)
        with mock.patch.object(alerts, "Engine", side_effect=AssertionError("the engine was made")):
            off, without = self.histories(alert_rules=None)
        self.assertEqual(with_alerts, without)
        self.assertEqual({frame["sampling"]["status"] for frame in without}, {"ok", "partial", "error"})
        self.assertTrue(without[-1]["events"])
        for blocks, rules in ((on, quiet), (off, None)):
            self.assertEqual(blocks, [alerts.block(blocks[0]["run"], rules)] * 10)
        self.assertNotEqual(on[0]["run"], off[0]["run"])
        self.assertEqual(self.told, [])

    def test_a_record_that_changes_while_nobody_looks(self):
        """From the agent's write over the idle wait's look to the alert, with the real stat calls."""
        ticks = []
        self.run_idle(240, [(20.5, "busy"), (100.5, "waiting"), (130.5, "busy"), (195.5, "idle")],
                      lambda frame: ticks.append(self.clock.return_value))
        # Written at 20.5, 100.5, 130.5 and 195.5; waiting for 15 s at 115.5; else 40 s after the last.
        self.assertEqual(ticks, [0, 2, 4, 6, 8, 10, 12, 22, 62, 102, 115.7, 131.7, 171.7, 195.7, 235.7])
        self.assertEqual(self.told, ["claude f49729d1 (pts/3) is waiting for you.",
                                     "claude f49729d1 (pts/3) has finished its turn."])

    def test_the_terminal_line_comes_after_the_frame(self):
        shown = []
        sampler = self.sampler(tell=lambda began: shown.append(
            [alert["id"] for alert in began if alert in sampler.read()["alerts"]["active"]]))
        self.reports("waiting", 0)
        self.tick(sampler, 20)
        self.assertEqual(shown, [[1]])

    def test_a_failure_of_the_engine_costs_the_alerts_alone(self):
        sampler = self.make()
        before = self.tick(sampler)
        with mock.patch.object(sampler._alerts, "update", side_effect=RuntimeError(LABEL)):
            frame = self.tick(sampler)
        self.assertEqual((frame["sequence"], frame["alerts"]), (before["sequence"] + 1, before["alerts"]))
        self.assertEqual((frame["sampling"]["status"], frame["sampling"]["warnings"]),
                         ("partial", ["Alert evaluation failed."]))
        self.assertNotIn(LABEL, json.dumps(frame))

    def test_an_alert_that_began_while_the_engine_failed_is_still_told(self):
        sampler = self.make()
        self.reports("waiting", 0)
        self.tick(sampler, 2)
        with mock.patch.object(alerts.Engine, "_jobs", side_effect=MemoryError):  # after the rows were judged
            self.tick(sampler, 16)
        for now in (18, 60, 600):
            frame = self.tick(sampler, now)
        self.assertEqual([alert["rule"] for alert in frame["alerts"]["active"]], ["waiting"])

    def test_it_is_told_once_everywhere_and_by_the_first_call_that_succeeds(self):
        sampler = self.make()
        self.reports("waiting", 0)
        self.tick(sampler, 2)
        with mock.patch.object(alerts.Engine, "_jobs", side_effect=MemoryError):
            for now in (16, 18):
                frame = self.tick(sampler, now)
                self.assertEqual((frame["alerts"]["active"], self.kinds(frame), self.told), ([], [], []))
        words = "claude f49729d1 (pts/3) is waiting for you."
        for now in (20, 22):
            frame = self.tick(sampler, now)
            self.assertEqual(self.told, [words])
            self.assertEqual([text for _, text, _ in self.kinds(frame)], [words])
        alert, = frame["alerts"]["active"]
        self.assertEqual(alert["id"], 1)
        self.assertLess(alert["started_utc"], frame["timestamp_utc"])  # when it began, not when it was told


class OneAgentTwoRows(unittest.TestCase):
    """A Claude agent inside Orca is the row orca:ID, and claude:ID while Orca gives no usable list. It is one
    agent, with one wait or one turn. Review of 0.10.0, finding 1."""

    def course(self, writes, end):
        """Somebody looks for `end` seconds. The one refresh of Orca's list between 60 and 90 s is incomplete.
        writes: (moment, status of the agent's record from then on). Returns the alerts that began."""
        world = states.OrcaFrames()
        world.setUp()
        self.addCleanup(world.doCleanups)
        now, ticks = (lambda: world.clock.return_value), (lambda: 20_000 + round(now() * 100))
        world.wall.side_effect = lambda: states.NOW + round(now() * 1000)
        world.enterContext(mock.patch.object(session_monitor, "_boot_ticks", side_effect=ticks))
        agent = world.session("one", 50, agent="claude")

        def fetch(*args, **kwargs):
            world.bundle(boot_ticks=ticks(), **({"warnings": ("incomplete",)} if 60 <= now() < 90 else {}))
            return world.fetch.return_value

        world.fetch.side_effect = fetch
        world.clock.return_value = 0
        sampler, rows, told = world.sampler(tell=lambda began: told.extend(began)), [], []
        for moment in range(2, end, 2):
            since, status = max(write for write in writes if write[0] <= moment)
            world.record(50, agent.start_ticks, status=status, statusUpdatedAt=states.NOW + since * 1000)
            sampler.viewed()
            row, = world.tick(sampler, moment)["sessions"]
            if row["id"].partition(":")[0] not in rows[-1:]:
                rows.append(row["id"].partition(":")[0])
        self.assertEqual(rows, ["orca", "claude", "orca"])
        return [alert["rule"] for alert in told]

    def test_one_wait_is_one_alert(self):
        self.assertEqual(self.course([(-600, "busy"), (20, "waiting")], 130), ["waiting"])

    def test_one_turn_is_finished_once(self):
        self.assertEqual(self.course([(-600, "busy"), (80, "idle")], 130), ["finished"])


class OrcasTrouble(unittest.TestCase):
    """More courses of one Claude agent inside Orca, through the real sampler, with somebody looking."""

    def course(self, writes, *, word="working", incomplete=None, named=0, end=130):
        """writes: (moment, status of the agent's record from then on). word: Orca's for the agent. incomplete:
        the moments between which Orca's list is not usable. named: when Orca's list first has the agent and
        not its terminal alone. Returns (the keys of its row, the alerts that began, the last frame's alerts)."""
        world = states.OrcaFrames()
        world.setUp()
        try:
            return self.live(world, writes, word, incomplete, named, end)
        finally:
            world.doCleanups()

    def live(self, world, writes, word, incomplete, named, end):
        now, ticks = (lambda: world.clock.return_value), (lambda: 20_000 + round(now() * 100))
        world.wall.side_effect = lambda: states.NOW + round(now() * 1000)
        world.enterContext(mock.patch.object(session_monitor, "_boot_ticks", side_effect=ticks))
        agent = world.session("one", 50, agent="claude", state=word)
        agents = list(world.agents)

        def fetch(*args, **kwargs):
            world.agents[:] = agents if now() >= named else ()
            bad = incomplete is not None and incomplete[0] <= now() < incomplete[1]
            world.bundle(boot_ticks=ticks(), **({"warnings": ("incomplete",)} if bad else {}))
            return world.fetch.return_value

        world.fetch.side_effect = fetch
        world.clock.return_value = 0
        began, keys = [], []
        sampler = world.sampler(tell=began.extend)
        for moment in range(2, end, 2):
            since, status = max(write for write in writes if write[0] <= moment)
            world.record(50, agent.start_ticks, status=status, statusUpdatedAt=states.NOW + since * 1000)
            sampler.viewed()
            frame = world.tick(sampler, moment)
            row, = frame["sessions"]
            if row["id"] not in keys[-1:]:
                keys.append(row["id"])
        listed = sorted(frame["alerts"]["active"] + frame["alerts"]["recent"], key=lambda alert: alert["id"])
        return keys, [alert["rule"] for alert in began], listed

    def test_a_terminal_whose_session_orca_names_later(self):
        """terminal:HANDLE first, orca:ID from 40 s on."""
        for write, rule in (((20, "waiting"), "waiting"), ((90, "idle"), "finished")):
            with self.subTest(rule):
                keys, began, (alert, *more) = self.course([(-600, "busy"), write], named=40)
                self.assertEqual(keys, ["terminal:term_one", "orca:one"])
                self.assertEqual((began, more), ([rule], []))
                self.assertEqual((alert["id"], alert["scope_id"]), (1, "orca:one"))

    def test_a_wait_that_only_orca_reports_ends_while_its_list_fails(self):
        """The record says busy at the prompt, and without a usable list the row shows that. The document says so."""
        keys, began, (first, second) = self.course([(-600, "busy")], word="waiting", incomplete=(60, 90))
        self.assertEqual([key.partition(":")[0] for key in keys], ["orca", "claude", "orca"])
        self.assertEqual(began, ["waiting", "waiting"])
        self.assertEqual((first["repeat"], second["repeat"]), (False, True))
        self.assertEqual((first["ended_utc"] is None, second["ended_utc"]), (False, None))


class Rates(Records):
    """CPU figures of samples at uneven spacing, with the real process census over a fixture procfs and the
    real host window."""

    def load(self):
        """CPU seconds of the agent since the start: one core, and another load in every ten seconds."""
        now = self.clock.return_value
        return sum(min(10, max(0, now - 10 * n)) * (0.2 + n * 0.3 % 0.7) for n in range(30))

    def setUp(self):
        super().setUp()
        proc = self.base / "fixture-proc"
        (proc / "sys/kernel/random").mkdir(parents=True)
        (proc / "sys/kernel/random/boot_id").write_text("00000000-1111-2222-3333-444444444444")
        for name in ("self", "4242"):
            (proc / name / "ns").mkdir(parents=True)
            (proc / name / "ns/pid").symlink_to(f"pid:[{NS}]")
        (proc / "4242/exe").symlink_to("/x/claude")
        (proc / "4242/status").write_text("Uid:" + f"\t{os.getuid()}" * 4 + "\n")
        (proc / "4242/io").write_text("read_bytes: 1\nwrite_bytes: 2\n")
        self.stat = proc / "4242/stat"
        self.enterContext(mock.patch.object(time, "monotonic_ns", lambda: (  # never zero, which is no time
            10**9 + round(self.clock.return_value * 1e9))))
        self.enterContext(mock.patch.object(time, "clock_gettime_ns", lambda _: round(
            (NOW_TICKS / HZ + self.clock.return_value) * 1e9)))
        self.census = REAL_CENSUS(proc_root=proc)

        def probe(*args, cpu_window, **kwargs):
            used = round(self.load() * HZ)
            fields = ["0"] * 22
            fields[:2], fields[11], fields[17], fields[19] = ["S", "1"], str(used), "3", str(self.agent.start_ticks)
            self.stat.write_text(f"4242 (claude) {' '.join(fields)}\n")
            idle = round(self.clock.return_value * HZ * 4) - used  # four cores
            with mock.patch.object(monitor, "_host_ticks", return_value=(used, 0, 0, 1000 + idle, 0, 0, 0, 0)):
                host = monitor.probe_host(gpu_probe=lambda **kwargs: None, cpu_window=cpu_window)
            frame = controlled()
            frame["host"]["cpu_percent_all_cores"] = host["cpu_percent_all_cores"]
            return frame

        self.jobs.side_effect = probe

    def test_every_figure_is_over_the_span_of_its_sample(self):
        seen = []

        def after(frame):
            now, used = self.clock.return_value, self.load()
            if seen:
                span = now - seen[-1][0]
                percent = 100 * (used - seen[-1][1]) / span
                process, = frame["processes"]
                self.assertAlmostEqual(process["metrics"]["cpu_percent_one_core"], percent, delta=1.1 / span)
                session, = frame["sessions"]
                self.assertEqual(session["id"], f"claude:{RECORD_SID}")
                self.assertAlmostEqual(session["metrics"]["cpu_percent_one_core"], percent, delta=1.1 / span)
                self.assertAlmostEqual(frame["host"]["cpu_percent_all_cores"], percent / 4, delta=1.1 / span)
                self.assertAlmostEqual(frame["sampling"]["span_seconds"], span)
            seen.append((now, used))

        self.run_idle(290, [(at + 0.3, "waiting" if number % 2 else "busy") for number, at in
                            enumerate((20, 33, 90, 101, 170, 230))], after)
        spans = {round(b[0] - a[0], 1) for a, b in zip(seen, seen[1:])}
        self.assertGreater(len(spans), 5, spans)


class Terminal(unittest.TestCase):
    """The line in the dashboard's terminal, and terminals that take none."""

    ALERT = {"started_utc": "2026-12-23T08:21:05.123+00:00", "message": "claude is waiting for you."}

    def tell(self, descriptor, count=1):
        def tell():
            with open(descriptor, "w", closefd=False) as stream, contextlib.redirect_stdout(stream):
                dashboard._tell([self.ALERT] * count)

        thread = threading.Thread(target=tell, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the write blocks")

    def test_local_time_and_sentence(self):
        local = datetime.fromisoformat(self.ALERT["started_utc"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{local}  claude is waiting for you.\n"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            dashboard._tell([self.ALERT, self.ALERT])
        self.assertEqual(output.getvalue(), line * 2)
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        self.tell(writer)
        self.assertEqual(os.read(reader, 4096).decode(), line)

    def test_a_pipe_that_nobody_reads(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        self.tell(writer, 5000)  # several times what the pipe holds
        os.set_blocking(reader, False)
        self.assertGreater(len(os.read(reader, 2**20)), 4096)

    def test_a_reader_that_is_gone(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        os.close(reader)
        self.tell(writer)

    def test_a_paused_and_a_closed_terminal(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, slave)
        self.tell(slave)
        self.assertIn(b"claude is waiting for you.", os.read(master, 4096))
        termios.tcflow(slave, termios.TCOOFF)  # as Ctrl-S does
        self.tell(slave, 5000)
        termios.tcflow(slave, termios.TCOON)
        os.close(master)
        self.tell(slave)

    def test_a_terminal_that_nobody_reads(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(master, False)

        def tell():
            with open(slave, "w", closefd=False) as stream, contextlib.redirect_stdout(stream):
                for _ in range(1000):  # it holds about 18 kB
                    dashboard._tell([self.ALERT])

        thread = threading.Thread(target=tell, daemon=True)
        thread.start()
        thread.join(3)
        blocked = thread.is_alive()
        while thread.is_alive():  # read it empty, so that the thread ends and gives stdout back
            with contextlib.suppress(BlockingIOError):
                os.read(master, 65536)
            thread.join(0.001)
        self.assertFalse(blocked, "the write blocks")

    def test_a_line_is_whole_or_not_there(self):
        """A terminal is filled, read again and filled again, for lines of many lengths."""
        for length in (1, 30, 200, 400):
            with self.subTest(length=length):
                master, slave = pty.openpty()
                self.addCleanup(os.close, master)
                self.addCleanup(os.close, slave)
                os.set_blocking(master, False)
                shown = b""
                with open(slave, "w", closefd=False) as stream, contextlib.redirect_stdout(stream):
                    for number in range(4000):
                        dashboard._tell([{**self.ALERT, "message": f"{number:04} {'x' * length}."}])
                        if number % 1000 == 999:
                            with contextlib.suppress(BlockingIOError):
                                while True:
                                    shown += os.read(master, 65536)
                    dashboard._tell([{**self.ALERT, "message": "the last one."}])
                shown += os.read(master, 65536)
                lines = shown.decode().split("\r\n")
                self.assertEqual(lines.pop(), "")
                self.assertTrue(lines.pop().endswith("  the last one."))
                whole = re.compile(rf"[0-9]{{4}}(?:-[0-9]{{2}}){{2}} [0-9:]{{8}}  ([0-9]{{4}}) x{{{length}}}\.")
                numbers = [whole.fullmatch(line) for line in lines]
                self.assertNotIn(None, numbers)
                numbers = [int(number[1]) for number in numbers]
                self.assertEqual(numbers, sorted(set(numbers)))
                self.assertLess(len(numbers), 4000)
                for part in range(4):  # after it was read there was room again
                    self.assertTrue(any(number // 1000 == part for number in numbers), part)

    def test_the_inherited_descriptor_stays_as_it_is(self):
        master, slave = pty.openpty()
        reader, writer = os.pipe()
        for descriptor in (master, slave, reader, writer):
            self.addCleanup(os.close, descriptor)
        for descriptor in (slave, writer):
            before = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            count = len(os.listdir("/proc/self/fd"))
            self.tell(descriptor, 3)
            self.assertEqual(fcntl.fcntl(descriptor, fcntl.F_GETFL), before)
            self.assertFalse(before & os.O_NONBLOCK)
            self.assertEqual(len(os.listdir("/proc/self/fd")), count)  # and ours is closed again

    def test_a_line_of_which_nothing_was_taken_is_dropped(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        write = os.write
        with mock.patch.object(dashboard.os, "write", side_effect=lambda *a: 0 if b"first" in a[1] else write(*a)):
            with open(writer, "w", closefd=False) as stream, contextlib.redirect_stdout(stream):
                dashboard._tell([{**self.ALERT, "message": word} for word in ("first", "second")])
        self.assertRegex(os.read(reader, 4096).decode(), r"\A[^\n]+  second\n\Z")

    def test_a_file_keeps_what_it_has(self):
        with tempfile.TemporaryFile("w+") as stream, contextlib.redirect_stdout(stream):
            print("Open the page", flush=True)
            dashboard._tell([self.ALERT])
            print("afterwards", flush=True)
            dashboard._tell([self.ALERT])
            stream.seek(0)
            lines = stream.read().splitlines()
        words = "  claude is waiting for you."
        self.assertEqual([lines[0], lines[1][19:], lines[2], lines[3][19:]],
                         ["Open the page", words, "afterwards", words])

    def test_a_full_device_a_socket_and_a_descriptor_that_cannot_be_opened_anew(self):
        with open("/dev/full", "wb") as full:
            self.tell(full.fileno(), 100)
        ours, theirs = socket.socketpair()
        with ours, theirs:
            self.tell(ours.fileno())
            self.assertIn(b"claude is waiting for you.", theirs.recv(4096))
            self.tell(ours.fileno(), 5000)
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        with mock.patch.object(dashboard.os, "open", side_effect=PermissionError):  # a terminal of another user
            self.tell(writer)
        self.assertIn(b"claude is waiting for you.", os.read(reader, 4096))

    def test_no_terminal_at_all(self):
        closed = io.StringIO()
        closed.close()
        for stream in (None, closed):
            with contextlib.redirect_stdout(stream):
                dashboard._tell([self.ALERT])

    def test_serve_hands_it_to_the_sampler(self):
        with mock.patch.object(dashboard, "Sampler", side_effect=RuntimeError("far enough")) as sampler:
            for rules in (None, alerts.DEFAULTS):
                with self.assertRaisesRegex(RuntimeError, "far enough"):
                    dashboard.serve(Path("unused"), port=0, alert_rules=rules)
                self.assertEqual((sampler.call_args.kwargs["alert_rules"], sampler.call_args.kwargs["tell"]),
                                 (rules, dashboard._tell))


if __name__ == "__main__":
    unittest.main()
