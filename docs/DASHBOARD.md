# WSL Resource Monitor dashboard

After [installing WSL Resource Monitor](INSTALL_WSL.md), start the dashboard in a WSL terminal. For a custom prefix, use the executable path printed by the installer.

```sh
"$HOME/.local/bin/wsl-resource" dashboard
```

Open the complete link printed in that terminal. The dashboard uses port 8765 by default. Choose another with `--port 8766` or a free port with `--port 0`. It serves only on your machine's loopback address. Keep the printed link private because its fragment supplies the browser's access token. Each server restart prints a new link.

The monitor runs until you press Ctrl-C in its terminal. Closing a browser tab does not stop it. Stopping the dashboard leaves agents and controlled jobs running. It installs no startup service and does not save observations automatically. For saved session history, use the existing `sessions monitor --record` command separately.

## Overall WSL usage

In **Live**, start with **Overall WSL usage** to see how busy WSL is before selecting a workload. The three charts use the same Linux kernel samples as the host cards. They include agents and other Linux activity, even with no jobs running or no row selected. Searching, filtering, changing pages or selecting a workload leaves these totals unchanged. The dashboard never adds overlapping process, session and job rows to calculate them.

| Chart | How to read it |
| --- | --- |
| **CPU** | Busy time across all logical CPUs visible to WSL. One busy CPU on an otherwise idle eight-CPU system accounts for about 12.5% overall. The same workload can show 100% under **CPU / core**. |
| **RAM used** | Total RAM minus the kernel's estimate of available memory (`MemTotal − MemAvailable`). |
| **Swap used** | Total swap minus free swap (`SwapTotal − SwapFree`). Zero capacity with zero free swap means **No swap configured**. |

These totals describe the WSL kernel's view. Windows application CPU and RAM usage fall outside it. Capacities describe the resources visible to Linux. For a job's enforced limits, inspect the job itself.

To compare a spike with a workload, select the row and move the **Inspect** slider beside the overall charts. The overall, **Shared GPU** and workload inspectors pause together at the same sample. You can also use **Pause** or **Pause view**, then move any of the three sliders. Compare the sample times and readings, allowing for different measurement windows. **Resume** or **Resume view** returns all three to the newest sample. **Hide charts** collapses just the overall charts.

Sampling continues while paused. The browser keeps up to 180 live samples, including the paused sample. Older readings can expire. A measured zero stays zero. Missing or invalid readings appear as gaps or dashes, and a capacity change breaks the affected line. If sampling fails, the last readings can stay visible. Check sample age and health. The next fresh sample starts a new segment. Repeated polls of the same sample add no points.

## Find a busy process

The default **Live** view can inspect individual Linux processes without Orca. It starts with your Linux user. The dashboard is read-only. It cannot stop existing processes, change their priorities or put them under new limits.

1. Under **Workloads**, choose **Processes**. Wait for two comparable samples before interpreting CPU or storage rates. A dash indicates an unavailable measurement. A measured zero appears as zero.
2. Sort by **CPU / core**, **RSS**, **Read rate** or **Write rate**. Select **High first** or **Low first** to reverse the order. Missing values sort last in both directions.
3. Search by part of a task name or candidate label, ignoring case, or enter an exact numeric PID. **Agents only** keeps processes with a single matching agent rule. Multiple matches are ambiguous. A label suggests a candidate and cannot verify provider identity, model, ownership or permission to manage it.
4. Select a row to inspect CPU, resident memory, storage reads and writes, thread count, parent PID and Linux user ID.
5. Use **Prev** and **Next** to browse 25 rows at a time. Sorting and search cover the entire returned sample. If the selected process moves to another page, **Show selected** locates it.

CPU, RSS and thread count describe the selected process. The monitor does not recursively sum its children. Storage rates come from Linux `/proc/PID/io` byte counters and can differ from physical disk activity. After a parent waits for a child, Linux can include the child’s I/O in the parent’s counters. Adding the parent’s readings to earlier readings from the child’s row can count the same bytes twice.

The scope line reports how many processes the probe saw, sampled and returned. The probe inspects at most 4,096 candidates and returns at most 512 rows. Check coverage notes for unreadable counters, a partial census or truncation. An absent process may have exited or fallen outside a sample.

If the recorded identity changes for a PID, the inspector keeps the histories separate. Linux may have reused the PID, or the monitor’s access to namespace information may have changed. Select the current row to inspect its readings.

### Choose what to discover

| Dashboard option | Effect |
| --- | --- |
| `--discovery auto` | Default. Include individual processes and available Orca observations. |
| `--discovery process` | Observe individual processes without calling Orca. |
| `--discovery orca` | Skip generic process discovery. **All** lists Orca sessions and controlled jobs. |
| `--process-scope all-readable` | Include readable Linux processes belonging to other users. The default is `user`. |
| `--agent-rules PATH` | Load agent recognition rules from a TOML file when the dashboard starts. |

For example, to inspect readable Linux processes without Orca, start the dashboard with the following options.

```sh
"$HOME/.local/bin/wsl-resource" dashboard --discovery process --process-scope all-readable
```

The [process guide](PROCESSES.md) covers exact matching, built-in names, optional interpreter rules and terminal commands. The default matching rules do not read command lines. A custom `argv_basename` rule opts into a bounded read for current-user candidates. The dashboard receives normalized names and recognition results. It does not show command lines or environment contents.

## Other live measurements

Host cards show Linux-visible CPU, RAM, swap and available shared GPU readings. The shared controlled slice shows the aggregate budget for wrapped jobs when its measurements are available. Host, GPU and job observations remain available in every discovery mode.

- **Orca** shows observed session process trees and sampled RSS memory. Their existing controls are unchanged. RSS can count shared pages more than once, and nested trees can overlap.
- **Jobs** show cgroup usage and verified limits for commands started with `wsl-resource run`. Completed jobs show historical outcomes and totals. A tighter parent limit can also affect a job.
- **CPU / core** uses 100% for one fully occupied logical CPU. This differs from the host card's percentage across all logical CPUs. Short samples can exceed a quota line.
- **Controller events** describe Orca and controlled-job status changes and increases in throttling or OOM counters. The first reading establishes a baseline. Generic process discovery does not generate start or exit events.

Keep process RSS, session RSS, cgroup memory and shared-slice memory separate. The same activity may appear in multiple views. Task counts and limits are available for verified jobs, but live task-limit hit counts are currently unavailable.

To observe a new bounded command, launch it separately using the commands in the [session guide](SESSIONS.md). To select a state directory, set `WSL_RESOURCE_STATE_DIR` consistently for the launcher and dashboard.

## GPU history

The **Shared GPU** panel shows device utilization and VRAM history, memory-interface activity, temperature, power draw and the driver-reported power limit when available. With multiple devices, use the device selector. Its selection is independent of the selected agent or job. **Hide details** collapses the panel.

The GPU inspector shares the [overall and workload timeline](#overall-wsl-usage). Device identity keeps a chart attached to the same physical GPU if its enumeration index changes. Missing devices, unsupported fields and unavailable samples produce gaps or dashes. An unidentified device can show current readings but cannot establish a history across samples.

VRAM is displayed in MiB. Memory-interface busy means the percentage of the driver's sample window during which device memory was read or written. The driver power limit is a device setting. These shared readings may include work outside WSL. The monitor cannot verify per-agent GPU ownership or enforce GPU quotas. Remote model inference is outside the laptop's GPU measurements. [NVIDIA's telemetry reference](https://docs.nvidia.com/deploy/nvidia-smi/index.html) and [WSL limitations](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) describe these distinctions.

## Simulation view

Switch to **Simulation** to explore normal usage, CPU throttling, memory-limit/OOM behavior, task limits, wall timeout and missing telemetry. Select a scenario, play or pause it, restart it, or scrub its timeline. Usage curves, limit lines and stage descriptions explain what the controller does.

These scenarios use illustrative data inside the browser. They do not launch workloads, alter limits or establish new test results. Simulation hides the live panels and keeps its timeline separate from real observations. Return to **Live** for overall readings and connection status.

## Connection and sampling

If the page reports an authentication error, reopen the complete link from the currently running server. A plain `http://127.0.0.1:8765/` link has no token for a new tab. If the port is occupied, use a different port. If readings are delayed, check sample age and coverage notes. The default interval is two seconds. Change it with `--interval 5` if preferred. Multiple browser tabs share one server sampler.

The [API guide](DASHBOARD_API.md) documents access controls, bounded retention and measurement semantics. The [monitoring guide](MONITOR.md) and [session guide](SESSIONS.md) describe controller and session behavior.
