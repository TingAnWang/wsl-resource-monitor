"""The state an agent reports about itself, as a label for its session row.

Two sources, each with a fixed table: the `status` of Claude Code's own session record
(agent_evidence reads the record) and the `state` of Orca's agent list (session_monitor fetches
the list). The monitor passes on what they say. It derives no state from CPU or any other
measurement and cannot check one.

Pure: no I/O and no clock. Both inputs are written by other programs, so no text of theirs leaves
this module: a value of the tables becomes the fixed word beside it, any other string becomes
`other`, and anything that is not a string is no state.
"""

from dataclasses import dataclass

BUSY = "busy"
IDLE = "idle"
BACKGROUND = "background"  # the agent's turn has ended; commands it started still run
WAITING = "waiting"
OTHER = "other"
STATES = (BUSY, IDLE, BACKGROUND, WAITING, OTHER)

CLAUDE_SESSION_FILE = "claude_session_file"
ORCA_AGENT_LIST = "orca_agent_list"

_CLAUDE = {"busy": BUSY, "idle": IDLE, "waiting": WAITING, "shell": BACKGROUND}
_ORCA = {"working": BUSY, "done": IDLE, "waiting": WAITING}

# A time of a record: milliseconds since 1970 with 13 digits (September 2001 to November 2286).
_FIRST_MS, _END_MS = 10**12, 10**13


@dataclass(frozen=True, slots=True)
class AgentState:
    """One reported state. state: a word of STATES. source: CLAUDE_SESSION_FILE or ORCA_AGENT_LIST.
    since_ms: when the agent says that the state began, in milliseconds since 1970, or None."""

    state: str
    source: str
    since_ms: int | None = None


def from_claude(status, updated=None):
    """The state in a Claude Code record: its `status` and `statusUpdatedAt`, of any type."""
    if not isinstance(status, str):
        return None
    timed = type(updated) is int and _FIRST_MS <= updated < _END_MS  # a bool is no time
    return AgentState(_CLAUDE.get(status, OTHER), CLAUDE_SESSION_FILE, updated if timed else None)


def from_orca(state):
    """The state in an entry of Orca's agent list. Orca gives no time that is known to be the
    state's own, so there is none."""
    return AgentState(_ORCA.get(state, OTHER), ORCA_AGENT_LIST) if isinstance(state, str) else None


def shown(orca, record, listed_ms, now_ms):
    """The state of an agent for which both sources have a word: orca (from_orca, or None) and
    record (from_claude). listed_ms: when Orca's list was fetched; now_ms: the wall clock. Both are
    milliseconds since 1970, listed_ms is None when it is not known.

    The record wins, it is the agent's own and has a time. The one exception: Orca says `waiting`,
    the record says `busy`, and that `busy` began before the list was fetched. An agent may stand at
    a prompt and leave its record as it was, so the newer statement wins. A `busy` without a time, or
    with one still to come (the clock was set back), counts as older than the list; one that began
    with the list or after it is an answered prompt."""
    if (orca is None or orca.state != WAITING or record.state != BUSY or listed_ms is None
            or record.since_ms is not None and listed_ms <= record.since_ms <= now_ms):
        return record
    return orca


def project(state, now_ms):
    """The object of a session row (`agent_state`), or None without a state. now_ms: the wall clock
    of the observation, in milliseconds since 1970. The age is in seconds, rounded to 0.1 and never
    negative; None without a time or for a time that is still to come."""
    if state is None:
        return None
    since = state.since_ms
    age = None if since is None or since > now_ms else round((now_ms - since) / 1000, 1)
    return {"state": state.state, "source": state.source, "age_seconds": age}
