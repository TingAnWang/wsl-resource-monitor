"""Process CLI fixtures: no Orca, service, driver or live process probes."""
import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import wsl_resource
from wsl_resource import alerts, backend, cli, dashboard, records, session_monitor


def observation():
    return {
        "schema": "resource-monitor/process-observation-v1", "scope": "user",
        "coverage": {"partial": False, "truncated": False, "sampled": 3, "total_seen": 3},
        "processes": [
            {"pid": 10, "ppid": 1, "comm": "worker", "agent_label": "Local worker",
             "recognition": {"status": "matched"},
             "metrics": {"cpu_percent_one_core": 50.0, "rss_bytes": 1024**2, "threads_count": 2,
                         "read_bytes_per_second": 0, "write_bytes_per_second": 1024}},
            {"pid": 20, "ppid": 1, "comm": "idle", "agent_label": None,
             "recognition": {"status": "none"},
             "metrics": {"cpu_percent_one_core": 0, "rss_bytes": 2 * 1024**2}},
            {"pid": 30, "ppid": 1, "comm": "starting", "agent_label": None,
             "recognition": {"status": "none"}, "metrics": {"cpu_percent_one_core": None}},
        ],
    }


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, amount):
        self.now += amount


class ProcessCLI(unittest.TestCase):
    def setUp(self):
        self.rules = object()
        self.data = observation()
        self.probe = SimpleNamespace(load_rules=mock.Mock(return_value=self.rules),
                                     probe_processes=mock.Mock(return_value=self.data),
                                     Census=mock.Mock())
        self.census = self.probe.Census.return_value
        self.census.observe.return_value = self.data
        self.enterContext(mock.patch.object(wsl_resource, "process_monitor", self.probe, create=True))
        self.enterContext(mock.patch.object(cli, "time", Clock()))
        self.state = self.enterContext(mock.patch.object(
            records, "default_state_dir", side_effect=AssertionError("no state dependency")))
        self.enterContext(mock.patch.object(session_monitor, "probe_sessions",
                                           side_effect=AssertionError("no Orca dependency")))
        self.enterContext(mock.patch.object(backend, "_output",
                                           side_effect=AssertionError("no manager dependency")))

    def command(self, *arguments, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(arguments))
            except SystemExit as exception:
                code = exception.code
        self.assertEqual(code, expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_status_works_without_state_or_orca_and_preserves_unknown_json(self):
        out, err = self.command("processes", "status", "--json")
        self.assertEqual(json.loads(out), self.data)
        self.assertEqual(err, "")
        self.probe.load_rules.assert_called_once_with(None)
        self.probe.probe_processes.assert_called_once_with(None, rules=self.rules, scope="user")
        self.probe.Census.assert_not_called()  # one-shot status stays a fresh reference probe
        self.state.assert_not_called()

    def test_monitor_keeps_one_census_and_loads_rules_once(self):
        out, _ = self.command("processes", "monitor", "--json", "--interval", "1", "--duration", "2",
                              "--scope", "all-readable", "--agent-rules", "/fixture/agents.toml")
        self.assertEqual(len(out.splitlines()), 2)
        self.probe.load_rules.assert_called_once_with("/fixture/agents.toml")
        self.probe.Census.assert_called_once_with(rules=self.rules, scope="all-readable")
        self.assertEqual(self.census.observe.call_count, 2)
        self.census.close.assert_called_once_with()
        self.probe.probe_processes.assert_not_called()

    def test_monitor_releases_census_when_interrupted(self):
        self.census.observe.side_effect = [self.data, KeyboardInterrupt]
        out, _ = self.command("processes", "monitor", "--json", "--interval", "1", expected=130)
        self.assertEqual(len(out.splitlines()), 1)
        self.census.close.assert_called_once_with()

    def test_sorting_known_zero_before_unknown_and_limit_do_not_change_json(self):
        out, _ = self.command("processes", "status", "--limit", "2")
        self.assertLess(out.index("worker"), out.index("idle"))
        self.assertNotIn("starting", out)
        self.assertIn("Showing 2 of 3", out)
        out, _ = self.command("processes", "status", "--sort", "memory", "--limit", "1")
        self.assertIn("idle", out)
        self.assertNotIn("Local worker", out)
        out, _ = self.command("processes", "status", "--json", "--limit", "1", "--agents-only")
        self.assertEqual(json.loads(out), self.data)

    def test_candidate_filter_does_not_present_agent_control_or_terminal_escapes(self):
        self.data["processes"][0]["comm"] = "bad\x1b[2J"
        out, _ = self.command("processes", "status", "--agents-only")
        self.assertNotIn("\x1b", out)
        self.assertNotIn("idle", out)
        self.assertIn("Local worker", out)
        self.assertIn("observe only", out)
        self.assertIn("rule matches", out)

    def test_small_positive_rates_are_distinct_from_exact_zero(self):
        metrics = self.data["processes"][0]["metrics"]
        metrics.update(cpu_percent_one_core=1 / 120, read_bytes_per_second=4096 / 120,
                       write_bytes_per_second=0)
        out, _ = self.command("processes", "status", "--agents-only")
        self.assertRegex(out, r"<0\.1\s+1\.0\s+2\.0\s+<0\.1\s+0\.0")
        out, _ = self.command("processes", "status", "--json")
        self.assertEqual(json.loads(out)["processes"][0]["metrics"], metrics)

    def test_invalid_explicit_rules_fail_before_sampling(self):
        self.probe.load_rules.side_effect = ValueError("Invalid agent rule configuration")
        out, err = self.command("processes", "status", "--agent-rules", "/fixture/bad.toml", expected=125)
        self.assertEqual(out, "")
        self.assertIn("wsl-resource: Invalid agent rule configuration", err)
        self.probe.probe_processes.assert_not_called()
        self.probe.Census.assert_not_called()

    def test_invalid_options_do_not_probe(self):
        for option in (("--limit", "0"), ("--limit", "513"), ("--scope", "all"),
                       ("--sort", "name"), ("--interval", "nan")):
            with self.subTest(option=option):
                self.command("processes", "monitor", *option, expected=2)
        self.probe.probe_processes.assert_not_called()
        self.probe.Census.assert_not_called()

    def test_dashboard_receives_discovery_options_and_new_command_name(self):
        self.state.side_effect = None
        self.state.return_value = Path("/fixture/private-state")
        with mock.patch.object(dashboard, "serve") as serve:
            self.command("dashboard", "--discovery", "process", "--process-scope", "all-readable",
                         "--agent-rules", "/fixture/agents.toml", "--port", "0")
        serve.assert_called_once_with(self.state.return_value, port=0, interval=2.0, session_interval=6.0,
                                      orca_cli=None, discovery="process", process_scope="all-readable",
                                      agent_rules="/fixture/agents.toml", metadata_interval=30.0,
                                      session_sources=None, session_labels=(), claude_config_dir=None,
                                      codex_home=None, idle_interval=40.0, alert_rules=alerts.DEFAULTS)
        self.assertEqual(cli.parser().prog, "wsl-resource")
