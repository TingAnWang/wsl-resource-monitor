"""Exercise filtered history with observations from synthetic process trees."""

import json
import sys
from unittest.mock import patch

from delta_resource import session_monitor

if __package__:
    from .test_session_cli import SessionFixture
    from .test_session_monitor import Fixture, PRIVATE
else:
    from test_session_cli import SessionFixture
    from test_session_monitor import Fixture, PRIVATE


class SessionReview(SessionFixture):
    def test_nested_trees_and_reused_pid_survive_record_and_replay(self):
        fake = Fixture()
        self.addCleanup(fake.doCleanups)
        fake.setUp()
        fake.add_session("nested")
        fake.add_session("peer")
        fake.terminals.reverse()  # Terminal order cannot establish agent identity.
        probe = session_monitor.probe_sessions
        frames = []

        def sample(previous=None, *, orca_cli=None):
            i = len(frames)
            fake.node(50, user=60 + i * 10)
            fake.node(20, "nested", ppid=50, user=60 + i * 20)
            fake.node(90, "peer", start=30 if i < 2 else 31, user=60 + i * 30)
            fake.clock.return_value += 2 * 10**9
            frame = probe(previous, proc_root=fake.proc, orca_cli=sys.executable)
            frames.append(frame)
            return frame

        with patch.object(session_monitor, "probe_sessions", side_effect=sample):
            out, err = self.command("sessions", "monitor", "--interval", "2", "--duration", "8",
                                    "--record", "--json", "--session-sources", "orca")
        self.assertEqual(len(frames), 4)
        for frame in frames:
            rows = frame["sessions"]
            self.assertEqual([r["root"]["pid"] for r in rows], [50, 20, 90])
            self.assertEqual([r["metrics"]["process_count"] for r in rows], [2, 1, 1])
            self.assertEqual([r["metrics"]["threads_count"] for r in rows], [6, 3, 3])
            self.assertTrue(all(r["metrics"]["gpu_memory_bytes"] is None for r in rows))
        self.assertEqual([s["sessions"][2]["metrics"]["cpu_delta_seconds"] for s in frames],
                         [None, 0.3, None, 0.3])
        for key, cpu, seconds, overlap, instances, gaps in (
            ("orca:main", 0.9, 6, True, 1, 0),
            ("orca:nested", 0.6, 6, True, 1, 0),
            ("orca:peer", 0.6, 4, False, 2, 1),
        ):
            report, _ = self.command("sessions", "report", key, "--json")
            summary = json.loads(report)
            group, = summary["observed_sessions"]
            self.assertEqual(group["session_key"], key)
            self.assertAlmostEqual(group["cpu_seconds"], cpu)
            self.assertEqual(group["covered_interval_seconds"], seconds)
            self.assertEqual(group["coverage"]["overlap"], overlap)
            self.assertEqual(group["coverage"]["instances"], instances)
            self.assertEqual(group["coverage"]["gaps"], gaps)
            self.assertEqual(summary["declared_sessions"], [])
            self.assertNotIn("cpu_seconds", summary)
            self.assertNotIn(PRIVATE, report)
        self.assertNotIn(PRIVATE, out + err)
        log, = self.state.rglob("*.jsonl")
        self.assertNotIn(PRIVATE, log.read_text())
