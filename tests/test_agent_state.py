"""The state an agent reports about itself: the tables, and its way from a record or from Orca's
list to a session row. Fixture records in temporary directories only."""

import contextlib
from copy import deepcopy
import dataclasses
import errno
import json
import os
import random
import sys
import time
import unittest
from unittest import mock

from wsl_resource import agent_evidence as ae
from wsl_resource import agent_state, session_monitor
from wsl_resource import session_sources as ss

try:
    from .test_agent_evidence import (DROP, MACHINE, NS, PID, SID, SID2, START, ClaudeFixture, CountingOs, record,
                                      root)
    from .test_local_sessions import entry, plain, view
    from .test_session_dashboard import Base as DashboardFixture, start_for
    from .test_session_monitor import PRIVATE, Fixture as OrcaFixture
    from .test_session_sources import Fixture as SourcesFixture
except ImportError:
    from test_agent_evidence import (DROP, MACHINE, NS, PID, SID, SID2, START, ClaudeFixture, CountingOs, record,
                                     root)
    from test_local_sessions import entry, plain, view
    from test_session_dashboard import Base as DashboardFixture, start_for
    from test_session_monitor import PRIVATE, Fixture as OrcaFixture
    from test_session_sources import Fixture as SourcesFixture

NOW = 1_766_400_000_000  # milliseconds since 1970
CANARY = "canary-status-Hn5"  # in every made-up string: none of it may leave a parse
WORDS = {"busy": "busy", "idle": "idle", "waiting": "waiting", "shell": "background"}


def hostile_value(rng, depth=0):
    """A value of any JSON type, as text: strings with the canary, numbers at and over the limits,
    nested arrays and objects."""
    kind = rng.randrange(9 if depth < 4 else 7)
    if kind == 0:
        return json.dumps(rng.choice([*WORDS, "working", "done", "background", "other", "null", "sleeping"]))
    if kind == 1:  # control characters, quotes, markup, lone surrogates, text of other scripts
        filling = "".join(rng.choice("\0\a\b\t\n\r\x1b[31m<>&\"'\\/\x7f\u202e\ud800\udfff\u4e2d\U0001f600")
                          for _ in range(rng.randrange(1, 30)))
        return json.dumps(rng.choice(["", "busy", "idle"]) + CANARY + filling, ensure_ascii=rng.random() < 0.5
                          or any("\ud800" <= c <= "\udfff" for c in filling))
    if kind == 2:
        return json.dumps(CANARY * rng.choice([1, 10, 100, 700]))
    if kind == 3:
        base = rng.choice([0, 1, 10**9, 10**12, NOW, 10**13, 2**31, 2**53, 2**63, 2**64, 10**31, 10**32, 10**400])
        return str(rng.choice([1, 1, 1, -1]) * base + rng.choice([-1, 0, 0, 1]))
    if kind == 4:
        return rng.choice(["0.5", "-0.0", "1766400000000.0", "1.7664e12", "1e12", "1e308", "1e999", "-1e999",
                           "1e-400", "NaN", "Infinity", "-Infinity"])
    if kind == 5:
        return rng.choice(["true", "false", "null", "null"])
    if kind == 6:
        depth = rng.choice([1, 5, 100, 300, 3000])
        return "[" * depth + "]" * depth
    items = [hostile_value(rng, depth + 1) for _ in range(rng.randrange(4))]
    if kind == 7:
        return "[" + ", ".join(items) + "]"
    names = rng.sample(["status", "busy", CANARY, "statusUpdatedAt", ""], len(items))
    return "{" + ", ".join(f"{json.dumps(name)}: {item}" for name, item in zip(names, items)) + "}"


def hostile_records(seed, count, **identity):
    """The bytes of count session records of the process PID (identity: fields that differ from
    those of record()). All are valid but for `status` and `statusUpdatedAt`; now and then one of
    the two is left out or written twice, or the record is cut."""
    rng = random.Random(seed)
    for _ in range(count):
        fields = [(name, json.dumps(value))
                  for name, value in record(**identity, status=DROP, statusUpdatedAt=DROP).items()]
        status = json.dumps(rng.choice(list(WORDS))) if rng.random() < 0.3 else hostile_value(rng)
        since = str(NOW + rng.randrange(-10**10, 10**10)) if rng.random() < 0.3 else hostile_value(rng)
        extra = [("status", status)] * rng.choice([0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2])
        extra += [("statusUpdatedAt", since)] * rng.choice([0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2])
        for item in extra:
            fields.insert(rng.randrange(len(fields) + 1), item)
        raw = ("{" + ", ".join(f"{json.dumps(name)}: {value}" for name, value in fields) + "}").encode()
        yield raw[:rng.randrange(len(raw))] if rng.random() < 0.05 else raw


class Tables(unittest.TestCase):
    def test_claude_code(self):
        words = {"busy": "busy", "idle": "idle", "waiting": "waiting", "shell": "background"}
        for status, state in words.items():
            with self.subTest(status=status):
                self.assertEqual(agent_state.from_claude(status, NOW),
                                 agent_state.AgentState(state, "claude_session_file", NOW))

    def test_orca(self):
        for word, state in {"working": "busy", "done": "idle", "waiting": "waiting"}.items():
            with self.subTest(word=word):
                self.assertEqual(agent_state.from_orca(word), agent_state.AgentState(state, "orca_agent_list", None))

    def test_any_other_string_is_other(self):
        # Each table knows its own words only: Orca's are unknown in a record and the reverse.
        strings = ("", " ", "Busy", "busy ", "busy\n", "busy\0", "ｂｕｓｙ", "\ud800", "\x1b[31mbusy", "x" * 16384,
                   "background", "other", "null", "<b>busy</b>")
        for text in (*strings, "working", "done"):
            with self.subTest(claude=text[:12]):
                self.assertEqual(agent_state.from_claude(text, NOW).state, "other")
        for text in (*strings, "busy", "idle", "shell", "sleeping"):
            with self.subTest(orca=text[:12]):
                self.assertEqual(agent_state.from_orca(text).state, "other")

    def test_anything_but_a_string_is_no_state(self):
        for value in (None, True, False, 0, 1, 2.5, float("nan"), [], ["busy"], {}, {"busy": 1}, b"busy"):
            with self.subTest(value=value):
                self.assertIsNone(agent_state.from_claude(value, NOW))
                self.assertIsNone(agent_state.from_orca(value))

    def test_a_time_is_an_integer_of_thirteen_digits(self):
        for value in (10**12, NOW, 10**13 - 1):
            with self.subTest(value=value):
                self.assertEqual(agent_state.from_claude("busy", value).since_ms, value)
        for value in (None, True, False, 0, -1, -NOW, NOW // 1000, NOW * 1000, 10**12 - 1, 10**13, 10**31, float(NOW),
                      NOW + 0.5, float("inf"), float("nan"), str(NOW), [NOW], {"ms": NOW}):
            with self.subTest(value=value):
                # The state itself stays: only its time is missing.
                self.assertEqual(agent_state.from_claude("busy", value),
                                 agent_state.AgentState("busy", "claude_session_file", None))

    def test_a_state_cannot_be_changed(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            agent_state.from_claude("busy", NOW).state = "idle"


class TwoWords(unittest.TestCase):
    """agent_state.shown: Orca's word and the agent's own record for one agent."""

    LISTED = NOW - 30_000

    def shown(self, orca, status, since=None, listed=LISTED):
        """Which of the two is shown."""
        word, record = agent_state.from_orca(orca), agent_state.from_claude(status, since)
        result = agent_state.shown(word, record, listed, NOW)
        self.assertIn(result, (word, record))
        self.assertIsNotNone(result)
        return "orca" if result is word else "record"

    def test_the_newer_of_waiting_and_busy(self):
        cases = {
            "long before the list": (NOW - 600_000, "orca"),
            "just before the list": (self.LISTED - 1, "orca"),
            "at the same moment": (self.LISTED, "record"),
            "just after the list": (self.LISTED + 1, "record"),
            "now": (NOW, "record"),
            "still to come": (NOW + 1, "orca"),
            "no time": (None, "orca"),
            "no usable time": ("1766400000000", "orca"),
        }
        for case, (since, expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.shown("waiting", "busy", since), expected)

    def test_a_list_of_unknown_age_does_not_prevail(self):
        for since in (NOW - 600_000, NOW, NOW + 1, None):
            with self.subTest(since=since):
                self.assertEqual(self.shown("waiting", "busy", since, listed=None), "record")

    def test_every_other_pair_shows_the_record(self):
        words = ("working", "done", "waiting", "new word", None)
        pairs = [(orca, status) for orca in words for status in WORDS if (orca, status) != ("waiting", "busy")]
        self.assertIn(("waiting", "idle"), pairs)
        for orca, status in pairs + [("waiting", "a word of its own"), ("waiting", "")]:
            for since in (NOW - 600_000, NOW, NOW + 1, None):
                with self.subTest(orca=orca, status=status, since=since):
                    self.assertEqual(self.shown(orca, status, since), "record")


class Projection(unittest.TestCase):
    def test_no_state_is_null(self):
        self.assertIsNone(agent_state.project(None, NOW))

    def test_the_age_counts_to_the_time_handed_in(self):
        state = agent_state.from_claude("shell", NOW)
        for later, age in ((0, 0.0), (1, 0.0), (49, 0.0), (40_000, 40.0), (61_260, 61.3),
                           (90 * 86_400_000, 7_776_000.0)):
            with self.subTest(later=later):
                self.assertEqual(agent_state.project(state, NOW + later),
                                 {"state": "background", "source": "claude_session_file", "age_seconds": age})

    def test_a_time_to_come_or_no_time_has_no_age(self):
        for state, now in ((agent_state.from_claude("busy", NOW), NOW - 1),
                           (agent_state.from_claude("busy", NOW), NOW - 10**9),
                           (agent_state.from_claude("busy", 10**13 - 1), NOW), (agent_state.from_claude("busy"), NOW),
                           (agent_state.from_orca("working"), NOW)):
            with self.subTest(state=state, now=now):
                self.assertEqual(agent_state.project(state, now),
                                 {"state": "busy", "source": state.source, "age_seconds": None})


class Records(ClaudeFixture):
    """`status` and `statusUpdatedAt` of a Claude Code record, through the real parse."""

    def state(self, **options):
        return self.lookup(**options).state

    def test_a_verified_record_gives_the_state_and_its_time(self):
        for status, word in WORDS.items():
            with self.subTest(status=status):
                self.write(record(status=status, statusUpdatedAt=NOW))
                self.assertEqual(self.state(), agent_state.AgentState(word, "claude_session_file", NOW))
        self.write(record(status="compacting", statusUpdatedAt=NOW))
        self.assertEqual(self.state(), agent_state.AgentState("other", "claude_session_file", NOW))
        self.write(record(status="busy", statusUpdatedAt=str(NOW)))
        self.assertEqual(self.state(), agent_state.AgentState("busy", "claude_session_file", None))
        self.write(record(status="busy", statusUpdatedAt=DROP))  # updatedAt does not stand in for it
        self.assertEqual(self.state(), agent_state.AgentState("busy", "claude_session_file", None))

    def test_a_record_without_a_usable_status_is_verified_and_has_no_state(self):
        for status in (DROP, None, 5, True, ["busy"], {"busy": 1}):
            with self.subTest(status=status):
                self.write(record(status=status))
                result = self.lookup()
                self.assertEqual((result.status, result.session_id, result.state), ("verified", SID, None))

    def test_a_record_that_is_not_verified_gives_no_state(self):
        good = json.dumps(record(status="waiting")).encode()
        cases = {
            "agent_file_stale": record(status="waiting", procStart=str(START - 1)),
            "agent_file_unsupported": record(status="waiting", sessionId="not-a-uuid"),
            "pid_namespace_mismatch": record(status="waiting", pidDomain=f"linux:{MACHINE}:pid:[{NS + 1}]"),
        }
        for reason, data in cases.items():
            with self.subTest(reason=reason):
                self.write(data)
                result = self.lookup()
                self.assertEqual((result.status, result.reason, result.state), (None, reason, None))
        self.write(raw=good[:-5])
        self.assertEqual((self.lookup().reason, self.state()), ("agent_file_unreadable", None))
        self.write(raw=good)
        result = self.lookup(item=root(age=1.0))
        self.assertEqual((result.reason, result.state), ("agent_file_settling", None))
        self.assertEqual(self.state().state, "waiting")
        self.path().unlink()
        self.assertEqual((self.lookup().reason, self.state()), ("no_session_identity", None))

    def test_a_conflict_clears_the_state(self):
        for pid, session in ((PID, SID), (PID + 1, SID), (PID + 2, SID2)):
            self.write(record(pid=pid, sessionId=session, status="waiting"), pid=pid)
        with ae.AgentEvidence(("claude",), claude_config_dir=self.config, namespace=NS, machine=MACHINE) as evidence:
            found = evidence.observe([root(pid=PID + offset) for offset in range(3)], 1.0)
        for pid in (PID, PID + 1):
            self.assertEqual((found[pid, START].status, found[pid, START].reason, found[pid, START].state),
                             ("ambiguous", "identity_conflict", None))
        self.assertEqual((found[PID + 2, START].status, found[PID + 2, START].state.state), ("verified", "waiting"))

    def test_a_half_written_record_keeps_the_last_state_for_a_bounded_time(self):
        raw = self.write(record(status="busy", statusUpdatedAt=NOW))
        before = self.state(advance=0)
        self.write(raw=raw[: len(raw) // 2])
        self.now += 1
        since = self.now
        for later in (0, 1, ae.STAND_IN_SECONDS - 0.5):
            self.now = since + later
            self.assertEqual(self.state(advance=0), before)
        self.now = since + ae.STAND_IN_SECONDS
        self.assertIsNone(self.state(advance=0))
        self.write(record(status="idle", statusUpdatedAt=NOW + 5000))
        self.assertEqual(self.state(), agent_state.AgentState("idle", "claude_session_file", NOW + 5000))

    def test_hostile_records(self):
        """A status or a time of any type, length or content gives a word of the table or no state,
        never an exception, a log line or text, and never another identity."""
        seen = {"none": 0, "other": 0, "timed": 0, "untimed": 0, "refused": 0}
        for number, raw in enumerate(hostile_records(20261223, 1000)):
            self.write(raw=raw)
            result = self.lookup(self.adapter)  # asserts that nothing is logged
            self.assertNotIn(CANARY, repr(result) + repr(self.adapter._entries), number)
            if result.status is None or result.reason is not None:
                self.assertIn(result.reason, ("agent_file_unsupported", "agent_file_unreadable"), number)
                self.assertIsNone(result.state, number)
                seen["refused"] += 1
                continue
            self.assertEqual((result.session_id, result.claims, result.name), (SID, (SID,), None), number)
            try:
                data = json.loads(raw)
            except ValueError:  # cut: the last good parse stands in
                self.assertLessEqual({result.state and result.state.source}, {None, "claude_session_file"}, number)
                continue
            status, since = data.get("status"), data.get("statusUpdatedAt")
            if not isinstance(status, str):
                self.assertIsNone(result.state, number)
                seen["none"] += 1
                continue
            word = WORDS.get(status, "other")
            timed = isinstance(since, int) and not isinstance(since, bool) and len(str(since)) == 13 and since > 0
            self.assertEqual(result.state,
                             agent_state.AgentState(word, "claude_session_file", since if timed else None), number)
            seen["other"] += word == "other"
            seen["timed" if timed else "untimed"] += 1
        self.assertGreater(min(seen.values()), 50, seen)  # every outcome was really met


class Frames(DashboardFixture):
    """The key `agent_state` of the dashboard's session rows."""

    def setUp(self):
        super().setUp()
        self.wall = self.enterContext(mock.patch.object(ss, "wall_ms", return_value=NOW))

    def claude(self, pid=PID, age=60, **options):
        return entry(pid, start=start_for(age), agent="claude", terminal="pts/3", cpu=1.0, rss=1000, threads=2,
                     **options)

    def rows(self, sampler):
        return {row["root_pid"]: row for row in self.tick(sampler)["sessions"]}

    def test_a_claude_row_carries_its_state_and_age_at_every_sample(self):
        self.orca_absent()
        agent = self.claude()
        self.census.entries = [agent]
        sampler = self.sampler()
        self.record(PID, agent.start_ticks, status="busy", statusUpdatedAt=NOW - 720_000)
        self.assertEqual(self.rows(sampler)[PID]["agent_state"],
                         {"state": "busy", "source": "claude_session_file", "age_seconds": 720.0})
        self.wall.return_value += 2_040
        # The record was not written again; its state is two seconds older.
        self.assertEqual(self.rows(sampler)[PID]["agent_state"]["age_seconds"], 722.0)
        self.record(PID, agent.start_ticks, status="shell", statusUpdatedAt=NOW + 3_000)
        self.assertEqual(self.rows(sampler)[PID]["agent_state"],  # a time to come
                         {"state": "background", "source": "claude_session_file", "age_seconds": None})
        self.wall.return_value = NOW + 43_000
        self.assertEqual(self.rows(sampler)[PID]["agent_state"]["age_seconds"], 40.0)

    def test_rows_without_a_state_are_null(self):
        self.orca_absent()
        fields = {"status": "waiting", "statusUpdatedAt": NOW}
        states = {
            "no usable status": (self.claude(100), {**fields, "status": None}, "verified"),
            "no status": (self.claude(110), {}, "verified"),
            "no record": (self.claude(120), None, "unmapped"),
            "a record of an earlier process": (self.claude(130), {**fields, "procStart": "7"}, "unmapped"),
            "an unsupported record": (self.claude(140), {**fields, "pidDomain": "none"}, "unmapped"),
            "a conflict": (self.claude(150), {**fields, "sessionId": SID2}, "ambiguous"),
            "the other root of the conflict": (self.claude(160), {**fields, "sessionId": SID2}, "ambiguous"),
            "a family without a source": (entry(170, start=start_for(60), agent="gemini"), fields, "unmapped"),
            "Codex outside Orca": (entry(180, start=start_for(60), agent="codex"), fields, "unmapped"),
            "a custom rule": (entry(190, start=start_for(60), agent="unknown"), fields, "unmapped"),
        }
        for number, (agent, data, _) in enumerate(states.values()):
            if data is not None:
                self.record(agent.pid, agent.start_ticks, **{"sid": f"{number:08x}{SID[8:]}", **data})
        known = self.claude(200)
        self.record(200, known.start_ticks, **fields)
        self.census.entries = [agent for agent, _, _ in states.values()] + [known]
        rows = self.rows(self.sampler())
        self.assertEqual(rows[200]["agent_state"]["state"], "waiting")
        for case, (agent, _, status) in states.items():
            with self.subTest(case=case):
                self.assertEqual((rows[agent.pid]["mapping_status"], rows[agent.pid]["agent_state"]), (status, None))

    def test_a_verified_codex_thread_has_no_state(self):
        thread = ae.Evidence(ae.VERIFIED, SID2, ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1, None, (SID2,))
        self.orca_absent()
        agent = entry(100, start=start_for(60), agent="codex")
        self.census.entries = [agent]
        sampler = self.sampler(session_sources="codex", claude_config_dir=None, codex_home=self.base / "codex")
        with mock.patch.object(ae.AgentEvidence, "observe", return_value={(100, agent.start_ticks): thread}):
            row = self.rows(sampler)[100]
        self.assertEqual((row["id"], row["mapping_status"], row["agent_state"]), (f"codex:{SID2}", "verified", None))

    def test_a_row_shows_a_state_only_when_the_row_itself_is_verified(self):
        # Second guard: evidence that is not verified holds no state; one that did would show none.
        self.orca_absent()
        agent = self.claude()
        self.census.entries = [agent]
        state = agent_state.from_claude("waiting", NOW)
        for status, reason, expected in ((ae.AMBIGUOUS, "identity_conflict", "ambiguous"),
                                         (None, "agent_file_stale", "unmapped")):
            evidence = ae.Evidence(status, None, ae.CLAUDE_SESSION_FILE, reason, 0, None, (), state)
            with self.subTest(status=status), \
                    mock.patch.object(ae.AgentEvidence, "observe", return_value={(PID, agent.start_ticks): evidence}):
                row = self.rows(self.sampler())[PID]
                self.assertEqual((row["mapping_status"], row["agent_state"]), (expected, None))

    def test_a_state_that_began_during_the_sample_is_not_still_to_come(self):
        # The age counts to a clock read after the records, not to the start of the sample.
        self.orca_absent()
        agent = self.claude()
        self.census.entries = [agent]
        self.wall.side_effect = lambda: time.time_ns() // 10**6
        real = ae.AgentEvidence.observe

        def observe(evidence, *args, **options):
            time.sleep(0.02)
            self.record(PID, agent.start_ticks, status="waiting", statusUpdatedAt=time.time_ns() // 10**6)
            return real(evidence, *args, **options)

        with mock.patch.object(ae.AgentEvidence, "observe", observe):
            age = self.rows(self.sampler())[PID]["agent_state"]["age_seconds"]
        self.assertIsNotNone(age)
        self.assertLess(age, 10)

    def test_the_wall_clock(self):
        self.doCleanups()  # the real function
        self.assertLess(abs(ss.wall_ms() - time.time() * 1000), 5000)
        self.assertIs(type(ss.wall_ms()), int)

    @staticmethod
    def without_states(frame):
        """A frame without its times, its own cost, the states of its rows and the alerts, which follow them."""
        frame = deepcopy(frame)
        for name in ("timestamp_utc", "monitor", "alerts"):
            del frame[name]
        for name in ("session_sampling", "gpu_sampling"):
            del frame[name]["timestamp_utc"]
        for event in frame["events"]:
            del event["timestamp_utc"]
        for row in frame["sessions"]:
            del row["agent_state"]
        return frame

    def test_a_state_changes_nothing_else_in_a_frame(self):
        self.orca_absent()
        agent, gemini = self.claude(), entry(5000, start=start_for(40), agent="gemini", cpu=1.0, rss=300, threads=1)
        self.census.entries = [agent, gemini]
        statuses = [{}, *({"status": word, "statusUpdatedAt": NOW - 9000} for word in (*WORDS, "x" * 9000)),
                    {"status": 7, "statusUpdatedAt": "never"}]
        histories = []
        for fields in statuses:
            self.record(PID, agent.start_ticks, **fields)
            self.clock.return_value = 10
            sampler = self.sampler()
            frames = [self.tick(sampler) for _ in range(3)]
            self.assertEqual([frame["sessions"][0]["agent_state"] is None for frame in frames],
                             [not isinstance(fields.get("status"), str)] * 3)
            histories.append([self.without_states(frame) for frame in frames])
        for fields, history in zip(statuses, histories):
            with self.subTest(fields=str(fields)[:60]):
                self.assertEqual(history, histories[0])

    def test_hostile_records_in_frames(self):
        """No status and no time makes a frame fail, holds text of the record or changes a row."""
        self.orca_absent()
        agent = self.claude()
        self.census.entries = [agent]
        sampler = self.sampler()
        path = self.config / "sessions" / f"{PID}.json"
        self.record(PID, agent.start_ticks)
        expected = {key: value for key, value in self.rows(sampler)[PID].items() if key != "agent_state"}
        states = set()
        identity = {"procStart": str(agent.start_ticks), "pidDomain": f"linux:{MACHINE}:pid:[{agent.pid_namespace}]"}
        for number, raw in enumerate(hostile_records(20261224, 600, **identity), 1):
            path.write_bytes(raw)
            os.utime(path, ns=(number, number))  # a new signature for every write
            frame = self.tick(sampler)
            self.assertNotIn(CANARY, json.dumps(frame, allow_nan=False), number)
            row, = frame["sessions"]
            state = row.pop("agent_state")
            if row["mapping_status"] == "verified":
                self.assertEqual(row, expected, number)
            else:
                self.assertIsNone(state, number)
            if state is not None:
                self.assertEqual(set(state), {"state", "source", "age_seconds"}, number)
                self.assertEqual(state["source"], "claude_session_file", number)
                self.assertTrue(state["age_seconds"] is None or state["age_seconds"] >= 0, number)
                states.add(state["state"])
        self.assertEqual(states, set(agent_state.STATES))


class OrcaList(OrcaFixture):
    """The `state` of an entry of Orca's agent list, for the row of that entry."""

    def probe(self, **options):
        snapshot = session_monitor.probe_sessions(None, proc_root=self.proc, orca_cli=sys.executable, **options)
        snapshot.pop("timestamp_utc")
        return snapshot

    def states(self):
        states = {}
        snapshot = self.probe(states=states)
        self.assertNotIn(PRIVATE, repr(states))
        # The snapshot, which is what --session-sources orca prints and records, does not hold them.
        self.assertEqual(snapshot, self.probe())
        self.assertNotIn("agent_state", json.dumps(snapshot))
        return snapshot["sessions"][0]["mapping_status"], states

    def test_a_verified_row_has_orcas_state(self):
        for word, state in {"working": "busy", "done": "idle", "waiting": "waiting", "compacting": "other"}.items():
            with self.subTest(word=word):
                self.agents[0]["state"] = word
                self.assertEqual(self.states(), ("verified", {
                    "orca:main": agent_state.AgentState(state, "orca_agent_list", None)}))

    def test_no_state_from_orca(self):
        for state in (None, DROP):
            with self.subTest(state=state):
                self.agents[0].pop("state", None)
                if state is None:
                    self.agents[0]["state"] = None
                self.assertEqual(self.states(), ("verified", {}))
        self.agents.clear()  # the terminal alone: its row is terminal:HANDLE
        self.assertEqual(self.states(), ("verified", {}))

    def test_an_inactive_or_unverified_session_has_no_state(self):
        for word in ("sleeping", "disconnected", "closed", "offline"):
            with self.subTest(word=word):
                self.agents[0]["state"] = word
                self.assertEqual(self.states(), ("stale", {}))
        self.agents[0]["state"] = "working"
        for name, value, status in (("connected", False, "stale"), ("verdict", "sleeping", "stale"),
                                    ("executionHostId", "remote", "remote"), ("agentIdentity", "claude", "ambiguous"),
                                    ("handle", "term_other", "unmapped")):
            with self.subTest(name=name), mock.patch.dict(self.terminals[0], {name: value}):
                self.assertEqual(self.states(), (status, {}))
        self.metadata["agent"]["result"]["truncated"] = True
        self.assertEqual(self.states(), ("unavailable", {}))


class OrcaFrames(DashboardFixture):
    """Orca's state on the dashboard's Orca rows: real observations of a fixture /proc and list."""

    namespace, node, add_session = OrcaFixture.namespace, OrcaFixture.node, OrcaFixture.add_session

    def setUp(self):
        super().setUp()
        self.proc = self.base / "proc"
        self.namespace("self")
        boot = self.proc / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text("00000000-1111-2222-3333-444444444444")
        self.agents, self.terminals = [], []
        self.orca.side_effect = lambda previous, **options: self.real_sessions(
            previous, proc_root=self.proc, **options)
        self.wall = self.enterContext(mock.patch.object(ss, "wall_ms", return_value=NOW))

    def session(self, name, pid, *, agent="codex", state="working", start=start_for(60)):
        """An Orca session with its process, in Orca's list and in the dashboard's census."""
        self.add_session(name)
        self.agents[-1].update(agent=agent, state=state)
        self.terminals[-1]["agentIdentity"] = agent
        self.node(pid, name, start=start, comm=agent)
        item = entry(pid, start=start, agent=agent, terminal="pts/4", cpu=1.0, rss=1000, threads=2)
        self.census.entries.append(item)
        return item

    def bundle(self, **changes):
        def kept(kind, rows):
            return tuple(tuple((name, row.get(name)) for name in session_monitor._FIELDS[kind]) for row in rows)

        self.fetch.return_value = session_monitor.Metadata(
            kept("agent", self.agents), kept("terminal", self.terminals),
            **{"monotonic_ns": 1, "boot_ticks": 2**62, **changes})

    def rows(self, sampler):
        return {row["root_pid"] or row["id"]: row for row in self.tick(sampler)["sessions"]}

    def orca_state(self, state):
        return {"state": state, "source": "orca_agent_list", "age_seconds": None}

    def test_an_orca_row_has_orcas_state_without_an_age(self):
        words = {"working": "busy", "done": "idle", "waiting": "waiting", "thinking": "other"}
        for pid, word in enumerate(words, 50):
            self.session(word, pid, state=word, agent="gemini" if pid % 2 else "codex")
        self.session("silent", 60, state=None)
        self.session("asleep", 61, state="sleeping")
        self.bundle()
        rows = self.rows(self.sampler())
        for pid, (word, state) in enumerate(words.items(), 50):
            with self.subTest(word=word):
                self.assertEqual((rows[pid]["source"], rows[pid]["mapping_status"], rows[pid]["agent_state"]),
                                 ("orca", "verified", self.orca_state(state)))
        self.assertEqual((rows[60]["mapping_status"], rows[60]["agent_state"]), ("verified", None))
        self.assertEqual((rows["orca:asleep"]["mapping_status"], rows["orca:asleep"]["agent_state"]), ("stale", None))

    def test_a_row_that_the_dashboard_cannot_verify_has_no_state(self):
        self.session("one", 50)
        self.bundle(warnings=("agent metadata incomplete or outside local scope",))
        observation = self.tick(self.sampler("orca", claude_config_dir=None))
        self.assertEqual([(row["mapping_status"], row["agent_state"]) for row in observation["sessions"]],
                         [("unavailable", None)])
        # Second guard: also when the observation hands over a state for such a row.
        def handing_over(previous, *, states, **options):
            result = self.real_sessions(previous, proc_root=self.proc, states=states, **options)
            states.update({row["session_key"]: agent_state.from_orca("waiting") for row in result["sessions"]})
            return result

        self.orca.side_effect = handing_over
        observation = self.tick(self.sampler("orca", claude_config_dir=None))
        self.assertEqual([(row["mapping_status"], row["agent_state"]) for row in observation["sessions"]],
                         [("unavailable", None)])

    def test_the_orca_source_alone_has_orcas_state(self):
        self.session("one", 50, state="done")
        self.bundle()
        frame = self.tick(self.sampler("orca", claude_config_dir=None))
        self.assertEqual([row["agent_state"] for row in frame["sessions"]], [self.orca_state("idle")])

    def test_orcas_word_changes_nothing_else_in_a_frame(self):
        self.session("one", 50)
        histories = []
        for word in ("working", "done", "waiting", "anything " + CANARY, None):
            self.agents[0]["state"] = word
            self.bundle()
            self.clock.return_value = 10
            sampler = self.sampler()
            frames = [self.tick(sampler) for _ in range(5)]
            self.assertNotIn(CANARY, json.dumps(frames))
            self.assertEqual({frame["sessions"][0]["agent_state"] is None for frame in frames}, {word is None})
            histories.append([Frames.without_states(frame) for frame in frames])
        for history in histories:
            self.assertEqual(history, histories[0])

    # A claude process behind an Orca row.

    def test_a_claude_agent_inside_orca_has_the_state_of_its_own_record(self):
        item = self.session("one", 50, agent="claude", state="done")
        self.bundle()
        sampler = self.sampler()
        self.assertEqual(self.rows(sampler)[50]["agent_state"], self.orca_state("idle"))  # no record yet
        self.record(50, item.start_ticks, status="waiting", statusUpdatedAt=NOW - 15_000)
        row = self.rows(sampler)[50]
        self.assertEqual((row["id"], row["source"]), ("orca:one", "orca"))
        self.assertEqual(row["agent_state"], {"state": "waiting", "source": "claude_session_file", "age_seconds": 15.0})
        # At every sample, also at those that repeat Orca's last observation.
        observations = self.orca.call_count
        self.record(50, item.start_ticks, status="busy", statusUpdatedAt=NOW)
        self.wall.return_value = NOW + 1000
        self.assertEqual(self.rows(sampler)[50]["agent_state"],
                         {"state": "busy", "source": "claude_session_file", "age_seconds": 1.0})
        self.assertEqual(self.orca.call_count, observations)
        # A record without a usable status, of another process or gone: what Orca says.
        for fields in ({}, {"status": 5}, {"status": "waiting", "procStart": "7"}):
            with self.subTest(fields=fields):
                self.record(50, item.start_ticks, **fields)
                self.assertEqual(self.rows(sampler)[50]["agent_state"], self.orca_state("idle"))
        (self.config / "sessions" / "50.json").unlink()
        self.assertEqual(self.rows(sampler)[50]["agent_state"], self.orca_state("idle"))

    def test_orcas_waiting_hides_a_record_that_was_busy_before(self):
        """An agent that stands at a prompt while its record still says busy (agent_state.shown)."""
        self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", return_value=20_000))
        item = self.session("one", 50, agent="claude", state="waiting")
        self.bundle(boot_ticks=20_000 - 30 * 100)  # the list is 30 s old
        waiting = self.orca_state("waiting")
        sampler = self.sampler()  # its ticks stay below the 30 s after which it asks for another list

        def row(status, ago):
            self.record(50, item.start_ticks, status=status, statusUpdatedAt=None if ago is None else NOW - ago)
            result = self.rows(sampler)[50]
            self.assertEqual((result["id"], result["mapping_status"]), ("orca:one", "verified"))
            return result["agent_state"]

        for ago in (600_000, 30_001, None, -1):
            with self.subTest(ago=ago):
                self.assertEqual(row("busy", ago), waiting)
        for ago in (30_000, 29_999, 0):
            with self.subTest(ago=ago):
                self.assertEqual(row("busy", ago), {"state": "busy", "source": "claude_session_file",
                                                    "age_seconds": round(ago / 1000, 1)})
        for status, state in (("idle", "idle"), ("shell", "background"), ("waiting", "waiting"), ("new", "other")):
            with self.subTest(status=status):
                self.assertEqual(row(status, 600_000), {"state": state, "source": "claude_session_file",
                                                        "age_seconds": 600.0})
        self.assertEqual(row(None, 0), waiting)  # no usable record: Orca's word, as without the rule

    def test_alerts_on_two_prompts_that_the_record_does_not_show(self):
        """Orca's waiting over a record that says busy, the answer, the next prompt: one alert for each wait."""
        self.wall.side_effect = lambda: NOW + round(self.clock.return_value * 1000)
        ticks = lambda: 20_000 + round(self.clock.return_value * 100)  # noqa: E731
        self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", side_effect=ticks))
        item = self.session("one", 50, agent="claude")
        word = {0: "working", 100: "waiting", 160: "working", 164: "waiting", 230: "working"}  # Orca's, from then on

        def fetch(*args, **kwargs):  # a new list, about every 30 s
            self.agents[0]["state"] = [name for at, name in word.items() if at <= self.clock.return_value][-1]
            self.bundle(boot_ticks=ticks())
            return self.fetch.return_value

        self.fetch.side_effect = fetch
        self.clock.return_value = 0
        sampler, shown, events = self.sampler(), [], {}
        for now in range(2, 300, 2):
            # The record keeps `busy` at a prompt. An answer writes it again, with a newer time.
            since = max(at for at in (-600, 160, 230) if at <= now)
            self.record(50, item.start_ticks, status="busy", statusUpdatedAt=NOW + since * 1000)
            sampler.viewed()
            frame = self.tick(sampler, now)
            row, = frame["sessions"]
            state = row["agent_state"]["state"], row["agent_state"]["source"]
            if not shown or shown[-1][1:] != state:
                shown.append((now, *state))
            events.update((event["id"], (now, event["message"])) for event in frame["events"]
                          if event["kind"] == "alert" and event["id"] not in events)
        busy, waiting = ("busy", "claude_session_file"), ("waiting", "orca_agent_list")
        self.assertEqual([state for _, *state in shown], [[*busy], [*waiting], [*busy], [*waiting], [*busy]])
        _, first, answer, second, end = (at for at, *_ in shown)
        self.assertEqual((answer, end), (160, 230))  # the record's newer time counts at once
        words = "claude is waiting for you."
        # Orca's word has no time, so the 15 s count from the first sample that shows it.
        self.assertEqual(list(events.values()), [(first + 16, words), (160, f"Ended: {words}"),
                                                 (second + 16, words), (230, f"Ended: {words}")])
        self.assertLess(second + 16, 160 + 60)
        self.assertEqual([(alert["rule"], alert["scope_id"], alert["repeat"]) for alert in frame["alerts"]["recent"]],
                         [("waiting", "orca:one", True), ("waiting", "orca:one", False)])
        self.assertEqual(frame["alerts"]["active"], [])

    def test_a_later_list_hides_the_answer_to_an_earlier_prompt(self):
        # A prompt that was answered 10 s ago, and then a later list with the next prompt. The rows go
        # by the list that they were made from, also while a newer one is not observed yet.
        ticks = self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", return_value=20_000))
        item = self.session("one", 50, agent="claude", state="waiting")
        self.bundle(boot_ticks=20_000 - 30 * 100)
        self.record(50, item.start_ticks, status="busy", statusUpdatedAt=NOW - 10_000)
        sampler = self.sampler()
        busy = {"state": "busy", "source": "claude_session_file", "age_seconds": 10.0}
        self.assertEqual(self.rows(sampler)[50]["agent_state"], busy)
        ticks.return_value += 40 * 100
        self.wall.return_value += 40_000
        self.bundle(boot_ticks=ticks.return_value - 100)
        self.assertEqual(self.rows(sampler)[50]["agent_state"], {**busy, "age_seconds": 50.0})
        self.assertEqual(self.fetch.call_count, 1)
        self.clock.return_value += 40
        self.rows(sampler)  # asks for the new list
        # Its rows are those of the old one, so the next regular observation of Orca is the first to use it.
        self.assertEqual(self.rows(sampler)[50]["agent_state"], {**busy, "age_seconds": 50.0})
        self.assertEqual(self.fetch.call_count, 2)
        self.clock.return_value += 6
        self.assertEqual(self.rows(sampler)[50]["agent_state"], self.orca_state("waiting"))

    def test_orcas_waiting_is_the_word_for_one_row_only(self):
        # Found by mutation testing (review): two agents, both busy since before the list.
        for number, word in enumerate(("working", "waiting", "working")):
            item = self.session(f"s{number}", 50 + number, agent="claude", state=word)
            self.record(item.pid, item.start_ticks, sid=f"{number:08x}{SID[8:]}", status="busy",
                        statusUpdatedAt=NOW - 600_000)
        self.bundle()
        self.assertEqual({pid: row["agent_state"]["source"] for pid, row in self.rows(self.sampler()).items()},
                         {50: "claude_session_file", 51: "orca_agent_list", 52: "claude_session_file"})

    def test_orcas_other_words_never_hide_a_busy_record(self):
        for number, word in enumerate(("working", "done", "thinking", None)):
            item = self.session(f"s{number}", 50 + number, agent="claude", state=word)
            self.record(item.pid, item.start_ticks, sid=f"{number:08x}{SID[8:]}", status="busy",
                        statusUpdatedAt=NOW - 600_000)
        self.bundle()
        for row in self.rows(self.sampler()).values():
            with self.subTest(row=row["id"]):
                self.assertEqual(row["agent_state"], {"state": "busy", "source": "claude_session_file",
                                                      "age_seconds": 600.0})

    def test_the_record_is_looked_at_only_for_a_claude_root_with_the_claude_source_on(self):
        self.session("one", 50, agent="claude", state="done")
        self.session("two", 51, agent="codex", state="done")
        self.bundle()
        for pid in (50, 51):
            self.record(pid, start_for(60), status="waiting", statusUpdatedAt=NOW)
        for sources, expected in (("orca,claude,process-tree", ["waiting", "idle"]),
                                  ("orca,claude", ["waiting", "idle"]), ("orca,process-tree", ["idle", "idle"]),
                                  ("orca", ["idle", "idle"])):
            options = {} if "claude" in sources else {"claude_config_dir": None}
            fake = CountingOs()
            with self.subTest(sources=sources), mock.patch.object(ae, "os", fake):
                rows = self.rows(self.sampler(session_sources=sources, **options))
                self.assertEqual([rows[pid]["agent_state"]["state"] for pid in (50, 51)], expected)
                self.assertEqual([name for name in fake.names if ".json" in str(name[1])],
                                 [("stat", "50.json"), ("open", "50.json")] if "claude" in sources else [])

    def test_the_state_only_lookup_changes_no_other_field_of_a_frame(self):
        one = self.session("one", 50, agent="claude", state="done")
        self.session("two", 51, agent="claude", state="working")
        local = Frames.claude(self, 4242)
        self.census.entries += [local, entry(4243, 50, start=start_for(30), agent="codex", cpu=1.0)]
        self.bundle()
        self.record(50, one.start_ticks, status="waiting", statusUpdatedAt=NOW)
        self.record(4242, local.start_ticks, status="shell", statusUpdatedAt=NOW)  # the same session ID
        histories = {}
        for lookup in (True, False):
            with contextlib.ExitStack() as stack:
                if not lookup:
                    stack.enter_context(mock.patch.object(ae.AgentEvidence, "states", return_value={}))
                self.clock.return_value = 10
                sampler = self.sampler()
                histories[lookup] = [self.tick(sampler) for _ in range(5)]
        for name, states in ((True, ["waiting", "busy", "background"]), (False, ["idle", "busy", "background"])):
            for frame in histories[name]:
                self.assertEqual([row["agent_state"]["state"] for row in frame["sessions"]], states)
                self.assertEqual([row["mapping_status"] for row in frame["sessions"]], ["verified"] * 3)
        self.assertEqual(*([Frames.without_states(frame) for frame in history] for history in histories.values()))


class StateOnlyLookup(SourcesFixture):
    """The records of claude roots behind verified Orca rows (LocalSessions.orca_states)."""

    def claims(self, *entries):
        return ss.OrcaClaims("working", {(item.pid, item.start_ticks): f"orca:{item.pid}" for item in entries},
                             frozenset(), {}, 10000)

    def test_it_takes_no_part_in_a_conflict(self):
        ours, orcas, other = (entry(pid, start=start_for(60), agent="claude") for pid in (100, 200, 300))
        for item in (ours, orcas, other):
            self.record(item.pid, item.start_ticks, status="waiting")  # all of the same session ID
        result = self.observe(self.sources(), [ours, orcas, other], self.claims(orcas, other))
        row, = result.rows
        self.assertEqual((row.key, row.mapping_status, row.reasons, row.agent_state.state),
                         (f"claude:{SID}", "verified", (), "waiting"))
        self.assertEqual({key: state.state for key, state in result.orca_states.items()},
                         {"orca:200": "waiting", "orca:300": "waiting"})

    def test_an_orca_root_inside_a_local_tree(self):
        outer = entry(100, start=start_for(90), agent="gemini")
        inner = entry(200, 100, start=start_for(60), agent="claude")
        self.record(200, inner.start_ticks, status="idle")
        result = self.observe(self.sources(), [outer, inner], self.claims(inner))
        self.assertEqual(([row.pid for row in result.rows], result.overlaps), ([100], {"orca:200"}))
        self.assertEqual(result.orca_states["orca:200"].state, "idle")

    # Found by mutation testing (review): behaviours of the lookup that no test checked.

    def test_a_young_root_is_not_looked_up(self):
        young, old = (entry(pid, start=start_for(age), agent="claude") for pid, age in ((200, 2.9), (300, 3.0)))
        for item in (young, old):
            self.record(item.pid, item.start_ticks, status="idle")
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            states = self.observe(self.sources(), [young, old], self.claims(young, old)).orca_states
        self.assertEqual(set(states), {"orca:300"})
        self.assertNotIn("200.json", [name for _, name in fake.names])

    def test_no_session_name_is_kept_also_with_labels(self):
        ours, orcas = (entry(pid, start=start_for(60), agent="claude") for pid in (100, 200))
        for item in (ours, orcas):
            self.record(item.pid, item.start_ticks, sid=f"{item.pid:08x}{SID[8:]}", status="idle")
        sources = self.sources(labels=("name",))
        result = self.observe(sources, [ours, orcas], self.claims(orcas))
        self.assertTrue(result.rows[0].labels["name"])  # the label that was asked for, on the local row
        kept, = sources._evidence._claimed._entries.values()
        self.assertEqual((kept.outcome.state.state, kept.outcome.name, kept.good[1].name), ("idle", None, None))

    def test_the_second_reader_checks_what_the_first_one_checks(self):
        # Also what the first one could not learn: it accepts no record then, and neither may the second.
        for options in ({"namespace": NS, "machine": MACHINE}, {"namespace": NS, "machine": ""},
                        {"proc_root": str(self.base / "nowhere"), "machine": MACHINE}):
            with self.subTest(options=options), ae.ClaudeRecords(self.config, uid=12345, **options) as first:
                second = first.twin()
                for name in ("config_dir", "uid", "namespace", "machine"):
                    self.assertEqual(getattr(second, name), getattr(first, name), name)

    def test_only_verified_roots_of_a_working_orca(self):
        item = entry(200, start=start_for(60), agent="claude")
        self.record(200, item.start_ticks, status="idle")
        sources = self.sources()
        waiting = dataclasses.replace(self.claims(), waiting=frozenset({(200, item.start_ticks)}))
        for orca in (waiting, ss.WAITING, dataclasses.replace(self.claims(item), state="waiting"), None):
            self.assertEqual(self.observe(sources, [item], orca).orca_states, {})
        self.assertEqual(self.observe(sources, [item._replace(start_ticks=7)], self.claims(item)).orca_states, {})
        # A root that waits beside one that is verified: the state of the verified one alone.
        other = entry(300, start=start_for(60), agent="claude")
        self.record(300, other.start_ticks, status="busy")
        orca = dataclasses.replace(self.claims(other), waiting=waiting.waiting)
        states = self.observe(sources, [item, other], orca).orca_states
        self.assertEqual({key: state.state for key, state in states.items()}, {"orca:300": "busy"})
        self.assertEqual(self.observe(sources, [], self.claims(item)).orca_states, {})

    def test_the_age_of_orcas_list_is_taken_on_the_boot_clock(self):
        ticks = self.enterContext(mock.patch.object(session_monitor, "_boot_ticks", return_value=20_000))
        wall = self.enterContext(mock.patch.object(ss, "wall_ms", return_value=NOW))
        item = entry(200, start=start_for(60), agent="claude")
        waiting = agent_state.from_orca("waiting")
        claims = dataclasses.replace(self.claims(item), states={"orca:200": waiting}, listed_ticks=17_000)
        sources = self.sources()

        def shown(since, orca=claims):
            self.record(200, item.start_ticks, status="busy", statusUpdatedAt=since)
            return self.observe(sources, [item], orca).orca_states["orca:200"].source

        self.assertEqual((shown(NOW - 30_001), shown(NOW - 30_000)), ("orca_agent_list", "claude_session_file"))
        # The wall clock set back by an hour. What was written before is still to come and counts as
        # older; what is written after compares with the list's age as if nothing had happened.
        hour = 3_600_000
        wall.return_value = NOW - hour
        self.assertEqual(shown(NOW - 10_000), "orca_agent_list")
        self.assertEqual((shown(NOW - hour - 30_001), shown(NOW - hour - 29_999)),
                         ("orca_agent_list", "claude_session_file"))
        # An older list, and one whose age or word is not known.
        wall.return_value, ticks.return_value = NOW, 23_000
        self.assertEqual((shown(NOW - 60_001), shown(NOW - 60_000)), ("orca_agent_list", "claude_session_file"))
        for orca in (dataclasses.replace(claims, listed_ticks=None), dataclasses.replace(claims, states={}),
                     self.claims(item)):
            self.assertEqual(shown(NOW - 600_000, orca), "claude_session_file")

    def test_a_failing_lookup_costs_the_state_alone(self):
        ours, orcas = (entry(pid, start=start_for(60), agent="claude") for pid in (100, 200))
        self.record(100, ours.start_ticks, status="busy")
        with mock.patch.object(ae.AgentEvidence, "states", side_effect=RuntimeError(CANARY)):
            result = self.observe(self.sources(), [ours, orcas], self.claims(orcas))
        self.assertEqual((result.rows[0].key, result.reasons, result.states["claude"], result.orca_states),
                         (f"claude:{SID}", (), "working", {}))
        self.assertNotIn(CANARY, repr(result))

    def test_rows_are_the_same_with_and_without_it(self):
        """Random histories of agents, claims and records, and of the directory itself: every
        observation is the same with the lookup and without it, apart from the states it gives."""
        met = dict.fromkeys(("states", "ambiguous", "verified", "torn", "missing", "released"), 0)
        directory = self.config / "sessions"
        for case in range(150):
            rng = random.Random(case)
            items = [entry(100 * number, start=start_for(rng.choice([2, 30, 60, 90])),
                           agent=rng.choice(["claude", "claude", "claude", "codex"])) for number in range(1, 6)]
            items += [entry(item.pid + 1, item.pid, start=start_for(1.5), agent="claude") for item in items[:2]]
            on, off = self.sources(), self.sources()
            off._evidence.states = lambda roots, now: {}
            for step in range(8):
                if not directory.exists():
                    directory.mkdir(mode=0o700)
                elif rng.random() < 0.1:  # agents of another configuration, or a first start
                    directory.rename(self.base / f"old-{case}-{step}")
                    met["missing"] += 1
                for item in items if directory.exists() else ():
                    action = rng.random()
                    if action < 0.5:
                        path = self.record(item.pid, item.start_ticks,
                                           sid=rng.choice([SID, SID2, f"{item.pid:08x}{SID[8:]}"]),
                                           status=rng.choice([*WORDS, None]), statusUpdatedAt=NOW + step)
                        if action < 0.15:
                            path.write_bytes(path.read_bytes()[:-9])
                            met["torn"] += 1
                    elif action < 0.6:
                        (directory / f"{item.pid}.json").unlink(missing_ok=True)
                claims = rng.choice([None, self.claims(*rng.sample(items, rng.randrange(1, 6)))])
                self.now += rng.choice([2, 2, 2, 40])
                result, expected = (sources.observe(view(items), claims, self.now) for sources in (on, off))
                self.assertEqual(plain(dataclasses.replace(result, orca_states={})), plain(expected), (case, step))
                met["states"] += len(result.orca_states)
                met["released"] += claims is None and step > 0
                for status in {row.mapping_status for row in result.rows} & met.keys():
                    met[status] += 1
            if directory.exists():
                directory.rename(self.base / f"old-{case}")
        self.assertGreater(min(met.values()), 50, met)

    def test_an_unchanged_record_costs_one_stat(self):
        orcas = [entry(pid, start=start_for(60), agent="claude") for pid in (200, 300, 400)]
        for item in orcas:
            self.record(item.pid, item.start_ticks, status="busy")
        sources, claims = self.sources(), self.claims(*orcas)
        for _ in range(2):  # the read of a new record and the one that confirms it
            self.observe(sources, orcas, claims)
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            result = self.observe(sources, orcas, claims)
        self.assertEqual((len(result.orca_states), dict(fake.calls)), (3, {"stat": 3}))
        # Forgotten with the claim, and closed with the sources.
        self.observe(sources, orcas[:1], claims)
        self.assertEqual(set(sources._evidence._claimed._entries), {(200, orcas[0].start_ticks)})
        self.observe(sources, orcas, None)
        self.assertEqual(sources._evidence._claimed._entries, {})
        self.assertIsNotNone(sources._evidence._claimed._fd)
        sources.close()
        self.assertIsNone(sources._evidence._claimed._fd)


class Changed(SourcesFixture):
    """SessionSources.changed(): whether a record that the last observation read has changed."""

    def setUp(self):
        super().setUp()
        self.ours, self.orcas = (entry(pid, start=start_for(60), agent="claude") for pid in (100, 200))
        self.items = [self.ours, self.orcas, entry(300, start=start_for(60), agent="claude")]  # 300: no record
        self.claims = ss.OrcaClaims("working", {(200, self.orcas.start_ticks): "orca:200"}, frozenset(), {}, 10000)
        self.stamp = 10**18
        self.write(100)
        self.write(200)

    def write(self, pid, status="busy", **fields):
        path = self.record(pid, start_for(60), sid=f"{pid:08x}{SID[8:]}", status=status, statusUpdatedAt=NOW, **fields)
        self.stamp += 1
        os.utime(path, ns=(self.stamp, self.stamp))
        return path

    def look(self, sources):
        result = self.observe(sources, self.items, self.claims)
        return result.rows[0].agent_state, result.orca_states.get("orca:200")

    def asked(self, sources, expected, **hooks):
        """changed() gives expected, by stat calls alone, and changes nothing that is kept."""
        readers = (sources._evidence.adapters["claude"], sources._evidence._claimed)
        kept = [(deepcopy(reader._entries), reader._fd, reader._checked) for reader in readers if reader]
        fake = CountingOs(**hooks)
        with mock.patch.object(ae, "os", fake), self.assertNoLogs(level="DEBUG"):
            self.assertIs(sources.changed(), expected)
        self.assertLessEqual(set(fake.calls), {"stat"})
        self.assertEqual([(reader._entries, reader._fd, reader._checked) for reader in readers if reader], kept)
        return [name for _, name in fake.names]

    def test_nothing_known(self):
        for sources in (self.sources(), self.sources(("process-tree",)), self.sources(("codex",))):
            with self.subTest(sources=sources.sources):
                self.assertIs(sources.changed(), False)
                if "claude" not in sources.sources:
                    self.observe(sources, self.items, self.claims)
                    self.assertIs(sources.changed(), False)
        sources = self.sources()
        self.look(sources)
        self.write(100, "idle")
        self.assertIs(sources.changed(), True)
        sources.close()
        self.assertIs(sources.changed(), False)

    def test_one_stat_for_each_known_record(self):
        sources = self.sources()
        self.look(sources)
        self.assertEqual(self.asked(sources, False), ["100.json", "200.json"])
        self.look(sources)
        self.assertEqual(self.asked(sources, False), ["100.json", "200.json"])
        # Only the records of the last observation: a claim that ended, an agent that is gone.
        self.claims = None
        self.items = self.items[1:]
        self.observe(sources, self.items, None)
        self.assertEqual(self.asked(sources, False), ["200.json"])
        self.observe(sources, [], None)
        self.assertEqual(self.asked(sources, False), [])

    def test_nothing_is_known_after_an_observation_without_a_census(self):
        sources = self.sources()
        self.look(sources)
        self.now += 2
        self.assertFalse(sources.observe(None, self.claims, self.now).available)
        self.write(100, "idle")
        self.write(200, "idle")
        self.assertEqual(self.asked(sources, False), [])

    def test_a_link_in_place_of_a_record_is_not_followed(self):
        sources = self.sources()
        self.look(sources)
        path = self.config / "sessions" / "200.json"
        path.unlink()
        path.symlink_to(path.name)  # followed, it would be an error and so count as unchanged
        self.asked(sources, True)

    def test_a_changed_record_is_noticed_and_read_by_the_next_observation_only(self):
        for pid, index in ((100, 0), (200, 1)):  # a local row's record, and one behind an Orca row
            with self.subTest(pid=pid):
                sources, unasked = self.sources(), self.sources()
                for item in (sources, unasked):
                    self.look(item)
                    self.look(item)
                self.write(pid, "idle")
                self.asked(sources, True)
                self.asked(sources, True)  # it stays so until an observation
                counts = []
                for item in (sources, unasked):
                    fake = CountingOs()
                    with mock.patch.object(ae, "os", fake):
                        states = self.look(item)
                    self.assertEqual(states[index], agent_state.AgentState("idle", "claude_session_file", NOW))
                    counts.append(fake.calls)
                self.assertEqual(counts[0], counts[1])
                self.assertEqual(counts[0]["read"], 1)
                self.asked(sources, False)
                self.write(pid)

    def test_a_record_gone_or_replaced_by_something_else(self):
        def gone(path):
            path.unlink()

        def link(path):
            path.unlink()
            path.symlink_to("/etc/hostname")

        def pipe(path):
            path.unlink()
            os.mkfifo(path, 0o600)

        def directory(path):
            path.unlink()
            path.mkdir()

        for change in (gone, link, pipe, directory):
            with self.subTest(change=change.__name__):
                sources = self.sources()
                self.look(sources)
                path = self.config / "sessions" / "100.json"
                change(path)
                self.asked(sources, True)
                self.assertIsNone(self.look(sources)[0])
                self.asked(sources, False)  # said once: there is no record any more
                if change is directory:
                    path.rmdir()
                else:
                    path.unlink(missing_ok=True)
                self.write(100)

    def test_a_record_that_cannot_be_looked_at_counts_as_unchanged(self):
        sources = self.sources()
        self.look(sources)
        self.write(200, "idle")

        def refuse(name, **options):
            if name == "100.json":
                raise OSError(errno.EACCES, "private detail")

        self.asked(sources, True, hooks={"stat": refuse})  # the other record still counts
        self.look(sources)
        for code in (errno.EACCES, errno.EIO, errno.ENOTDIR, errno.ESTALE, errno.ENOMEM):
            with self.subTest(code=code):
                def fail(*args, code=code, **options):
                    raise OSError(code, "private detail")

                self.assertEqual(len(self.asked(sources, False, hooks={"stat": fail})), 2)

    def test_without_the_directory_nothing_is_looked_at(self):
        # The directory became unsafe: its descriptor is closed while the records are still kept.
        # A name without a directory would be looked up in the working directory.
        sources = self.sources()
        self.look(sources)
        (self.config / "sessions").chmod(0o777)
        self.now += ae.DIRECTORY_RECHECK_SECONDS
        self.look(sources)
        self.assertTrue(sources._evidence.adapters["claude"]._entries)
        self.assertEqual(self.asked(sources, False), [])


if __name__ == "__main__":
    unittest.main()
