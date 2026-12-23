"""The launch gate (wsl_resource/_gate.py) as systemd runs it, against a fake launcher.

The gate runs as a real `python -I -S -B` process on a real abstract socket, except where
a property cannot be produced without privileges (a peer with another uid): those run the
gate file in-process with a fake socket.
"""

import io
import os
import posix
import random
import runpy
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

try:
    from .test_scenarios import switch
except ImportError:
    from test_scenarios import switch

GATE = Path(__file__).resolve().parents[1] / "wsl_resource" / "_gate.py"
UID = os.getuid()
INVOCATION = "0123456789abcdef0123456789abcdef"


def command(gate, address, phase):
    return [sys.executable, "-I", "-S", "-B", str(gate), address, phase]


class Run:
    """One gate process and the launcher's side of its socket."""

    def __init__(self, gate, phase, env, listen=True):
        self.address = "delta-resource-test-" + uuid4().hex
        self.listener = None
        if listen:
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind("\0" + self.address)
            self.listener.listen(1)
            self.listener.settimeout(10)
        self.process = subprocess.Popen(command(gate, self.address, phase), env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        self.conn = None

    def accept(self):
        self.conn = self.listener.accept()[0]
        self.conn.settimeout(10)
        hello = b""
        while not hello.endswith(b"\n") and (chunk := self.conn.recv(1)):
            hello += chunk
        return hello

    def request(self, data):
        self.conn.sendall(data)
        self.conn.shutdown(socket.SHUT_WR)

    def wait(self, timeout=10):
        return self.process.wait(timeout)

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self.process.stdin.close()
        for sock in (self.conn, self.listener):
            if sock is not None:
                sock.close()


def gate_env(**extra):
    return {b"PATH": b"/usr/bin:/bin", b"INVOCATION_ID": INVOCATION.encode(), **extra}


def json_request(**fields):
    import json
    return json.dumps(fields).encode()


def proc(pid, name):
    return Path(f"/proc/{pid}/{name}").read_bytes()


def wait_for_exec(pid, cmdline, timeout=5):
    """Wait until PID runs CMDLINE and is asleep (the payload blocked in its read)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc(pid, "cmdline") == cmdline and "\nState:\tS" in proc(pid, "status").decode():
            return True
        time.sleep(0.01)
    return False


def sig_bits(pid, field):
    for line in proc(pid, "status").decode().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1], 16)
    raise AssertionError(field)


ODD_ENV = {
    "PLAIN": "value",
    "EMPTY": "",
    "QUOTES": 'say "hi" \\ back\\slash',
    "CONTROL": "tab\tnewline\ncr\rnul-free\x01\x1f\x7f",
    "UNICODE": "caf\u00e9 \u2603 \U0001f600",
    "BYTES": "raw \udcff\udcfe end",  # Non-UTF-8 bytes, as os.environ decodes them.
    "EQUALS": "a=b=c",
    "ODD_\udce9_KEY": "x",
}


def payload_request(cwd, umask=0o027, env=ODD_ENV):
    # A builtin read blocks on the open stdin pipe: no fork, so the payload's state is stable.
    argv = ["sh-\udcff-\u00e9", "-c", "read x", "arg \"one\"", "\U0001f600"]
    return argv, json_request(argv=argv, executable="/bin/sh", cwd=cwd, env=env, umask=umask)


def encoded(text):
    return text.encode("utf-8", "surrogateescape")


class GateProcessTests(unittest.TestCase):
    gate = GATE

    def run_gate(self, phase, env=None, listen=True):
        run = Run(self.gate, phase, gate_env() if env is None else env, listen)
        self.addCleanup(run.close)
        return run

    def released(self, request):
        """Start a gate, answer its hello with REQUEST and return the run and the payload's view."""
        run = self.run_gate("start")
        self.assertEqual(run.accept(), b'{"phase": "start", "invocation_id": "%s"}\n' % INVOCATION.encode())
        run.request(request)
        return run

    def test_start_exec_hands_over_exact_argv_env_cwd_umask_and_signals(self):
        with tempfile.TemporaryDirectory() as cwd:
            argv, request = payload_request(cwd)
            run = self.released(request)
            # The socket is close-on-exec: EOF while the payload still runs.
            self.assertEqual(run.conn.recv(32), b"")
            pid = run.process.pid
            self.assertTrue(wait_for_exec(pid, b"".join(encoded(arg) + b"\0" for arg in argv)))
            self.assertIsNone(run.process.poll())
            expected = b"".join(encoded(k) + b"=" + encoded(v) + b"\0" for k, v in ODD_ENV.items())
            self.assertEqual(proc(pid, "environ"), expected)
            self.assertEqual(os.readlink(f"/proc/{pid}/cwd"), cwd)
            status = proc(pid, "status").decode()
            self.assertIn("Umask:\t0027\n", status)
            ignored = sig_bits(pid, "SigIgn")
            for sig in (signal.SIGPIPE, signal.SIGXFSZ):
                self.assertFalse(ignored & (1 << (sig - 1)), sig)
            fds = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")]
            self.assertFalse([fd for fd in fds if fd.startswith("socket:")], fds)

    def test_exec_failure_reports_errno_and_exits_126(self):
        for executable, errno_ in (("/nonexistent/payload", b"2"), ("/etc/hostname", b"13")):
            with self.subTest(executable=executable):
                run = self.released(json_request(argv=["x"], executable=executable, cwd="/",
                                                 env={}, umask=0o022))
                self.assertEqual(run.conn.recv(32), errno_)
                self.assertEqual(run.wait(), 126)

    def test_unusable_cwd_reports_errno_before_any_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "ran")
            run = self.released(json_request(argv=["sh", "-c", f"touch {marker}"], executable="/bin/sh",
                                             cwd=str(Path(tmp, "missing")), env={}, umask=0o022))
            self.assertEqual(run.conn.recv(32), b"2")
            self.assertEqual(run.wait(), 126)
            self.assertFalse(marker.exists())

    def test_requests_it_does_not_understand_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "ran")
            good = dict(argv=["sh", "-c", f"touch {marker}"], executable="/bin/sh", cwd=tmp, env={},
                        umask=0o022)
            bad = [b"", b"not json", b"[]", b'"text"', json_request(**good) + b" {}",
                   json_request(**good)[:-1], json_request(**{**good, "umask": 0}).replace(b'"umask": 0', b'"umask": NaN'),
                   json_request(**good).replace(b'"sh"', b'"s\th"')]
            for key, value in (("umask", "18"), ("umask", None), ("umask", 1.5), ("argv", "sh"),
                               ("env", ["A=1"]), ("cwd", ["/"]), ("executable", None), ("argv", None)):
                bad.append(json_request(**{**good, key: value}))
            for key in good:
                bad.append(json_request(**{k: v for k, v in good.items() if k != key}))
            for request in bad:
                with self.subTest(request=request[:60]):
                    run = self.released(request)
                    self.assertEqual(run.wait(), 125)
                    self.assertFalse(marker.exists())
            # The same request, well formed, does run.
            run = self.released(json_request(**good))
            self.assertEqual(run.wait(), 0)
            self.assertTrue(marker.exists())

    def test_launcher_loss_in_start_fails_closed(self):
        # No listener at all.
        self.assertEqual(self.run_gate("start", listen=False).wait(), 125)
        # The launcher accepts and goes away before or after reading the hello.
        for read_hello in (False, True):
            with self.subTest(read_hello=read_hello):
                run = self.run_gate("start")
                if read_hello:
                    run.accept()
                else:
                    run.conn = run.listener.accept()[0]
                run.conn.close()
                self.assertEqual(run.wait(), 125)

    def test_missing_invocation_id_sends_nothing(self):
        env = gate_env()
        del env[b"INVOCATION_ID"]
        for phase, code in (("start", 125), ("post", 0)):
            with self.subTest(phase=phase):
                run = self.run_gate(phase, env)
                self.assertEqual(run.accept(), b"")
                self.assertEqual(run.wait(), code)

    def test_post_sends_systemd_result_and_waits_for_the_launcher(self):
        env = gate_env(SERVICE_RESULT=b"exit-code", EXIT_CODE=b"exited", EXIT_STATUS=b"3")
        run = self.run_gate("post", env)
        self.assertEqual(run.accept(), b'{"phase": "post", "invocation_id": "%s", "service_result": '
                                       b'"exit-code", "exit_code": "exited", "exit_status": "3"}\n'
                         % INVOCATION.encode())
        time.sleep(0.3)
        self.assertIsNone(run.process.poll(), "the gate must hold the group until the launcher samples")
        run.conn.sendall(b"1")
        self.assertEqual(run.wait(), 0)

    def test_post_missing_values_are_null(self):
        run = self.run_gate("post")
        self.assertEqual(run.accept(), b'{"phase": "post", "invocation_id": "%s", "service_result": null, '
                                       b'"exit_code": null, "exit_status": null}\n' % INVOCATION.encode())
        run.conn.close()
        self.assertEqual(run.wait(), 0)

    def test_post_never_masks_the_exit(self):
        self.assertEqual(self.run_gate("post", listen=False).wait(), 0)
        run = self.run_gate("post")
        run.accept()
        run.conn.close()
        self.assertEqual(run.wait(), 0)

    def test_post_gives_up_after_one_second(self):
        run = self.run_gate("post")
        run.accept()
        started = time.monotonic()
        self.assertEqual(run.wait(), 0)
        self.assertLess(time.monotonic() - started, 3)
        self.assertGreater(time.monotonic() - started, 0.5)


class FakeSocket:
    """Socket double for what a real peer cannot produce without privileges, and for
    running many inputs quickly. Serves `incoming` to recv and records every call."""

    def __init__(self, *args):
        self.calls = []
        FakeSocket.last = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, *args))
            return self.results.get(name)
        return record

    def recv(self, size):
        data, FakeSocket.incoming = FakeSocket.incoming[:size], FakeSocket.incoming[size:]
        self.calls.append(("recv", size))
        return data

    def makefile(self, mode):
        return io.BytesIO(self.recv(1 << 30))

    @staticmethod
    def sent_by(calls):
        return b"".join(call[1] for call in calls if call[0] == "sendall")


def run_in_process(gate, phase, peer_uid=UID, received=b"", env=None):
    """Run GATE's file as __main__ with ENV (bytes) as the systemd variables it reads.

    Returns the exit code, the socket's calls and the calls to chdir, umask, signal, execve."""
    env = {b"INVOCATION_ID": INVOCATION.encode()} if env is None else env
    FakeSocket.results = {"getsockopt": struct.pack("3i", 4242, peer_uid, 0)}
    FakeSocket.incoming = received
    effects = Mock()
    with ExitStack() as stack:
        for target in ("socket.socket", "_socket.socket"):
            stack.enter_context(patch(target, FakeSocket))
        for target in ("signal.signal", "_signal.signal"):
            stack.enter_context(patch(target, effects.signal))
        for name in ("chdir", "umask", "execve"):
            for module in (os, posix):
                stack.enter_context(patch.object(module, name, getattr(effects, name)))
        stack.enter_context(patch.object(sys, "argv", ["_gate.py", "fixture", phase]))
        exits = stack.enter_context(patch.object(posix, "_exit", side_effect=sys.exit))
        stack.enter_context(patch.dict(os.environ))
        stack.enter_context(patch.dict(posix.environ))
        for key in (b"INVOCATION_ID", b"SERVICE_RESULT", b"EXIT_CODE", b"EXIT_STATUS"):
            os.environb.pop(key, None)
            posix.environ.pop(key, None)
        os.environb.update(env)
        posix.environ.update(env)
        try:
            runpy.run_path(str(gate), run_name="__main__")
        except SystemExit as exit_:
            code = exit_.code
        else:
            code = None
        run_in_process.exits = exits.call_args_list
    return code, FakeSocket.last.calls, effects.mock_calls


class GateInProcessTests(unittest.TestCase):
    gate = GATE

    def test_foreign_peer_gets_nothing(self):
        for phase in ("start", "post"):
            with self.subTest(phase=phase):
                code, calls, effects = run_in_process(self.gate, phase, UID + 1)
                self.assertEqual([call[0] for call in calls if call[0] in ("sendall", "send", "recv")], [])
                self.assertEqual(effects, [])
                # A post-stop observer that is not ours must not mask the job's exit either.
                self.assertEqual(code, 125 if phase == "start" else 0)

    def test_exit_skips_the_interpreter_teardown(self):
        # Nothing is buffered, and teardown is about 1 ms of the job's CPU per gate run.
        for phase, peer, received, code in (("start", UID, b"", 125), ("start", UID + 1, b"", 125),
                                            ("post", UID, b"1", 0), ("post", UID + 1, b"", 0)):
            with self.subTest(phase=phase, peer=peer):
                self.assertEqual(run_in_process(self.gate, phase, peer, received)[0], code)
                self.assertEqual(run_in_process.exits, [((code,),)])

    def test_timeouts_are_set_before_connecting(self):
        for phase, timeout in (("start", 8), ("post", 1)):
            with self.subTest(phase=phase):
                code, calls, effects = run_in_process(self.gate, phase)
                names = [call[0] for call in calls]
                self.assertEqual(calls[names.index("settimeout")], ("settimeout", timeout))
                self.assertLess(names.index("settimeout"), names.index("connect"))
                self.assertEqual(calls[names.index("connect")], ("connect", "\0fixture"))
                self.assertEqual(code, 125 if phase == "start" else 0)
                self.assertEqual(effects, [])


OLD_GATE = Path(__file__).with_name("gate_85e29ee.py")
INPUTS = int(switch("GATE_INPUTS", "600"))
SYSTEMD_KEYS = (b"INVOCATION_ID", b"SERVICE_RESULT", b"EXIT_CODE", b"EXIT_STATUS")
ODD_VALUES = [b"", b"success", b"exit-code", b"0", b'"\\', b"\t\n\r\x08\x0c\x01\x1f\x7f", b"caf\xc3\xa9",
              b"\xe2\x98\x83", b"\xf0\x9f\x98\x80", b"\xff\xfe", b"\xc0\x80", b"\xed\xa0\x80", b"\x80",
              b"a=b", b"null", b"\\u0000", bytes(range(1, 256)), b"x" * 3000]


def odd_bytes(rng):
    kind = rng.randrange(4)
    if kind == 0:
        return rng.choice(ODD_VALUES)
    if kind == 1:
        return bytes(rng.randrange(1, 256) for _ in range(rng.randrange(40)))
    if kind == 2:
        chars = [chr(rng.choice((rng.randrange(1, 0x80), rng.randrange(0x80, 0x800),
                                 rng.randrange(0x800, 0xd800), rng.randrange(0xe000, 0x110000))))
                 for _ in range(rng.randrange(20))]
        return "".join(chars).encode()
    return rng.choice(ODD_VALUES) + bytes(rng.randrange(1, 256) for _ in range(3)) + rng.choice(ODD_VALUES)


def odd_env(rng):
    return {key: odd_bytes(rng) for key in SYSTEMD_KEYS if rng.random() > 0.1}


def odd_text(rng):
    return odd_bytes(rng).decode("utf-8", "surrogateescape")


def odd_request(rng):
    """A request as a launcher sends it, or one changed in type, content or framing."""
    fields = {"argv": [odd_text(rng) for _ in range(rng.randrange(1, 4))], "executable": odd_text(rng),
              "cwd": odd_text(rng), "env": {odd_text(rng): odd_text(rng) for _ in range(rng.randrange(4))},
              "umask": rng.randrange(0o1000)}
    choice = rng.randrange(6)
    if choice == 1:
        fields[rng.choice(list(fields))] = rng.choice([None, 1.5, -1, 10 ** 30, "18", [], {}, True])
    elif choice == 2:
        del fields[rng.choice(list(fields))]
    import json
    data = json.dumps(fields, ensure_ascii=rng.random() < 0.8).encode("utf-8", "surrogatepass")
    if choice == 3:
        cut = rng.randrange(len(data) + 1)
        data = data[:cut] + data[cut + rng.randrange(4):]
    elif choice == 4:
        data = rng.choice([b" \n", b"\t", b"", b"{}", b" 1"]) + data + rng.choice([b" \n", b"\r", b"", b"]", b"x"])
    elif choice == 5:
        data = data.replace(b'"umask": ', rng.choice([b'"umask": NaN, "u": ', b'"umask": Infinity, "u": ',
                                                       b'"umask": -0, "u": ', b'"umask": 1e2, "u": ']))
    return data


def effects(calls):
    """Calls as comparable text: signal numbers as plain ints (the old gate passes enums), NaN by repr."""
    plain = lambda arg: int(arg) if isinstance(arg, int) and not isinstance(arg, bool) else arg  # noqa: E731
    return [repr((name, [plain(arg) for arg in args], kwargs)) for name, args, kwargs in calls]


@unittest.skipUnless(OLD_GATE.is_file(), "the verbatim 0.7.1 gate is kept in the development tree only")
class DifferentialTests(unittest.TestCase):
    """The gate against a verbatim copy of the 0.7.1 gate: what each sends, how each exits and
    what each hands to execve must be identical for the same environment and request."""

    def test_messages_match_for_generated_environments(self):
        rng = random.Random(8765)
        for _ in range(INPUTS):
            env, phase = odd_env(rng), rng.choice(("start", "post"))
            old = run_in_process(OLD_GATE, phase, env=env)
            new = run_in_process(GATE, phase, env=env)
            self.assertEqual(old[0], new[0], (env, phase))
            self.assertEqual(FakeSocket.sent_by(old[1]), FakeSocket.sent_by(new[1]), (env, phase))

    def test_requests_decode_alike(self):
        rng = random.Random(1234)
        for _ in range(INPUTS):
            request = odd_request(rng)
            old = run_in_process(OLD_GATE, "start", received=request)
            new = run_in_process(GATE, "start", received=request)
            self.assertEqual(old[0], new[0], request)
            self.assertEqual(effects(old[2]), effects(new[2]), request)
            self.assertEqual(FakeSocket.sent_by(old[1]), FakeSocket.sent_by(new[1]), request)

    def test_same_without_the_json_accelerator(self):
        rng = random.Random(99)
        with patch.dict(sys.modules, {"_json": None}):
            for _ in range(50):
                env, request = odd_env(rng), odd_request(rng)
                for phase in ("start", "post"):
                    old = run_in_process(OLD_GATE, phase, env=env, received=request)
                    new = run_in_process(GATE, phase, env=env, received=request)
                    self.assertEqual((old[0], effects(old[2]), FakeSocket.sent_by(old[1])),
                                     (new[0], effects(new[2]), FakeSocket.sent_by(new[1])), (env, request))

    def test_real_processes_send_identical_bytes(self):
        rng = random.Random(42)
        # Every odd value in every variable, plus generated ones and missing variables.
        envs = [{key: ODD_VALUES[(i + j) % len(ODD_VALUES)] for j, key in enumerate(SYSTEMD_KEYS)}
                for i in range(0, len(ODD_VALUES), 2)]
        envs += [odd_env(rng) for _ in range(3)]
        for locale in ({}, {b"LC_ALL": b"C"}):
            for env in envs:
                for phase in ("start", "post"):
                    hellos = []
                    for gate in (OLD_GATE, GATE):
                        run = Run(gate, phase, {b"PATH": b"/usr/bin:/bin", **locale, **env})
                        try:
                            hellos.append((run.accept(), run.conn.close(), run.wait()))
                        finally:
                            run.close()
                    self.assertEqual(hellos[0], hellos[1], (locale, env, phase))

    def test_real_exec_is_identical(self):
        views = []
        with tempfile.TemporaryDirectory() as cwd:
            for gate in (OLD_GATE, GATE):
                argv, request = payload_request(cwd)
                run = Run(gate, "start", gate_env())
                self.addCleanup(run.close)
                run.accept()
                run.request(request)
                self.assertEqual(run.conn.recv(32), b"")
                pid = run.process.pid
                self.assertTrue(wait_for_exec(pid, b"".join(encoded(arg) + b"\0" for arg in argv)))
                status = [line for line in proc(pid, "status").decode().splitlines()
                          if line.split(":")[0] in ("Umask", "SigIgn", "SigBlk", "SigCgt")]
                fds = sorted(os.listdir(f"/proc/{pid}/fd"))
                views.append((proc(pid, "environ"), os.readlink(f"/proc/{pid}/cwd"), status, fds))
        self.assertEqual(views[0], views[1])


class ImportTests(unittest.TestCase):
    def imports(self, *args, env=None):
        result = subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "importtime", *args],
                                env=env, capture_output=True, timeout=30)
        return {line.rsplit("|", 1)[1].strip() for line in result.stderr.decode().splitlines()
                if line.startswith("import time:") and "|" in line} - {"imported package"}

    def test_gate_imports_only_builtins_and_the_json_accelerator(self):
        bare = self.imports("-c", "pass")
        extra = self.imports(str(GATE), "delta-resource-test-" + uuid4().hex, "post") - bare
        self.assertTrue(extra, "no import seen: -X importtime output changed?")
        foreign = {name for name in extra if name not in sys.builtin_module_names} - {"_json"}
        self.assertEqual(foreign, set())


if __name__ == "__main__":
    unittest.main()
