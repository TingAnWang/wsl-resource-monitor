# Install WSL Resource Monitor on your WSL machine

Use your own Linux account in the distribution that runs your work. All code, records and dashboard access stay local to that installation and account. You do not need an existing dashboard, Orca account or NVIDIA GPU.

The tested baseline is **Ubuntu 24.04 on WSL 2**, with Python 3.12 and systemd 255. Missing capabilities were also tested with simulated inputs. Other distributions and a second physical machine have not been verified. The installer requires Linux and Python **3.12 or newer**. Reading individual processes needs access to Linux procfs. Controlled jobs have additional requirements below.

If you already use WSL Resource Monitor 0.3.0 to 0.9.2, the installer replaces it by itself: start with [upgrade preparation](#before-upgrading). [Delta Resource 0.2.0](#upgrade-from-020) needs its own uninstaller. The fresh installation below assumes the command is absent.

## Install offline

1. In Windows PowerShell, use `wsl.exe --list --verbose` to check that your distribution shows version **2**. This is separate from the WSL software release shown by `wsl.exe --version`. See [Microsoft's WSL commands](https://learn.microsoft.com/en-us/windows/wsl/basic-commands).
2. In that distribution, run `python3 --version`. If needed, obtain a suitable Linux Python through your distribution or administrator first. Keep the interpreter used for installation available. You can use its full path instead of `python3`.
3. Copy the archive and its matching checksum from a trusted source to a fresh directory under your Linux home. Use the [WSL Linux filesystem](https://learn.microsoft.com/en-us/windows/wsl/filesystems), including for installation and records. A checksum detects changed bytes. It cannot authenticate the sender.
4. In that directory, run these commands as your normal user. Stop if any check fails.

```sh
sha256sum -c wsl-resource-0.10.0.tar.gz.sha256
tar -xzf wsl-resource-0.10.0.tar.gz
cd wsl-resource-0.10.0
sha256sum -c MANIFEST.sha256
python3 install.py
"$HOME/.local/bin/wsl-resource" --version
"$HOME/.local/bin/wsl-resource" doctor
```

The version check should print `0.10.0`. The installer places `wsl-resource` under `~/.local/bin` and versioned program files under `~/.local/lib`. First installation requires a writable Linux filesystem that supports execution, anonymous temporary files (`O_TMPFILE`) and linking the launcher through `/proc/self/fd`. Use a Linux home directory on the distribution's native filesystem. The installer needs no sudo, pip, Node, network access or shell profile changes. It leaves system Python packages alone, following the isolation advice in the [Python Packaging User Guide](https://packaging.python.org/en/latest/guides/installing-stand-alone-command-line-tools/). Keep the extracted release for its documentation and uninstaller.

If the default location has an unrelated command, symlinks or unsafe permissions, leave it intact. Choose a fresh absolute Linux prefix you own. Spaces are supported. Avoid control characters, double quotes, percent signs, dollar signs and backslashes in the installation and interpreter paths.

```sh
python3 install.py --prefix "$HOME/WSL Tools"
"$HOME/WSL Tools/bin/wsl-resource" doctor
```

For a custom prefix, use the executable path printed by the installer throughout this guide.

## Before upgrading

1. Wait for your controlled jobs to finish, or stop them. A job that is still running when its program files are removed loses its result: see [Controlled jobs during an upgrade](#controlled-jobs-during-an-upgrade). If you ran a real limit test, record the result and verify its cleanup. Test results in server memory disappear on restart. Stop your dashboard with Ctrl-C. Keep the same Linux user, [record directory settings](#choose-a-record-directory) and installation prefix. Back up important records.
2. Obtain 0.10.0 from a trusted source, check its archive checksum, extract it and verify `MANIFEST.sha256` as in [Install offline](#install-offline). Stop before running the installer. You do not need the release you have now, unless it is 0.2.0.
3. Follow [Upgrade from 0.3.0 to 0.9.2](#upgrade-from-030-to-092) or [Upgrade from 0.2.0](#upgrade-from-020). `"$HOME/.local/bin/wsl-resource" --version` prints the version you have. For a custom prefix, add the same `--prefix "$HOME/WSL Tools"` (using your original path) to the installer command and adjust every executable path.

### Controlled jobs during an upgrade

A controlled job keeps using the installation that launched it until it ends. Its launcher runs from those files, and when the job stops, systemd runs that installation's helper once more (the post-stop step) to report the result. If the files are removed while the job runs, the job itself still runs to its end, but the post-stop step cannot start. The unit then fails, and the launcher records outcome `unknown`, wrapper exit 125 and the warning `systemd completion data unavailable`. The job's own exit code and systemd's result are lost. Replacing and removing an installation both remove its files. Records of other jobs are unaffected.

Since 0.8.0 the installer checks for this before it replaces or removes an installation. It asks your systemd user manager for controlled-job units (`delta-resource-*.service`) that are not inactive, whichever installation started them. If there are any, it changes nothing and stops with a message such as `2 controlled jobs are still running, and removing this installation now would delete files that they use.` Wait for the jobs to finish, or stop them with `"$HOME/.local/bin/wsl-resource" stop JOB_ID` (`status` lists the job IDs of the selected record directory), then run the installer again. To go ahead anyway, add `--ignore-running-jobs`: the installer then warns, and those jobs end as described above. If the user manager cannot be asked, the installer continues and prints `Could not check for running controlled jobs`. The 0.10.0 installer checks in the same way when it replaces or removes an older release, also one whose own uninstaller has no such check. A fresh installation removes nothing and does not check. A job started after the check is not covered, so do not start jobs while the installer runs.

The uninstallers of 0.7.1 and earlier do not check, so before using one of those, 0.2.0's included, list running jobs yourself. The following command should report `0 loaded units listed`.

```sh
systemctl --user list-units 'delta-resource-*'
```

Finishing jobs first also avoids mixing versions. A job launched by an older copy whose files stay in place, such as an extracted source tree, keeps working after you install a newer version, but it keeps the rules of the version that launched it. A job started by 0.7.1 is labelled by 0.7.1's rules even when 0.8.0 or a later version stops it, so a stop of such a job that ignores TERM still ends as `timeout` with exit 124. Its stop also holds the per-user lock while systemd waits for the job to exit, as in 0.7.1, and new launches wait meanwhile.

**Before you replace the files of a source tree, let its controlled jobs finish and stop its dashboard.** This applies to `git pull` in a clone and to copying a release over an extracted one. A running job needs one helper file of the tree it was started from when it ends, and 0.10.0 moves that file to another folder. If the file is gone, the job still runs to its end, but its record says outcome `unknown`, wrapper exit 125, and its own exit code is lost. An installed copy is not affected by changes to a source tree.

### Upgrade from 0.3.0 to 0.9.2

<a id="upgrade-from-091"></a> <a id="upgrade-from-090"></a> <a id="upgrade-from-080"></a> <a id="upgrade-from-071"></a> <a id="upgrade-from-070"></a> <a id="upgrade-from-060"></a> <a id="upgrade-from-050"></a> <a id="upgrade-from-040"></a> <a id="upgrade-from-030"></a>After [preparing the upgrade](#before-upgrading), run the new installer from its extracted directory. There is nothing to uninstall first.

```sh
cd wsl-resource-0.10.0
python3 install.py
```

It first prints the version it replaced, such as `Replaced WSL Resource Monitor 0.9.2.`. If the old program folder stays because you added files to it, the next line names it. Then it says what becomes of a dashboard or a controlled job of the old version, in case one is still running, and ends with the same lines as a fresh installation. Continue with [Verify the upgrade](#verify-the-upgrade).

- **What it checks first.** The installer has a list of the files that each release from 0.3.0 to 0.9.2 installed. It reads every file of the installed release and compares them with the checksums recorded when it was installed. If a file is missing, changed, linked or writable by others, it changes nothing and stops with exit status 2. `Package and installer versions disagree` means that the installed version is not one of these, for example a newer one, or that the folder mixes parts of two versions. Leave the files intact and inspect the conflict.
- **What it removes.** Only the files on that list, after the command starts the new version. If you added files to the old program folder, they stay, and the installer names the folder. Records and unrelated files stay as they are.
- **Programs that still run from the old version.** A dashboard reads its page when it starts. One that you did not stop keeps showing the old version, and it can no longer start a real limit test. Stop it with Ctrl-C and start it again. For a controlled job see [the section above](#controlled-jobs-during-an-upgrade).
- **If the installation is interrupted.** The command starts either the old or the new version, and that version is complete. Run the installer again. A folder `wsl-resource-VERSION-…` under `~/.local/lib` or a hidden file `.wsl-resource-…` beside the command can stay behind. Nothing uses them.

No record conversion is needed. 0.9.0, 0.9.1 and 0.9.2 write the same job and session records as 0.10.0. The session observations of 0.8.0 are read as they are. Receipts written by 0.7.1 and earlier lack the field `stop_enforcement`, which reads as `unknown`.

The way of the earlier guides still works too: run the old release's own `install.py --uninstall`, then install 0.10.0.

### Upgrade from 0.2.0

Delta Resource 0.2.0 has another command name, and the 0.10.0 installer never changes it. When `delta-resource` lies beside the new command, the installer says so in its last line. Obtain the 0.2.0 archive as well, check it like the new one and extract the two directories side by side. After [preparing the upgrade](#before-upgrading), confirm `"$HOME/.local/bin/delta-resource" --version` prints `0.2.0`. Then, from the parent of both directories, run the matching uninstaller and install the new release.

```sh
python3 delta-resource-0.2.0/install.py --uninstall &&
  python3 wsl-resource-0.10.0/install.py
```

Update shortcuts and scripts to use `wsl-resource`. The compatibility launcher at `bin/delta-resource` is available only in the extracted source tree.

### Verify the upgrade

```sh
"$HOME/.local/bin/wsl-resource" --version
"$HOME/.local/bin/wsl-resource" sessions report
"$HOME/.local/bin/wsl-resource" doctor
```

Expect `0.10.0` and check that your earlier history is visible. The installer does not open, move or delete records. Existing record schemas and job ownership identifiers retain their original names. If history is missing, check the state selection below. Read the [preflight results](#read-the-preflight) before starting new work. Start a new dashboard and use its newly printed private link.

### Go back to an older release

Remove 0.10.0 with its own installer, then install the older release. From the parent of both extracted directories, for 0.9.2:

```sh
python3 wsl-resource-0.10.0/install.py --uninstall &&
  python3 wsl-resource-0.9.2/install.py
```

An older installer cannot replace or remove 0.10.0. It changes nothing and stops with exit status 2, but its message does not say why: `[Errno 2] No such file or directory`, with a path that ends in `delta_resource/__init__.py`.

Your records stay. 0.9.0 to 0.9.2 read what 0.10.0 recorded. 0.8.0 shows the Orca sessions in it and ignores the rest; recordings made with `--session-labels` are in a separate file that 0.8.0 does not read.

## Choose a record directory

Use a private, owner-only Linux directory without symlinks. Use the same selection in each shell running a job, report or dashboard. A missing directory is normal on first use. A custom installation prefix does not change the record directory.

- Set `WSL_RESOURCE_STATE_DIR` to specify a path. The old `DELTA_RESOURCE_STATE_DIR` still works. If both are nonempty, use the same path or unset one. State-dependent commands refuse conflicting choices.
- With neither set, the base is `$XDG_STATE_HOME` when provided or `~/.local/state` otherwise. A fresh store uses `wsl-resource` under that base. If only the old `delta-resource` store exists, the program continues to use it in place.
- If both default stores exist, select one explicitly. The program does not merge them. To read an older default store in the current shell, run the following commands.

```sh
unset DELTA_RESOURCE_STATE_DIR
export WSL_RESOURCE_STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/delta-resource"
"$HOME/.local/bin/wsl-resource" sessions report
```

If the old installation used a custom directory, keep that path instead. A different selection changes the visible history without changing the files.

## Read the preflight

`doctor` reads the local setup. It does not start a service, open a listening port, run a test job, query agent lists or change system settings. **Exit 0** means the controlled-job preflight passed. **Exit 1** means a control prerequisite failed. Check the feature lines independently. Use `doctor --json` for `capabilities`, per-feature `next_steps`, manager properties, controller names and missing GPU sensor reasons. Keep diagnostics private as they may include host, device and process identifiers.

| Feature | What the result tells you |
| --- | --- |
| Processes | Checks process discovery independently of Orca and job controls. Read access to particular processes and I/O counters can still vary. |
| Dashboard | Checks the static files, state access and a CPU/RAM sample. A partial sample can still provide useful readings. The WSL marker is a kernel-name hint. Check the actual WSL generation in PowerShell. |
| Controlled jobs | Checks the local user manager, cgroup hierarchy, helper paths and runtime prerequisites. Every actual launch still verifies the service and kernel limits before releasing the command. |
| Orca | `cli_found` means an eligible executable was found. Only `sessions status` or active observation can check connectivity and map sessions. Without one, the text shows `not installed`; Orca is optional. |
| Sessions | Shows the default session sources, the Orca CLI, the Claude configuration directory and its `sessions` directory (found, safe and searchable), the Codex home's `sessions` directory (found and safe) with whether this process can read its own descriptor table (the Codex source reads the descriptors of a Codex process), and whether the process census can run. A missing directory or Orca CLI is neutral. An unsafe Claude directory gives `partial` with a next step. Doctor opens the Claude directory and its `sessions` directory and runs `stat` on the Codex `sessions` directory; it lists neither and reads no session record. |
| NVIDIA | `doctor` waits up to five seconds for the device query, as long as the dashboard's own one-shot query, and otherwise says how long it waited. On a machine where `nvidia-smi` is slow, `doctor` can therefore take up to five seconds longer. The other commands keep their one-second budget. Missing sensors appear as gaps. The status describes device telemetry, independently of the driver process list. |

To use the dashboard even when controlled jobs are blocked, run this in a WSL terminal.

```sh
"$HOME/.local/bin/wsl-resource" processes monitor --interval 2 --duration 10
"$HOME/.local/bin/wsl-resource" dashboard --discovery process
```

The default dashboard mode, `auto`, combines individual processes with the **Sessions** list: agents found through their own session records and process trees and, when the Orca IDE is installed, Orca's session trees. Use `--discovery process` to disable Orca queries; the Sessions list still shows the agents found without Orca. Use `--discovery orca` to omit individual processes and the sessions found without Orca. In the process view the default scope is your Linux user. See [process discovery and agent rules](PROCESSES.md) for broader scope and optional configuration.

The dashboard defaults to `--interval 2 --idle-interval 40 --session-interval 6`. Host, job and enabled process sampling target two seconds while somebody looks at the dashboard. Ten seconds after the last visible page stops asking, the dashboard is [idle](DASHBOARD.md#hidden-tabs-and-collapsed-charts) and takes a sample at least every 40 seconds. When you come back, the page gets a new sample at once. `--idle-interval off` keeps the two-second target all the time. The dashboard keeps one [long-running `nvidia-smi`](DASHBOARD.md#gpu-history) in the background and falls back to one query at a time, each with a five-second budget, if that fails. Other readings can advance while a GPU reading is pending. Orca targets the larger of `--interval` and `--session-interval`, six seconds here. Orca agent and terminal metadata is cached and refreshed about every 30 seconds while somebody looks at the dashboard (`--session-metadata-interval`), sooner when agents start or stop. Use `--session-interval 2` with a two-second base to check healthy Orca sessions in every sample. A failing source can [wait longer before retrying](DASHBOARD.md#when-gpu-or-orca-readings-fail).

Open the complete loopback link printed in **your** terminal, including the part after `#`. Keep it private. Its access token also authorizes real limit test actions. If the port is busy, use `dashboard --port 0` for a free port. Check [Overall WSL usage](DASHBOARD.md#overall-wsl-usage) for CPU, RAM and swap history even with no jobs running. The [runbook](RUNBOOK.md) walks through monitoring and optional job controls.

**Real limit tests are optional.** Ordinary monitoring and illustrative playback do not launch jobs. Only an explicit start under [Simulation → Real limit tests](DASHBOARD.md#real-limit-tests) or the authenticated [start API](DASHBOARD_API.md#real-limit-tests) requests the fixed test plan. A successful `doctor` cannot guarantee a test will start. Test preflight also requires Linux process file descriptors (pidfds) to track owned processes, an unused controlled group, no competing test for this Linux user and at least 512 MiB available RAM. Nothing is reserved. If blocked, leave other jobs alone and review the reason.

Closing a tab does not cancel an active test. Use **Stop test** and wait for the cleanup result. Ctrl-C in the terminal stops the dashboard and requests cancellation of its own test. It leaves other jobs and agents alone.

## When controlled jobs are blocked

First check the current Linux login and the running user manager.

```sh
cat /proc/1/comm
systemctl --user --no-pager show -p Version -p ControlGroup
ls -ld "/run/user/$(id -u)"
```

- **Boot and version.** Controlled jobs target systemd 255 or newer with systemd as PID 1. The Linux distribution needs executable `systemctl`, `systemd-run` and `busctl` under `/usr/bin`. An older systemd may require a newer distribution. Enabling systemd alone does not upgrade it.
- **User manager.** Use a normal login as the intended user. The expected group is `/user.slice/user-UID.slice/user@UID.service` with your numeric UID in both places. The runtime directory `/run/user/UID` must belong to that user, be writable and searchable, and deny all group and other access. If it is missing or the bus is unreachable, check login setup with the administrator. Avoid substituting another user's bus or a shared runtime directory.
- **Controllers.** The manager's cgroup v2 directory must list `cpu`, `memory` and `pids` in `cgroup.controllers` and expose `memory.swap.max` even for a zero swap limit. If a check fails, ask the administrator about kernel support and delegation to the user manager. See the [kernel cgroup v2 reference](https://docs.kernel.org/admin-guide/cgroup-v2.html). A global controller list alone cannot confirm delegation.
- **Paths and records.** Check the [selected record directory](#choose-a-record-directory) for conflicting settings, permissions or symlinks. If the helper check fails, reinstall the complete release with supported paths.

### Manual boot changes are optional and disruptive

If PID 1 is already systemd, skip this step. For WSL 2, [Microsoft's systemd setup guide](https://learn.microsoft.com/en-us/windows/wsl/systemd) specifies WSL software version 0.67.6 or later and distribution-specific package prerequisites. Ask the machine owner or administrator before making changes. Enabling systemd changes how this distribution starts services. With approval, preserve existing `/etc/wsl.conf` settings and set `systemd=true` in its single `[boot]` section.

**Save work and coordinate downtime across every running distribution first.** Microsoft's PowerShell restart procedure uses `wsl.exe --shutdown`, which [immediately stops all WSL distributions and the WSL 2 VM](https://learn.microsoft.com/en-us/windows/wsl/basic-commands#shutdown), including active jobs and dashboards. Reopen the distribution and rerun `doctor` after the planned restart. Neither installation nor diagnostics performs these steps.

## Optional sources

- **Orca IDE.** Wrapped jobs, declared session labels and the list of existing agent sessions work without Orca. To add Orca's own sessions to that list, point `ORCA_CLI_COMMAND` at the trusted Orca IDE executable or supply its full path with `sessions status --orca-cli PATH` or `dashboard --orca-cli PATH`. The default candidate is `~/.orca/cli/bin/orca`. Avoid the bare name `orca` and the unrelated `/usr/bin/orca` screen reader. See [session observation](SESSIONS.md).
- **NVIDIA.** The monitor searches for `nvidia-smi` under `/usr/lib/wsl/lib`, `/usr/bin` and `/usr/local/bin`. If unavailable, CPU and memory monitoring can continue. WSL exposes a limited set of NVIDIA features through the Windows driver. Follow [NVIDIA's WSL guidance](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) and avoid installing a Linux display driver in WSL. Device readings cannot establish per-agent ownership or enforce GPU/VRAM quotas.

## Remove the program

Wait for your controlled jobs to finish, verify cleanup of any real test and stop your dashboard before replacing or removing its files. Preserve evidence and investigate any unverified cleanup first. To remove 0.10.0 or an installation of 0.3.0 to 0.9.2, run `python3 install.py --uninstall` from the extracted `wsl-resource-0.10.0` directory. Delta Resource 0.2.0 needs its own uninstaller. For a custom prefix use the same prefix again, for example `python3 install.py --prefix "$HOME/WSL Tools" --uninstall`. The uninstaller makes the same checks as [before an upgrade](#upgrade-from-030-to-092) and refuses while controlled jobs are running, unless you add `--ignore-running-jobs` (see [Controlled jobs during an upgrade](#controlled-jobs-during-an-upgrade)). Removal preserves records and unrelated files. It also deletes the dashboard's Orca CLI compile cache (`~/.cache/wsl-resource/orca-cli`, or the same path under an absolute `XDG_CACHE_HOME`). It does not change WSL configuration.

**If `--uninstall` was interrupted**, check whether `~/.local/bin/wsl-resource` is still there. If it is, nothing was removed yet: run `--uninstall` again. If it is gone, the program folder is left, whole or in part, and `--uninstall` now stops with `No installation at` and the prefix. Delete two folders by hand: the program folder `~/.local/lib/wsl-resource-VERSION-XXXXXXXX`, named after the version you removed and eight random characters, and the compile cache named above. With a custom prefix, the program folder is under its `lib`. This command lists it:

```sh
ls -d "$HOME/.local/lib/"wsl-resource-*
```

Look for files of your own in it first. If you have installed the monitor again meanwhile, keep the folder that the second line of `~/.local/bin/wsl-resource` names: that one is in use.
