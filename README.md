# WSL Resource Monitor

Download the [v0.4.0 installation bundle](downloads/v0.4.0/wsl-resource-0.4.0.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.4.0/wsl-resource-0.4.0.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.4.0/wsl-resource-0.4.0.manifest.sha256?raw=true).
Start with the [human and AI runbook](docs/RUNBOOK.md).
The source can also be installed with `python3 install.py`.
Previous [v0.3.0](downloads/v0.3.0/) and [v0.2.0](downloads/v0.2.0/) downloads remain available for matching-version removal and history migration.

**Verified on the test laptop:** 314 offline tests passed with 14 optional live skips, including 36 frontend checks. Independent review and desktop/mobile browser checks accepted the overall view. See [validation and its limits](docs/VALIDATION.md). These are local results; another physical WSL machine remains untested.

Find out which Linux processes are using CPU, memory and storage I/O in WSL 2. Open a local dashboard or compare samples in a terminal. You can also run new commands with verified resource limits and inspect their recorded outcomes.

**Version 0.4.0** adds [Overall WSL usage](docs/DASHBOARD.md#overall-wsl-usage) alongside your selected workload. See CPU across all logical CPUs, RAM used (total minus available) and swap used (total minus free). These charts use existing Linux host samples, even when no jobs are running or a filter hides every row. Pause, inspect a sample and resume across the overall, shared GPU and workload charts together. GPU readings still describe the shared device.

For a walkthrough, see the [step-by-step runbook](docs/RUNBOOK.md) and [validation guide](docs/VALIDATION.md). Both are included in this archive. To upgrade from [0.3.0](docs/INSTALL_WSL.md#upgrade-from-030) or [0.2.0](docs/INSTALL_WSL.md#upgrade-from-020), [prepare both releases](docs/INSTALL_WSL.md#before-upgrading) and use the matching old uninstaller before installing 0.4.0. Keep your record directory settings.

## Install offline

Use Python 3.12 or newer in your WSL distribution. Copy the archive and checksum to a fresh directory on the Linux filesystem. Run the following commands there as your normal user, stopping if a check fails.

```sh
sha256sum -c wsl-resource-0.4.0.tar.gz.sha256
tar -xzf wsl-resource-0.4.0.tar.gz
cd wsl-resource-0.4.0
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

Open the complete loopback link printed by the server. Keep it private because it contains a per-launch token. If the port is busy, use `dashboard --port 0`. Stop the server with Ctrl-C in its terminal. Closing the browser leaves the server running. No startup service is installed.

The default process view covers your Linux user. In the dashboard, filter by name or PID and sort by CPU, RSS or read/write rate. For a shorter terminal view, try `processes monitor --sort memory --limit 10` or add `--agents-only` for recognized candidates. Rate columns need two samples of the same process. Missing measurements appear as gaps. Check the coverage indicator before concluding that a process is absent. `--scope all-readable` explicitly broadens the CLI view to other readable processes. Use `--process-scope all-readable` on the dashboard.

The dashboard's default `auto` mode includes available Orca IDE observations. Choose `dashboard --discovery process` for a process view that never invokes Orca, or `dashboard --discovery orca` for Orca session trees without the generic process list. Jobs, host monitoring and optional shared NVIDIA readings are separate from discovery mode.

Candidate agent labels are hints from exact-name matching. They cannot establish a provider identity or grant control. From the extracted release, try the [example rules](examples/agents.toml).

```sh
"$HOME/.local/bin/wsl-resource" processes status --agent-rules examples/agents.toml --json
```

Rules using `argv_basename` opt into bounded command-line reads for your own processes. The output omits argument contents. See [process discovery](docs/PROCESSES.md) for rule syntax, privacy and sampling limits, and the [dashboard guide](docs/DASHBOARD.md) for charts and simulations.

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

The browser keeps up to 180 live samples in memory. Process discovery does not record history automatically. Controlled jobs save records, and `sessions monitor --record` explicitly saves Orca observations. New installations normally use `~/.local/state/wsl-resource` or the corresponding XDG state directory. A sole legacy `delta-resource` store is reused in place. Use `WSL_RESOURCE_STATE_DIR` to select a private directory. The [state selection guide](docs/INSTALL_WSL.md#choose-a-record-directory) explains how to resolve conflicting paths.

After your jobs finish and you stop the dashboard, run `python3 install.py --uninstall` from the extracted 0.4.0 release. Repeat your `--prefix` option if applicable. The uninstaller preserves records and unrelated files.
