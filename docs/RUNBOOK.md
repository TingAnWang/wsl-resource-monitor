# WSL Resource Monitor: step-by-step runbook

This guide covers **0.10.0** for you or an AI agent working in your WSL terminal. The examples use the default installation path. For a custom prefix, use the path printed by your installer.

The monitor observes Linux processes visible inside the current WSL distribution. It can place **new commands** under CPU, memory, swap, task and time limits. Existing processes are observation-only. Windows applications, remote inference and automatic intervention against unknown software are outside its control. GPU readings are shared device telemetry; there is no per-agent GPU accounting or GPU/VRAM quota.

## 1. Obtain and verify the release

Open the [repository](https://github.com/TingAnWang/wsl-resource-monitor). It is public, so you need no GitHub account. GitHub CLI is optional.

Save these three files together in a fresh directory under your WSL Linux home. The links point to the versioned repository location. If the files are unavailable there, obtain the matching set directly from the release owner. Once you have them, you can install offline.

- [Installation archive](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.tar.gz?raw=true)
- [Archive checksum](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.tar.gz.sha256?raw=true)
- [File manifest](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.manifest.sha256?raw=true)

In Windows PowerShell, run `wsl.exe --list --verbose` and confirm your distribution uses version 2. In its Linux terminal, run `python3 --version`; installation requires Python 3.12 or newer. The tested baseline is Ubuntu 24.04, Python 3.12 and systemd 255 on WSL 2. Other machines still need their own preflight.

**Upgrading?** From 0.3.0 to 0.9.2, [prepare the upgrade](INSTALL_WSL.md#before-upgrading) and run the commands below: the new installer [replaces the old release by itself](INSTALL_WSL.md#upgrade-from-030-to-092), and you do not need the old release for it. From 0.2.0, [remove it with its own uninstaller first](INSTALL_WSL.md#upgrade-from-020). Preserve your state settings and stop on any ownership conflict. [Verify the upgrade](INSTALL_WSL.md#verify-the-upgrade) and resume at **step 2**.

For a fresh installation or an upgrade from 0.3.0 to 0.9.2, run each command below in order from the directory containing the downloads. Stop if verification or installation fails.

```sh
sha256sum -c wsl-resource-0.10.0.tar.gz.sha256
tar -xzf wsl-resource-0.10.0.tar.gz
sha256sum -c wsl-resource-0.10.0.manifest.sha256
cd wsl-resource-0.10.0
sha256sum -c MANIFEST.sha256
python3 install.py
"$HOME/.local/bin/wsl-resource" --version
```

Look for `OK` on each checksum check, the installed executable path and version `0.10.0`. Checksums detect changed bytes. Obtain the files from a trusted source. Keep the extracted directory and Python interpreter for later removal. The installer needs no sudo, pip downloads or shell-profile changes.

## 2. Check capabilities and the record directory

```sh
"$HOME/.local/bin/wsl-resource" doctor
"$HOME/.local/bin/wsl-resource" doctor --json
```

Read the feature results separately. Exit 0 means controlled-job prerequisites passed; exit 1 means at least one failed. Process monitoring can still work when controlled jobs cannot. `doctor` changes no system settings and launches no workload. It can take up to five seconds longer on a machine where `nvidia-smi` is slow. Its JSON includes feature-specific `next_steps`.

Use the same Linux user and state selection in every terminal. New installations normally use `~/.local/state/wsl-resource` (or the corresponding XDG location). A sole legacy store is reused. If `WSL_RESOURCE_STATE_DIR` or `DELTA_RESOURCE_STATE_DIR` is already set, preserve that choice; conflicting settings or two default stores need an explicit selection. See [state selection](INSTALL_WSL.md#choose-a-record-directory). Changing the path can hide existing records from view without deleting them.

## 3. Inspect usage without Orca

```sh
"$HOME/.local/bin/wsl-resource" processes status --sort memory --limit 10
"$HOME/.local/bin/wsl-resource" processes monitor --interval 2 --duration 10 --sort cpu --limit 10
```

The first command shows process names, memory and threads. The second compares samples to show CPU and storage-I/O rates. The first rate sample is a baseline; `?` or JSON `null` means unknown. The duration bounds repeated sampling, with collection overhead possible. These commands do not change process limits.

By default, only your Linux user's visible processes are included. For other readable processes, explicitly add `--scope all-readable`. Permission gaps and collection caps can omit processes, so check coverage before interpreting an empty list. To investigate an unexplained rise, compare CPU, memory, read and write sorting over several samples. A busy unknown process remains observe-only; this tool cannot automatically throttle or stop it.

Use `--agents-only` to filter the text table to recognized candidates. Built-in names and [custom rules](PROCESSES.md#label-agent-candidates) are hints, not proof of an agent, model or session. `--json` returns the full bounded snapshot; text filters and sorting do not restrict JSON output.

## 4. Open the interactive dashboard

In a terminal you can leave running:

```sh
"$HOME/.local/bin/wsl-resource" dashboard --discovery process --interval 2
```

Open the **complete link printed by this server**, including its token. A plain address is insufficient in a new browser tab, and so is an address copied from an open dashboard page, because the page removes the token from the address bar. If the page says **Access required**, the sentence below it says whether the address came without a token or the dashboard refused it, and [what to do](DASHBOARD.md#connection-and-sampling). Keep the link private because the token also authorizes real test actions. Avoid putting it in command-line arguments, screenshots or shared logs. If the port is occupied, rerun with `--port 0` to select a free port.

1. In **Live**, look at [Overall WSL usage](DASHBOARD.md#overall-wsl-usage). CPU covers all logical CPUs. RAM used is total minus available. Swap used is total minus free. The charts use Linux host samples and fill in even with no controlled jobs or selected row.
2. In **Processes**, search by name or PID and sort by CPU, RSS or storage I/O. Changing the filter or page leaves overall history intact.
3. Select a process to inspect its history and coverage. Wait for two usable samples before interpreting rates. Compare its **CPU / core** reading with overall CPU, keeping the different denominators in mind.
4. Move the **Inspect** slider next to the overall charts to pause the overall, **Shared GPU** and workload charts at the same frame. Check **Query started** for the time of the GPU reading. GPU readings can include activity outside WSL and cannot identify which agent used the device.
5. Choose **Resume** to return all live charts to the latest sample. Sampling continues while paused. The browser retains up to 180 live samples in memory.
6. In **Simulation**, use the illustrative scenario playback to explore throttling, memory and task limits, timeouts and unavailable data. Playing these examples starts no workloads. The separate **Real limit tests** panel can launch jobs. Leave its Run buttons alone for a monitoring-only check.

Monitoring is read-only. Hide the overall charts or GPU details to collapse them. Expanding a panel draws its history at the current cursor. You can leave the page open in a background tab. A hidden tab does not count as somebody looking: ten seconds after the last visible page stops asking, the dashboard takes a sample at least every 40 seconds instead of one every two. When you return to the tab, the page gets a new sample at once. The charts show the hidden time as single dots, and the first CPU and storage rates are averages over up to 40 seconds. A paused sample stays pinned. See [hidden tabs](DASHBOARD.md#hidden-tabs-and-collapsed-charts). To keep every sample while the tab is hidden, start the dashboard with `--idle-interval off`.

Closing the browser stops neither the server nor its active test. Ctrl-C in the server terminal requests cancellation and cleanup checks for its own active test while shutting down. Other jobs and agents keep running.

### See agent sessions without Orca

The process-only dashboard above still lists your agents. Under **Workloads**, choose **Sessions**. Each row is one agent process, such as Claude Code or Codex, and every process it started. Its second line starts with [the state the agent reports](DASHBOARD.md#read-the-session-list), such as **● Busy 12 min**, if it reports one. Then it names the source: **Agent record** when the agent's own session record named the session, **Process tree only** when no session ID is available. After that it says whether the session is verified, and names the terminal, such as **verified · pts/3**. A new agent appears once it has run for 3 seconds. Grey notes need no action; only a failure is amber. For the same list in a terminal:

```sh
"$HOME/.local/bin/wsl-resource" sessions status
```

On a machine without Orca it prints `Orca is not installed.` and no warning. It observes the processes twice, one second apart, so that the rows show CPU rates. The rows are observation only. See [agent sessions without Orca](DASHBOARD.md#agent-sessions-without-orca).

### Compare Orca sessions with current process readings

To include available Orca trees, start the dashboard with the following command in place of the process-only command above.

```sh
"$HOME/.local/bin/wsl-resource" dashboard --interval 2 --session-interval 6
```

These are the defaults. The Orca target is the larger interval, six seconds in this example. The host, jobs and individual processes still target two seconds. These targets hold while somebody looks at the dashboard. With `--interval 10`, Orca also waits at least ten seconds. Actual observations can be farther apart.

Read [Orca status and age](DASHBOARD.md#orca-sampling-and-freshness) before comparing a session with a process. The same Orca reading may be visible across multiple process updates. Count it once. Allow two comparable Orca observations for CPU rates. The dashboard setting leaves `sessions monitor` in step 8 unchanged.

### Check a missing GPU or Orca reading

`doctor` waits up to five seconds for `nvidia-smi` and says so when that was not enough: `GPU (shared)   unknown (nvidia-smi timed out after 5 seconds)`. The dashboard can still show a GPU reading later. The other commands allow one second by default. The dashboard keeps one long-running `nvidia-smi` (**stream mode**) and allows at least five seconds per reading. If the stream fails it falls back to one background query at a time with five seconds each (**one-shot mode**) and retries the stream later. Publication and browser polling can add delay.

1. In **Live**, check [Shared GPU](DASHBOARD.md#gpu-history). **Waiting** means the first result has yet to arrive. Until the next reading the card can retain the last completed one. Its age counts from the start of that completed query, or in stream mode from the reading's arrival. A **cached** value adds no new chart point.
2. Read the source status, failure count and retry countdown. If paused, choose **Resume** for the current countdown. The GPU status stays visible with its details collapsed. A disabled Orca source in process-only mode is expected.
3. Wait for the [automatic retry](DASHBOARD.md#when-gpu-or-orca-readings-fail). Repeated failures increase the wait. Healthy sources continue on their own schedules. Reloading the page does not force a probe.
4. Report gaps as unavailable observations. An unsupported sensor stays `null` in the API and shows a dash on the dashboard. A measured zero is valid. Do not assume the GPU was idle, an agent stopped or a job finished. Missing observations cannot be recovered by refreshing the dashboard. Use the job's receipt for its outcome.

## Real limit tests for humans and AI operators

**Optional.** Skip this section for routine installation, observation or an illustration. An AI operator should start only the real cases the user authorized. A request to view the dashboard or play an example does not authorize a workload.

1. **Check readiness.** Read `doctor --json` from step 2. Use an idle controlled group with at least **512 MiB available RAM** in WSL. Only one dashboard can run tests at a time for this Linux user, even with different state settings. If the group is busy or cannot be verified, investigate or wait for the existing work to finish. Leave unrelated jobs alone.
2. **Choose the scope.** Open **Simulation → Real limit tests** and read the [fixed budgets](DASHBOARD.md#real-limit-tests). The group ceiling is 60% of one logical CPU, 256 MiB RAM, 24 tasks and zero swap. No RAM is reserved. The memory check deliberately triggers a job-local out-of-memory kill at a 64 MiB cap. The task check expects a refused fork at eight tasks. There is no GPU workload or whole-machine protection.
3. **Start once.** Choose a test and press **Run selected**, or press **Run all** for CPU, memory, tasks, timeout and the shared pair in that order. A full run uses up to six temporary jobs. The server checks prerequisites and reads back limits before allowing test work. A blocked preflight can follow an accepted request. No selected process or existing job becomes a test target.
4. **Observe or cancel.** Expand each case for expected and observed values. **Live** shows an active test indicator. Switching views, pausing a chart or closing a tab does not cancel work. **Stop test** requests cancellation of this test run only. Wait for the result. The shared case itself intentionally stops one job, checks that its sibling survives, then cancels that sibling. No manual stop is needed to exercise it.
5. **Check the outcome.** Record the selected cases, counts, elapsed time, any failed or missing checks and cleanup status. CPU seconds sum the jobs' last counters. Memory peak is the highest individual job peak. A failure, inconclusive result or uncertainty about cleanup stops the remaining plan. Report unrun cases separately. An expected kill or refusal can count as success only with the matching evidence.

**Lost response.** Use **Refresh status** on the original server. Check for an active or completed run before doing anything else. Do not assume the start failed or repeat it under a new ID. **Retry same request** can start real work if the first request never reached the server. Use it only on that same server and within the original authorization. The [test API](DASHBOARD_API.md#start-and-reconcile) tracks at most 128 accepted request IDs in server memory. Restart loses statuses and replay protection. If the server reaches that limit, resolve any outstanding work and record the final results before a planned restart.

**Cleanup.** Wait while cleanup is pending. Look for verified cleanup of started jobs, or no cleanup needed if no jobs started. A cancellation request, timeout or disconnected browser cannot establish that all test processes exited. Successful cleanup removes temporary test evidence. The panel provides no durable test history.

**If cleanup is unverified or a prior run blocks a new one**, leave the private `/run/user/UID/wsl-resource-limit-tests/RUN_ID` directory intact. Here `UID` is the numeric Linux user ID and `RUN_ID` identifies that test. An abnormal exit can also leave this evidence. Check the recorded identities against the user manager, services, remaining processes and cgroups, with administrator help if needed. Only after independently confirming that the owned work has exited and its service and cgroup are gone, archive the evidence privately outside the test directory. Never delete evidence to bypass a refusal, kill a PID by guesswork or restart and retry blindly.

## 5. Verify one small controlled job

Proceed only after `doctor` reports controlled jobs ready. This optional smoke command sleeps for one second under explicit small limits; it does not stress the laptop or test every failure mode.

```sh
"$HOME/.local/bin/wsl-resource" run --profile review --name first-check \
  --session-id first-check --assignment-id setup-check \
  --cpu-percent 25 --memory-mib 64 --swap-mib 0 --tasks 8 --wall-seconds 8 \
  --batch -- /usr/bin/sleep 1
"$HOME/.local/bin/wsl-resource" status --json
"$HOME/.local/bin/wsl-resource" sessions report declared:first-check
```

Expected: the command succeeds, prints a generated job ID on stderr, and appears with a successful receipt and verified budgets. CPU percent is relative to **one logical CPU**; memory includes cgroup-charged cache and tasks include threads. A short sampled CPU rate can exceed its nominal quota.

All controlled jobs of this Linux UID also share one aggregate budget, even when their record directories differ. This example leaves the default aggregate settings unchanged. If another job has a different active aggregate budget, launch is refused; inspect it instead of changing or stopping someone else's work. Limits are ceilings, not resource reservations. See [monitoring semantics](MONITOR.md).

## 6. Start your actual work under a budget

Choose limits suitable for the workload. The default `agent` profile allows 200% CPU, 2 GiB memory, zero swap, 256 tasks and 7,200 seconds. To start a new shell whose ordinary child commands share those limits:

```sh
"$HOME/.local/bin/wsl-resource" run --profile agent --name review-work \
  --session-id review-work --agent shell --assignment-id review-1 \
  -- /bin/bash --noprofile --norc
```

Run your usual Linux commands inside that shell; use `exit` when finished. To start an agent directly, replace the command after `--` with its installed Linux CLI and arguments. This starts a new process; it cannot adopt an already-running agent. All wrapper options go before `--`. Use `run --help` for overrides.

The wrapper defaults to cooperative GPU hiding. A workload needing GPU visibility can use `--gpu inherit` before `--`; neither setting enforces a GPU quota. Session `--model` and `--effort` fields are labels only and do not configure or verify the agent's actual model. A new nested `wsl-resource run` creates another job budget; ordinary children of the original command share its existing one.

## 7. Observe, stop and read the outcome

From a second terminal with the same user and state settings:

```sh
"$HOME/.local/bin/wsl-resource" status --json
"$HOME/.local/bin/wsl-resource" monitor --interval 2 --duration 10
"$HOME/.local/bin/wsl-resource" sessions report declared:review-work
```

These CLI commands read current records. The dashboard alone keeps [validated summaries of completed event logs](RECORDS.md#completed-job-history-in-the-dashboard). When observing several live jobs, the dashboard and CLI can [share manager and limit reads](MONITOR.md#observing-several-live-jobs) within one snapshot. Even for a single job, the observer checks the service and slice before and after reading counters. These observations leave log contents, retention, lifecycle events and result writing unchanged.

If a job is unverified, preserve its evidence and inspect the reason before acting. A systemd query client may still be exiting after a failed read. Wait for a fresh, verified observation. A missing reading alone cannot tell you whether the job stopped.

To stop a job you intend to terminate, replace `JOB_ID` below with its full generated ID from `status`. A PID, process label or session key is not a job ID.

```sh
"$HOME/.local/bin/wsl-resource" stop JOB_ID
"$HOME/.local/bin/wsl-resource" status --json
```

Wait for the original `run` launcher to finish, or confirm that `status --json` contains a consistent completed receipt for this exact job ID. A successful stop can precede report creation. Then read the report:

```sh
"$HOME/.local/bin/wsl-resource" report JOB_ID
```

If no receipt arrives, preserve the diagnostics and inspect the original launcher and manager. Do not repeat `stop` just to produce a report.

`stop` verifies ownership and the current service identity. Refusal or unverified cleanup is a problem to inspect, not permission to kill the recorded PID. A normal completed job needs no stop command. Its files include `manifest.json`, `events.jsonl`, `receipt.json` and `REPORT.md` in the selected private store.

Check the recorded outcome, systemd result, payload exit and cleanup evidence together. Typical wrapper exits are 124 for a job's own wall-time limit, 137 for recorded OOM and 143 for an accepted stop. Since 0.8.0 a stop that had to kill a job ignoring TERM is 143, not 124; `stop_enforcement` then reads `killed_after_grace`. Also since 0.8.0, a job that exits by itself before its wall-time limit and leaves processes behind that systemd has to kill returns its own exit code with a warning, not 124. An exit number alone does not establish the cause. Saved counters can precede exit and sampled peaks need not capture the lifetime peak. See [records and recovery](RECORDS.md).

## 8. Optional session recording

Skip this step if you do not need a saved history of agent sessions. Without Orca, these commands observe and record the agents found through their own session records and process trees. With the trusted local Orca IDE CLI available, they add Orca's sessions.

```sh
"$HOME/.local/bin/wsl-resource" sessions status
"$HOME/.local/bin/wsl-resource" sessions monitor --interval 2 --duration 10 --record
"$HOME/.local/bin/wsl-resource" sessions report
```

The default CLI candidate is `~/.orca/cli/bin/orca`. If necessary, pass its full trusted path with `--orca-cli` on status/monitor; avoid the unrelated `/usr/bin/orca` screen reader. `--session-sources orca` observes and records Orca's sessions only, as 0.8.0 did. Recording saves observations without controlling existing agents. Process discovery has no automatic persistent history. Controlled jobs save their records independently of this option. Do not sum overlapping process, session-tree and job measurements. See [sessions](SESSIONS.md).

## 9. Troubleshoot and finish

| Symptom | Next step |
| --- | --- |
| `wsl-resource` is not found | Use the full installed path shown above or the custom path printed by the installer. No PATH edit is required. |
| Controls unavailable | Read `doctor --json` and [WSL prerequisites](INSTALL_WSL.md#when-controlled-jobs-are-blocked). Monitoring may remain available. |
| Dashboard authentication fails | Reopen the full link from the currently running server; a restart creates a new token. |
| Real test API unavailable | Check the running server's version and link. Versions before 0.5.0 do not offer the real test API. |
| Real test blocked or cleanup uncertain | Review the [real test recovery steps](#real-limit-tests-for-humans-and-ai-operators). Retain evidence until cleanup is independently verified. |
| CPU rate or process is missing | Wait for two samples; inspect scope, identity and coverage. Unknown is not zero. |
| Orca rows appear older than the host | Check the Orca age, the metadata age and warnings. Cached frames reuse a reading, and Orca metadata is refreshed about every 30 seconds while the page is visible. A new agent waits about 10 seconds for confirmation. The step 4 process-only example disables Orca entirely. |
| NVIDIA readings unavailable | Read the feature diagnostics and the [GPU retry countdown](#check-a-missing-gpu-or-orca-reading). CPU, RAM and process monitoring can continue without GPU support. |
| Expected history is absent | Check the Linux user and state settings; do not delete, merge or move stores to resolve ambiguity. |
| Launch reports an active shared-budget conflict | Inspect current jobs and coordinate their completion or use their agreed settings; do not alter a running sibling's limits. |
| Stop or final status is unverified | Preserve diagnostics and records, inspect manager connectivity and identity; do not claim cleanup succeeded. |
| Installer says controlled jobs are still running | Wait for them to finish or stop them by job ID, then rerun it. Add `--ignore-running-jobs` only if those jobs may lose their result: they would end as `unknown` with exit 125. See [jobs during an upgrade](INSTALL_WSL.md#controlled-jobs-during-an-upgrade). |
| A job ended `unknown` with `systemd completion data unavailable` | Check whether its installation was replaced or removed while it ran. Its own exit code is not recorded. |

Resolve any real test cleanup and record the outcome before stopping the dashboard. Stop dashboards and monitors with Ctrl-C when done. Finish or deliberately stop your other controlled jobs separately: the uninstaller refuses while any are running. To remove 0.10.0 or an installation of 0.3.0 to 0.9.2, run `python3 install.py --uninstall` from the extracted `wsl-resource-0.10.0` directory, repeating any custom `--prefix`. For 0.2.0, use its own uninstaller. Removal preserves records. Coordinate WSL restart, boot configuration and system-wide changes separately. `wsl.exe --shutdown` stops all running distributions.

## Checklist for an AI operator

1. Confirm the intended WSL distribution, Linux user, installed path and existing state selection. Read this runbook and `doctor --json` before proposing controls.
2. Start with read-only, finite-duration observations. Report coverage and missing values; keep dashboard tokens, raw records and identifying diagnostics private.
3. Distinguish observation from enforcement. Only a newly wrapped, verified owned job is controlled. An agent-name match is not ownership. For authorized [real limit tests](#real-limit-tests-for-humans-and-ai-operators), start once and report cleanup independently of case results.
4. Before starting work, use the authorized command and suitable explicit limits. Do not launch a paid model, repeated stress test, installer or WSL restart merely to demonstrate monitoring.
5. Record generated job IDs and use exact IDs for reports or authorized stops. Session/model labels do not confer stop authority or configure the provider.
6. When a command fails, report the diagnostic and unknowns. Do not bypass preflight, silently raise budgets, select another record store, or substitute PID killing.
7. At completion, check receipts and cleanup; report measured usage with its scope and gaps. Leave unrelated work alone and avoid rerunning accepted checks without a new reason.

The 0.10.0 archive includes this runbook and the [validation guide](VALIDATION.md). The guide separates what was checked for 0.10.0 from the checks of 0.9.2, 0.9.1, 0.9.0 and 0.8.0, the read-only GPU and browser checks of 0.7.1 and the live limit tests run for 0.7.0.
