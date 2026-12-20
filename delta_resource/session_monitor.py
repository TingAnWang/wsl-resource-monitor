"""Opt-in observations of local Orca agent trees. No discovered PID grants control."""

import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

SCHEMA = "delta-resource/session-observation-v1"
_CLI_SECONDS = 2.0
_OUTPUT_BYTES = 1024 * 1024
_MAX_ROWS = 64
_MAX_PIDS = 4096
_MAX_ROOTS = 128
_MAX_MEMBERS = 128
_MAX_TOTAL_MEMBERS = 1024
_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_AGENTS = {b"codex": "codex", b"claude": "claude", b"gemini": "gemini", b"opencode": "opencode"}
_FIELDS = {
    "agent": ("orcaSessionId", "kind", "agent", "hostId", "paneKey", "worktreeId", "state"),
    "terminal": ("handle", "incarnationId", "executionHostId", "tabId", "leafId",
                 "connected", "agentIdentity", "verdict", "worktreeId"),
}
_ENV_KEYS = {b"ORCA_TERMINAL_HANDLE", b"ORCA_PANE_KEY", b"ORCA_WORKTREE_ID",
             b"ORCA_TERMINAL_INCARNATION_ID", b"ORCA_SESSION_ID", b"ORCA_EXECUTION_HOST_ID"}


def _identifier(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _executable(explicit):
    name = explicit if explicit is not None else os.environ.get("ORCA_CLI_COMMAND")
    if name is None:
        name = Path.home() / ".orca/cli/bin/orca"
    if "/" not in os.fspath(name):
        raise ValueError("expected an Orca CLI path")
    path = Path(name).expanduser().resolve(strict=True)
    reader = Path("/usr/bin/orca")
    if path == reader or (reader.exists() and path.samefile(reader)) or not path.is_file():
        raise ValueError("unsuitable Orca CLI")
    return str(path)


def _query(executable, kind):
    # stdout can contain private previews. Never include either stream in a diagnostic.
    env = {k: os.environ[k] for k in ("HOME", "USER", "PATH", "XDG_CONFIG_HOME",
                                      "XDG_STATE_HOME", "XDG_RUNTIME_DIR") if k in os.environ}
    deadline = time.monotonic() + _CLI_SECONDS
    proc = subprocess.Popen(
        [executable, kind, "list", "--environment", "local", "--json"],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    data = bytearray()
    try:
        with proc.stdout, selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                if len(data) + len(chunk) > _OUTPUT_BYTES:
                    raise OverflowError
                data.extend(chunk)
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("metadata query failed")
    finally:
        if proc.poll() is None:
            # Only this short-lived metadata client, never a discovered process.
            proc.kill()
            proc.wait(timeout=0.25)
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate metadata field")
        return result

    return json.loads(data, object_pairs_hook=unique)


def _metadata(executable, kind):
    response = _query(executable, kind)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError("metadata envelope")
    body = response.get("result")
    entries = body.get(kind + "s") if isinstance(body, dict) else None
    if not isinstance(entries, list):
        raise ValueError("metadata rows")
    scope = body.get("hostScope")
    count = body.get("totalCount", len(entries))
    truncated = (body.get("truncated") is not False or len(entries) > _MAX_ROWS
                 or type(count) is not int or count != len(entries)
                 or bool(body.get("nextCursor")) or bool(response.get("truncated")))
    complete = (not truncated and isinstance(scope, dict) and scope.get("hostIds") == ["local"]
                and scope.get("omittedHostIds") == [])
    rows = []
    for raw in entries[:_MAX_ROWS]:
        if not isinstance(raw, dict):
            complete = False
            continue
        row = {k: raw.get(k) for k in _FIELDS[kind]}
        if any(v is not None and not isinstance(v, bool if k == "connected" else str)
               for k, v in row.items()):
            complete = False
            continue
        rows.append(row)
    meta = response.get("_meta", {})
    if not isinstance(meta, dict) or (meta.get("runtimeId") is not None
                                      and not _identifier(meta["runtimeId"])):
        raise ValueError("metadata scope")
    return rows, complete, truncated, meta.get("runtimeId")


def _pane(terminal):
    tab, leaf = (_identifier(terminal[k]) for k in ("tabId", "leafId"))
    return f"{tab}:{leaf}" if tab and leaf else None


def _proposals(agents, terminals):
    """Match only unique panes and handles. Never fall back to a title or a PID sort."""
    by_pane = defaultdict(list)
    for t in terminals:
        by_pane[_pane(t)].append(t)
    handles = Counter(t["handle"] for t in terminals)
    ids = Counter(a["orcaSessionId"] for a in agents)
    panes = Counter(a["paneKey"] for a in agents)
    for a in agents:
        pane = a["paneKey"]
        matches = by_pane.get(pane, []) if pane else []
        t = matches[0] if len(matches) == 1 else {}
        duplicate = (len(matches) > 1 or (pane and panes[pane] > 1)
                     or (a["orcaSessionId"] and ids[a["orcaSessionId"]] > 1)
                     or (t and handles[t["handle"]] > 1))
        yield a, t, duplicate
    for t in terminals:
        pane = _pane(t)
        if pane and pane not in panes and t["agentIdentity"] in _AGENTS.values():
            yield {}, t, handles[t["handle"]] > 1 or len(by_pane[pane]) > 1


def _new_row(a, t, index, now):
    agent = _identifier(a.get("agent", t.get("agentIdentity"))) or "unknown"
    sid = _identifier(a.get("orcaSessionId"))
    handle = _identifier(t.get("handle"))
    key = f"orca:{sid}" if sid else f"terminal:{handle}" if handle else f"unmapped:{index}"
    return {
        "session_key": key, "instance_key": None, "agent": agent,
        "orca_session_id": sid, "terminal_handle": handle,
        "terminal_incarnation_id": _identifier(t.get("incarnationId")),
        "execution_host_id": _identifier(t.get("executionHostId", a.get("hostId"))),
        "mapping_status": "unmapped", "mapping_source": "orca_metadata",
        "control_mode": "observe_only", "root": None, "members": [],
        "metrics": {
            "interval_start_monotonic_ns": None, "interval_end_monotonic_ns": now,
            "cpu_percent_one_core": None, "cpu_percent_machine": None,
            "cpu_delta_seconds": None, "interval_seconds": None,
            "rss_bytes_sampled_sum": None, "process_count": None,
            "threads_count": None, "gpu_memory_bytes": None,
        },
        "coverage": {
            "partial": False, "truncated": False, "overlap": False, "inclusive": True,
            "cpu_reset": False, "membership_changed": False, "reasons": ["gpu_unattributed"],
        },
    }


def _gap(row, reason, status=None):
    coverage = row["coverage"]
    if reason not in coverage["reasons"]:
        coverage["reasons"].append(reason)
    if reason != "cpu_baseline":
        coverage["partial"] = True
    if status:
        row["mapping_status"] = status


def _check_metadata(row, a, t, duplicate):
    if (a and a["hostId"] != "local") or (t and t["executionHostId"] != "local"):
        return _gap(row, "nonlocal_host", "remote")
    if duplicate:
        return _gap(row, "identity_conflict", "ambiguous")
    if not t or (a and a["kind"] != "terminal"):
        return _gap(row, "pane_unmatched", "unmapped")
    if row["agent"] not in _AGENTS.values():
        return _gap(row, "unsupported_agent", "unmapped")
    if (t["connected"] is not True or t["verdict"] != "live"
            or a.get("state") in ("sleeping", "disconnected", "closed", "offline")):
        return _gap(row, "terminal_inactive", "stale")
    if (not row["terminal_handle"] or (a.get("orcaSessionId") is not None and not row["orca_session_id"])
            or (t["incarnationId"] is not None and not row["terminal_incarnation_id"])
            or t["agentIdentity"] != row["agent"]
            or (a and a["worktreeId"] != t["worktreeId"])):
        return _gap(row, "identity_conflict", "ambiguous")
    return True


@dataclass(frozen=True)
class _Process:
    pid: int
    ppid: int
    start: int
    agent: str | None


def _read(directory, name, limit=8192):
    with _stream(directory, name) as stream:
        value = stream.read(limit + 1)
        if len(value) > limit:
            raise ValueError("procfs entry too large")
        return value


def _stream(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("invalid procfs entry")
    return os.fdopen(fd, "rb")


def _uint(raw):
    if not re.fullmatch(rb"[0-9]{1,20}", raw):
        return None
    value = int(raw)
    return value if value < 2**64 else None


def _stat(directory, pid):
    data = _read(directory, "stat")
    head, _, tail = data.rpartition(b") ")
    ident, _, comm = head.partition(b" (")
    f = tail.split()
    if _uint(ident) != pid or len(f) < 20 or not comm:
        raise ValueError("invalid process stat")
    if f[0] in (b"Z", b"X", b"x"):
        raise ProcessLookupError
    parent, start = _uint(f[1]), _uint(f[19])
    if parent is None or not start or pid == parent:
        raise ValueError("invalid process identity")
    return _Process(pid, parent, start, _AGENTS.get(comm)), f


def _namespace(path, directory=None):
    match = re.fullmatch(r"pid:\[([0-9]{1,20})\]", os.readlink(path, dir_fd=directory))
    if not match or not 0 < int(match[1]) < 2**64:
        raise ValueError("invalid PID namespace")
    return int(match[1])


def _open_pid(proc, pid):
    fd = os.open(proc / str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if os.fstat(fd).st_uid != os.getuid():
        os.close(fd)
        return None
    return fd


def _environment(directory):
    # Inspect recognized roots only. Discard unrelated fields as bytes, without
    # materializing a dictionary of the environment or reading cmdline.
    fields = {}
    pending = b""
    total = 0
    with _stream(directory, "environ") as stream:
        while chunk := stream.read(4096):
            total += len(chunk)
            if total > 128 * 1024:
                raise ValueError("oversize environment")
            *entries, pending = (pending + chunk).split(b"\0")
            for entry in entries:
                key, _, value = entry.partition(b"=")
                if key in _ENV_KEYS:
                    if key in fields or len(value) > 1024:
                        raise ValueError("ambiguous Orca identity")
                    fields[key] = value.decode("utf-8")
    if pending:
        raise ValueError("incomplete environment")
    return fields


def _check_uid(directory):
    uid = str(os.getuid()).encode()
    uids = [l.split()[1:] for l in _read(directory, "status").splitlines() if l.startswith(b"Uid:")]
    if uids != [[uid] * 4]:
        raise ValueError("uid changed")


def _census(proc):
    processes, matches, unreadable = {}, defaultdict(list), set()
    with os.scandir(proc) as entries:
        count = candidates = 0
        for entry in entries:
            if not re.fullmatch(r"[0-9]{1,10}", entry.name):
                continue
            count += 1
            if count > _MAX_PIDS:
                raise OverflowError
            pid = int(entry.name)
            try:
                if entry.stat(follow_symlinks=False).st_uid != os.getuid():
                    continue
                fd = _open_pid(proc, pid)
                if fd is None:
                    continue
                try:
                    item, _ = _stat(fd, pid)
                    processes[pid] = item
                    if item.agent:
                        candidates += 1
                        if candidates > _MAX_ROOTS:
                            raise OverflowError
                        try:
                            _check_uid(fd)
                            env = _environment(fd)
                        except (OSError, ValueError):
                            unreadable.add(item.agent)
                            continue
                        handle = env.get(b"ORCA_TERMINAL_HANDLE")
                        if handle:
                            matches[handle].append((item, env))
                finally:
                    os.close(fd)
            except (ProcessLookupError, FileNotFoundError):
                continue
    children = defaultdict(list)
    for item in processes.values():
        children[item.ppid].append(item)
    return processes, children, matches, unreadable


def _cgroup(directory):
    group = _read(directory, "cgroup").rstrip(b"\n")
    if not group.startswith(b"0::/") or b"\n" in group or b"\0" in group:
        raise ValueError("invalid cgroup")
    return hashlib.sha256(group).hexdigest()


def _sample(proc, item, namespace, expected_env=None):
    fd = _open_pid(proc, item.pid)
    if fd is None:
        raise ValueError("uid changed")
    try:
        if _namespace("ns/pid", fd) != namespace:
            raise ChildProcessError
        group = _cgroup(fd)
        identity, f = _stat(fd, item.pid)
        if identity != item:
            raise ProcessLookupError
        _check_uid(fd)
        if expected_env is not None and _environment(fd) != expected_env:
            raise ValueError("identity changed")
        if (_cgroup(fd) != group or _namespace("ns/pid", fd) != namespace
                or _stat(fd, item.pid)[0] != item or os.fstat(fd).st_uid != os.getuid()):
            raise ProcessLookupError
        user, system, threads = _uint(f[11]), _uint(f[12]), _uint(f[17])
        rss = _uint(f[21]) if len(f) > 21 else None
        cpu = user + system if user is not None and system is not None else None
        rss_bytes = rss * os.sysconf("SC_PAGE_SIZE") if rss is not None else None
        return {
            "pid": item.pid, "start_ticks": item.start, "cgroup_id": group,
            "cpu_ticks": cpu if cpu is not None and cpu < 2**64 else None,
            "threads_count": threads if threads and threads < 2**32 else None,
            "rss_bytes": rss_bytes if rss_bytes is not None and rss_bytes < 2**64 else None,
        }
    finally:
        os.close(fd)


def _ancestors(item, processes):
    seen = {item.pid}
    while item.ppid in processes:
        parent = processes[item.ppid]
        if parent.pid in seen or parent.start > item.start:
            raise ValueError("uncertain ancestry")
        seen.add(parent.pid)
        yield parent.pid
        item = parent


def _resolve(row, terminal, census):
    processes, _, matches, unreadable = census
    if row["agent"] in unreadable:
        return _gap(row, "unreadable_identity", "unavailable")
    candidates = matches.get(row["terminal_handle"], ())
    if not candidates:
        return _gap(row, "no_local_root", "unmapped")
    expected = {
        b"ORCA_PANE_KEY": _pane(terminal), b"ORCA_WORKTREE_ID": terminal["worktreeId"],
        b"ORCA_TERMINAL_INCARNATION_ID": row["terminal_incarnation_id"],
        b"ORCA_SESSION_ID": row["orca_session_id"], b"ORCA_EXECUTION_HOST_ID": "local",
    }
    pids = {item.pid for item, _ in candidates}
    roots = []
    for item, env in candidates:
        if item.agent != row["agent"] or any(k in env and env[k] != v for k, v in expected.items()):
            return _gap(row, "identity_conflict", "ambiguous")
        if not any(pid in pids for pid in _ancestors(item, processes)):
            roots.append((item, env))
    if len(roots) != 1:
        return _gap(row, "multiple_roots", "ambiguous")
    return roots[0]


def _observe(row, terminal, census, proc, namespace, boot, limit):
    resolved = _resolve(row, terminal, census)
    if not resolved:
        return
    root, env = resolved
    members = []
    queue = deque([root])
    seen = set()
    while queue:
        if len(seen) >= limit:
            row["coverage"]["truncated"] = True
            _gap(row, "member_limit")
            break
        item = queue.popleft()
        if item.pid in seen:
            raise ValueError("cyclic ancestry")
        seen.add(item.pid)
        try:
            member = _sample(proc, item, namespace, env if item is root else None)
        except (OSError, ValueError) as exc:
            if item is root:
                raise
            _gap(row, "pid_namespace_mismatch" if isinstance(exc, ChildProcessError) else "member_changed")
            continue  # loss of this parent also invalidates the path to its descendants
        members.append(member)
        for child in census[1].get(item.pid, ()):
            if child.start < item.start:
                _gap(row, "member_changed")
            else:
                queue.append(child)
    if not members:
        return _gap(row, "member_limit", "unavailable")
    if _sample(proc, root, namespace, env)["cgroup_id"] != members[0]["cgroup_id"]:
        raise ProcessLookupError
    identity = {"pid": root.pid, "start_ticks": root.start, "uid": os.getuid(),
                "cgroup_id": members[0]["cgroup_id"], "pid_namespace": namespace}
    binding = [boot, identity, row["session_key"], row["agent"], row["terminal_handle"],
               row["terminal_incarnation_id"], _pane(terminal)]
    row.update(root=identity, members=members, mapping_status="verified",
               mapping_source="orca_pane_and_procfs" if row["orca_session_id"] else "orca_terminal_and_procfs",
               instance_key=hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest())
    metrics = row["metrics"]
    if row["coverage"]["partial"]:
        return  # retain known members, withhold totals when branches are missing
    metrics["process_count"] = len(members)
    for key, field in (("rss_bytes", "rss_bytes_sampled_sum"), ("threads_count", "threads_count")):
        if all(m[key] is not None for m in members) and sum(m[key] for m in members) < 2**64:
            metrics[field] = sum(m[key] for m in members)
        else:
            _gap(row, "missing_counters")


def _ticks(members):
    if not isinstance(members, list) or not 0 < len(members) <= _MAX_MEMBERS:
        return None
    values = {}
    for m in members:
        if not isinstance(m, dict):
            return None
        pid, start, group, cpu = (m.get(k) for k in ("pid", "start_ticks", "cgroup_id", "cpu_ticks"))
        if (type(pid) is not int or pid <= 0 or type(start) is not int or start <= 0
                or not isinstance(group, str) or type(cpu) is not int or not 0 <= cpu < 2**64):
            return None
        values[pid, start, group] = cpu
    return values if len(values) == len(members) else None


def _cpu(row, previous, boot, coverage):
    current = _ticks(row["members"])
    if current is None:
        return _gap(row, "missing_counters")
    if previous is None:
        return _gap(row, "cpu_baseline")
    if (not isinstance(previous, dict) or previous.get("schema") != SCHEMA
            or previous.get("boot_id") != boot or not isinstance(previous.get("sessions"), list)
            or len(previous["sessions"]) > _MAX_ROWS):
        return _gap(row, "instance_changed")
    old = [r for r in previous["sessions"] if isinstance(r, dict) and r.get("session_key") == row["session_key"]]
    if not old:
        return _gap(row, "cpu_baseline")
    if (len(old) != 1 or old[0].get("mapping_status") != "verified"
            or old[0].get("instance_key") != row["instance_key"] or old[0].get("root") != row["root"]):
        return _gap(row, "instance_changed")
    old = old[0]
    metrics = row["metrics"]
    start, end = previous.get("monotonic_ns"), metrics["interval_end_monotonic_ns"]
    prior = previous.get("coverage")
    frequency = coverage["clock_ticks_per_second"]
    if (type(start) is not int or not 0 < start < end < 2**64 or not isinstance(prior, dict)
            or prior.get("clock_ticks_per_second") != frequency):
        return _gap(row, "invalid_interval")
    metrics.update(interval_start_monotonic_ns=start, interval_seconds=(end - start) / 1e9)
    before = _ticks(old.get("members"))
    flags = old.get("coverage")
    if before is None or not isinstance(flags, dict):
        return _gap(row, "partial_baseline")
    changed = current.keys() != before.keys()
    reset = any(current[k] < before[k] for k in current.keys() & before.keys())
    if changed:
        row["coverage"]["membership_changed"] = True
        _gap(row, "membership_changed")
    if reset:
        row["coverage"]["cpu_reset"] = True
        _gap(row, "cpu_reset")
    if changed or reset:
        return
    # A previous interval failure need not poison its otherwise valid endpoint.
    for endpoint in (flags, row["coverage"]):
        reasons = endpoint.get("reasons")
        if (endpoint.get("truncated") is not False or not isinstance(reasons, list)
                or "member_changed" in reasons or "pid_namespace_mismatch" in reasons):
            return _gap(row, "partial_baseline")
    seconds = sum(current[k] - before[k] for k in current) / frequency
    rate = 100 * seconds / metrics["interval_seconds"]
    metrics.update(cpu_delta_seconds=seconds, cpu_percent_one_core=rate)
    count = coverage["logical_cpus"]
    if count and prior.get("logical_cpus") == count:
        metrics["cpu_percent_machine"] = rate / count
    else:
        _gap(row, "cpu_count_unavailable")


def _boot(proc):
    try:
        with (proc / "sys/kernel/random/boot_id").open("rb") as stream:
            return str(UUID(stream.read(64).strip().decode("ascii")))
    except (OSError, ValueError):
        return None


def probe_sessions(previous=None, *, orca_cli=None, proc_root="/proc", optional=False):
    """Take a bounded local observation. Optional discovery returns None without a usable CLI."""
    # Resolve afresh for each pair. A missing optional client should cost no
    # procfs work, while explicit session commands still receive a typed gap.
    try:
        executable = _executable(orca_cli)
        if optional and not os.access(executable, os.X_OK):
            return None
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        if optional:
            return None
        executable = None
    proc, warnings = Path(proc_root), []
    boot = _boot(proc)
    coverage = {"partial": False, "truncated": False, "metadata_complete": True,
                "census_complete": False, "overlap": False, "logical_cpus": os.cpu_count(),
                "clock_ticks_per_second": os.sysconf("SC_CLK_TCK")}
    sources, runtimes = {}, []
    for kind in ("agent", "terminal"):
        if executable is None:
            warnings.append(f"{kind} metadata unavailable or invalid")
            continue
        try:
            rows, complete, truncated, runtime = _metadata(executable, kind)
            sources[kind] = rows
            runtimes.append(runtime)
            coverage["truncated"] |= truncated
            if not complete:
                warnings.append(f"{kind} metadata incomplete or outside local scope")
        except (TimeoutError, subprocess.TimeoutExpired):
            warnings.append(f"{kind} metadata timeout")
        except OverflowError:
            coverage["truncated"] = True
            warnings.append(f"{kind} metadata exceeds output limit")
        except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
            warnings.append(f"{kind} metadata unavailable or invalid")
    if len(runtimes) == 2 and runtimes[0] != runtimes[1]:
        warnings.append("Orca runtime changed between queries")
    proposals = list(_proposals(sources.get("agent", []), sources.get("terminal", [])))
    if len(proposals) > _MAX_ROWS:
        coverage["truncated"] = True
        warnings.append("session row limit reached")
    coverage["metadata_complete"] = not warnings

    sessions, eligible = [], []
    for i, (a, t, duplicate) in enumerate(proposals[:_MAX_ROWS]):
        row = _new_row(a, t, i, None)
        sessions.append(row)
        if not coverage["metadata_complete"]:
            _gap(row, "metadata_incomplete", "unavailable")
        elif not boot:
            _gap(row, "boot_unavailable", "unavailable")
        elif _check_metadata(row, a, t, duplicate):
            eligible.append((row, t))

    census = None
    if eligible:
        try:
            namespace = _namespace(proc / "self/ns/pid")
            census = _census(proc)
            coverage["census_complete"] = not census[3]
            if census[3]:
                warnings.append("agent identity unreadable")
        except OverflowError:
            coverage["truncated"] = True
            warnings.append("process census limit reached")
        except (OSError, ValueError):
            warnings.append("process census unavailable")
    if not boot:
        warnings.append("boot identity unavailable")
    now = time.monotonic_ns()
    snapshot = {"schema": SCHEMA, "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "monotonic_ns": now, "boot_id": boot, "sessions": sessions,
                "coverage": coverage, "warnings": warnings}
    for row in sessions:
        row["metrics"]["interval_end_monotonic_ns"] = now
    remaining = _MAX_TOTAL_MEMBERS
    for row, t in eligible:
        if census is None:
            _gap(row, "census_incomplete", "unavailable")
        else:
            try:
                _observe(row, t, census, proc, namespace, boot, min(_MAX_MEMBERS, remaining))
            except ChildProcessError:
                _gap(row, "pid_namespace_mismatch", "unavailable")
            except (OSError, ValueError):
                _gap(row, "root_changed", "stale")
            remaining -= len(row["members"])

    if boot and _boot(proc) != boot:
        warnings.append("boot identity changed during observation")
        coverage["census_complete"] = False
        snapshot["boot_id"] = None
        snapshot["sessions"] = [_new_row(a, t, i, now)
                                for i, (a, t, _) in enumerate(proposals[:_MAX_ROWS])]
        for row in snapshot["sessions"]:
            _gap(row, "boot_unavailable", "unavailable")
    roots = {r["root"]["pid"]: r for r in snapshot["sessions"] if r["root"]}
    for pid, row in roots.items():
        _cpu(row, previous, boot, coverage)
        try:
            for parent in _ancestors(census[0][pid], census[0]):
                if parent in roots:
                    coverage["overlap"] = True
                    for nested in (roots[parent], row):
                        nested["coverage"]["overlap"] = True
                        _gap(nested, "nested_overlap")
        except ValueError:
            _gap(row, "census_incomplete")
    coverage["partial"] = bool(warnings) or any(r["coverage"]["partial"] for r in snapshot["sessions"])
    coverage["truncated"] |= any(r["coverage"]["truncated"] for r in snapshot["sessions"])
    return snapshot


def render_status(snapshot):
    """Render only fixed or validated fields. Every row includes its observed descendants."""
    def show(value, divisor=1, decimals=0):
        return f"{value / divisor:.{decimals}f}" if type(value) in (int, float) else "?"

    lines = [f"Local Orca   {snapshot['timestamp_utc']}   observe only   ? = unknown"]
    table = [("SESSION", "TERMINAL", "AGENT", "MAPPING", "PID", "CPU%/1", "CPU%/VM",
              "RSS MiB", "PROCS", "THREADS", "GPU MiB", "NOTES")]
    for row in snapshot["sessions"]:
        m = row["metrics"]
        notes = [r for r in row["coverage"]["reasons"] if r != "gpu_unattributed"]
        terminal = (row.get("terminal_handle") or "?").removeprefix("term_")
        table.append((
            row["session_key"], terminal[:8], row["agent"], row["mapping_status"],
            show((row["root"] or {}).get("pid")),
            show(m["cpu_percent_one_core"], decimals=1), show(m["cpu_percent_machine"], decimals=2),
            show(m["rss_bytes_sampled_sum"], 1024**2, 1), show(m["process_count"]),
            show(m["threads_count"]), "?", ", ".join(notes) or "-",
        ))
    widths = [max(map(len, column)) for column in zip(*table)]
    for cells in table:
        lines.append("  ".join(value.rjust(width) if 4 <= n <= 10 else value.ljust(width)
                               for n, (value, width) in enumerate(zip(cells, widths))).rstrip())
    if not snapshot["sessions"]:
        lines.append("No session rows available.")
    lines.extend(f"Warning: {warning}" for warning in snapshot["warnings"])
    lines.append("Inclusive process trees may overlap. RSS is sampled. GPU ownership is unknown.")
    return "\n".join(lines)
