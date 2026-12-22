"""Bounded, read-only Linux process discovery. Recognition grants no authority."""

import errno
import fcntl
import hashlib
import heapq
import os
import re
import resource
import stat
import threading
import time
import tomllib
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import dataclass, replace as _replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

SCHEMA = "resource-monitor/process-observation-v1"
_MAX_ENTRIES = 8192
_MAX_PIDS = 4096
_MAX_ROWS = 512
_MAX_CONFIG = 64 * 1024
_MAX_RULES = 32
_MAX_IDS = 8
_MAX_ARGV = 8192
_MAX_ARGV_READS = 8
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
_DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW
_SELECTORS = ("comm", "exe", "argv_basename")
_IO_KEYS = (("read_bytes", b"read_bytes:"), ("write_bytes", b"write_bytes:"))
_PID_NAME = re.compile(r"[1-9][0-9]{0,9}")
_STATES = frozenset(  # one ASCII letter, as re.fullmatch(rb"[A-Za-z]", state) required
    bytes([c]) for c in b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
# The layout the kernel writes (do_io_accounting in fs/proc/base.c). A record with this
# layout has exactly one line that starts with each _IO_KEYS prefix, and the rest of
# that line is the value: _io_values reads both from the match.
_IO_LAYOUT = re.compile(
    rb"rchar:[^\n\r]*\nwchar:[^\n\r]*\nsyscr:[^\n\r]*\nsyscw:[^\n\r]*\n"
    rb"read_bytes:([^\n\r]*)\nwrite_bytes:([^\n\r]*)\ncancelled_write_bytes:[^\n\r]*\n")


@dataclass(frozen=True)
class _Rule:
    id: str
    label: str
    comm: frozenset
    exe: frozenset
    argv_basename: frozenset
    source: str = "custom"


_BUILTINS = tuple(
    _Rule("builtin." + name, name, frozenset([name]), frozenset([name]), frozenset(), "builtin")
    for name in ("codex", "claude", "gemini", "opencode", "agy")
)


def _check_argv_access(directory, fd=None):
    """Require fresh ownership evidence at the read boundary, in either scope."""
    uid = os.getuid()
    if (_uids(directory) != (uid,) * 4 or os.fstat(directory).st_uid != uid
            or (fd is not None and os.fstat(fd).st_uid != uid)):
        raise PermissionError


def _read(directory, name, limit=8192, *, config_info=None):
    argv = config_info is None and name == "cmdline"
    if argv:
        _check_argv_access(directory)
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid file type")
        if argv and info.st_uid != os.getuid():
            raise PermissionError
        if config_info is not None and (
                not os.path.samestat(config_info, info) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022 or not 0 < info.st_size <= limit):
            raise ValueError("unsafe configuration")
        # procfs does not provide usable file sizes. Read one byte past the
        # ceiling to distinguish a complete value from a matching prefix.
        data = bytearray()
        reads_left = _MAX_ARGV_READS
        while len(data) <= limit:
            # Credential checks and reads cannot be atomic in procfs. Recheck
            # after open and before each read, including after a short read.
            if argv:
                if not reads_left:  # also bound repeated status checks
                    raise ValueError("incomplete argument data")
                reads_left -= 1
                _check_argv_access(directory, fd)
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if argv:
            _check_argv_access(directory, fd)
        if len(data) > limit:
            raise ValueError("file too large")
        if config_info is not None and len(data) != info.st_size:
            raise ValueError("incomplete configuration")
        return bytes(data)
    finally:
        os.close(fd)


def _config(path):
    # Walk without following links. Check type before opening a possible device,
    # then recheck the actual descriptor before reading any configuration bytes.
    path = Path(path)
    parent = os.open(path.anchor or ".", os.O_PATH | _DIR_FLAGS)
    try:
        parts = path.parent.parts
        for part in (parts[1:] if path.anchor else parts):
            child = os.open(part, os.O_PATH | _DIR_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError
        raw = _read(parent, path.name, _MAX_CONFIG, config_info=before)
    finally:
        os.close(parent)
    return tomllib.loads(raw.decode("utf-8"))


def _text(value, size):
    return (isinstance(value, str) and bool(value.strip()) and value.isprintable()
            and len(value.encode()) <= size and "/" not in value and "\\" not in value)


def _selector(rule, key):
    if key not in rule:
        return frozenset()
    values = rule[key]
    if (not isinstance(values, list) or not 1 <= len(values) <= 16
            or not all(_text(value, 128) for value in values)):
        raise ValueError("agent selectors need 1–16 printable exact names up to 128 bytes each")
    return frozenset(values)


def load_rules(path=None):
    """Validate once at startup. Pass the immutable result to probe_processes."""
    if path is None:
        return _BUILTINS
    try:
        config = _config(path)
    except (OSError, TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError("agent rules require a safe, readable UTF-8 TOML file up to 64 KiB") from None

    builtin = config.get("include_builtin", True)
    agents = config.get("agents", [])
    if (config.keys() - {"version", "include_builtin", "agents"}
            or type(config.get("version")) is not int or config["version"] != 1
            or type(builtin) is not bool or not isinstance(agents, list) or len(agents) > _MAX_RULES):
        raise ValueError("expected agent rules version 1, optional include_builtin and up to 32 agents")
    rules = list(_BUILTINS) if builtin else []
    ids = {rule.id for rule in _BUILTINS}
    for agent in agents:
        if (not isinstance(agent, dict) or agent.keys() - {"id", "label", *_SELECTORS}
                or agent.keys().isdisjoint(_SELECTORS)):
            raise ValueError("expected agent id, label and selectors from comm, exe, argv_basename")
        key, label = agent.get("id"), agent.get("label")
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,47}", key)
                or key in ids or not _text(label, 64)):
            raise ValueError("expected a unique agent id and printable label up to 64 bytes")
        ids.add(key)
        rules.append(_Rule(key, label, *(_selector(agent, name) for name in _SELECTORS)))
    return tuple(rules)


def _argv(directory, eligible, candidates):
    if not eligible:
        return None
    try:
        raw = _read(directory, "cmdline", _MAX_ARGV)
    except (OSError, ValueError):
        return None
    if not raw.endswith(b"\0"):
        return None
    # Keep only names that came from the configuration. Never return arguments.
    names = {value.encode(): value for rule in candidates for value in rule.argv_basename}
    return {names[name] for arg in raw.split(b"\0") if (name := arg.rpartition(b"/")[2]) in names}


def _recognize(directory, rules, comm, exe, eligible, gaps):
    confirmed, candidates = [], []
    unavailable = False
    for rule in rules:
        if rule.source == "builtin":
            if comm in rule.comm or exe in rule.exe:
                confirmed.append(rule)
            elif comm is None or exe is None:
                unavailable = True
            continue
        if ((rule.comm and comm is not None and comm not in rule.comm)
                or (rule.exe and exe is not None and exe not in rule.exe)):
            continue
        if (rule.comm and comm is None) or (rule.exe and exe is None):
            unavailable = True
        elif rule.argv_basename:
            candidates.append(rule)
        else:
            confirmed.append(rule)

    if candidates:
        argv = _argv(directory, eligible, candidates)
        if argv is None:
            gaps.add("argv_unavailable")
            unavailable = True
        else:
            confirmed.extend(rule for rule in candidates if argv & rule.argv_basename)
    matched = confirmed[0] if len(confirmed) == 1 else None
    if len(confirmed) > _MAX_IDS:
        gaps.add("rule_id_limit")
    if len(confirmed) > 1:
        status = "ambiguous"
    elif matched:
        status = "matched"
    else:
        status = "unavailable" if unavailable else "none"
    return (matched.label if matched else None), {
        "status": status, "source": matched.source if matched else None,
        "rule_ids": [rule.id for rule in confirmed[:_MAX_IDS]],
    }


@contextmanager
def _directory(name, parent=None, *, scan=False):
    fd = os.open(name, _DIR_FLAGS | (os.O_RDONLY if scan else os.O_PATH), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _boot(root):
    with (_directory("sys", root) as system, _directory("kernel", system) as kernel,
          _directory("random", kernel) as directory):
        boot = UUID(_read(directory, "boot_id", 64).strip().decode("ascii"))
        if not boot.int:
            raise ValueError("invalid boot")
        return str(boot)


def _uint(raw):
    # Equivalent to re.fullmatch(rb"[0-9]{1,20}", raw) for the bytes this module
    # parses: bytes.isdigit accepts only ASCII digits and is false when empty.
    if len(raw) <= 20 and raw.isdigit():
        value = int(raw)
        if value < 2**64:
            return value
    return None


def _status(directory):
    """The four UIDs of one status read, and its NSpid values (see _levels)."""
    raw = _read(directory, "status", 16384)
    fields = [line.split()[1:] for line in raw.splitlines() if line.startswith(b"Uid:")]
    if len(fields) != 1 or len(fields[0]) != 4:
        raise ValueError("missing uid")
    ids = tuple(_uint(value) for value in fields[0])
    if any(uid is None or uid >= 2**32 for uid in ids):
        raise ValueError("invalid uid")
    return ids, _levels(raw)


def _uids(directory):
    return _status(directory)[0]


def _levels(raw):
    """The NSpid values of a status record: the task's PID in each PID namespace from the one
    of this procfs down to its own. None when the line is missing, repeated or malformed.
    (One scan of the bytes: the line-by-line pass costs more than the UID line's.)"""
    parts = raw.split(b"\nNSpid:")
    if len(parts) != 2:
        return None
    values = tuple(_uint(value) for value in parts[1].partition(b"\n")[0].split())
    if not values or any(value is None or value >= 2**31 for value in values):
        return None
    return values


def _namespace(directory, inferred=None):
    """The inode of the ns/pid link, or None. When the kernel denies the link (EACCES or
    EPERM, as for a non-dumpable process): inferred, which the caller sets to the monitor's
    own namespace only when the NSpid lines place both processes in this procfs's namespace."""
    try:
        with _directory("ns", directory) as ns:
            link = os.readlink("pid", dir_fd=ns)
            match = re.fullmatch(r"pid:\[([0-9]{1,20})\]", link)
            if match and 0 < int(match[1]) < 2**64:
                return int(match[1])
    except PermissionError:
        return inferred
    except OSError:
        pass
    return None


def _inferred(host, levels, pid):
    """host for a process whose NSpid line has exactly one value, equal to its PID: that
    process is in the PID namespace of this procfs. Otherwise None."""
    return host if levels == (pid,) else None


def _executable(directory):
    try:
        target = os.readlink(b"exe", dir_fd=directory)
        if target.startswith(b"/") and len(target) < 4096:
            name = target.rpartition(b"/")[2].decode("utf-8")
            if _text(name, 255):
                return name
    except (OSError, UnicodeError):
        pass
    return None


def _parse_stat(raw, pid):
    """Validate one /proc/PID/stat record. Shared by the reference path and the census.

    The census runs this for every process at every tick, so the checks are written
    out: _uint(number) == pid, _uint for the parent and start fields, and a state that
    is one ASCII letter (fields[0] in _STATES).
    """
    head, _, tail = raw.rpartition(b") ")
    number, separator, name = head.partition(b" (")
    fields = tail.split()
    if (not (len(number) <= 20 and number.isdigit() and int(number) == pid < 2**64) or not separator
            or len(fields) < 20 or fields[0] not in _STATES):
        raise ValueError("invalid process stat")
    parent, start = fields[1], fields[19]
    if not (len(parent) <= 20 and parent.isdigit() and len(start) <= 20 and start.isdigit()):
        raise ValueError("invalid process identity")
    parent, start = int(parent), int(start)
    if parent >= 2**31 or parent == pid or start >= 2**64:
        raise ValueError("invalid process identity")
    return name, fields, parent, start


def _identity(directory, pid, inferred=None):
    name, fields, parent, start = _parse_stat(_read(directory, "stat"), pid)
    comm = name.decode("utf-8", errors="surrogateescape")
    identity = (start, comm if _text(comm, 64) else None, _namespace(directory, inferred),
                _executable(directory))
    return identity, parent, fields


def _io_values(raw):
    """read_bytes and write_bytes of one /proc/PID/io record, each None when unusable."""
    match = _IO_LAYOUT.fullmatch(raw)
    if match is not None:
        return _uint(match[1].strip()), _uint(match[2].strip())
    lines = raw.splitlines()
    result = []
    for _, prefix in _IO_KEYS:
        values = [line for line in lines if line.startswith(prefix)]
        result.append(_uint(values[0][len(prefix):].strip()) if len(values) == 1 else None)
    return tuple(result)


def _io_counters(raw):
    read, write = _io_values(raw)
    return {"read_bytes": read, "write_bytes": write}


def _storage(directory):
    try:
        raw = _read(directory, "io")
    except (OSError, ValueError):
        return {"read_bytes": None, "write_bytes": None}
    return _io_counters(raw)


def _usage(fields, page_size):
    """CPU ticks, RSS bytes and thread count from validated stat fields; None when unusable.

    Each field goes through the _uint check, written out (this runs for every process at
    every tick): at most 20 ASCII digits and a value below 2**64.
    """
    user, system, threads = fields[11], fields[12], fields[17]
    cpu = rss = None
    if len(user) <= 20 and user.isdigit() and len(system) <= 20 and system.isdigit():
        user, system = int(user), int(system)
        if user < 2**64 and system < 2**64:
            cpu = user + system
    threads = int(threads) if len(threads) <= 20 and threads.isdigit() else None
    if len(fields) > 21 and page_size:
        pages = fields[21]
        if len(pages) <= 20 and pages.isdigit():
            pages = int(pages)
            if pages < 2**64:
                rss = pages * page_size
    return (cpu if cpu is not None and cpu < 2**64 else None,
            rss if rss is not None and rss < 2**64 else None,
            threads if threads and threads < 2**32 else None)


def _sample(root, directory, info, pid, snapshot, rules, page_size, host=None):
    """One process by the reference checks: (row, gaps, facts). facts is (stat fields, own,
    PID namespace) for the census; the reference path uses only the row and the gaps. host
    is _host_namespace for this procfs."""
    status = _status(directory)
    uids = status[0]
    own = info.st_uid == os.getuid() and uids == (os.getuid(),) * 4
    if snapshot["scope"] == "user" and not own:
        raise PermissionError
    inferred = _inferred(host, status[1], pid)
    identity, parent, fields = _identity(directory, pid, inferred)
    start, comm, namespace, exe = identity
    gaps = set()
    label, recognition = _recognize(directory, rules, comm, exe, own, gaps)
    counters = _storage(directory)

    # The directory descriptor pins the original procfs entry. Also verify that
    # its name still resolves to this entry after collecting the optional data.
    if (_identity(directory, pid, inferred)[0] != identity or _status(directory) != status
            or os.fstat(directory).st_uid != info.st_uid
            or not os.path.samestat(info, os.stat(str(pid), dir_fd=root, follow_symlinks=False))):
        raise ProcessLookupError

    counters["cpu_ticks"], rss, threads = _usage(fields, page_size)
    metrics = {
        "cpu_percent_one_core": None, "cpu_percent_machine": None,
        "rss_bytes": rss, "threads_count": threads,
        "read_bytes_per_second": None, "write_bytes_per_second": None,
    }
    for field, value in (("comm", comm), ("exe", exe), ("namespace", namespace),
                         ("rss", metrics["rss_bytes"]), ("threads", metrics["threads_count"]),
                         *counters.items()):
        if value is None:
            gaps.add(field + "_unavailable")
    binding = (snapshot["boot_id"], uids[0], pid, start, namespace, info.st_dev, info.st_ino)
    row = {
        "process_key": hashlib.sha256(str(binding).encode("ascii")).hexdigest(),
        "pid": pid, "ppid": parent, "uid": uids[0], "start_ticks": start,
        "comm": comm or "?", "exe_basename": exe, "state": fields[0].decode("ascii"),
        "agent_label": label, "recognition": recognition, "control_mode": "observe_only",
        "counters": counters, "metrics": metrics,
    }
    return row, gaps, (fields, own, namespace)


def _baseline(previous, snapshot):
    if previous is None:
        return {}
    if (not isinstance(previous, dict) or previous.get("schema") != SCHEMA
            or previous.get("scope") != snapshot["scope"] or previous.get("boot_id") != snapshot["boot_id"]
            or not isinstance(previous.get("processes"), list) or len(previous["processes"]) > _MAX_ROWS):
        return None
    rows = {}
    for row in previous["processes"]:
        if not isinstance(row, dict) or type(row.get("pid")) is not int or row["pid"] in rows:
            return None
        rows[row["pid"]] = row
    return rows


def _rates(row, gaps, snapshot, previous, baseline):
    if baseline is None:
        gaps.add("invalid_baseline")
        return
    old = baseline.get(row["pid"])
    if old is None:
        gaps.add("baseline")
        return
    if (old.get("process_key") != row["process_key"]
            or any(type(old.get(k)) is not int or old[k] != row[k] for k in ("start_ticks", "uid"))):
        gaps.add("instance_changed")
        return
    start, end = previous.get("monotonic_ns"), snapshot["monotonic_ns"]
    if type(start) is not int or not 0 < start < end < 2**64:
        gaps.add("invalid_interval")
        return
    seconds = (end - start) / 1e9
    metrics, counters = row["metrics"], old.get("counters")
    for key, value in row["counters"].items():
        if value is None:
            continue
        before = counters.get(key) if isinstance(counters, dict) else None
        if type(before) is not int or not 0 <= before < 2**64:
            gaps.add(key + "_baseline_missing")
        elif value < before:
            gaps.add(key + "_reset")
        elif key == "cpu_ticks":
            hz, count = snapshot["clock_ticks_per_second"], snapshot["logical_cpus"]
            old_hz = previous.get("clock_ticks_per_second")
            if not hz or type(old_hz) is not int or old_hz != hz:
                gaps.add("tick_rate_unavailable")
                continue
            one_core = (value - before) / hz / seconds * 100
            metrics["cpu_percent_one_core"] = one_core
            if count and type(previous.get("logical_cpus")) is int and previous["logical_cpus"] == count:
                metrics["cpu_percent_machine"] = one_core / count
            else:
                gaps.add("cpu_count_unavailable")
        else:
            metrics[key + "_per_second"] = (value - before) / seconds


def _pids(root, issues):
    pids = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= _MAX_ENTRIES:
                issues.add("directory_limit")
                break
            if not _PID_NAME.fullmatch(entry.name) or int(entry.name) >= 2**31:
                continue
            if len(pids) == _MAX_PIDS:
                issues.add("pid_limit")
                break
            pids.append(int(entry.name))
    return sorted(pids)


def _samples(root, snapshot, previous, rules, issues):
    coverage = snapshot["coverage"]
    baseline = _baseline(previous, snapshot)
    page_size = _sysconf("SC_PAGE_SIZE")
    host = _host_namespace(root, _own_namespace(root))
    for pid in _pids(root, issues):
        try:
            with _directory(str(pid), root) as directory:
                info = os.fstat(directory)
                if snapshot["scope"] == "user" and info.st_uid != os.getuid():
                    continue
                coverage["total_seen"] += 1
                row, gaps, _ = _sample(root, directory, info, pid, snapshot, rules, page_size, host)
        except (ProcessLookupError, FileNotFoundError):
            issues.add("process_changed")
            continue
        except (OSError, ValueError):
            issues.add("process_unreadable")
            continue
        _rates(row, gaps, snapshot, previous, baseline)
        row["coverage"] = {"partial": bool(gaps - {"baseline"}), "reasons": sorted(gaps)}
        coverage["sampled"] += 1
        yield row


def _priority(row):
    rank = {"matched": 0, "ambiguous": 1}.get(row["recognition"]["status"], 2)
    return rank, row["pid"]


def _sysconf(name):
    try:
        value = os.sysconf(name)
        if value > 0:
            return value
    except (OSError, ValueError):
        pass
    return None


def _options(rules, scope):
    if scope not in ("user", "all-readable"):
        raise ValueError("expected process scope user or all-readable")
    if rules is None:
        rules = _BUILTINS
    if (not isinstance(rules, tuple) or len(rules) > len(_BUILTINS) + _MAX_RULES
            or not all(isinstance(rule, _Rule) for rule in rules)):
        raise ValueError("expected the result of load_rules")
    return rules


def _new_snapshot(scope):
    return {
        "schema": SCHEMA, "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "monotonic_ns": time.monotonic_ns(), "boot_id": None, "scope": scope,
        "logical_cpus": os.cpu_count(), "clock_ticks_per_second": _sysconf("SC_CLK_TCK"),
        "coverage": {"total_seen": 0, "sampled": 0, "returned": 0}, "processes": [],
    }


def _finish(snapshot, issues):
    coverage = snapshot["coverage"]
    coverage["census_complete"] = not issues
    if any(row["coverage"]["partial"] for row in snapshot["processes"]):
        issues.add("partial_samples")
    coverage.update(returned=len(snapshot["processes"]), partial=bool(issues),
                    truncated=bool(issues & {"directory_limit", "pid_limit", "row_limit"}),
                    reasons=sorted(issues))
    return snapshot


def probe_processes(previous=None, *, rules=None, scope="user", proc_root="/proc"):
    """Observe one bounded process census. Use only the immediately preceding snapshot for rates."""
    rules = _options(rules, scope)
    issues = set()
    snapshot = _new_snapshot(scope)
    coverage = snapshot["coverage"]
    try:
        with _directory(proc_root, scan=True) as root:
            try:
                snapshot["boot_id"] = _boot(root)
            except (OSError, ValueError):
                issues.add("boot_unavailable")
            if snapshot["boot_id"]:
                samples = _samples(root, snapshot, previous, rules, issues)
                rows = heapq.nsmallest(_MAX_ROWS, samples, key=_priority)
                if coverage["sampled"] > _MAX_ROWS:
                    issues.add("row_limit")
                try:
                    same_boot = snapshot["boot_id"] == _boot(root)
                except (OSError, ValueError):
                    same_boot = False
                if same_boot:
                    snapshot["processes"] = rows
                else:
                    issues.add("boot_changed")
                    snapshot["boot_id"] = None
                    coverage["sampled"] = 0
    except (OSError, ValueError):
        issues.add("proc_unavailable")
    return _finish(snapshot, issues)


# ---------------------------------------------------------------------------
# Census: repeated observation with kept descriptors.
#
# probe_processes above is the reference and the one-shot path. It opens every
# process by name and reads status, stat, the namespace and executable links
# twice per call. The census runs exactly those checks (_sample) when it first
# sees a process, when the process executes a new program and when its owner or
# directory changes. In between it keeps two descriptors per verified process
# (stat, and io when readable) and reads each with one pread per tick. A
# staggered periodic revalidation (_revalidate) rereads the UIDs, links and
# argument match once each, bracketed by the kept stat; any difference hands the
# process to the full checks.
#
# Why a kept descriptor is a sound identity on Linux procfs:
# * A descriptor for /proc/PID/stat or /proc/PID/io refers to the struct pid it
#   was opened through. Every read looks the task up through that struct pid
#   and fails with ESRCH once the task has been reaped. A new process that later
#   receives the same number gets a new struct pid, so it can never be read
#   through the old descriptor.
# * A PID number cannot be reused while its task exists (zombies included). So
#   when a kept stat descriptor still reads after a by-name lookup of /proc/PID,
#   that lookup resolved to the same instance. Every by-name step below is
#   followed by such a read before its result is trusted.
# * The kernel computes the owner of a /proc/PID directory from the task's
#   effective UID on every stat (pid_getattr), so a by-name stat, or fstat of a
#   directory descriptor, is a live ownership check. fstat on a kept *file*
#   descriptor reports the inode owner as of the last by-name lookup of that
#   file by any process, which may be long ago, so it is never used as
#   ownership evidence (only for the file type).
# * Reads re-check access: io requires ptrace read access on every read, and
#   stat reports the address fields as zero to a reader without it.
# * Fake trees in tests are plain files, and reads keep succeeding after they
#   are removed. A PID missing from the listing therefore retires its entry on
#   its own, and a start time that no longer matches forces re-identification.
# ---------------------------------------------------------------------------

_KEPT_PER_PROCESS = 2
_KEPT_FLOOR = 1024  # FD_SETSIZE: kept descriptors never take a number select() could be given
_KEPT_HEADROOM = 256  # left free above the kept range for the rest of the process
_READ_LIMIT = 8192  # the reference _read limit for stat and io
_REVALIDATE_SECONDS = 30
_MEASURED_GAPS = frozenset(name + "_unavailable"
                           for name in ("rss", "threads", "cpu_ticks", "read_bytes", "write_bytes"))
_REIDENTIFY = object()
_PTS_MAJOR = 136  # UNIX98_PTY_SLAVE_MAJOR: every /dev/pts/N is device (136, N), N < 2**20
_NS_LINK = re.compile(r"pid:\[([0-9]{1,20})\]")
# Census issues that can leave a sampled tree without some of its processes. An exit during
# the scan (process_changed) is not one: a process that is gone is no longer anyone's member.
_VIEW_GAPS = frozenset(("directory_limit", "pid_limit", "process_unreadable"))

ViewEntry = namedtuple("ViewEntry", (
    "pid", "ppid", "start_ticks", "process_key", "user", "pid_namespace",
    "agent_label", "recognition_status", "recognition_source",
    "cpu_percent_one_core", "cpu_percent_machine", "rss_bytes", "threads_count",
    "read_bytes", "write_bytes", "terminal"))
ViewEntry.__doc__ = """One process as the census sampled it in one observation. Immutable.

pid, ppid, start_ticks (stat field 22) and process_key are the census's identity of the
instance. user: the process passed the user-scope rule (directory owner and all four UIDs
are this user's; always true in user scope). pid_namespace: inode of its PID namespace, from
its ns/pid link. When the kernel denies that link (EACCES or EPERM, as for a non-dumpable
process), it is inferred from the NSpid line of the status record the identification reads:
exactly one value, equal to the PID, while the monitor's own NSpid line also has exactly one
value, gives the monitor's own namespace inode. None otherwise. agent_label,
recognition_status (matched, ambiguous, unavailable, none) and recognition_source (builtin,
custom or None) as in the published rows.
cpu_percent_one_core and cpu_percent_machine: the census's per-process rates, None until
two comparable readings exist. rss_bytes, threads_count, read_bytes and write_bytes (the
cumulative storage counters of /proc/PID/io): None when unavailable. terminal: "pts/N" for
a Unix 98 pseudo-terminal as the controlling terminal, otherwise None."""


@dataclass(frozen=True, slots=True)
class CensusView:
    """Every process one census observation sampled, not only the published rows.

    entries: ViewEntry tuples in ascending PID order. boot_id is None when the observation
    failed (and entries is empty). monotonic_ns is the observation's snapshot clock;
    boot_ns the CLOCK_BOOTTIME reading at the end of the scan, in nanoseconds (process start
    ticks count on the same clock), or None. pid_namespace is the monitor's own PID
    namespace inode, or None when unreadable. complete is False when the PID listing was
    capped or a process of the scope could not be read, so some process may be missing;
    reasons lists the census's issue codes for the observation.
    """

    boot_id: str | None
    scope: str
    monotonic_ns: int
    boot_ns: int | None
    clock_ticks_per_second: int | None
    logical_cpus: int | None
    pid_namespace: int | None
    complete: bool
    reasons: tuple
    entries: tuple

    # What local_sessions.local_trees asks of a view, here and in CensusLinks.
    def matched(self):
        """The ViewEntry of every process recognised as exactly one agent, in PID order."""
        return [entry for entry in self.entries if entry.recognition_status == "matched"]

    def full(self, entry):
        """The ViewEntry of one of the entries."""
        return entry


class CensusLinks:
    """The latest observation as parent links first: what view() describes, with a ViewEntry made
    only for the processes asked for (Census.links()).

    Every field of CensusView has the same value here except entries: those are the census's own
    records of the same processes in the same order, of which a caller may read pid, ppid and
    start_ticks and nothing else. full(entry) is the ViewEntry that view() holds for that process
    (one object per process), and matched() the ViewEntry of every recognised one.

    The census reuses its records, so unlike a view this object ends with the next observe(),
    reset() or close(): from then on entries, matched() and full() raise RuntimeError instead of
    describing another observation. A ViewEntry it returned stays as it is. For the thread that
    calls observe(), as the census itself.
    """

    __slots__ = (*(name for name in CensusView.__dataclass_fields__ if name != "entries"),
                 "_census", "_latest", "_made")

    def __init__(self, census, latest, outline):
        for name in CensusView.__dataclass_fields__:
            if name != "entries":
                setattr(self, name, getattr(outline, name))
        self._census, self._latest, self._made = census, latest, {}

    @property
    def entries(self):
        if self._census._latest is not self._latest:
            raise RuntimeError("the census has moved on")
        return self._latest[5]

    def matched(self):
        return [self.full(entry) for entry in self.entries if entry.rank == 0]

    def full(self, entry):
        if self._census._latest is not self._latest:
            raise RuntimeError("the census has moved on")
        made = self._made.get(entry.pid)
        if made is None:
            made, = _view_entries((entry,))
            self._made[entry.pid] = made
        return made


def _terminal(raw):
    """stat field 7 (tty_nr, the kernel's new_encode_dev of the controlling terminal) as
    "pts/N" for a Unix 98 pseudo-terminal slave; None for no terminal or any other device."""
    if len(raw) <= 10 and raw.isdigit():
        value = int(raw)
    elif raw[:1] == b"-" and len(raw) <= 11 and raw[1:].isdigit():
        value = 2**32 - int(raw[1:])  # printed as an int: minors from 2**19 up are negative
    else:
        return None
    if not 0 < value < 2**32:
        return None
    major, minor = (value >> 8) & 0xFFF, (value & 0xFF) | ((value >> 12) & 0xFFF00)
    return f"pts/{minor}" if major == _PTS_MAJOR else None


def _own_namespace(root):
    """The monitor's own PID namespace inode through the procfs root descriptor, or None."""
    try:
        match = _NS_LINK.fullmatch(os.readlink("self/ns/pid", dir_fd=root))
    except OSError:
        return None
    return int(match[1]) if match and 0 < int(match[1]) < 2**64 else None


def _host_namespace(root, own):
    """own (the monitor's namespace inode) when the monitor's own status through the procfs
    root shows exactly one NSpid value, so the monitor is in the PID namespace of this procfs;
    otherwise None. The namespace given to a process whose ns/pid link the kernel denies and
    whose own NSpid line places it in that namespace as well."""
    try:
        levels = _levels(_read(root, "self/status", 16384))
    except (OSError, ValueError):
        return None
    return own if levels is not None and len(levels) == 1 else None


def _boot_clock():
    try:
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None


class _Exhausted(Exception):
    """No descriptor can be kept. Sample with transient opens instead."""


def _descriptor_budget():
    """Raise the soft descriptor limit only as far as the census needs. Return how many it may keep."""
    want = _KEPT_PER_PROCESS * _MAX_PIDS
    need = _KEPT_FLOOR + want + _KEPT_HEADROOM
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return 0
    if soft != resource.RLIM_INFINITY and soft < need:
        target = need if hard == resource.RLIM_INFINITY else min(need, hard)
        if target > soft:
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
                soft = target
            except (OSError, ValueError):
                pass
    if soft == resource.RLIM_INFINITY:
        return want
    return max(0, min(want, soft - _KEPT_FLOOR - _KEPT_HEADROOM))


def _descriptor_ceiling():
    """The lowest descriptor number the census must not keep: _KEPT_HEADROOM numbers
    below the current soft limit stay free for the rest of the process. None if unlimited."""
    try:
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (OSError, ValueError):
        return 0  # unknown: keep nothing
    return None if soft == resource.RLIM_INFINITY else soft - _KEPT_HEADROOM


def _kept_stat(fd, pid):
    raw = os.pread(fd, _READ_LIMIT + 1, 0)
    if len(raw) > _READ_LIMIT:
        raise ValueError("file too large")
    return _parse_stat(raw, pid)


def _exec_signature(name, fields):
    # comm, start_code, end_code and start_stack (stat fields 26-28), and
    # start_data .. env_end (fields 45-51). The address fields describe one
    # address space: execve replaces it, and address randomization moves the
    # stack, argument and environment areas on every exec. Without ptrace read
    # access the kernel reports them as zero, so losing that access (another
    # UID, or a non-dumpable process) also changes the signature.
    return (name, *fields[23:26], *fields[42:49])


class _Entry:
    __slots__ = (
        # identity, fixed between re-identifications
        "pid", "name", "stat_fd", "io_fd", "dir_id", "dir_uid", "start", "signature", "due",
        "key", "uid", "rank", "identity", "gaps", "own", "namespace",
        # rate baseline: the previous read of this instance
        "base", "base_t", "base_cpu", "base_read", "base_write", "base_hz", "base_cpus",
        # values of the current observation (tty: stat field 7 as read, for the view)
        "ppid", "state", "cpu", "read", "write", "rss", "threads", "tty",
        "cpu_rate", "machine", "read_rate", "write_rate", "rate_gaps",
    )


_Entry.start_ticks = _Entry.start  # the same slot under ViewEntry's name, for CensusLinks


def _view_entries(samples):
    """The ViewEntry of each census record, from the values of its latest observation."""
    make, terminal, entries = tuple.__new__, _terminal, []
    for entry in samples:
        identity = entry.identity
        recognition = identity["recognition"]
        tty = entry.tty
        entries.append(make(ViewEntry, (
            entry.pid, entry.ppid, entry.start, entry.key, entry.own, entry.namespace,
            identity["agent_label"], recognition["status"], recognition["source"],
            entry.cpu_rate, entry.machine, entry.rss, entry.threads, entry.read, entry.write,
            None if tty == b"0" else terminal(tty))))
    return entries


def _materialize(entry):
    identity = entry.identity
    reasons = set(entry.gaps)
    reasons.update(entry.rate_gaps)
    for field, value in (("rss", entry.rss), ("threads", entry.threads), ("read_bytes", entry.read),
                         ("write_bytes", entry.write), ("cpu_ticks", entry.cpu)):
        if value is None:
            reasons.add(field + "_unavailable")
    recognition = identity["recognition"]
    return {
        "process_key": entry.key, "pid": entry.pid, "ppid": entry.ppid, "uid": entry.uid,
        "start_ticks": entry.start, "comm": identity["comm"], "exe_basename": identity["exe_basename"],
        "state": entry.state, "agent_label": identity["agent_label"],
        "recognition": {"status": recognition["status"], "source": recognition["source"],
                        "rule_ids": list(recognition["rule_ids"])},
        "control_mode": "observe_only",
        "counters": {"read_bytes": entry.read, "write_bytes": entry.write, "cpu_ticks": entry.cpu},
        "metrics": {
            "cpu_percent_one_core": entry.cpu_rate, "cpu_percent_machine": entry.machine,
            "rss_bytes": entry.rss, "threads_count": entry.threads,
            "read_bytes_per_second": entry.read_rate, "write_bytes_per_second": entry.write_rate,
        },
        "coverage": {"partial": bool(reasons - {"baseline"}), "reasons": sorted(reasons)},
    }


def _io_rate(entry):
    if entry.read_rate is None and entry.write_rate is None:
        return None
    return (entry.read_rate or 0) + (entry.write_rate or 0)


def _select(samples, cap):
    """Agents first; then half of the remaining rows by CPU rate, a quarter by RSS,
    an eighth by storage I/O rate, and the rest by lowest PID. Unknown values rank
    last and ties go to the lower PID. Rows are returned in reference order: by rank
    (matched, ambiguous, other), then PID. Census.recognised() relies on that order
    (tests/test_census_recognised.py pins it in every branch)."""
    def order(entry):
        return entry.rank, entry.pid

    if len(samples) <= cap:
        return sorted(samples, key=order)
    agents = [entry for entry in samples if entry.rank < 2]
    if len(agents) >= cap:
        return heapq.nsmallest(cap, agents, key=order)
    chosen = {entry.pid: entry for entry in agents}
    others = [entry for entry in samples if entry.rank == 2]
    slots = cap - len(agents)
    for share, measure in ((slots // 2, lambda entry: entry.cpu_rate), (slots // 4, lambda entry: entry.rss),
                           (slots // 8, _io_rate)):
        def heaviest(entry, measure=measure):
            value = measure(entry)
            return value is None, -value if value is not None else 0, entry.pid

        chosen.update((entry.pid, entry) for entry in heapq.nsmallest(
            share, (entry for entry in others if entry.pid not in chosen), key=heaviest))
    rest = heapq.nsmallest(cap - len(chosen), (entry for entry in others if entry.pid not in chosen),
                           key=lambda entry: entry.pid)
    chosen.update((entry.pid, entry) for entry in rest)
    return sorted(chosen.values(), key=order)


def _totals(samples):
    """Sums over sampled processes. Each sum is exact over the values that exist, and missing
    counts the processes without one: a sum with missing above zero is a lower bound. A sum
    is null only when no counted process has a value (with no process at all it is 0)."""
    count = len(samples)
    cpu, rss, threads = 0, 0, 0
    no_cpu = no_rss = no_threads = 0
    for entry in samples:
        if entry.cpu_rate is None:
            no_cpu += 1
        else:
            cpu += entry.cpu_rate
        if entry.rss is None:
            no_rss += 1
        else:
            rss += entry.rss
        if entry.threads is None:
            no_threads += 1
        else:
            threads += entry.threads
    return {
        "count": count, "cpu_percent_one_core": None if count and no_cpu == count else cpu,
        "rss_bytes": None if count and no_rss == count else rss,
        "threads_count": None if count and no_threads == count else threads,
        "missing": {"cpu_percent_one_core": no_cpu, "rss_bytes": no_rss, "threads_count": no_threads},
    }


class Census:
    """Stateful process observation for repeated sampling (dashboard, processes monitor).

    observe() returns the probe_processes snapshot schema. A first observation of
    a process runs the reference checks and equals the reference row field for
    field. Rates come from the census's own per-process baselines, for every
    sampled process. coverage additionally carries totals and omitted sums (see _totals).
    view() describes every process the latest observation sampled (see CensusView); links()
    does so with the details of single processes on request (see CensusLinks).
    Use one census from one thread at a time; close() releases every descriptor.
    """

    def __init__(self, *, rules=None, scope="user", proc_root="/proc",
                 revalidate_seconds=_REVALIDATE_SECONDS):
        self._rules = _options(rules, scope)
        if type(revalidate_seconds) not in (int, float) or not 0 < revalidate_seconds <= 3600:
            raise ValueError("expected a revalidation period of up to one hour")
        self._scope = scope
        self._proc_root = proc_root
        self._period = int(revalidate_seconds * 1e9)
        self._lock = threading.Lock()
        self._open = set()  # every kept descriptor, closed only through _release
        self._entries = {}
        self._origin = None  # procfs identity and boot ID that the entries belong to
        self._namespace = None  # the monitor's own PID namespace, read once per origin
        self._host = None  # _host_namespace, read with it
        self._latest = None  # what view() describes: the latest observation's samples
        self._view = None  # built on the first view() call after that observation
        self._recognised = None  # see recognised()
        self._closed = False
        self._hz = self._cpus = self._page_size = None
        self._limit = self._budget = _descriptor_budget()
        self._ceiling = None  # see _descriptor_ceiling, read at each observation

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self._discard()
        except Exception:
            pass

    @property
    def descriptors(self):
        """Number of descriptors currently kept."""
        return len(self._open)

    def observe(self):
        with self._lock:
            if self._closed:
                raise ValueError("process census is closed")
            try:
                return self._observe()
            except BaseException:
                # An interrupted or failed observation may leave partial state.
                # Release everything and start the next observation from scratch.
                self._discard()
                raise

    def view(self):
        """A CensusView of every process the latest observation sampled, or None before the
        first observation and after reset(). It is immutable: a view stays as it was when
        later observations run. Built on the first call after an observation, without any
        system call; the census reads nothing for it."""
        with self._lock:
            if self._closed:
                raise ValueError("process census is closed")
            if self._view is None and self._latest is not None:
                self._view = self._build_view()
            return self._view

    def outline(self):
        """The latest observation's CensusView without its entries (entries is empty), or None
        when view() is None. Constant time and no system call: what a caller needs when
        recognised() is False, because then the full view holds no agent."""
        with self._lock:
            if self._closed:
                raise ValueError("process census is closed")
            if self._view is not None:
                return _replace(self._view, entries=())
            return None if self._latest is None else self._build_view(entries=False)

    def links(self):
        """The latest observation as CensusLinks, or None when view() is None: the same processes
        and values as view() at a fraction of its cost when few of them are needed in full. Valid
        until the next observation. No system call."""
        with self._lock:
            if self._closed:
                raise ValueError("process census is closed")
            if self._latest is None:
                return None
            return CensusLinks(self, self._latest, self._build_view(entries=False))

    def recognised(self):
        """Whether the latest observation sampled a process recognised as exactly one agent
        (recognition status matched). Constant time: the selection already puts such processes
        first. None before the first observation, after reset() and after a failed one."""
        with self._lock:
            if self._closed:
                raise ValueError("process census is closed")
            return self._recognised

    def _build_view(self, entries=True):
        boot, scope, monotonic_ns, hz, cpus, samples, issues, boot_ns = self._latest
        entries = _view_entries(samples) if entries else ()
        return CensusView(
            boot_id=boot, scope=scope, monotonic_ns=monotonic_ns, boot_ns=boot_ns if boot else None,
            clock_ticks_per_second=hz, logical_cpus=cpus, pid_namespace=self._namespace if boot else None,
            complete=bool(boot) and not issues & _VIEW_GAPS,
            reasons=tuple(sorted(issues - {"row_limit", "partial_samples"})), entries=tuple(entries))

    def reset(self):
        """Forget every baseline and kept descriptor. The next observation starts from scratch."""
        with self._lock:
            self._discard()

    def close(self):
        with self._lock:
            self._closed = True
            self._discard()

    def _release(self, fd):
        # Close a kept descriptor exactly once. A number that is not in _open is
        # never closed here, so a stale reference cannot close a reused number.
        if fd is not None and fd in self._open:
            try:
                self._open.discard(fd)
            finally:
                # An interrupt right after the discard must not leave the number open.
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _retire(self, pid):
        entry = self._entries.pop(pid, None)
        if entry is not None:
            self._release(entry.stat_fd)
            self._release(entry.io_fd)
            entry.stat_fd = entry.io_fd = None

    def _discard(self):
        self._entries = {}
        self._origin = self._namespace = self._host = self._latest = self._view = None
        self._recognised = None
        for fd in list(self._open):
            self._release(fd)
        self._budget = self._limit

    def _keep(self, name, directory):
        """Open a file of a process being verified as a kept, close-on-exec descriptor >= FD_SETSIZE."""
        try:
            fd = os.open(name, _FILE_FLAGS | os.O_CLOEXEC, dir_fd=directory)
        except OSError as error:
            if error.errno in (errno.EMFILE, errno.ENFILE):
                self._budget = len(self._open)
                raise _Exhausted from None
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("invalid file type")
            try:
                kept = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, _KEPT_FLOOR)
            except OSError:
                # EINVAL: the limit does not reach the floor. EMFILE: nothing left above it.
                self._budget = len(self._open)
                raise _Exhausted from None
            # Registered at once, before the temporary descriptor is closed, so an
            # interrupt from here on cannot leak it: _discard closes every number in
            # _open. (Only the return from fcntl itself remains as a window.)
            self._open.add(kept)
        finally:
            os.close(fd)
        if self._ceiling is not None and kept >= self._ceiling:
            # The budget assumes the rest of the process stays below the floor. When
            # it does not, keeping this one would leave fewer than _KEPT_HEADROOM
            # numbers free below the soft limit: give it back and sample transiently.
            self._release(kept)
            self._budget = len(self._open)
            raise _Exhausted
        return kept

    def _observe(self):
        self._latest = self._view = None
        issues = set()
        snapshot = _new_snapshot(self._scope)
        coverage = snapshot["coverage"]
        self._hz, self._cpus = snapshot["clock_ticks_per_second"], snapshot["logical_cpus"]
        self._page_size = _sysconf("SC_PAGE_SIZE")
        self._ceiling = _descriptor_ceiling()
        # A shortage lowers the budget for the rest of one observation only, so the
        # census tries again (once) at the next one instead of staying transient.
        self._budget = self._limit
        samples, boot_ns = [], None
        try:
            with _directory(self._proc_root, scan=True) as root:
                info = os.fstat(root)
                try:
                    snapshot["boot_id"] = _boot(root)
                except (OSError, ValueError):
                    issues.add("boot_unavailable")
                if snapshot["boot_id"]:
                    origin = (info.st_dev, info.st_ino, snapshot["boot_id"])
                    if origin != self._origin:
                        self._discard()  # another procfs or boot: nothing carries over
                        self._origin = origin
                        # Fixed for the life of a process: read once per origin.
                        self._namespace = _own_namespace(root)
                        self._host = _host_namespace(root, self._namespace)
                    samples = self._scan(root, snapshot, issues)
                    boot_ns = _boot_clock()
                    try:
                        same_boot = snapshot["boot_id"] == _boot(root)
                    except (OSError, ValueError):
                        same_boot = False
                    if not same_boot:
                        issues.add("boot_changed")
                        snapshot["boot_id"] = None
                        coverage["sampled"] = 0
                        samples = []
        except (OSError, ValueError):
            issues.add("proc_unavailable")
            samples = []
        failed = snapshot["boot_id"] is None or "proc_unavailable" in issues
        if failed:
            # A failed observation is never a rate baseline for the next one.
            self._discard()
        if len(samples) > _MAX_ROWS:
            issues.add("row_limit")
        chosen = _select(samples, _MAX_ROWS)
        # _select orders the rows by rank (matched first), so the first row tells.
        self._recognised = None if failed else bool(chosen) and chosen[0].rank == 0
        snapshot["processes"] = [_materialize(entry) for entry in chosen]
        _finish(snapshot, issues)
        if failed:
            # Unavailable, not zero: nothing was summed.
            coverage["totals"] = coverage["omitted"] = None
        else:
            listed = {entry.pid for entry in chosen}
            coverage["totals"] = _totals(samples)
            coverage["omitted"] = _totals([entry for entry in samples if entry.pid not in listed])
        # Values, not the returned snapshot, which the caller may change.
        self._latest = (None if failed else snapshot["boot_id"], snapshot["scope"], snapshot["monotonic_ns"],
                        self._hz, self._cpus, samples, frozenset(issues), boot_ns)
        return snapshot

    def _scan(self, root, snapshot, issues):
        coverage = snapshot["coverage"]
        pids = _pids(root, issues)
        listed = set(pids)
        for pid in [pid for pid in self._entries if pid not in listed]:
            self._retire(pid)  # exited, or beyond the PID cap
        me, user = os.getuid(), snapshot["scope"] == "user"
        samples = []
        for pid in pids:
            entry = self._entries.get(pid)
            if entry is not None and entry.stat_fd is not None:
                result = self._steady(root, entry, pid, me, user, issues, coverage)
                if result is not _REIDENTIFY:
                    if result is not None:
                        samples.append(result)
                    continue
            elif entry is None and user:
                # Other users' processes cost one by-name stat per tick, so one
                # that becomes the user's is picked up on the next tick.
                try:
                    if os.stat(str(pid), dir_fd=root, follow_symlinks=False).st_uid != me:
                        continue
                except OSError:
                    pass  # the full path below classifies the failure
            result = self._identify(root, pid, entry, snapshot, issues)
            if result is not None:
                samples.append(result)
        coverage["sampled"] = len(samples)
        return samples

    def _steady(self, root, entry, pid, me, user, issues, coverage):
        """One live ownership check and one pread of each kept file."""
        try:
            # By name: the kernel computes the directory owner from the task now.
            info = os.stat(entry.name, dir_fd=root, follow_symlinks=False)
        except (FileNotFoundError, ProcessLookupError):
            issues.add("process_changed")
            self._retire(pid)
            return None
        except OSError:
            issues.add("process_unreadable")
            self._retire(pid)
            return None
        if user and info.st_uid != me:
            self._retire(pid)  # no longer the user's; skipped like any other user's process
            return None
        if info.st_uid != entry.dir_uid or (info.st_dev, info.st_ino) != entry.dir_id:
            return _REIDENTIFY
        t = time.monotonic_ns()
        try:
            # Succeeds only while the pinned instance exists, so the stat above
            # resolved to it: the number cannot have been reused in between.
            name, fields, parent, start = _kept_stat(entry.stat_fd, pid)
        except (ProcessLookupError, FileNotFoundError):
            coverage["total_seen"] += 1
            issues.add("process_changed")
            self._retire(pid)
            return None
        except (OSError, ValueError):
            coverage["total_seen"] += 1
            issues.add("process_unreadable")
            self._retire(pid)
            return None
        if start != entry.start or _exec_signature(name, fields) != entry.signature:
            return _REIDENTIFY
        if t >= entry.due:
            if not self._revalidate(root, entry, pid, name):
                return _REIDENTIFY
            entry.due = self._next_due(entry, t, pid)
        coverage["total_seen"] += 1
        read = write = None
        if entry.io_fd is not None:
            try:
                raw = os.pread(entry.io_fd, _READ_LIMIT + 1, 0)
            except (ProcessLookupError, FileNotFoundError):
                issues.add("process_changed")
                self._retire(pid)
                return None
            except OSError:
                raw = None  # access is checked on every read; unavailable, like the reference
            if raw is not None and len(raw) <= _READ_LIMIT:
                read, write = _io_values(raw)
        cpu, rss, threads = _usage(fields, self._page_size)
        self._record(entry, t, parent, fields[0].decode("ascii"), cpu, read, write, rss, threads,
                     fields[4])
        return entry

    def _identify(self, root, pid, previous, snapshot, issues):
        """Run the reference checks through a fresh directory. Keep stat and io if the budget allows."""
        name = str(pid)
        stat_fd = io_fd = None
        try:
            try:
                with _directory(name, root) as directory:
                    info = os.fstat(directory)
                    if snapshot["scope"] == "user" and info.st_uid != os.getuid():
                        self._retire(pid)
                        return None
                    snapshot["coverage"]["total_seen"] += 1
                    held = 0 if previous is None else (
                        (previous.stat_fd is not None) + (previous.io_fd is not None))
                    before = None
                    if len(self._open) - held + _KEPT_PER_PROCESS <= self._budget:
                        try:
                            # Both are opened through the directory descriptor that
                            # _sample verifies, so they belong to the same instance.
                            stat_fd = self._keep("stat", directory)
                            try:
                                io_fd = self._keep("io", directory)
                            except (OSError, ValueError):
                                io_fd = None  # not readable now; retried on re-identification
                            before = _kept_stat(stat_fd, pid)
                        except (_Exhausted, OSError, ValueError):
                            # No kept descriptor this time. If the process itself is
                            # unusable, _sample below fails and classifies it exactly
                            # as the reference path does.
                            self._release(stat_fd)
                            self._release(io_fd)
                            stat_fd = io_fd = before = None
                    t = time.monotonic_ns()
                    row, gaps, (fields, own, namespace) = _sample(
                        root, directory, info, pid, snapshot, self._rules, self._page_size, self._host)
                    signature = None
                    if stat_fd is not None:
                        after = _kept_stat(stat_fd, pid)
                        signature = _exec_signature(after[0], after[1])
                        # Bracket the reference reads: no detectable exec in between,
                        # so the identity read by name belongs to this signature.
                        if (before[3] != row["start_ticks"] or after[3] != row["start_ticks"]
                                or _exec_signature(before[0], before[1]) != signature):
                            raise ProcessLookupError
            except (ProcessLookupError, FileNotFoundError):
                issues.add("process_changed")
                self._retire(pid)
                return None
            except (OSError, ValueError):
                issues.add("process_unreadable")
                self._retire(pid)
                return None

            entry = _Entry()
            entry.pid, entry.name, entry.dir_id, entry.dir_uid = pid, name, (info.st_dev, info.st_ino), info.st_uid
            entry.start, entry.signature, entry.key, entry.uid = (
                row["start_ticks"], signature, row["process_key"], row["uid"])
            entry.identity = {key: row[key] for key in ("comm", "exe_basename", "agent_label", "recognition")}
            entry.rank = {"matched": 0, "ambiguous": 1}.get(row["recognition"]["status"], 2)
            entry.gaps = frozenset(gaps - _MEASURED_GAPS)
            entry.own, entry.namespace = own, namespace
            entry.base = "baseline"
            entry.due = self._next_due(previous, t, pid)
            if previous is not None:
                entry.base = "instance_changed"
                if self._same_instance(previous, entry):
                    for slot in ("base", "base_t", "base_cpu", "base_read", "base_write", "base_hz",
                                 "base_cpus"):
                        setattr(entry, slot, getattr(previous, slot))
            self._retire(pid)  # release the previous descriptors
            entry.stat_fd, entry.io_fd = stat_fd, io_fd
            self._entries[pid] = entry
            stat_fd = io_fd = None  # adopted
            counters, metrics = row["counters"], row["metrics"]
            self._record(entry, t, row["ppid"], row["state"], counters["cpu_ticks"], counters["read_bytes"],
                         counters["write_bytes"], metrics["rss_bytes"], metrics["threads_count"], fields[4])
            return entry
        finally:
            self._release(stat_fd)
            self._release(io_fd)

    def _revalidate(self, root, entry, pid, name):
        """Periodic recheck of a process whose instance the kept stat descriptor pins.

        Through a fresh directory descriptor: one UID read, the exe and ns links and,
        only where an argv_basename rule applies, the argument match (with the
        reference access checks). The caller's kept stat read and one more read after
        these bracket them: the instance existed throughout, so the lookup by name
        resolved to it, and an equal exec signature means the links belong to the
        program identified before. Returns True when the identity is unchanged. A
        change or a failed read returns False, and the caller re-identifies the process
        in full, which classifies it exactly as the reference path does.
        """
        me = os.getuid()
        try:
            with _directory(entry.name, root) as directory:
                info = os.fstat(directory)  # of a directory descriptor: the live owner
                if (info.st_dev, info.st_ino) != entry.dir_id or info.st_uid != entry.dir_uid:
                    return False
                uids, levels = _status(directory)
                own = info.st_uid == me and uids == (me,) * 4
                if self._scope == "user" and not own:
                    return False
                comm = name.decode("utf-8", errors="surrogateescape")
                comm = comm if _text(comm, 64) else None
                namespace = _namespace(directory, _inferred(self._host, levels, pid))
                exe = _executable(directory)
                gaps = set()
                label, recognition = _recognize(directory, self._rules, comm, exe, own, gaps)
                if entry.io_fd is None and len(self._open) < self._budget:
                    try:
                        entry.io_fd = self._keep("io", directory)  # io may have become readable
                    except (_Exhausted, OSError, ValueError):
                        pass
                after = _kept_stat(entry.stat_fd, pid)
        except (OSError, ValueError):
            return False
        for field, value in (("comm", comm), ("exe", exe), ("namespace", namespace)):
            if value is None:
                gaps.add(field + "_unavailable")
        # The process_key binding of _sample, from this check's values.
        binding = (self._origin[2], uids[0], pid, entry.start, namespace, *entry.dir_id)
        return (after[3] == entry.start and _exec_signature(after[0], after[1]) == entry.signature
                and hashlib.sha256(str(binding).encode("ascii")).hexdigest() == entry.key
                and exe == entry.identity["exe_basename"] and label == entry.identity["agent_label"]
                and recognition == entry.identity["recognition"] and gaps == entry.gaps
                and own == entry.own)

    def _same_instance(self, previous, entry):
        """Whether a re-identified process may continue the previous rate baseline."""
        if (previous.key, previous.start, previous.uid) != (entry.key, entry.start, entry.uid):
            return False  # the reference rule: same process_key, start time and UID
        if previous.stat_fd is None:
            return True  # sampled with transient opens: the reference rule is all there is
        try:
            # The old descriptor still reads only while that instance exists. The
            # fresh lookup by name happened before this read, so it found the same one.
            return _kept_stat(previous.stat_fd, entry.pid)[3] == entry.start
        except (OSError, ValueError):
            return False

    def _next_due(self, previous, t, pid):
        """When a process identified or revalidated at t is next revalidated.

        Each process keeps the phase it was given at first sight, so revalidations
        stay spread over the period instead of following the tick at which they ran.
        After a gap longer than the period every process is overdue at once; each
        then moves to the next point of its own phase, which spreads them again.
        """
        if previous is None:
            return t + self._stagger(pid)
        due = previous.due
        if due > t:
            return due  # re-identified before it was due (an exec or an owner change)
        return due + self._period * ((t - due) // self._period + 1)

    def _stagger(self, pid):
        # Spread first revalidations over the whole period, so processes
        # discovered together are not all revalidated in one tick.
        return self._period * ((pid * 2654435761) % 2**32) // 2**32

    def _record(self, entry, t, ppid, state, cpu, read, write, rss, threads, tty):
        """Store this observation and its rates. The rules mirror _rates."""
        hz, cpus = self._hz, self._cpus
        entry.ppid, entry.state, entry.cpu, entry.read, entry.write = ppid, state, cpu, read, write
        entry.rss, entry.threads, entry.tty = rss, threads, tty
        entry.cpu_rate = entry.machine = entry.read_rate = entry.write_rate = None
        if entry.base is not None:
            entry.rate_gaps = (entry.base,)
        elif not 0 < entry.base_t < t < 2**64:
            entry.rate_gaps = ("invalid_interval",)
        else:
            seconds = (t - entry.base_t) / 1e9
            gaps = []
            if cpu is not None:
                before = entry.base_cpu
                if before is None:
                    gaps.append("cpu_ticks_baseline_missing")
                elif cpu < before:
                    gaps.append("cpu_ticks_reset")
                elif not hz or entry.base_hz != hz:
                    gaps.append("tick_rate_unavailable")
                else:
                    entry.cpu_rate = (cpu - before) / hz / seconds * 100
                    if cpus and entry.base_cpus == cpus:
                        entry.machine = entry.cpu_rate / cpus
                    else:
                        gaps.append("cpu_count_unavailable")
            for key, value, before in (("read_bytes", read, entry.base_read),
                                       ("write_bytes", write, entry.base_write)):
                if value is None:
                    continue
                if before is None:
                    gaps.append(key + "_baseline_missing")
                elif value < before:
                    gaps.append(key + "_reset")
                elif key == "read_bytes":
                    entry.read_rate = (value - before) / seconds
                else:
                    entry.write_rate = (value - before) / seconds
            entry.rate_gaps = tuple(gaps)
        entry.base, entry.base_t, entry.base_hz, entry.base_cpus = None, t, hz, cpus
        entry.base_cpu, entry.base_read, entry.base_write = cpu, read, write
