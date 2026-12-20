"""Isolated systemd entry point. No user code runs until verification succeeds."""

import json
import os
import socket
import struct
import sys


def main():
    address, phase = sys.argv[1:]
    post = phase == "post"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(1 if post else 8)
        conn.connect("\0" + address)
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            return 125
        info = {"phase": phase, "invocation_id": os.environ["INVOCATION_ID"]}
        if post:
            for key in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"):
                info[key.lower()] = os.environ.get(key)
        conn.sendall(json.dumps(info).encode() + b"\n")
        if post:
            # Keep the group's final counters readable until the launcher samples them.
            conn.recv(1)
            return 0
        with conn.makefile("rb") as stream:
            request = json.load(stream)
        try:
            os.chdir(request["cwd"])
            os.umask(request["umask"])
            # Python ignores these signals by default. Restore ordinary exec semantics.
            import signal
            for sig in (signal.SIGPIPE, signal.SIGXFSZ):
                signal.signal(sig, signal.SIG_DFL)
            os.execve(request["executable"], request["argv"], request["env"])
        except OSError as error:
            conn.sendall(str(error.errno).encode())
            return 126


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError):
        # Fail closed on launcher loss. An unavailable post observer must not mask the exit.
        sys.exit(0 if sys.argv[-1] == "post" else 125)
