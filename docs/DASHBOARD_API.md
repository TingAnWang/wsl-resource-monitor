# Local dashboard API

Run `bin/wsl-resource dashboard` from the project directory. The defaults are `--port 8765 --interval 2 --discovery auto --process-scope user`. Port `0` asks the OS for a free port. The interval uses the monitor's finite range of 0.1 to 31,536,000 seconds.

`--discovery auto` samples individual Linux processes and queries Orca when a trusted CLI is available. An absent optional Orca CLI alone is not a coverage failure. `--discovery process` never queries Orca; `--discovery orca` retains only the existing Orca discovery. All modes retain host and controlled-job monitoring. Supply `--orca-cli PATH` to select a trusted local Orca **IDE** executable; a bare program name is rejected. Explicitly selecting an unavailable executable produces a warning. `--process-scope all-readable` includes other readable Linux users; the default samples your user. `--agent-rules PATH` loads exact recognition rules once at startup and is valid only with auto or process discovery. Invalid rules refuse startup. See [process discovery](PROCESSES.md).

Open the complete link printed at startup. Each launch chooses a new random 32-byte bearer secret. The link has the form `http://127.0.0.1:PORT/#token=SECRET`. Keep it private, including terminal scrollback. The browser removes the fragment and uses tab session storage. An API client must send the secret in the `Authorization` header. A restart requires the new link.

Ctrl-C interrupts the sampler, closes the listener and lets bounded requests finish. The CLI returns 130. It leaves jobs and existing agents alone. Serving the dashboard creates no observation log, startup entry or service. The simulation runs in the page and supplies no API data.

## HTTP surface

Only IPv4 loopback is bound. Every request needs a single `Host` of `127.0.0.1:PORT` or `localhost:PORT`. The default HTTP port can be omitted when serving on port 80. If present, the single `Origin` must match `http://` plus that exact host and port. No CORS headers are issued.

| GET target | Authentication | Result |
| --- | --- | --- |
| `/`, `/app.js`, `/style.css` | None | Packaged HTML, JavaScript and CSS only |
| `/api/snapshot` | `Authorization: Bearer SECRET` | Latest dashboard-v1 JSON frame with current sample age |

The paths are exact. There are no query parameters, action routes, directory listings or arbitrary file reads. Each connection accepts one request with no body. The server allows up to eight simultaneous handlers, 16 KiB of request headers including the start line, three seconds for reception and a three-second send timeout. Excess connections and timed-out clients may be disconnected. Responses include `no-store`, a same-origin resource policy, a restrictive content security policy and `no-referrer`. Ordinary request logging is disabled.

Errors use short JSON such as `{"error":"Unauthorized"}`. Expect 400 for malformed requests or bodies, 401 for missing or incorrect bearer authentication, 403 for host or origin mismatches, 404 for unknown paths, 405 for unsupported methods and 431 for oversized headers. HEAD receives no body. Sampling failures on an otherwise valid API request are reported inside a 200 envelope.

## Reading a frame

`schema` remains `delta-resource/dashboard-v1` for compatibility. A frame contains `sequence`, `timestamp_utc`, `interval_seconds`, `sampling`, `host`, `aggregate`, `jobs`, `sessions` and `events`. Version 0.3 adds `processes` and `process_discovery`; clients accept their absence in older frames. Sequence 0 has no timestamp, no measurements and a null age. Polling clients can use `sequence` to avoid adding duplicate chart points. Always recheck `sampling` even when the sequence has not changed. The scope and metric fields are described below; clients must tolerate null values and empty collections.

One foreground loop calls `cli.snapshot` for the host, shared slice and jobs, then the enabled Orca and generic process probes. HTTP handlers read the most recent published frame without waiting for probes. The target interval is measured between starts. Slow probes run serially and can delay the next start. Host, cgroup and process measurements have separate sampling windows. The frame timestamp is UTC at the start of collection. The server computes age from that same start using a monotonic clock, including collection time.

| `sampling.status` | Interpretation |
| --- | --- |
| `waiting` | No frame is ready yet. |
| `ok` | Probes returned without a detected coverage problem. Check each numeric field for null, including CPU baselines and unsupported metrics. |
| `partial` | Read `warnings` and row `coverage`. One source may be missing, truncated or delayed. A failed source has empty rows and loses its baseline. |
| `error` | Every enabled source failed, or there is no fresh frame after the larger of five seconds and two target intervals. Treat any retained data as stale. Complete failure preserves the previous sequence, timestamp and age origin. A stalled first sample can also produce this status. |

A fresh frame increments `sequence` once. Warnings and coverage use fixed descriptions. Raw probe output, arguments, environments, transcripts, diagnostics, process members, cgroup paths, task text and provider declarations are excluded. Keep credentials and private material out of public job names and identifiers. The local evidence store is user-editable and consistency checks cannot authenticate its contents.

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

Cumulative CPU usage and throttling time are seconds. `throttled_periods` and `oom_kills` come from kernel counters. The accepted probes do not read `pids.events`, so `pids_limit_hits` stays null even at the task limit. A null measurement is unknown. A measured zero, including zero allowed swap, stays zero.

## Shared GPU devices

`host.gpu.devices` belongs to the same sampled frame as the other host readings. Its rows remain available when the session and job lists are empty. These readings can include work outside WSL. Neither job nor session metrics acquire GPU charges. The dashboard never exports raw GPU UUIDs, compute-process rows or driver diagnostics.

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

The server retains the latest frame, bounded probe baselines and up to 96 events in memory. The browser holds up to 180 frames. At most 64 jobs are projected, prioritizing running and stopping jobs and then recent history. Host output is capped at 16 GPU rows. Session discovery already limits observations to 64 rows and 1,024 total members. Duplicate session keys are omitted. Truncation is reported. The existing job probe still scans its store before projection, so a large history or a held record lock can delay a frame.

Events are ordered oldest first. IDs are unique within a server run. UTC timestamps identify the observing frame. Job and Orca-session status changes, first sightings after startup and session instance changes describe what the probes saw. Individual process changes do not generate controller events. A disappearance cannot prove an exit. Positive changes in throttled periods or OOM kills require two consecutive live readings with the same boot, cgroup path and device/inode identity, and increasing sample time. Initial totals, resets and final receipts create no counter deltas. A job and its parent slice may both report an increase. This bounded history can miss short-lived activity.
