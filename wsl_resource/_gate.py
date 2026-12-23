"""Isolated systemd entry point. No user code runs until verification succeeds.

This process is charged to the job's CPU quota. It imports only built-in modules and the
json accelerator, because socket, json, struct and signal would more than double its
start-up CPU. The messages and the request keep the format of json.dumps and json.loads.
"""

import posix
import sys
from _signal import SIG_DFL, SIGPIPE, SIGXFSZ, signal
from _socket import AF_UNIX, SO_PEERCRED, SOCK_STREAM, SOL_SOCKET, socket

try:
    from _json import encode_basestring_ascii as quote, make_scanner
except ImportError:  # An interpreter without the accelerator: same format, slower start.
    from json import JSONDecoder
    from json.encoder import py_encode_basestring_ascii as quote

    def make_scanner(rules):
        return JSONDecoder().scan_once


class Rules:
    """json.loads' defaults, for make_scanner."""
    strict = True
    object_hook = object_pairs_hook = None
    parse_float, parse_int = float, int
    parse_constant = {"-Infinity": float("-inf"), "Infinity": float("inf"), "NaN": float("nan")}.__getitem__


def environ(key):
    """os.environ[key], with the same decoding."""
    return posix.environ[key.encode()].decode(sys.getfilesystemencoding(), "surrogateescape")


def main(address, phase):
    post = phase == "post"
    conn = socket(AF_UNIX, SOCK_STREAM)  # Close-on-exec, as every Python socket.
    conn.settimeout(1 if post else 8)
    conn.connect("\0" + address)
    if int.from_bytes(conn.getsockopt(SOL_SOCKET, SO_PEERCRED, 12)[4:8], sys.byteorder) != posix.getuid():
        return 0 if post else 125
    info = {"phase": phase, "invocation_id": environ("INVOCATION_ID")}
    if post:
        for key in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"):
            info[key.lower()] = environ(key) if key.encode() in posix.environ else None
    # json.dumps(info): default separators, ensure_ascii.
    fields = (f"{quote(key)}: {'null' if value is None else quote(value)}" for key, value in info.items())
    conn.sendall(("{" + ", ".join(fields) + "}\n").encode())
    if post:
        # Keep the group's final counters readable until the launcher samples them.
        conn.recv(1)
        return 0
    chunks = []
    while chunk := conn.recv(65536):
        chunks.append(chunk)
    # json.loads(data): the launcher sends ASCII from json.dumps.
    text = b"".join(chunks).decode("utf-8", "surrogatepass").strip(" \t\n\r")
    request, end = make_scanner(Rules)(text, 0)
    if end != len(text):
        raise ValueError("extra data after the request")
    try:
        posix.chdir(request["cwd"])
        posix.umask(request["umask"])
        # Python ignores these signals by default. Restore ordinary exec semantics.
        for sig in (SIGPIPE, SIGXFSZ):
            signal(sig, SIG_DFL)
        posix.execve(request["executable"], request["argv"], request["env"])
    except OSError as error:
        conn.sendall(str(error.errno).encode())
        return 126


if __name__ == "__main__":
    try:
        code = main(*sys.argv[1:])
    except Exception:
        # Fail closed on launcher loss or a request this gate does not understand.
        # An unavailable post observer must not mask the job's exit.
        code = 0 if sys.argv[-1] == "post" else 125
    # Nothing is buffered. Skipping the interpreter's teardown saves the job about 1 ms.
    posix._exit(code)
