"""Command-line interface for controlled jobs and read-only observations."""

import argparse
from contextlib import ExitStack
from itertools import batched, chain
import json
import math
import os
from pathlib import Path
import stat
import sys
import time

from . import __version__, backend, config, monitor, records, runner, session_identity
from .backend import ControlError
from .capabilities import doctor, render_doctor


def valid_interval(number):
    return type(number) in (int, float) and 0.1 <= number <= 31536000


def seconds(value):
    number = float(value)
    if not valid_interval(number):
        raise argparse.ArgumentTypeError("seconds must be finite and in [0.1, 31536000]")
    return number


def _dashboard_port(value):
    if not value.isascii() or not value.isdecimal() or not 0 <= int(value) <= 65535:
        raise argparse.ArgumentTypeError("port must be in [0, 65535]")
    return int(value)


def _idle_interval(value):
    if value == "off":
        return value
    try:
        return seconds(value)
    except ValueError:
        raise argparse.ArgumentTypeError("provide seconds, or off") from None


def _alert(value):
    """NAME=VALUE of --alert, as the rule's name and the rule, or None for off."""
    from . import alerts
    name, _, setting = value.partition("=")
    if name not in alerts.RULES:
        raise argparse.ArgumentTypeError(f"provide NAME=VALUE, NAME being one of {', '.join(alerts.RULES)}")
    if setting == "off":
        return name, None

    def lasting(text):
        number = seconds(text)
        return int(number) if number == int(number) else number

    limit = unit = duration = None
    try:
        if name == alerts.JOB:
            takes = "on"
            if setting != "on":
                raise ValueError
        elif name in (alerts.WAITING, alerts.FINISHED):
            takes = "seconds in [0.1, 31536000]"
            duration = lasting(setting)
        else:
            number, slash, length = setting.partition("/")
            if name == alerts.SESSION_MEMORY:
                takes, unit = "MiB (an integer from 16 to 1073741824), optionally /seconds,", "bytes"
                limit = config.integer(16, 2**30)(number) * config.MIB
            else:
                takes, unit = "percent (an integer from 1 to 100), optionally /seconds,", "percent"
                limit = config.integer(1, 100)(number)
            duration = lasting(length) if slash else alerts.NUMBER_SECONDS
    except (ValueError, argparse.ArgumentTypeError):
        raise argparse.ArgumentTypeError(f"{name} takes {takes} or off") from None
    return name, alerts.Rule(name, limit, unit, duration)


def _orca_path(value):
    if "/" not in value or not value.isprintable():
        raise argparse.ArgumentTypeError("provide a path to the Orca IDE CLI")
    return value


def _session_sources(value):
    from . import session_sources
    try:
        return session_sources.parse_sources(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error).partition(" takes ")[2]) from None


def _session_labels(value):
    from . import session_sources
    try:
        return session_sources.parse_labels(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error).partition(" takes ")[2] + ", or none") from None


def _directory_option(value):
    if not value or not value.isprintable():
        raise argparse.ArgumentTypeError("provide a directory path")
    return value


def _session_source_options(command):
    """The dashboard's session source settings, with the same parsing and defaults."""
    command.add_argument("--session-sources", type=_session_sources, metavar="LIST",
                         help="session sources, comma-separated from orca, claude, codex, process-tree; "
                              "default orca,claude,process-tree")
    command.add_argument("--session-labels", type=_session_labels, default=(), metavar="LIST",
                         help="opt-in row labels, comma-separated from directory, name; default none")
    command.add_argument("--claude-config-dir", type=_directory_option, metavar="PATH",
                         help="Claude Code configuration directory, default $CLAUDE_CONFIG_DIR or ~/.claude")
    command.add_argument("--codex-home", type=_directory_option, metavar="PATH",
                         help="Codex home directory, default $CODEX_HOME or ~/.codex")


def _timing_options(command):
    command.add_argument("--duration", type=seconds, help="seconds, default until interrupted")
    command.add_argument("--interval", type=seconds, default=2.0, help="seconds between snapshots")


def _session_commands(commands):
    sessions = commands.add_parser("sessions", allow_abbrev=False,
                                   help="observe existing local agents or report session history")
    actions = sessions.add_subparsers(dest="session_action", required=True)
    for name, description in (("status", "observe existing agents once without writing history"),
                              ("monitor", "repeat read-only observations of existing agents"),
                              ("report", "group declared job attempts and saved observations separately")):
        command = actions.add_parser(name, allow_abbrev=False, help=description, description=description)
        command.add_argument("--json", action="store_true", help="one JSON object per result")
        if name == "report":
            command.add_argument("session_key", nargs="?", metavar="SESSION_KEY",
                                 help="exact key such as declared:review, orca:ID, claude:ID, codex:ID "
                                      "or tree:AGENT:DIGEST")
        else:
            command.add_argument("--orca-cli", metavar="PATH", help="path to the Orca IDE CLI")
            _session_source_options(command)
        if name == "monitor":
            _timing_options(command)
            command.add_argument("--record", action="store_true",
                                 help="save each observation in the private state directory")


def _process_limit(value):
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 512:
        raise argparse.ArgumentTypeError("limit must be in [1, 512]")
    return int(value)


def _process_commands(commands):
    process = commands.add_parser("processes", allow_abbrev=False,
                                  help="observe local Linux processes without Orca")
    actions = process.add_subparsers(dest="process_action", required=True)
    for name in ("status", "monitor"):
        command = actions.add_parser(name, allow_abbrev=False,
                                     help="sample processes once" if name == "status"
                                     else "repeat read-only process observations")
        command.add_argument("--json", action="store_true", help="complete bounded snapshot per line")
        command.add_argument("--scope", choices=("user", "all-readable"), default="user",
                             help="current Linux user (default) or other readable processes too")
        command.add_argument("--agent-rules", metavar="PATH", help="exact-match agent rules in TOML")
        command.add_argument("--sort", choices=("cpu", "memory", "read", "write", "pid"),
                             default="cpu", help="text table ordering, default cpu")
        command.add_argument("--limit", type=_process_limit, default=50,
                             help="text table rows, default 50; JSON retains the full bounded snapshot")
        command.add_argument("--agents-only", action="store_true",
                             help="show only rule-matched candidates in the text table")
        if name == "monitor":
            _timing_options(command)


def parser():
    root = argparse.ArgumentParser(prog="wsl-resource", allow_abbrev=False)
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="action", required=True)
    launch = commands.add_parser("run", allow_abbrev=False, help="launch a bounded Linux job")
    launch.add_argument("--name", required=True, help="public job label")
    launch.add_argument("--task", help="non-sensitive assignment description")
    launch.add_argument("--parent", help="related job or assignment ID (metadata only)")
    launch.add_argument("--batch", action="store_true", help="always use direct stdio")
    session_identity.add_arguments(launch)
    config.add_limits(launch)
    launch.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")
    check = commands.add_parser(
        "doctor", help="inspect WSL and feature prerequisites", allow_abbrev=False,
        description="Read-only setup checks. Exit 0 means controlled-job preflight passed. "
                    "Exit 1 means it failed. The dashboard can still show available readings.",
    )
    check.add_argument("--json", action="store_true", help="include individual checks and next steps")
    for name, help_text in (("status", "show live jobs and recorded outcomes"),
                            ("monitor", "repeat status observations")):
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        sub.add_argument("--json", action="store_true")
        if name == "monitor":
            _timing_options(sub)
    _session_commands(commands)
    _process_commands(commands)
    dashboard = commands.add_parser("dashboard", allow_abbrev=False,
                                    help="serve monitoring and opt-in real limit tests on 127.0.0.1")
    dashboard.add_argument("--port", type=_dashboard_port, default=8765,
                           help="loopback port, default 8765 (0 selects a free port)")
    dashboard.add_argument("--interval", type=seconds, default=2.0,
                           help="target seconds between samples, default 2")
    dashboard.add_argument("--idle-interval", type=_idle_interval, metavar="SECONDS|off",
                           help="target seconds between samples while nobody looks at the dashboard, "
                                "default 40, at least --interval; off: always sample every --interval")
    dashboard.add_argument("--alert", type=_alert, action="append", default=[], metavar="NAME=VALUE",
                           help="set one alert rule; repeatable, the last one for a name wins. "
                                "waiting=SECONDS, finished=SECONDS, job=on, memory=PERCENT[/SECONDS], "
                                "swap=PERCENT[/SECONDS], session-memory=MIB[/SECONDS], "
                                "gpu-memory=PERCENT[/SECONDS], or NAME=off. Default: waiting=15 finished=60 "
                                "job=on memory=90/60, the others off; /SECONDS is 60 when left out. SECONDS: 0.1 to "
                                "31536000; PERCENT: an integer from 1 to 100; MIB: an integer from 16 to 1073741824")
    dashboard.add_argument("--alerts", choices=("off",), help="off: no alerts, whatever --alert says")
    dashboard.add_argument("--session-interval", type=seconds, default=6.0,
                           help="target seconds between Orca observations, default 6, at least --interval")
    dashboard.add_argument("--session-metadata-interval", type=seconds, default=30.0,
                           help="target seconds between Orca metadata refreshes while viewed, "
                                "default 30, at least --session-interval")
    dashboard.add_argument("--orca-cli", type=_orca_path, metavar="PATH",
                           help="path to the Orca IDE CLI")
    dashboard.add_argument("--discovery", choices=("auto", "process", "orca"), default="auto",
                           help="auto: processes plus available Orca sessions; process: no Orca calls")
    dashboard.add_argument("--process-scope", choices=("user", "all-readable"), default="user",
                           help="scope of generic process observations, default current user")
    dashboard.add_argument("--agent-rules", metavar="PATH", help="exact-match agent rules in TOML")
    dashboard.add_argument("--session-sources", type=_session_sources, metavar="LIST",
                           help="session sources, comma-separated from orca, claude, codex, process-tree; "
                                "default orca,claude,process-tree (the local ones need auto or process "
                                "discovery, orca needs auto or orca discovery)")
    dashboard.add_argument("--session-labels", type=_session_labels, default=(), metavar="LIST",
                           help="opt-in row labels, comma-separated from directory, name; default none")
    dashboard.add_argument("--claude-config-dir", type=_directory_option, metavar="PATH",
                           help="Claude Code configuration directory, default $CLAUDE_CONFIG_DIR or ~/.claude")
    dashboard.add_argument("--codex-home", type=_directory_option, metavar="PATH",
                           help="Codex home directory, default $CODEX_HOME or ~/.codex")
    commands.add_parser("stop", help="stop a verified owned service").add_argument("job_id")
    commands.add_parser("report", help="read the completed Markdown report").add_argument("job_id")
    return root


def _candidates(jobs):
    for job in jobs:
        if job.get("record_consistent") is False:
            job["status"] = "inconsistent"
            continue
        if job.get("receipt"):
            job["status"] = job.get("outcome")
            continue
        started = job.get("unit_started")
        if not isinstance(started, dict):
            job["status"] = "incomplete" if job.get("lifecycle") != "stale" else "stale"
            job.pop("sample", None)
            continue
        yield job


def _failed_observation(job, error):
    job["status"] = "stale" if type(error) is ControlError else "unverified"
    job["status_reason"] = str(error)
    job.pop("sample", None)


def _observed(job, state, sample):
    # The directory opened for counters must still be the recorded service,
    # even if a path was replaced immediately after the manager check.
    if sample["available"] and (sample["boot_id"] != job["host"]["boot_id"]
                                or sample["cgroup_path"] != job["cgroup_path"]
                                or not sample["cgroup_id"].endswith(f":{job['cgroup_inode']}")):
        raise ControlError("sampled cgroup identity mismatch")
    job["sample"] = sample
    if state == "deactivating":
        job["status"] = "stopping"
    elif not sample["available"]:
        job["status"] = "unavailable"
    else:
        job["status"] = "running"


def _observe_fresh(jobs, previous, *, boot=None):
    """Inspect each service separately, reading the full hierarchy on every sample."""
    return _observe_batches(((job,) for job in jobs), previous, boot=boot, reuse_limits=False)


def _observe_batches(batches, previous, *, boot=None, reuse_limits=True):
    """Bracket counter reads with exact service and aggregate checks."""
    if boot is None:
        boot = backend.boot_id()

    def require_boot(current):
        # A different local boot contradicts the whole observation. An old
        # record on a stable local boot is rejected only for that job.
        if not current or current != boot:
            raise ControlError("boot identity changed during observation")

    aggregate = invocation = None
    verified = False
    with ExitStack() as context:
        for batch in batches:
            require_boot(backend.boot_id())
            jobs = []
            for job in batch:
                try:
                    backend.record_unit(job, boot=boot)
                    jobs.append(job)
                except (OSError, ControlError, ValueError) as error:
                    _failed_observation(job, error)
            if not jobs:
                continue
            current, before = backend.observe_units(jobs)
            require_boot(backend.boot_id())
            if invocation is None:
                invocation = current
                hierarchy = monitor.observe_slice(backend.SLICE_PATH, reuse_limits=reuse_limits)
                sample = context.enter_context(hierarchy)
            elif invocation != current:
                raise ControlError("aggregate invocation changed during observation")
            pending = []
            for job in jobs:
                try:
                    backend.check_observation(job, invocation, before, boot)
                    old = previous.get(job["job_id"], job.get("sample"))
                    reading = sample(job["cgroup_path"], old, inode=job["cgroup_inode"])
                except (OSError, ControlError, ValueError) as error:
                    _failed_observation(job, error)
                    continue
                if reading["boot_id"] is not None:
                    require_boot(reading["boot_id"])
                if aggregate is None:
                    aggregate = sample(backend.SLICE_PATH, previous.get("aggregate"))
                    require_boot(aggregate["boot_id"])
                pending.append((job, reading))
            if not pending:
                continue
            current, after = backend.observe_units([job for job, _ in pending])
            require_boot(backend.boot_id())
            if current != invocation:
                raise ControlError("aggregate invocation changed during observation")
            for job, reading in pending:
                try:
                    state = backend.check_observation(job, invocation, after, boot)
                    _observed(job, state, reading)
                    verified = True
                except (OSError, ControlError, ValueError) as error:
                    _failed_observation(job, error)
    require_boot(backend.boot_id())
    return aggregate if verified else None


def snapshot(state_dir, previous, *, include_gpu_processes=True, history_cache=None, gpu_probe=None,
             cpu_window=None):
    options = {} if gpu_probe is None else {"gpu_probe": gpu_probe}
    if cpu_window is not None:
        options["cpu_window"] = cpu_window
    host = monitor.probe_host(include_gpu_processes=include_gpu_processes, **options)
    jobs = (records.list_runs(state_dir) if history_cache is None
            else records.list_runs(state_dir, cache=history_cache))
    batches = batched(_candidates(jobs), backend.OBSERVATION_BATCH_SIZE)
    first = next(batches, ())
    aggregate = None
    try:
        if len(first) == 1 and backend.OBSERVATION_BATCH_SIZE > 1:
            aggregate = _observe_fresh(first, previous, boot=host.get("boot_id"))
        elif first:
            aggregate = _observe_batches(chain((first,), batches), previous, boot=host.get("boot_id"))
    except (OSError, ControlError, ValueError) as error:
        # No partial publication if the common identity or readings are uncertain.
        for job in _candidates(jobs):
            _failed_observation(job, error)
    return {"host": host, "aggregate": aggregate, "jobs": jobs}


def aggregate_line(sample):
    limits = sample.get("local_limits") or {}

    def value(mapping, key, scale=1):
        raw = mapping.get(key)
        return f"{raw / scale:.1f}" if isinstance(raw, (int, float)) else "?"

    cpu = value(sample, "cpu_percent_one_core")
    memory = value(sample, "memory_current_bytes", config.MIB)
    maximum = value(limits, "memory_max_bytes", config.MIB)
    tasks = sample.get("tasks_current")
    return (f"Shared slice   CPU {cpu}/{value(limits, 'cpu_percent')}% of one CPU   "
            f"RAM {memory}/{maximum} MiB   tasks {tasks if tasks is not None else '?'}/"
            f"{limits.get('tasks_max') or '?'}")


def _ticks(args):
    """Start immediately. A status command has no interval and yields exactly once."""
    start = time.monotonic()
    while True:
        tick = time.monotonic()
        yield
        if not hasattr(args, "interval"):
            return
        due = tick + args.interval
        if args.duration and max(time.monotonic(), due) >= start + args.duration:
            return
        time.sleep(max(0, due - time.monotonic()))


def sessions(args, state_dir):
    # Reporting never probes processes. Observation alone never writes a record.
    if args.session_action == "report":
        from . import session_records
        summary = session_records.summarize(state_dir, session_key=args.session_key)
        print(json.dumps(summary, allow_nan=False) if args.json else session_records.render_summary(summary))
        return

    from . import session_monitor, session_sources
    sources, labels = session_sources.resolve(
        "auto", args.session_sources, args.session_labels, claude_config_dir=args.claude_config_dir,
        codex_home=args.codex_home)
    if not set(sources) & set(session_sources.LOCAL_SOURCES):
        # The Orca source alone: the 0.8.0 commands, observations and records, unchanged.
        previous = None
        for _ in _ticks(args):
            current = session_monitor.probe_sessions(previous, orca_cli=args.orca_cli)
            _session_output(args, state_dir, current, session_monitor.render_status, previous is None)
            previous = current
        return
    # Local sources: a process census for the command's lifetime, closed on every exit path.
    with session_monitor.SessionObserver(
            sources, labels, orca_cli=args.orca_cli, claude_config_dir=args.claude_config_dir,
            codex_home=args.codex_home, repeating=args.session_action == "monitor") as observer:
        first = True
        for _ in _ticks(args):
            current = observer.observe()
            _session_output(args, state_dir, current, session_monitor.render_sessions, first,
                            labels=bool(observer.labels))
            first = False


def _session_output(args, state_dir, current, render, first, **record):
    if args.session_action == "monitor" and args.record:
        from . import session_records
        try:
            path = session_records.append_observation(state_dir, current, **record)
        except (OSError, ValueError) as error:
            raise ControlError(f"could not record session observation: {error}") from error
        if first:
            print(f"wsl-resource recording observations in {path}", file=sys.stderr)
    if args.json:
        print(json.dumps(current, allow_nan=False), flush=True)
    else:
        if args.session_action == "monitor" and sys.stdout.isatty():
            print("\033[H\033[2J", end="")
        print(render(current), flush=True)


def _render_processes(data, args):
    """Each row is one process. Names and rules never imply control ownership."""
    fields = {"cpu": "cpu_percent_one_core", "memory": "rss_bytes",
              "read": "read_bytes_per_second", "write": "write_bytes_per_second"}
    rows = list(data.get("processes", []))
    if args.agents_only:
        rows = [row for row in rows if row.get("recognition", {}).get("status") == "matched"]

    def number(value):
        return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None

    def order(row):
        if args.sort == "pid":
            return (False, row.get("pid", 0))
        value = number(row.get("metrics", {}).get(fields[args.sort]))
        return (value is None, -value if value is not None else 0, row.get("pid", 0))

    def show(value, scale=1):
        value = number(value)
        if value is None:
            return "?"
        scaled = value / scale
        return "<0.1" if 0 < scaled < 0.1 else f"{scaled:.1f}"

    def label(value, fallback="?"):
        if not isinstance(value, str) or not value.isprintable():
            return fallback
        return monitor._label(value, 48) or fallback

    rows.sort(key=order)
    coverage = data.get("coverage", {})
    lines = [f"Linux processes   scope {args.scope}   observe only   ? = unknown",
             "PID      PPID     NAME                     AGENT                    CPU/core%   RSS MiB   THREADS   READ KiB/s   WRITE KiB/s"]
    for row in rows[:args.limit]:
        metrics = row.get("metrics", {})
        agent = label(row.get("agent_label"), "—")
        lines.append(f"{row['pid']:<8} {row.get('ppid', '?')!s:<8} {label(row.get('comm')):<24} "
                     f"{agent:<24} {show(metrics.get('cpu_percent_one_core')):>9} "
                     f"{show(metrics.get('rss_bytes'), config.MIB):>9} "
                     f"{show(metrics.get('threads_count')):>9} "
                     f"{show(metrics.get('read_bytes_per_second'), 1024):>12} "
                     f"{show(metrics.get('write_bytes_per_second'), 1024):>13}")
    lines.append(f"Showing {min(len(rows), args.limit)} of {len(rows)} matching sampled processes; "
                 f"sampled {coverage.get('sampled', '?')}, seen {coverage.get('total_seen', '?')}.")
    if coverage.get("partial") or coverage.get("truncated"):
        lines.append("Process discovery is incomplete; unavailable or capped processes may be absent.")
    lines.append("Agent names are rule matches. RSS can include shared pages; rates need two samples.")
    return "\n".join(lines)


def processes(args):
    from . import process_monitor
    rules = process_monitor.load_rules(args.agent_rules)
    # status is one fresh reference probe. monitor keeps one census for its lifetime.
    census = process_monitor.Census(rules=rules, scope=args.scope) if args.process_action == "monitor" else None
    try:
        for _ in _ticks(args):
            if census is None:
                current = process_monitor.probe_processes(None, rules=rules, scope=args.scope)
            else:
                current = census.observe()
            if args.json:
                print(json.dumps(current, allow_nan=False), flush=True)
            else:
                if args.process_action == "monitor" and sys.stdout.isatty():
                    print("\033[H\033[2J", end="")
                print(_render_processes(current, args), flush=True)
    finally:
        if census is not None:
            census.close()


def _declared_labels(jobs):
    """Keep session labels separate from the job table's per-attempt counters."""
    labels = []
    for job in jobs:
        if "session" not in job:
            continue
        try:
            session = session_identity.validate(job["session"])
        except session_identity.IdentityError:
            label = "invalid declaration"
        else:
            label = "declared:" + session["session_id"]
            if "agent" in session:
                label += "   agent " + session["agent"]
            if "assignment_id" in session:
                label += "   assignment " + session["assignment_id"]
        labels.append(f"{job['job_id']}  {label}")
    return "\n".join(["Declared sessions by job", *labels]) if labels else ""


def observe(args, state_dir):
    previous = {}
    # A repeating monitor averages host CPU over each interval. A single status
    # has no earlier reading and keeps the short measurement window.
    window = monitor.CpuWindow() if hasattr(args, "interval") else None
    for _ in _ticks(args):
        data = snapshot(state_dir, previous, cpu_window=window)
        if args.json:
            print(json.dumps(data, allow_nan=False), flush=True)
        else:
            if args.action == "monitor" and sys.stdout.isatty():
                print("\033[H\033[2J", end="")
            if data["aggregate"]:
                print(aggregate_line(data["aggregate"]))
            # The table normally prefers receipt.outcome. Keep contradictory evidence in JSON
            # while preventing an unverified success label from taking precedence in the table.
            rows = [{**row, "receipt": None, "sample": None} if row.get("record_consistent") is False
                    else row for row in data["jobs"]]
            print(monitor.render_status(rows, data["host"]), flush=True)
            if labels := _declared_labels(rows):
                print(labels, flush=True)
        previous = {row["job_id"]: row.get("sample") for row in data["jobs"] if not row.get("receipt")}
        previous["aggregate"] = data["aggregate"]


def report(state_dir, job_id):
    record = records.RunRecord.open(state_dir, job_id)
    job = runner.lookup(state_dir, job_id)
    if job.get("record_consistent") is False:
        raise ControlError("inconsistent record, inspect the original evidence and status --json")
    if not job.get("receipt"):
        raise ControlError(f"no completed report, last recorded lifecycle {job['lifecycle']}")
    path = record.directory / "REPORT.md"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > 2**20:
            raise ControlError("invalid report file")
        sys.stdout.write(stream.read(2**20).decode())


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.action == "doctor":
            data = doctor()
            print(json.dumps(data, allow_nan=False) if args.json else render_doctor(data))
            return 0 if data["preflight_ok"] else 1
        if args.action == "processes":
            processes(args)
            return 0
        state_dir = records.default_state_dir()
        if args.action == "run":
            if len(args.command) < 2 or args.command.pop(0) != "--":
                cli.error("run requires -- COMMAND [ARG ...]")
            if not args.name.strip() or not args.name.isprintable() or len(args.name) > 128:
                cli.error("provide a printable name of 1 to 128 characters")
            if args.task and len(args.task) > 4096:
                cli.error("task description exceeds 4096 characters")
            return runner.Job(args, state_dir).run()
        if args.action == "dashboard":
            from . import alerts, dashboard
            idle = args.idle_interval
            if idle is None:
                idle = max(dashboard.IDLE_SECONDS, args.interval)  # The default follows a longer --interval.
            elif idle == "off":
                idle = None
            elif idle < args.interval:
                cli.error("argument --idle-interval: must be at least --interval, or off")
            dashboard.serve(state_dir, port=args.port, interval=args.interval,
                            session_interval=args.session_interval, orca_cli=args.orca_cli,
                            discovery=args.discovery, process_scope=args.process_scope, agent_rules=args.agent_rules,
                            metadata_interval=args.session_metadata_interval, session_sources=args.session_sources,
                            session_labels=args.session_labels, claude_config_dir=args.claude_config_dir,
                            codex_home=args.codex_home, idle_interval=idle,
                            alert_rules=None if args.alerts == "off" else alerts.chosen(args.alert))
        elif args.action == "sessions":
            sessions(args, state_dir)
        elif args.action == "stop":
            runner.stop(state_dir, args.job_id)
            print(f"Stopped {args.job_id}")
        elif args.action == "report":
            report(state_dir, args.job_id)
        else:
            observe(args, state_dir)
        return 0
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1
    except session_identity.IdentityError as error:
        cli.error(str(error))
    except (ControlError, ValueError, OSError) as error:
        print(f"wsl-resource: {error}", file=sys.stderr)
        return 125
