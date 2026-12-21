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
LAUNCH_ATTEMPTS = 3  # Shared slice checks before a launch falls back to the exclusive path.
_POLL_FIRST, _POLL_MAX = 0.002, 0.025
_OBSERVATION_BYTES = 64 * 1024
_OBSERVATION_LOCK = threading.Lock()
_OBSERVATION_PENDING = None  # Only a client awaiting cleanup, never a manager reply.
# Request only bounded identity/policy fields. In particular, RequiredBy can
# grow with every sibling, including services outside this observation.
_SLICE_FIELDS = frozenset(("Id", "ActiveState", "Transient", "Description",
                           "InvocationID", "Slice", "ControlGroup", "Delegate"))
_SERVICE_FIELDS = _SLICE_FIELDS | {"KillMode", "SendSIGKILL", "TimeoutStopUSec",
                                   "OOMPolicy", "Restart"}
# Identity and policy checks of one job: the observed fields plus its main PID.
_IDENTITY_FIELDS = _SERVICE_FIELDS | {"MainPID"}


class ControlError(RuntimeError):
    """The requested enforcement or unit identity could not be established."""


class ManagerError(ControlError):
    """An unavailable manager leaves liveness unknown."""


class LockBusy(ControlError):
    """A lock was still held by another process when its deadline passed."""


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


def show(unit=None, *, timeout=4):
    fields = "Version,ControlGroup"
    if unit:
        fields = ("Id,Slice,ActiveState,ControlGroup,LoadState,Transient,Description,"
                  "InvocationID,RequiredBy,MainPID,KillMode,SendSIGKILL,TimeoutStopUSec,"
                  "Nice,OOMPolicy,Delegate,Restart")
    output = _output(SYSTEMCTL, "--user", "--no-pager", "show", "--all",
                     "--property=" + fields, *(["--", unit] if unit else []), timeout=timeout)
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def show_with_slice(unit):
    """One systemctl show for a job's service and the slice: (service, slice) properties.

    Each block is matched by its exact Id. Anything but exactly one block per unit, each
    with only requested, distinct properties, fails closed.
    """
    output = _output(SYSTEMCTL, "--user", "--no-pager", "show", "--all",
                     "--property=" + ",".join(sorted(_IDENTITY_FIELDS)), "--", unit, SLICE)
    blocks = output.split("\n\n")
    if len(blocks) != 2:
        raise ManagerError("incomplete or ambiguous unit query")
    result = {}
    for block in blocks:
        props = {}
        for line in block.split("\n"):
            key, sep, value = line.partition("=")
            if not sep or key not in _IDENTITY_FIELDS or key in props:
                raise ManagerError("invalid or duplicate unit property")
            props[key] = value
        name = props.get("Id")
        if name not in (unit, SLICE) or name in result:
            raise ManagerError("unexpected or duplicate unit in query")
        result[name] = props
    return result[unit], result[SLICE]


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


def _runtime_directory():
    directory = RUNTIME
    info = directory.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ControlError("expected a private local user runtime directory")
    return directory


def _open_lock(path, invalid, *, create=True):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise ControlError(invalid)
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def _flock(fd, operation, end, timed_out):
    """Poll a nonblocking flock until the monotonic deadline, backing off from 2 to 25 ms."""
    delay = _POLL_FIRST
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = end - time.monotonic()
            if left <= 0:
                raise LockBusy(timed_out) from None
            time.sleep(min(delay, left))
            delay = min(delay * 2, _POLL_MAX)


class _NotNeeded(Exception):
    """manager_lock's unless check passed: nothing is held and the block did not run."""


@contextmanager
def manager_lock(timeout=12, *, shared=False, unless=None):
    """Serialize slice mutations and launches across all state directories for this UID.

    Shared holders only use a slice that already has their limits; every slice mutation
    holds the lock exclusively. Every acquirer holds the turnstile, in its own mode, while
    it waits for this lock and drops it once it has the lock. A waiting exclusive acquirer
    therefore stops new acquirers at the turnstile and waits only for the shared holders
    already inside, so a stream of shared holders cannot starve it. One deadline covers both
    waits. Lock order: a job's control lock, then the turnstile, then this lock. Never nest it.

    unless, if given, is called once the turnstile is held and before the wait for this
    lock. If it returns true, both are released and _NotNeeded is raised instead of running
    the block, so the block never runs without the lock.
    """
    directory = _runtime_directory()
    end = time.monotonic() + timeout
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    timed_out = "timed out acquiring the user manager lock"
    fd, _ = _open_lock(directory / "delta-resource.lock", "invalid manager lock")
    try:
        gate, _ = _open_lock(directory / "delta-resource.turnstile", "invalid manager lock")
        try:
            _flock(gate, mode, end, timed_out)
            if unless is not None and unless():
                raise _NotNeeded
            _flock(fd, mode, end, timed_out)
        finally:
            os.close(gate)
        yield
    finally:
        os.close(fd)


def control_path(job_id):
    """The job's control lock file, next to its stop request ID in the runtime directory."""
    return RUNTIME / (unit_name(job_id) + ".lock")


def stop_request_path(job_id):
    """The job's latest stop request ID (written by runner), next to its control lock file."""
    return RUNTIME / (unit_name(job_id) + ".stop")


# A control file names its launcher: PID, start time in clock ticks, boot ID, PID namespace.
_LAUNCHER = re.compile(r"([1-9][0-9]{0,9}) ([0-9]{1,20}) "
                       r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) ([1-9][0-9]{0,19})\n")


def _start_time(pid):
    """A process's start time in clock ticks after boot (/proc/PID/stat field 22)."""
    raw = Path(f"/proc/{pid}/stat").read_bytes()
    return int(raw[raw.rindex(b")") + 2:].split()[19])


def _launcher_identity():
    try:
        return (f"{os.getpid()} {_start_time('self')} {boot_id()} "
                f"{os.stat('/proc/self/ns/pid').st_ino}\n").encode("ascii")
    except (OSError, ValueError, IndexError):
        return b""  # Then the file is never provably stale and only its closeout removes it.


def _launcher_gone(raw):
    """The staleness rule's second half: True only if raw names a launcher that provably no
    longer exists. That is another boot, or, in this PID namespace, no such PID or a PID with
    another start time. Missing or malformed content, another PID namespace or any error in
    reading the current state is not proof, so the file stays."""
    try:
        match = _LAUNCHER.fullmatch(raw.decode("ascii"))
        current_boot, namespace = boot_id(), os.stat("/proc/self/ns/pid").st_ino
    except (OSError, ValueError):
        return False
    if match is None:
        return False
    pid, start, boot, launcher_namespace = match.groups()
    if boot != current_boot:
        return True
    if int(launcher_namespace) != namespace:
        return False
    try:
        return _start_time(pid) != int(start)
    except (FileNotFoundError, ProcessLookupError):
        return True
    except (OSError, ValueError, IndexError):
        return False


class _Control:
    """A held job control lock. The job's closeout removes the file. A stop holding it, or
    the sweep at slice release, removes it only if its launcher provably no longer exists."""

    def __init__(self, path, info, fd, job_id):
        self.path, self.info, self.fd, self.job_id = path, info, fd, job_id

    def remove(self):
        try:
            current = self.path.lstat()
            if (current.st_dev, current.st_ino) == (self.info.st_dev, self.info.st_ino):
                self.path.unlink()
        except OSError:
            pass  # A leftover file only costs an inode until the runtime directory is cleared.

    def orphaned(self):
        """Held, so no launch, stop or closeout is inside: stale if its launcher is gone."""
        try:
            return _launcher_gone(os.pread(self.fd, 256, 0))
        except OSError:
            return False

    def remove_orphan(self):
        """Remove the job's stop request ID, then this file. Only after orphaned() is true:
        no closeout will ever remove them. The request ID goes first, so an interruption never
        leaves it without the file that leads a later stop or sweep to it."""
        request = stop_request_path(self.job_id)
        try:
            info = request.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                return False
            request.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        self.remove()
        return True


def _unnamed_file(directory):
    """A file without a name in the runtime directory, or None where O_TMPFILE is unavailable."""
    try:
        return os.open(directory, os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    except (AttributeError, OSError):
        return None


def _write_identity(fd, content):
    if content and os.pwrite(fd, content, 0) != len(content):
        raise OSError("incomplete job control lock")


def _create_control(directory, path, end):
    """Create the job's control file locked and naming this launcher.

    The identity is written before the file gets its name, so whoever opens it finds it
    either locked or complete. Without O_TMPFILE the file is created, locked, then written;
    a launcher killed in between leaves it empty, which is never proof that it is stale.
    Raise FileExistsError if the file exists.
    """
    content = _launcher_identity()
    fd = _unnamed_file(directory)
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # It has no name yet: uncontended.
            _write_identity(fd, content)
            proc = os.open("/proc/self/fd", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.link(str(fd), path, src_dir_fd=proc)  # linkat with AT_SYMLINK_FOLLOW
            finally:
                os.close(proc)
            return fd, os.fstat(fd)
        except FileExistsError:
            os.close(fd)
            raise
        except OSError:
            os.close(fd)  # For example no /proc: create it by name instead.
        except BaseException:
            os.close(fd)
            raise
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                 | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise ControlError("invalid job control lock")
        # A sweep may hold it for a moment; it never removes a file without content.
        _flock(fd, fcntl.LOCK_EX, end, "timed out acquiring the job control lock")
        _write_identity(fd, content)
    except BaseException:
        os.close(fd)
        raise
    return fd, info


@contextmanager
def control_lock(job_id, *, create=False, timeout=12):
    """Hold the job's control lock file. Yield None if it does not exist and create is false.

    Only a launch creates the file, already locked and naming its launcher. A waiter keeps a
    lock only if the path still names the file it locked, so the closeout, or a stop or sweep
    removing a stale file, may unlink it while others wait on it.
    """
    directory = _runtime_directory()
    path = control_path(job_id)
    end = time.monotonic() + timeout
    while True:
        if create:
            try:
                fd, info = _create_control(directory, path, end)
                break
            except FileExistsError:
                pass  # Lock the existing file as it is.
        try:
            fd, info = _open_lock(path, "invalid job control lock", create=False)
        except FileNotFoundError:
            if not create:
                yield None
                return
            if time.monotonic() >= end:
                raise LockBusy("timed out acquiring the job control lock") from None
            continue
        try:
            _flock(fd, fcntl.LOCK_EX, end, "timed out acquiring the job control lock")
            try:
                current = path.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                break
            if time.monotonic() >= end:
                raise LockBusy("timed out acquiring the job control lock")
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)  # The file was removed while we waited. Look again.
    try:
        yield _Control(path, info, fd, job_id)
    finally:
        os.close(fd)


def sweep_stale_controls():
    """Called under manager_lock held exclusively, at slice release. Remove each job control
    file that can be locked without waiting and whose launcher provably no longer exists,
    with its stop request ID. It only tries the control locks and never waits for one, so it
    adds no wait to the lock order. Return how many it removed."""
    try:
        names = os.listdir(RUNTIME)
    except OSError:
        return 0
    removed = 0
    for name in names:
        job_id = name[len(JOB_PREFIX):-len(".service.lock")]
        if not (name.startswith(JOB_PREFIX) and name.endswith(".service.lock") and HEX_ID.fullmatch(job_id)):
            continue
        path = RUNTIME / name
        try:
            fd, info = _open_lock(path, "invalid job control lock", create=False)
        except (OSError, ControlError):
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError: in use.
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                continue
            control = _Control(path, info, fd, job_id)
            if control.orphaned() and control.remove_orphan():
                removed += 1
        except OSError:
            continue
        finally:
            os.close(fd)
    return removed


@contextmanager
def job_lock(job_id, timeout=12):
    """Order stop, launcher cancellation and closeout of one job, across processes.

    A launch creates the job's control lock file before it takes manager_lock and holds it
    until payload release; the closeout removes it last. If the file exists, hold it. If not,
    the job's launcher predates control locks, has not started to launch, has closed out, or
    no longer exists and a stop or sweep removed its stale file. Each of those is ordered by
    manager_lock, as before, so hold that instead and make
    sure no launch created the file meanwhile. Yield the held control lock, or None.
    Lock order: control lock, then manager_lock; this never holds both.
    """
    end = time.monotonic() + timeout
    while True:
        with control_lock(job_id, timeout=max(0, end - time.monotonic())) as held:
            if held is not None:
                yield held
                return
        with manager_lock(max(0, end - time.monotonic())):
            if not os.path.lexists(control_path(job_id)):
                yield None
                return
        # A launch created the file meanwhile. Each file appears and disappears once.
        if time.monotonic() >= end:
            raise LockBusy("timed out acquiring the job control lock")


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


def slice_populated():
    """True only for a complete reading of the slice's cgroup.events with populated 1.

    A job that sees this at closeout is not the last one, so its release would be a no-op.
    Any other result, including an error, leaves the decision to release_idle_slice.
    """
    try:
        return not _empty(cgroup_path(SLICE_PATH))
    except (OSError, ControlError):
        return False


def release_idle_slice(invocation):
    """Called under manager_lock. Never stop a slice with another service or unknown owner."""
    props = show(SLICE)
    if props.get("ActiveState") != "active" or props.get("InvocationID") != invocation:
        return
    _owned_slice(props)
    if _idle(props):
        _output(SYSTEMCTL, "--user", "stop", "--", SLICE)
        # No job is left in the slice. Remove control files that launchers which no longer
        # exist left behind; a live launcher's file always stays.
        sweep_stale_controls()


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


def _matching_slice(limits, *, timeout=4):
    """The slice's InvocationID if it is active, owned and has exactly these limits, else None."""
    props = show(SLICE, timeout=timeout)
    if props.get("ActiveState") != "active":
        return None
    invocation = _owned_slice(props)
    try:
        read_limits(SLICE_PATH, limits)
    except ControlError:
        return None
    return invocation


def _slice_ready(limits, end):
    """An unlocked hint only: True if a shared launch would now find a matching slice.

    The caller holds the turnstile, so the query ends by the caller's lock deadline (end, in
    time.monotonic seconds): an unresponsive manager cannot stretch an acquisition past it.
    """
    left = end - time.monotonic()
    if left <= 0:
        return False
    try:
        return _matching_slice(limits, timeout=min(4, left)) is not None
    except (OSError, ValueError, ControlError):
        return False  # The exclusive path decides, as before.


@contextmanager
def launch_lock(limits, timeout=12):
    """Hold manager_lock for one launch, from its slice check until the caller's block ends.

    A slice that is active with exactly these limits is used under the shared lock: it
    cannot be released or replaced before the block ends, because that needs the lock
    exclusively, and verify still compares its InvocationID before payload release. Otherwise
    create or replace the slice in a short exclusive section, then check again under the
    shared lock, because the slice can change while no lock is held. A launch that reaches
    the turnstile after another launch created a matching slice goes back to the shared check
    without waiting for the exclusive lock. After LAUNCH_ATTEMPTS checks, acquire the slice
    and hold the lock exclusively, as earlier versions always did. Yield the slice's
    InvocationID. One deadline covers every wait.
    """
    end = time.monotonic() + timeout
    for _ in range(LAUNCH_ATTEMPTS):
        with manager_lock(max(0, end - time.monotonic()), shared=True):
            invocation = _matching_slice(limits)
            if invocation is not None:
                yield invocation
                return
        try:
            with manager_lock(max(0, end - time.monotonic()), unless=lambda: _slice_ready(limits, end)):
                acquire_slice(limits)
        except _NotNeeded:
            pass  # The next shared check verifies the slice under the lock.
    with manager_lock(max(0, end - time.monotonic())):
        yield acquire_slice(limits)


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


def verify(job_id, invocation, pid, limits, aggregate_invocation):
    unit = unit_name(job_id)
    service, aggregate = show_with_slice(unit)
    props = _require_service(service, job_id, invocation, observing=False)
    path = props["ControlGroup"]
    if props.get("MainPID") != str(pid) or os.getpriority(os.PRIO_PROCESS, pid) != limits["nice"]:
        raise ControlError("helper PID or scheduling priority mismatch")
    if _owned_slice(aggregate) != aggregate_invocation:
        raise ControlError("aggregate InvocationID changed")
    # The wall limit keeps its exact microsecond comparison through busctl.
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
    """A fresh check of the slice and the service, both from one manager query."""
    unit = record_unit(job)
    service, aggregate = show_with_slice(unit)
    if job.get("aggregate_invocation_id") != _owned_slice(aggregate):
        raise ControlError("aggregate invocation mismatch")
    props = _require_service(service, job["job_id"], job.get("invocation_id"), observing=observing)
    if cgroup_path(props["ControlGroup"]).stat().st_ino != job.get("cgroup_inode"):
        raise ControlError("cgroup inode mismatch")
    return props["ActiveState"]


def stop_owned(job, *, wait=True):
    """Recheck identity immediately before dispatch. The caller holds job_lock (limit tests:
    manager_lock) and verifies cleanup separately."""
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
