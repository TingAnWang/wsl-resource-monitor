# Session records and reporting

Use `bin/wsl-resource` from the tool directory. The first command below saves observations of existing local agent sessions: Orca sessions and, from 0.9.0, the [local session rows](#local-session-rows). The remaining commands read saved evidence without launching jobs or running discovery. Substitute a key from your own report. Generic `processes` observations are separate and are not saved in this history.

```sh
bin/wsl-resource sessions monitor --interval 2 --duration 10 --record
bin/wsl-resource sessions report
bin/wsl-resource sessions report declared:review-42 --json
bin/wsl-resource sessions report orca:ID --json
bin/wsl-resource sessions report claude:ID
```

**Read the two histories separately.** A controlled command may already be a descendant in one or more sampled trees. Adding those measurements would count the same CPU time twice. There is no grand total. JSON `null` and the text `unknown` mean a measurement could not be established. A measured zero remains zero.

| Report collection | Key and evidence |
|---|---|
| `declared_sessions` | `declared:ID` groups [registered jobs](SESSIONS.md) by the local session ID supplied at launch. Each attempt retains its own job ID, declaration, parent reference, lifecycle, outcome, issues and accounting decision. |
| `observed_sessions` | `orca:ID` uses an actual Orca session ID. `terminal:HANDLE` identifies a potentially reused terminal. Each `unmapped:INDEX` is a placeholder for one snapshot only. Repeated indexes produce separate rows. See [mapping and scope](SESSION_OBSERVATIONS.md). From 0.9.0 the local keys `claude:ID`, `codex:ID` and `tree:AGENT:DIGEST` appear here too, and each group's `sources` names where its rows came from (`orca`, `agent_file` or `process_tree`). |
| `unassigned_jobs` | The unfiltered report includes legacy jobs and jobs with invalid declarations. These acquire no session label. |

A filter compares the entire key as data. Even identical suffixes, terminal references or declared Orca IDs cannot join the two histories. Session keys have no filesystem or control role. Only the existing owned-job stop path can request termination. Monitoring and reporting cannot take control of a discovered PID.

## Reading the job accounting

Reports use `records.list_runs` from the [primary job store](RECORDS.md). The SQLite catalog is unnecessary for this calculation. Only directories with a readable, valid manifest appear. Missing, stale, corrupt and inconsistent closeouts remain visible when their manifest is readable. A finished event alone cannot establish success. A documented launch failure can have no invocation.

The declaration carries `identity_source=user_declared`. The lists `declarations` and `varying_fields` expose distinct supplied values across attempts. Inspect the per-job registration for omitted fields. Agent, provider, model and effort labels cannot certify the actual runtime.

Before applying a report filter, accounting checks the following evidence across the store.

1. A counted invocation requires a boot ID, a consistent receipt and matching service unit, invocation ID, cgroup path and inode in the start event and receipt. An open job contributes no final charge. A failed job with a verified invocation may have used resources.
2. When both limit readbacks exist, the start event's `effective_limits` and the receipt's `verified_limits` must match, including types, nested aggregate limits and kernel file values. Check overlapping declared limits and the recorded kernel settings as well. A contradiction suppresses the charge and outcome. One-sided evidence is flagged. `verified_limits_recorded` requires matching evidence. Missing limits in legacy records confer no enforcement claim.
3. Count matching copies of a boot and invocation once. Contradictory copies, including incompatible labels, are excluded together. Concurrent claims by different invocations on the same boot and service are inconsistent. Missing times prevent safe disambiguation of a reused service. Adjacent non-overlapping spans can be counted separately.
4. Omit a nested cgroup when its charged ancestor covers it or the times cannot rule out overlap. Parent job and session labels alone supply no containment evidence. A shared slice is never added to its children.

Read `coverage.counted_invocations`, `coverage.excluded`, the per-measurement counts and each job's `record_issues` before using a subtotal. A missing field does not erase independent known measurements.

| Field | Calculation |
|---|---|
| `cpu_seconds` | Sum the last available service `cpu.stat` usage in microseconds divided by 1,000,000 once per eligible invocation. A last observation may precede exit. The cgroup can include launcher overhead. |
| `summed_wall_seconds` | Sum known UTC durations from payload release to receipt closeout. |
| `elapsed_union_seconds` | Merge those UTC intervals and measure their union. This depends on the recorded wall clock. |
| `max_job_peaks` | Take the largest single-job kernel memory peak, sampled memory charge, sampled swap and sampled task count independently. The maxima may come from different jobs or times. |
| `requested_wall_limit_seconds` | Per-attempt limit. The session has no declared planning allocation, so `planning_budget_seconds` and `remaining_budget_seconds` stay null. |

For example, two jobs lasting four and six seconds with two seconds of overlap contribute ten summed wall seconds and eight elapsed seconds. Peak charges of 1,024 and 512 bytes establish a highest individual peak of 1,024 bytes. They cannot establish simultaneous memory use.

## Reading process observations

`first_sample_utc` and `last_sample_utc` locate the saved rows. CPU intervals use monotonic nanoseconds within one boot. The [state an agent reports about itself](SESSION_OBSERVATIONS.md#the-state-an-agent-reports) is not recorded. The recorder keeps `metrics.interval_start_monotonic_ns` and `metrics.interval_end_monotonic_ns` from the [observation protocol](SESSION_OBSERVATIONS.md). The end must equal the snapshot clock. A first sample can show RSS and process counts while CPU remains unknown.

- Both retained endpoints need a verified local mapping, a supported agent, matching session and instance keys, agent, handle, terminal incarnation, execution host, mapping source, and root PID, start ticks, UID, PID namespace and cgroup identity. The instance digest alone is insufficient. A changed binding starts a separate instance.
- Both snapshots must explicitly establish complete metadata and census coverage and supply a truncation flag. Each eligible row must cover an inclusive, untruncated tree. Global truncation can result from another tree hitting its member cap. A fully covered row remains usable in that case. Missing or ambiguous mapping evidence prevents attribution.
- Replay is stricter than live display when the process census is incomplete. For example, discovery may still verify a Codex tree when an unrelated Claude process is unreadable. The saved envelope gives no per-family census verdict. Replay therefore marks `census_incomplete` and withholds those samples for every agent until the census is complete. Incomplete Orca metadata also prevents attribution for every row.
- Check that the same unique members appear at both endpoints with unchanged PID, start ticks and cgroup membership. Use the same positive clock frequency and recheck the supplied CPU seconds against the sum of nonnegative member tick differences. A reset, membership change, conflicting endpoint, invalid clock, missing baseline or inconsistent delta prevents charging that interval. A later pair can recover.
- Count identical intervals once and exclude contradictory deltas. Within a session and boot, consider intervals in increasing start and end order. Keep the first whole interval and skip subsequent overlapping intervals. No CPU is prorated for the uncovered tail. This conservative rule can undercount concurrent monitors. `covered_interval_seconds` measures only accepted intervals.
- `gap_seconds` covers uncovered time between the earliest and latest retained rows for the key on each known boot. It cannot measure the time before or after those rows, across boots or across omitted history. Check the counts of missing CPU, invalid, duplicate, conflicting and overlapping intervals, membership changes, resets and coverage reasons. A session's absence from discovery establishes no job outcome.
- Peak sampled RSS is the largest validated sum of reported member RSS within one sample. The text report shows it, and the highest kernel memory peak of a job, in MiB. The JSON output (`max_sampled_rss_bytes`, `max_job_peaks`) stays in bytes. Shared pages may appear repeatedly. Process and thread maxima are independent. Sampling can miss short-lived or reparented children. Nested trees are inclusive and may overlap. GPU ownership remains unknown.

## Local session rows

From 0.9.0, `sessions monitor --record` with a local source also saves the local rows of each observation. The [session guide](SESSIONS.md#observe-agents-without-orca) shows the commands.

A saved local row contains only these fields: the session key, an instance key (a digest of the boot, the root process, the key and the source), the agent, the source, the evidence, the mapping status, `observe_only`, the root's PID and start ticks, the terminal as `pts/N` or null, the root's age, the number of nested agents, the number of sessions of an ambiguous row, fixed reason codes, whether the tree was measured, the tree's CPU percentages, sampled RSS, process and thread counts, the census interval of the CPU rate, and the number of members whose CPU, RSS or threads were missing. The snapshot also keeps `session_discovery`: the state and row count of each source, the counts of agent roots by outcome (shown, settling, held, nested and so on) and fixed reason codes.

A saved row never contains a prompt, title, path, working directory, command line, environment value, Claude session name, note or warning sentence, or exception text. The only exception is a recording made with `--session-labels`: see [Labels](#labels).

The report groups local rows by their exact key, as it groups Orca rows.

- `cpu_seconds` adds, for each interval, the CPU rate at its end times the interval, in one-core seconds. An interval counts only when the same instance was recorded at both ends and its tree was measured at the end. `cpu_seconds_lower_bound` is always true: the census rate leaves out processes that started or ended inside the interval, and members whose rate was missing.
- `coverage` counts `measured_intervals`, `intervals_with_unmeasured_members` (counted, with members missing), `unpaired_intervals` (the instance was not recorded at the interval's start, for example the first row of a new process or of a new key), `samples_without_cpu` (rows without a rate, such as a monitor's first sample), `gaps` and `gap_seconds`, and `overlapping_intervals`. Two recordings at once never count an interval twice: as for Orca rows, the first whole interval is kept and an overlapping one is skipped.
- `roots` lists the root processes (PID and start ticks) and `terminals` the terminals of the key, at most eight of each.
- A new key is a new session; the report never links two keys. When Claude Code starts a new session in the same process, for example after `/clear`, the report shows two groups with the same root PID. A row that showed the process tree (`tree:…`) and later names its session continues under the `claude:` or `codex:` key, as a separate group.

### Labels

With `--session-labels directory`, `name` or both, `sessions monitor --record` writes to `.session-observations/labelled-observations.jsonl` instead of `observations.jsonl`. The first line of that file is a header whose `notice` says: "This file contains session labels (the last part of an agent's working directory and Claude's own session name) because it was recorded with --session-labels." In that file, and only there, a local row can carry `labels`: the last part of the working directory and, on a verified Claude row, Claude's own session name, both sanitised (printable, at most 64 bytes, no slash or backslash). The writer refuses a row with labels for `observations.jsonl`, and the reader counts such a line as malformed.

`sessions report` reads both files. A report that contains labels starts with the sentence "This report contains session labels (the last part of an agent's working directory and Claude's own session name) recorded with --session-labels." JSON gives the same sentence as `label_notice`, otherwise null. Each group then lists its distinct labels, at most eight of each kind. A labelled file whose first line is not the expected header is neither read nor extended; `coverage.labelled_observation_log.unsupported` is true.

Without `--session-labels`, no label is read, held or written.

### Format and compatibility

A 0.9.0 snapshot keeps the schema `delta-resource/session-observation-v1` and adds two fields, `local_sessions` and `session_discovery`. When Orca is off or not installed, the Orca part is an empty snapshot without rows or warnings. Version 0.8.0 copies only the fields it knows. It reads the Orca rows of a 0.9.0 log as before, never sees a local row and counts a snapshot without Orca as an empty one. It never opens the labelled file. Version 0.9.0 reads every 0.8.0 line unchanged. The tests run the 0.8.0 recorder in both directions.

## Storage, retention and failure handling

Only `sessions monitor --record` requests observation persistence. Ordinary jobs still create their existing manifests, events and receipts. Choose the private Linux state root with `$WSL_RESOURCE_STATE_DIR`; the legacy `$DELTA_RESOURCE_STATE_DIR` remains supported. Without either, a new store uses `$XDG_STATE_HOME/wsl-resource` or `~/.local/state/wsl-resource`. A sole legacy default continues in place. Conflicting explicit settings or two existing defaults require an explicit choice; nothing is moved or merged. See [state selection](INSTALL_WSL.md#choose-a-record-directory).

The fixed relative path is `.session-observations/observations.jsonl`, and `.session-observations/labelled-observations.jsonl` for recordings with labels. The rules below apply to each file. New directories use mode `0700` and the log uses `0600`. The store checks ownership and private permissions, walks directories without following links, rejects nonregular or multiply linked files, and rechecks the path after locking. Separate writers serialize on the observation file. Readers copy a bounded view under a shared file lock and release it before parsing. Ordinary job reads and stops never acquire this lock. Each job is read under its own existing lock, so a report can span concurrent updates.

Each line is one allowlisted `delta-resource/session-observation-v1` snapshot. The log retains typed IDs, bounded member counters, metrics, fixed coverage reasons and a warning count. It drops free-form warning text, raw metadata, previews, command lines, arguments and environments. Keep credentials and private content out of identity fields. The file contains sensitive operational identifiers. The owner can modify it, and consistency checks cannot authenticate its history.

| Boundary | Behavior |
|---|---|
| 64 rows, 128 members per row, 1,024 members overall | The observer marks truncation at its sampling limits. The recorder rejects over-limit input. |
| 512 KiB per encoded snapshot including newline | Oversize appends fail explicitly. |
| 16 MiB total including a reserved full marker | When the next snapshot cannot fit, the writer records a full marker when space permits and refuses the append. Later appends fail. There is no automatic rotation or deletion. An externally oversized file is refused. |
| Invalid or interrupted JSONL | Skip malformed lines, including duplicate keys at any nesting depth, and count them in `coverage.observation_log.malformed_lines`. Preserve the original bytes. A torn last line blocks further appends. |
| Storage or sync error | Report the failure and attempt to restore the prior length on a short write or file sync error. The CLI exits 125 on recording failure. Inspect the log before retrying. |

For a full or torn log, stop recording in all terminals and preserve the original file in a private archive before starting a fresh log. Reporting reads only the two active files. Save the prior report separately if needed. The next recording starts with a new baseline. Store-wide coverage still reports the active log's snapshot, warning, partial, truncation, corruption and full-marker counts when a key filter is used.

## Python entry points

`wsl_resource.session_records.append_observation(state_dir, snapshot, *, labels=False)` returns the log `Path` on success and raises `ValueError` or `OSError` on refusal. `labels=True` writes to the labelled file. `summarize(state_dir, session_key=None)` returns the JSON-safe `delta-resource/session-report-v1` object. `render_summary(summary)` returns the corresponding text. A read of a missing store creates nothing.

Session reporting covers local Linux evidence only. Provider inference and billing, Windows or external services, GPU quotas, pressure-triggered intervention, checkpoints and automatic agent restarts remain outside its scope.
