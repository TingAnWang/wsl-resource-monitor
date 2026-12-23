# Agent sessions in WSL

The examples use `bin/wsl-resource` from the extracted release. For an installed copy, substitute the path printed by the installer. Process observations, Orca trees and controlled jobs can describe the same work from different perspectives.

| Question | Command | Scope |
|---|---|---|
| Which individual processes are busy? | `processes status` or `processes monitor` | [Linux process samples and optional agent labels](PROCESSES.md) without Orca |
| What are existing local agents using now? | `sessions status` or `sessions monitor` | Read-only snapshots of agent process trees: Orca sessions, Claude Code and Codex sessions, and other agent processes |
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

The commands also list agents without Orca; see [Observe agents without Orca](#observe-agents-without-orca). `sessions status` takes one snapshot. `sessions monitor` starts immediately, defaults to a two-second interval and repeats until interrupted or the requested duration elapses. Both timing options accept finite seconds from 0.1 through 31536000. Allow for the time spent collecting a sample. Ctrl-C ends monitoring with exit 130 and leaves agents alone. `--json` writes one JSON object per snapshot to stdout.

The [dashboard's Orca observations](DASHBOARD.md#orca-sampling-and-freshness) have a separate schedule. They default to a six-second target and never run faster than the dashboard's base interval. While [nobody looks at the dashboard](DASHBOARD.md#hidden-tabs-and-collapsed-charts) it takes a sample at least every 40 seconds and observes the Orca sessions in it. A cached reading may appear across several host frames. Use `dashboard --session-interval 10` to request ten seconds between checks. Repeated failed attempts [delay dashboard retries](DASHBOARD.md#when-gpu-or-orca-readings-fail) and leave gaps. This leaves `sessions monitor --interval`, its recording schedule and saved observations unchanged. The dashboard also reuses Orca metadata between refreshes. Session commands, including `--record`, query Orca afresh for every observation.

Read the mapping and coverage alongside each measurement.

- `orca:ID` uses an Orca session ID. `claude:ID` uses Claude Code's session ID and `codex:ID` a Codex thread ID, each checked against the exact process. `tree:AGENT:DIGEST` is an agent's process tree without a session identity, or with an ambiguous one; the digest identifies the process, not a session. A `terminal:HANDLE` fallback identifies a terminal, which may host different conversations over time. An `unmapped:` row has no reliable identity. A separate instance key distinguishes process lifetimes. A title or matching display name cannot prove a session.
- `verified` describes the local process mapping. Every discovered row remains `observe_only`. Ambiguous, remote, unavailable and stale mappings can have unknown measurements. Inspect `warnings`, `coverage` and row reasons in JSON. An empty result with an adapter warning cannot establish that all agents are idle.
- The first CPU sample establishes a baseline. A later sample can measure CPU seconds for a validated interval and display percentages relative to one logical CPU and the whole Linux machine. Missing or invalid intervals remain unknown. `?` in tables and `null` in JSON denote unknown values.
- Process and thread counts are separate. Sampled RSS sums can count shared pages more than once and differ from cgroup memory charges. Sampling can miss short-lived or reparented processes. Inclusive trees can overlap, so avoid adding rows into a machine total. GPU memory ownership remains unknown.

Only `sessions monitor --record` requests persistence of observations. With a local source the recording also keeps the local rows. It prints the log path once on stderr after the first successful append. A refused, full or failed write stops the command with exit 125 and a diagnostic. Preserve the original log if investigating a gap. For continuous operational use, consider the log's finite capacity and the cost of frequent polling.

## Observe agents without Orca

From 0.9.0 the session commands combine the session sources of the dashboard. The default is `--session-sources orca,claude,process-tree`; add `codex` for Codex sessions. `--session-labels`, `--claude-config-dir` and `--codex-home` work as on the [dashboard](DASHBOARD.md). [Local session sources](SESSION_OBSERVATIONS.md#local-session-sources) describes what each source reads. With `--session-sources orca` the commands are those of 0.8.0: Orca rows only, the same output, the same records and the same cost.

The local sources cost one process census per observation, shared by all of them; `sessions status` takes two, one second apart. Besides the census they add one `stat` per Claude Code root and observation, no child process and no Orca query. From 0.10.0 this includes Claude Code roots inside Orca. Two smaller costs come on top: the `sessions` folder is opened again at most every 30 seconds (every 5 seconds while it is missing or unsafe), and a new or changed record is read when it is seen and once more at the next observation. In `sessions monitor` with Orca on, Orca's own process census, which 0.8.0 runs whenever Orca reports a session, also runs while an agent process younger than 30 seconds exists, so that the monitor can hold it for Orca. On one 16-CPU WSL 2 machine, `sessions monitor --interval 2 --session-sources claude,process-tree` used 18 to 20 ms of CPU per observation with about 1,100 processes and 49 to 73 ms with 3,000 to 4,000; the Orca CLI's two list queries cost about 350 ms of CPU per observation there, with or without the local sources.

```sh
bin/wsl-resource sessions status
bin/wsl-resource sessions status --session-sources claude,process-tree
bin/wsl-resource sessions monitor --interval 2 --duration 30 --record
```

Each row names its source, its terminal and its root PID. The source is `orca`, `agent_file` (the agent's own session record or rollout file named the session) or `process_tree` (the process tree without a session identity). The terminal of a local row is `pts/N`, or `-` without a terminal; an Orca row shows the start of its Orca terminal handle, or `?` when Orca reports none. A root process that Orca reports keeps its Orca row and gets no local row. A local row's measurements cover the root and all its descendants. `--json` adds two fields to the 0.8.0 snapshot, `local_sessions` and `session_discovery`, and from 0.10.0 the key `agent_state` to every row.

From 0.10.0 the column `STATE` shows what the agent reports about itself and for how long, for example `busy 12m`:

| Cell | Meaning |
|---|---|
| `busy` | The agent is working. For Claude Code this includes the session's background agents. |
| `idle` | The agent has nothing to do. |
| `background` | The agent's turn has ended, and commands it started still run. |
| `waiting` | The agent waits for its user. |
| `other` | The agent reports a word that this version does not know. |
| `-` | No state: the session is not verified, the agent has no source for it, its record names none, or Orca calls the session inactive. |

The time is in whole seconds, minutes, hours or days, rounded down. It is missing when it is not known, as for every state from Orca. **The state is reported by the agent and not checked.** Do not take `busy` as proof of progress or `idle` as proof that an agent has finished its work.

For Claude Code the state comes from the session record, also for a session inside Orca while the source `claude` is on. There is one exception inside Orca: when Orca says `waiting` and the record has said `busy` since before Orca was asked, or says `busy` without a usable time, the column shows Orca's `waiting`, without a time. A record that turned `busy` after that shows `busy`, because the prompt has been answered. For other agents inside Orca the state is Orca's word. No state is known for Codex, Gemini CLI and opencode outside Orca. In live use of Claude Code 2.1.354, `busy` and `background` were seen. `idle` and `waiting` were not seen and are taken from descriptions of the format. With `--session-sources orca` there is no state: the table and the JSON are those of 0.8.0. [Reported agent state](DASHBOARD_API.md#reported-agent-state) describes the JSON key.

With a local source, Orca is optional. Without the Orca CLI the commands print one line, `Orca is not installed.`, and no warning. With `--orca-cli PATH` the CLI is required: a missing or failing CLI gives a warning, as in 0.8.0. A failure of a local source, such as an incomplete process census or an unreadable session record, gives a `Warning:` line. An expected gap gives a plain note or nothing: no agent, a missing agent directory, a new agent that is still settling. Neither changes the exit code.

`sessions status` observes the processes twice, one second apart, so that local rows show CPU rates. Its Orca rows still show their first sample as a baseline. A new agent process gets a row once it has run for 3 seconds; until then a note counts it as settling. `sessions status` holds back no row for Orca. `sessions monitor` shows rates from its second sample. It holds back a new agent process that Orca may still report for at most 30 seconds, so that a row does not change from local to Orca; a note counts these processes. Each command keeps its process census open while it runs and closes it on every exit, Ctrl-C included.

Exit codes are those of 0.8.0; only the option conflicts are new.

| Exit | `sessions status` and `sessions monitor` | `sessions report` |
|---|---|---|
| 0 | Snapshots printed. Warnings and notes do not change it. | Report printed. |
| 1 | Standard output closed early. | Standard output closed early. |
| 2 | Unknown option, or an invalid source or label name. | Unknown option. |
| 125 | Recording refused or failed, conflicting options (for example `--orca-cli` without the `orca` source, or `--session-labels name` without `claude`), or conflicting state directory settings. | Conflicting state directory settings, or a store that is unsafe or cannot be read. |
| 130 | Ctrl-C. | Ctrl-C. |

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
bin/wsl-resource sessions report claude:ID
```

Copy the exact key from the report in place of `orca:ID` or `claude:ID`. A key is a filter. Reporting reads saved evidence without running discovery. Use the same private Linux state directory in each terminal. New installations use `$XDG_STATE_HOME/wsl-resource` or `~/.local/state/wsl-resource`. Set `WSL_RESOURCE_STATE_DIR` to choose an explicit path. The [state selection guide](INSTALL_WSL.md#choose-a-record-directory) covers 0.2.0 history and the compatible `DELTA_RESOURCE_STATE_DIR` setting. The bounded observation log is separate from immutable job records. Controlled jobs still produce their own evidence without `--record`. Individual process samples are not saved in session history.

`declared:review-42` and `orca:review-42` stay separate even if the text or declared Orca references match. Each local key is a session of its own, and the report states its source. When Claude Code starts a new session in the same process, for example after `/clear`, the report shows two keys with the same root PID. A process-tree row that later gains a session ID continues under the new key. The report never links two keys. Read the job coverage and excluded attempts before using any subtotal. Cgroup CPU seconds, summed job wall time and elapsed time covered by the union of job intervals answer different questions. Individual job peaks cannot establish a simultaneous memory peak. Unassigned legacy jobs remain visible separately.

Recorded process usage covers measured intervals for the corresponding instances. Check for gaps, resets, changed mappings and overlap. A process can also belong to a controlled job, so never add these measurements to job counters. A missing agent does not imply successful completion. Neither history establishes complete conversation lifetime usage.

Windows processes, remote inference and external services remain outside local measurement. Provider token billing, hard GPU quotas, pressure-triggered intervention, automatic checkpointing and control of arbitrary existing sessions are unsupported. See [session observations](SESSION_OBSERVATIONS.md) and [session accounting](SESSION_RECORDS.md) for measurement boundaries.
