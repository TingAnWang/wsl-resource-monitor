"""Local dashboard. HTTP readers see projections and a fixed, opt-in test plan."""

from collections import Counter, deque
from datetime import UTC, datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import io
import json
import math
import os
import re
import resource
import secrets
import select
import signal
import stat
import sys
import threading
import time

from . import agent_state, alerts, backend, cli, limit_tests, monitor, records
from . import session_identity, session_monitor, session_records
from .sampling import GpuProbe, Source
from . import session_cache
from . import session_sources as local_sources
from .gpu_stream import GpuStream

SCHEMA = "delta-resource/dashboard-v1"
MAX_JOBS = 64
MAX_EVENTS = 96
MAX_DEVICES = 16
MAX_PROCESSES = 512
_OPTIONAL_ORCA_MISSING = "Optional Orca CLI is unavailable."
_METRICS = (
    "cpu_percent_one_core", "cpu_percent_machine", "memory_bytes", "memory_peak_bytes",
    "swap_bytes", "tasks", "processes", "cpu_usage_seconds", "throttled_periods",
    "throttled_seconds", "oom_kills", "pids_limit_hits",
)
_OUTCOMES = ("succeeded", "failed", "stopped", "cancelled", "oom", "timeout", "launch_failed", "unknown")
_LIVE = ("running", "stopping")
_REASONS = {
    "cpu_baseline": "Waiting for a second CPU sample.",
    "membership_changed": "Process membership changed during the interval.",
    "member_changed": "A process changed during sampling.",
    "cpu_reset": "CPU counter reset.",
    "cpu_count_unavailable": "Logical CPU count unavailable or changed.",
    "instance_changed": "Session instance changed.",
    "partial_baseline": "Previous measurement was incomplete.",
    "missing_counters": "Some process counters are missing.",
    "nested_overlap": "Nested process trees overlap.",
    "member_limit": "Process list truncated.",
    "metadata_incomplete": "Incomplete Orca metadata.",
    "census_incomplete": "Incomplete process census.",
    "no_local_root": "No matching local process.",
    "identity_conflict": "Conflicting identities.",
    "unreadable_identity": "Process identity unreadable.",
    "terminal_inactive": "Terminal inactive.",
    "pid_namespace_mismatch": "Process namespace changed.",
    "metadata_stale": "Waiting for current Orca metadata.",
    # Local rows (0.9.0): the session identity under the source hierarchy.
    "no_session_identity": "No session identity; showing the process tree.",
    "agent_file_settling": "Waiting for the agent to register its session.",
    "agent_file_stale": "The agent's session record describes an earlier process.",
    "agent_file_unreadable": "The agent's session record could not be read safely.",
    "agent_file_unsupported": "The agent's session record has an unsupported format.",
    "multiple_sessions": "This process serves several sessions; their use cannot be separated.",
}
# The same codes on a local row can mean something narrower than on an Orca row.
_LOCAL_REASONS = {
    "partial_baseline": "Some processes have no CPU rate yet; CPU is a lower bound.",
    "pid_namespace_mismatch": "The agent's session record belongs to another PID namespace.",
    "identity_conflict": "Another agent process claims the same session.",
    "nested_overlap": "This process tree overlaps an Orca session's tree.",
    "member_changed": "A process link changed during sampling.",
}
_AGENTS = ("codex", "claude", "gemini", "opencode", "agy")
_LOCAL = ("agent_file", "process_tree")
# Rule 13 (sessions contract): Orca row reasons that are real failures of the monitor. The others
# (waiting for confirmation, an Orca session with no local process, an inactive or remote
# terminal, a process that changed during the scan, a first CPU interval, nesting) are expected.
_ORCA_FAILURES = frozenset((
    "metadata_incomplete", "identity_conflict", "multiple_roots", "unreadable_identity",
    "census_incomplete", "boot_unavailable", "member_limit", "missing_counters", "cpu_reset",
    "invalid_interval", "cpu_count_unavailable"))
# session_discovery.failure_codes: every row reason code a frame can carry (_REASONS) that this server
# counts as a failure, on Orca and local rows alike. A client shows a code it does not know as a
# failure exactly when it is listed.
_FAILURE_CODES = tuple(sorted((_ORCA_FAILURES | local_sources.FAILURES) & _REASONS.keys()))
# Census issue codes that are expected gaps: the published table stopping at its row cap while
# the totals cover every sampled process, a process that exited during the scan, and rows with
# gaps (each classified below). Any other issue is a failure.
_PROCESS_EXPECTED = frozenset(("row_limit", "process_changed", "partial_samples"))
# Per-process gaps that are expected: readings the kernel withholds from this user (the
# executable and namespace links and storage counters of a process it may not trace, the
# arguments of another user's process), a name that is not text, and rates missing because the
# process, this instance of it or one of its counters was seen for the first time.
_WITHHELD = frozenset(("exe_unavailable", "namespace_unavailable", "read_bytes_unavailable",
                       "write_bytes_unavailable", "comm_unavailable", "argv_unavailable"))
_FIRST_SIGHT = frozenset(("baseline", "instance_changed", "cpu_ticks_baseline_missing",
                          "read_bytes_baseline_missing", "write_bytes_baseline_missing"))
IDLE_SECONDS = 40.0  # default seconds between samples while nobody looks
WATCH_SECONDS = 10.0  # while idle, a changed agent record brings at most one sample in this time
_WAKE_SECONDS = 2.0  # the longest a viewer's request waits for the sample it caused


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _uint(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def _percent(value):
    return value if type(value) in (int, float) and 0 <= value < 2**64 else None


def _seconds(value):
    usec = _uint(value)
    return None if usec is None else usec / 1_000_000


def _label(value, fallback):
    # Only public job and device labels reach here. Avoid rendering paths,
    # command fragments or obvious credentials even in a manually edited store.
    if (not isinstance(value, str) or not 1 <= len(value) <= 128 or not value.isprintable()
            or not value.strip() or records._SECRET_TEXT.search(value)
            or re.search(r"[/\\<>]|(?:^|\s)--|\b(?:sk-|ghp_|github_pat_)\S+", value, re.I)):
        return fallback
    return value


def _gpu_devices(raw, warnings):
    rows = _mapping(raw).get("devices")
    if not isinstance(rows, list) or not rows:
        warnings.add("Shared GPU readings are unavailable.")
        return []
    if len(rows) > MAX_DEVICES:
        warnings.add(f"Showing at most {MAX_DEVICES} shared GPU devices.")

    # A second claim outside the display window still makes a key ambiguous.
    # Never identify a device by enumeration order, index, name or process ID.
    counts = Counter(monitor._gpu_uuid(_mapping(row).get("gpu_uuid")) for row in rows)
    devices = []
    for raw_device in rows:
        if len(devices) == MAX_DEVICES:
            break
        item = _mapping(raw_device)
        index = _uint(item.get("index"))
        uuid = monitor._gpu_uuid(item.get("gpu_uuid"))
        if index is None:
            warnings.add("GPU discovery omitted an invalid device row.")
            continue
        if uuid is not None and counts[uuid] != 1:
            warnings.add("GPU discovery omitted duplicate device identities.")
            continue
        name = _label(item.get("name"), None)
        if name and re.search(r"GPU-[a-f0-9-]{36}", name, re.I):
            name = None
        total = _uint(item.get("memory_total_bytes")) or None
        used = _uint(item.get("memory_used_bytes"))
        if used is not None and total is not None and used > total:
            used = None
        utilization = monitor._gpu_reading("utilization_percent", item.get("utilization_percent"))
        extra = {field: monitor._gpu_reading(field, item.get(field)) for field in monitor._EXTRA_FIELDS}
        # A generated display label cannot turn an index alone into an observation.
        if uuid is None and name is None and all(
                value is None for value in (total, used, utilization, *extra.values())):
            warnings.add("GPU discovery omitted an invalid device row.")
            continue
        if uuid is None:
            warnings.add("Unidentified GPUs have current readings only.")
        if None in (total, used, utilization):
            warnings.add("Some shared GPU readings are incomplete.")
        devices.append({
            "index": index, "name": name or f"GPU {index}",
            "device_key": hashlib.sha256(uuid.encode("ascii")).hexdigest() if uuid else None,
            "memory_total_bytes": total, "memory_used_bytes": used, "utilization_percent": utilization,
            **extra,
        })
    return devices


def _host(raw, warnings, *, gpu_devices=None):
    data = _mapping(raw)
    host = {key: _uint(data.get(key)) for key in (
        "logical_cpus", "memory_total_bytes", "memory_available_bytes", "swap_total_bytes", "swap_free_bytes")}
    host["logical_cpus"] = host["logical_cpus"] or None
    cpu = _percent(data.get("cpu_percent_all_cores"))
    host["cpu_percent_all_cores"] = cpu if cpu is not None and cpu <= 100 else None
    if None in host.values():
        warnings.add("Some host readings are unavailable.")
    if gpu_devices is None:
        gpu_devices = _gpu_devices(data.get("gpu"), warnings)
    host["gpu"] = {"devices": gpu_devices}
    return host


def _limits(raw=None):
    data = _mapping(raw)
    return {
        "cpu_percent_one_core": _percent(data.get("cpu_percent")),
        "memory_bytes": _uint(data.get("memory_max_bytes")),
        "swap_bytes": _uint(data.get("memory_swap_max_bytes")),
        "tasks": _uint(data.get("tasks_max")),
    }


def _counters(cpu, memory):
    cpu = _mapping(cpu)
    return {
        "cpu_usage_seconds": _seconds(cpu.get("usage_usec")),
        "throttled_periods": _uint(cpu.get("nr_throttled")),
        "throttled_seconds": _seconds(cpu.get("throttled_usec")),
        "oom_kills": _uint(_mapping(memory).get("oom_kill")),
        # The accepted sampler reads pids.current and pids.max, not pids.events.
        "pids_limit_hits": None,
    }


def _live(sample, cpus):
    rate = _percent(sample.get("cpu_percent_one_core"))
    metrics = dict.fromkeys(_METRICS)
    metrics.update(_counters(sample.get("cpu_stat"), sample.get("memory_events")))
    metrics.update(
        cpu_percent_one_core=rate,
        cpu_percent_machine=rate / cpus if rate is not None and cpus else None,
        memory_bytes=_uint(sample.get("memory_current_bytes")),
        memory_peak_bytes=_uint(sample.get("memory_peak_bytes")),
        swap_bytes=_uint(sample.get("swap_current_bytes")),
        tasks=_uint(sample.get("tasks_current")),
    )
    return {"metrics": metrics, "limits": _limits(sample.get("local_limits"))}


def _incomplete(scope):
    return (None in scope["limits"].values()
            or any(scope["metrics"][key] is None for key in _METRICS
                   if key not in ("pids_limit_hits", "processes", "cpu_percent_one_core", "cpu_percent_machine")))


def _checked_receipts(rows):
    """Resolve all receipt claims in store order before any display filtering."""
    # Only rows with receipts can establish an invocation in the session report.
    # Include legacy IDs, unassigned jobs and inconsistent claims in this pass.
    evidence = {row["job_id"]: row for row in rows
                if isinstance(row, dict) and isinstance(row.get("job_id"), str)
                and isinstance(row.get("receipt"), dict)}
    checked = {key: session_records._job(raw) for key, raw in evidence.items()}
    session_records._deduplicate(checked.values(), evidence)
    return checked


def _generated_identity(raw):
    """Match the launcher's generated service and recorded IDs without probing systemd."""
    unit = backend.unit_name(raw["job_id"])
    if (raw["receipt"].get("job_id") != raw["job_id"] or raw.get("unit") != unit
            or raw.get("cgroup_path") != f"{backend.SLICE_PATH}/{unit}"
            or not _uint(raw.get("cgroup_inode"))):
        return False
    for key in ("invocation_id", "aggregate_invocation_id"):
        value = raw.get(key)
        if not isinstance(value, str) or not backend.HEX_ID.fullmatch(value):
            return False
    return all(type(record.get(key)) is type(raw[key]) and record[key] == raw[key]
               for record in (raw["unit_started"], raw["receipt"])
               for key in ("unit", "cgroup_path", "cgroup_inode", "invocation_id", "aggregate_invocation_id"))


def _completed(job, raw, checked):
    # A generic historical invocation can match its receipt yet belong to a
    # different generated job. Check this only after reconciling every claim.
    if (not checked["record_consistent"]
            or isinstance(raw.get("unit_started"), dict) and not _generated_identity(raw)):
        job.update(record_consistent=False, status="inconsistent")
        job["coverage"].append("Conflicting evidence. Outcome, usage and limits withheld.")
        return
    receipt = raw["receipt"]
    outcome = checked["outcome"]
    if outcome in _OUTCOMES:
        job.update(status=outcome, outcome=outcome)
    # The report retains per-attempt readings for these two cases but excludes
    # them from grouped totals. The dashboard never adds attempts together.
    if checked["excluded_reason"] == "duplicate_invocation":
        job["coverage"].append("Duplicate record of the same invocation.")
    elif checked["excluded_reason"] == "included_in_parent_cgroup":
        job["coverage"].append("This usage may already be included in a parent cgroup.")
    elif checked["excluded_reason"]:
        job["coverage"].append("No verified invocation for final usage or limits.")
        return
    totals = _counters(receipt.get("last_cpu_stat"), receipt.get("last_memory_events"))
    job["metrics"].update(totals, memory_peak_bytes=checked["peaks"]["memory_peak_bytes_kernel"])
    job["coverage"].append("Last recorded counters and kernel peak may precede exit.")
    # Require actual gate file readbacks. The report also checks their values,
    # types and consistency with the budget and nested aggregate evidence.
    limits = _mapping(receipt.get("verified_limits"))
    files = _mapping(limits.get("cgroup_files"))
    if (checked["verified_limits_recorded"]
            and all(name in files for name in ("cpu.max", "memory.max", "memory.swap.max", "pids.max"))
            and None not in _limits(limits).values()):
        job.update(limits=_limits(limits), limits_source="verified_receipt")
    else:
        job["coverage"].append("Verified limit readbacks unavailable.")


def _job(raw, cpus, checked=None):
    job_id = raw["job_id"]
    consistent = raw.get("record_consistent")
    coverage = []
    job = {
        "id": job_id, "name": _label(raw.get("name"), "Controlled job"), "session_id": None,
        "control_mode": "controlled", "status": "unverified", "outcome": None,
        "record_consistent": consistent if type(consistent) is bool else None,
        "metrics": dict.fromkeys(_METRICS), "limits": _limits(), "limits_source": "unknown",
        "coverage": coverage,
    }
    if consistent is not True:
        if consistent is False:
            job["status"] = "inconsistent"
        coverage.append("Record could not be verified. Outcome, usage and limits withheld.")
        return job
    if raw.get("record_issues") or raw.get("events_truncated"):
        coverage.append("Recorded evidence is incomplete.")
    if isinstance(raw.get("receipt"), dict):
        if checked is None:
            job["record_consistent"] = None
            coverage.append("Receipt consistency could not be checked.")
            return job
        _completed(job, raw, checked)
    elif raw.get("status") in _LIVE:
        sample = _mapping(raw.get("sample"))
        inode = _uint(raw.get("cgroup_inode"))
        if (sample.get("available") is True and inode and sample.get("boot_id") and sample.get("cgroup_path")
                and sample["cgroup_path"] == raw.get("cgroup_path")
                and sample["boot_id"] == _mapping(raw.get("host")).get("boot_id")
                and re.fullmatch(r"[0-9]+:" + str(inode), str(sample.get("cgroup_id")))):
            job.update(_live(sample, cpus), status=raw["status"])
            if any(v is not None for v in job["limits"].values()):
                job["limits_source"] = "live_kernel"
            if _incomplete(job):
                coverage.append("Some kernel readings are unavailable.")
            if job["metrics"]["cpu_percent_one_core"] is None:
                coverage.append("No usable CPU interval.")
        else:
            coverage.append("Current cgroup identity or readings unavailable.")
    else:
        if raw.get("status") in ("unavailable", "incomplete", "stale"):
            job["status"] = raw["status"]
        coverage.append("No verified live sample or final receipt.")
    if job["record_consistent"] and "session" in raw:
        try:
            declared_id = session_identity.validate(raw["session"])["session_id"]
            job["session_id"] = _label(declared_id, None)
        except ValueError:
            coverage.append("Invalid session declaration.")
    return job


def _baseline(sample):
    return {key: sample.get(key) for key in (
        "available", "boot_id", "cgroup_id", "cgroup_path", "monotonic_ns", "cpu_usage_usec")}


def _controlled(snapshot, warnings, *, gpu_devices=None):
    host = _host(snapshot["host"], warnings, gpu_devices=gpu_devices)
    cpus = host["logical_cpus"]
    previous, jobs, aggregate = {}, [], None
    shared = _mapping(snapshot.get("aggregate"))
    if shared.get("available") is True:
        aggregate = _live(shared, cpus)
        previous["aggregate"] = _baseline(shared)
        if _incomplete(aggregate):
            warnings.add("Shared slice readings are incomplete.")
    elif shared:
        warnings.add("Shared slice readings are unavailable.")

    rows = snapshot["jobs"]
    try:
        checked = _checked_receipts(rows)
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        # Never fall back to trusting isolated receipts after a failed store
        # check. Live readings are independently verified by cli.snapshot.
        checked = {}
        warnings.add("Could not reconcile completed job records.")
    if len(rows) > MAX_JOBS:
        warnings.add(f"Showing at most {MAX_JOBS} jobs, live first and newest first within each group.")
    # list_runs supplies creation order. Keep active jobs ahead of recent history.
    for live in (True, False):
        for raw in reversed(rows):
            if len(jobs) == MAX_JOBS:
                break
            raw = _mapping(raw)
            if (raw.get("status") in _LIVE) != live:
                continue
            if not isinstance(raw.get("job_id"), str) or not backend.HEX_ID.fullmatch(raw["job_id"]):
                warnings.add("Some invalid job records were omitted.")
                continue
            try:
                job = _job(raw, cpus, checked.get(raw["job_id"]))
            except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
                job = _job({"job_id": raw["job_id"], "record_consistent": False}, cpus)
            jobs.append(job)
            if job["status"] in _LIVE:
                previous[job["id"]] = _baseline(raw["sample"])
            if (job["status"] not in (*_LIVE, *_OUTCOMES) or raw.get("record_issues")
                    or job["status"] in _LIVE and _incomplete(job)):
                warnings.add("Some controlled job evidence or measurements are incomplete.")
    return host, aggregate, jobs, previous


def _sessions(observation, warnings, states):
    # Validate and bound the private baseline with the recorder's pure protocol
    # filter. Do not append the snapshot or publish its identifiers and members.
    # states: Orca's own state of its verified rows (probe_sessions), by session key.
    clean = session_records._snapshot(observation)
    flags, rows = clean["coverage"], clean["sessions"]
    available = flags.get("metadata_complete") is True and bool(clean["boot_id"])
    if flags.get("truncated"):
        warnings.add("Orca session or process discovery was truncated.")
    # Rule 13: only a diagnostic warning or a failure reason makes the observation incomplete.
    if clean["warning_count"] or any(set(row["coverage"]["reasons"]) & _ORCA_FAILURES for row in rows):
        warnings.add("Session observations are incomplete.")
    if flags.get("metadata_complete") is not True:
        warnings.add("Local Orca metadata unavailable or incomplete.")
    if not clean["boot_id"]:
        warnings.add("Session boot identity is unavailable.")
    # The census runs for rows that need it. Without such a row it is not complete, by design.
    if flags.get("census_complete") is not True and any(
            row["mapping_status"] == "verified"
            or {"census_incomplete", "unreadable_identity"} & set(row["coverage"]["reasons"]) for row in rows):
        warnings.add("A complete local process census was unavailable.")
    counts = Counter(row["session_key"] for row in rows)
    sessions = []
    for row in rows:
        key = row["session_key"]
        status = row["mapping_status"]
        if not _label(key.partition(":")[2], None):
            warnings.add("An unsafe session label was omitted.")
            continue
        if counts[key] != 1:
            warnings.add("Duplicate session identities were omitted.")
            continue
        agent = row["agent"] if row["agent"] in _AGENTS else "unknown"
        coverage = row["coverage"]
        notes = [_REASONS[r] for r in coverage["reasons"] if r in _REASONS]
        # The same reasons as codes, for clients that branch on them. Only
        # codes from the fixed set, in its order: never free text.
        reasons = [code for code in _REASONS if code in coverage["reasons"]]
        if coverage.get("partial") and not notes:
            notes.append("Partial process observation.")
        metrics = dict.fromkeys(_METRICS)
        if not available:
            status = "unavailable"
        if status == "verified" and not coverage.get("truncated"):
            data = row["metrics"]
            metrics.update(
                cpu_percent_one_core=data["cpu_percent_one_core"],
                cpu_percent_machine=data["cpu_percent_machine"],
                memory_bytes=data["rss_bytes_sampled_sum"],
                tasks=data["threads_count"], processes=data["process_count"],
            )
        sessions.append({
            "id": key, "instance_key": row["instance_key"] if status == "verified" else None,
            "agent": agent, "name": f"{agent} {key.partition(':')[2][:12]}",
            "mapping_status": status, "control_mode": "observe_only",
            "metrics": metrics, "coverage": notes[:6], "reasons": reasons,
            # 0.9.0, additive: the row's source, its evidence (the Orca mapping source) and,
            # for a verified row, the root process.
            "source": "orca", "evidence": row["mapping_source"],
            "root_pid": row["root"]["pid"] if status == "verified" and row["root"] else None,
            # 0.10.0, additive: the state that Orca reports, or None. It has no time, so no age.
            "agent_state": agent_state.project(states.get(key), 0) if status == "verified" else None,
        })
    return sessions, clean if available else None


def _local_row(row, now_ms):
    """Project one session_sources.LocalRow. Every field an Orca row has, plus the local fields.
    now_ms: the wall clock (session_sources.wall_ms) for the age of the reported state."""
    metrics = dict.fromkeys(_METRICS)
    if row.measured:
        metrics.update(cpu_percent_one_core=row.cpu_percent_one_core,
                       cpu_percent_machine=row.cpu_percent_machine, memory_bytes=row.rss_bytes,
                       tasks=row.threads_count, processes=row.process_count)
    reasons = [code for code in _REASONS if code in row.reasons]
    agent = row.agent if row.agent in _AGENTS else "unknown"
    # The generated name holds no path and no label: a session ID prefix or the root PID.
    name = f"{agent} {row.session_id[:12]}" if row.session_id else f"{agent} pid {row.pid}"
    projected = {
        "id": row.key, "instance_key": row.instance_key, "agent": agent, "name": name,
        "mapping_status": row.mapping_status, "control_mode": "observe_only", "metrics": metrics,
        "coverage": [_LOCAL_REASONS.get(code, _REASONS[code]) for code in reasons][:6], "reasons": reasons,
        "source": row.source, "evidence": row.evidence, "root_pid": row.pid, "terminal": row.terminal,
        "age_seconds": None if row.age_seconds is None else round(row.age_seconds, 1),
        "nested_agents": row.nested_agents,
        "missing": {"cpu_percent_one_core": row.missing.cpu_percent_one_core,
                    "memory_bytes": row.missing.rss_bytes, "tasks": row.missing.threads_count}
        if row.measured else None,
        "agent_state": agent_state.project(row.agent_state, now_ms),
    }
    if row.sessions_count is not None:
        projected["sessions_count"] = row.sessions_count
    if row.labels:
        projected["labels"] = {kind: row.labels[kind] for kind in ("directory", "name") if row.labels.get(kind)}
    return projected


# Failures of the local tiers (rule 13), as fixed sentences.
_LOCAL_FAILURES = {
    "failed": "Local session discovery failed.",
    "census_unavailable": "The process census was unavailable; local sessions are not shown.",
    "census_incomplete": "The process census was incomplete; local sessions may be missing.",
    "row_limit": "More agent processes than the 64-row session limit; the oldest are shown.",
    "member_limit": "An agent process tree reached its member limit.",
    "evidence_failed": "Reading agent session evidence failed; rows show process trees.",
    "invalid_root": "An agent process had an unusable identity.",
    "agent_file_unreadable": "A session record of a running agent could not be read safely.",
    "agent_file_unsupported": "A session record of a running agent has an unsupported format.",
    "identity_conflict": "Two agent processes claim the same session.",
    "missing_counters": "Some agent processes had no readable memory or task counters.",
}


def _local_failures(local):
    if local is None:
        return {_LOCAL_FAILURES["failed"]}
    return {_LOCAL_FAILURES[code] for code in local.failures if code in _LOCAL_FAILURES}


def _overlapping(rows, keys):
    """Orca rows whose process tree overlaps a local row gain nested_overlap, as nested Orca rows do."""
    if not keys:
        return rows
    marked = []
    for row in rows:
        if row["id"] in keys and "nested_overlap" not in row["reasons"]:
            reasons = [code for code in _REASONS if code in row["reasons"] or code == "nested_overlap"]
            row = {**row, "reasons": reasons, "coverage": (row["coverage"] + [_REASONS["nested_overlap"]])[:6]}
        marked.append(row)
    return marked


def _reported(rows, states, now_ms):
    """Orca rows, each with the state chosen between Orca's word and the record of its claude process
    (LocalSessions.orca_states). The rows without such a record, and every other field, stay."""
    return [{**row, "agent_state": agent_state.project(states[row["id"]], now_ms)}
            if row["id"] in states else row for row in rows]


def _same_interval(before, after):
    return (before and after and all(before.get(k) and before[k] == after.get(k)
                                     for k in ("boot_id", "cgroup_id", "cgroup_path"))
            and _uint(before.get("monotonic_ns")) is not None
            and _uint(after.get("monotonic_ns")) is not None
            and before["monotonic_ns"] < after["monotonic_ns"])


def _process_discovery(mode, scope, status="disabled"):
    # coverage: fixed failure sentences. notes and expected_gaps (0.9.0, additive): expected gaps
    # under rule 13, as neutral sentences and counts; they never make the status partial.
    return {"mode": mode, "scope": scope, "status": status, "total_seen": None,
            "sampled": None, "returned": 0, "truncated": False, "coverage": [],
            "totals": None, "omitted": None, "notes": [], "expected_gaps": None}


def _process_totals(raw):
    """Allowlisted census sums over sampled (totals) or sampled-but-unlisted (omitted) processes."""
    raw = _mapping(raw)
    missing = _mapping(raw.get("missing"))
    return {
        "count": _uint(raw.get("count")),
        "cpu_percent_one_core": _percent(raw.get("cpu_percent_one_core")),
        "memory_bytes": _uint(raw.get("rss_bytes")), "tasks": _uint(raw.get("threads_count")),
        "missing": {"cpu_percent_one_core": _uint(missing.get("cpu_percent_one_core")),
                    "memory_bytes": _uint(missing.get("rss_bytes")),
                    "tasks": _uint(missing.get("threads_count"))},
    }


def _processes(raw, mode, scope, warnings):
    """Allowlist per-process observations; discovery cannot confer job controls."""
    if (not isinstance(raw, dict) or raw.get("schema") != "resource-monitor/process-observation-v1"
            or raw.get("scope") != scope or not isinstance(raw.get("processes"), list)
            or len(raw["processes"]) > MAX_PROCESSES):
        raise ValueError("invalid process observation")
    flags = _mapping(raw.get("coverage"))
    # An inaccessible procfs or missing/changed boot identity is returned as a
    # structured failure by the backend. It cannot refresh a stale frame or
    # establish the next rate baseline, even though the envelope is well formed.
    reasons = flags.get("reasons")
    if (not raw.get("boot_id") or isinstance(reasons, list) and any(
            reason in ("proc_unavailable", "boot_unavailable", "boot_changed")
            for reason in reasons)):
        raise ValueError("process observation source unavailable")
    discovery = _process_discovery(mode, scope, "ok")
    discovery.update(total_seen=_uint(flags.get("total_seen")), sampled=_uint(flags.get("sampled")),
                     truncated=flags.get("truncated") is True)
    for name in ("totals", "omitted"):
        if isinstance(flags.get(name), dict):
            discovery[name] = _process_totals(flags[name])
    issues = (frozenset(reasons) if isinstance(reasons, list) and all(isinstance(r, str) for r in reasons)
              else None)
    gaps = {"not_returned": 0, "exited_during_scan": False, "readings_withheld": 0, "rate_pending": 0}
    if issues is None:
        # A snapshot without issue codes (an older or hand-made one): every flag is a failure.
        partial = flags.get("partial") is True or discovery["truncated"]
        if flags.get("census_complete") is not True:
            partial = True
            discovery["coverage"].append("A complete process census was unavailable.")
        if discovery["truncated"]:
            discovery["coverage"].append("Process discovery reached its bounded sampling limit.")
    else:
        # Rule 13. The table stopping at its row cap is a count (the totals cover every sampled
        # process), as is a process that exited during the scan. A capped PID listing, a process
        # that could not be read and any unknown issue stay failures.
        failures = issues - _PROCESS_EXPECTED
        partial = bool(failures)
        if failures & {"pid_limit", "directory_limit"}:
            discovery["coverage"].append("Process discovery reached its bounded sampling limit.")
        if failures - {"pid_limit", "directory_limit"}:
            discovery["coverage"].append("A complete process census was unavailable.")
        if "row_limit" in issues and discovery["sampled"] is not None:
            gaps["not_returned"] = max(0, discovery["sampled"] - len(raw["processes"]))
        gaps["exited_during_scan"] = "process_changed" in issues
    rows = raw["processes"]
    pids = Counter(_uint(_mapping(row).get("pid")) for row in rows)
    identities = Counter(_mapping(row).get("process_key")
                         for row in rows if isinstance(_mapping(row).get("process_key"), str))
    output = []
    for value in rows:
        row = _mapping(value)
        pid, ppid, uid = (_uint(row.get(name)) for name in ("pid", "ppid", "uid"))
        identity = row.get("process_key")
        if (not pid or ppid is None or uid is None or pids[pid] != 1
                or not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{64}", identity)
                or identities[identity] != 1):
            partial = True
            continue
        source = _mapping(row.get("metrics"))
        metrics = dict.fromkeys(_METRICS)
        metrics.update(cpu_percent_one_core=_percent(source.get("cpu_percent_one_core")),
                       cpu_percent_machine=_percent(source.get("cpu_percent_machine")),
                       memory_bytes=_uint(source.get("rss_bytes")),
                       tasks=_uint(source.get("threads_count")), processes=1,
                       read_bytes_per_second=_percent(source.get("read_bytes_per_second")),
                       write_bytes_per_second=_percent(source.get("write_bytes_per_second")))
        recognition = _mapping(row.get("recognition"))
        status = recognition.get("status")
        if status not in ("none", "matched", "ambiguous", "unavailable"):
            status = "unavailable"
        agent = _label(row.get("agent_label"), None) if status == "matched" else None
        if status == "matched" and agent is None:
            status = "unavailable"
        recognition_source = recognition.get("source")
        if recognition_source not in ("builtin", "custom") or status != "matched":
            recognition_source = None
        notes = []
        if metrics["cpu_percent_one_core"] is None:
            notes.append("CPU rate unavailable; two comparable process samples are needed.")
        if None in (metrics["read_bytes_per_second"], metrics["write_bytes_per_second"]):
            notes.append("Storage I/O rates need readable counters and two comparable samples.")
        row_flags = _mapping(row.get("coverage"))
        codes = row_flags.get("reasons")
        codes = set(codes) if isinstance(codes, list) and all(isinstance(c, str) for c in codes) else None
        if codes is not None and codes & _FIRST_SIGHT and metrics["cpu_percent_one_core"] is None:
            gaps["rate_pending"] += 1
        if row_flags.get("partial"):
            notes.append("Some process identity or counter readings were unavailable.")
            # Readings the kernel withholds from this user and first-sight rates are expected.
            if codes is None or codes - _WITHHELD - _FIRST_SIGHT:
                partial = True
            if codes is not None and codes & _WITHHELD:
                gaps["readings_withheld"] += 1
        if status == "ambiguous":
            notes.append("Several agent rules matched; no agent label was selected.")
        elif status == "unavailable":
            notes.append("Agent recognition was unavailable for this process.")
        output.append({
            "id": f"process:{pid}", "instance_key": identity, "pid": pid, "ppid": ppid, "uid": uid,
            "name": _label(row.get("comm"), f"Process {pid}"), "agent_label": agent,
            "recognition_status": status, "recognition_source": recognition_source,
            "control_mode": "observe_only", "metrics": metrics, "coverage": notes,
        })
    discovery["returned"] = len(output)
    if len(output) != len(rows):
        discovery["coverage"].append("Ambiguous or invalid process identities were omitted.")
    if issues is not None:
        discovery["expected_gaps"] = gaps
        if gaps["not_returned"]:
            sampled = discovery["sampled"]
            discovery["notes"].append(f"Showing {len(output)} of {sampled} sampled "
                                      f"{'process' if sampled == 1 else 'processes'}; the totals cover all of them.")
        if gaps["exited_during_scan"]:
            discovery["notes"].append("Some processes exited during the scan.")
        withheld = gaps["readings_withheld"]
        if withheld == 1:
            discovery["notes"].append("1 listed process has readings that the kernel does not let this user read.")
        elif withheld:
            discovery["notes"].append(f"{withheld} listed processes have readings that the kernel does not let "
                                      "this user read.")
        pending = gaps["rate_pending"]
        if pending == 1:
            discovery["notes"].append("1 listed process was seen for the first time and has no CPU rate yet.")
        elif pending:
            discovery["notes"].append(f"{pending} listed processes were seen for the first time and have no "
                                      "CPU rate yet.")
    if partial:
        discovery["status"] = "partial"
        warnings.add("Generic process observations are incomplete.")
    return output, discovery


def _changes(old, new, before, after):
    """Compare adjacent observations on each source's own sampling schedule."""
    # Other sources can advance the frame across a failed job listing (None).
    # A valid listing with no live counters ({}) still supports status changes.
    jobs_continuous = (before is not None and after is not None and old["sequence"] > 0
                       and old["sampling"]["status"] in ("ok", "partial")
                       and new["sequence"] == old["sequence"] + 1)
    # A failed base tick can retain a valid cached session observation.
    last_source, source = old["session_sampling"], new["session_sampling"]
    sessions_continuous = (last_source["sequence"] > 0 and source["sequence"] == last_source["sequence"] + 1
                           and all(s["status"] in ("ok", "partial") for s in (last_source, source)))
    for field, status, continuous in (("jobs", "status", jobs_continuous),
                                      ("sessions", "mapping_status", sessions_continuous)):
        if not continuous:
            continue
        prior = {row["id"]: row for row in old[field]}
        for row in new[field]:
            key = row["id"]
            if key.startswith("unmapped:"):  # indexes are ephemeral
                continue
            last = prior.get(key)
            state = row[status]
            if last is None or state != last[status]:
                change = f"{last[status]} → {state}" if last else f"First observed as {state}"
                severity = ("error" if state in ("failed", "oom", "timeout", "launch_failed", "inconsistent")
                            else "info" if state in ("running", "verified", "succeeded") else "warning")
                if row.get("source") in _LOCAL:
                    # Rule 13: a local row without session identity is expected, not a warning.
                    severity = "warning" if set(row["reasons"]) & local_sources.FAILURES else "info"
                yield key, status, change, severity
            elif field == "sessions" and row["instance_key"] != last["instance_key"]:
                yield key, "instance", "A different process instance was observed.", "info"

    if not jobs_continuous:
        return

    def scopes(frame):
        rows = {row["id"]: row["metrics"] for row in frame["jobs"]}
        if frame["aggregate"]:
            rows["aggregate"] = frame["aggregate"]["metrics"]
        return rows

    prior = scopes(old)
    for key, metrics in scopes(new).items():
        if key not in prior or not _same_interval(before.get(key), after.get(key)):
            continue
        for counter, label, severity in (
            ("throttled_periods", "throttled CPU period", "warning"),
            ("oom_kills", "OOM kill", "error"),
        ):
            start, end = prior[key][counter], metrics[counter]
            if start is not None and end is not None and end > start:
                delta = end - start
                yield key, counter, f"+{delta} {label}{'s' if delta != 1 else ''} since the previous sample.", severity


def _accounting(elapsed, live_children=0.0):
    """What this server itself costs. Cumulative counters, so a reader can take differences."""
    usage = {"tick_seconds": elapsed if type(elapsed) in (int, float) and 0 <= elapsed < 2**32 else None,
             "cpu_seconds": None, "children_cpu_seconds": None, "rss_bytes": None}
    try:
        own = resource.getrusage(resource.RUSAGE_SELF)
        usage["cpu_seconds"] = own.ru_utime + own.ru_stime
        # Children already waited for, plus any long-lived child still running.
        done = resource.getrusage(resource.RUSAGE_CHILDREN)
        if type(live_children) not in (int, float) or not 0 <= live_children < 2**32:
            live_children = 0.0
        usage["children_cpu_seconds"] = done.ru_utime + done.ru_stime + live_children
        with open("/proc/self/statm", "rb") as stream:
            usage["rss_bytes"] = int(stream.read(256).split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    return usage


class _Terminal:
    """One line in the dashboard's terminal for each alert that began: local time and sentence.

    A terminal that is gone, paused, full or never read costs the line, never the sampler's thread. poll()
    alone cannot promise that: a terminal says it can be written to when it has less room than the line
    needs. So the line goes through a descriptor that is opened for it and does not block. The one the
    dashboard inherited stays as it is, because the shell has the same one."""

    def __init__(self):
        self._cut = None, b""  # (stream, the end of its last line that did not fit any more)

    def __call__(self, began):
        try:
            stream = sys.stdout
            lines = [f"{datetime.fromisoformat(alert['started_utc']).astimezone():%Y-%m-%d %H:%M:%S}"
                     f"  {alert['message']}\n" for alert in began]
            descriptor = self._open(stream)
            if descriptor is None:
                return self._print(stream, lines)
            try:
                for line in lines:
                    self._write(stream, descriptor, line.encode())
            finally:
                os.close(descriptor)
        except (OSError, ValueError, AttributeError):  # Failed, closed, or no stdout at all.
            pass

    @staticmethod
    def _open(stream):
        """A descriptor of our own for a terminal, another device or a pipe, or None. A file is not opened
        anew: it would be written from its start again, and it never waits for a reader."""
        try:
            number = stream.fileno()
            mode = os.fstat(number).st_mode
            if stat.S_ISCHR(mode) or stat.S_ISFIFO(mode):
                return os.open(f"/proc/self/fd/{number}", os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
        except (OSError, ValueError):  # Not a file, such as a StringIO; a pipe without a reader; a socket.
            pass
        return None

    def _write(self, stream, descriptor, line):
        """A line that finds no room is dropped. A terminal may take all but the end of the one that fills it:
        that end goes before the next line, so that no line stays cut and none begins behind another."""
        cut = self._cut[1] if self._cut[0] is stream else b""
        try:
            if cut:
                cut = cut[os.write(descriptor, cut):]
            if not cut:
                written = os.write(descriptor, line)
                cut = line[written:] if written else b""
        except BlockingIOError:  # No room at all: what was cut before, if anything, is still to come.
            pass
        self._cut = stream, cut

    @staticmethod
    def _print(stream, lines):
        """Without a descriptor of our own: only what poll() lets through."""
        ready = select.poll()
        try:
            ready.register(stream.fileno(), select.POLLOUT)
        except (OSError, ValueError):
            ready = None
        for line in lines:
            if ready is None or [event for _, event in ready.poll(0)] == [select.POLLOUT]:
                stream.write(line)
                stream.flush()


_tell = _Terminal()


class Sampler:
    """A single writer publishes immutable frames.

    active   One tick per interval. No reader waits for a probe. After a tick, without a hold
             and with the last viewer more than idle_after seconds ago, the sampler goes idle.
    idle     One tick per idle interval. A viewer or a hold ends the wait. A frame that started
             less than one interval ago is served and ticks go on from it. Otherwise: waking.
             A changed agent record or the time of a pending alert brings the next tick
             earlier; the sampler stays idle.
    waking   The next tick starts at once. Viewers wait for its publication, at most
             _WAKE_SECONDS, without the lock. A publication makes the sampler active.

    A viewer is a call of viewed(). read() alone, as for a peek, changes nothing.
    """

    def __init__(self, state_dir, interval, orca_cli=None, *, session_interval=6.0, discovery="orca",
                 process_scope="user", agent_rules=None, metadata_interval=30.0, session_sources=None,
                 session_labels=(), claude_config_dir=None, codex_home=None, idle_interval=IDLE_SECONDS,
                 alert_rules=alerts.DEFAULTS, tell=None):
        if discovery not in ("auto", "process", "orca") or process_scope not in ("user", "all-readable"):
            raise ValueError("unsupported process discovery mode or scope")
        if not cli.valid_interval(interval) or not cli.valid_interval(session_interval):
            raise ValueError("invalid dashboard sampling interval")
        if not cli.valid_interval(metadata_interval):
            raise ValueError("invalid Orca metadata interval")
        if idle_interval is not None and not cli.valid_interval(idle_interval):
            raise ValueError("invalid idle sampling interval")
        self.state_dir = state_dir
        self.interval = interval
        # None: idle sampling is off. The command line refuses a number below the interval.
        self.idle_interval = None if idle_interval is None else max(interval, idle_interval)
        self.idle_after = max(10.0, 5 * interval)
        self.session_interval = max(interval, session_interval)
        self.orca_cli = orca_cli
        self.discovery = discovery
        self.process_scope = process_scope
        if discovery == "orca" and agent_rules is not None:
            raise ValueError("--agent-rules requires auto or process discovery")
        # Session sources in effect (session_sources.resolve): Orca needs auto or orca discovery,
        # the local sources the process census of auto or process discovery.
        self.session_sources, self.session_labels = local_sources.resolve(
            discovery, session_sources, session_labels, claude_config_dir=claude_config_dir,
            codex_home=codex_home)
        orca = "orca" in self.session_sources
        self._process_census = None
        self._process_rules = None
        self._process_observed = None
        if discovery != "orca":
            from . import process_monitor
            self._process_rules = process_monitor.load_rules(agent_rules)
            # Keeps per-process descriptors and rate baselines between ticks.
            self._process_census = process_monitor.Census(rules=self._process_rules, scope=process_scope)
        self._lock = threading.Lock()
        # A wake, a publication that viewers wait for, a stop. Entered through the plain lock: an
        # interrupt inside Condition.__enter__ on the main thread could leave the lock taken.
        self._changed = threading.Condition(self._lock)
        self._created = time.monotonic()
        self._sampled = self._span = None
        # The pace, all under the lock.
        self._viewed = self._created  # A new dashboard counts as viewed.
        self._holds = set()
        self._idle = self._waking = self._ended = False
        self._ticks = 0  # finished ticks, with or without a fresh frame
        self._ticked = self._next = self._created  # start of the last finished tick, end of an idle wait
        # The next sample is due `delay` seconds after `start`. Kept as a pair, so that the overdue
        # rule is 0.9.1's own comparison while active, to the last bit.
        self._due = self._created, interval
        self._session_source = Source(self.session_interval, "waiting" if orca else "disabled")
        # Orca metadata refreshes in the background. Local trees are observed on the sampler thread.
        self.metadata_interval = max(self.session_interval, metadata_interval)
        # The default Orca CLI is optional in every mode: when it is not installed, Orca is absent, a
        # normal state (contract section 12, decision 4). A configured CLI is required in orca mode.
        self._metadata = None if not orca else session_cache.MetadataCache(
            orca_cli, discovery == "auto" or orca_cli is None, self.session_interval, self.metadata_interval,
            session_cache.clock)
        self._metadata_status = session_cache.Status(self.metadata_interval, "waiting" if orca else "disabled")
        # Local session rows, every tick from that tick's census. With a local source, session_sampling
        # describes the merged session list (_merged); without one it is the Orca source, as in 0.8.0.
        self._local = self._merged = None
        if set(self.session_sources) & set(local_sources.LOCAL_SOURCES):
            self._local = local_sources.SessionSources(
                self.session_sources, labels=self.session_labels, claude_config_dir=claude_config_dir,
                codex_home=codex_home)
            self._merged = Source(interval)
        self._orca_rows, self._orca_claims = [], None
        self._gpu_source = Source(interval)
        self._gpu_probe = GpuStream(self._gpu_source, time.monotonic, _gpu_devices, interval)
        self._gpu_in_flight = False
        self._gpu_mode = self._gpu_probe.mode
        self._history_cache = records.HistoryCache()
        self._cpu_window = monitor.CpuWindow()
        self._jobs = None
        self._observed = None
        self._events = deque(maxlen=MAX_EVENTS)
        self._event_id = 0
        # Judges every sample on the sampler thread. alert_rules None: alerts are off. tell gets the
        # alerts that began in a sample, after its frame is published.
        run = secrets.token_hex(8)
        self._alerts = None if alert_rules is None else alerts.Engine(alert_rules, run)
        self._tell = tell
        # For an alert about an agent the idle wait can end early (_rest). _pending: when the next alert
        # can begin, or None. _watch: whether an agent's record changed since the last sample.
        self._early = alert_rules is not None and any(
            rule.rule in (alerts.WAITING, alerts.FINISHED) for rule in alert_rules)
        self._watch = self._local.changed if self._early and "claude" in self.session_sources else None
        self._pending, self._watched = None, -math.inf
        self._frame = {
            "schema": SCHEMA, "sequence": 0, "timestamp_utc": None, "interval_seconds": interval,
            "sampling": {"status": "waiting", "warnings": []}, "host": _host({}, set()),
            "session_sampling": (self._merged or self._session_source).report(self._created),
            "session_discovery": self._discovery_report(None, self._session_source, initial=True),
            "jobs": [], "sessions": [], "aggregate": None, "events": [],
            "processes": [], "process_discovery": _process_discovery(
                discovery, process_scope, "disabled" if discovery == "orca" else "unavailable"),
            "monitor": None, "alerts": alerts.block(run, alert_rules),
        }

    def _discovery_report(self, local, source, sessions=(), failures=(), *, initial=False):
        """session_discovery: the state of each session source and what the merge did."""
        orca = ("disabled" if self._metadata is None else "waiting" if source.status == "waiting"
                else "working" if source.status in ("ok", "partial")
                else "absent" if _OPTIONAL_ORCA_MISSING in source.warnings else "failing")
        enabled = {"orca": self._metadata is not None, "claude": "claude" in self.session_sources,
                   "codex": "codex" in self.session_sources,
                   "process_tree": "process-tree" in self.session_sources}
        states = {"orca": orca}
        if self._local is None:
            states.update(claude="disabled", codex="disabled", process_tree="disabled")
        elif local is None:
            states.update({name: ("waiting" if initial else "failing") if enabled[name] else "disabled"
                           for name in ("claude", "codex", "process_tree")})
        else:
            states.update(local.states)
        counts = Counter()
        for row in sessions:
            counts[row.get("source") if row.get("source") != "agent_file" else
                   "codex" if row.get("evidence") == "codex_rollout_descriptor" else "claude"] += 1
        notes, coverage = [], sorted(set(failures) | (set(source.warnings) - {_OPTIONAL_ORCA_MISSING}))
        if orca == "absent":
            notes.append("Orca is not installed.")
        elif orca == "waiting":
            notes.append("Waiting for the first Orca observation.")
        roots = None if self._local is None or local is None else {**local.roots}
        notes.extend(local_sources.root_notes(roots))
        if initial or source.status == "waiting" and self._local is None:
            status = "waiting"
        elif self._local is None:
            status = source.status
        elif local is None or not local.available:
            status = "partial" if orca == "working" else "unavailable"
        else:
            status = "partial" if coverage else "ok"
        report = {
            "status": status,
            "sources": {name: {"enabled": enabled[name], "state": states[name],
                               "rows": counts["orca" if name == "orca" else name]}
                        for name in ("orca", "claude", "codex", "process_tree")},
            "rows": len(sessions), "roots": roots, "labels": list(self.session_labels),
            "notes": notes, "coverage": coverage, "failure_codes": list(_FAILURE_CODES),
        }
        if self._local is not None:
            # The durations the merge applies, for clients' sentences (contract section 12).
            report.update(settle_seconds=local_sources.SETTLE_SECONDS, hold_seconds=local_sources.ORCA_HOLD_SECONDS)
        return report

    def read(self):
        with self._lock:
            frame, sampled, span = self._frame, self._sampled, self._span
            (start, delay), idle = self._due, self._idle
            session, gpu, in_flight = self._merged or self._session_source, self._gpu_source, self._gpu_in_flight
            metadata = self._metadata_status
            mode = self._gpu_mode
        now = time.monotonic()
        age = None if sampled is None else max(0, now - sampled)
        off = self.idle_interval is None
        sampling = {**frame["sampling"], "age_seconds": age, "span_seconds": span,
                    "idle_interval_seconds": self.idle_interval,
                    "idle_after_seconds": None if off else self.idle_after, "idle": idle}
        # Late is the next sample, not the frame: now - due > max(5, 2 * interval) - interval. While
        # active that is the frame's age, or the server's before the first frame, over the maximum.
        # Include collection time. An in-progress first probe can stall too.
        if now - start - (delay - self.interval) > max(5, 2 * self.interval):
            sampling.update(status="error", warnings=[
                "Sampler overdue. No fresh frame available.", *sampling["warnings"]])
        # Metadata ages use the cache's clock, which includes suspended time.
        cache_now = now if self._metadata is None else self._metadata.clock()
        return {**frame, "sampling": sampling,
                "session_sampling": {**session.report(now), **metadata.report(cache_now)},
                "gpu_sampling": {**gpu.report(now), "in_flight": in_flight, "mode": mode,
                                 "probe_timeout_seconds": self._gpu_probe.budget if mode == "stream"
                                 else monitor._DASHBOARD_GPU_TIMEOUT}}

    def _observe_sessions(self, now):
        # now is on the metadata cache's clock. The tick never runs the Orca CLI. It observes current local trees
        # against the cached metadata bundle, or reports why none is usable.
        warnings = set()
        bundle, status = self._metadata.take(now)
        if bundle is None:
            if status == "waiting":
                return None  # The first refresh is still running.
            if status == "unavailable" and (self.discovery == "auto" or self.orca_cli is None):
                message = (_OPTIONAL_ORCA_MISSING if self.orca_cli is None else
                           "The configured Orca CLI is unavailable. Generic process discovery continues.")
                return [], None, "unavailable", [message]
            if status == "expired":
                return [], None, "unavailable", [session_cache.EXPIRED]
            return [], None, "error", ["Orca session probe failed."]
        try:
            states = {}
            raw = session_monitor.probe_sessions(self._observed, metadata=bundle, roots=self._metadata.roots,
                                                 states=states)
            sessions, observed = _sessions(raw, warnings, states)
            self._metadata.observed(raw, sessions, now)
            # The roots this observation reports, for the local tiers (session_sources).
            self._orca_claims = local_sources.orca_claims(raw, self._metadata.roots, states, bundle.boot_ticks)
        except Exception:
            return [], None, "error", ["Orca session probe failed."]
        warnings.update(self._metadata.warnings(now))
        if observed is None:
            return sessions, None, "unavailable", sorted(warnings)
        return sessions, observed, "partial" if warnings else "ok", sorted(warnings)

    def _event(self, stamp, scope, kind, message, severity):
        self._event_id += 1
        self._events.append({
            "id": str(self._event_id), "timestamp_utc": stamp, "scope_id": scope,
            "kind": kind, "message": message, "severity": severity,
        })

    def _judge(self, frame, changes, now, stamp, warnings, listing=None):
        """What this sample means for the alerts: (the block for its frame, the alerts that began).
        Each begin and each end becomes an event; an alert that ends as it begins makes one."""
        if self._alerts is None:
            return self._frame["alerts"], []
        try:
            block, began, ended, self._pending = self._alerts.update(frame, changes, now, stamp, listing)
        except Exception:  # The other readings go on. Never expose exception text.
            self._pending = None
            warnings.add("Alert evaluation failed.")
            return self._frame["alerts"], []
        for alert in ended:
            self._event(stamp, alert["scope_id"] or "host", "alert", f"Ended: {alert['message']}", "info")
        for alert in began:
            self._event(stamp, alert["scope_id"] or "host", "alert", alert["message"], alerts.severity(alert))
        return block, began

    def sample(self):
        started = time.monotonic()
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        source, sessions, observed = self._session_source, self._orca_rows, self._observed
        # Start a due observation at the tick boundary. Variable host probe
        # duration must not push a six-second target into an extra base tick.
        # New Orca metadata, or metadata fetched for a local change, is observed at once.
        cache_now = None
        if self._metadata is not None:
            cache_now = self._metadata.clock()
            self._metadata.poll(cache_now)
        due = source.due(started) or self._metadata is not None and self._metadata.urgent
        result = self._observe_sessions(cache_now) if due else None
        if result is None:
            due = False
        else:
            sessions, observed, status, notes = result
            source = source.finish(started, stamp, time.monotonic(), status, notes)
        metadata = self._metadata_status if self._metadata is None else self._metadata.status
        warnings = set(source.warnings)
        # An optional missing CLI leaves generic-only auto discovery healthy.
        warnings.discard(_OPTIONAL_ORCA_MISSING)
        monitor._poll_pending_gpu()
        gpu = self._gpu_probe
        gpu.collect()  # A result from a previous tick can free the worker for this one.
        try:
            snapshot = cli.snapshot(self.state_dir, self._jobs or {}, include_gpu_processes=False,
                                    history_cache=self._history_cache, gpu_probe=gpu,
                                    cpu_window=self._cpu_window)
            host, aggregate, jobs, previous = _controlled(snapshot, warnings, gpu_devices=gpu.devices)
        except Exception:
            # Probes can fail independently. Never expose their exception text.
            warnings.add("Host and controlled job probe failed.")
            self._cpu_window.reset()
            host, aggregate, jobs, previous = _host({}, set(), gpu_devices=gpu.devices or []), None, [], None
        processes, process_observed = [], None
        process_discovery = _process_discovery(self.discovery, self.process_scope)
        if self._process_census is not None:
            try:
                process_observed = self._process_census.observe()
                processes, process_discovery = _processes(
                    process_observed, self.discovery, self.process_scope, warnings)
            except Exception:
                warnings.add("Generic process discovery failed.")
                process_observed = None
                process_discovery["status"] = "unavailable"
                # A failed observation drops every baseline: rates never bridge it.
                self._process_census.reset()
        orca_rows, merged = sessions, None
        local, local_failures = None, set()
        if self._local is not None:
            # The roots Orca reports, its pending first result, or nothing when it is off or failing.
            claims = (None if self._metadata is None else local_sources.WAITING if source.status == "waiting"
                      else self._orca_claims if source.status in ("ok", "partial") else None)
            try:
                local = self._local.observe_census(self._process_census, claims, started)
                if local.request_orca and self._metadata is not None:
                    self._metadata.urgent = True  # Orca looks at a new root at the next tick.
            except Exception:  # never forward exception text
                local = None
            local_failures = _local_failures(local)
            warnings.update(local_failures)
            # Orca rows only while the Orca source is usable (the 0.8.0 page shows none otherwise).
            usable = source.status in ("ok", "partial")
            sessions = sessions if usable else []
            if local is not None:
                now_ms = local_sources.wall_ms()
                sessions = (_reported(_overlapping(sessions, local.overlaps), local.orca_states, now_ms)
                            + [_local_row(row, now_ms) for row in local.rows])
            failed = local is None or not local.available
            orca_warnings = set(source.warnings) - {_OPTIONAL_ORCA_MISSING}
            status = (("partial" if usable else "error") if failed
                      else "partial" if local_failures or orca_warnings else "ok")
            merged = Source(self.interval, status, self._merged.sequence + 1, stamp, started,
                            tuple(sorted(local_failures | orca_warnings)),
                            min(self._merged.failures + 1, 2**31 - 1) if status == "error" else 0, None)
        discovery = self._discovery_report(local, source, sessions, local_failures)
        # Publish at most one completion per frame. If the earlier collect
        # already took one, leave even a fast second result for the next tick.
        if gpu.source is self._gpu_source:
            gpu.collect()
        fresh_gpu = gpu.source is not self._gpu_source and bool(gpu.devices)
        if gpu.devices is not None:
            host["gpu"] = {"devices": gpu.devices}
        warnings.update(gpu.source.warnings)
        elapsed = time.monotonic() - started
        if elapsed > self.interval:
            warnings.add("Sampling exceeded the target interval.")
        if previous is None and process_observed is None and not fresh_gpu and not (due and observed is not None):
            # Publish source failures even when the global sequence is held.
            # Never pair a failed GPU attempt with the previous device values.
            self._jobs, self._observed, self._process_observed = None, observed, None
            old_host = self._frame["host"]
            if gpu.devices is not None:
                old_host = {**old_host, "gpu": host["gpu"]}
            self._orca_rows = orca_rows
            # Without a reading of the host or the jobs. An alert ends when that lasts.
            block, began = self._judge({"host": host, "sessions": sessions, "session_discovery": discovery},
                                       (), started + elapsed, stamp, warnings)
            with self._lock:
                self._session_source, self._gpu_source = source, gpu.source
                self._merged = merged or self._merged
                self._metadata_status = metadata
                self._gpu_in_flight = gpu.in_flight
                self._gpu_mode = gpu.mode
                self._frame = {**self._frame, "host": old_host, "sessions": sessions,
                               "session_sampling": (merged or source).report(started),
                               "session_discovery": discovery, "alerts": block, "events": list(self._events),
                               "sampling": {"status": "error", "warnings": sorted(warnings)}}
                self._finished(started)  # No fresh frame: the sample that is due stays due.
            if began and self._tell:
                self._tell(began)
            return
        frame = {
            "schema": SCHEMA, "sequence": self._frame["sequence"] + 1,
            "timestamp_utc": stamp, "interval_seconds": self.interval,
            "session_sampling": (merged or source).report(started), "session_discovery": discovery,
            "host": host, "aggregate": aggregate, "jobs": jobs, "sessions": sessions,
            "processes": processes, "process_discovery": process_discovery,
        }
        changes = list(_changes(self._frame, frame, self._jobs, previous))
        for change in changes:
            self._event(stamp, *change)
        frame["alerts"], began = self._judge(frame, changes, started + elapsed, stamp, warnings,
                                             None if previous is None else snapshot["jobs"])
        frame["events"] = list(self._events)
        status = "partial" if warnings else "ok"
        if self._event_id > MAX_EVENTS:
            warnings.add(f"Showing the latest {MAX_EVENTS} dashboard events.")
        frame["sampling"] = {"status": status, "warnings": sorted(warnings)}
        live = getattr(gpu, "live_cpu_seconds", None)
        frame["monitor"] = _accounting(elapsed, live() if live else 0.0)
        self._jobs, self._observed = previous, observed
        self._process_observed = process_observed
        self._orca_rows = orca_rows
        with self._lock:
            self._session_source, self._gpu_source = source, gpu.source
            self._merged = merged or self._merged
            self._metadata_status = metadata
            self._gpu_in_flight = gpu.in_flight
            self._gpu_mode = gpu.mode
            self._span = None if self._sampled is None else started - self._sampled
            self._frame, self._sampled, self._due = frame, started, (started, self.interval)
            self._finished(started)
        if began and self._tell:
            self._tell(began)

    def _finished(self, started):
        # Lock held. Every tick ends here, so a waiting viewer never waits for a second one.
        self._ticked, self._ticks = started, self._ticks + 1
        if self._waking:
            self._waking = False
            self._changed.notify_all()

    def viewed(self):
        """Somebody looks. HTTP threads, after authentication, before read().

        Returns at once while sampling is active. After a quiet time it returns once a frame is
        there that is less than one interval old or was published after this call, or after
        _WAKE_SECONDS, or on a stop."""
        if self._metadata is not None:
            self._metadata.seen()
        with self._lock:
            self._viewed = time.monotonic()
            if self._idle:
                self._wake(self._viewed)
            if self._waking and not self._ended:
                ticks = self._ticks
                self._changed.wait_for(lambda: self._ticks != ticks or self._ended, _WAKE_SECONDS)

    def hold(self, name):
        """Keep sampling active until release(name). For features that need every sample."""
        with self._lock:
            self._holds.add(name)
            if self._idle:
                self._wake(time.monotonic())

    def release(self, name):
        with self._lock:
            self._holds.discard(name)

    def _wake(self, now):
        # Lock held, idle. The sampler can be in its idle wait, just before it, or in an idle tick.
        # It reads _next under the lock, so no wake is lost.
        self._idle, self._waking = False, now - self._ticked >= self.interval
        due = (now, 0) if self._waking else (self._ticked, self.interval)
        self._next = sum(due)
        if self._next < sum(self._due):  # A sample that is already late stays late.
            self._due = due
        self._changed.notify_all()

    def pace(self, now):
        """After a tick: choose the state. True means idle, with the next tick at _next."""
        with self._lock:
            idle = self._idle = (self.idle_interval is not None and not self._holds
                                 and now - self._viewed > self.idle_after)
            if idle:
                self._next = self._ticked + self.idle_interval
                if self._early and self._pending is not None and self._pending > self._ticked:
                    # The sample that a pending alert needs, never closer than while somebody looks.
                    self._next = min(self._next, max(self._pending, self._ticked + self.interval))
                if self._ticked == self._sampled:
                    self._due = self._sampled, self.idle_interval
        if self._metadata is not None:
            self._metadata.spaced(self.idle_interval if idle else self.interval, self._metadata.clock())
        return idle

    def _rest(self, stopped):
        """The idle wait. Whoever sets `stopped` also calls stop(), which ends this wait at once.

        With the watch it looks once per interval whether an agent's record changed, and ends when one
        did. Between two such ends there are at least WATCH_SECONDS. The look takes the time of a few
        stat calls, without the lock; the sampler stays idle, and a viewer who comes meanwhile wakes it
        as at any other moment of this wait. A look that fails has found nothing."""
        look = math.inf if self._watch is None else max(self._ticked + self.interval, self._watched + WATCH_SECONDS)
        while True:
            with self._lock:
                while True:
                    if self._ended or stopped.is_set():
                        return
                    now = time.monotonic()
                    if self._next <= now:
                        return
                    if look <= now:
                        break
                    self._changed.wait(min(self._next, look) - now)
            look = now + self.interval
            try:
                changed = self._watch()
            except Exception:  # It costs this look. The samples go on, and the next look comes as ever.
                changed = False
            if changed:  # At once is right too if somebody came: the last sample is an interval old.
                self._watched = now
                return

    def stop(self):
        """No tick follows. Ends an idle wait and every waiting request at once."""
        with self._lock:
            self._ended = True
            self._changed.notify_all()

    def close(self):
        self.stop()
        try:
            if self._metadata is not None:
                self._metadata.close()  # bounded, kills only this cache's own CLI client
        finally:
            try:
                self._gpu_probe.close()
            finally:
                try:
                    if self._local is not None:
                        self._local.close()
                finally:
                    if self._process_census is not None:
                        self._process_census.close()

    def run(self, stopped):
        try:
            while not (self._ended or stopped.is_set()):
                start = time.monotonic()
                self.sample()
                if self.pace(time.monotonic()):
                    self._rest(stopped)
                else:
                    # Avoid scheduling catch-up work on overruns.
                    stopped.wait(max(0, start + self.interval - time.monotonic()))
        finally:
            self.close()


_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
_MAX_REQUEST = 16 * 1024
_MAX_BODY = 4096
_TESTS = "/api/limit-tests"
_TIMEOUT = 3.0


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _assets():
    root = resources.files("wsl_resource").joinpath("static")
    return {path: (mime, root.joinpath(name).read_bytes()) for path, (name, mime) in _STATIC.items()}


class _Handler(BaseHTTPRequestHandler):
    default_request_version = "HTTP/1.0"

    def log_message(self, *args):
        # Neither request targets nor malformed headers belong in logs.
        pass

    def handle(self):
        # Bound the entire header block and time, including slow trickles.
        # Parse exactly one request. Only an authenticated, framed test POST
        # can read a body. Its deadline includes all time spent reading headers.
        self._deadline = time.monotonic() + _TIMEOUT
        data = bytearray()
        self.request_version = self.default_request_version
        self.command = None
        try:
            while b"\r\n\r\n" not in data:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    return
                if len(data) >= _MAX_REQUEST:
                    return self.send_error(431)
                self.connection.settimeout(remaining)
                chunk = self.connection.recv(_MAX_REQUEST - len(data))
                if not chunk:
                    return
                data.extend(chunk)
            self.connection.settimeout(_TIMEOUT)
            header = data.partition(b"\r\n\r\n")[0]
            self._bad_post_headers = bool(re.search(rb"(?<!\r)\n|\r(?!\n)|\r\n[ \t]|\x00", header))
            self.rfile.close()
            self.rfile = io.BytesIO(data)
            self.handle_one_request()
        except OSError:
            pass

    def _reply(self, code, content_type, data):
        self.send_response_only(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Connection", "close")
        if code == 405:
            self.send_header("Allow", "GET")
        elif code == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code, *args, **kwargs):
        if code == 501:
            code = 405
        self._reply(code, "application/json", json.dumps({"error": self.responses[code][0]}).encode())

    def _reject(self, code):
        self.send_error(code)
        return False

    def _allowed(self, post=False):
        # parse_request normalizes double leading slashes. Check the wire form too.
        if (self.request_version not in ("HTTP/1.0", "HTTP/1.1")
                or self.requestline != f"{self.command} {self.path} {self.request_version}"
                or self.headers.defects or "Transfer-Encoding" in self.headers or "Expect" in self.headers
                or (post and self._bad_post_headers)
                or (not post and self.headers.get_all("Content-Length", []) not in ([], ["0"]))):
            return self._reject(400)
        host = self.headers.get("Host")
        origins = self.headers.get_all("Origin", [])
        if (host not in self.server.hosts or self.headers.get_all("Host") != [host]
                or ((post or origins) and origins != [f"http://{host}"])):
            return self._reject(403)
        if not post:
            if self.path in self.server.assets:
                self._reply(200, *self.server.assets[self.path])
                return False
            if self.path not in ("/api/snapshot", _TESTS):
                return self._reject(404)
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin-1"), self.server.authorization):
            return self._reject(401)
        return True

    def do_GET(self):
        if not self._allowed():
            return
        if self.path != _TESTS:  # Only an authenticated /api/snapshot counts as somebody looking.
            peek = self.headers.get_all("Dashboard-Peek", [])
            if peek not in ([], ["1"]):
                return self.send_error(400)
            if not peek:  # A peek takes the frame there is: no wake, no wait, no lease, no Orca renewal.
                self.server.sampler.viewed()
        try:
            source = self.server.limits if self.path == _TESTS else self.server.sampler
            body = json.dumps(source.read(), allow_nan=False, separators=(",", ":")).encode()
        except Exception:
            return self.send_error(500)
        self._reply(200, "application/json", body)

    def _body(self, size):
        # The first recv may have already delivered some or all of the body.
        data = bytearray(self.rfile.read())
        while len(data) < size:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(size - len(data))
            if not chunk:
                raise ValueError
            data.extend(chunk)
        if len(data) != size:
            raise ValueError
        if time.monotonic() >= self._deadline:
            raise TimeoutError
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)

    def do_POST(self):
        if self.path not in (_TESTS + "/start", _TESTS + "/cancel"):
            return self.send_error(405)
        if not self._allowed(post=True):
            return
        if self.headers.get_all("Content-Type") != ["application/json"]:
            return self.send_error(415)
        sizes = self.headers.get_all("Content-Length", [])
        if not sizes:
            return self.send_error(411)
        if len(sizes) != 1 or not re.fullmatch("[1-9][0-9]{0,8}", sizes[0]):
            return self.send_error(400)
        if int(sizes[0]) > _MAX_BODY:
            return self.send_error(413)
        try:
            data = self._body(int(sizes[0]))
        except TimeoutError:
            return self.send_error(408)
        except (ValueError, RecursionError):
            return self.send_error(400)
        finally:
            self.connection.settimeout(_TIMEOUT)
        fields = {"case", "request_id"} if self.path.endswith("/start") else {"run_id"}
        if (type(data) is not dict or data.keys() != fields
                or any(type(value) is not str for value in data.values())):
            return self.send_error(400)
        try:
            if "case" in data:
                code, frame = self.server.limits.start(data["case"], data["request_id"])
            else:
                code, frame = self.server.limits.cancel(data["run_id"])
            if frame is None:
                return self.send_error(code)
            body = json.dumps(frame, allow_nan=False, separators=(",", ":")).encode()
        except Exception:
            return self.send_error(500)
        self._reply(code, "application/json", body)


class DashboardServer(ThreadingHTTPServer):
    """Only loopback, fixed assets and a bounded number of readers."""

    daemon_threads = False  # server_close joins the bounded in-flight requests

    def __init__(self, sampler, port):
        self.sampler = sampler
        self.limits = limit_tests.LimitTests()
        self.assets = _assets()
        self._slots = threading.BoundedSemaphore(8)
        token = secrets.token_urlsafe(32)
        self.authorization = f"Bearer {token}".encode()
        super().__init__(("127.0.0.1", port), _Handler)
        self.hosts = {f"{name}:{self.server_port}" for name in ("127.0.0.1", "localhost")}
        if self.server_port == 80:
            self.hosts.update(("127.0.0.1", "localhost"))
        self.url = f"http://127.0.0.1:{self.server_port}/#token={token}"

    def shutdown(self):
        self.limits.request_shutdown()
        super().shutdown()

    def server_close(self):
        try:
            try:
                self.sampler.close()
            finally:
                self.limits.close()
        finally:
            super().server_close()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # Suppress socketserver's default traceback, including parser errors.
        pass


def serve(state_dir, *, port=8765, interval=2.0, session_interval=6.0, orca_cli=None, discovery="auto",
          process_scope="user", agent_rules=None, metadata_interval=30.0, session_sources=None,
          session_labels=(), claude_config_dir=None, codex_home=None, idle_interval=IDLE_SECONDS,
          alert_rules=alerts.DEFAULTS):
    # The main sampler handles Ctrl-C and closes its GPU worker on unwind.
    sampler = Sampler(state_dir, interval, orca_cli, session_interval=session_interval, discovery=discovery,
                      process_scope=process_scope, agent_rules=agent_rules, metadata_interval=metadata_interval,
                      session_sources=session_sources, session_labels=session_labels,
                      claude_config_dir=claude_config_dir, codex_home=codex_home, idle_interval=idle_interval,
                      alert_rules=alert_rules, tell=_tell)
    stopped = threading.Event()
    with DashboardServer(sampler, port) as server:
        def serve_http():
            try:
                # How often the loop looks for a shutdown. A request is accepted at once.
                server.serve_forever(poll_interval=0.5)
            finally:
                stopped.set()
                sampler.stop()

        thread = threading.Thread(target=serve_http, name="dashboard-http")
        thread.start()
        handle_term = (threading.current_thread() is threading.main_thread()
                       and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
        try:
            if handle_term:
                # Follow Ctrl-C's unwind path. Do not take locks from a signal handler.
                signal.signal(signal.SIGTERM, signal.default_int_handler)
            print(f"Open {server.url}", flush=True)
            print("Copy the whole link, including the part after #. Without that part the page shows no data.",
                  flush=True)
            print(f"Session sources: {', '.join(sampler.session_sources)}; "
                  f"labels: {', '.join(sampler.session_labels) or 'none'}", flush=True)
            print(f"Alerts: {alerts.describe(alert_rules)}", flush=True)
            sampler.run(stopped)
        finally:
            try:
                server.shutdown()
                thread.join()
            finally:
                if handle_term:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
