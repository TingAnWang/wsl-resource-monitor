# WSL Resource Monitor validation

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

### Check the dashboard without starting a job

1. Follow the [runbook](RUNBOOK.md) through step 4. Confirm `wsl-resource --version` prints `0.5.0`, read the preflight and open the private dashboard link. Use the installed path printed during setup.
2. In **Live**, wait for several samples. [Overall WSL usage](DASHBOARD.md#overall-wsl-usage) should show CPU across all logical CPUs, RAM used (total minus available) and swap used (total minus free). Check the readings against the host cards at the same sample. Missing measurements should appear as gaps or dashes. Zero readings should remain visible.
3. Filter the process list down to no matches. Overall history should remain visible and continue updating. Clear the filter and select a process. Move the **Inspect** slider beside the overall charts. The overall, shared GPU and workload inspectors should agree on sample time where data is available. A missing GPU should leave the CPU, RAM and swap charts usable.
4. Choose **Resume** to return to current readings. Switch to **Simulation**. On a fresh server, inspect the idle **Real limit tests** panel. Change the selection and use illustrative playback without choosing **Run selected** or **Run all**. No test should start. Return to **Live** and confirm the simulated points stay separate. Stop your test dashboard with Ctrl-C when finished.

These checks use the monitoring view and require no controlled jobs, GPU load or changes to system settings.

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
