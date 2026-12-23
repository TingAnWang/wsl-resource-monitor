"""Private fixed-plan helper. Executed with isolated Python from this installation."""

import json
import os
from pathlib import Path
import select
import signal
import stat
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wsl_resource import backend, config


# Percent of a logical CPU, MiB, tasks, service watchdog seconds. No swap.
GROUP = (60, 256, 24)
PLANS = {
    "cpu": (35, 96, 12, 12),
    "memory": (40, 64, 12, 12),
    "tasks": (40, 96, 8, 12),
    "timeout": (40, 96, 12, 5),
    "stop": (50, 96, 12, 18),
    "cancel": (50, 96, 12, 18),
}


def limits(cpu, memory, tasks):
    return {"cpu_percent": cpu, "memory_max_bytes": memory * config.MIB,
            "memory_swap_max_bytes": 0, "tasks_max": tasks}


def requested(mode):
    cpu, memory, tasks, wall = PLANS[mode]
    return {**limits(cpu, memory, tasks), "wall_seconds": wall, "aggregate": limits(*GROUP),
            "nice": 10, "threads": 1, "gpu_visibility": "hide"}


def publish(path, data):
    """Single writer per marker. Never let readers see a partial release."""
    tmp = path.with_suffix(".new")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(json.dumps(data, allow_nan=False).encode())
    tmp.replace(path)


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= 32768):
            raise ValueError("invalid marker")
        raw = os.read(fd, info.st_size)
        if len(raw) != info.st_size:
            raise ValueError("incomplete marker")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("invalid marker")
        return value
    finally:
        os.close(fd)


def _wait(path, seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            return read(path)
        except FileNotFoundError:
            time.sleep(0.02)
    raise TimeoutError


def _launch(state, mode):
    # Use the existing isolated service launcher, including its own verification,
    # watchdog, post-stop counters, cancellation protocol and durable receipt.
    from wsl_resource import cli, runner
    cpu, memory, tasks, wall = PLANS[mode]
    args = cli.parser().parse_args([
        "run", "--batch", "--name", mode, "--wall-seconds", str(wall),
        "--cpu-percent", str(cpu), "--memory-mib", str(memory), "--tasks", str(tasks),
        "--swap-mib", "0", "--group-swap-mib", "0", "--group-cpu-percent", str(GROUP[0]),
        "--group-memory-mib", str(GROUP[1]), "--group-tasks", str(GROUP[2]), "--",
        sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), "payload", mode,
    ])
    if args.command.pop(0) != "--" or config.requested_limits(args) != requested(mode):
        return 125
    job = runner.Job(args, state)
    publish(state / "assigned", {"job_id": job.job_id})
    return job.run()


def _identity():
    return {"pid": os.getpid(), "sid": os.getsid(0),
            "start_ticks": int(Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()[19]),
            "cgroup": Path("/proc/self/cgroup").read_text().strip()}


def _inside(mode, job_id):
    relative = backend.SLICE_PATH + "/" + backend.unit_name(job_id)
    identity = _identity()
    if (identity["cgroup"] != "0::" + relative
            or any(os.environ.get(k) != v for k, v in config.GPU_HIDE.items())):
        raise backend.ControlError("unexpected service")
    return {"identity": identity, "job_id": job_id, "mode": mode,
            "inode": backend.cgroup_path(relative).stat().st_ino,
            "slice_inode": backend.cgroup_path(backend.SLICE_PATH).stat().st_ino,
            "unit": backend.read_limits(relative, requested(mode)),
            "aggregate": backend.read_limits(backend.SLICE_PATH, limits(*GROUP))}


def task_events(group):
    values = [line.split()[1:] for line in (group / "pids.events").read_text().splitlines()
              if line.split()[:1] == ["max"]]
    if len(values) != 1 or len(values[0]) != 1:
        raise ValueError("missing task counter")
    return int(values[0][0])


def _tasks(group):
    before = task_events(group)
    children = []
    reader, writer = os.pipe()
    failure = None
    try:
        for _ in range(16):
            try:
                pid = os.fork()
            except OSError as exc:
                failure = exc.errno
                break
            if pid == 0:
                try:
                    os.close(writer)
                    select.select([reader], [], [], 4)
                finally:
                    os._exit(0)
            children.append(pid)
        result = dict(children=len(children), failure=failure, before=before,
                      after=task_events(group), current=int((group / "pids.current").read_text()))
    finally:
        os.close(writer)
        os.close(reader)
        until = time.monotonic() + 2
        for pid in children:
            while not os.waitpid(pid, os.WNOHANG)[0]:
                if time.monotonic() >= until:
                    raise TimeoutError
                time.sleep(0.01)
    return result


def _payload(state, mode):
    job_id = os.environ.get("WSL_RESOURCE_JOB_ID") or os.environ["DELTA_RESOURCE_JOB_ID"]
    ready = _inside(mode, job_id)
    if mode in ("stop", "cancel"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    publish(state / "ready", ready)
    go = _wait(state.parent / "go", 8)
    if go.get(mode) != job_id or _inside(mode, job_id) != ready:
        return 125
    publish(state / "running", {"job_id": job_id})
    if mode in ("cpu", "stop", "cancel"):
        start = time.monotonic()
        end = start + 3.2
        while time.monotonic() < end:
            pass
        publish(state / "burned", {"start": start, "finish": time.monotonic()})
        if mode == "cpu":
            if _wait(state / "finish", 4).get("job_id") != job_id:
                return 125
        else:
            time.sleep(16)
    elif mode == "memory":
        blocks = []
        for _ in range(12):
            block = bytearray(10 * config.MIB)
            for offset in range(0, len(block), 4096):
                block[offset] = 1
            blocks.append(block)
        return 63  # Surviving the allocation must fail this test.
    elif mode == "tasks":
        group = backend.cgroup_path(backend.SLICE_PATH + "/" + backend.unit_name(job_id))
        publish(state / "attempt", _tasks(group))
    elif mode == "timeout":
        if os.fork() == 0:
            try:
                os.setsid()
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                publish(state / "descendant", {**_identity(),
                        "ignores_term": signal.getsignal(signal.SIGTERM) == signal.SIG_IGN})
                time.sleep(16)
            finally:
                os._exit(0)
        time.sleep(16)
    return 0


if __name__ == "__main__":
    try:
        role, selected = sys.argv[1:]
        work = Path.cwd()
        meta = work.stat()
        if (selected not in PLANS or selected != work.name or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or not sys.flags.isolated):
            sys.exit(125)
        sys.exit({"launch": _launch, "payload": _payload}[role](work, selected))
    except (OSError, KeyError, ValueError, RuntimeError):
        sys.exit(125)
