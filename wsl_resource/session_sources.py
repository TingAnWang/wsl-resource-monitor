"""Local session rows from one census view, merged under the Orca path by agent root identity.

One row is one agent root process and its descendants (local_sessions.local_trees). The source
of a row's session identity follows one hierarchy per root (sessions contract, section 2):

1. Orca. A root that the Orca path currently reports, verified or waiting for confirmation, gets
   no local row: its Orca row stands. While the Orca source is working, a new root of an agent
   family that Orca can report (codex, claude, gemini, opencode) is also held back until Orca
   has looked at it, and a root that Orca found inside one of its terminals is held while Orca
   may still confirm it, so a new agent in an Orca terminal does not appear first as a local row
   and then turn into an Orca row; such a hold never lasts beyond ORCA_HOLD_SECONDS of the
   root's own process age, and a root whose age is unknown is not held. While Orca's first
   result is pending (WAITING), every root of those families is held, whatever its age, so a
   start shows no local row for an agent Orca is about to report; that wait is bounded by
   ORCA_HOLD_SECONDS from the first observation that found the result pending (a later pending
   period, after Orca was off, absent or working, counts anew). No hold lasts for ever.
2. The agent's own evidence (agent_evidence): a Claude session record, a Codex rollout held
   open for append. Verified: the row is keyed by the session ID. Several sessions in one
   process, or two roots claiming one ID: ambiguous, keyed by the process tree.
3. The process tree alone, keyed by the root process instance.

A local row appears only once its root is SETTLE_SECONDS old, so that a row does not change its
key right after it appears and short-lived helper processes do not flash up. Recognised agent
processes below a root are members of that root's row (counted in nested_agents), never rows
of their own. Measurements (sums over the tree's members, from the census) are given for every
row whose tree is intact, whatever its mapping status: the tree is a kernel fact, the mapping
status describes the session identity only.

A verified Claude row also carries the state its record reports (agent_state: busy, idle, ...). It
is the agent's own word, a label: it changes no key, identity, status, reason or measurement. The
record of a claude root behind a verified Orca row is looked up for that state alone; the Orca row
stands as Orca gives it.

Opt-in labels (--session-labels): "directory", the last component of the root's working
directory, read with the process pinned and cached per process instance for at most
LABEL_REFRESH_SECONDS; "name", the session name from the agent's own record. With labels off no
working directory is read and no name is kept. Labels are sanitised like rule labels and appear
only in LocalRow.labels, never in reasons, keys, names, logs or exception text.

Not thread-safe: one SessionSources belongs to one caller thread. It never starts a thread or a
child process and never scans /proc: everything starts from the census's entries.
"""

import bisect
import os
import time
from dataclasses import dataclass, field
from operator import attrgetter
from typing import NamedTuple

from . import agent_state, local_sessions, session_monitor
from .agent_evidence import (AMBIGUOUS, NONE, NO_SESSION_IDENTITY, VERIFIED, AgentEvidence,
                             sanitise_label)
from .agent_state import AgentState

SOURCES = ("orca", "claude", "codex", "process-tree")
LOCAL_SOURCES = ("claude", "codex", "process-tree")
DEFAULT_SOURCES = ("orca", "claude", "process-tree")
LABELS = ("directory", "name")
AGENTS = frozenset(("codex", "claude", "gemini", "opencode", "agy", "unknown"))
ORCA_AGENTS = frozenset(("codex", "claude", "gemini", "opencode"))  # session_monitor._AGENTS

SETTLE_SECONDS = 3.0
# How long a root that the Orca path found inside one of its terminals, or that Orca has not
# looked at yet, is held back while Orca works: Orca's own settle (10 s, from the census that
# first saw the root), its two list queries (5 s each at most) and two sampler ticks of margin.
ORCA_HOLD_SECONDS = 30.0
# Orca's census must have run at least this long after a root started to count as having seen it.
ORCA_SEEN_MARGIN_SECONDS = 1.0
LABEL_REFRESH_SECONDS = 30.0
MAX_LABELS = 256  # cached directory labels; the tree tier keeps at most 64 roots
_PID_MAX = 4194304
_ANCESTRY = 64  # parent links followed when looking for an Orca root above a local root

# Fixed reason codes on local rows, in this order.
REASONS = (
    "no_session_identity", "agent_file_settling", "agent_file_stale", "agent_file_unreadable",
    "agent_file_unsupported", "pid_namespace_mismatch", "multiple_sessions", "identity_conflict",
    "nested_overlap", "census_incomplete", "member_limit", "member_changed", "partial_baseline",
    "missing_counters",
)
# Codes that describe a real failure of the monitor (contract rule 13). The others are expected
# gaps: neutral notes and counts, never a partial status by themselves.
FAILURES = frozenset(("agent_file_unreadable", "agent_file_unsupported", "identity_conflict",
                      "census_incomplete", "member_limit", "missing_counters"))


def _names(text, allowed, option):
    names = [name.strip() for name in text.split(",")] if isinstance(text, str) else list(text)
    if not names or any(name not in allowed for name in names) or len(set(names)) != len(names):
        raise ValueError(f"{option} takes a comma-separated list of: {', '.join(allowed)}")
    return tuple(name for name in allowed if name in names)


def parse_sources(text):
    """--session-sources: a comma-separated list of orca, claude, codex, process-tree."""
    return _names(text, SOURCES, "--session-sources")


def parse_labels(text):
    """--session-labels: a comma-separated list of directory, name; or none."""
    if isinstance(text, str) and text.strip() == "none":
        return ()
    return _names(text, LABELS, "--session-labels")


def resolve(discovery, sources=None, labels=(), *, claude_config_dir=None, codex_home=None):
    """(sources, labels) in effect for a dashboard discovery mode. sources None means the default.

    The local sources need the process census, which --discovery orca does not run; the Orca
    source needs Orca discovery, which --discovery process turns off. The default list adapts to
    either mode; an explicit list that asks for what the mode excludes is refused, as are label
    and directory options that no active source would use.
    """
    explicit = sources is not None
    sources = DEFAULT_SOURCES if sources is None else parse_sources(sources)
    labels = parse_labels(labels) if labels else ()
    if discovery == "orca":
        if explicit and set(sources) & set(LOCAL_SOURCES):
            raise ValueError("local session sources (claude, codex, process-tree) "
                             "require auto or process discovery")
        sources = tuple(name for name in sources if name == "orca")
    elif discovery == "process":
        if explicit and "orca" in sources:
            raise ValueError("the orca session source requires auto or orca discovery")
        sources = tuple(name for name in sources if name != "orca")
    elif discovery != "auto":
        raise ValueError("unsupported process discovery mode")
    if labels and not set(sources) & set(LOCAL_SOURCES):
        raise ValueError("--session-labels requires a local session source")
    if "name" in labels and "claude" not in sources:
        raise ValueError("--session-labels name requires the claude session source")
    if claude_config_dir is not None and "claude" not in sources:
        raise ValueError("--claude-config-dir requires the claude session source")
    if codex_home is not None and "codex" not in sources:
        raise ValueError("--codex-home requires the codex session source")
    return sources, labels


# Neutral sentences for the root counts that are expected gaps (rule 13), singular and plural.
_NOTES = (
    ("settling", "{} new agent process is settling; a row appears once it is {:g} seconds old.",
     "{} new agent processes are settling; a row appears once they are {:g} seconds old.", SETTLE_SECONDS),
    ("held", "{} agent process is held while Orca may still report it.",
     "{} agent processes are held while Orca may still report them.", None),
    ("hidden", "{} agent process has no session identity and the process-tree source is off.",
     "{} agent processes have no session identity and the process-tree source is off.", None),
    ("nested", "{} agent process runs inside another agent's process tree and counts in that row.",
     "{} agent processes run inside other agents' process trees and count in those rows.", None),
    ("excluded", "{} agent process is outside the user scope or the monitor's PID namespace.",
     "{} agent processes are outside the user scope or the monitor's PID namespace.", None),
)


def root_notes(roots):
    """The neutral sentences for the expected-gap counts of LocalSessions.roots (settling, held,
    hidden, nested, excluded), each grammatical for its count; none for a count of zero."""
    notes = []
    for name, one, many, value in _NOTES if roots else ():
        count = roots.get(name)
        if type(count) is int and count > 0:
            notes.append((one if count == 1 else many).format(count, value))
    return notes


def wall_ms():
    """The wall clock in milliseconds since 1970, to which the age of a reported state counts. A
    caller reads it after an observation, so a state that began during it is not still to come."""
    return time.time_ns() // 10**6


def _valid(pid, start):
    return (type(pid) is int and 0 < pid <= _PID_MAX and type(start) is int and 0 < start < 2**64)


@dataclass(frozen=True, slots=True)
class OrcaClaims:
    """What the Orca path currently reports, by root process instance (pid, start_ticks).

    state: "working" (the latest Orca observation was usable) or "waiting" (the first result is
    still pending). verified maps the root of each verified Orca row to that row's key. waiting
    holds the roots Orca withheld for confirmation (metadata_stale). terminal maps each agent
    root that Orca's census found inside an Orca terminal to the boot clock tick at which it
    became a root. census_ticks is the boot clock tick just after Orca's latest census, or None.
    states maps the key of a verified row to the state that Orca's list gives it, and listed_ticks
    is the boot clock tick at which that list was fetched, or None when it is not known.
    """

    state: str = "working"
    verified: dict = field(default_factory=dict)
    waiting: frozenset = frozenset()
    terminal: dict = field(default_factory=dict)
    census_ticks: int | None = None
    states: dict = field(default_factory=dict)
    listed_ticks: int | None = None


WAITING = OrcaClaims("waiting")


def orca_claims(snapshot, roots=None, states=None, listed_ticks=None):
    """Claims from one Orca observation (session_monitor.probe_sessions) and, for the dashboard's
    cached observations, the Roots ledger that observation updated (session_monitor.Roots). states:
    what probe_sessions put into the caller's dict of that name. listed_ticks: see OrcaClaims."""
    verified = {}
    rows = snapshot.get("sessions") if isinstance(snapshot, dict) else None
    for row in rows if isinstance(rows, list) else ():
        root = row.get("root") if isinstance(row, dict) else None
        if isinstance(root, dict) and row.get("mapping_status") == "verified":
            pid, start = root.get("pid"), root.get("start_ticks")
            if _valid(pid, start) and isinstance(row.get("session_key"), str):
                verified[pid, start] = row["session_key"]
    waiting, terminal, ticks = set(), {}, None
    if roots is not None:
        for key in getattr(roots, "waiting", None) or {}:
            if _valid(key[0], key[1]):
                waiting.add((key[0], key[1]))
        for key, became in (getattr(roots, "became", None) or {}).items():
            # key: (pid, start, handle, agent). An empty handle marks an unreadable identity,
            # None an agent outside every Orca terminal (never listed).
            if key[2] and _valid(key[0], key[1]) and type(became) is int:
                terminal[key[0], key[1]] = became
        ticks = roots.ticks if type(getattr(roots, "ticks", None)) is int else None
    return OrcaClaims("working", verified, frozenset(waiting), terminal, ticks, states or {}, listed_ticks)


def _shown(records, orca):
    """{key of an Orca row: AgentState} for records, the states that the claude roots behind verified
    Orca rows report themselves, by root: agent_state.shown for each, against Orca's word."""
    if not records:
        return {}
    # A record's time is on the wall clock, the list's on the boot clock. The list's age, which no
    # setting of the wall clock changes, is taken from the wall clock of now. So a record written after
    # the clock was set still compares correctly with a list fetched before.
    now_ms = wall_ms()
    listed_ms = None if orca.listed_ticks is None else (
        now_ms - (session_monitor._boot_ticks() - orca.listed_ticks) * 1000 // os.sysconf("SC_CLK_TCK"))
    return {orca.verified[root]: agent_state.shown(orca.states.get(orca.verified[root]), state, listed_ms, now_ms)
            for root, state in records.items()}


class _Root(NamedTuple):
    """What agent_evidence needs of a root, including its PID namespace."""

    pid: int
    start_ticks: int
    agent: str
    age_seconds: float | None
    pid_namespace: int | None


def _root(tree):
    return _Root(tree.pid, tree.start_ticks, tree.agent, tree.age_seconds, tree.entry.pid_namespace)


@dataclass(frozen=True, slots=True)
class LocalRow:
    """One local session row: an agent root and its tree, with its identity under the hierarchy.

    key: "claude:<session ID>", "codex:<thread ID>" or the tree key "tree:<agent>:<digest>".
    instance_key: digest of boot ID, the root's process key, the row key and the source; always
    present, so a row that is not verified still has a stable identity for clients and records.
    source: "agent_file" when the identity comes from the agent's evidence (verified or
    ambiguous), "process_tree" otherwise. evidence: "claude_session_file",
    "codex_rollout_descriptor" or "process_tree". mapping_status: verified, ambiguous or
    unmapped. reasons: codes from REASONS, in that order. sessions_count: only with
    multiple_sessions. measured: the tree is intact, so the sums are published; missing then
    counts the members without each value (a CPU sum with missing members is a lower bound).
    labels: only what --session-labels asked for and could be read; never in repr. agent_state:
    the state that a verified row's own record reports (agent_state.AgentState), else None.
    """

    key: str
    instance_key: str
    agent: str
    source: str
    evidence: str
    mapping_status: str
    session_id: str | None
    sessions_count: int | None
    reasons: tuple
    pid: int
    start_ticks: int
    process_key: str
    terminal: str | None
    age_seconds: float | None
    nested_agents: int
    measured: bool
    process_count: int
    cpu_percent_one_core: float | None
    cpu_percent_machine: float | None
    rss_bytes: int | None
    threads_count: int | None
    missing: local_sessions.Missing
    labels: dict = field(default_factory=dict, repr=False)
    tree: object = field(default=None, repr=False, compare=False)
    agent_state: AgentState | None = None


@dataclass(frozen=True, slots=True)
class LocalSessions:
    """The result of one observation.

    available: False when there was no usable census view (rows then empty). rows: LocalRow,
    oldest root first. roots: counts of top-level agent roots: seen (found, before the row cap),
    shown (with a row), orca (left to an Orca row, verified or waiting), settling (younger than
    SETTLE_SECONDS), held (held while Orca may still report them), hidden (no identity and the
    process-tree source is off), truncated (over the tree tier's 64-root cap), invalid (an
    unusable root identity); nested (recognised agent processes below a root, counted in that
    root's row) and excluded (recognised processes outside the user scope or the monitor's PID
    namespace). reasons: fixed codes for the whole observation: census_unavailable,
    census_incomplete, row_limit, member_limit (a tree not left to Orca reached a member cap; a
    claimed tree's limit is on its Orca row), evidence_failed, invalid_root. states: per local
    source ("claude", "codex", "process_tree") one of disabled, idle, working, absent, failing.
    overlaps: keys of Orca rows whose process tree overlaps a local row (both get
    nested_overlap). request_orca: a root is waiting for the Orca path's first look; an early
    Orca observation shortens the hold. orca_states: for verified Orca rows whose root is a claude
    process with a state in its own record, the state to show (agent_state.AgentState) by the row's
    key: the record's, or Orca's where agent_state.shown prefers it. The other rows keep Orca's.
    """

    available: bool
    rows: tuple
    roots: dict
    reasons: tuple
    states: dict
    overlaps: frozenset = frozenset()
    request_orca: bool = False
    orca_states: dict = field(default_factory=dict)

    @property
    def failures(self):
        """The codes of this observation and of its rows that are real failures (rule 13). Every
        observation-level code is one: the census was unavailable or incomplete, a cap was
        reached, the evidence lookup failed or a root identity was unusable."""
        codes = set(self.reasons)
        codes.update(code for row in self.rows for code in row.reasons if code in FAILURES)
        return codes


def _start_ticks(pin, pid):
    """Start ticks of the process whose /proc directory pin is, or None."""
    try:
        fd = os.open("stat", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pin)
        try:
            raw = os.read(fd, 4096)
        finally:
            os.close(fd)
    except OSError:
        return None
    head, _, tail = raw.rpartition(b") ")
    fields = tail.split()
    ident = head.partition(b" (")[0]
    if (not ident.isdigit() or int(ident) != pid or len(fields) < 20 or fields[0] in (b"Z", b"X", b"x")
            or not fields[19].isdigit() or len(fields[19]) > 20):
        return None
    return int(fields[19])


class _Directories:
    """The last component of a root's working directory, read with the process pinned.

    Opens /proc/PID as a directory (relative to a kept /proc descriptor, never following a
    link), checks the owner and the start ticks through it, reads the cwd link relative to it
    and checks the start ticks again. Only the sanitised last component is kept, per process
    instance, refreshed at most every LABEL_REFRESH_SECONDS. A failure gives no label.
    """

    def __init__(self, proc_root="/proc"):
        self.proc_root = proc_root
        self._proc = None
        self._cache = {}

    def get(self, pid, start, now):
        key = (pid, start)
        hit = self._cache.get(key)
        if hit is not None and hit[1] <= now < hit[1] + LABEL_REFRESH_SECONDS:
            return hit[0]
        value = self._read(pid, start)
        self._cache.pop(key, None)
        self._cache[key] = (value, now)
        while len(self._cache) > MAX_LABELS:
            del self._cache[next(iter(self._cache))]
        return value

    def _read(self, pid, start):
        try:
            if self._proc is None:
                self._proc = os.open(self.proc_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            pin = os.open(str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=self._proc)
        except OSError:
            return None
        try:
            if os.fstat(pin).st_uid != os.getuid() or _start_ticks(pin, pid) != start:
                return None
            target = os.readlink("cwd", dir_fd=pin)
            if _start_ticks(pin, pid) != start:
                return None
        except OSError:
            return None
        finally:
            os.close(pin)
        if not target.startswith("/"):
            return None
        return sanitise_label(target.rstrip("/").rpartition("/")[2])

    def retain(self, keys):
        keys = set(keys)
        for key in [key for key in self._cache if key not in keys]:
            del self._cache[key]

    def close(self):
        if self._proc is not None:
            os.close(self._proc)
        self._proc = None
        self._cache.clear()


_PID = attrgetter("pid")


def _parent(entries, entry):
    """entry's parent among a view's entries (which are in PID order), if it is the same process:
    a parent cannot be younger than its child."""
    index = bisect.bisect_left(entries, entry.ppid, key=_PID)
    if index < len(entries) and entries[index].pid == entry.ppid:
        parent = entries[index]
        if parent.start_ticks <= entry.start_ticks:
            return parent
    return None


class SessionSources:
    """Local session rows for the sources switched on. Owns the agent evidence and label caches.

    sources: names from SOURCES ("orca" is ignored here). labels: names from LABELS.
    claude_config_dir and codex_home as decision 11 of the contract. evidence_options go to
    AgentEvidence (fixture options in tests). Call observe or observe_census from one thread;
    close() releases the kept descriptors.
    """

    def __init__(self, sources=DEFAULT_SOURCES, *, labels=(), claude_config_dir=None, codex_home=None,
                 environ=None, proc_root="/proc", **evidence_options):
        self.sources = tuple(name for name in LOCAL_SOURCES if name in sources)
        self.labels = tuple(name for name in LABELS if name in labels)
        adapters = tuple(name for name in ("claude", "codex") if name in self.sources)
        self._evidence = AgentEvidence(
            adapters, claude_config_dir=claude_config_dir, codex_home=codex_home,
            names="name" in self.labels, environ=environ, **evidence_options) if adapters else None
        self._directories = _Directories(proc_root) if "directory" in self.labels else None
        self._asked = set()  # roots for which an early Orca look was requested
        self._pending_since = None  # now of the first observation of the current wait for Orca's first result
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._evidence is not None:
                self._evidence.close()
        finally:
            if self._directories is not None:
                self._directories.close()

    def describe(self):
        """The active local sources and labels, as names (for start-up output and frames)."""
        return {"sources": list(self.sources), "labels": list(self.labels)}

    def changed(self):
        """Whether an agent record that the latest observation read has changed since, so that an
        observation now would show something new. For a caller that waits between observations, on
        the same thread: at most one stat for each such record, no open and no read, and nothing
        that the next observation finds is different for it. Never raises; False when no record is
        known or the sources are closed."""
        return not self._closed and self._evidence is not None and self._evidence.changed()

    def observe_census(self, census, orca=None, now=None):
        """observe() for a process_monitor.Census after its observe(). With no recognised agent
        in that observation (Census.recognised(), a constant-time check) no view is built: the
        census's outline() (the view without entries) gives exactly the same result, the
        census's own gaps included, since the full view would hold no agent. Otherwise the
        census's links() replace the view: the same observation, but only recognised processes
        and tree members get a full entry. The result holds none of the census's own records."""
        recognised = census.recognised()
        if recognised is None:
            return self.observe(None, orca, now)
        return self.observe(census.links() if recognised else census.outline(), orca, now)

    @staticmethod
    def _counts():
        return dict.fromkeys(("seen", "shown", "orca", "settling", "held", "hidden", "truncated",
                              "invalid", "nested", "excluded"), 0)

    def _forget(self, roots, now):
        if self._evidence is not None:
            self._evidence.observe(roots, now)
            self._evidence.states((), now)
        if self._directories is not None:
            self._directories.retain((root.pid, root.start_ticks) for root in roots)
        self._asked &= {(root.pid, root.start_ticks) for root in roots}

    def observe(self, view, orca=None, now=None):
        """Local rows for one CensusView (or CensusLinks, or None) and the Orca path's current
        claims (an OrcaClaims, or None when the Orca source is off or not working). now: the
        caller's monotonic clock in seconds, for the evidence and label caches."""
        now = time.monotonic() if now is None else now
        # The wait for Orca's first result: counted from its first observation, for as long as
        # consecutive observations find it pending (decision 5: no hold lasts for ever).
        if orca is not None and orca.state != "working":
            if self._pending_since is None:
                self._pending_since = now
            first_pending = now - self._pending_since < ORCA_HOLD_SECONDS
        else:
            self._pending_since, first_pending = None, False
        trees = local_sessions.local_trees(view)
        counts = self._counts()
        counts.update(seen=trees.seen, excluded=trees.excluded, truncated=trees.seen - len(trees.roots))
        reasons = list(trees.reasons)
        if not trees.available:
            self._forget((), now)
            return LocalSessions(False, (), counts, tuple(reasons), self._states(False, {}, False, now))
        working = orca is not None and orca.state == "working"
        hz = view.clock_ticks_per_second
        boot_ticks = view.boot_ns * hz // 10**9 if hz and view.boot_ns is not None else None
        candidates, request, claimed, named = [], False, set(), []
        for tree in trees.roots:
            counts["nested"] += len(tree.nested)
            if working and "claude" in self.sources:
                named.extend(item for item in (tree, *tree.nested)
                             if item.agent == "claude" and (item.pid, item.start_ticks) in orca.verified)
            ident = (tree.pid, tree.start_ticks)
            if not _valid(*ident) or tree.agent not in AGENTS:
                counts["invalid"] += 1
                continue
            if working and (ident in orca.verified or ident in orca.waiting):
                counts["orca"] += 1
                claimed.add(ident)
                continue
            age = tree.age_seconds
            pending = False
            if orca is None or tree.agent not in ORCA_AGENTS:
                pass  # no hold on account of Orca
            elif not working:
                pending = first_pending  # Orca's first result is pending: any age, a bounded wait
            # While Orca works, a hold never lasts longer than ORCA_HOLD_SECONDS of the root's own
            # process age, and a root whose age is unknown is never held.
            elif age is not None and age < ORCA_HOLD_SECONDS:
                margin = round(ORCA_SEEN_MARGIN_SECONDS * hz) if hz else None
                seen = (orca.census_ticks is not None and margin is not None
                        and orca.census_ticks >= tree.start_ticks + margin)
                became = orca.terminal.get(ident)
                if not seen:
                    pending = True
                    if ident not in self._asked:
                        self._asked.add(ident)
                        request = True
                elif (became is not None and boot_ticks is not None
                      and boot_ticks - became < ORCA_HOLD_SECONDS * hz):
                    pending = True  # inside an Orca terminal: Orca may still confirm it
            if age is not None and age < SETTLE_SECONDS:
                counts["settling"] += 1
            elif pending:
                counts["held"] += 1
            else:
                candidates.append(tree)

        # The root's own PID namespace, from its census entry (equal to the view's for every root
        # the tree tier admits today; the root's own is the one its record must name).
        roots = [_root(tree) for tree in candidates]
        evidence, failed = {}, False
        try:
            if self._evidence is not None:
                evidence = self._evidence.observe(roots, now)
        except Exception:  # never forward exception text; the rows fall back to their trees
            evidence, failed = {}, True
            reasons.append("evidence_failed")
        orca_states = {}
        try:
            if self._evidence is not None:
                orca_states = _shown(self._evidence.states([_root(tree) for tree in named], now), orca)
        except Exception:  # a label is missing; no row and no status depends on it
            orca_states = {}
        if self._directories is not None:
            self._directories.retain((root.pid, root.start_ticks) for root in roots)
        self._asked &= {(tree.pid, tree.start_ticks) for tree in trees.roots}

        rows, results = [], {}
        for tree in candidates:
            result = evidence.get((tree.pid, tree.start_ticks), NONE)
            results[tree.pid, tree.start_ticks] = (tree.agent, result)
            row = self._row(view, tree, result, now)
            if row is None:
                counts["hidden"] += 1
            else:
                rows.append(row)
        overlaps = frozenset()
        if working and orca.verified and rows:
            rows, overlaps = self._overlaps(view, rows, orca)
        counts["shown"] = len(rows)
        # member_limit for the trees not left to Orca only: a claimed tree's Orca row says it.
        if "member_limit" in reasons and not any(
                (tree.pid, tree.start_ticks) not in claimed
                and (tree.truncated or any(item.truncated for item in tree.nested)) for tree in trees.roots):
            reasons.remove("member_limit")
        if counts["invalid"]:
            reasons.append("invalid_root")
        return LocalSessions(True, tuple(rows), counts, tuple(reasons),
                             self._states(True, results, failed, now), overlaps, request, orca_states)

    def _row(self, view, tree, result, now):
        if result.status == VERIFIED and result.session_id:
            prefix = "claude" if result.evidence == "claude_session_file" else "codex"
            key, source, evidence, status = f"{prefix}:{result.session_id}", "agent_file", result.evidence, "verified"
        elif result.status == AMBIGUOUS:
            key, source, evidence, status = tree.row_key, "agent_file", result.evidence, "ambiguous"
        elif "process-tree" in self.sources:
            key, source, evidence, status = tree.row_key, "process_tree", "process_tree", "unmapped"
        else:
            return None
        codes = set(tree.reasons)
        if status != "verified":
            codes.add(result.reason or NO_SESSION_IDENTITY)
        labels = {}
        if self._directories is not None:
            directory = self._directories.get(tree.pid, tree.start_ticks, now)
            if directory:
                labels["directory"] = directory
        if "name" in self.labels and status == "verified" and result.name:
            labels["name"] = result.name
        count = result.sessions_count if result.reason == "multiple_sessions" else None
        return LocalRow(
            key=key, instance_key=local_sessions.instance_key(view.boot_id, tree.process_key, key, source),
            agent=tree.agent, source=source, evidence=evidence, mapping_status=status,
            session_id=result.session_id if status == "verified" else None, sessions_count=count,
            reasons=tuple(code for code in REASONS if code in codes), pid=tree.pid,
            start_ticks=tree.start_ticks, process_key=tree.process_key, terminal=tree.terminal,
            age_seconds=tree.age_seconds, nested_agents=len(tree.nested), measured=tree.intact,
            process_count=tree.process_count, cpu_percent_one_core=tree.cpu_percent_one_core,
            cpu_percent_machine=tree.cpu_percent_machine, rss_bytes=tree.rss_bytes,
            threads_count=tree.threads_count, missing=tree.missing, labels=labels, tree=tree,
            agent_state=result.state if status == "verified" else None)

    @staticmethod
    def _overlaps(view, rows, orca):
        """Mark a local row whose tree contains the root of a verified Orca row, or that lies
        inside such a tree, with nested_overlap; return the rows and the Orca keys involved."""
        entries = view.entries
        marked, overlaps = [], set()
        for row in rows:
            hits = {orca.verified[member.pid, member.start_ticks] for member in row.tree.members[1:]
                    if (member.pid, member.start_ticks) in orca.verified}
            entry, steps = row.tree.entry, 0
            while steps < _ANCESTRY:
                entry = _parent(entries, entry)
                if entry is None:
                    break
                steps += 1
                key = orca.verified.get((entry.pid, entry.start_ticks))
                if key is not None:
                    hits.add(key)
            if hits:
                overlaps.update(hits)
                codes = set(row.reasons) | {"nested_overlap"}
                row = _replace(row, reasons=tuple(code for code in REASONS if code in codes))
            marked.append(row)
        return marked, frozenset(overlaps)

    def _states(self, available, results, failed, now):
        states = {}
        for agent in ("claude", "codex"):
            if agent not in self.sources:
                states[agent] = "disabled"
                continue
            if not available:
                states[agent] = "failing"  # no census, so no root to look up
                continue
            mine = [result for kind, result in results.values() if kind == agent]
            if failed:
                states[agent] = "failing"
            elif not mine:
                states[agent] = "idle"
            elif any(result.reason in ("agent_file_unreadable", "agent_file_unsupported") for result in mine):
                states[agent] = "failing"
            elif self._evidence is not None and self._evidence.absent(agent, now):
                # Claude: no sessions directory under the configuration directory. Codex: no home.
                states[agent] = "absent"
            else:
                states[agent] = "working"
        states["process_tree"] = ("disabled" if "process-tree" not in self.sources
                                  else "working" if available else "failing")
        return states


def _replace(row, **changes):
    values = {name: getattr(row, name) for name in LocalRow.__dataclass_fields__}
    values.update(changes)
    return LocalRow(**values)


__all__ = [
    "AGENTS", "DEFAULT_SOURCES", "FAILURES", "LABELS", "LOCAL_SOURCES", "LocalRow", "LocalSessions",
    "ORCA_AGENTS", "ORCA_HOLD_SECONDS", "OrcaClaims", "REASONS", "SETTLE_SECONDS", "SOURCES",
    "SessionSources", "WAITING", "orca_claims", "parse_labels", "parse_sources", "resolve", "root_notes",
    "wall_ms",
]
