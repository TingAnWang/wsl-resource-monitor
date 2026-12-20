# Reading WSL resource measurements

Run from the extracted release directory in WSL, or substitute your installed executable path. Choose the scope first.

| Scope | Commands | What gets measured |
| --- | --- | --- |
| Individual processes | `processes status`, `processes monitor` | Per-process CPU, sampled RSS, threads and storage read/write rates where available |
| Orca sessions | `sessions status`, `sessions monitor` | Inclusive observations of mapped local agent trees |
| Controlled jobs | `status`, `monitor` | Host resources and the job cgroups recorded by the launcher |

For [individual processes](PROCESSES.md), repeated samples let you compare CPU and storage I/O rates. A first reading lacks the earlier counters needed for a rate. Read and write rates describe the process counters available in Linux. They cannot establish physical disk utilization. Per-process RSS can count shared pages more than once. An [Orca tree](SESSION_OBSERVATIONS.md) can overlap those processes and a job cgroup. Avoid adding the three views together.

## Host and controlled-job snapshots

The following commands inspect capabilities, the host and known jobs without changing limits.

```sh
bin/wsl-resource doctor --json
bin/wsl-resource status
bin/wsl-resource monitor --interval 2 --duration 10 --json
```

Each JSON observation includes `host`, `jobs` and, when available, the shared `aggregate` slice. The monitor prints one JSON object per line. Check each job's `status` before interpreting its `sample`. For a completed run, the latest sample is historical. The receipt records the outcome and the launcher's verified limits.

**A question mark in the table or `null` in JSON means unknown.** Look at the nearest `reasons` map for the affected field. Job samples also expose this map as `unavailable` for the event report. An inaccessible or removed cgroup gives `available: false` and a reason for the whole sample. A readable cgroup can still have missing counters. A reported zero is distinct from an unavailable reading.

### Observing several live jobs

In one `status`, `monitor` or dashboard snapshot, the observer checks the service and its shared slice with systemd **before and after** reading counters, even for one job. For several jobs, it can query up to 32 exact service names and their shared slice together, share common ancestor limit reads and recheck those limits before returning. A single job reads its own full hierarchy. No manager reply, open cgroup directory or shared limit reading carries into the next snapshot.

Each job still needs a matching boot, unit, invocation, slice, cgroup path and inode. The observer reads usage, event counters and local limits separately for each job. If a service exits or changes identity, do not interpret its last sample as current. A change of local boot during observation, an ambiguous manager reply or a failed shared hierarchy check can withhold all live job readings and the aggregate for that snapshot. The checks span time and cannot detect every transient change.

Each observer process allows one systemd query client at a time for these checks. If a read fails, it will start another client only after confirming the previous client has exited and its output pipe is closed. While cleanup is pending, live verification can be unavailable. The observer never substitutes an earlier reply.

The observer has no authority to launch, stop or cancel a job. Those operations perform their own checks. The CLI reads completed records afresh, even in a `monitor` loop. The dashboard can [reuse a validated event summary](RECORDS.md#completed-job-history-in-the-dashboard). Both paths still check current records.

## Job values

| Table | Job sample | Interpretation |
| --- | --- | --- |
| CPU%/1 | `cpu_percent_one_core` | 100% means one logical CPU busy throughout the interval. Parallel workers can exceed 100%. |
| RAM MiB | `memory_current_bytes` | Current memory charged to the cgroup and descendants, including accounted file cache and kernel allocations. This differs from summed process RSS. |
| PEAK | `memory_peak_bytes` | Kernel high-water mark from `memory.peak`, shown in MiB. The monitor never resets it. |
| SWAP | `swap_current_bytes` | Current swap charge in MiB, tracked separately from RAM. |
| TASKS | `tasks_current` | `pids.current` counts tasks, including individual threads. |
| OOM KILLS | `memory_events.oom_kill` | Cumulative processes killed by an out-of-memory killer. `oom` counts OOM events and `oom_group_kill` counts group kills when available. |
| THROTTLES | `cpu_stat.nr_throttled` | Cumulative throttling count for this group's CPU bandwidth limit. Inspect `throttled_usec`, `nr_periods` and the aggregate's own counters for context. |

The counters come from the [Linux cgroup v2 interfaces](https://docs.kernel.org/admin-guide/cgroup-v2.html). A parent can throttle a job without increasing the job's own throttle count. An OOM kill counter alone cannot establish the job's exit cause. Short bursts and final events can occur after the last sample, before systemd removes the cgroup. A maximum over periodic readings covers only those observations.

### Usage, limits and identity

`sample_job(cgroup_path, previous=None, *, include_gpu=False)` reads the cgroup once. Supply its preceding snapshot to compute an interval. The CPU calculation uses `100 × Δusage_usec × 1,000 / Δmonotonic_ns`. For example, 750,000 microseconds consumed in half a second gives 150%. A first reading, reset, missing counter, invalid interval, changed boot, or changed cgroup path or device/inode identity leaves the rate unknown. UTC timestamps are for correlation. CPU timing uses the monotonic clock.

The sampler accepts a hierarchy-relative path, a systemd path such as `/user.slice/…`, or a full directory path beneath `/sys/fs/cgroup`. Each directory is opened relative to its parent. Traversal and symlinks, including symlinked counter files, are rejected. This protects reads and avoids joining samples from different groups. The launcher checks unit ownership separately. Reads across several files are sequential, so values can change within one snapshot.

The manifest holds the requested budget. In a live sample, `local_limits` reports the group's current settings. `effective_limits` takes the tightest observed bound at each level from that group through its visible non-root ancestors.

| Field | Kernel setting |
| --- | --- |
| `cpu_percent` | `100 × quota / period` from `cpu.max` |
| `memory_max_bytes` | `memory.max` |
| `memory_swap_max_bytes` | `memory.swap.max` |
| `tasks_max` | `pids.max` |

The literal `"max"` means no finite bound from that setting. An unreadable level makes the corresponding effective value unknown. Ancestor budgets are shared with siblings. These ceilings do not reserve capacity or predict scheduling, available CPUs, memory pressure or remaining headroom. See [systemd resource control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html) for unit settings and accounting.

## Host and Windows boundaries

`probe_host()` reads the Linux view. On WSL 2 the VM's processors, memory and swap can be configured across distributions in [Windows WSL settings](https://learn.microsoft.com/en-us/windows/wsl/wsl-config). Linux `MemAvailable` estimates memory available to the guest. Windows Task Manager measures a different scope.

Host `cpu_percent_all_cores` uses two [aggregate /proc/stat readings](https://docs.kernel.org/filesystems/proc.html) over a short window of at least 50 ms that overlaps the other probes. It divides busy ticks by all elapsed ticks, excluding idle, I/O wait and stolen time from busy ticks. Guest ticks already counted in user time are counted once. A decreasing tick counter or empty interval invalidates the result. The host rate and job rates have different denominators and sampling windows. Host `tasks_current` uses the total scheduling entities in [proc_loadavg(5)](https://man7.org/linux/man-pages/man5/proc_loadavg.5.html).

Job accounting follows Linux cgroup membership. Existing Orca sessions, provider-side computation, separate systemd units, external Docker daemons and [Windows programs launched through interop](https://learn.microsoft.com/en-us/windows/wsl/filesystems#run-windows-tools-from-linux) can fall outside a wrapped job.

## NVIDIA telemetry

Only the dashboard [waits longer between attempts after repeated failures](DASHBOARD.md#when-gpu-or-orca-readings-fail). A skipped attempt supplies no device sample. CPU and process readings can still update. The ordinary CLI and job probes retain their own query and timeout behavior.

The host probe looks for `nvidia-smi` in `/usr/lib/wsl/lib`, `/usr/bin` and `/usr/local/bin`. The regular CLI host snapshot normally makes a read-only device query and a compute-process query. The dashboard requests only shared device telemetry and skips the compute-process query. Python callers of `probe_host()` can opt out of the process query with `include_gpu_processes=False`. The [NVIDIA SMI reference](https://docs.nvidia.com/deploy/nvidia-smi/index.html) describes device utilization, memory and power reporting.

| Field on each `host.gpu.devices` row | Meaning |
| --- | --- |
| `index`, `name`, `gpu_uuid` | Driver label, model and validated driver UUID. Index and order may change. The dashboard replaces the UUID with an [opaque key](DASHBOARD_API.md#shared-gpu-devices). |
| `memory_total_bytes`, `memory_used_bytes` | Device VRAM capacity and used VRAM, converted from MiB to bytes. |
| `utilization_percent` | Fraction of the driver's sample window with GPU kernels executing, as a percentage. |
| `memory_utilization_percent` | Percentage of that sample window with device memory reads or writes. A device can have allocated VRAM and zero memory-interface activity. |
| `temperature_celsius` | Driver-reported GPU temperature in degrees Celsius. |
| `power_draw_watts`, `power_limit_watts` | Driver-reported power draw and device power setting in watts. The readings can include decimals. They do not establish a job's energy cost. WSL Resource Monitor does not enforce device power limits. |

The **CLI** allows one second by default for each stage, including any wait for cleanup. A device timeout or busy probe skips the process query. A slow response can therefore miss the CLI deadline and still succeed in the dashboard.

The **dashboard** runs one device query at a time on a background worker with a five-second budget. Host and process readings continue to update. The first pending query has no measurement. Later queries leave the last completed result visible with its original query-start time. Its age includes collection time. The next dashboard cycle and browser poll can add delay. A failed result clears the current readings. See [GPU history](DASHBOARD.md#gpu-history) for how the chart distinguishes new observations from repeated ones.

Both clients request the four extra sensors with the six original fields. If the command exits unsuccessfully, they can retry the original fields once within the remaining device budget. They never join separate device queries by index.

On timeout or interruption the monitor tries to stop only its own child and closes its output pipe. The same monitor process blocks another query until it confirms both exit and pipe closure. On each sampling cycle, including during retry delays, the dashboard checks whether cleanup has finished and moves on without waiting. The CLI can use one background thread to wait up to a second for exit, then check again on a later observation.

In CLI JSON, look in the device row's `reasons` for missing fields and in `host.gpu.reasons` for query failures. Unsupported markers such as `[N/A]` and malformed sensor values yield null for the affected fields. A short optional suffix leaves all four extras unknown because their alignment is uncertain. The parser accepts integer percentages from 0 through 100, integer temperatures from 0 through 255 °C, and nonnegative decimal watts within the [NVML unsigned milliwatt range](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceQueries.html). These are input checks. They say nothing about safe operating temperatures or device policy.

`host.gpu.processes` contains driver-reported GPU UUIDs, PIDs and memory readings when available. Empty output leaves the list unknown. [NVIDIA's WSL guide](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) describes limited utilization and active-process reporting. [Windows WDDM](https://docs.nvidia.com/deploy/nvidia-smi/index.html#processes) can obscure process memory. The dashboard excludes driver process rows entirely.

`sample_job(..., include_gpu=True)` keeps the original shared device context. `gpu.job_memory_used_bytes` remains unknown. The monitor never joins driver PIDs to Linux jobs or sessions. Local device activity can include work outside WSL and cannot measure provider-side computation. Cooperative GPU visibility provides no hard GPU or VRAM quota.
