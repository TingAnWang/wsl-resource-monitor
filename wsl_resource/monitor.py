"""Read-only Linux cgroup v2 and WSL-visible host observations."""

import errno
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID


_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC = Path("/proc")
_MIB = 1024**2
_MAX_UINT = 2**64 - 1
_USAGE_FILES = {
    "memory_current_bytes": "memory.current",
    "memory_peak_bytes": "memory.peak",
    "swap_current_bytes": "memory.swap.current",
    "tasks_current": "pids.current",
}
_LIMIT_FILES = {
    "cpu_percent": "cpu.max",
    "memory_max_bytes": "memory.max",
    "memory_swap_max_bytes": "memory.swap.max",
    "tasks_max": "pids.max",
}


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _uint(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise ValueError("invalid unsigned counter")
    value = int(text)
    if value > _MAX_UINT:
        raise ValueError("counter out of range")
    return value


def _observe(reasons, key, read, *args):
    """Keep unsupported values distinct from observations of zero."""
    try:
        return read(*args)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("symlink in cgroup path") from exc
        reasons[key] = exc.strerror or "read failed"
    except ValueError:
        reasons[key] = "invalid or missing reading"
    return None


def _parts(path: str) -> list[str]:
    if not isinstance(path, str) or not path or "\0" in path:
        raise ValueError("invalid cgroup path")
    if path.startswith(str(_CGROUP_ROOT) + "/"):
        path = path[len(str(_CGROUP_ROOT)) + 1:]
    elif path.startswith("/"):
        # systemd ControlGroup values are rooted in the hierarchy, e.g. /user.slice/...
        path = path[1:]
        if not path.split("/", 1)[0].endswith((".slice", ".scope", ".service")):
            raise ValueError("expected a systemd ControlGroup or path under the cgroup root")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid cgroup path component")
    return parts


def _open_groups(stack: ExitStack, parts: list[str]) -> list[int]:
    # Pin every component. A rename after validation cannot redirect a later read.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(_CGROUP_ROOT, flags)
    stack.callback(os.close, parent)
    groups = []
    for part in parts:
        parent = os.open(part, flags, dir_fd=parent)
        stack.callback(os.close, parent)
        groups.append(parent)
    return groups


def _file(group: int, name: str) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=group)
    try:
        data = os.read(fd, 65537)
    finally:
        os.close(fd)
    if not data or len(data) > 65536:
        raise ValueError("invalid cgroup file size")
    return data.decode("ascii").strip()


def _counters(group: int, name: str) -> dict:
    result = {}
    for row in _file(group, name).splitlines():
        key, value = row.split()
        if key in result or not re.fullmatch(r"[a-z_][a-z_0-9]*", key):
            raise ValueError("invalid counter key")
        result[key] = _uint(value)
    if not result:
        raise ValueError("empty counter table")
    return result


def _counter(group: int, name: str) -> int:
    return _uint(_file(group, name))


def _limit(group: int, name: str):
    text = _file(group, name)
    if name != "cpu.max":
        return "max" if text == "max" else _uint(text)
    quota, period = text.split()
    period_us = _uint(period)
    quota_us = None if quota == "max" else _uint(quota)
    if not period_us or quota_us == 0:
        raise ValueError("invalid CPU bandwidth")
    return "max" if quota_us is None else 100 * quota_us / period_us


def _limits(groups, reasons, shared=None):
    """Tightest configured upper bounds. Ancestor limits are shared with peers."""
    local, effective = {}, {}
    for key, filename in _LIMIT_FILES.items():
        values = []
        for group in groups:
            scope = "local_limits" if group == groups[-1] else "ancestor_limits"
            reason = f"{scope}.{key}"
            if shared is not None and group in shared:
                value, error = shared[group][key]
                if error is not None:
                    reasons[reason] = error
            else:
                value = _observe(reasons, reason, _limit, group, filename)
            values.append(value)
        local[key] = values[-1]
        if None in values:
            effective[key] = None
            reasons[f"effective_limits.{key}"] = f"incomplete {filename} hierarchy"
        else:
            effective[key] = min((v for v in values if v != "max"), default="max")
    return local, effective


def _shared_limits(groups):
    # Only scalar values and individual failure reasons. The slice is a local
    # limit for the aggregate and an ancestor limit for every service.
    result = {}
    for group in groups:
        errors = {}
        result[group] = {}
        for key, name in _LIMIT_FILES.items():
            value = _observe(errors, key, _limit, group, name)
            result[group][key] = value, errors.get(key)
    return result


@contextmanager
def observe_slice(path, *, reuse_limits=True):
    """Pin one hierarchy while sampling direct children. Revalidate before publication."""
    prefix = _parts(path)
    with ExitStack() as pins:
        groups = _open_groups(pins, prefix)
        shared = _shared_limits(groups) if reuse_limits else {}
        device = os.fstat(groups[-1]).st_dev

        def open_groups(stack, parts, inode):
            if not groups or parts[:len(prefix)] != prefix or len(parts) > len(prefix) + 1:
                raise ValueError("cgroup outside active observation")
            if parts == prefix and inode is None:
                return groups, shared
            if parts == prefix or type(inode) is not int:
                raise ValueError("expected a recorded service inode")
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                           dir_fd=groups[-1])
            stack.callback(os.close, leaf)
            info = os.fstat(leaf)
            if (info.st_dev, info.st_ino) != (device, inode):
                raise ValueError("opened service cgroup identity mismatch")
            return [*groups, leaf], shared

        def sample(cgroup_path, previous, *, inode=None):
            if reuse_limits:
                return _sample_job(cgroup_path, previous, open_groups=open_groups, inode=inode)
            # Keep the individual reader independent. Pin its intended target
            # throughout the path-based read and compare the actual opened ID.
            with ExitStack() as stack:
                pinned, _ = open_groups(stack, _parts(cgroup_path), inode)
                info = os.fstat(pinned[-1])
                reading = sample_job(cgroup_path, previous)
                if reading["available"] and reading["cgroup_id"] != f"{info.st_dev}:{info.st_ino}":
                    raise ValueError("sampled cgroup identity changed during observation")
                return reading

        try:
            yield sample
            if reuse_limits and _shared_limits(groups) != shared:
                raise ValueError("shared cgroup limits changed during observation")
            current = _open_groups(pins, prefix)
            for old, new in zip(groups, current, strict=True):
                if not os.path.samestat(os.fstat(old), os.fstat(new)):
                    raise ValueError("shared cgroup identity changed during observation")
        finally:
            groups.clear()  # An escaped callable must never reuse closed descriptor numbers.
            shared.clear()


def _cpu_percent(current, previous):
    why = current["reasons"]
    key = "cpu_percent_one_core"
    if not isinstance(previous, dict) or previous.get("available") is not True:
        why[key] = "no previous available sample"
    elif not current["boot_id"] or any(
        previous.get(k) != current[k] for k in ("boot_id", "cgroup_path", "cgroup_id")
    ):
        why[key] = "different or unknown cgroup identity"
    else:
        usage, before = current["cpu_usage_usec"], previous.get("cpu_usage_usec")
        start = previous.get("monotonic_ns")
        if any(type(n) is not int or not 0 <= n <= _MAX_UINT for n in (usage, before, start)):
            why[key] = "invalid CPU baseline or counter"
        elif usage < before:
            why[key] = "CPU counter reset"
        elif current["monotonic_ns"] <= start:
            why[key] = "non-positive sampling interval"
        else:
            return (usage - before) * 100_000 / (current["monotonic_ns"] - start)
    return None


def _boot_id() -> str:
    return str(UUID((_PROC / "sys/kernel/random/boot_id").read_text().strip()))


def sample_job(cgroup_path: str, previous: dict | None = None, *, include_gpu: bool = False) -> dict:
    """Read one live job. Pass its prior snapshot for an interval CPU percentage."""
    return _sample_job(cgroup_path, previous, include_gpu=include_gpu)


def _sample_job(cgroup_path, previous, *, include_gpu=False, open_groups=None, inode=None):
    parts = _parts(cgroup_path)
    reasons = {}
    sample = {
        "timestamp_utc": _timestamp(),
        "available": False,
        "cgroup_path": "/" + "/".join(parts),
        "boot_id": _observe(reasons, "boot_id", _boot_id),
        # The receipt writer consumes "reasons" and the event report reads "unavailable".
        "reasons": reasons,
        "unavailable": reasons,
    }
    try:
        with ExitStack() as stack:
            if open_groups is None:
                groups, shared = _open_groups(stack, parts), None
            else:
                groups, shared = open_groups(stack, parts, inode)
            group = groups[-1]
            info = os.fstat(group)
            sample["cgroup_id"] = f"{info.st_dev}:{info.st_ino}"
            sample["cpu_stat"] = _observe(reasons, "cpu_stat", _counters, group, "cpu.stat")
            sample["monotonic_ns"] = time.monotonic_ns()
            sample["memory_events"] = _observe(reasons, "memory_events", _counters, group, "memory.events")
            for key, expected in (
                ("cpu_stat", ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")),
                ("memory_events", ("oom", "oom_kill", "oom_group_kill")),
            ):
                table = sample[key]
                if table is not None:
                    for counter in expected:
                        if counter not in table:
                            table[counter] = None
                            reasons[f"{key}.{counter}"] = "counter absent"
            sample["cpu_usage_usec"] = (sample["cpu_stat"] or {}).get("usage_usec")
            if sample["cpu_usage_usec"] is None:
                reasons["cpu_usage_usec"] = "cpu.stat usage_usec unavailable"
            sample["cpu_percent_one_core"] = _cpu_percent(sample, previous)
            for key, filename in _USAGE_FILES.items():
                sample[key] = _observe(reasons, key, _counter, group, filename)
            sample["local_limits"], sample["effective_limits"] = _limits(groups, reasons, shared)
            if not os.fstat(group).st_nlink:
                raise FileNotFoundError(errno.ENOENT, "cgroup removed during sampling")
            sample["available"] = True
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            raise ValueError("non-directory or symlink in cgroup path") from exc
        sample["monotonic_ns"] = time.monotonic_ns()
        reasons["available"] = exc.strerror or "cgroup inaccessible"
        for key in (*_USAGE_FILES, "cgroup_id", "cpu_stat", "memory_events", "cpu_usage_usec",
                    "cpu_percent_one_core", "local_limits", "effective_limits"):
            sample[key] = None
    if include_gpu:
        sample["gpu"] = _gpu(job=True)
    return sample


_GPU_TIMEOUT = 1.0
_DASHBOARD_GPU_TIMEOUT = 5.0
_GPU_LOCK = threading.Lock()
_GPU_PENDING = None  # At most one probe child, retained until exit is confirmed.
_NVIDIA_SMI_PATH = "/usr/lib/wsl/lib:/usr/bin:/usr/local/bin"
_DEVICE_QUERY = "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu"
_HOST_DEVICE_QUERY = _DEVICE_QUERY + ",utilization.memory,temperature.gpu,power.draw,power.limit"
_DEVICE_FIELDS = ("index", "gpu_uuid", "name", "memory_total_bytes", "memory_used_bytes", "utilization_percent")
_EXTRA_FIELDS = ("memory_utilization_percent", "temperature_celsius", "power_draw_watts", "power_limit_watts")
_POWER_FIELDS = ("power_draw_watts", "power_limit_watts")
_PROCESS_QUERY = "--query-compute-apps=gpu_uuid,pid,used_gpu_memory"


def _gpu_uuid(value):
    """Accept only canonical driver UUID syntax, normalizing hexadecimal case."""
    if not isinstance(value, str) or not re.fullmatch(
            r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        return None
    identifier = UUID(value[4:])
    return "GPU-" + str(identifier) if identifier.int else None


def _gpu_reading(field, value):
    """Validate scalar sensor values both at CSV ingestion and API projection."""
    if field in _POWER_FIELDS:
        # NVML reports unsigned milliwatts. nvidia-smi prints decimal watts.
        return value if type(value) in (int, float) and 0 <= value <= (2**32 - 1) / 1000 else None
    maximum = 255 if field == "temperature_celsius" else 100
    return value if type(value) is int and 0 <= value <= maximum else None


def _gpu_value(field, text):
    text = text.strip()
    if field == "name":
        if not text.isprintable() or len(text) > 256:
            raise ValueError("invalid device name")
        return text
    if field == "gpu_uuid":
        identifier = _gpu_uuid(text)
        if identifier is None:
            raise ValueError("invalid device identifier")
        return identifier
    if field in _POWER_FIELDS:
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,9})?", text):
            raise ValueError("invalid GPU power")
        value = float(text)
    else:
        value = _uint(text)
    if field in _EXTRA_FIELDS or field == "utilization_percent":
        if _gpu_reading(field, value) is None:
            raise ValueError("invalid GPU sensor reading")
    if field == "pid" and not 0 < value < 2**31:
        raise ValueError("invalid driver PID")
    if field.endswith("_bytes"):
        if (field == "memory_total_bytes" and value == 0) or value > _MAX_UINT // _MIB:
            raise ValueError("invalid GPU memory")
        return value * _MIB
    return value


def _gpu_rows(output: bytes, fields: tuple[str, ...]) -> list[dict]:
    import csv  # GPU queries only; a supervisor never needs it.
    rows = []
    for row in csv.reader(output.decode("utf-8").splitlines(), skipinitialspace=True, strict=True):
        if not row:
            continue
        reasons = {}
        values = {}
        if len(row) != len(fields):
            # Preserve a complete legacy prefix, but never guess the alignment
            # of a short optional suffix.
            if fields != _DEVICE_FIELDS + _EXTRA_FIELDS or not len(_DEVICE_FIELDS) <= len(row) < len(fields):
                raise ValueError("invalid GPU row")
            row = row[:len(_DEVICE_FIELDS)]
            for key in _EXTRA_FIELDS:
                values[key] = None
                reasons[key] = "optional GPU columns missing"
        for key, raw in zip(fields, row):
            if raw.strip().strip("[]").casefold() in ("", "n/a", "unknown", "not supported", "not available"):
                values[key] = None
                reasons[key] = "unsupported GPU field"
            else:
                values[key] = _observe(reasons, key, _gpu_value, key, raw)
        total, used = values.get("memory_total_bytes"), values["memory_used_bytes"]
        if total is not None and used is not None and used > total:
            values["memory_used_bytes"] = None
            reasons["memory_used_bytes"] = "exceeds reported device total"
        rows.append({**values, "reasons": reasons})
    return rows


class _PendingProbe:
    """Only the caller holding _GPU_LOCK installs or retires this child."""

    def __init__(self, process):
        self.process = process
        self.thread = None
        self.exited = False
        self.close_pending = True

    def _close_pipe(self):
        try:
            self.process.stdout.close()
            self.close_pending = False
        except Exception:
            pass  # Retry on the next observation even if the child has exited.

    def _reap(self, timeout):
        try:
            self.exited = self.process.wait(timeout=timeout) is not None
        except Exception:
            pass  # Timeout or wait failure leaves ownership with the sampler.

    def stop(self, *, start_reaper=True):
        # Only the probe child we launched. A failed cleanup step must neither
        # skip the others nor replace the original timeout or KeyboardInterrupt.
        try:
            self.process.kill()
        except Exception:
            pass
        self._close_pipe()
        if not start_reaper:
            # The dashboard already has a worker and polls at every base tick.
            self._reap(0)
            return
        try:
            thread = threading.Thread(target=self._reap, args=(_GPU_TIMEOUT,), daemon=True)
            thread.start()
            self.thread = thread
        except Exception:
            self._reap(0)  # No worker available. Never wait past the caller's budget.

    def finished(self, deadline):
        if self.close_pending:
            self._close_pipe()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if self.thread.is_alive():
                return False
        if not self.exited:
            try:
                self.exited = self.process.poll() is not None
            except Exception:
                self._reap(0)
        return self.exited


def _poll_pending_gpu():
    """Retire an exited driver child even when the next query is deferred."""
    global _GPU_PENDING
    if _GPU_PENDING is None or not _GPU_LOCK.acquire(blocking=False):
        return
    try:
        if _GPU_PENDING is not None and _GPU_PENDING.finished(0) and not _GPU_PENDING.close_pending:
            _GPU_PENDING = None
    finally:
        _GPU_LOCK.release()


class _DashboardQuery:
    """Cancel only this dashboard's own active Popen on shutdown."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self.closed = False

    def communicate(self, process, deadline):
        with self._lock:
            if self.closed:  # Shutdown during Popen. The caller owns cleanup.
                raise InterruptedError
            self._process = process
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, _DASHBOARD_GPU_TIMEOUT)
            return process.communicate(timeout=remaining)
        finally:
            with self._lock:
                self._process = None

    def close(self):
        with self._lock:
            self.closed = True
            process = self._process
        if process is not None:
            try:
                process.kill()
            except Exception:
                pass  # The query still has its own deadline and cleanup path.


def _query(executable: str, query: str, *, deadline=None, dashboard=None) -> bytes:
    # On WSL even a killed nvidia-smi can take seconds to return from the driver.
    # CLI probes can use part of their own deadline to wait for cleanup.
    # The dashboard only polls, including on ticks deferred by backoff.
    global _GPU_PENDING
    now = time.monotonic()
    timeout = _GPU_TIMEOUT if dashboard is None else _DASHBOARD_GPU_TIMEOUT
    if deadline is None:
        deadline = now + timeout
    if now >= deadline:
        raise subprocess.TimeoutExpired(query, timeout)
    if not _GPU_LOCK.acquire(timeout=deadline - now if dashboard is None else 0):
        raise BlockingIOError(errno.EBUSY, "another GPU probe is pending")
    try:
        if _GPU_PENDING is not None:
            if not _GPU_PENDING.finished(deadline if dashboard is None else 0) or (
                    dashboard is not None and _GPU_PENDING.close_pending):
                raise BlockingIOError(errno.EBUSY, "another GPU probe is pending")
            _GPU_PENDING = None
        if dashboard is not None and dashboard.closed:
            raise InterruptedError
        if time.monotonic() >= deadline:
            raise BlockingIOError(errno.EBUSY, "GPU probe budget exhausted")
        process = subprocess.Popen(
            [executable, query, "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C"},
        )
        try:
            if dashboard is None:
                output, _ = process.communicate(timeout=max(0.0, deadline - time.monotonic()))
            else:
                output, _ = dashboard.communicate(process, deadline)
        except BaseException:
            _GPU_PENDING = _PendingProbe(process)
            _GPU_PENDING.stop(start_reaper=dashboard is None)
            if dashboard is not None and _GPU_PENDING.exited and not _GPU_PENDING.close_pending:
                _GPU_PENDING = None
            raise
    finally:
        _GPU_LOCK.release()
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, query)
    return output


def _host_devices(executable, dashboard=None):
    # Some older drivers reject the entire query for an unrecognized option.
    # A single compatibility retry shares the original deadline. Do not retry
    # timeouts, and never correlate two independent rows by index or driver PID.
    deadline = time.monotonic() + (_GPU_TIMEOUT if dashboard is None else _DASHBOARD_GPU_TIMEOUT)
    try:
        output = _query(executable, _HOST_DEVICE_QUERY, deadline=deadline, dashboard=dashboard)
    except subprocess.CalledProcessError:
        output = _query(executable, _DEVICE_QUERY, deadline=deadline, dashboard=dashboard)
        return _basic_rows(_gpu_rows(output, _DEVICE_FIELDS))
    return _gpu_rows(output, _DEVICE_FIELDS + _EXTRA_FIELDS)


def _basic_rows(rows):
    """Mark the sensors that a rejected extended query could not report."""
    for row in rows:
        for field in _EXTRA_FIELDS:
            row[field] = None
            row["reasons"][field] = "extended GPU query failed"
    return rows


def _gpu(*, job=False, include_gpu_processes=True, dashboard=None):
    import csv  # For csv.Error below; GPU queries only.
    # The Windows driver's PID namespace cannot be assumed to match Linux /proc.
    reasons = {}
    gpu = {"scope": "driver", "devices": None, "reasons": reasons}
    queries = [("devices", _DEVICE_QUERY, _DEVICE_FIELDS)]
    if job:
        gpu["job_memory_used_bytes"] = None
        reasons["job_memory_used_bytes"] = "driver observations cannot establish job ownership"
    elif include_gpu_processes:
        queries.append(("processes", _PROCESS_QUERY, ("gpu_uuid", "pid", "memory_used_bytes")))
    executable = shutil.which("nvidia-smi", path=_NVIDIA_SMI_PATH)
    skipped = None
    for key, query, fields in queries:
        gpu[key] = None
        if not executable:
            reasons[key] = "nvidia-smi unavailable"
            continue
        if skipped:
            reasons[key] = skipped
            continue
        try:
            if key == "devices" and not job:
                rows = _host_devices(executable, dashboard)
            else:
                rows = _gpu_rows(_query(executable, query), fields)
            if rows:
                gpu[key] = rows
            else:
                reasons[key] = "no rows reported"
        except subprocess.TimeoutExpired:
            skipped = "skipped after device query timeout"
            reasons[key] = "nvidia-smi timed out"
        except subprocess.CalledProcessError as exc:
            reasons[key] = f"nvidia-smi exited {exc.returncode}"
        except BlockingIOError:
            skipped = reasons[key] = "GPU probe busy"
        except OSError:
            reasons[key] = "cannot run nvidia-smi"
        except (csv.Error, ValueError):
            reasons[key] = "invalid nvidia-smi output"
    return gpu


def _host_ticks():
    with (_PROC / "stat").open(encoding="ascii") as stat:
        parts = stat.readline().split()
    if len(parts) < 9 or parts[0] != "cpu":
        raise ValueError("missing aggregate CPU row")
    # user, nice, system, idle, iowait, irq, softirq, steal. Guest time overlaps.
    return tuple(map(_uint, parts[1:9]))


def _host_cpu_percent(before, after=None):
    delta = [b - a for a, b in zip(before, _host_ticks() if after is None else after)]
    if min(delta) < 0 or not sum(delta):
        raise ValueError("unusable host CPU interval")
    return 100 * (sum(delta) - delta[3] - delta[4] - delta[7]) / sum(delta)


_CPU_WINDOW_NS = 50_000_000


class CpuWindow:
    """The counters of one caller's previous host probe. Never share one between loops.

    A repeating observer passes the same window to every probe_host call. Host CPU
    is then the average since its previous probe, and the probe does not sleep.
    """

    __slots__ = ("ticks", "monotonic_ns", "boot_id")

    def __init__(self):
        self.reset()

    def reset(self):
        self.ticks = self.monotonic_ns = self.boot_id = None


def _memory_kib(meminfo, name):
    match = re.search(rf"^{name}:[ \t]+([0-9]+)[ \t]+kB$", meminfo, re.MULTILINE)
    if not match:
        raise ValueError("missing meminfo value")
    return _uint(match[1]) * 1024


def _host_tasks():
    fields = (_PROC / "loadavg").read_text().split()
    if len(fields) < 4 or not re.fullmatch("[0-9]+/[0-9]+", fields[3]):
        raise ValueError("missing task count")
    return _uint(fields[3].split("/")[1])


def probe_host(*, include_gpu_processes: bool = True, gpu_probe=None, cpu_window=None) -> dict:
    """Observe the Linux host visible to this process and the shared GPU driver."""
    reasons = {}
    before = _observe(reasons, "cpu_percent_all_cores", _host_ticks)
    start = time.monotonic_ns()
    kernel = os.uname().release
    host = {
        "timestamp_utc": _timestamp(),
        "monotonic_ns": start,
        "kernel": kernel,
        "boot_id": _observe(reasons, "boot_id", _boot_id),
        "wsl": "microsoft" in kernel.lower() or "wsl" in kernel.lower(),
        "logical_cpus": os.cpu_count(),
        "tasks_current": _observe(reasons, "tasks_current", _host_tasks),
        "reasons": reasons,
    }
    if host["logical_cpus"] is None:
        reasons["logical_cpus"] = "unknown CPU count"
    comm = _observe(reasons, "systemd_pid1", (_PROC / "1/comm").read_text)
    host["systemd_pid1"] = comm.strip() == "systemd" if comm is not None else None
    controllers = _observe(reasons, "controllers", (_CGROUP_ROOT / "cgroup.controllers").read_text)
    host["controllers"] = controllers.split() if controllers is not None else None
    host["cgroup_v2"] = controllers is not None
    meminfo = _observe(reasons, "meminfo", (_PROC / "meminfo").read_text) or ""
    for key, name in (("memory_total_bytes", "MemTotal"), ("memory_available_bytes", "MemAvailable"),
                      ("swap_total_bytes", "SwapTotal"), ("swap_free_bytes", "SwapFree")):
        host[key] = _observe(reasons, key, _memory_kib, meminfo, name)
    probe = _gpu if gpu_probe is None else gpu_probe
    host["gpu"] = probe(include_gpu_processes=include_gpu_processes)
    host["cpu_percent_all_cores"] = None
    earlier = cpu_window
    if (earlier is None or before is None or earlier.ticks is None or not host["boot_id"]
            or earlier.boot_id != host["boot_id"] or start - earlier.monotonic_ns < _CPU_WINDOW_NS):
        earlier = None
    if earlier is not None:
        # Both readings were taken at the start of a probe. The rate covers the
        # whole interval between them and ends at this sample's own timestamp.
        host["cpu_percent_all_cores"] = _observe(
            reasons, "cpu_percent_all_cores", _host_cpu_percent, earlier.ticks, before)
        host["cpu_interval_ns"] = start - earlier.monotonic_ns
    else:
        if before is not None:
            # Reuse the time spent reading the other probes, with a minimum tick window.
            remaining = (_CPU_WINDOW_NS - (time.monotonic_ns() - start)) / 1e9
            if remaining > 0:
                time.sleep(remaining)
            host["cpu_percent_all_cores"] = _observe(reasons, "cpu_percent_all_cores", _host_cpu_percent, before)
        host["cpu_interval_ns"] = time.monotonic_ns() - start
    if cpu_window is not None:
        # A failed or rebooted reading cannot start the next interval.
        if before is None or not host["boot_id"]:
            cpu_window.reset()
        else:
            cpu_window.ticks, cpu_window.monotonic_ns, cpu_window.boot_id = before, start, host["boot_id"]
    return host


def _label(value, limit=28):
    if not isinstance(value, str) or not value:
        return "?"
    safe = "".join(ch if ch.isprintable() else "?" for ch in value[:limit])
    return safe if len(value) <= limit else safe[:-1] + "~"


def _number(value, divisor=1, digits=0):
    if type(value) not in (int, float) or not 0 <= value <= _MAX_UINT:
        return "?"
    return f"{value / divisor:.{digits}f}"


def _mapping(value):
    return value if isinstance(value, dict) else {}


def render_status(jobs: list[dict], host: dict | None = None) -> str:
    """Render a supplied snapshot without refreshing it or inferring job liveness."""
    lines = []
    if host:
        scope = "WSL" if host.get("wsl") else "Linux"
        cpu = _number(host.get("cpu_percent_all_cores"), digits=1)
        avail = _number(host.get("memory_available_bytes"), _MIB)
        total = _number(host.get("memory_total_bytes"), _MIB)
        lines.append(f"{scope}   CPU {cpu}% of all cores   RAM available {avail}/{total} MiB")
        gpu = _mapping(host.get("gpu"))
        devices = gpu.get("devices")
        if not isinstance(devices, list) or not devices:
            reason = _mapping(gpu.get("reasons")).get("devices")
            suffix = f" ({_label(reason, 60)})" if reason else ""
            lines.append(f"GPU (shared)   unknown{suffix}")
            devices = []
        for row in devices:
            device = _mapping(row)
            used = _number(device.get("memory_used_bytes"), _MIB)
            total = _number(device.get("memory_total_bytes"), _MIB)
            utilization = _number(device.get("utilization_percent"))
            lines.append(f"GPU (shared)   {_label(device.get('name'), 48)}   "
                         f"{utilization}%   VRAM {used}/{total} MiB")
    if not jobs:
        return "\n".join([*lines, "No jobs."])

    rows = [("JOB ID", "NAME", "STATE", "CPU%/1", "RAM MiB", "PEAK", "SWAP", "TASKS", "OOM KILLS", "THROTTLES")]
    for job in jobs:
        sample = _mapping(job.get("sample"))
        receipt = _mapping(job.get("receipt"))
        state = receipt.get("outcome") or job.get("status") or job.get("lifecycle")
        if job.get("record_consistent") is False:
            # Retain contradictory evidence for inspection without presenting it as verified.
            state = "inconsistent"
            sample = {}
        elif sample.get("available") is False:
            sample = {}
            if not receipt and state in (None, "unit_started", "running"):
                state = "unavailable"
        rows.append((
            _label(job.get("job_id"), 128), _label(job.get("name")), _label(state),
            _number(sample.get("cpu_percent_one_core"), digits=1),
            *(_number(sample.get(key), _MIB, 1) for key in
              ("memory_current_bytes", "memory_peak_bytes", "swap_current_bytes")),
            _number(sample.get("tasks_current")),
            _number(_mapping(sample.get("memory_events")).get("oom_kill")),
            _number(_mapping(sample.get("cpu_stat")).get("nr_throttled")),
        ))
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        lines.append("  ".join(v.ljust(w) if i < 3 else v.rjust(w)
                               for i, (v, w) in enumerate(zip(row, widths))))
    return "\n".join(lines)
