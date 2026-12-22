"""Offline doctor checks. All system, driver, manager and Orca inputs are fixtures."""

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from delta_resource import backend, capabilities, cli, dashboard, monitor, records, session_monitor

# This machine's agent directories, under the account's home whatever HOME says.
AGENT_DIRECTORIES = tuple(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, name) for name in (".claude", ".codex", ".orca"))


@contextmanager
def agent_directory_guard(*, proc_scans=False):
    """Refuse any open, stat, lstat, access, readlink, listdir or scandir of this machine's agent
    directories or anything below them (doctor and the session commands look there by default;
    tests use fixtures), and fail the test at the end of the block even when the code under test
    caught the refusal. With proc_scans, a listing of the real /proc is refused too: a census meant
    to run over a fixture. Paths are compared as text after resolving dir_fd and descriptor
    arguments, so the guard itself never looks inside those directories."""
    readlink, originals, refused = os.readlink, {}, []

    def location(path, dir_fd=None):
        try:
            if isinstance(path, int):
                return readlink(f"/proc/self/fd/{path}")
            path = os.fsdecode(os.fspath(path))
            if not os.path.isabs(path):
                base = readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else os.getcwd()
                path = os.path.join(base, path)
            return os.path.normpath(path)
        except (OSError, TypeError):
            return None

    def wrap(name):
        original = originals[name] = getattr(os, name)

        def guarded(path=".", *args, **kwargs):
            target = location(path, kwargs.get("dir_fd"))
            for item in AGENT_DIRECTORIES:
                if target is not None and (target == item or target.startswith(item + "/")):
                    refused.append(f"this machine's {os.path.basename(item)} directory")
                    raise AssertionError("a test reached " + refused[-1])
            if proc_scans and name in ("listdir", "scandir") and target == "/proc":
                refused.append("a listing of this machine's /proc")
                raise AssertionError("a test reached " + refused[-1])
            return original(path, *args, **kwargs)

        return guarded

    with ExitStack() as stack:
        for name in ("open", "stat", "lstat", "access", "readlink", "listdir", "scandir"):
            stack.enter_context(mock.patch.object(os, name, wrap(name)))
        yield
    if refused:
        raise AssertionError("a test reached " + ", ".join(sorted(set(refused))))


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(agent_directory_guard())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "new state"
        self.runtime = self.root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.launcher = self.root / "proc/self/cgroup"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("0::/fixture\n")
        self.group = self.root / "cgroup" / backend.USER_GROUP.lstrip("/")
        self.group.mkdir(parents=True)
        self.controllers = self.group / "cgroup.controllers"
        self.controllers.write_text("cpu memory pids\n")
        self.swap = self.group / "memory.swap.max"
        self.swap.write_text("max\n")
        self.install = self.root / "space in prefix"
        self.install.mkdir()
        (self.install / "_gate.py").touch()
        # Agent directories are fixtures too: doctor never looks at this machine's.
        self.claude, self.codex = self.root / "agents/claude", self.root / "agents/codex"
        self.enterContext(mock.patch.dict(os.environ, WSL_RESOURCE_STATE_DIR="", DELTA_RESOURCE_STATE_DIR=str(self.state),
                                          ORCA_CLI_COMMAND=str(self.root / "missing-orca"),
                                          CLAUDE_CONFIG_DIR=str(self.claude), CODEX_HOME=str(self.codex)))
        self.enterContext(mock.patch.multiple(
            backend, CGROUP=self.root / "cgroup", RUNTIME=self.runtime,
            __file__=str(self.install / "backend.py"),
            SYSTEMCTL=self.executable("systemctl"), BUSCTL=self.executable("busctl"),
            RUN=self.executable("systemd-run")))
        self.enterContext(mock.patch.object(monitor, "_PROC", self.root / "proc"))
        self.enterContext(mock.patch.object(sys, "executable", self.executable("python")))
        self.host = {
            "kernel": "linux-fixture-WSL2", "wsl": True, "boot_id": "fixture",
            "systemd_pid1": True, "cgroup_v2": True, "cpu_percent_all_cores": 0,
            "memory_total_bytes": 1024, "memory_available_bytes": 0,
            "gpu": {"devices": None, "reasons": {"devices": "nvidia-smi unavailable"}},
        }
        self.manager = {"ControlGroup": backend.USER_GROUP, "Version": "255.4-1"}
        self.real_show, self.real_probe = backend.show, monitor.probe_host
        self.probe = self.enterContext(mock.patch.object(monitor, "probe_host", return_value=self.host))
        self.show = self.enterContext(mock.patch.object(backend, "show", return_value=self.manager))
        self.which = self.enterContext(mock.patch.object(capabilities.shutil, "which", return_value=None))
        for module, name in ((subprocess, "Popen"), (session_monitor, "_query"),
                             (records, "list_runs"), (backend, "manager_lock"),
                             (backend, "acquire_slice"), (dashboard, "serve")):
            self.enterContext(mock.patch.object(module, name, side_effect=AssertionError(name)))

    def executable(self, name):
        path = self.root / name
        path.touch(mode=0o700)
        return str(path)

    def command(self, code, *, human=False):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = cli.main(["doctor"] if human else ["doctor", "--json"])
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(result, code, output.getvalue())
        if human:
            return output.getvalue()
        data = json.loads(output.getvalue())
        self.assertIs(data["preflight_ok"], code == 0)
        self.assertEqual(bool(data["errors"]), bool(code))
        jobs = data["capabilities"]["controlled_jobs"]
        self.assertEqual(jobs["status"], "blocked" if code else "ready")
        self.assertEqual(bool(jobs["next_steps"]), bool(code))
        return data

    def test_read_only_first_use_preserves_fields_and_exit_with_both_options_missing(self):
        data = self.command(0)
        self.assertEqual(data["host"], self.host)
        self.assertEqual(data["user_manager"], self.manager)
        self.assertEqual(data["user_controllers"], ["cpu", "memory", "pids"])
        self.assertEqual(data["launcher_cgroup"], "0::/fixture")
        self.assertTrue(data["limitations"])
        self.assertTrue(data["platform"]["python_supported"])
        self.assertTrue(data["platform"]["linux"])
        self.assertTrue(data["platform"]["wsl"])
        self.assertEqual(data["state_directory"], "missing")
        features = data["capabilities"]
        self.assertEqual(features["dashboard"]["status"], "ready")
        for key in ("orca", "nvidia"):
            self.assertEqual(features[key]["status"], "unavailable")  # Orca: shown as "not installed"
            self.assertTrue(features[key]["next_steps"])
        self.show.assert_called_once_with()
        self.probe.assert_called_once_with(gpu_probe=capabilities._gpu)
        self.assertFalse(self.state.exists())
        self.assertEqual(list(self.runtime.iterdir()), [])
        text = self.command(0, human=True)
        self.assertIn("Control preflight passed", text)
        self.assertIn("Orca (optional)", text)
        self.assertIn("NVIDIA (optional)", text)

    def test_host_sampler_without_nvidia_and_missing_boot_identity(self):
        self.probe.side_effect = self.real_probe
        (backend.CGROUP / "cgroup.controllers").write_text("cpu memory pids")
        proc = monitor._PROC
        for name, content in {
            "1/comm": "systemd\n",
            "sys/kernel/random/boot_id": "00000000-0000-0000-0000-000000000001",
            "stat": "cpu 1 0 0 0 0 0 0 0",
            "loadavg": "0 0 0 1/10 1",
            "meminfo": "MemTotal: 1024 kB\nMemAvailable: 512 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB",
        }.items():
            (proc / name).parent.mkdir(parents=True, exist_ok=True)
            (proc / name).write_text(content)

        def no_driver(command, *, path):
            self.assertEqual(command, "nvidia-smi")
            self.assertEqual(path, "/usr/lib/wsl/lib:/usr/bin:/usr/local/bin")
            (proc / "stat").write_text("cpu 2 0 0 1 0 0 0 0")

        self.which.side_effect = no_driver
        with mock.patch.object(monitor, "_CGROUP_ROOT", backend.CGROUP), mock.patch.object(monitor.time, "sleep"):
            data = self.command(0)
            self.assertEqual(data["host"]["cpu_percent_all_cores"], 50)
            self.assertEqual(data["host"]["gpu"]["reasons"]["devices"], "nvidia-smi unavailable")
            self.assertEqual(data["capabilities"]["dashboard"]["status"], "ready")
            self.assertEqual(data["capabilities"]["nvidia"]["status"], "unavailable")
            (proc / "sys/kernel/random/boot_id").unlink()
            self.assertIn("boot identity unavailable", self.command(1, human=True))

    def test_boot_prerequisites_do_not_gate_basic_dashboard(self):
        for key in ("systemd_pid1", "cgroup_v2"):
            with self.subTest(key=key), mock.patch.dict(self.host, {key: False}):
                data = self.command(1)
                self.assertEqual(data["capabilities"]["dashboard"]["status"], "ready")
                self.assertIn("systemd PID 1 and cgroup v2 are required", data["errors"])

    def test_manager_absent_unreachable_or_wrong_layout(self):
        for failure in (backend.ManagerError("unreachable"), FileNotFoundError(), ValueError()):
            with self.subTest(error=failure):
                self.show.side_effect = failure
                data = self.command(1)
                self.assertFalse(data["capabilities"]["controlled_jobs"]["manager_reachable"])
                self.assertIsNone(data["user_controllers"])
        self.show.side_effect = None
        self.show.return_value = {}
        self.assertIn("empty systemd user manager response", self.command(1)["errors"])
        self.show.return_value = {**self.manager, "ControlGroup": "/wrong"}
        with mock.patch.object(backend, "cgroup_path") as path:
            jobs = self.command(1)["capabilities"]["controlled_jobs"]
            self.assertTrue(jobs["manager_reachable"])
            self.assertFalse(jobs["manager_layout"])
            self.assertIsNone(jobs["memory_swap_max"])
            path.assert_not_called()

    def test_manager_query_is_bounded_and_read_only(self):
        self.show.side_effect = self.real_show
        timeout = subprocess.TimeoutExpired(["systemctl"], 4)
        with mock.patch.object(subprocess, "run", side_effect=timeout) as command:
            self.assertIn("timed out", self.command(1, human=True))
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], (
            backend.SYSTEMCTL, "--user", "--no-pager", "show", "--all", "--property=Version,ControlGroup"))
        self.assertEqual(command.call_args.kwargs["timeout"], 4)

    def test_old_missing_or_unparseable_manager_version(self):
        for version in ("254.9", "", "unknown", "9" * 5000):
            with self.subTest(version=version[:10]), mock.patch.dict(self.manager, Version=version):
                self.assertIn("systemd 255", self.command(1, human=True))
        del self.manager["Version"]
        self.assertIn("systemd 255", self.command(1, human=True))

    def test_required_commands_must_be_executable_files(self):
        Path(backend.SYSTEMCTL).chmod(0o600)
        Path(backend.BUSCTL).unlink()
        Path(backend.RUN).unlink()
        Path(backend.RUN).mkdir()
        data = self.command(1)
        self.assertEqual(data["capabilities"]["controlled_jobs"]["executables"],
                         {path: False for path in (backend.SYSTEMCTL, backend.BUSCTL, backend.RUN)})

    def test_missing_delegation_swap_or_cgroup_directory(self):
        for missing in backend.REQUIRED:
            with self.subTest(controller=missing):
                self.controllers.write_text(" ".join(backend.REQUIRED - {missing}))
                self.assertIn("missing user cgroup v2 controllers: " + missing, self.command(1)["errors"])
        self.controllers.write_text("cpu memory pids")
        self.swap.unlink()
        self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["memory_swap_max"])
        self.controllers.unlink()
        self.group.rmdir()
        self.assertIsNone(self.command(1)["user_controllers"])

    def test_runtime_directory_must_be_private_owned_and_real(self):
        with mock.patch.object(os, "getuid", return_value=self.runtime.stat().st_uid + 1):
            self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["runtime_private"])
        self.runtime.chmod(0o755)
        self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["runtime_private"])
        self.runtime.rmdir()
        self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["runtime_private"])
        self.runtime.symlink_to(self.root)
        self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["runtime_private"])

    def test_spaces_supported_and_gate_restrictions_match_the_launcher(self):
        with mock.patch.object(sys, "executable", self.executable("my python")):
            self.assertTrue(self.command(0)["capabilities"]["controlled_jobs"]["helper_supported"])
        for character in '\n\r"%$\\':
            file = self.executable("python" + character)
            with self.subTest(character=character), mock.patch.object(sys, "executable", file):
                self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["helper_supported"])
                with self.assertRaisesRegex(backend.ControlError, "unsupported character"):
                    backend.service_command("0" * 32, {}, False, "socket")
        self.install.rename(self.root / "path%")
        with mock.patch.object(backend, "__file__", str(self.root / "path%/backend.py")):
            self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["helper_supported"])
        self.assertFalse(self.command(1)["capabilities"]["controlled_jobs"]["helper_supported"])

    def test_private_state_checked_without_writes_or_reading_history(self):
        self.state.mkdir(mode=0o700)
        self.assertEqual(self.command(0)["state_directory"], "private")
        self.assertEqual(list(self.state.iterdir()), [])
        self.state.chmod(0o750)
        data = self.command(1)
        self.assertEqual(data["state_directory"], "inaccessible")
        self.assertEqual(data["capabilities"]["dashboard"]["status"], "unavailable")
        self.assertEqual(data["capabilities"]["dashboard"]["host_monitoring"], "ready")
        self.state.rmdir()
        self.state.symlink_to(self.root)
        self.assertEqual(self.command(1)["state_directory"], "inaccessible")
        with mock.patch.object(records, "default_state_dir", side_effect=RuntimeError("bad expansion")):
            self.assertIn("WSL_RESOURCE_STATE_DIR", self.command(1, human=True))

    def test_read_only_history_can_still_be_monitored(self):
        self.state.mkdir(mode=0o700)
        access = os.access

        def read_only(path, mode, **kwargs):
            if path == "." and "dir_fd" in kwargs and mode & os.W_OK:
                return False
            return access(path, mode, **kwargs)

        with mock.patch.object(os, "access", side_effect=read_only):
            data = self.command(1)
        self.assertEqual(data["state_directory"], "read_only")
        self.assertEqual(data["capabilities"]["dashboard"]["status"], "ready")

    def test_orca_resolution_checks_eligibility_only_without_disclosing_command(self):
        private = self.executable("private cli")
        for candidate, expected in ((private, "cli_found"), ("orca", "unavailable"),
                                    ("/usr/bin/orca", "unavailable")):
            with self.subTest(candidate=candidate), mock.patch.dict(os.environ, ORCA_CLI_COMMAND=candidate):
                data = self.command(0)
                self.assertEqual(data["capabilities"]["orca"]["status"], expected)
                if "/" in candidate:
                    self.assertNotIn(candidate, json.dumps(data))
        Path(private).chmod(0o600)
        with mock.patch.dict(os.environ, ORCA_CLI_COMMAND=private):
            self.assertEqual(self.command(0)["capabilities"]["orca"]["status"], "unavailable")
        with mock.patch.object(session_monitor, "_executable", side_effect=RuntimeError("private preview")):
            self.assertNotIn("private preview", self.command(0, human=True))

    def test_session_discovery_is_reported_and_never_changes_the_exit_code(self):
        # Without /proc/self/ns/pid the census cannot place agents: unavailable, still exit 0.
        sessions = self.command(0)["capabilities"]["sessions"]
        self.assertEqual((sessions["status"], sessions["orca"], sessions["census"]["status"]),
                         ("unavailable", "not_installed", "unavailable"))
        self.assertEqual(sessions["default_sources"], ["orca", "claude", "process-tree"])
        self.assertIn("/proc/self/ns/pid", sessions["next_steps"][0])
        # A working census, no agent directory and no Orca: ready, two neutral absences.
        proc = monitor._PROC
        for name in ("self/stat", "sys/kernel/random/boot_id"):
            (proc / name).parent.mkdir(parents=True, exist_ok=True)
            (proc / name).write_text("fixture\n")
        (proc / "self/ns").mkdir()
        (proc / "self/ns/pid").symlink_to("pid:[4026531836]")
        (proc / "self/fd").mkdir()
        with mock.patch("delta_resource.agent_evidence.machine_id", return_value="0" * 32):
            data = self.command(0)
            text = self.command(0, human=True)
        sessions = data["capabilities"]["sessions"]
        self.assertEqual(sessions["status"], "ready")
        self.assertEqual({key: sessions["claude"][key] for key in ("enabled_by_default", "origin", "state", "found")},
                         {"enabled_by_default": True, "origin": "environment", "state": "missing", "found": False})
        self.assertEqual((sessions["codex"]["enabled_by_default"], sessions["codex"]["state"]), (False, "missing"))
        self.assertIn("Orca (optional) not installed", text)
        self.assertIn("Sessions ready   default sources orca, claude, process-tree   Orca not installed   "
                      "Claude sessions not found (from its variable)   "
                      "Codex sessions not found (from its variable), source off by default   process census ready",
                      text)
        self.assertNotIn("Warning", text)
        # Found and safe; then unsafe: partial with a next step, the exit code unchanged.
        (self.claude / "sessions").mkdir(parents=True, mode=0o700)
        self.claude.chmod(0o700)
        with mock.patch("delta_resource.agent_evidence.machine_id", return_value="0" * 32):
            claude = self.command(0)["capabilities"]["sessions"]["claude"]
            self.assertEqual((claude["state"], claude["found"], claude["safe"], claude["readable"]),
                             ("ok", True, True, True))
            (self.claude / "sessions").chmod(0o777)
            sessions = self.command(0)["capabilities"]["sessions"]
            text = self.command(0, human=True)
        self.assertEqual((sessions["status"], sessions["claude"]["state"]), ("partial", "unsafe"))
        self.assertIn("Claude sessions found, unsafe", text)
        self.assertIn("Claude session records are not used", text)
        self.assertNotIn(str(self.root), json.dumps(sessions) + text)
        # Nothing inside an agent directory is listed or read.
        (self.claude / "sessions" / "123.json").write_text("{}")
        with mock.patch.object(os, "scandir", side_effect=AssertionError("listed")), \
                mock.patch.object(os, "listdir", side_effect=AssertionError("listed")):
            self.command(0)

    def test_codex_line_says_what_was_checked(self):
        # Doctor only runs stat on <codex home>/sessions and opens this process's own descriptor
        # table (the adapter reads the link targets of a Codex process's descriptors). It never
        # searches the Codex directory, so the line must not say it did.
        proc = monitor._PROC
        (proc / "self/ns").mkdir(parents=True)
        (proc / "self/ns/pid").symlink_to("pid:[4026531836]")
        (self.codex / "sessions").mkdir(parents=True, mode=0o700)
        self.codex.chmod(0o700)
        lines = []
        for readable in (False, True):
            if readable:
                (proc / "self/fd").mkdir()
            codex = self.command(0)["capabilities"]["sessions"]["codex"]
            self.assertEqual((codex["found"], codex["safe"], codex["readable"]), (True, True, readable))
            line, = [line for line in self.command(0, human=True).splitlines() if line.startswith("Sessions")]
            lines.append(line.partition("Codex sessions ")[2])
        self.assertEqual(lines, [
            "found, safe, own descriptor table not readable (from its variable), source off by default   "
            "process census unavailable",
            "found, safe, own descriptor table readable (from its variable), source off by default   "
            "process census unavailable"])
        self.assertNotIn("searchable", " ".join(lines))

    def test_census_needs_the_pid_namespace_and_claude_needs_machine_and_namespace(self):
        # Found by mutation testing (review): neither rule was checked on its own.
        proc = monitor._PROC
        for name in ("self/stat", "sys/kernel/random/boot_id"):
            (proc / name).parent.mkdir(parents=True, exist_ok=True)
            (proc / name).write_text("fixture\n")
        (proc / "self/fd").mkdir()
        (self.claude / "sessions").mkdir(parents=True, mode=0o700)
        self.claude.chmod(0o700)
        with mock.patch("delta_resource.agent_evidence.machine_id", return_value="0" * 32):
            data = self.command(0)
        sessions = data["capabilities"]["sessions"]
        # Process discovery is ready, but without /proc/self/ns/pid the census cannot place agents.
        self.assertEqual((data["capabilities"]["processes"]["status"], sessions["census"]["status"],
                          sessions["status"]), ("ready", "unavailable", "unavailable"))
        (proc / "self/ns").mkdir()
        (proc / "self/ns/pid").symlink_to("pid:[4026531836]")
        with mock.patch("delta_resource.agent_evidence.machine_id", return_value=None):
            sessions = self.command(0)["capabilities"]["sessions"]
        self.assertEqual((sessions["census"]["status"], sessions["claude"]["state"], sessions["status"]),
                         ("ready", "ok", "partial"))
        self.assertIn("/etc/machine-id", sessions["next_steps"][0])

    def test_directory_that_could_not_be_checked_is_not_called_found(self):
        # When an adapter cannot even resolve its directory (HOME without a password entry, a
        # relative variable with a removed working directory), nothing was found or checked.
        from delta_resource import agent_evidence
        with mock.patch.object(agent_evidence.ClaudeRecords, "describe", side_effect=OSError), \
                mock.patch.object(agent_evidence.CodexDescriptors, "describe", side_effect=RuntimeError):
            sessions = self.command(0)["capabilities"]["sessions"]
            text = self.command(0, human=True)
        self.assertEqual([(sessions[name]["state"], sessions[name]["found"]) for name in ("claude", "codex")],
                         [("unreadable", None), ("unreadable", None)])
        line, = [line for line in text.splitlines() if line.startswith("Sessions")]
        self.assertIn("Claude sessions could not be checked   Codex sessions could not be checked, "
                      "source off by default", line)

    def test_device_data_distinguishes_missing_partial_and_zero(self):
        self.which.return_value = "/usr/lib/wsl/lib/nvidia-smi"
        gpu = self.host["gpu"] = {"devices": None, "reasons": {"devices": "nvidia-smi timed out"}}
        nvidia = self.command(0)["capabilities"]["nvidia"]
        self.assertEqual(nvidia["executable"], self.which.return_value)
        self.assertEqual(nvidia["status"], "unavailable")
        gpu["devices"] = [{"name": "Adapter", "utilization_percent": None}]
        self.assertEqual(self.command(0)["capabilities"]["nvidia"]["status"], "unavailable")
        gpu["devices"][0]["utilization_percent"] = 0
        self.assertEqual(self.command(0)["capabilities"]["nvidia"]["status"], "partial")
        gpu["devices"][0].update(memory_total_bytes=1024, memory_used_bytes=0, power_draw_watts=0,
                                 memory_utilization_percent=0, power_limit_watts=50, temperature_celsius=33)
        self.assertEqual(self.command(0)["capabilities"]["nvidia"]["status"], "ready")

    def test_only_doctor_gives_the_device_query_the_dashboard_budget(self):
        self.which.return_value = "/usr/lib/wsl/lib/nvidia-smi"
        self.probe.side_effect = self.real_probe
        waits = []

        def driver(command, **_):
            def communicate(timeout):
                waits.append((command[1], timeout))
                return (b"" if "compute-apps" in command[1] else
                        b"0, GPU-00000000-0000-0000-0000-000000000001, Adapter, 1024, 0, 0, 0, 33, 4.5, 50\n"), None
            return mock.Mock(returncode=0, communicate=communicate)

        with mock.patch.object(subprocess, "Popen", side_effect=driver):
            data = capabilities.doctor()
            self.assertEqual(data["host"]["gpu"]["devices"][0]["name"], "Adapter")
            self.assertEqual(data["capabilities"]["nvidia"]["status"], "ready")
            self.assertIn("Adapter   0%   VRAM 0/1024 MiB", capabilities.render_doctor(data))
            (query, device), (_, processes) = waits
            self.assertEqual(query, monitor._HOST_DEVICE_QUERY)
            self.assertTrue(4 < device <= 5, device)
            self.assertLessEqual(processes, 1)
            # status, monitor and the samples of a job launched with run: at most one second a query.
            waits.clear()
            monitor.probe_host()
            monitor._gpu(job=True)
        self.assertEqual(len(waits), 3)
        self.assertLessEqual(max(timeout for _, timeout in waits), 1)

    def test_gpu_timeout_says_how_long_doctor_waited(self):
        self.which.return_value = "/usr/lib/wsl/lib/nvidia-smi"
        self.probe.side_effect = self.real_probe
        child = mock.Mock(returncode=None)
        child.communicate.side_effect = subprocess.TimeoutExpired("nvidia-smi", 5)
        with mock.patch.object(subprocess, "Popen", return_value=child):
            data = capabilities.doctor()
        self.assertIsNone(monitor._GPU_PENDING)
        child.kill.assert_called_once_with()
        self.assertEqual(data["host"]["gpu"]["reasons"]["devices"], "nvidia-smi timed out")
        self.assertEqual(data["capabilities"]["nvidia"]["status"], "unavailable")
        text = capabilities.render_doctor(data)
        self.assertIn("GPU (shared)   unknown (nvidia-smi timed out after 5 seconds)", text)
        # The GPU never decides the exit code.
        self.host["gpu"] = data["host"]["gpu"]
        self.probe.side_effect = None
        self.assertIn("timed out after 5 seconds", self.command(0, human=True))

    def test_host_and_asset_issues_are_separate_from_control(self):
        self.host.update(wsl=False, cpu_percent_all_cores=None)
        data = self.command(0)
        self.assertEqual(data["capabilities"]["dashboard"]["status"], "partial")
        self.assertIn("wsl.exe --list --verbose", self.command(0, human=True))
        with mock.patch.dict(dashboard._STATIC, {"/missing": ("missing.html", "text/html")}):
            self.assertEqual(self.command(0)["capabilities"]["dashboard"]["status"], "unavailable")
        self.launcher.unlink()
        self.assertIsNone(self.command(1)["launcher_cgroup"])
        self.probe.side_effect = PermissionError()
        self.assertIn("Control preflight failed", self.command(1, human=True))
        self.assertEqual(self.command(1)["capabilities"]["dashboard"]["host_monitoring"], "unavailable")

    def test_unsupported_python_or_platform(self):
        for field, value in (("version_info", (3, 11, 0)), ("platform", "darwin")):
            with self.subTest(field=field), mock.patch.object(sys, field, value):
                self.assertEqual(self.command(1)["capabilities"]["dashboard"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
