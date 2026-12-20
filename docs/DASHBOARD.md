# Interactive resource monitor

After [installing Delta Resource](INSTALL_WSL.md), start the dashboard in a WSL terminal. For a custom prefix, use the executable path printed by the installer.

```sh
"$HOME/.local/bin/delta-resource" dashboard
```

Open the complete link printed in that terminal. The dashboard uses port 8765 by default. Choose another with `--port 8766` or a free port with `--port 0`. It serves only on your machine's loopback address. Keep the printed link private because its fragment supplies the browser's access token. Each server restart prints a new link.

The monitor runs until you press Ctrl-C in its terminal. Closing a browser tab does not stop it. Stopping the dashboard leaves agents and controlled jobs running. It installs no startup service and does not save observations automatically. For saved session history, use the existing `sessions monitor --record` command separately.

## Live view

Host cards show Linux-visible CPU, RAM, swap and available shared GPU readings. The shared controlled slice shows the aggregate budget for wrapped jobs when its measurements are available. The workload table separates existing agent sessions from controlled jobs. Select a workload to inspect its CPU and memory charts, limits, counts, identity and coverage.

- **Sessions** show observed process-tree CPU and sampled RSS memory. Their existing controls are unchanged. RSS can count shared pages more than once, and nested trees can overlap.
- **Jobs** show cgroup usage and kernel limits for commands started with `delta-resource run`. Completed jobs show historical outcomes and totals, with no invented current usage. A tighter parent limit can also affect a job.
- **CPU / core** uses 100% for one fully occupied logical CPU. This differs from the host card's percentage across all logical CPUs. Short samples can exceed a quota line.
- **Events** describe observed status changes and increases in throttling or OOM counters. The first reading establishes a baseline; it is not a new event. Absence from a later sample does not prove a process exited.

Do not add session memory, job memory and shared-slice memory together: their scopes overlap. GPU cards describe the shared device; they do not establish an agent's GPU ownership or a hard VRAM limit. Task counts and limits are available, but live task-limit hit counts are currently unavailable.

Use **Pause view** or the sample slider to inspect earlier readings. Sampling continues while the display is paused. Resume to return to the latest frame. The live view retains up to 180 frames in browser memory, not a complete lifetime history. Coverage notes, gaps and dashes mean missing or uncertain data, not zero usage. The health indicator and sample age identify stale readings.

There are no launch, stop or limit-changing controls in this interface. To observe a new bounded command, launch it separately using the commands in the [session guide](SESSIONS.md); the dashboard reads the same state directory. To select another state directory, set `DELTA_RESOURCE_STATE_DIR` consistently for the launcher and dashboard.

## GPU history

The **Shared GPU** panel shows device utilization and VRAM history, memory-interface activity, temperature, power draw and the driver-reported power limit when available. With multiple devices, use the device selector. Its selection is independent of the selected agent or job. **Hide details** collapses the panel.

The GPU and workload inspectors share the same sampled frame. Pausing either one pins both to that timestamp; Resume returns to current readings. Device identity keeps a chart attached to the same physical GPU if its enumeration index changes. Missing devices, unsupported fields and unavailable samples produce gaps or dashes. An unidentified device can show current readings but cannot establish a history across samples.

VRAM is displayed in MiB. Memory-interface busy means the percentage of the driver's sample window during which device memory was read or written; it is different from the fraction of VRAM allocated. The driver power limit is a device setting, not a Delta-enforced per-agent budget. These shared readings may include work outside WSL. This monitor cannot verify per-agent GPU ownership on the current WSL setup, and remote model inference is outside the laptop's GPU measurements. [NVIDIA's telemetry reference](https://docs.nvidia.com/deploy/nvidia-smi/index.html) and [WSL limitations](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) describe these distinctions.

## Simulation view

Switch to **Simulation** to explore normal usage, CPU throttling, memory-limit/OOM behavior, task limits, wall timeout and missing telemetry. Select a scenario, play or pause it, restart it, or scrub its timeline. Usage curves, limit lines and stage descriptions explain what the controller does.

These scenarios use illustrative data inside the browser. They do not launch workloads, alter limits or establish new test results. Switching modes keeps the simulated timeline separate from real observations. A connection failure is reported as a failure; it does not replace live data with a simulation.

## Connection and sampling

If the page reports an authentication error, reopen the complete link from the currently running server. A plain `http://127.0.0.1:8765/` link has no token for a new tab. If the port is occupied, use a different port. If readings are delayed, check sample age and coverage notes. The default interval is two seconds; change it with `--interval 5` if preferred. Multiple browser tabs share one server sampler.

The [API guide](DASHBOARD_API.md) documents access controls, bounded retention and measurement semantics. The [monitoring guide](MONITOR.md) and [session guide](SESSIONS.md) describe controller and session behavior.
