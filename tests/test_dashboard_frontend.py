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

    def test_page_recognizes_unconfirmed_agents_by_the_server_reason_code(self):
        # Rows carry reason codes from the server's fixed set; the page branches
        # on the code and keeps the sentence only for frames without codes.
        from delta_resource import dashboard
        app = (Path(dashboard.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("metadata_stale", dashboard._REASONS)
        self.assertIn('row.reasons.includes("metadata_stale")', app)
        self.assertIn('const confirming = "%s";' % dashboard._REASONS["metadata_stale"], app)

    def test_page_explains_every_reason_code_and_marks_the_server_failures(self):
        # The page has a sentence for every row reason code the server can send, and warns
        # (amber) for exactly the codes that are failures of the monitor (contract rule 13).
        import json
        import re
        from delta_resource import dashboard, session_sources
        root = Path(__file__).resolve().parent.parent
        app = (root / "delta_resource" / "static" / "app.js").read_text(encoding="utf-8")
        tests = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
        self.assertEqual(set(json.loads(re.search(r"const serverReasons = (\[.*?\]);", tests, re.S)[1])),
                         set(dashboard._REASONS))
        table = re.search(r"const reasonText = \{(.*?)\n  \};", app, re.S)[1]
        for code in dashboard._REASONS:
            self.assertRegex(table, r"\n    %s:" % code)
        failures = (session_sources.FAILURES | dashboard._ORCA_FAILURES) & set(dashboard._REASONS)
        for source in (app, tests):
            listed = re.search(r"(?:failureReasons|failureCodes) = new Set\((\[.*?\])\);", source, re.S)[1]
            self.assertEqual(set(json.loads(listed)), failures)

    def test_documented_request_rate_matches_the_page(self):
        import re
        root = Path(__file__).resolve().parent.parent
        app = (root / "delta_resource" / "static" / "app.js").read_text(encoding="utf-8")
        docs = (root / "docs" / "DASHBOARD.md").read_text(encoding="utf-8")
        rate = re.search(r"burst: \d+, rate: ([0-9.]+),", app)[1]
        self.assertIn("at most %s requests per sampling interval" % rate, docs)
