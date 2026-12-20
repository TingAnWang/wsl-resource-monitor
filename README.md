# WSL Resource Monitor

Download the [v0.3.0 installation bundle](downloads/v0.3.0/wsl-resource-0.3.0.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.3.0/wsl-resource-0.3.0.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.3.0/wsl-resource-0.3.0.manifest.sha256?raw=true).
Follow the [WSL installation and upgrade guide](docs/INSTALL_WSL.md).
The source below can also be installed with `python3 install.py`.
The original [v0.2.0 downloads](downloads/v0.2.0/) remain available for matching-version removal and history migration.

Find out which Linux processes are using CPU, memory and storage I/O in WSL 2. Open a local dashboard or compare samples in a terminal. You can also run new commands with verified resource limits and inspect their recorded outcomes.

**Version 0.3.0** adds process discovery without Orca, candidate agent labels and the `wsl-resource` command. If you used Delta Resource 0.2.0, follow the [upgrade steps](docs/INSTALL_WSL.md#upgrade-from-020) to keep your history available.

## Start here

Use the [step-by-step runbook](docs/RUNBOOK.md) for installation, preflight, process and GPU observation, the dashboard, a small controlled job, reports, troubleshooting and an AI-operator checklist. Orca and GitHub CLI are optional.

The [validation summary](docs/VALIDATION.md) records 313 passing tests with 14 optional live skips, plus the independently accepted five-case low-limit pass: 17.02 seconds elapsed across six jobs, 3.795773 recorded job CPU-seconds, and a 64 MiB maximum single-job kernel memory peak. Another physical WSL machine remains untested. These are local results, not GitHub Actions results.

The runbook and validation summary are repository documentation added after the frozen 0.3.0 archive. The archive and its checksum are unchanged and include the installation and individual feature guides. This repository currently requires access permission; its owner can grant access or share the release files directly.

## Install offline

Use Python 3.12 or newer in your WSL distribution. Copy the archive and checksum to a fresh directory on the Linux filesystem. Run the following commands there as your normal user, stopping if a check fails.

```sh
sha256sum -c wsl-resource-0.3.0.tar.gz.sha256
tar -xzf wsl-resource-0.3.0.tar.gz
cd wsl-resource-0.3.0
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

Process discovery does not record history automatically. Controlled jobs save records, and `sessions monitor --record` explicitly saves Orca observations. New installations normally use `~/.local/state/wsl-resource` or the corresponding XDG state directory. Existing 0.2.0 history is discovered in place. Use `WSL_RESOURCE_STATE_DIR` to select a private directory. The [state selection guide](docs/INSTALL_WSL.md#choose-a-record-directory) explains how to resolve conflicting paths.

After your jobs finish and you stop the dashboard, run `python3 install.py --uninstall` from the extracted 0.3.0 release. Repeat your `--prefix` option if applicable. The uninstaller preserves records and unrelated files.
