# WSL Resource Monitor 0.3.0 validation

Completed on **2026-12-20**, on one Ubuntu 24.04 WSL 2 laptop with Python 3.12 and systemd 255. Independent review accepted the release and subsequent low-limit pass. These are recorded local results, not a GitHub Actions run or a guarantee for another machine.

## Release checks

- The complete suite ran 327 tests: **313 passed and 14 optional live tests were skipped**. Its frontend wrapper included 30 passing JavaScript cases.
- Independent review closed six process-discovery findings. Packaging checks covered relocation, installation, old-uninstaller migration, preserved records and reproducible archives.
- Authenticated desktop/mobile dashboard checks covered live process observations, filtering and history. GPU checks used read-only device telemetry and synthetic cases.

## Small-limit live pass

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

## Limits of this evidence

Last counters can precede exit; sampling can miss peaks. Full temporary event-log bytes were not retained for independent replay. The shared memory and task budgets were checked by readback, without exhausting those aggregate budgets. No GPU stress, hard GPU quota, host-wide pressure handling or Windows enforcement was tested. Another physical WSL machine remains unverified.

The frozen installation archive remains:

```text
wsl-resource-0.3.0.tar.gz
SHA-256 dd4adf67704bfafcac97266b8c45483cf9a802647f8d15c886212b7a3859187e
```

The [runbook](RUNBOOK.md) provides a single sleeping-job smoke check for a recipient after preflight. Browser simulations illustrate behavior without load. The more invasive OOM/task/timeout cases are not required for ordinary setup. Raw local records and laptop identifiers are not included in this public-facing summary.
