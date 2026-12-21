# Reading a WSL Resource Monitor run

Use `bin/wsl-resource report JOB_ID` for a completed run. For a live or interrupted run, use `bin/wsl-resource status --json` and inspect `lifecycle`, `record_consistent`, `record_issues`, `sample` and `receipt`. The [monitoring guide](MONITOR.md) explains which controls and observations apply on WSL.

## Where evidence lives

Choose the state root with `$WSL_RESOURCE_STATE_DIR`. The legacy `$DELTA_RESOURCE_STATE_DIR` is also accepted; differing nonempty settings are refused. Without an explicit setting, the base is `$XDG_STATE_HOME` or `~/.local/state`. A fresh store uses `wsl-resource` beneath that base. A sole legacy `delta-resource` store continues in place; if both defaults exist, select one explicitly. Nothing is moved or merged. Existing schema and ownership identifiers remain unchanged for compatibility.

Use a dedicated directory in the Linux filesystem with owner-only permissions. The resolver returns a path. The first creation makes missing directories with mode `0700`. An absent store lists as empty. Existing shared or foreign-owned state directories are refused without changing their permissions.

| File below the state root | Content and use |
|---|---|
| `JOB_ID/manifest.json` | Original assignment, schema `delta-resource/run-v1`. Created once, mode `0400`. |
| `JOB_ID/events.jsonl` | Bounded append log, mode `0600`. Each line has `timestamp_utc`, `monotonic_ns`, `kind` and `data`. |
| `JOB_ID/receipt.json` | Completion record, schema `delta-resource/receipt-v1`. Published once, mode `0400`. |
| `JOB_ID/REPORT.md` | Human-readable closeout derived from the original evidence, mode `0400`. |
| `index.sqlite3` | Rebuildable lookup table of closed jobs, mode `0400`. The wrapper reads primary evidence to list and manage jobs. |
| `index.generation.json` | When and from which index the last rebuild began, in this boot, mode `0400`. Lets simultaneous closeouts share a rebuild. Missing, invalid or outdated, it only causes a full rebuild. |

The CLI generates a 32-character lowercase hexadecimal ID for the systemd unit. The records library also accepts descriptive assignment IDs. Its ID grammar is `[A-Za-z0-9][A-Za-z0-9_-]{0,127}` for jobs and parents. A parent cannot equal the job itself. Parent IDs are explicit references, can refer to external assignments, and never cause path traversal, automatic budget inheritance or permission to stop another unit.

## Completed job history in the dashboard

**Reading history does not delete logs.** The dashboard has used an in-memory cache for eligible completed jobs since 0.7.0. Version 0.7.1 kept stored log bytes, retention limits, lifecycle and stop events, receipt and report writing, file synchronization and index updates unchanged. Version 0.8.0 adds the `stop_enforcement` field to receipts and `finished` events and lets simultaneous closeouts share one [index rebuild](#rebuild-and-query-history); log bytes, retention limits and the synchronization of events, receipts and reports are unchanged. A [GPU or Orca retry delay](DASHBOARD.md#when-gpu-or-orca-readings-fail) can leave a gap in the live view. It does not pause job logging or change the separate [session observation log](SESSION_RECORDS.md).

Each dashboard sampler can keep up to 128 summaries in its own process, with a 4 MiB budget for retained keys and summaries. Other process memory, including temporary read buffers, falls outside that budget. Evicting a summary or stopping the dashboard leaves the files in place. A log must contain at least 8 KiB of events and end in a `finished` event. The job must have a valid receipt, an accessible report and no recorded issues. Short, live or damaged logs take the ordinary reading path.

Each listing still enumerates jobs, checks ownership and file safety, takes shared job locks and rereads the current manifest and receipt. Before reuse, the reader checks the job and file identities, reads the current event bytes and compares their SHA-256 digest. Matching size and timestamps alone are insufficient. A changed or unsafe file cannot supply a previously cached reading. A digest confirms byte equality only and gives no permission to control a job. The dashboard still checks for conflicts across the store before choosing up to 64 jobs to display.

The cache avoids decoding eligible events again. It stores no raw logs, outcomes or control decisions. CLI `status` and `monitor`, single-job reads, session reports, stop, recovery and closeout use fresh records. Library callers of `records.list_runs(state_dir)` and `cli.snapshot(state_dir, previous)` get uncached history by default.

## Follow one assignment

1. **What was requested?** Start with `manifest.json`. The runner records the name, task, optional parent, executable, profile, tool version, creation time, boot ID and kernel. `requested_limits` holds the job budget and `aggregate` holds the shared slice's budget. A request alone provides no evidence of enforcement.
2. **What ran under those controls?** Look for `unit_started`. Its data includes the unit, systemd invocation ID, cgroup path and inode, aggregate invocation ID and `effective_limits` read at the gate. The receipt keeps the verified settings as `verified_limits`. Check both the job and slice, including the original cgroup file values. A sample's own `effective_limits` describes the hierarchy observed at sampling time. A recorded unit name without a verified invocation can be a failed launch.
3. **What was observed?** The latest retained `sample` is one observation. The receipt's `peak_usage` distinguishes `memory_peak_bytes_kernel`, the highest kernel reading seen, from maxima of periodically sampled fields with the `_sampled` suffix. Peaks may occur at different times. A job can have no usable samples. `last_cpu_stat` and `last_memory_events` retain the last available counters. One logical CPU corresponds to 100%, memory and swap are bytes, and tasks include threads. Shared GPU readings cannot establish a job's VRAM usage or a quota.
4. **What happened?** Read `outcome`, `started_at`, `finished_at`, `systemd_result` and the payload and wrapper exit codes separately. A timeout, signal or launch failure can leave the payload exit unknown. Since 0.8.0 a stop or cancellation labels the outcome even when systemd reports `timeout`, unless the wall-time limit had provably expired when the first stop or cancellation was requested. A job whose main process exits by itself, with no stop or cancellation, is labelled by that exit even though systemd reports `timeout` for killing the processes it left behind, provided the post-stop data arrived before the wall-time limit can have expired; `stop_enforcement` is then `killed_after_grace` and a warning records the clean-up. Without that proof the label stays `timeout`. `stop_enforcement` says how a stop, cancellation or the time limit ended the job: `exited_within_grace`, `killed_after_grace`, `unknown`, or `null` when no stop or cancellation was attempted and the time limit did not end the job. An unverified stop counts as attempted. The field is additive, so the schema stays `delta-resource/receipt-v1`; a receipt without it (0.7.1 and earlier) means `unknown`. The `finished` event carries the same value. Inspect `warnings`, `unknowns`, sample `unavailable` reasons and `record_issues`. A measured zero is distinct from `null`. The receipt's `evidence_files` names expected files. Check availability if a write was interrupted.

The runner also emits `payload_released`, `warning`, `stop_requested`, `stop_dispatch` and `finished`. Additional event kinds remain in the log. Within a log, file order is the serialized append order. Use the sample's own monotonic clock and matching boot and cgroup identities for rates. UTC timestamps support cross-file review.

### Read one job and check consistency

`read_run(state_dir, job_id)` returns the same row as `list_runs(state_dir)`. It takes a shared lock only on the requested job and never enumerates the store or consults SQLite. A writer on a different job cannot block this lookup through its job lock. An absent store, job or manifest raises `FileNotFoundError`. Invalid IDs or malformed manifests raise `ValueError`. Unsafe paths can also raise `OSError`. A full listing skips entries without a usable manifest.

At closeout and replay, the library compares the latest retained `unit_started` event with the receipt for `unit`, `invocation_id`, `cgroup_path`, `cgroup_inode` and `aggregate_invocation_id`. It compares values present and non-null in both records. A launch can fail before the runner obtains an invocation. The receipt's requested budget must also agree with the manifest. A new conflicting receipt is refused before publication.

For a previously saved conflict, both readers preserve the original files, keep the decoded `receipt` available for inspection, set `record_consistent` to false, list the conflicts in `record_issues` and set the row's `outcome` to null. The lifecycle remains `finished` because a receipt exists. An unreadable or malformed receipt also makes `record_consistent` false. Treat these results as inconsistent even if the saved receipt or report claims success. A true value means no such conflict was detected. Check missing evidence, truncation and the recorded verification separately.

### How to interpret a stop

`stop_requested` records intent. `list_runs` exposes the latest retained dispatch result in `row["stop_dispatch"]`. It includes a nonempty `source`, the `invocation_id` matching the latest recorded `unit_started`, a `status` of `accepted`, `failed` or `uncertain`, and an optional `message`. The field is absent until a matching result is available. A later recorded request or a change of invocation clears it. Replay ignores results from other invocations and entries missing required fields. A dispatch result leaves `lifecycle` unchanged. Even `accepted` only indicates that the stop was accepted for dispatch. Use separate completion evidence to determine the outcome.

**A normal return from `event()` does not guarantee persistence.** The size limits below apply equally to stop requests and dispatch results. A dropped request can leave an older result visible for the same invocation. Check the matching result, `events_truncated` and `record_issues` before relying on it. Handle write errors separately. If the latest attempt cannot be established, treat its result as unknown.

## Limits and recovery

`RunRecord.create(state_dir, manifest)` reserves an exclusive job directory. `RunRecord.open(state_dir, job_id)` verifies the manifest and existing evidence paths. All record operations traverse directory descriptors without following symlinks. Evidence files must be private regular files with one link. Cooperating writers take an exclusive Linux `flock` on the job directory. Readers take a shared lock per job. A listing spans several instants.

| Situation | Behavior |
|---|---|
| Oversized event | An event over 64 KiB becomes a small `event_truncated` line with original kind and encoded byte count. Later events can still fit. |
| Full log | The 16 MiB per-job cap reserves space for one `events_truncated` line. Further appends stop, even after reopening. The latest stored sample may predate the receipt's sampled maxima. |
| Interrupted or malformed event | Replay flags and skips damaged lines, including invalid UTF-8 and JSON escapes that decode to lone surrogates in keys or values. Earlier valid observations survive. A later append separates a partial last line from new data. |
| Missing receipt | The last lifecycle is historical. A different boot with no receipt is `stale`. A `finished` event without a receipt is `incomplete`. A damaged log or unreadable receipt flags `record_issues` and normally yields `incomplete`, preserving a recorded `stop_requested` lifecycle. The CLI separately verifies live identity on this boot. |
| Missing or invalid manifest | `open` fails and `list_runs` omits the entry. Preserve the directory for manual inspection. There is no reliable assignment to act on. |
| Interrupted closeout | `finish(receipt)` returns the receipt path. The receipt commits the outcome before report rendering begins. A rendering or write error may propagate with the receipt already saved. Repeating with the same receipt repairs a missing report. Different contents raise `FileExistsError`. Late events are refused. |
| Missing or broken index | Primary records remain usable. Rebuild the derived lookup table after addressing storage or permission problems. |

The manifest and receipt each have a 256 KiB encoded limit. Report sections over 64 KiB refer the reader to the JSON. Publication uses a private temporary regular file, a file sync, atomic rename and a directory sync. Each target appears as a complete file. A crash can leave a missing report or ignored `.tmp-*` files. There is no cross-file atomic transaction. The library does not fabricate outcomes, resume workloads or remove old jobs. The per-job limits do not bound total history across jobs.

Use the existing receipt to retry report publication after checking the job directory. This is a Python library operation from the package root.

```python
import json
from delta_resource.records import RunRecord, default_state_dir

record = RunRecord.open(default_state_dir(), job_id)
receipt = json.loads((record.directory / "receipt.json").read_bytes())
record.finish(receipt)
```

## Rebuild and query history

The lookup table supports searches for reported outcomes and children of an assignment without indexing task descriptions. On closeout the library serializes rebuilds, reads the small manifests and receipts of completed jobs, builds SQLite in memory and atomically publishes a snapshot. Since 0.8.0 it then records in `index.generation.json` when, in this boot, that scan began and which index file it produced. A closeout whose receipt was published before a rebuild that began later skips its own rebuild, because that scan already saw the receipt, so jobs finishing together share rebuilds instead of each rebuilding the whole index. A missing, invalid, outdated or other-boot marker only causes a full rebuild. The index copies the receipt's reported outcome without replaying event logs. Check `read_run` and `record_consistent` before relying on a result. Optional `profile`, `created_at` and `finished_at` values must be strings when non-null. A malformed or unreadable document is skipped without preventing other jobs from being indexed. Rebuilding scales with history size. A failed rebuild warns and can leave an older snapshot. A subsequent successful finish or explicit rebuild refreshes it.

```python
from contextlib import closing
import sqlite3
from delta_resource.records import default_state_dir, rebuild_index

path = rebuild_index(default_state_dir()).absolute()
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    rows = db.execute(
        "SELECT job_id, profile, outcome, finished_at FROM runs "
        "WHERE parent_id = ? ORDER BY created_at", ("my-assignment",)
    )
    print(rows.fetchall())
```

## Privacy and trust

Use non-sensitive labels, parent identifiers, paths and descriptions. The runner supplies the executable without argument values and keeps the launch environment out of evidence. The library additionally drops common environment, argument, stream and credential fields recursively and redacts common credential assignments. It cannot identify every secret embedded in free text. Supply only safe structured data to `event` and `finish`. Inspect evidence before sharing it.

The write-once behavior, owner permissions and locks protect normal use. Anyone controlling the same account can alter these files. A digest used in a review can identify a byte version, but cannot prove authorship or resist a writer who can replace the digest too. Review and acceptance remain separate from the wrapper's recorded outcome.
