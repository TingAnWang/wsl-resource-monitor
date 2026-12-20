# Delta Resource for WSL

Download the [v0.2.0 installation bundle](downloads/v0.2.0/delta-resource-0.2.0.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.2.0/delta-resource-0.2.0.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.2.0/delta-resource-0.2.0.manifest.sha256?raw=true).
Follow the [WSL installation guide](docs/INSTALL_WSL.md). The download files are the
verified v0.2.0 bundle; the source below can also be installed with `python3 install.py`.

A local resource controller and interactive monitor for Linux commands and agent sessions in WSL 2. Wrapped jobs receive verified CPU, memory, swap, task and wall-time limits. The browser dashboard shows job/session measurements, shared GPU telemetry, history and illustrative controller scenarios.

## Requirements

Tested baseline: **Ubuntu 24.04 on WSL 2, Python 3.12+, systemd 255+**. Controlled jobs require a functioning systemd user manager and delegated cgroup-v2 cpu/memory/pids controllers. Host monitoring can still show available readings without control prerequisites. Other distributions are capability-checked, not all tested.

Orca IDE is optional for identifying existing Orca sessions. Wrapped jobs and declared session labels do not require it. NVIDIA GPU tooling is optional for GPU readings. The offline installer needs no Node, pip, downloaded Python packages or administrator privileges.

## Install and open

Extract the release on the WSL Linux filesystem, enter that directory, then run:

```sh
python3 install.py
~/.local/bin/delta-resource doctor
~/.local/bin/delta-resource dashboard
```

Open the complete local link printed by the dashboard. It contains a per-launch access token. The server binds only to 127.0.0.1 and runs until Ctrl-C in its terminal. Closing the browser does not stop it. No startup service is installed; stopping the dashboard leaves agents and jobs running.

If ~/.local/bin is on your PATH, use `delta-resource` from any directory. The installer does not edit shell configuration. See `python3 install.py --help` for a custom prefix and removal, and [WSL setup](docs/INSTALL_WSL.md) for prerequisites. Read diagnostics before considering a WSL restart with unfinished work.

## Controlled work

```sh
~/.local/bin/delta-resource run --profile review --name example \
  --session-id example-session -- /usr/bin/true
~/.local/bin/delta-resource status
~/.local/bin/delta-resource sessions report declared:example-session
```

The review profile allows 100% of one logical CPU, 1 GiB RAM, zero swap, 128 tasks/threads and a one-hour runtime per job. Jobs share an aggregate cap. Use `delta-resource run --help` for profiles and overrides. The launcher checks kernel limits before executing the payload and refuses unverified launches. Labels do not prove provider/model identity. Stop only a verified owned job with `delta-resource stop JOB_ID`.

For existing local Orca sessions:

```sh
~/.local/bin/delta-resource sessions status
~/.local/bin/delta-resource sessions monitor --interval 2 --duration 10 --record
~/.local/bin/delta-resource sessions report
```

Existing sessions keep their controls. Names or arbitrary PIDs do not grant control authority.

## Dashboard and scope

Select jobs/sessions for CPU and memory trends and events. Pause or scrub sampled history. Shared GPU charts include utilization, VRAM, temperature and power when supported; both inspectors use the same sampled frame. Simulation uses illustrative data and launches no workloads.

100% of one CPU differs from the host all-core percentage. Session RSS can overlap shared pages/nested trees; job memory is a cgroup charge. Do not sum overlapping scopes. Missing readings are gaps/dashes, not zero. Sampling is not complete lifetime accounting.

GPU readings are device-wide and may include work outside WSL. Per-agent GPU ownership, hard GPU/VRAM quotas and remote provider model computation are not measured. Driver power settings are not Delta-enforced limits. Missing GPU support leaves CPU/RAM functionality available.

## Records and removal

Each Linux user has a separate installation and records. Records normally use ~/.local/state/delta-resource or the applicable XDG state directory. Set DELTA_RESOURCE_STATE_DIR for a different private Linux directory. The dashboard does not persist session observations implicitly; recording is explicit through the session monitor.

The release contains software and tests, not private work history, credentials, transcripts or restored projects. Uninstall preserves records and unrelated files. It does not stop active jobs or erase their evidence.
