"""Include the offline browser-logic checks in unittest discovery when Node is present."""

from pathlib import Path
import shutil
import subprocess
import unittest


class DashboardFrontendTest(unittest.TestCase):
    def test_offline_interactions(self):
        node = shutil.which("node")
        if not node or int(subprocess.check_output(
                [node, "-p", "process.versions.node.split('.')[0]"], timeout=5)) < 18:
            self.skipTest("Optional JavaScript checks require Node.js 18+")
        run = subprocess.run(
            [node, "--test", str(Path(__file__).with_suffix(".js"))],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
