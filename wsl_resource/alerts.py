"""Alerts: what begins and what ends with each finished frame of the dashboard.

Pure: no clock, no I/O and no thread. The caller hands in the frame, the changes it found against the
frame before, the job records behind the frame, and the time; it publishes the block, raises the
events and keeps the wait that Update asks for. An Engine belongs to one caller thread.

Rules. A condition rule begins when its condition has held for the rule's seconds, and ends at the
first reading that says otherwise. An event rule ends as it begins.

waiting         an agent reports `waiting`. The seconds count from the state's own time, or from the
                first call that saw it when the state has none. It stays one alert for as long as the
                row says `waiting`, whatever reports it, unless the state's own time shows that the
                agent was answered and waits again: that is another wait, with an alert of its own.
finished        an agent that was `busy` for the seconds is `idle` or `background`. The engine must
                have seen the `busy`, from the same source and the same process as the state after it.
job             a controlled job has a status that is an error, and that is news: the engine saw the job
                in another status before, or the job was created after the last listing that succeeded.
                An old record that moves into the frame's list of jobs is no news. A kill for memory
                that the caller found in a running job is one too.
memory, swap, gpu-memory, session-memory
                a number at or above the limit at every reading for the seconds. It ends below 95% of
                the limit, so that a value near the limit is one alert and not many.

Missing is not false: a reading that is not there neither begins nor ends anything, for up to
MISSING_SECONDS. A row that its working source no longer lists is gone, and what was kept of it goes.

An agent is one process, whatever key its row has: inside Orca it is Orca's row, and a local one while
Orca has no usable list. What was kept of a row goes on under the new key, see _rename.

Rows carry what other programs wrote. Every value is checked for its shape before use, and one that
does not fit counts as missing. A sentence is made of the fixed words here, the agent's family, the
first eight characters of a session ID and the terminal; no other text can get into one. Whatever is
kept has a limit: MAX_ROWS rows are read, MAX_TRACKED followed, MAX_ENDS and MAX_JOBS remembered.
"""

from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
import math
from operator import itemgetter
import re
from typing import NamedTuple

from .agent_state import BACKGROUND, BUSY, CLAUDE_SESSION_FILE, IDLE, ORCA_AGENT_LIST, STATES, WAITING as WAITS

WAITING = "waiting"
FINISHED = "finished"
JOB = "job"
MEMORY = "memory"
SWAP = "swap"
SESSION_MEMORY = "session-memory"
GPU_MEMORY = "gpu-memory"
RULES = (WAITING, FINISHED, JOB, MEMORY, SWAP, SESSION_MEMORY, GPU_MEMORY)
_KEPT_FOR = {WAITING: (WAITING, FINISHED), SESSION_MEMORY: (SESSION_MEMORY,)}  # of a session row, by its key

REPEAT_SECONDS = 60.0  # an alert this soon after the last end of the same one is a repeat
MISSING_SECONDS = 60.0  # without a reading for this long an alert ends
NUMBER_SECONDS = 60  # how long a number has to stay at its limit, unless the rule says otherwise
MAX_LISTED = 64  # alerts in each list of the block
MAX_ROWS = 256  # session rows read per frame; a frame has at most 64 of Orca and 64 local ones
MAX_TRACKED = 1024  # more than one frame can have: two for each row, the devices and the host
MAX_ENDS = 1024
MAX_JOBS = 1024  # jobs whose last status is remembered; one that is forgotten counts as old
_END_PERCENT = 95  # of its limit: below that a number rule ends
_CLOCK_SLACK = 60.0  # a job created later than this after the frame's time has no usable time
_SAME_WAIT = 1.0  # seconds by which the own time of one and the same wait may seem to move forward
_AGE_SLACK = 0.2  # ages are rounded to 0.1 s; a pending time allows for it, so that it is never early


class Rule(NamedTuple):
    """A rule that is on. limit is in unit ("percent" or "bytes"); seconds is how long its condition,
    or the work before it, has to last. None where the rule has no such thing."""

    rule: str
    limit: float | None = None
    unit: str | None = None
    seconds: float | None = None


DEFAULTS = (Rule(WAITING, seconds=15), Rule(FINISHED, seconds=60), Rule(JOB),
            Rule(MEMORY, 90, "percent", NUMBER_SECONDS))

_AGENTS = ("codex", "claude", "gemini", "opencode", "agy")
_KEY = re.compile(r"(?!unmapped:)[a-z]{1,16}:[A-Za-z0-9_][A-Za-z0-9_.:-]{0,199}")  # unmapped: is ephemeral
_SESSION = re.compile(r"(?:orca|claude|codex):([0-9a-f]{8})(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TERMINAL = re.compile(r"pts/[0-9]{1,7}")
_DEVICE = re.compile(r"[0-9a-f]{64}")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"[0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_SENTENCES = {
    MEMORY: "The machine is short of memory.",
    SWAP: "The machine is short of swap.",
    GPU_MEMORY: "A GPU is short of memory.",
    WAITING: "{} is waiting for you.",
    FINISHED: "{} has finished its turn.",
    SESSION_MEMORY: "{} has reached the memory limit set for alerts.",
}
# By the job's status. A kill for memory is counted before the job has its final status.
_JOBS = {
    "failed": "A controlled job failed.",
    "timeout": "A controlled job timed out.",
    "oom": "A controlled job was stopped for memory.",
    "launch_failed": "A controlled job could not be started.",
    "inconsistent": "The record of a controlled job contradicts itself.",
}
_UNREAD = "unverified"  # the status of a job whose record could not be checked
_SEVERITY = {JOB: "error", FINISHED: "info"}
_SILENT = ("waiting", "absent", "failing")  # states of a session source that cannot say a row is gone


def severity(alert):
    """The severity of the event for an alert that begins."""
    return _SEVERITY.get(alert["rule"], "warning")


def chosen(settings):
    """The rules in effect: the defaults with settings over them, pairs of a rule's name and a Rule, or
    None for off. The last one for a name wins."""
    rules = {rule.rule: rule for rule in DEFAULTS} | dict(settings)
    return tuple(rules[name] for name in RULES if rules.get(name) is not None)


def describe(rules):
    """The rules that are on, for the start-up output."""
    def words(rule):
        text = rule.rule
        if rule.limit is not None:
            text += f" {rule.limit}%" if rule.unit == "percent" else f" {rule.limit // 2**20} MiB"
        return text if rule.seconds is None else f"{text} {'for ' if rule.limit is not None else ''}{rule.seconds} s"

    return "off" if rules is None else ", ".join(map(words, rules)) or "no rule is on"


def block(run, rules):
    """The frame's `alerts` before the first call. rules None: alerts are off."""
    return {"status": "off" if rules is None else "on", "run": run,
            "rules": [rule._asdict() for rule in rules or ()], "active": [], "recent": []}


class Update(NamedTuple):
    """block: the frame's `alerts`. began: the alerts that began since the last call that returned, so
    in this one or in one before it that raised; one of an event rule has its end already, and so has
    one that is over before it could be told. ended: those that were told and ended since. due: the
    earliest time at which a pending alert can begin, always later than this call, or None."""

    block: dict
    began: list
    ended: list
    due: float | None


@dataclass(slots=True)
class _Tracked:
    """What is kept of a value at or above its limit, or of a row whose agent is busy or waits."""

    origin: str  # who would say that it is gone: "host", "gpu" or a session source
    call: int = 0  # the last call whose frame had it
    seen: float = 0.0  # the last call with a reading
    since: float | None = None  # number rules: the first reading at the limit; agents: the first `waiting`
    own: tuple | None = None  # when the wait began by the agent's own time, see _another_wait
    busy: float | None = None  # when the busy stretch began
    source: str | None = None  # of the agent's state
    root: int | None = None  # the agent's process
    agent: str | None = None  # its family


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value, limit):
    return value[:limit] if isinstance(value, list) else ()


def _uint(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def _match(pattern, value):
    return pattern.fullmatch(value) if isinstance(value, str) else None


def _time(value):
    """Seconds since 1970 of a UTC time as the records and the frames write it, or None."""
    try:
        return datetime.fromisoformat(value).timestamp() if _match(_TIME, value) else None
    except ValueError:  # Such as a month 13.
        return None


def _percent(used, total):
    return None if used is None or not total or not 0 <= used <= total else 100 * used / total


def _in_use(host, total, free):
    """Percent of a host's memory or swap that is not free, or None."""
    total, free = _uint(host.get(total)), _uint(host.get(free))
    return None if None in (total, free) else _percent(total - free, total)


def _reported(row):
    """(state, source, age) of a row's agent_state, or None. age is None when it has no usable one."""
    value = _mapping(row.get("agent_state"))
    state, source, age = value.get("state"), value.get("source"), value.get("age_seconds")
    if state not in STATES or source not in (CLAUDE_SESSION_FILE, ORCA_AGENT_LIST):
        return None
    return state, source, age if type(age) in (int, float) and 0 <= age < 2**40 else None


def _process(row):
    """(PID, family) of a row's agent, each None when the row does not say."""
    agent = row.get("agent")
    return _uint(row.get("root_pid")) or None, agent if isinstance(agent, str) and agent in _AGENTS else None


def _origin(row):
    source = row.get("source")
    if source == "agent_file":
        return "codex" if row.get("evidence") == "codex_rollout_descriptor" else "claude"
    return source if source in ("orca", "process_tree") else ""


def _who(row, key):
    """The agent of a row in fixed words. What does not have the expected shape is left out."""
    agent = row.get("agent")
    words = [agent if agent in _AGENTS else "An agent"]
    if session := _SESSION.fullmatch(key):
        words.append(session[1])
    if terminal := _match(_TERMINAL, row.get("terminal")):
        words.append(f"({terminal[0]})")
    return " ".join(words)


class Engine:
    """Keeps the alerts of one run. run: a string that is new for every start of the server."""

    def __init__(self, rules, run):
        self._rules = {rule.rule: rule for rule in rules}
        self._block = block(run, rules)
        self._id = self._call = 0
        self._active = {}  # (rule, key): alert, in the order they began
        self._recent = deque(maxlen=MAX_LISTED)
        self._ends = {}  # (rule, key): time of its last end, oldest first
        self._tracked = {}  # (rule, key); an agent's state is under WAITING, for both of its rules
        self._jobs_seen = {}  # job ID: its last status if that is an error, _UNREAD, or "", oldest first
        self._listed = None  # the time of the last job listing
        self._now = self._stamp = self._wall = self._due = None
        self._began, self._ended, self._renamed = [], [], False

    def update(self, frame, changes, now, stamp, listing=None):
        """Judge one finished frame. changes: (scope ID, kind, text, severity) of each change since the
        frame before. now: seconds on a clock that never goes back, read when the frame's ages were.
        stamp: the frame's UTC time, for the alerts that begin or end. listing: the job records behind
        the frame's jobs, with their job_id and created_at, or None when they could not be listed."""
        frame = _mapping(frame)
        self._call += 1
        self._now, self._stamp, self._wall, self._due = now, stamp, _time(stamp), None
        # Empty, unless the call before raised: what it began and ended is told by this one.
        del self._began[:-MAX_LISTED], self._ended[:-MAX_LISTED]
        while self._ends and now - next(iter(self._ends.values())) > REPEAT_SECONDS:
            del self._ends[next(iter(self._ends))]
        host = _mapping(frame.get("host"))
        self._number(MEMORY, None, "host", _in_use(host, "memory_total_bytes", "memory_available_bytes"))
        self._number(SWAP, None, "host", _in_use(host, "swap_total_bytes", "swap_free_bytes"))
        for device in _items(_mapping(host.get("gpu")).get("devices"), 16) if GPU_MEMORY in self._rules else ():
            device = _mapping(device)
            if key := _match(_DEVICE, device.get("device_key")):  # without one, two samples cannot be compared
                used, total = _uint(device.get("memory_used_bytes")), _uint(device.get("memory_total_bytes"))
                self._number(GPU_MEMORY, key[0], "gpu", _percent(used, total))
        self._sessions(frame)
        self._jobs(frame, changes, listing)
        self._sweep(frame)
        if self._began or self._ended or self._renamed:
            # Alerts are never changed, only replaced: a frame that was published keeps its own.
            self._block = {**self._block, "active": list(self._active.values())[-MAX_LISTED:],
                           "recent": list(self._recent)}
        began, ended = self._began, self._ended
        self._began, self._ended, self._renamed = [], [], False
        return Update(self._block, began, ended, self._due)

    def _sessions(self, frame):
        states, memory = WAITING in self._rules or FINISHED in self._rules, SESSION_MEMORY in self._rules
        if not (states or memory):
            return
        listed, rows = [_mapping(row) for row in _items(frame.get("sessions"), MAX_ROWS)], {}
        for row in listed:
            if _match(_KEY, row.get("id")):
                rows.setdefault(row["id"], row)
        self._follow(listed, rows)
        for key, row in rows.items():
            if states:
                self._agent(row, key)
            if memory:
                self._number(SESSION_MEMORY, key, _origin(row),
                             _uint(_mapping(row.get("metrics")).get("memory_bytes")), row)

    def _follow(self, listed, rows):
        """Find the agents whose row has a new key in this frame. It takes one process on both sides: the
        only row that is gone and had it, and the only row of the frame that has it."""
        kept = {key for name, key in self._tracked if name in _KEPT_FOR}
        if kept <= rows.keys():
            return
        gone = {}  # PID: {key: family} of the kept rows that this frame does not have
        for (name, key), value in self._tracked.items():
            if name in _KEPT_FOR and key not in rows and value.root is not None:
                gone.setdefault(value.root, {})[key] = value.agent
        count = Counter(_process(row)[0] for row in listed)
        for key, row in rows.items():
            root, agent = _process(row)
            if key not in kept and count[root] == 1 and len(gone.get(root, ())) == 1:
                (old, family), = gone[root].items()
                if agent is None or family is None or agent == family:
                    self._rename(old, key, root, _origin(row))

    def _rename(self, old, key, root, origin):
        """Go on under a new key with what was kept of a row: the turn, the wait, the active alert and the
        time of the last end, by which the next alert is a repeat."""
        for name, rules in _KEPT_FOR.items():
            value = self._tracked.get((name, old))
            if value is None or value.root != root:
                continue
            del self._tracked[name, old]
            value.origin = origin
            self._tracked[name, key] = value
            if alert := self._active.get((name, old)):
                alert = {**alert, "scope_id": key}
                self._active = {(name, key) if at == (name, old) else at: alert if at == (name, old) else other
                                for at, other in self._active.items()}  # in the order they began
                self._untold(alert)
                self._renamed = True
            for rule in rules:
                if (rule, old) in self._ends:
                    self._ends[rule, key] = max(self._ends.pop((rule, old)), self._ends.get((rule, key), -math.inf))
        self._ends = dict(sorted(self._ends.items(), key=itemgetter(1)))  # oldest first

    def _agent(self, row, key):
        at, now = (WAITING, key), self._now
        kept = self._tracked.get(at)
        if kept is not None:
            kept.call = self._call
        reported = _reported(row)
        if reported is None:
            return
        state, source, age = reported
        root, agent = _process(row)
        began = now if age is None else now - age
        if kept is not None:
            kept.seen = now
            if source != kept.source or None not in (root, kept.root) and root != kept.root:
                kept.busy = None  # Another source, or another process: its state does not follow from this one.
        if state in (IDLE, BACKGROUND) and kept is not None and kept.busy is not None:
            rule = self._rules.get(FINISHED)
            if rule is not None and round(began - kept.busy, 3) >= rule.seconds:
                self._begin(rule, key, "session", _SENTENCES[FINISHED].format(_who(row, key)), once=True)
        if state not in (BUSY, WAITS):
            return self._drop(at)
        if kept is None:
            kept = self._tracked[at] = _Tracked(_origin(row), self._call, now)
        kept.source, kept.root, kept.agent = source, root or kept.root, agent or kept.agent
        if state == BUSY:
            self._end(at)
            kept.since = kept.own = None
            if age is not None or kept.busy is None:
                kept.busy = began
            return
        kept.busy = None
        if age is not None and self._another_wait(kept, age):
            self._end(at)
            kept.since = None
        if kept.since is None:
            kept.since = now
        rule = self._rules.get(WAITING)
        if rule is None or at in self._active:
            return
        if age is None:
            due = kept.since + rule.seconds
            held = now >= due
        else:
            due = now + rule.seconds - age + _AGE_SLACK
            held = age >= rule.seconds
        if held:
            self._begin(rule, key, "session", _SENTENCES[WAITING].format(_who(row, key)))
        else:
            self._pend(due)

    def _another_wait(self, kept, age):
        """Whether a wait that began `age` seconds ago is a later one than the wait that is kept.

        Its begin is taken on both clocks and has to move forward on both. By the frame's time alone a
        sample that took long would look like a new wait, or the quick one after it; by the caller's
        clock alone, a wall clock that was set back."""
        own = self._now - age, (self._now if self._wall is None else self._wall) - age
        if kept.own is not None:
            if all(round(new - old, 3) > _SAME_WAIT for new, old in zip(own, kept.own)):
                kept.own = own
                return True
            own = tuple(map(max, own, kept.own))  # a time that moved back is no begin of its own
        kept.own = own
        return False

    def _number(self, name, key, origin, value, row=None):
        """One reading of a number rule; None when it is missing."""
        rule, at, now = self._rules.get(name), (name, key), self._now
        if rule is None:
            return
        kept = self._tracked.get(at)
        if kept is not None:
            kept.call = self._call
        if value is None:
            return
        if kept is None and value >= rule.limit:
            kept = self._tracked[at] = _Tracked(origin, self._call, now, now)
        if kept is not None and row is not None:
            root, agent = _process(row)
            kept.root, kept.agent = root or kept.root, agent or kept.agent
        if kept is not None and at in self._active:
            kept.seen = now
            if value * 100 < rule.limit * _END_PERCENT:
                self._drop(at)
        elif value < rule.limit:
            self._drop(at)
        else:
            kept.seen = now
            due = kept.since + rule.seconds
            if now < due:
                return self._pend(due)
            words = _SENTENCES[name] if row is None else _SENTENCES[name].format(_who(row, key))
            self._begin(rule, key, "host" if row is None else "session", words,
                        round(value, 1) if rule.unit == "percent" else value)

    def _jobs(self, frame, changes, listing):
        rule = self._rules.get(JOB)
        if rule is None or listing is None:
            return
        killed = {scope for scope, kind, _, severity in changes if kind == "oom_kills" and severity == "error"}
        met = set()
        for row in map(_mapping, _items(frame.get("jobs"), MAX_ROWS)):
            key, status = row.get("id"), row.get("status")
            if not _match(_JOB_ID, key) or key in met:
                continue
            met.add(key)
            error = status if isinstance(status, str) and status in _JOBS else ""
            last = self._jobs_seen.get(key)
            if last is None:
                last = "" if self._fresh(key, listing) else _UNREAD
            # One alert for a job, whatever changed in this frame. The shared slice has no row: its
            # jobs have the same kill.
            if key in killed:  # counted between two readings of the running job
                self._begin(rule, key, "job", _JOBS["oom"], once=True)
            elif error and last not in (error, _UNREAD):  # also when a failed listing hid the change
                self._begin(rule, key, "job", _JOBS[error], once=True)
            # A record that could not be checked says nothing about its job: what was known stays.
            unread = status == _UNREAD and row.get("record_consistent") is None
            self._jobs_seen.pop(key, None)
            self._jobs_seen[key] = last if unread else error
        while len(self._jobs_seen) > MAX_JOBS:
            del self._jobs_seen[next(iter(self._jobs_seen))]
        self._listed = self._wall

    def _fresh(self, key, listing):
        """Whether a job was created after the last listing. Without a usable time it is old."""
        if self._listed is None or self._wall is None:
            return False
        created = next((_time(record.get("created_at")) for record in map(_mapping, listing)
                        if record.get("job_id") == key), None)
        return created is not None and self._listed < created <= self._wall + _CLOCK_SLACK

    def _sweep(self, frame):
        """Drop what is gone or has had no reading for too long, and end its alert."""
        sources = _mapping(_mapping(frame.get("session_discovery")).get("sources"))
        silent = {"host", "gpu"}
        silent.update(name for name in ("orca", "claude", "codex", "process_tree")
                      if _mapping(sources.get(name)).get("state") in _SILENT)
        excess = len(self._tracked) - MAX_TRACKED
        for at, kept in list(self._tracked.items()):
            absent = kept.call != self._call
            if absent and (kept.origin not in silent or excess > 0) or self._now - kept.seen >= MISSING_SECONDS:
                self._drop(at)
                excess -= 1

    def _pend(self, due):
        self._due = due if self._due is None else min(self._due, due)

    def _drop(self, at):
        self._end(at)  # first: a failure between the two must not leave an alert without what was kept of it
        self._tracked.pop(at, None)

    def _begin(self, rule, key, scope, message, value=None, *, once=False):
        at, last = (rule.rule, key), self._ends.get((rule.rule, key))
        self._id += 1
        alert = {
            "id": self._id, "rule": rule.rule, "scope": scope, "scope_id": None if scope == "host" else key,
            "started_utc": self._stamp, "ended_utc": self._stamp if once else None,
            "value": value, "limit": rule.limit,
            "repeat": last is not None and self._now - last <= REPEAT_SECONDS, "message": message,
        }
        self._began.append(alert)
        if once:
            self._close(at, alert)
        else:
            self._active[at] = alert

    def _end(self, at):
        alert = self._active.pop(at, None)
        if alert is not None:
            alert = {**alert, "ended_utc": self._stamp}
            if not self._untold(alert):
                self._ended.append(alert)
            self._close(at, alert)

    def _untold(self, alert):
        """Whether nobody was told yet that this alert began. Then they are told of it as it is now."""
        for index, other in enumerate(self._began):
            if other["id"] == alert["id"]:
                self._began[index] = alert
                return True
        return False

    def _close(self, at, alert):
        self._recent.appendleft(alert)
        self._ends.pop(at, None)
        self._ends[at] = self._now
        if len(self._ends) > MAX_ENDS:
            del self._ends[next(iter(self._ends))]
