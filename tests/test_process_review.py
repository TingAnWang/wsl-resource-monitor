"""Independent process-probe to dashboard tests using only synthetic procfs."""

from functools import partial
import os
from unittest.mock import patch

from delta_resource import cli, dashboard, process_monitor

if __package__:
    from . import test_process_monitor as proc_fixture
    from .test_dashboard import controlled
else:
    import test_process_monitor as proc_fixture
    from test_dashboard import controlled


class SourceReview(proc_fixture.Fixture):
    def setUp(self):
        super().setUp()
        self.jobs = self.enterContext(patch.object(cli, "snapshot", return_value=controlled()))
        self.wall = self.enterContext(patch.object(dashboard.time, "monotonic", return_value=10))
        # Redirect only the root. The real census returns a structured failure
        # rather than raising for an unavailable boot ID or proc filesystem.
        with patch.object(process_monitor, "Census", partial(process_monitor.Census, proc_root=self.proc)):
            # Local session sources stay on fixtures: no agent directory of this machine.
            self.sampler = dashboard.Sampler(self.base, 2, discovery="process",
                                             claude_config_dir=self.base / "claude")
        self.addCleanup(self.sampler.close)

    def frame(self):
        self.clock.return_value += 2 * 10**9
        self.sampler.sample()
        return self.sampler.read()

    def test_missing_boot_with_healthy_host_breaks_only_process_source(self):
        self.node()
        self.frame()
        self.boot.unlink()
        failed = self.frame()
        self.boot.write_text(proc_fixture.BOOT)
        recovered = self.frame()
        self.assertEqual(failed["sequence"], 2)
        self.assertTrue(failed["jobs"])
        self.assertEqual(failed["sampling"]["status"], "partial")
        self.assertEqual(failed["processes"], [])
        self.assertIsNone(recovered["processes"][0]["metrics"]["cpu_percent_one_core"])
        self.assertEqual(self.frame()["processes"][0]["metrics"]["cpu_percent_one_core"], 0)
        self.assertEqual(failed["process_discovery"]["status"], "unavailable")

    def test_missing_proc_and_failed_host_preserve_last_sample_age(self):
        self.node()
        good = self.frame()
        self.jobs.side_effect = OSError("no host sample")
        self.proc.rename(self.base / "hidden")
        self.wall.return_value = 13
        failed = self.frame()
        self.assertEqual((failed["sampling"]["status"], failed["sequence"],
                          failed["sampling"]["age_seconds"]), ("error", good["sequence"], 3))
        self.assertEqual(failed["timestamp_utc"], good["timestamp_utc"])
        self.assertEqual(failed["processes"], good["processes"])
        self.assertIsNone(self.sampler._process_observed)

    def test_boot_change_and_failed_enumeration_do_not_refresh_sample(self):
        self.node()
        good = self.frame()
        self.jobs.side_effect = OSError("no host sample")
        for failure in (patch.object(process_monitor, "_boot", side_effect=[proc_fixture.BOOT, "changed"]),
                        patch.object(process_monitor, "_pids", side_effect=OSError("no census"))):
            with failure:
                failed = self.frame()
            self.assertEqual(failed["sampling"]["status"], "error")
            self.assertEqual(failed["sequence"], good["sequence"])
            self.assertEqual(failed["processes"], good["processes"])
            self.assertIsNone(self.sampler._process_observed)

    def test_real_empty_and_partial_censuses_are_still_observations(self):
        self.jobs.side_effect = OSError("no host sample")
        empty = self.frame()
        self.assertEqual(empty["process_discovery"]["status"], "ok")
        self.assertEqual(empty["processes"], [])
        self.node(pid=10)
        (self.node(pid=11) / "status").chmod(0)  # a read that should have worked
        incomplete = self.frame()
        self.assertEqual(incomplete["sequence"], empty["sequence"] + 1)
        self.assertEqual([row["pid"] for row in incomplete["processes"]], [10])
        self.assertEqual(incomplete["process_discovery"]["status"], "partial")
        # A process that exited during the scan (its files are gone) is an expected gap (rule 13).
        (self.proc / "11" / "status").unlink()
        exited = self.frame()
        self.assertEqual(exited["sequence"], incomplete["sequence"] + 1)
        self.assertEqual(exited["process_discovery"]["status"], "ok")
        self.assertEqual(exited["process_discovery"]["notes"], ["Some processes exited during the scan."])
        self.assertTrue(exited["process_discovery"]["expected_gaps"]["exited_during_scan"])


class CredentialReview(proc_fixture.Fixture):
    def test_uid_change_during_identity_checks_prevents_argument_read(self):
        rules = self.rules(proc_fixture.ARGV_RULE)
        for scope in ("user", "all-readable"):
            with self.subTest(scope=scope):
                directory = self.node(exe="node")
                cmdline = (directory / "cmdline").stat()
                identity, read = process_monitor._identity, os.read
                reads = []

                def credentials_changed(*args):
                    checked = identity(*args)
                    (directory / "status").write_text("Uid:" + f"\t{os.getuid() + 1}" * 4 + "\n")
                    return checked

                def observe_read(fd, count):
                    data = read(fd, count)
                    if data and os.path.samestat(os.fstat(fd), cmdline):
                        reads.append(len(data))
                    return data

                with (patch.object(process_monitor, "_identity", credentials_changed),
                      patch.object(os, "read", observe_read)):
                    snap = self.snap(scope=scope, rules=rules)
                self.assertEqual(snap["processes"], [])
                self.assertFalse(reads, "read argument bytes after the credential transition")
