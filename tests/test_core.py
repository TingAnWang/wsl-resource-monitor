"""Core tests. Live WSL probes are opt-in and use short, small transient jobs."""

import contextlib
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from wsl_resource import backend, cli, config, records, runner

try:
    from .test_capabilities import agent_directory_guard
    from .test_scenarios import switch
except ImportError:
    from test_capabilities import agent_directory_guard
    from test_scenarios import switch

ROOT = Path(__file__).resolve().parents[1]
TOOL = str(ROOT / "bin/wsl-resource")
JOB_ID = "0123456789abcdef" * 2
SMALL = [
    "--cpu-percent", "50", "--memory-mib", "128", "--tasks", "16",
    "--group-cpu-percent", "100", "--group-memory-mib", "256", "--group-tasks", "32",
]


def parse(*options):
    return cli.parser().parse_args(["run", "--name", "test", *options, "--", "true"])


class CoreTests(unittest.TestCase):
    def test_profiles_and_aggregate(self):
        for name, values in (("agent", (200, 2048, 256, 7200)), ("review", (100, 1024, 128, 3600)),
                             ("compute", (400, 4096, 256, 3600))):
            limits = config.requested_limits(parse("--profile", name))
            self.assertEqual((limits["cpu_percent"], limits["memory_max_bytes"] // config.MIB,
                              limits["tasks_max"], limits["wall_seconds"]), values)
            self.assertEqual(limits["aggregate"], {
                "cpu_percent": 600, "memory_max_bytes": 8 * 1024**3,
                "memory_swap_max_bytes": 0, "tasks_max": 1024})
            self.assertEqual(limits["memory_swap_max_bytes"], 0)
            self.assertEqual(limits["nice"], 10)
            with mock.patch.dict(os.environ, CUDA_VISIBLE_DEVICES="1", OMP_NUM_THREADS="12"):
                env = config.environment(JOB_ID, limits)
                self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "")
                self.assertEqual(env["OMP_NUM_THREADS"], "1")

    def test_a_job_gets_its_id_under_both_names(self):
        outer = dict(WSL_RESOURCE_JOB_ID="f" * 32, DELTA_RESOURCE_JOB_ID="e" * 32)  # started inside another job
        for inherited in ({}, outer):
            with mock.patch.dict(os.environ, inherited):
                env = config.environment(JOB_ID, config.requested_limits(parse()))
            self.assertEqual((env["WSL_RESOURCE_JOB_ID"], env["DELTA_RESOURCE_JOB_ID"]), (JOB_ID, JOB_ID))

    def test_every_switch_works_under_both_names(self):
        code = """import os, runpy, sys
sys.path[:0] = sys.argv[1:]
import test_core, test_gate, test_hotpath_equivalence as hotpath, test_process_monitor, test_scenarios
smoke = os.path.join(sys.argv[2], "examples/session-smoke")  # not in a release archive
if os.path.exists(smoke):
    main = runpy.run_path(smoke)["main"]
    def reached(*args):
        raise SystemExit("allowed")
    main.__globals__["require"] = reached  # the first step after the switch
    sys.argv[1:] = []
    try:
        main()
    except SystemExit as exit:
        assert (exit.code == "allowed") == (os.environ["EXPECT_SMOKE"] == "1"), exit.code
print(*(not getattr(c, "__unittest_skip__", False) for c in
        (test_core.LiveTests, test_process_monitor.LiveCensusTests, test_scenarios.Live)),
      test_scenarios.LIVE, test_gate.INPUTS, hotpath.INPUTS, hotpath.REPORT)"""
        names = dict(LIVE_TESTS="1", SCENARIO_TESTS="1", SESSION_TESTS="1", GATE_INPUTS="7", DIFF_INPUTS="8",
                     DIFF_REPORT="9")
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("WSL_RESOURCE_", "DELTA_RESOURCE_"))}
        on, off = "True True True True 7 8 9", "False False False False 600 20000 None"
        for prefixes, value, expected in ((("WSL",), None, on), (("DELTA",), None, on), ((), None, off),
                                          (("DELTA", "WSL"), "0", "False False False False 0 0 0")):
            with self.subTest(prefixes=prefixes):
                env = clean | {"EXPECT_SMOKE": "1" if expected == on else "0"}
                for prefix in prefixes:  # the new name, set to another value, wins
                    env |= {f"{prefix}_RESOURCE_{k}": value if value and prefix == "WSL" else v
                            for k, v in names.items()}
                result = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT / "tests"), str(ROOT)],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout.strip()), (0, expected), result.stderr)

    def test_overrides_and_exact_service_argv(self):
        args = parse(*SMALL, "--swap-mib", "16", "--group-swap-mib", "24",
                     "--threads", "3", "--nice", "11", "--gpu", "inherit", "--wall-seconds", "8")
        limits = config.requested_limits(args)
        self.assertEqual(limits["aggregate"]["memory_swap_max_bytes"], 24 * config.MIB)
        with mock.patch.dict(os.environ, CUDA_VISIBLE_DEVICES="2"):
            env = config.environment(JOB_ID, limits)
            self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "2")
            self.assertEqual(env["MKL_NUM_THREADS"], "3")
        cmd = backend.service_command(JOB_ID, limits, True, "test-socket")
        for opt in ("--pty", "--wait", "--property=MemorySwapMax=16777216", "--property=Nice=11",
                    "--property=RuntimeMaxSec=8s", "--property=KillMode=control-group"):
            self.assertIn(opt, cmd)
        self.assertNotIn("--pipe", cmd)
        self.assertNotIn("true", cmd)

    def test_nonfinite_limits_and_ambiguous_commands(self):
        cases = [["run", "--name", "x", "--cpu-percent", "0", "--", "true"],
                 ["run", "--name", "x", "--wall-seconds", "infinity", "--", "true"],
                 ["run", "--name", "x", "--group-swap-mib", "-1", "--", "true"],
                 ["run", "--name", "x", "--tasks", "0", "--", "true"],
                 ["run", "--name", "x", "true"], ["monitor", "--duration", "nan"],
                 ["monitor", "--interval", "inf"]]
        for case in cases:
            with self.subTest(case=case), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main(case)

    def test_refuse_windows_and_disguised_mz(self):
        for exe in ("cmd.EXE", r"C:\Windows\foo", "/mnt/c/tool.bat", "x.cmd"):
            with self.assertRaisesRegex(ValueError, "Windows"):
                config.executable(exe)
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory, "tool")
            for header in (b"MZ", b"#!/usr/bin/env powershell.exe\n"):
                file.write_bytes(header)
                file.chmod(0o700)
                with self.assertRaisesRegex(ValueError, "Windows"):
                    config.executable(str(file))

    def test_controller_and_kernel_mismatch_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(backend, "CGROUP", Path(directory)):
            path = Path(directory) / backend.USER_GROUP.lstrip("/")
            path.mkdir(parents=True)
            (path / "cgroup.controllers").write_text("cpu memory")
            with mock.patch.object(backend, "show", return_value={"ControlGroup": backend.USER_GROUP}):
                with self.assertRaisesRegex(backend.ControlError, "pids"):
                    backend.check_manager()
            expected = config.requested_limits(parse(*SMALL))
            files = {"cpu.max": "50000 100000", "memory.max": "134217728",
                     "memory.swap.max": "0", "pids.max": "16"}
            for filename, value in files.items():
                (path / filename).write_text(value)
            self.assertEqual(backend.read_limits(backend.USER_GROUP, expected)["cgroup_files"], files)
            for filename, value in files.items():
                (path / filename).write_text("max")
                with self.assertRaises(backend.ControlError):
                    backend.read_limits(backend.USER_GROUP, expected)
                (path / filename).write_text(value)
            (path / "memory.swap.max").unlink()
            with self.assertRaises(FileNotFoundError):
                backend.read_limits(backend.USER_GROUP, expected)

    def test_never_stop_unowned_or_completed(self):
        base = {"job_id": JOB_ID, "host": {"boot_id": "boot"}, "unit": backend.unit_name(JOB_ID),
                "invocation_id": JOB_ID, "cgroup_inode": 88,
                "cgroup_path": backend.SLICE_PATH + "/" + backend.unit_name(JOB_ID)}
        with mock.patch.object(backend, "boot_id", return_value="boot"), \
                mock.patch.object(backend, "_output") as control:
            for change in ({"job_id": "*"}, {"host": {"boot_id": "other"}}, {"unit": "unsafe.service"},
                           {"receipt": {"outcome": "failed"}}, {"cgroup_path": "/other"}):
                with self.assertRaises(backend.ControlError):
                    backend.stop_owned({**base, **change})
            control.assert_not_called()

    def test_result_semantics(self):
        self.assertEqual(runner.classify({"service_result": "oom-kill", "exit_code": "killed",
                                          "exit_status": "KILL"}), ("oom", 137, None))
        self.assertEqual(runner.classify({"service_result": "timeout"}), ("timeout", 124, None))
        for result, expected in (("exit-code", ("failed", 137, 137)), ("success", ("succeeded", 0, 0))):
            self.assertEqual(runner.classify({"service_result": result, "exit_code": "exited",
                                              "exit_status": str(expected[2])}), expected)
        self.assertEqual(runner.classify({}), ("unknown", 125, None))

    def test_monitor_json_and_aggregate_unknowns(self):
        sample = {"tasks_current": 0, "local_limits": {"cpu_percent": 100, "tasks_max": 32}}
        line = cli.aggregate_line(sample)
        self.assertIn("CPU ?/100.0%", line)
        self.assertIn("RAM ?/? MiB", line)
        self.assertIn("tasks 0/32", line)
        out = io.StringIO()
        frame = {"host": {}, "jobs": [], "aggregate": sample}
        with mock.patch.object(cli, "snapshot", return_value=frame), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["monitor", "--interval", "1", "--duration", "0.2", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), frame)

    def test_doctor_reports_manager_unavailable(self):
        host = {"systemd_pid1": True, "cgroup_v2": True}
        # Doctor also looks for the Orca CLI and the agents' session directories: fixtures here.
        agents = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with agent_directory_guard(), mock.patch.object(cli.monitor, "probe_host", return_value=host), \
                mock.patch.dict(os.environ, ORCA_CLI_COMMAND=str(agents / "orca"), CLAUDE_CONFIG_DIR=str(agents / "claude"),
                                CODEX_HOME=str(agents / "codex")), \
                mock.patch.object(backend, "show", side_effect=backend.ManagerError("unreachable")):
            result = cli.doctor()
        self.assertFalse(result["preflight_ok"])
        self.assertIn("unreachable", result["errors"])

    def test_stale_evidence_is_never_sampled_or_stopped(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(cli.monitor, "probe_host", return_value={}), \
                mock.patch.object(cli.monitor, "sample_job") as sampler:
            state = Path(directory)
            record = records.RunRecord.create(state, {"job_id": JOB_ID, "host": {"boot_id": "old"}})
            record.event("unit_started", {"unit": backend.unit_name(JOB_ID), "cgroup_path": "/untrusted"})
            record.event("sample", {"available": True})
            snapshot = cli.snapshot(state, {})
            self.assertEqual(snapshot["jobs"][0]["status"], "stale")
            self.assertNotIn("sample", snapshot["jobs"][0])
            sampler.assert_not_called()


@unittest.skipUnless(switch("LIVE_TESTS") == "1", "opt in to bounded systemd probes")
class LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.env = {**os.environ, "WSL_RESOURCE_STATE_DIR": self.tmp.name, "DELTA_RESOURCE_STATE_DIR": self.tmp.name,
                    "TEST_ENV_PRIVATE": "test-private-value", "OMP_NUM_THREADS": "7"}

    def command(self, name, *argv, wall=10, batch=True):
        return [TOOL, "run", "--name", name, *SMALL, "--wall-seconds", str(wall),
                *(["--batch"] if batch else []), "--", *argv]

    def call(self, *cmd, text=""):
        return subprocess.run(cmd, env=self.env, capture_output=True, input=text,
                              timeout=17, text=True, check=False)

    def rows(self):
        return {row["name"]: row for row in records.list_runs(self.state)}

    def spawn(self, name, code):
        proc = subprocess.Popen(self.command(name, sys.executable, "-c", code), env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=15)
        self.addCleanup(cleanup)
        return proc

    def ready(self, *names):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            if all((self.state / (name + ".ready")).exists() for name in names):
                return self.rows()
            time.sleep(0.025)
        self.fail("payload failed to signal readiness")

    def test_argv_io_limits_receipt_and_report(self):
        arg = "literal $VALUE %i %n ; ' \" --\nprivate-argument"
        code = """import json, os, pathlib, sys
p = pathlib.Path('/sys/fs/cgroup' + open('/proc/self/cgroup').read().strip().split('::')[1])
def limits(d):
    return [(d / key).read_text().strip() for key in ('cpu.max','memory.max','memory.swap.max','pids.max')]
print(json.dumps([sys.argv[1:], sys.stdin.read(), os.getenv('OMP_NUM_THREADS'),
                  os.getenv('CUDA_VISIBLE_DEVICES'), os.getenv('TEST_ENV_PRIVATE'),
                  os.getcwd(), os.getpriority(os.PRIO_PROCESS, 0), limits(p), limits(p.parent),
                  [os.getenv('WSL_RESOURCE_JOB_ID'), os.getenv('DELTA_RESOURCE_JOB_ID')]]))
sys.exit(17)"""
        result = self.call(*self.command("argv", sys.executable, "-c", code, arg, ""), text="piped\n")
        self.assertEqual(result.returncode, 17, result.stderr)
        *shown, job_ids = json.loads(result.stdout)
        self.assertEqual(shown,
                         [[arg, ""], "piped\n", "1", "", "test-private-value", os.getcwd(), 10,
                          ["50000 100000", "134217728", "0", "16"],
                          ["100000 100000", "268435456", "0", "32"]])
        job = self.rows()["argv"]
        self.assertEqual(job_ids, [job["job_id"]] * 2)
        receipt = job["receipt"]
        self.assertEqual(receipt["systemd_result"], "exit-code")
        self.assertEqual(receipt["payload_exit_code"], 17)
        self.assertGreaterEqual(receipt["peak_usage"]["samples"], 2)
        self.assertEqual(receipt["verified_limits"]["memory_max_bytes"], 128 * config.MIB)
        self.assertEqual(self.call(TOOL, "stop", job["job_id"]).returncode, 125)
        report = self.call(TOOL, "report", job["job_id"])
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn(job["job_id"], report.stdout)
        for path in (self.state / job["job_id"]).iterdir():
            self.assertNotIn(b"private-argument", path.read_bytes())
            self.assertNotIn(b"test-private-value", path.read_bytes())

    def test_pty_foreground(self):
        master, slave = pty.openpty()
        try:
            code = "import os; print('FOREGROUND', all(os.isatty(i) for i in range(3)), os.tcgetpgrp(0)==os.getpgrp())"
            result = subprocess.run(self.command("pty", sys.executable, "-c", code, batch=False),
                                    env=self.env, stdin=slave, stdout=slave, stderr=slave, timeout=14)
            self.assertTrue(select.select([master], [], [], 1)[0])
            output = os.read(master, 8192)
            self.assertEqual(result.returncode, 0, output)
            self.assertIn(b"FOREGROUND True True", output)
            self.assertEqual(self.rows()["pty"]["io_mode"], "pty")
        finally:
            os.close(master)
            os.close(slave)

    def test_fail_closed_after_service_start(self):
        marker = self.state / "must-not-exist"
        real = backend.read_limits

        def refuse(path, limits):
            actual = real(path, limits)
            if path.endswith(".service"):
                raise backend.ControlError("injected CPU read-back failure")
            return actual

        with mock.patch.dict(os.environ, self.env), mock.patch.object(backend, "read_limits", side_effect=refuse), \
                contextlib.redirect_stderr(io.StringIO()):
            result = cli.main(self.command("refused", "/usr/bin/touch", str(marker))[1:])
        self.assertEqual(result, 125)
        self.assertFalse(marker.exists())
        receipt = self.rows()["refused"]["receipt"]
        self.assertEqual(receipt["outcome"], "launch_failed")
        self.assertIsNone(receipt["verified_limits"])
        self.assertIn("injected", receipt["warnings"][0])

    def test_timeout_and_normal_exit_kill_setsid_descendants(self):
        for wall, delay, outcome, exit_code in ((1, 4, "timeout", 124), (6, 0.1, "succeeded", 0)):
            code = f"""import subprocess, pathlib, time
child = subprocess.Popen(['/usr/bin/sleep', '7'], start_new_session=True)
print(pathlib.Path(f'/proc/{{child.pid}}/cgroup').read_text().strip(),flush=True)
time.sleep({delay})"""
            result = self.call(*self.command(outcome, sys.executable, "-c", code, wall=wall))
            self.assertEqual(result.returncode, exit_code, result.stderr)
            row = self.rows()[outcome]
            self.assertEqual(result.stdout.strip(), "0::" + row["cgroup_path"])
            self.assertEqual(row["receipt"]["outcome"], outcome)
            backend.confirm_empty(row)

    def test_two_concurrent_jobs_independent_stop_and_cancel(self):
        def wait(name):
            return f"""import pathlib, signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
pathlib.Path({str(self.state / (name + '.ready'))!r}).touch()
time.sleep(8)"""
        first = self.spawn("one", wait("one"))
        second = self.spawn("two", wait("two"))
        jobs = self.ready("one", "two")
        a, b = jobs["one"], jobs["two"]
        self.assertNotEqual(a["invocation_id"], b["invocation_id"])
        self.assertNotEqual(a["cgroup_path"], b["cgroup_path"])
        self.assertEqual(a["aggregate_invocation_id"], b["aggregate_invocation_id"])
        with mock.patch.object(cli.monitor, "probe_host", return_value={}):
            data = cli.snapshot(self.state, {})
        self.assertEqual([job["status"] for job in data["jobs"]], ["running", "running"])
        self.assertEqual(data["aggregate"]["local_limits"]["tasks_max"], 32)
        with backend.manager_lock():
            for bad in ({"invocation_id": b["invocation_id"]}, {"cgroup_inode": b["cgroup_inode"]},
                        {"aggregate_invocation_id": "f" * 32}):
                with self.assertRaises(backend.ControlError):
                    backend.stop_owned({**a, **bad})
            with self.assertRaisesRegex(backend.ControlError, "refusing to reconfigure"):
                backend.acquire_slice({**a["requested_limits"]["aggregate"], "tasks_max": 30})
        result = self.call(TOOL, "stop", a["job_id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        first.communicate(timeout=6)
        self.assertEqual(first.returncode, 143)
        backend.check_identity(b)
        second.send_signal(signal.SIGTERM)
        second.communicate(timeout=6)
        self.assertEqual(second.returncode, 143)
        final = self.rows()
        self.assertEqual(final["one"]["receipt"]["outcome"], "stopped")
        self.assertEqual(final["one"]["receipt"]["payload_exit_code"], 0)
        self.assertEqual(final["one"]["receipt"]["stop_dispatch"]["status"], "accepted")
        self.assertEqual(final["one"]["receipt"]["stop_dispatch"]["source"], "stop")
        self.assertEqual(final["two"]["receipt"]["outcome"], "cancelled")
        self.assertEqual(final["two"]["receipt"]["stop_dispatch"]["status"], "accepted")
        self.assertEqual(final["two"]["receipt"]["stop_dispatch"]["source"], "launcher")
        for job in final.values():
            backend.confirm_empty(job)
            self.assertFalse(runner._attempt_file(job["job_id"]).exists())
        self.assertNotEqual(backend.show(backend.SLICE)["InvocationID"], a["aggregate_invocation_id"])


if __name__ == "__main__":
    unittest.main()
