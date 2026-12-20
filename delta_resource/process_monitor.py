"""Bounded, read-only Linux process discovery. Recognition grants no authority."""

import hashlib
import heapq
import os
import re
import stat
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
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
    for name in ("codex", "claude", "gemini", "opencode")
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
    if re.fullmatch(rb"[0-9]{1,20}", raw):
        value = int(raw)
        if value < 2**64:
            return value
    return None


def _uids(directory):
    fields = [line.split()[1:] for line in _read(directory, "status", 16384).splitlines()
              if line.startswith(b"Uid:")]
    if len(fields) != 1 or len(fields[0]) != 4:
        raise ValueError("missing uid")
    ids = tuple(_uint(value) for value in fields[0])
    if any(uid is None or uid >= 2**32 for uid in ids):
        raise ValueError("invalid uid")
    return ids


def _namespace(directory):
    try:
        with _directory("ns", directory) as ns:
            link = os.readlink("pid", dir_fd=ns)
            match = re.fullmatch(r"pid:\[([0-9]{1,20})\]", link)
            if match and 0 < int(match[1]) < 2**64:
                return int(match[1])
    except OSError:
        pass
    return None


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


def _identity(directory, pid):
    head, _, tail = _read(directory, "stat").rpartition(b") ")
    number, separator, name = head.partition(b" (")
    fields = tail.split()
    if (_uint(number) != pid or not separator or len(fields) < 20
            or not re.fullmatch(rb"[A-Za-z]", fields[0])):
        raise ValueError("invalid process stat")
    parent, start = _uint(fields[1]), _uint(fields[19])
    if parent is None or parent >= 2**31 or parent == pid or start is None:
        raise ValueError("invalid process identity")
    comm = name.decode("utf-8", errors="surrogateescape")
    identity = (start, comm if _text(comm, 64) else None, _namespace(directory), _executable(directory))
    return identity, parent, fields


def _storage(directory):
    result = {"read_bytes": None, "write_bytes": None}
    try:
        lines = _read(directory, "io").splitlines()
    except (OSError, ValueError):
        return result
    for key in result:
        prefix = key.encode() + b":"
        values = [line[len(prefix):].strip() for line in lines if line.startswith(prefix)]
        if len(values) == 1:
            result[key] = _uint(values[0])
    return result


def _sample(root, directory, info, pid, snapshot, rules, page_size):
    uids = _uids(directory)
    own = info.st_uid == os.getuid() and uids == (os.getuid(),) * 4
    if snapshot["scope"] == "user" and not own:
        raise PermissionError
    identity, parent, fields = _identity(directory, pid)
    start, comm, namespace, exe = identity
    gaps = set()
    label, recognition = _recognize(directory, rules, comm, exe, own, gaps)
    counters = _storage(directory)

    # The directory descriptor pins the original procfs entry. Also verify that
    # its name still resolves to this entry after collecting the optional data.
    if (_identity(directory, pid)[0] != identity or _uids(directory) != uids
            or os.fstat(directory).st_uid != info.st_uid
            or not os.path.samestat(info, os.stat(str(pid), dir_fd=root, follow_symlinks=False))):
        raise ProcessLookupError

    user, system = _uint(fields[11]), _uint(fields[12])
    cpu = user + system if user is not None and system is not None else None
    counters["cpu_ticks"] = cpu if cpu is not None and cpu < 2**64 else None
    threads = _uint(fields[17])
    pages = _uint(fields[21]) if len(fields) > 21 else None
    rss = pages * page_size if pages is not None and page_size else None
    metrics = {
        "cpu_percent_one_core": None, "cpu_percent_machine": None,
        "rss_bytes": rss if rss is not None and rss < 2**64 else None,
        "threads_count": threads if threads and threads < 2**32 else None,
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
    return row, gaps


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
            if not re.fullmatch(r"[1-9][0-9]{0,9}", entry.name) or int(entry.name) >= 2**31:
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
    for pid in _pids(root, issues):
        try:
            with _directory(str(pid), root) as directory:
                info = os.fstat(directory)
                if snapshot["scope"] == "user" and info.st_uid != os.getuid():
                    continue
                coverage["total_seen"] += 1
                row, gaps = _sample(root, directory, info, pid, snapshot, rules, page_size)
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


def probe_processes(previous=None, *, rules=None, scope="user", proc_root="/proc"):
    """Observe one bounded process census. Use only the immediately preceding snapshot for rates."""
    if scope not in ("user", "all-readable"):
        raise ValueError("expected process scope user or all-readable")
    if rules is None:
        rules = _BUILTINS
    if (not isinstance(rules, tuple) or len(rules) > len(_BUILTINS) + _MAX_RULES
            or not all(isinstance(rule, _Rule) for rule in rules)):
        raise ValueError("expected the result of load_rules")
    issues = set()
    coverage = {"total_seen": 0, "sampled": 0, "returned": 0}
    snapshot = {
        "schema": SCHEMA, "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "monotonic_ns": time.monotonic_ns(), "boot_id": None, "scope": scope,
        "logical_cpus": os.cpu_count(), "clock_ticks_per_second": _sysconf("SC_CLK_TCK"),
        "coverage": coverage, "processes": [],
    }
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
    coverage["census_complete"] = not issues
    if any(row["coverage"]["partial"] for row in snapshot["processes"]):
        issues.add("partial_samples")
    coverage.update(returned=len(snapshot["processes"]), partial=bool(issues),
                    truncated=bool(issues & {"directory_limit", "pid_limit", "row_limit"}),
                    reasons=sorted(issues))
    return snapshot
