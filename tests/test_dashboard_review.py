"""Independent dashboard checks with disposable in-memory evidence only."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from delta_resource import backend, dashboard, session_records

if __package__:
    from .test_dashboard import completed
else:
    from test_dashboard import completed


class CompletedHistoryReview(unittest.TestCase):
    def test_lone_claim_must_identify_this_generated_job_and_a_real_invocation(self):
        for fault in (None, "other_job", "bad_invocation"):
            with self.subTest(fault=fault):
                item = completed()
                unit = backend.unit_name("e" * 32 if fault == "other_job" else item["job_id"])
                for claim in (item, item["unit_started"], item["receipt"]):
                    claim.update(unit=unit, cgroup_path=backend.SLICE_PATH + "/" + unit)
                    if fault == "bad_invocation":
                        claim["invocation_id"] = "not-an-invocation"
                raw = {"host": {}, "jobs": [item], "aggregate": None}
                _, _, (job,), _ = dashboard._controlled(raw, set())
                if fault is None:
                    self.assertEqual(job["outcome"], "timeout")
                    self.assertEqual(job["limits_source"], "verified_receipt")
                    self.assertEqual(job["metrics"]["cpu_usage_seconds"], 1.25)
                else:
                    self.assertIsNone(job["outcome"])
                    self.assertEqual(job["limits_source"], "unknown")
                    self.assertTrue(all(value is None for value in job["metrics"].values()))
                    self.assertTrue(all(value is None for value in job["limits"].values()))
                    self.assertTrue(job["coverage"])

    def test_dashboard_honors_history_conflicts_before_display_cap(self):
        first = completed()
        first["receipt"].update(started_at="2026-12-20T08:00:01Z",
                                finished_at="2026-12-20T08:00:05Z")
        for reason in ("conflicting_invocation", "conflicting_cgroup_scope"):
            other = deepcopy(first)
            other["job_id"] = other["receipt"]["job_id"] = "e" * 32
            if reason == "conflicting_invocation":
                other["outcome"] = other["status"] = other["receipt"]["outcome"] = "succeeded"
            else:
                for source in (other, other["unit_started"], other["receipt"]):
                    source["invocation_id"] = "f" * 32
            evidence = {job["job_id"]: job for job in (first, other)}
            history = [session_records._job(job) for job in evidence.values()]
            session_records._deduplicate(history, evidence)
            self.assertEqual([job["excluded_reason"] for job in history], [reason, reason])
            # Keep the correctly named claim on screen with its conflicting
            # sibling hidden, so job-name validation alone cannot pass this test.
            for limit, claims in ((2, [first, other]), (1, [first, other]), (1, [other, first])):
                with self.subTest(conflict=reason, limit=limit, newest=claims[-1]["job_id"]), \
                        patch.object(dashboard, "MAX_JOBS", limit):
                    raw = {"host": {}, "aggregate": None, "jobs": claims}
                    before = deepcopy(raw)
                    _, _, rows, baselines = dashboard._controlled(raw, set())
                    self.assertEqual(raw, before)
                    self.assertFalse(baselines)
                    self.assertEqual(len(rows), limit)
                    self.assertEqual(rows[0]["id"], claims[-1]["job_id"])
                    for job in rows:
                        self.assertFalse(job["record_consistent"])
                        self.assertEqual(job["status"], "inconsistent")
                        self.assertIsNone(job["outcome"])
                        self.assertEqual(job["limits_source"], "unknown")
                        self.assertTrue(all(value is None for value in job["metrics"].values()))
                        self.assertTrue(all(value is None for value in job["limits"].values()))
                        self.assertTrue(job["coverage"])
