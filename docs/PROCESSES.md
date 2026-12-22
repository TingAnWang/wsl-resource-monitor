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
- For the [dashboard](DASHBOARD.md), `wsl-resource dashboard --discovery process` skips Orca queries; its session list still shows the agents found without Orca. Use `--process-scope all-readable` for broader visibility. The default `auto` mode can also include [Orca trees](SESSION_OBSERVATIONS.md). A process can already be part of an observed tree and a controlled job. Adding across these views can count work twice.

## Read the measurements

| JSON metric | Interpretation |
|---|---|
| `cpu_percent_one_core` | Change in process user plus system ticks divided by ticks per second and elapsed seconds, times 100. Multiple threads can exceed 100%. |
| `cpu_percent_machine` | One-core percentage divided by the unchanged Linux logical CPU count. This is a share of WSL CPU capacity as seen by the probe. |
| `rss_bytes` | Sampled resident pages times page size. Shared pages can appear in several processes. Use job accounting for cgroup charges and limits. |
| `threads_count` | Reported number of threads in this process. |
| `read_bytes_per_second`, `write_bytes_per_second` | Change in the respective Linux `/proc/PID/io` storage byte counter divided by elapsed seconds. These counters cannot establish physical disk utilization or throughput for the whole Windows host. |

The probe never sums descendant rows. Linux itself includes waited-for children in `/proc/PID/io` (see `man 5 proc_pid_io`). A parent's storage rate can jump when it waits for a child that did I/O earlier. Adding parent and child histories can count that work twice.

A rate needs two comparable readings of the same process instance with a positive monotonic interval. `processes monitor` and the dashboard keep one baseline per process: each rate covers the interval between that process's own previous and current reading, each timed when its `stat` was read. Python callers of `probe_processes` pass the preceding snapshot instead, and those rates share the snapshot clock. A changed identity, inaccessible counter or decrease leaves the affected rate unknown until two usable endpoints are available. A CPU clock tick change invalidates CPU rates. A changed CPU count affects only the machine percentage. Short intervals and process churn can introduce sampling error. Short-lived processes can escape observation entirely. This view does not measure remote services, Windows applications, provider charges or per-process GPU use.

## Label agent candidates

Built-ins match `codex`, `claude`, `gemini`, `opencode` and `agy` (Antigravity CLI) exactly by Linux task name (`comm`) **or** executable basename. A task name may be shortened or changed by the program. Labels are hints. They cannot verify the provider, model or session.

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
- Each rule needs a unique `id`, a `label` and one or more selectors from `comm`, `exe` and `argv_basename`. IDs use 1–48 ASCII letters, digits, underscores, dots or hyphens and start with a letter, digit or underscore. The five IDs `builtin.codex`, `builtin.claude`, `builtin.gemini`, `builtin.opencode` and `builtin.agy` are reserved.
- Use printable, nonblank labels up to 64 UTF-8 bytes. Each selector takes an array of 1–16 printable, nonblank values up to 128 UTF-8 bytes each. Labels and selector values exclude slashes and backslashes.

## Snapshot identity and coverage

The JSON schema is `resource-monitor/process-observation-v1`. It carries `timestamp_utc`, `monotonic_ns`, `boot_id`, `scope`, `logical_cpus`, `clock_ticks_per_second`, `coverage` and `processes`. Each row has `control_mode = observe_only`, IDs, task name, optional executable basename, state, recognition, raw counters, metrics and coverage.

Use `process_key` to compare rows over time. This 64-character lowercase hexadecimal digest includes boot ID, real UID, PID, start ticks, PID namespace when known, and process directory device and inode. The PID namespace comes from the process's `ns/pid` link. When the kernel denies that link (as for a process that made itself non-dumpable), the census infers it from the `NSpid` line of the `status` record it already reads: exactly one value, equal to the PID, places the process in the PID namespace of the procfs, and if the monitor's own `NSpid` line also has exactly one value, the process gets the monitor's own namespace. In every other case the namespace stays unknown and the row carries `namespace_unavailable`. A PID can be reused. Changes in available namespace evidence or the directory identity can also start a new baseline. A single snapshot (`processes status`) rechecks process identity around its reads and drops a changed row. Repeated sampling checks identity as described under [Repeated sampling](#repeated-sampling). Both withhold the census if the boot ID is missing or changes.

- The probe takes the first 4,096 numeric PID names within the first 8,192 directory entries, then visits those PIDs in ascending order. The candidate limit applies before filtering by UID. It retains up to 512 rows: matched candidates first, then ambiguous candidates, each by lowest PID. `processes status` fills the remaining rows with other processes by lowest PID. `processes monitor` and the dashboard fill half of the remaining rows with the highest CPU rates, a quarter with the largest RSS, an eighth with the highest storage rates (read plus write) and the rest by lowest PID. Unknown values rank last, and ties go to the lower PID. Sorting can only rank retained rows, so a capped sample may omit a busy process.
- `total_seen` counts opened PID directories passing the scope's owner filter. `sampled` counts valid rows before the return limit. `returned` counts rows in the snapshot. Hidden entries and unopenable directories do not contribute to these counts.
- `truncated` signals a directory, PID or row limit. A cap, churn during sampling or an unreadable required identity prevents `census_complete`. Completeness applies only to the visible scope. A missing optional field can make `partial` true even with a complete census. The `baseline` reason alone is expected. See `coverage.reasons` on the snapshot and individual rows for specific gaps. The dashboard (from 0.9.0) treats the row limit, churn during sampling and readings the kernel withholds from your user as expected gaps: counts and notes, not a partial status. See [expected gaps and failures](DASHBOARD_API.md#expected-gaps-and-failures).
- `processes monitor` snapshots also carry `coverage.totals` over all sampled processes and `coverage.omitted` over the sampled processes not returned. Each has `count`, the sums `cpu_percent_one_core`, `rss_bytes` and `threads_count`, and `missing` with the number of processes that lack each value. A sum adds the values that exist. A process in its first sample has no CPU rate yet, so a sum with `missing` above zero is a lower bound, not a complete figure. A sum is `null` only when none of the counted processes has the value, and 0 when `count` is 0. Both objects are `null` when the snapshot itself failed (no boot ID, a changed boot ID or no procfs). Shared pages can appear in several RSS values. `processes status` does not report sums.
- The limits for `stat`, `io` and opted-in `cmdline` are 8 KiB each, for `status` 16 KiB and for boot identity 64 bytes. One extra byte detects overflow. Argument matching needs a complete result within eight read calls per candidate, including the end-of-file check. Unusable task names display as `?`. Output accepts only printable task names up to 64 bytes and executable basenames up to 255 bytes, excluding slashes and backslashes.

Python callers can import `delta_resource.process_monitor`, call `load_rules(path=None)` once, and pass the result to `probe_processes(previous=None, *, rules=None, scope="user", proc_root="/proc")`. Supply the unmodified immediately preceding snapshot for interval rates. For repeated sampling, create `Census(*, rules=None, scope="user", proc_root="/proc", revalidate_seconds=30)` and call `observe()` for each snapshot. `reset()` forgets every baseline and kept descriptor, and `close()` (or leaving a `with` block) releases them for good. `view()` returns an immutable `CensusView` of every process the latest observation sampled, including those beyond the 512 returned rows: identity, recognition, whether the process passes the user-scope rule, its PID namespace (from the link or the `NSpid` inference above; `None` when unknown), its rates and counters, and its controlling terminal as `pts/N` (decoded from field 7 of the `stat` record the census already reads; `None` for no terminal or a device other than a Unix 98 pseudo-terminal). Building a view reads nothing from procfs. `recognised()` answers in constant time whether the latest observation sampled a process recognised as exactly one agent (`None` before the first observation, after `reset()` and after a failed one), and `outline()` returns that observation's view without its entries (`entries` empty; `None` when `view()` is), also in constant time: what a caller needs when no agent was recognised. `links()` gives the same observation as parent links, with the details of single processes on request; unlike a view it is valid only until the next observation, and raises `RuntimeError` after that. Use one census from one thread at a time. The optional root supports offline fixtures. The CLI always reads local procfs.

## Repeated sampling

`processes monitor` and the dashboard keep a process census between samples. When it first sees a process, it runs the same checks as a single snapshot. It then keeps two read-only descriptors for that process open, `stat` and, when readable, `io`, and reads each once per sample. A kept descriptor belongs to one process instance. Its reads fail after that process exits, and a later process with the same PID is never read through it. Each sample also checks the owner of the process directory by name. In user scope, a process that stops being yours is dropped on the next sample, and one that becomes yours is added.

A change of task name or of the address-space fields in `stat` makes the census check the process fully again on the next sample. A new program (`exec`) changes those fields for every process you can trace, and so does losing trace access through a UID change or a set-UID program. In addition, every process is rechecked every 30 seconds, staggered across samples: all four UIDs, the executable and PID namespace, and the argument match where an `argv_basename` rule applies. The following changes are found only by that recheck, so they can take up to 30 seconds plus one sample interval to appear:

- a new program run by a process you cannot trace (another user's process in `all-readable` scope, or your own non-dumpable process) that keeps the same task name;
- a new program with address randomization disabled that reproduces the same layout and task name;
- a process rewriting its own arguments, which matters only for `argv_basename` rules;
- a real, saved or filesystem UID change that keeps the effective UID, by a process you cannot trace;
- storage counters becoming readable.

The census keeps at most two descriptors per process, up to 8,192 for 4,096 processes. Kept descriptors are close-on-exec and numbered from 1024 up, so they never take a number that `select()` could be given. If the soft `RLIMIT_NOFILE` is below 9,472, the census raises it toward the hard limit, only as far as that. Child processes inherit a raised limit. The census always leaves the 256 numbers below the soft limit free for the rest of the process. Beyond its budget it reads the remaining processes with short-lived opens, like a single snapshot. That costs more CPU and gives the same rows.
