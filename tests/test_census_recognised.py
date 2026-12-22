"""Census.recognised() on a fake procfs: a constant-time answer from the latest selection, so that
the local session tiers build no census view while no agent process runs."""

import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from delta_resource import process_monitor as monitor

BOOT = "00000000-1111-2222-3333-444444444444"


class CensusRecognised(unittest.TestCase):
    """Census.recognised() on a fake procfs: a constant-time answer from the latest selection."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name) / "proc"
        boot = self.proc / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text(BOOT)
        (self.proc / "self/ns").mkdir(parents=True)
        (self.proc / "self/ns/pid").symlink_to("pid:[7]")
        self.enterContext(mock.patch.object(monitor.os, "cpu_count", return_value=4))
        self.enterContext(mock.patch.object(monitor.os, "sysconf", side_effect={
            "SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.__getitem__))
        self.clock = self.enterContext(mock.patch.object(monitor.time, "monotonic_ns", return_value=10**9))
        self.enterContext(mock.patch.object(monitor.time, "clock_gettime_ns", return_value=50 * 10**9))
        self.census = monitor.Census(proc_root=self.proc)
        self.addCleanup(self.census.close)

    def node(self, pid, comm):
        directory = self.proc / str(pid)
        (directory / "ns").mkdir(parents=True, exist_ok=True)
        (directory / "ns/pid").symlink_to("pid:[7]")
        (directory / "exe").symlink_to(f"/x/{comm}")
        fields = ["0"] * 22
        fields[:2] = ["S", "1"]
        fields[17], fields[19], fields[21] = "3", "50", "4"
        (directory / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
        (directory / "status").write_text("Uid:" + f"\t{os.getuid()}" * 4 + "\n")
        (directory / "io").write_text("read_bytes: 1\nwrite_bytes: 2\n")

    def observe(self):
        self.clock.return_value += 2 * 10**9
        self.census.observe()
        return self.census.recognised()

    def test_recognised(self):
        self.assertIsNone(self.census.recognised())
        self.node(100, "bash")
        self.assertIs(self.observe(), False)
        self.node(101, "claude")
        self.assertIs(self.observe(), True)
        self.census.reset()
        self.assertIsNone(self.census.recognised())
        self.assertIs(self.observe(), True)
        # A failed observation (no boot ID): unknown, not "no agent".
        boot = self.proc / "sys/kernel/random/boot_id"
        boot.rename(boot.with_name("gone"))
        self.assertIsNone(self.observe())
        self.assertEqual(self.census.outline(), dataclasses.replace(self.census.view(), entries=()))
        self.assertIsNone(self.census.outline().boot_id)
        boot.with_name("gone").rename(boot)
        self.assertIs(self.observe(), True)
        self.census.close()
        with self.assertRaises(ValueError):
            self.census.recognised()

    def test_recognised_over_the_row_cap(self):
        # More processes than the row cap, the only agent at the highest PID: the selection must
        # still put it first, or recognised() would read False and no local row would be built.
        for pid in range(100, 106):
            self.node(pid, "bash")
        self.node(200, "claude")
        with mock.patch.object(monitor, "_MAX_ROWS", 3):
            self.assertIs(self.observe(), True)
            (self.proc / "200").rename(self.proc / "gone")
            self.assertIs(self.observe(), False)


    def test_outline_is_the_view_without_entries(self):
        self.assertIsNone(self.census.outline())
        self.node(100, "bash")
        self.node(101, "bash")
        for gap in (False, True):
            if gap:
                (self.proc / "101/stat").write_text("unreadable")  # an incomplete census
            self.observe()
            with mock.patch.object(monitor, "_terminal", side_effect=AssertionError("entries built")):
                outline = self.census.outline()  # before any view: builds no entry
            full = self.census.view()
            self.assertEqual(outline, dataclasses.replace(full, entries=()))
            self.assertEqual(self.census.outline(), outline)  # after the view, the same
            self.assertEqual(len(full.entries), 2 - gap)
            self.assertEqual(full.complete, not gap)
        self.census.reset()
        self.assertIsNone(self.census.outline())
        self.census.close()
        with self.assertRaises(ValueError):
            self.census.outline()


class SelectOrder(unittest.TestCase):
    """recognised() reads the first selected row: _select must return rows in (rank, PID) order,
    so that a matched process comes first whenever one was sampled, in every branch."""

    @staticmethod
    def entry(pid, rank, rng):
        item = monitor._Entry()
        item.pid, item.rank = pid, rank
        item.cpu_rate = rng.choice((None, rng.random() * 100))
        item.rss = rng.choice((None, rng.randrange(1, 10**9)))
        item.read_rate = rng.choice((None, rng.random() * 10**6))
        item.write_rate = rng.choice((None, rng.random() * 10**6))
        return item

    def test_order_in_every_branch(self):
        import random
        rng = random.Random(20261222)
        for case in range(2000):
            count = rng.randrange(0, 40)
            cap = rng.randrange(1, 30)
            weights = rng.choice(((1, 1, 30), (5, 5, 1), (0, 0, 1), (1, 0, 0)))
            pids = rng.sample(range(1, 10**6), count)
            samples = [self.entry(pid, rng.choices((0, 1, 2), weights)[0], rng) for pid in pids]
            chosen = monitor._select(samples, cap)
            with self.subTest(case=case, count=count, cap=cap):
                self.assertEqual(chosen, sorted(chosen, key=lambda e: (e.rank, e.pid)))
                self.assertEqual(bool(chosen) and chosen[0].rank == 0, any(e.rank == 0 for e in samples))
                self.assertEqual(len(chosen), min(count, cap))


if __name__ == "__main__":
    unittest.main()
