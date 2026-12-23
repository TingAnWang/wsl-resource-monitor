# WSL Resource Monitor validation

## 0.10.0 release status

**1,197 tests passed and 15 optional tests were skipped** out of 1,212 in the offline suite on 2026-12-23, on one WSL 2 laptop with 16 logical CPUs. The skips are 5 bounded systemd probes, 1 live process-census check and 9 live scenario tests. The page tests, run in Node, passed 170 of 170. The three compatibility tests among them, which show the server's frames to a page, also passed with the unchanged page of 0.9.2. With `WSL_RESOURCE_LIVE_TESTS=1`, the 17 tests in `tests.test_core` passed. They start real bounded jobs, including the 5 probes, and left no service unit behind.

The table names the commit of the development repository for each run.

| Commit | State of the code | Check | Result |
| --- | --- | --- | --- |
| `b3f430b` | The new folder name, after review | Offline suite, page tests | 952 run, 15 skipped, none failed; 124 of 124 |
| `9e5a357` | With the state an agent reports, after review | Offline suite, page tests | 1,018 run, 15 skipped, none failed; 138 of 138 |
| `2403627` | With the alerts on the page, after review | Offline suite, page tests | 1,018 run, 15 skipped, none failed; 170 of 170 |
| `04b91e0` | With the installer that replaces older versions, after review | Offline suite, page tests | 1,041 run, 15 skipped, none failed; 170 of 170 |
| `68c983e` | With the alerts of the server, after review: the whole program | Offline suite, page tests | 1,212 run, 15 skipped, none failed; 170 of 170 |
| `7effd80` | All documents except this section; the program is that of `68c983e` | Offline suite, page tests, live job tests | 1,212 run, 15 skipped, none failed; 170 of 170; 17 of 17 |

One run after two parts were put together failed. On `ad19cc9`, 1 of 1,156 tests failed: a page test used the server's frames as frames without alerts, and they now carry them. Commit `8716ebd` changed the input of that test, and the suite passed.

All eleven upgrade checks are part of the last run. Each one installs the published archive of an older version and writes records with it. For the ten versions from 0.3.0 to 0.9.2, 0.10.0 then replaced the installation and, installed anew, removed it. For 0.2.0 it refused to remove it and installed itself beside it. In all eleven, the old way worked as well: that version's own uninstaller first, then the installer of 0.10.0. The records were unchanged each time.

### Release archive

Two trial builds of `wsl-resource-0.10.0.tar.gz` (92 files) from `7effd80` were byte-identical, together with their checksum and manifest files. Every file matched the manifest, and none of the 329 relative links in the archive's 14 Markdown files was broken, section links included. Compared with 0.9.2, the folder `delta_resource` is now `wsl_resource`, and the archive adds four files: `wsl_resource/agent_state.py`, `wsl_resource/alerts.py` and their tests. It removes none. The published checksum file identifies the archive.

The archive built from the release commit was then checked.

- **Build.** Two more builds were byte-identical, together with their checksum and manifest files. The archive matched its checksum file. After extraction all 91 entries of `MANIFEST.sha256` matched, and so did the 92 entries of the manifest file that is published beside the archive. None of the 334 relative links in its 14 Markdown files was broken.
- **Installation.** Installed from the extracted archive into a temporary prefix, with a temporary home, state and cache directory, the command printed `0.10.0`. `doctor` ended with exit 0, showed the GPU with its memory, printed its Sessions line and passed its control preflight. The tests shipped in the archive passed there: 1,196 run, 41 skipped, none failed, and the page tests 167 of 167. The archive leaves out one review-time installer test file, so its suite is 16 tests smaller than the development suite. Of the skipped tests, 21 need the archives of older versions, which the next check supplies. Removal with `install.py --uninstall` left no file below the prefix, only its empty `bin` and `lib` directories.
- **Upgrades.** In a copy of the published layout, which is the archive's files, the README with its download links and `downloads/` with the archives of 0.2.0 through 0.10.0, the suite passed with 1,196 run and 20 skipped. All eleven upgrade checks ran there and passed: from each of 0.2.0, 0.3.0, 0.4.0, 0.5.0, 0.6.0, 0.7.0, 0.7.1, 0.8.0, 0.9.0, 0.9.1 and 0.9.2 to 0.10.0, with that version's own uninstaller and its records kept. So did the nine other tests of the new installer against installations of earlier versions, among them the two in which it replaces and removes each of them by itself.
- **The page.** The installed command was started on spare ports and its page loaded in headless Chromium. With the default sources the header read "Live · Connected", and a running Claude Code session was one verified Orca row. With `--session-sources claude,process-tree` it was one verified agent-record row. Both rows began with **◐ Background commands** and the time: the session's turn had ended, and commands it had started still ran. Opened without an access code, and with a code the dashboard did not know, the page showed the matching text under **Access required** and kept no code in the address bar. After the complete link was put into the same tab, it connected. With its window minimized for 100 seconds, the page sent 2 requests, both with the header `Dashboard-Peek: 1` and 41 seconds apart. When the window was shown again, it sent a normal request within 0.1 seconds, and the header read "Live · Connected". With `--alert memory=1/1` the list **Alerts** showed "The machine is short of memory." and the tab's title began with "(1)". With the default rules the list said "No alerts.", and with `--alerts off` there was no list. The headless browser refuses notifications, and the page said that they are blocked. No run raised a script error.

### Independent review

Five parts of the change had an independent review. Four of them had a second one after the repairs; the repairs to the installer were read and tested without one. How the page shows an agent's state had tests, but no review of its own. Each review also made small deliberate changes to the code, called mutations, and counted how many of them a test caught. The histories, records and frames named here were made up by programs, not taken from real sessions.

**The new folder name.** The review found that a controlled job loses its result when the source tree it was started from is replaced while it runs. The program was not changed for this. The [installation guide](INSTALL_WSL.md#controlled-jobs-during-an-upgrade) now says to let such jobs finish first. The review also found one misleading message of the installer, which was repaired, and gaps in the tests.

- **Compared with 0.9.2:** help texts, refusals and simple commands were equal apart from the version. One frame of 906 lines was equal except for the time and the dashboard's own CPU time and memory.
- **Records** of a job and of sessions, written by versions before 0.10.0, read the same in 0.9.2 and in the renamed program.
- **Mutations.** The tests caught 10 of 14 at first. New tests catch 3 more, and the last changes only the wording of one message. Of 4 made on the repair, 3 are caught, and the other makes no difference.

**The state an agent reports.** The review found no wrong row, identity or record. It found one course in which the row showed `busy` although Orca had said later that the agent waits. The newer word now wins.

- **Compared with the program before it:** 1,000 random histories with 11,000 lines of output were equal except for the state itself.
- **The rule for the newer word** was the same as a separately written one in 72,072 combinations.
- **Hostile records:** 1,452 altered session records caused no error, and none of their text got into any output.
- **Mutations.** The tests caught 18 of 29 at first. New tests catch 8 more, and the other 3 make no difference that can be observed. Of 21 on the later rule, 20 are caught, and the last makes no difference.

**Alerts on the page.** The review found one course in which an agent waited again within a minute and no notification was on the screen. A new wait now raises its own.

- **Compared with the page of 0.9.2:** without permission for notifications, or without alerts, 379,314 requests in 1,030 pairs of sessions were equal in time and content.
- **Notifications:** in 260 random histories of half an hour, 7,486 notifications were raised and 1,462 closed as a separately written model expects. After the repair, 90 more histories with 2,511 notifications agreed too.
- **Hostile values:** 8,865 altered lists of alerts put nothing but text on the page and into the notifications.
- **Mutations.** The tests caught 32 of 35 at first. A new test catches one more, and the other 2 make no difference that can be observed. All 16 made after the repair were caught.

**The installer.** The review ran it over real installations made by the installers of the ten versions from 0.3.0 to 0.9.2, and found nothing wrong in a normal upgrade. It found that `--uninstall` could remove a file that was changed while it asked for running jobs; it now checks the installation a second time. One gap is left, as in 0.9.2: if another program of the same user puts a link in the place of a program folder in the instant after the last check, files with the same names at the link's target can be removed.

- **What is removed:** in 44 runs, exactly the files that the old version had installed.
- **Refusals:** in 5,842 cases, nearly all of them altered installations, each installed over and uninstalled, no refusal changed anything.
- **Failures and interruptions:** when replacing was stopped by an error, an interrupt or a sudden end at thousands of points, one complete installation was left each time. An interrupted `--uninstall` can leave a folder without a command.
- **Mutations.** The tests caught 33 of 36 at first. New tests catch 2 more. The last only decides whether files that are already gone are passed over.

**Alerts on the server.** The review found four faults: an agent inside Orca gave two alerts or none when Orca had trouble, a full terminal could stop the dashboard, an alert that began during an internal failure was never told, and a job that failed while the jobs could not be listed gave no alert. All four were repaired. For a terminal of another user the second one remains, see [Limits](../DISTRIBUTION_README.md#limits). The second review found one fault in the repairs, which was repaired as well, and a click that selects nothing, which is described under the limits.

- **The rules** agreed with a separately written model in 4,000 random histories with 53,460 alerts.
- **Compared with the program before it:** with `--alerts off`, 17,819 frames were equal except for the key `alerts`, and so were the times of all samples.
- **Hostile values:** 8,000 altered frames caused no error, and no foreign text got into a sentence.
- **Mutations.** The tests caught 19 of 24 at first. New tests catch 3 more, and no difference was found for the other 2. All 23 made on the repairs were caught.

### Live checks

These checks ran on the development laptop, from the source tree, with the page in headless Chromium.

- **The state of a real agent.** Before the alerts were added, the page and `sessions status` were run while a Claude Code session worked inside Orca. The session's row began with **● Busy** and the time, once as an Orca row and once, with `--session-sources claude,process-tree`, as an agent-record row. The column `STATE` said `busy`. The header read "Live · Connected", and the page raised no script error.
- **An alert.** On `68c983e` the dashboard was started with `--alert memory=1/1`, a limit that every machine exceeds. Its terminal printed the four start-up lines and then one line for the alert. The page showed the alert in its list and "(1)" in the tab's title. With the default rules the list said "No alerts.", and with `--alerts off` there was no list.
- **An agent that finished its turn, while nobody looked.** The dashboard of `3ab2525`, whose program is that of the release, ran on a spare port with the default rules and an empty state directory. It was read only with marked requests, which do not wake it. A Claude Code session inside Orca worked for two minutes and then ended its turn while a command it had started still ran. Three seconds later the dashboard's terminal printed one line that named the agent and said that it has finished its turn. The frame of that moment was taken early, because the agent's record had changed. It showed the row as `background` and the alert among the recent ones.
- **An agent that waited, while nobody looked.** In the same way, the session asked its user a question in a dialog. Its record said `waiting` at once. Fifteen seconds after the dialog opened, the terminal printed one line that named the agent and said that it is waiting, and the frame of that moment showed the alert as active. The dialog stayed open for 20 minutes. The dashboard was stopped after five, with the alert still active.
- **Notifications in a real browser.** By hand, once, in Chrome on Windows. The dashboard of `8697da7`, whose program is that of the release, was started from the source tree with `--alert memory=1/60` and an empty state directory. Its page was opened in Chrome and notifications were allowed with the button. The page then read **Notifications on**. One minute after the start, a notification said that the machine is short of memory, and the page listed the alert. Four minutes later, with another window in front, a Claude Code session inside Orca asked its user a question in a dialog that stayed open for 50 seconds. A notification said that the agent is waiting, and it stayed on the screen. The two notifications are the report of the person at the screen. No time was measured.
- **The words Claude Code writes.** The session record of one running Claude Code 2.1.354 was watched for eleven and a half hours. It changed 35 times between `busy` and `shell`, and said nothing else. `shell` came a few seconds after a turn had ended while commands started by the session still ran. While background agents of the session still worked after a turn, the record stayed `busy`, once for almost six hours. The alert `finished` therefore does not come while they work. In the watch that followed, the record said `waiting` for as long as the question dialog above was open.

### Measurements

The cost was measured on 2026-12-23 between 05:42 and 07:37 on the development laptop, which was otherwise idle. Version 0.10.0 at `68c983e`, whose program is that of the release, was compared with the published 0.9.2. Each run started a dashboard of its own with the default options and an empty state directory. 40 to 46 processes and one agent session were listed. The client was a script that asks as the page does. CPU is in milliseconds per second of wall time: 10 ms/s is 1% of one logical CPU.

**One dashboard at a time.** The versions took turns, with three runs each. A run lasted 120 seconds with a visible page and 240 seconds otherwise, after 12 and 70 seconds of warm-up. The figures are means, with the single runs in brackets.

| Who looks | Figure | 0.9.2 | 0.10.0 |
| --- | --- | ---: | ---: |
| No page | Total | 3.78 (3.83, 3.79, 3.71) | 3.79 (3.88, 3.71, 3.79) |
| | Dashboard process | 0.62 (0.62, 0.62, 0.62) | 0.71 (0.71, 0.71, 0.71) |
| | GPU reader | 0.58 (0.54, 0.62, 0.58) | 0.60 (0.58, 0.58, 0.62) |
| | Queries to Orca | 2.57 (2.67, 2.54, 2.50) | 2.49 (2.58, 2.42, 2.46) |
| | Samples a minute | 1.50 (1.50, 1.50, 1.50) | 1.75 (1.50, 2.25, 1.50) |
| | Memory in MiB | 26.6 (26.6, 26.5, 26.6) | 26.7 (26.7, 26.6, 26.8) |
| A hidden tab, a request every 40 seconds | Total | 3.69 (3.54, 3.71, 3.83) | 3.81 (3.75, 3.83, 3.83) |
| | Dashboard process | 0.64 (0.62, 0.62, 0.67) | 0.75 (0.71, 0.75, 0.79) |
| | GPU reader | 0.60 (0.58, 0.58, 0.62) | 0.56 (0.58, 0.54, 0.54) |
| | Queries to Orca | 2.46 (2.33, 2.50, 2.54) | 2.50 (2.46, 2.54, 2.50) |
| | Memory in MiB | 26.5 (26.5, 26.5, 26.5) | 26.8 (26.9, 26.7, 26.7) |
| A visible page, a request every 2 seconds | Total | 9.50 (8.88, 9.05, 10.56) | 10.78 (10.73, 10.89, 10.71) |
| | Dashboard process | 2.88 (2.74, 2.57, 3.33) | 3.30 (3.41, 3.33, 3.16) |
| | GPU reader | 0.53 (0.50, 0.50, 0.58) | 0.50 (0.50, 0.50, 0.50) |
| | Queries to Orca | 6.09 (5.65, 5.98, 6.65) | 6.98 (6.82, 7.07, 7.06) |
| | Memory in MiB | 26.6 (26.6, 26.5, 26.8) | 26.8 (26.7, 26.9, 26.8) |

Three more runs of 0.10.0 alone, 240 seconds each, asked every 5 seconds, as a hidden page does with notifications on. The total was 3.79 (3.71, 3.79, 3.88) and the dashboard process 0.82 (0.83, 0.75, 0.88). The 48 requests of a run brought 7, 7 and 8 new frames, at 1.50, 1.50 and 1.65 samples a minute.

**Both dashboards at the same moments.** With a visible page, the runs above showed a higher total for 0.10.0, 10.78 against 9.50, mostly in the queries to Orca, which are other programs. To see whether the version was the cause, both dashboards were run side by side, each with a client of its own, so that both met the same conditions.

| Rounds | Total, 0.9.2 | Total, 0.10.0 | Mean difference | 0.10.0 higher in |
| --- | ---: | ---: | ---: | ---: |
| 3 of 120 seconds | 10.07 (9.72 to 10.36) | 10.06 (9.89 to 10.33) | -0.01 | 1 of 3 |
| 10 of 60 seconds | 9.79 (9.12 to 10.47) | 10.15 (8.61 to 11.13) | +0.36 | 8 of 10 |
| All 13, weighted by length | 9.90 | 10.12 | +0.22 | 9 of 13 |

These rounds did not confirm the difference of the first runs. They do not show that there is none either. From the spread of the 13 rounds, a difference of up to about 0.6 ms/s cannot be excluded.

**Where the new code takes its time.** In a profile of 36 samples of each version with a visible page, one sample took 8.31 ms in 0.9.2 and 9.10 ms in 0.10.0. The profiler slows both. The new code took about 0.09 ms of that: 0.074 ms to judge the alerts, 0.009 ms to look up the agent's record and 0.008 ms to choose between Orca's word and the record. Both versions asked Orca equally often. The largest single difference, 0.34 ms, was in code that both versions share.

**Statuses.** No run failed, and every request was answered with a frame.

- **With a visible page,** every frame read `ok` in both versions, except two of 0.10.0 whose GPU reading was `partial`.
- **With a hidden tab that asked every 40 seconds,** `session_sampling` read `partial` in 6 of 18 replies, in both versions alike. While nobody looks, the Orca data is refreshed every 80 seconds and reported as out of date after 60.
- **With a request every 5 seconds,** it read `partial` in 56 of 144 replies. Most of these replies repeat a frame.

### Not checked for 0.10.0

- An agent that was idle, and a wait of another kind than a question dialog of Claude Code, such as a request for a permission. The alert `finished` of a real agent was seen in the dashboard's terminal and frames, not on the page. The alert `waiting` of a real agent was seen there and as one notification, not in the page's list.
- Of a real notification: the click on it, how long it stays, that the page closes it when the wait is over, two tabs with the same alert, **Do not disturb**, and any browser other than Chrome on Windows. The automated checks use a headless browser, which refuses notifications, so there the page was tested against a stand-in.
- Whether Chrome on Windows slows the requests of a page that has been hidden for more than five minutes. Headless Chromium did not, in eleven minutes with the page of 0.9.2 and a request every 10 or 40 seconds.
- Sleep and resume of the laptop. Jumps of the clock were checked on simulated clocks only.
- A terminal that belongs to another user, and a terminal window that really stops reading.
- The cost with many processes, with more than one agent session, with a busy GPU and with a real browser. 0.9.2 was measured with 3,500 extra processes.
- The alerts `swap`, `gpu-memory` and `session-memory`, and an alert about a real failed job, on a running dashboard.
- A machine without Orca installed, a running Codex, processes of Gemini CLI, opencode and Antigravity CLI, and containers. The limits stated for [0.9.0](#not-checked-for-090) still apply.
- A real screen reader, and browsers other than headless Chromium.
- The live process-census check, the opt-in live scenario suite (`WSL_RESOURCE_SCENARIO_TESTS=1`, which includes a deliberate out-of-memory job), the installed real limit tests and a GPU workload.

Other machines, other WSL kernels and other NVIDIA drivers remain unverified.

### Check the dashboard without starting a job

1. Follow the [runbook](RUNBOOK.md) through step 4. Confirm `"$HOME/.local/bin/wsl-resource" --version` prints `0.10.0`. Read the preflight and open the private dashboard link. The process-only example keeps Orca disabled.
2. In **Live**, compare [Overall WSL usage](DASHBOARD.md#overall-wsl-usage) with the host cards at the same frame. Missing measurements should appear as gaps or dashes. Zero readings should remain visible. Filter the process list down to no matches. Overall history should continue updating.
3. If GPU readings are available, check that the GPU status says **stream mode** and compare the reading time (**Query started**) with the host frame. In stream mode that time is when the reading arrived. A [GPU reading](DASHBOARD.md#gpu-history) can first appear in a later frame. A cached card should retain the earlier time without adding another chart point. An unsupported sensor can show a dash while another sensor reports zero.
4. Clear the filter, select a process and use **Inspect** to pause at an earlier frame. Sort the rows, change pages if available and select another process. The overall and GPU samples should stay pinned. Collapse both panels, switch browser tabs and return. Expand the panels. The paused frame should still be selected. Choose **Resume** to see current readings. If GPU telemetry is unavailable, the other charts should still work.
5. Under **Workloads**, choose **Sessions**, as in the [runbook](RUNBOOK.md#see-agent-sessions-without-orca). With an agent such as Claude Code running, its row should appear once it has run for 3 seconds, and its second line should begin with the [state it reports](DASHBOARD.md#read-the-session-list), such as **● Busy**, and name its source and terminal. The summary below the status line should list Orca as off. Grey notes need no action; amber should appear only for a failure.
6. With Orca available, try the [two-second base and six-second Orca example](DASHBOARD.md#orca-sampling-and-freshness) with `--port 0` for a separate dashboard on a free port. Watch the Orca observation time and age over several frames. The same cached observation should contribute only one history point. If the GPU or Orca is unavailable, check its [age and retry status](DASHBOARD.md#when-gpu-or-orca-readings-fail) while other readings update. Pause and resume to compare the frozen and live countdowns. Check for a gap across the outage. Do not interrupt a working driver or agent to force a failure.
7. Resume the live view, leave the dashboard's tab in the background for two minutes and come back. The header should read **Live** within a few seconds. With Orca, the first sample can read **Live · Partial**. The charts should show the time in the background as two or three single points. A browser that slows its background tabs can leave fewer. See [hidden tabs](DASHBOARD.md#hidden-tabs-and-collapsed-charts).
8. Start another dashboard with `--port 0 --alert memory=1/60`. Practically every machine uses more than 1% of its memory, so this gives an alert one minute after the start. Within that minute open the link, click **Enable notifications**, allow them and switch to another window. After the minute the terminal should print one line for the alert, and a notification should say that the machine is short of memory. On the page, the list **Alerts** should show the alert, and the tab's title should begin with **(1)**. See [alerts and notifications](DASHBOARD.md#alerts-and-notifications).
9. On a fresh server, open **Simulation** and inspect the idle **Real limit tests** panel. Change the selection and use illustrative playback without choosing **Run selected** or **Run all**. No test should start. Return to **Live** and check that simulated points stay separate. Stop only your test dashboards with Ctrl-C when finished. Ctrl-C can take up to about two and a half seconds, mostly while the GPU query ends.

These checks require no controlled jobs, GPU workload or system changes.

## 0.9.2 release status

**914 tests passed and 23 optional tests were skipped** out of 937 in the offline suite on 2026-12-22, on one WSL 2 laptop with 16 logical CPUs. The skips are 8 upgrade checks that need the published archives of 0.2.0 through 0.8.0, 5 bounded systemd probes, 1 live process-census check and 9 live scenario tests. The page tests, run in Node, passed 124 of 124. With `DELTA_RESOURCE_LIVE_TESTS=1`, the 15 tests in `tests.test_core` passed. They start real bounded jobs, including the 5 probes, and left no service unit behind.

The table names the commit of the development repository for each run.

| Commit | State of the code | Check | Result |
| --- | --- | --- | --- |
| `562fd46` | The page in a hidden tab, after review | Offline suite, page tests | 894 run, 24 skipped, none failed; 124 of 124 |
| `959dd72` | Idle sampling, after review | Offline suite, page tests | 936 run, 24 skipped, none failed; 114 of 114 |
| `4af4e98` | Both together | Offline suite, page tests | 936 run, 24 skipped, none failed; 124 of 124 |
| `ee9f7c3` | Version 0.9.2 and its documents, except this section | Offline suite, page tests, live job tests | 937 run, 23 skipped, none failed; 124 of 124; 15 of 15 |
| The release commit | Version 0.9.2 and all its documents; the program is that of `ee9f7c3` | Offline suite, page tests, live job tests | 937 run, 23 skipped, none failed; 124 of 124; 15 of 15 |

One earlier run failed. On `27fff89`, before the review of idle sampling, 1 of 932 tests failed: the list of the archive's files did not name the new test file. Commit `286b413` added it, and the suite passed.

The upgrade checks from 0.9.0 and from 0.9.1 are part of the last run: records written by each of these versions were preserved through its own uninstaller and the 0.9.2 installer. The check from 0.9.1 is new.

### Release archive

Two trial builds of `wsl-resource-0.9.2.tar.gz` (88 files) were byte-identical, together with their checksum and manifest files. Every file matched the manifest, and none of the 329 relative links in the archive's 14 Markdown files was broken, section links included. Compared with 0.9.1, the archive adds one file, the tests of idle sampling (`tests/test_dashboard_idle.py`), and removes none. The published checksum file identifies the archive.

The archive built from the release commit was then checked.

- **Build.** Two more builds were byte-identical, together with their checksum and manifest files. The archive matched its checksum file. After extraction all 87 entries of `MANIFEST.sha256` matched, and so did the 88 entries of the manifest file that is published beside the archive.
- **Installation.** Installed from the extracted archive into a temporary prefix, with a temporary home, state and cache directory, the command printed `0.9.2`. `doctor` ended with exit 0, showed the GPU with its memory, printed its Sessions line and passed its control preflight. The tests shipped in the archive passed there: 932 run, 30 skipped, none failed, and the page tests 124 of 124. The archive leaves out one review-time installer test file, so its suite is 5 tests smaller than the development suite. Removal with `install.py --uninstall` left no file below the prefix, only its empty `bin` and `lib` directories.
- **Upgrades.** In a copy of the published layout, which is the archive's files, the README with its download links and `downloads/` with the archives of 0.2.0 through 0.9.2, the suite passed with 932 run and 20 skipped. All ten upgrade checks ran there and passed: from each of 0.2.0, 0.3.0, 0.4.0, 0.5.0, 0.6.0, 0.7.0, 0.7.1, 0.8.0, 0.9.0 and 0.9.1 to 0.9.2, with that version's own uninstaller and its records kept.
- **The page.** The installed command was started on spare ports and its page loaded in headless Chromium. With the default sources the header read "Live · Connected", and a running Claude Code session was one verified Orca row. With `--session-sources claude,process-tree` it was one verified agent-record row. Opened without an access code, and with a code the dashboard did not know, the page showed the matching text under **Access required** and kept no code in the address bar. After the complete link was put into the same tab, it connected. With its window minimized for 100 seconds, the page sent 2 requests, both with the header `Dashboard-Peek: 1` and 40 to 41 seconds apart. When the window was shown again, it sent a normal request within 0.1 seconds, and the header read "Live · Connected". No run raised a script error.

### Independent review

Both parts of the change had an independent review. Each review also made small deliberate changes to the code, called mutations, and counted how many of them a test caught.

**Idle sampling.** The review found no defect in the program.

- **Compared with 0.9.1** while somebody keeps asking: 144 cases on a simulated clock with 28,393 samples and 21,839 replies. Every field, the time of every sample and of every Orca refresh, and every GPU query were equal.
- **Waking up.** A request was made at each of 187 points of an idle cycle, and each one woke the dashboard. When a sample took longer than two seconds, eight waiting requests were answered after 2.00 to 2.02 seconds with the frame before it.
- **`Sampler overdue`** was the same as in a separately written model of the rule in 225,000 reads.
- **The header `Dashboard-Peek`** was sent in 19 forms: 4 were accepted, 15 were refused with status 400, and none woke the dashboard.
- **Stopping** took between 0.52 and 2.13 seconds in four runs, with SIGINT and SIGTERM, idle and not idle. No child process was left.
- **Mutations.** The tests caught 30 of 38 at first. Four tests were added, and they catch four more. Of the other four, two make no difference that can be observed. The other two are known behaviour that no test checks: the reply after an idle sample in which every source failed, described under [Limits](../DISTRIBUTION_README.md#limits-1), and status 400 for a header value followed by a space. The 32 mutations made together with the change itself were all caught.

**The page in a hidden tab.** The review found one minor fault, which was repaired: after the dashboard had refused the access code, the lines for sessions and the GPU could show old readings without calling them stale. It also closed a gap in the tests, which had not covered the page's limit of six seconds for one request.

- **Compared with the page of 0.9.1** on a server without idle sampling: 1,500 random sessions with 230,666 requests, and after the repair 400 more with 63,044. The requests, the texts and the warning colours that were compared were the same.
- **With idle sampling:** in 400 random sessions with 162,525 requests, a request carried the header exactly when the page was hidden.
- **Mutations.** After the repair the tests caught 37 of 39. The other two make no difference that can be observed. The 26 mutations made together with the change itself were all caught.

### Live checks

These checks ran on the development laptop, from the source tree.

- **A minimized window.** On `4af4e98`, with the default options and Orca, the page was loaded in headless Chromium and its window minimized, once for 100 seconds and once for eleven minutes. The page sent 2 and 16 requests in that time, all with the header and 40.0 to 41.0 seconds apart, also after the first five minutes. When the window was shown again, it sent a normal request after 6 and 23 ms. The header read "Live · Connected" 0.5 and 3 seconds later, and a running Claude Code session was one verified Orca row. The page raised no script error in either run.
- **An older server.** On `562fd46`, the new page was loaded in headless Chromium from a server of 0.9.1, and a script told it that it was hidden. In that state it sent no request with the header and went on asking every two seconds, and it asked at once when shown again. It raised no script error.
- **Without a page,** in runs made while the change was written and watched with one marked request a second, eight of eight idle samples came 40.0 seconds after the one before. Five requests after 8 to 39.5 seconds without a sample were answered in 6 to 12 ms with a frame that was 5 to 11 ms old.

### Measurements

[What was new in 0.9.2](../DISTRIBUTION_README.md#cost-1) lists the two matched measurements against 0.9.1, with every single run, and what they do not show. They measured the code of commit `4af4e98`, before the version number and the documents were set. The first had 44 runs. The second had 9, of which 3 ran 0.9.1 without its compiled bytecode as a control. No run failed, and every request was answered with a frame.

The statuses differed where 0.9.2 was idle.

- **With about 40 processes and a visible page,** `sampling`, `session_sampling` and `gpu_sampling` read `ok` in every frame of both versions, except one frame of 0.9.1 whose GPU reading was `partial`.
- **With about 40 processes and a hidden tab,** `session_sampling` read `partial` in 6 of the 18 frames that 0.9.2 returned, and in none of the 360 of 0.9.1. That fits the Orca data, which 0.9.2 refreshes every 80 seconds while idle and reports as out of date after 60. `gpu_sampling` read `partial` in 1 of the 18 frames and in 2 of the 360.
- **Coming back with about 40 processes,** 2 of 60 frames of 0.9.2 read `partial`, each the first one after 132 seconds, and none of the 60 of 0.9.1.
- **With 3,500 extra processes,** `sampling` and `session_sampling` read `partial` in every frame, in both versions. `gpu_sampling` read `partial` in one frame of each version.

### Not checked for 0.9.2

- A tab that stays hidden for longer than eleven minutes, and a tab that the browser itself slows down, freezes or discards. A tab was frozen for 12 seconds with the browser's debugging interface, against a stand-in server: it asked nothing in that time and asked at once afterwards.
- Sleep and resume of the laptop while the dashboard is idle. Jumps of the clock were checked on a simulated clock only.
- A GPU that fails while the dashboard is idle, and a real driver that needs one-shot mode. That mode was checked with a stand-in for the GPU reading: the first frame after an idle time carried a reading that was 38 seconds old, with its age.
- The cost with 1,000 extra processes, with busy CPUs, with other intervals and with a real browser.
- A machine without Orca installed, a running Codex, processes of Gemini CLI, opencode and Antigravity CLI, and containers. The limits stated for [0.9.0](#not-checked-for-090) still apply.
- A real screen reader, and browsers other than headless Chromium, Chrome on Windows itself included.
- The live process-census check, the opt-in live scenario suite (`DELTA_RESOURCE_SCENARIO_TESTS=1`, which includes a deliberate out-of-memory job), the installed real limit tests and a GPU workload. The code of controlled jobs is unchanged from 0.9.1.

Other machines, other WSL kernels and other NVIDIA drivers remain unverified.

## 0.9.1 release status

**872 tests passed and 22 optional tests were skipped** out of 894 in the offline suite on 2026-12-22, on one WSL 2 laptop with 16 logical CPUs. The skips are 7 upgrade checks that need the published archives of 0.2.0 through 0.7.1, 5 bounded systemd probes, 1 live process-census check and 9 live scenario tests. The page tests, run in Node, passed 114 of 114. With `DELTA_RESOURCE_LIVE_TESTS=1`, the 15 tests in `tests.test_core` passed. They start real bounded jobs, including the 5 probes, and left no service unit behind.

The table names the commit of the development repository for each run. The authors of the changes and the reviewer also ran both suites on their own branches, and none failed.

| Commit | State of the code | Check | Result |
| --- | --- | --- | --- |
| `4345f2f` | The small changes | Offline suite, page tests | 887 run, 23 skipped, none failed; 114 of 114 |
| `abb7b3d` | The cheaper agent trees, after review | Offline suite, page tests | 889 run, 23 skipped, none failed; 113 of 113 |
| `348df49` | Both together | Offline suite, page tests | 893 run, 23 skipped, none failed; 114 of 114 |
| `b35aab7` | Version 0.9.1 and its documents, except this section | Offline suite, page tests, live job tests | 894 run, 22 skipped, none failed; 114 of 114; 15 of 15 |
| The release commit | Version 0.9.1 and all its documents; the program is that of `b35aab7`, and one test was corrected | Offline suite, page tests, live job tests | 894 run, 22 skipped, none failed; 114 of 114; 15 of 15 |

The upgrade checks from 0.8.0 and from 0.9.0 are part of the last run: records written by each of these versions were preserved through its own uninstaller and the 0.9.1 installer. The check from 0.9.0 is new.

### Release archive

Two trial builds of `wsl-resource-0.9.1.tar.gz` (87 files) were byte-identical, together with their checksum and manifest files. Every file matched the manifest, and none of the 298 relative links in the archive's 14 Markdown files was broken, section links included. Compared with 0.9.0, the archive adds one file, the [beginner runbook](BEGINNER_RUNBOOK.md), and removes none. The published checksum file identifies the archive.

The archive built from the release commit was then checked.

- **Build.** Two more builds were byte-identical, together with their checksum and manifest files. The archive matched its checksum file. After extraction all 86 entries of `MANIFEST.sha256` matched, and so did the 87 entries of the manifest file that is published beside the archive.
- **Installation.** Installed from the extracted archive into a temporary prefix, with a temporary home, state and cache directory, the command printed `0.9.1`. `doctor` ended with exit 0, showed the GPU with its memory, printed its Sessions line and passed its control preflight. The tests shipped in the archive passed there: 889 run, 29 skipped, none failed, and the page tests 114 of 114. The archive leaves out one review-time installer test file, so its suite is 5 tests smaller than the development suite. Removal with `install.py --uninstall` left no file below the prefix, only its empty `bin` and `lib` directories.
- **Upgrades.** In a copy of the published layout, which is the archive's files, the README with its download links and `downloads/` with the archives of 0.2.0 through 0.9.1, the suite passed with 889 run and 20 skipped. All nine upgrade checks ran there and passed: from each of 0.2.0, 0.3.0, 0.4.0, 0.5.0, 0.6.0, 0.7.0, 0.7.1, 0.8.0 and 0.9.0 to 0.9.1, with that version's own uninstaller and its records kept. This check found one fault before the release: a new test of the links in `README.md` counted links to folders and links that end in `?raw=true` as broken, so it failed in the published layout. The test was corrected on the release commit. It still fails for a link to a missing file.
- **The page.** The installed command was started on spare ports and its page loaded in headless Chromium. With the default sources the header read "Live · Connected", and a running Claude Code session was one verified Orca row. With `--session-sources claude,process-tree` it was one verified agent-record row. Opened without an access code, and with a code the dashboard did not know, the page showed the matching text under **Access required** and kept no code in the address bar. After the complete link was put into the same tab, it connected. No run raised a script error.

### Independent review

The cheaper agent trees were reviewed by an independent reviewer, who supported the change and found no difference from 0.9.0. The reviewer ran the dashboard samplers of 0.9.0 and of the new code side by side on the same made-up process tables, which changed between samples: 480 runs with 4,120 samples and 48,578 trees. Every frame was equal, apart from wall-clock times and the monitor's own cost. When the reviewer raised an error at each of 205 points where the new code asks the process scan for data, the frame was always the one that 0.9.0 gives when its scan fails.

The reviewer then made 27 small deliberate changes to the code, called mutations. The tests caught 26. The last one concerned a check that 0.9.0 has too and that no test covered. A test for it was added, and it catches the change. The author of the trees had compared them with the 0.9.0 code on 440 random process tables, and the finished session rows on 220 more. The author's own 17 mutations were all caught.

The small changes had no separate reviewer. Their code was read a second time when the changes were merged, which confirmed that the handling of the access code is unchanged.

### Live checks

These checks ran on the development laptop, from the source tree. The first three were made when the changes were merged, the last by the author of the change.

- **Access required.** In headless Chromium the page showed the text for an address without an access code and the text for a refused code. The code was gone from the address bar. After the complete link was put into the same tab, the page connected. It raised no script error.
- **Agent sessions.** With `--session-sources claude,process-tree` one running Claude Code session appeared as a verified agent-record row with CPU and memory, and with the default sources as its verified Orca row. The page raised no script error.
- **`doctor`** showed the GPU with its memory after about two seconds and ended with exit 0. On the same machine 0.9.0 had printed `unknown (nvidia-smi timed out)`.
- **`doctor` with a stand-in for `nvidia-smi`** showed the GPU when the stand-in answered after 0.8 and after 2 seconds. When it answered after 30 seconds, `doctor` said `timed out after 5 seconds` and ended after 5.1 seconds. The exit code was 0 each time.

### Measurements

[What was new in 0.9.1](../DISTRIBUTION_README.md#cost-2) lists the two matched measurements against 0.9.0, with every single run, and what they do not show. They measured the code of commit `348df49`, before the version number and the documents were set. In the first measurement every run received 30 frames in 60 seconds, except one run of 0.9.1 with 29. In the second every run received 45 frames in 90 seconds.

The statuses were alike in both versions. Idle, `sampling`, `session_sampling` and `gpu_sampling` read `ok` in every frame. With extra processes, `sampling` and `session_sampling` read `partial` in every frame, in both versions. `gpu_sampling` read `partial` in three single frames, all with 3,500 extra processes: two with 0.9.1 and one with 0.9.0.

The times for the tree step alone come from the author's measurement on synthetic process tables. The reviewer did not measure cost.

### Not checked for 0.9.1

- Whether the dashboard costs slightly more than 0.9.0 when every CPU is busy. The runs of one version differ too much to tell.
- A real `nvidia-smi` that needs longer than five seconds. `doctor` was checked with a stand-in.
- A machine without Orca installed, a running Codex, processes of Gemini CLI, opencode and Antigravity CLI, and containers. The limits stated for [0.9.0](#not-checked-for-090) still apply.
- A real screen reader, and browsers other than headless Chromium.
- The live process-census check, the opt-in live scenario suite (`DELTA_RESOURCE_SCENARIO_TESTS=1`, which includes a deliberate out-of-memory job), the installed real limit tests and a GPU workload. The code of controlled jobs is unchanged from 0.9.0.

Other machines, other WSL kernels and other NVIDIA drivers remain unverified.

The dashboard checklist for 0.9.1 is the [0.9.2 checklist](#check-the-dashboard-without-starting-a-job) with version `0.9.1` and without step 7.

## 0.9.0 release status

**860 tests passed and 23 optional tests were skipped** out of 883 in the offline suite on 2026-12-22, on one WSL 2 laptop with 16 logical CPUs. The skips are 8 upgrade checks that need the published archives of older versions, 5 bounded systemd probes, 1 live process-census check and 9 live scenario tests. The page tests, run in Node, passed 113 of 113. With the published archives of 0.2.0 through 0.8.0 supplied, the 8 upgrade checks passed: records written by each of these versions were preserved through its own uninstaller and the 0.9.0 installer. With `DELTA_RESOURCE_LIVE_TESTS=1`, the 15 tests in `tests.test_core` passed. They start real bounded jobs, including the 5 probes.

### Release archive

Three builds of `wsl-resource-0.9.0.tar.gz` (86 files) were byte-identical, together with their checksum and manifest files. The published checksum file identifies the archive. Installed from the archive into a temporary prefix, the command printed `0.9.0`, `doctor` passed its control preflight and printed its Sessions line, and the tests shipped in the archive passed. Removal left only the empty prefix directories.

Compared with 0.8.0, the archive adds the modules that read agents' own session records, build agents' process trees and merge the session sources (`agent_evidence.py`, `local_sessions.py`, `session_sources.py`), and the tests for them, for recognised agents in the process scan, dashboard statuses, the session list, session record compatibility and the 0.8.0 page reading new frames. The review-time installer test stays out of the archive.

### Independent review

Each part of the change was reviewed and repaired by an independent reviewer. The reviewers then made small deliberate changes to the code, called mutations, and counted how many of them a test caught.

| Part | Mutations caught |
| --- | ---: |
| Session evidence from agent records | 47 of 48 |
| Agents' process trees | 22 of 22 |
| The process scan's new view of every sampled process | 12 of 15 |
| Dashboard server | 54 of 56 |
| Session commands and records | 91 of 94 |
| Page | 156 of 174 |

Every mutation that no test caught was examined. Each was found to make no difference to behaviour, or to be harmless.

### Compatibility with 0.8.0

Session records were checked in both directions against the real 0.8.0 recorder. Version 0.9.0 reads records written by 0.8.0 to the same summary. Version 0.8.0 reads each line written by 0.9.0 like the matching 0.8.0 line, also in mixed files and with a cut last line. With `--session-sources orca`, `sessions status` and `sessions monitor`, their output and their records were byte for byte those of 0.8.0. The 0.8.0 page itself, run against 0.9.0 frames, passed the page compatibility test.

### Live checks

These checks ran on the development laptop: Ubuntu 24.04 on WSL 2, with Orca installed. From the source tree, one running Claude Code session appeared as its Orca row with the default sources, and as a verified agent-record row with `--session-sources claude,process-tree`. In both settings the dashboard header read **Live · Connected**, where 0.8.0 on the same machine read **Live · Partial** because of three processes whose readings the kernel withholds. A stand-in process that marks itself non-dumpable appeared as a process-tree row with CPU, memory and threads. The session and header checks were repeated with the release installed from the archive into a temporary prefix and its page loaded in headless Chromium: the session list showed the same rows in both settings, and the page raised no script error.

### Measurements

[What was new in 0.9.0](../DISTRIBUTION_README.md#cost-3) lists the dashboard's cost against 0.8.0 and the conditions: five scenarios, three runs of 120 seconds for each version, the versions alternating. The runs measured the code of this release before its version number and documents were set. The [session guide](SESSIONS.md#observe-agents-without-orca) gives the cost of the `sessions` commands, measured on a development build.

### Not checked for 0.9.0

- A machine without Orca installed. That state was simulated, with no Orca CLI on the path and with fixtures.
- A running Codex. For this reason Codex session IDs are off by default.
- Gemini CLI, opencode and Antigravity CLI processes. They were checked with fixtures only.
- Containers.
- A real screen reader, and browsers other than headless Chromium.
- The opt-in live scenario suite (`DELTA_RESOURCE_SCENARIO_TESTS=1`, which includes a deliberate out-of-memory job), the installed real limit tests and a GPU workload. The code of controlled jobs is unchanged from 0.8.0.

Other machines, other WSL kernels and other NVIDIA drivers remain unverified.

The dashboard checklist for 0.9.0 is the [0.9.2 checklist](#check-the-dashboard-without-starting-a-job) with version `0.9.0` and without step 7.

## 0.8.0 release status

**645 tests passed and 21 optional tests were skipped** out of 666 in the offline suite on 2026-12-21, on one WSL 2 laptop with 16 logical CPUs. The passes include 31 distribution and installer tests and a wrapper running 80 JavaScript checks. The skips are 6 upgrade checks that need the older archives, 5 bounded systemd probes, 1 live process-census check and 9 live scenario tests. With the published archives of 0.2.0 through 0.7.0 supplied, the upgrade checks passed: records written by each of these versions were preserved through its own uninstaller and the 0.8.0 installer. With `DELTA_RESOURCE_LIVE_TESTS=1`, the 15 tests in `tests.test_core` passed. They start real bounded jobs, including the 5 probes.

### Release archive

Two builds of `wsl-resource-0.8.0.tar.gz` (75 files) were byte-identical. The published checksum file identifies the archive. Compared with 0.7.1, the archive adds the GPU stream and Orca metadata cache modules and their tests, and the tests for controller locking, the helper, manager queries, supervision and hot-path equivalence. The development-only copy of the 0.7.1 helper used for differential tests is not shipped. Installed from the archive into a temporary prefix, the command printed `0.8.0` and `doctor` passed its control preflight. Removal left only the empty prefix directories.

### Upgrading while controlled jobs run

Real bounded jobs were started from temporary installations, and the installation was replaced or removed while they ran. In each case (0.7.1 removed before installing 0.8.0, the same version installed again, or removed) the job ran to its end, its post-stop step could not start, and the receipt said outcome `unknown` with wrapper exit 125. With 0.8.0, installing again or removing while a job ran was refused with exit 2 and left the files in place. With `--ignore-running-jobs`, removal went ahead with a warning and the job ended as before. See [Controlled jobs during an upgrade](INSTALL_WSL.md#controlled-jobs-during-an-upgrade).

### Dashboard and measurements

A dashboard started from the source tree on a free loopback port, with Orca pointed at an absent command, served frames with the fields [documented](DASHBOARD_API.md) for 0.8.0: `monitor`, census totals and omitted sums with their `missing` counts, `gpu_sampling.mode` `stream` with a 5-second budget at a two-second interval, and the four `session_sampling.metadata_*` fields. It stopped 0.1 seconds after Ctrl-C. No Orca session rows were present, so session `reasons` were compared with the code instead.

[What was new in 0.8.0](../DISTRIBUTION_README.md#what-was-new-in-080) lists the cost measurements and their conditions. They come from development builds measured the same day, the dashboard figures against the code of this release.

### Not checked for 0.8.0

The opt-in live scenario suite (`DELTA_RESOURCE_SCENARIO_TESTS=1`, which includes a deliberate out-of-memory job), the installed real limit tests and a GPU workload were not run. The page was checked in headless Chromium on development branches, and offline with the JavaScript checks, but not on the installed release. Other machines, other WSL kernels and other NVIDIA drivers remain unverified.

The dashboard checklist for 0.8.0 is the [0.9.2 checklist](#check-the-dashboard-without-starting-a-job) with version `0.8.0` and without steps 5 and 7: the 0.8.0 page calls the session list **Orca** and lists Orca sessions only.

## 0.7.1 release status

**421 tests passed and 14 optional live tests were skipped** out of 435 in the offline suite. The passes include 24 distribution tests and a wrapper running 66 JavaScript checks. Upgrade fixtures preserved records from 0.2.0 through 0.7.0.

### Installed GPU and browser checks

On 2026-12-21, a two-minute read-only check of the installed dashboard on one WSL 2 laptop captured **60 distinct GPU readings**. Thirty observations took longer than one second from query start through processing. These durations include more than the device command alone, so they cannot predict which commands would exceed the [CLI's one-second budget](MONITOR.md#nvidia-telemetry). All 59 successive host and process updates showed another GPU result pending. Process coverage was partial. The readings included measured zero utilization and a `null` power limit.

The server initially reported **Waiting** with no device readings. All nine desktop and mobile browser checks passed. They covered the completed query's start time, pause and resume, status with GPU details collapsed and the idle Simulation panel. The temporary server handled 156 GET requests and no POST requests over its lifetime. It shut down with no GPU worker or child left behind.

Offline fixtures covered failure recovery, repeated readings and a query spanning multiple host updates. The live samples did not exercise those cases. Another dashboard could query the same device during observation. These results cannot establish the cause of a slow response, guarantee future latency or predict behavior on other machines. No GPU workload or live enforcement test ran for 0.7.1. The [earlier CPU, memory and task checks](#separate-live-limit-checks) belong to 0.7.0.

The dashboard checklist for 0.7.1 is the [0.9.2 checklist](#check-the-dashboard-without-starting-a-job) with version `0.7.1`, one-shot GPU queries, no stream-mode status and without steps 5 and 7.

## 0.7.0 release status

**Accepted on one WSL 2 laptop on 2026-12-21.** Independent review closed all six findings. Of 426 tests in the offline suite, **412 passed and 14 optional live tests were skipped**. The passes include 23 distribution tests and a wrapper that ran 62 JavaScript checks. A separate live run passed all five limit cases across six jobs.

### Installed dashboard

After the source copy was removed, all 14 browser checks passed at desktop (1440 px) and mobile (390 px) widths. The dashboard read real host and Linux process data. Simulated GPU and Orca failures exercised independent retry delays, visible failure counts and recovery. The other readings continued. Inspection held the attempt age and retry countdown fixed, and the GPU status stayed visible with its details collapsed. A usable partial result reset the delay without filling the gap.

The browser made 211 GET requests and no POST requests. The temporary server refused POSTs, and the Simulation tests stayed idle. No actual GPU or Orca outage was induced. Hidden-tab transitions were checked in offline fixtures. Other browser engines and physical machines remain unverified.

### Separate live limit checks

The installed test engine passed **89 checks**. The CPU job used 34.7% of one logical CPU against a 35% cap. The memory job reached the expected job-local OOM at 64 MiB. The eight-task limit refused another child, and the five-second timeout ended a job with a descendant that ignored TERM. Under a shared cap of 60% of one logical CPU, stopping one job left its sibling running until launcher cancellation. Independent cleanup checks found no test services, active slice, cgroup or test records left behind. This run tested no GPU workload or quota.

The run took 16.968 seconds on the monotonic clock used for its time limits. The UTC timestamps span about 1.804 seconds less for an unknown reason. Active observation checks took about 65–72 ms for the single-job cases and 166 ms for the shared case. Combining the two private stores in memory gave matching identities, limits and field availability with individual and shared reads. These timings describe one run and establish neither a latency guarantee nor a speedup.

### Record preservation

All six receipts validated and all six reports could be reconstructed. For each job, reading it alone and listing it without a cache, with an empty cache and with a warm cache gave the same result. The 24 manifests, event logs, receipts and reports (80,837 bytes in total) stayed byte-identical. Only the timeout log reached the 8 KiB caching threshold. Its 10,916 bytes produced one warm hit. The other five logs were smaller.

Offline distribution tests covered record-preserving upgrades from 0.2.0 through 0.6.0. Both default user stores were absent, so preservation evidence comes from populated upgrade fixtures and the six live test records. The checks did not cover a production history.

### Offline fixtures

| Offline fixture | Observation |
| --- | --- |
| Repeated GPU and Orca failures | Over 16 simulated two-second cycles, the GPU probe attempted five readings and Orca attempted three. Host sampling, job record listing and individual process sampling each ran 16 times. The failed sources left gaps. |
| Completed history | For 72 synthetic jobs with 48 samples each, a fresh listing replayed 72 logs and decoded JSON 3,744 times. Reusing validated summaries replayed no logs and decoded JSON 144 times. Each eligible log was still read and checked. Short logs showed no benefit. |
| Multiple live job records | For 32 simulated jobs, sharing checks within one snapshot took two manager calls and 160 limit reads. The individual path took 64 calls and 656 limit reads. Both made 198 usage and event reads and returned identical snapshots. |

The fixtures checked unchanged record bytes across repeated reads, including event logs, manifests, receipts, reports and the derived index. Other cases covered changed and malformed logs, unsafe files, conflicting records and changes of job identity. A cache entry can expire without removing any stored evidence. See [history validation](RECORDS.md#completed-job-history-in-the-dashboard) and [per-job checks](MONITOR.md#observing-several-live-jobs).

These counts describe synthetic inputs. They cannot establish complete telemetry during a retry delay, performance on another store, or savings in CPU, memory or battery use.

## 0.6.0 release status

**Dashboard changes accepted on one WSL 2 laptop on 2026-12-20.** Over 16 sampling cycles the dashboard issued 28 external commands, down from 64 in 0.5.0. In an offline chart test, the dashboard built zero plots for a hidden tab’s next frame, down from nine. Of 372 tests in the offline suite, **358 passed** and **14 optional live tests were skipped**. The passes include all 22 distribution checks and a wrapper that ran 57 JavaScript cases.

### What the dashboard queried

The comparison used one window of about 32 seconds per version, running 0.5.0 first and 0.6.0 second. Both used automatic discovery, a two-second base interval, empty job history and one Orca session. With the new defaults, [Orca observations](DASHBOARD.md#orca-sampling-and-freshness) target six seconds while the dashboard still requests shared GPU device readings every base cycle.

| External commands attempted | 0.5.0 | 0.6.0 |
| --- | ---: | ---: |
| GPU device readings | 16 | 16 |
| GPU compute-process list | 16 | 0 |
| Orca agents | 16 | 6 |
| Orca terminals | 16 | 6 |
| **Total** | **64** | **28** |

**GPU query results differed between windows.** Twelve of the 16 device queries timed out in 0.6.0, compared with none in 0.5.0. The dashboard reported unavailable readings and continued sampling. The process list contained 35 rows in 0.5.0 and 35–37 in 0.6.0, with incomplete coverage in both. An earlier comparison with no query timeouts gave the same command counts, but its session count changed from four to two. Neither comparison isolates a CPU saving.

### What the browser displayed

The installed dashboard ran after the source copy was removed. It fit viewport widths of 1,440 and 390 pixels without horizontal overflow. Selecting a process, sorting, paging and searching to zero matches kept all three overall plots and both GPU plots in place. Search retained keyboard focus. Collapsing panels and inspecting with the keyboard kept the three cursors synchronized. The browser showed Orca freshness and froze **age at read** on the inspected frame.

Thirteen API reads covered seven dashboard frames and three Orca attempts. In ten of the twelve pairs of adjacent reads, the session rows and source timestamp stayed identical while the source age increased. The other two pairs captured fresh attempts.

An offline fixture counted plots built for the same 40-process example with a selected process, two sessions, one job and one GPU. A normal visible refresh built nine plots in both versions.

| Action in the fixture | Plots built in 0.5.0 | Plots built in 0.6.0 |
| --- | ---: | ---: |
| Receive a frame in a hidden tab | 9 | 0 |
| Receive a frame with the overall and GPU panels collapsed | 9 | 4 |
| Select another process | 9 | 4 |
| Search while keeping the same selection | 9 | 0 |

Independent fixtures also checked that returning to a visible tab redraws the retained view and respects a paused frame. The browser checks did not exercise native tab visibility changes. Plot counts do not measure browser CPU, layout or paint time. These checks establish no memory or battery savings. Other physical machines and browser engines remain unverified.

### Scope of acceptance

Independent review confirmed that a session identity change is reported once after a gap in host sampling and that the paused age label matches the time of the read. Distribution tests covered relocation, reproducible packaging and record-preserving upgrades from 0.2.0 through 0.5.0.

The temporary browser server recorded 101 GET requests and zero POSTs. It refused all POST actions by design. Simulation playback left real tests idle and launched no workloads. The server exited and its temporary installation was removed. The [0.5.0 enforcement results](#050-release-status) below are historical. No live enforcement suite was repeated for 0.6.0.

## 0.5.0 release status

**Implementation and live checks accepted on one WSL 2 laptop on 2026-12-20.** The [Real limit tests panel](DASHBOARD.md#real-limit-tests) passed all five cases and a separate cancellation check. The tests ran from a temporary installation containing the runtime and dashboard assets, with no test suite or examples in the installed directory.

### Real jobs started from Simulation

**Run all** launched six temporary jobs across five cases. All **89 checks passed** and cleanup was verified. The launcher and test helper checked the job and shared limits before releasing work. All jobs and their shared group had zero swap allowance.

| Case | Checks passed | Observed result |
| --- | ---: | --- |
| CPU throttling | 14 | A 35% budget measured about 35.49% of one logical CPU. Both throttling counters increased. |
| Memory limit | 15 | The 64 MiB cap triggered the expected job-local out-of-memory kill. Kernel memory events and the service outcome confirmed it. |
| Task limit | 15 | The parent and seven children filled the eight-task budget. Linux refused the next fork with `EAGAIN` and the task-limit counter increased. |
| Wall timeout | 12 | The five-second deadline ended the job and a descendant that ignored the initial termination signal. The recorded timeout exit was 124. |
| Shared budget and stop/cancel | 33 | The pair used about 59.84% of one logical CPU under a shared 60% budget, with throttling. Stopping one job left the other active. Cancelling the second launcher then ended that job. |

The five case durations added up to **16.339 seconds**. The dashboard displayed **16.4 seconds** for the full run, including time between cases. The last available job CPU counters summed to **3.482452 CPU-seconds**. The largest individual job kernel memory peak was **64 MiB** (67,108,864 bytes). Counters can precede exit, and short CPU samples can exceed the nominal quota. These figures describe the six test jobs. They do not measure whole-host usage, complete lifetime CPU time or simultaneous aggregate memory.

**Separate Stop test check.** The operator used **Run selected** for Wall timeout, waited until the sleeping descendant was present and chose **Stop test**. One case was cancelled, four were unrun and cleanup was verified. The measurements above exclude this run.

Independent checks before and after testing found no tool services, an inactive shared slice with no control group or dependents, no remaining test cgroup and no retained test directories. The temporary server exited and the installation was removed. The existing dashboard remained unchanged.

### Offline, browser and review checks

- The offline suite ran 359 tests. **345 passed and 14 opt-in live tests were skipped.** The passes include all 21 distribution tests and a wrapper running 48 JavaScript cases. The distribution checks covered relocation, reproducible archives and record-preserving upgrades from 0.2.0, 0.3.0 and 0.4.0.
- Independent review confirmed two fixes. A sample at or below the CPU quota without sufficient throttling evidence is inconclusive. Unconfirmed exit of the external service launcher leaves cleanup unverified and preserves private evidence.
- The live browser showed five of five cases reported for **Run all** and one of one for the separate cancellation. **Live** indicated the active test. At a 390-pixel viewport the expanded expected and observed checks fit without horizontal overflow. The browser console was empty.
- A separate browser check with an inert controller verified authenticated same-origin requests and desktop and mobile layouts. It started zero jobs and supplied no enforcement evidence.

Other physical machines and browser engines remain unverified. The checks exercised the fixed local plan only. They did not run a GPU workload, test GPU quotas or establish whole-machine protection. Background host and GPU activity did not determine the results. The [0.4.0](#040-release-status) and [0.3.0](#historical-baseline-for-030) results below cover earlier releases.

## 0.4.0 release status

**Historical results from 2026-12-20.** The 0.4.0 release added existing host samples alongside the shared GPU and selected workload histories. This display change added no collectors or enforcement capabilities.

- The complete offline suite ran 328 tests: **314 passed and 14 optional live tests were skipped**. Its frontend wrapper included 36 passing JavaScript cases, with six new overall-view regressions.
- Independent review checked host calculations, missing/zero/invalid values, capacity changes, sampling gaps, shared inspection, bounded retention, sequence resets and simulation separation. Four additional synthetic checks included real sampler envelopes without running probes.
- Actual desktop (1440 px) and mobile (390 px) browser checks passed. Overall charts matched the host cards, remained visible with no jobs or matching processes, and shared pause, keyboard inspection and resume with GPU/workload views. Mobile charts stacked without horizontal overflow; the browser console had no errors.
- Distribution checks covered both matching-old-uninstaller upgrades from 0.2.0 and 0.3.0, preserved record bytes, relocation, authenticated installed assets and reproducible bundle generation. The old downloads remain unchanged.

These are local results from one Ubuntu 24.04 WSL 2 laptop. Browser checks used read-only monitoring and an empty private job store. No stress, OOM, task-exhaustion or GPU workload was started for 0.4.0. The accepted 0.4.0 archive contained 58 entries.

```text
wsl-resource-0.4.0.tar.gz
SHA-256 74983643e18cf4b5cdcab802b4e103c734e903ad0719fd94ef99c7017ac7daee
```

## Historical baseline for 0.3.0

The 0.3.0 checks ran on **2026-12-20** on one Ubuntu 24.04 WSL 2 laptop with Python 3.12 and systemd 255. Independent review accepted the release and subsequent low-limit pass. These local results cover that machine only.

### Release checks

- The complete suite ran 327 tests: **313 passed and 14 optional live tests were skipped**. Its frontend wrapper included 30 passing JavaScript cases.
- Independent review closed six process-discovery findings. Packaging checks covered relocation, installation, old-uninstaller migration, preserved records and reproducible archives.
- Authenticated desktop/mobile dashboard checks covered live process observations, filtering and history. GPU checks used read-only device telemetry and synthetic cases.

### Small-limit live pass

Five selected cases ran once across six owned jobs. All passed, with no skipped or unrun case.

| Control | Observed result |
| --- | --- |
| CPU quota | A 35% budget measured about 35.15% of one logical CPU, with increasing throttling counters. |
| Task limit | An eight-task budget allowed the parent plus seven children, then refused another fork with `EAGAIN`. |
| Wall timeout | A five-second limit stopped the job and a descendant that ignored TERM; the recorded timeout exit was 124. |
| Memory and swap | A 64 MiB job-local cap produced the expected kernel OOM evidence. Zero swap settings were read back; sampled swap peaks were zero. |
| Shared budget, stop and cancellation | Two bounded jobs shared a 60% CPU budget. Their finite-window aggregate measured about 61.57%, with throttling. Stopping one left its sibling active; cancellation then ended the sibling with the expected outcome. |

The pass took **17.02 seconds** elapsed. The sum of last recorded job CPU counters was **3.795773 CPU-seconds**. The maximum **single-job** kernel memory peak was **64 MiB**. These are job measurements, not whole-laptop consumption or a simultaneous aggregate memory peak. Short sampling windows can exceed a CPU quota's nominal percentage.

Checks confirmed requested limits before workload release, consistent reports and receipts, exited tracked processes and an empty final test-service/cgroup inventory. The existing dashboard process and served HTML remained unchanged. Independent review checked 141 recorded comparisons and reconstructed 18 manifest, receipt and report hashes. Failure-reporting corrections were checked with isolated offline fixtures, without another live run.

### Limits of this evidence

Last counters can precede exit; sampling can miss peaks. Full temporary event-log bytes were not retained for independent replay. The shared memory and task budgets were checked by readback, without exhausting those aggregate budgets. No GPU stress, hard GPU quota, host-wide pressure handling or Windows enforcement was tested. Another physical WSL machine remains unverified.

The original 0.3.0 archive has this SHA-256 checksum.

```text
wsl-resource-0.3.0.tar.gz
SHA-256 dd4adf67704bfafcac97266b8c45483cf9a802647f8d15c886212b7a3859187e
```

The [runbook](RUNBOOK.md) also includes a single optional sleeping-job check after preflight. In 0.5.0 the illustrative scenarios remain load-free. The separate [real test procedure](RUNBOOK.md#real-limit-tests-for-humans-and-ai-operators) is optional for ordinary setup and starts actual jobs. This summary excludes private records and laptop identifiers.
