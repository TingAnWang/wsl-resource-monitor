"""Agent evidence adapters on fixtures only: Claude records in temporary directories,
Codex descriptors of a stand-in child process this test starts and stops."""

import dataclasses
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from wsl_resource import agent_evidence as ae
from wsl_resource import agent_state
from wsl_resource import process_monitor

NS = 4026532999
MACHINE = "0123456789abcdef0123456789abcdef"
PID = 4242
START = 123456
SID = "f49729d1-0a3c-4d1e-9b2a-7c5e8d9f0a1b"
SID2 = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
CANARY_NAME = "canary-name-Kq7"
CANARY_CWD = "/home/someone/canary-cwd-Zr4"
CANARY_SOCKET = "/tmp/canary-socket-Wp2.sock"
CANARY_TEXT = "canary-text-Mx9"
CANARIES = (CANARY_NAME, "canary-cwd-Zr4", "canary-socket-Wp2", CANARY_TEXT)
DROP = object()


def root(pid=PID, start=START, age=10.0, agent="claude", **extra):
    return SimpleNamespace(pid=pid, start_ticks=start, agent=agent, age_seconds=age, **extra)


def record(pid=PID, **fields):
    data = {
        "pid": pid, "sessionId": SID, "cwd": CANARY_CWD, "startedAt": 1766300000000,
        "procStart": str(START), "version": "2.1.353", "peerProtocol": 1, "peerFeatures": [CANARY_TEXT],
        "kind": "interactive", "entrypoint": "cli", "pidDomain": f"linux:{MACHINE}:pid:[{NS}]",
        "asksForConvertedSkills": False, "messagingSocketPath": CANARY_SOCKET, "name": CANARY_NAME,
        "nameSource": "auto", "nameSince": 1766300001000, "status": "busy", "updatedAt": 1766300002000,
        "statusUpdatedAt": 1766300002000,
    }
    for key, value in fields.items():
        if value is DROP:
            data.pop(key, None)
        else:
            data[key] = value
    if pid is DROP:
        del data["pid"]
    return data


class CountingOs:
    """Stands in for the module's os: counts calls and records the names opened."""

    COUNTED = ("stat", "lstat", "fstat", "open", "read", "close", "readlink", "scandir", "listdir")

    def __init__(self, hooks=None, results=None):
        self.calls = Counter()
        self.names = []
        self.hooks = hooks or {}
        self.results = results or {}

    def __getattr__(self, name):
        value = getattr(os, name)
        if name not in self.COUNTED:
            return value

        def wrapper(*args, **kwargs):
            self.calls[name] += 1
            if name in ("open", "stat", "readlink", "scandir", "listdir") and args:
                self.names.append((name, args[0]))
            if name in self.hooks:
                self.hooks[name](*args, **kwargs)
            result = value(*args, **kwargs)
            if name in self.results:
                result = self.results[name](result, *args)
            return result
        return wrapper

    def total(self):
        return sum(self.calls.values())


def open_descriptors():
    """This test process's own open descriptors (its own /proc/self/fd)."""
    return len(os.listdir("/proc/self/fd"))


def attributes(info, **changes):
    fields = ("st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size",
              "st_mtime_ns", "st_ctime_ns")
    values = {key: getattr(info, key) for key in fields}
    values.update(changes)
    return SimpleNamespace(**values)


class ClaudeFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.config = self.base / "claude"
        self.sessions = self.config / "sessions"
        self.config.mkdir(mode=0o700)
        self.sessions.mkdir(mode=0o700)
        self.adapter = self.make()
        self.now = 100.0
        self.stamp = 10**18

    def make(self, config_dir=None, **options):
        options.setdefault("namespace", NS)
        options.setdefault("machine", MACHINE)
        adapter = ae.ClaudeRecords(config_dir or self.config, **options)
        self.addCleanup(adapter.close)
        return adapter

    def path(self, pid=PID):
        return self.sessions / f"{pid}.json"

    def write(self, data=None, pid=PID, raw=None):
        """Rewrite in place, as Claude Code does (same inode)."""
        raw = json.dumps(record(pid) if data is None else data).encode() if raw is None else raw
        with open(self.path(pid), "r+b" if self.path(pid).exists() else "wb") as handle:
            handle.truncate(0)
            handle.write(raw)
        # A distinct modification time per fixture write, whatever the timestamp granule.
        self.stamp += 1
        os.utime(self.path(pid), ns=(self.stamp, self.stamp))
        return raw

    def lookup(self, adapter=None, item=None, advance=1.0):
        self.now += advance
        with self.assertNoLogs(level="DEBUG"):
            result = (adapter or self.adapter).lookup(item or root(), self.now)
        self.assertIsInstance(result, ae.Evidence)
        return result

    def expect(self, result, reason, status=None):
        self.assertEqual(result.reason, reason)
        self.assertEqual(result.status, status)
        if status is None:
            self.assertIsNone(result.session_id)
            self.assertEqual(result.claims, ())

    def counted(self, adapter=None, item=None, **proxy):
        fake = CountingOs(**proxy)
        with mock.patch.object(ae, "os", fake):
            result = self.lookup(adapter, item)
        return result, fake


class ClaudeAcceptance(ClaudeFixture):
    def test_matching_record_is_verified(self):
        self.write()
        result = self.lookup()
        state = agent_state.AgentState("busy", "claude_session_file", 1766300002000)
        self.assertEqual(result, ae.Evidence("verified", SID, "claude_session_file", None, 1, None, (SID,), state))
        self.assertIsNone(result.name)

    def test_pid_reuse_and_file_of_a_dead_process_are_stale(self):
        self.write(record(procStart=str(START - 1)))
        self.expect(self.lookup(), "agent_file_stale")
        self.write(record(pid=PID + 1))  # 4242.json describing another PID
        self.expect(self.lookup(), "agent_file_stale")

    def test_settle_boundary_is_three_seconds_and_costs_nothing(self):
        self.write()
        for age in (0.0, 1.0, 2.999999, -5.0, None, float("nan"), float("inf"), True, "9"):
            result, fake = self.counted(item=root(age=age))
            self.expect(result, "agent_file_settling")
            self.assertEqual(fake.total(), 0)
        self.assertEqual(self.lookup(item=root(age=3.0)).status, "verified")
        self.assertEqual(self.lookup(item=root(age=3)).status, "verified")

    def test_record_without_instance_identity_is_unsupported(self):
        for fields in ({"procStart": DROP}, {"pidDomain": DROP}, {"procStart": DROP, "pidDomain": DROP},
                       {"pidDomain": "linux:nothex:pid:[1]"}, {"pidDomain": f"linux:{MACHINE}:pid:[0]"},
                       {"pidDomain": ""}, {"pidDomain": 7}):
            with self.subTest(fields=fields):
                self.write(record(**fields))
                self.expect(self.lookup(), "agent_file_unsupported")

    def test_other_pid_namespace_or_domain_is_a_mismatch(self):
        cases = (
            {"pidDomain": f"linux:{MACHINE}:pid:[{NS + 1}]"},           # procStart equal, other namespace
            {"pidDomain": f"darwin:{MACHINE}:pid:[{NS}]"},              # non-Linux domain
            {"pidDomain": "win32:abc"},
            {"pidDomain": f"linux:{'f' * 32}:pid:[{NS}]"},              # another machine
        )
        for fields in cases:
            with self.subTest(fields=fields):
                self.write(record(**fields))
                self.expect(self.lookup(), "pid_namespace_mismatch")

    def test_root_namespace_and_unknown_monitor_namespace(self):
        self.write()
        result, fake = self.counted(item=root(pid_namespace=NS + 1))
        self.expect(result, "pid_namespace_mismatch")
        self.assertEqual(fake.total(), 0)
        self.assertEqual(self.lookup(item=root(pid_namespace=NS)).status, "verified")
        with mock.patch.object(ae, "own_namespace", return_value=None):
            unknown = self.make(namespace=None)
        self.expect(self.lookup(unknown), "pid_namespace_mismatch")

    def test_machine_id_unknown_checks_the_namespace_only(self):
        self.write(record(pidDomain=f"linux:{'f' * 32}:pid:[{NS}]"))
        self.assertEqual(self.lookup(self.make(machine="")).status, "verified")

    def test_session_id_follows_the_record(self):
        self.write()
        self.assertEqual(self.lookup().session_id, SID)
        self.write(record(sessionId=SID2))  # /resume or /clear rewrites the record
        self.assertEqual(self.lookup().session_id, SID2)

    def test_exec_in_an_older_shell_uses_the_shell_start(self):
        # The census reports the shell's start ticks; Claude records the same value.
        self.write(record(procStart="99"))
        self.assertEqual(self.lookup(item=root(start=99, age=86400.0)).status, "verified")

    def test_no_record_is_not_a_failure(self):
        self.expect(self.lookup(), "no_session_identity")
        self.write()
        self.assertEqual(self.lookup().status, "verified")
        self.path().unlink()  # clean exit
        self.expect(self.lookup(), "no_session_identity")
        self.assertEqual(self.adapter._entries, {})

    def test_other_agents_and_bad_roots(self):
        self.assertIs(self.lookup(item=root(agent="codex")), ae.NONE)
        for bad in (root(pid="4242"), root(pid=0), root(pid=True), root(start=0), root(start=2**64),
                    root(pid=2**40)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.adapter.lookup(bad, 1.0)


class ClaudeValidation(ClaudeFixture):
    def check(self, raw, reason):
        self.write(raw=raw)
        self.expect(self.lookup(), reason)

    def test_numbers_as_strings_and_wrong_types(self):
        for fields in ({"pid": str(PID)}, {"procStart": START}, {"pid": float(PID)}, {"pid": True},
                       {"procStart": "0123456"}, {"procStart": " 123456"}, {"procStart": "１２３"},
                       {"sessionId": 5}, {"sessionId": SID.upper()}, {"sessionId": "not-a-uuid"},
                       {"sessionId": SID + "\n"}, {"sessionId": DROP}, {"pid": DROP}):
            with self.subTest(fields=fields):
                self.check(json.dumps(record(**fields)).encode(), "agent_file_unsupported")

    def test_huge_integers(self):
        self.check(json.dumps(record(pid=10**19)).encode(), "agent_file_unsupported")
        self.check(json.dumps(record(pid=-1)).encode(), "agent_file_unsupported")
        self.check(json.dumps(record()).replace(f'"pid": {PID}', '"pid": ' + "9" * 5000).encode(),
                   "agent_file_unsupported")
        self.check(json.dumps(record(procStart=str(2**64))).encode(), "agent_file_unsupported")

    def test_strict_json(self):
        good = json.dumps(record())
        self.check(good.replace('"kind"', '"sessionId": "%s", "kind"' % SID2).encode(), "agent_file_unsupported")
        self.check(good.replace('"startedAt": 1766300000000', '"startedAt": NaN').encode(), "agent_file_unsupported")
        self.check(b"[]", "agent_file_unsupported")
        self.check(b'"text"', "agent_file_unsupported")
        self.check(b"\xef\xbb\xbf" + good.encode(), "agent_file_unreadable")
        self.check(good.encode("utf-16"), "agent_file_unreadable")

    def test_not_utf8_is_unreadable(self):
        good = json.dumps(record())
        self.check(good.replace(CANARY_CWD, "x").encode().replace(b'"x"', b'"\xff\xfe"'), "agent_file_unreadable")

    def test_deep_nesting(self):
        # The size bound alone would allow about 8,000 levels; more than MAX_OPENERS opening
        # brackets are refused before parsing, wherever they are.
        top = "[" * 8000 + "]" * 8000
        self.check(top.encode(), "agent_file_unsupported")
        self.check(('{"pid": ' + top + "}").encode(), "agent_file_unsupported")
        self.write(raw=('{"a": ' * 2000 + "1" + "}" * 2000).encode())
        result = self.lookup()
        self.assertIsNone(result.status)
        self.assertEqual(result.reason, "agent_file_unsupported")
        good = json.dumps(record())
        spare = ae.MAX_OPENERS - good.count("[") - good.count("{")
        for extra, status in ((spare, "verified"), (spare + 1, None)):
            with self.subTest(extra=extra):
                self.write(raw=(good[:-1] + ', "deep": ' + "[" * extra + "]" * extra + "}").encode())
                self.assertEqual(self.lookup().status, status)  # an unused field is not kept
        self.write(record(name="{" * (spare + 1)))  # counted in strings too: refused, not parsed
        self.expect(self.lookup(), "agent_file_unsupported")
        with mock.patch.object(ae.json, "loads", side_effect=RecursionError):
            self.write(record(status="idle"))
            self.expect(self.lookup(), "agent_file_unreadable")

    def test_deep_nesting_on_a_small_thread_stack(self):
        # The C parser recurses once per level without reaching Python's recursion limit
        # first: 8,000 levels overflow a 1 MiB thread stack and kill the whole process.
        # A sampler thread on a host with `ulimit -s 1024` has such a stack.
        script = r"""
import sys, threading
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from wsl_resource import agent_evidence as ae
root = SimpleNamespace(pid=int(sys.argv[3]), start_ticks=int(sys.argv[4]), agent="claude", age_seconds=10.0)
adapter = ae.ClaudeRecords(sys.argv[2], namespace=int(sys.argv[5]), machine=sys.argv[6])
threading.stack_size(1 << 20)
thread = threading.Thread(target=lambda: print(adapter.lookup(root, 1.0).reason))
thread.start()
thread.join()
"""
        for raw in ("[" * 8000 + "]" * 8000,
                    json.dumps(record())[:-1] + ', "deep": ' + "[" * 7000 + "]" * 7000 + "}"):
            with self.subTest(size=len(raw)):
                self.write(raw=raw.encode())
                package = str(Path(ae.__file__).resolve().parents[1])
                child = subprocess.run([sys.executable, "-c", script, package, str(self.config), str(PID),
                                        str(START), str(NS), MACHINE], capture_output=True, timeout=60)
                self.assertEqual((child.returncode, child.stdout), (0, b"agent_file_unsupported\n"))

    def test_size_bound(self):
        data = record()
        data["pad"] = ""
        size = len(json.dumps(data).encode())
        data["pad"] = "x" * (ae.RECORD_BYTES - size)
        exact = json.dumps(data).encode()
        self.assertEqual(len(exact), ae.RECORD_BYTES)
        self.write(raw=exact)
        self.assertEqual(self.lookup().status, "verified")
        data["pad"] += "x"
        self.write(data)
        result, fake = self.counted()
        self.expect(result, "agent_file_unreadable")
        self.assertEqual(fake.calls["read"], 0)  # refused from fstat, never read

    def test_file_growing_after_fstat_is_bounded(self):
        self.write()

        def grown(info, fd):
            with open(self.path(), "ab") as handle:
                handle.write(b" " * (ae.RECORD_BYTES + 10))
            return info
        result, fake = self.counted(results={"fstat": grown})
        self.expect(result, "agent_file_unreadable")
        self.assertLessEqual(fake.calls["read"], 2)

    def test_names_only_on_request_and_sanitised(self):
        self.write()
        self.assertIsNone(self.lookup().name)
        names = self.make(names=True)
        self.assertEqual(self.lookup(names).name, CANARY_NAME)
        self.assertNotIn(CANARY_NAME, repr(self.lookup(names)))
        for bad in ("a/b", "a\\b", "x" * 65, "é" * 33, "tab\there", "", "   ", 7, None, "\ud800"):
            with self.subTest(bad=bad):
                self.write(record(name=bad))
                result = self.lookup(names)
                self.assertEqual(result.status, "verified")  # a bad name drops the name only
                self.assertIsNone(result.name)
        self.write(record(name="x" * 64))
        before = self.lookup(names)
        self.assertEqual(before.name, "x" * 64)
        self.write(record(name="y" * 64))  # renamed: a different result, for a caller comparing ticks
        self.assertNotEqual(self.lookup(names), before)
        self.write(record(name=DROP))
        self.assertIsNone(self.lookup(names).name)

    def test_label_rule_matches_rule_labels(self):
        samples = ("frontend", "a/b", "a\\b", "x" * 64, "x" * 65, "é" * 32, "é" * 33, "", " ", "\t",
                   "line\nbreak", "ok label", "\ud800", "emoji \U0001f600", 5, None, b"bytes")
        for value in samples:
            with self.subTest(value=value):
                self.assertEqual(ae.sanitise_label(value) is not None, bool(process_monitor._text(value, 64)))
                if ae.sanitise_label(value) is not None:
                    self.assertIs(ae.sanitise_label(value), value)


class ClaudeFileSafety(ClaudeFixture):
    def test_record_is_a_link_fifo_or_directory(self):
        target = self.base / "elsewhere.json"
        target.write_text(json.dumps(record()))
        self.path().symlink_to(target)
        for make in (None, lambda: os.mkfifo(self.path()), lambda: self.path().mkdir()):
            with self.subTest(make=make):
                if make is not None:
                    self.path().unlink() if not self.path().is_dir() else self.path().rmdir()
                    make()
                result, fake = self.counted()
                self.expect(result, "agent_file_unreadable")
                self.assertNotIn(("open", f"{PID}.json"), fake.names)  # refused from stat, never opened
                self.assertEqual(fake.calls["read"], 0)

    def test_record_of_another_user(self):
        raw = self.write()
        ino = self.path().stat().st_ino
        result, _ = self.counted(results={"fstat": lambda info, fd: attributes(info, st_uid=info.st_uid + 1)
                                          if info.st_ino == ino else info})
        self.expect(result, "agent_file_unreadable")
        self.assertTrue(raw)
        # The suite's other way: the monitor runs as another uid, so nothing is its own.
        self.expect(self.lookup(self.make(uid=os.getuid() + 1)), "agent_file_unreadable")

    def test_writable_by_others_only_matters_where_they_can_reach_it(self):
        self.write()
        os.chmod(self.path(), 0o666)
        self.assertEqual(self.lookup().status, "verified")  # directory 0700: nobody else reaches it
        os.chmod(self.sessions, 0o755)
        self.expect(self.lookup(self.make()), "agent_file_unreadable")
        os.chmod(self.path(), 0o644)
        self.assertEqual(self.lookup(self.make()).status, "verified")

    def test_unsafe_directories(self):
        self.write()
        for directory, mode in ((self.sessions, 0o770), (self.sessions, 0o702), (self.config, 0o775)):
            with self.subTest(directory=directory.name, mode=oct(mode)):
                os.chmod(directory, mode)
                adapter = self.make()
                self.expect(self.lookup(adapter), "agent_file_unreadable")
                self.assertEqual(adapter.describe()["state"], "unsafe")
                os.chmod(directory, 0o700)
        os.chmod(self.sessions, 0o600)  # owner cannot search it
        self.expect(self.lookup(self.make()), "agent_file_unreadable")
        self.assertEqual(self.make().describe()["state"], "unreadable")
        os.chmod(self.sessions, 0o700)
        self.assertEqual(self.lookup(self.make()).status, "verified")

    def test_sessions_directory_is_a_link(self):
        real = self.base / "real-sessions"
        self.sessions.rename(real)
        self.sessions.symlink_to(real)
        self.write()
        self.expect(self.lookup(), "agent_file_unreadable")
        self.assertEqual(self.adapter.describe()["state"], "unsafe")

    def test_directory_replaced_by_a_link_after_first_use(self):
        self.write()
        self.assertEqual(self.lookup(advance=0).status, "verified")
        old = self.base / "old-sessions"
        self.sessions.rename(old)
        self.sessions.symlink_to(old)
        # Within the recheck period the kept descriptor (the same, real directory) serves.
        self.assertEqual(self.lookup(advance=ae.DIRECTORY_RECHECK_SECONDS - 1).status, "verified")
        self.expect(self.lookup(advance=1), "agent_file_unreadable")
        self.assertIsNone(self.adapter._fd)

    def test_configuration_directory_may_be_a_link(self):
        link = self.base / "config-link"
        link.symlink_to(self.config)
        self.write()
        self.assertEqual(self.lookup(self.make(config_dir=link)).status, "verified")

    def test_no_descriptor_leaks_when_a_directory_check_fails(self):
        self.write()
        sessions = os.stat(self.sessions)
        before = open_descriptors()

        def fail_on_sessions(info, *args):
            if (info.st_dev, info.st_ino) == (sessions.st_dev, sessions.st_ino):
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return info
        for use in ("describe", "lookup"):
            with self.subTest(use=use):
                adapter = self.make()
                with mock.patch.object(ae, "os", CountingOs(results={"fstat": fail_on_sessions})):
                    if use == "describe":
                        self.assertEqual(adapter.describe()["state"], "unreadable")
                    else:
                        self.expect(self.lookup(adapter), "agent_file_unreadable")
                adapter.close()
                self.assertEqual(open_descriptors(), before)

    def test_directory_missing_then_created(self):
        self.write()
        moved = self.base / "later"
        self.sessions.rename(moved)
        self.expect(self.lookup(advance=0), "no_session_identity")
        moved.rename(self.sessions)
        self.expect(self.lookup(advance=ae.DIRECTORY_RETRY_SECONDS - 0.5), "no_session_identity")
        self.assertEqual(self.lookup(advance=0.5).status, "verified")

    def test_directory_recreated_is_followed_at_the_recheck(self):
        self.write()
        self.assertEqual(self.lookup(advance=0).status, "verified")
        self.sessions.rename(self.base / "gone")
        self.sessions.mkdir(mode=0o700)
        self.write(record(sessionId=SID2))
        self.assertEqual(self.lookup(advance=1).session_id, SID)  # kept descriptor until the recheck
        self.assertEqual(self.lookup(advance=ae.DIRECTORY_RECHECK_SECONDS).session_id, SID2)

    def test_record_swapped_between_stat_and_open(self):
        self.write()
        other = self.base / "other.json"
        other.write_text(json.dumps(record(procStart="7")))
        swapped = []

        def swap(name, *args, **kwargs):
            if name == f"{PID}.json" and not swapped:
                swapped.append(True)
                os.replace(other, self.path())
        result, _ = self.counted(hooks={"open": swap})
        self.expect(result, "agent_file_stale")  # the content of the file actually opened
        self.write()
        self.assertEqual(self.lookup().status, "verified")
        link = self.base / "link-target.json"
        link.write_text(json.dumps(record()))
        swapped.clear()

        def to_link(name, *args, **kwargs):
            if name == f"{PID}.json" and not swapped:
                swapped.append(True)
                self.path().unlink()
                self.path().symlink_to(link)
        self.write(record(sessionId=SID2))
        result, _ = self.counted(hooks={"open": to_link})
        self.expect(result, "agent_file_unreadable")  # O_NOFOLLOW refuses the link

    def test_stale_files_are_never_listed_and_keys_never_opened(self):
        for pid in range(10000, 20000):
            (self.sessions / f"{pid}.json").write_bytes(b"{}")
        key = self.sessions / f"{PID}.{'a' * 64}.key"
        key.write_text('{"peerToken": "%s"}' % CANARY_TEXT)
        self.write()
        for _ in range(3):
            result, fake = self.counted()
            self.assertEqual(result.status, "verified")
            self.assertEqual(fake.calls["scandir"] + fake.calls["listdir"], 0)
            touched = {str(name) for _, name in fake.names}
            self.assertLessEqual(touched, {f"{PID}.json", str(self.config), "sessions"})
        self.assertEqual(self.adapter.describe()["state"], "ok")


class ClaudeCache(ClaudeFixture):
    def test_unchanged_record_costs_one_stat_and_no_read(self):
        self.write()
        first, fake1 = self.counted()
        self.assertEqual(first.status, "verified")
        self.assertEqual(fake1.calls["read"], 1)
        second, fake2 = self.counted()  # the confirming read of a new signature
        self.assertEqual((second, fake2.calls["read"], fake2.calls["stat"]), (first, 1, 1))
        for _ in range(5):
            steady, fake = self.counted()
            self.assertEqual(steady, first)
            self.assertEqual(dict(fake.calls), {"stat": 1})
        self.write(record(status="waiting"))
        changed, fake = self.counted()
        self.assertEqual(changed, dataclasses.replace(first, state=dataclasses.replace(first.state, state="waiting")))
        self.assertEqual((fake.calls["stat"], fake.calls["open"], fake.calls["fstat"], fake.calls["read"],
                          fake.calls["close"]), (1, 1, 1, 1, 1))

    def test_a_transient_error_is_retried_at_the_next_call(self):
        # Claude rewrites its record only when something changes (hours apart). A failure of
        # the confirming read that leaves the file as it was (EMFILE, ENOMEM, EIO) must not be
        # cached as the confirmed outcome of that signature.
        for call in ("open", "read"):
            with self.subTest(call=call):
                self.write(record(status=call))  # a new signature: read, then read to confirm
                self.assertEqual(self.lookup().status, "verified")

                def fail(*args, **kwargs):
                    if call == "read" or args[0] == f"{PID}.json":
                        raise OSError(errno.EMFILE, "Too many open files")
                result, _ = self.counted(hooks={call: fail})
                self.expect(result, "agent_file_unreadable")
                self.assertEqual(self.lookup().status, "verified")  # read again, not cached
        steady, fake = self.counted()
        self.assertEqual((steady.status, dict(fake.calls)), ("verified", {"stat": 1}))

    def test_directory_recheck_is_amortised(self):
        self.write()
        self.lookup(advance=0)
        self.lookup()
        _, fake = self.counted()
        self.assertEqual(dict(fake.calls), {"stat": 1})
        self.now += ae.DIRECTORY_RECHECK_SECONDS
        _, fake = self.counted()
        self.assertEqual(fake.calls["stat"], 1)
        self.assertEqual(fake.calls["open"], 2)  # configuration and sessions directories
        self.assertEqual(fake.calls["read"], 0)

    def test_same_size_rewrite_within_one_granule(self):
        self.write()
        frozen = {}

        def freeze(info, *args):
            if info.st_ino == self.path().stat().st_ino:
                frozen.setdefault("times", (info.st_mtime_ns, info.st_ctime_ns))
                mtime, ctime = frozen["times"]
                return attributes(info, st_mtime_ns=mtime, st_ctime_ns=ctime)
            return info
        hold = {"stat": freeze, "fstat": freeze}
        self.assertEqual(self.counted(results=hold)[0].session_id, SID)
        self.write(record(sessionId=SID2))  # same size, same timestamps (simulated granule)
        result, fake = self.counted(results=hold)
        self.assertEqual((result.session_id, fake.calls["read"]), (SID2, 1))  # caught by the confirming read
        result, fake = self.counted(results=hold)
        self.assertEqual((result.session_id, fake.calls["read"]), (SID2, 0))
        # The documented limit: after confirmation, an identical signature hides a rewrite
        # until the record's next change.
        self.write(record())
        self.assertEqual(self.counted(results=hold)[0].session_id, SID2)
        frozen.clear()
        self.write(record(status="idle"))
        self.assertEqual(self.lookup().session_id, SID)

    def test_half_written_record_keeps_last_good_parse_for_a_bounded_time(self):
        raw = self.write()
        self.assertEqual(self.lookup(advance=0).session_id, SID)
        self.write(raw=raw[: len(raw) // 2])  # caught mid-write, same inode
        start = self.now + 1
        self.assertEqual(self.lookup().session_id, SID)
        self.assertEqual(self.lookup().session_id, SID)  # the confirming read is torn too
        self.now = start + ae.STAND_IN_SECONDS - 0.5
        self.assertEqual(self.lookup(advance=0).session_id, SID)
        self.expect(self.lookup(advance=0.5), "agent_file_unreadable")
        self.write(record(sessionId=SID2))
        self.assertEqual(self.lookup().session_id, SID2)

    def test_half_written_record_without_earlier_parse(self):
        raw = json.dumps(record()).encode()
        for torn in (b"", raw[:1], raw[:-1], raw[:100]):
            with self.subTest(size=len(torn)):
                self.write(raw=torn)
                self.expect(self.lookup(self.make()), "agent_file_unreadable")

    def test_stand_in_needs_the_same_file_and_a_torn_read(self):
        self.write()
        self.assertEqual(self.lookup().status, "verified")
        replacement = self.sessions / "replacement"
        replacement.write_bytes(b'{"pid": 42')
        os.replace(replacement, self.path())  # a new inode while the old one exists: not the same file
        self.expect(self.lookup(), "agent_file_unreadable")
        self.write()
        self.assertEqual(self.lookup().status, "verified")
        self.write(record(procStart="1"))  # complete and stale: no stand-in
        self.expect(self.lookup(), "agent_file_stale")
        self.write(raw=b'{"pid":')
        self.expect(self.lookup(), "agent_file_unreadable")

    def test_stand_in_is_per_instance(self):
        raw = self.write()
        self.assertEqual(self.lookup().status, "verified")
        self.write(raw=raw[:50])
        self.expect(self.lookup(item=root(start=START + 1)), "agent_file_unreadable")

    def test_retain_and_bound(self):
        self.write()
        self.lookup()
        self.adapter.retain([(PID, START + 1)])
        self.assertEqual(self.adapter._entries, {})
        with mock.patch.object(ae, "MAX_ENTRIES", 3):
            for pid in range(1, 6):
                self.write(record(pid=pid), pid=pid)
                self.lookup(item=root(pid=pid))
            self.assertEqual(list(self.adapter._entries), [(3, START), (4, START), (5, START)])


class Privacy(ClaudeFixture):
    def states(self):
        good = json.dumps(record()).encode()
        yield "verified", good
        yield "stale", json.dumps(record(procStart="1")).encode()
        yield "torn", good[: len(good) - 30]
        yield "oversize", json.dumps(record(cwd=CANARY_CWD * 600)).encode()
        yield "unsupported", json.dumps(record(sessionId=CANARY_TEXT)).encode()
        yield "mismatch", json.dumps(record(pidDomain=f"linux:{MACHINE}:pid:[{NS + 1}]")).encode()
        yield "not utf-8", good.replace(b"canary-cwd-Zr4", b"canary-cwd-Zr4\xff")
        yield "deep", ('{"cwd": "%s", "x": ' % CANARY_CWD + "[" * 5000 + "]" * 5000 + "}").encode()
        yield "duplicate", good.replace(b'"cwd"', b'"name": "%s", "cwd"' % CANARY_NAME.encode())

    def test_no_free_text_leaves_the_parse(self):
        for names in (False, True):
            adapter = self.make(names=names)
            for label, raw in self.states():
                with self.subTest(names=names, state=label):
                    self.write(raw=raw)
                    for _ in range(3):
                        try:
                            with self.assertNoLogs(level="DEBUG"):
                                result = adapter.lookup(root(), self.now)
                        except Exception as error:  # pragma: no cover - the assertion is the point
                            self.fail("lookup raised %s" % type(error).__name__)
                        self.now += 1
                        text = repr(result) + repr(adapter._entries) + repr(vars(adapter))
                        for canary in CANARIES:
                            self.assertNotIn(canary, text)
                        if not names:
                            self.assertIsNone(result.name)
                        else:
                            self.assertIn(result.name, (None, CANARY_NAME))

    def test_exception_messages_carry_no_content(self):
        self.write()
        with self.assertRaises(ValueError) as caught:
            self.adapter.lookup(root(pid=CANARY_TEXT), 1.0)
        self.assertNotIn(CANARY_TEXT, str(caught.exception))
        self.assertNotIn(CANARY_TEXT, repr(caught.exception.args))


class Conflicts(unittest.TestCase):
    def test_two_roots_claiming_one_id(self):
        one = ae.Evidence("verified", SID, ae.CLAUDE_SESSION_FILE, None, 1, "n", (SID,))
        other = ae.Evidence("verified", SID2, ae.CLAUDE_SESSION_FILE, None, 1, None, (SID2,))
        codex = ae.Evidence("verified", SID, ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1, None, (SID,))
        results = {(1, 1): one, (2, 2): one, (3, 3): other, (4, 4): codex, (5, 5): ae.NONE}
        marked = ae.mark_conflicts(results)
        for key in ((1, 1), (2, 2)):
            self.assertEqual((marked[key].status, marked[key].reason, marked[key].session_id, marked[key].name),
                             ("ambiguous", "identity_conflict", None, None))
        for key in ((3, 3), (4, 4), (5, 5)):
            self.assertIs(marked[key], results[key])
        self.assertEqual(results[(1, 1)], one)  # input unchanged

    def test_a_server_holding_a_claimed_thread(self):
        server = ae.Evidence("ambiguous", None, ae.CODEX_ROLLOUT_DESCRIPTOR, "multiple_sessions", 2, None,
                             (SID, SID2))
        single = ae.Evidence("verified", SID2, ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1, None, (SID2,))
        marked = ae.mark_conflicts({"a": server, "b": single})
        self.assertEqual({key: value.reason for key, value in marked.items()},
                         {"a": "identity_conflict", "b": "identity_conflict"})
        self.assertEqual(marked["a"].sessions_count, 2)


class Facade(ClaudeFixture):
    def test_observe_marks_conflicts_and_forgets_gone_roots(self):
        self.write()
        self.write(record(pid=PID + 1), pid=PID + 1)
        with ae.AgentEvidence(("orca", "claude", "process-tree"), claude_config_dir=self.config,
                              namespace=NS, machine=MACHINE) as evidence:
            self.assertEqual(list(evidence.adapters), ["claude"])
            roots = [root(), root(pid=PID + 1), root(agent="gemini", pid=7), root(agent="unknown", pid=8)]
            result = evidence.observe(roots, 1.0)
            self.assertEqual(result[(PID, START)].reason, "identity_conflict")
            self.assertEqual(result[(PID + 1, START)].reason, "identity_conflict")
            self.assertIs(result[(7, START)], ae.NONE)
            self.assertIs(result[(8, START)], ae.NONE)
            self.write(record(pid=PID + 1, sessionId=SID2), pid=PID + 1)
            result = evidence.observe(roots, 2.0)
            self.assertEqual(result[(PID, START)].status, "verified")
            evidence.observe(roots[:1], 3.0)
            self.assertEqual(list(evidence.adapters["claude"]._entries), [(PID, START)])
            self.assertEqual([item["agent"] for item in evidence.describe()], ["claude"])

    def test_configuration_resolution(self):
        home = Path.home()
        self.assertEqual(ae.claude_config_dir(None, {}), (home / ".claude", "default"))
        self.assertEqual(ae.codex_home(None, {"CODEX_HOME": ""}), (home / ".codex", "default"))
        self.assertEqual(ae.claude_config_dir(None, {"CLAUDE_CONFIG_DIR": "/x/c"}), (Path("/x/c"), "environment"))
        self.assertEqual(ae.codex_home(None, {"CODEX_HOME": "/x/h"}), (Path("/x/h"), "environment"))
        self.assertEqual(ae.claude_config_dir("/opt/c", {"CLAUDE_CONFIG_DIR": "/x/c"}), (Path("/opt/c"), "option"))
        self.assertEqual(ae.codex_home("~/h", {}), (home / "h", "option"))

    def test_describe_touches_no_record(self):
        self.write()
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            report = self.adapter.describe()
        self.assertEqual(report["state"], "ok")
        self.assertTrue(report["found"] and report["safe"] and report["readable"])
        self.assertFalse(any(str(name).endswith(".json") for _, name in fake.names))
        self.assertEqual(fake.calls["read"] + fake.calls["scandir"] + fake.calls["listdir"], 0)
        missing = ae.ClaudeRecords(self.base / "absent", namespace=NS, machine=MACHINE).describe()
        self.assertEqual((missing["state"], missing["found"], missing["safe"], missing["readable"]),
                         ("missing", False, None, False))
        codex = ae.CodexDescriptors(self.base / "absent").describe()
        self.assertEqual((codex["state"], codex["found"]), ("missing", False))
        (self.base / "codex/sessions").mkdir(parents=True, mode=0o700)
        codex = ae.CodexDescriptors(self.base / "codex").describe()
        self.assertEqual((codex["state"], codex["found"], codex["safe"], codex["readable"]), ("ok", True, True, True))
        os.chmod(self.base / "codex/sessions", 0o777)
        self.assertEqual(ae.CodexDescriptors(self.base / "codex").describe()["state"], "unsafe")

    def test_absent_directories(self):
        # Claude: the state of the latest lookup, no I/O of its own.
        missing = ae.ClaudeRecords(self.base / "absent", namespace=NS, machine=MACHINE)
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            self.assertFalse(missing.absent(0.0))  # not looked yet
        self.assertEqual(fake.total(), 0)
        missing.lookup(root(), 0.0)
        self.assertTrue(missing.absent(0.0))
        self.write()
        self.adapter.lookup(root(), 0.0)
        self.assertFalse(self.adapter.absent(0.0))
        # Codex: one stat of the home itself, at most every CODEX_PERIOD_SECONDS.
        codex = ae.CodexDescriptors(self.base / "codex")
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            self.assertTrue(codex.absent(0.0))
            (self.base / "codex").mkdir()
            self.assertTrue(codex.absent(29.0))
            self.assertFalse(codex.absent(30.0))
        self.assertEqual((fake.calls["stat"], fake.total()), (2, 2))
        self.assertEqual({str(name) for _, name in fake.names}, {str(self.base / "codex")})
        (self.base / "codex").rmdir()
        (self.base / "codex").write_text("")
        self.assertTrue(ae.CodexDescriptors(self.base / "codex").absent(0.0))
        # Any other failure to stat the home is no evidence that it is missing.
        with mock.patch.object(ae.os, "stat", side_effect=PermissionError):
            self.assertFalse(ae.CodexDescriptors(self.base / "denied").absent(0.0))
        evidence = ae.AgentEvidence(("claude",), claude_config_dir=self.base / "absent", namespace=NS,
                                    machine=MACHINE)
        self.assertFalse(evidence.absent("codex", 0.0))
        # Each agent answers for its own adapter only.
        (self.base / "home").mkdir()
        evidence = ae.AgentEvidence(("claude", "codex"), claude_config_dir=self.base / "absent",
                                    codex_home=self.base / "home", namespace=NS, machine=MACHINE)
        self.addCleanup(evidence.close)
        evidence.observe([root()], 0.0)
        self.assertEqual((evidence.absent("claude", 0.0), evidence.absent("codex", 0.0)), (True, False))


CHILD = r"""
import ctypes, json, os, sys
spec = json.loads(sys.argv[1])
if spec.get("nondumpable"):
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0, as a hardened agent may do
held = [os.open(path, flags, 0o600) for path, flags in spec["files"]]
held += [os.open(os.devnull, os.O_RDONLY) for _ in range(spec.get("extra", 0))]
sys.stdout.write("ready\n")
sys.stdout.flush()
sys.stdin.read()
"""
APPEND = os.O_WRONLY | os.O_APPEND | os.O_CREAT
READ = os.O_RDONLY


def rollout_name(thread, day="2026/12/21"):
    return f"{day}/rollout-{day.replace('/', '-')}T09-15-02-{thread}.jsonl"


class CodexFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home = self.base / "codex"
        (self.home / "sessions/2026/12/21").mkdir(parents=True)
        self.adapter = ae.CodexDescriptors(self.home)
        self.addCleanup(self.adapter.close)

    def rollout(self, thread, home=None, read=False):
        path = (home or self.home) / "sessions" / rollout_name(thread)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path), READ if read else APPEND

    def child(self, files, extra=0, nondumpable=False):
        spec = {"files": files, "extra": extra, "nondumpable": nondumpable}
        process = subprocess.Popen([sys.executable, "-c", CHILD, json.dumps(spec)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def stop():
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
        self.addCleanup(stop)
        self.assertEqual(process.stdout.readline(), b"ready\n")
        with open(f"/proc/{process.pid}/stat", "rb") as handle:  # the stand-in's own entry
            ticks = int(handle.read().rpartition(b") ")[2].split()[19])
        return root(process.pid, ticks, agent="codex", age=1.0)

    def scan(self, item, now=0.0):
        with self.assertNoLogs(level="DEBUG"):
            return self.adapter.scan(item, now)


class CodexDescriptorTests(CodexFixture):
    def test_one_rollout_held_for_append_is_verified(self):
        item = self.child([self.rollout(SID), self.rollout(SID2, read=True)])
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            result = self.scan(item)
        self.assertEqual(result, ae.Evidence("verified", SID, ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1, None, (SID,)))
        opened = [str(name) for kind, name in fake.names if kind == "open"]
        self.assertTrue(all(name in ("/proc", str(item.pid), "fd", "stat") or name.startswith("fdinfo/")
                            for name in opened), opened)
        self.assertFalse(any(str(self.home) in str(name) for _, name in fake.names))
        self.assertEqual(fake.calls["open"], 7)  # /proc, pid, stat, fd, two fdinfo (both rollouts), stat

    def test_read_write_append_counts_and_write_without_append_does_not(self):
        path, _ = self.rollout(SID)
        item = self.child([[path, os.O_RDWR | os.O_APPEND]])
        self.assertEqual(self.scan(item).session_id, SID)
        path2, _ = self.rollout(SID2)
        item = self.child([[path2, os.O_WRONLY], [path2, os.O_RDONLY | os.O_APPEND]])
        self.assertEqual(self.scan(item).reason, "no_session_identity")

    def test_several_rollouts_are_ambiguous(self):
        item = self.child([self.rollout(SID), self.rollout(SID2)])
        result = self.scan(item)
        self.assertEqual((result.status, result.reason, result.sessions_count, result.session_id),
                         ("ambiguous", "multiple_sessions", 2, None))
        self.assertEqual(result.claims, tuple(sorted((SID, SID2))))

    def test_same_rollout_twice_is_one_session(self):
        path, flags = self.rollout(SID)
        self.assertEqual(self.scan(self.child([[path, flags], [path, flags]])).status, "verified")

    def test_none_is_not_a_failure(self):
        other = self.base / "notes.txt"
        item = self.child([self.rollout(SID, read=True), [str(other), APPEND]])
        result = self.scan(item)
        self.assertEqual((result.status, result.reason), (None, "no_session_identity"))

    def test_lookalikes_outside_the_sessions_directory(self):
        elsewhere = self.base / "elsewhere"
        flat = self.home / "sessions" / f"rollout-2026-12-21T09-15-02-{SID}.jsonl"
        flat.touch()
        sibling = self.home / "sessions-old" / rollout_name(SID2)
        sibling.parent.mkdir(parents=True)
        sibling.touch()
        bad_day = self.home / "sessions" / rollout_name(SID, day="2026/12/xx")
        bad_day.parent.mkdir(parents=True)
        bad_day.touch()
        item = self.child([self.rollout(SID, home=elsewhere), [str(flat), APPEND], [str(sibling), APPEND],
                           [str(bad_day), APPEND], self.rollout(SID.upper())])
        self.assertEqual(self.scan(item).reason, "no_session_identity")
        # A home whose path has the same length as the real one: only the prefix tells them apart.
        twin = self.base / "xodex"
        self.assertEqual(len(str(twin)), len(str(self.home)))
        item = self.child([self.rollout(SID, home=twin)])
        self.assertEqual(self.scan(item).reason, "no_session_identity")

    def test_another_users_process_is_not_scanned(self):
        item = self.child([self.rollout(SID)])
        adapter = ae.CodexDescriptors(self.home, uid=os.getuid() + 1)
        self.addCleanup(adapter.close)
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            result = adapter.scan(item, 0.0)
        self.assertEqual((result.status, fake.calls["readlink"]), (None, 0))

    def test_descriptor_reused_between_its_link_and_its_flags(self):
        item = self.child([self.rollout(SID)])
        reads = Counter()

        def reused(target, name, *args, **kwargs):
            reads[name] += 1
            return target if reads[name] == 1 else target + ".other"
        with mock.patch.object(ae, "os", CountingOs(results={"readlink": reused})):
            result = self.scan(item)
        self.assertEqual((result.status, result.reason), (None, "no_session_identity"))

    def test_deleted_rollout_does_not_count(self):
        path, flags = self.rollout(SID)
        item = self.child([[path, flags]])
        os.unlink(path)
        self.assertEqual(self.scan(item).reason, "no_session_identity")

    def test_codex_home_through_a_link(self):
        link = self.base / "codex-link"
        link.symlink_to(self.home)
        path, flags = self.rollout(SID)
        item = self.child([[str(link / "sessions" / rollout_name(SID)), flags]])
        adapter = ae.CodexDescriptors(link)
        self.addCleanup(adapter.close)
        self.assertEqual(adapter.scan(item, 0.0).session_id, SID)
        self.assertTrue(path)

    def test_descriptor_cap(self):
        item = self.child([self.rollout(SID)], extra=40)
        with mock.patch.object(ae, "MAX_DESCRIPTORS", 16):
            fake = CountingOs()
            with mock.patch.object(ae, "os", fake):
                result = self.scan(item)
        self.assertEqual((result.status, result.reason), (None, "agent_file_unreadable"))
        self.assertEqual(fake.calls["readlink"], 0)  # refused before any link is read
        self.assertEqual(self.scan(item, 1.0).session_id, SID)  # 45 descriptors under the real cap

    def test_process_replaced_between_start_checks(self):
        item = self.child([self.rollout(SID)])
        with mock.patch.object(ae, "_start_ticks", side_effect=[item.start_ticks, item.start_ticks + 1]):
            result = self.scan(item)
        self.assertEqual((result.status, result.session_id), (None, None))
        self.assertEqual(self.scan(item, 1.0).session_id, SID)

    def test_wrong_instance_or_gone_process(self):
        item = self.child([self.rollout(SID)])
        fake = CountingOs()
        with mock.patch.object(ae, "os", fake):
            result = self.scan(root(item.pid, item.start_ticks + 1, agent="codex"))
        self.assertEqual(result.status, None)
        self.assertEqual(fake.calls["readlink"], 0)
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.assertEqual(self.scan(root(gone.pid, 5, agent="codex")).reason, "no_session_identity")
        self.assertIs(self.adapter.lookup(root(agent="claude"), 0.0), ae.NONE)

    def test_privacy_of_targets(self):
        private = self.base / CANARY_TEXT
        private.mkdir()
        item = self.child([self.rollout(SID), [str(private / "notes.txt"), APPEND]])
        result = self.scan(item)
        self.assertNotIn(CANARY_TEXT, repr(result) + repr(vars(self.adapter)) + repr(self.adapter._scans))

    def test_process_exiting_during_the_listing(self):
        # The kernel refuses to list the descriptors of a process that is gone (ENOENT from
        # getdents) although the fd directory was opened while it lived.
        item = self.child([self.rollout(SID)])
        self.scan(root(os.getpid(), 1, agent="codex"))  # the kept /proc descriptor is open from here on
        before = open_descriptors()

        def exit_now(*args, **kwargs):
            os.kill(item.pid, signal.SIGKILL)
            os.waitpid(item.pid, 0)
        with mock.patch.object(ae, "os", CountingOs(hooks={"scandir": exit_now})):
            result = self.scan(item, 1.0)
        self.assertEqual((result.status, result.reason), (None, "no_session_identity"))
        self.assertEqual(open_descriptors(), before)

    def test_a_failed_check_never_leaves_one_of_several_sessions(self):
        # Two rollouts held: a failure while checking one of them must not leave the other
        # as the process's only, verified session.
        # A denial by the kernel (EACCES, EPERM) is no identity (rule 13: an expected gap),
        # any other error a failure; neither leaves the other rollout as the only session.
        item = self.child([self.rollout(SID), self.rollout(SID2)])
        cases = [(call, error, "agent_file_unreadable" if error in (errno.EMFILE, errno.EIO)
                  else "no_session_identity")
                 for call in ("fdinfo", "readlink", "confirming readlink")
                 for error in (errno.EMFILE, errno.EIO, errno.EACCES, errno.EPERM)]
        for call, error, reason in cases:
            with self.subTest(call=call, error=errno.errorcode[error]):
                failed, checked = [], []

                def opening(name, *args, **kwargs):
                    if str(name).startswith("fdinfo/"):
                        checked.append(str(name)[7:])
                        if call == "fdinfo" and not failed:
                            failed.append(name)
                            raise OSError(error, os.strerror(error))

                def reading(name, *args, **kwargs):
                    if not failed and (call == "readlink" or name in checked):
                        failed.append(name)
                        raise OSError(error, os.strerror(error))
                hooks = {"open": opening, **({"readlink": reading} if call != "fdinfo" else {})}
                with mock.patch.object(ae, "os", CountingOs(hooks=hooks)):
                    result = self.scan(item)
                self.assertTrue(failed)
                self.assertEqual((result.status, result.session_id, result.sessions_count, result.reason),
                                 (None, None, None, reason))
        # A descriptor closed meanwhile (ENOENT) is simply not counted: the process then holds one.
        failed = []

        def closed_once(name, *args, **kwargs):
            if str(name).startswith("fdinfo/") and not failed:
                failed.append(name)
                raise FileNotFoundError(errno.ENOENT, "closed")
        with mock.patch.object(ae, "os", CountingOs(hooks={"open": closed_once})):
            result = self.scan(item)
        self.assertEqual((result.status, result.sessions_count), ("verified", 1))
        self.assertEqual(self.scan(item).reason, "multiple_sessions")

    def test_a_failed_start_check_is_a_failure_not_an_absence(self):
        # Rule 13: a read that should have worked (no descriptor left) is a failure, not
        # "nothing to find". Both start-tick checks, before and after the scan.
        item = self.child([self.rollout(SID)])
        for failing in (1, 2):
            with self.subTest(check=failing):
                opened = []

                def fail(name, *args, **kwargs):
                    if name == "stat":
                        opened.append(name)
                        if len(opened) == failing:
                            raise OSError(errno.EMFILE, "Too many open files")
                with mock.patch.object(ae, "os", CountingOs(hooks={"open": fail})):
                    result = self.scan(item)
                self.assertEqual((result.status, result.reason), (None, "agent_file_unreadable"))
        self.assertEqual(self.scan(item).session_id, SID)

    def test_listing_errors_and_unusual_homes_do_not_escape(self):
        item = self.child([self.rollout(SID)])
        self.scan(root(os.getpid(), 1, agent="codex"))
        before = open_descriptors()

        def exhausted(*args, **kwargs):
            raise OSError(errno.EMFILE, "Too many open files")
        with mock.patch.object(ae, "os", CountingOs(hooks={"scandir": exhausted})):
            result = self.scan(item, 1.0)
        self.assertEqual((result.status, result.reason), (None, "agent_file_unreadable"))
        self.assertEqual(open_descriptors(), before)
        # Python 3.12 resolves a chain of links recursively: a Codex home reached through more
        # links than the recursion limit raises RecursionError.
        adapter = ae.CodexDescriptors(self.home)
        self.addCleanup(adapter.close)
        with mock.patch("os.path.realpath", side_effect=RecursionError):
            result = adapter.scan(item, 0.0)
        self.assertEqual((result.status, result.reason), (None, "no_session_identity"))

    def test_a_non_dumpable_codex_is_no_identity(self):
        # A process that made itself non-dumpable: the kernel denies its owner the fd and
        # fdinfo entries (EACCES). Rule 13: an expected gap, not a failure.
        if os.geteuid() == 0:
            self.skipTest("root may read the descriptors of a non-dumpable process")
        item = self.child([self.rollout(SID)], nondumpable=True)
        with self.assertRaises(PermissionError):
            os.listdir(f"/proc/{item.pid}/fd")  # the stand-in is what it claims
        self.scan(root(os.getpid(), 1, agent="codex"))  # opens the adapter's kept /proc descriptor
        before = open_descriptors()
        result = self.scan(item)
        self.assertEqual((result.status, result.session_id, result.reason), (None, None, "no_session_identity"))
        self.assertEqual(open_descriptors(), before)
        self.assertTrue(self.adapter.due(item, 1.0))  # the backoff of no identity, not of a failure
        self.assertEqual(self.scan(self.child([self.rollout(SID2)])).session_id, SID2)

    def test_a_denied_descriptor_table_is_no_identity_and_other_errors_fail(self):
        item = self.child([self.rollout(SID)])
        self.scan(root(os.getpid(), 1, agent="codex"))  # opens the adapter's kept /proc descriptor
        for call in ("fd", "scandir"):
            for error in (errno.EACCES, errno.EPERM, errno.EMFILE, errno.EIO):
                with self.subTest(call=call, error=errno.errorcode[error]):
                    def fail(*args, **kwargs):
                        if call == "scandir" or args[0] == "fd":
                            raise OSError(error, os.strerror(error))
                    before = open_descriptors()
                    with mock.patch.object(ae, "os", CountingOs(hooks={"open" if call == "fd" else call: fail})):
                        result = self.scan(item)
                    denied = error in (errno.EACCES, errno.EPERM)
                    self.assertEqual((result.status, result.reason),
                                     (None, "no_session_identity" if denied else "agent_file_unreadable"))
                    self.assertEqual(open_descriptors(), before)
        self.assertEqual(self.scan(item).session_id, SID)


class DescriptorExhaustion(CodexFixture):
    def test_nothing_escapes_or_leaks_when_descriptors_run_out(self):
        import resource
        config = self.base / "claude"
        (config / "sessions").mkdir(parents=True, mode=0o700)
        config.chmod(0o700)
        (config / "sessions" / f"{PID}.json").write_text(json.dumps(record()))
        roots = [root(), self.child([self.rollout(SID2)])]
        roots[1].age_seconds = 10.0
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        outcomes = set()
        for spare in range(9):
            evidence = ae.AgentEvidence(("claude", "codex"), claude_config_dir=config, codex_home=self.home,
                                        namespace=NS, machine=MACHINE)
            before = open_descriptors()
            results = []
            try:
                # Leave `spare` descriptors (listing /proc/self/fd holds one while it counts).
                resource.setrlimit(resource.RLIMIT_NOFILE, (before - 1 + spare, hard))
                for call in range(3):
                    results.append(evidence.observe(roots, 10.0 + 40 * call))
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
                evidence.close()
            self.assertEqual(open_descriptors(), before, spare)
            for result in results:
                for evidence_result in result.values():
                    outcomes.add((evidence_result.status, evidence_result.reason))
                    if evidence_result.status == "verified":
                        self.assertIn(evidence_result.session_id, (SID, SID2))
        # Running out of descriptors is a failure (rule 13), never "nothing to find".
        self.assertLessEqual(outcomes, {("verified", None), (None, "agent_file_unreadable")})
        self.assertEqual({result.status for result in results[-1].values()}, {"verified"})


class CodexCadence(unittest.TestCase):
    def setUp(self):
        self.adapter = ae.CodexDescriptors("/nonexistent-codex-home")
        self.results = []
        self.scans = 0

        def fake(key, now):
            self.scans += 1
            return self.results.pop(0) if self.results else ae._failure(ae.CODEX_ROLLOUT_DESCRIPTOR,
                                                                        "no_session_identity")
        self.enterContext(mock.patch.object(self.adapter, "_scan", side_effect=fake))
        self.root = root(agent="codex")

    def due_times(self, until, step=1.0):
        times, now = [], 0.0
        while now <= until:
            if self.adapter.due(self.root, now):
                times.append(now)
                self.adapter.lookup(self.root, now)
            else:
                self.adapter.lookup(self.root, now)
            now += step
        return times

    def test_first_minute_every_call_then_backoff(self):
        times = self.due_times(200.0)
        self.assertEqual(times[:61], [float(t) for t in range(61)])
        self.assertEqual(times[61:], [65.0, 75.0, 95.0, 125.0, 155.0, 185.0])
        self.assertEqual(self.scans, len(times))

    def test_found_rescans_every_thirty_seconds(self):
        found = ae.Evidence("verified", SID, ae.CODEX_ROLLOUT_DESCRIPTOR, None, 1, None, (SID,))
        self.results = [found] * 10
        self.assertEqual(self.due_times(95.0), [0.0, 30.0, 60.0, 90.0])
        self.assertEqual(self.adapter.lookup(self.root, 96.0), found)

    def test_unreadable_waits_the_period(self):
        self.results = [ae._failure(ae.CODEX_ROLLOUT_DESCRIPTOR, "agent_file_unreadable")] * 5
        self.assertEqual(self.due_times(61.0), [0.0, 30.0, 60.0])

    def test_clock_going_back_and_new_instance(self):
        self.adapter.lookup(self.root, 100.0)
        self.adapter.lookup(self.root, 200.0)
        self.assertTrue(self.adapter.due(self.root, 50.0))
        self.assertTrue(self.adapter.due(root(agent="codex", start=START + 1), 200.0))
        self.adapter.retain([])
        self.assertEqual(self.adapter._scans, {})


if __name__ == "__main__":
    unittest.main()
