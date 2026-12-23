# WSL Resource Monitor: beginner runbook

This guide covers **0.10.0**. Pick the scenario that matches what you want to do and follow its steps in order. Each scenario stands on its own and tells you what you should see after each step.

You do not need Orca for any scenario except 5 and 10.

| I want to… | Go to |
| --- | --- |
| Install the monitor for the first time | [Scenario 1](#scenario-1-install-for-the-first-time) |
| Upgrade from an older version | [Scenario 2](#scenario-2-upgrade-from-an-older-version) |
| See what is using my CPU and memory | [Scenario 3](#scenario-3-see-what-is-using-your-machine) |
| See my AI agents, and I do not have Orca | [Scenario 4](#scenario-4-see-your-agents-without-orca) |
| See my AI agents, and I use Orca | [Scenario 5](#scenario-5-see-your-agents-with-orca) |
| See my agents in the terminal, without a browser | [Scenario 6](#scenario-6-see-your-agents-in-the-terminal) |
| Be told when an agent waits for me | [Scenario 14](#scenario-14-be-told-when-an-agent-waits-for-you) |
| Show readable names instead of long IDs | [Scenario 7](#scenario-7-show-readable-names) |
| Keep a history of my agent sessions | [Scenario 8](#scenario-8-keep-a-history-of-your-sessions) |
| See Codex session IDs | [Scenario 9](#scenario-9-see-codex-session-ids) |
| Show only Orca's sessions, as 0.8.0 did | [Scenario 10](#scenario-10-show-only-orcas-sessions) |
| Run one command under a CPU and memory limit | [Scenario 11](#scenario-11-run-a-command-under-a-limit) |
| Fix something that looks wrong | [Scenario 12](#scenario-12-something-looks-wrong) |
| Stop the monitor or remove it | [Scenario 13](#scenario-13-stop-or-remove-the-monitor) |

## Before you start

**Where to type.** Every command in this guide goes into a WSL terminal: the Linux window you get when you start **Ubuntu** from the Windows Start menu. The one exception is marked "Windows PowerShell".

**The command.** After installation the program is at `"$HOME/.local/bin/wsl-resource"`. Copy it with the quotation marks. You never need `sudo`.

**It only watches.** Every scenario except 11 is read-only. The monitor does not stop, slow down or change your agents or any other program.

**To stop anything in this guide,** click the terminal where it runs and press Ctrl-C.

Four words you will meet:

| Word | Meaning here |
| --- | --- |
| Agent | An AI coding program that runs in your terminal, such as Claude Code, Codex, Gemini CLI, opencode or Antigravity CLI. |
| Session | One running agent together with every program it started. The monitor shows one row for each. |
| Session ID | The agent's own name for one conversation: a long code of letters and digits. |
| Orca | An optional app that runs agents for you. The monitor works with it and without it. |

## Scenario 1: Install for the first time

**You need:** Windows with WSL 2 and Ubuntu, and Python 3.12 or newer inside Ubuntu. Ubuntu 24.04 has it already.

1. Check that your Ubuntu uses WSL 2. In **Windows PowerShell**, run:

   ```
   wsl.exe --list --verbose
   ```

   You should see `2` in the VERSION column next to your distribution.

2. Check Python. In the WSL terminal, run:

   ```sh
   python3 --version
   ```

   You should see `Python 3.12` or a higher number.

3. Download these three files in your browser. The repository is public, so you need no GitHub account.

   - [Installation archive](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.tar.gz?raw=true)
   - [Archive checksum](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.tar.gz.sha256?raw=true)
   - [File manifest](https://github.com/TingAnWang/wsl-resource-monitor/blob/main/downloads/v0.10.0/wsl-resource-0.10.0.manifest.sha256?raw=true)

4. Copy the files from your Windows Downloads folder into a new folder in your Linux home. Replace `YOUR_WINDOWS_NAME` with your Windows user name.

   ```sh
   mkdir -p ~/wsl-resource-download
   cp /mnt/c/Users/YOUR_WINDOWS_NAME/Downloads/wsl-resource-0.10.0* ~/wsl-resource-download/
   cd ~/wsl-resource-download
   ls
   ```

   You should see three file names that start with `wsl-resource-0.10.0`.

5. Check that the files arrived unchanged, then unpack them. Run the lines one at a time.

   ```sh
   sha256sum -c wsl-resource-0.10.0.tar.gz.sha256
   tar -xzf wsl-resource-0.10.0.tar.gz
   sha256sum -c wsl-resource-0.10.0.manifest.sha256
   ```

   The first line should print `wsl-resource-0.10.0.tar.gz: OK`. The third prints many lines, and every one should end in `OK`. If any line says `FAILED`, stop and download the files again.

6. Install.

   ```sh
   cd wsl-resource-0.10.0
   python3 install.py
   ```

   You should see `Installed WSL Resource Monitor 0.10.0 at` followed by a path that ends in `.local/bin/wsl-resource`.

7. Check the installation.

   ```sh
   "$HOME/.local/bin/wsl-resource" --version
   "$HOME/.local/bin/wsl-resource" doctor
   ```

   The first command should print `0.10.0`. The second prints about a dozen lines. Look for these two:

   - A line that starts with `Dashboard ready`. It lists what works on your machine.
   - A line that starts with `Sessions ready`. It names the sources the monitor uses to find your agents.

   If the first of these lines says that controlled jobs are not ready, you can still do every scenario except 11.

**Keep the folder `~/wsl-resource-download/wsl-resource-0.10.0`.** You need it later to remove the monitor.

## Scenario 2: Upgrade from an older version

**You need:** the unpacked folder `wsl-resource-0.10.0`. Do Scenario 1, steps 3 to 5, and stop before step 6. You do not need the files of the version you have now.

This works for every version from 0.3.0 to 0.9.2. If you have Delta Resource 0.2.0, whose command is called `delta-resource`, follow [its own section](INSTALL_WSL.md#upgrade-from-020) instead.

1. Stop your dashboard if it is running: click its terminal and press Ctrl-C.

2. Go to the new folder and run its installer.

   ```sh
   cd ~/wsl-resource-download/wsl-resource-0.10.0
   python3 install.py
   ```

   You should see a line that starts with `Replaced WSL Resource Monitor` and names your old version, and further down a line that starts with `Installed WSL Resource Monitor 0.10.0`. The line that starts with `A dashboard of` matters only if you did not stop your dashboard in step 1.

3. Check the result.

   ```sh
   "$HOME/.local/bin/wsl-resource" --version
   ```

   You should see `0.10.0`.

Your saved records stay where they were. Nothing needs converting.

**If step 2 says that controlled jobs are still running,** nothing was changed. A controlled job is a command that you started as in Scenario 11. Wait for the jobs to finish and run step 2 again.

**If step 2 says `Installation was modified or is unowned` or `Package and installer versions disagree`,** nothing was changed. The installer found files that are not as an older version left them, or a version that it does not know. [What the installer checks](INSTALL_WSL.md#upgrade-from-030-to-092) explains both.

## Scenario 3: See what is using your machine

1. Start the dashboard in a terminal that you can leave open.

   ```sh
   "$HOME/.local/bin/wsl-resource" dashboard
   ```

   You should see four lines like these:

   ```
   Open http://127.0.0.1:8765/#token=…
   Copy the whole link, including the part after #. Without that part the page shows no data.
   Session sources: orca, claude, process-tree; labels: none
   Alerts: waiting 15 s, finished 60 s, job, memory 90% for 60 s
   ```

2. Copy the whole link from the line that starts with `Open`, including everything after `#token=`, and open it in your browser. The link works only on your own computer. Keep it private: do not put it in screenshots or messages.

3. Look at the top of the page. After a moment it should read **Live · Connected**.

4. Read **Overall WSL usage**. Its three charts show CPU, RAM and swap for everything inside WSL. Programs that run on the Windows side are not included.

5. Under **Workloads**, choose **Processes**. Choose a sort order such as CPU or memory to find the busiest program. Click a row to see its history.

6. You can switch to another tab or minimize the window and leave the dashboard open. While nobody looks at it, it measures only about every 40 seconds. When you come back, you should see new numbers within about two seconds. The charts show the time you were away as single dots instead of a line. The first CPU number is an average over up to 40 seconds.

7. When you have finished, go back to the terminal and press Ctrl-C. Closing the browser tab alone does not stop the dashboard.

**If you see `Address already in use`,** another dashboard is still running. Either stop it, or start this one on a free port:

```sh
"$HOME/.local/bin/wsl-resource" dashboard --port 0
```

**If the page says "Access required",** read the sentence below it. There are two cases:

- **The address came without a usable access code.** This happens when you copy the address from another browser tab or type it: the page removes the code from the address bar as soon as it has loaded. Copy the whole link from the terminal line that starts with `Open`, including the part after `#`.
- **The dashboard refused the access code.** The link comes from an earlier start of the dashboard, or part of it is missing. Each time you start the dashboard it prints a new link. Copy the whole link from the latest line that starts with `Open`.

## Scenario 4: See your agents without Orca

1. Start an agent as you normally do, for example Claude Code, in a WSL terminal. Leave it running.

2. In a second WSL terminal, start the dashboard and open its link as in [Scenario 3](#scenario-3-see-what-is-using-your-machine), steps 1 to 3. No extra option is needed.

3. Under **Workloads**, choose **Sessions**.

4. Read the summary line under the status line. It names each source and what it found:

   | You see | Meaning |
   | --- | --- |
   | **Orca: not installed, which is fine** | The monitor works without Orca. |
   | **Claude Code records: 1 session** | It matched one running Claude Code to its session ID. |
   | **Process tree: 1 agent** | It found one agent for which no session ID is available. |
   | **Off: Codex files** | Codex session IDs are switched off, which is the default. See [Scenario 9](#scenario-9-see-codex-session-ids). |

5. Read the rows. Each row is one agent and everything it started. The second line of a row starts with what the agent says it is doing, if it says so, for example **● Busy 12 min**. The [dashboard guide](DASHBOARD.md#read-the-session-list) explains each word. After that, the line says where the row comes from:

   | Second line | Meaning |
   | --- | --- |
   | **Agent record · verified · pts/3** | A Claude Code session. The monitor read the session ID from Claude Code's own record and checked that it belongs to this exact process. `pts/3` is the terminal it runs in. |
   | **Process tree only · no session ID · pts/4** | An agent without a session ID, such as Codex, Gemini CLI, opencode or Antigravity CLI. Its CPU and memory are still measured. |

6. Click a row. The inspector shows its CPU and memory history and explains in sentences how the session was identified.

**A new agent appears after it has run for about 3 seconds.** The list also says so while you wait.

Grey notes need no action. Only amber text reports a failure.

## Scenario 5: See your agents with Orca

1. Start the dashboard and open its link as in [Scenario 3](#scenario-3-see-what-is-using-your-machine), steps 1 to 3.

2. Under **Workloads**, choose **Sessions**.

3. Read the rows. The second line of a row starts with what the agent says it is doing, if it says so, for example **● Busy 12 min**. After that, it says where the row comes from:

   | Second line | Meaning |
   | --- | --- |
   | **Orca · verified** | An agent that Orca started and confirmed. |
   | **Agent record · verified · pts/3** | A Claude Code that you started outside Orca, for example in a plain terminal. |
   | **Process tree only · no session ID · pts/4** | Another agent started outside Orca. |

   An agent never gets two rows: one that Orca reports keeps its Orca row.

**A new agent inside Orca can take up to 30 seconds to appear.** The monitor waits for Orca to confirm it, so that the row does not first appear in one form and then change into another.

**If the summary line shows "Orca: failing" in amber,** Orca did not answer. The other sources keep working, and the monitor tries Orca again by itself.

**If Orca is installed but the summary says "not installed",** tell the monitor where Orca's command is. The usual place is `~/.orca/cli/bin/orca`:

```sh
"$HOME/.local/bin/wsl-resource" dashboard --orca-cli "$HOME/.orca/cli/bin/orca"
```

Do not use `/usr/bin/orca`. That is a different program, a screen reader.

## Scenario 6: See your agents in the terminal

1. Take one snapshot. It takes about a second.

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions status
   ```

   You should see something like this, with your own values. The session ID is shortened here.

   ```
   Local sessions   2026-12-22T04:12:08+00:00   observe only   ? = unknown
   Sources: orca, claude, process-tree; labels: none
   SESSION           SOURCE      TERMINAL  AGENT   MAPPING   STATE       PID  CPU%/1  CPU%/VM  RSS MiB  PROCS  THREADS  GPU MiB  NOTES
   claude:3f9c1a2e…  agent_file  pts/3     claude  verified  busy 12m  41235     4.0     0.25    455.6      6       39        ?  -
   Orca is not installed.
   Inclusive process trees may overlap. RSS is sampled. GPU ownership is unknown.
   STATE is what the agent reports about itself and for how long, unchecked. background: its turn ended, its own commands still run.
   ```

   The line `Orca is not installed.` appears only on a machine without Orca. It is not an error.

2. Read the columns:

   | Column | Meaning |
   | --- | --- |
   | SESSION | The row's key. `claude:…` and `orca:…` carry a session ID. `tree:…` means that no session ID is available. |
   | SOURCE | Where the row comes from: `orca`, `agent_file` (the agent's own record) or `process_tree`. |
   | TERMINAL | The terminal the agent runs in, such as `pts/3`. |
   | AGENT | Which agent it is. |
   | MAPPING | `verified` when the session ID was checked against this exact process. |
   | STATE | What the agent says it is doing, and for how long: `busy`, `idle`, `waiting` (for you) or `background` (its turn has ended, but commands it started still run). `other` is a word that the monitor does not know. `-` means that the agent reports nothing the monitor can use, which is normal for Codex and Gemini CLI outside Orca. |
   | PID | The agent's process ID. |
   | CPU%/1 | CPU use as a share of one core. 100 means one core fully busy. |
   | CPU%/VM | CPU use as a share of all cores that WSL has. |
   | RSS MiB | Memory in use by the agent and everything it started. |
   | PROCS, THREADS | How many processes and threads that is. |
   | GPU MiB | Always `?`. The monitor cannot tell which agent uses the GPU. |
   | NOTES | `-` means nothing to report. |

3. To watch for a while, take a sample every 2 seconds for 30 seconds:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions monitor --interval 2 --duration 30
   ```

   The table is printed again at every sample. Press Ctrl-C to stop early.

**A `?` in the CPU columns of the first sample is normal.** A CPU rate needs two samples. The NOTES column then reads `cpu_baseline` or `partial_baseline`.

## Scenario 7: Show readable names

Session IDs are long codes. You can ask for two kinds of readable names. Both are off unless you ask for them.

| Name | What it is | Works for |
| --- | --- | --- |
| `directory` | The name of the folder the agent was started in | Every agent |
| `name` | The session name that Claude Code keeps | Claude Code only |

1. In the terminal, add `--session-labels`:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions status --session-labels directory,name
   ```

   The table gains a DIRECTORY and a NAME column at the right.

2. In the dashboard, start it with the same option and open the new link:

   ```sh
   "$HOME/.local/bin/wsl-resource" dashboard --session-labels directory,name
   ```

   In **Sessions**, each row is now named after its session name, with the folder in its second line.

**Before you switch names on, know what they contain.** Claude Code derives a session name from your conversation, and a folder name can be a project name. With names on, they are visible to anyone who sees your dashboard or a screenshot of it, and they are written into recordings (Scenario 8), which then go to a separate file whose first line says that it contains names.

**If you see `--session-labels name requires the claude session source`,** you asked for `name` while the Claude Code source is switched off. Use `directory` alone, or leave `--session-sources` at its default.

## Scenario 8: Keep a history of your sessions

The monitor saves nothing by itself. It records only while a recording command runs.

1. Record for as long as you want a history. This example takes a sample every 2 seconds for 10 minutes:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions monitor --interval 2 --duration 600 --record
   ```

   The first line it prints should start with `wsl-resource recording observations in` and name a file under `.local/state/wsl-resource`. Leave the terminal open. Press Ctrl-C to stop early; what was recorded so far is kept.

2. Read the summary of everything recorded:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions report
   ```

   For each session you should see a few lines like these (shortened):

   ```
   claude:3f9c1a2e…  claude_session  source agent_file (claude_session_file)  instances 1  300/300 measured samples  verified
     Observed 2026-12-22T04:12:17+00:00 to 2026-12-22T04:22:17+00:00  root PIDs 41235  terminals pts/3
     CPU seconds 24.10 (lower bound)  measured intervals 299  covered seconds 598.0  gaps 0 (0.0 seconds)
     Peak sampled RSS 456.4 MiB  peak processes 6  peak threads 39  GPU unknown
   ```

3. To read one session only, copy its whole key from the start of its first line and put it after `report` in quotation marks:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions report 'claude:PASTE-THE-WHOLE-KEY-HERE'
   ```

How to read the numbers:

- **CPU seconds** is how much CPU time the session used while you were recording. It is a lower bound: work between two samples by a program that had already exited is not counted.
- **Peak sampled RSS** is the highest memory seen at a sample, in MiB, as in `sessions status`.
- The report covers only the time a recording was running. It is not the whole life of a conversation.

## Scenario 9: See Codex session IDs

Without any option, a running Codex appears as a **Process tree only** row: measured, without a session ID.

**Read this first.** Reading Codex session IDs is built and passes its tests with test data, but it has not yet been checked against a real running Codex. That is why it is off by default. Trying it is safe: if it finds no ID, the row stays **Process tree only**.

1. Start Codex as you normally do and leave it running.

2. Add `codex` to the sources. In the terminal:

   ```sh
   "$HOME/.local/bin/wsl-resource" sessions status --session-sources orca,claude,codex,process-tree
   ```

   Or in the dashboard:

   ```sh
   "$HOME/.local/bin/wsl-resource" dashboard --session-sources orca,claude,codex,process-tree
   ```

3. Look at the Codex row. If the ID was found, the SESSION column starts with `codex:`, and in the dashboard the second line starts with **Codex conversation file**.

For this source the monitor looks only at which files the Codex process has open. It opens none of them.

## Scenario 10: Show only Orca's sessions

Use this if you want to see only the sessions that Orca knows.

In the terminal, where the output is exactly that of 0.8.0:

```sh
"$HOME/.local/bin/wsl-resource" sessions status --session-sources orca
```

In the dashboard, where each row also shows the state that Orca reports for the agent:

```sh
"$HOME/.local/bin/wsl-resource" dashboard --session-sources orca
```

The dashboard's third start-up line should read `Session sources: orca; labels: none`.

## Scenario 11: Run a command under a limit

This is the only scenario that starts something. It runs **a new command** under limits that you choose. It cannot put limits on an agent that is already running.

**You need:** in Scenario 1, step 7, the line that starts with `Dashboard ready` must include `controlled jobs ready`.

1. Run a harmless test: sleep for one second with at most 25% of one CPU core and 64 MiB of memory.

   ```sh
   "$HOME/.local/bin/wsl-resource" run --profile review --name first-check \
     --session-id first-check --assignment-id setup-check \
     --cpu-percent 25 --memory-mib 64 --swap-mib 0 --tasks 8 --wall-seconds 8 \
     --batch -- /usr/bin/sleep 1
   ```

   After about a second you should see `wsl-resource job` followed by a 32-character job ID.

2. Look at the result.

   ```sh
   "$HOME/.local/bin/wsl-resource" status
   ```

   You should see a row named `first-check` whose STATE is `succeeded`.

3. To run your own command, put it after the `--` in place of `/usr/bin/sleep 1` and choose limits that fit it. The [step-by-step runbook](RUNBOOK.md#6-start-your-actual-work-under-a-budget) explains the options and how to stop a job.

## Scenario 12: Something looks wrong

| What you see | What to do |
| --- | --- |
| `No such file or directory` when you type the command | Type the full path with its quotation marks: `"$HOME/.local/bin/wsl-resource"`. If it is still missing, do Scenario 1 again from step 6. |
| `Address already in use` when you start the dashboard | Another dashboard is running. Stop it with Ctrl-C in its terminal, or add `--port 0`. |
| The page says **Access required** | Copy the whole link, including `#token=…`, from the latest line that starts with `Open` in the terminal where the dashboard is running now. An address copied from another browser tab does not work. See [Scenario 3](#scenario-3-see-what-is-using-your-machine). |
| The page says **Offline** | The dashboard was stopped, or WSL was shut down. Start the dashboard again and open the new link. |
| When you come back to the page, part of the charts is single dots instead of a line | Normal. The page was hidden at that time, and the dashboard then measures only about every 40 seconds. To measure at the full rate all the time, start it with `--idle-interval off`. |
| The Sessions list is empty | Read the sentence in the list: it says why. Most often no agent is running, or the agent started less than 3 seconds ago. |
| My agent is running but has no row | Wait 3 seconds, or up to 30 seconds with Orca. Also check that the agent runs inside the same WSL distribution: agents on the Windows side or in containers are not shown. |
| A Claude Code row says **Process tree only** | Click the row. The inspector says in a sentence why the session ID could not be used, for example that the record was not readable. The measurements are still correct. |
| A row says **ambiguous** | One process serves several sessions, or two processes claim the same session. The monitor then shows no session ID and does not guess. |
| The top of the page says **Live · Partial** in amber | Something the monitor should have read failed. The amber sentence names it. Other readings stay valid. If you use Orca, this can also appear for a few seconds when you come back to the page, until the monitor has asked Orca again. |
| `Orca is not installed.` | Normal on a machine without Orca. Nothing to do. |
| A `?` or a dash in place of a number | The value is unknown. It does not mean zero. Wait for the next sample. |
| `doctor` says controlled jobs are not ready | Watching still works. Only Scenario 11 needs this. See [when controlled jobs are blocked](INSTALL_WSL.md#when-controlled-jobs-are-blocked). |
| A message about conflicting options | You combined options that exclude each other, for example a name label without the Claude Code source. Remove one of them. |

## Scenario 13: Stop or remove the monitor

**To stop:** click the terminal where the dashboard or a `monitor` command runs and press Ctrl-C. The dashboard can take up to three seconds to stop. Your agents keep running. Nothing of the monitor keeps running in the background.

**To remove:**

1. Stop the dashboard as above.

2. Go to the folder you kept in Scenario 1 and run its installer with `--uninstall`.

   ```sh
   cd ~/wsl-resource-download/wsl-resource-0.10.0
   python3 install.py --uninstall
   ```

   You should see a line that starts with `Removed` and ends with `Monitoring records preserved.`

Removal keeps your recordings. They are in `~/.local/state/wsl-resource`. Delete that folder yourself only if you no longer want them.

**If it says that controlled jobs are still running,** nothing was removed. Wait for the jobs to finish and run it again.

## Scenario 14: Be told when an agent waits for you

The dashboard can tell you when an agent waits for your answer, so that you do not have to watch its terminal. It also tells you when an agent has finished a turn that took a minute or longer, when a command that you started as in Scenario 11 fails, and when the machine runs short of memory. Each of these is called an **alert**. Your browser can show an alert on your screen as a **notification** while you work in another window.

**You need:** an agent that reports its state. Claude Code does. Inside Orca, the other agents that Orca lists can do so too. Codex and Gemini CLI outside Orca do not, so the monitor cannot tell when they wait.

1. Start the dashboard in a terminal that you can leave open.

   ```sh
   "$HOME/.local/bin/wsl-resource" dashboard
   ```

   The line that starts with `Alerts:` should begin with `Alerts: waiting 15 s`. This means that you are told about an agent once it has waited for 15 seconds.

2. Open the whole link in your browser, for example in Chrome on Windows, as in [Scenario 3](#scenario-3-see-what-is-using-your-machine), step 2.

3. Find **Alerts** near the top of the page. If nothing has happened yet, it says **No alerts.** Beside the button **Enable notifications** you should see **Not asked**.

4. Click **Enable notifications**. The browser asks whether this address may show notifications. Allow it.

   The text beside the button should change to **Notifications on**, and the button to **Pause notifications**.

5. Go back to your work. Leave the browser running and the dashboard's tab open. The tab can be in the background, and the window can be minimized.

6. When an agent has waited for you for 15 seconds, you should see a notification with the title **WSL Resource Monitor** and a sentence such as:

   ```
   claude 3f9c1a2e (pts/3) is waiting for you.
   ```

   It names the kind of agent, the start of its session ID and its terminal. It usually comes within seconds after that. In some cases it can take a minute or two, for example when the browser slows down pages in the background.

7. Go to that agent's terminal and answer it. The notification should then disappear by itself. If you click the notification instead, the browser brings the dashboard forward and selects the agent's row.

You do not get a notification while you are looking at the dashboard. The alert is then in the list **Alerts**, and the tab's title shows the number of active alerts, for example **(1) WSL Resource Monitor**.

**To have quiet for a while,** click **Pause notifications**. The list goes on. Click **Resume notifications** when you want them again.

**To change what you are told about,** stop the dashboard with Ctrl-C, start it again with one of these commands and open the new link:

| I want… | Command |
| --- | --- |
| To hear about a waiting agent only after a minute | `"$HOME/.local/bin/wsl-resource" dashboard --alert waiting=60` |
| No alert when an agent has finished a turn | `"$HOME/.local/bin/wsl-resource" dashboard --alert finished=off` |
| To hear about memory at 80% instead of 90% | `"$HOME/.local/bin/wsl-resource" dashboard --alert memory=80` |
| No alerts at all | `"$HOME/.local/bin/wsl-resource" dashboard --alerts off` |

You can use `--alert` several times in one command, once for each thing you want to change. The [dashboard guide](DASHBOARD.md#alerts-and-notifications) lists everything you can set.

**If no notification comes,** look at the text beside the button:

| You see | What to do |
| --- | --- |
| **Not asked** | Click **Enable notifications** and answer the browser's question. |
| **Blocked by the browser** | Notifications were refused for this address. Allow them in the browser's settings for this site. The text should then change to **Notifications on**. |
| **Paused in this tab** | Click **Resume notifications**. |
| **Notifications on** | Check that Windows shows notifications of your browser and that **Do not disturb** is off. The page cannot see these settings. |

After you restart the dashboard, open its new link. The old tab gets no more alerts.

## Where to read more

- [Step-by-step runbook](RUNBOOK.md): the complete guide, including limits, real limit tests and guidance for an AI operator.
- [Dashboard guide](DASHBOARD.md): every part of the page.
- [Session guide](SESSIONS.md): every option of the `sessions` commands.
- [What the monitor reads](SESSION_OBSERVATIONS.md#what-the-local-sources-read): the exact files it looks at to find your agents.
- [Installation guide](INSTALL_WSL.md): other versions, custom locations and systemd setup.
