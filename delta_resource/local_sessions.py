"""Agent roots and their process trees from one census view. Pure: no system call, no I/O.

The local session tiers build one row per agent root process and its descendants. A root is a
process the census recognised as exactly one agent (a built-in name, or a rule from the user's
rules file, which gives agent "unknown"), that passes the user-scope rule and that lives in the
monitor's own PID namespace. Its members are its descendants by parent PID in the same census
observation; the census pinned and read every one of them, so nothing here touches /proc.

The walks need only each process's PID, parent PID and start ticks. The full entry (ViewEntry) is
taken for recognised processes and tree members alone, so a view that makes entries on request
(process_monitor.CensusLinks) makes few of them.

A recognised process below a root is a member of that root's tree and not a root of its own.
Each root lists those processes as nested trees, so the caller can give one a row of its own
when it has its own cross-checked identity.

Sums follow the census totals: each is the sum of the values that exist, and missing counts the
members without one. A CPU sum with missing members (no rate yet) is a lower bound. Storage I/O
is not summed: see local_trees.
"""

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass

MAX_ROWS = 64  # top-level roots, as the Orca path's session rows
MAX_MEMBERS = 128  # members of one tree, root included
MAX_TOTAL_MEMBERS = 1024  # members of all trees of one observation together
SOURCE = "process_tree"
_KEY = re.compile(r"[0-9a-f]{64}")
_REASONS = ("census_incomplete", "member_limit", "member_changed", "partial_baseline", "missing_counters")


@dataclass(frozen=True, slots=True)
class Missing:
    """How many members of a tree lack each value. A sum with missing above zero is a lower bound."""

    cpu_percent_one_core: int
    cpu_percent_machine: int
    rss_bytes: int
    threads_count: int


@dataclass(frozen=True, slots=True)
class AgentTree:
    """One agent process and its descendants in one census observation.

    pid, start_ticks and process_key identify the root process instance (the census's values).
    agent is the built-in family (codex, claude, gemini, opencode, agy) or "unknown" for a match
    from the user's rules. age_seconds is the root's age at the end of the census scan, from the
    boot-time clock and its start ticks (None if either is unknown). terminal is "pts/N" or None.
    row_key ("tree:<agent>:<digest>") and instance_key are the keys of a row from this tree alone
    (source "process_tree"); entry is the root's own census view entry.

    outer_key is None for a top-level root; for a nested tree it is the process_key of the
    top-level root it lies in. nested lists the trees of the recognised agent processes below a
    top-level root (any depth, oldest first); it is empty for a nested tree.

    members are census view entries: the root first, then breadth first, children by PID.
    truncated is True when a member cap stopped the walk. intact is True when the tree has
    members, no cap stopped it and the census observation could miss none of its processes.
    reasons holds fixed codes: census_incomplete, member_limit, member_changed (a link from a
    process to a "child" older than itself was dropped), partial_baseline (a member has no CPU
    rate yet) and missing_counters (a member lacks resident memory or threads).

    process_count is the number of members. cpu_percent_one_core, cpu_percent_machine, rss_bytes
    and threads_count are sums over the members that have the value; None when none has it.
    """

    pid: int
    start_ticks: int
    process_key: str
    agent: str
    age_seconds: float | None
    terminal: str | None
    row_key: str
    instance_key: str
    entry: tuple
    outer_key: str | None
    members: tuple
    nested: tuple
    truncated: bool
    intact: bool
    reasons: tuple
    process_count: int
    cpu_percent_one_core: float | None
    cpu_percent_machine: float | None
    rss_bytes: int | None
    threads_count: int | None
    missing: Missing


@dataclass(frozen=True, slots=True)
class LocalTrees:
    """The result of local_trees for one census view.

    available is False when the view cannot support roots: no view, a failed observation (no
    boot ID) or an unknown own PID namespace while a process is recognised; then roots is empty
    and reasons holds census_unavailable. roots are the top-level trees, oldest root first, at most MAX_ROWS.
    seen counts the top-level roots found before that cap. excluded counts processes recognised
    as one agent that are no root because they fail the user-scope rule or lie in another (or an
    unreadable) PID namespace. truncated is True when the row cap or a member cap was reached.
    reasons holds fixed codes: census_unavailable, census_incomplete, row_limit, member_limit.
    """

    available: bool
    boot_id: str | None
    roots: tuple
    seen: int
    excluded: int
    truncated: bool
    reasons: tuple


def row_key(agent, process_key):
    """The key of a row built from a process tree alone: stable for one process instance,
    different for a new process with the same PID (the process key covers PID and start ticks)."""
    return f"tree:{agent}:{process_key[:32]}"


def instance_key(boot_id, process_key, key, source):
    """Digest of boot ID, the root's process key, the row key and the row's source."""
    binding = json.dumps([boot_id, process_key, key, source], separators=(",", ":"))
    return hashlib.sha256(binding.encode()).hexdigest()


def _agent(entry, namespace):
    """The agent family when entry is a candidate root, else None."""
    if (entry.user is not True or entry.pid_namespace != namespace
            or not isinstance(entry.process_key, str) or not _KEY.fullmatch(entry.process_key)):
        return None
    if entry.recognition_source == "builtin" and isinstance(entry.agent_label, str):
        return entry.agent_label
    return "unknown" if entry.recognition_source == "custom" else None


def _order(entry):
    return entry.start_ticks, entry.pid


def _outermost(candidates, by_pid):
    """For each candidate PID, the outermost candidate (one of the view's entries) on its chain of
    parents (itself if none). A link to a parent younger than the child is no link: a descendant
    cannot be older than its parent, so its recorded parent PID names another process. Each
    process is resolved once, so the walk is linear in the number of entries."""
    top = {}  # pid -> outermost candidate at or above it, or None
    for pid in candidates:
        if pid in top:
            continue
        path, on_path, node, above = [], set(), by_pid[pid], None
        while True:
            if node.pid in top:
                above = top[node.pid]
                break
            path.append(node)
            on_path.add(node.pid)
            parent = by_pid.get(node.ppid)
            if parent is None or parent.pid in on_path or node.start_ticks < parent.start_ticks:
                break
            node = parent
        for item in reversed(path):
            if above is None and item.pid in candidates:
                above = item
            top[item.pid] = above
    return top


def _members(start, children, limit):
    """Breadth-first descendants of start, at most limit of them: (members, reasons, truncated)."""
    if limit <= 0:
        return (), {"member_limit"}, True
    members, seen, reasons, truncated = [start], {start.pid}, set(), False
    index = 0
    while index < len(members) and not truncated:
        node = members[index]
        index += 1
        for child in children.get(node.pid, ()):
            if child.start_ticks < node.start_ticks or child.pid in seen:
                reasons.add("member_changed")  # older than its "parent", or a cycle
                continue
            if len(members) >= limit:
                truncated = True
                reasons.add("member_limit")
                break
            seen.add(child.pid)
            members.append(child)
    return tuple(members), reasons, truncated


def _sums(members, reasons):
    cpu = machine = 0.0
    rss = threads = 0
    no_cpu = no_machine = no_rss = no_threads = 0
    for member in members:
        value = member.cpu_percent_one_core
        if value is None:
            no_cpu += 1
        else:
            cpu += value
        value = member.cpu_percent_machine
        if value is None:
            no_machine += 1
        else:
            machine += value
        value = member.rss_bytes
        if value is None:
            no_rss += 1
        else:
            rss += value
        value = member.threads_count
        if value is None:
            no_threads += 1
        else:
            threads += value
    count = len(members)
    if no_cpu:
        reasons.add("partial_baseline")
    if no_rss or no_threads or rss >= 2**64 or threads >= 2**64:
        reasons.add("missing_counters")
    return (cpu if no_cpu < count else None, machine if no_machine < count else None,
            rss if no_rss < count and rss < 2**64 else None,
            threads if no_threads < count and threads < 2**64 else None,
            Missing(no_cpu, no_machine, no_rss, no_threads))


def _tree(view, entry, agent, children, limit, outer_key):
    members, reasons, truncated = _members(entry, children, limit)
    entry, members = view.full(entry), tuple(map(view.full, members))
    cpu, machine, rss, threads, missing = _sums(members, reasons)
    if not view.complete:
        reasons.add("census_incomplete")
    hz, boot_ns = view.clock_ticks_per_second, view.boot_ns
    age = None
    if hz and boot_ns is not None:
        age = max(0.0, boot_ns / 1e9 - entry.start_ticks / hz)
    key = row_key(agent, entry.process_key)
    return AgentTree(
        pid=entry.pid, start_ticks=entry.start_ticks, process_key=entry.process_key, agent=agent,
        age_seconds=age, terminal=entry.terminal, row_key=key,
        instance_key=instance_key(view.boot_id, entry.process_key, key, SOURCE),
        entry=entry, outer_key=outer_key, members=members, nested=(), truncated=truncated,
        intact=bool(members) and not truncated and view.complete,
        reasons=tuple(code for code in _REASONS if code in reasons), process_count=len(members),
        cpu_percent_one_core=cpu, cpu_percent_machine=machine, rss_bytes=rss, threads_count=threads,
        missing=missing)


def local_trees(view):
    """Agent roots and their trees for one census observation: Census.view() or, with the same
    result for less work, Census.links() (either may be None). No system call, no I/O.

    Caps, as the Orca path has them: at most MAX_ROWS top-level roots, oldest first (by start
    ticks, then PID), so a new agent never displaces an existing row; the others are counted in
    seen and give the reason row_limit. Each tree holds at most MAX_MEMBERS members, and all trees
    together at most MAX_TOTAL_MEMBERS, spent on top-level roots in their order first and on
    nested trees after them. A tree stopped by either cap is truncated, not intact, with reason
    member_limit and sums over the members it has; a tree left no budget has no members and no
    sums.

    Storage I/O is not summed. Linux adds a reaped child's lifetime storage counters to its
    parent's, so a sum of per-member rates counts a member twice when it exits and its parent,
    also a member, reaps it. A correct session rate needs the summed counters of the same member
    set at two observations, which one view does not hold; the view keeps each member's counters.
    """
    if view is None or not view.boot_id:
        return LocalTrees(False, view.boot_id if view is not None else None, (), 0, 0, False,
                          ("census_unavailable",))
    entries, namespace = view.entries, view.pid_namespace
    matched = view.matched()
    if matched and namespace is None:
        # Without the monitor's own namespace no recognised process can be placed. With none
        # recognised nothing is hidden, so that case falls through to "no candidate" below.
        return LocalTrees(False, view.boot_id, (), 0, 0, False, ("census_unavailable",))
    candidates, excluded = {}, 0
    for entry in matched:
        agent = _agent(entry, namespace)
        if agent is None:
            excluded += 1
        else:
            candidates[entry.pid] = agent
    if not candidates:
        reasons = () if view.complete else ("census_incomplete",)
        return LocalTrees(True, view.boot_id, (), 0, excluded, False, reasons)
    by_pid = {entry.pid: entry for entry in entries}
    children = {}
    siblings_of = children.get
    for entry in entries:
        siblings = siblings_of(entry.ppid)
        if siblings is None:
            children[entry.ppid] = [entry]
        else:
            siblings.append(entry)

    top = _outermost(candidates, by_pid)
    roots, inner = [], {}
    for pid in candidates:
        outer = top[pid]
        if outer is by_pid[pid]:
            roots.append(outer)
        else:
            inner.setdefault(outer.pid, []).append(by_pid[pid])
    roots.sort(key=_order)
    seen = len(roots)
    roots = roots[:MAX_ROWS]

    budget = MAX_TOTAL_MEMBERS
    built = []
    for root in roots:
        tree = _tree(view, root, candidates[root.pid], children, min(MAX_MEMBERS, budget), None)
        budget -= tree.process_count
        built.append(tree)
    result = []
    for tree in built:
        nested = []
        for entry in sorted(inner.get(tree.pid, ()), key=_order):
            item = _tree(view, entry, candidates[entry.pid], children, min(MAX_MEMBERS, budget),
                         tree.process_key)
            budget -= item.process_count
            nested.append(item)
        result.append(dataclasses.replace(tree, nested=tuple(nested)) if nested else tree)

    reasons = []
    if not view.complete:
        reasons.append("census_incomplete")
    if seen > len(roots):
        reasons.append("row_limit")
    if any(tree.truncated for root in result for tree in (root, *root.nested)):
        reasons.append("member_limit")
    return LocalTrees(True, view.boot_id, tuple(result), seen, excluded,
                      "row_limit" in reasons or "member_limit" in reasons, tuple(reasons))
