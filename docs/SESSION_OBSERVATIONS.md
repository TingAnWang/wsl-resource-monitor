# Observing existing agents on WSL

The Orca adapter maps local agents to process trees. From 0.9.0 the [local session sources](#local-session-sources) also find agents without Orca. For individual Linux processes, use [process discovery](PROCESSES.md). The views can overlap. An exact-name label alone cannot establish Orca session identity.

From the extracted release directory, take a snapshot or compare successive samples. An installed copy can use the executable path printed by the installer.

```sh
bin/wsl-resource sessions status
bin/wsl-resource sessions monitor --interval 2 --duration 10 --json
```

The first sample establishes a baseline. Later rows can show CPU usage. A question mark or JSON `null` means unknown. The table shows the full session key and the first eight characters of the terminal handle after `term_`. Use the full JSON handle to distinguish similar prefixes. Match an agent or worker by its actual handle or Orca session ID. Names, titles and terminal order cannot establish the role.

Every discovered row is **observation only**. The adapter cannot adopt, stop or limit these processes. Use [session registration](SESSIONS.md) when starting a new bounded job. Existing agents and their ordinary local descendants can be sampled even if they share the same cgroup. Provider inference, billable tokens, Windows processes and work in external services are outside this view.

Only `sessions monitor --record` asks the CLI to append observations to the private store. The [session records module](../wsl_resource/session_records.py) handles retention, reporting and gaps. The observer itself has no persistent state.

## How the mapping works

1. Resolve a trusted executable path in the order `--orca-cli PATH`, `ORCA_CLI_COMMAND`, `~/.orca/cli/bin/orca`. An explicit unusable path fails. Bare names, the screen reader at `/usr/bin/orca` and aliases of that file are refused. The adapter runs only `agent list --environment local --json` and `terminal list --environment local --json`. Each client has a two-second deadline, a 1 MiB stdout ceiling and a 250 ms cleanup wait. On error or interruption only the adapter's own metadata client can be killed. No provider requests or agent launches occur.
2. Match the local terminal agent's `paneKey` to one terminal's `tabId:leafId`. Check the host scope, execution host, worktree, connected/live verdict, agent family and uniqueness of session, pane and handle. Truncated, paginated, malformed or failed listings, omitted hosts and inconsistent runtime IDs prevent trusted attribution. A completed turn can leave a live CLI. A sleeping, disconnected or chat-only entry has no verified local tree.
3. Inspect at most 4,096 numeric procfs entries. Skip foreign directory owners before reading process data. Recognize up to 128 local `codex`, `claude`, `gemini` or `opencode` processes by their exact Linux task name. A generic interpreter or renamed command can remain unmapped. For matching, stream at most 128 KiB of environment bytes per candidate read. Keep only `ORCA_TERMINAL_HANDLE`, `ORCA_PANE_KEY`, `ORCA_WORKTREE_ID`, `ORCA_TERMINAL_INCARNATION_ID`, `ORCA_SESSION_ID` and `ORCA_EXECUTION_HOST_ID` in memory for comparison. The handle is required. Additional values must agree when present. Inaccessible candidates can prevent a unique match. Raw CLI responses, previews, titles, prompts, environment dumps and command lines never enter the snapshot. No `cmdline` or provider files are read.
4. Choose the single outer recognized root for the handle by process ancestry. Two unrelated roots with the same handle are ambiguous. For the root and each sampled descendant, check UID, PID, parent, PID namespace, start ticks and cgroup v2 membership. Recheck identity around each reading and the root after the tree walk. Reject a changed boot. Shared cgroups contribute no counters to this calculation. The check establishes a sampled local mapping in a cooperative environment. A same-user process can spoof names and environment values. The checks supply no control authority.
5. Collect at most 64 rows, 128 members per row and 1,024 returned members in total. A missing branch or a capped tree retains useful member details and withholds tree totals. Two mapped roots can be nested. Both rows mark overlap and include their observed descendants. Adding those rows, or adding a process tree to a job cgroup that contains it, can count work twice.

The census and procfs reads are sequential. A process can start and finish between samples, reparent, move cgroups or race a read. Even a verified, untruncated row covers only the observed tree. A monitor started inside an agent tree can contribute to that tree's measurements. Membership churn may make CPU unavailable on a busy agent.

## Snapshot contract

`wsl_resource.session_monitor.probe_sessions(previous=None, *, orca_cli=None, proc_root="/proc")` returns one JSON-safe dictionary. Use the preceding snapshot as `previous` without modifying it. `render_status(snapshot)` returns the table. The production CLI always uses local procfs. The alternate root supports offline fixtures.

With a local session source, the session commands use `SessionObserver(sources=None, labels=(), *, orca_cli=None, claude_config_dir=None, codex_home=None, repeating=False)` instead; `observe()` returns the same envelope with two more fields and `render_sessions(snapshot)` the merged table. When Orca is off or not installed, the envelope has no rows and no warnings. `local_sessions` lists the local rows: `session_key`, `instance_key`, `agent`, `source`, `evidence`, `mapping_status`, `control_mode`, `root` (`pid`, `start_ticks`), `terminal`, `age_seconds`, `nested_agents`, `sessions_count`, `reasons`, `measured`, `metrics` (`cpu_percent_one_core`, `cpu_percent_machine`, `rss_bytes_sampled_sum`, `threads_count`, `process_count`, and the census interval `interval_start_monotonic_ns`, `interval_end_monotonic_ns`, `interval_seconds`), `missing`, and `labels` only with `--session-labels`. From 0.10.0 every row of `sessions` and `local_sessions` also has `agent_state`, an object or null as in [dashboard rows](DASHBOARD_API.md#reported-agent-state); the rows of `probe_sessions` do not have it. `session_discovery` gives the status, the state and row count of each source, root counts, reason codes, and the notes and failure sentences that the table prints.

The envelope carries `schema="delta-resource/session-observation-v1"`, UTC `timestamp_utc`, integer `monotonic_ns`, `boot_id` or null, `sessions`, `coverage` and a list of bounded diagnostic `warnings`. Top-level coverage contains booleans `partial`, `truncated`, `metadata_complete`, `census_complete`, `overlap` and values `logical_cpus`, `clock_ticks_per_second`. No eligible local row means no process census. A first CPU baseline and expected absence of GPU attribution alone do not set `partial`.

| Row field | Meaning |
|---|---|
| `session_key` | `orca:ID` for an Orca session. Otherwise `terminal:HANDLE` covers a terminal that might be reused. An `unmapped:INDEX` placeholder has meaning only within this snapshot. |
| `agent`, `orca_session_id`, `terminal_handle`, `terminal_incarnation_id`, `execution_host_id` | Allowlisted identity fields. IDs use 1–128 ASCII letters, digits, underscore, dot or hyphen with an alphanumeric or underscore first. Missing IDs are null. |
| `instance_key` | Null without a verified root. Otherwise a lowercase 64-hex SHA-256 over boot, root identity, session key, agent, terminal handle, terminal incarnation when known, and pane. A new process or changed binding starts a new baseline. |
| `mapping_status`, `mapping_source`, `control_mode` | Status is `verified`, `ambiguous`, `unavailable`, `remote`, `unmapped` or `stale`. Source is `orca_pane_and_procfs`, `orca_terminal_and_procfs` or `orca_metadata`. Mode is always `observe_only`. |
| `root` | Null or a dictionary with `pid`, `start_ticks`, `uid`, integer `pid_namespace` inode and `cgroup_id`. The last is a lowercase 64-hex digest of the unified membership line without its trailing newline. It hides the path and does not establish exclusive ownership. |
| `members` | Each has `pid`, `start_ticks`, `cgroup_id`, `cpu_ticks`, `rss_bytes`, `threads_count`. Counters may be null. The root is included. |
| `coverage` | Booleans `partial`, `truncated`, `inclusive`, `overlap`, `cpu_reset`, `membership_changed` and list `reasons`. The recorder keeps fixed reason codes. |

### Metrics and interval validity

The snapshot clock is taken immediately before sampling the eligible trees. The row's `metrics.interval_end_monotonic_ns` equals that clock. `interval_start_monotonic_ns` and `interval_seconds` describe a matching previous instance and positive interval where available. An interval can exist without a valid CPU delta.

Each process contributes its own user plus system ticks from `/proc/PID/stat`. This excludes cumulative child fields. Both endpoints must have the same boot, verified instance, tick frequency and member identities (PID, start ticks and cgroup digest). Capped, missing or changing members, unavailable CPU counters, counter decreases or invalid clocks leave CPU unknown. The next intact pair can recover.

| Metric | Interpretation |
|---|---|
| `cpu_delta_seconds` | Sum of member tick differences divided by clock ticks per second. This is work observed during one interval. |
| `cpu_percent_one_core` | 100 times CPU seconds divided by interval seconds. Concurrent threads can exceed 100%. |
| `cpu_percent_machine` | One-core percentage divided by the unchanged WSL logical CPU count. Unknown when the denominator is uncertain. |
| `rss_bytes_sampled_sum` | Sum of sampled resident pages times page size. Shared pages may be counted more than once. This differs from cgroup memory charge and kernel peak. |
| `process_count`, `threads_count` | Number of processes and sum of per-process thread counts. |
| `gpu_memory_bytes` | Always null. Driver PID equality or an empty WSL process list cannot establish GPU ownership. This adapter never runs a GPU command. |

### Coverage reasons

| Area | Fixed codes |
|---|---|
| Orca metadata | `metadata_incomplete`, `unsupported_agent`, `nonlocal_host`, `terminal_inactive`, `pane_unmatched`, `identity_conflict` |
| Local process identity | `census_incomplete`, `no_local_root`, `multiple_roots`, `unreadable_identity`, `boot_unavailable`, `root_changed`, `pid_namespace_mismatch` |
| Tree and counters | `member_changed`, `member_limit`, `missing_counters`, `nested_overlap`, `gpu_unattributed` |
| CPU comparison | `cpu_baseline`, `instance_changed`, `invalid_interval`, `cpu_reset`, `membership_changed`, `partial_baseline`, `cpu_count_unavailable` |

Dashboard frames can also show `metadata_stale`: the dashboard's cached Orca metadata was fetched less than 10 seconds after the agent process became an agent root (it started, or a shell `exec`ed it), so Orca may not have registered its session yet. The row waits for a refresh when the 10 seconds end. Session commands and recordings always use fresh metadata and never produce it.

`member_changed` signals an unavailable branch during a single observation. `membership_changed` signals different member identities across endpoints. An empty result accompanied by a warning cannot establish that agents were idle.

## Local session sources

From 0.9.0 the dashboard, `sessions status` and `sessions monitor` also show agents without Orca (`--session-sources`, default `orca,claude,process-tree`). Each local row is one agent root process and its descendants, taken from the process census; no second scan of `/proc` is made. The session commands take their own census: `sessions status` observes twice, one second apart, so that its local rows have CPU rates. The [session guide](SESSIONS.md#observe-agents-without-orca) describes the commands. A root that the Orca path reports keeps its Orca row and gets no local row. Otherwise the row's session identity comes from the agent's own evidence, or the row shows the process tree alone. [Local session rows](DASHBOARD_API.md#local-session-rows) describes the fields, the order of the sources and the delays.

### What "verified" means for a local row

A local row is `verified` when the agent's own evidence names one session and that evidence was checked against the exact process instance: the same PID, the same start time (start ticks) and the same PID namespace as the root process, read while the root has run for at least 3 seconds. The row always names its `source` (`agent_file`) and `evidence` (`claude_session_file` or `codex_rollout_descriptor`).

An agent record is the agent's own statement. It is in the same trust class as the Orca mapping: the checks hold against accidents (a reused PID, a stale file left by a crashed process, a record from another PID namespace or another machine), not against a process of the same user that wants to mislead. A process of your user can write a record or open a file that names any session. When a check fails, the row has less identity, never another identity: it shows the process tree with a fixed reason code (`agent_file_stale`, `pid_namespace_mismatch`, `agent_file_unreadable`, `agent_file_unsupported`, `agent_file_settling`). Two roots that claim one session are both `ambiguous` with `identity_conflict`; a process that serves several sessions is `ambiguous` with `multiple_sessions` and a count.

Measurements are shown for every local row whose tree is intact, whatever its mapping status: the tree and its counters are kernel facts; the mapping status describes only the session identity.

### The state an agent reports

From 0.10.0 a verified row carries `agent_state`: what the agent reports about itself. **It is the agent's own word and is not checked.** It changes no identity, mapping status, reason or measurement, and it is not saved with `--record`.

- Claude Code: `status` and `statusUpdatedAt` of the session record that verified the row. The words `busy`, `idle` and `waiting` keep their name, `shell` becomes `background` (the turn has ended, commands it started still run), and any other text becomes `other`. `busy` includes the session's background agents. A time that is missing, malformed or in the future gives a state without an age.
- An agent inside Orca: `state` of Orca's agent list, `working` as `busy`, `done` as `idle`, `waiting` as `waiting`, any other text as `other`, without an age. When the root is a `claude` process and the source `claude` is on, the state of its own record comes first, except that Orca's `waiting` is shown over a `busy` that began before the list was fetched or has no usable time. That record is matched to the process by PID, start time and PID namespace like every other. It is not used to name the session, and it cannot conflict with another row.
- Codex, Gemini CLI, opencode and agents of custom rules outside Orca: no state is known.

A row that is not verified has no state, and neither has a session that Orca calls inactive. In live use of Claude Code 2.1.354, `busy`, `shell` and, during a question dialog, `waiting` were seen; `idle` was not seen and is taken from descriptions of the format. [Reported agent state](DASHBOARD_API.md#reported-agent-state) has the table of values and every case of null.

### What the local sources read

The product code reads only these:

- The census's own reads of `/proc` (see [process discovery](PROCESSES.md)); the local tiers add no read of their own for the tree.
- Claude Code (source `claude`, on by default): `<claude config dir>/sessions/<PID>.json`, for a PID that is a live, recognised Claude root that has run for at least 3 seconds, opened by that name and never by listing the directory. The configuration directory and its `sessions` directory must belong to your user and must not be writable by group or others; the record must be a regular file of your user, at most 16 KiB. The record is parsed in memory and its PID, start time and PID domain are compared with the process; only the validated session ID, the [reported state](#the-state-an-agent-reports) and (with `--session-labels name`) the sanitised session name are kept. From 0.10.0 the record of a Claude root behind a verified Orca row is read too, for its state alone. Everything else in it, including its working directory, is dropped at once. The directory comes from `--claude-config-dir`, else `CLAUDE_CONFIG_DIR`, else `~/.claude`.
- Codex (source `codex`, off by default): the entries of `/proc/<PID>/fd` and their `fdinfo` flags for a Codex root pinned by its `/proc/<PID>` directory, to find rollout files under `<codex home>/sessions/` that the process holds open for append. The thread ID is taken from the file name in the link; no file under the Codex home is opened. Resolving the configured path costs `lstat` and `readlink` of its components, at most every 30 seconds. The home comes from `--codex-home`, else `CODEX_HOME`, else `~/.codex`.
- With `--session-labels directory` only: the `cwd` link of a root process, read relative to its pinned `/proc/<PID>` directory, after checking that the directory belongs to your user and that its start time matches before and after the read. Only the last path component is kept, sanitised (printable, at most 64 bytes, no slash or backslash, otherwise dropped), cached per process instance and read again at most every 30 seconds. With labels off, no working directory is read.

The local sources never read: prompts, conversations or transcripts; any other file under the agents' directories (no listing of `sessions/`, no history, settings or credentials, no file named like a key or token); process environments or command lines (beyond what the census and your own agent rules already read); anything of another user's process. They run no child process and no thread.

### What reaches a frame

Without labels a local row carries enums, PIDs, `pts/N`, ages, counts and opaque IDs: the session ID from the record or the thread ID from the file name, and digests. The reported state is one of five fixed words, never the agent's text. Its generated name is the agent and either the first 12 characters of the session ID or the PID. With `--session-labels`, the `labels` object of a row carries the directory component and the session name; labels appear nowhere else, never in names, reason codes, events, warnings, logs or exception text. No path, prompt, title, token or environment value is put in a frame.
