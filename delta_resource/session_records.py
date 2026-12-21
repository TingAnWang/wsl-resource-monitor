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


MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 512 * 1024
_FOLDER = ".session-observations"  # Outside the run ID grammar.
_LOG = "observations.jsonl"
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


def _snapshot(snapshot, *, replay=False):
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
    return {"schema": _SCHEMA, "timestamp_utc": timestamp.isoformat(), "monotonic_ns": stamp,
            "boot_id": _identifier(snapshot.get("boot_id")), "coverage": flags,
            "warning_count": count, "sessions": sessions}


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
def _log(state_dir, *, write=False):
    """Lock only the observation file. Recheck its path after a possible wait."""
    with _folder(state_dir, create=write) as directory:
        mode = os.O_CREAT | os.O_APPEND | os.O_RDWR if write else os.O_RDONLY
        fd = os.open(_LOG, mode | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        try:
            info = _private(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("expected a private observation file with one link")
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            with _folder(state_dir) as current:
                target = os.stat(_LOG, dir_fd=current, follow_symlinks=False)
                if _private(fd).st_nlink != 1 or not os.path.samestat(info, target):
                    raise ValueError("observation file replaced")
            if write:
                os.fsync(directory)
            yield fd
        finally:
            os.close(fd)


def append_observation(state_dir: Path, snapshot: dict) -> Path:
    """Publish one allowlisted snapshot, signalling every refusal to the caller."""
    data = json.dumps(_snapshot(snapshot), separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise ValueError("observation snapshot exceeds the per-snapshot limit")
    with _log(state_dir, write=True) as fd:
        size = os.fstat(fd).st_size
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
    return Path(state_dir).absolute() / _FOLDER / _LOG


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
    groups = defaultdict(list)
    coverage = dict(present=False, log_full=False, malformed_lines=0, snapshots=0,
                    truncated_snapshots=0, partial_snapshots=0, warnings=0)
    try:
        with _log(state_dir) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            coverage["present"] = True
            raw = stream.read(MAX_LOG_BYTES + 1)
    except FileNotFoundError:
        return groups, coverage
    if len(raw) > MAX_LOG_BYTES:
        raise ValueError("oversized session observation log")
    for line in io.BytesIO(raw):
        if line == _FULL:
            coverage["log_full"] = True
            continue
        try:
            _require(not coverage["log_full"] and len(line) <= MAX_SNAPSHOT_BYTES and line.endswith(b"\n"))
            obj = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
            snapshot = _snapshot(obj, replay=True)
        except (ValueError, TypeError, RecursionError):
            coverage["malformed_lines"] += 1
            continue
        coverage["snapshots"] += 1
        coverage["warnings"] += snapshot["warning_count"]
        for flag in ("truncated", "partial"):
            coverage[flag + "_snapshots"] += snapshot["coverage"].get(flag, False)
        rows = snapshot.pop("sessions")
        # Top-level truncation also aggregates member caps from unrelated trees.
        snapshot["row_truncation"] = any(row["coverage"].get("truncated") for row in rows)
        for row in rows:
            if session_key is None or session_key == row["session_key"]:
                groups[row["session_key"]].append((snapshot, row))
    return groups, coverage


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
    if row["agent"] not in ("codex", "claude", "gemini", "opencode"):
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
        "identity_scope": scope[key.partition(":")[0]],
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
    observations, coverage = _read_log(state_dir, session_key)
    observed = []
    for key in sorted(observations):
        if key.startswith("unmapped:"):
            # A repeated list index has no identity across snapshots.
            observed.extend(_observed(key, [sample]) for sample in observations[key])
        else:
            observed.append(_observed(key, observations[key]))
    return {
        "schema": "delta-resource/session-report-v1",
        "declared_sessions": [_declared(key, groups[key]) for key in sorted(groups)],
        "observed_sessions": observed,
        "unassigned_jobs": unassigned if session_key is None else [],
        "coverage": {"manifest_backed_jobs": len(jobs), "unassigned_jobs": len(unassigned),
                     "observation_log": coverage},
        "limitations": [
            "Declarations do not verify the agent, provider, model or effort.",
            "Cgroup CPU is the last known counter. Wall spans run from payload start to closeout.",
            "Process samples cover retained intervals only. Nested trees can overlap each other and jobs.",
            "Keep cgroup charges, process observations and independent memory peaks separate.",
            "No provider inference, billing, Windows or external service accounting. Job limits apply per attempt.",
        ],
    }


def _show(value):
    return str(value) if value is not None and str(value).isprintable() else "unknown"


def render_summary(summary: dict) -> str:
    """Render known subtotals with their denominators and the boundaries of coverage."""
    lines = ["Declared sessions | controlled Linux jobs | identity supplied by user"]
    for group in summary["declared_sessions"]:
        coverage = group["coverage"]
        lines.append(f"{group['session_key']}  attempts {group['attempts']}  "
                     f"distinct counted invocations {coverage['counted_invocations']}")
        lines.append(f"  CPU seconds {_show(group['cpu_seconds'])} (jobs with CPU {coverage['jobs_with_cpu']})"
                     f"  summed wall seconds {_show(group['summed_wall_seconds'])}"
                     f"  elapsed union seconds {_show(group['elapsed_union_seconds'])}"
                     f" (jobs with wall time {coverage['jobs_with_wall']})")
        lines.append(f"  Highest single-job kernel memory peak (bytes) "
                     f"{_show(group['max_job_peaks']['memory_peak_bytes_kernel'])}"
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
        lines.append(f"{group['session_key']}  {group['identity_scope']}  instances {c['instances']}  "
                     f"{c['verified_samples']}/{c['samples']} mapped samples  "
                     + ", ".join(c["mapping_statuses"]))
        lines.append(f"  Observed {group['first_sample_utc']} to {group['last_sample_utc']}"
                     f"  identity changed={c['identity_changed']}")
        lines.append(f"  CPU seconds {_show(group['cpu_seconds'])}  measured intervals {c['measured_intervals']}"
                     f"  covered seconds {_show(group['covered_interval_seconds'])}"
                     f"  gaps {c['gaps']} ({_show(c['gap_seconds'])} seconds)")
        lines.append(f"  Peak sampled RSS (bytes) {_show(group['max_sampled_rss_bytes'])}"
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
    return "\n".join([*lines, *summary["limitations"]])
