"""Agent roots and process trees for the local session tiers. Fake census views and fake procfs only."""

import builtins
import contextlib
import dataclasses
import hashlib
import json
import os
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from delta_resource import local_sessions as trees
from delta_resource import process_monitor as monitor
from delta_resource.process_monitor import CensusView, ViewEntry

BOOT = "00000000-1111-2222-3333-444444444444"
NS = 4026531836
HZ = 100


def entry(pid, ppid=1, start=None, agent=None, *, source="builtin", status=None, user=True, ns=NS,
          cpu=2.0, rss=4096, threads=1, terminal=None, key=None):
    start = 1000 + pid if start is None else start
    key = key or hashlib.sha256(f"{pid}:{start}".encode()).hexdigest()
    status = status or ("matched" if agent else "none")
    return ViewEntry(pid, ppid, start, key, user, ns, agent, status, source if agent else None,
                     cpu, None if cpu is None else cpu / 4, rss, threads, 10, 20, terminal)


def view(entries, *, complete=True, boot_ns=100 * 10**9, ns=NS, boot=BOOT, hz=HZ):
    return CensusView(boot_id=boot, scope="user", monotonic_ns=1, boot_ns=boot_ns,
                      clock_ticks_per_second=hz, logical_cpus=4, pid_namespace=ns, complete=complete,
                      reasons=() if complete else ("pid_limit",),
                      entries=tuple(sorted(entries, key=lambda e: e.pid)))


def pids(tree):
    return [member.pid for member in tree.members]


def reference():
    """local_trees of 0.9.0 (delta_resource/local_sessions.py at tag v0.9.0), verbatim apart from the
    docstrings: the fixed point the current builder is compared with. Never imported by the product."""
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
        cpu_percent_one_core: int
        cpu_percent_machine: int
        rss_bytes: int
        threads_count: int

    @dataclass(frozen=True, slots=True)
    class AgentTree:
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
        available: bool
        boot_id: str | None
        roots: tuple
        seen: int
        excluded: int
        truncated: bool
        reasons: tuple

    def row_key(agent, process_key):
        return f"tree:{agent}:{process_key[:32]}"

    def instance_key(boot_id, process_key, key, source):
        binding = json.dumps([boot_id, process_key, key, source], separators=(",", ":"))
        return hashlib.sha256(binding.encode()).hexdigest()

    def _agent(entry, namespace):
        if (entry.user is not True or entry.pid_namespace != namespace
                or not isinstance(entry.process_key, str) or not _KEY.fullmatch(entry.process_key)):
            return None
        if entry.recognition_source == "builtin" and isinstance(entry.agent_label, str):
            return entry.agent_label
        return "unknown" if entry.recognition_source == "custom" else None

    def _order(entry):
        return entry.start_ticks, entry.pid

    def _outermost(candidates, by_pid):
        top = {}  # pid -> outermost candidate entry at or above it, or None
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
        if view is None or not view.boot_id:
            return LocalTrees(False, view.boot_id if view is not None else None, (), 0, 0, False,
                              ("census_unavailable",))
        entries, namespace = view.entries, view.pid_namespace
        matched = [entry for entry in entries if entry.recognition_status == "matched"]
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

    return local_trees


REFERENCE = reference()


def plain(value):
    """A result as nested tuples of type names, field names and exact values, so that results made
    of the reference's classes and of the product's compare field by field, types included."""
    if dataclasses.is_dataclass(value):
        return type(value).__name__, tuple((name, plain(getattr(value, name)))
                                           for name in value.__dataclass_fields__)
    if isinstance(value, dict):
        return "dict", tuple((plain(key), plain(item)) for key, item in value.items())
    if isinstance(value, (set, frozenset)):
        return type(value).__name__, tuple(sorted(map(repr, value)))
    if isinstance(value, (tuple, list)):
        return type(value).__name__, tuple(map(plain, value))
    return type(value).__name__, value


def record(item):
    """The census's own record of the process a ViewEntry describes."""
    made = monitor._Entry()
    (made.pid, made.ppid, made.start, made.key, made.own, made.namespace, label, status, source,
     made.cpu_rate, made.machine, made.rss, made.threads, made.read, made.write, terminal) = item
    made.identity = {"comm": None, "exe_basename": None, "agent_label": label,
                     "recognition": {"status": status, "source": source, "rule_ids": []}}
    made.rank = {"matched": 0, "ambiguous": 1}.get(status, 2)
    minor = int(terminal[4:]) if terminal else 0
    made.tty = str((minor & 0xFF) | (136 << 8) | ((minor & ~0xFF) << 12)).encode() if terminal else b"0"
    return made


def census_of(table):
    """A real Census whose latest observation is the given view: it holds one record per process
    and nothing else, as after observe()."""
    census = monitor.Census()
    census._namespace = table.pid_namespace
    records = [record(item) for item in table.entries]
    census._latest = (table.boot_id, table.scope, table.monotonic_ns, table.clock_ticks_per_second,
                      table.logical_cpus, records, frozenset(table.reasons), table.boot_ns)
    census._recognised = any(item.rank == 0 for item in records) if table.boot_id else None
    return census


SHAPES = ("small", "small", "small", "small", "mixed", "mixed", "loops", "many roots", "hub", "hubs", "chain")


def random_table(rng, shape):
    """One random process table as a CensusView. Beside ordinary trees every shape has parents
    missing from the table, orphans, children older than their parent, foreign PID namespaces,
    foreign owners, unclear recognitions and missing readings; loops adds parent links that form
    cycles, hub and hubs trees above the member limits, many roots more agents than rows, chain
    a deep line of processes."""
    size = {"small": rng.choice((0, *range(1, 26))), "mixed": rng.randint(30, 200), "loops": rng.randint(2, 60),
            "many roots": rng.randint(120, 260), "hub": rng.randint(130, 400), "hubs": rng.randint(1500, 1900),
            "chain": rng.randint(70, 300)}[shape]
    numbers = sorted(rng.sample(range(2, 40000), size))
    agents = {"small": rng.choice((0, 0.2, 0.6)), "mixed": rng.choice((0, 0.02, 0.2)), "loops": 0.3,
              "many roots": 0.8, "hub": 0.02, "hubs": 0.004, "chain": rng.choice((0.02, 0.2))}[shape]
    spread = rng.choice((0, 0, 3) if shape == "chain" else (0, 3, 1000))  # 0: no child older than its parent
    hubs = rng.sample(numbers, min(size, {"hub": 1, "hubs": 11}.get(shape, 0)))
    entries = []
    for index, pid in enumerate(numbers):
        start = 1000 + (index if shape in ("chain", "hub", "hubs") else 0) + rng.randint(0, spread)
        chance = rng.random()
        if shape == "chain" and index and chance < 0.995:
            parent = numbers[index - 1]
        elif hubs and pid not in hubs and chance < 0.9:
            parent, start = rng.choice(hubs), start + 5000
        elif shape == "loops":
            parent = rng.choice(numbers)  # itself and later processes included
        elif shape == "many roots" and chance < 0.8:
            parent = 1
        elif chance < 0.7 and index:
            parent = numbers[rng.randrange(index)]
        elif chance < 0.8:
            parent = rng.choice(numbers)
        else:
            parent = rng.choice((0, 1, 40000 + rng.randrange(100)))  # no such process in the table
        agent = None
        if pid in hubs or rng.random() < agents:
            agent = rng.choice(("claude", "codex", "gemini", "opencode", "agy"))
        clear = pid in hubs or rng.random() < 0.9
        entries.append(entry(
            pid, parent, start, agent, source="builtin" if clear else rng.choice(("custom", "custom", None)),
            status=None if clear else rng.choice(("matched", "ambiguous", "unavailable", "none")),
            user=pid in hubs or rng.random() < 0.95,
            ns=NS if pid in hubs or rng.random() < 0.93 else rng.choice((NS + 1, None)),
            cpu=rng.choice((None, 0.0, 1.1, 0.7, 33.3)), rss=rng.choice((None, 0, 4096, 12288, 2**62)),
            threads=rng.choice((None, 1, 7)), terminal=rng.choice((None, None, "pts/0", "pts/21", "pts/300")),
            key=None if rng.random() < 0.97 else "not a key"))
    return view(entries, complete=rng.random() < 0.8, boot_ns=rng.choice((100 * 10**9, 100 * 10**9, None)),
                ns=NS if rng.random() < 0.95 else None, boot=BOOT if rng.random() < 0.97 else None,
                hz=rng.choice((HZ, HZ, None)))


def random_tables(count, seed=91):
    """count fixed random tables: (case, shape, view)."""
    rng = random.Random(seed)
    for case in range(count):
        shape = SHAPES[case % len(SHAPES)]
        yield case, shape, random_table(rng, shape)



class TreeTests(unittest.TestCase):
    def local_trees(self, census_view):
        """local_trees of the view: with no system call, and the same as the 0.9.0 builder's
        result, both from the view and from the parent links of a census that holds its table."""
        expected = plain(REFERENCE(census_view))
        result = self.pure(census_view)
        self.assertEqual(plain(result), expected)
        if census_view is not None:
            with census_of(census_view) as census:
                self.assertEqual(plain(self.pure(census.links())), expected)
        return result

    def pure(self, census_view):
        # Pure: no file, procfs, clock or process access of any kind.
        def refuse(*args, **kwargs):
            raise AssertionError("system call")

        with contextlib.ExitStack() as stack:
            for name in ("open", "stat", "lstat", "fstat", "read", "pread", "readlink", "scandir",
                         "listdir", "getuid", "kill"):
                stack.enter_context(patch.object(os, name, refuse))
            for name in ("time", "time_ns", "monotonic", "monotonic_ns", "clock_gettime",
                         "clock_gettime_ns"):
                stack.enter_context(patch.object(time, name, refuse))
            stack.enter_context(patch.object(builtins, "open", refuse))
            return trees.local_trees(census_view)

    def test_one_root(self):
        root = entry(100, start=2000, agent="claude", terminal="pts/3", cpu=10.0, rss=1000, threads=20)
        tool = entry(101, 100, start=2500, cpu=None, rss=200, threads=1)  # first sample: no rate yet
        child = entry(102, 101, start=2600, cpu=3.0, rss=300, threads=2)
        result = self.local_trees(view([root, tool, child, entry(200), entry(201, 200)]))
        self.assertEqual((result.available, result.boot_id, result.seen, result.excluded, result.truncated,
                          result.reasons), (True, BOOT, 1, 0, False, ()))
        tree, = result.roots
        key = f"tree:claude:{root.process_key[:32]}"
        self.assertEqual(
            (tree.pid, tree.start_ticks, tree.process_key, tree.agent, tree.age_seconds, tree.terminal,
             tree.row_key, tree.entry, tree.outer_key, tree.nested),
            (100, 2000, root.process_key, "claude", 80.0, "pts/3", key, root, None, ()))
        self.assertEqual(tree.instance_key, hashlib.sha256(json.dumps(
            [BOOT, root.process_key, key, "process_tree"], separators=(",", ":")).encode()).hexdigest())
        self.assertEqual(tree.instance_key, trees.instance_key(BOOT, root.process_key, key, "process_tree"))
        self.assertEqual(pids(tree), [100, 101, 102])
        self.assertEqual((tree.process_count, tree.cpu_percent_one_core, tree.cpu_percent_machine, tree.rss_bytes,
                          tree.threads_count), (3, 13.0, 3.25, 1500, 23))
        self.assertEqual(tree.missing, trees.Missing(1, 1, 0, 0))  # so the CPU sums are lower bounds
        self.assertEqual((tree.truncated, tree.intact, tree.reasons), (False, True, ("partial_baseline",)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            tree.pid = 1
        # E's interface: any object with these attributes.
        self.assertTrue(all(hasattr(tree, name) for name in ("pid", "start_ticks", "agent", "age_seconds")))

    def test_zero_agents_and_unusable_views(self):
        plain = [entry(pid, pid - 1 if pid > 10 else 1) for pid in range(10, 60)]
        result = self.local_trees(view(plain))
        self.assertEqual((result.available, result.roots, result.seen, result.reasons), (True, (), 0, ()))
        claude = entry(100, agent="claude")
        for unusable in (None, view([claude], boot=None), view([claude], ns=None)):
            result = self.local_trees(unusable)
            self.assertEqual((result.available, result.roots, result.reasons), (False, (), ("census_unavailable",)))
        # An unknown own namespace hides nothing while no process is recognised: no failure then
        # (the census's own gaps still count). A failed observation stays unavailable.
        for complete, reasons in ((True, ()), (False, ("census_incomplete",))):
            result = self.local_trees(view(plain, ns=None, complete=complete))
            self.assertEqual((result.available, result.roots, result.excluded, result.reasons),
                             (True, (), 0, reasons))
        self.assertFalse(self.local_trees(view(plain, boot=None)).available)

    def test_nested_roots(self):
        entries = [
            entry(100, start=1000, agent="claude"),
            entry(101, 100, start=1100),  # bash
            entry(102, 101, start=1200, agent="codex"),  # nested, two levels down
            entry(103, 102, start=1300),
            entry(105, 103, start=1500, agent="claude"),  # nested inside the nested one
            entry(104, 100, start=1400, agent="gemini"),
            entry(300, start=900, agent="opencode"),
            entry(301, 300, start=950, agent="agy"),
            entry(400, start=800, agent="codex", status="ambiguous"),  # several rules: no root
            entry(401, 400, start=850, agent="claude"),  # so this one is
        ]
        result = self.local_trees(view(entries))
        self.assertEqual([tree.pid for tree in result.roots], [401, 300, 100])  # oldest first
        outer = result.roots[2]
        self.assertEqual(pids(outer), [100, 101, 104, 102, 103, 105])
        self.assertEqual([tree.pid for tree in outer.nested], [102, 104, 105])
        codex, gemini, inner = outer.nested
        self.assertEqual((codex.agent, pids(codex), codex.outer_key, codex.nested), ("codex", [102, 103, 105],
                                                                                    outer.process_key, ()))
        self.assertEqual((gemini.agent, pids(gemini)), ("gemini", [104]))
        self.assertEqual((inner.agent, inner.outer_key, pids(inner)), ("claude", outer.process_key, [105]))
        self.assertTrue(codex.row_key.startswith("tree:codex:") and codex.intact)
        self.assertEqual([tree.pid for tree in result.roots[1].nested], [301])
        self.assertEqual(result.roots[1].nested[0].agent, "agy")
        self.assertEqual(result.roots[0].nested, ())
        self.assertEqual(result.seen, 3)

    def test_root_from_a_user_rule_and_unconfirmed_matches(self):
        entries = [entry(100, agent="Local assistant", source="custom"),
                   entry(101, 100),
                   entry(200, agent="claude", status="ambiguous"),
                   entry(300, agent=None, status="unavailable")]
        tree, = self.local_trees(view(entries)).roots
        self.assertEqual((tree.pid, tree.agent, pids(tree)), (100, "unknown", [100, 101]))
        self.assertTrue(tree.row_key.startswith("tree:unknown:"))
        self.assertEqual(tree.entry.agent_label, "Local assistant")  # the caller may show the rule's label

    def test_outside_user_scope_or_namespace_is_no_root(self):
        entries = [entry(100, agent="claude", ns=NS + 1),  # a container's agent
                   entry(101, agent="claude", ns=None),  # namespace unreadable
                   entry(102, agent="codex", user=False),  # another user's (all-readable scope)
                   entry(103, 102, agent="claude"),  # the user's agent below it is a root
                   entry(104, 103, ns=NS + 1),  # a member in another namespace is still a descendant
                   entry(105, agent="claude", key="not-a-key")]
        result = self.local_trees(view(entries))
        self.assertEqual(([tree.pid for tree in result.roots], result.excluded), ([103], 4))
        self.assertEqual(pids(result.roots[0]), [103, 104])

    def test_member_cap_per_tree_and_in_total(self):
        entries = [entry(100, start=1, agent="claude")]
        entries += [entry(pid, 100, start=2) for pid in range(1000, 1200)]
        result = self.local_trees(view(entries))
        tree, = result.roots
        self.assertEqual((tree.process_count, len(tree.members), tree.truncated, tree.intact),
                         (128, 128, True, False))
        self.assertEqual(pids(tree), [100] + list(range(1000, 1127)))  # breadth first, children by PID
        self.assertEqual((tree.rss_bytes, tree.cpu_percent_one_core), (128 * 4096, 256.0))  # over what it has
        self.assertEqual(tree.reasons, ("member_limit",))
        self.assertEqual((result.truncated, result.reasons), (True, ("member_limit",)))
        # Nine full trees: the first eight take all 1,024; the ninth gets no member and no sums.
        entries = []
        for n in range(9):
            root = 10000 * (n + 1)
            entries.append(entry(root, start=n + 1, agent="claude"))
            entries += [entry(root + i, root, start=100) for i in range(1, 128)]
        result = self.local_trees(view(entries))
        counts = [tree.process_count for tree in result.roots]
        self.assertEqual(counts[:8], [128] * 8)
        self.assertEqual(sum(counts), 1024)
        self.assertEqual(counts[8], 0)
        last = result.roots[8]
        self.assertEqual((last.members, last.cpu_percent_one_core, last.rss_bytes, last.threads_count,
                          last.truncated, last.intact, last.reasons),
                         ((), None, None, None, True, False, ("member_limit",)))
        self.assertTrue(all(tree.intact for tree in result.roots[:8]))

    def test_nested_trees_take_only_the_budget_left(self):
        entries = [entry(100, start=1, agent="claude"), entry(101, 100, start=2, agent="codex")]
        entries += [entry(pid, 101, start=3) for pid in range(1000, 1050)]
        with patch.object(trees, "MAX_TOTAL_MEMBERS", 60):  # pure: the reference has its own constant
            tree, = self.pure(view(entries)).roots
        self.assertEqual(tree.process_count, 52)
        nested, = tree.nested
        self.assertEqual((nested.process_count, nested.truncated, nested.reasons), (8, True, ("member_limit",)))
        # Two nested trees: the second gets what the first left, here nothing.
        entries.append(entry(102, 100, start=2, agent="gemini"))
        with patch.object(trees, "MAX_TOTAL_MEMBERS", 60):  # pure: the reference has its own constant
            tree, = self.pure(view(entries)).roots
        self.assertEqual(tree.process_count, 53)
        self.assertEqual([(item.agent, item.process_count) for item in tree.nested], [("codex", 7), ("gemini", 0)])
        self.assertEqual(sum(item.process_count for item in (tree, *tree.nested)), 60)

    def test_missing_values_are_counted_per_value(self):
        # A member with a CPU rate but no machine share (the CPU count changed between readings).
        machine_gap = entry(101, 100)._replace(cpu_percent_machine=None)
        tree, = self.local_trees(view([entry(100, agent="claude", rss=None), machine_gap])).roots
        self.assertEqual(tree.missing, trees.Missing(0, 1, 1, 0))
        self.assertEqual((tree.cpu_percent_one_core, tree.cpu_percent_machine), (4.0, 0.5))
        self.assertEqual(tree.reasons, ("missing_counters",))

    def test_row_cap_keeps_the_oldest_roots(self):
        entries = [entry(pid, start=5000 - pid, agent="claude") for pid in range(100, 170)]
        result = self.local_trees(view(entries))
        self.assertEqual(len(result.roots), 64)
        self.assertEqual((result.seen, result.truncated, result.reasons), (70, True, ("row_limit",)))
        self.assertEqual([tree.pid for tree in result.roots], list(range(169, 105, -1)))
        # A new agent does not displace a row.
        young = self.local_trees(view(entries + [entry(50, start=9000, agent="codex")]))
        self.assertEqual([tree.pid for tree in young.roots], [tree.pid for tree in result.roots])

    def test_member_exit_between_observations(self):
        root = entry(100, start=1000, agent="claude")
        first = self.local_trees(view([root, entry(101, 100), entry(102, 101), entry(103, 102)])).roots[0]
        # 102 exits; its child is adopted by init and leaves the tree; 104 is new and has no rate yet.
        second = self.local_trees(view([root, entry(101, 100), entry(103, 1), entry(104, 100, cpu=None)])).roots[0]
        self.assertEqual((pids(first), pids(second)), ([100, 101, 102, 103], [100, 101, 104]))
        self.assertEqual((first.row_key, first.instance_key), (second.row_key, second.instance_key))
        self.assertEqual((second.cpu_percent_one_core, second.missing.cpu_percent_one_core), (4.0, 1))
        self.assertIn("partial_baseline", second.reasons)
        self.assertTrue(second.intact)  # a lower bound, flagged; the tree itself is whole

    def test_child_older_than_its_parent_is_no_member(self):
        entries = [entry(100, start=1000, agent="claude"),
                   entry(101, 100, start=900),  # its recorded parent PID now names a younger process
                   entry(102, 101, start=950),
                   entry(103, 100, start=1000),  # same start tick as its parent: a member
                   entry(50, 100, start=10, agent="codex")]  # older agent: its own root, not nested
        result = self.local_trees(view(entries))
        self.assertEqual([tree.pid for tree in result.roots], [50, 100])
        tree = result.roots[1]
        self.assertEqual((pids(tree), tree.nested, tree.reasons, tree.intact),
                         ([100, 103], (), ("member_changed",), True))
        # A cycle of equal start ticks ends the walk instead of looping.
        cycle = [entry(100, 102, start=7, agent="claude"), entry(101, 100, start=7), entry(102, 101, start=7)]
        tree, = self.local_trees(view(cycle)).roots
        self.assertEqual((pids(tree), tree.reasons), ([100, 101, 102], ("member_changed",)))

    def test_pid_reuse_of_a_root_is_a_new_instance(self):
        before = self.local_trees(view([entry(100, start=1000, agent="claude")])).roots[0]
        after = self.local_trees(view([entry(100, start=7000, agent="claude")])).roots[0]
        self.assertEqual(before.pid, after.pid)
        self.assertNotEqual(before.process_key, after.process_key)
        self.assertNotEqual(before.row_key, after.row_key)
        self.assertNotEqual(before.instance_key, after.instance_key)
        self.assertEqual((before.age_seconds, after.age_seconds), (90.0, 30.0))
        # The same instance in another boot is another instance too.
        again = self.local_trees(view([entry(100, start=1000, agent="claude")], boot="b" * 8)).roots[0]
        self.assertEqual(again.row_key, before.row_key)
        self.assertNotEqual(again.instance_key, before.instance_key)

    def test_incomplete_census_and_missing_counters(self):
        entries = [entry(100, agent="claude", rss=None), entry(101, 100, threads=None, cpu=None)]
        result = self.local_trees(view(entries, complete=False))
        tree, = result.roots
        self.assertEqual((tree.intact, tree.reasons),
                         (False, ("census_incomplete", "partial_baseline", "missing_counters")))
        self.assertEqual((tree.rss_bytes, tree.threads_count, tree.missing), (4096, 1, trees.Missing(1, 1, 1, 1)))
        self.assertEqual((result.reasons, result.truncated), (("census_incomplete",), False))
        alone = self.local_trees(view([entry(100, agent="claude", cpu=None, rss=None, threads=None)])).roots[0]
        self.assertEqual((alone.cpu_percent_one_core, alone.cpu_percent_machine, alone.rss_bytes,
                          alone.threads_count, alone.process_count), (None, None, None, None, 1))
        huge = self.local_trees(view([entry(100, agent="claude", rss=2**63), entry(101, 100, rss=2**63)]))
        self.assertIsNone(huge.roots[0].rss_bytes)
        self.assertIn("missing_counters", huge.roots[0].reasons)

    def test_age_comes_from_the_view_clock(self):
        claude = entry(100, start=4000, agent="claude")
        for boot_ns, hz, expected in ((100 * 10**9, HZ, 60.0), (None, HZ, None), (100 * 10**9, None, None),
                                      (30 * 10**9, HZ, 0.0)):
            tree, = self.local_trees(view([claude], boot_ns=boot_ns, hz=hz)).roots
            self.assertEqual(tree.age_seconds, expected)

    def test_thousands_of_plain_processes_and_a_deep_chain(self):
        # 4,000 processes in one chain: ancestry is resolved once per process, without recursion.
        entries = [entry(pid, pid - 1 if pid > 2 else 1, start=pid) for pid in range(2, 4002)]
        for pid in range(500, 4002, 500):
            entries[pid - 2] = entries[pid - 2]._replace(agent_label="claude", recognition_status="matched",
                                                         recognition_source="builtin")
        result = self.local_trees(view(entries))
        root, = result.roots
        self.assertEqual((root.pid, root.process_count, root.truncated), (500, 128, True))
        self.assertEqual([tree.pid for tree in root.nested], list(range(1000, 4002, 500)))
        # The root's 128 members, then each nested tree's own subtree (the last one is short).
        self.assertEqual([tree.process_count for tree in root.nested], [128] * 6 + [2])
        many = self.local_trees(view([entry(pid, 1) for pid in range(2, 4002)]))
        self.assertEqual((many.roots, many.seen), ((), 0))


class EquivalenceTests(unittest.TestCase):
    """The builder against the 0.9.0 one (REFERENCE) on random process tables from a fixed seed."""

    def test_random_tables(self):
        met = dict.fromkeys((
            "no process", "no root", "unavailable", "row limit", "member limit", "no budget left", "nested root",
            "nested below nested", "orphan", "loop", "older child", "foreign namespace", "excluded",
            "own namespace unknown", "incomplete", "deep tree"), 0)
        for case, shape, table in random_tables(440):
            with self.subTest(case=case, shape=shape), census_of(table) as census:
                expected = REFERENCE(table)
                self.assertEqual(plain(trees.local_trees(table)), plain(expected))
                links = census.links()
                result = trees.local_trees(links)
                self.assertEqual(plain(result), plain(expected))
                self.assertEqual(census.view().entries, table.entries)  # the fixture is the table
                built = [tree for root in result.roots for tree in (root, *root.nested)]
                # Entries of the view, never the census's own records.
                self.assertEqual({type(item) for tree in built for item in (tree.entry, *tree.members)},
                                 {ViewEntry} if built else set())
                # Full entries only for recognised processes and members of trees.
                wanted = {item.pid for item in table.entries if item.recognition_status == "matched"}
                wanted.update(item.pid for tree in built for item in tree.members)
                self.assertEqual(set(links._made), wanted if table.boot_id else set())
            self.count(met, table, expected)
        self.assertGreaterEqual(min(met.values()), 5, met)  # every hard case was among the tables

    @staticmethod
    def count(met, table, result):
        by_pid = {item.pid: item for item in table.entries}
        built = [tree for root in result.roots for tree in (root, *root.nested)]
        members = {item.pid: item for tree in built for item in tree.members}
        outer = {item.pid for tree in built for item in tree.members[1:]}

        def loops(item):
            seen = set()
            while item is not None and item.pid not in seen:
                seen.add(item.pid)
                item = by_pid.get(item.ppid)
            return item is not None

        def depth(tree):
            levels = {tree.pid: 0}
            for item in tree.members[1:]:
                levels[item.pid] = levels[item.ppid] + 1
            return max(levels.values())

        for name, true in (
                ("no process", not table.entries),
                ("no root", result.available and not result.roots),
                ("unavailable", not result.available),
                ("row limit", "row_limit" in result.reasons),
                ("member limit", any(tree.process_count == 128 and tree.truncated for tree in built)),
                ("no budget left", any(not tree.members for tree in built)),
                ("nested root", any(root.nested for root in result.roots)),
                ("nested below nested", any(set(pids(tree)[1:]) & {other.pid for other in root.nested}
                                            for root in result.roots for tree in root.nested)),
                ("orphan", any(root.entry.ppid not in by_pid for root in result.roots)),
                ("loop", any(loops(item) for item in members.values())),
                ("older child", any("member_changed" in tree.reasons for tree in built)),
                ("foreign namespace", any(item.pid in outer and item.pid_namespace not in (None, NS)
                                          for item in members.values())),
                ("excluded", result.excluded > 0),
                ("own namespace unknown", not result.available and table.boot_id is not None),
                ("incomplete", bool(built) and not table.complete),
                ("deep tree", any(tree.members and depth(tree) >= 100 for tree in built))):
            met[name] += true


class CensusTreeTests(unittest.TestCase):
    """The tree function over a real census view of a fake procfs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name) / "proc"
        boot = self.proc / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text(BOOT)
        (self.proc / "self/ns").mkdir(parents=True)
        (self.proc / "self/ns/pid").symlink_to("pid:[7]")
        self.enterContext(patch.object(monitor.os, "cpu_count", return_value=4))
        self.enterContext(patch.object(monitor.os, "sysconf", side_effect={
            "SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.__getitem__))
        self.clock = self.enterContext(patch.object(monitor.time, "monotonic_ns", return_value=10**9))
        self.enterContext(patch.object(monitor.time, "clock_gettime_ns", return_value=50 * 10**9))
        self.census = monitor.Census(proc_root=self.proc)
        self.addCleanup(self.census.close)

    def node(self, pid, *, comm="app", parent=1, start=50, user=90, tty=0, namespace=7, nspid=None,
             dumpable=True):
        directory = self.proc / str(pid)
        (directory / "ns").mkdir(parents=True, exist_ok=True)
        (directory / "ns").chmod(0o755)
        for link, value in (("ns/pid", f"pid:[{namespace}]"), ("exe", f"/x/{comm}")):
            (directory / link).unlink(missing_ok=True)
            (directory / link).symlink_to(value)
        fields = ["0"] * 22
        fields[:2] = ["S", str(parent)]
        fields[4] = str(tty)
        fields[11:13] = [str(user), "10"]
        fields[17], fields[19], fields[21] = "3", str(start), "4"
        (directory / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
        (directory / "status").write_text("Uid:" + f"\t{os.getuid()}" * 4 + "\n"
                                          + ("" if nspid is None else f"NSpid:\t{nspid}\n"))
        (directory / "io").write_text("read_bytes: 1\nwrite_bytes: 2\n")
        if not dumpable:
            # What the kernel denies to the owner of a non-dumpable process: the ns/pid and exe
            # links (the exe link is simply absent here) and the io counters.
            (directory / "exe").unlink()
            (directory / "io").unlink()
            (directory / "ns").chmod(0o600)  # no search permission: readlink fails with EACCES
            self.addCleanup((directory / "ns").chmod, 0o755)

    def observe(self):
        self.clock.return_value += 2 * 10**9
        self.census.observe()
        result = trees.local_trees(self.census.links())
        self.assertEqual(plain(result), plain(REFERENCE(self.census.view())))
        return result

    def test_census_view_to_trees(self):
        self.node(100, comm="claude", start=1000, tty=34837)
        self.node(101, parent=100, start=1100)
        self.node(102, comm="agy", parent=101, start=1200)
        self.node(200, comm="codex", start=900, namespace=8)  # another PID namespace
        first = self.observe()
        tree, = first.roots
        self.assertEqual((tree.pid, tree.agent, tree.terminal, tree.age_seconds, pids(tree)),
                         (100, "claude", "pts/21", 40.0, [100, 101, 102]))
        self.assertEqual(first.excluded, 1)
        self.assertEqual((tree.cpu_percent_one_core, tree.reasons), (None, ("partial_baseline",)))
        self.assertEqual([nested.agent for nested in tree.nested], ["agy"])
        self.node(101, parent=100, start=1100, user=190)
        second = self.observe().roots[0]
        self.assertEqual((second.cpu_percent_one_core, second.reasons, second.row_key),
                         (50.0, (), tree.row_key))
        # PID reuse: a new claude at PID 100 is a new row instance.
        (self.proc / "100").rename(self.proc.parent / "old")
        self.node(100, comm="claude", start=3000)
        result = self.observe()
        # The old children are older than the new PID 100: no members of it. agy is a root now.
        self.assertEqual([(tree.pid, tree.agent) for tree in result.roots], [(102, "agy"), (100, "claude")])
        third = result.roots[1]
        self.assertEqual((pids(third), third.reasons), ([100], ("member_changed", "partial_baseline")))
        self.assertNotEqual((third.process_key, third.row_key, third.instance_key),
                            (tree.process_key, tree.row_key, tree.instance_key))
        self.assertEqual((third.age_seconds, third.cpu_percent_one_core), (20.0, None))

    def test_a_non_dumpable_agent_is_a_root(self):
        (self.proc / "self/status").write_text("Name:\tmonitor\nNSpid:\t4242\n")
        self.node(300, comm="codex", start=1000, nspid="300", dumpable=False)
        self.node(301, parent=300, start=1100, nspid="301", dumpable=False)
        self.node(302, parent=301, start=1200)
        # In a child PID namespace (two NSpid values): its namespace stays unknown.
        self.node(400, comm="codex", start=1000, nspid="400\t1", dumpable=False)
        self.node(401, parent=400, start=1100)
        self.observe()
        self.node(300, comm="codex", start=1000, user=290, nspid="300", dumpable=False)
        result = self.observe()
        tree, = result.roots
        self.assertEqual((tree.pid, tree.agent, pids(tree), result.excluded), (300, "codex", [300, 301, 302], 1))
        self.assertEqual(tree.entry.pid_namespace, 7)
        self.assertEqual((tree.cpu_percent_one_core, tree.rss_bytes, tree.threads_count, tree.reasons),
                         (100.0, 3 * 4 * 4096, 9, ()))
        self.assertEqual([member.read_bytes for member in tree.members], [None, None, 1])
        self.assertEqual({e.pid: e.pid_namespace for e in self.census.view().entries},
                         {300: 7, 301: 7, 302: 7, 400: None, 401: 7})


if __name__ == "__main__":
    unittest.main()
