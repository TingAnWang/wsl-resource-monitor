# WSL Resource Monitor

Download the [v0.8.0 installation bundle](downloads/v0.8.0/wsl-resource-0.8.0.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.8.0/wsl-resource-0.8.0.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.8.0/wsl-resource-0.8.0.manifest.sha256?raw=true).
Start with the [human and AI runbook](docs/RUNBOOK.md).
The source can also be installed with `python3 install.py`.
Previous [v0.7.1](downloads/v0.7.1/), [v0.7.0](downloads/v0.7.0/), [v0.6.0](downloads/v0.6.0/), [v0.5.0](downloads/v0.5.0/), [v0.4.0](downloads/v0.4.0/), [v0.3.0](downloads/v0.3.0/) and [v0.2.0](downloads/v0.2.0/) downloads remain available for matching-version removal and history migration.

Validation: **645 offline tests passed**, with 21 optional tests skipped. The release archive builds reproducibly, and an installation from it passed its self-check. The live scenario suite, the installed real limit tests and a GPU workload were not run for this release. See the [validation guide](docs/VALIDATION.md#080-release-status) for what was measured and the limits of the evidence.

Find out which Linux processes are using CPU, memory and storage I/O in WSL 2. Open a local dashboard or compare samples in a terminal. You can also run new commands with verified resource limits and inspect their recorded outcomes.

**Version 0.8.0** makes the dashboard much cheaper to run and keeps controlled jobs working when many start or stop at once. It is still pure Python using only the standard library, and it ships no compiled parts. [What is new in 0.8.0](#what-is-new-in-080) lists the measured gains and every change a user or script can notice, including changed exit codes.

For a walkthrough, see the [step-by-step runbook](docs/RUNBOOK.md) and [validation guide](docs/VALIDATION.md). Both are included in this archive. To upgrade from [0.7.1](docs/INSTALL_WSL.md#upgrade-from-071), [0.7.0](docs/INSTALL_WSL.md#upgrade-from-070), [0.6.0](docs/INSTALL_WSL.md#upgrade-from-060), [0.5.0](docs/INSTALL_WSL.md#upgrade-from-050), [0.4.0](docs/INSTALL_WSL.md#upgrade-from-040), [0.3.0](docs/INSTALL_WSL.md#upgrade-from-030) or [0.2.0](docs/INSTALL_WSL.md#upgrade-from-020), finish or stop your controlled jobs, [prepare both releases](docs/INSTALL_WSL.md#before-upgrading) and use the matching old uninstaller before installing 0.8.0. Keep your record directory settings.

## What is new in 0.8.0

### Measured gains

All figures come from one 16-CPU WSL 2 laptop. They describe that machine and are not guarantees.

**Dashboard cost.** Each scenario ran a dashboard from the 0.7.1 and the 0.8.0 source with default settings (two-second interval, Orca and GPU available) and one client polling every two seconds. Each run measured 60 seconds after a 12-second warm-up. Each scenario ran twice, alternating which version went first. CPU is the dashboard server plus its child processes, in milliseconds of CPU per second of wall time: 10 ms/s is 1% of one logical CPU. Ranges span the two runs.

| Scenario | 0.7.1 CPU, ms/s | 0.8.0 CPU, ms/s | 0.8.0 sampling cycle, median | Distinct samples in 30 polls, 0.7.1 / 0.8.0 |
| --- | ---: | ---: | ---: | ---: |
| Idle, about 55 own processes | 79.8–80.8 | 10.9–11.2 | 4.4–4.7 ms | 30 / 30 |
| 1,000 extra idle processes | 126.9–127.3 | 23.4–26.2 | 28.1–29.3 ms | 21–26 / 30 |
| 3,500 extra idle processes | 227.4–232.2 | 50.2–51.8 | 72.6–73.5 ms | 20–30 / 30 |
| 16 CPU-bound processes on 16 CPUs | 98.5–113.7 | 16.4–16.7 | 10.3–14.4 ms | 21 / 30 |
| 1,000 extra processes and 16 CPU-bound ones | 187.6–202.4 | 34.0–37.7 | 73.9–77.5 ms | 21 / 30 |

Ranges are rounded against 0.8.0. In every run of both versions the dashboard reported the same source statuses. When 0.7.1 delivered fewer than 30 distinct samples, its sampling cycle had overrun the two-second interval, so the client received the same sample twice.

Most of the saving is in child processes: 71.2–111.7 ms/s for 0.7.1 and 6.7–12.0 ms/s for 0.8.0 across these runs. Version 0.7.1 started `nvidia-smi` for every GPU reading and two Orca CLI queries for every Orca observation. Version 0.8.0 keeps one `nvidia-smi` running and reuses Orca metadata between refreshes. The process census keeps two files open per process instead of reopening them on every sample. This costs some memory. In the same runs the server's resident memory was 25.9–26.1 MiB idle in both versions, but with 3,500 extra processes 29.9–30.1 MiB for 0.7.1 and 38.7–38.8 MiB for 0.8.0: 8.6–8.9 MiB more, or about 2.6 KiB per extra process. The long-running `nvidia-smi` uses about 27 MiB of its own, while each of 0.7.1's short-lived queries used 26–57 MiB while it ran.

**Controlled jobs.** Separate runs with real bounded jobs on the same laptop, on development builds of 0.8.0, mostly with one or two repetitions, so tails are indicative. Some 0.7.1 figures come from runs during which other work was active.

- **64 jobs launched at once**: 0.7.1 took 2.54 seconds at the median and 5.13 at most on an idle machine. With 16 CPU-bound processes running it took 5.97–6.01 and 12.34–12.55 seconds, and 1 to 6 of the 64 launches failed with `timed out acquiring the user manager lock`. 0.8.0 took 0.69–0.71 and 0.77–0.80 seconds idle, 1.09–1.25 and 1.63–1.75 seconds under the same load, and every launch succeeded.
- **Eight simultaneous stops of jobs that ignore TERM**: 0.7.1 lost 2 of the 8 stops and an unrelated launch. 0.8.0 completed all 8 in 2.20–2.27 seconds while an unrelated launch took 0.12 seconds.
- **64 jobs finishing at once** in a store of 300 completed jobs: 1.23 seconds at the median in 0.7.1, about 0.12–0.14 seconds in 0.8.0.
- **Supervisor**: with 16 sleeping jobs, measured in the same session, each job's supervisor used 117.8 ms of CPU per job-minute in 0.7.1 (median, range 102–139) and 66.7 ms in 0.8.0 (58–79), with 732 and 222 voluntary context switches. It now sleeps until something happens instead of waking ten times a second.
- **Launch helper**: its CPU counts against the job's own quota. Per run it fell from 13.3 to 6.4 ms at start and from 14.5 to 5.9 ms after the job stops (medians of 200). At a 1% CPU quota, 26 of 26 short jobs kept their result, against 6 of 26 with the 0.7.1 helper.

**Browser.** With synthetic frames at the largest size (512 processes, 64 jobs, 64 sessions), the page's retained history fell from 42.8 to 22.8 MiB and its main-thread time per poll in headless Chromium from 21.2–22.1 to 16.7–18.1 ms, measured while another benchmark was running. Polls are now timed to arrive just after each new sample. In simulation, with server responses taking 20, 100 and 250 ms, the 0.7.1 page skipped samples and broke its chart lines 2, 9 and 22 times per 180 frames; the 0.8.0 page did not break them.

**No compiled parts.** 0.8.0 stays Python standard-library only and ships no compiled code. A native launch helper in Rust or C was built and measured. It would have saved 50–80 ms when 64 jobs start at once on an idle machine and nothing measurable under load, at the cost of a second implementation of a security-relevant helper and per-architecture binaries or a compiler at install time.

### Changes you or your scripts can notice

**Exit codes and receipts.**

- `wsl-resource stop` of a job that ignores TERM, so that systemd kills it after the two-second grace: was outcome `timeout` with exit 124, is now `stopped` with exit 143.
- Cancelling the launcher (for example Ctrl-C) of such a job: was `timeout`/124, is now `cancelled` with 128 + the signal number (130 for Ctrl-C, 143 for SIGTERM).
- A job whose main process exits by itself while processes it left behind ignore TERM: was `timeout`/124, is now the main process's own result (`succeeded`/0 or `failed` with its exit code) plus a warning that leftover processes were killed, provided the record proves the wall-time limit had not expired. Without that proof it stays `timeout`/124.
- `timeout`/124 now means that the job's own wall-time limit ended it.
- Receipts and the `finished` event gain `stop_enforcement`: `exited_within_grace`, `killed_after_grace`, `unknown`, or `null` when no stop, cancellation or time limit ended the job. The schema stays `delta-resource/receipt-v1`. A receipt without the field, written by 0.7.1 or earlier, means `unknown`.
- The launch helper no longer turns a successful job into a failure when another user's process listens on its post-stop address (helper exit 0, was 125), and refuses a malformed request with exit 125 instead of crashing with exit 1. A genuine launcher never causes either case.
- A job keeps the labelling rules of the version that launched it, also after an upgrade.

**Warnings and files.**

- `run --cpu-percent 1` prints a warning: at 1% a short job can end with outcome `unknown`. Use 2% or more.
- In the private runtime directory `/run/user/UID`: `delta-resource.turnstile` beside `delta-resource.lock`, and one `delta-resource-JOB_ID.service.lock` per live job. The launcher removes its file at closeout. Files left by a killed launcher are removed by a later `stop` of that job or when the idle shared slice is released, once that launcher provably no longer exists.
- In the record directory: `index.generation.json` beside `index.sqlite3`, which lets simultaneous closeouts share one index rebuild.
- In your cache directory: `~/.cache/wsl-resource/orca-cli` (or under an absolute `XDG_CACHE_HOME`), a Node compile cache the dashboard gives the Orca CLI. `WSL_RESOURCE_ORCA_COMPILE_CACHE=0` turns it off. The uninstaller removes it.
- The dashboard and `processes monitor` keep up to two descriptors open per process and can raise their soft open-file limit, up to 9,472. Child processes inherit the raised limit.

**Parallel jobs.** Launches into an active shared slice with the same limits no longer wait for each other. `stop` and launcher cancellation no longer hold the per-user lock while systemd waits for a job to exit.

**Dashboard and API.** The frame schema stays `delta-resource/dashboard-v1`. Every addition is optional for older clients.

- New fields: `monitor` (the dashboard's own CPU, memory and tick time), `process_discovery.totals` and `.omitted`, `gpu_sampling.mode`, `session_sampling.metadata_status`, `.metadata_sequence`, `.metadata_age_seconds` and `.metadata_interval_seconds`, and `reasons` on each session row. `processes monitor --json` snapshots gain `coverage.totals` and `coverage.omitted`.
- GPU: one long-running `nvidia-smi` appears among your processes while the dashboard runs. In stream mode `gpu_sampling.timestamp_utc` is when the reading arrived, not when a query started, and `in_flight` is true only until a new stream's first reading. `probe_timeout_seconds` is no longer always 5.0: above a 10-second interval it grows to at most 10. Stopping the dashboard can take up to two seconds.
- Orca: agent and terminal metadata is reused between refreshes, about every 30 seconds while a browser is open (new `--session-metadata-interval`) and about every 84 seconds otherwise. A change that exists only in Orca, such as a new session ID after `/clear`, can take that long to appear. A new or replaced agent reports `unavailable` with reason `metadata_stale` for about 10 seconds before `verified`, so a replaced agent goes `verified`, `unavailable`, `verified`. Session commands still query Orca afresh.
- With more than 512 sampled processes, the dashboard and `processes monitor` fill the rows after agent candidates by CPU, memory and storage rate, not by lowest PID. `processes status` is unchanged.
- In the dashboard and `wsl-resource monitor`, host CPU is the average over the whole interval since the previous sample; `cpu_interval_ns` is about the interval instead of about 50 ms. A single `status` keeps the short window.
- The page times its polls to the server's samples and makes at most 1.25 requests per sampling interval on average.

**Installing and upgrading.**

- The installer refuses to replace or remove an installation while controlled jobs are running and says how many. Wait for them, or stop them with `wsl-resource stop JOB_ID`. `--ignore-running-jobs` proceeds anyway, and those jobs then lose their result. If the systemd user manager cannot be asked, the installer proceeds and says so. See [jobs during an upgrade](docs/INSTALL_WSL.md#controlled-jobs-during-an-upgrade).
- The 0.7.1 uninstaller, which you run before installing 0.8.0, does not check. Finish or stop running jobs first.

## Install offline

Use Python 3.12 or newer in your WSL distribution. Copy the archive and checksum to a fresh directory on the Linux filesystem. Run the following commands there as your normal user, stopping if a check fails.

```sh
sha256sum -c wsl-resource-0.8.0.tar.gz.sha256
tar -xzf wsl-resource-0.8.0.tar.gz
cd wsl-resource-0.8.0
sha256sum -c MANIFEST.sha256
python3 install.py
"$HOME/.local/bin/wsl-resource" --version
"$HOME/.local/bin/wsl-resource" doctor
```

Check that the installed command prints `0.8.0`. The checksums detect changed files. Obtain the release from a trusted source. The installer needs no sudo, pip, network connection, Node or shell profile changes. The launcher uses the Python interpreter that ran the installer. Keep that interpreter and the extracted release for later use. For an alternate location, use `python3 install.py --prefix "$HOME/WSL Tools"` and the executable path printed by the installer.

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

After your jobs finish, check any real test's cleanup and stop the dashboard. Run `python3 install.py --uninstall` from the extracted 0.8.0 release. Repeat your `--prefix` option if applicable. The uninstaller preserves records and unrelated files. It also deletes the dashboard's Orca CLI compile cache.
