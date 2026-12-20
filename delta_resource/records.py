"""Private, bounded evidence for Linux jobs. Only the JSON files are authoritative."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time


MAX_EVENTS_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 64 * 1024
_MARKER_SPACE = 256
_DOCUMENT_BYTES = 256 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_RUN = "delta-resource/run-v1"
_RECEIPT = "delta-resource/receipt-v1"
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
    temp = ".tmp-" + secrets.token_hex(12)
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


def _replay(directory: int, row: dict) -> None:
    issues = row["record_issues"]
    with _file(directory, "events.jsonl") as fd, os.fdopen(fd, "rb", closefd=False) as stream:
        if os.fstat(fd).st_size > MAX_EVENTS_BYTES:
            raise ValueError("oversized event log")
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


def _history(directory: int, *, strict=False) -> dict:
    row = {"record_issues": [], "lifecycle": "created", "events_truncated": False}
    try:
        _replay(directory, row)
    except (OSError, ValueError) as exc:
        if strict and not isinstance(exc, FileNotFoundError):
            raise
        row["record_issues"].append("missing or unreadable event log")
    return row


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

    section("Outcome", {key: receipt.get(key) for key in (
        "outcome", "payload_exit_code", "wrapper_exit_code", "systemd_result",
        "systemd_exit_code", "systemd_exit_status", "started_at", "finished_at")})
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
        try:
            rebuild_index(self._state_dir)
        except Exception as exc:  # Derived indexing cannot invalidate a successful closeout.
            logging.getLogger(__name__).warning("Run saved, index unavailable (%s)", type(exc).__name__)
        return self.directory / "receipt.json"


def _summary(directory: int, job_id: str, boot_id: str | None) -> dict:
    manifest = _manifest(directory, job_id)
    manifest.pop("stop_dispatch", None)  # Only a replayed result can attest dispatch.
    history = _history(directory)
    row = {**manifest, **history, "record_consistent": True}
    issues = row["record_issues"]
    try:
        receipt = _receipt(directory, job_id)
    except (ValueError, OSError, RecursionError):
        receipt = None
        row["record_consistent"] = False
        issues.append("invalid or unreadable receipt")
    row["receipt"] = receipt
    if receipt is not None:
        conflicts = _conflicts(manifest, history, receipt)
        issues.extend(conflicts)
        row["record_consistent"] = not conflicts
        row["lifecycle"] = "finished"
        row["outcome"] = None if conflicts else receipt["outcome"]
        try:
            with _file(directory, "REPORT.md"):
                pass
        except (OSError, ValueError):
            issues.append("missing or unreadable report")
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


def list_runs(state_dir: Path) -> list[dict]:
    """Return manifest-backed history. Lifecycle events alone cannot prove liveness."""
    boot_id = _boot_id()
    rows = []
    try:
        with _store(state_dir) as root:
            for job_id in os.listdir(root):
                if not _ID.fullmatch(job_id):
                    continue
                try:
                    with _job(root, job_id) as directory:
                        rows.append(_summary(directory, job_id, boot_id))
                except (OSError, ValueError, RecursionError):
                    continue  # No usable manifest. Never synthesize an owned unit.
    except FileNotFoundError:
        pass
    return sorted(rows, key=lambda row: (str(row.get("created_at")), row["job_id"]))


def rebuild_index(state_dir: Path) -> Path:
    """Build a small snapshot of closed jobs. Never open an existing file as SQLite."""
    import sqlite3

    with _store(state_dir) as root:
        fcntl.flock(root, fcntl.LOCK_EX)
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
    return Path(state_dir) / "index.sqlite3"
