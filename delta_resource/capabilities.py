"""Read-only setup diagnostics. Only controlled-job prerequisites affect the exit code."""

import os
from pathlib import Path
import re
import shutil
import stat
import sys

from . import backend, monitor, records

_STATE_STEP = "Set WSL_RESOURCE_STATE_DIR to a writable owner-only Linux path without symlinks."


def _file(path, mode):
    try:
        return Path(path).is_file() and os.access(path, mode)
    except (OSError, ValueError):
        return False


def _private_runtime():
    # Match manager_lock's ownership and mode checks without creating the lock.
    try:
        info = backend.RUNTIME.lstat()
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and os.access(backend.RUNTIME, os.W_OK | os.X_OK))
    except OSError:
        return False


def _helper_supported():
    # These are the two installed paths in service_command's quoted ExecStopPost.
    python = sys.executable
    gate = Path(backend.__file__).with_name("_gate.py")
    return bool(python and Path(python).is_absolute() and gate.is_absolute()
                and not any(c in python or c in str(gate) for c in '\n\r"%$\\')
                and _file(python, os.X_OK) and _file(gate, os.R_OK))


def _state_directory():
    """Check the same no-symlink walk as the reader, without listing or creating records."""
    try:
        path = records.default_state_dir().absolute()
        try:
            with records._store(path) as fd:
                if not os.access(".", os.X_OK, dir_fd=fd):
                    return "inaccessible"
                return "private" if os.access(".", os.W_OK, dir_fd=fd) else "read_only"
        except FileNotFoundError:
            # A new installation normally has no state directory yet.
            for parent in path.parents:
                if parent.exists():
                    return "missing" if os.access(parent, os.W_OK | os.X_OK) else "read_only"
    except (OSError, RuntimeError, ValueError):
        pass
    return "inaccessible"


def _dashboard(host, platform, state):
    try:
        from .dashboard import _STATIC
        root = Path(__file__).with_name("static")
        assets = all(_file(root / name, os.R_OK) for name, _ in _STATIC.values())
    except ImportError:
        assets = False
    metrics = ("cpu_percent_all_cores", "memory_available_bytes", "memory_total_bytes")
    observed = sum(host.get(key) is not None for key in metrics)
    readings = "ready" if observed == len(metrics) else "partial" if observed else "unavailable"
    status = readings
    steps = []
    if readings != "ready":
        steps.append("Check access to /proc/stat and /proc/meminfo and retry the host sample.")
    if state == "inaccessible":
        steps.append(_STATE_STEP)
        status = "unavailable"
    if not assets:
        steps.append("Reinstall the complete bundle to restore the dashboard assets.")
        status = "unavailable"
    if not platform["linux"] or not platform["python_supported"]:
        steps.append("Run under Linux with Python 3.12 or newer.")
        status = "unavailable"
    if not platform["wsl"]:
        steps.append("Confirm WSL 2 with wsl.exe --list --verbose in PowerShell.")
    return {"status": status, "host_monitoring": readings, "assets_readable": assets,
            "next_steps": steps}


def _orca():
    # Discovery can return private previews. Check only the same executable as
    # sessions status, never PATH lookup or an agent/terminal listing here.
    try:
        from . import session_monitor
        found = os.access(session_monitor._executable(None), os.X_OK)
    except (ImportError, OSError, RuntimeError, ValueError):
        found = False
    return {
        "status": "cli_found" if found else "unavailable",
        "next_steps": ["Use wsl-resource sessions status to test Orca discovery."] if found else [
            "Generic process discovery works without Orca. For Orca sessions, set ORCA_CLI_COMMAND to its IDE CLI."],
    }


def _sessions(processes, orca):
    """Session discovery with the default sources (sessions status and the dashboard).

    Never a failure of doctor: no exit code depends on it. A missing Orca CLI or agent
    directory is an expected gap. Opens the Claude configuration directory and its sessions
    directory only (agent_evidence describe()) and stats the Codex sessions directory; no
    session record is listed or read and no Orca query runs.
    """
    from . import agent_evidence, session_sources
    proc = str(monitor._PROC)
    try:
        os.readlink(monitor._PROC / "self/ns/pid")
        namespace = True
    except (OSError, ValueError):
        namespace = False
    census = {"status": "ready" if processes["status"] == "ready" and namespace else "unavailable",
              "pid_namespace_readable": namespace}
    agents = {}
    for name, adapter in (("claude", agent_evidence.ClaudeRecords), ("codex", agent_evidence.CodexDescriptors)):
        try:
            described = adapter(proc_root=proc).describe()
        except (OSError, RuntimeError, ValueError):
            described = {"origin": None, "state": "unreadable", "found": None, "safe": None, "readable": False}
        described.pop("agent", None)
        described.pop("evidence", None)
        described.pop("names", None)
        agents[name] = {"enabled_by_default": name in session_sources.DEFAULT_SOURCES, **described}
    claude = agents["claude"]
    steps = []
    if census["status"] != "ready":
        status = "unavailable"
        steps.append("Check read access to /proc and /proc/self/ns/pid; local sessions need the process census.")
    else:
        status = "ready"
        if claude["state"] in ("unsafe", "unreadable"):
            status = "partial"
            steps.append("Claude session records are not used: the Claude configuration directory and its "
                         "sessions directory must belong to you, be searchable and not be writable by others.")
        elif claude["state"] == "ok" and not (claude["pid_namespace_known"] and claude["machine_id_known"]):
            status = "partial"
            steps.append("Check read access to /etc/machine-id and /proc/self/ns/pid; Claude sessions are "
                         "verified against both.")
        else:
            steps.append("Use wsl-resource sessions status to list agent sessions from the default sources.")
    return {"status": status, "default_sources": list(session_sources.DEFAULT_SOURCES),
            "orca": "cli_found" if orca["status"] == "cli_found" else "not_installed",
            "claude": claude, "codex": agents["codex"], "census": census, "next_steps": steps}


def _processes(platform):
    """Check procfs prerequisites without scanning processes or inspecting arguments."""
    proc = monitor._PROC
    try:
        accessible = proc.is_dir() and os.access(proc, os.R_OK | os.X_OK)
    except (OSError, ValueError):
        accessible = False
    checks = {
        "proc_accessible": accessible,
        "self_stat_readable": _file(proc / "self/stat", os.R_OK),
        "boot_id_readable": _file(proc / "sys/kernel/random/boot_id", os.R_OK),
    }
    supported = platform["linux"] and platform["python_supported"]
    ready = supported and all(checks.values())
    steps = []
    if not supported:
        steps.append("Run process monitoring under Linux with Python 3.12 or newer.")
    if not all(checks.values()):
        steps.append("Check read access to /proc, /proc/self/stat and /proc/sys/kernel/random/boot_id.")
    if ready:
        steps.append("Use wsl-resource processes status to sample processes; permissions vary per process.")
    return {"status": "ready" if ready else "unavailable", **checks, "requires_orca": False,
            "default_scope": "user", "next_steps": steps}


def _gpu(*, include_gpu_processes):
    """The GPU sample with the dashboard's five-second budget for the device query.

    Only doctor waits this long. Every other caller of monitor.probe_host and
    monitor._gpu keeps its own budget, and so does the driver process query here.
    """
    return monitor._gpu(include_gpu_processes=include_gpu_processes, dashboard=monitor._DashboardQuery())


def _nvidia(host):
    # Match monitor._gpu's fixed search path. Reuse the bounded host sample.
    try:
        executable = shutil.which("nvidia-smi", path="/usr/lib/wsl/lib:/usr/bin:/usr/local/bin")
    except OSError:
        executable = None
    devices = (host.get("gpu") or {}).get("devices") or []
    sensors = ("utilization_percent", "memory_used_bytes", "memory_total_bytes", *monitor._EXTRA_FIELDS)
    count = sum(row.get(key) is not None for row in devices for key in sensors)
    if not count:
        status = "unavailable"
        steps = ["For GPU readings, check NVIDIA support in WSL and retry nvidia-smi."]
    elif count < len(sensors) * len(devices):
        status = "partial"
        steps = ["See host.gpu.devices in doctor --json for missing sensor reasons."]
    else:
        status, steps = "ready", []
    return {"status": status, "executable": executable, "next_steps": steps}


def _control(host, platform, state):
    errors, steps = [], []

    def block(reason, step):
        errors.append(reason)
        if step not in steps:
            steps.append(step)

    if not platform["linux"] or not platform["python_supported"]:
        block("unsupported runtime", "Run under Linux with Python 3.12 or newer.")
    tools = {path: _file(path, os.X_OK) for path in (backend.SYSTEMCTL, backend.BUSCTL, backend.RUN)}
    for path, found in tools.items():
        if not found:
            block(f"missing {path}", "Check the distribution's systemd tools under /usr/bin.")
    if not host.get("systemd_pid1") or not host.get("cgroup_v2"):
        block("systemd PID 1 and cgroup v2 are required",
              "See docs/INSTALL_WSL.md before changing WSL boot settings.")

    manager, controllers, swap = {}, None, None
    manager_step = "Check systemctl --user show in a normal login as the intended Linux user."
    try:
        manager = backend.show()
        if not manager:
            block("empty systemd user manager response", manager_step)
    except backend.ControlError as exc:
        block(monitor._label(str(exc), 400), manager_step)
    except (OSError, ValueError):
        block("cannot query the systemd user manager", manager_step)
    reachable = bool(manager)
    layout = manager.get("ControlGroup") == backend.USER_GROUP if reachable else None
    if reachable:
        if not layout:
            block("cannot identify the local systemd user manager", manager_step)
        major = re.match(r"([0-9]{1,6})(?:\.|$)", manager.get("Version", ""))
        if not major or int(major[1]) < 255:
            block("this launcher targets systemd 255 or newer",
                  "Check the running user manager version with systemctl --user show -p Version.")
    if layout:
        # Use the same manager path and controller requirements as check_manager,
        # with one bounded manager response for all diagnostics.
        cgroup_step = "Check cpu, memory and pids delegation and swap accounting with the administrator."
        try:
            group = backend.cgroup_path(backend.USER_GROUP)
            swap = (group / "memory.swap.max").is_file()
            if not swap:
                block("the kernel does not expose memory.swap.max", cgroup_step)
            controllers = (group / "cgroup.controllers").read_text().split()
            if missing := backend.REQUIRED.difference(controllers):
                block("missing user cgroup v2 controllers: " + ", ".join(sorted(missing)), cgroup_step)
        except (OSError, RuntimeError, ValueError):
            block("cannot read the user cgroup v2 hierarchy", cgroup_step)

    runtime, helper = _private_runtime(), _helper_supported()
    if not runtime:
        block(f"expected a private writable {backend.RUNTIME}", manager_step)
    if not helper:
        block("Python or _gate.py is missing, inaccessible or has an unsupported path",
              "Reinstall under a simple absolute Linux path with a supported Python executable.")
    if state not in ("private", "missing"):
        block("state directory is inaccessible, unsafe or read-only", _STATE_STEP)
    try:
        launcher = (monitor._PROC / "self/cgroup").read_text().strip() or None
    except (OSError, ValueError):
        launcher = None
    if not launcher or not host.get("boot_id"):
        block("launcher cgroup or boot identity unavailable",
              "Check access to /proc/self/cgroup and /proc/sys/kernel/random/boot_id.")

    return {
        "status": "blocked" if errors else "ready", "executables": tools,
        "manager_reachable": reachable, "manager_layout": layout,
        "memory_swap_max": swap, "runtime_private": runtime,
        "helper_supported": helper, "next_steps": steps,
    }, {
        "preflight_ok": not errors, "errors": errors, "user_manager": manager,
        "user_controllers": controllers, "launcher_cgroup": launcher,
    }


def doctor():
    try:
        host = monitor.probe_host(gpu_probe=_gpu)
    except (OSError, RuntimeError, ValueError):
        host = {"reasons": {"host": "host probe failed"}}
    platform = {"python": ".".join(map(str, sys.version_info[:3])),
                "python_supported": sys.version_info >= (3, 12),
                "linux": sys.platform == "linux", "wsl": host.get("wsl")}
    state = _state_directory()
    jobs, preflight = _control(host, platform, state)
    processes, orca = _processes(platform), _orca()
    return {
        **preflight, "host": host, "platform": platform, "state_directory": state,
        "capabilities": {
            "dashboard": _dashboard(host, platform, state), "controlled_jobs": jobs,
            "processes": processes, "orca": orca, "nvidia": _nvidia(host),
            "sessions": _sessions(processes, orca),
        },
        "limitations": [
            "Read-only preflight. Every launch checks actual job and aggregate kernel limits.",
            "Resource limits apply only to wrapped Linux jobs and their ordinary descendants.",
            "Process discovery is read-only. Recognition labels do not establish agent identity.",
            "GPU hiding is cooperative. Shared GPU readings cannot establish a per-job quota.",
        ],
    }


def _say_wait(host):
    """For the text only: how long doctor waited for the GPU. The JSON keeps the plain reason."""
    gpu = host.get("gpu") or {}
    reasons = gpu.get("reasons") or {}
    if reasons.get("devices") != "nvidia-smi timed out":
        return host
    reason = f"nvidia-smi timed out after {monitor._DASHBOARD_GPU_TIMEOUT:g} seconds"
    return {**host, "gpu": {**gpu, "reasons": {**reasons, "devices": reason}}}


def render_doctor(data):
    def flag(value):
        return "unknown" if value is None else "yes" if value else "no"

    platform, host = data["platform"], data["host"]
    features = data["capabilities"]
    jobs = features["controlled_jobs"]
    version = monitor._label(data["user_manager"].get("Version"))
    controllers = data["user_controllers"]
    listed = "unknown" if controllers is None else " ".join(controllers) or "none"
    state = "new" if data["state_directory"] == "missing" else data["state_directory"]
    orca = "CLI found" if features["orca"]["status"] == "cli_found" else "not installed"
    sessions = features.get("sessions")
    lines = [
        f"Python {platform['python']}   Linux {flag(platform['linux'])}   WSL marker {flag(platform['wsl'])}   "
        f"kernel {monitor._label(host.get('kernel'), 100)}",
        f"systemd PID 1 {flag(host.get('systemd_pid1'))}   user manager {version}   "
        f"reachable {flag(jobs['manager_reachable'])}   expected layout {flag(jobs['manager_layout'])}",
        f"cgroup v2 {flag(host.get('cgroup_v2'))}   user controllers {listed}   "
        f"memory.swap.max {flag(jobs['memory_swap_max'])}",
        f"Private runtime {flag(jobs['runtime_private'])}   helper path supported {flag(jobs['helper_supported'])}   "
        f"state {state}   launcher {monitor._label(data['launcher_cgroup'], 180)}",
        monitor.render_status([], _say_wait(host)).removesuffix("\nNo jobs."),
        f"Dashboard {features['dashboard']['status']}   controlled jobs {jobs['status']}   "
        f"processes {features['processes']['status']}   Orca (optional) {orca}   "
        f"NVIDIA (optional) {features['nvidia']['status']}",
        *([_render_sessions(sessions)] if sessions else []),
        "Control preflight " + ("passed" if data["preflight_ok"] else "failed"),
        *data["errors"],
    ]
    for feature in features.values():
        lines.extend(step for step in feature["next_steps"] if step not in lines)
    return "\n".join(lines)


_DIRECTORY_STATES = {"ok": "found, safe, searchable", "missing": "not found", "unsafe": "found, unsafe",
                     "unreadable": "found, not searchable"}
# Doctor runs stat on <codex home>/sessions and opens this process's own descriptor table: the
# adapter reads the link targets of a Codex process's descriptors and never searches the directory.
_CODEX_STATES = {**_DIRECTORY_STATES, "ok": "found, safe, own descriptor table readable",
                 "unreadable": "found, safe, own descriptor table not readable"}


def _render_sessions(sessions):
    def directory(item, states=_DIRECTORY_STATES):
        # found is None when the adapter could not resolve or describe its directory at all.
        text = "could not be checked" if item.get("found") is None else states.get(item["state"], "unknown")
        origin = {"option": "", "environment": " (from its variable)"}.get(item.get("origin"), "")
        return text + origin + ("" if item["enabled_by_default"] else ", source off by default")

    orca = "CLI found" if sessions["orca"] == "cli_found" else "not installed"
    return (f"Sessions {sessions['status']}   default sources {', '.join(sessions['default_sources'])}   "
            f"Orca {orca}   Claude sessions {directory(sessions['claude'])}   "
            f"Codex sessions {directory(sessions['codex'], _CODEX_STATES)}   "
            f"process census {sessions['census']['status']}")
