# Observing existing Orca agents on WSL

The Orca adapter maps local agents to process trees. For individual Linux processes without Orca, use [process discovery](PROCESSES.md). The two views can overlap. An exact-name label alone cannot establish Orca session identity.

From the extracted release directory, take a snapshot or compare successive samples. An installed copy can use the executable path printed by the installer.

```sh
bin/wsl-resource sessions status
bin/wsl-resource sessions monitor --interval 2 --duration 10 --json
```

The first sample establishes a baseline. Later rows can show CPU usage. A question mark or JSON `null` means unknown. The table shows the full session key and the first eight characters of the terminal handle after `term_`. Use the full JSON handle to distinguish similar prefixes. Match an agent or worker by its actual handle or Orca session ID. Names, titles and terminal order cannot establish the role.

Every discovered row is **observation only**. The adapter cannot adopt, stop or limit these processes. Use [session registration](SESSIONS.md) when starting a new bounded job. Existing agents and their ordinary local descendants can be sampled even if they share the same cgroup. Provider inference, billable tokens, Windows processes and work in external services are outside this view.

Only `sessions monitor --record` asks the CLI to append observations to the private store. The [session records module](../delta_resource/session_records.py) handles retention, reporting and gaps. The observer itself has no persistent state.

## How the mapping works

1. Resolve a trusted executable path in the order `--orca-cli PATH`, `ORCA_CLI_COMMAND`, `~/.orca/cli/bin/orca`. An explicit unusable path fails. Bare names, the screen reader at `/usr/bin/orca` and aliases of that file are refused. The adapter runs only `agent list --environment local --json` and `terminal list --environment local --json`. Each client has a two-second deadline, a 1 MiB stdout ceiling and a 250 ms cleanup wait. On error or interruption only the adapter's own metadata client can be killed. No provider requests or agent launches occur.
2. Match the local terminal agent's `paneKey` to one terminal's `tabId:leafId`. Check the host scope, execution host, worktree, connected/live verdict, agent family and uniqueness of session, pane and handle. Truncated, paginated, malformed or failed listings, omitted hosts and inconsistent runtime IDs prevent trusted attribution. A completed turn can leave a live CLI. A sleeping, disconnected or chat-only entry has no verified local tree.
3. Inspect at most 4,096 numeric procfs entries. Skip foreign directory owners before reading process data. Recognize up to 128 local `codex`, `claude`, `gemini` or `opencode` processes by their exact Linux task name. A generic interpreter or renamed command can remain unmapped. For matching, stream at most 128 KiB of environment bytes per candidate read. Keep only `ORCA_TERMINAL_HANDLE`, `ORCA_PANE_KEY`, `ORCA_WORKTREE_ID`, `ORCA_TERMINAL_INCARNATION_ID`, `ORCA_SESSION_ID` and `ORCA_EXECUTION_HOST_ID` in memory for comparison. The handle is required. Additional values must agree when present. Inaccessible candidates can prevent a unique match. Raw CLI responses, previews, titles, prompts, environment dumps and command lines never enter the snapshot. No `cmdline` or provider files are read.
4. Choose the single outer recognized root for the handle by process ancestry. Two unrelated roots with the same handle are ambiguous. For the root and each sampled descendant, check UID, PID, parent, PID namespace, start ticks and cgroup v2 membership. Recheck identity around each reading and the root after the tree walk. Reject a changed boot. Shared cgroups contribute no counters to this calculation. The check establishes a sampled local mapping in a cooperative environment. A same-user process can spoof names and environment values. The checks supply no control authority.
5. Collect at most 64 rows, 128 members per row and 1,024 returned members in total. A missing branch or a capped tree retains useful member details and withholds tree totals. Two mapped roots can be nested. Both rows mark overlap and include their observed descendants. Adding those rows, or adding a process tree to a job cgroup that contains it, can count work twice.

The census and procfs reads are sequential. A process can start and finish between samples, reparent, move cgroups or race a read. Even a verified, untruncated row covers only the observed tree. A monitor started inside an agent tree can contribute to that tree's measurements. Membership churn may make CPU unavailable on a busy agent.

## Snapshot contract

`delta_resource.session_monitor.probe_sessions(previous=None, *, orca_cli=None, proc_root="/proc")` returns one JSON-safe dictionary. Use the preceding snapshot as `previous` without modifying it. `render_status(snapshot)` returns the table. The production CLI always uses local procfs. The alternate root supports offline fixtures.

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
