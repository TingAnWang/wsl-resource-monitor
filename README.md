# WSL Resource Monitor

Download the [v0.9.2 installation bundle](downloads/v0.9.2/wsl-resource-0.9.2.tar.gz?raw=true),
its [SHA-256 checksum](downloads/v0.9.2/wsl-resource-0.9.2.tar.gz.sha256?raw=true),
and the [file manifest](downloads/v0.9.2/wsl-resource-0.9.2.manifest.sha256?raw=true).
For the complete guide, see the [human and AI runbook](docs/RUNBOOK.md).
The source can also be installed with `python3 install.py`.
Previous [v0.9.1](downloads/v0.9.1/), [v0.9.0](downloads/v0.9.0/), [v0.8.0](downloads/v0.8.0/), [v0.7.1](downloads/v0.7.1/), [v0.7.0](downloads/v0.7.0/), [v0.6.0](downloads/v0.6.0/), [v0.5.0](downloads/v0.5.0/), [v0.4.0](downloads/v0.4.0/), [v0.3.0](downloads/v0.3.0/) and [v0.2.0](downloads/v0.2.0/) downloads remain available for matching-version removal and history migration.

Validation: **914 offline tests passed**, with 23 optional tests skipped; with the older archives supplied, the 10 upgrade checks passed too. The release archive builds reproducibly, and an installation from it passed its self-check. The live scenario suite, the installed real limit tests and a GPU workload were not run for this release, and Codex session IDs were not checked against a running Codex. See the [validation guide](docs/VALIDATION.md#092-release-status) for what was measured and the limits of the evidence.

Find out which Linux processes are using CPU, memory and storage I/O in WSL 2. Open a local dashboard or compare samples in a terminal. You can also run new commands with verified resource limits and inspect their recorded outcomes.

**Version 0.9.2** lets the dashboard rest while nobody looks at it. With no page visible it takes one sample every 40 seconds instead of one every two, and a page that you show again gets a new sample at once. A browser tab in the background counts as nobody looking, so you can leave the dashboard open. Dashboard frames gain four fields and lose none, and job and session records are those of 0.9.1. It is still pure Python using only the standard library, and it ships no compiled parts. [What is new in 0.9.2](#what-is-new-in-092) says what happens when, what you will see in the charts and what a script can notice. If you upgrade from 0.9.0, also read [what was new in 0.9.1](#what-was-new-in-091): it lists small changes in the text that some commands print. If you upgrade from 0.8.0, also read [what was new in 0.9.0](#what-was-new-in-090): it brought the agent sessions without Orca and statuses that no longer read `partial`. If you upgrade from 0.7.1 or earlier, also read [what was new in 0.8.0](#what-was-new-in-080): it lists changed exit codes.

New to the monitor? Follow the [beginner runbook](docs/BEGINNER_RUNBOOK.md): numbered steps for each thing you may want to do, with the output to expect.

For a complete walkthrough, see the [step-by-step runbook](docs/RUNBOOK.md) and [validation guide](docs/VALIDATION.md). All three are included in this archive. To upgrade from [0.9.1](docs/INSTALL_WSL.md#upgrade-from-091), [0.9.0](docs/INSTALL_WSL.md#upgrade-from-090), [0.8.0](docs/INSTALL_WSL.md#upgrade-from-080), [0.7.1](docs/INSTALL_WSL.md#upgrade-from-071), [0.7.0](docs/INSTALL_WSL.md#upgrade-from-070), [0.6.0](docs/INSTALL_WSL.md#upgrade-from-060), [0.5.0](docs/INSTALL_WSL.md#upgrade-from-050), [0.4.0](docs/INSTALL_WSL.md#upgrade-from-040), [0.3.0](docs/INSTALL_WSL.md#upgrade-from-030) or [0.2.0](docs/INSTALL_WSL.md#upgrade-from-020), finish or stop your controlled jobs, [prepare both releases](docs/INSTALL_WSL.md#before-upgrading) and use the matching old uninstaller before installing 0.9.2. Keep your record directory settings.

## What is new in 0.9.2

The dashboard now takes fewer samples while nobody looks at it. These notes call the dashboard **idle** at such a time.

- **When it becomes idle.** Ten seconds after the last request for its readings, or after five sampling intervals if that is longer, the dashboard becomes idle. It then takes one sample every 40 seconds. With the default settings it takes one every two seconds otherwise.
- **When somebody looks again.** The next request from a page makes the dashboard take a new sample at once. The request waits for that sample, at most two seconds. From then on the dashboard samples at its normal rate again.
- **A hidden tab counts as nobody looking.** While the dashboard's tab is in the background, or its window is minimized, the page asks only once every 40 seconds. It marks these requests, so that they do not wake the dashboard. When you show the tab again, the page asks normally at once. You can therefore leave the dashboard open in a background tab.
- **New option `--idle-interval SECONDS|off`.** It sets the time between two samples while the dashboard is idle. The default is 40 seconds. A number below `--interval` is refused with exit status 2. If you set only `--interval`, and to more than 40 seconds, the dashboard keeps that interval while idle too. With `off` the dashboard is never idle and samples every `--interval`, as 0.9.1 did. A hidden page then also asks at the normal rate.

### What you will see

- **Single points in the charts.** A page in a hidden tab keeps collecting samples. Its charts show the hidden time as single points, about one every 40 seconds, and not as a line. A page that you open anew starts with empty charts, as before.
- **Averages right after an idle time.** The CPU and storage rates of the first sample cover the whole time since the sample before it, which can be 40 seconds. The next sample, two seconds later, has the usual rates.
- **Missing short activity.** A process or an agent that started and ended between two samples of an idle time does not appear.
- **Later events.** The dashboard notices an event of an idle time at its next sample, so the event is listed up to 40 seconds late and carries the time of that sample.
- **With Orca, a short warning.** When you come back, the dashboard's copy of Orca's session list can be more than 60 seconds old. The first sample then reads **Live · Partial** and warns that Orca session identities may be out of date. The dashboard asks Orca at once, and the warning is normally gone with the next sample.

The [dashboard guide](docs/DASHBOARD.md#hidden-tabs-and-collapsed-charts) shows what the charts look like after 30 seconds, ten minutes and a night in a hidden tab.

### Cost

While nobody looks, the dashboard's own process needed about 0.6 milliseconds of CPU time per second instead of 3.5 to 4.0, and about 6 instead of 43 on a machine with 3,500 extra processes. While a page is visible, no difference is shown for the dashboard as a whole.

All figures come from one 16-CPU WSL 2 laptop, which its owner was using normally at the time. They describe that machine and are not guarantees.

Two measurements on 2026-12-22 compared the code of 0.9.2, before its version number and documents were set, with 0.9.1. Each run started a dashboard of its own with the default options: a two-second interval and, in 0.9.2, an idle interval of 40 seconds. The two versions alternated. The client was a script that asks as the page does, not a browser. CPU is in milliseconds per second of wall time: 10 ms/s is 1% of one logical CPU. "Server" is the dashboard process, and "total" adds its child processes, which are the GPU reader (`nvidia-smi`) and the queries to Orca. The figures are means, with the single runs in brackets.

**First measurement:** four cases of who looks, each with about 40 processes of the user and with 3,500 extra processes that do nothing. There were three runs for each version and case, and two for "coming back".

- **A page is visible:** one client reads a frame every two seconds. 120 seconds per run, after a warm-up of 12 seconds.
- **No page:** no request at all. 240 seconds per run, after 70 seconds without a request.
- **A hidden tab:** the client asks as the page of that version does in a hidden tab. The page of 0.9.1 goes on reading a frame every two seconds. The page of 0.9.2 asks once every 40 seconds and marks the request. 240 seconds per run, after 70 seconds.
- **Coming back:** three rounds of 60 seconds without a request and then 20 seconds with a frame every two seconds. 240 seconds per run.

About 40 processes:

| Who looks | Server, 0.9.1 | Server, 0.9.2 | Total, 0.9.1 | Total, 0.9.2 |
| --- | ---: | ---: | ---: | ---: |
| A page is visible | 3.91 (3.7, 4.2, 3.7) | 3.33 (2.9, 3.8, 3.2) | 11.07 (10.5, 12.0, 10.7) | 10.87 (10.2, 11.7, 10.6) |
| No page | 3.54 (3.3, 4.0, 3.4) | 0.58 (0.5, 0.7, 0.6) | 6.62 (6.5, 7.2, 6.1) | 3.62 (3.4, 4.0, 3.5) |
| A hidden tab | 3.95 (3.8, 4.1, 4.0) | 0.62 (0.6, 0.6, 0.7) | 11.13 (10.6, 11.7, 11.1) | 3.76 (3.7, 3.8, 3.8) |
| Coming back | 3.71 (3.8, 3.6) | 1.69 (1.7, 1.7) | 10.60 (10.8, 10.4) | 7.70 (7.8, 7.6) |

3,500 extra processes:

| Who looks | Server, 0.9.1 | Server, 0.9.2 | Total, 0.9.1 | Total, 0.9.2 |
| --- | ---: | ---: | ---: | ---: |
| A page is visible | 41.84 (41.9, 42.6, 41.0) | 42.13 (44.7, 40.8, 40.9) | 48.86 (49.2, 49.5, 47.9) | 49.06 (51.7, 48.0, 47.4) |
| No page | 42.58 (43.9, 42.0, 41.8) | 6.12 (6.5, 5.7, 6.2) | 45.54 (47.0, 45.1, 44.5) | 9.12 (9.5, 8.5, 9.4) |
| A hidden tab | 43.59 (46.0, 41.8, 42.9) | 6.35 (6.6, 6.0, 6.4) | 50.74 (53.3, 48.9, 50.1) | 9.33 (9.7, 8.8, 9.5) |
| Coming back | 43.66 (46.3, 41.0) | 20.30 (20.4, 20.2) | 50.24 (53.3, 47.2) | 26.06 (25.8, 26.3) |

**Second measurement:** a page is visible, about 40 processes, 120 seconds per run, three runs for each version.

| Version | Server | Total | Server memory in MiB |
| --- | ---: | ---: | ---: |
| 0.9.1 | 3.54 (3.2, 3.7, 3.7) | 10.29 (10.0, 10.4, 10.5) | 26.6, 26.6, 26.6 |
| 0.9.2 | 2.85 (2.7, 3.1, 2.7) | 10.02 (9.3, 11.0, 9.7) | 26.7, 26.6, 26.5 |

**How to read this.**

- **No page, or only a hidden tab: much less.** The dashboard took 1.5 samples a minute instead of 30. The total fell from 6.62 to 3.62 ms/s with no page, and from 45.54 to 9.12 with 3,500 extra processes. With a hidden tab it fell further, from 11.13 to 3.76 and from 50.74 to 9.33, because the page of 0.9.1 kept everything running in a hidden tab, the queries to Orca included.
- **What is left with no page** is mostly not the dashboard's own process when few processes run. Of the 3.62 ms/s, the dashboard process took 0.58, the GPU reader 0.61 and the queries to Orca 2.43. With 3,500 extra processes the dashboard process is the largest part: 6.12 of 9.12, with 0.60 for the GPU reader and 2.40 for Orca.
- **A page is visible: no difference is shown for the dashboard as a whole.** The totals of the two versions overlap in both measurements, with few and with many processes.
- **The dashboard's own process with a visible page and about 40 processes** had a lower mean in both measurements, by 0.58 and by 0.69 ms/s. In the first the single runs of the two versions overlap, in the second they do not. The part of the process that does not take samples fell from between 1.4 and 1.7 ms/s in every run of 0.9.1 to between 0.7 and 1.0 in every run of 0.9.2. That fits its HTTP server, which now looks for a shutdown twice a second instead of ten times. With 3,500 extra processes no such difference can be told from the spread of the runs.
- **Coming back lies between the two**, and depends on how much of the time somebody looks. Here it was 20 of every 80 seconds, plus the ten seconds after the last request. The dashboard took 12.2 to 12.6 samples a minute.
- **Memory did not change.** The figures come from the second measurement only: in the first, 0.9.1 was started without its compiled bytecode and 0.9.2 with it, which changes the memory and, as three more runs of 0.9.1 showed, not the CPU time.

**The first reply when you come back.** After 62 seconds without a request, the request waited for a sample that was taken for it. That took 7 to 11 ms with about 40 processes (7.1, 7.5, 8.9, 10.8) and 172 to 186 ms with 3,500 extra processes (172.1, 173.8, 180.8, 185.7). In four other returns, after 132 seconds, the request happened to come 0.9 to 2.0 seconds after a sample of the idle time. It got that frame at once, in 2 to 6 ms, as every request does that arrives less than one sampling interval after a sample. With about 40 processes, two of these four replies had the status `partial`, because the Orca data was more than 60 seconds old, and the next reply was `ok` again. 0.9.1 answered in 1 to 5 ms with the frame it had, which was 0.2 to 1.8 seconds old.

**Not measured:** a machine with 1,000 extra processes or with busy CPUs, other intervals, a GPU driver in one-shot mode, and the cost with a real browser.

**Not in this release.** For a sample that also updates the Orca sessions, the dashboard reads the process table twice. Reading it only once was planned for 0.9.2 and is not in it. In a trial with 3,500 extra processes and a visible page, it lowered the CPU time of the dashboard process by about 3 of 40 ms/s: from 39.7 to 36.8 on average, in three runs each way. The runs of one version differed among themselves by about as much. With the usual number of processes the gain is too small to notice. The change alters how the dashboard finds the processes of a session, so it was left out until that has been reviewed. With a visible page, 0.9.2 therefore reads the process table as 0.9.1 does.

### Changes you or your scripts can notice

**Not changed.** Dashboard frames keep the schema name `delta-resource/dashboard-v1` and every field they had in 0.9.1. Job and session records, row keys, statuses, reason codes and exit codes are the same as in 0.9.1. So is every option that 0.9.1 had.

- **Four new fields in `sampling`,** in every frame:

  | Field | Meaning |
  | --- | --- |
  | `span_seconds` | Seconds from the start of the previous sample to the start of this one. The CPU and storage rates of the host and the processes cover this time. `null` in the first frame. |
  | `idle_interval_seconds` | Seconds between two samples while the dashboard is idle. `null` with `--idle-interval off`. |
  | `idle_after_seconds` | Seconds without a request after which the dashboard becomes idle. `null` with `--idle-interval off`. |
  | `idle` | `true` if the dashboard is idle at the moment of the reply, otherwise `false`. |

- **Frames can be 40 seconds apart** while nobody asks for them. `interval_seconds` still gives the value of `--interval`, also in the frames of an idle time. A script that needs the time between two frames should read `span_seconds`.
- **A script that reads `/api/snapshot` counts as somebody looking.** If it asks more often than every ten seconds, the dashboard does not become idle between the requests and the script sees no difference. If it asks less often, a request normally finds the dashboard idle and wakes it: the reply can take up to two seconds longer, its rates are averages over up to 40 seconds, and the dashboard samples at its normal rate for about ten more seconds. Such a script should send the header `Dashboard-Peek: 1` and accept frames that are up to 40 seconds old. Or start the dashboard with `--idle-interval off`.
- **The header `Dashboard-Peek: 1`** on a request for `/api/snapshot` returns the frame that the dashboard has. Such a request does not wake the dashboard, does not wait and does not count as somebody looking. Any other value of the header is refused with status 400, and so is a request that carries it twice. See [sampling while nobody looks](docs/DASHBOARD_API.md#sampling-while-nobody-looks).
- **`Sampler overdue`** now depends on when the next sample is due and no longer on the age of the frame, because a frame that is 40 seconds old is normal while the dashboard is idle. While it is not idle, the warning appears at the same moment as in 0.9.1.
- **Orca.** While the dashboard is idle, it refreshes Orca's list of agents and terminals every 80 seconds. 0.9.1 did so about every 84 seconds without a page, and about every 30 seconds while a page was open, also in a hidden tab.
- **Stopping the dashboard** can take up to 0.4 seconds longer. Its HTTP server now looks for a shutdown every 0.5 seconds instead of every 0.1 seconds.
- **Python callers.** `dashboard.serve()` and `dashboard.Sampler` take the new argument `idle_interval`: seconds, 40 by default, or `None` to switch idle sampling off. A caller that reads a `Sampler` directly must call `viewed()` to count as somebody looking, because `read()` alone does not. A caller that sets the event given to `Sampler.run()` must now also call `Sampler.stop()`, which ends an idle wait at once. While a name is held with `Sampler.hold(name)`, and until `Sampler.release(name)`, the sampler does not become idle. Nothing in this release holds one.
- **Installing and upgrading** work as in 0.9.1. A 0.9.1 installation must be removed with its own uninstaller first, and that uninstaller refuses while controlled jobs are running. See [upgrade from 0.9.1](docs/INSTALL_WSL.md#upgrade-from-091).

### Limits

- **Long idle intervals and Orca.** With `--idle-interval` of 90 seconds or more and the default `--session-metadata-interval`, Orca rows are missing from the frames of an idle time and can be missing from the first one or two after it. To avoid this, set `--session-metadata-interval` to more than a third of the idle interval, for example 45 for an idle interval of 120.
- **GPU drivers without the continuous query.** Where the dashboard has to start `nvidia-smi` anew for every reading (**one-shot mode**), the first frame after an idle time can show a GPU reading that is up to about 40 seconds old. The reading carries its age, and the next samples bring newer ones.
- **Tabs that stay hidden for a long time.** A minimized window of headless Chromium was checked for eleven minutes: the page asked 16 times, 40 to 41 seconds apart, and asked at once when the window was shown again. Not tested: longer times, Chrome on Windows itself, and a tab that the browser has frozen or discarded. If a hidden page stops asking, the dashboard stays idle, the charts have no points for that time, and the page asks again when you show it.
- **An idle sample in which every source fails.** A page that asks less than one sampling interval after such a sample gets the frame before it, with its true age and the status `error`. The next sample follows within one sampling interval.

## What was new in 0.9.1

- **A clearer "Access required" page.** The page now tells two cases apart: its address came without a usable access code, or the dashboard refused the code. Each case has its own text, which says what probably happened and which link to copy. The access code itself is created, checked and kept exactly as in 0.9.0.
- **A hint after the link.** When the dashboard starts, the line after the link says: `Copy the whole link, including the part after #. Without that part the page shows no data.`
- **`doctor` reports the GPU as the dashboard does.** It now gives `nvidia-smi` five seconds to answer, as the dashboard does for a single query. In 0.9.0 it gave up after one second, so on a machine with a slow driver it could report the GPU as unknown while the dashboard showed it. If five seconds are not enough, the line says how long `doctor` waited.
- **`sessions report` shows memory in MiB**, for example `Peak sampled RSS 456.4 MiB`, as `sessions status` does. It used to print bytes.
- **The beginner runbook is in the archive.** [It](docs/BEGINNER_RUNBOOK.md) has numbered steps for each thing you may want to do, with the output to expect.
- **Cheaper agent trees when several thousand processes run.** To show an agent with everything it started, the dashboard builds a process tree at every sample. Measured on synthetic process tables with 4,000 processes, that step now takes about a quarter to a half of its former time, and its result is the same. It is a small part of what the dashboard costs as a whole: see the next section.

### Cost

All figures come from one 16-CPU WSL 2 laptop, which its owner was using normally at the time. They describe that machine and are not guarantees.

Two measurements on 2026-12-22 compared the code of 0.9.1, before its version number and documents were set, with 0.9.0. Each run started a dashboard of its own with a two-second interval and one client that read a frame every two seconds, and measured after a 12-second warm-up. The two versions alternated. CPU is in milliseconds per second of wall time: 10 ms/s is 1% of one logical CPU. "Server" is the dashboard process, and "total" adds its child processes. The figures are means, with the single runs in brackets.

**First measurement:** 60 seconds per run, three runs for each version.

| Scenario | Server, 0.9.0 | Server, 0.9.1 | Total, 0.9.0 | Total, 0.9.1 | Server memory in MiB, 0.9.0 | Server memory in MiB, 0.9.1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Idle | 4.04 (4.2, 4.3, 3.7) | 3.94 (4.0, 4.0, 3.8) | 11.57 | 11.09 | 29.7, 26.7, 26.6 | 26.5, 26.5, 26.3 |
| 1,000 extra processes | 18.55 (18.6, 17.4, 19.6) | 18.22 (17.1, 17.8, 19.7) | 25.19 | 25.09 | 32.5, 32.9, 32.8 | 32.7, 33.0, 32.3 |
| 3,500 extra processes | 45.77 (48.6, 43.6, 45.1) | 43.15 (39.9, 45.9, 43.7) | 52.74 | 49.90 | 40.2, 40.5, 40.0 | 40.1, 40.2, 39.6 |
| 1,000 extra processes and one CPU-bound process per logical CPU | 27.78 (35.6, 22.4, 25.3) | 30.22 (31.3, 30.6, 28.8) | 36.54 | 39.81 | 32.4, 32.4, 32.4 | 32.3, 32.5, 32.2 |

**Second measurement:** the last two scenarios again, 90 seconds per run, four runs for each version, because the first measurement did not decide them.

| Scenario | Server, 0.9.0 | Server, 0.9.1 | Total, 0.9.0 | Total, 0.9.1 |
| --- | ---: | ---: | ---: | ---: |
| 3,500 extra processes | 43.37 (44.8, 42.1, 43.8, 42.8) | 42.74 (41.9, 43.1, 42.2, 43.7) | 50.49 | 49.38 |
| 1,000 extra processes and one CPU-bound process per logical CPU | 23.57 (20.4, 29.3, 24.5, 20.1) | 24.37 (23.1, 24.3, 20.7, 29.4) | 33.05 | 34.13 |

**How to read this.**

- **For the dashboard as a whole, no difference is shown, in either direction.** In every scenario the runs of the two versions overlap.
- With 3,500 extra processes, the mean of the server fell in both measurements, by 2.62 and by 0.63 ms/s. The second figure is close to the 0.7 ms/s that the separate measurement of the tree step below predicts.
- With 1,000 extra processes and every logical CPU busy, the mean of the server rose in both measurements, by 2.44 and by 0.80 ms/s. In the second measurement the runs of each version alone ranged from about 20 to 29 ms/s. No increase is shown, but one smaller than that spread cannot be excluded.
- Memory did not change.

**The tree step alone.** Measured on synthetic process tables with 4,000 processes, as the median time per sample:

| Agents | 0.9.0 | 0.9.1 |
| --- | ---: | ---: |
| 1 | 1,621 µs | 351 µs |
| 10 | 2,102 µs | 651 µs |
| 64 | 2,595 µs | 1,277 µs |

With 60 processes there is little to gain: 109 and 101 µs with 10 agents. The trees are identical to those of 0.9.0. The author of the change and, independently, a reviewer compared them with the 0.9.0 code.

**Compared with 0.8.0.** Version 0.9.0 made the dashboard more expensive with 3,500 extra processes. In an earlier measurement of the same day the server used 42.20 ms/s in 0.8.0 and 45.07 ms/s in 0.9.0. Version 0.9.1 takes back only a part of that: by the estimate from the tree step, about a quarter of the 2.9 ms/s. Figures from different measurements cannot be compared directly, so there is no figure for 0.9.1 against 0.8.0.

### Changes you or your scripts can notice

**Not changed.** Dashboard frames, the HTTP API, job and session records, row keys, statuses and reason codes are the same as in 0.9.0. So are the exit codes and every option.

- **Start-up output of the dashboard.** There is one more line after the link, so the line that names the session sources is now the third. A script should look for the line that starts with `Session sources:` and not count lines. The link is still the first line and still starts with `Open`.
- **Text of `sessions report`.** `Peak sampled RSS (bytes) 478609408` now reads `Peak sampled RSS 456.4 MiB`, and `Highest single-job kernel memory peak` changed in the same way. Scripts should read `sessions report --json`, which did not change and still gives bytes.
- **`doctor`** can take up to five seconds longer where `nvidia-smi` is slow. After a timeout the text reads `nvidia-smi timed out after 5 seconds`. In `doctor --json` the reason is still `nvidia-smi timed out`. The rules for its exit code did not change. The other commands still give `nvidia-smi` one second.
- **The page.** The texts under **Access required** are new, and **Simulation → Real limit tests** shows the same text as **Live**.
- **Python callers.** `Census.links()` is new, and nothing was removed. See [process discovery](docs/PROCESSES.md#snapshot-identity-and-coverage).
- **Installing and upgrading** work as in 0.9.0. A 0.9.0 installation must be removed with its own uninstaller first, and that uninstaller refuses while controlled jobs are running. See [upgrade from 0.9.0](docs/INSTALL_WSL.md#upgrade-from-090).

## What was new in 0.9.0

### Sessions without Orca

The dashboard's session list, now called **Sessions**, works on a machine without Orca. So do `sessions status`, `sessions monitor`, `sessions report` and session recording. On a machine with Orca, they also show agents that were started outside it.

Each row is one agent process and the processes below it. The row shows their CPU, memory, threads and number of processes, taken from the process scan that the monitor already runs. The monitor recognises Claude Code, Codex, Gemini CLI, opencode and, new in 0.9.0, the Antigravity CLI (`agy`). It also recognises processes that match your own [agent rules](docs/PROCESSES.md#label-agent-candidates). An agent started by another agent counts in the outer agent's row.

A row's session ID comes from the first of these that applies:

- **Orca.** An agent that Orca has verified, or is still confirming, keeps its Orca row, as in 0.8.0. It gets no second row.
- **Claude Code's own session record.** The monitor accepts the session ID only when the record names the same process ID, the same process start time and the same PID namespace as the running process, and was written on this machine. The row then reads **Agent record · verified**.
- **The process tree alone.** Other agents get a row without a session ID, which reads **Process tree only**. It still measures the agent and everything it started.

Codex session IDs, taken from the conversation file that a Codex process keeps open, are built but off by default. They have not yet been checked against a running Codex. To switch them on, use `--session-sources orca,claude,codex,process-tree`.

Each row found without Orca names its source, its terminal (`pts/N`) and its root process ID. The dashboard also shows how long the agent has been running.

Names are opt-in. `--session-labels directory` adds the last part of the agent's working directory, `--session-labels name` adds Claude Code's own name for the session, and `--session-labels directory,name` adds both. They are off by default. When they are on, they appear in dashboard frames and in session recordings. Such a recording goes to a separate file whose first line says that it contains labels.

`dashboard`, `sessions status` and `sessions monitor` take four new options: `--session-sources`, `--session-labels`, `--claude-config-dir` and `--codex-home`. `doctor` has a new Sessions line. See [agent sessions without Orca](docs/DASHBOARD.md#agent-sessions-without-orca) for the dashboard and [observe agents without Orca](docs/SESSIONS.md#observe-agents-without-orca) for the commands.

**What the monitor reads.** For a running Claude Code process it reads one file, `<Claude configuration directory>/sessions/<PID>.json`, opened by that name. It never lists that directory, and it never opens a transcript, a prompt, a credential or a database. With the Codex source on, it looks only at which files a Codex process holds open and opens none of them. With `--session-labels directory`, it reads the working-directory link of each agent process. [What the local sources read](docs/SESSION_OBSERVATIONS.md#what-the-local-sources-read) lists every read. A session record is the agent's own statement. The checks guard against accidents, such as a reused process ID or a record left behind by a crashed process. They do not guard against a program of your own user that wants to mislead.

**Limits.**

- The monitor sees only processes in its own WSL distribution and PID namespace: no containers and no Windows programs.
- One process is one row. Subagents that run inside one agent process are not shown separately.
- Whether an agent is busy or idle is not shown.
- Rows found without Orca have no storage I/O rate.
- When Orca lists an agent but cannot verify it, for example in a row that reads unavailable, the same agent can also appear in a row found without Orca.

### Cost

All figures come from one 16-CPU WSL 2 laptop. They describe that machine and are not guarantees.

Each scenario ran a dashboard from the 0.8.0 and the 0.9.0 source with default settings (two-second interval, the default session sources, Orca and GPU available) and one client polling every two seconds. Each run measured 120 seconds after a 12-second warm-up. Each scenario ran three times for each version, alternating which version went first. CPU is the dashboard server plus its child processes, in milliseconds of CPU per second of wall time: 10 ms/s is 1% of one logical CPU. Ranges span the three runs.

| Scenario | 0.8.0 CPU, ms/s | 0.9.0 CPU, ms/s | Mean, 0.8.0 → 0.9.0 | 0.9.0 sampling cycle, median |
| --- | ---: | ---: | ---: | ---: |
| Idle, about 45 own processes | 9.5–10.7 | 10.1–10.8 | 10.1 → 10.6 | 3.6–4.1 ms |
| 1,000 extra idle processes | 23.2–26.0 | 23.8–25.9 | 24.4 → 24.9 | 27.5–30.5 ms |
| 3,500 extra idle processes | 48.1–50.8 | 51.2–53.1 | 49.3 → 52.4 | 71.5–78.0 ms |
| 16 CPU-bound processes on 16 CPUs | 13.7–16.3 | 15.2–15.8 | 14.9 → 15.5 | 8.8–14.0 ms |
| 1,000 extra processes and 16 CPU-bound ones | 33.7–43.6 | 33.2–47.7 | 39.3 → 40.8 | 72.3–107.9 ms |

Only with 3,500 extra processes is the difference larger than the spread between runs of one version: 0.9.0 used about 3 ms/s more, or 6%, all of it in the server. To find agents and build their process trees, 0.9.0 looks at every sampled process at every sample. In the other four scenarios the means differ by 0.4 to 1.5 ms/s (2 to 4%), which is less than the runs of one version differ from each other.

Child processes cost the same in both versions (6.2–7.5 ms/s without CPU-bound load): 0.9.0 starts no new program and makes no extra Orca query. The server's resident memory was 25.7–25.9 MiB idle for 0.8.0 and 26.4–26.7 MiB for 0.9.0, with one 0.9.0 run at 29.9 MiB. With 3,500 extra processes it was 38.7–38.9 MiB for 0.8.0 and 40.3 MiB for 0.9.0.

Every run with extra load delivered 60 distinct samples in 60 polls. In the idle runs of both versions the test client, which polls at a fixed rate, happened to ask at the moment a sample was published and received 57 to 60. The two versions' statuses differed only as described under [Statuses](#changes-you-or-your-scripts-can-notice-2) below.

The page costs about what the 0.8.0 page cost. With the largest frame (64 session rows and 512 process rows) and the session list open, its main-thread time per poll in headless Chromium was 20.5 ms on a development build, against 21.8 ms for the 0.8.0 page. It has no new timer and makes no new request.

The cost of the `sessions` commands with the new sources is in the [session guide](docs/SESSIONS.md#observe-agents-without-orca).

### Changes you or your scripts can notice

**Statuses.**

- The dashboard no longer reports `partial` for gaps that are not failures. In 0.8.0 each of these made `process_discovery.status` and `sampling.status` read `partial` and the page header read **Live · Partial**: readings that the kernel does not let your user read (for example the storage counters of a process that your user may not trace), a process that exited during the scan, the process table stopping at its 512-row limit while the totals cover every sampled process, and a rate that is not available yet because a PID now belongs to a new process or a counter has just become readable. In 0.9.0 the status stays `ok`. The gaps are reported in `process_discovery.expected_gaps` (`readings_withheld`, `exited_during_scan`, `not_returned`, `rate_pending`) and described in `process_discovery.notes`. A script that waited for `partial` in these cases must read these fields instead.
- Real failures still read `partial`: for example a capped PID listing, a process file that should have been readable, or missing counters. A late sampler still reads `error`. The coverage that `processes status` and `processes monitor` report is unchanged.
- Orca rows whose reasons are all expected ones no longer add the warning "Session observations are incomplete." or make the frame `partial`. The [table of expected gaps and failures](docs/DASHBOARD_API.md#expected-gaps-and-failures) lists every case.
- Orca not installed is a normal state. `session_discovery.sources.orca.state` reads `absent`, and `session_discovery.notes` says "Orca is not installed." With `--discovery orca` and no Orca installed, 0.8.0 showed a warning and `partial`. 0.9.0 shows `session_discovery.status` and `session_sampling.status` as `unavailable` with that note, and the frame stays `ok`. An Orca CLI named with `--orca-cli` that is missing is still a failure.

**Dashboard frames.** The schema stays `delta-resource/dashboard-v1`. Fields are added, none is removed.

- Every session row gains `source` (`orca`, `agent_file` or `process_tree`), `evidence` and `root_pid`. Rows found without Orca also carry `terminal`, `age_seconds`, `nested_agents`, `missing` and always an `instance_key`. When they apply, they carry `sessions_count` and `labels`.
- New row IDs: `claude:<session ID>`, `codex:<thread ID>` and `tree:<agent>:<digest>`. Orca rows keep theirs. A row's `agent` can be `agy`, or `unknown` for an agent matched by your own rules.
- A new top-level object, `session_discovery`, gives each source's state and row count, the counts of agent processes by outcome, notes, failure sentences, `settle_seconds`, `hold_seconds` and `failure_codes`.
- `process_discovery` gains `notes` and `expected_gaps`.
- With a source other than Orca on, as by default, `session_sampling` describes the whole session list: its `sequence` advances at every tick and `interval_seconds` is the base interval. Its `metadata_*` fields still describe Orca. With Orca as the only source, `session_sampling` is as in 0.8.0.
- A new agent gets its row once it has run for 3 seconds. An agent that Orca may still report is held back for up to 30 seconds, so that it does not appear first as one row and then as another.
- After the link, the dashboard prints a line that names the session sources and labels in effect, for example `Session sources: orca, claude, process-tree; labels: none`.

**Session commands.**

- With the default sources, `sessions status` observes the processes twice, one second apart, so that its rows show CPU rates. It can take up to about a second longer than in 0.8.0.
- With the default sources, `sessions monitor` also runs the monitor's process scan at every observation. The [session guide](docs/SESSIONS.md#observe-agents-without-orca) gives its cost.
- With a source other than Orca on, the text table has a new layout with a `SOURCE` column, and `--json` snapshots gain `local_sessions` and `session_discovery`. Without Orca installed, the commands print `Orca is not installed.` and no warning.
- With a source other than Orca on, these commands keep up to two descriptors open per process while they run and can raise their soft open-file limit, as the dashboard and `processes monitor` have done since 0.8.0.
- With `--session-sources orca`, `sessions status` and `sessions monitor` behave, print and record exactly as in 0.8.0, at the same cost.

**Session records.**

- The schema version stays 1 and the file stays the same. Observations gain `local_sessions` and `session_discovery`.
- 0.8.0 reads a log written by 0.9.0: it shows the Orca sessions and ignores the rest. 0.9.0 reads a log written by 0.8.0.
- A recording made with `--session-labels` goes to `.session-observations/labelled-observations.jsonl`, whose first line says that it contains labels. 0.8.0 does not read that file.
- `sessions report` accepts the new keys (`claude:…`, `codex:…`, `tree:…`) and states each session's source. A report that contains labels starts with a sentence that says so.

**Exit codes.** Unchanged. There are new causes: 125 when session options contradict each other (for example `--session-labels name` without the `claude` source, or a source that the dashboard's `--discovery` mode excludes), and 2 for an unknown source or label name.

**Process list.**

- `agy` is a built-in agent name, in the dashboard and in `processes`. If your own rules already match `agy` and keep the built-in names, such a process now matches two rules and reads `ambiguous`. The rule ID `builtin.agy` is reserved, so a rules file that uses it is refused.
- A process that marks itself non-dumpable, which hides some of its files even from your own user, now gets its PID namespace from its `status` file when it is in the monitor's own namespace. Its row loses the reason `namespace_unavailable`, and its `process_key` differs from the one 0.8.0 gave it.

**Page.** The session list is called **Sessions** (0.8.0: **Orca**). Its status line reads **Sessions** when a source other than Orca is on. Each row's second line names its source. Notes that are not failures are grey; only failures are amber. The 0.8.0 page can read 0.9.0 frames: it shows the whole list under its **Orca** label and shows no labels.

**doctor.** A new Sessions line, and `capabilities.sessions` in `doctor --json`. It never changes the exit code. Without an Orca CLI, the Orca line reads `not installed` instead of `unavailable`. To fill the Sessions line, `doctor` opens the Claude Code configuration directory and its `sessions` directory and runs `stat` on the Codex `sessions` directory. It lists neither and reads no session record.

**Installing and upgrading.** The installer works as in 0.8.0. Like every older version, a 0.8.0 installation must be removed with its own uninstaller first, and that uninstaller refuses while controlled jobs are running. See [upgrade from 0.8.0](docs/INSTALL_WSL.md#upgrade-from-080).

## What was new in 0.8.0

### Measured gains

All figures come from one 16-CPU WSL 2 laptop. They describe that machine and are not guarantees.

**Dashboard cost.** Each scenario ran a dashboard from the 0.7.1 and the 0.8.0 source with default settings (two-second interval, Orca and GPU available) and one client polling every two seconds. Each run measured 60 seconds after a 12-second warm-up. Each scenario ran twice, alternating which version went first. CPU is the dashboard server plus its child processes, in milliseconds of CPU per second of wall time: 10 ms/s is 1% of one logical CPU. Ranges span the two runs.

| Scenario | 0.7.1 CPU, ms/s | 0.8.0 CPU, ms/s | 0.8.0 sampling cycle, median | Distinct samples in 30 polls, 0.7.1 / 0.8.0 |
| --- | ---: | ---: | ---: | ---: |
| Idle, about 55 own processes | 79.8–80.8 | 10.9–11.2 | 4.4–4.7 ms | 30 / 30 |
| 1,000 extra idle processes | 126.9–127.3 | 23.4–26.2 | 28.1–29.3 ms | 21–26 / 30 |
| 3,500 extra idle processes | 227.4–232.2 | 50.2–51.8 | 72.6–73.5 ms | 20–30 / 30 |
| 16 CPU-bound processes on 16 CPUs | 98.5–113.7 | 16.4–16.7 | 10.3–14.4 ms | 21 / 30 |
| 1,000 extra processes and 16 CPU-bound ones | 187.6–202.4 | 34.0–37.7 | 73.9–77.5 ms | 21 / 30 |

Ranges are rounded against 0.8.0. In every run of both versions the dashboard reported the same source statuses. When 0.7.1 delivered fewer than 30 distinct samples, its sampling cycle had overrun the two-second interval, so the client received the same sample twice.

Most of the saving is in child processes: 71.2–111.7 ms/s for 0.7.1 and 6.7–12.0 ms/s for 0.8.0 across these runs. Version 0.7.1 started `nvidia-smi` for every GPU reading and two Orca CLI queries for every Orca observation. Version 0.8.0 keeps one `nvidia-smi` running and reuses Orca metadata between refreshes. The process census keeps two files open per process instead of reopening them on every sample. This costs some memory. In the same runs the server's resident memory was 25.9–26.1 MiB idle in both versions, but with 3,500 extra processes 29.9–30.1 MiB for 0.7.1 and 38.7–38.8 MiB for 0.8.0: 8.6–8.9 MiB more, or about 2.6 KiB per extra process. The long-running `nvidia-smi` uses about 27 MiB of its own, while each of 0.7.1's short-lived queries used 26–57 MiB while it ran.

**Controlled jobs.** Separate runs with real bounded jobs on the same laptop, on development builds of 0.8.0, mostly with one or two repetitions, so tails are indicative. Some 0.7.1 figures come from runs during which other work was active.

- **64 jobs launched at once**: 0.7.1 took 2.54 seconds at the median and 5.13 at most on an idle machine. With 16 CPU-bound processes running it took 5.97–6.01 and 12.34–12.55 seconds, and 1 to 6 of the 64 launches failed with `timed out acquiring the user manager lock`. 0.8.0 took 0.69–0.71 and 0.77–0.80 seconds idle, 1.09–1.25 and 1.63–1.75 seconds under the same load, and every launch succeeded.
- **Eight simultaneous stops of jobs that ignore TERM**: 0.7.1 lost 2 of the 8 stops and an unrelated launch. 0.8.0 completed all 8 in 2.20–2.27 seconds while an unrelated launch took 0.12 seconds.
- **64 jobs finishing at once** in a store of 300 completed jobs: 1.23 seconds at the median in 0.7.1, about 0.12–0.14 seconds in 0.8.0.
- **Supervisor**: with 16 sleeping jobs, measured in the same session, each job's supervisor used 117.8 ms of CPU per job-minute in 0.7.1 (median, range 102–139) and 66.7 ms in 0.8.0 (58–79), with 732 and 222 voluntary context switches. It now sleeps until something happens instead of waking ten times a second.
- **Launch helper**: its CPU counts against the job's own quota. Per run it fell from 13.3 to 6.4 ms at start and from 14.5 to 5.9 ms after the job stops (medians of 200). At a 1% CPU quota, 26 of 26 short jobs kept their result, against 6 of 26 with the 0.7.1 helper.

**Browser.** With synthetic frames at the largest size (512 processes, 64 jobs, 64 sessions), the page's retained history fell from 42.8 to 22.8 MiB and its main-thread time per poll in headless Chromium from 21.2–22.1 to 16.7–18.1 ms, measured while another benchmark was running. Polls are now timed to arrive just after each new sample. In simulation, with server responses taking 20, 100 and 250 ms, the 0.7.1 page skipped samples and broke its chart lines 2, 9 and 22 times per 180 frames; the 0.8.0 page did not break them.

**No compiled parts.** 0.8.0 stays Python standard-library only and ships no compiled code. A native launch helper in Rust or C was built and measured. It would have saved 50–80 ms when 64 jobs start at once on an idle machine and nothing measurable under load, at the cost of a second implementation of a security-relevant helper and per-architecture binaries or a compiler at install time.

### Changes you or your scripts can notice

**Exit codes and receipts.**

- `wsl-resource stop` of a job that ignores TERM, so that systemd kills it after the two-second grace: was outcome `timeout` with exit 124, is now `stopped` with exit 143.
- Cancelling the launcher (for example Ctrl-C) of such a job: was `timeout`/124, is now `cancelled` with 128 + the signal number (130 for Ctrl-C, 143 for SIGTERM).
- A job whose main process exits by itself while processes it left behind ignore TERM: was `timeout`/124, is now the main process's own result (`succeeded`/0 or `failed` with its exit code) plus a warning that leftover processes were killed, provided the record proves the wall-time limit had not expired. Without that proof it stays `timeout`/124.
- `timeout`/124 now means that the job's own wall-time limit ended it.
- Receipts and the `finished` event gain `stop_enforcement`: `exited_within_grace`, `killed_after_grace`, `unknown`, or `null` when no stop, cancellation or time limit ended the job. The schema stays `delta-resource/receipt-v1`. A receipt without the field, written by 0.7.1 or earlier, means `unknown`.
- The launch helper no longer turns a successful job into a failure when another user's process listens on its post-stop address (helper exit 0, was 125), and refuses a malformed request with exit 125 instead of crashing with exit 1. A genuine launcher never causes either case.
- A job keeps the labelling rules of the version that launched it, also after an upgrade.

**Warnings and files.**

- `run --cpu-percent 1` prints a warning: at 1% a short job can end with outcome `unknown`. Use 2% or more.
- In the private runtime directory `/run/user/UID`: `delta-resource.turnstile` beside `delta-resource.lock`, and one `delta-resource-JOB_ID.service.lock` per live job. The launcher removes its file at closeout. Files left by a killed launcher are removed by a later `stop` of that job or when the idle shared slice is released, once that launcher provably no longer exists.
- In the record directory: `index.generation.json` beside `index.sqlite3`, which lets simultaneous closeouts share one index rebuild.
- In your cache directory: `~/.cache/wsl-resource/orca-cli` (or under an absolute `XDG_CACHE_HOME`), a Node compile cache the dashboard gives the Orca CLI. `WSL_RESOURCE_ORCA_COMPILE_CACHE=0` turns it off. The uninstaller removes it.
- The dashboard and `processes monitor` keep up to two descriptors open per process and can raise their soft open-file limit, up to 9,472. Child processes inherit the raised limit.

**Parallel jobs.** Launches into an active shared slice with the same limits no longer wait for each other. `stop` and launcher cancellation no longer hold the per-user lock while systemd waits for a job to exit.

**Dashboard and API.** The frame schema stays `delta-resource/dashboard-v1`. Every addition is optional for older clients.

- New fields: `monitor` (the dashboard's own CPU, memory and tick time), `process_discovery.totals` and `.omitted`, `gpu_sampling.mode`, `session_sampling.metadata_status`, `.metadata_sequence`, `.metadata_age_seconds` and `.metadata_interval_seconds`, and `reasons` on each session row. `processes monitor --json` snapshots gain `coverage.totals` and `coverage.omitted`.
- GPU: one long-running `nvidia-smi` appears among your processes while the dashboard runs. In stream mode `gpu_sampling.timestamp_utc` is when the reading arrived, not when a query started, and `in_flight` is true only until a new stream's first reading. `probe_timeout_seconds` is no longer always 5.0: above a 10-second interval it grows to at most 10. Stopping the dashboard can take up to two seconds.
- Orca: agent and terminal metadata is reused between refreshes, about every 30 seconds while a browser is open (new `--session-metadata-interval`) and about every 84 seconds otherwise. A change that exists only in Orca, such as a new session ID after `/clear`, can take that long to appear. A new or replaced agent reports `unavailable` with reason `metadata_stale` for about 10 seconds before `verified`, so a replaced agent goes `verified`, `unavailable`, `verified`. Session commands still query Orca afresh.
- With more than 512 sampled processes, the dashboard and `processes monitor` fill the rows after agent candidates by CPU, memory and storage rate, not by lowest PID. `processes status` is unchanged.
- In the dashboard and `wsl-resource monitor`, host CPU is the average over the whole interval since the previous sample; `cpu_interval_ns` is about the interval instead of about 50 ms. A single `status` keeps the short window.
- The page times its polls to the server's samples and makes at most 1.25 requests per sampling interval on average.

**Installing and upgrading.**

- The installer refuses to replace or remove an installation while controlled jobs are running and says how many. Wait for them, or stop them with `wsl-resource stop JOB_ID`. `--ignore-running-jobs` proceeds anyway, and those jobs then lose their result. If the systemd user manager cannot be asked, the installer proceeds and says so. See [jobs during an upgrade](docs/INSTALL_WSL.md#controlled-jobs-during-an-upgrade).
- The 0.7.1 uninstaller, which you run before installing 0.8.0, does not check. Finish or stop running jobs first.

## Install offline

Use Python 3.12 or newer in your WSL distribution. Copy the archive and checksum to a fresh directory on the Linux filesystem. Run the following commands there as your normal user, stopping if a check fails.

```sh
sha256sum -c wsl-resource-0.9.2.tar.gz.sha256
tar -xzf wsl-resource-0.9.2.tar.gz
cd wsl-resource-0.9.2
sha256sum -c MANIFEST.sha256
python3 install.py
"$HOME/.local/bin/wsl-resource" --version
"$HOME/.local/bin/wsl-resource" doctor
```

Check that the installed command prints `0.9.2`. The checksums detect changed files. Obtain the release from a trusted source. The installer needs no sudo, pip, network connection, Node or shell profile changes. The launcher uses the Python interpreter that ran the installer. Keep that interpreter and the extracted release for later use. For an alternate location, use `python3 install.py --prefix "$HOME/WSL Tools"` and the executable path printed by the installer.

The tested baseline is Ubuntu 24.04 on WSL 2 with Python 3.12 and systemd 255. `doctor` reports each feature separately. Its exit code reflects controlled-job readiness. A blocked control preflight can still leave process and host monitoring available. See [WSL setup](docs/INSTALL_WSL.md) for filesystem and systemd requirements.

## Find busy processes

```sh
"$HOME/.local/bin/wsl-resource" processes monitor --interval 2 --duration 10
"$HOME/.local/bin/wsl-resource" dashboard
```

Open the complete loopback link printed by the server, including the part after `#`. An address copied from an open dashboard page does not work, because the page removes that part. Keep the link private because the per-launch token permits viewing local measurements and requesting real limit tests. If the port is busy, use `dashboard --port 0`. Closing the browser leaves the server and any test running. No startup service is installed.

Compare [Overall WSL usage](docs/DASHBOARD.md#overall-wsl-usage) with a selected workload. CPU covers all logical CPUs, RAM used is total minus available, and swap used is total minus free. The overall, shared GPU and workload charts pause, inspect and resume together. Overall charts remain available with no jobs or matching rows.

The default process view covers your Linux user. In the dashboard, filter by name or PID and sort by CPU, RSS or read/write rate. For a shorter terminal view, try `processes monitor --sort memory --limit 10` or add `--agents-only` for recognized candidates. Rate columns need two samples of the same process. Missing measurements appear as gaps. Check the coverage indicator before concluding that a process is absent. `--scope all-readable` explicitly broadens the CLI view to other readable processes. Use `--process-scope all-readable` on the dashboard.

The dashboard's default `auto` mode shows individual processes and the **Sessions** list: agents found through their own session records and process trees and, when the Orca IDE is installed, Orca's sessions. Without Orca the dashboard notes that Orca is not installed and stays healthy. Choose `dashboard --discovery process` for a view that never invokes Orca; its Sessions list still shows the agents found without Orca. Choose `dashboard --discovery orca` for Orca session trees only, without the generic process list and without the sessions found without Orca. `--session-sources` chooses the session sources directly. Jobs, host monitoring and optional shared NVIDIA readings are separate from discovery mode.

The defaults are `dashboard --interval 2 --idle-interval 40 --session-interval 6`. The dashboard samples every two seconds while somebody looks at it, and every 40 seconds while [nobody does](docs/DASHBOARD.md#hidden-tabs-and-collapsed-charts). Sessions found without Orca are refreshed in every sample. The Orca target uses the larger of `--interval` and `--session-interval`. Between healthy Orca checks, newer frames can reuse the last reading without adding another session chart point. Check the [source age and retry countdown](docs/DASHBOARD.md#when-gpu-or-orca-readings-fail) before comparing readings. Repeated GPU or Orca failures delay only that source's next attempt. The missing observations leave gaps. The dashboard never fills them with zeros or reconstructs them later.

Candidate agent labels are hints from exact-name matching. They cannot establish a provider identity or grant control. From the extracted release, try the [example rules](examples/agents.toml).

```sh
"$HOME/.local/bin/wsl-resource" processes status --agent-rules examples/agents.toml --json
```

Rules using `argv_basename` opt into bounded command-line reads for your own processes. The output omits argument contents. See [process discovery](docs/PROCESSES.md) for rule syntax, privacy and sampling limits, and the [dashboard guide](docs/DASHBOARD.md) for charts and simulations.

## See your agent sessions

```sh
"$HOME/.local/bin/wsl-resource" sessions status
"$HOME/.local/bin/wsl-resource" sessions monitor --interval 2 --duration 10
```

Each row is one agent process, such as Claude Code or Codex, and every process it started. The row names its source: Orca, the agent's own session record, or the process tree alone. Orca is optional: without it the commands print `Orca is not installed.` and list the agents they find. A new agent gets its row once it has run for 3 seconds. `sessions status` observes twice, one second apart, so that its rows show CPU rates. Add `--record` to `sessions monitor` to save the observations for `sessions report`. See [sessions](docs/SESSIONS.md#observe-agents-without-orca) and [what the monitor reads](docs/SESSION_OBSERVATIONS.md#what-the-local-sources-read).

## Check resource limits in Simulation

Monitoring is read-only. Opening the dashboard, switching tabs and playing illustrative scenarios start no jobs. To check this machine, use **Simulation → Real limit tests**. **Run selected** requests one case. **Run all** requests five cases in order, up to six jobs. These actions require authentication and start a preflight. A busy or unverifiable controlled group blocks the test. The fixed plans require at least 512 MiB available RAM and use zero swap. The memory case deliberately triggers a job-local out-of-memory kill. The task case expects a refused fork.

Read the [fixed budgets and expected results](docs/DASHBOARD.md#real-limit-tests) before starting. **Stop test** requests cancellation of this server's test jobs only. Wait for cleanup confirmation. If cleanup is unverified, preserve the evidence and inspect the problem before any retry. Ctrl-C in the server terminal shuts down the dashboard and requests cancellation of its active test. No test targets existing workloads, tests GPU quotas or protects the whole machine.

## Run a bounded job

Controlled jobs need a working systemd user manager and delegated cgroup-v2 CPU, memory and task controllers. The launcher checks kernel limits before releasing the payload. Try a small command when the control preflight passes.

```sh
"$HOME/.local/bin/wsl-resource" run --profile review --name example \
  --session-id example-session -- /usr/bin/true
"$HOME/.local/bin/wsl-resource" status
"$HOME/.local/bin/wsl-resource" sessions report declared:example-session
```

Use `run --help` for CPU, memory, swap, task and wall-time settings. Only a verified owned job can be stopped with `stop JOB_ID`. Existing Linux processes and observed agent sessions remain observation-only. Their rows can overlap job and session measurements. Avoid summing these scopes. Shared GPU readings cannot identify per-agent usage or enforce GPU quotas. See [sessions](docs/SESSIONS.md) and [measurement details](docs/MONITOR.md).

## History and removal

The browser keeps up to 180 live samples in memory. The separate [completed-job cache](docs/RECORDS.md#completed-job-history-in-the-dashboard) belongs to the dashboard server. Closing the server clears its summaries and leaves saved jobs intact. Process discovery does not record history automatically. Dashboard test results last only for that server's lifetime. Test jobs use temporary private storage. See the [runbook](docs/RUNBOOK.md#real-limit-tests-for-humans-and-ai-operators) if cleanup is unverified.

Jobs started with `wsl-resource run` save records, and `sessions monitor --record` explicitly saves session observations. New installations normally use `~/.local/state/wsl-resource` or the corresponding XDG state directory. A sole legacy `delta-resource` store is reused in place. Use `WSL_RESOURCE_STATE_DIR` to select a private directory. The [state selection guide](docs/INSTALL_WSL.md#choose-a-record-directory) explains how to resolve conflicting paths.

After your jobs finish, check any real test's cleanup and stop the dashboard. Run `python3 install.py --uninstall` from the extracted 0.9.2 release. Repeat your `--prefix` option if applicable. The uninstaller preserves records and unrelated files. It also deletes the dashboard's Orca CLI compile cache.
