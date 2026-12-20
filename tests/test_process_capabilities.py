"""Read-only procfs prerequisite checks, independent of Orca and systemd."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from delta_resource import capabilities, monitor, process_monitor, session_monitor


class ProcessCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.proc = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proc"
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        (self.proc / "self/stat").touch()
        (self.proc / "sys/kernel/random/boot_id").touch()
        self.enterContext(mock.patch.object(monitor, "_PROC", self.proc))
        self.enterContext(mock.patch.object(process_monitor, "probe_processes", side_effect=AssertionError("census")))
        self.enterContext(mock.patch.object(session_monitor, "probe_sessions", side_effect=AssertionError("Orca")))

    def check(self, **overrides):
        return capabilities._processes({"linux": True, "python_supported": True, **overrides})

    def test_available_without_any_census_or_orca(self):
        result = self.check()
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["requires_orca"])
        self.assertEqual(result["default_scope"], "user")

    def test_missing_identity_prerequisite_does_not_claim_ready(self):
        (self.proc / "sys/kernel/random/boot_id").unlink()
        result = self.check()
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["boot_id_readable"])
        self.assertTrue(result["self_stat_readable"])
        self.assertTrue(result["next_steps"])

    def test_permissions_and_unsupported_platform_are_independent(self):
        for overrides in ({"linux": False}, {"python_supported": False}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.check(**overrides)["status"], "unavailable")
        with mock.patch.object(capabilities.os, "access", return_value=False):
            result = self.check()
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["proc_accessible"])


if __name__ == "__main__":
    unittest.main()
