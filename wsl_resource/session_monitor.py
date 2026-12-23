"""Opt-in observations of local Orca agent trees. No discovered PID grants control."""

import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from . import agent_state

SCHEMA = "delta-resource/session-observation-v1"
_CLI_SECONDS = 2.0
_OUTPUT_BYTES = 1024 * 1024
_MAX_ROWS = 64
_MAX_PIDS = 4096
_MAX_ROOTS = 128
_MAX_MEMBERS = 128
_MAX_TOTAL_MEMBERS = 1024
# Cached metadata vouches for an agent root only if it was fetched at least this
# many seconds after the root became one. Orca registers a session a moment after
# its agent starts, so metadata fetched sooner can still name the pane's previous session.
SETTLE = 10.0
_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_AGENTS = {b"codex": "codex", b"claude": "claude", b"gemini": "gemini", b"opencode": "opencode"}
_FIELDS = {
    "agent": ("orcaSessionId", "kind", "agent", "hostId", "paneKey", "worktreeId", "state"),
    "terminal": ("handle", "incarnationId", "executionHostId", "tabId", "leafId",
                 "connected", "agentIdentity", "verdict", "worktreeId"),
}
_ENV_KEYS = {b"ORCA_TERMINAL_HANDLE", b"ORCA_PANE_KEY", b"ORCA_WORKTREE_ID",
             b"ORCA_TERMINAL_INCARNATION_ID", b"ORCA_SESSION_ID", b"ORCA_EXECUTION_HOST_ID"}
_MISSING = object()
_PID_NAME = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True)
class Metadata:
    """One pair of Orca listings, reduced to allowlisted fields. Immutable and reusable.

    status: ok, partial (valid but incomplete or out of scope), error (a query
    failed) or unavailable (no usable CLI). The times mark the start of the fetch.
    """

    agents: tuple = ()
    terminals: tuple = ()
    warnings: tuple = ()
    truncated: bool = False
    status: str = "ok"
    monotonic_ns: int | None = None
    boot_ticks: int | None = None

    def rows(self):
        return self.agents, self.terminals, self.warnings, self.truncated


class QueryOwner:
    """Let one dashboard stop only the metadata client it started, never another process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self.closed = False

    def attach(self, process):
        with self._lock:
            if self.closed:  # Shutdown during Popen. The query's own cleanup kills it.
                raise InterruptedError
            self._process = process

    def detach(self):
        # Detach before any reap, so close() never signals a reused PID.
        with self._lock:
            self._process = None

    def close(self):
        with self._lock:
            self.closed = True
            process = self._process
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass  # The query keeps its own deadline and cleanup path.


def compile_cache_directory():
    """A private Node compile-cache directory for the dashboard's Orca CLI, or None.

    $XDG_CACHE_HOME (if absolute) or ~/.cache, then wsl-resource/orca-cli. The
    base must be this user's and not writable by others. Both created levels are
    real directories owned by this user with mode 0700. Anything else: no cache.
    """
    if os.environ.get("WSL_RESOURCE_ORCA_COMPILE_CACHE") == "0":
        return None
    fd = None
    try:
        base = os.environ.get("XDG_CACHE_HOME", "")
        base = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
        try:
            fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            os.mkdir(base, 0o700)
            fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return None
        for name in ("wsl-resource", "orca-cli"):
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            # Never follow a link. Only a directory this user owns is repaired to 0700.
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                return None
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
        return str(base / "wsl-resource" / "orca-cli")
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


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


def _query(executable, kind, *, seconds=None, cache=None, owner=None):
    # stdout can contain private previews. Never include either stream in a diagnostic.
    env = {k: os.environ[k] for k in ("HOME", "USER", "PATH", "XDG_CONFIG_HOME",
                                      "XDG_STATE_HOME", "XDG_RUNTIME_DIR") if k in os.environ}
    if cache:  # Dashboard only: a private Node compile cache directory.
        env["NODE_COMPILE_CACHE"] = cache
    if owner is not None and owner.closed:
        raise InterruptedError
    deadline = time.monotonic() + (_CLI_SECONDS if seconds is None else seconds)
    proc = subprocess.Popen(
        [executable, kind, "list", "--environment", "local", "--json"],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    data = bytearray()
    try:
        with proc.stdout, selectors.DefaultSelector() as selector:
            if owner is not None:
                owner.attach(proc)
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
            if owner is not None:
                owner.detach()
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("metadata query failed")
    finally:
        if owner is not None:
            owner.detach()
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


def _metadata(executable, kind, **options):
    response = _query(executable, kind, **options)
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
    # The bytes _stream(directory, name).read(limit + 1) returns, read until EOF or
    # limit + 1 bytes, without a buffered file object for each small read.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid procfs entry")
        value = b""
        while len(value) <= limit:
            chunk = os.read(fd, limit + 1 - len(value))
            if not chunk:
                break
            value += chunk
    finally:
        os.close(fd)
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
    # Equivalent to re.fullmatch(rb"[0-9]{1,20}", raw) for the bytes parsed here:
    # bytes.isdigit accepts only ASCII digits and is false when empty.
    if len(raw) <= 20 and raw.isdigit():
        value = int(raw)
        if value < 2**64:
            return value
    return None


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


def _open_pid(parent, name, uid):
    """Open a /proc/PID directory by path, or by name relative to parent, a
    descriptor of /proc. None when uid does not own the opened directory."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    if os.fstat(fd).st_uid != uid:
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
    uid = os.getuid()
    # One descriptor of /proc: the scan and each PID lookup are relative to it,
    # with no path built per PID.
    root = os.open(proc, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(root) as entries:
            count = candidates = 0
            for entry in entries:
                if not _PID_NAME.fullmatch(entry.name):
                    continue
                count += 1
                if count > _MAX_PIDS:
                    raise OverflowError
                pid = int(entry.name)
                try:
                    if entry.stat(follow_symlinks=False).st_uid != uid:
                        continue
                    fd = _open_pid(root, str(pid), uid)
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
                            # None collects readable agents outside every Orca terminal.
                            # No metadata row has that handle.
                            matches[env.get(b"ORCA_TERMINAL_HANDLE") or None].append((item, env))
                    finally:
                        os.close(fd)
                except (ProcessLookupError, FileNotFoundError):
                    continue
    finally:
        os.close(root)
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
    fd = _open_pid(None, proc / str(item.pid), os.getuid())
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


def _observe(row, terminal, census, proc, namespace, boot, limit, fetched=None, roots=None):
    resolved = _resolve(row, terminal, census)
    if not resolved:
        return
    root, env = resolved
    if fetched is not None and not roots.vouches(root, row["terminal_handle"], fetched):
        # Cached metadata fetched before this root had settled cannot vouch for its
        # session. The cache refreshes once when the settle time ends.
        return _gap(row, "metadata_stale", "unavailable")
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


def _client(orca_cli, optional):
    """Resolve afresh for each pair. _MISSING marks an unusable optional client."""
    try:
        executable = _executable(orca_cli)
        if optional and not os.access(executable, os.X_OK):
            return _MISSING
        return executable
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return _MISSING if optional else None


def _fetch(executable, monotonic_ns=None, boot_ticks=None, **options):
    warnings, sources, runtimes = [], {}, []
    truncated = failed = False
    for kind in ("agent", "terminal"):
        if executable is None:
            warnings.append(f"{kind} metadata unavailable or invalid")
            continue
        try:
            rows, complete, cut, runtime = _metadata(executable, kind, **options)
            sources[kind] = tuple(tuple(row.items()) for row in rows)
            runtimes.append(runtime)
            truncated |= cut
            if not complete:
                warnings.append(f"{kind} metadata incomplete or outside local scope")
        except (TimeoutError, subprocess.TimeoutExpired):
            failed = True
            warnings.append(f"{kind} metadata timeout")
        except OverflowError:
            failed = truncated = True
            warnings.append(f"{kind} metadata exceeds output limit")
        except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
            failed = True
            warnings.append(f"{kind} metadata unavailable or invalid")
    if len(runtimes) == 2 and runtimes[0] != runtimes[1]:
        failed = True
        warnings.append("Orca runtime changed between queries")
    status = ("unavailable" if executable is None else "error" if failed
              else "partial" if warnings else "ok")
    return Metadata(sources.get("agent", ()), sources.get("terminal", ()), tuple(warnings),
                    truncated, status, monotonic_ns, boot_ticks)


def fetch_metadata(orca_cli=None, *, optional=False, seconds=None, compile_cache=False, owner=None):
    """Run the two read-only list queries once. probe_sessions(metadata=...) reuses the bundle.

    Returns None when an optional CLI is unusable. A failed query does not raise:
    the bundle's status and fixed warnings describe it. Only the dashboard asks
    for a compile cache, a query budget or an owner that can cancel its client.
    """
    # Start times, so the bundle's age is never understated. Process start
    # times count clock ticks since boot, including any suspended time.
    stamp = time.monotonic_ns()
    ticks = _boot_ticks()
    executable = _client(orca_cli, optional)
    if executable is _MISSING:
        return None
    cache = compile_cache_directory() if compile_cache and executable else None
    return _fetch(executable, stamp, ticks, seconds=seconds, cache=cache, owner=owner)


def _boot_ticks():
    # The clock of /proc start times: ticks since boot, including suspended time.
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 10**9


def _root_keys(census):
    """Candidate agent roots that could belong to an Orca terminal: (pid, start, handle, agent)."""
    processes, _, matches, _ = census
    handles = {item.pid: handle for handle, entries in matches.items() for item, _ in entries}
    roots = []
    for item in processes.values():
        handle = handles.get(item.pid, "")  # "" when the identity was unreadable
        if not item.agent or handle is None:
            continue  # not an agent, or an agent outside every Orca terminal
        try:
            if handle and any(handles.get(pid) == handle for pid in _ancestors(item, processes)):
                continue  # a descendant inside the same terminal's tree
        except ValueError:
            pass
        roots.append((item.pid, item.start, handle, item.agent))
    return roots


class Roots:
    """When each candidate agent root became one, across one cache's observations.

    Cached metadata vouches for a root only if it was fetched at least SETTLE
    seconds after that moment. A root already present in the first census counts
    from its process start. A later root counts from the census that first saw it:
    an agent exec'd in an older shell keeps the shell's start time. Times are boot
    clock ticks, like /proc start times. Only the observing thread uses this.
    """

    def __init__(self):
        self.became = None  # {(pid, start, handle, agent): ticks}, None before the first census
        self.ticks = None  # boot ticks just after the latest census
        self.waiting = {}  # roots the latest observation withheld: tick at which each settles

    def update(self, keys, ticks):
        first, known = self.became is None, self.became or {}
        self.became = {key: known.get(key, key[1] if first else ticks) for key in keys}
        self.ticks = ticks

    def vouches(self, root, handle, fetched):
        key = (root.pid, root.start, handle, root.agent)
        settled = self.became.get(key, self.ticks) + round(SETTLE * os.sysconf("SC_CLK_TCK"))
        if fetched >= settled:
            return True
        self.waiting[key] = settled
        return False


def probe_sessions(previous=None, *, orca_cli=None, proc_root="/proc", optional=False, metadata=None,
                   roots=None, states=None):
    """Take a bounded local observation. Optional discovery returns None without a usable CLI.

    Without metadata, query the CLI now (session commands and recording). With a
    bundle from fetch_metadata, run no CLI and apply every procfs check to the
    current trees. That snapshot adds metadata_monotonic_ns and agent_roots.
    roots is the caller's Roots record across cached observations. Without one,
    every root counts from its process start.

    Fresh metadata with roots (the session commands with local sources): the
    census runs even without an eligible row, so the ledger learns which agent
    roots are inside Orca terminals and when Orca last looked. The snapshot and
    its rows are exactly those of the same observation without roots: fresh
    metadata vouches for every root, as before.

    states: a dict of the caller that receives, by session key, the state
    (agent_state.AgentState) that Orca's list gives for each verified row. A
    session that Orca calls inactive is never verified, so it has none. The
    snapshot itself does not hold it.
    """
    proc = Path(proc_root)
    if metadata is not None:
        return _observation(metadata, previous, proc, _boot(proc), cached=True,
                            roots=Roots() if roots is None else roots, states=states)
    # A missing optional client should cost no procfs work, while explicit
    # session commands still receive a typed gap.
    executable = _client(orca_cli, optional)
    if executable is _MISSING:
        return None
    boot = _boot(proc)
    return _observation(_fetch(executable), previous, proc, boot, roots=roots, states=states)


def _observation(metadata, previous, proc, boot, cached=False, roots=None, states=None):
    warnings = list(metadata.warnings)
    coverage = {"partial": False, "truncated": metadata.truncated, "metadata_complete": True,
                "census_complete": False, "overlap": False, "logical_cpus": os.cpu_count(),
                "clock_ticks_per_second": os.sysconf("SC_CLK_TCK")}
    proposals = list(_proposals([dict(row) for row in metadata.agents],
                                [dict(row) for row in metadata.terminals]))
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
    # A cached observation always takes the census so new or departed agent
    # roots can request fresh metadata. Its snapshot fields still match a fresh
    # observation of the same metadata. A fresh observation with a Roots ledger
    # takes it too, only to update the ledger.
    if eligible or cached or roots is not None:
        try:
            namespace = _namespace(proc / "self/ns/pid")
            census = _census(proc)
            if eligible:
                coverage["census_complete"] = not census[3]
                if census[3]:
                    warnings.append("agent identity unreadable")
        except OverflowError:
            if eligible:
                coverage["truncated"] = True
                warnings.append("process census limit reached")
        except (OSError, ValueError):
            if eligible:
                warnings.append("process census unavailable")
    if not boot:
        warnings.append("boot identity unavailable")
    now = time.monotonic_ns()
    snapshot = {"schema": SCHEMA, "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "monotonic_ns": now, "boot_id": boot, "sessions": sessions,
                "coverage": coverage, "warnings": warnings}
    fetched = None
    if cached:
        # Additive fields. The recorder's protocol filter drops both.
        snapshot["metadata_monotonic_ns"] = metadata.monotonic_ns
        snapshot["agent_roots"] = None
    if roots is not None:
        roots.waiting = {}
        if census is not None:
            keys = _root_keys(census)
            roots.update(keys, _boot_ticks())
            if cached:
                digest = sorted(key[:3] for key in keys)
                snapshot["agent_roots"] = hashlib.sha256(json.dumps(digest).encode()).hexdigest()
    if cached:
        fetched = metadata.boot_ticks or 0  # unknown: vouch for no root
    for row in sessions:
        row["metrics"]["interval_end_monotonic_ns"] = now
    remaining = _MAX_TOTAL_MEMBERS
    for row, t in eligible:
        if census is None:
            _gap(row, "census_incomplete", "unavailable")
        else:
            try:
                _observe(row, t, census, proc, namespace, boot, min(_MAX_MEMBERS, remaining), fetched, roots)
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
    if states is not None:
        for row, (a, _, _) in zip(snapshot["sessions"], proposals):
            state = agent_state.from_orca(a.get("state")) if row["mapping_status"] == "verified" else None
            if state is not None:
                states[row["session_key"]] = state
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


# --------------------------------------------------------------------------
# Merged observations for the session commands (0.9.0): the Orca path above,
# unchanged, plus local session rows (session_sources) from a process census.
# --------------------------------------------------------------------------

# A one-shot status takes two census observations at least this far apart, so local rows have
# CPU rates. The wait overlaps the Orca queries when Orca runs.
STATUS_RATE_SECONDS = 1.0

# Failures of the local tiers (rule 13), worded as the dashboard words them.
LOCAL_FAILURES = {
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
# Expected gaps, as neutral notes (rule 13).
ORCA_ABSENT = "Orca is not installed."
_LOCAL_METRICS = ("cpu_percent_one_core", "cpu_percent_machine", "rss_bytes_sampled_sum", "threads_count",
                  "process_count")


def local_row(row, start, end):
    """One session_sources.LocalRow as a snapshot row. start and end: the monotonic clocks of the
    previous and the current census observation, the interval of the census's CPU rates (start
    is None without a usable previous observation). Labels appear only when the row has them."""
    metrics = dict.fromkeys(_LOCAL_METRICS)
    if row.measured:
        metrics.update(cpu_percent_one_core=row.cpu_percent_one_core,
                       cpu_percent_machine=row.cpu_percent_machine, rss_bytes_sampled_sum=row.rss_bytes,
                       threads_count=row.threads_count, process_count=row.process_count)
    metrics.update(interval_start_monotonic_ns=start, interval_end_monotonic_ns=end,
                   interval_seconds=(end - start) / 1e9 if start is not None else None)
    projected = {
        "session_key": row.key, "instance_key": row.instance_key, "agent": row.agent,
        "source": row.source, "evidence": row.evidence, "mapping_status": row.mapping_status,
        "control_mode": "observe_only", "root": {"pid": row.pid, "start_ticks": row.start_ticks},
        "terminal": row.terminal,
        "age_seconds": None if row.age_seconds is None else round(row.age_seconds, 1),
        "nested_agents": row.nested_agents, "sessions_count": row.sessions_count,
        "reasons": list(row.reasons), "measured": row.measured, "metrics": metrics,
        "missing": {"cpu_percent_one_core": row.missing.cpu_percent_one_core,
                    "rss_bytes": row.missing.rss_bytes, "threads_count": row.missing.threads_count}
        if row.measured else None,
    }
    if row.labels:
        projected["labels"] = {kind: row.labels[kind] for kind in ("directory", "name") if row.labels.get(kind)}
    return projected


class SessionObserver:
    """Observations for `sessions status` and `sessions monitor`.

    sources, labels, claude_config_dir and codex_home as the dashboard's settings
    (session_sources.resolve with auto discovery); at least one local source is required (with
    the Orca source alone the commands call probe_sessions as 0.8.0 did). observe() returns the
    Orca snapshot of probe_sessions (or an empty one when Orca is off or not installed) with two
    additive fields: local_sessions (local_row) and session_discovery (the state of each
    source, root counts, neutral notes and failure sentences, as in dashboard frames). Every
    row, Orca's and local, also has agent_state, as a dashboard row has it.

    Orca is optional with a local source unless orca_cli names it: a missing CLI is then a
    neutral note, not a failure. repeating: a monitor. Its first observation has no CPU rates;
    new agent roots that Orca can report are held as the dashboard holds them (no row that
    turns from local into Orca). A one-shot status instead takes two census observations
    STATUS_RATE_SECONDS apart for rates and holds no root for Orca; only the 3-second settle
    rule applies. Orca's own census, which the hold needs, runs only while the census has an
    agent process of an Orca agent family younger than the hold. Not thread-safe. close()
    releases every kept descriptor.
    """

    def __init__(self, sources=None, labels=(), *, orca_cli=None, claude_config_dir=None, codex_home=None,
                 repeating=False, **local_options):
        from . import session_sources
        self.sources, self.labels = session_sources.resolve(
            "auto", sources, labels, claude_config_dir=claude_config_dir, codex_home=codex_home)
        self.orca = "orca" in self.sources
        if not set(self.sources) & set(session_sources.LOCAL_SOURCES):
            raise ValueError("the session observer needs a local session source")
        if orca_cli is not None and not self.orca:
            raise ValueError("--orca-cli requires the orca session source")
        self.orca_cli = orca_cli
        self.optional = orca_cli is None
        self.repeating = repeating
        self.sleep, self.monotonic = time.sleep, time.monotonic  # fixtures replace these
        self._previous = None  # the latest Orca snapshot, the baseline of its CPU rates
        self._orca_states = {}  # the state that Orca's list gave its verified rows, by session key
        self._listed_ticks = None  # the boot clock tick just before that list was fetched
        self._roots = Roots() if repeating and self.orca else None
        self._latest = self._interval = (None, None)
        self._census = self._sources = None
        from . import process_monitor
        try:
            self._census = process_monitor.Census(scope="user")
            self._sources = session_sources.SessionSources(
                self.sources, labels=self.labels, claude_config_dir=claude_config_dir,
                codex_home=codex_home, **local_options)
        except BaseException:
            self.close()
            raise

    def close(self):
        census, sources = self._census, self._sources
        self._census = self._sources = None
        try:
            if census is not None:
                census.close()
        finally:
            if sources is not None:
                sources.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def observe(self):
        first = self._observe_census()
        view = self._view() if self.repeating else None
        orca, state = self._observe_orca(view)
        if not self.repeating:
            remaining = STATUS_RATE_SECONDS - (self.monotonic() - first)
            if remaining > 0:
                self.sleep(remaining)
            self._observe_census()
            view = self._view()
        try:
            claims, now = self._claims(orca, state), self.monotonic()
            if view is False:  # no recognised agent: constant time, no view
                local = self._sources.observe_census(self._census, claims, now)
            else:
                local = self._sources.observe(view, claims, now)
        except Exception:  # never forward exception text
            local = None
        return self._snapshot(orca, state, local)

    def _view(self):
        """The latest census view, built once per observation: False without a recognised agent
        (no view is built), None after a failed observation."""
        try:
            recognised = self._census.recognised()
            return False if recognised is False else self._census.view() if recognised else None
        except Exception:
            return None

    def _observe_census(self):
        """One census observation; keeps the interval of its CPU rates. Returns the start time."""
        started = self.monotonic()
        try:
            observed = self._census.observe()
            end = observed["monotonic_ns"] if observed.get("boot_id") else None
        except Exception:  # the census released its state; the local tier reports it unavailable
            end = None
        previous = self._latest[1]
        self._interval = (previous if end is not None and previous is not None and previous < end else None, end)
        self._latest = self._interval
        return started

    def _observe_orca(self, view=None):
        if not self.orca:
            return None, "disabled"
        roots, self._orca_states = None, {}
        if self._roots is not None:
            if view and _young_orca_agents(view):
                # A root that Orca may still report: Orca's census runs too, so that the hold
                # knows which roots are in Orca terminals and when Orca last looked.
                roots = self._roots
            else:
                # Nothing to hold, so no census for Orca. A fresh ledger lets a later root count
                # from its own start, as the local tier does.
                self._roots = Roots()
        self._listed_ticks = _boot_ticks()
        current = probe_sessions(self._previous, orca_cli=self.orca_cli, optional=self.optional, roots=roots,
                                 states=self._orca_states)
        self._previous = current
        if current is None:
            return None, "absent"
        usable = current["coverage"].get("metadata_complete") is True and bool(current.get("boot_id"))
        return current, "working" if usable else "failing"

    def _claims(self, orca, state):
        from . import session_sources
        if state != "working":
            return None  # Orca off, not installed or failing: no root is left to it
        claims = session_sources.orca_claims(orca, self._roots, self._orca_states, self._listed_ticks)
        # One-shot: Orca's verified roots keep their Orca rows; no young root is held.
        return claims if self._roots is not None else replace(claims, census_ticks=_boot_ticks())

    def _shell(self):
        """The Orca part of a snapshot when Orca is off or not installed: no row, no warning."""
        return {"schema": SCHEMA, "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "monotonic_ns": time.monotonic_ns(), "boot_id": _boot(Path("/proc")), "sessions": [],
                "coverage": {"partial": False, "truncated": False, "metadata_complete": False,
                             "census_complete": False, "overlap": False, "logical_cpus": os.cpu_count(),
                             "clock_ticks_per_second": os.sysconf("SC_CLK_TCK")},
                "warnings": []}

    def _snapshot(self, orca, state, local):
        from . import session_sources
        snapshot = dict(orca if orca is not None else self._shell())
        if local is not None and local.overlaps:
            # As in the dashboard: an Orca row whose tree overlaps a local row gains nested_overlap.
            marked = []
            for row in snapshot["sessions"]:
                if row["session_key"] in local.overlaps and "nested_overlap" not in row["coverage"]["reasons"]:
                    row = {**row, "coverage": {**row["coverage"], "reasons": list(row["coverage"]["reasons"])}}
                    row["coverage"]["overlap"] = True
                    _gap(row, "nested_overlap")
                marked.append(row)
            snapshot["sessions"] = marked
            snapshot["coverage"] = {**snapshot["coverage"], "overlap": True, "partial": True}
        # The reported states: Orca's words, and where a claude process has a record of its own, the
        # state that session_sources chose between the two, as in the dashboard.
        now_ms = session_sources.wall_ms()
        states = self._orca_states if local is None else {**self._orca_states, **local.orca_states}
        snapshot["sessions"] = [{**row, "agent_state": agent_state.project(states.get(row["session_key"]), now_ms)}
                                for row in snapshot["sessions"]]
        start, end = self._interval
        rows = [] if local is None else [
            {**local_row(row, start, end), "agent_state": agent_state.project(row.agent_state, now_ms)}
            for row in local.rows]
        snapshot["local_sessions"] = rows
        snapshot["session_discovery"] = self._discovery(snapshot, state, local, rows)
        return snapshot

    def _discovery(self, snapshot, state, local, rows):
        from . import session_sources
        enabled = {"orca": self.orca, "claude": "claude" in self.sources, "codex": "codex" in self.sources,
                   "process_tree": "process-tree" in self.sources}
        states = {"orca": state}
        if local is None:
            states.update({name: "failing" if enabled[name] else "disabled"
                           for name in ("claude", "codex", "process_tree")})
        else:
            states.update(local.states)
        counts = Counter({"orca": len(snapshot["sessions"])})
        for row in rows:
            counts[row["source"] if row["source"] != "agent_file" else
                   "codex" if row["evidence"] == "codex_rollout_descriptor" else "claude"] += 1
        codes = {"failed"} if local is None else local.failures
        coverage = sorted({LOCAL_FAILURES[code] for code in codes if code in LOCAL_FAILURES})
        notes = [ORCA_ABSENT] if state == "absent" else []
        roots = None if local is None else dict(local.roots)
        notes.extend(session_sources.root_notes(roots))  # the dashboard's sentences
        if local is None or not local.available:
            status = "partial" if state == "working" else "unavailable"
        else:
            status = "partial" if coverage or state == "failing" else "ok"
        start, end = self._interval
        return {
            "status": status,
            "sources": {name: {"enabled": enabled[name], "state": states[name], "rows": counts[name]}
                        for name in ("orca", "claude", "codex", "process_tree")},
            "rows": len(snapshot["sessions"]) + len(rows), "roots": roots, "labels": list(self.labels),
            "reasons": ["failed"] if local is None else sorted(local.reasons),
            "notes": notes, "coverage": coverage,
            "census_monotonic_ns": end, "interval_start_monotonic_ns": start,
        }


def _young_orca_agents(view):
    """Whether the census view has an agent process of an Orca agent family that is younger than
    the hold (session_sources.ORCA_HOLD_SECONDS). True when ages are unknown."""
    from .session_sources import ORCA_AGENTS, ORCA_HOLD_SECONDS
    hz = view.clock_ticks_per_second
    if not hz or view.boot_ns is None:
        return True
    oldest = view.boot_ns * hz // 10**9 - ORCA_HOLD_SECONDS * hz
    return any(entry.recognition_status == "matched" and entry.agent_label in ORCA_AGENTS
               and entry.start_ticks > oldest for entry in view.entries)


def _reported(row):
    """The cell of a row's reported state: `busy 12m`, `busy` without an age, `other`, `-` for none."""
    reported = row.get("agent_state")
    if reported is None:
        return "-"
    state, age = reported["state"], reported["age_seconds"]
    if age is None or state == agent_state.OTHER:
        return state
    size, unit = next(((size, unit) for size, unit in ((86400, "d"), (3600, "h"), (60, "m")) if age >= size), (1, "s"))
    return f"{state} {int(age // size)}{unit}"


def render_sessions(snapshot):
    """The merged table of SessionObserver: every row names its source, terminal and root PID.
    Only fixed or validated fields; labels only when they were asked for."""
    def show(value, divisor=1, decimals=0):
        return f"{value / divisor:.{decimals}f}" if type(value) in (int, float) else "?"

    discovery = snapshot["session_discovery"]
    enabled = [name.replace("_", "-") for name, item in discovery["sources"].items() if item["enabled"]]
    labels = discovery["labels"]
    lines = [f"Local sessions   {snapshot['timestamp_utc']}   observe only   ? = unknown",
             f"Sources: {', '.join(enabled)}; labels: {', '.join(labels) or 'none'}"]
    table = [("SESSION", "SOURCE", "TERMINAL", "AGENT", "MAPPING", "STATE", "PID", "CPU%/1", "CPU%/VM", "RSS MiB",
              "PROCS", "THREADS", "GPU MiB", "NOTES", *(kind.upper() for kind in labels))]
    for row in snapshot["sessions"]:
        m = row["metrics"]
        notes = [r for r in row["coverage"]["reasons"] if r != "gpu_unattributed"]
        terminal = (row.get("terminal_handle") or "?").removeprefix("term_")
        table.append((
            row["session_key"], "orca", terminal[:8], row["agent"], row["mapping_status"], _reported(row),
            show((row["root"] or {}).get("pid")),
            show(m["cpu_percent_one_core"], decimals=1), show(m["cpu_percent_machine"], decimals=2),
            show(m["rss_bytes_sampled_sum"], 1024**2, 1), show(m["process_count"]),
            show(m["threads_count"]), "?", ", ".join(notes) or "-", *("-" for _ in labels),
        ))
    for row in snapshot["local_sessions"]:
        m = row["metrics"]
        notes = list(row["reasons"])
        if row["sessions_count"] is not None:
            notes = [f"{code} ({row['sessions_count']})" if code == "multiple_sessions" else code for code in notes]
        table.append((
            row["session_key"], row["source"], row["terminal"] or "-", row["agent"], row["mapping_status"],
            _reported(row),
            show(row["root"]["pid"]),
            show(m["cpu_percent_one_core"], decimals=1), show(m["cpu_percent_machine"], decimals=2),
            show(m["rss_bytes_sampled_sum"], 1024**2, 1), show(m["process_count"]),
            show(m["threads_count"]), "?", ", ".join(notes) or "-",
            *((row.get("labels") or {}).get(kind) or "-" for kind in labels),
        ))
    widths = [max(map(len, column)) for column in zip(*table)]
    for cells in table:
        lines.append("  ".join(value.rjust(width) if 6 <= n <= 12 else value.ljust(width)
                               for n, (value, width) in enumerate(zip(cells, widths))).rstrip())
    if len(table) == 1:
        lines.append("No session rows available.")
    lines.extend(discovery["notes"])
    lines.extend(f"Warning: {warning}" for warning in (*snapshot["warnings"], *discovery["coverage"]))
    lines.append("Inclusive process trees may overlap. RSS is sampled. GPU ownership is unknown.")
    lines.append("STATE is what the agent reports about itself and for how long, unchecked. "
                 "background: its turn ended, its own commands still run.")
    return "\n".join(lines)
