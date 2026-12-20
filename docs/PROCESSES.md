# Finding busy Linux processes with WSL Resource Monitor

Use `processes` to see what is running in the local Linux process view. It works without Orca, a systemd user manager or pre-registered jobs. Each row represents **one process**. CPU, RSS and thread counts cover that process individually. Linux storage counters can also include children the process has waited for. Discovery is read-only and gives no permission to adopt, limit, signal or stop anything.

## Start with two samples

```sh
wsl-resource processes status --sort memory --limit 15
wsl-resource processes monitor --interval 2 --duration 10 --sort cpu
wsl-resource processes monitor --interval 2 --duration 10 --sort write --agents-only
```

Use `status` for a single sample of names, resident memory and threads. Use `monitor` for CPU and storage rates. The first sample establishes a baseline. A question mark or JSON `null` means unknown. An exact zero rate in JSON means two comparable counters were equal. The text table rounds rates to one decimal place and uses `<0.1` for small positive rates below its display precision, in the column's units. Use JSON for the unrounded rate.

- The table sorts by `cpu`, `memory`, `read`, `write` or `pid`. Its default is 50 rows. Set `--limit` from 1 to 512. `--agents-only` shows rows with exactly one confirmed rule match.
- `--json` prints a full bounded snapshot each time. Table sorting, row limits and the agents filter apply only to text. Process discovery makes no persistent usage record. Be careful when sharing redirected output, which includes names and local IDs.
- The default `--scope user` requires your Linux UID on the process directory and in all four UID fields of its status. Explicit `--scope all-readable` also includes other visible processes with readable identity. Find the real UID in the JSON `uid` field or the dashboard inspector's **User ID**. The text table omits it. Permission restrictions can hide processes or individual fields in either scope.
- For the [dashboard](DASHBOARD.md), `wsl-resource dashboard --discovery process` skips Orca queries. Use `--process-scope all-readable` for broader visibility. The default `auto` mode can also include [Orca trees](SESSION_OBSERVATIONS.md). A process can already be part of an observed tree and a controlled job. Adding across these views can count work twice.

## Read the measurements

| JSON metric | Interpretation |
|---|---|
| `cpu_percent_one_core` | Change in process user plus system ticks divided by ticks per second and elapsed seconds, times 100. Multiple threads can exceed 100%. |
| `cpu_percent_machine` | One-core percentage divided by the unchanged Linux logical CPU count. This is a share of WSL CPU capacity as seen by the probe. |
| `rss_bytes` | Sampled resident pages times page size. Shared pages can appear in several processes. Use job accounting for cgroup charges and limits. |
| `threads_count` | Reported number of threads in this process. |
| `read_bytes_per_second`, `write_bytes_per_second` | Change in the respective Linux `/proc/PID/io` storage byte counter divided by elapsed seconds. These counters cannot establish physical disk utilization or throughput for the whole Windows host. |

The probe never sums descendant rows. Linux itself includes waited-for children in `/proc/PID/io` (see `man 5 proc_pid_io`). A parent's storage rate can jump when it waits for a child that did I/O earlier. Adding parent and child histories can count that work twice.

Rates use consecutive snapshots in the same scope with a positive monotonic interval. A changed identity, inaccessible counter or decrease leaves the affected rate unknown until two usable endpoints are available. A CPU clock tick change invalidates CPU rates. A changed CPU count affects only the machine percentage. Reads are sequential and share a snapshot clock, so short intervals and process churn can introduce sampling error. Short-lived processes can escape observation entirely. This view does not measure remote services, Windows applications, provider charges or per-process GPU use.

## Label agent candidates

Built-ins match `codex`, `claude`, `gemini` and `opencode` exactly by Linux task name (`comm`) **or** executable basename. A task name may be shortened or changed by the program. Labels are hints. They cannot verify the provider, model or session.

To try custom labels from the unpacked distribution directory, use the [example rules](../examples/agents.toml).

```sh
wsl-resource processes status --agent-rules examples/agents.toml --agents-only
wsl-resource dashboard --discovery process --agent-rules examples/agents.toml
```

For your own file, start with a small exact rule.

```toml
version = 1
include_builtin = true

[[agents]]
id = "local-assistant"
label = "Local assistant"
comm = ["my-assistant", "assistant-cli"]
exe = ["my-assistant"]
```

Here, either task name qualifies **and** the executable basename must be `my-assistant`. Comparisons are literal and case-sensitive. Wildcards and regular expressions have no special meaning. No rule runs a command. Set `include_builtin = false` to use custom rules alone.

**Optional argument matching.** An interpreter might appear only as `node`. A rule such as the following explicitly enables a limited read of command-line bytes. Add this block only if you want that behavior.

```toml
[[agents]]
id = "node-assistant"
label = "Node assistant"
exe = ["node", "nodejs"]
argv_basename = ["assistant-cli.js"]
```

The probe checks the other selectors first. It compares the final slash-separated component of each NUL-delimited argument, including the first, in memory. A data argument can also match, so pair this selector with `exe` or `comm`. An argument-only rule makes every eligible process a candidate. Missing, empty, oversized or unterminated data leaves this check unavailable.

In both scopes, the probe checks the process directory owner and all four reported UIDs against your Linux UID before opening `cmdline`. It rechecks them and the opened file's owner before each read and after reading. Missing evidence or a mismatch prevents further reads and discards the argument match. The final process identity check also drops rows with changed credentials.

These checks and the read are separate kernel operations. Credentials can change in between, so a read may already have occurred before a change is detected. A brief change can also escape detection. Omit `argv_basename` rules to avoid command-line reads entirely. Process discovery never reads environments or emits argument contents, prompts, working directories or executable paths. Avoid putting secrets in rule IDs or labels, which are visible in the results.

`recognition.status` is `matched` for one confirmed match, `ambiguous` for multiple matches, `unavailable` when evidence is missing and no match was confirmed, or `none` when no rule matched. Only a single confirmed match supplies an `agent_label` and source (`builtin` or `custom`). Missing evidence can leave additional rules unevaluated. Check coverage. Up to eight matching rule IDs are shown. More matches set `rule_id_limit`.

### Configuration checks

- Load rules once at startup from a regular UTF-8 TOML file of at most 64 KiB. Use a path without symlinks. The file must belong to you or root, with no group or other write access. An invalid file stops startup.
- Specify integer `version = 1`. The optional boolean `include_builtin` defaults to true. Up to 32 custom `[[agents]]` entries are accepted. Unknown keys are rejected.
- Each rule needs a unique `id`, a `label` and one or more selectors from `comm`, `exe` and `argv_basename`. IDs use 1–48 ASCII letters, digits, underscores, dots or hyphens and start with a letter, digit or underscore. The four IDs `builtin.codex`, `builtin.claude`, `builtin.gemini` and `builtin.opencode` are reserved.
- Use printable, nonblank labels up to 64 UTF-8 bytes. Each selector takes an array of 1–16 printable, nonblank values up to 128 UTF-8 bytes each. Labels and selector values exclude slashes and backslashes.

## Snapshot identity and coverage

The JSON schema is `resource-monitor/process-observation-v1`. It carries `timestamp_utc`, `monotonic_ns`, `boot_id`, `scope`, `logical_cpus`, `clock_ticks_per_second`, `coverage` and `processes`. Each row has `control_mode = observe_only`, IDs, task name, optional executable basename, state, recognition, raw counters, metrics and coverage.

Use `process_key` to compare rows over time. This 64-character lowercase hexadecimal digest includes boot ID, real UID, PID, start ticks, PID namespace when readable, and process directory device and inode. A PID can be reused. Changes in available namespace evidence or the directory identity can also start a new baseline. The probe rechecks process identity around reads and drops a changed row. It withholds the census if the boot ID is missing or changes.

- The probe takes the first 4,096 numeric PID names within the first 8,192 directory entries, then visits those PIDs in ascending order. The candidate limit applies before filtering by UID. It retains up to 512 rows, prioritizing matched candidates, then ambiguous candidates, then other processes. Within each group it prefers lower PIDs. Sorting can only rank retained rows, so a capped sample may omit a busy process.
- `total_seen` counts opened PID directories passing the scope's owner filter. `sampled` counts valid rows before the return limit. `returned` counts rows in the snapshot. Hidden entries and unopenable directories do not contribute to these counts.
- `truncated` signals a directory, PID or row limit. A cap, churn during sampling or an unreadable required identity prevents `census_complete`. Completeness applies only to the visible scope. A missing optional field can make `partial` true even with a complete census. The `baseline` reason alone is expected. See `coverage.reasons` on the snapshot and individual rows for specific gaps.
- The limits for `stat`, `io` and opted-in `cmdline` are 8 KiB each, for `status` 16 KiB and for boot identity 64 bytes. One extra byte detects overflow. Argument matching needs a complete result within eight read calls per candidate, including the end-of-file check. Unusable task names display as `?`. Output accepts only printable task names up to 64 bytes and executable basenames up to 255 bytes, excluding slashes and backslashes.

Python callers can import `delta_resource.process_monitor`, call `load_rules(path=None)` once, and pass the result to `probe_processes(previous=None, *, rules=None, scope="user", proc_root="/proc")`. Supply the unmodified immediately preceding snapshot for interval rates. The optional root supports offline fixtures. The CLI always reads local procfs.
