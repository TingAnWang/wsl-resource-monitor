"""Short, bounded systemd queries and kernel checks for owned transient units."""

from contextlib import contextmanager
import errno
import fcntl
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import threading
import time

CGROUP = Path("/sys/fs/cgroup")
RUNTIME = Path(f"/run/user/{os.getuid()}")
USER_GROUP = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"
SLICE = "deltaresource.slice"
SLICE_PATH = f"{USER_GROUP}/{SLICE}"
SLICE_LABEL = "Delta Resource aggregate v1"
JOB_PREFIX = "delta-resource-"
JOB_LABEL = "Delta Resource job "
SYSTEMCTL = "/usr/bin/systemctl"
BUSCTL = "/usr/bin/busctl"
RUN = "/usr/bin/systemd-run"
MANAGER = "org.freedesktop.systemd1"
MANAGER_PATH = "/org/freedesktop/systemd1"
REQUIRED = {"cpu", "memory", "pids"}
STOP_SECONDS = 2
HEX_ID = re.compile("[0-9a-f]{32}")
OBSERVATION_BATCH_SIZE = 32
_OBSERVATION_BYTES = 64 * 1024
_OBSERVATION_LOCK = threading.Lock()
_OBSERVATION_PENDING = None  # Only a client awaiting cleanup, never a manager reply.
# Request only bounded identity/policy fields. In particular, RequiredBy can
# grow with every sibling, including services outside this observation.
_SLICE_FIELDS = frozenset(("Id", "ActiveState", "Transient", "Description",
                           "InvocationID", "Slice", "ControlGroup", "Delegate"))
_SERVICE_FIELDS = _SLICE_FIELDS | {"KillMode", "SendSIGKILL", "TimeoutStopUSec",
                                   "OOMPolicy", "Restart"}


class ControlError(RuntimeError):
    """The requested enforcement or unit identity could not be established."""


class ManagerError(ControlError):
    """An unavailable manager leaves liveness unknown."""


def unit_name(job_id):
    if not isinstance(job_id, str) or not HEX_ID.fullmatch(job_id):
        raise ControlError("expected a 32-digit lowercase hexadecimal job ID")
    return JOB_PREFIX + job_id + ".service"


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _output(*command, timeout=4):
    try:
        return subprocess.run(command, capture_output=True, text=True, check=True,
                              timeout=timeout, env={**os.environ, "LC_ALL": "C"}).stdout.strip()
    except subprocess.TimeoutExpired:
        raise ManagerError(f"{command[0]} timed out") from None
    except subprocess.CalledProcessError as error:
        # Only management commands without the payload or its environment go here.
        raise ManagerError(error.stderr.strip()[:400] or f"{command[0]} failed") from None


def show(unit=None):
    fields = "Version,ControlGroup"
    if unit:
        fields = ("Id,Slice,ActiveState,ControlGroup,LoadState,Transient,Description,"
                  "InvocationID,RequiredBy,MainPID,KillMode,SendSIGKILL,TimeoutStopUSec,"
                  "Nice,OOMPolicy,Delegate,Restart")
    output = _output(SYSTEMCTL, "--user", "--no-pager", "show", "--all",
                     "--property=" + fields, *(["--", unit] if unit else []))
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _read_observation(proc, deadline):
    data = bytearray()
    with proc.stdout, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ManagerError("unit observation timed out")
            chunk = os.read(proc.stdout.fileno(), 16384)
            if not chunk:
                break
            if len(data) + len(chunk) > _OBSERVATION_BYTES:
                raise ManagerError("oversized unit observation")
            data.extend(chunk)
        if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
            raise ManagerError("unit observation failed")
    return data


def _retire_observation(proc, *, stop=False):
    """A later attempt may retry pipe cleanup and reap, without waiting again."""
    try:
        proc.stdout.close()
    except Exception:
        pass
    try:
        exited = proc.poll() is not None  # Popen.poll reaps an exited child.
    except Exception:
        exited = False
    if stop and not exited:
        try:
            proc.kill()
        except Exception:
            pass  # Still try to reap after a failed or raced signal.
        try:
            exited = proc.wait(timeout=0.25) is not None
        except Exception:
            pass
    return exited and proc.stdout.closed


def _observation_output(units):
    """One bounded observation client, including any unresolved cleanup."""
    global _OBSERVATION_PENDING
    if not _OBSERVATION_LOCK.acquire(blocking=False):
        raise ManagerError("another unit observation is in progress")
    try:
        if _OBSERVATION_PENDING is not None:
            if not _retire_observation(_OBSERVATION_PENDING):
                raise ManagerError("previous unit observation cleanup pending")
            _OBSERVATION_PENDING = None
        command = [SYSTEMCTL, "--user", "--no-pager", "show", "--all",
                   "--property=" + ",".join(sorted(_SERVICE_FIELDS)), "--", *units]
        deadline = time.monotonic() + 4
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
        _OBSERVATION_PENDING = proc
        try:
            data = _read_observation(proc, deadline)
        except BaseException as error:
            if _retire_observation(proc, stop=True):
                _OBSERVATION_PENDING = None
            elif isinstance(error, Exception):
                raise ManagerError("unit observation cleanup pending") from None
            raise
        _OBSERVATION_PENDING = None  # Successful read includes closed stdout and wait().
        return data
    except subprocess.TimeoutExpired:
        raise ManagerError("unit observation timed out") from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ManagerError("unit observation unavailable") from None
    finally:
        _OBSERVATION_LOCK.release()


def _parse_observation(units, data):
    # systemctl show separates units with a blank line. Match by exact Id,
    # independent of response order. Even the last property must be complete.
    if not data.endswith(b"\n") or not data.isascii() or len(data) > _OBSERVATION_BYTES:
        raise ManagerError("invalid or truncated unit observation")
    blocks = data[:-1].decode("ascii").split("\n\n")
    if len(blocks) != len(units):
        raise ManagerError("incomplete or ambiguous unit observation")
    result = {}
    for block in blocks:
        props = {}
        for line in block.split("\n"):
            key, sep, value = line.partition("=")
            if not sep or key not in _SERVICE_FIELDS or key in props or not value.isprintable():
                raise ManagerError("invalid or duplicate unit property")
            props[key] = value
        unit = props.get("Id")
        if unit not in units or unit in result:
            raise ManagerError("unexpected or duplicate observed unit")
        if props.keys() != (_SLICE_FIELDS if unit == SLICE else _SERVICE_FIELDS):
            raise ManagerError("incomplete or unexpected unit properties")
        result[unit] = props
    return result


def observe_units(jobs):
    """One read-only inspection. Neither input records nor aliases supply unit names."""
    if not 1 <= len(jobs) <= OBSERVATION_BATCH_SIZE:
        raise ManagerError("invalid observation batch size")
    units = [SLICE, *(unit_name(job["job_id"]) for job in jobs)]
    if len(set(units)) != len(units):
        raise ManagerError("duplicate unit in observation request")
    result = _parse_observation(units, _observation_output(units))
    return _owned_slice(result.pop(SLICE)), result


def cgroup_path(relative):
    path = CGROUP / relative.lstrip("/")
    try:
        valid = path.is_relative_to(CGROUP) and path.resolve(strict=True) == path
    except RuntimeError:  # Python 3.12 resolves a symlink loop as RuntimeError.
        valid = False
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        valid = False
    if not valid:
        raise ControlError("invalid cgroup path")
    return path


def check_manager():
    manager = show()
    if manager.get("ControlGroup") != USER_GROUP:
        raise ControlError("cannot identify the local systemd user manager")
    controllers = set((cgroup_path(USER_GROUP) / "cgroup.controllers").read_text().split())
    if missing := REQUIRED - controllers:
        raise ControlError("missing user cgroup v2 controllers: " + ", ".join(sorted(missing)))
    return manager


@contextmanager
def manager_lock(timeout=12):
    """Serialize slice mutations and launches across all state directories for this UID."""
    directory = RUNTIME
    info = directory.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ControlError("expected a private local user runtime directory")
    fd = os.open(directory / "delta-resource.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                 os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise ControlError("invalid manager lock")
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise ControlError("timed out acquiring the user manager lock")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def read_limits(relative, requested):
    """Require exact cgroup v2 values including the 100 ms CPU period and swap cap."""
    path = cgroup_path(relative)
    expected = {
        "cpu.max": f"{requested['cpu_percent'] * 1000} 100000",
        "memory.max": str(requested["memory_max_bytes"]),
        "memory.swap.max": str(requested["memory_swap_max_bytes"]),
        "pids.max": str(requested["tasks_max"]),
    }
    actual = {key: (path / key).read_text().strip() for key in expected}
    for key, value in expected.items():
        if actual[key] != value:
            raise ControlError(f"{relative} {key} expected {value}, read {actual[key]}")
    return {
        "cpu_percent": int(actual["cpu.max"].split()[0]) // 1000,
        "memory_max_bytes": int(actual["memory.max"]),
        "memory_swap_max_bytes": int(actual["memory.swap.max"]),
        "tasks_max": int(actual["pids.max"]),
        "cgroup_files": actual,
    }


def _require(properties, expected):
    for key, value in expected.items():
        if properties.get(key) != value:
            raise ControlError(f"unit identity or policy mismatch at {key}")
    if not HEX_ID.fullmatch(properties.get("InvocationID", "")):
        raise ControlError("unit has no valid InvocationID")


def _owned_slice(props):
    _require(props, {
        "Id": SLICE, "ActiveState": "active", "Transient": "yes",
        "Description": SLICE_LABEL, "ControlGroup": SLICE_PATH,
    })
    return props["InvocationID"]


def _empty(path):
    """Only a complete reading with a single populated 0 establishes emptiness."""
    counters = {}
    for line in (path / "cgroup.events").read_text().splitlines():
        key, _, value = line.partition(" ")
        if (not key or key in counters or not key.isidentifier()
                or not value.isascii() or not value.isdecimal()):
            raise ControlError("cannot confirm exit, malformed or duplicate cgroup.events counter")
        counters[key] = value
    if counters.get("populated") not in ("0", "1"):
        raise ControlError("cannot confirm exit, invalid cgroup.events population")
    return counters["populated"] == "0"


def _idle(props):
    return props.get("RequiredBy") == "" and _empty(cgroup_path(SLICE_PATH))


def release_idle_slice(invocation):
    """Called under manager_lock. Never stop a slice with another service or unknown owner."""
    props = show(SLICE)
    if props.get("ActiveState") != "active" or props.get("InvocationID") != invocation:
        return
    _owned_slice(props)
    if _idle(props):
        _output(SYSTEMCTL, "--user", "stop", "--", SLICE)


def acquire_slice(limits):
    """Called under manager_lock. No set-property drop-ins, no changes to running jobs."""
    props = show(SLICE)
    if props.get("ActiveState") == "active":
        existing = _owned_slice(props)
        try:
            read_limits(SLICE_PATH, limits)
            return existing
        except ControlError:
            if not _idle(props):
                raise ControlError("active aggregate limits differ, refusing to reconfigure") from None
            release_idle_slice(existing)
    elif props.get("ActiveState") != "inactive":
        raise ControlError("aggregate slice is not ready")

    _output(BUSCTL, "--user", "call", MANAGER, MANAGER_PATH, MANAGER + ".Manager",
            "StartTransientUnit", "ssa(sv)a(sa(sv))", SLICE, "fail", "6",
            "Description", "s", SLICE_LABEL,
            "CPUQuotaPerSecUSec", "t", str(limits["cpu_percent"] * 10000),
            "CPUQuotaPeriodUSec", "t", "100000",
            "MemoryMax", "t", str(limits["memory_max_bytes"]),
            "MemorySwapMax", "t", str(limits["memory_swap_max_bytes"]),
            "TasksMax", "t", str(limits["tasks_max"]), "0")
    end = time.monotonic() + 2
    props = show(SLICE)
    while props.get("ActiveState") in ("inactive", "activating") and time.monotonic() < end:
        time.sleep(0.02)
        props = show(SLICE)
    invocation = _owned_slice(props)
    try:
        read_limits(SLICE_PATH, limits)
    except (OSError, ControlError):
        release_idle_slice(invocation)
        raise
    return invocation


def _require_service(props, job_id, invocation, *, observing):
    unit = unit_name(job_id)
    if props.get("ActiveState") != "active" and not (observing and props.get("ActiveState") == "deactivating"):
        raise ControlError("unit is not active")
    _require(props, {
        "Id": unit, "Slice": SLICE, "Transient": "yes",
        "ControlGroup": f"{SLICE_PATH}/{unit}", "InvocationID": invocation,
        "Description": JOB_LABEL + job_id, "KillMode": "control-group",
        "SendSIGKILL": "yes", "TimeoutStopUSec": f"{STOP_SECONDS}s",
        "OOMPolicy": "kill", "Delegate": "no", "Restart": "no",
    })
    return props


def _service(job_id, invocation, *, observing=False):
    return _require_service(show(unit_name(job_id)), job_id, invocation, observing=observing)


def verify(job_id, invocation, pid, limits, aggregate_invocation):
    unit = unit_name(job_id)
    props = _service(job_id, invocation)
    path = props["ControlGroup"]
    if props.get("MainPID") != str(pid) or os.getpriority(os.PRIO_PROCESS, pid) != limits["nice"]:
        raise ControlError("helper PID or scheduling priority mismatch")
    if _owned_slice(show(SLICE)) != aggregate_invocation:
        raise ControlError("aggregate InvocationID changed")
    escaped = unit.replace("-", "_2d").replace(".", "_2e")
    runtime = _output(BUSCTL, "--user", "get-property", MANAGER,
                      MANAGER_PATH + "/unit/" + escaped, MANAGER + ".Service", "RuntimeMaxUSec")
    if runtime != f"t {limits['wall_seconds'] * 1000000}":
        raise ControlError("wall limit mismatch")
    return {
        "unit": unit, "invocation_id": invocation, "cgroup_path": path,
        "cgroup_inode": cgroup_path(path).stat().st_ino,
        "aggregate_invocation_id": aggregate_invocation,
        "effective_limits": {
            **read_limits(path, limits),
            "aggregate": read_limits(SLICE_PATH, limits["aggregate"]),
            "wall_seconds": limits["wall_seconds"], "nice": limits["nice"],
            "kill_mode": props["KillMode"], "stop_grace_seconds": STOP_SECONDS,
            "oom_policy": props["OOMPolicy"],
        },
    }


def record_unit(job, *, boot=None):
    job_id = job["job_id"]
    if job.get("record_consistent") is False:
        raise ControlError("inconsistent job evidence")
    if boot is None:
        boot = boot_id()
    if job.get("receipt") or job.get("host", {}).get("boot_id") != boot:
        raise ControlError("completed job or boot identity mismatch")
    unit = unit_name(job_id)
    if job.get("unit") != unit or job.get("cgroup_path") != f"{SLICE_PATH}/{unit}":
        raise ControlError("incomplete or mismatched job identity")
    return unit


def check_observation(job, invocation, services, boot=None):
    """Check one observation only. Control and closeout always call check_identity."""
    unit = record_unit(job, boot=boot)
    if job.get("aggregate_invocation_id") != invocation:
        raise ControlError("aggregate invocation mismatch")
    props = _require_service(services[unit], job["job_id"], job.get("invocation_id"), observing=True)
    inode = job.get("cgroup_inode")
    if type(inode) is not int or cgroup_path(props["ControlGroup"]).stat().st_ino != inode:
        raise ControlError("cgroup inode mismatch")
    return props["ActiveState"]


def check_identity(job, *, observing=False):
    record_unit(job)
    if job.get("aggregate_invocation_id") != _owned_slice(show(SLICE)):
        raise ControlError("aggregate invocation mismatch")
    props = _service(job["job_id"], job.get("invocation_id"), observing=observing)
    if cgroup_path(props["ControlGroup"]).stat().st_ino != job.get("cgroup_inode"):
        raise ControlError("cgroup inode mismatch")
    return props["ActiveState"]


def stop_owned(job, *, wait=True):
    """Recheck identity under manager_lock and dispatch. The caller verifies cleanup separately."""
    check_identity(job)
    _output(SYSTEMCTL, "--user", *([] if wait else ["--no-block"]),
            "stop", "--", unit_name(job["job_id"]), timeout=7)


def confirm_empty(job, timeout=0):
    """Only the disappearance of the directory or an explicit populated=0 proves exit."""
    path = CGROUP / job["cgroup_path"].lstrip("/")
    end = time.monotonic() + timeout

    def present():
        try:
            inode = path.stat().st_ino
        except FileNotFoundError:
            return False
        if inode != job["cgroup_inode"]:
            raise ControlError("cgroup identity changed during cleanup")
        return True

    while present():
        try:
            empty = _empty(path)
        except FileNotFoundError:
            # A group may vanish between stat and read. A missing counter alone
            # does not establish that any processes have exited.
            if not present():
                return
            raise ControlError("cannot confirm exit, cgroup.events missing in existing group") from None
        if not present() or empty:
            return
        if time.monotonic() >= end:
            raise ControlError("job cgroup is still populated")
        time.sleep(0.05)


def service_command(job_id, limits, use_pty, address):
    # No command arguments, cwd or environment on the systemd command line.
    helper = [sys.executable, "-I", "-S", "-B", str(Path(__file__).with_name("_gate.py")), address]
    if any(any(c in arg for c in '\n\r"%$\\') for arg in helper):
        raise ControlError("unsupported character in Python or helper installation path")
    post = " ".join(f'"{arg}"' for arg in [*helper, "post"])
    settings = {
        "CPUQuota": f"{limits['cpu_percent']}%", "CPUQuotaPeriodSec": "100ms",
        "MemoryMax": limits["memory_max_bytes"], "MemorySwapMax": limits["memory_swap_max_bytes"],
        "TasksMax": limits["tasks_max"], "Nice": limits["nice"],
        "RuntimeMaxSec": f"{limits['wall_seconds']}s",
        "TimeoutStopSec": f"{STOP_SECONDS}s", "KillMode": "control-group",
        "SendSIGKILL": "yes", "OOMPolicy": "kill", "ExecStopPost": post,
    }
    return [
        RUN, "--user", "--quiet", "--no-ask-password", "--collect", "--wait",
        "--pty" if use_pty else "--pipe", "--service-type=exec", "--expand-environment=no",
        "--unit=" + unit_name(job_id), "--description=" + JOB_LABEL + job_id,
        "--slice=" + SLICE, *(f"--property={k}={v}" for k, v in settings.items()),
        "--", *helper, "start",
    ]
