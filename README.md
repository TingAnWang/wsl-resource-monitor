# WSL Resource Monitor

Download the [v0.7.0 installation bundle](downloads/v0.7.0/wsl-resource-0.7.0.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.7.0/wsl-resource-0.7.0.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.7.0/wsl-resource-0.7.0.manifest.sha256?raw=true).
Start with the [human and AI runbook](docs/RUNBOOK.md).
The source can also be installed with `python3 install.py`.
Previous [v0.6.0](downloads/v0.6.0/), [v0.5.0](downloads/v0.5.0/), [v0.4.0](downloads/v0.4.0/), [v0.3.0](downloads/v0.3.0/) and [v0.2.0](downloads/v0.2.0/) downloads remain available for matching-version removal and history migration.

Version **0.7.0** adds independent retry backoff for failed GPU and Orca readings, a bounded cache that validates saved bytes before reusing completed-job summaries, and shared observation reads for live jobs. Saved logs and retention are unchanged; missing telemetry remains an explicit gap.

Validation: **412 offline tests passed**, including the frontend wrapper with **62 Node checks** and **23 distribution tests**. The 14 optional live tests were skipped in that offline command; a separate installed **five-case, six-job live pass passed**, checking CPU throttling, job-local OOM, task limits, timeout, shared limits, stop/cancellation, record integrity and cleanup. Desktop/mobile failure-and-recovery checks also passed. These results do not establish a measured CPU or battery improvement. See the [validation guide](docs/VALIDATION.md#070-release-status) for scope and limitations.

Find out which Linux processes are using CPU, memory and storage I/O in WSL 2. Open a local dashboard or compare samples in a terminal. You can also run new commands with verified resource limits and inspect their recorded outcomes.

**Version 0.7.0** shows when GPU or Orca readings fail and when each source can retry. Other sources keep sampling. Missing readings leave gaps even after recovery. The dashboard rechecks current event log bytes before reusing a completed job summary. Within one snapshot the dashboard and CLI can share systemd and ancestor limit reads while verifying each job separately. Saved logs, retention and job controls are unchanged.

The [validation guide](docs/VALIDATION.md#070-release-status) covers the installed browser checks with simulated outages and a separate live run of all five limit cases.

For a walkthrough, see the [step-by-step runbook](docs/RUNBOOK.md) and [validation guide](docs/VALIDATION.md). Both are included in this archive. To upgrade from [0.6.0](docs/INSTALL_WSL.md#upgrade-from-060), [0.5.0](docs/INSTALL_WSL.md#upgrade-from-050), [0.4.0](docs/INSTALL_WSL.md#upgrade-from-040), [0.3.0](docs/INSTALL_WSL.md#upgrade-from-030) or [0.2.0](docs/INSTALL_WSL.md#upgrade-from-020), [prepare both releases](docs/INSTALL_WSL.md#before-upgrading) and use the matching old uninstaller before installing 0.7.0. Keep your record directory settings.

## Install offline

Use Python 3.12 or newer in your WSL distribution. Copy the archive and checksum to a fresh directory on the Linux filesystem. Run the following commands there as your normal user, stopping if a check fails.

```sh
sha256sum -c wsl-resource-0.7.0.tar.gz.sha256
tar -xzf wsl-resource-0.7.0.tar.gz
cd wsl-resource-0.7.0
sha256sum -c MANIFEST.sha256
python3 install.py
"$HOME/.local/bin/wsl-resource" --version
"$HOME/.local/bin/wsl-resource" doctor
```

The checksums detect changed files. Obtain the release from a trusted source. The installer needs no sudo, pip, network connection, Node or shell profile changes. The launcher uses the Python interpreter that ran the installer. Keep that interpreter and the extracted release for later use. For an alternate location, use `python3 install.py --prefix "$HOME/WSL Tools"` and the executable path printed by the installer.

The tested baseline is Ubuntu 24.04 on WSL 2 with Python 3.12 and systemd 255. `doctor` reports each feature separately. Its exit code reflects controlled-job readiness. A blocked control preflight can still leave process and host monitoring available. See [WSL setup](docs/INSTALL_WSL.md) for filesystem and systemd requirements.

## Find busy processes

```sh
"$HOME/.local/bin/wsl-resource" processes monitor --interval 2 --duration 10
"$HOME/.local/bin/wsl-resource" dashboard
```

Open the complete loopback link printed by the server. Keep it private because the per-launch token permits viewing local measurements and requesting real limit tests. If the port is busy, use `dashboard --port 0`. Closing the browser leaves the server and any test running. No startup service is installed.

Compare [Overall WSL usage](docs/DASHBOARD.md#overall-wsl-usage) with a selected workload. CPU covers all logical CPUs, RAM used is total minus available, and swap used is total minus free. The overall, shared GPU and workload charts pause, inspect and resume together. Overall charts remain available with no jobs or matching rows.

The default process view covers your Linux user. In the dashboard, filter by name or PID and sort by CPU, RSS or read/write rate. For a shorter terminal view, try `processes monitor --sort memory --limit 10` or add `--agents-only` for recognized candidates. Rate columns need two samples of the same process. Missing measurements appear as gaps. Check the coverage indicator before concluding that a process is absent. `--scope all-readable` explicitly broadens the CLI view to other readable processes. Use `--process-scope all-readable` on the dashboard.

The dashboard's default `auto` mode includes available Orca IDE observations. Choose `dashboard --discovery process` for a process view that never invokes Orca, or `dashboard --discovery orca` for Orca session trees without the generic process list. Jobs, host monitoring and optional shared NVIDIA readings are separate from discovery mode.

The defaults are `dashboard --interval 2 --session-interval 6`. The Orca target uses the larger of these two intervals. Between healthy Orca checks, newer frames can reuse the last reading without adding another session chart point. Check the [source age and retry countdown](docs/DASHBOARD.md#when-gpu-or-orca-readings-fail) before comparing readings. Repeated GPU or Orca failures delay only that source's next attempt. The missing observations leave gaps. The dashboard never fills them with zeros or reconstructs them later.

Candidate agent labels are hints from exact-name matching. They cannot establish a provider identity or grant control. From the extracted release, try the [example rules](examples/agents.toml).

```sh
"$HOME/.local/bin/wsl-resource" processes status --agent-rules examples/agents.toml --json
```

Rules using `argv_basename` opt into bounded command-line reads for your own processes. The output omits argument contents. See [process discovery](docs/PROCESSES.md) for rule syntax, privacy and sampling limits, and the [dashboard guide](docs/DASHBOARD.md) for charts and simulations.

## Check resource limits in Simulation

Monitoring is read-only. Opening the dashboard, switching tabs and playing illustrative scenarios start no jobs. To check this machine, use **Simulation → Real limit tests**. **Run selected** requests one case. **Run all** requests five cases in order, up to six jobs. These actions require authentication and start a preflight. A busy or unverifiable controlled group blocks the test. The fixed plans require at least 512 MiB available RAM and use zero swap. The memory case deliberately triggers a job-local out-of-memory kill. The task case expects a refused fork.

Read the [fixed budgets and expected results](docs/DASHBOARD.md#real-limit-tests) before starting. **Stop test** requests cancellation of this server's test jobs only. Wait for cleanup confirmation. If cleanup is unverified, preserve the evidence and inspect the problem before any retry. Ctrl-C in the server terminal shuts down the dashboard and requests cancellation of its active test. No test targets existing workloads, tests GPU quotas or protects the whole machine.

## Run a bounded job

Controlled jobs need a working systemd user manager and delegated cgroup-v2 CPU, memory and task controllers. The launcher checks kernel limits before releasing the payload. Try a small command when the control preflight passes.

```sh
"$HOME/.local/bin/wsl-resource" run --profile review --name example \
  --session-id example-session -- /usr/bin/true
"$HOME/.local/bin/wsl-resource" status
"$HOME/.local/bin/wsl-resource" sessions report declared:example-session
```

Use `run --help` for CPU, memory, swap, task and wall-time settings. Only a verified owned job can be stopped with `stop JOB_ID`. Existing Linux processes and mapped Orca agents remain observation-only. Their rows can overlap job and session measurements. Avoid summing these scopes. Shared GPU readings cannot identify per-agent usage or enforce GPU quotas. See [sessions](docs/SESSIONS.md) and [measurement details](docs/MONITOR.md).

## History and removal

The browser keeps up to 180 live samples in memory. The separate [completed-job cache](docs/RECORDS.md#completed-job-history-in-the-dashboard) belongs to the dashboard server. Closing the server clears its summaries and leaves saved jobs intact. Process discovery does not record history automatically. Dashboard test results last only for that server's lifetime. Test jobs use temporary private storage. See the [runbook](docs/RUNBOOK.md#real-limit-tests-for-humans-and-ai-operators) if cleanup is unverified.

Jobs started with `wsl-resource run` save records, and `sessions monitor --record` explicitly saves Orca observations. New installations normally use `~/.local/state/wsl-resource` or the corresponding XDG state directory. A sole legacy `delta-resource` store is reused in place. Use `WSL_RESOURCE_STATE_DIR` to select a private directory. The [state selection guide](docs/INSTALL_WSL.md#choose-a-record-directory) explains how to resolve conflicting paths.

After your jobs finish, check any real test's cleanup and stop the dashboard. Run `python3 install.py --uninstall` from the extracted 0.7.0 release. Repeat your `--prefix` option if applicable. The uninstaller preserves records and unrelated files.
