"""Session identity from an agent's own evidence, for agent roots found without Orca.

Pure with respect to the census. Every lookup takes a *root*: any object with the
attributes ``pid``, ``start_ticks`` (field 22 of ``/proc/PID/stat``, as the census
verified it), ``agent`` (``"claude"``, ``"codex"``, ...) and ``age_seconds`` (process
age from the boot clock). An optional ``pid_namespace`` attribute (the inode of the
root's PID namespace) is checked when present. Each lookup returns an immutable
``Evidence``. ``now`` is the caller's monotonic clock in seconds; only differences
of it are used.

Two adapters, one interface (``lookup(root, now)``, ``retain(keys)``, ``describe()``,
``close()``):

``ClaudeRecords``
    ``<config dir>/sessions/<pid>.json``, looked up by name relative to a kept
    descriptor of the sessions directory, never by listing it. The record is the
    agent's own statement; it is accepted only if its ``pid``, ``procStart`` and the
    PID namespace in ``pidDomain`` name the exact process instance in the monitor's
    namespace, and the root is at least ``SETTLE_SECONDS`` old.
``CodexDescriptors``
    The rollout file a Codex process holds open for append, read from the link
    targets of ``/proc/PID/fd`` of the pinned process. Only a thread ID matched by
    a fixed pattern is kept. Nothing under the Codex home is opened.

Nothing else under an agent's directory is opened, listed or read. Only validated
IDs and enums leave a parse, and of a Claude record the state that the agent reports
about itself (``status`` and ``statusUpdatedAt``) as a fixed word and a time
(``agent_state``); the agent-reported session ``name`` leaves it only when the
adapter was built with ``names=True``, sanitised like a rule label. Nothing is
logged and no exception carries file content. Not thread-safe: one caller thread.
"""

import errno
import json
import math
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import agent_state

VERIFIED = "verified"
AMBIGUOUS = "ambiguous"

CLAUDE_SESSION_FILE = "claude_session_file"
CODEX_ROLLOUT_DESCRIPTOR = "codex_rollout_descriptor"

# Fixed reason codes (contract section 3).
NO_SESSION_IDENTITY = "no_session_identity"      # nothing to find: not a failure
AGENT_FILE_STALE = "agent_file_stale"            # the record names another process instance
AGENT_FILE_UNREADABLE = "agent_file_unreadable"  # unsafe, unreadable, too large, unparsed
AGENT_FILE_UNSUPPORTED = "agent_file_unsupported"  # parsed, but not a shape this adapter accepts
AGENT_FILE_SETTLING = "agent_file_settling"      # root younger than SETTLE_SECONDS
PID_NAMESPACE_MISMATCH = "pid_namespace_mismatch"  # the record is from another PID domain
MULTIPLE_SESSIONS = "multiple_sessions"          # one process holds several sessions
IDENTITY_CONFLICT = "identity_conflict"          # two roots claim one session

SETTLE_SECONDS = 3.0
RECORD_BYTES = 16 * 1024
MAX_OPENERS = 256  # "[" and "{" bytes in one record: bounds the parser's recursion
# How long the last good parse of a record may stand in while the same file stays
# unparseable (caught half-written). Measured from the first call that found it so.
STAND_IN_SECONDS = 10.0
# The sessions directory is reopened by path and compared with the kept descriptor
# at most this often (RETRY while it is missing or refused).
DIRECTORY_RECHECK_SECONDS = 30.0
DIRECTORY_RETRY_SECONDS = 5.0
MAX_ENTRIES = 256  # cached instances per adapter; the census caps roots at 128
MAX_DESCRIPTORS = 1024
CODEX_PERIOD_SECONDS = 30.0
CODEX_EAGER_SECONDS = 60.0  # rescan on every call while nothing is found, this long after first sight
CODEX_BACKOFF_SECONDS = 5.0  # then 5, 10, 20, 30, 30, ... seconds
MAX_CLAIMS = 64
LABEL_BYTES = 64
_PID_MAX = 4194304  # PID_MAX_LIMIT on 64-bit Linux
_INT_DIGITS = 32

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_DIR_NOFOLLOW = _DIR | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_SESSION_ID = re.compile(_UUID)
_PROC_START = re.compile(r"[1-9][0-9]{0,19}")
_DOMAIN = re.compile(r"linux:([0-9a-f]{32}):pid:\[([1-9][0-9]{0,19})\]")
_DOMAIN_KIND = re.compile(r"([a-z0-9_]{1,16}):")
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")
_NAMESPACE_LINK = re.compile(r"pid:\[([1-9][0-9]{0,19})\]")
# <codex home>/sessions/YYYY/MM/DD/rollout-<timestamp>-<thread UUID>.jsonl; the part
# after the sessions directory. The optional suffix is the prototype's, which
# accepted 32 of 32 rollout names found on disk.
_ROLLOUT = re.compile(
    r"[0-9]{4}/[0-9]{2}/[0-9]{2}/rollout-[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}-"
    r"(" + _UUID + r")(?:_[A-Za-z0-9-]{1,64})?\.jsonl")


@dataclass(frozen=True, slots=True)
class Evidence:
    """What one adapter says about one root. Immutable.

    status: ``"verified"``, ``"ambiguous"`` or None (no session identity; the
    caller shows a tree-only row). evidence: the source consulted
    (``claude_session_file`` or ``codex_rollout_descriptor``), None when no adapter
    handles the root. reason: None when verified, else one fixed code.
    sessions_count: 1 when verified, the count with ``multiple_sessions``, else
    None. name: the agent-reported session name, sanitised; only from an adapter
    built with ``names=True``; never in ``repr``. claims: the session IDs this
    root holds (at most MAX_CLAIMS), for ``mark_conflicts``. state: the
    ``agent_state.AgentState`` that a verified Claude record reports; None in
    every other case.
    """

    status: str | None = None
    session_id: str | None = None
    evidence: str | None = None
    reason: str | None = NO_SESSION_IDENTITY
    sessions_count: int | None = None
    name: str | None = field(default=None, repr=False)
    claims: tuple = ()
    state: agent_state.AgentState | None = None


NONE = Evidence()


def _failure(evidence, reason):
    return Evidence(evidence=evidence, reason=reason)


def _verified(evidence, session_id, name=None, state=None):
    return Evidence(VERIFIED, session_id, evidence, None, 1, name, (session_id,), state)


def sanitise_label(value):
    """The rule-label rule: a printable, non-blank string of at most 64 bytes of
    UTF-8 without slash or backslash. Anything else is dropped (None)."""
    if (not isinstance(value, str) or not value.strip() or not value.isprintable()
            or "/" in value or "\\" in value):
        return None
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        return None
    return value if size <= LABEL_BYTES else None


def _instance(root):
    """(pid, start_ticks) of a root. A malformed root is the caller's bug."""
    pid, start = root.pid, root.start_ticks
    if type(pid) is not int or not 0 < pid <= _PID_MAX or type(start) is not int or not 0 < start < 2**64:
        raise ValueError("root needs an integer pid and start_ticks")
    return pid, start


def _settled(root):
    age = getattr(root, "age_seconds", None)
    return (isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age)
            and age >= SETTLE_SECONDS)


def _directory_path(explicit, environ, variable, default):
    """(absolute path, origin): the option, the monitor's own variable, the default."""
    if explicit is not None and str(explicit) != "":
        return Path(os.path.abspath(os.path.expanduser(str(explicit)))), "option"
    value = (os.environ if environ is None else environ).get(variable, "")
    if value:
        return Path(os.path.abspath(os.path.expanduser(value))), "environment"
    return Path.home() / default, "default"


def claude_config_dir(explicit=None, environ=None):
    """--claude-config-dir, else CLAUDE_CONFIG_DIR, else ~/.claude (decision 11)."""
    return _directory_path(explicit, environ, "CLAUDE_CONFIG_DIR", ".claude")


def codex_home(explicit=None, environ=None):
    """--codex-home, else CODEX_HOME, else ~/.codex (decision 11)."""
    return _directory_path(explicit, environ, "CODEX_HOME", ".codex")


def _read_once(fd, limit):
    """At most limit + 1 bytes: a regular file read until EOF, or a procfs entry."""
    value = b""
    while len(value) <= limit:
        chunk = os.read(fd, limit + 1 - len(value))
        if not chunk:
            break
        value += chunk
    return value


def own_namespace(proc_root="/proc"):
    """Inode of the monitor's own PID namespace, or None."""
    try:
        match = _NAMESPACE_LINK.fullmatch(os.readlink(os.path.join(proc_root, "self/ns/pid")))
    except (OSError, ValueError):
        return None
    return int(match[1]) if match and int(match[1]) < 2**64 else None


def machine_id(path="/etc/machine-id"):
    """The 32 lowercase hex digits of /etc/machine-id, or None."""
    try:
        fd = os.open(path, _FILE)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = _read_once(fd, 64)
        finally:
            os.close(fd)
        value = raw.decode("ascii").strip()
    except (OSError, ValueError):
        return None
    return value if _MACHINE_ID.fullmatch(value) else None


# --------------------------------------------------------------------------
# Claude Code session records.
# --------------------------------------------------------------------------

class _Unsupported(Exception):
    """A complete JSON text this adapter does not accept (never carries content)."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Unsupported
        result[key] = value
    return result


def _refuse_constant(_name):
    raise _Unsupported


def _bounded_int(text):
    if len(text) > _INT_DIGITS:
        raise _Unsupported
    return int(text)


def _decode(raw):
    """The record as a dict; raises ValueError or RecursionError when unparsed,
    _Unsupported when it is complete JSON of a shape not accepted.

    The parser recurses in C once per nesting level, and Python's recursion limit does
    not stop it before a small thread stack overflows (8,000 levels fit in 16 KiB and
    kill the process on a 1 MiB stack). So more than MAX_OPENERS opening brackets,
    counted in strings too, are refused before parsing."""
    if raw.count(b"[") + raw.count(b"{") > MAX_OPENERS:
        raise _Unsupported
    text = raw.decode("utf-8")  # strict; a JSON parser would also guess UTF-16 or 32
    data = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_refuse_constant,
                      parse_int=_bounded_int)
    if not isinstance(data, dict):
        raise _Unsupported
    return data


def _parse_record(raw, pid, start, namespace, machine, names):
    """(torn, Evidence) for the bytes of one record checked against one instance.

    torn is True when the bytes are not a complete JSON text (empty, cut, a
    multibyte character cut): what a reader of a file rewritten in place can see.
    Nesting beyond the parser's limit is unreadable but not torn.
    """
    try:
        data = _decode(raw)
    except _Unsupported:
        return False, _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNSUPPORTED)
    except (RecursionError, MemoryError):
        return False, _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
    except ValueError:  # JSONDecodeError, UnicodeDecodeError
        return True, _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
    unsupported = False, _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNSUPPORTED)
    record_pid, ticks, domain, session = (data.get(key) for key in ("pid", "procStart", "pidDomain", "sessionId"))
    if type(record_pid) is not int or not 0 < record_pid <= _PID_MAX:
        return unsupported
    if type(ticks) is not str or not _PROC_START.fullmatch(ticks) or int(ticks) >= 2**64:
        return unsupported
    if type(domain) is not str or len(domain) > 160:
        return unsupported
    match = _DOMAIN.fullmatch(domain)
    if match is None:
        kind = _DOMAIN_KIND.match(domain)
        if kind and kind[1] != "linux":  # another operating system's PID domain
            return False, _failure(CLAUDE_SESSION_FILE, PID_NAMESPACE_MISMATCH)
        return unsupported
    if type(session) is not str or not _SESSION_ID.fullmatch(session):
        return unsupported
    inode = int(match[2])
    if namespace is None or inode != namespace or (machine is not None and match[1] != machine):
        return False, _failure(CLAUDE_SESSION_FILE, PID_NAMESPACE_MISMATCH)
    if record_pid != pid or int(ticks) != start:
        return False, _failure(CLAUDE_SESSION_FILE, AGENT_FILE_STALE)
    return False, _verified(CLAUDE_SESSION_FILE, session, sanitise_label(data.get("name")) if names else None,
                            agent_state.from_claude(data.get("status"), data.get("statusUpdatedAt")))


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(slots=True)
class _Record:
    """The cached outcome of the last read of one instance's record. Holds no text
    but validated IDs, enums, the reported state and (with names) the sanitised name."""

    signature: tuple
    outcome: Evidence
    confirmed: bool  # this signature was read twice in a row (see ClaudeRecords)
    torn: bool
    good: tuple | None  # ((dev, ino), Evidence): last good parse of the same file
    broken_since: float | None  # first call that found the file unparseable

    def result(self, now):
        if self.torn and self.good is not None and self.broken_since <= now < self.broken_since + STAND_IN_SECONDS:
            return self.good[1]
        return self.outcome


def _open_sessions(config_dir, uid):
    """("ok", fd, (dev, ino), mode) for <config_dir>/sessions, or (state, None, None, 0).

    The configuration directory may be a link (the user's own setup); it must be a
    directory owned by uid without group or other write access. The sessions
    directory is opened with no-follow and must satisfy the same.
    """
    try:
        top = os.open(config_dir, _DIR)
    except FileNotFoundError:
        return "missing", None, None, 0
    except NotADirectoryError:
        return "unsafe", None, None, 0
    except (OSError, ValueError):
        return "unreadable", None, None, 0
    try:
        info = os.fstat(top)
        if info.st_uid != uid or info.st_mode & 0o022:
            return "unsafe", None, None, 0
        try:
            fd = os.open("sessions", _DIR_NOFOLLOW, dir_fd=top)
        except FileNotFoundError:
            return "missing", None, None, 0
        except NotADirectoryError:
            return "unsafe", None, None, 0
        except OSError as error:
            return ("unsafe" if error.errno == errno.ELOOP else "unreadable"), None, None, 0  # a link
        try:
            info = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            os.close(fd)
            return "unsafe", None, None, 0
        if not info.st_mode & stat.S_IXUSR:
            os.close(fd)
            return "unreadable", None, None, 0
        return "ok", fd, (info.st_dev, info.st_ino), info.st_mode
    except OSError:
        return "unreadable", None, None, 0
    finally:
        os.close(top)


class ClaudeRecords:
    """Claude Code's ``<config dir>/sessions/<pid>.json``, checked against the root.

    Cost per call for a settled root with nothing changed: one ``stat`` of the
    record by name, relative to the kept directory descriptor, and no read. Plus,
    at most every DIRECTORY_RECHECK_SECONDS, a reopen of the directory by path.

    Signature of a record: (device, inode, size, mtime ns, ctime ns) from ``stat``
    without following links; the cached parse is reused while it is unchanged. The
    content is read after ``fstat`` of the opened descriptor, whose signature is
    the one cached, so a change during the read shows as a new signature at the
    next call. A rewrite of the same size within one timestamp granule keeps the
    signature; to catch it, each new signature is read once more on the next call
    before it counts as confirmed, so only a filesystem whose timestamps are
    coarser than the interval between two calls can hide a rewrite, until the
    record's next change.

    Half-written record (Claude rewrites it in place): when the bytes are not a
    complete JSON text, the last good parse of the same file (same device and
    inode) for the same process instance stands in, for at most STAND_IN_SECONDS
    from the first call that found the file so; without one, or after that,
    agent_file_unreadable. A complete record that fails a check clears it.

    Parameters: config_dir as decision 11 (see claude_config_dir); names=True
    keeps the sanitised session name; uid, namespace (the monitor's PID namespace
    inode, read from proc_root/self/ns/pid when None) and machine (the machine ID
    the record's domain must name, read from /etc/machine-id when None; "" skips
    that comparison) exist for fixtures.
    """

    agent = "claude"
    evidence = CLAUDE_SESSION_FILE

    def __init__(self, config_dir=None, *, names=False, environ=None, uid=None,
                 namespace=None, machine=None, proc_root="/proc"):
        self.config_dir, self.origin = claude_config_dir(config_dir, environ)
        self.names = bool(names)
        self.uid = os.getuid() if uid is None else uid
        self.namespace = own_namespace(proc_root) if namespace is None else namespace
        self.machine = machine_id() if machine is None else (machine or None)
        self._fd = None
        self._id = None
        self._mode = 0
        self._state = None
        self._checked = None
        self._entries = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
        self._fd, self._id, self._state, self._checked = None, None, None, None
        self._entries.clear()

    def _directory(self, now):
        period = DIRECTORY_RECHECK_SECONDS if self._state == "ok" else DIRECTORY_RETRY_SECONDS
        if self._checked is not None and self._checked <= now < self._checked + period:
            return self._state
        state, fd, ident, mode = _open_sessions(self.config_dir, self.uid)
        if state == "ok" and self._fd is not None and ident == self._id:
            os.close(fd)  # the same directory: keep the descriptor already held
        else:
            if self._fd is not None:
                os.close(self._fd)
            self._fd, self._id = fd, ident
        self._mode, self._state, self._checked = mode, state, now
        return state

    def _foreign_write(self, mode):
        # Others can reach a record only through a directory they may search.
        return (mode & 0o020 and self._mode & 0o010) or (mode & 0o002 and self._mode & 0o001)

    def _read(self, key, name, seen, entry, now):
        """A new _Record from one read, None when the record is gone. seen is the
        signature from stat; the cached one is from fstat of the opened file. A failed
        open or read is never confirmed: it may leave the file as it was (EMFILE, EIO),
        so the next call reads again instead of keeping the failure until the record
        next changes."""
        unreadable = _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
        try:
            fd = os.open(name, _FILE, dir_fd=self._fd)
        except FileNotFoundError:
            return None
        except OSError:  # a link put in its place (ELOOP), no permission, no descriptor left
            return _Record(seen, unreadable, False, False, None, None)
        try:
            info = os.fstat(fd)
            raw = None
            if (stat.S_ISREG(info.st_mode) and info.st_uid == self.uid
                    and not self._foreign_write(info.st_mode) and info.st_size <= RECORD_BYTES):
                raw = os.read(fd, RECORD_BYTES + 1)
                if len(raw) != info.st_size and len(raw) <= RECORD_BYTES:
                    raw += _read_once(fd, RECORD_BYTES - len(raw))  # changed since fstat
        except OSError:
            return _Record(seen, unreadable, False, False, None, None)
        finally:
            os.close(fd)
        signature = _signature(info)
        confirmed = entry is not None and entry.signature == signature
        if raw is None or len(raw) > RECORD_BYTES:  # not a private regular file, or too large
            return _Record(signature, unreadable, confirmed, False, None, None)
        torn, outcome = _parse_record(raw, key[0], key[1], self.namespace, self.machine, self.names)
        del raw
        if not torn:
            good = ((info.st_dev, info.st_ino), outcome) if outcome.status == VERIFIED else None
            return _Record(signature, outcome, confirmed, False, good, None)
        good = entry.good if entry is not None else None
        if good is None or good[0] != (info.st_dev, info.st_ino):
            return _Record(signature, outcome, confirmed, True, None, None)
        since = entry.broken_since if entry.torn and entry.broken_since is not None else now
        return _Record(signature, outcome, confirmed, True, good, since)

    def lookup(self, root, now):
        """Evidence for one root at the caller's monotonic time now (seconds)."""
        key = _instance(root)
        if root.agent != self.agent:
            return NONE
        if not _settled(root):
            return _failure(CLAUDE_SESSION_FILE, AGENT_FILE_SETTLING)
        root_namespace = getattr(root, "pid_namespace", None)
        if self.namespace is None or root_namespace is not None and root_namespace != self.namespace:
            return _failure(CLAUDE_SESSION_FILE, PID_NAMESPACE_MISMATCH)
        state = self._directory(now)
        if state == "missing":
            self._entries.pop(key, None)
            return _failure(CLAUDE_SESSION_FILE, NO_SESSION_IDENTITY)
        if state != "ok":
            return _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
        name = "%d.json" % key[0]  # by name only: never a listing, never another file
        try:
            info = os.stat(name, dir_fd=self._fd, follow_symlinks=False)
        except FileNotFoundError:
            self._entries.pop(key, None)
            return _failure(CLAUDE_SESSION_FILE, NO_SESSION_IDENTITY)
        except OSError:
            return _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
        entry = self._entries.get(key)
        if not stat.S_ISREG(info.st_mode):  # a link, FIFO, directory: never opened
            self._entries.pop(key, None)
            return _failure(CLAUDE_SESSION_FILE, AGENT_FILE_UNREADABLE)
        seen = _signature(info)
        if entry is None or entry.signature != seen or not entry.confirmed:
            entry = self._read(key, name, seen, entry, now)
            if entry is None:
                self._entries.pop(key, None)
                return _failure(CLAUDE_SESSION_FILE, NO_SESSION_IDENTITY)
            self._entries.pop(key, None)
            self._entries[key] = entry
            while len(self._entries) > MAX_ENTRIES:
                del self._entries[next(iter(self._entries))]
        return entry.result(now)

    def changed(self):
        """True when a record kept here is no longer the file that was last read: its signature
        differs, or it is gone. The next lookup of its root then reads it, or drops it.

        At most one stat for each kept record, by name, and no open and no read. Nothing kept here
        changes. A record that cannot be looked at counts as unchanged. A root without a record
        has nothing to compare, so a first record is found by a lookup only."""
        if self._fd is None:
            return False
        for (pid, _), entry in self._entries.items():
            try:
                info = os.stat("%d.json" % pid, dir_fd=self._fd, follow_symlinks=False)
            except FileNotFoundError:
                return True
            except OSError:
                continue
            if _signature(info) != entry.signature:
                return True
        return False

    def retain(self, keys):
        """Forget every instance not in keys ((pid, start_ticks) pairs)."""
        keys = set(keys)
        for key in [key for key in self._entries if key not in keys]:
            del self._entries[key]

    def twin(self):
        """Another reader of the same directory, with a descriptor and a cache of its own. It keeps
        no name."""
        other = ClaudeRecords(self.config_dir, uid=self.uid, namespace=self.namespace, machine=self.machine or "")
        other.namespace = self.namespace  # also when it is not known
        return other

    def absent(self, now):
        """True when the latest lookup found no sessions directory under the configuration
        directory (the configuration directory missing included). No I/O of its own: lookups
        refresh the state (at most every DIRECTORY_RETRY_SECONDS while it is missing)."""
        return self._state == "missing"

    def describe(self):
        """For doctor: is the sessions directory found, safe and searchable. Opens the
        two directories only; no record is looked at."""
        state, fd, _, _ = _open_sessions(self.config_dir, self.uid)
        if fd is not None:
            os.close(fd)
        return {
            "agent": self.agent, "evidence": self.evidence, "origin": self.origin, "state": state,
            "found": state != "missing", "safe": None if state in ("missing", "unreadable") else state == "ok",
            "readable": state == "ok", "names": self.names,
            "pid_namespace_known": self.namespace is not None, "machine_id_known": self.machine is not None,
        }


# --------------------------------------------------------------------------
# Codex rollout descriptors.
# --------------------------------------------------------------------------

def _start_ticks(pin, pid):
    """Start ticks of the process whose /proc directory pin is, or None when it is gone, a
    zombie or unparsable. Any other failure to read (EMFILE, EACCES) raises OSError."""
    try:
        fd = os.open("stat", _FILE, dir_fd=pin)
        try:
            raw = os.read(fd, 4096)
        finally:
            os.close(fd)
        head, _, tail = raw.rpartition(b") ")
        ident = head.partition(b" (")[0]
        fields = tail.split()
        if not ident.isdigit() or int(ident) != pid or len(fields) < 20 or fields[0] in (b"Z", b"X", b"x"):
            return None
        return int(fields[19]) if fields[19].isdigit() and len(fields[19]) <= 20 else None
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return None


def _appending(pin, name):
    """True when fdinfo says descriptor name is open for writing and append, False when it
    is not (or was closed meanwhile), None when that cannot be told. A denial by the kernel
    (EACCES or EPERM) raises PermissionError."""
    try:
        fd = os.open("fdinfo/" + name, _FILE, dir_fd=pin)
        try:
            raw = os.read(fd, 4096)
        finally:
            os.close(fd)
    except (FileNotFoundError, ProcessLookupError):
        return False
    except PermissionError:
        raise
    except OSError:
        return None
    for line in raw.split(b"\n")[:8]:
        key, _, value = line.partition(b":")
        if key == b"flags":
            value = value.strip()
            if not value or len(value) > 12 or value.strip(b"01234567"):
                return None
            flags = int(value, 8)
            return bool(flags & os.O_APPEND) and flags & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR)
    return None


def rollout_thread(target, prefix):
    """The thread ID in a descriptor's link target, when the target is a rollout
    file name under prefix (the resolved sessions directory with a final slash)."""
    if not prefix or not target.startswith(prefix):
        return None
    match = _ROLLOUT.fullmatch(target, len(prefix))
    return match[1] if match else None


@dataclass(slots=True)
class _Scan:
    first: float
    last: float
    next: float
    empty: int
    result: Evidence


class CodexDescriptors:
    """The rollout files a Codex process holds open for append.

    Exactly one: verified. Several: ambiguous with multiple_sessions and the
    count. None: no identity (Codex has no rollout before its first prompt).
    When the kernel denies this user the descriptor table, a link or an fdinfo
    record (EACCES or EPERM, as for a non-dumpable process): no identity too, an
    expected gap. Any other failure to read: agent_file_unreadable.
    Cadence: ``due(root, now)`` is true on first sight, on every call while
    nothing was found during the first CODEX_EAGER_SECONDS after first sight,
    then after a backoff of 5, 10, 20, 30 s, and every CODEX_PERIOD_SECONDS once
    something was found. ``lookup`` scans when due and otherwise returns the last
    result; ``scan`` always scans.
    """

    agent = "codex"
    evidence = CODEX_ROLLOUT_DESCRIPTOR

    def __init__(self, home=None, *, environ=None, uid=None, proc_root="/proc"):
        self.home, self.origin = codex_home(home, environ)
        self.uid = os.getuid() if uid is None else uid
        self.proc_root = proc_root
        self._proc = None
        self._prefix, self._resolved = None, None
        self._home_absent, self._home_checked = False, None
        self._scans = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._proc is not None:
            os.close(self._proc)
        self._proc = None
        self._scans.clear()
        self._home_checked = None

    def absent(self, now):
        """True when the Codex home does not exist (or is not a directory). One stat of the
        home itself, never of anything under it, at most every CODEX_PERIOD_SECONDS; a failure
        other than a missing path counts as present."""
        if self._home_checked is None or not self._home_checked <= now < self._home_checked + CODEX_PERIOD_SECONDS:
            try:
                self._home_absent = not stat.S_ISDIR(os.stat(self.home).st_mode)
            except (FileNotFoundError, NotADirectoryError):
                self._home_absent = True
            except (OSError, ValueError):
                self._home_absent = False
            self._home_checked = now
        return self._home_absent

    def _sessions_prefix(self, now):
        # The kernel names an open file by its resolved path. Resolving the
        # configured path costs lstat and readlink of its components, so it is
        # repeated at most every CODEX_PERIOD_SECONDS. Nothing in it is opened.
        if self._resolved is None or not self._resolved <= now < self._resolved + CODEX_PERIOD_SECONDS:
            try:
                self._prefix = os.path.join(os.path.realpath(self.home / "sessions"), "")
            except (OSError, ValueError, RecursionError):  # 3.12 recurses once per link
                self._prefix = None  # no target can match
            self._resolved = now
        return self._prefix

    def due(self, root, now):
        state = self._scans.get(_instance(root))
        return state is None or not state.last <= now < state.next

    def lookup(self, root, now):
        key = _instance(root)
        if root.agent != self.agent:
            return NONE
        if self.due(root, now):
            return self.scan(root, now)
        return self._scans[key].result

    def scan(self, root, now):
        key = _instance(root)
        if root.agent != self.agent:
            return NONE
        result = self._scan(key, now)
        state = self._scans.pop(key, None)
        first = state.first if state is not None and state.first <= now else now
        empty = 0
        if result.status is not None or result.reason != NO_SESSION_IDENTITY:
            delay = CODEX_PERIOD_SECONDS
        elif now - first < CODEX_EAGER_SECONDS:
            delay = 0.0  # due again at the next call
        else:
            empty = (state.empty if state is not None else 0) + 1
            delay = min(CODEX_PERIOD_SECONDS, CODEX_BACKOFF_SECONDS * 2 ** min(empty - 1, 8))
        self._scans[key] = _Scan(first, now, now + delay, empty, result)
        while len(self._scans) > MAX_ENTRIES:
            del self._scans[next(iter(self._scans))]
        return result

    def _scan(self, key, now):
        pid, start = key
        unreadable = _failure(CODEX_ROLLOUT_DESCRIPTOR, AGENT_FILE_UNREADABLE)
        nothing = _failure(CODEX_ROLLOUT_DESCRIPTOR, NO_SESSION_IDENTITY)
        try:
            if self._proc is None:
                self._proc = os.open(self.proc_root, _DIR)
            pin = os.open(str(pid), _DIR_NOFOLLOW, dir_fd=self._proc)
        except (FileNotFoundError, ProcessLookupError):
            return nothing  # exited: not a failure
        except OSError:
            return unreadable
        try:
            try:
                if os.fstat(pin).st_uid != self.uid or _start_ticks(pin, pid) != start:
                    return nothing  # another process now, or not this user's
            except OSError:
                return unreadable
            # Rule 13: when the kernel denies this user the descriptor table (EACCES or
            # EPERM, as for a non-dumpable process), that is an expected gap and the result
            # is no identity. Any other failure is one. A denial while checking one
            # descriptor ends the scan the same way, so it never leaves one of several.
            try:
                fds = os.open("fd", _DIR_NOFOLLOW, dir_fd=pin)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                return nothing
            except OSError:
                return unreadable
            try:
                names = []
                try:
                    with os.scandir(fds) as entries:
                        for entry in entries:
                            names.append(entry.name)
                            if len(names) > MAX_DESCRIPTORS:
                                return unreadable  # cap reached: a rollout could be missed
                except (FileNotFoundError, ProcessLookupError):
                    return nothing  # exited after its fd directory was opened
                except PermissionError:
                    return nothing
                except OSError:
                    return unreadable
                prefix = self._sessions_prefix(now)
                # A descriptor that cannot be checked could be a rollout: count none rather
                # than leave one of several as the process's only session.
                found = set()
                for name in names:
                    if not name.isdigit():
                        continue
                    try:
                        target = os.readlink(name, dir_fd=fds)
                    except FileNotFoundError:
                        continue  # closed meanwhile
                    except PermissionError:
                        return nothing
                    except OSError:
                        return unreadable
                    thread = rollout_thread(target, prefix)
                    if thread is None:
                        continue
                    try:
                        appending = _appending(pin, name)
                    except PermissionError:
                        return nothing
                    if appending is None:
                        return unreadable
                    if not appending:
                        continue
                    try:
                        if os.readlink(name, dir_fd=fds) != target:
                            continue  # reused between the link and its flags
                    except FileNotFoundError:
                        continue
                    except PermissionError:
                        return nothing
                    except OSError:
                        return unreadable
                    found.add(thread)
            finally:
                os.close(fds)
            try:
                if _start_ticks(pin, pid) != start:
                    return nothing  # replaced during the scan: no result
            except OSError:
                return unreadable
        finally:
            os.close(pin)
        if not found:
            return nothing
        ids = sorted(found)
        if len(ids) == 1:
            return _verified(CODEX_ROLLOUT_DESCRIPTOR, ids[0])
        return Evidence(AMBIGUOUS, None, CODEX_ROLLOUT_DESCRIPTOR, MULTIPLE_SESSIONS, len(ids),
                        None, tuple(ids[:MAX_CLAIMS]))

    def retain(self, keys):
        keys = set(keys)
        for key in [key for key in self._scans if key not in keys]:
            del self._scans[key]

    def describe(self):
        """For doctor: is the Codex sessions directory found and safe (stat only,
        nothing in it is opened), and can descriptor tables be read at all (this
        process's own)."""
        try:
            info = os.stat(self.home / "sessions")
            found = stat.S_ISDIR(info.st_mode)
            safe = found and info.st_uid == self.uid and not info.st_mode & 0o022
        except OSError:
            found, safe = False, None
        try:
            fd = os.open(os.path.join(self.proc_root, "self/fd"), _DIR)
            os.close(fd)
            readable = True
        except OSError:
            readable = False
        state = "ok" if found and safe and readable else (
            "missing" if not found else "unsafe" if not safe else "unreadable")
        return {"agent": self.agent, "evidence": self.evidence, "origin": self.origin, "state": state,
                "found": found, "safe": safe if found else None, "readable": readable}


# --------------------------------------------------------------------------
# Across roots.
# --------------------------------------------------------------------------

def mark_conflicts(results):
    """Mark roots that claim one session ID. results maps any root key to its
    Evidence; returns a new dict in which every root sharing a claim (same evidence
    source, same ID) with another root is ambiguous with identity_conflict, with no
    session ID, no name and no state. Other entries are returned unchanged."""
    owners = {}
    for key, evidence in results.items():
        for claim in evidence.claims:
            owners.setdefault((evidence.evidence, claim), set()).add(key)
    conflicted = {key for keys in owners.values() if len(keys) > 1 for key in keys}
    return {key: replace(evidence, status=AMBIGUOUS, session_id=None, reason=IDENTITY_CONFLICT, name=None, state=None)
            if key in conflicted else evidence for key, evidence in results.items()}


class AgentEvidence:
    """Both adapters behind one call, for the sources switched on.

    sources: an iterable of ``"claude"`` and ``"codex"`` (other names, such as
    ``"orca"`` or ``"process-tree"``, are ignored here).
    """

    def __init__(self, sources=("claude",), *, claude_config_dir=None, codex_home=None,
                 names=False, environ=None, **options):
        sources = set(sources)
        self.adapters = {}
        if "claude" in sources:
            self.adapters["claude"] = ClaudeRecords(claude_config_dir, names=names, environ=environ, **options)
        if "codex" in sources:
            codex = {key: value for key, value in options.items() if key in ("uid", "proc_root")}
            self.adapters["codex"] = CodexDescriptors(codex_home, environ=environ, **codex)
        self._claimed = None  # the reader behind states(), made at its first use

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for adapter in self.adapters.values():
            adapter.close()
        if self._claimed is not None:
            self._claimed.close()

    def lookup(self, root, now):
        adapter = self.adapters.get(root.agent)
        if adapter is None:
            _instance(root)
            return NONE
        return adapter.lookup(root, now)

    def observe(self, roots, now):
        """{(pid, start_ticks): Evidence} for every root, conflicts marked. Forgets
        cached state of roots not passed."""
        results = {}
        for root in roots:
            results[_instance(root)] = self.lookup(root, now)
        for adapter in self.adapters.values():
            adapter.retain(results)
        return mark_conflicts(results)

    def states(self, roots, now):
        """{(pid, start_ticks): AgentState} for the claude roots that another source identifies
        (Orca): what their records report, and nothing else of them. Call it once per
        observation; it forgets the records of roots not passed.

        A lookup here can change nothing that observe() returns, now or later. It takes no part in
        the marking of conflicts, and it reads through a twin of the claude adapter: a directory
        found missing here, or a record read here, is unknown to the adapter that names sessions.
        """
        first = self.adapters.get("claude")
        if first is None or self._claimed is None and not roots:
            return {}
        if self._claimed is None:
            self._claimed = first.twin()
        found = {_instance(root): self._claimed.lookup(root, now).state for root in roots}
        self._claimed.retain(found)
        return {key: state for key, state in found.items() if state is not None}

    def changed(self):
        """True when a Claude record that the latest observation read has changed since
        (ClaudeRecords.changed), those behind states() included."""
        return any(records is not None and records.changed()
                   for records in (self.adapters.get("claude"), self._claimed))

    def absent(self, agent, now):
        """True when the adapter for agent ("claude", "codex") is on and its directory does
        not exist (see each adapter's absent())."""
        adapter = self.adapters.get(agent)
        return adapter is not None and adapter.absent(now)

    def describe(self):
        return [adapter.describe() for adapter in self.adapters.values()]


__all__ = [
    "AGENT_FILE_SETTLING", "AGENT_FILE_STALE", "AGENT_FILE_UNREADABLE", "AGENT_FILE_UNSUPPORTED",
    "AMBIGUOUS", "AgentEvidence", "CLAUDE_SESSION_FILE", "CODEX_ROLLOUT_DESCRIPTOR", "ClaudeRecords",
    "CodexDescriptors", "Evidence", "IDENTITY_CONFLICT", "MULTIPLE_SESSIONS", "NONE",
    "NO_SESSION_IDENTITY", "PID_NAMESPACE_MISMATCH", "VERIFIED", "claude_config_dir", "codex_home",
    "machine_id", "mark_conflicts", "own_namespace", "rollout_thread", "sanitise_label",
]
