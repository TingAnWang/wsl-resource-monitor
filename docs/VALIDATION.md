# WSL Resource Monitor validation

## 0.4.0 release status

**Implementation accepted on the test laptop, 2026-12-20.** The 0.4.0 change displays existing host samples alongside the shared GPU and selected workload histories. It adds no collectors or enforcement capabilities.

- The complete offline suite ran 328 tests: **314 passed and 14 optional live tests were skipped**. Its frontend wrapper included 36 passing JavaScript cases, with six new overall-view regressions.
- Independent review checked host calculations, missing/zero/invalid values, capacity changes, sampling gaps, shared inspection, bounded retention, sequence resets and simulation separation. Four additional synthetic checks included real sampler envelopes without running probes.
- Actual desktop (1440 px) and mobile (390 px) browser checks passed. Overall charts matched the host cards, remained visible with no jobs or matching processes, and shared pause, keyboard inspection and resume with GPU/workload views. Mobile charts stacked without horizontal overflow; the browser console had no errors.
- Distribution checks covered both matching-old-uninstaller upgrades from 0.2.0 and 0.3.0, preserved record bytes, relocation, authenticated installed assets and reproducible bundle generation. The old downloads remain unchanged.

These are local results from one Ubuntu 24.04 WSL 2 laptop, not GitHub Actions results. Browser checks used read-only monitoring and an empty private job store. No stress, OOM, task-exhaustion or GPU workload was started for 0.4.0. The results under Historical baseline below apply to 0.3.0 only.

### Check the dashboard without starting a job

1. Follow the [runbook](RUNBOOK.md) through step 4. Confirm `wsl-resource --version` prints `0.4.0`, read the preflight and open the private dashboard link. Use the installed path printed during setup.
2. In **Live**, wait for several samples. [Overall WSL usage](DASHBOARD.md#overall-wsl-usage) should show CPU across all logical CPUs, RAM used (total minus available) and swap used (total minus free). Check the readings against the host cards at the same sample. Missing measurements should appear as gaps or dashes. Zero readings should remain visible.
3. Filter the process list down to no matches. Overall history should remain visible and continue updating. Clear the filter and select a process. Move the **Inspect** slider beside the overall charts. The overall, shared GPU and workload inspectors should agree on sample time where data is available. A missing GPU should leave the CPU, RAM and swap charts usable.
4. Choose **Resume** to return to current readings. Switch to **Simulation** and back to **Live**. Simulated points should stay separate from live history. When finished, press Ctrl-C in the terminal running your test dashboard.

These checks use the monitoring view and require no controlled jobs, GPU load or changes to system settings.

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

The [runbook](RUNBOOK.md) provides a single sleeping-job smoke check for a recipient after preflight. Browser simulations illustrate behavior without load. The more invasive OOM/task/timeout cases are not required for ordinary setup. Raw local records and laptop identifiers are not included in this public-facing summary.
