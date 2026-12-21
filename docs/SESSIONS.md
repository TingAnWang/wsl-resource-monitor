# Agent sessions in WSL

The examples use `bin/wsl-resource` from the extracted release. For an installed copy, substitute the path printed by the installer. Process observations, Orca trees and controlled jobs can describe the same work from different perspectives.

| Question | Command | Scope |
|---|---|---|
| Which individual processes are busy? | `processes status` or `processes monitor` | [Linux process samples and optional agent labels](PROCESSES.md) without Orca |
| What are existing local Orca agents using now? | `sessions status` or `sessions monitor` | Read-only snapshots of mapped Linux processes and observed descendants |
| How do I put a new command under a budget? | `run --name … --session-id … -- COMMAND` | A new verified job cgroup per launch |
| What happened on each attempt? | `status`, `monitor` or `report JOB_ID` | Per-job measurements, limits and evidence |
| What usage was recorded for a session? | `sessions report [SESSION_KEY]` | Two separate histories for declared jobs and recorded observations |

## Observe an existing Orca agent

```sh
bin/wsl-resource sessions status
bin/wsl-resource sessions monitor --interval 2 --duration 10
bin/wsl-resource sessions monitor --interval 5 --duration 30 --record --json
```

Use the Orca IDE executable from `--orca-cli PATH`, `ORCA_CLI_COMMAND` or the installed `~/.orca/cli/bin/orca`, in that order. The adapter queries local agent and terminal metadata and checks process identity in Linux. It does not launch agents, read provider conversations or change resource controls. The screen reader at `/usr/bin/orca` is excluded. Use a trusted executable path.

`sessions status` takes one snapshot. `sessions monitor` starts immediately, defaults to a two-second interval and repeats until interrupted or the requested duration elapses. Both timing options accept finite seconds from 0.1 through 31536000. Allow for the time spent collecting a sample. Ctrl-C ends monitoring with exit 130 and leaves agents alone. `--json` writes one JSON object per snapshot to stdout.

The [dashboard's Orca observations](DASHBOARD.md#orca-sampling-and-freshness) have a separate schedule. They default to a six-second target and never run faster than the dashboard's base interval. A cached reading may appear across several host frames. Use `dashboard --session-interval 10` to request ten seconds between checks. Repeated failed attempts [delay dashboard retries](DASHBOARD.md#when-gpu-or-orca-readings-fail) and leave gaps. This leaves `sessions monitor --interval`, its recording schedule and saved observations unchanged. The dashboard also reuses Orca metadata between refreshes. Session commands, including `--record`, query Orca afresh for every observation.

Read the mapping and coverage alongside each measurement.

- `orca:ID` uses an Orca session ID. A `terminal:HANDLE` fallback identifies a terminal, which may host different conversations over time. An `unmapped:` row has no reliable identity. A separate instance key distinguishes process lifetimes. A title or matching display name cannot prove a session.
- `verified` describes the local process mapping. Every discovered row remains `observe_only`. Ambiguous, remote, unavailable and stale mappings can have unknown measurements. Inspect `warnings`, `coverage` and row reasons in JSON. An empty result with an adapter warning cannot establish that all agents are idle.
- The first CPU sample establishes a baseline. A later sample can measure CPU seconds for a validated interval and display percentages relative to one logical CPU and the whole Linux machine. Missing or invalid intervals remain unknown. `?` in tables and `null` in JSON denote unknown values.
- Process and thread counts are separate. Sampled RSS sums can count shared pages more than once and differ from cgroup memory charges. Sampling can miss short-lived or reparented processes. Inclusive trees can overlap, so avoid adding rows into a machine total. GPU memory ownership remains unknown.

Only `sessions monitor --record` requests persistence of observations. It prints the log path once on stderr after the first successful append. A refused, full or failed write stops the command with exit 125 and a diagnostic. Preserve the original log if investigating a gap. For continuous operational use, consider the log's finite capacity and the cost of frequent polling.

## Declare a session on a new job

Choose a stable local ID and keep all wrapper options before `--`. These two example launches share a declaration. Each creates a separate controlled job. The first opens a new Linux shell and the second runs after that shell exits.

```sh
bin/wsl-resource run --name inspect --session-id review-42 --agent shell \
    --assignment-id issue-42 --profile review -- /bin/bash --noprofile --norc
bin/wsl-resource run --name check --session-id review-42 --agent shell \
    --assignment-id issue-42 --profile review -- /bin/bash -c 'printf "check complete\n"'
bin/wsl-resource status
bin/wsl-resource sessions report declared:review-42 --json
```

To launch a controlled agent, put its usual Linux command and arguments after `--`. For example, the following command **starts a new Codex process** if the Linux CLI is installed and configured.

```sh
bin/wsl-resource run --profile agent --name review-agent \
    --session-id review-agent-42 --agent codex --assignment-id issue-42 -- codex
```

The launcher verifies the job and shared cgroup limits before releasing the command. It cannot adopt an existing process into a job. A session declaration creates no additional cumulative cap. Session options describe the launch and do not configure the agent itself.

| Option | Meaning in the immutable manifest |
|---|---|
| `--session-id` | Local grouping ID required for any session metadata |
| `--agent` | Agent name or role |
| `--provider-session-id` | User-supplied provider conversation reference |
| `--model`, `--effort` | User-supplied model and reasoning effort |
| `--assignment-id` | Reference for the assignment |
| `--parent-session-id` | Related local session, distinct from the current one |
| `--orca-session-id`, `--terminal-handle` | Explicit user-supplied Orca references |

Supply each flag at most once. Each value must be a printable string of 1–128 characters without outer whitespace. Local and parent session IDs must match `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`. Other identifiers and handles reject path separators and the values `.` and `..`. Keep secrets, credentials and prompts out of all metadata.

The optional `manifest.json` field `session` contains `schema="delta-resource/session-v1"`, `identity_source="user_declared"` and the supplied fields with underscores in place of hyphens. The launcher leaves the field out when there are no declarations. It never infers session identity from the caller's Orca environment. These labels cannot verify the provider, conversation, runtime model or reasoning effort. `--parent` still records a separate job or assignment reference. Neither kind of parent label establishes cgroup containment.

`status` and `monitor` show declarations by job ID alongside the usual per-attempt counters. Use `status --json` for the full declaration and `report JOB_ID` for the completed job report. **Only `stop JOB_ID` can request termination of a verified owned service.** A session key, model label, terminal handle or discovered PID gives no stop authority.

## Read recorded history

```sh
bin/wsl-resource sessions report
bin/wsl-resource sessions report declared:review-42
bin/wsl-resource sessions report orca:ID --json
```

Copy the exact key from the report in place of `orca:ID`. A key is a filter. Reporting reads saved evidence without running discovery. Use the same private Linux state directory in each terminal. New installations use `$XDG_STATE_HOME/wsl-resource` or `~/.local/state/wsl-resource`. Set `WSL_RESOURCE_STATE_DIR` to choose an explicit path. The [state selection guide](INSTALL_WSL.md#choose-a-record-directory) covers 0.2.0 history and the compatible `DELTA_RESOURCE_STATE_DIR` setting. The bounded observation log is separate from immutable job records. Controlled jobs still produce their own evidence without `--record`. Individual process samples are not saved in session history.

`declared:review-42` and `orca:review-42` stay separate even if the text or declared Orca references match. Read the job coverage and excluded attempts before using any subtotal. Cgroup CPU seconds, summed job wall time and elapsed time covered by the union of job intervals answer different questions. Individual job peaks cannot establish a simultaneous memory peak. Unassigned legacy jobs remain visible separately.

Recorded process usage covers measured intervals for the corresponding instances. Check for gaps, resets, changed mappings and overlap. A process can also belong to a controlled job, so never add these measurements to job counters. A missing agent does not imply successful completion. Neither history establishes complete conversation lifetime usage.

Windows processes, remote inference and external services remain outside local measurement. Provider token billing, hard GPU quotas, pressure-triggered intervention, automatic checkpointing and control of arbitrary existing sessions are unsupported. See [Orca tree observations](SESSION_OBSERVATIONS.md) and [session accounting](SESSION_RECORDS.md) for measurement boundaries.
