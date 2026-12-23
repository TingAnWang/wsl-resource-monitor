# WSL Resource Monitor dashboard

After [installing WSL Resource Monitor](INSTALL_WSL.md), start the dashboard in a WSL terminal. For a custom prefix, use the executable path printed by the installer.

```sh
"$HOME/.local/bin/wsl-resource" dashboard
```

The first line it prints is the link, the next a reminder to copy all of it, the third names the [session sources](#agent-sessions-without-orca), and the fourth the rules for [alerts](#alerts-and-notifications):

```
Open http://127.0.0.1:8765/#token=…
Copy the whole link, including the part after #. Without that part the page shows no data.
Session sources: orca, claude, process-tree; labels: none
Alerts: waiting 15 s, finished 60 s, job, memory 90% for 60 s
```

Open the complete link printed in that terminal. The part after `#` is the access code. The page removes it from the address bar as soon as it has loaded and keeps it for that tab only, so an address copied from an open dashboard does not work in another tab. The dashboard uses port 8765 by default. Choose another with `--port 8766` or a free port with `--port 0`. It serves only on your machine's loopback address. Keep the printed link private. Its access token authorizes reading local measurements and starting or cancelling [real limit tests](#real-limit-tests). Each server restart prints a new link.

Closing a tab leaves the server and any test running. Ctrl-C in the server terminal shuts down monitoring, which can take up to about two and a half seconds, mostly while the GPU reader's `nvidia-smi` exits, and requests cancellation and cleanup checks for that server's own active test. Other jobs and agents keep running. The dashboard installs no startup service and does not save monitoring observations automatically. For saved session history, use `sessions monitor --record` separately.

## Overall WSL usage

In **Live**, start with **Overall WSL usage** to see how busy WSL is before selecting a workload. The three charts use the same Linux kernel samples as the host cards. They include agents and other Linux activity, even with no jobs running or no row selected. Searching, filtering, changing pages or selecting a workload leaves these totals unchanged. The dashboard never adds overlapping process, session and job rows to calculate them.

| Chart | How to read it |
| --- | --- |
| **CPU** | Busy time across all logical CPUs visible to WSL. One busy CPU on an otherwise idle eight-CPU system accounts for about 12.5% overall. The same workload can show 100% under **CPU / core**. |
| **RAM used** | Total RAM minus the kernel's estimate of available memory (`MemTotal − MemAvailable`). |
| **Swap used** | Total swap minus free swap (`SwapTotal − SwapFree`). Zero capacity with zero free swap means **No swap configured**. |

These totals describe the WSL kernel's view. Windows application CPU and RAM usage fall outside it. Capacities describe the resources visible to Linux. For a job's enforced limits, inspect the job itself.

To compare a spike with a workload, select the row and move the **Inspect** slider beside the overall charts. The overall, **Shared GPU** and workload inspectors pause together at the same dashboard frame. You can also use **Pause** or **Pause view**, then move any of the three sliders. Compare the sample times and readings, allowing for different measurement windows. A [GPU query](#gpu-history) or [Orca observation](#orca-sampling-and-freshness) can start before the frame displaying its result. **Resume** or **Resume view** returns all three to the newest frame.

The header shows the dashboard's own cost under the sample age: CPU of the server and its child processes over up to the last 30 seconds as a share of one core, and the server's resident memory. Sampling continues while a visible page is paused. The browser keeps up to 180 live samples, including the paused sample. Older readings can expire. A measured zero stays zero. Missing or invalid readings appear as gaps or dashes, and a capacity change breaks the affected line. The samples of a time when the tab was hidden appear as [single points](#hidden-tabs-and-collapsed-charts), because they are about 40 seconds apart. If sampling fails, the last readings can stay visible. Check sample age and health. The next fresh sample starts a new segment. Repeated polls of the same sample add no points.

### Hidden tabs and collapsed charts

The server keeps sampling when you pause inspection, collapse a chart or open **Simulation**. The page times each request to arrive just after the server publishes a new sample, using the sample's age and the server's own tick duration, never the difference between the two clocks. On average it makes at most 1.25 requests per sampling interval, which leaves room to retry a sample that was published late. A sample can still be skipped, breaking the chart lines, when a response takes nearly the whole sampling interval (simulated at a 2-second interval: responses of up to 1.9 seconds kept every sample, 1.96 seconds lost every other one) or when tick durations swing across most of the interval.

You can leave the dashboard open in a background tab. From 0.9.2 a hidden tab does not count as somebody looking. The server is **idle** when nobody looks: no visible page and no other program has asked for its readings for 10 seconds, or for five sampling intervals if that is longer. While idle it samples once per idle interval, 40 seconds by default (`--idle-interval`). While the alert rule `waiting` or `finished` is on, two things bring a sample earlier, and the server stays idle: a changed record of a Claude session, at most once in 10 seconds, and the moment at which a pending alert can begin, at most once per sampling interval. The hidden page asks once per idle interval too, takes the sample the server has and draws nothing. With [notifications](#alerts-and-notifications) on and an idle interval of more than 5 seconds it asks every 5 seconds instead, which does not wake the server either. A visible page in another tab or window keeps the server at its full rate.

When you show the tab again, the page asks at once and the server takes a new sample for it. Until that answer arrives, or the page gives up on it after six seconds, the header keeps its last state and shows the true age of the last sample. It does not say **Stale** just because the tab was hidden. If the answer still carries an old sample, the header says **Stale**. If no answer comes, it says **Offline**. A paused sample stays pinned. In the first new sample CPU is averaged over the time since the sample before it, up to 40 seconds, and the dashboard's own CPU cost can show a dash. The next sample, one sampling interval later, has the usual rates. With Orca, the first sample can also read **Partial** and warn that Orca session identities may be out of date, because the cached Orca metadata can be more than 60 seconds old by then. The dashboard refreshes it at once, and the warning is normally gone with the next sample.

The charts show the hidden time as single dots, because a line means samples at the normal rate. There is one dot per idle interval or, with notifications on, one for each sample that the server took. With the default intervals:

| Tab hidden for | What the charts show on return |
| --- | --- |
| 30 seconds | The earlier line, a gap, then the live line |
| 10 minutes | The earlier line, about 15 dots, then the live line. With notifications on and agents at work there can be 60 dots or more, because of the earlier samples named above |
| A night | About the last two hours as dots, since the page keeps 180 samples; with notifications on and agents at work it can be only the last half hour. New samples replace them within about six minutes |

If the idle interval is not longer than three sampling intervals, for example with `--interval 14`, the dots are joined by a line.

If you pause and inspect one of these dots, its GPU and session lines can say **stale**: their age is the age at the moment the hidden page asked, up to 40 seconds.

Browsers can slow or freeze a background tab. Then there are fewer dots or none for that time, and the page still asks at once when you return. A browser that discarded the tab to save memory loads the page again, with empty charts. With an older server, or with `--idle-interval off`, a hidden page keeps asking at the normal rate, and its header can say **Stale** for a moment on return if the browser delayed its requests.

Use **Hide charts** under Overall WSL usage or **Hide details** under Shared GPU to skip drawing that panel's plots. The header and sample controls still follow the shared cursor. The GPU selector stays available when multiple devices are present. Expand the panel to see the retained history at the current cursor. Collapsing a panel does not change server sampling or cancel a real test.

## Alerts and notifications

From 0.10.0 the server looks at every sample for something worth telling you: an agent waits for your answer, an agent has finished, a controlled job failed, or memory runs short. It decides what is an alert and writes the sentence. The page lists the alerts and, if you allow it, raises a browser notification for each new one.

**Alerts**, at the top of the live view, shows up to 64 active alerts, oldest first, and below them up to 64 that have ended, newest first. An active alert has a filled dot and the time it began (**Since**). An ended one has a ring and its times, or one time for an event such as a failed job. Click an alert about a session or a job to select its row; the sentence is plain text while the sample on the page has no such row. The tab's title counts the active alerts, such as **(2) WSL Resource Monitor**, also while the tab is hidden. The list and the count need no permission. With an older server, or with `--alerts off`, there is no list and the title stays plain.

### Switch notifications on and off

Click **Enable notifications** and allow them when the browser asks. The page asks on that click and at no other moment. The text beside the button says how things stand:

| Text | Meaning |
| --- | --- |
| **Not asked** | The browser has no answer from you for this address, also after you closed its question without one. |
| **Notifications on** | New alerts raise notifications. |
| **Paused in this tab** | You paused them here. |
| **Blocked by the browser** | You or a setting refused them. The page cannot ask again; allow them in the browser's settings for this address. |
| **The browser refused to show a notification** | Notifications are allowed, but the browser did not show one. The page raises no more until you reload it. |
| **Not supported here** | This browser offers pages no notifications, or the address is not a secure one. Browsers count `http://127.0.0.1` as secure. |

**Pause notifications** stops them for this tab, also after you reload it, until you click **Resume notifications**. Alerts that arrive meanwhile are listed and counted, and raise nothing afterwards. To switch notifications off for good, withdraw the permission in the browser's settings.

The permission belongs to the address with its port, such as `http://127.0.0.1:8765`. A dashboard on another port asks again, and so does `localhost`. Any other program that later serves a page at the same address and port inherits the permission.

### What raises a notification

A new alert raises one notification with the server's sentence while the tab is hidden or its window does not have the focus. More than three new alerts at once become one notification with their number. Click a notification to bring the tab forward; if it tells of a single alert and the page has its row, that row is selected. If the row has changed its key since the notification was raised, because Orca's list failed or came back meanwhile, the click brings the tab forward and selects nothing; the entry in the list **Alerts** leads to the row.

A notification that an agent waits for you asks the browser to keep it on the screen until you dismiss it, and so does one for several alerts if an agent waits among them. The others disappear by themselves. When the server says that a wait is over, the page closes its notification. It does not close one for several alerts, nor one from before you reloaded the page or the dashboard was restarted, nor any once the access code is refused: these stay until you dismiss them.

These alerts are listed and counted but raise nothing: one that arrives while you look at the tab, one that comes back within a minute of its end, except an agent's wait, and one that began more than 60 seconds before the page was loaded. An agent's new wait raises a notification however soon it follows the last one, if the agent's own record reports it. Two waits that only Orca's list reports count as one if the server saw no other state between them. A wait that was over before the page heard of it raises none. A tab raises no alert twice, also after a reload. Each open tab decides for itself, but tabs of one browser use the same tag for the same alert, so that the browser can show it as one.

### What cannot be promised

- Nothing arrives without an open dashboard tab in a running browser, or while the browser has frozen or unloaded the tab to save power or memory. The alerts are in the list when you return.
- Nothing arrives after the dashboard was restarted until you open its new link: the old tab's access code is refused.
- Nothing arrives while the system hides notifications, for example with Do Not Disturb on, or with the browser's notifications switched off in Windows. The page cannot see this and still says **Notifications on**.
- A notification is usually there within seconds of the sample that found the alert, because a hidden page with notifications on asks at least every 5 seconds or, with `--idle-interval off`, right after each sample. A browser that slows hidden pages can delay it to about a minute.
- An alert is as late as the sample that finds it. While nobody looks, the server can take up to one idle interval, 40 seconds by default, until its next sample. A wait that only Orca's list reports can then take about two minutes to be seen.
- One wait can raise two notifications: when the agent's record cannot be read for more than a minute, when Orca's list fails while only that list reports the wait, and when the dashboard is restarted. The [API document](DASHBOARD_API.md#what-an-alert-cannot-promise) has every case.

A hidden page asks every 5 seconds only while notifications are on, not paused, the server's alerts are on and the idle interval is longer than 5 seconds. These requests take the sample the server has and do not count as somebody looking. In every other case, also with `--idle-interval off`, the page asks as described under [Hidden tabs](#hidden-tabs-and-collapsed-charts).

## Find a busy process

The default **Live** view can inspect individual Linux processes without Orca. It starts with your Linux user. Monitoring is read-only. Selecting a process gives no permission to stop it, change its priority or put it under new limits.

1. Under **Workloads**, choose **Processes**. Wait for two comparable samples before interpreting CPU or storage rates. A dash indicates an unavailable measurement. A measured zero appears as zero.
2. Sort by **CPU / core**, **RSS**, **Read rate** or **Write rate**. Select **High first** or **Low first** to reverse the order. Missing values sort last in both directions.
3. Search by part of a task name or candidate label, ignoring case, or enter an exact numeric PID. **Agents only** keeps processes with a single matching agent rule. Multiple matches are ambiguous. A label suggests a candidate and cannot verify provider identity, model, ownership or permission to manage it.
4. Select a row to inspect CPU, resident memory, storage reads and writes, thread count, parent PID and Linux user ID.
5. Use **Prev** and **Next** to browse 25 rows at a time. Sorting and search cover the entire returned sample. If the selected process moves to another page, **Show selected** locates it.

At the same sample, selecting a row, searching, filtering, sorting or changing pages updates the list and any affected workload charts. The dashboard keeps the overall and GPU plots in place. To compare two workloads at the same moment, pause first, then switch rows. Moving the shared cursor or resuming the live view updates all three panels together.

CPU, RSS and thread count describe the selected process. The monitor does not recursively sum its children. Storage rates come from Linux `/proc/PID/io` byte counters and can differ from physical disk activity. After a parent waits for a child, Linux can include the child’s I/O in the parent’s counters. Adding the parent’s readings to earlier readings from the child’s row can count the same bytes twice.

The scope line reports how many processes the probe saw, sampled and returned. The probe inspects at most 4,096 candidates and returns at most 512 rows. Check coverage notes for unreadable counters, a partial census or truncation. Expected gaps do not make the header **Partial** (from 0.9.0): the table stopping at 512 rows while the sums cover every sampled process, a process that exited during the scan, and readings the kernel does not let your user read (for example the executable and storage counters of a process your user may not trace) are reported as counts instead. A capped PID listing or a file that should have been readable still makes it partial. A second line sums CPU, RSS and threads over every sampled process. When rows are left out, the notice says how many sampled processes are not listed and sums them the same way. A sum reads **at least** when some processes have no reading yet, with their count beside it; a process seen for the first time has no CPU rate. **unavailable** means no sum, never zero. An absent process may have exited or fallen outside a sample.

If the recorded identity changes for a PID, the inspector keeps the histories separate. Linux may have reused the PID, or the monitor’s access to namespace information may have changed. Select the current row to inspect its readings.

### Choose what to discover

| Dashboard option | Effect |
| --- | --- |
| `--discovery auto` | Default. Include individual processes, the agent sessions found without Orca and available Orca observations. |
| `--discovery process` | Observe individual processes without calling Orca. **Sessions** still lists the agents found without Orca. |
| `--discovery orca` | Skip generic process discovery and the sessions found without Orca. **All** lists Orca sessions and controlled jobs. Orca not installed is a normal state here too, unless `--orca-cli` names a CLI. |
| `--interval SECONDS` | Base target for host, jobs and enabled process sampling while somebody looks at the dashboard. Defaults to 2 seconds. |
| `--idle-interval SECONDS` or `off` | Target between samples while [nobody looks](#hidden-tabs-and-collapsed-charts) at the dashboard. Defaults to 40 seconds, or to `--interval` if that is longer. A number below `--interval` is refused. `off` keeps sampling at `--interval` all the time. |
| `--session-interval SECONDS` | Requested interval for Orca session trees. Defaults to 6 seconds and cannot make Orca run faster than the base sampler. |
| `--session-metadata-interval SECONDS` | Target age before Orca agent and terminal metadata is refreshed while somebody looks at the dashboard. Defaults to 30 seconds and never falls below the Orca interval. |
| `--process-scope all-readable` | Include readable Linux processes belonging to other users. The default is `user`. |
| `--agent-rules PATH` | Load agent recognition rules from a TOML file when the dashboard starts. |
| `--session-sources LIST` | Where session rows come from: a comma-separated list of `orca`, `claude`, `codex`, `process-tree`. Defaults to `orca,claude,process-tree`; with `--discovery orca` only `orca` applies, with `--discovery process` `orca` is dropped. Naming a source the discovery mode excludes is refused. |
| `--session-labels LIST` | Opt-in row labels: `directory` (the last part of the agent's working directory), `name` (the session name Claude Code records), or `none` (default). |
| `--alert NAME=VALUE` | Set one alert rule; repeat it for more. `waiting=SECONDS` (default 15): an agent waits for you. `finished=SECONDS` (default 60): an agent ends its turn after at least that much work. `job=on` (default): a controlled job fails. `memory=PERCENT/SECONDS` (default 90/60), `swap`, `gpu-memory` and `session-memory=MIB/SECONDS` (default off): that much is in use for that long. `NAME=off` turns a rule off. See [alert rules](DASHBOARD_API.md#alert-rules). |
| `--alerts off` | No alerts, whatever `--alert` says. |
| `--claude-config-dir PATH`, `--codex-home PATH` | The agents' own directories, when not `CLAUDE_CONFIG_DIR` or `~/.claude`, `CODEX_HOME` or `~/.codex`. |

For example, to inspect readable Linux processes without Orca, start the dashboard with the following options.

```sh
"$HOME/.local/bin/wsl-resource" dashboard --discovery process --process-scope all-readable
```

### Agent sessions without Orca

From 0.9.0 the session list also shows agents that run outside Orca. Each row is one agent process and everything it started. Without Orca the dashboard learns the session from the agent itself: Claude Code's own session record, or the conversation file a Codex process keeps open (`--session-sources` with `codex`). A row with a session ID is **verified**; a process that serves several sessions, or two processes that claim one session, is **ambiguous**; a process with no session evidence is shown as its process tree (**unmapped**), still with its CPU, memory and task readings. An agent that Orca reports keeps its Orca row and gets no second row; a new agent in an Orca terminal waits until Orca has had a chance to confirm it (at most 30 seconds), so it does not appear twice. Every new row waits until its agent has run for 3 seconds. An agent started by another agent counts in the outer row.

The startup output names the session sources in effect. When Orca is not installed, the dashboard notes it and stays healthy; when Orca is installed but fails, its warning appears and the header shows **Partial**. Labels are off by default; with `--session-labels directory` a row also carries the last part of the agent's working directory, which the page of version 0.8.0 does not show. See [local session rows](DASHBOARD_API.md#local-session-rows) for the fields and [session observations](SESSION_OBSERVATIONS.md#local-session-sources) for what is read.

The [process guide](PROCESSES.md) covers exact matching, built-in names, optional interpreter rules and terminal commands. The default matching rules do not read command lines. A custom `argv_basename` rule opts into a bounded read for current-user candidates. The dashboard receives normalized names and recognition results. It does not show command lines or environment contents.

### Read the session list

Under **Workloads**, **Sessions** lists the agent sessions and **All** adds the controlled jobs. Below the session status line, a summary names each session source and its state, for example "Orca: not installed, which is fine · Claude Code records: 1 session · Process tree: 1 agent · Off: Codex files". Only **failing** is a failure and appears in amber; **starting** and **on, none to check** are normal. Grey notes below it are counts that need no action, such as agents that are still starting, waiting for Orca or running inside another agent. A failure that the status line does not already list appears in the amber notice style.

The second line of each row starts with the state the agent reports about itself, if it reports one: a mark, a word and how long the state had lasted when the row was last observed, such as **● Busy 12 min**.

| State | What the agent reports |
| --- | --- |
| **● Busy** | It is working. For Claude Code, busy includes background agents of the session, so it can last after the agent's own turn has ended. |
| **○ Idle** | Its turn has ended. |
| **◐ Background commands** | Its turn has ended; commands it started are still running. |
| **◆ Waiting for you** | It waits for an answer from you. |
| **State not known to this page** | It reported a state that this version does not know. |

The state is the agent's own statement, not a measurement. It comes from Claude Code's session record or from Orca's agent list, which gives no age. The monitor passes it on and cannot check it, so an agent that hangs can go on showing the state it reported last. CPU and memory are measured separately and neither confirm nor contradict it. Outside Orca, agents other than Claude Code report no state. A row without a state, also one whose session is not verified, leaves this part out. The colour of a state repeats its word and is never the amber or red of a failure.

The line then says where the row comes from: **Orca**, **Agent record** (the agent's own session record) or **Process tree only**. After that it says whether the session is verified, and names the terminal, such as **verified · pts/3**, **ambiguous, 3 sessions** or **no session ID**. A process-tree row is an ordinary row: it measures the agent and everything it started, without a session ID. Without labels a row is named after its session ID, or after its agent and root PID when it has none.

With `--session-labels`, the session name becomes the row's name because it tells apart sessions started in the same directory. The directory follows the agent in the second line, or becomes the name when the session has none. A labelled row also shows its root PID. A long label is cut in the list; hover over the name or move the keyboard focus to the row to read all of it. A **≥** before CPU or RSS marks a lower bound: some processes in the tree have no reading yet.

Select a row to see in the inspector the state its agent reports, for how long, who reported it (Claude Code in its session record, or Orca) and that the monitor cannot check it. **State: the monitor has no reported state for this session** appears when the session is not verified, when the monitor has no source of states for this kind of agent, when the agent's record holds no usable state, or when Orca calls the session inactive. Below that, the inspector says how the session was checked, one sentence for each reason the server gives and, where there is one, what you can do. For a session taken from an agent's own record, the inspector adds that the record is the agent's own statement: the checks catch accidents such as a reused PID or a record left by a crashed process, not a program of your user that wants to mislead. Only failures of the monitor appear in amber. For local rows these are an unreadable or unsupported record, two processes claiming one session, an incomplete census, a tree too large to follow and missing counters. For Orca rows they are incomplete Orca metadata, an unreadable identity and counter problems. Several sessions in one process, a missing session ID or a record from another PID namespace are explained in grey. The readings add the root PID and terminal. The line above the charts names the source and how long the agent has been running, and a chart subtitle starting with **Lower bound** means the same as **≥**.

An empty list says why: no agent is running, every source is off, agents are still starting or waiting for Orca, or agents without a session ID are not listed because `process-tree` is off. Pages of version 0.8.0 show the merged list under an "Orca" label.

## Orca sampling and freshness

The dashboard can check individual processes more often than Orca sessions. With the defaults below, host, job and individual process observations target two seconds while somebody looks at the dashboard. While it is [idle](#hidden-tabs-and-collapsed-charts), a sample at least every 40 seconds observes them and the Orca sessions together. The dashboard checks for Orca, reads agent and terminal metadata and samples the mapped process trees when the Orca observation is due.

```sh
"$HOME/.local/bin/wsl-resource" dashboard --interval 2 --session-interval 6
```

The effective Orca interval is the larger of the two settings. To request an Orca observation on every two-second cycle, use `--interval 2 --session-interval 2`. With `--interval 10 --session-interval 6`, the Orca target is ten seconds. A slow probe or the wait for the next base cycle can make the gap longer. `--discovery process` disables Orca entirely. These options leave the separate [sessions monitor command](SESSIONS.md) unchanged.

Each Orca observation reads the process trees again but reuses cached Orca metadata. A background worker refreshes the metadata every 30 seconds while somebody looks at the dashboard, sooner when agent processes start, stop or lose verification, and only as needed to keep it usable while nobody looks: every 80 seconds with the defaults, about every 84 seconds with `--idle-interval off`. Changes that exist only in Orca, such as a new session ID after `/clear`, can take about 30 seconds to appear on a visible page. With `--idle-interval` of 90 seconds or more, set `--session-metadata-interval` to more than a third of it. Otherwise the metadata expires between two idle samples, and the Orca rows are missing from the samples of an idle time. The session status line shows how old the cached Orca metadata is and turns amber once it is older than twice the metadata interval. With a local session source on, the line is labelled **Sessions**, describes the merged list and calls the metadata **Orca metadata**. A new or replaced agent shows **waiting for confirmation** for about 10 seconds after it starts, until metadata fetched after its start confirms it. See [Orca source metadata](DASHBOARD_API.md#orca-source-metadata).

To start the Orca CLI faster, the dashboard gives it a private Node compile cache at `$XDG_CACHE_HOME/wsl-resource/orca-cli`, or `~/.cache/wsl-resource/orca-cli` when `XDG_CACHE_HOME` is unset or relative. The dashboard creates the directory with mode 0700 and uses it only if it is a real directory owned by you, below a base directory that is yours and that others cannot write. Otherwise the CLI runs without a cache. The dashboard checks these directories before every refresh and then passes the path to the CLI, so the directories above the base are trusted, like the rest of your home directory: only you or root can rename them. Set `WSL_RESOURCE_ORCA_COMPILE_CACHE=0` to turn the cache off. Session commands never use it. The uninstaller removes it.

Read the Orca status and age when comparing a session with a process. A new host frame may show the most recent Orca rows again. For example, a session sampled at 12:00:00 may still appear as **cached** in a 12:00:04 frame. Its history gains no new point until another Orca measurement arrives.

Age counts from the start of the latest Orca attempt, even if it failed. While paused, **age at read** freezes that age at the moment the dashboard first read the inspected frame. It includes collection time and any polling delay. Check warnings even if the host readings look current.

An unavailable source, a failed observation or an identity change breaks the session trend. A missing reading does not mean that the agent stopped. Session CPU uses the elapsed time between comparable Orca observations with verified membership. After a lost baseline, allow two comparable observations before interpreting the rate. See [Orca source metadata](DASHBOARD_API.md#orca-source-metadata) for the exact fields.

## When GPU or Orca readings fail

**Check the source label as well as the frame age.** A fresh host sample can arrive while the GPU or Orca is unavailable. The GPU label remains visible when you collapse its details. Each label shows the status and age of the last completed attempt. On failure it also shows the consecutive failure count and when a retry is due. **Retry in progress** means a new GPU query is underway. The previous failure remains visible until a result arrives. Pausing freezes the status, age and countdown at the first read of the inspected frame. Resume for live values.

The dashboard schedules retries independently for GPU and Orca. The first failure waits one normal source interval. Each subsequent failure doubles the delay up to the larger of 60 seconds and that source's interval. With the default settings the waits are 2, 4, 8, 16, 32 and then 60 seconds for GPU, and 6, 12, 24, 48 and then 60 seconds for Orca. A usable observation, even with partial coverage, resets that source's delay. Disabled Orca discovery makes no attempts.

The wait normally starts when the attempt begins. If the failed probe already took that long, the wait starts when it finishes. **Retry due** means eligible at the next sampling opportunity, which can be one idle interval away while the dashboard is idle. A late sampling cycle or a previous GPU query still exiting can delay the next reading. There is no burst of catch-up probes. The other source, host, job and enabled process checks keep their normal schedules.

During a wait the dashboard skips that source. A gap gives no evidence of zero usage. Missing observations stay missing, even after recovery. A measured zero remains zero. The dashboard cannot reconstruct short-lived activity during that gap. Retry delays apply only to live dashboard observations. They leave job logging, result writing and explicit [session recording](SESSIONS.md#observe-an-existing-orca-agent) unchanged.

## Other live measurements

Host cards show Linux-visible CPU, RAM, swap and available shared GPU readings. The shared controlled slice shows the aggregate budget for wrapped jobs when its measurements are available. Discovery mode leaves host, GPU and job monitoring enabled.

- **Sessions** shows observed session process trees and sampled RSS memory, from Orca and, from 0.9.0, from the [local session sources](#read-the-session-list). Their existing controls are unchanged. RSS can count shared pages more than once, and nested trees can overlap.
- **Jobs** show cgroup usage and verified limits for commands started with `wsl-resource run`. [Live observations](MONITOR.md#observing-several-live-jobs) can share reads within a single snapshot. Each job still requires its own identity and counter checks. Completed jobs show historical outcomes and totals. The server can [reuse a summary](RECORDS.md#completed-job-history-in-the-dashboard) after validating current log bytes. A tighter parent limit can also affect a job.
- **CPU / core** uses 100% for one fully occupied logical CPU. This differs from the host card's percentage across all logical CPUs. Short samples can exceed a quota line.
- **Controller events** describe session and controlled-job status changes and increases in throttling or OOM counters. The first reading establishes a baseline. Generic process discovery does not generate start or exit events.

Keep process RSS, session RSS, cgroup memory and shared-slice memory separate. The same activity may appear in multiple views. Task counts and limits are available for verified jobs, but live task-limit hit counts are currently unavailable.

To observe a new bounded command, launch it separately using the commands in the [session guide](SESSIONS.md). To select a state directory, set `WSL_RESOURCE_STATE_DIR` consistently for the launcher and dashboard.

## GPU history

The **Shared GPU** panel shows device utilization and VRAM history, memory-interface activity, temperature, power draw and the driver-reported power limit when available. The dashboard requests device telemetry and skips the separate NVIDIA compute-process query. Individual Linux process discovery still works independently. With multiple devices, use the device selector. Its selection is independent of the selected agent or job.

The GPU status line ends with the mode. In **stream mode**, the default since 0.8.0, one long-running `nvidia-smi` reports several times per sampling interval and the dashboard publishes the newest complete reading on each cycle. **one-shot mode** means one query per reading, as in 0.7.1, after the stream failed; the dashboard retries the stream after 60 seconds, then after twice as long each time up to an hour. Host sampling continues in both modes. **Waiting** means the first result has yet to arrive. Once a result arrives, the page shows **Received** in stream mode, where the time and **age** count from the arrival of the reading, and **Query started** in one-shot mode, where they count from the start of that completed query. **Probe in progress** or **Next probe in progress** means a query is underway, or a new stream has started and has not delivered its first reading. The budget shown beside it is five seconds at the default interval (in stream mode, the larger of five seconds and two loop periods). A result can take longer to appear because the sampler publishes it on a dashboard cycle and the browser polls for updates. In one-shot mode the first frame after an idle time can therefore show a reading that is up to about 40 seconds old, marked with its age. Stopping the dashboard waits up to two seconds for the stream child to exit. See [NVIDIA telemetry](MONITOR.md#nvidia-telemetry) for the queries and fallbacks.

For example, a one-shot query started at 12:00:00 can first appear in the 12:00:04 frame. That frame gets one GPU point even if another probe has started. If the 12:00:06 frame repeats the result, **cached** identifies the last reading on the card and beside the sensors. The chart shows a dash at that frame and keeps the original point. A failed query clears current readings. A successful 0% reading remains visible as zero.

The GPU inspector shares the [overall and workload timeline](#overall-wsl-usage). Device identity keeps a chart attached to the same physical GPU if its enumeration index changes. Missing devices, unsupported fields and unavailable samples produce gaps or dashes. An unidentified device can show current readings but cannot establish a history across samples.

VRAM is displayed in MiB. Memory-interface busy means the percentage of the driver's sample window during which device memory was read or written. The driver power limit is a device setting. These shared readings may include work outside WSL. The monitor cannot verify per-agent GPU ownership or enforce GPU quotas. Remote model inference is outside the laptop's GPU measurements. [NVIDIA's telemetry reference](https://docs.nvidia.com/deploy/nvidia-smi/index.html) and [WSL limitations](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) describe these distinctions.

## Simulation view

**Simulation** has two separate activities. To explore the controls without running a job, choose an illustrative scenario and play, pause, restart or scrub its timeline. The browser draws examples of normal usage, CPU throttling, memory limits, task limits, wall timeout and missing telemetry. These charts always use illustrative data and provide no evidence of enforcement. Actual test outcomes appear in the **Real limit tests** panel.

Opening the page, switching views, changing the selection, polling status and playing an illustration launch no test jobs. Returning to **Live** during a real test leaves it running. The live indicator shows activity, and the overall charts can reflect the test's resource use.

## Real limit tests

These optional checks start **real temporary jobs** inside WSL. Read the plan first, especially the expected memory kill and refused task creation. In **Simulation**, select a **Test case** and choose **Run selected** once, or choose **Run all** for all five cases in this order. A full run uses up to six jobs because the last case uses a pair. You cannot supply a command, target an existing workload or change a limit here.

| Case | Jobs | CPU per job | RAM per job | Tasks per job | Wall limit per job | Expected evidence |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| CPU throttling | 1 | 35% | 96 MiB | 12 | 12 s | A roughly 3.2-second CPU loop raises throttling counters. |
| Memory limit | 1 | 40% | 64 MiB | 12 | 12 s | Bounded allocations trigger a job-local out-of-memory (OOM) kill. Check kernel evidence as well as the outcome. |
| Task limit | 1 | 40% | 96 MiB | 8 | 12 s | A parent and seven children fill the budget. Linux refuses the next fork with `EAGAIN`. |
| Wall timeout | 1 | 40% | 96 MiB | 12 | 5 s | The deadline ends the job, including a descendant that ignores the initial termination signal. |
| Shared budget and stop/cancel | 2 | 50% | 96 MiB | 12 | 18 s | The pair shares CPU throttling. Stopping one leaves its sibling running. The test then cancels the sibling through its launcher. |

All jobs and their shared slice have **zero swap**. The slice caps the group at **60% of one logical CPU, 256 MiB RAM and 24 tasks**. Each CPU percentage uses one logical CPU as its denominator. Short measurements can exceed the nominal percentage. Wall limits apply to individual jobs. Setup and cleanup also take time.

### Before work starts

The server checks [controlled-job prerequisites](INSTALL_WSL.md#when-controlled-jobs-are-blocked), verifies that the controlled group is unused and requires at least 512 MiB available RAM. Only one test run per Linux user may hold the test lock across dashboards. Missing prerequisites, a busy or unknown group, another test or unresolved prior cleanup can block a run. Wait for existing work to finish. Never stop an unrelated job to make room.

Before releasing test work, the runner checks the manifest, job and parent identities, and kernel limits from outside and inside the job. Available memory is a point-in-time reading. These limits reserve no resources and offer no whole-machine protection. The plan includes neither a GPU workload nor a system-wide pressure test. Shared GPU readings remain device telemetry without hard GPU quotas.

### Results and cancellation

Expand a case to compare expected and observed checks. Read elapsed time, case counts and cleanup separately. An expected OOM kill, fork refusal or timeout can be a passing check. A missing measurement cannot prove success. CPU seconds sum the last available counters from that case's jobs. Peak memory is the largest **single-job** peak. Neither measures the whole machine.

**Stop test** requests cancellation of this server's current run. It targets only that run's test jobs and prevents later cases from starting. It differs from the planned stop and cancellation within the shared case. A failure, inconclusive result or uncertain cleanup also halts the sequence. A finished run can contain failures or cases that never ran.

Wait for the cleanup result. **Pending** means work remains. **Verified** means cleanup checks passed. **Not needed** applies when there were no test jobs to clean up. For **unverified**, preserve the private evidence and follow the [runbook](RUNBOOK.md#real-limit-tests-for-humans-and-ai-operators) before retrying. A stop click, a disconnected browser or a wall deadline alone cannot confirm cleanup.

If a response goes missing, use **Refresh status** on the same server. Check whether it accepted the run before taking any further action. If **Retry same request** appears, it reuses the original request ID and can start the job if the first request never arrived. Use it only if you still intend to run that plan on that server. The [test API](DASHBOARD_API.md#real-limit-tests) tracks requests and results in server memory only. Never assume an interrupted request failed or replay it across restarts. If the test panel reports an older API, check the installed version and the server that printed your current link.

## Connection and sampling

If the page says **Access required**, the sentence below it names the cause:

- **"The address of this page came without a usable access code."** The page was opened with a plain address such as `http://127.0.0.1:8765/`, for example one copied from another tab, or with a damaged link. Copy the whole link from the terminal line that starts with `Open`, including the part after `#`.
- **"The dashboard refused the access code of this page."** The link comes from an earlier start of the dashboard, or part of it is missing. A tab that stayed open while the dashboard was restarted shows this too. Every start prints a new link: copy the whole link from the latest line that starts with `Open`.

If the port is occupied, use a different port. If readings are delayed, check the frame age, [GPU and Orca status](#when-gpu-or-orca-readings-fail) and coverage notes. Multiple browser tabs share one server sampler, and one visible tab is enough to keep it at its normal rate.

The [API guide](DASHBOARD_API.md) documents access controls, bounded retention and measurement semantics. The [monitoring guide](MONITOR.md) and [session guide](SESSIONS.md) describe controller and session behavior.
