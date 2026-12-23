"""Private process observations and read-only session accounting for controlled jobs."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import io
import json
import math
import os
from pathlib import Path
import re
import stat

from . import records, session_identity
from .agent_evidence import sanitise_label
from .session_sources import AGENTS as LOCAL_AGENTS, LABELS, REASONS as LOCAL_REASONS


MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 512 * 1024
_FOLDER = ".session-observations"  # Outside the run ID grammar.
_LOG = "observations.jsonl"
# Observations recorded with --session-labels go to a file of their own, which 0.8.0 never opens.
# Its first line is a header that says, in one sentence, that the file contains labels.
_LABELLED_LOG = "labelled-observations.jsonl"
LABEL_NOTICE = ("This file contains session labels (the last part of an agent's working directory and "
                "Claude's own session name) because it was recorded with --session-labels.")
REPORT_LABEL_NOTICE = ("This report contains session labels (the last part of an agent's working directory "
                       "and Claude's own session name) recorded with --session-labels.")
_LABEL_HEADER = json.dumps({"schema": "delta-resource/session-log-labels-v1", "labels": list(LABELS),
                            "notice": LABEL_NOTICE}, separators=(",", ":")).encode() + b"\n"
_FULL = b'{"schema":"delta-resource/session-log-full-v1"}\n'
_SCHEMA = "delta-resource/session-observation-v1"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_REASONS = frozenset("""
    metadata_incomplete unsupported_agent nonlocal_host terminal_inactive pane_unmatched
    identity_conflict census_incomplete no_local_root multiple_roots unreadable_identity
    boot_unavailable root_changed member_changed member_limit missing_counters cpu_baseline
    instance_changed invalid_interval cpu_reset membership_changed nested_overlap
    cpu_count_unavailable pid_namespace_mismatch gpu_unattributed partial_baseline metadata_stale
""".split())
_ROW_FLAGS = ("partial", "truncated", "overlap", "inclusive", "cpu_reset", "membership_changed")
_FLAGS = ("partial", "truncated", "metadata_complete", "census_complete", "overlap")
_BINDING = ("session_key", "agent", "orca_session_id", "terminal_handle", "terminal_incarnation_id",
            "execution_host_id", "mapping_source", "control_mode")
_MAPPING_FAILURES = frozenset("""
    metadata_incomplete unsupported_agent nonlocal_host terminal_inactive pane_unmatched
    identity_conflict census_incomplete no_local_root multiple_roots unreadable_identity
    boot_unavailable root_changed
""".split())
_COUNTS = ("rss_bytes_sampled_sum", "process_count", "threads_count",
           "interval_start_monotonic_ns", "interval_end_monotonic_ns")
_RATES = ("cpu_percent_one_core", "cpu_percent_machine", "cpu_delta_seconds", "interval_seconds")
# Local session rows (0.9.0) are additive fields of the same snapshot: local_sessions and
# session_discovery. A 0.8.0 reader copies only the fields above, so it reads the Orca rows of a
# 0.9.0 snapshot as before and never sees a local row.
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_LOCAL_KEY = re.compile(rf"(claude|codex):{_UUID}|tree:([a-z]{{1,16}}):[0-9a-f]{{32}}")
_TERMINAL = re.compile(r"pts/[0-9]{1,7}")
_LOCAL_EVIDENCE = {"claude": "claude_session_file", "codex": "codex_rollout_descriptor"}
_LOCAL_COUNTS = ("interval_start_monotonic_ns", "interval_end_monotonic_ns", "rss_bytes_sampled_sum",
                 "process_count", "threads_count")
_LOCAL_RATES = ("cpu_percent_one_core", "cpu_percent_machine", "interval_seconds")
_LOCAL_MEASURES = ("cpu_percent_one_core", "cpu_percent_machine", "rss_bytes_sampled_sum", "process_count",
                   "threads_count")
_LOCAL_MISSING = ("cpu_percent_one_core", "rss_bytes", "threads_count")
_SOURCE_NAMES = ("orca", "claude", "codex", "process_tree")
_SOURCE_STATES = frozenset(("disabled", "waiting", "working", "idle", "absent", "failing"))
_ROOT_COUNTS = ("seen", "shown", "orca", "settling", "held", "hidden", "truncated", "invalid", "nested",
                "excluded")
_DISCOVERY_REASONS = ("census_unavailable", "census_incomplete", "row_limit", "member_limit", "evidence_failed",
                      "invalid_root", "failed")
_PID_MAX = 4194304


def _uint(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def _time(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo:
            return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _require(condition):
    if not condition:
        raise ValueError("invalid session observation")


def _identifier(value, pattern=_IDENTIFIER):
    _require(value is None or (isinstance(value, str) and pattern.fullmatch(value)))
    return value


def _numbers(source, integers, decimals=()):
    _require(isinstance(source, dict))
    values = {}
    for key in integers:
        value = source.get(key)
        _require(value is None or _uint(value) is not None)
        values[key] = value
    for key in decimals:
        value = source.get(key)
        _require(value is None or (type(value) in (float, int) and 0 <= value < 2**64))
        values[key] = value
    return values


def _flags(source, keys):
    _require(isinstance(source, dict))
    for key in keys:
        _require(key not in source or type(source[key]) is bool)
    return {key: source[key] for key in keys if key in source}


def _process(data, *, root=False):
    fields = ("uid", "pid_namespace") if root else ("cpu_ticks", "rss_bytes", "threads_count")
    result = _numbers(data, ("pid", "start_ticks", *fields))
    _require(result["pid"] and result["start_ticks"] is not None)
    result["cgroup_id"] = _identifier(data.get("cgroup_id"), _DIGEST)
    return result


def _observation(data):
    _require(isinstance(data, dict) and data.get("control_mode") == "observe_only")
    key = data.get("session_key")
    _require(isinstance(key, str) and len(key) <= 160)
    prefix, _, suffix = key.partition(":")
    _require(prefix in ("orca", "terminal", "unmapped") and _IDENTIFIER.fullmatch(suffix))
    row = {field: _identifier(data.get(field)) for field in (
        "agent", "orca_session_id", "terminal_handle", "terminal_incarnation_id", "execution_host_id")}
    status, source = data.get("mapping_status"), data.get("mapping_source")
    _require(status in ("verified", "ambiguous", "unavailable", "remote", "unmapped", "stale"))
    _require(source in ("orca_pane_and_procfs", "orca_terminal_and_procfs", "orca_metadata"))
    if row["orca_session_id"]:
        _require(prefix == "orca" and suffix == row["orca_session_id"])
    elif row["terminal_handle"]:
        _require(prefix == "terminal" and suffix == row["terminal_handle"])
    else:
        _require(prefix == "unmapped" and suffix.isdecimal())
    row.update(session_key=key, mapping_status=status, mapping_source=source,
               instance_key=_identifier(data.get("instance_key"), _DIGEST), control_mode="observe_only")
    coverage = data.get("coverage", {})
    row["coverage"] = _flags(coverage, _ROW_FLAGS)
    reasons = coverage.get("reasons", [])
    _require(isinstance(reasons, list) and len(reasons) <= 64)
    row["coverage"]["reasons"] = sorted({r for r in reasons if isinstance(r, str) and r in _REASONS})
    members = data.get("members", [])
    _require(isinstance(members, list) and len(members) <= 128)
    if status == "verified":
        expected_source = "orca_pane_and_procfs" if prefix == "orca" else "orca_terminal_and_procfs"
        _require(row["execution_host_id"] == "local" and row["instance_key"]
                 and row["terminal_handle"] and source == expected_source)
        row["root"] = _process(data.get("root"), root=True)
        row["members"] = [_process(m) for m in members]
        row["metrics"] = _numbers(data.get("metrics"), _COUNTS, _RATES)
    else:
        row.update(root=None, members=[], instance_key=None, metrics=dict.fromkeys(_COUNTS + _RATES))
    row["metrics"]["gpu_memory_bytes"] = None
    return row


def _codes(values, known, limit):
    _require(isinstance(values, list) and len(values) <= limit)
    return [code for code in known if code in values]


def _local_observation(data, labelled):
    """One local session row (session_monitor.local_row): its key, source, evidence, reasons and
    measurements. Labels only in a file recorded with --session-labels."""
    _require(isinstance(data, dict) and data.get("control_mode") == "observe_only")
    key = data.get("session_key")
    _require(isinstance(key, str) and len(key) <= 160)
    match = _LOCAL_KEY.fullmatch(key)
    agent, status = data.get("agent"), data.get("mapping_status")
    source, evidence = data.get("source"), data.get("evidence")
    _require(match and agent in LOCAL_AGENTS)
    prefix = key.partition(":")[0]
    if prefix == "tree":
        # Ambiguous (the agent's evidence, several sessions or a conflict) or the tree alone.
        _require(match[2] == agent and (
            (status, source, evidence) == ("ambiguous", "agent_file", _LOCAL_EVIDENCE.get(agent))
            or (status, source, evidence) == ("unmapped", "process_tree", "process_tree")))
    else:
        _require(agent == prefix and (status, source, evidence) == ("verified", "agent_file", _LOCAL_EVIDENCE[agent]))
    root = data.get("root")
    _require(isinstance(root, dict))
    pid, start = root.get("pid"), root.get("start_ticks")
    _require(type(pid) is int and 0 < pid <= _PID_MAX and _uint(start) and start > 0)
    terminal = data.get("terminal")
    _require(terminal is None or (isinstance(terminal, str) and _TERMINAL.fullmatch(terminal)))
    age = data.get("age_seconds")
    _require(age is None or (type(age) in (int, float) and 0 <= age < 2**64))
    nested = data.get("nested_agents")
    _require(_uint(nested) is not None and nested <= 1024)
    reasons = _codes(data.get("reasons"), LOCAL_REASONS, 32)
    count = data.get("sessions_count")
    _require(count is None or (_uint(count) is not None and 2 <= count < 2**31 and "multiple_sessions" in reasons))
    measured = data.get("measured")
    _require(type(measured) is bool)
    metrics = _numbers(data.get("metrics"), _LOCAL_COUNTS, _LOCAL_RATES)
    begin, end, seconds = (metrics[k] for k in ("interval_start_monotonic_ns", "interval_end_monotonic_ns",
                                                "interval_seconds"))
    _require(end and (seconds is None if begin is None else
                      0 < begin < end and seconds is not None and math.isclose((end - begin) / 1e9, seconds)))
    missing = data.get("missing")
    if measured:
        _require(metrics["process_count"] and isinstance(missing, dict))
        missing = _numbers(missing, _LOCAL_MISSING)
        _require(None not in missing.values())
    else:
        _require(missing is None and all(metrics[k] is None for k in _LOCAL_MEASURES))
    instance = _identifier(data.get("instance_key"), _DIGEST)
    _require(instance)
    row = {"session_key": key, "instance_key": instance, "agent": agent,
           "source": source, "evidence": evidence, "mapping_status": status, "control_mode": "observe_only",
           "root": {"pid": pid, "start_ticks": start}, "terminal": terminal, "age_seconds": age,
           "nested_agents": nested, "sessions_count": count, "reasons": reasons, "measured": measured,
           "metrics": metrics, "missing": missing}
    if "labels" in data:
        # Only in the labelled file. Claude's session name only on a verified Claude row.
        labels = data["labels"]
        _require(labelled and isinstance(labels, dict) and labels and set(labels) <= set(LABELS)
                 and all(isinstance(value, str) and sanitise_label(value) == value for value in labels.values())
                 and ("name" not in labels or (status, agent) == ("verified", "claude")))
        row["labels"] = {kind: labels[kind] for kind in LABELS if kind in labels}
    return row


def _discovery(data, labelled):
    """session_discovery without its sentences: the state of each source, the root counts and the
    observation's codes, and the census interval of the local rows."""
    _require(isinstance(data, dict) and data.get("status") in ("waiting", "ok", "partial", "unavailable"))
    sources = data.get("sources")
    _require(isinstance(sources, dict) and set(sources) == set(_SOURCE_NAMES))
    states = {}
    for name in _SOURCE_NAMES:
        item = sources[name]
        _require(isinstance(item, dict) and type(item.get("enabled")) is bool
                 and item.get("state") in _SOURCE_STATES and _uint(item.get("rows")) is not None)
        states[name] = {"enabled": item["enabled"], "state": item["state"], "rows": item["rows"]}
    roots = data.get("roots")
    if roots is not None:
        _require(isinstance(roots, dict) and set(roots) == set(_ROOT_COUNTS))
        roots = _numbers(roots, _ROOT_COUNTS)
        _require(None not in roots.values())
    labels = data.get("labels")
    _require(isinstance(labels, list) and (labelled or not labels))
    clocks = _numbers(data, ("census_monotonic_ns", "interval_start_monotonic_ns"))
    _require(_uint(data.get("rows")) is not None)
    return {"status": data["status"], "sources": states, "rows": data["rows"], "roots": roots,
            "labels": _codes(labels, LABELS, 2), "reasons": _codes(data.get("reasons"), _DISCOVERY_REASONS, 16),
            **clocks}


def _snapshot(snapshot, *, replay=False, labelled=False):
    """Copy typed protocol fields only. No free-form diagnostics or raw metadata."""
    _require(isinstance(snapshot, dict) and snapshot.get("schema") == _SCHEMA)
    timestamp = _time(snapshot.get("timestamp_utc"))
    stamp = _uint(snapshot.get("monotonic_ns"))
    rows = snapshot.get("sessions")
    _require(timestamp and stamp is not None and isinstance(rows, list) and len(rows) <= 64)
    coverage = snapshot.get("coverage", {})
    flags = _flags(coverage, _FLAGS)
    flags.update(_numbers(coverage, ("logical_cpus", "clock_ticks_per_second")))
    warnings = snapshot.get("warnings", [])
    _require(isinstance(warnings, list))
    count = _uint(snapshot.get("warning_count")) if replay else len(warnings)
    _require(count is not None)
    sessions = [_observation(row) for row in rows]
    _require(sum(len(row["members"]) for row in sessions) <= 1024)
    result = {"schema": _SCHEMA, "timestamp_utc": timestamp.isoformat(), "monotonic_ns": stamp,
              "boot_id": _identifier(snapshot.get("boot_id")), "coverage": flags,
              "warning_count": count, "sessions": sessions}
    local, discovery = snapshot.get("local_sessions"), snapshot.get("session_discovery")
    if local is not None or discovery is not None:
        _require(isinstance(local, list) and len(local) <= 64)
        result["session_discovery"] = _discovery(discovery, labelled)
        result["local_sessions"] = [_local_observation(row, labelled) for row in local]
        _require(len({row["session_key"] for row in result["local_sessions"]}) == len(local))
    return result


def _private(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("session state must be private to the current user")
    return info


@contextmanager
def _folder(state_dir, *, create=False):
    """Traverse the fixed path through private directories without following links."""
    root = Path(state_dir).absolute()
    if len(root.parts) < 2 or ".." in root.parts:
        raise ValueError("unsafe state path")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    directory = os.open("/", flags)
    try:
        for index, component in enumerate((*root.parts[1:], _FOLDER), start=1):
            if create:
                try:
                    os.mkdir(component, 0o700, dir_fd=directory)
                    os.fsync(directory)
                except FileExistsError:
                    pass
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            if index >= len(root.parts) - 1:
                _private(directory)
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _log(state_dir, *, write=False, name=_LOG):
    """Lock only the observation file. Recheck its path after a possible wait."""
    with _folder(state_dir, create=write) as directory:
        mode = os.O_CREAT | os.O_APPEND | os.O_RDWR if write else os.O_RDONLY
        fd = os.open(name, mode | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        try:
            info = _private(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("expected a private observation file with one link")
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            with _folder(state_dir) as current:
                target = os.stat(name, dir_fd=current, follow_symlinks=False)
                if _private(fd).st_nlink != 1 or not os.path.samestat(info, target):
                    raise ValueError("observation file replaced")
            if write:
                os.fsync(directory)
            yield fd
        finally:
            os.close(fd)


def append_observation(state_dir: Path, snapshot: dict, *, labels: bool = False) -> Path:
    """Publish one allowlisted snapshot, signalling every refusal to the caller.

    labels: the observation was taken with --session-labels. It then goes to the labelled file,
    whose first line says that it contains labels; otherwise a row with labels is refused."""
    data = json.dumps(_snapshot(snapshot, labelled=labels), separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise ValueError("observation snapshot exceeds the per-snapshot limit")
    name = _LABELLED_LOG if labels else _LOG
    with _log(state_dir, write=True, name=name) as fd:
        size = os.fstat(fd).st_size
        if labels and not size:
            data = _LABEL_HEADER + data
        elif labels and os.pread(fd, len(_LABEL_HEADER), 0) != _LABEL_HEADER:
            raise ValueError("unsupported labelled session observation log")
        tail = os.pread(fd, len(_FULL), max(0, size - len(_FULL)))
        if size and not tail.endswith(b"\n"):
            raise ValueError("interrupted observation log, preserve it before resuming")
        full = size + len(data) + len(_FULL) > MAX_LOG_BYTES
        if tail == _FULL or size + len(_FULL) > MAX_LOG_BYTES:
            raise ValueError("session observation log full")
        if full:
            data = _FULL
        try:
            if os.write(fd, data) != len(data):
                raise OSError("short session observation write")
            os.fsync(fd)
        except OSError:
            os.ftruncate(fd, size)
            raise
    if full:
        raise ValueError("session observation log full, snapshot not recorded")
    return Path(state_dir).absolute() / _FOLDER / name


def _dict(value):
    return value if isinstance(value, dict) else {}


def _present(values, operation):
    known = [value for value in values if value is not None]
    return operation(known) if known else None


def _span(receipt):
    start, end = (_time(receipt.get(key)) for key in ("started_at", "finished_at"))
    if start and end and start <= end:
        return start, end
    return None


def _elapsed(spans):
    """Union in UTC. A charge for each job is distinct from calendar coverage."""
    end = None
    total = 0
    for start, finish in sorted(span for span in spans if span):
        if end is None or finish > end:
            total += (finish - (max(start, end) if end else start)).total_seconds()
            end = finish
    return total if end else None


_PEAKS = ("memory_peak_bytes_kernel", "memory_bytes_sampled", "swap_bytes_sampled", "tasks_sampled")
_IDENTITY = ("unit", "invocation_id", "cgroup_path", "cgroup_inode")
_KERNEL_LIMITS = {"cpu_percent": "cpu.max", "memory_max_bytes": "memory.max",
                  "memory_swap_max_bytes": "memory.swap.max", "tasks_max": "pids.max"}


def _limit_conflict(request, effective, final):
    """The launcher copies the independent gate readback into the receipt."""
    if any(item is not None and not isinstance(item, dict) for item in (effective, final)):
        return True
    if effective is not None and final is not None:
        # Preserve type differences such as true versus 1, including nested fields.
        if json.dumps(effective, sort_keys=True) != json.dumps(final, sort_keys=True):
            return True
    observed = effective or final or {}
    for aggregate in (False, True):
        declared = _dict(request.get("aggregate")) if aggregate else request
        actual = observed.get("aggregate", {}) if aggregate else observed
        if not isinstance(actual, dict) or not isinstance(actual.get("cgroup_files", {}), dict):
            return True
        files = actual.get("cgroup_files", {})
        for name, filename in _KERNEL_LIMITS.items():
            value = actual.get(name, declared.get(name))
            if value is None and name not in actual:
                continue
            if _uint(value) is None or (name in declared and _uint(declared[name]) != value):
                return True
            expected = f"{value * 1000} 100000" if name == "cpu_percent" else str(value)
            if filename in files and files[filename] != expected:
                return True
    for field in ("wall_seconds", "nice"):
        if field in observed and (_uint(observed[field]) is None
                                  or (field in request and _uint(request[field]) != observed[field])):
            return True
    return False


def _job(row):
    receipt, start = _dict(row.get("receipt")), _dict(row.get("unit_started"))
    limits = _dict(row.get("requested_limits"))
    issues = list(row["record_issues"])
    registration = None
    if "session" in row:
        try:
            registration = session_identity.validate(row["session"])
        except ValueError:
            issues.append("invalid_registration")
    key = "declared:" + registration["session_id"] if registration else None
    boot = _dict(row.get("host")).get("boot_id")
    identity = {k: start.get(k) for k in _IDENTITY}
    verified = (isinstance(boot, str) and _IDENTIFIER.fullmatch(boot)
                and all(isinstance(identity[k], str) and identity[k] for k in _IDENTITY[:-1])
                and _IDENTIFIER.fullmatch(identity["invocation_id"])
                and len(identity["unit"]) <= 255 and "/" not in identity["unit"]
                and identity["unit"].endswith(".service") and len(identity["cgroup_path"]) <= 4096
                and identity["cgroup_path"].startswith("/")
                and identity["cgroup_path"].endswith("/" + identity["unit"])
                and not set(identity["cgroup_path"][1:].split("/")).intersection(("", ".", ".."))
                and _uint(identity["cgroup_inode"])
                and all(identity[k] == receipt.get(k) for k in _IDENTITY))
    effective = start.get("effective_limits")
    final = receipt.get("verified_limits")
    conflict = bool(receipt and _limit_conflict(limits, effective, final))
    if conflict:
        issues.append("conflicting_limits")
    elif receipt and bool(effective) != bool(final):
        issues.append("incomplete_limit_evidence")
    consistent = row["record_consistent"] and not conflict
    reason = None
    if conflict:
        reason = "conflicting_limits"
    elif not consistent:
        reason = "inconsistent_record"
    elif not receipt:
        reason = "no_receipt"
    elif not verified:
        reason = "unverified_invocation"
    span = _span(receipt)
    usec = _uint(_dict(receipt.get("last_cpu_stat")).get("usage_usec"))
    peaks = _dict(receipt.get("peak_usage"))
    if receipt.get("last_sample_available") is False or (
            receipt.get("last_cpu_stat_at") and receipt["last_cpu_stat_at"] != receipt.get("last_sample_at")):
        issues.append("last_cpu_read_may_be_early")
    return {
        "job_id": row["job_id"], "parent_id": row.get("parent_id"), "session_key": key,
        "registration": registration, "profile": row.get("profile"), "lifecycle": row["lifecycle"],
        "record_consistent": consistent, "record_issues": issues,
        "outcome": row.get("outcome") if receipt and not reason else (
            "launch_failed" if row.get("outcome") == "launch_failed" and consistent else None),
        "identity": {"boot_id": boot, **identity} if verified else None,
        "excluded_reason": reason, "verified_limits_recorded": bool(effective and final and not reason),
        "requested_wall_limit_seconds": _uint(limits.get("wall_seconds")),
        "started_at": span[0].isoformat() if span else None,
        "finished_at": span[1].isoformat() if span else None,
        "wall_seconds": (span[1] - span[0]).total_seconds() if span and not reason else None,
        "cpu_seconds": usec / 1_000_000 if usec is not None and not reason else None,
        "peaks": {k: _uint(peaks.get(k)) if not reason else None for k in _PEAKS},
    }


def _contradiction(job, reason):
    job.update(excluded_reason=reason, outcome=None, record_consistent=False,
               verified_limits_recorded=False, cpu_seconds=None, wall_seconds=None,
               peaks=dict.fromkeys(_PEAKS))
    if reason not in job["record_issues"]:
        job["record_issues"].append(reason)


def _check_scope(owners):
    """Different invocations cannot occupy the same service at the same time."""
    if len(owners) < 2:
        return
    spans = [(_span(copies[0]), copies) for copies in owners]
    if any(span is None for span, _ in spans):
        for copies in owners:
            for job in copies:
                _contradiction(job, "uncertain_scope_reuse")
        return
    latest = None
    for (start, end), copies in sorted(spans, key=lambda item: item[0]):
        if latest and start < latest[0]:
            for job in (*latest[1], *copies):
                _contradiction(job, "conflicting_cgroup_scope")
        if not latest or end > latest[0]:
            latest = end, copies


def _deduplicate(jobs, evidence):
    """Resolve collisions before filtering, including conflicts across registrations."""
    def claim(job):
        row = evidence[job["job_id"]]
        receipt = {k: v for k, v in row["receipt"].items() if k not in ("job_id", "evidence_files")}
        return job["registration"], job["parent_id"], job["profile"], row["unit_started"], receipt

    invocations = defaultdict(list)
    for job in jobs:
        identity = job["identity"]
        if identity:
            invocations[identity["boot_id"], identity["invocation_id"]].append(job)
    units = defaultdict(list)
    for copies in invocations.values():
        first = copies[0]
        original = claim(first)
        if any(claim(other) != original for other in copies[1:]):
            for job in copies:
                _contradiction(job, "conflicting_invocation")
            continue
        for job in copies[1:]:
            job["excluded_reason"] = "duplicate_invocation"
        identity = first["identity"]
        units[identity["boot_id"], identity["unit"]].append(copies)
    for owners in units.values():
        _check_scope(owners)
    scopes = defaultdict(list)
    for job in jobs:
        if job["excluded_reason"] is None:
            identity = job["identity"]
            scopes[identity["boot_id"], identity["cgroup_path"]].append(job)
    for (boot, path), group in scopes.items():
        # A logical parent label does not establish containment. Only kernel paths do.
        parent = path.rpartition("/")[0]
        while parent:
            for outer in scopes.get((boot, parent), ()):
                for job in group:
                    a, b = _span(outer), _span(job)
                    if not a or not b or (a[0] < b[1] and b[0] < a[1]):
                        job["excluded_reason"] = "included_in_parent_cgroup"
            parent = parent.rpartition("/")[0]


def _declared(key, jobs):
    included = [job for job in jobs if not job["excluded_reason"]]
    fields = defaultdict(set)
    for job in jobs:
        for name, value in job["registration"].items():
            if name not in ("schema", "identity_source", "session_id"):
                fields[name].add(value)
    return {
        "session_key": key, "identity_source": "user_declared", "scope": "job_cgroups",
        "attempts": len(jobs), "jobs": jobs,
        "declarations": {field: sorted(values) for field, values in fields.items()},
        "varying_fields": sorted(name for name, values in fields.items() if len(values) > 1),
        "cpu_seconds": _present((j["cpu_seconds"] for j in included), sum),
        "summed_wall_seconds": _present((j["wall_seconds"] for j in included), sum),
        "elapsed_union_seconds": _elapsed(_span(j) for j in included),
        "max_job_peaks": {k: _present((j["peaks"][k] for j in included), max) for k in _PEAKS},
        "planning_budget_seconds": None, "remaining_budget_seconds": None,
        "coverage": {
            "counted_invocations": len(included),
            "excluded": dict(Counter(j["excluded_reason"] for j in jobs if j["excluded_reason"])),
            "jobs_with_cpu": sum(j["cpu_seconds"] is not None for j in included),
            "jobs_with_wall": sum(j["wall_seconds"] is not None for j in included),
            "jobs_with_kernel_peak": sum(j["peaks"]["memory_peak_bytes_kernel"] is not None for j in included),
            "jobs_with_issues": sum(bool(j["record_issues"]) for j in jobs),
        },
    }


def _unique_object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _read_log(state_dir, session_key):
    """Both observation files: (groups, coverage of observations.jsonl, coverage of the labelled
    file). A labelled file without its header is not read (unsupported)."""
    groups = defaultdict(list)
    coverage = _read_file(state_dir, session_key, groups, _LOG)
    labelled = _read_file(state_dir, session_key, groups, _LABELLED_LOG)
    return groups, coverage, labelled


def _read_file(state_dir, session_key, groups, name):
    labelled = name == _LABELLED_LOG
    coverage = dict(present=False, log_full=False, malformed_lines=0, snapshots=0,
                    truncated_snapshots=0, partial_snapshots=0, warnings=0)
    if labelled:
        coverage["unsupported"] = False
    try:
        with _log(state_dir, name=name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            coverage["present"] = True
            raw = stream.read(MAX_LOG_BYTES + 1)
    except FileNotFoundError:
        return coverage
    if len(raw) > MAX_LOG_BYTES:
        raise ValueError("oversized session observation log")
    if labelled and raw:
        if not raw.startswith(_LABEL_HEADER):
            coverage["unsupported"] = True
            return coverage
        raw = raw[len(_LABEL_HEADER):]
    for line in io.BytesIO(raw):
        if line == _FULL:
            coverage["log_full"] = True
            continue
        try:
            _require(not coverage["log_full"] and len(line) <= MAX_SNAPSHOT_BYTES and line.endswith(b"\n"))
            obj = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
            snapshot = _snapshot(obj, replay=True, labelled=labelled)
        except (ValueError, TypeError, RecursionError):
            coverage["malformed_lines"] += 1
            continue
        coverage["snapshots"] += 1
        coverage["warnings"] += snapshot["warning_count"]
        for flag in ("truncated", "partial"):
            coverage[flag + "_snapshots"] += snapshot["coverage"].get(flag, False)
        rows = snapshot.pop("sessions")
        local = snapshot.pop("local_sessions", [])
        # Top-level truncation also aggregates member caps from unrelated trees.
        snapshot["row_truncation"] = any(row["coverage"].get("truncated") for row in rows)
        for row in (*rows, *local):
            if session_key is None or session_key == row["session_key"]:
                groups[row["session_key"]].append((snapshot, row))
    return coverage


def _mapping_failure(snapshot, row):
    """Check each endpoint independently, including the observation-wide discovery verdict."""
    coverage = snapshot["coverage"]
    if coverage.get("metadata_complete") is not True:
        return "metadata_incomplete"
    if coverage.get("census_complete") is not True:
        return "census_incomplete"
    if "truncated" not in coverage or (coverage["truncated"] and not snapshot["row_truncation"]):
        return "snapshot_truncated"
    if row["coverage"].get("truncated") is not False:
        return "unverified_tree_coverage"
    if not snapshot["boot_id"]:
        return "boot_unavailable"
    if row["agent"] not in ("codex", "claude", "gemini", "opencode", "agy"):
        return "unsupported_agent"
    if row["coverage"].get("inclusive") is not True:
        return "unknown_scope"
    root = row["root"]
    if (root["uid"] != os.geteuid() or not root["pid_namespace"]
            or not root["start_ticks"] or not root["cgroup_id"]):
        return "unverified_root"
    return next((r for r in row["coverage"]["reasons"] if r in _MAPPING_FAILURES), None)


def _members(row):
    """Return an endpoint only when every member has an unambiguous identity."""
    flags = row["coverage"]
    if (flags.get("truncated") is not False
            or {"member_limit", "member_changed", "pid_namespace_mismatch"}.intersection(flags["reasons"])):
        return None
    values = {}
    for m in row["members"]:
        if not m["start_ticks"] or not m["cgroup_id"]:
            return None
        values[m["pid"], m["start_ticks"], m["cgroup_id"]] = m
    root = row["root"]
    if ((root["pid"], root["start_ticks"], root["cgroup_id"]) not in values
            or len({m["pid"] for m in row["members"]}) != len(row["members"])
            or len(values) != row["metrics"]["process_count"]):
        return None
    return values


def _measured(before, after, start, end, seconds):
    """Recheck both retained endpoints rather than accepting a repeated lifetime counter."""
    if not before or not after or not 0 < start < end:
        return False
    old_hz, old = before
    hz, new = after
    if not hz or hz != old_hz or not old or not new or old.keys() != new.keys():
        return False
    changes = [new[k] - old[k] for k in old]
    return min(changes) >= 0 and math.isclose(sum(changes) / hz, seconds, rel_tol=1e-12)


def _observed(key, samples):
    counts = Counter()
    reasons, statuses, agents = Counter(), Counter(), set()
    endpoints, intervals = {}, defaultdict(set)
    by_boot = defaultdict(list)
    identities = set()
    rss, processes, threads = [], [], []
    for snapshot, row in samples:
        boot, stamp = snapshot["boot_id"], snapshot["monotonic_ns"]
        flags, metrics = row["coverage"], row["metrics"]
        statuses[row["mapping_status"]] += 1
        reasons.update(flags["reasons"])
        if row["agent"]:
            agents.add(row["agent"])
        for flag in _ROW_FLAGS:
            counts[flag] += flags.get(flag, False)
        if boot:
            by_boot[boot].append(stamp)
        if row["mapping_status"] != "verified":
            continue
        failure = _mapping_failure(snapshot, row)
        if failure:
            if failure not in flags["reasons"]:
                reasons[failure] += 1
            counts["invalid"] += metrics["cpu_delta_seconds"] is not None
            continue
        identity = (boot, row["instance_key"], tuple(row["root"].items()), tuple(row[k] for k in _BINDING))
        identities.add(identity)
        counts["verified"] += 1
        members = _members(row)
        ticks = None
        if members:
            processes.append(len(members))
            for key_name, field, series in (("rss_bytes_sampled_sum", "rss_bytes", rss),
                                            ("threads_count", "threads_count", threads)):
                values = [m[field] for m in members.values()]
                if metrics[key_name] is not None:
                    if None not in values and sum(values) == metrics[key_name]:
                        series.append(metrics[key_name])
                    else:
                        reasons["invalid_" + key_name] += 1
            if all(m["cpu_ticks"] is not None for m in members.values()):
                ticks = {k: m["cpu_ticks"] for k, m in members.items()}
        elif metrics["process_count"] is not None:
            reasons["unverified_members"] += 1
        start, end = (metrics[k] for k in ("interval_start_monotonic_ns", "interval_end_monotonic_ns"))
        point = (snapshot["coverage"]["clock_ticks_per_second"], ticks) if end == stamp else None
        if endpoints.setdefault((identity, stamp), point) != point:
            endpoints[identity, stamp] = None
            reasons["conflicting_endpoint"] += 1
        delta, duration = metrics["cpu_delta_seconds"], metrics["interval_seconds"]
        if delta is None:
            counts["missing_cpu"] += 1
        elif (start is None or end != stamp or duration is None or flags.get("cpu_reset")
              or flags.get("membership_changed") or not math.isclose((end - start) / 1e9, duration)):
            counts["invalid"] += 1
        else:
            values = intervals[identity, start, end]
            counts["duplicate"] += delta in values
            values.add(delta)

    candidates = defaultdict(list)
    for (identity, start, end), values in intervals.items():
        if len(values) != 1:
            counts["conflicting"] += 1
            continue
        delta = next(iter(values))
        if not _measured(endpoints.get((identity, start)), endpoints.get((identity, end)), start, end, delta):
            counts["invalid"] += 1
            reasons["unverified_interval"] += 1
            continue
        candidates[identity[0]].append((start, end, delta))

    # Stable order across concurrent writers. Never prorate a counter over a clipped interval.
    measured, covered_ns, gap_ns = [], 0, 0
    for boot, times in by_boot.items():
        cursor = min(times)
        for start, end, delta in sorted(candidates[boot]):
            if start < cursor:
                counts["overlapping"] += 1
                continue
            counts["gaps"] += start > cursor
            gap_ns += start - cursor
            covered_ns += end - start
            measured.append(delta)
            cursor = end
        counts["gaps"] += max(times) > cursor
        gap_ns += max(times) - cursor
    scope = {"orca": "orca_session", "terminal": "terminal", "unmapped": "snapshot_placeholder"}
    digests = sorted({identity[1] for identity in identities})
    if len(identities) > len(digests):
        reasons["instance_key_conflict"] += 1
    return {
        "session_key": key, "control_mode": "observe_only", "agents": sorted(agents),
        "identity_scope": scope[key.partition(":")[0]], "sources": ["orca"],
        "first_sample_utc": min(snapshot["timestamp_utc"] for snapshot, _ in samples),
        "last_sample_utc": max(snapshot["timestamp_utc"] for snapshot, _ in samples),
        "instance_keys": digests,
        "cpu_seconds": math.fsum(measured) if measured else None,
        "covered_interval_seconds": covered_ns / 1e9 if measured else None,
        "max_sampled_rss_bytes": _present(rss, max),
        "max_sampled_processes": _present(processes, max),
        "max_sampled_threads": _present(threads, max), "gpu_memory_bytes": None,
        "coverage": {
            "samples": len(samples), "verified_samples": counts["verified"],
            "samples_without_cpu": len(samples) - counts["verified"] + counts["missing_cpu"],
            "mapping_statuses": dict(statuses), "reasons": dict(reasons),
            "instances": len(identities), "identity_changed": len(identities) > 1,
            "partial_samples": counts["partial"], "truncated_samples": counts["truncated"],
            "inclusive_scope": bool(counts["inclusive"]), "overlap": bool(counts["overlap"]),
            "cpu_resets": counts["cpu_reset"], "membership_changes": counts["membership_changed"],
            "measured_intervals": len(measured), "duplicate_intervals": counts["duplicate"],
            "conflicting_intervals": counts["conflicting"], "invalid_intervals": counts["invalid"],
            "overlapping_intervals": counts["overlapping"], "gaps": counts["gaps"],
            "gap_seconds": gap_ns / 1e9 if gap_ns or covered_ns else None,
        },
    }


_LOCAL_SCOPES = {"claude": "claude_session", "codex": "codex_thread", "tree": "process_tree"}
_SHOWN = 8  # distinct root processes, terminals and label values listed per session


def _observed_local(key, samples):
    """The history of one local session key.

    CPU seconds: each recorded row carries its tree's CPU rate, a sum of the census's per-process
    rates over the interval between two census observations. An interval counts when the same
    instance (boot and instance key) was recorded at both of its ends and the tree was measured
    at its end; it adds rate times interval. A process that started or ended inside an interval
    has no rate for it, so the total is a lower bound. Intervals are taken in order within a boot;
    one that overlaps an accepted one (a second recorder) is skipped, never prorated.
    """
    counts = Counter()
    statuses, reasons = Counter(), Counter()
    agents, sources, evidence, terminals, instances = set(), set(), set(), set(), set()
    roots = set()
    endpoints, intervals, pending = defaultdict(set), defaultdict(set), set()
    by_boot = defaultdict(list)
    rss, processes, threads = [], [], []
    labels = defaultdict(set)
    for snapshot, row in samples:
        boot, metrics = snapshot["boot_id"], row["metrics"]
        end = metrics["interval_end_monotonic_ns"]
        for kind, value in row.get("labels", {}).items():
            labels[kind].add(value)
        statuses[row["mapping_status"]] += 1
        reasons.update(row["reasons"])
        agents.add(row["agent"])
        sources.add(row["source"])
        evidence.add(row["evidence"])
        roots.add((row["root"]["pid"], row["root"]["start_ticks"]))
        if row["terminal"]:
            terminals.add(row["terminal"])
        instance = (boot, row["instance_key"])
        instances.add(instance)
        counts["verified"] += row["mapping_status"] == "verified"
        if boot:
            by_boot[boot].append(end)
            endpoints[instance].add(end)
        if row["measured"]:
            counts["measured"] += 1
            for field, series in (("rss_bytes_sampled_sum", rss), ("process_count", processes),
                                  ("threads_count", threads)):
                if metrics[field] is not None:
                    series.append(metrics[field])
        start, rate = metrics["interval_start_monotonic_ns"], metrics["cpu_percent_one_core"]
        if not boot or not row["measured"] or rate is None or start is None:
            counts["missing_cpu"] += 1
            continue
        interval = (boot, row["instance_key"], start, end)
        delta = rate / 100 * (end - start) / 1e9
        counts["duplicate"] += delta in intervals[interval]
        intervals[interval].add(delta)
        if row["missing"]["cpu_percent_one_core"]:
            pending.add(interval)

    candidates = defaultdict(list)
    for interval, values in intervals.items():
        boot, instance, start, end = interval
        if len(values) != 1:
            counts["conflicting"] += 1
        elif start not in endpoints[boot, instance]:
            counts["unpaired"] += 1  # the instance was not recorded at the interval's start
        else:
            candidates[boot].append((start, end, next(iter(values)), interval in pending))
    measured, covered_ns, gap_ns = [], 0, 0
    for boot, times in by_boot.items():
        cursor = min(times)
        for start, end, delta, lower in sorted(candidates[boot]):
            if start < cursor:
                counts["overlapping"] += 1
                continue
            counts["gaps"] += start > cursor
            gap_ns += start - cursor
            covered_ns += end - start
            measured.append(delta)
            counts["pending"] += lower
            cursor = end
        counts["gaps"] += max(times) > cursor
        gap_ns += max(times) - cursor
    group = {
        "session_key": key, "control_mode": "observe_only", "agents": sorted(agents),
        "identity_scope": _LOCAL_SCOPES[key.partition(":")[0]],
        "sources": sorted(sources), "evidence": sorted(evidence),
        "first_sample_utc": min(snapshot["timestamp_utc"] for snapshot, _ in samples),
        "last_sample_utc": max(snapshot["timestamp_utc"] for snapshot, _ in samples),
        "instance_keys": sorted({instance for _, instance in instances}),
        "roots": [{"pid": pid, "start_ticks": start} for pid, start in sorted(roots)[:_SHOWN]],
        "terminals": sorted(terminals)[:_SHOWN],
        "cpu_seconds": math.fsum(measured) if measured else None, "cpu_seconds_lower_bound": True,
        "covered_interval_seconds": covered_ns / 1e9 if measured else None,
        "max_sampled_rss_bytes": _present(rss, max),
        "max_sampled_processes": _present(processes, max),
        "max_sampled_threads": _present(threads, max), "gpu_memory_bytes": None,
        "coverage": {
            "samples": len(samples), "verified_samples": counts["verified"],
            "measured_samples": counts["measured"], "samples_without_cpu": counts["missing_cpu"],
            "mapping_statuses": dict(statuses), "reasons": dict(reasons),
            "instances": len(instances), "identity_changed": len(instances) > 1, "root_processes": len(roots),
            "measured_intervals": len(measured), "intervals_with_unmeasured_members": counts["pending"],
            "unpaired_intervals": counts["unpaired"], "duplicate_intervals": counts["duplicate"],
            "conflicting_intervals": counts["conflicting"], "overlapping_intervals": counts["overlapping"],
            "gaps": counts["gaps"], "gap_seconds": gap_ns / 1e9 if gap_ns or covered_ns else None,
        },
    }
    if labels:
        # Recorded with --session-labels: the distinct values seen, at most _SHOWN of each kind.
        group["labels"] = {kind: sorted(labels[kind])[:_SHOWN] for kind in LABELS if labels[kind]}
    return group


def summarize(state_dir: Path, session_key: str | None = None) -> dict:
    """Group existing evidence. Session labels are exact filters and confer no control."""
    evidence = {row["job_id"]: row for row in records.list_runs(state_dir)}
    jobs = [_job(row) for row in evidence.values()]
    _deduplicate(jobs, evidence)
    groups = defaultdict(list)
    unassigned = []
    for job in jobs:
        key = job["session_key"]
        if key is None:
            unassigned.append(job)
        elif session_key is None or key == session_key:
            groups[key].append(job)
    observations, coverage, labelled = _read_log(state_dir, session_key)
    observed = []
    for key in sorted(observations):
        if key.startswith("unmapped:"):
            # A repeated list index has no identity across snapshots.
            observed.extend(_observed(key, [sample]) for sample in observations[key])
        elif key.partition(":")[0] in _LOCAL_SCOPES:
            observed.append(_observed_local(key, observations[key]))
        else:
            observed.append(_observed(key, observations[key]))
    return {
        "schema": "delta-resource/session-report-v1",
        # 0.9.0, additive: one sentence when the report contains labels, else null.
        "label_notice": REPORT_LABEL_NOTICE if any("labels" in group for group in observed) else None,
        "declared_sessions": [_declared(key, groups[key]) for key in sorted(groups)],
        "observed_sessions": observed,
        "unassigned_jobs": unassigned if session_key is None else [],
        "coverage": {"manifest_backed_jobs": len(jobs), "unassigned_jobs": len(unassigned),
                     "observation_log": coverage, "labelled_observation_log": labelled},
        "limitations": [
            "Declarations do not verify the agent, provider, model or effort.",
            "Cgroup CPU is the last known counter. Wall spans run from payload start to closeout.",
            "Process samples cover retained intervals only. Nested trees can overlap each other and jobs.",
            "Keep cgroup charges, process observations and independent memory peaks separate.",
            "No provider inference, billing, Windows or external service accounting. Job limits apply per attempt.",
            "Local session CPU adds census rates over recorded intervals and is a lower bound. "
            "A new session key is a new session; keys are never joined.",
        ],
    }


def _show(value):
    return str(value) if value is not None and str(value).isprintable() else "unknown"


def _rounded(value):
    # Local CPU seconds are rates times intervals: three decimals in text, full precision in JSON.
    return _show(None if value is None else round(value, 3))


def _mib(value):
    # MiB with one decimal, as in sessions status. The JSON output keeps bytes.
    return "unknown" if value is None else f"{value / 1024**2:.1f} MiB"


def _render_local(group):
    c = group["coverage"]
    roots = ", ".join(str(root["pid"]) for root in group["roots"])
    if c["root_processes"] > len(group["roots"]):
        roots += f" and {c['root_processes'] - len(group['roots'])} more"
    lines = [
        f"{group['session_key']}  {group['identity_scope']}  source {', '.join(group['sources'])} "
        f"({', '.join(group['evidence'])})  instances {c['instances']}  "
        f"{c['measured_samples']}/{c['samples']} measured samples  " + ", ".join(c["mapping_statuses"]),
        f"  Observed {group['first_sample_utc']} to {group['last_sample_utc']}  root PIDs {roots}"
        f"  terminals {', '.join(group['terminals']) or 'none'}  identity changed={c['identity_changed']}",
        f"  CPU seconds {_rounded(group['cpu_seconds'])} (lower bound)  measured intervals {c['measured_intervals']}"
        f"  covered seconds {_rounded(group['covered_interval_seconds'])}"
        f"  gaps {c['gaps']} ({_show(c['gap_seconds'])} seconds)",
        f"  Peak sampled RSS {_mib(group['max_sampled_rss_bytes'])}"
        f"  peak processes {_show(group['max_sampled_processes'])}"
        f"  peak threads {_show(group['max_sampled_threads'])}  GPU unknown",
        f"  Samples without CPU {c['samples_without_cpu']}  intervals with unmeasured members "
        f"{c['intervals_with_unmeasured_members']}",
        f"  Skipped {c['duplicate_intervals']} duplicate, {c['unpaired_intervals']} unpaired, "
        f"{c['conflicting_intervals']} conflicting, {c['overlapping_intervals']} overlapping intervals",
    ]
    if c["reasons"]:
        lines.append("  " + ", ".join(sorted(c["reasons"])))
    for kind, values in group.get("labels", {}).items():
        lines.append(f"  Label {kind}: " + "; ".join(values))
    return lines


def render_summary(summary: dict) -> str:
    """Render known subtotals with their denominators and the boundaries of coverage."""
    lines = [summary["label_notice"]] if summary.get("label_notice") else []
    lines.append("Declared sessions | controlled Linux jobs | identity supplied by user")
    for group in summary["declared_sessions"]:
        coverage = group["coverage"]
        lines.append(f"{group['session_key']}  attempts {group['attempts']}  "
                     f"distinct counted invocations {coverage['counted_invocations']}")
        lines.append(f"  CPU seconds {_show(group['cpu_seconds'])} (jobs with CPU {coverage['jobs_with_cpu']})"
                     f"  summed wall seconds {_show(group['summed_wall_seconds'])}"
                     f"  elapsed union seconds {_show(group['elapsed_union_seconds'])}"
                     f" (jobs with wall time {coverage['jobs_with_wall']})")
        lines.append(f"  Highest single-job kernel memory peak "
                     f"{_mib(group['max_job_peaks']['memory_peak_bytes_kernel'])}"
                     f" (jobs with peak {coverage['jobs_with_kernel_peak']})"
                     f"  planning budget and remainder unknown")
        if group["varying_fields"]:
            lines.append("  Declarations vary across attempts for " + ", ".join(group["varying_fields"]))
        for job in group["jobs"]:
            detail = " ".join(f"{k}={v}" for k, v in job["registration"].items()
                              if k not in ("schema", "identity_source", "session_id"))
            lines.append(f"  {job['job_id']}  {_show(job['outcome'])}  "
                         f"{job['excluded_reason'] or 'counted'}  {detail}".rstrip())
            lines.append(f"    Requested wall limit (seconds) {_show(job['requested_wall_limit_seconds'])}"
                         f"  verified limits recorded={job['verified_limits_recorded']}")
            if job["record_issues"]:
                lines.append("    " + ", ".join(job["record_issues"]))
    for job in summary["unassigned_jobs"]:
        lines.append(f"Unassigned job {job['job_id']}  {job['lifecycle']}  "
                     f"{', '.join(job['record_issues']) or 'no session declaration'}")
    lines.append("Observed sessions | read-only sampled processes | no stop authority")
    for group in summary["observed_sessions"]:
        c = group["coverage"]
        if group["identity_scope"] in _LOCAL_SCOPES.values():
            lines.extend(_render_local(group))
            continue
        lines.append(f"{group['session_key']}  {group['identity_scope']}  source orca  instances {c['instances']}  "
                     f"{c['verified_samples']}/{c['samples']} mapped samples  "
                     + ", ".join(c["mapping_statuses"]))
        lines.append(f"  Observed {group['first_sample_utc']} to {group['last_sample_utc']}"
                     f"  identity changed={c['identity_changed']}")
        lines.append(f"  CPU seconds {_show(group['cpu_seconds'])}  measured intervals {c['measured_intervals']}"
                     f"  covered seconds {_show(group['covered_interval_seconds'])}"
                     f"  gaps {c['gaps']} ({_show(c['gap_seconds'])} seconds)")
        lines.append(f"  Peak sampled RSS {_mib(group['max_sampled_rss_bytes'])}"
                     f"  peak processes {_show(group['max_sampled_processes'])}"
                     f"  peak threads {_show(group['max_sampled_threads'])}  GPU unknown")
        lines.append(f"  Partial samples {c['partial_samples']}  truncated {c['truncated_samples']}"
                     f"  without CPU {c['samples_without_cpu']}  CPU resets {c['cpu_resets']}"
                     f"  membership changes {c['membership_changes']}  overlap={c['overlap']}")
        lines.append(f"  Skipped {c['duplicate_intervals']} duplicate, "
                     f"{c['invalid_intervals']} invalid, {c['conflicting_intervals']} conflicting, "
                     f"{c['overlapping_intervals']} overlapping intervals")
        if c["reasons"]:
            lines.append("  " + ", ".join(sorted(c["reasons"])))
    if not any(summary[k] for k in ("declared_sessions", "observed_sessions", "unassigned_jobs")):
        lines.append("No matching history.")
    log = summary["coverage"]["observation_log"]
    lines.append(f"Observation log  present={log['present']}  snapshots {log['snapshots']}"
                 f"  partial {log['partial_snapshots']}  truncated {log['truncated_snapshots']}"
                 f"  malformed lines {log['malformed_lines']}  warnings {log['warnings']}  full={log['log_full']}")
    labelled = summary["coverage"].get("labelled_observation_log")
    if labelled and labelled["present"]:
        lines.append(f"Labelled observation log  snapshots {labelled['snapshots']}"
                     f"  partial {labelled['partial_snapshots']}  truncated {labelled['truncated_snapshots']}"
                     f"  malformed lines {labelled['malformed_lines']}  warnings {labelled['warnings']}"
                     f"  full={labelled['log_full']}  unsupported={labelled['unsupported']}")
    return "\n".join([*lines, *summary["limitations"]])
