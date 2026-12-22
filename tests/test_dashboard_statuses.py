"""The statuses of rule 13 (sessions contract): an expected gap is a neutral count or note, a real
failure stays partial. Process census snapshots and Orca observations are fixtures."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest import mock

from delta_resource import cli, dashboard, process_monitor, session_cache, session_monitor

if __package__:
    from .test_dashboard import PRIVATE, controlled
    from .test_local_sessions import view
    from .test_process_dashboard import process_frame
    from .test_session_cli import fake_metadata, observation, primed, settle
else:
    from test_dashboard import PRIVATE, controlled
    from test_local_sessions import view
    from test_process_dashboard import process_frame
    from test_session_cli import fake_metadata, observation, primed, settle


class FakeCensus:
    """process_monitor.Census as the sampler uses it, with no agent process."""

    def __init__(self):
        self.raw = process_frame()
        self.raw["coverage"]["reasons"] = []  # the census's issue codes

    def observe(self):
        return deepcopy(self.raw)

    def recognised(self):
        return False

    def outline(self):
        # The view without entries, with the census's own completeness (process_monitor._VIEW_GAPS).
        complete = not set(self.raw["coverage"]["reasons"]) & process_monitor._VIEW_GAPS
        return view((), complete=complete)

    def reset(self):
        pass

    def close(self):
        pass


class Statuses(unittest.TestCase):
    """One test per process and Orca row of the statuses table."""

    def setUp(self):
        self.enterContext(mock.patch.object(cli, "snapshot", return_value=controlled()))
        self.orca = self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                                       return_value=observation(1)))
        fake_metadata(self)
        self.enterContext(mock.patch.object(session_monitor, "compile_cache_directory", return_value=None))
        self.enterContext(mock.patch.object(process_monitor, "load_rules", return_value=()))
        self.census = FakeCensus()
        self.enterContext(mock.patch.object(process_monitor, "Census", lambda **kwargs: self.census))
        self.clock = self.enterContext(mock.patch.object(dashboard.time, "monotonic", return_value=10))
        self.enterContext(mock.patch.object(session_cache, "clock", lambda: self.clock.return_value))

    def frame(self, mode="process"):
        sampler = primed(dashboard.Sampler(Path("unused"), 2, discovery=mode), self)
        settle(sampler)
        sampler.sample()
        frame = sampler.read()
        self.assertNotIn(PRIVATE, json.dumps(frame, allow_nan=False))
        return frame

    def process_status(self, coverage=None, rows=None):
        raw = self.census.raw
        raw["coverage"].update(coverage or {})
        if rows is not None:
            raw["processes"][0]["coverage"] = rows
        frame = self.frame()
        return frame["process_discovery"], frame["sampling"]

    def test_row_cap_is_a_count(self):
        discovery, sampling = self.process_status({"total_seen": 900, "sampled": 900, "truncated": True,
                                                   "partial": True, "census_complete": False,
                                                   "reasons": ["row_limit"]})
        self.assertEqual((discovery["status"], discovery["coverage"], sampling["status"]), ("ok", [], "ok"))
        self.assertEqual(discovery["notes"], ["Showing 1 of 900 sampled processes; the totals cover all of them."])
        self.assertEqual(discovery["expected_gaps"]["not_returned"], 899)
        self.assertTrue(discovery["truncated"])

    def test_exited_during_scan_is_a_note(self):
        discovery, sampling = self.process_status({"partial": True, "census_complete": False,
                                                   "reasons": ["process_changed"]})
        self.assertEqual((discovery["status"], sampling["status"], discovery["notes"]),
                         ("ok", "ok", ["Some processes exited during the scan."]))

    def test_withheld_readings_are_a_count(self):
        # The state behind "Partial" on a normal machine: processes the user may not trace.
        discovery, sampling = self.process_status(
            {"partial": True, "reasons": ["partial_samples"]},
            {"partial": True, "reasons": ["exe_unavailable", "namespace_unavailable", "read_bytes_unavailable",
                                          "write_bytes_unavailable"]})
        self.assertEqual((discovery["status"], sampling["status"], sampling["warnings"]), ("ok", "ok", []))
        self.assertEqual(discovery["notes"],
                         ["1 listed process has readings that the kernel does not let this user read."])
        self.assertEqual(discovery["expected_gaps"]["readings_withheld"], 1)
        self.assertEqual(self.census.raw["processes"][0]["coverage"]["partial"], True)

    def test_first_sight_rates_are_a_count(self):
        self.census.raw["processes"][0]["metrics"]["cpu_percent_one_core"] = None
        discovery, sampling = self.process_status({}, {"partial": False, "reasons": ["baseline"]})
        self.assertEqual((discovery["status"], sampling["status"], discovery["expected_gaps"]["rate_pending"]),
                         ("ok", "ok", 1))
        self.assertEqual(discovery["notes"], ["1 listed process was seen for the first time and has no CPU rate yet."])

    def test_notes_are_grammatical_for_every_count(self):
        # Decision 3 of the contract's section 12: one included.
        first = deepcopy(self.census.raw["processes"][0])
        first["metrics"]["cpu_percent_one_core"] = None
        first["coverage"] = {"partial": True, "reasons": ["baseline", "exe_unavailable"]}
        for count, withheld, pending in (
                (2, "2 listed processes have readings that the kernel does not let this user read.",
                 "2 listed processes were seen for the first time and have no CPU rate yet."),
                (1, "1 listed process has readings that the kernel does not let this user read.",
                 "1 listed process was seen for the first time and has no CPU rate yet.")):
            with self.subTest(count=count):
                self.census = FakeCensus()
                self.census.raw["processes"] = [dict(deepcopy(first), pid=100 + i, process_key=f"{i:064x}")
                                                for i in range(count)]
                discovery, _ = self.process_status({"partial": True, "reasons": ["partial_samples"]})
                self.assertEqual(discovery["notes"], [withheld, pending])

    def test_real_failures_stay_partial(self):
        for coverage, rows, sentence in (
                ({"census_complete": False, "partial": True, "truncated": True, "reasons": ["pid_limit"]}, None,
                 "Process discovery reached its bounded sampling limit."),
                ({"census_complete": False, "partial": True, "reasons": ["process_unreadable"]}, None,
                 "A complete process census was unavailable."),
                ({"partial": True, "reasons": ["partial_samples"]}, {"partial": True, "reasons": ["rss_unavailable"]},
                 None),
                ({"partial": True, "reasons": ["partial_samples"]}, {"partial": True, "reasons": ["cpu_ticks_reset"]},
                 None)):
            with self.subTest(coverage=coverage, rows=rows):
                self.census = FakeCensus()
                discovery, sampling = self.process_status(coverage, rows)
                self.assertEqual((discovery["status"], sampling["status"]), ("partial", "partial"))
                self.assertIn("Generic process observations are incomplete.", sampling["warnings"])
                if sentence:
                    self.assertIn(sentence, discovery["coverage"])

    def test_snapshot_without_issue_codes_keeps_the_old_rule(self):
        self.census.raw["coverage"].pop("reasons")
        discovery, sampling = self.process_status({"partial": True})
        self.assertEqual((discovery["status"], discovery["expected_gaps"]), ("partial", None))

    def test_neutral_orca_reasons_alone_are_not_partial(self):
        raw = observation(0)  # cpu_baseline, gpu_unattributed
        raw["sessions"][0]["coverage"].update(partial=True)
        raw["sessions"][0]["coverage"]["reasons"].append("nested_overlap")
        raw["coverage"]["partial"] = True
        self.orca.return_value = raw
        frame = self.frame("orca")
        self.assertEqual((frame["session_sampling"]["status"], frame["sampling"]["status"]), ("ok", "ok"))
        raw["sessions"][0]["coverage"]["reasons"].append("missing_counters")
        frame = self.frame("orca")
        self.assertEqual(frame["session_sampling"]["warnings"], ["Session observations are incomplete."])

    def test_orca_census_sentence_only_when_a_row_needs_the_census(self):
        raw = observation(1)
        raw["coverage"]["census_complete"] = False
        self.orca.return_value = raw
        frame = self.frame("orca")
        self.assertIn("A complete local process census was unavailable.", frame["session_sampling"]["warnings"])
        raw["sessions"][0].update(mapping_status="unavailable", root=None, members=[])
        raw["sessions"][0]["coverage"]["reasons"] = ["metadata_stale"]
        frame = self.frame("orca")
        self.assertEqual((frame["session_sampling"]["status"], frame["session_sampling"]["warnings"]), ("ok", []))


if __name__ == "__main__":
    unittest.main()
