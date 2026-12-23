# Local dashboard API

Run `bin/wsl-resource dashboard` from the project directory. The defaults are `--port 8765 --interval 2 --idle-interval 40 --session-interval 6 --session-metadata-interval 30 --discovery auto --process-scope user --session-sources orca,claude,process-tree` and no session labels. Port `0` asks the OS for a free port. The interval options accept finite values from 0.1 to 31,536,000 seconds. `--idle-interval` also accepts `off`, and refuses a number below `--interval` (exit status 2). When only `--interval` is given and is over 40, the idle interval equals it.

`--discovery auto` samples individual Linux processes and queries Orca when a trusted CLI is available. An absent optional CLI is a normal state: `session_discovery.sources.orca.state` reports `absent` and the frame stays healthy. `--discovery process` disables Orca. `--discovery orca` disables individual process discovery, and with it the local session sources. In every mode an Orca CLI that is not installed at its default place is absent, not failing (`session_discovery.status` then reads `unavailable` when Orca is the only source, with the note that Orca is not installed and no warning); a CLI given with `--orca-cli` that is missing is a failure. All modes retain host and controlled-job monitoring.

`--session-sources LIST` chooses where session rows come from, a comma-separated list of `orca`, `claude`, `codex` and `process-tree`. The default is `orca,claude,process-tree`. The default adapts to the discovery mode: `--discovery orca` keeps only `orca`, because the local sources need the process census, and `--discovery process` drops `orca`. An explicit list that names a source the mode excludes is a usage error (exit status 125), like `--agent-rules` with `--discovery orca`. `--session-labels LIST` turns on row labels, a comma-separated list of `directory` and `name`, or `none` (the default); labels need a local source, and `name` needs `claude`. `--claude-config-dir PATH` and `--codex-home PATH` select the agents' directories (default: `CLAUDE_CONFIG_DIR` or `~/.claude`, `CODEX_HOME` or `~/.codex`); each needs its source. At startup the dashboard prints the link, one line that reminds the reader to copy all of it, and a line that names the sources and labels in effect, for example `Session sources: orca, claude, process-tree; labels: none`. See [local session rows](#local-session-rows).

`--alert NAME=VALUE` sets one alert rule and can be repeated; `--alerts off` turns alerts off. Without either, the server alerts when an agent has waited for its user for 15 seconds, when an agent finishes after at least 60 seconds of work, when a controlled job fails, and when the machine's memory has been at least 90% in use for 60 seconds. See [alerts](#alerts).

Use `--orca-cli PATH` to select a trusted local Orca **IDE** executable. A bare program name is rejected. Explicitly selecting an unavailable executable produces a warning. `--process-scope all-readable` includes other readable Linux users. The default samples your user. `--agent-rules PATH` loads exact recognition rules once at startup and is valid only with auto or process discovery. Invalid rules refuse startup. See [process discovery](PROCESSES.md).

Open the complete link printed at startup. Each launch chooses a new random 32-byte bearer secret. The link has the form `http://127.0.0.1:PORT/#token=SECRET`. Keep it private, including terminal scrollback. This credential authorizes local monitoring **and real test actions**. The browser removes the fragment and uses tab session storage. An API client must send the secret in the `Authorization` header. A restart requires the new link.

Ctrl-C shuts down the sampler and listener (waiting up to two seconds for the GPU stream's `nvidia-smi` to exit), requests cancellation of this server's active test and checks cleanup. Other jobs and agents remain untouched. The CLI normally returns 130 on interruption. Starting the dashboard creates no startup service or observation log. The illustrative scenarios run in the browser. A separate panel in Simulation calls the real test API.

## HTTP surface

Only IPv4 loopback is bound. Every request needs a single `Host` of `127.0.0.1:PORT` or `localhost:PORT`. The default HTTP port can be omitted when serving on port 80. GET allows an absent `Origin`. POST requires exactly one `Origin`. Whenever present, it must match `http://` plus the exact host and port. No CORS headers are issued.

| Method and target | Authentication | Result |
| --- | --- | --- |
| GET `/`, `/app.js`, `/style.css` | None | Packaged HTML, JavaScript and CSS only |
| GET `/api/snapshot` | `Authorization: Bearer SECRET` | Latest dashboard-v1 JSON frame with current sample age. The request counts as somebody looking. After an idle time it waits up to two seconds for a new sample |
| GET `/api/snapshot` with `Dashboard-Peek: 1` | Same bearer | The frame the server has, and nothing else: see [sampling while nobody looks](#sampling-while-nobody-looks) |
| GET `/api/limit-tests` | Same bearer | Current server's test metadata and status only |
| POST `/api/limit-tests/start` | Same bearer and exact Origin | Request a fixed background test plan |
| POST `/api/limit-tests/cancel` | Same bearer and exact Origin | Request cancellation of this server's matching run |

The paths are exact. There are no query parameters, directory listings, arbitrary file reads or other mutation routes. Each connection accepts one request. GET has no body. The server allows up to eight simultaneous handlers and 16 KiB of request headers including the start line. Headers and body share a three-second read deadline. The send timeout is three seconds. Excess connections and timed-out clients may be disconnected. Responses include `no-store`, a same-origin resource policy, a restrictive content security policy and `no-referrer`. Ordinary request logging is disabled. The HTTP loop looks for a shutdown every 0.5 seconds; it accepts a request at once.

Expect 400 for malformed requests and for any use of the `Dashboard-Peek` header on `/api/snapshot` other than exactly one with the value `1`, 401 for missing or incorrect bearer authentication, 403 for host or origin mismatches, 404 for unknown GET paths, 405 for unsupported methods or POST targets and 431 for oversized headers. HEAD receives no body. Snapshot sampling failures are reported inside a 200 envelope.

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

`schema` remains `delta-resource/dashboard-v1`. The top-level fields include `sequence`, `timestamp_utc`, `interval_seconds`, `sampling`, `host`, `aggregate`, `jobs`, `sessions` and `events`. Version 0.3 added `processes` and `process_discovery`. Version 0.6 added `session_sampling`. Version 0.7 added [`gpu_sampling` and retry metadata](#gpu-and-orca-source-metadata). Version 0.8 added the top-level `monitor` object, `process_discovery.totals` and `process_discovery.omitted`, `gpu_sampling.mode`, four `session_sampling.metadata_*` fields and `reasons` on each session row. Version 0.9 adds [local session rows](#local-session-rows) with their row fields, the top-level `session_discovery` object, and `process_discovery.notes` and `process_discovery.expected_gaps`. Version 0.9.2 adds [four fields in `sampling`](#sampling-while-nobody-looks). Version 0.10.0 adds [`agent_state`](#reported-agent-state) to each session row and the top-level [`alerts`](#alerts) object. Clients should accept older frames missing those additions, null values and empty collections. Global sequence 0 has no published frame timestamp or age. A source attempt can already have its own timestamp and status.

`monitor` describes the dashboard server's own cost. It is null until the first published frame and keeps the values of the last fresh frame while a failure is republished. It contains `tick_seconds` (time from the start of that frame's collection until just before its publication), and the cumulative counters `cpu_seconds` (the server process), `children_cpu_seconds` (children already waited for plus the running GPU stream child) and `rss_bytes` (the server's resident memory). Each field is null when unreadable. Take differences of the CPU counters between two frames of the same server run for a rate, timed by each frame's collection start on a monotonic clock (receipt time minus `sampling.age_seconds`) rather than by `timestamp_utc`, which follows the wall clock and can step; the page shows their sum over up to the last 30 s of frames as a share of one core. The page also times its polls with `tick_seconds`. Without it (null, or a server older than this field) the page takes the period from `timestamp_utc` differences; a sampler that overruns its interval then draws repeated polls of the same frame, up to the page's limit of 1.25 requests per interval, but no skipped samples (simulated at a 2-second interval: 0.4 repeated polls per tick at 2.3-second ticks, 0.9 at 3-second ticks).

One foreground loop checks whether Orca is due, then samples the host, shared slice, jobs and enabled individual processes each base cycle. These checks run serially and can delay the next start. GPU readings arrive independently: in stream mode from one long-running `nvidia-smi` read by a background thread, in one-shot mode from a single background worker. Orca metadata is fetched by its own background worker. HTTP handlers read the latest published data without waiting for probes, except for the first requests after an idle time (next section). The target interval is measured between starts. Host, cgroup and process measurements have separate sampling windows. The frame timestamp is UTC at the start of collection. The server computes age from that same start using a monotonic clock, including collection time.

| `sampling.status` | Interpretation |
| --- | --- |
| `waiting` | No frame is ready yet. |
| `ok` | Probes returned without a detected coverage problem. Check each numeric field for null, including CPU baselines and unsupported metrics. |
| `partial` | Read `warnings` and row `coverage`. A source failed, was truncated by a limit that hides data, or is delayed. Inspect the GPU and session statuses separately. Expected gaps (see [statuses](#expected-gaps-and-failures)) never make a frame partial. |
| `error` | No source supplied a fresh usable sample, or the next sample is late. Late means more than `max(5, 2 x interval) - interval` seconds after it was due (3 seconds with the defaults); the warning is then `Sampler overdue. No fresh frame available.` While sampling is active, a sample is due one interval after the start of the last fresh one, so this is a frame older than the larger of five seconds and two base intervals. While it is idle, the sample is due one idle interval after that start, so a 39-second-old frame is not late. When somebody looks after an idle time, it is due at that moment. Complete failure preserves the global sequence, timestamp and age origin. A stalled first sample can also produce this status. |

### Sampling while nobody looks

An authenticated `GET /api/snapshot` without the `Dashboard-Peek` header is a **viewer**, whatever client sends it. Static files, `/api/limit-tests` and refused requests are not. A dashboard that just started counts as viewed.

- **Active.** One sample per `--interval`. No request waits.
- **Idle.** When a sample ends and the last viewer came more than `max(10, 5 x interval)` seconds ago, the next sample starts one `--idle-interval` (default 40 seconds) after this one started. The GPU stream and the Orca keep-alive go on. An alert about an agent can bring [a sample earlier](#what-an-alert-cannot-promise); the server stays idle, and the next idle interval counts from that sample.
- **Waking.** A viewer ends the idle wait. If the last sample started less than one `--interval` ago, its frame is the answer and sampling goes on from it. Otherwise a sample starts at once and the request waits for it, at most two seconds. Several requests can wait for the same sample. If a sample is already in progress, its frame is the answer. After two seconds without a frame the reply is the frame the server has, with its true `age_seconds`. If every source failed in the last sample and that sample started less than one `--interval` ago, the reply is the frame before it, at once, with its true age and the status `error`. The next sample follows one `--interval` after the failed one.

A **peek** is the same request with exactly one header `Dashboard-Peek: 1`. The reply is the current frame, up to one idle interval old while the server is idle. A peek never waits, does not start a sample, does not keep sampling active and does not cause an Orca metadata refresh. Use it for a client that wants to keep a history without making the server work, such as a page in a hidden tab. Servers before 0.9.2 ignore the header and treat the request as any other. A client can tell by `idle_interval_seconds`, which they do not send.

`--idle-interval off` keeps sampling at `--interval` all the time, as before 0.9.2. A peek is still answered.

Every frame carries four fields for this in `sampling`. The top-level `interval_seconds` stays the active interval in every frame.

| Field in `sampling` | Meaning |
| --- | --- |
| `span_seconds` | Seconds from the start of the previous published sample to the start of this one: the window of this frame's host and process rates. The first frame after an idle time averages over up to one idle interval. Null in the first frame and before it. |
| `idle_interval_seconds` | The idle interval in effect. Null when idle sampling is off. |
| `idle_after_seconds` | `max(10, 5 x interval)`. Null when idle sampling is off. |
| `idle` | True when the server is idle at the moment of this reply. A viewer's reply always reads false. |

Keep `--idle-interval` below the life of the Orca metadata, `max(3 x metadata interval, 90)` seconds. At or above that the metadata expires between two idle samples: Orca rows are missing from idle frames and can be missing for one or two samples after an idle time.

A fresh frame increments `sequence` once. Warnings and coverage use fixed descriptions. Raw probe output, arguments, environments, transcripts, diagnostics, process members, cgroup paths, task text and provider declarations are excluded. Keep credentials and private material out of public job names and identifiers. The local evidence store is user-editable and consistency checks cannot authenticate its contents.

## GPU and Orca source metadata

Read `sampling`, `gpu_sampling` and `session_sampling` on every GET. A failed attempt can update either source while the global sequence stays fixed. Each source keeps its own retry schedule. During a wait the status, warnings, timestamp and sequence describe the last completed attempt. Age increases and the countdown decreases. A GET request triggers no probe of its own. The first viewer after an idle time makes the next sample start at once.

| Field on each source | Meaning |
| --- | --- |
| `sequence` | Starts at 0. Publishing a completed attempt advances it once, including a timeout, a missing tool or a busy GPU probe. Starting a query, waiting for a retry or serving cached data leaves it unchanged. |
| `timestamp_utc` | UTC start of the last published attempt, or null before the first result. |
| `interval_seconds` | Normal target in seconds. GPU uses `--interval` (default 2). Orca uses `max(--interval, --session-interval)` (default 6). |
| `age_seconds` | Elapsed time since the start of that attempt, computed at read time using the server's monotonic clock. Null before the first result. |
| `status` | `waiting` before the first result, `disabled` for a source that is off (Orca with no session source at all), `ok` or `partial` for usable results, `unavailable` for a missing source or insufficient data, `error` for a failed probe. |
| `warnings` | Safe descriptions for the current source attempt. Check them even when the overall frame is healthy. |
| `consecutive_failures` | Count of successive `error` or `unavailable` attempts, capped at 2,147,483,647. Zero before a failure and after a usable result. |
| `retry_after_seconds` | Seconds until a failed source is eligible again. Zero means due at the next opportunity. Null for `waiting`, `disabled`, `ok` and `partial`. |

For each source, the first failure schedules a delay of one normal interval. Each further failure doubles that delay up to `max(60, interval_seconds)`. Count from the start of the attempt unless it took at least that long, in which case count from completion. The next eligible base cycle can retry. A slow probe can delay the actual reading beyond the scheduled wait. While the server is idle, the next cycle can be one idle interval away. A usable partial or full result resets the failure count. Healthy sources continue independently. See [the dashboard guide](DASHBOARD.md#when-gpu-or-orca-readings-fail) for examples.

Treat retained frame data as stale after a sampler error, but check each source separately. An overdue frame can contain a new GPU observation. Count a measured zero once for that attempt. A device index alone is insufficient. Draw gaps for failures and missing measurements. Skipped attempts supply neither fresh points nor zeros and are never backfilled.

### GPU source metadata

Three optional fields appear on `gpu_sampling` only.

| Field | Meaning |
| --- | --- |
| `mode` | `stream` while one long-running `nvidia-smi` reports several times per interval, `oneshot` while the dashboard runs one query per reading after the stream failed. The stream is retried after 60 s, doubling up to 1 h. Added in 0.8.0. See [NVIDIA telemetry](MONITOR.md#nvidia-telemetry). |
| `in_flight` | Boolean. A GPU query has been submitted and its result has yet to be published. It can be true on a frame that publishes the previous query's result. In stream mode it is true only from a stream child's start until its first reading. |
| `probe_timeout_seconds` | Dashboard device budget in seconds: 5.0 in one-shot mode. In stream mode it is the time allowed for a complete reading after a start or after the previous reading: the larger of 5.0 and two loop periods, so 5.0 up to a 10-second interval and at most 10.0. Scheduling, publication and polling can add delay. The default CLI query budget remains one second. |

In stream mode `gpu_sampling.timestamp_utc` and `age_seconds` count from the arrival of the reading's last row, not from a query start.

In one-shot mode the result of a query is published by a later sample, usually the next one. Idle frames and the first frame after an idle time can therefore carry a GPU reading about one idle interval old. `gpu_sampling.age_seconds` gives its age. The samples after that frame bring newer readings.

While the first query is pending, `status` is `waiting`, `sequence` is 0, the timestamp and age are null, and `host.gpu.devices` is empty. Later pending frames retain the last completed result's status, source sequence, query-start timestamp and device rows together. Age continues to count from that start. After a failure the list stays empty during backoff and a pending retry. When `in_flight` is true, show the retry in progress even if `retry_after_seconds` has reached zero.

Within one server run, use `gpu_sampling.sequence` to identify a completion. Plot a usable result once, at its first observed frame, and label it with `gpu_sampling.timestamp_utc`. A new sequence may have started before the current host frame, even when another query is already pending. Comparing the two timestamps cannot identify duplicate data. Repeated sequences add no points. Break lines over missing or failed observations and changes of device identity. An older server may omit both optional fields. Without `gpu_sampling` altogether, use frame timing for GPU readings and treat retry information as unknown.

### Orca source metadata

When due, the sampler observes the current Linux process trees against the most recent Orca agent and terminal metadata. Between healthy attempts, frames reuse the previous Orca rows.

The Orca CLI runs in one background worker, never on the sampling thread. At most one metadata refresh is in flight. Each of its two list queries has a five-second budget. A refresh starts at a session tick when one of these holds:

- No metadata has been fetched yet, or the cached metadata would expire before the next Orca observation. This keep-alive applies even while nobody is viewing and follows the spacing of the samples: with the defaults it refreshes every 80 seconds while the dashboard is idle (at every second idle sample), and about every 84 seconds with `--idle-interval off` (expiry at 90 seconds minus the 6-second Orca interval), so idle sessions never drop out at expiry. It is an accepted deviation from the original refresh design, which refreshed without a viewer only when no metadata existed. It costs two CLI launches per refresh.
- The metadata is at least `--session-metadata-interval` seconds old (default 30, never less than the Orca interval) and a client requested `/api/snapshot` within the last 60 seconds. A peek does not count. Without such requests this rule pauses. The first request afterward resumes it.
- The set of candidate agent processes (PID, start time, terminal handle) differs from the set when the cached metadata was requested.
- A session verified in the previous observation is no longer verified.
- An agent process withheld because it had not settled (see below) settles now. Each such process requests this refresh once.

Refreshes start at most once per Orca interval. Failed refreshes follow the backoff below. When a refresh returns different rows, was started for one of the last three reasons, or replaces metadata that was out of date in the first sample after an idle time, the next base tick observes it without waiting for the Orca interval. After failed refreshes the last good metadata stays in use until it is older than `max(3 x metadata interval, 90)` seconds. After that, the session source reports the failure as before. While the metadata is older than twice its interval, `session_sampling.warnings` includes `Orca session identities may be out of date.`

Every observation still checks each process against current Linux data: the terminal identity in the root's environment, user, PID namespace, cgroup, ancestry and repeated reads. The process environment names the terminal and pane but not the Orca session, and Orca registers a new session a moment after its agent starts. Cached metadata therefore vouches for an agent process only if it was fetched at least 10 seconds after that process became an agent root: from its start for processes present at the dashboard's first observation, otherwise from the first observation that saw it. That second rule also covers an agent started with `exec` in an older shell, which keeps the shell's start time. Until then the row reports `unavailable` with the reason `metadata_stale` (in the row's `reasons`, with the coverage sentence `Waiting for current Orca metadata.`; the page shows it as waiting for confirmation), never `verified`, and the dashboard refreshes the metadata once when the 10 seconds end, so a new agent is normally verified about 10 seconds after it appears while somebody looks at the dashboard. What remains unprotected: if Orca takes longer than those 10 seconds to register the new session, metadata fetched in between can still name the pane's previous session, and the dashboard can show the new process under that session's identity until the next refresh: up to one metadata interval later while somebody looks at the dashboard, up to about 120 seconds in the frames taken while nobody is viewing (an 80-second refresh, observed one idle sample later). Changes visible only in Orca metadata, such as a new session ID after `/clear` or a terminal marked disconnected while its process keeps running, can take up to one metadata interval to appear while somebody looks at the dashboard, and up to about 120 seconds in the frames of an idle time.

Four fields on `session_sampling` describe the metadata.

| Field | Meaning |
| --- | --- |
| `metadata_status` | Result of the latest refresh: `waiting`, `ok`, `partial`, `unavailable`, `error`, or `disabled` in process-only mode. |
| `metadata_sequence` | Count of refreshes whose metadata was adopted. Starts at 0. |
| `metadata_age_seconds` | Seconds since the adopted metadata's fetch started, including time the machine was suspended. Null before the first adoption. |
| `metadata_interval_seconds` | Effective `--session-metadata-interval`. |

For example, with two-second frames and a six-second Orca target, the first three frames can all carry Orca sequence 1. Use the source timestamp for the session chart and add at most one point for that sequence. The host can continue updating during an Orca outage. Conversely, cached sessions alone cannot advance a failed global frame. An explicit failed Orca attempt still updates the source metadata and breaks its trend even if the global sequence stays fixed. A missing optional CLI in `auto` leaves the global frame healthy: `session_discovery.sources.orca.state` reads `absent`, and `session_sampling.status` reads `unavailable` only when Orca is the only session source.

Use only `ok` or `partial` attempts with valid row identity and available metrics for session trends. Start a new segment after failed or unavailable observations, missing measurements or an identity change. Session CPU uses actual elapsed observation time and comparable verified tree membership. Do not substitute the base interval for elapsed time. When reading a pre-0.6 frame without `session_sampling`, use the original frame timestamp and sequence for the session rows.

## Local session rows

From 0.9.0 the session list also holds rows that the dashboard finds without Orca. Each local row is one agent root process (a process the census recognises as exactly one agent through a built-in or custom rule, in the monitor's user scope and PID namespace, with no such process among its ancestors) and all its descendants. Every tick observes the local rows from that tick's process census, after the Orca observation of the same tick.

One hierarchy applies to each root:

1. **Orca.** A root that the latest usable Orca observation reports, as the root of a verified row or as a root it withholds for confirmation (`metadata_stale`), gets no local row; its Orca row stands. While the Orca source works, a new root of an agent that Orca can report (codex, claude, gemini, opencode) is also held back until Orca has looked at it, and a root that Orca found inside one of its terminals is held while Orca may still confirm it, for at most 30 seconds after Orca first saw it. A root Orca has not looked at yet asks for an Orca observation at the next tick, with the cached metadata (the refresh rules above still decide when the CLI runs). While Orca works, such a hold never lasts beyond 30 seconds of the root's own process age (`session_discovery.hold_seconds`), and a root whose age cannot be read is not held. While Orca's first result is pending (`sources.orca.state` `waiting`, as at every start), every root of those agents is held, whatever its age, so a start shows no local row for an agent Orca is about to report; that wait lasts at most 30 seconds (`hold_seconds`) from the first tick that found the result pending, and a later pending period counts anew. No hold lasts for ever. So an agent in an Orca terminal does not appear first as a local row and then turn into an Orca row; the delay for a new agent outside Orca terminals is the 3-second settle time plus at most one tick.
2. **The agent's own evidence.** Claude Code's session record (`claude_session_file`) or a Codex rollout file held open for append (`codex_rollout_descriptor`), see [session observations](SESSION_OBSERVATIONS.md#local-session-sources). One session: `verified`, keyed by the session ID. Several sessions in one process, or two roots claiming one session: `ambiguous`, keyed by the tree.
3. **The process tree alone**, keyed by the root process instance, `unmapped`, with the reason `no_session_identity` or the reason the evidence was not usable.

A local row appears only once its root is 3 seconds old, for every agent. Recognised agent processes below a root are members of that root's row, counted in `nested_agents`, and have no row of their own. When a local tree contains the root of a verified Orca row, or a local root lies below one, both rows carry `nested_overlap`.

Local rows have every field of an Orca row, with these meanings:

| Field | Local row |
| --- | --- |
| `id` | `claude:<session ID>`, `codex:<thread ID>`, or `tree:<agent>:<32 hex digits>` from the root's process key. |
| `instance_key` | Always present: a digest of the boot ID, the root's process key, the row ID and the source. A new process instance gives a new key; so does a change of the row's identity. (Orca rows keep null unless verified.) |
| `agent` | `codex`, `claude`, `gemini`, `opencode`, `agy`, or `unknown` for a custom rule. |
| `name` | `<agent> <first 12 characters of the session ID>`, or `<agent> pid <PID>` without one. It never holds a path or a label. |
| `mapping_status` | `verified`, `ambiguous` or `unmapped`, as above. |
| `metrics` | Filled for every row whose tree is intact (not over the member limit, census complete), whatever the mapping status: `cpu_percent_one_core`, `cpu_percent_machine` (sums over the members), `memory_bytes` (RSS sum), `tasks` (threads), `processes` (members). The other metrics stay null; local rows have no storage rates. |
| `coverage`, `reasons` | Fixed sentences and codes, as on Orca rows. |

Additional fields, on local rows only unless noted:

| Field | Meaning |
| --- | --- |
| `source` | `orca` (Orca rows), `agent_file` (identity from the agent's evidence, verified or ambiguous) or `process_tree`. |
| `evidence` | Orca rows: the Orca mapping source (`orca_pane_and_procfs`, `orca_terminal_and_procfs`, `orca_metadata`). Local rows: `claude_session_file`, `codex_rollout_descriptor` or `process_tree`. |
| `root_pid` | The root process (Orca rows: verified rows only, else null). |
| `terminal` | `pts/N` or `tty...` of the root, or null. |
| `age_seconds` | Age of the root process, from the census clock, rounded to 0.1. |
| `nested_agents` | Recognised agent processes inside this tree. |
| `missing` | With metrics: members without `cpu_percent_one_core`, `memory_bytes` or `tasks`. A sum with a count above zero is a lower bound; `partial_baseline` says the same for CPU. Null without metrics. |
| `sessions_count` | Only with `multiple_sessions`: the number of sessions the process serves. |
| `labels` | Only when `--session-labels` is on and a value could be read: `directory` (the last component of the root's working directory) and `name` (the session name from Claude Code's record, verified rows only). Values are sanitised (printable, at most 64 bytes, no slash or backslash). Labels appear nowhere else: not in `id`, `name`, `reasons`, events or logs. Orca rows carry no labels. |

Local row reason codes add `no_session_identity`, `agent_file_settling`, `agent_file_stale`, `agent_file_unreadable`, `agent_file_unsupported` and `multiple_sessions` to the fixed set; `pid_namespace_mismatch`, `identity_conflict`, `nested_overlap`, `census_incomplete`, `member_limit`, `member_changed`, `partial_baseline` and `missing_counters` keep their meanings. Events for a local row are `info`, or `warning` when its reasons include a failure (`agent_file_unreadable`, `agent_file_unsupported`, `identity_conflict`, `census_incomplete`, `member_limit`, `missing_counters`).

With a local source on, `session_sampling` describes the merged session list: its `sequence` advances every tick, `interval_seconds` is the base interval, `status` is `ok` or `partial` while the local sources work (Orca absent is not a failure; Orca failing or out of date adds its warning), `error` when neither works, and `warnings` holds failure sentences only. `metadata_*` still describe Orca. Orca rows are included while the Orca source is `ok` or `partial`. Without a local source (`--discovery orca`, or `--session-sources orca`), `session_sampling` is the Orca source exactly as before. The 0.8.0 page shows local rows because of this; it labels the source line "Orca".

### Reported agent state

From 0.10.0 every session row, Orca's and local, has the key `agent_state`: what the agent reports about itself, as an object, or null.

| Field | Value |
| --- | --- |
| `state` | `busy`, `idle`, `background`, `waiting` or `other`, as in the next table. |
| `source` | `claude_session_file` (Claude Code's own session record) or `orca_agent_list` (Orca's list of agents). |
| `age_seconds` | How long the agent has reported this state, rounded to 0.1 and never negative. Null for Orca, which gives no time, and when the record's time is missing, malformed or in the future. |

| `state` | Claude Code's record says | Orca's list says | Meaning |
| --- | --- | --- | --- |
| `busy` | `busy` | `working` | The agent is working. For Claude Code this includes the session's background agents: the session reports `busy` while one of them runs. |
| `idle` | `idle` | `done` | The agent has nothing to do. |
| `background` | `shell` | | The agent's turn has ended, and commands it started still run. |
| `waiting` | `waiting` | `waiting` | The agent waits for its user. |
| `other` | any other text | any other text | A word this version does not know. The word itself is not passed on. |

**The state is reported by the agent and not checked.** The monitor cannot tell whether an agent that says `busy` makes progress. The state is a label: it never changes a row's identity, mapping status, reasons or measurements. The rules `waiting` and `finished` for [alerts](#alerts) are decided from it.

`agent_state` is null when:

- the row's identity is not `verified`: an ambiguous row, a process tree without a session identity, an Orca row with another mapping status;
- the agent's family has no source for it. For Codex, Gemini CLI, opencode and agents of custom rules no state is known outside Orca;
- Claude Code's record has no usable `status`: the field is missing or not a text;
- Orca calls the session inactive, or gives no state for it.

For a verified Orca row whose root is a `claude` process, the state comes from Claude Code's own record while the source `claude` is on, with its age, and the record is looked at in every sample. Without a usable record it is Orca's word, which is as old as the last Orca observation and the metadata behind it. A record that cannot be read leaves no reason on the row.

One pair of words is decided by time. When Orca's list says `waiting`, the record says `busy`, and that `busy` began before the list was fetched, the row shows Orca's `waiting`, with `source` `orca_agent_list` and no age. An agent can stand at a prompt while its record still says `busy`. A `busy` whose time is missing, malformed or in the future counts as older than the list. A `busy` that began with the list or after it is shown, because the prompt has been answered. If the answer leaves the record as it was, the row keeps `waiting` until the dashboard uses a newer list. Every other pair shows the record.

What was seen in use: with Claude Code 2.1.354, live sessions reported `busy`, `shell` and, while a question dialog was open, `waiting`. `idle` was not seen. It is taken from descriptions of the format. A wait of another kind, such as a request for a permission, was not seen either, so such a session may report something else.

### Session discovery

`session_discovery` is a top-level object in every frame:

| Field | Meaning |
| --- | --- |
| `status` | `waiting` before the first tick; `ok`; `partial` when `coverage` is not empty; `unavailable` when no session source works. Without a local source it is the Orca source's status. |
| `sources` | One object each for `orca`, `claude`, `codex` and `process_tree`: `enabled` (bool), `state` and `rows` (rows from that source). |
| `sources.*.state` | `disabled` (not in the active sources); `waiting` (first result pending); `working`; `idle` (enabled, but no agent root of that kind to consult for a local row; `claude` can read `idle` while the records of agents inside Orca are consulted for their [state](#reported-agent-state)); `absent` (Orca: the optional CLI is not installed; Claude: the configuration directory has no `sessions` directory; Codex: the Codex home directory does not exist; for Claude and Codex this is known once a root of that agent was looked up, so with no such root the state reads `idle`); `failing` (Orca: a probe failed, a configured CLI is missing, metadata is incomplete or expired; Claude or Codex: an evidence read failed or a record was unreadable or unsupported; any local source: no usable census). |
| `rows` | Number of session rows in the frame. |
| `roots` | Null without a local source. Otherwise counts of top-level agent roots in this tick: `seen` (found, before the cap), `shown` (with a local row), `orca` (left to an Orca row), `settling` (younger than 3 seconds), `held` (waiting for Orca), `hidden` (no session identity while `process-tree` is off), `truncated` (beyond the 64-row cap), `invalid` (an unusable root identity), `nested` (agent processes inside another root's tree) and `excluded` (agent processes outside the user scope or the monitor's PID namespace). |
| `labels` | The labels in effect. |
| `notes` | Neutral sentences: Orca not installed, waiting for Orca, and the counts of settling, held, hidden, nested and excluded roots, each grammatical for its count ("1 new agent process is settling; ..."). These notes are the place that states those counts. |
| `coverage` | Failure sentences (Orca's failure warnings and the local failures); the same sentences are in `session_sampling.warnings` and `sampling.warnings`. |
| `settle_seconds`, `hold_seconds` | Present whenever a local source is on: the settle time every local row waits for (3) and the longest hold of a root for Orca (30): in seconds of the root's process age while Orca works, and from the start of the wait while Orca's first result is pending. Clients use them in their sentences (and assume 3 and 30 when absent). |
| `failure_codes` | In every frame: the sorted list of row reason codes (on Orca and local rows) that this server counts as a failure (see [expected gaps and failures](#expected-gaps-and-failures)). A client shows a reason code it does not know as a failure exactly when it is listed; any other unknown code is neutral. It is a constant of the server, not a property of the frame. |

A client tells "Orca is not installed" (`state: absent`, a note, healthy frame) from "Orca is present and failing" (`state: failing`, a coverage sentence, partial frame) by `sources.orca.state`.

### Expected gaps and failures

From 0.9, an expected gap is reported as a count or a neutral note; only a real failure makes a status `partial` or adds a warning.

| Cause | Where | Before 0.9 | From 0.9 |
| --- | --- | --- | --- |
| Published process table at its 512-row cap; totals cover every sampled process | census `row_limit` | process `partial`, `truncated`, coverage "bounded sampling limit", header Partial | `ok`; `truncated` stays true; note "Showing N of M sampled processes; the totals cover all of them."; `expected_gaps.not_returned` |
| A process exited during the scan | census `process_changed` | `partial`, "A complete process census was unavailable." | `ok`; note "Some processes exited during the scan."; `expected_gaps.exited_during_scan` |
| Readings the kernel withholds from this user: executable and namespace links, storage counters of a process the user may not trace, arguments of another user's process, a name that is not text | row gaps `exe_unavailable`, `namespace_unavailable`, `read_bytes_unavailable`, `write_bytes_unavailable`, `argv_unavailable`, `comm_unavailable` | `partial`, header Partial | `ok`; the row keeps its coverage sentence; note "N listed processes have readings that the kernel does not let this user read."; `expected_gaps.readings_withheld` |
| A first CPU interval | row gaps `baseline`, `instance_changed`, `*_baseline_missing` | `ok` for `baseline`; `partial` for `instance_changed` and `*_baseline_missing` | `ok`; note and `expected_gaps.rate_pending` |
| PID listing cap (4,096) or directory budget | `pid_limit`, `directory_limit` | `partial` | `partial` (failure) |
| A process file that should have been readable | `process_unreadable` | `partial` | `partial` (failure) |
| Missing RSS, thread or CPU counters, counter resets, clock problems, rule ID limit, unknown issue codes | row and census codes | `partial` | `partial` (failure) |
| Invalid or duplicate process identities omitted | dashboard | `partial` | `partial` (failure) |
| Late sampler | dashboard | `error` | `error` (failure) |
| Orca CLI not installed (no `--orca-cli`; any discovery mode) | Orca source | auto: session_sampling `unavailable`, warning filtered; `--discovery orca`: warning, `partial` | note; `sources.orca.state: absent`; with local sources session_sampling `ok`; Orca the only source: `session_discovery.status` `unavailable`, no warning |
| Configured Orca CLI missing, probe failed, metadata incomplete or expired | Orca source | warning, `partial` | warning, `partial`; `state: failing` |
| Orca metadata out of date (older than twice its interval) | Orca source | warning, `partial` | warning, `partial`; `state: working` |
| Orca rows with only expected reasons (`metadata_stale`, `cpu_baseline`, `no_local_root`, `terminal_inactive`, `nested_overlap`, `membership_changed`, `instance_changed`, ...) | Orca `coverage.partial` | warning "Session observations are incomplete.", `partial` | `ok` |
| Orca rows with a failure reason (`metadata_incomplete`, `identity_conflict`, `multiple_roots`, `unreadable_identity`, `census_incomplete`, `boot_unavailable`, `member_limit`, `missing_counters`, `cpu_reset`, `invalid_interval`, `cpu_count_unavailable`) or diagnostic warnings | Orca observation | warning, `partial` | warning, `partial` |
| Orca's local census incomplete, no row needs it | Orca `census_complete` | warning "A complete local process census was unavailable." | no warning; only with a verified row or a `census_incomplete` / `unreadable_identity` reason |
| Local root settling, held for Orca, hidden, nested, excluded; no session identity; stale or foreign-namespace record; several sessions | local sources | (new) | notes and counts; row reasons; `ok` |
| No usable census, census incomplete, row limit, member limit of a tree not left to Orca (a claimed tree's limit is on its Orca row), evidence read failed, invalid root, unreadable or unsupported record, identity conflict, missing counters | local sources | (new) | failure sentence in `session_discovery.coverage`, `session_sampling.warnings` and `sampling.warnings`; `partial` (`error` for session_sampling when no source works) |

`process_discovery.notes` holds the neutral sentences and `process_discovery.expected_gaps` the counts (`not_returned`, `exited_during_scan`, `readings_withheld`, `rate_pending`); `expected_gaps` is null for a census snapshot without issue codes, which keeps the earlier rule.

## Scope and units

* **Host** shows Linux-visible logical CPUs, CPU usage across all cores, memory and swap in bytes. Shared GPU rows represent device readings only. Missing device data gives an empty list or nulls. No GPU ownership, individual VRAM usage or hard GPU limits are inferred.
* **Aggregate** shows the shared slice when the accepted job probe returns an available sample. An absent or inaccessible slice gives `null`. This scope already includes its controlled children.
* **Controlled jobs** use generated job IDs. `session_id` is a validated user declaration. `memory_bytes` is the cgroup charge, `tasks` includes threads, and `memory_peak_bytes` is the kernel high-water mark. `live_kernel` identifies the cgroup's current local limits. A tighter ancestor may constrain it further. `verified_receipt` requires matching start and receipt evidence, a verified invocation and recorded kernel file values. Requested settings alone never fill the limit fields.
* **Completed jobs** retain verified historical counters, kernel peak and known outcome. The last available counters can precede exit. Current CPU rate, memory, swap and task readings stay null. A launch failure can have a recorded outcome without a verified invocation.
* **Observed sessions** (Orca rows; [local rows](#local-session-rows) differ where stated there) use the accepted mapping status and instance key. Treat a changed instance as a new baseline. `coverage` holds up to six fixed sentences; `reasons` lists the codes behind them, only from a fixed set (`cpu_baseline`, `membership_changed`, `member_changed`, `cpu_reset`, `cpu_count_unavailable`, `instance_changed`, `partial_baseline`, `missing_counters`, `nested_overlap`, `member_limit`, `metadata_incomplete`, `census_incomplete`, `no_local_root`, `identity_conflict`, `unreadable_identity`, `terminal_inactive`, `pid_namespace_mismatch`, `metadata_stale`), each at most once and never cut. Branch on `reasons`, not on the sentences; older servers omit the field. `memory_bytes` is the sampled sum of process RSS, `tasks` is the thread count and `processes` counts sampled processes. Inclusive trees and shared pages can overlap. The session probe measures CPU intervals and supplies no cumulative CPU total. Unverified mappings have no measurements. Incomplete census coverage can coexist with a verified local tree. [Session observations](SESSION_OBSERVATIONS.md) explains these boundaries.

* **Individual processes** read one Linux process each without recursively summing descendants. Rows carry `id=process:PID`, `instance_key`, numeric `pid`, `ppid`, `uid`, sanitized `name`, `agent_label`, `recognition_status`, `recognition_source`, `control_mode=observe_only`, `metrics` and `coverage`. A rule label is a candidate identity, not proof of a model or session. CPU, RSS and thread measurements describe this process. `memory_bytes` is RSS, `tasks` counts threads and `processes` is one. Read/write rates are storage bytes per second, not network traffic. Linux `/proc/PID/io` can include children after they have been waited for, overlapping their earlier rows. No limits or per-process GPU charges are supplied.

Never sum individual processes with observed trees, controlled jobs or the shared slice: those scopes can overlap, and process RSS can share pages. One logical CPU at full use is 100 in `cpu_percent_one_core`, which may exceed 100. `cpu_percent_machine` uses the logical CPU count. Host CPU uses its own whole-machine observation. A missing baseline, changed identity or reset can leave interval CPU unknown. The job probe can use an earlier recorded sample for its first interval.

`process_discovery` contains `mode`, `scope`, `status` (`disabled`, `ok`, `partial` or `unavailable`), `total_seen`, `sampled`, `returned`, `truncated`, fixed `coverage` messages (failures), and from 0.9 `notes` and `expected_gaps` (expected gaps, see [statuses](#expected-gaps-and-failures)). The backend opens at most 4,096 candidate PID directories and retains at most 512 rows. Matched, then ambiguous candidates come first. Of the remaining rows, half go to the highest CPU rates, a quarter to the largest RSS, an eighth to the highest storage rates and the rest to the lowest PIDs. Unknown values rank last, and ties go to the lower PID. This can still omit busy processes; `omitted` below sums the sampled processes that were left out. Caps, inaccessible files and incomplete censuses are reported. The dashboard omits every duplicate PID or instance claim. Connect process history only across consecutive samples with the same non-null instance key, and break lines at missing values or gaps. A PID alone is not an identity. Failed process probes clear that source's baseline and rows; other sources can continue.

`process_discovery.totals` covers every sampled process and `process_discovery.omitted` the sampled processes that are not among the returned rows. Both are null when the source provides no sums. Each contains `count`, `cpu_percent_one_core`, `memory_bytes` (RSS), `tasks` (threads) and `missing` with the same three metric names. A sum adds the values that exist, and `missing` counts the processes without one: a process seen for the first time has no CPU rate yet, so on a machine with process churn the CPU `missing` count is usually above zero. Show a sum whose `missing` count is above zero as a lower bound ("at least"), never as a complete figure. A sum is null only when none of the counted processes has the value, and 0 when `count` is 0. Shared pages make the RSS sum an upper bound on memory actually in use.

Before applying the 64-job display cap or filtering IDs, the dashboard checks all receipts in the snapshot using the [session report consistency rules](SESSION_RECORDS.md#reading-the-job-accounting). Conflicting claims for one invocation, overlapping reuse of a service on the same boot, or missing times that prevent distinguishing reuse make the affected records inconsistent. Even a hidden or unassigned record can invalidate a displayed one. If the store-wide check fails, the dashboard withholds historical results and continues to show independently measured live data.

The dashboard then checks each recorded start and receipt against the service name generated for that job ID and the exact cgroup path under the local user's controlled slice. The recorded job and slice invocation IDs must each contain 32 lowercase hexadecimal digits. This checks historical evidence without querying a running service. Inconsistent rows have `record_consistent: false`, no outcome, no measurements and no verified limits. A copy bearing another job's service identity fails this check even when the receipts otherwise agree. Coverage notes flag matching copies and nested charges that the session report excludes from totals.

Cumulative CPU usage and throttling time are seconds. `throttled_periods` and `oom_kills` come from kernel counters. Live monitoring leaves `pids_limit_hits` null even at the task limit. The separate task-limit test reads `pids.events` for its own job. A null measurement is unknown. A measured zero, including zero allowed swap, stays zero.

## Shared GPU devices

`host.gpu.devices` describes the [last GPU result](#gpu-source-metadata) published with this frame. A successful probe can supply rows even with no sessions or jobs. A failed attempt and the wait that follows leave the device list empty. These readings can include work outside WSL. Neither job nor session metrics acquire GPU charges. The dashboard skips the NVIDIA compute-process query and never exports raw GPU UUIDs, compute-process rows or driver diagnostics.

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

An unsupported optional sensor may be null in an otherwise `ok` frame, including when the driver only supports the original query. Missing base readings, unidentified devices, omitted rows or a failed device probe produce warnings and partial coverage. While a timed-out GPU probe is pending, other host and job readings can continue. A new driver query must wait for both the retry deadline and confirmed exit of the preceding probe. Empty process data provides no evidence of ownership or inactivity. See [NVIDIA telemetry](MONITOR.md#nvidia-telemetry) for the driver queries, fallback and measurement boundaries.

## Alerts

From 0.10.0 the server decides, from each sample, when an alert begins and when it ends, and every frame carries the result in the top-level key `alerts`. A client shows or announces them; the server only prints one line in its terminal, local time and sentence, when an alert begins, and drops the line if the terminal has no room for it. The exception is a terminal of another user, as after `su`: the server cannot open it anew, and if nobody reads it until it is full, the dashboard can stop until somebody does. There is no reminder: an alert is one begin and one end.

| Field in `alerts` | Meaning |
| --- | --- |
| `status` | `on`, or `off` with `--alerts off`. When off, the three lists are empty and nothing is evaluated. |
| `run` | A text that is new for every start of the server. Alert IDs count within a run. |
| `rules` | The rules that are on, each with `rule`, `limit` (a number or null), `unit` (`percent`, `bytes` or null) and `seconds` (a number or null). |
| `active` | The alerts that have not ended, oldest first. At most 64: when more have not ended, the 64 that began last. One that is left out still ends as usual and is then in `recent`. |
| `recent` | The alerts that have ended, the last to end first, at most 64. |

| Field of an alert | Meaning |
| --- | --- |
| `id` | An integer from 1, higher for every alert that begins in this run. |
| `rule` | The rule's name, as below. |
| `scope`, `scope_id` | `session` with the `id` of the session row, `job` with the job's `id`, or `host` with null. The row can be gone while its alert is still listed. The `scope_id` of an active alert changes when its agent goes on under another row: tell alerts apart by `id`. |
| `started_utc`, `ended_utc` | The time of the sample in which it began and ended. That is the `timestamp_utc` of the sample's frame, except after a failed sample: its frame keeps the earlier `timestamp_utc`, and these times are later. `ended_utc` is null while it is active. |
| `value`, `limit` | The reading that began it and the rule's limit, in the rule's unit. Both are null for `waiting`, `finished` and `job`. |
| `repeat` | True when the same rule on the same scope had ended at most 60 seconds before. The page lists such an alert and raises no notification for it, except for `waiting`: it closes a "waiting" notification when its alert ends, so the next wait needs one of its own. In two cases an alert that comes back within 60 seconds is not marked: its agent was neither busy nor waiting when its row's `id` changed, or the alert had ended after 60 seconds without a reading and the agent comes back under another row. |
| `message` | One sentence, as below. |

A published alert is never changed in place: when it ends it moves from `active` to `recent` with the same `id`. `finished` and `job` alerts end as they begin and are only ever in `recent`.

### Alert rules

`--alert NAME=VALUE` sets one rule. Repeat it for more; the last one for a name wins. `NAME=off` turns a rule off. `--alerts off` turns alerts off, whatever `--alert` says. Anything else ends with exit status 2 and a message that names the option. The start-up output names the rules in effect, for example `Alerts: waiting 15 s, finished 60 s, job, memory 90% for 60 s`.

| `NAME` | `VALUE` | Default | The alert begins when | `message` |
| --- | --- | --- | --- | --- |
| `waiting` | `SECONDS` | `15` | an agent has reported `waiting` for that long. | `claude f49729d1 (pts/3) is waiting for you.` |
| `finished` | `SECONDS` | `60` | an agent that was `busy` for at least that long reports `idle` or `background`. | `claude f49729d1 (pts/3) has finished its turn.` |
| `job` | `on` | `on` | a controlled job failed, timed out, was stopped for memory, could not be started, or has a record that contradicts itself. | `A controlled job failed.`, `A controlled job timed out.`, `A controlled job was stopped for memory.`, `A controlled job could not be started.` or `The record of a controlled job contradicts itself.` |
| `memory` | `PERCENT[/SECONDS]` | `90/60` | the machine's memory in use (total less available) was at or above the limit for that long. | `The machine is short of memory.` |
| `swap` | `PERCENT[/SECONDS]` | `off` | the same for swap in use. | `The machine is short of swap.` |
| `session-memory` | `MIB[/SECONDS]` | `off` | one session row's `metrics.memory_bytes` was at or above the limit for that long. | `claude f49729d1 (pts/3) has reached the memory limit set for alerts.` |
| `gpu-memory` | `PERCENT[/SECONDS]` | `off` | one GPU's memory in use was at or above the limit for that long. Its scope is `host`. | `A GPU is short of memory.` |

`SECONDS` is a number from 0.1 to 31,536,000, and `/SECONDS` is 60 when left out. `PERCENT` is an integer from 1 to 100. `MIB` is an integer from 16 to 1,073,741,824, as for `--memory-mib`; the frame gives the limit in bytes.

A sentence holds the fixed words above and, for a session, the agent's family (`codex`, `claude`, `gemini`, `opencode` or `agy`, otherwise `An agent`), the first eight characters of its session ID and its terminal. What is not known is left out; Orca's rows carry no terminal. A session name, a folder or any other text of the user or the agent never gets into one.

How a rule is judged:

- `waiting` counts from the time the agent gives for its state (`agent_state.age_seconds`), so a dashboard that starts late alerts in its first sample. A state without a time, as from Orca, counts from the first sample that showed it. It is one alert for as long as the row says `waiting`, also when another source reports it.
- **A new wait is a new alert**, also when the agent was answered and waits again between two samples. The server sees it by the agent's own time: when the state began more than 1 second later than the wait it knew, the first alert ends in that frame, and the new wait gets its own once it has lasted long enough. A `waiting` without a time, as from Orca, cannot show this: two waits close together can then count as one.
- **One agent is one process, whatever row shows it.** A Claude agent inside Orca is the row `orca:ID` while Orca gives a usable list and `claude:ID` while it does not, and a row `terminal:ID` can become `orca:ID`. When a row is new, and the only row that has gone and had its `root_pid` is of the same agent family, everything goes on under the new row: the turn, the wait and the active alert, which keeps its `id`, `started_utc` and `message`. Two agents of one family that get the same process ID within a minute can therefore be taken for one.
- `finished` needs a `busy` that this run of the server saw, and the state after it from the same source and the same process. An agent first seen `idle` gives none, nor does `busy` followed by `waiting`.
- A number rule needs every reading of its time at or above the limit, and ends below 95% of it. A value that stays near the limit is one alert.
- A missing reading neither begins nor ends an alert. After 60 seconds without a reading it ends. When a session row disappears although its source works, its alerts end at once, unless its agent goes on under another row.
- `job` needs a failure that is new to this run of the server. Either the server saw the job in another status before, or the job was created after the last listing of the jobs that succeeded, as when it starts and fails between two samples. For a job that fails its status decides, not whether the frame has an event for it. For a kill for memory in a job that runs on the event decides: if the listing fails in that sample, no alert comes for the kill. So a job that had failed before the server started gives no alert, nor does an old record that moves into the list of 64 jobs. A record without a usable creation time counts as old. One that could not be checked (`record_consistent` null) says nothing either way.
- A row whose `agent_state` is null never matches `waiting` or `finished`.

Each begin and each end is also an [event](#retention-and-events) of kind `alert`: the sentence, or the sentence after `Ended: `. An alert that ends as it begins makes one event. The severity is `error` for `job`, `info` for `finished` and for every end, and `warning` for the others. The `scope_id` of an event about the machine or a GPU is `host`.

### What an alert cannot promise

- **It is as late as the sample that finds it.** With somebody looking that is one `--interval`. While the server is idle, two things bring a sample before the idle interval is over, as long as `waiting` or `finished` is on. Once per `--interval` the server looks whether the record of a Claude session that it knows has changed (one `stat` for each, nothing is opened) and then samples at once, at most once in 10 seconds; and it samples when a pending alert can begin. The server stays idle all the while.
- **While nobody looks, the other changes wait for the idle sample.** A `memory`, `swap`, `gpu-memory` or `session-memory` alert, a failed job and a session that has just started can be one idle interval late, 40 seconds by default. A state that only Orca knows can be later still, see the next point. A value that rises above a limit and falls again between two samples is not seen.
- **A `waiting` from Orca's list is as old as that list.** It can begin up to about half a minute late while somebody looks. While nobody does, the server fetches the list at every second idle sample and uses it at the next one, so with the defaults it can begin up to about two minutes late. A prompt that was answered can keep its alert until the next list is used, unless the agent's own record shows the answer: about 36 seconds while somebody looks, up to about two minutes while nobody does.
- **A wait that only Orca's list reports can end while that list fails.** If the agent's own record says something else, such as `busy`, the row shows that and the alert ends. With the list the wait comes back as another alert, a `repeat` if that is within 60 seconds. An agent without a record of its state, such as Codex, has no state meanwhile: its alert stays for up to 60 seconds and goes on if the list is back by then. After that it ends, and the wait comes back as a new alert.
- **An agent without a row cannot wait.** When its process has no row at all in a frame although the sources work, its alert ends. If the row comes back and still says `waiting`, that is another alert.
- **A new wait can count as the one before it** when it begins within one sample of a sleep of the machine, or after the clock of the machine was set back. The old alert then stays active for it.
- **The state is the agent's own word.** An agent that reports nothing, or reports `busy` at a prompt without Orca saying `waiting`, gives no `waiting` alert. See [reported agent state](#reported-agent-state). `finished` says that a turn ended, not that the work succeeded, and the turn need not be one that the user started.
- **A `job` alert needs the job in the list.** A job that is outside the 64 listed jobs when it ends gives none. If the server saw it running and it comes back into the list later, its alert comes then. A job that fails while the listing of jobs fails alerts with the next listing that succeeds.
- **Nothing is kept across a restart.** A new run has no alerts, a new `run` and IDs from 1. A wait that still goes on is a new alert there.
- **The evaluation can fail.** The frame then carries the last `alerts` again, and `sampling` has the warning `Alert evaluation failed.` The other readings go on.

## Retention and events

Each dashboard sampler can keep up to 128 [completed event summaries](RECORDS.md#completed-job-history-in-the-dashboard) with a 4 MiB budget for summaries and keys. It validates the current event bytes on each reuse. Live jobs can [share manager and ancestor checks](MONITOR.md#observing-several-live-jobs) for one snapshot. Each job still needs its own current identity and counter checks. Neither optimization changes stored logs, writer behavior, retention limits or control decisions.

The server retains the latest frame, the last GPU and Orca results, bounded probe baselines and up to 96 events in memory. The browser holds up to 180 frames, including while live chart drawing is deferred. Cached sessions do not generate new observation events. At most 64 jobs are projected, prioritizing running and stopping jobs and then recent history. Host output is capped at 16 GPU rows. Session discovery already limits observations to 64 rows and 1,024 total members. Duplicate session keys are omitted. Truncation is reported. The existing job probe still scans its store before projection, so a large history or a held record lock can delay a frame.

Events are ordered oldest first. IDs are unique within a server run. UTC timestamps identify the observing frame. Job and session status changes, first sightings after startup and session instance changes describe what the probes saw. Local rows take part from 0.9 (see [local session rows](#local-session-rows) for their severities). A failed job listing breaks the comparison. The next successful listing establishes a new baseline without reporting all the recovered jobs as new. Individual process changes do not generate controller events. The begin and the end of an [alert](#alerts) are events of kind `alert`. A disappearance cannot prove an exit.

Positive changes in throttled periods or OOM kills require two consecutive live readings with the same boot, cgroup path and device/inode identity, and increasing sample time. Initial totals, resets and final receipts create no counter deltas. A job and its parent slice may both report an increase. This bounded history can miss short-lived activity.
