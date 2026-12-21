"""Private, bounded evidence for Linux jobs. Only the JSON files are authoritative."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from threading import Lock
import time
from typing import NamedTuple


MAX_EVENTS_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 64 * 1024
_CACHE_MIN_BYTES = 8 * 1024
_MARKER_SPACE = 256
_DOCUMENT_BYTES = 256 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_RUN = "delta-resource/run-v1"
_RECEIPT = "delta-resource/receipt-v1"
_GENERATION = "delta-resource/index-generation-v1"
_GENERATION_FILE = "index.generation.json"
_IDENTITY = ("unit", "invocation_id", "cgroup_path", "cgroup_inode", "aggregate_invocation_id")
_SENSITIVE = re.compile(
    r"(?:^|_)(?:env|environment|environ|argv|args|arguments|cmdline|command|command_line|"
    r"stdin|stdout|stderr|credentials?|secrets?|token|api_?key|private_?key|access_?key|"
    r"password|passwd|passphrase|auth|authorization|cookies?)(?:$|_)", re.I
)
_SECRET_TEXT = re.compile(
    r"(?i)\b(?:bearer\s+\S+|(?:[\w-]*(?:password|passwd|token|secret|api[_-]?key))"
    r"(?:\s*[:=]\s*|\s+)\S+)|://[^/\s]+@"
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def default_state_dir() -> Path:
    """Select one store without creating, merging or relocating any records."""
    current = os.environ.get("WSL_RESOURCE_STATE_DIR")
    previous = os.environ.get("DELTA_RESOURCE_STATE_DIR")
    if current or previous:
        try:
            selected = Path(current or previous).expanduser()
            if current and previous and selected.absolute() != Path(previous).expanduser().absolute():
                raise ValueError("WSL_RESOURCE_STATE_DIR and DELTA_RESOURCE_STATE_DIR conflict. "
                                 "Unset one or set both to the same directory.")
        except RuntimeError as error:
            raise ValueError("Cannot expand the configured state directory. "
                             "Set WSL_RESOURCE_STATE_DIR to an absolute Linux path.") from error
        return selected
    home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    preferred, legacy = home / "wsl-resource", home / "delta-resource"
    # Count dangling links as occupied. The store's normal no-follow walk
    # still validates the selected directory before any read or write.
    if not legacy.exists(follow_symlinks=False):
        return preferred
    if preferred.exists(follow_symlinks=False):
        raise ValueError("Both wsl-resource and delta-resource state directories exist. "
                         "Set WSL_RESOURCE_STATE_DIR explicitly to choose one.")
    return legacy


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _job_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid job ID")
    return value


def _clean(value):
    """Guard against accidental dumps. Callers must still provide safe descriptions."""
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("evidence keys must be strings")
        if "PATH" in value and ("HOME" in value or "USER" in value):
            raise ValueError("process environments are not evidence")
        return {k: _clean(v) for k, v in value.items()
                if not _SENSITIVE.search(_CAMEL_BOUNDARY.sub("_", k).replace("-", "_").replace(".", "_"))}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, str) and _SECRET_TEXT.search(value):
        return "[redacted]"
    return value


def _json(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False,
                       separators=(",", ":")) + "\n").encode()


def _document(data: dict, job_id: str, schema: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError("expected an evidence object")
    if data.get("job_id") != job_id or data.get("schema") != schema:
        raise ValueError("evidence identity or schema mismatch")
    if data.get("parent_id") is not None and _job_id(data["parent_id"]) == job_id:
        raise ValueError("job cannot be its own parent")
    if schema == _RUN and not isinstance(data.get("host", {}), dict):
        raise ValueError("invalid host identity")
    for key in (("profile", "created_at") if schema == _RUN else ("finished_at",)):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError(f"invalid evidence field {key}")
    if schema == _RECEIPT and (not isinstance(data.get("outcome"), str) or not data["outcome"]):
        raise ValueError("receipt needs an outcome")
    if len(_json(data)) > _DOCUMENT_BYTES:
        raise ValueError("evidence document too large")
    return data


def _conflicts(manifest: dict, history: dict, receipt: dict) -> list[str]:
    """Compare only overlapping observations. A failed launch may have no start."""
    start = history.get("unit_started", {})
    issues = []
    for key in _IDENTITY:
        observed, final = start.get(key), receipt.get(key)
        if observed is not None and final is not None:
            if type(observed) is not type(final) or observed != final:
                issues.append(f"start/receipt identity conflict for {key}")
    if receipt.get("requested_limits") != manifest.get("requested_limits"):
        issues.append("receipt does not match the assignment budget")
    return issues


def _private(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("use an owner-only WSL Resource Monitor state directory and files")


@contextmanager
def _store(state_dir: Path, *, create=False):
    """Walk from / without following even an intermediate symlink."""
    root = Path(state_dir).absolute()
    if ".." in root.parts or root == Path("/"):
        raise ValueError("unsafe state directory")
    fd = os.open("/", _DIR)
    try:
        for part in root.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        _private(fd)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _job(root: int, job_id: str, *, create=False, write=False):
    _job_id(job_id)
    if create:
        os.mkdir(job_id, 0o700, dir_fd=root)
        os.fsync(root)
    fd = os.open(job_id, _DIR, dir_fd=root)
    try:
        _private(fd)
        fcntl.flock(fd, fcntl.LOCK_EX if write or create else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(directory: int, name: str, flags=os.O_RDONLY):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected a regular evidence file with one link")
        _private(fd)
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str, limit: int) -> bytes:
    with _file(directory, name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("oversized evidence file")
        return data


def _manifest(directory: int, job_id: str) -> dict:
    raw = _read(directory, "manifest.json", _DOCUMENT_BYTES)
    return _document(json.loads(raw), job_id, _RUN)


def _receipt(directory: int, job_id: str) -> dict | None:
    try:
        raw = _read(directory, "receipt.json", _DOCUMENT_BYTES)
    except FileNotFoundError:
        return None
    return _document(json.loads(raw), job_id, _RECEIPT)


def _write(fd: int, data: bytes) -> None:
    while data:
        count = os.write(fd, data)
        if not count:
            raise OSError("short evidence write")
        data = data[count:]
    os.fsync(fd)


def _publish(directory: int, name: str, data: bytes) -> None:
    """Call under the directory lock. Never open a target for in-place updates."""
    temp = ".tmp-" + os.urandom(12).hex()  # What secrets.token_hex(12) returns, without its imports.
    created = False
    try:
        with _file(directory, temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY) as fd:
            created = True
            os.fchmod(fd, 0o400)
            _write(fd, data)
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        created = False
        os.fsync(directory)
    finally:
        if created:
            os.unlink(temp, dir_fd=directory)


def _event_line(kind: str, data: dict) -> bytes:
    return _json({"timestamp_utc": _now(), "monotonic_ns": time.monotonic_ns(),
                  "kind": kind, "data": data})


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite measurement")
    return number


def _append(directory: int, kind: str, data: dict) -> None:
    with _file(directory, "events.jsonl", os.O_APPEND | os.O_RDWR) as fd:
        size = os.fstat(fd).st_size
        tail = os.pread(fd, _MARKER_SPACE, max(0, size - _MARKER_SPACE))
        if tail.endswith(b"\n"):
            last = tail.split(b"\n")[-2]
            if b'"kind":"events_truncated"' in last:
                try:
                    if json.loads(last)["kind"] == "events_truncated":
                        return
                except (KeyError, TypeError, ValueError):
                    pass
        # Preserve a torn last write as evidence and isolate it from the next event.
        prefix = b"\n" if size and not tail.endswith(b"\n") else b""
        line = _event_line(kind, data)
        if len(line) > MAX_EVENT_BYTES:
            line = _event_line("event_truncated", {"kind": kind, "bytes": len(line)})
        if size + len(prefix) + len(line) > MAX_EVENTS_BYTES - _MARKER_SPACE:
            line = _event_line("events_truncated", {"limit_bytes": MAX_EVENTS_BYTES})
        if size + len(prefix) + len(line) > MAX_EVENTS_BYTES:
            raise ValueError("damaged or oversized event log")
        _write(fd, prefix + line)


def _replay(stream, row: dict) -> None:
    issues = row["record_issues"]
    for line in stream:
        try:
            if not line.endswith(b"\n") or len(line) > MAX_EVENT_BYTES:
                raise ValueError
            event = json.loads(line.decode("utf-8"), parse_constant=_finite, parse_float=_finite)
            if b"\\u" in line:
                # JSON escapes can introduce lone surrogates even in valid UTF-8.
                _json(event)
            kind, data = event["kind"], event["data"]
            if (not isinstance(kind, str) or not isinstance(data, dict)
                    or not isinstance(event["timestamp_utc"], str)):
                raise ValueError
            row["last_event_at"] = event["timestamp_utc"]
        except (KeyError, TypeError, ValueError, RecursionError):
            if "invalid or interrupted event" not in issues:
                issues.append("invalid or interrupted event")
            continue
        row["last_event"] = kind
        if kind == "unit_started":
            if data.get("invocation_id") != row.get("invocation_id"):
                row.pop("stop_dispatch", None)
            row["unit_started"] = data
            for key in (*_IDENTITY, "effective_limits"):
                row[key] = data.get(key)
            row["lifecycle"] = kind
        elif kind == "sample":
            row["sample"] = data
        elif kind == "stop_dispatch":
            invocation = row.get("invocation_id")
            source = data.get("source")
            if (isinstance(invocation, str) and invocation.strip()
                    and data.get("invocation_id") == invocation
                    and isinstance(source, str) and source.strip()
                    and data.get("status") in ("accepted", "failed", "uncertain")):
                row["stop_dispatch"] = data
        elif kind in ("stop_requested", "finished"):
            if kind == "stop_requested":
                row.pop("stop_dispatch", None)
            row["lifecycle"] = kind
        elif kind in ("event_truncated", "events_truncated"):
            row["events_truncated"] = True
            if kind not in issues:
                issues.append(kind)


def _weight(value):
    """Charge the parsed JSON tree, conservatively counting shared values twice."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(sys.getsizeof(k) + _weight(v) for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        size += sum(_weight(v) for v in value)
    return size


class _HistoryKey(NamedTuple):
    log_bytes: int
    job_identity: tuple
    event_stamp: tuple
    digest: bytes
    line_limit: int


class _HistoryEntry(NamedTuple):
    key: _HistoryKey
    history: dict
    weight: int


class HistoryCache:
    """Bounded per-observer memo of completed event summaries, never job authority.

    Charge the retained JSON tree and validation key. The entry count separately
    bounds fixed bookkeeping. Prefer longer logs: an LRU can miss every time
    when a repeated full scan exceeds capacity by even one record.
    """

    def __init__(self, *, max_entries=128, max_bytes=4 * 1024 * 1024):
        if any(type(limit) is not int or limit < 0 for limit in (max_entries, max_bytes)):
            raise ValueError("history cache limits must be nonnegative integers")
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._entries = {}
        self._bytes = 0
        self._lock = Lock()

    def _remove(self, job_id):
        entry = self._entries.pop(job_id, None)
        if entry is not None:
            self._bytes -= entry.weight

    def _eligible(self, job_id, length):
        with self._lock:
            if length < _CACHE_MIN_BYTES or not self._max_entries or not self._max_bytes:
                self._remove(job_id)
                return False
            return (job_id in self._entries or len(self._entries) < self._max_entries
                    or length > min(entry.key.log_bytes for entry in self._entries.values()))

    def _get(self, job_id, key):
        with self._lock:
            entry = self._entries.get(job_id)
            if entry is None or entry.key != key:
                self._remove(job_id)
                return None
        try:
            return deepcopy(entry.history)
        except RecursionError:
            return None

    def _retain(self, rows):
        with self._lock:
            if not self._entries:
                return
            keep = (row["job_id"] for row in rows if row["receipt"] and not row["record_issues"])
            for job_id in self._entries.keys() - keep:
                self._remove(job_id)

    def _remember(self, job_id, key, history):
        # Never share a mutable object with a caller. Only JSON data is retained.
        try:
            saved = deepcopy(history)
            size = _weight(_HistoryEntry(key, saved, 0)) + sys.getsizeof(job_id)
        except RecursionError:
            return  # A valid deeply nested event may exceed the copy recursion limit.
        if size > self._max_bytes:
            return
        with self._lock:
            self._remove(job_id)
            if len(self._entries) >= self._max_entries or self._bytes + size > self._max_bytes:
                smaller = [(e.key.log_bytes, name) for name, e in self._entries.items()
                           if e.key.log_bytes < key.log_bytes]
                if not smaller or self._bytes + size - sum(
                        self._entries[name].weight for _, name in smaller) > self._max_bytes:
                    return
                for _, name in sorted(smaller):
                    self._remove(name)
                    if self._bytes + size <= self._max_bytes:
                        break
            self._entries[job_id] = _HistoryEntry(key, saved, size)
            self._bytes += size


def sha256(data):
    # Only the history cache hashes. A supervisor never needs hashlib.
    from hashlib import sha256 as digest
    return digest(data)


def _stamp(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise PermissionError("expected a private single-link event log")
    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_history(directory, *, strict=False, cache=None, job_id=None):
    """Parse once under the job lock. Return a candidate key only on a stable miss."""
    row = {"record_issues": [], "lifecycle": "created", "events_truncated": False}
    key = None
    try:
        with _file(directory, "events.jsonl") as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            info = os.fstat(fd)
            if info.st_size > MAX_EVENTS_BYTES:
                raise ValueError("oversized event log")
            if cache is None or not cache._eligible(job_id, info.st_size):
                _replay(stream, row)
            else:
                # Digest and parse the same bounded bytes. Recheck the open file
                # and its directory entry to reject changes during the read.
                stamp = _stamp(info)
                data = stream.read(info.st_size + 1)
                digest = sha256(data).digest()
                if (len(data) != info.st_size or _stamp(os.fstat(fd)) != stamp
                        or _stamp(os.stat("events.jsonl", dir_fd=directory, follow_symlinks=False)) != stamp):
                    raise ValueError("event log changed during read")
                job = os.fstat(directory)
                key = _HistoryKey(info.st_size, (job.st_dev, job.st_ino), stamp, digest, MAX_EVENT_BYTES)
                hit = cache._get(job_id, key)
                if hit is not None:
                    return hit, None
                _replay(BytesIO(data), row)
    except (OSError, ValueError) as exc:
        if strict and not isinstance(exc, FileNotFoundError):
            raise
        row["record_issues"].append("missing or unreadable event log")
    return row, key


def _history(directory: int, *, strict=False) -> dict:
    return _read_history(directory, strict=strict)[0]


def _report(manifest: dict, receipt: dict, history: dict) -> bytes:
    # Indented code blocks keep labels, task descriptions and diagnostics literal.
    lines = [f"# WSL Resource Monitor run {manifest['job_id']}", ""]

    def section(title, value):
        lines.extend([f"## {title}", ""])
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)
        if len(text.encode()) > 64 * 1024:
            lines.append("Section exceeds 64 KiB. See the JSON evidence for details.")
        else:
            lines.extend("    " + line for line in text.split("\n"))
        lines.append("")

    def number(source, key):
        value = source.get(key) if isinstance(source, dict) else None
        return str(value) if type(value) in (int, float) else "unknown"

    section("Outcome", {**{key: receipt.get(key) for key in (
        "outcome", "payload_exit_code", "wrapper_exit_code", "systemd_result",
        "systemd_exit_code", "systemd_exit_status", "started_at", "finished_at")},
        # Receipts before 0.8.0 do not say how a stop ended the job.
        "stop_enforcement": receipt.get("stop_enforcement", "unknown")})
    lines.extend(["## Job limits and sampled peaks", "",
                  "| Resource | Requested | Verified | Sampled peak |", "|---|---:|---:|---:|"])
    for label, limit, sample in (
        ("CPU (% of one CPU)", "cpu_percent", "cpu_percent_one_core_sampled"),
        ("Memory (bytes)", "memory_max_bytes", "memory_bytes_sampled"),
        ("Swap (bytes)", "memory_swap_max_bytes", "swap_bytes_sampled"),
        ("Tasks", "tasks_max", "tasks_sampled"),
    ):
        requested = number(manifest.get("requested_limits"), limit)
        verified = number(receipt.get("verified_limits"), limit)
        observed = number(receipt.get("peak_usage"), sample)
        lines.append(f"| {label} | {requested} | {verified} | {observed} |")
    lines.append("")
    section("Assignment and provenance", {k: v for k, v in manifest.items() if k != "requested_limits"})
    section("Invocation", {key: receipt.get(key) for key in _IDENTITY})
    section("Requested budget", manifest.get("requested_limits"))
    section("Verified enforcement", receipt.get("verified_limits"))
    section("Observed usage", receipt.get("peak_usage"))
    section("Last kernel counters", {key: receipt.get(key) for key in ("last_cpu_stat", "last_memory_events")})
    lines.extend([
        "Sampled peaks can miss bursts. A kernel high-water mark covers its measurement window.",
        "CPU percentages use one logical CPU as 100%. Tasks include threads.",
        "GPU visibility is cooperative. Device readings cannot establish a per-job VRAM quota.",
        "A null reading means unknown.", "",
    ])
    section("Warnings and unknowns", {
        "warnings": receipt.get("warnings"), "unknowns": receipt.get("unknowns"),
        "record_issues": history["record_issues"],
        "last_sample_reasons": history.get("sample", {}).get("unavailable"),
    })
    lines.append("See [manifest](manifest.json), [event log](events.jsonl) and [receipt](receipt.json).")
    return ("\n".join(lines) + "\n").encode()


@dataclass(frozen=True)
class RunRecord:
    _state_dir: Path
    job_id: str

    @property
    def directory(self) -> Path:
        return self._state_dir / _job_id(self.job_id)

    @classmethod
    def create(cls, state_dir: Path, manifest: dict) -> "RunRecord":
        job_id = _job_id(manifest.get("job_id"))
        initial = {"schema": _RUN, "created_at": _now(), **_clean(manifest)}
        _document(initial, job_id, _RUN)
        record = cls(Path(state_dir).absolute(), job_id)
        with _store(record._state_dir, create=True) as root, _job(root, job_id, create=True) as directory:
            with _file(directory, "events.jsonl", os.O_CREAT | os.O_EXCL | os.O_WRONLY):
                pass
            _publish(directory, "manifest.json", _json(initial))
        return record

    @classmethod
    def open(cls, state_dir: Path, job_id: str) -> "RunRecord":
        record = cls(Path(state_dir).absolute(), _job_id(job_id))
        with _store(record._state_dir) as root, _job(root, job_id) as directory:
            _manifest(directory, job_id)
            for name in ("events.jsonl", "receipt.json", "REPORT.md"):
                try:
                    with _file(directory, name):
                        pass
                except FileNotFoundError:
                    pass  # A reader can still inspect incomplete evidence.
        return record

    def event(self, kind: str, data: dict) -> None:
        """Append subject to both size caps. A normal return cannot confirm persistence."""
        if not isinstance(kind, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", kind):
            raise ValueError("invalid event kind")
        if kind in ("event_truncated", "events_truncated") or not isinstance(data, dict):
            raise ValueError("reserved event kind or invalid data")
        with _store(self._state_dir) as root, _job(root, self.job_id, write=True) as directory:
            _manifest(directory, self.job_id)
            if _receipt(directory, self.job_id) is not None:
                raise FileExistsError("job already finalized")
            _append(directory, kind, _clean(data))

    def finish(self, receipt: dict) -> Path:
        """Commit the receipt once. A retry can repair missing derived artifacts."""
        with _store(self._state_dir) as root, _job(root, self.job_id, write=True) as directory:
            manifest = _manifest(directory, self.job_id)
            previous = _receipt(directory, self.job_id)
            final = {
                "schema": _RECEIPT, "job_id": self.job_id,
                "finished_at": previous.get("finished_at") if previous else _now(),
                "requested_limits": manifest.get("requested_limits"),
                "evidence_files": ["manifest.json", "events.jsonl", "receipt.json", "REPORT.md"],
                **_clean(receipt),
            }
            _document(final, self.job_id, _RECEIPT)
            if previous is not None and _json(previous) != _json(final):
                raise FileExistsError("conflicting final receipt")
            history = _history(directory, strict=True)
            if conflicts := _conflicts(manifest, history, final):
                raise ValueError(", ".join(conflicts))
            try:
                with _file(directory, "REPORT.md"):
                    if previous is None:
                        raise FileExistsError("orphaned report")
            except FileNotFoundError:
                if previous is None:
                    _publish(directory, "receipt.json", _json(final))
                _publish(directory, "REPORT.md", _report(manifest, final, history))
        # Every scan of the store that begins after this point sees the receipt.
        published = time.monotonic_ns()
        try:
            rebuild_index(self._state_dir, since=published)
        except Exception as exc:  # Derived indexing cannot invalidate a successful closeout.
            import logging  # Only on this failure path; a supervisor does not otherwise need it.
            logging.getLogger(__name__).warning("Run saved, index unavailable (%s)", type(exc).__name__)
        return self.directory / "receipt.json"


def _summary(directory: int, job_id: str, boot_id: str | None, *, cache=None) -> dict:
    manifest = _manifest(directory, job_id)
    manifest.pop("stop_dispatch", None)  # Only a replayed result can attest dispatch.
    invalid_receipt = False
    try:
        receipt = _receipt(directory, job_id)
    except (ValueError, OSError, RecursionError):
        receipt = None
        invalid_receipt = True
    report_present = False
    if receipt is not None:
        try:
            with _file(directory, "REPORT.md"):
                report_present = True
        except (OSError, ValueError):
            report_present = False
    history, key = _read_history(directory, cache=cache if report_present else None, job_id=job_id)
    row = {**manifest, **history, "record_consistent": not invalid_receipt}
    issues = row["record_issues"]
    if invalid_receipt:
        issues.append("invalid or unreadable receipt")
    row["receipt"] = receipt
    if receipt is not None:
        conflicts = _conflicts(manifest, history, receipt)
        issues.extend(conflicts)
        row["record_consistent"] = not conflicts
        row["lifecycle"] = "finished"
        row["outcome"] = None if conflicts else receipt["outcome"]
        if not report_present:
            issues.append("missing or unreadable report")
        if key is not None and not issues and history.get("last_event") == "finished":
            cache._remember(job_id, key, history)
    else:
        host = manifest.get("host")
        original = manifest.get("boot_id") or (host.get("boot_id") if isinstance(host, dict) else None)
        if original and boot_id and original != boot_id:
            row["lifecycle"] = "stale"
            issues.append("different boot, no receipt")
        elif row["lifecycle"] == "finished" or (issues and row["lifecycle"] != "stop_requested"):
            if row["lifecycle"] == "finished":
                issues.append("finished event without receipt")
            row["lifecycle"] = "incomplete"
    return row


def stop_timing(state_dir: Path, job_id: str, invocation_id: str) -> tuple[int, int | None] | None:
    """Monotonic times from the job's event log: its unit_started event for this invocation and
    the earliest stop_requested event for it (any source, whatever its dispatch result), or
    None for no request. Return None if the log is unreadable, damaged or has no such start:
    a missing request could then be earlier than any found. The events' monotonic_ns use
    CLOCK_MONOTONIC, so they compare across the launcher and stop processes of one boot."""
    started = requested = None
    try:
        with _store(state_dir) as root, _job(root, job_id) as directory, \
                _file(directory, "events.jsonl") as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            if os.fstat(fd).st_size > MAX_EVENTS_BYTES:
                return None
            for line in stream:
                event = json.loads(line.decode("utf-8"), parse_constant=_finite, parse_float=_finite)
                kind, data, stamp = event["kind"], event["data"], event.get("monotonic_ns")
                if kind in ("event_truncated", "events_truncated"):
                    return None
                if kind not in ("unit_started", "stop_requested") or data.get("invocation_id") != invocation_id:
                    continue
                if type(stamp) is not int or stamp < 0:
                    return None
                if kind == "unit_started":
                    started = stamp if started is None else started
                elif requested is None or stamp < requested:
                    requested = stamp
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    return None if started is None else (started, requested)


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def read_run(state_dir: Path, job_id: str) -> dict:
    """Read one manifest-backed row without listing the store or locking siblings."""
    _job_id(job_id)
    with _store(state_dir) as root, _job(root, job_id) as directory:
        return _summary(directory, job_id, _boot_id())


def list_runs(state_dir: Path, *, cache: HistoryCache | None = None) -> list[dict]:
    """Enumerate every record. Optional reuse applies only to closed event parsing."""
    boot_id = _boot_id()
    rows = []
    try:
        with _store(state_dir) as root:
            for job_id in os.listdir(root):
                if not _ID.fullmatch(job_id):
                    continue
                try:
                    with _job(root, job_id) as directory:
                        rows.append(_summary(directory, job_id, boot_id, cache=cache))
                except (OSError, ValueError, RecursionError):
                    continue  # No usable manifest. Never synthesize an owned unit.
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if cache is not None:
            cache._retain(())
        raise
    if cache is not None:
        cache._retain(rows)
    return sorted(rows, key=lambda row: (str(row.get("created_at")), row["job_id"]))


def _index_covers(root: int, since: int) -> bool:
    """True only if a valid marker says the index on disk came from a scan of this store
    that began after `since` (CLOCK_MONOTONIC nanoseconds) in this boot."""
    boot = _boot_id()
    try:
        marker = json.loads(_read(root, _GENERATION_FILE, 1024))
        with _file(root, "index.sqlite3") as fd:
            index = os.fstat(fd)
    except (OSError, ValueError, RecursionError):
        return False
    return (boot is not None and isinstance(marker, dict)
            and marker.get("schema") == _GENERATION and marker.get("boot_id") == boot
            and type(marker.get("scan_started_ns")) is int and marker["scan_started_ns"] > since
            and marker.get("index_inode") == index.st_ino and marker.get("index_bytes") == index.st_size)


def rebuild_index(state_dir: Path, *, since: int | None = None) -> Path:
    """Build a small snapshot of closed jobs. Never open an existing file as SQLite.

    With `since`, a CLOCK_MONOTONIC time taken after a receipt was published, skip the work
    when the index on disk came from a scan that began later in this boot: it lists that
    receipt already, so simultaneous closeouts share a few rebuilds. A missing, malformed,
    stale or other-boot generation marker, or an index other than the one it describes,
    means a full rebuild. Rebuilds are serialized by the store lock, so a later index never
    lists less than an earlier one.
    """
    import sqlite3

    with _store(state_dir) as root:
        fcntl.flock(root, fcntl.LOCK_EX)
        if since is not None and _index_covers(root, since):
            return Path(state_dir) / "index.sqlite3"
        started = time.monotonic_ns()
        try:
            with _file(root, "index.sqlite3"):
                pass
        except FileNotFoundError:
            pass
        database = sqlite3.connect(":memory:")
        try:
            database.execute("CREATE TABLE runs(job_id TEXT PRIMARY KEY, parent_id TEXT, "
                             "profile TEXT, created_at TEXT, finished_at TEXT, outcome TEXT)")
            database.execute("CREATE INDEX children ON runs(parent_id)")
            for job_id in os.listdir(root):
                if not _ID.fullmatch(job_id):
                    continue
                try:
                    with _job(root, job_id) as directory:
                        final = _receipt(directory, job_id)
                        if final is None:
                            continue
                        initial = _manifest(directory, job_id)
                except (OSError, ValueError, RecursionError):
                    continue
                database.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)", (
                    job_id, initial.get("parent_id"), initial.get("profile"),
                    initial.get("created_at"), final.get("finished_at"), final.get("outcome")))
            database.commit()
            _publish(root, "index.sqlite3", database.serialize())
        except sqlite3.Error as exc:
            raise RuntimeError("cannot build the run index") from exc
        finally:
            database.close()
        try:
            # Written after the index: if this fails, the older marker no longer matches it.
            with _file(root, "index.sqlite3") as fd:
                index = os.fstat(fd)
            _publish(root, _GENERATION_FILE, _json({
                "schema": _GENERATION, "boot_id": _boot_id(), "scan_started_ns": started,
                "index_inode": index.st_ino, "index_bytes": index.st_size}))
        except (OSError, ValueError) as exc:
            import logging
            logging.getLogger(__name__).warning("Index saved, generation marker unavailable (%s)",
                                                type(exc).__name__)
    return Path(state_dir) / "index.sqlite3"
