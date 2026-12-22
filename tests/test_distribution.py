"""Offline release checks. No system packages, user install or service launches."""

from contextlib import ExitStack
import errno
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import tomllib
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import install
from delta_resource import records


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.9.2"
NAME = f"wsl-resource-{VERSION}"
PYTHON = (sys.executable, "-I", "-S", "-B")
RUNNING_JOBS = install.running_jobs
# systemctl --user list-units lines: two live job units, two that use no files.
UNITS = [f"delta-resource-{c * 32}.service loaded {state} Delta Resource job {c * 32}\n"
         for c, state in (("a", "active running"), ("b", "deactivating stop-post"),
                          ("c", "inactive dead"), ("d", "failed failed"))]


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefix = self.base / "user's private tools"
        self.tool = self.prefix / "bin/wsl-resource"
        self.state = self.prefix / "state/wsl-resource"
        # Neither cwd nor PYTHONPATH can supply the installed package.
        (self.base / "delta_resource.py").write_text("raise AssertionError('wrong package')")
        self.env = dict(os.environ, HOME=str(self.base), PYTHONPATH=str(self.base),
                        WSL_RESOURCE_STATE_DIR=str(self.state), ORCA_CLI_COMMAND=str(self.base / "absent"))
        self.env.pop("DELTA_RESOURCE_STATE_DIR", None)
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):  # agent directories under the fixture HOME only
            self.env.pop(name, None)
        self.env.pop("XDG_CACHE_HOME", None)  # the uninstaller removes only the fixture's cache
        # Never ask this machine's user manager about running jobs. Installer
        # subprocesses cannot reach one and say so; in-process changes see none.
        self.env["XDG_RUNTIME_DIR"] = str(self.base / "no user manager")
        self.env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        self.enterContext(patch.object(install, "running_jobs", return_value=0))

    def invoke(self, *cmd, codes=(0,)):
        result = subprocess.run(cmd, cwd=self.base, env=self.env, capture_output=True,
                                text=True, timeout=20)
        self.assertIn(result.returncode, codes, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def installer(self, *args, source=ROOT, codes=(0,)):
        return self.invoke(*PYTHON, source / "install.py", "--prefix", self.prefix, *args, codes=codes)

    def generation(self):
        root, = (self.prefix / "lib").glob(f"wsl-resource-{VERSION}-*")
        return root

    def offline_probe_command(self, *args):
        # Use an empty process census with a known boot ID. Doctor and the
        # sampler also search for external tools outside PATH.
        boot = self.base / "proc/sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True, exist_ok=True)
        boot.write_text("01234567-89ab-cdef-0123-456789abcdef")
        fixture = textwrap.dedent("""\
            import runpy, sys
            from functools import partial
            from pathlib import Path
            from unittest.mock import patch
            sys.argv.pop(0)
            sys.path.insert(0, str(Path(sys.argv[0]).resolve().parents[1]))
            from delta_resource import process_monitor
            probe = partial(process_monitor.probe_processes, proc_root="proc")
            census = partial(process_monitor.Census, proc_root="proc")
            with (patch.object(process_monitor, "probe_processes", probe),
                  patch.object(process_monitor, "Census", census),
                  patch("shutil.which", return_value=None),
                  patch("subprocess.Popen", side_effect=FileNotFoundError("offline fixture"))):
                runpy.run_path(sys.argv[0], run_name="__main__")
        """)
        return (*PYTHON, "-c", fixture, self.generation() / "bin/wsl-resource", *args)

    def extract(self):
        directory = self.base / "transfer"
        self.invoke(*PYTHON, ROOT / "scripts/build_release.py", "--output-dir", directory)
        with tarfile.open(directory / f"{NAME}.tar.gz") as bundle:
            entries = bundle.getmembers()
            self.assertTrue(all(member.isfile() and member.name.startswith(NAME + "/")
                                for member in entries))
            self.assertEqual(len(entries), len({member.name for member in entries}))
            bundle.extractall(directory, filter="data")
        return directory / NAME

    def test_archive_manifest_versions_and_reproducible_rebuild(self):
        source = self.extract()
        directory = source.parent
        project = tomllib.loads((source / "pyproject.toml").read_text())["project"]
        self.assertEqual((project["version"], install.VERSION), (VERSION, VERSION))
        self.assertEqual(project["name"], "wsl-resource")
        self.assertEqual(project["scripts"], {"wsl-resource": "delta_resource.cli:main"})
        self.assertEqual(project["readme"], "DISTRIBUTION_README.md")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual((source / "README.md").read_bytes(),
                         (ROOT / project["readme"]).read_bytes())
        files = {str(p.relative_to(source)): p for p in source.rglob("*") if p.is_file()}
        self.assertEqual({name for name in files if "/" not in name}, {
            "README.md", "DISTRIBUTION_README.md", "install.py", "pyproject.toml", "MANIFEST.sha256"})
        self.assertEqual({name for name in files if name.startswith(("delta_resource/", "bin/"))},
                         set(install.RUNTIME) | {"bin/delta-resource"})
        self.assertTrue("](docs/BEGINNER_RUNBOOK.md)" in files["README.md"].read_text())
        for name in ("docs/BEGINNER_RUNBOOK.md", "docs/INSTALL_WSL.md", "docs/PROCESSES.md",
                     "docs/RUNBOOK.md", "docs/VALIDATION.md", "examples/agents.toml",
                     "delta_resource/limit_tests.py", "delta_resource/_limit_payload.py",
                     "tests/test_limit_tests.py", "tests/test_dashboard_limit_tests.py",
                     "delta_resource/sampling.py", "tests/test_sampling_backoff.py",
                     "tests/test_history_cache.py", "tests/test_observation_batch.py",
                     "delta_resource/process_monitor.py", "tests/test_capabilities.py",
                     "tests/test_process_monitor.py", "tests/test_process_cli.py",
                     "tests/test_process_dashboard.py", "tests/test_process_capabilities.py",
                     "delta_resource/gpu_stream.py", "delta_resource/session_cache.py"):
            self.assertIn(name, files)
        # Every product test ships. Kept in the development tree only: a review-time
        # installer test, and the verbatim 0.7.1 gate that test_gate.py compares against.
        written = {f"tests/{path.name}" for path in (ROOT / "tests").iterdir() if path.is_file()}
        self.assertEqual({name for name in files if name.startswith("tests/")},
                         written - {"tests/test_distribution_review.py", "tests/gate_85e29ee.py"})
        for name in files.keys() - set(install.RUNTIME) - {"bin/delta-resource", "examples/agents.toml"}:
            if "/" in name:
                self.assertRegex(name, r"^(docs/[A-Z_]+\.md|tests/test_[a-z_]+\.(py|js)|scripts/build_release\.py)$")

        def line(name, path):
            return f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n"

        bundle = directory / f"{NAME}.tar.gz"
        self.assertEqual((directory / f"{bundle.name}.sha256").read_text(), line(bundle.name, bundle))
        self.assertEqual((directory / f"{NAME}.manifest.sha256").read_text(),
                         "".join(line(f"{NAME}/{name}", files[name]) for name in sorted(files)))
        self.assertEqual(files["MANIFEST.sha256"].read_text(),
                         "".join(line(name, files[name]) for name in sorted(files) if name != "MANIFEST.sha256"))
        self.assertEqual(self.invoke(source / "bin/wsl-resource", "--version").stdout.strip(), VERSION)
        self.assertEqual(self.invoke(source / "bin/delta-resource", "--version").stdout.strip(), VERSION)
        # Exercise the same allowlist after extraction, including lookalikes in public folders.
        for extra in ("README.md", "delta_resource/extra.py", "delta_resource/static/extra.js",
                      "docs/PRIVATE.md", "tests/test_extra.py", "evidence/raw.json", ".env"):
            path = source / extra
            path.parent.mkdir(exist_ok=True)
            path.write_text("local only")
        rebuilt = self.base / "rebuilt"
        self.invoke(*PYTHON, source / "scripts/build_release.py", "--output-dir", rebuilt)
        for artifact in (bundle.name, f"{bundle.name}.sha256", f"{NAME}.manifest.sha256"):
            self.assertEqual((rebuilt / artifact).read_bytes(), (directory / artifact).read_bytes())

    def test_readme_has_no_broken_relative_link(self):
        # README.md is the development one here and the distribution one in an archive. In the
        # published repository it also carries the download links: folders, and files with ?raw=true.
        links = re.findall(r"\]\(([^)]+)\)", (ROOT / "README.md").read_text())
        targets = {re.split("[#?]", link, maxsplit=1)[0] for link in links if not link.startswith(("https://", "http://"))}
        self.assertEqual(sorted(name for name in targets - {""} if not (ROOT / name).exists()), [])

    def test_install_moved_source_and_prefix_real_commands_and_assets(self):
        source = self.extract().rename(self.base / "extracted release")
        output = self.installer(source=source).stdout
        for cmd in ("doctor", "dashboard"):
            self.assertIn(f"{shlex.quote(str(self.tool))} {cmd}", output.splitlines())
        source = source.rename(self.base / "source removed from original path")
        self.prefix = self.prefix.rename(self.base / "moved installation")
        self.tool = self.prefix / "bin/wsl-resource"
        self.state = self.prefix / "state/wsl-resource"
        self.env["WSL_RESOURCE_STATE_DIR"] = str(self.state)
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        self.assertFalse((self.prefix / "bin/delta-resource").exists())
        root = self.generation()
        self.assertEqual({str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()},
                         set(install.RUNTIME) | {install.MARKER})
        for module in install.RUNTIME:
            self.assertEqual((root / module).read_bytes(), (source / module).read_bytes())
        self.assertIn("wsl-resource", self.invoke(self.tool, "--help").stdout)
        self.assertIn("--session-interval", self.invoke(self.tool, "dashboard", "--help").stdout)
        command = self.offline_probe_command("processes", "status", "--json",
                                             "--agent-rules", source / "examples/agents.toml")
        snapshot = json.loads(self.invoke(*command).stdout)
        self.assertEqual(snapshot["schema"], "resource-monitor/process-observation-v1")
        self.assertEqual(snapshot["scope"], "user")
        self.assertEqual(snapshot["boot_id"], "01234567-89ab-cdef-0123-456789abcdef")
        self.assertEqual(snapshot["coverage"]["sampled"], 0)
        self.assertTrue(snapshot["coverage"]["census_complete"])
        result = self.invoke(*self.offline_probe_command("doctor", "--json"), codes=(0, 1))
        data = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if data["preflight_ok"] else 1)
        self.assertTrue(data["capabilities"]["dashboard"]["assets_readable"])
        self.assertTrue(data["capabilities"]["controlled_jobs"]["helper_supported"])
        self.assertEqual(data["capabilities"]["nvidia"]["status"], "unavailable")
        self.assertFalse(self.state.exists())
        self.check_dashboard(source)
        self.installer("--uninstall", source=source)
        self.assertFalse(self.tool.exists())
        self.assertFalse(list((self.prefix / "lib").iterdir()))

    def check_dashboard(self, source):
        command = self.offline_probe_command("dashboard", "--port", "0", "--discovery", "process",
                                             "--session-interval", "7")
        proc = subprocess.Popen(command, env=self.env, cwd=self.base,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
            url = urlsplit(proc.stdout.readline().strip().removeprefix("Open "))
            self.assertEqual(url.hostname, "127.0.0.1")
            self.assertTrue(url.port and url.fragment.startswith("token="))

            def request(path, status=200, headers=None):
                client = http.client.HTTPConnection(url.hostname, url.port, timeout=4)
                try:
                    client.request("GET", path, headers=headers or {})
                    response = client.getresponse()
                    self.assertEqual(response.status, status)
                    return response.read()
                finally:
                    client.close()

            for path in ("index.html", "style.css", "app.js"):
                body = request("/" if path == "index.html" else "/" + path)
                self.assertEqual(body, (source / "delta_resource/static" / path).read_bytes())
            request("/api/snapshot", 401)
            request("/api/limit-tests", 401)
            auth = {"Authorization": "Bearer " + url.fragment.removeprefix("token=")}
            frame = json.loads(request("/api/snapshot", headers=auth))
            deadline = time.monotonic() + 5
            while frame["gpu_sampling"]["sequence"] == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
                frame = json.loads(request("/api/snapshot", headers=auth))
            self.assertEqual(frame["schema"], "delta-resource/dashboard-v1")
            self.assertIn("processes", frame)
            self.assertEqual(frame["process_discovery"]["mode"], "process")
            # Process discovery: no Orca source; the local sources give the session list every tick.
            sessions = frame["session_sampling"]
            self.assertEqual(sessions["status"], "ok")
            self.assertGreater(sessions["sequence"], 0)
            self.assertEqual(sessions["interval_seconds"], 2)
            self.assertEqual(sessions["metadata_status"], "disabled")
            self.assertGreaterEqual(sessions["age_seconds"], 0)
            self.assertEqual(sessions["consecutive_failures"], 0)
            self.assertIsNone(sessions["retry_after_seconds"])
            self.assertEqual({name: source["state"] for name, source in frame["session_discovery"]["sources"].items()},
                             {"orca": "disabled", "claude": "idle", "codex": "disabled", "process_tree": "working"})
            gpu = frame["gpu_sampling"]
            self.assertIsInstance(gpu["in_flight"], bool)
            self.assertEqual(gpu["probe_timeout_seconds"], 5.0)
            self.assertEqual(gpu["status"], "unavailable")
            self.assertGreater(gpu["sequence"], 0)
            self.assertEqual(gpu["consecutive_failures"], gpu["sequence"])
            self.assertGreaterEqual(gpu["retry_after_seconds"], 0)
            self.assertGreaterEqual(gpu["age_seconds"], 0)
            self.assertEqual(frame["host"]["gpu"]["devices"], [])
            # Viewing status on a relocated installation must never start a test.
            for _ in range(2):
                tests = json.loads(request("/api/limit-tests", headers=auth))
                self.assertEqual(tests["schema"], "wsl-resource/limit-tests-v1")
                self.assertEqual(tests["state"], "idle")
                self.assertIsNone(tests["run_id"])
                self.assertEqual([row["id"] for row in tests["cases"]],
                                 ["cpu", "memory", "tasks", "timeout", "shared"])
                self.assertEqual(tests["summary"]["not_run"], 5)
                self.assertEqual(tests["cleanup"]["status"], "not_needed")
        finally:
            proc.send_signal(signal.SIGINT)
            try:
                _, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
        self.assertEqual(proc.returncode, 130, err)

    def test_replacement_and_uninstall_preserve_history_and_unrelated_files(self):
        self.env.pop("WSL_RESOURCE_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.state.parent)
        self.installer()
        old = self.generation()
        self.invoke(self.tool, "sessions", "monitor", "--interval", "0.1", "--duration", "0.1",
                    "--record", "--json")
        history = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        self.assertTrue(history)
        self.installer()
        self.assertFalse(old.exists())
        report = json.loads(self.invoke(self.tool, "sessions", "report", "--json").stdout)
        self.assertTrue(report["coverage"]["observation_log"]["present"])
        root = self.generation()
        extra = [self.prefix / "bin/other", self.prefix / "lib/other", root / "delta_resource/other"]
        cache = self.base / ".cache/wsl-resource/orca-cli"
        (cache / "v22").mkdir(mode=0o700, parents=True)
        (cache / "v22/entry").write_text("compiled")
        extra.append(self.base / ".cache/wsl-resource/other")
        (cache / "v22/link").symlink_to(extra[0])
        for path in extra:
            path.write_text("unrelated")
        self.assertIn("compile cache", self.installer("--uninstall").stdout)
        self.assertFalse(cache.exists())
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}, history)
        self.assertEqual([p.read_text() for p in extra], ["unrelated"] * len(extra))
        self.assertFalse(self.tool.exists())
        self.assertFalse((root / install.MARKER).exists())

    def test_uninstall_removal_cannot_be_redirected_by_a_swapped_path(self):
        base, victim = self.base / "cache", self.base / "victim"
        (base / "wsl-resource/orca-cli/v22").mkdir(parents=True)
        (victim / "orca-cli").mkdir(parents=True)
        (victim / "orca-cli/keep").write_text("unrelated")
        real_rmtree, real_open = install.shutil.rmtree, install.os.open

        def swap():
            (base / "wsl-resource").rename(base / "moved")
            (base / "wsl-resource").symlink_to(victim)

        def rmtree(*args, **kwargs):  # another user swaps the path after the checks
            swap()
            return real_rmtree(*args, **kwargs)

        with patch.object(install.shutil, "rmtree", rmtree):
            self.assertTrue(install.remove_cache(base / "wsl-resource/orca-cli"))
        self.assertEqual((victim / "orca-cli/keep").read_text(), "unrelated")
        self.assertFalse((base / "moved/orca-cli").exists())  # the checked directory lost its cache
        (base / "wsl-resource").unlink()
        (base / "moved").rename(base / "wsl-resource")
        (base / "wsl-resource/orca-cli").mkdir()

        def opened(name, flags, *args, **kwargs):  # swapped before the parent is opened
            if name == "wsl-resource":
                swap()
            return real_open(name, flags, *args, **kwargs)

        with patch.object(install.os, "open", opened), self.assertRaisesRegex(ValueError, "unexpected"):
            install.remove_cache(base / "wsl-resource/orca-cli")
        self.assertEqual((victim / "orca-cli/keep").read_text(), "unrelated")
        self.assertTrue((base / "moved/orca-cli").is_dir())

    def test_uninstall_keeps_a_compile_cache_in_a_shared_base(self):
        base = self.base / "shared"
        (base / "wsl-resource/orca-cli").mkdir(parents=True)
        base.chmod(0o777)
        self.addCleanup(base.chmod, 0o700)
        with self.assertRaisesRegex(ValueError, "others can change"):
            install.remove_cache(base / "wsl-resource/orca-cli")
        self.assertTrue((base / "wsl-resource/orca-cli").is_dir())

    def test_uninstall_keeps_an_unexpected_compile_cache(self):
        target = self.base / "elsewhere"
        target.mkdir()
        (target / "keep").write_text("unrelated")
        parent = self.base / "cache/wsl-resource"
        parent.mkdir(parents=True)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.base / "cache")):
            self.assertEqual(install.compile_cache(), parent / "orca-cli")
            self.assertFalse(install.remove_cache(install.compile_cache()))
            (parent / "orca-cli").symlink_to(target)
            with self.assertRaisesRegex(ValueError, "unexpected"):
                install.remove_cache(install.compile_cache())
        with patch.dict(os.environ, XDG_CACHE_HOME="relative"):
            self.assertEqual(install.compile_cache(), Path.home() / ".cache/wsl-resource/orca-cli")
        self.assertEqual((target / "keep").read_text(), "unrelated")

    def fake_manager(self):
        """Ask a stand-in systemctl, which logs its arguments, instead of the user manager."""
        script, calls = self.base / "fake-systemctl", self.base / "fake-systemctl.calls"
        self.enterContext(patch.object(install, "SYSTEMCTL", str(script)))
        self.enterContext(patch.object(install, "running_jobs", RUNNING_JOBS))
        self.answer("")
        return calls

    def answer(self, output, code=0, *, form="%s"):
        script, calls = self.base / "fake-systemctl", self.base / "fake-systemctl.calls"
        script.write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(calls))}\n'
                          f"printf {shlex.quote(form)} {shlex.quote(output)}\nexit {code}\n")
        script.chmod(0o700)

    def contents(self):
        return {p: p.read_bytes() for p in self.prefix.rglob("*") if p.is_file()}

    def test_running_jobs_refuse_replacement_and_removal_until_overridden(self):
        self.installer()
        root, before = self.generation(), self.contents()
        calls = self.fake_manager()
        self.answer("".join(UNITS))
        for uninstall in (False, True):
            with self.assertRaisesRegex(install.RunningJobs, "^2 controlled jobs are still running.*"
                                        "wsl-resource stop JOB_ID.*--ignore-running-jobs"):
                install.change(self.prefix, uninstall)
        self.assertEqual(self.contents(), before)  # Refused after the ownership checks, before any change.
        asked = calls.read_text().splitlines()
        self.assertEqual(len(asked), 2)
        self.assertIn("--user", asked[0].split())
        self.assertEqual(asked[0].split()[-1], "delta-resource-*.service")
        for uninstall in (False, True):
            with io.StringIO() as err, patch.object(sys, "stderr", err):
                install.change(self.prefix, uninstall, ignore_jobs=True)
                self.assertRegex(err.getvalue(), "^Warning: 2 controlled jobs are still running")
        self.assertFalse(root.exists())
        self.assertFalse(self.tool.exists())
        self.assertFalse(list((self.prefix / "lib").iterdir()))

    def test_fresh_install_asks_nothing_and_no_running_job_is_quiet(self):
        calls = self.fake_manager()
        self.answer("".join(UNITS))
        install.change(self.prefix, False)  # Nothing is removed, so live jobs do not matter.
        self.assertFalse(calls.exists())
        for output in ("", "".join(UNITS[2:]), "\u25cf " + UNITS[3]):
            self.answer(output)
            with io.StringIO() as err, patch.object(sys, "stderr", err):
                install.change(self.prefix, False)
                self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(calls.read_text().splitlines()), 3)
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)

    def test_unknown_manager_answer_continues_with_a_notice(self):
        self.installer()
        self.fake_manager()
        cases = [("answer", "", 1), ("answer", "garbage\n", 0),
                 ("answer", UNITS[0].replace("a" * 32, "x"), 0), ("bytes", "\\377\\n", 0),
                 ("missing", None, None), ("timeout", None, None)]
        for case, output, code in cases:
            with self.subTest(case=case, output=output, code=code), ExitStack() as stack:
                if case == "answer":
                    self.answer(output, code)
                elif case == "bytes":  # Not UTF-8.
                    self.answer("", code, form=output)
                elif case == "missing":
                    stack.enter_context(patch.object(install, "SYSTEMCTL", str(self.base / "absent")))
                else:
                    stack.enter_context(patch.object(install.subprocess, "run", side_effect=(
                        subprocess.TimeoutExpired("systemctl", 10))))
                self.assertIsNone(install.running_jobs())
                err = stack.enter_context(io.StringIO())
                stack.enter_context(patch.object(sys, "stderr", err))
                install.change(self.prefix, False)
                self.assertIn("Could not check for running controlled jobs", err.getvalue())
        with io.StringIO() as err, patch.object(sys, "stderr", err):
            install.change(self.prefix, True)
            self.assertIn("Could not check", err.getvalue())
        self.assertFalse(self.tool.exists())

    def test_installer_command_refuses_while_jobs_run(self):
        self.installer()
        self.fake_manager()
        self.answer(UNITS[0])
        # main() removes the compile cache too: keep it inside this fixture.
        self.enterContext(patch.object(install, "compile_cache",
                                       return_value=self.base / ".cache/wsl-resource/orca-cli"))

        def main(*args):
            argv = ["install.py", "--prefix", str(self.prefix), "--uninstall", *args]
            with io.StringIO() as out, io.StringIO() as err, patch.object(sys, "argv", argv), \
                    patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
                try:
                    install.main()
                    code = 0
                except SystemExit as exit:
                    code = exit.code
                return code, err.getvalue()

        code, err = main()
        self.assertEqual(code, 2)
        self.assertIn("1 controlled job is still running", err)
        self.assertTrue(self.tool.exists())
        code, err = main("--ignore-running-jobs")
        self.assertEqual(code, 0)
        self.assertIn("Warning: 1 controlled job is still running", err)
        self.assertFalse(self.tool.exists())

    def test_job_unit_pattern_matches_the_launcher(self):
        from delta_resource import backend
        job = "0123456789abcdef" * 2
        self.assertRegex(job, backend.HEX_ID)
        self.assertTrue(install.JOB_UNIT.fullmatch(backend.unit_name(job)))
        self.assertTrue(backend.unit_name(job).startswith(backend.JOB_PREFIX))
        self.assertFalse(install.JOB_UNIT.fullmatch(backend.SLICE))

    def test_state_resolution_preserves_legacy_store_and_refuses_ambiguity(self):
        home = self.base / "private state"
        current, old = home / "wsl-resource", home / "delta-resource"
        with patch.dict(os.environ, XDG_STATE_HOME=str(home)):
            os.environ.pop("WSL_RESOURCE_STATE_DIR", None)
            os.environ.pop("DELTA_RESOURCE_STATE_DIR", None)
            self.assertEqual(records.default_state_dir(), current)
            self.assertFalse(home.exists())
            old.mkdir(mode=0o700, parents=True)
            self.assertEqual(records.default_state_dir(), old)
            current.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, "WSL_RESOURCE_STATE_DIR"):
                records.default_state_dir()
            os.environ["DELTA_RESOURCE_STATE_DIR"] = str(old)
            self.assertEqual(records.default_state_dir(), old)
            os.environ["WSL_RESOURCE_STATE_DIR"] = str(old)
            self.assertEqual(records.default_state_dir(), old)
            os.environ["WSL_RESOURCE_STATE_DIR"] = str(current)
            with self.assertRaisesRegex(ValueError, "WSL_RESOURCE_STATE_DIR.*DELTA_RESOURCE_STATE_DIR"):
                records.default_state_dir()
            del os.environ["DELTA_RESOURCE_STATE_DIR"]
            self.assertEqual(records.default_state_dir(), current)
            del os.environ["WSL_RESOURCE_STATE_DIR"]
            old.rmdir()
            self.assertEqual(records.default_state_dir(), current)
            old.symlink_to(home / "missing")
            with self.assertRaisesRegex(ValueError, "WSL_RESOURCE_STATE_DIR"):
                records.default_state_dir()

    def test_installed_state_conflict_and_unrelated_old_command(self):
        other = self.prefix / "bin/delta-resource"
        self.prefix.mkdir(mode=0o700)
        other.parent.mkdir(mode=0o700)
        other.write_bytes(b"unrelated")
        self.installer()
        self.env["DELTA_RESOURCE_STATE_DIR"] = str(self.base / "other")
        result = self.invoke(self.tool, "sessions", "report", "--json", codes=(125,))
        self.assertIn("WSL_RESOURCE_STATE_DIR", result.stderr)
        self.assertIn("DELTA_RESOURCE_STATE_DIR", result.stderr)
        # A process-only command has no dependency on the record store.
        command = self.offline_probe_command("processes", "status", "--json")
        snapshot = json.loads(self.invoke(*command).stdout)
        self.assertEqual(snapshot["scope"], "user")
        self.assertFalse(self.state.exists())
        self.assertFalse((self.base / "other").exists())
        self.installer("--uninstall")
        self.assertEqual(other.read_bytes(), b"unrelated")

    def test_migrate_with_matching_020_uninstaller(self):
        self.check_upgrade("delta-resource", "0.2.0",
                           "7739ee6df08e82d006c6e7f0311697594b72cd5a3900ea66ceeabb5f5fe70bc7")

    def test_migrate_with_matching_030_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.3.0",
                           "dd4adf67704bfafcac97266b8c45483cf9a802647f8d15c886212b7a3859187e")

    def test_migrate_with_matching_040_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.4.0",
                           "74983643e18cf4b5cdcab802b4e103c734e903ad0719fd94ef99c7017ac7daee")

    def test_migrate_with_matching_050_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.5.0",
                           "19d900e75bd609a440f438e0bdc95cd7939aa426642c19c47afd848ce415dafc")

    def test_migrate_with_matching_060_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.6.0",
                           "bb63f727f709bea7f66c23119e3dc2dcae62db71adc63e0ba5d6b3f74c08e939",
                           completed=True)

    def test_migrate_with_matching_070_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.7.0",
                           "25309092ac5351592c1183ce7ff3335a15b93212a08d0671ebb0460fcf670ae1",
                           completed=True)

    def test_migrate_with_matching_071_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.7.1",
                           "d5d68767aef5c2000138779c73d4938d219ce4cb4eb065b9e4b71cb893feeb37",
                           completed=True)

    def test_migrate_with_matching_080_uninstaller(self):
        # The 0.8.0 uninstaller asks the user manager about running jobs; the fixture has none to ask.
        self.check_upgrade("wsl-resource", "0.8.0",
                           "2bb07f46008527921bed22e952804d349fff445df02e4436f98fb9e1e615f12e",
                           completed=True)

    def test_migrate_with_matching_090_uninstaller(self):
        # As for 0.8.0: the 0.9.0 uninstaller has no user manager to ask in the fixture.
        self.check_upgrade("wsl-resource", "0.9.0",
                           "1aa3747f85302c6bafe09c3ece3fa34cdd77a55b6b1e19323716daeee00a451b",
                           completed=True)

    def test_migrate_with_matching_091_uninstaller(self):
        # As for 0.9.0: the 0.9.1 uninstaller has no user manager to ask in the fixture.
        self.check_upgrade("wsl-resource", "0.9.1",
                           "5d57fdb125a18feeffa0e222f6e24011b32f0fae2ea12891fb1d2082268eec1f",
                           completed=True)

    def check_upgrade(self, command, version, digest, *, completed=False):
        def contents(directory):
            return {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}

        # The old archive is deliberately not nested inside the new one.
        release = f"{command}-{version}"
        filename = f"{release}.tar.gz"
        for directory in (ROOT / "dist", ROOT / f"downloads/v{version}"):
            archive = directory / filename
            if archive.is_file():
                break
        else:
            self.skipTest(f"Cross-version check needs {filename} in dist/ or downloads/v{version}/")
        payload = archive.read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), digest)
        with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
            bundle.extractall(self.base, filter="data")
        previous = self.base / release
        old_command = self.prefix / "bin" / command
        old_store = self.state.parent / command
        self.env.pop("WSL_RESOURCE_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.state.parent)
        self.installer(source=previous)
        self.assertEqual(self.invoke(old_command, "--version").stdout.strip(), version)
        self.invoke(old_command, "sessions", "monitor", "--interval", "0.1", "--duration", "0.1",
                    "--record", "--json")
        # The original writer produces offline evidence without launching a job.
        # The report command requires a launcher-style ID for the completed job.
        job_id = "a" * 32 if completed else "legacy-fixture"
        self.invoke(*PYTHON, "-c", textwrap.dedent("""\
            import sys
            sys.path.insert(0, sys.argv[1])
            from delta_resource import __version__, records
            assert __version__ == sys.argv[2]
            record = records.RunRecord.create(records.default_state_dir(), {
                "job_id": sys.argv[3], "name": "offline", "tool_version": __version__,
            })
            if sys.argv[4] == "finish":
                record.event("warning", {"message": "x" * 9000})
                record.event("finished", {"outcome": "failed"})
                record.finish({"outcome": "failed"})
        """), previous, version, job_id, "finish" if completed else "create")
        history = contents(old_store)
        self.assertTrue(history)
        if completed:
            job = old_store / job_id
            self.assertGreater(len(history[job / "events.jsonl"]), 8 * 1024)
            self.assertEqual(json.loads(history[job / "receipt.json"])["outcome"], "failed")
            self.assertTrue(history[job / "REPORT.md"])
            self.assertTrue(history[old_store / "index.sqlite3"])
            self.assertTrue(history[old_store / ".session-observations/observations.jsonl"])

        # Reusing the command name does not permit an in-place version change.
        before = contents(self.prefix)
        if old_command == self.tool:
            result = self.installer(codes=(2,))
            self.assertIn("Package and installer versions disagree", result.stderr)
            self.assertEqual(contents(self.prefix), before)
        result = self.installer("--uninstall", codes=(2,))
        if old_command == self.tool:
            self.assertIn("Package and installer versions disagree", result.stderr)
        self.assertEqual(contents(self.prefix), before)
        self.assertEqual(self.invoke(old_command, "--version").stdout.strip(), version)
        self.installer("--uninstall", source=previous)
        self.assertFalse(old_command.exists())
        self.assertFalse(list((self.prefix / "lib").iterdir()))
        self.assertEqual(contents(old_store), history)
        self.installer()
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        self.assertFalse((self.prefix / "bin/delta-resource").exists())
        self.assertEqual(contents(old_store), history)
        if completed:
            saved = self.invoke(self.tool, "report", job_id).stdout
            self.assertEqual(saved.encode(), history[job / "REPORT.md"])
            self.assertEqual(contents(old_store), history)
        for override in (None, "DELTA_RESOURCE_STATE_DIR", "WSL_RESOURCE_STATE_DIR"):
            if override:
                self.env[override] = str(old_store)
            data = json.loads(self.invoke(self.tool, "sessions", "report", "--json").stdout)
            self.assertTrue(data["coverage"]["observation_log"]["present"])
            self.assertEqual([row["job_id"] for row in data["unassigned_jobs"]], [job_id])
            if override:
                del self.env[override]
        self.installer("--uninstall")
        self.assertEqual(list(self.state.parent.iterdir()), [old_store])
        self.assertEqual(contents(old_store), history)

    def test_python_and_platform_rejected_before_writes(self):
        for action, message in (("sys.version_info=(3, 11, 9)", "Python 3.12"),
                                ("sys.platform='win32'", "Linux")):
            code = ("import runpy, sys; sys.argv.pop(0); " + action +
                    "; runpy.run_path(sys.argv[0], run_name='__main__')")
            result = self.invoke(*PYTHON, "-c", code, ROOT / "install.py", "--prefix",
                                 self.prefix, codes=(1,))
            self.assertIn(message, result.stderr)
            self.assertFalse(self.prefix.exists())

    def test_default_prefix_without_touching_real_installation(self):
        with patch.object(sys, "argv", ["install.py"]), patch.object(install, "change") as change:
            change.return_value = self.tool
            with patch("builtins.print"):
                install.main()
        change.assert_called_once_with(Path.home() / ".local", False, ignore_jobs=False)

    def test_unsafe_path_refusal(self):
        for path in (Path("relative"), self.prefix / "../escape", self.prefix / "bad%name",
                     self.prefix / "$name", self.prefix / "bad\nname", Path("/")):
            with self.assertRaises(ValueError):
                install.change(path, False)
        with patch.object(os, "statvfs") as volume:
            volume.return_value.f_flag = os.ST_NOEXEC
            with self.assertRaisesRegex(ValueError, "permits execution"):
                install.change(self.prefix, False)
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.base / "escape").exists())

    def test_conflicting_command_and_symlinks(self):
        outside = self.base / "outside"
        outside.mkdir()
        for path in (self.prefix, self.prefix / "bin", self.prefix / "lib", self.tool):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(outside)
            self.installer(codes=(2,))
            self.installer("--uninstall", codes=(2,))
            self.assertTrue(path.is_symlink())
            self.assertEqual(list(outside.iterdir()), [])
            path.unlink()
        self.tool.symlink_to(outside / "absent")
        self.installer(codes=(2,))
        self.tool.unlink()
        self.tool.write_bytes(b"unrelated")
        for args in ((), ("--uninstall",)):
            self.installer(*args, codes=(2,))
        self.assertEqual(self.tool.read_bytes(), b"unrelated")
        self.assertFalse((self.prefix / "lib").exists())

    def test_changed_ownership_or_files_refuse_both_replacement_and_uninstall(self):
        self.installer()
        root = self.generation()
        for path in (self.tool, root / install.MARKER, root / "delta_resource/cli.py"):
            original = path.read_bytes()
            path.write_bytes(original + b"changed")
            for uninstall in (True, False):
                with self.assertRaises(ValueError):
                    install.change(self.prefix, uninstall)
            self.assertEqual(path.read_bytes(), original + b"changed")
            path.write_bytes(original)
        static = root / "delta_resource/static"
        saved = static.rename(self.base / "saved")
        static.symlink_to(saved)
        self.installer("--uninstall", codes=(2,))
        self.assertTrue((saved / "app.js").is_file())
        self.assertTrue(self.tool.is_file())

    def test_reject_shared_or_hardlinked_managed_paths(self):
        self.installer()
        root = self.generation()
        # Even a name resembling installer staging does not establish ownership.
        alias = self.tool.parent / ".wsl-resource-unrelated"
        alias.hardlink_to(self.tool)
        self.installer(codes=(2,))
        self.installer("--uninstall", codes=(2,))
        self.assertTrue(alias.samefile(self.tool))
        alias.unlink()
        gate = root / "delta_resource/_gate.py"
        outside = self.base / "extra-link"
        outside.hardlink_to(gate)
        self.installer("--uninstall", codes=(2,))
        self.assertTrue(gate.samefile(outside))
        outside.unlink()
        root.chmod(0o777)
        self.installer(codes=(2,))
        self.installer("--uninstall", codes=(2,))
        self.assertTrue(self.tool.exists())
        self.assertTrue(gate.exists())

    def test_reject_links_in_bundle_before_packaging_or_install(self):
        source = self.extract()
        asset = source / "delta_resource/static/app.js"
        asset.unlink()
        asset.symlink_to(ROOT / "delta_resource/static/app.js")
        self.installer(source=source, codes=(2,))
        self.invoke(*PYTHON, source / "scripts/build_release.py", codes=(2,))
        self.assertFalse(self.prefix.exists())
        self.assertFalse((source / "dist").exists())

    def existing_record(self):
        self.prefix.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700, parents=True)
        record = self.state / "keep"
        record.write_bytes(b"history")
        return record

    def test_new_launcher_needs_no_post_publication_unlink(self):
        record = self.existing_record()
        unlink = os.unlink

        def fail_cleanup(path, *args, **kwargs):
            if Path(path).name.startswith(".wsl-resource-") and self.tool.exists():
                raise OSError(errno.EIO, "staging cleanup failed")
            return unlink(path, *args, **kwargs)

        with patch.object(os, "unlink", side_effect=fail_cleanup):
            install.change(self.prefix, False)
        self.assertEqual(self.tool.stat().st_nlink, 1)
        self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        original = self.generation()
        self.installer()
        self.assertFalse(original.exists())
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        self.installer("--uninstall")
        self.assertFalse(list(self.tool.parent.iterdir()))
        self.assertFalse(list((self.prefix / "lib").iterdir()))
        self.assertEqual(record.read_bytes(), b"history")

    def test_close_error_after_publication_preserves_working_install(self):
        record = self.existing_record()
        close = os.close

        def fail_after_close(fd):
            published = self.tool.exists() and os.path.samestat(os.fstat(fd), self.tool.stat())
            close(fd)
            if published:
                raise OSError(errno.EIO, "launcher close failed")

        with patch.object(os, "close", side_effect=fail_after_close):
            with self.assertRaisesRegex(OSError, "launcher close failed"):
                install.change(self.prefix, False)
        self.assertEqual(self.tool.stat().st_nlink, 1)
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        self.installer()
        self.installer("--uninstall")
        self.assertFalse(self.tool.exists())
        self.assertFalse(list((self.prefix / "lib").iterdir()))
        self.assertEqual(record.read_bytes(), b"history")

    def test_late_command_collision_preserves_unrelated_file(self):
        link = os.link

        def collide(*args, **kwargs):
            self.tool.write_bytes(b"other program")
            return link(*args, **kwargs)

        with patch.object(os, "link", side_effect=collide):
            with self.assertRaises(FileExistsError):
                install.change(self.prefix, False)
        self.assertEqual(self.tool.read_bytes(), b"other program")
        self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
        self.assertFalse((self.prefix / "lib").exists())

    def test_keyboard_interrupt_on_first_line_after_publication(self):
        record = self.existing_record()
        for replacing in (False, True):
            with self.subTest(replacing=replacing):
                before = self.tool.stat() if replacing else None

                def interrupt(frame, event, arg):
                    if frame.f_code is install.publish.__code__ and event == "line":
                        if self.tool.exists() and (before is None or not os.path.samestat(
                                self.tool.stat(), before)):
                            raise KeyboardInterrupt("public inode changed")
                    return interrupt

                previous = sys.gettrace()
                try:
                    with self.assertRaisesRegex(KeyboardInterrupt, "public inode changed"):
                        sys.settrace(interrupt)
                        install.change(self.prefix, False)
                finally:
                    sys.settrace(previous)
                self.assertEqual(self.tool.stat().st_nlink, 1)
                self.assertEqual(self.generation(), install.existing_install(self.prefix, self.tool))
                self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
                self.assertEqual(record.read_bytes(), b"history")
        self.installer()
        self.installer("--uninstall")
        self.assertFalse(list((self.prefix / "lib").iterdir()))
        self.assertEqual(record.read_bytes(), b"history")

    def test_cli_sigint_before_and_after_kernel_publication(self):
        # Only the child running install.py signals itself. Exercise both sides
        # of the real syscall, including interruption before it returns to Python.
        probe = textwrap.dedent("""\
            import os, runpy, signal, sys
            operation, timing = sys.argv[1:3]
            publish = getattr(os, operation)
            def interrupt(*args, **kwargs):
                if timing == "before":
                    signal.raise_signal(signal.SIGINT)
                publish(*args, **kwargs)
                signal.raise_signal(signal.SIGINT)
            setattr(os, operation, interrupt)
            sys.argv = sys.argv[3:]
            runpy.run_path(sys.argv[0], run_name="__main__")
        """)
        record = self.existing_record()
        for operation in ("link", "replace"):
            for timing in ("before", "after"):
                with self.subTest(operation=operation, timing=timing):
                    old = None
                    if operation == "replace":
                        self.installer()
                        old = self.generation()
                    result = self.invoke(*PYTHON, "-c", probe, operation, timing,
                                         ROOT / "install.py", "--prefix", self.prefix, codes=(130,))
                    self.assertIn("Installer interrupted", result.stderr)
                    if timing == "before" and not old:
                        self.assertFalse(self.tool.exists())
                        self.assertFalse((self.prefix / "lib").exists())
                    else:
                        if old:
                            self.assertEqual(self.generation() == old, timing == "before")
                        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
                        self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
                        self.installer("--uninstall")
                        self.assertFalse(list((self.prefix / "lib").iterdir()))
                    self.assertEqual(record.read_bytes(), b"history")

    def test_publication_failure_rolls_back(self):
        with patch.object(os, "link", side_effect=OSError("no link")):
            with self.assertRaisesRegex(OSError, "no link"):
                install.change(self.prefix, False)
        self.assertFalse(self.prefix.exists())
        self.installer()
        original = self.tool.read_bytes()
        old = self.generation()
        with patch.object(os, "replace", side_effect=OSError("no replace")):
            with self.assertRaisesRegex(OSError, "no replace"):
                install.change(self.prefix, False)
        self.assertEqual(self.generation(), old)
        self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
        self.assertEqual(self.tool.read_bytes(), original)
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
