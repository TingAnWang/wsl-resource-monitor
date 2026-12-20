# Local dashboard API

Run `bin/wsl-resource dashboard` from the project directory. The defaults are `--port 8765 --interval 2 --session-interval 6 --discovery auto --process-scope user`. Port `0` asks the OS for a free port. Both interval options accept finite values from 0.1 to 31,536,000 seconds.

`--discovery auto` samples individual Linux processes and queries Orca when a trusted CLI is available. If the optional CLI is absent, `session_sampling.status` reports `unavailable` and the other sources can remain healthy. `--discovery process` disables Orca. `--discovery orca` disables individual process discovery. All modes retain host and controlled-job monitoring.

Use `--orca-cli PATH` to select a trusted local Orca **IDE** executable. A bare program name is rejected. Explicitly selecting an unavailable executable produces a warning. `--process-scope all-readable` includes other readable Linux users. The default samples your user. `--agent-rules PATH` loads exact recognition rules once at startup and is valid only with auto or process discovery. Invalid rules refuse startup. See [process discovery](PROCESSES.md).

Open the complete link printed at startup. Each launch chooses a new random 32-byte bearer secret. The link has the form `http://127.0.0.1:PORT/#token=SECRET`. Keep it private, including terminal scrollback. This credential authorizes local monitoring **and real test actions**. The browser removes the fragment and uses tab session storage. An API client must send the secret in the `Authorization` header. A restart requires the new link.

Ctrl-C shuts down the sampler and listener, requests cancellation of this server's active test and checks cleanup. Other jobs and agents remain untouched. The CLI normally returns 130 on interruption. Starting the dashboard creates no startup service or observation log. The illustrative scenarios run in the browser. A separate panel in Simulation calls the real test API.

## HTTP surface

Only IPv4 loopback is bound. Every request needs a single `Host` of `127.0.0.1:PORT` or `localhost:PORT`. The default HTTP port can be omitted when serving on port 80. GET allows an absent `Origin`. POST requires exactly one `Origin`. Whenever present, it must match `http://` plus the exact host and port. No CORS headers are issued.

| Method and target | Authentication | Result |
| --- | --- | --- |
| GET `/`, `/app.js`, `/style.css` | None | Packaged HTML, JavaScript and CSS only |
| GET `/api/snapshot` | `Authorization: Bearer SECRET` | Latest dashboard-v1 JSON frame with current sample age |
| GET `/api/limit-tests` | Same bearer | Current server's test metadata and status only |
| POST `/api/limit-tests/start` | Same bearer and exact Origin | Request a fixed background test plan |
| POST `/api/limit-tests/cancel` | Same bearer and exact Origin | Request cancellation of this server's matching run |

The paths are exact. There are no query parameters, directory listings, arbitrary file reads or other mutation routes. Each connection accepts one request. GET has no body. The server allows up to eight simultaneous handlers and 16 KiB of request headers including the start line. Headers and body share a three-second read deadline. The send timeout is three seconds. Excess connections and timed-out clients may be disconnected. Responses include `no-store`, a same-origin resource policy, a restrictive content security policy and `no-referrer`. Ordinary request logging is disabled.

Expect 400 for malformed requests, 401 for missing or incorrect bearer authentication, 403 for host or origin mismatches, 404 for unknown GET paths, 405 for unsupported methods or POST targets and 431 for oversized headers. HEAD receives no body. Snapshot sampling failures are reported inside a 200 envelope.

## Real limit tests

The test API uses **`wsl-resource/limit-tests-v1`**, separate from the monitoring frame. GET returns the current status without starting jobs or doing systemd work. Page load, illustrative playback, mode changes and polling cannot initiate a test. The authenticated **start** POST is the only way to request work. Budget values and payloads come from the [fixed test plan](DASHBOARD.md#real-limit-tests). No executable, arguments, PID, path, job ID or custom limits are accepted.

For either POST, send exactly `Content-Type: application/json`, one positive decimal `Content-Length` without leading zeros, the required bearer and the exact same-origin `Origin`. Count the UTF-8 bytes in the body. The maximum is 4 KiB. Omit `Transfer-Encoding` and `Expect`. Send exactly the fields below as JSON strings. Duplicate or extra keys, missing fields, wrong types and malformed identifiers are refused.

POST framing errors include **400** for duplicate or invalid lengths, **411** for missing length, **413** for an oversized body and **415** for an unsupported content type. A body read can time out with **408**.

### Start and reconcile

POST `/api/limit-tests/start` takes a case and a new random request identifier. An example body follows. Generate a fresh 32-character lowercase hexadecimal identifier per intentional new request.

```json
{"case":"cpu","request_id":"0123456789abcdef0123456789abcdef"}
```

Allowed selections are `cpu`, `memory`, `tasks`, `timeout`, `shared` and `all`. A new accepted request returns **202** with status. The worker runs preflight asynchronously. An occupied or unverifiable slice, another dashboard holding the Linux user's test lock, unresolved private evidence or unmet prerequisites can yield `blocked` after acceptance. A 202 alone proves neither workload release nor a pass.

| Request to the same server | Response |
| --- | --- |
| Same request ID and selection | Return the associated status without launching again. **202** while active, **200** after completion. |
| Reuse an ID with a different selection, or submit a different request while active | **409** conflict. |
| New ID after 128 distinct accepted IDs | **429** until server restart. Existing replays still work. |

If a start response is lost, **read status first** and compare `request_id`, `selection` and `run_id`. Do not retry POST automatically. Only an intentional replay of the same ID and selection against that same running server has duplicate protection. If the first request never arrived, resending it can start a job. A later run can replace the current GET status. After a restart, results and replay history are gone. Investigate uncertain work before initiating anything else.

### Cancel

POST `/api/limit-tests/cancel` accepts only the current server-issued `run_id` as 32 lowercase hexadecimal characters. Use the value from an observed status, distinct in purpose from the client-generated `request_id`.

```json
{"run_id":"fedcba9876543210fedcba9876543210"}
```

Cancellation of that server's matching run returns its status with **202** while pending or **200** if already finished. Repeated cancellation is harmless. A stale or unknown ID returns **409** and cannot stop another run. A client disconnect does not cancel a test. Check cleanup independently of the HTTP code.

### Reading test status

All five case rows are always present in plan order. Unknown readings and unavailable identifiers or times are `null`. The browser receives bounded, sanitized data without private diagnostics, tokens, command lines, environments or evidence paths.

| Field | Meaning |
| --- | --- |
| `schema` | `wsl-resource/limit-tests-v1` |
| `run_id`, `request_id`, `selection` | Server run, client request and requested case or `all`. All three are null at idle. |
| `state`, `message` | `idle`, `running`, `cancelling`, `finished` or `blocked`, with an operator explanation. |
| `started_at`, `finished_at` | Run timestamps when available. |
| `cases` | Array ordered `cpu`, `memory`, `tasks`, `timeout`, `shared`. Each row has `id`, `label`, `status`, `detail`, `elapsed_seconds`, `checks` and `metrics`. |
| Case `status` | `not_run`, `queued`, `running`, `passed`, `failed`, `inconclusive` or `cancelled`. |
| Case `checks` | Array of comparisons with `label`, `expected`, `observed` and `passed`. |
| Case `metrics` | `cpu_seconds` sums the last available counters of owned jobs. `memory_peak_bytes` is the largest single-job peak. Neither represents host usage or simultaneous aggregate memory. |
| `summary` | Case counts for `passed`, `failed`, `inconclusive`, `cancelled` and `not_run`. At idle all five are unrun. |
| `cleanup` | `status` is `not_needed`, `pending`, `verified` or `unverified`. Read `detail` before deciding whether work is complete. |

Check each selected case and cleanup together. Failure, inconclusive evidence or uncertain cleanup stops subsequent cases. A `finished` state alone does not mean success. If cleanup is `unverified`, preserve private evidence and follow the [operator recovery steps](RUNBOOK.md#real-limit-tests-for-humans-and-ai-operators). Restarting the HTTP server cannot resolve uncertain cleanup.

## Reading a frame

`schema` remains `delta-resource/dashboard-v1`. The top-level fields include `sequence`, `timestamp_utc`, `interval_seconds`, `sampling`, `host`, `aggregate`, `jobs`, `sessions` and `events`. Version 0.3 added `processes` and `process_discovery`. Version 0.6 adds [`session_sampling`](#orca-source-metadata). Clients should accept older frames missing those additions, null values and empty collections. Global sequence 0 has no published frame timestamp or age. An Orca attempt can already have its own timestamp and status.

One foreground loop checks whether Orca is due, then samples the host, shared slice, jobs and enabled individual processes each base cycle. HTTP handlers read the latest published data without waiting for probes. The target interval is measured between starts. Probes run serially and can delay the next start. Host, cgroup and process measurements have separate sampling windows. The frame timestamp is UTC at the start of collection. The server computes age from that same start using a monotonic clock, including collection time.

| `sampling.status` | Interpretation |
| --- | --- |
| `waiting` | No frame is ready yet. |
| `ok` | Probes returned without a detected coverage problem. Check each numeric field for null, including CPU baselines and unsupported metrics. |
| `partial` | Read `warnings` and row `coverage`. One source may be missing, truncated or delayed. Inspect the Orca status separately. |
| `error` | No source supplied a fresh usable sample, or no fresh frame arrived after the larger of five seconds and two base intervals. Treat retained data as stale. Complete failure preserves the global sequence, timestamp and age origin. A stalled first sample can also produce this status. |

A fresh frame increments `sequence` once. Warnings and coverage use fixed descriptions. Raw probe output, arguments, environments, transcripts, diagnostics, process members, cgroup paths, task text and provider declarations are excluded. Keep credentials and private material out of public job names and identifiers. The local evidence store is user-editable and consistency checks cannot authenticate its contents.

## Orca source metadata

Read both `sampling` and top-level `session_sampling` on every GET, even when the global sequence is unchanged. The latter describes the latest Orca attempt, including failures. When due, the sampler checks the CLI and collects available agent and terminal metadata and the associated Linux process trees together. Between attempts, frames reuse that source's rows, status and warnings. GET requests do not trigger probes.

| `session_sampling` field | Meaning |
| --- | --- |
| `sequence` | Starts at 0. Increments once per Orca attempt including failure. Cached frames leave it unchanged. |
| `timestamp_utc` | UTC start time of that attempt, or null before the first attempt. |
| `interval_seconds` | Effective target in seconds, `max(--interval, --session-interval)`. The default is 6. The first base cycle at or after the target can run the next observation. |
| `age_seconds` | Elapsed time since the start of that attempt, computed at read time using the server's monotonic clock. Null before the first attempt. |
| `status` | `waiting` before an enabled source's first result, `disabled` for process-only discovery, `ok` or `partial` for an observation, `unavailable` for missing source or insufficient metadata, `error` for a failed probe. |
| `warnings` | Safe descriptions for the current source attempt. Check them even when the overall frame is healthy. |

For example, with two-second frames and a six-second Orca target, the first three frames can all carry Orca sequence 1. Use the source timestamp for the session chart and add at most one point for that sequence. The host can continue updating during an Orca outage. Conversely, cached sessions alone cannot advance a failed global frame. An explicit failed Orca attempt still updates the source metadata and breaks its trend even if the global sequence stays fixed. A missing optional CLI in `auto` can leave the global frame healthy while Orca reports `unavailable`.

Use only `ok` or `partial` attempts with valid row identity and available metrics for session trends. Start a new segment after failed or unavailable observations, missing measurements or an identity change. Session CPU uses actual elapsed observation time and comparable verified tree membership. Do not substitute the base interval for elapsed time. When reading a pre-0.6 frame without `session_sampling`, use the original frame timestamp and sequence for the session rows.

## Scope and units

* **Host** shows Linux-visible logical CPUs, CPU usage across all cores, memory and swap in bytes. Shared GPU rows represent device readings only. Missing device data gives an empty list or nulls. No GPU ownership, individual VRAM usage or hard GPU limits are inferred.
* **Aggregate** shows the shared slice when the accepted job probe returns an available sample. An absent or inaccessible slice gives `null`. This scope already includes its controlled children.
* **Controlled jobs** use generated job IDs. `session_id` is a validated user declaration. `memory_bytes` is the cgroup charge, `tasks` includes threads, and `memory_peak_bytes` is the kernel high-water mark. `live_kernel` identifies the cgroup's current local limits. A tighter ancestor may constrain it further. `verified_receipt` requires matching start and receipt evidence, a verified invocation and recorded kernel file values. Requested settings alone never fill the limit fields.
* **Completed jobs** retain verified historical counters, kernel peak and known outcome. The last available counters can precede exit. Current CPU rate, memory, swap and task readings stay null. A launch failure can have a recorded outcome without a verified invocation.
* **Observed sessions** use the accepted mapping status and instance key. Treat a changed instance as a new baseline. `memory_bytes` is the sampled sum of process RSS, `tasks` is the thread count and `processes` counts sampled processes. Inclusive trees and shared pages can overlap. The session probe measures CPU intervals and supplies no cumulative CPU total. Unverified mappings have no measurements. Incomplete census coverage can coexist with a verified local tree. [Session observations](SESSION_OBSERVATIONS.md) explains these boundaries.

* **Individual processes** read one Linux process each without recursively summing descendants. Rows carry `id=process:PID`, `instance_key`, numeric `pid`, `ppid`, `uid`, sanitized `name`, `agent_label`, `recognition_status`, `recognition_source`, `control_mode=observe_only`, `metrics` and `coverage`. A rule label is a candidate identity, not proof of a model or session. CPU, RSS and thread measurements describe this process. `memory_bytes` is RSS, `tasks` counts threads and `processes` is one. Read/write rates are storage bytes per second, not network traffic. Linux `/proc/PID/io` can include children after they have been waited for, overlapping their earlier rows. No limits or per-process GPU charges are supplied.

Never sum individual processes with observed trees, controlled jobs or the shared slice: those scopes can overlap, and process RSS can share pages. One logical CPU at full use is 100 in `cpu_percent_one_core`, which may exceed 100. `cpu_percent_machine` uses the logical CPU count. Host CPU uses its own whole-machine observation. A missing baseline, changed identity or reset can leave interval CPU unknown. The job probe can use an earlier recorded sample for its first interval.

`process_discovery` contains `mode`, `scope`, `status` (`disabled`, `ok`, `partial` or `unavailable`), `total_seen`, `sampled`, `returned`, `truncated` and fixed `coverage` messages. The backend opens at most 4,096 candidate PID directories and retains at most 512 rows, favoring matched, then ambiguous candidates, then other processes by PID. This can omit busy processes. Caps, inaccessible files and incomplete censuses are reported. The dashboard omits every duplicate PID or instance claim. Connect process history only across consecutive samples with the same non-null instance key, and break lines at missing values or gaps. A PID alone is not an identity. Failed process probes clear that source's baseline and rows; other sources can continue.

Before applying the 64-job display cap or filtering IDs, the dashboard checks all receipts in the snapshot using the [session report consistency rules](SESSION_RECORDS.md#reading-the-job-accounting). Conflicting claims for one invocation, overlapping reuse of a service on the same boot, or missing times that prevent distinguishing reuse make the affected records inconsistent. Even a hidden or unassigned record can invalidate a displayed one. If the store-wide check fails, the dashboard withholds historical results and continues to show independently measured live data.

The dashboard then checks each recorded start and receipt against the service name generated for that job ID and the exact cgroup path under the local user's controlled slice. The recorded job and slice invocation IDs must each contain 32 lowercase hexadecimal digits. This checks historical evidence without querying a running service. Inconsistent rows have `record_consistent: false`, no outcome, no measurements and no verified limits. A copy bearing another job's service identity fails this check even when the receipts otherwise agree. Coverage notes flag matching copies and nested charges that the session report excludes from totals.

Cumulative CPU usage and throttling time are seconds. `throttled_periods` and `oom_kills` come from kernel counters. Live monitoring leaves `pids_limit_hits` null even at the task limit. The separate task-limit test reads `pids.events` for its own job. A null measurement is unknown. A measured zero, including zero allowed swap, stays zero.

## Shared GPU devices

`host.gpu.devices` belongs to the same sampled frame as the other host readings. Its rows remain available when the session and job lists are empty. These readings can include work outside WSL. Neither job nor session metrics acquire GPU charges. The dashboard skips the NVIDIA compute-process query and never exports raw GPU UUIDs, compute-process rows or driver diagnostics.

| Device field | Meaning |
| --- | --- |
| `index`, `name` | Driver index and sanitized device label. Both may change. |
| `device_key` | Stable 64-character lowercase SHA-256 digest of the canonical driver GPU UUID, or null for missing or invalid identity. |
| `utilization_percent` | Device GPU activity from 0 through 100. |
| `memory_total_bytes`, `memory_used_bytes` | Driver-reported VRAM capacity and usage in bytes. |
| `memory_utilization_percent` | Memory-interface read/write activity from 0 through 100. VRAM occupancy is a separate measurement. |
| `temperature_celsius` | Device temperature in °C. |
| `power_draw_watts`, `power_limit_watts` | Device power draw and driver power setting in watts. The setting confers no tool-enforced quota. |

Use only a non-null, unchanged `device_key` to connect consecutive samples. Break the series at missing devices, skipped frames or unknown readings. Null-key devices are usable within a single frame. All claims for a duplicate key are omitted, including when the duplicate lies beyond the display cap. Device order and index never establish identity.

An unsupported optional sensor may be null in an otherwise `ok` frame, including when the driver only supports the original query. Missing base readings, unidentified devices, omitted rows or a failed device probe produce warnings and partial coverage. A failed device query leaves an empty list. While a timed-out GPU probe is pending, other host and job readings remain available. Later samples can resume GPU queries once exit is confirmed. Empty process data provides no evidence of ownership or inactivity. See [NVIDIA telemetry](MONITOR.md#nvidia-telemetry) for the driver queries, fallback and measurement boundaries.

## Retention and events

The server retains the latest frame, the last Orca result, bounded probe baselines and up to 96 events in memory. The browser holds up to 180 frames, including while live chart drawing is deferred. Cached sessions do not generate new observation events. At most 64 jobs are projected, prioritizing running and stopping jobs and then recent history. Host output is capped at 16 GPU rows. Session discovery already limits observations to 64 rows and 1,024 total members. Duplicate session keys are omitted. Truncation is reported. The existing job probe still scans its store before projection, so a large history or a held record lock can delay a frame.

Events are ordered oldest first. IDs are unique within a server run. UTC timestamps identify the observing frame. Job and Orca-session status changes, first sightings after startup and session instance changes describe what the probes saw. Individual process changes do not generate controller events. A disappearance cannot prove an exit. Positive changes in throttled periods or OOM kills require two consecutive live readings with the same boot, cgroup path and device/inode identity, and increasing sample time. Initial totals, resets and final receipts create no counter deltas. A job and its parent slice may both report an increase. This bounded history can miss short-lived activity.
