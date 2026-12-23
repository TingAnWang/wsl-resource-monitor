"""Differential tests for the hot-path pass: each changed function against a pinned
copy of the implementation it replaced (commit 924f088), on generated inputs, on
fake procfs trees and on this machine's /proc.

The suite runs WSL_RESOURCE_DIFF_INPUTS generated inputs per parser (default
20,000). The equivalence runs of the hot-path report use 200,000 or more.
"""

import os
import random
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

from wsl_resource import process_monitor as pm
from wsl_resource import session_monitor as sm

try:
    from .test_scenarios import switch
except ImportError:
    from test_scenarios import switch


INPUTS = int(switch("DIFF_INPUTS", "20000"))
REPORT = switch("DIFF_REPORT")
TREES = max(50, INPUTS // 100)
UID = os.getuid()


# --- Pinned session_monitor code from 924f088 (verbatim apart from names) ----------------

def old_s_read(directory, name, limit=8192):
    with old_s_stream(directory, name) as stream:
        value = stream.read(limit + 1)
        if len(value) > limit:
            raise ValueError("procfs entry too large")
        return value


def old_s_stream(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("invalid procfs entry")
    return os.fdopen(fd, "rb")


def old_s_uint(raw):
    if not re.fullmatch(rb"[0-9]{1,20}", raw):
        return None
    value = int(raw)
    return value if value < 2**64 else None


def old_s_stat(directory, pid):
    data = old_s_read(directory, "stat")
    head, _, tail = data.rpartition(b") ")
    ident, _, comm = head.partition(b" (")
    f = tail.split()
    if old_s_uint(ident) != pid or len(f) < 20 or not comm:
        raise ValueError("invalid process stat")
    if f[0] in (b"Z", b"X", b"x"):
        raise ProcessLookupError
    parent, start = old_s_uint(f[1]), old_s_uint(f[19])
    if parent is None or not start or pid == parent:
        raise ValueError("invalid process identity")
    return sm._Process(pid, parent, start, sm._AGENTS.get(comm)), f


def old_s_namespace(path, directory=None):
    match = re.fullmatch(r"pid:\[([0-9]{1,20})\]", os.readlink(path, dir_fd=directory))
    if not match or not 0 < int(match[1]) < 2**64:
        raise ValueError("invalid PID namespace")
    return int(match[1])


def old_s_open_pid(proc, pid):
    fd = os.open(proc / str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if os.fstat(fd).st_uid != os.getuid():
        os.close(fd)
        return None
    return fd


def old_s_environment(directory):
    fields = {}
    pending = b""
    total = 0
    with old_s_stream(directory, "environ") as stream:
        while chunk := stream.read(4096):
            total += len(chunk)
            if total > 128 * 1024:
                raise ValueError("oversize environment")
            *entries, pending = (pending + chunk).split(b"\0")
            for entry in entries:
                key, _, value = entry.partition(b"=")
                if key in sm._ENV_KEYS:
                    if key in fields or len(value) > 1024:
                        raise ValueError("ambiguous Orca identity")
                    fields[key] = value.decode("utf-8")
    if pending:
        raise ValueError("incomplete environment")
    return fields


def old_s_check_uid(directory):
    uid = str(os.getuid()).encode()
    uids = [l.split()[1:] for l in old_s_read(directory, "status").splitlines() if l.startswith(b"Uid:")]
    if uids != [[uid] * 4]:
        raise ValueError("uid changed")


def old_s_census(proc):
    processes, matches, unreadable = {}, defaultdict(list), set()
    with os.scandir(proc) as entries:
        count = candidates = 0
        for entry in entries:
            if not re.fullmatch(r"[0-9]{1,10}", entry.name):
                continue
            count += 1
            if count > sm._MAX_PIDS:
                raise OverflowError
            pid = int(entry.name)
            try:
                if entry.stat(follow_symlinks=False).st_uid != os.getuid():
                    continue
                fd = old_s_open_pid(proc, pid)
                if fd is None:
                    continue
                try:
                    item, _ = old_s_stat(fd, pid)
                    processes[pid] = item
                    if item.agent:
                        candidates += 1
                        if candidates > sm._MAX_ROOTS:
                            raise OverflowError
                        try:
                            old_s_check_uid(fd)
                            env = old_s_environment(fd)
                        except (OSError, ValueError):
                            unreadable.add(item.agent)
                            continue
                        matches[env.get(b"ORCA_TERMINAL_HANDLE") or None].append((item, env))
                finally:
                    os.close(fd)
            except (ProcessLookupError, FileNotFoundError):
                continue
    children = defaultdict(list)
    for item in processes.values():
        children[item.ppid].append(item)
    return processes, children, matches, unreadable


def old_s_cgroup(directory):
    import hashlib
    group = old_s_read(directory, "cgroup").rstrip(b"\n")
    if not group.startswith(b"0::/") or b"\n" in group or b"\0" in group:
        raise ValueError("invalid cgroup")
    return hashlib.sha256(group).hexdigest()


def old_s_sample(proc, item, namespace, expected_env=None):
    fd = old_s_open_pid(proc, item.pid)
    if fd is None:
        raise ValueError("uid changed")
    try:
        if old_s_namespace("ns/pid", fd) != namespace:
            raise ChildProcessError
        group = old_s_cgroup(fd)
        identity, f = old_s_stat(fd, item.pid)
        if identity != item:
            raise ProcessLookupError
        old_s_check_uid(fd)
        if expected_env is not None and old_s_environment(fd) != expected_env:
            raise ValueError("identity changed")
        if (old_s_cgroup(fd) != group or old_s_namespace("ns/pid", fd) != namespace
                or old_s_stat(fd, item.pid)[0] != item or os.fstat(fd).st_uid != os.getuid()):
            raise ProcessLookupError
        user, system, threads = old_s_uint(f[11]), old_s_uint(f[12]), old_s_uint(f[17])
        rss = old_s_uint(f[21]) if len(f) > 21 else None
        cpu = user + system if user is not None and system is not None else None
        rss_bytes = rss * os.sysconf("SC_PAGE_SIZE") if rss is not None else None
        return {
            "pid": item.pid, "start_ticks": item.start, "cgroup_id": group,
            "cpu_ticks": cpu if cpu is not None and cpu < 2**64 else None,
            "threads_count": threads if threads and threads < 2**32 else None,
            "rss_bytes": rss_bytes if rss_bytes is not None and rss_bytes < 2**64 else None,
        }
    finally:
        os.close(fd)


# --- Generators ---------------------------------------------------------------------------

DIGIT_EDGES = [b"", b"0", b"00", b"1", b"01", b"007", b"9" * 19, b"9" * 20, b"9" * 21, b"1" + b"0" * 19,
               str(2**64 - 1).encode(), str(2**64).encode(), str(2**64 + 1).encode(), b"0" * 20 + b"1",
               b"0" * 20, b"0" * 21, str(2**31 - 1).encode(), str(2**31).encode(), str(2**32).encode(),
               str(2**32 - 1).encode(), b"-1", b"+1", b"-0", b" 1", b"1 ", b"1\n", b"\t1", b"1_0", b"1e3",
               b"0x10", b"\xd9\xa3", "\u0663".encode(), "\uff11".encode(), b"\xb2", b"\xb9", "²".encode(),
               b"\x00", b"1\x00", b"12a", b"a12", b"\xff\xfe"]


def number(rng):
    roll = rng.random()
    if roll < 0.25:
        return rng.choice(DIGIT_EDGES)
    if roll < 0.55:
        return str(rng.randrange(0, 10 ** rng.randint(1, 22))).encode()
    if roll < 0.65:
        return b"0" * rng.randint(1, 4) + str(rng.randrange(10**6)).encode()
    if roll < 0.75:
        return b"-" + str(rng.randrange(10**6)).encode()
    if roll < 0.85:
        return bytes(rng.choice(b"0123456789") for _ in range(rng.randint(15, 25)))
    alphabet = b"0123456789 -+_\t\n\r\x0b\x0cxX\xd9\xa3\xb2\xff"
    return bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 8)))


def stat_record(rng, pid, real=None):
    """A /proc/PID/stat line, valid or damaged."""
    if real is not None and rng.random() < 0.3:
        data = bytearray(real)
        for _ in range(rng.randint(0, 3)):
            if data:
                i = rng.randrange(len(data))
                data[i:i + rng.randint(0, 3)] = bytes(rng.randrange(256) for _ in range(rng.randint(0, 3)))
        return bytes(data)
    comm = rng.choice([b"codex", b"claude", b"gemini", b"opencode", b"bash", b"a ) b", b"x (y", b"",
                       b") ", b"(", "\u00e9t\u00e9".encode(), b"\xff\xfe", b"codex ", b"Codex",
                       bytes(rng.randrange(1, 256) for _ in range(rng.randint(0, 20)))])
    ident = rng.choice([str(pid).encode()] * 6 + [number(rng), b"0" + str(pid).encode(), b""])
    state = rng.choice([b"S", b"R", b"D", b"Z", b"X", b"x", b"I", b"t", b"T", b"W", b"P", b"K",
                        b"SS", b"", b"1", b"\xc3\x89", b"s", bytes([rng.randrange(256)]),
                        bytes([rng.randrange(256)]), bytes([rng.randrange(256)]) + b"S"])
    count = rng.choice([52, 52, 52, 49, 44, 22, 21, 20, 19, 0, 1, rng.randint(0, 60)])
    fields = [number(rng) if rng.random() < 0.15 else str(rng.randrange(10**6)).encode()
              for _ in range(count)]
    if fields:
        fields[0] = state
    if count > 1 and rng.random() < 0.6:
        fields[1] = rng.choice([str(rng.randrange(1, 5000)).encode(), str(pid).encode(), b"0",
                                str(2**31).encode(), number(rng)])
    if count > 19 and rng.random() < 0.6:
        fields[19] = rng.choice([str(rng.randrange(1, 10**9)).encode(), b"0", number(rng)])
    sep = rng.choice([b" ", b" ", b" ", b"  ", b"\t", b" \x0b"])
    line = ident + b" (" + comm + b") " + sep.join(f for f in fields if f) + rng.choice(
        [b"\n", b"", b" \n", b"\n\n", b"\r\n"])
    roll = rng.random()
    if roll < 0.05:
        line = line[:rng.randrange(len(line) + 1)]  # truncated
    elif roll < 0.07:
        line = line + b"x" * rng.randint(1, 9000)  # oversize tail
    elif roll < 0.08:
        line = b""
    return line


def real_records(names=("stat", "io", "status")):
    """Files of this machine's /proc for processes this user may read."""
    found = defaultdict(list)
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        for name in names:
            try:
                with open(f"/proc/{entry}/{name}", "rb") as stream:
                    found[name].append((int(entry), stream.read(16384)))
            except OSError:
                pass
    return found


def outcome(call, *args):
    try:
        return "ok", call(*args)
    except OSError as error:  # type and errno: the message names a path, which differs by tree
        return type(error).__name__, error.errno
    except Exception as error:  # type and message
        return type(error).__name__, str(error)


# --- Session scan -------------------------------------------------------------------------

class SessionParsers(unittest.TestCase):
    def test_uint_matches_pinned(self):
        rng = random.Random(11)
        inputs = DIGIT_EDGES + [number(rng) for _ in range(INPUTS)]
        inputs += [bytes([b]) for b in range(256)] + [bytes([a, b]) for a in range(48, 58) for b in range(256)]
        mismatches = [raw for raw in inputs if outcome(sm._uint, raw) != outcome(old_s_uint, raw)]
        self.assertEqual(mismatches[:5], [])
        self.assertGreaterEqual(len(inputs), INPUTS)

    def test_stat_parse_matches_pinned(self):
        rng = random.Random(12)
        reals = real_records(("stat",))["stat"]
        record = [b""]
        # Both readers are replaced by the generated record: only the parse is compared here.
        with mock.patch.object(sm, "_read", lambda *_: record[0]), \
                mock.patch.object(sys.modules[__name__], "old_s_read", lambda *_: record[0]):
            count = 0
            for pid, raw in reals:
                record[0] = raw
                self.assertEqual(outcome(sm._stat, None, pid), outcome(old_s_stat, None, pid))
                count += 1
            for _ in range(INPUTS):
                pid = rng.choice([1, 7, 42, 999, 4194304, 2**31 - 1, rng.randrange(1, 10**6)])
                real = rng.choice(reals)[1] if reals else None
                record[0] = stat_record(rng, pid, real)
                new, old = outcome(sm._stat, None, pid), outcome(old_s_stat, None, pid)
                self.assertEqual(new, old, record[0])
                count += 1
        self.assertGreater(count, INPUTS)

    def test_read_matches_pinned(self):
        rng = random.Random(13)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            names = []
            sizes = [0, 1, 63, 64, 65, 100, 1023, 1024, 1025, 4095, 4096, 4097, 8191, 8192, 8193, 8194,
                     12288, 16383, 16384, 16385, 20000]
            for i in range(max(40, INPUTS // 1000)):
                size = rng.choice(sizes) if i % 2 else rng.randint(0, 20000)
                (base / f"f{i}").write_bytes(bytes(rng.randrange(256) for _ in range(size)))
                names.append(f"f{i}")
            (base / "dir").mkdir()
            os.mkfifo(base / "fifo")
            (base / "link").symlink_to(base / "f0")
            (base / "dangling").symlink_to(base / "missing")
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(base / "sock"))
            self.addCleanup(sock.close)
            (base / "locked").write_bytes(b"x")
            os.chmod(base / "locked", 0)
            names += ["dir", "fifo", "link", "dangling", "sock", "missing", "locked"]
            directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
            try:
                limits = [0, 1, 63, 64, 100, 1024, 4096, 8191, 8192, 8193, 16384]
                count = 0
                while count < INPUTS:
                    name = rng.choice(names)
                    limit = rng.choice(limits) if rng.random() < 0.7 else rng.randint(0, 21000)
                    self.assertEqual(outcome(sm._read, directory, name, limit),
                                     outcome(old_s_read, directory, name, limit), (name, limit))
                    count += 1
            finally:
                os.close(directory)

    def test_read_matches_pinned_on_live_proc(self):
        child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.05)
        fd = os.open(f"/proc/{child.pid}", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in ("stat", "status", "cgroup", "environ", "cmdline", "io", "limits", "missing"):
                for limit in (8192, 64, 1):
                    self.assertEqual(outcome(sm._read, fd, name, limit), outcome(old_s_read, fd, name, limit))
        finally:
            os.close(fd)


class FakeTree:
    """A random fake /proc. Built twice from one seed so each implementation scans its own copy."""

    KINDS = ("plain", "plain", "plain", "agent", "agent", "zombie", "missing_stat", "vanish",
             "foreign_open", "leading_zero", "long_name", "word", "bad_status", "bad_env", "big_env", "dup_env",
             "partial_env", "env_missing", "status_oversize")
    # Each of these fails the whole scan in both implementations (bad_stat unless the generated
    # record happens to be valid or a zombie): at most one per tree.
    FATAL = ("bad_stat", "bad_stat", "oversize_stat", "stat_dir", "stat_fifo", "stat_link", "file", "link", "locked")

    def __init__(self, seed, cap=False):
        self.rng = random.Random(seed)
        rng = self.rng
        self.entries = []
        kinds = [rng.choice(self.KINDS) for _ in range(rng.randint(0, 40))]
        if rng.random() < 0.3:
            kinds.insert(rng.randint(0, len(kinds)), rng.choice(self.FATAL))
        for kind in kinds:
            self.entries.append((rng.randrange(2, 4000), kind, rng.random(), rng.randrange(1, 4000)))
        self.max_pids = rng.choice([sm._MAX_PIDS, 10, 25]) if cap else sm._MAX_PIDS
        self.max_roots = rng.choice([sm._MAX_ROOTS, 2, 5]) if cap else sm._MAX_ROOTS
        self.seed = seed

    def build(self, root):
        rng = random.Random(self.seed * 7919 + 1)
        vanish, foreign = set(), set()
        for pid, kind, roll, ppid in self.entries:
            name = str(pid)
            if kind == "leading_zero":
                name = "0" + name
            elif kind == "long_name":
                name = "1" * 11
            elif kind == "word":
                name = rng.choice(["self", "net", "1a", "a1", "", "x"]) or "y"
            path = root / name
            if path.exists() or path.is_symlink():
                continue
            if kind == "file":
                path.write_bytes(b"1 (x) S")
                continue
            if kind == "link":
                path.symlink_to(root)
                continue
            path.mkdir()
            comm = rng.choice(["codex", "claude", "gemini", "opencode"]) if kind.endswith(
                ("agent", "env", "status", "oversize", "missing")) else rng.choice(["bash", "node", "a ) b"])
            fields = ["S", str(ppid if ppid != pid else ppid + 1)] + [str(rng.randrange(10**6)) for _ in range(50)]
            fields[19] = str(rng.randrange(1, 10**8))
            if kind == "zombie":
                fields[0] = rng.choice(["Z", "X", "x"])
            record = f"{pid} ({comm}) {' '.join(fields)}\n".encode()
            if kind == "bad_stat":
                record = stat_record(rng, pid)
            elif kind == "oversize_stat":
                record = record + b"0" * 9000
            if kind == "stat_dir":
                (path / "stat").mkdir()
            elif kind == "stat_fifo":
                os.mkfifo(path / "stat")
            elif kind == "stat_link":
                (path / "stat").symlink_to(root / "x")
            elif kind != "missing_stat":
                (path / "stat").write_bytes(record)
            uid = UID if kind != "bad_status" else UID + 1
            status = f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nGid:\t1\t1\t1\t1\n".encode()
            if kind == "status_oversize":
                status += b"x" * 9000
            (path / "status").write_bytes(status)
            env = f"A=1\0ORCA_TERMINAL_HANDLE=term_{rng.randrange(3)}\0ORCA_PANE_KEY=tab:x\0".encode()
            if kind == "big_env":
                env = b"A=" + b"x" * (130 * 1024) + b"\0"
            elif kind == "dup_env":
                env += b"ORCA_PANE_KEY=again\0"
            elif kind == "partial_env":
                env += b"TAIL=1"
            elif kind == "bad_env":
                env += b"ORCA_WORKTREE_ID=\xff\xfe\0"
            if kind != "env_missing":
                (path / "environ").write_bytes(env)
            (path / "cgroup").write_bytes(b"0::/user.slice/x\n")
            (path / "ns").mkdir()
            (path / "ns/pid").symlink_to("pid:[4026531836]")
            if kind == "locked":
                os.chmod(path, 0)
            elif kind == "vanish":
                vanish.add(name)
            elif kind == "foreign_open":
                foreign.add(name)
        return vanish, foreign

    def run(self, scan, root, extra=()):
        vanish, foreign = self.build(root)
        real_open, real_fstat = os.open, os.fstat

        def fake_open(path, flags, mode=0o777, *, dir_fd=None):
            name = os.fspath(path).rsplit("/", 1)[-1]
            if flags & os.O_DIRECTORY and name in vanish:
                shutil.rmtree(root / name)  # gone between the listing and the open
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def fake_fstat(fd):
            info = real_fstat(fd)
            if stat.S_ISDIR(info.st_mode) and os.readlink(f"/proc/self/fd/{fd}").rsplit("/", 1)[-1] in foreign:
                # The by-name stat saw the user's directory; the opened one belongs to another user.
                values = list(info[:10])
                values[4] = UID + 1
                return os.stat_result(values)
            return info

        with mock.patch.object(os, "open", fake_open), mock.patch.object(os, "fstat", fake_fstat), \
                mock.patch.object(sm, "_MAX_PIDS", self.max_pids), mock.patch.object(sm, "_MAX_ROOTS", self.max_roots):
            return outcome(scan, *((root,) + tuple(extra)))


def flat_census(result):
    kind, value = result
    if kind != "ok":
        return result
    processes, children, matches, unreadable = value
    return (list(processes.items()), {k: list(v) for k, v in children.items()},
            {k: list(v) for k, v in matches.items()}, set(unreadable))


class SessionCensus(unittest.TestCase):
    def tree_pair(self, seed, cap=False):
        tree = FakeTree(seed, cap)
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            try:
                old = tree.run(old_s_census, Path(a))
                new = tree.run(sm._census, Path(b))
            finally:
                for tmp in (a, b):
                    for path in Path(tmp).iterdir():
                        if not path.is_symlink():
                            os.chmod(path, 0o755)
        return flat_census(old), flat_census(new)

    def test_census_matches_pinned_on_fake_trees(self):
        kinds = defaultdict(int)
        for seed in range(TREES):
            old, new = self.tree_pair(seed, cap=seed % 3 == 0)
            self.assertEqual(new, old, seed)
            kinds[old[0] if isinstance(old[0], str) else "ok"] += 1
        self.assertGreater(kinds["ok"], TREES // 3, dict(kinds))  # most trees scan; the rest fail alike
        if REPORT:
            print("\nsession census trees:", TREES, dict(kinds), file=sys.stderr)

    def test_census_matches_pinned_on_live_proc(self):
        # Back to back on this machine's /proc, with zombies and exiting children; compared on
        # the PIDs present in both.
        zombies = [subprocess.Popen(["true"], stdin=subprocess.DEVNULL) for _ in range(3)]
        self.addCleanup(lambda: [z.wait() for z in zombies])
        time.sleep(0.1)
        for first, second in ((old_s_census, sm._census), (sm._census, old_s_census)):
            a, b = first(Path("/proc")), second(Path("/proc"))
            stable = a[0].keys() & b[0].keys()
            self.assertGreater(len(stable), 5)
            self.assertEqual({p: a[0][p] for p in stable}, {p: b[0][p] for p in stable})
            self.assertTrue(all(z.pid not in stable for z in zombies))
            self.assertEqual(a[3], b[3])

    def test_sample_matches_pinned_on_fake_trees(self):
        compared = 0
        for seed in range(TREES):
            tree = FakeTree(10**6 + seed)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                vanish, foreign = tree.build(root)
                kind, census = outcome(old_s_census, root)
                if kind != "ok":
                    continue
                for item in census[0].values():
                    for env in (None, {}, {b"ORCA_PANE_KEY": "tab:x"}):
                        for namespace in (4026531836, 1):
                            self.assertEqual(outcome(sm._sample, root, item, namespace, env),
                                             outcome(old_s_sample, root, item, namespace, env))
                            compared += 1
                for path in root.iterdir():
                    if not path.is_symlink():
                        os.chmod(path, 0o755)
        self.assertGreater(compared, 100)


# --- Pinned process_monitor parsers from 924f088 (verbatim apart from names) ---------------

OLD_STATE = re.compile(rb"[A-Za-z]")
OLD_IO_KEYS = (("read_bytes", b"read_bytes:"), ("write_bytes", b"write_bytes:"))


def old_p_uint(raw):
    if len(raw) <= 20 and raw.isdigit():
        value = int(raw)
        if value < 2**64:
            return value
    return None


def old_p_parse_stat(raw, pid):
    head, _, tail = raw.rpartition(b") ")
    number, separator, name = head.partition(b" (")
    fields = tail.split()
    if (old_p_uint(number) != pid or not separator or len(fields) < 20
            or not OLD_STATE.fullmatch(fields[0])):
        raise ValueError("invalid process stat")
    parent, start = old_p_uint(fields[1]), old_p_uint(fields[19])
    if parent is None or parent >= 2**31 or parent == pid or start is None:
        raise ValueError("invalid process identity")
    return name, fields, parent, start


def old_p_io_counters(raw):
    result = {"read_bytes": None, "write_bytes": None}
    lines = raw.splitlines()
    for key, prefix in OLD_IO_KEYS:
        values = [line for line in lines if line.startswith(prefix)]
        if len(values) == 1:
            result[key] = old_p_uint(values[0][len(prefix):].strip())
    return result


def old_p_usage(fields, page_size):
    user, system = old_p_uint(fields[11]), old_p_uint(fields[12])
    cpu = user + system if user is not None and system is not None else None
    threads = old_p_uint(fields[17])
    pages = old_p_uint(fields[21]) if len(fields) > 21 else None
    rss = pages * page_size if pages is not None and page_size else None
    return (cpu if cpu is not None and cpu < 2**64 else None,
            rss if rss is not None and rss < 2**64 else None,
            threads if threads and threads < 2**32 else None)


IO_KEYS = [b"rchar", b"wchar", b"syscr", b"syscw", b"read_bytes", b"write_bytes", b"cancelled_write_bytes"]


def io_value(rng):
    roll = rng.random()
    if roll < 0.6:
        return b" " + str(rng.randrange(10 ** rng.randint(1, 20))).encode()
    if roll < 0.7:
        return b" " + number(rng)
    return rng.choice([b"", b" ", b"  12", b"\t12", b" 12 ", b" 12\x0b", b"\x0c12", b" 1 2", b" -1",
                       b" " + str(2**64).encode(), b" " + str(2**64 - 1).encode(), b" 0" * 2, b": 5",
                       b"\xc2\xa012", b" \xd9\xa3", b" 12\x00", b" read_bytes: 7"])


def io_record(rng, real=None):
    """A /proc/PID/io record: the kernel layout, or one damaged in the ways that matter
    to a line-prefix parser (order, duplicates, missing lines, line ends, truncation)."""
    if real is not None and rng.random() < 0.2:
        data = bytearray(real)
        for _ in range(rng.randint(0, 3)):
            if data:
                i = rng.randrange(len(data))
                data[i:i + rng.randint(0, 3)] = bytes(rng.choice(b"0123456789 \n\r\t:abrw_\x0b\xff")
                                                      for _ in range(rng.randint(0, 3)))
        return bytes(data)
    keys = list(IO_KEYS)
    roll = rng.random()
    if roll < 0.15:
        rng.shuffle(keys)
    elif roll < 0.25:
        keys.insert(rng.randrange(len(keys) + 1), rng.choice(keys))
    elif roll < 0.35:
        del keys[rng.randrange(len(keys))]
    elif roll < 0.4:
        keys.insert(rng.randrange(len(keys) + 1), rng.choice([b" read_bytes", b"read_bytesx", b"Read_bytes",
                                                              b"xread_bytes", b"write_bytes ", b""]))
    ends = rng.choice([[b"\n"], [b"\n"], [b"\n"], [b"\r\n"], [b"\r"], [b"\n", b"\r\n", b"\r", b"\n\n"]])
    out = b"".join(key + b":" + io_value(rng) + rng.choice(ends) for key in keys)
    roll = rng.random()
    if roll < 0.08:
        out = out[:rng.randrange(len(out) + 1)]
    elif roll < 0.12:
        out = out.rstrip(b"\n")
    elif roll < 0.15:
        out = rng.choice([b"", b"\n", b"\r\n", b" " + out, out + b"x", out + b"\n"])
    return out


class CensusParsers(unittest.TestCase):
    def test_parse_stat_matches_pinned(self):
        rng = random.Random(21)
        reals = real_records(("stat",))["stat"]
        count = 0
        for pid, raw in reals:
            self.assertEqual(outcome(pm._parse_stat, raw, pid), outcome(old_p_parse_stat, raw, pid))
            count += 1
        accepted = 0
        for _ in range(INPUTS):
            pid = rng.choice([1, 2, 42, 999, 4194304, 2**31 - 1, 2**31, 2**64 - 1, 2**64, 0, -1,
                              rng.randrange(1, 10**6)])
            raw = stat_record(rng, pid, rng.choice(reals)[1] if reals else None)
            if rng.random() < 0.03:
                raw = raw.replace(b") ", b")  ", 1) if rng.random() < 0.5 else raw.replace(b" (", b"(", 1)
            new, old = outcome(pm._parse_stat, raw, pid), outcome(old_p_parse_stat, raw, pid)
            self.assertEqual(new, old, (raw, pid))
            accepted += new[0] == "ok"
            count += 1
        self.assertGreater(accepted, INPUTS // 10)
        self.assertGreater(count, INPUTS)

    def test_usage_matches_pinned(self):
        rng = random.Random(22)
        reals = [old_p_parse_stat(raw, pid)[1] for pid, raw in real_records(("stat",))["stat"]
                 if outcome(old_p_parse_stat, raw, pid)[0] == "ok"]
        sizes = [None, 0, 1, 4096, 16384, 65536, 2**40, 2**63, 2**64]
        for fields in reals:
            for size in sizes:
                self.assertEqual(outcome(pm._usage, fields, size), outcome(old_p_usage, fields, size))
        for _ in range(INPUTS):
            fields = [number(rng) if rng.random() < 0.5 else str(rng.randrange(10**6)).encode()
                      for _ in range(rng.choice([20, 21, 22, 23, 44, 52]))]
            fields = [f or b"0" for f in fields]  # split() yields no empty token
            size = rng.choice(sizes)
            self.assertEqual(outcome(pm._usage, fields, size), outcome(old_p_usage, fields, size), fields)

    def test_io_counters_matches_pinned(self):
        rng = random.Random(23)
        reals = [raw for _, raw in real_records(("io",))["io"]]
        inputs = reals + [io_record(rng, rng.choice(reals) if reals else None) for _ in range(INPUTS)]
        layout = 0
        for raw in inputs:
            old = outcome(old_p_io_counters, raw)
            self.assertEqual(outcome(pm._io_counters, raw), old, raw)
            self.assertEqual(outcome(pm._io_values, raw),
                             ("ok", (old[1]["read_bytes"], old[1]["write_bytes"])), raw)
            layout += pm._IO_LAYOUT.fullmatch(raw) is not None
        # Both branches of _io_values are exercised, and every real record takes the layout one.
        self.assertTrue(all(pm._IO_LAYOUT.fullmatch(raw) for raw in reals))
        self.assertGreater(layout, len(inputs) // 4)
        self.assertGreater(len(inputs) - layout, len(inputs) // 4)


if __name__ == "__main__":
    unittest.main()
