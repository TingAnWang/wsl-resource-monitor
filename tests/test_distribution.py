"""Offline release checks. No system packages, user install or service launches."""

import ast
from contextlib import ExitStack, suppress
import errno
import fcntl
from functools import partial
import hashlib
import http.client
import io
from itertools import product
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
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
import warnings

import install
from wsl_resource import records


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.10.0"
NAME = f"wsl-resource-{VERSION}"
PYTHON = (sys.executable, "-I", "-S", "-B")
RUNNING_JOBS = install.running_jobs
# The published archives of the earlier releases, by their SHA-256. A test that needs one skips without it.
ARCHIVES = {
    "0.2.0": "7739ee6df08e82d006c6e7f0311697594b72cd5a3900ea66ceeabb5f5fe70bc7",
    "0.3.0": "dd4adf67704bfafcac97266b8c45483cf9a802647f8d15c886212b7a3859187e",
    "0.4.0": "74983643e18cf4b5cdcab802b4e103c734e903ad0719fd94ef99c7017ac7daee",
    "0.5.0": "19d900e75bd609a440f438e0bdc95cd7939aa426642c19c47afd848ce415dafc",
    "0.6.0": "bb63f727f709bea7f66c23119e3dc2dcae62db71adc63e0ba5d6b3f74c08e939",
    "0.7.0": "25309092ac5351592c1183ce7ff3335a15b93212a08d0671ebb0460fcf670ae1",
    "0.7.1": "d5d68767aef5c2000138779c73d4938d219ce4cb4eb065b9e4b71cb893feeb37",
    "0.8.0": "2bb07f46008527921bed22e952804d349fff445df02e4436f98fb9e1e615f12e",
    "0.9.0": "1aa3747f85302c6bafe09c3ece3fa34cdd77a55b6b1e19323716daeee00a451b",
    "0.9.1": "5d57fdb125a18feeffa0e222f6e24011b32f0fae2ea12891fb1d2082268eec1f",
    "0.9.2": "edbfaa68083bbdadbbb69125eebf5b33129124ba2ade93499b6d8180485134e0",
}
# The file list of each release in install.EARLIER, as a digest, so that no entry changes by accident.
DIGESTS = {
    "0.3.0": "d483962ca408",  # 19 files
    "0.4.0": "d483962ca408",  # 19 files
    "0.5.0": "4e28c15f6b71",  # 21 files
    "0.6.0": "4e28c15f6b71",  # 21 files
    "0.7.0": "df8a00a2cb3d",  # 22 files
    "0.7.1": "df8a00a2cb3d",  # 22 files
    "0.8.0": "f6ae1bef5d09",  # 24 files
    "0.9.0": "42e324e158e4",  # 27 files
    "0.9.1": "42e324e158e4",  # 27 files
    "0.9.2": "42e324e158e4",  # 27 files
}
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
        # Neither cwd nor PYTHONPATH can supply the installed package, under this name
        # or under the one that releases up to 0.9.2 import.
        for name in ("wsl_resource", "delta_resource"):
            (self.base / f"{name}.py").write_text("raise AssertionError('wrong package')")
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

    def main(self, *args):
        """The installer in this process, with the fixture's environment: exit status, stdout, stderr."""
        with (patch.dict(os.environ, self.env, clear=True), patch.object(sys, "stdout", io.StringIO()) as out,
              patch.object(sys, "stderr", io.StringIO()) as err,
              patch.object(sys, "argv", ["install.py", "--prefix", str(self.prefix), *args])):
            try:
                install.main()
                code = 0
            except SystemExit as end:
                code = end.code
        return code, out.getvalue(), err.getvalue()

    def generation(self):
        root, = (self.prefix / "lib").glob(f"wsl-resource-{VERSION}-*")
        return root

    def earlier(self, version, *, like=None, beside=False):
        """An installation of an earlier release in an empty prefix, made up from its file list.

        Launcher and marker are written here as its installer wrote them, without the code under
        test. Its program prints its version. LIKE gives a version of its own the files of another.
        BESIDE keeps what is in the prefix and takes over its launcher.
        """
        release = install.RELEASES[like or version]
        if self.prefix.exists() and not beside:
            shutil.rmtree(self.prefix)
        root = self.prefix / f"lib/wsl-resource-{version}-old_{version.replace('.', '')}"
        for path in (self.prefix, self.prefix / "bin", root.parent, root, *(root / d for d in release.directories)):
            path.mkdir(mode=0o700, exist_ok=beside)
        files = {name: f"# {name} of {version}\n" for name in release.files}
        files["delta_resource/__init__.py"] += f'__version__ = "{version}"\n'
        files["bin/wsl-resource"] += textwrap.dedent("""\
            import sys
            from pathlib import Path
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from delta_resource import __version__
            print(__version__)
            """)
        for name, text in files.items():
            (root / name).write_text(text)
            (root / name).chmod(0o700 if name == "bin/wsl-resource" else 0o600)
        self.tool.write_text(f"#!/bin/sh\n# {root.name}\nexec {shlex.quote(sys.executable)} -I -S -B "
                             f'"${{0%/*}}/../lib/{root.name}/bin/wsl-resource" "$@"\n')
        self.tool.chmod(0o700)
        self.mark(root, version, files)
        return root

    def mark(self, root, version, files, **changed):
        """Write the marker of an earlier installer for these files."""
        def digest(name):
            return hashlib.sha256((root / name).read_bytes()).hexdigest()

        data = {"format": "wsl-resource-install-v1", "directory": root.name, "version": version,
                "launcher_sha256": hashlib.sha256(self.tool.read_bytes()).hexdigest(),
                "files": {name: digest(name) for name in files}, **changed}
        marker = root / ".wsl-resource-install.json"
        marker.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
        marker.chmod(0o600)

    def snapshot(self):
        """Every entry of the fixture's folder: inode, mode, links, and what is in it."""
        def entry(path):
            info = path.lstat()
            body = (path.read_bytes() if stat.S_ISREG(info.st_mode) and os.access(path, os.R_OK) else
                    os.readlink(path) if stat.S_ISLNK(info.st_mode) else None)
            return (info.st_ino, info.st_mode, info.st_nlink, body,
                    None if stat.S_ISDIR(info.st_mode) else info.st_mtime_ns)

        return {path: entry(path) for path in self.base.rglob("*")}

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
            from wsl_resource import process_monitor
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
        self.assertEqual(project["scripts"], {"wsl-resource": "wsl_resource.cli:main"})
        self.assertEqual(project["readme"], "DISTRIBUTION_README.md")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual((source / "README.md").read_bytes(),
                         (ROOT / project["readme"]).read_bytes())
        files = {str(p.relative_to(source)): p for p in source.rglob("*") if p.is_file()}
        self.assertEqual({name for name in files if "/" not in name}, {
            "README.md", "DISTRIBUTION_README.md", "install.py", "pyproject.toml", "MANIFEST.sha256"})
        self.assertEqual({name for name in files if name.startswith(("wsl_resource/", "bin/"))},
                         set(install.RUNTIME) | {"bin/delta-resource"})
        self.assertTrue("](docs/BEGINNER_RUNBOOK.md)" in files["README.md"].read_text())
        for name in ("docs/BEGINNER_RUNBOOK.md", "docs/INSTALL_WSL.md", "docs/PROCESSES.md",
                     "docs/RUNBOOK.md", "docs/VALIDATION.md", "examples/agents.toml",
                     "wsl_resource/limit_tests.py", "wsl_resource/_limit_payload.py",
                     "tests/test_limit_tests.py", "tests/test_dashboard_limit_tests.py",
                     "wsl_resource/sampling.py", "tests/test_sampling_backoff.py",
                     "tests/test_history_cache.py", "tests/test_observation_batch.py",
                     "wsl_resource/process_monitor.py", "tests/test_capabilities.py",
                     "tests/test_process_monitor.py", "tests/test_process_cli.py",
                     "tests/test_process_dashboard.py", "tests/test_process_capabilities.py",
                     "wsl_resource/gpu_stream.py", "wsl_resource/session_cache.py"):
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
        for extra in ("README.md", "wsl_resource/extra.py", "wsl_resource/static/extra.js",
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
                self.assertEqual(body, (source / "wsl_resource/static" / path).read_bytes())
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
        extra = [self.prefix / "bin/other", self.prefix / "lib/other", root / "wsl_resource/other"]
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
        code, _, err = self.main("--uninstall")
        self.assertEqual(code, 2)
        self.assertIn("1 controlled job is still running", err)
        self.assertTrue(self.tool.exists())
        code, _, err = self.main("--uninstall", "--ignore-running-jobs")
        self.assertEqual(code, 0)
        self.assertIn("Warning: 1 controlled job is still running", err)
        self.assertFalse(self.tool.exists())

    def test_job_unit_pattern_matches_the_launcher(self):
        from wsl_resource import backend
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
        self.check_upgrade("delta-resource", "0.2.0")

    def test_migrate_with_matching_030_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.3.0")

    def test_migrate_with_matching_040_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.4.0")

    def test_migrate_with_matching_050_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.5.0")

    def test_migrate_with_matching_060_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.6.0", completed=True)

    def test_migrate_with_matching_070_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.7.0", completed=True)

    def test_migrate_with_matching_071_uninstaller(self):
        self.check_upgrade("wsl-resource", "0.7.1", completed=True)

    def test_migrate_with_matching_080_uninstaller(self):
        # The 0.8.0 uninstaller asks the user manager about running jobs; the fixture has none to ask.
        self.check_upgrade("wsl-resource", "0.8.0", completed=True)

    def test_migrate_with_matching_090_uninstaller(self):
        # As for 0.8.0: the 0.9.0 uninstaller has no user manager to ask in the fixture.
        self.check_upgrade("wsl-resource", "0.9.0", completed=True)

    def test_migrate_with_matching_091_uninstaller(self):
        # As for 0.9.0: the 0.9.1 uninstaller has no user manager to ask in the fixture.
        self.check_upgrade("wsl-resource", "0.9.1", completed=True)

    def test_migrate_with_matching_092_uninstaller(self):
        # As for 0.9.1: the 0.9.2 uninstaller has no user manager to ask in the fixture.
        self.check_upgrade("wsl-resource", "0.9.2", completed=True)

    def archive(self, version):
        """The published archive of an earlier release, checked against its digest."""
        filename = f"{'delta' if version == '0.2.0' else 'wsl'}-resource-{version}.tar.gz"
        for directory in (ROOT / "dist", ROOT / f"downloads/v{version}"):
            if (directory / filename).is_file():
                payload = (directory / filename).read_bytes()
                self.assertEqual(hashlib.sha256(payload).hexdigest(), ARCHIVES[version])
                return tarfile.open(fileobj=io.BytesIO(payload))
        self.skipTest(f"Cross-version check needs {filename} in dist/ or downloads/v{version}/")

    def test_table_of_earlier_releases(self):
        # Without the archives: no entry changes by accident. With one name more or less an
        # installation of that release would be refused.
        self.assertEqual({release.version: hashlib.sha256("\n".join(release.files).encode()).hexdigest()[:12]
                          for release in install.EARLIER}, DIGESTS)
        self.assertEqual(install.RELEASES.keys(), {*DIGESTS, VERSION})

    def test_table_of_earlier_releases_is_what_their_installers_had(self):
        # Read from the source text of each published installer. None of them is run.
        for version, directories, files in install.EARLIER:
            with self.subTest(version=version), self.archive(version) as bundle:
                source = bundle.extractfile(f"wsl-resource-{version}/install.py").read().decode()
                constants = {node.targets[0].id: ast.literal_eval(node.value) for node in ast.parse(source).body
                             if isinstance(node, ast.Assign) and node.targets[0].id in (
                                 "VERSION", "RUNTIME", "DIRECTORIES", "MARKER")}
                self.assertEqual(constants, {"VERSION": version, "RUNTIME": files, "MARKER": install.MARKER,
                                             "DIRECTORIES": directories})
        present = {path.name.removeprefix("wsl-resource-").removesuffix(".tar.gz") for pattern in (
            "dist/wsl-resource-*.tar.gz", "downloads/v*/wsl-resource-*.tar.gz") for path in ROOT.glob(pattern)}
        self.assertEqual(present - install.RELEASES.keys(), set(), "a release without an entry")

    def check_upgrade(self, command, version, *, completed=False):
        def contents(directory):
            return {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}

        # The old archive is deliberately not nested inside the new one.
        release = f"{command}-{version}"
        with self.archive(version) as bundle:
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

        before = contents(self.prefix)
        if old_command == self.tool:
            # This installer replaces the other release by itself, and removes it by itself.
            self.assertIn(f"Replaced WSL Resource Monitor {version}.\n", self.installer().stdout)
            self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
            self.assertEqual(list((self.prefix / "lib").iterdir()), [self.generation()])
            self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
            data = json.loads(self.invoke(self.tool, "sessions", "report", "--json").stdout)
            self.assertTrue(data["coverage"]["observation_log"]["present"])
            if completed:
                self.assertEqual(self.invoke(self.tool, "report", job_id).stdout.encode(),
                                 history[job / "REPORT.md"])
            self.assertEqual(contents(old_store), history)
            self.installer("--uninstall")
            self.assertFalse(list((self.prefix / "lib").iterdir()))
            self.installer(source=previous)
            self.assertIn(f"Removed WSL Resource Monitor {version}.\n", self.installer("--uninstall").stdout)
            self.assertFalse(old_command.exists())
            self.assertFalse(list((self.prefix / "lib").iterdir()))
            self.assertEqual(contents(old_store), history)
            self.installer(source=previous)
        else:
            self.installer("--uninstall", codes=(2,))  # 0.2.0 has another command and another marker.
            self.assertEqual(contents(self.prefix), before)
            self.assertTrue(self.installer().stdout.endswith(self.legacy_line()))
            self.assertEqual({path: body for path, body in contents(self.prefix).items() if path in before}, before)
            self.installer("--uninstall")
            self.assertEqual(contents(self.prefix), before)
        # The way every release up to 0.9.2 needed still works: first the matching old uninstaller.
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
        for path in (self.tool, root / install.MARKER, root / "wsl_resource/cli.py"):
            original = path.read_bytes()
            path.write_bytes(original + b"changed")
            for uninstall in (True, False):
                with self.assertRaises(ValueError):
                    install.change(self.prefix, uninstall)
            self.assertEqual(path.read_bytes(), original + b"changed")
            path.write_bytes(original)
        static = root / "wsl_resource/static"
        saved = static.rename(self.base / "saved")
        static.symlink_to(saved)
        self.installer("--uninstall", codes=(2,))
        self.assertTrue((saved / "app.js").is_file())
        self.assertTrue(self.tool.is_file())

    def refused(self, message):
        """Neither replacing nor removing the installation gets past its checks; nothing changes."""
        before = self.snapshot()
        for args in ((), ("--uninstall",)):
            code, out, err = self.main(*args)
            self.assertEqual((code, out), (2, ""), err)
            self.assertRegex(err, message)
            self.assertEqual(self.snapshot(), before)

    def test_installation_without_its_version_file_is_refused_by_its_path(self):
        self.installer()
        root = self.generation()
        (root / "wsl_resource/__init__.py").unlink()
        self.refused(r"No such file or directory: .*/wsl_resource/__init__\.py")
        # Its own folder makes it an installation of this layout, whatever else lies beside it.
        (root / "delta_resource").mkdir(mode=0o700)
        self.refused(r"No such file or directory: .*/wsl_resource/__init__\.py")
        (root / "delta_resource/__init__.py").write_text('__version__ = "0.9.2"\n')
        self.refused(r"No such file or directory: .*/wsl_resource/__init__\.py")

    def test_damaged_folder_of_092_is_refused_as_by_092(self):
        root = self.earlier("0.9.2")
        old, saved, empty = root / "delta_resource", self.base / "saved", self.base / "empty"
        empty.mkdir()
        files = self.contents()
        no_folder = r"Expected a directory without symlinks at .*/delta_resource\n"
        old.rename(saved)
        for damage, message in ((lambda: old.symlink_to(self.base / "absent"), no_folder),
                                (lambda: old.symlink_to(empty), no_folder),
                                (lambda: old.symlink_to(saved), no_folder),
                                (lambda: old.write_text("a file"), no_folder)):
            damage()
            self.refused(message)
            old.unlink()
        saved.rename(old)
        old.chmod(0)
        self.addCleanup(old.chmod, 0o700)
        self.refused(r"Expected a writable installation directory at .*/delta_resource\n")
        old.chmod(0o700)
        self.assertEqual(self.contents(), files)
        (old / "__init__.py").unlink()
        self.refused(r"No such file or directory: .*/delta_resource/__init__\.py")
        self.assertTrue(self.tool.is_file())

    def test_every_earlier_release_is_replaced(self):
        for release in install.EARLIER:
            with self.subTest(version=release.version):
                old = self.earlier(release.version)
                self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), release.version)
                self.state.mkdir(mode=0o700, parents=True)
                (self.state / "index.sqlite3").write_bytes(b"records")
                store = {path: self.snapshot()[path] for path in (self.state, self.state / "index.sqlite3")}
                foreign = [self.prefix / "bin/other", self.prefix / "lib/other"]
                for path in foreign:
                    path.write_text("unrelated")
                code, out, err = self.main()
                self.assertEqual((code, err), (0, ""))
                self.assertRegex(out, f"^Replaced WSL Resource Monitor {re.escape(release.version)}\\.\n"
                                      "A dashboard of .* start it again\\. If a controlled job of .* is still running, "
                                      "it runs to its end, but its record will say outcome unknown and exit 125\\.\n"
                                      f"Installed WSL Resource Monitor {re.escape(VERSION)} at ")
                self.assertFalse(old.exists())
                installed = out[out.index("Installed "):]  # All that a run over its own version says.
                for _ in range(2):  # The second run replaces this installer's own version.
                    root = self.generation()
                    self.assertEqual(set((self.prefix / "lib").iterdir()), {root, foreign[1]})
                    self.assertEqual(set(self.tool.parent.iterdir()), {self.tool, foreign[0]})
                    self.assertEqual({str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()},
                                     {*install.RUNTIME, install.MARKER})
                    self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
                    self.assertEqual(self.main(), (0, installed, ""))
                    self.assertFalse(root.exists())
                result = self.invoke(*self.offline_probe_command("doctor", "--json"), codes=(0, 1))
                self.assertTrue(json.loads(result.stdout)["capabilities"]["dashboard"]["assets_readable"])
                self.assertEqual({path: self.snapshot()[path] for path in store}, store)
                self.assertEqual([path.read_text() for path in foreign], ["unrelated"] * 2)

    def test_every_earlier_release_is_removed(self):
        for release in install.EARLIER:
            with self.subTest(version=release.version):
                self.earlier(release.version)
                cache = self.base / ".cache/wsl-resource/orca-cli"
                cache.mkdir(mode=0o700, parents=True)
                self.state.mkdir(mode=0o700, parents=True)
                (self.state / "index.sqlite3").write_bytes(b"records")
                foreign = [self.prefix / "bin/other", self.prefix / "bin/delta-resource", self.prefix / "lib/other"]
                for path in foreign:
                    path.write_text("unrelated")
                kept = {path: entry for path, entry in self.snapshot().items()
                        if path in foreign or self.state in (path, *path.parents)}
                self.assertEqual(self.main("--uninstall"), (
                    0, f"Removed WSL Resource Monitor {release.version}.\nRemoved {self.tool}. Monitoring records "
                    "preserved.\nRemoved the Orca CLI compile cache.\n", ""))
                self.assertFalse(cache.exists())
                after = self.snapshot()
                self.assertEqual({path: after[path] for path in kept}, kept)
                self.assertEqual({path for path in after if self.prefix in path.parents and path not in kept},
                                 {self.prefix / "bin", self.prefix / "lib", self.state.parent})
                self.refused_uninstall("No installation at ")

    def refused_uninstall(self, message):
        before = self.snapshot()
        code, out, err = self.main("--uninstall")
        self.assertEqual((code, out), (2, ""))
        self.assertRegex(err, message)
        self.assertEqual(self.snapshot(), before)

    def legacy_line(self):
        return (f"Left {self.prefix / 'bin/delta-resource'} alone. If it is Delta Resource 0.2.0, "
                "that release's own uninstaller removes it.\n")

    def test_the_old_command_is_named_and_never_touched(self):
        outside = self.base / "outside"
        outside.write_text("mine")
        path = self.prefix / "bin/delta-resource"

        def unreadable():
            path.write_text("mine")
            path.chmod(0)

        for make in (lambda: path.write_text("mine"), unreadable, path.mkdir, lambda: os.mkfifo(path),
                     lambda: path.symlink_to(outside), lambda: path.symlink_to(self.base / "absent"), None):
            for version in ("0.9.2", None):
                if version:
                    self.earlier(version)
                else:
                    shutil.rmtree(self.prefix)
                    (self.prefix / "bin").mkdir(mode=0o700, parents=True)
                    self.prefix.chmod(0o700)
                if make:
                    make()
                before = {name: self.snapshot().get(name) for name in (path, outside)}
                for _ in range(2):  # Over an earlier release or none, and over its own version.
                    code, out, err = self.main()
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(out.count("delta-resource"), 1 if make else 0)
                    self.assertEqual(out.endswith("dashboard\n" + self.legacy_line()), bool(make))
                code, out, _ = self.main("--uninstall")
                self.assertEqual((code, "delta-resource" in out), (0, False))
                self.assertEqual({name: self.snapshot().get(name) for name in before}, before)

    def test_other_versions_are_refused(self):
        # Whole in itself, with a launcher and a marker that agree, but in no list of this installer.
        for version in ("0.2.0", "0.2.9", "0.9.3", "0.10.1", "0.11.0", "1.0.0", "0.9", "0.9.2.", ".0.9.2", "00.9.2"):
            with self.subTest(version=version):
                self.earlier(version, like="0.9.2")
                self.refused("error: Package and installer versions disagree. "
                             "Use the matching installer for each version.\n$")
                self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), version)
                # Only the folder's name says so: files, launcher and marker fit each other, as 0.9.2.
                root = self.earlier("0.9.2")
                named = root.rename(root.with_name(f"wsl-resource-{version}-abc"))
                self.tool.write_text(self.tool.read_text().replace(root.name, named.name))
                self.mark(named, "0.9.2", install.RELEASES["0.9.2"].files)
                self.refused("Package and installer versions disagree")

    def test_a_file_of_an_earlier_release_that_is_not_as_installed_refuses(self):
        version = "0.9.2"
        outside = self.base / "outside"
        outside.write_text("mine")
        for name in (*install.RELEASES[version].files, install.MARKER):
            root = self.earlier(version)
            path, saved = root / name, self.base / "saved"
            body = path.read_bytes()

            def write(data):
                path.write_bytes(data)
                path.chmod(0o700)

            modified = f"Installation was modified or is unowned at .*/{root.name}\n"
            for damage, message in (
                    (lambda: None, "No such file or directory: "),
                    (lambda: write(body + b"\n"), modified),
                    (lambda: write(b""), "disagree" if name.endswith("/__init__.py") else modified),
                    (lambda: path.symlink_to(outside), "Expected a regular file without links at "),
                    (lambda: path.symlink_to(saved), "Expected a regular file without links at "),
                    (lambda: path.hardlink_to(saved), "Expected a regular file without links at "),
                    (lambda: path.symlink_to(self.base / "absent"), "Expected a regular file without links at "),
                    (lambda: path.mkdir(), "Expected a regular file without links at "),
                    (lambda: os.mkfifo(path), "Expected a regular file without links at "),
                    (lambda: (write(body), path.chmod(0)), "Permission denied: "),
                    (lambda: (write(body), path.chmod(0o620)), "Unsafe installed file at "),
                    (lambda: (write(body), path.chmod(0o602)), "Unsafe installed file at ")):
                with self.subTest(name=name, message=message):
                    path.rename(saved)
                    damage()
                    self.refused(message)
                    if path.is_dir():
                        path.rmdir()
                    path.unlink(missing_ok=True)
                    saved.rename(path)
            self.assertEqual(self.main()[0], 0)  # As installed again: nothing else was refused above.
            self.assertFalse(root.exists())
        self.assertEqual(outside.read_text(), "mine")

    def test_an_earlier_release_whose_parts_disagree_is_refused(self):
        versions = {"0.3.0": "0.4.0", "0.9.1": "0.9.2", "0.9.2": "0.8.0"}  # The first two pairs share a list.
        modified, disagree = "Installation was modified or is unowned at ", "versions disagree"
        for version, other in versions.items():
            files = install.RELEASES[version].files

            def named(name):  # The launcher names this folder, whatever was in it.
                self.tool.write_text(self.tool.read_text().replace(root.name, name))
                return root.rename(root.with_name(name))

            def version_line(text):
                init = root / "delta_resource/__init__.py"
                init.write_text(init.read_text().replace(version, text))

            def both(kind):
                new = root / "wsl_resource"
                if kind == "whole":
                    shutil.copytree(ROOT / "wsl_resource", new)
                else:
                    {"folder": new.mkdir, "file": lambda: new.write_text("mine"),
                     "link": lambda: new.symlink_to("delta_resource"), "fifo": lambda: os.mkfifo(new),
                     "dangling": lambda: new.symlink_to("absent")}[kind]()

            def elsewhere():
                # A whole folder, whose marker fits this launcher, is not the folder it names.
                whole = root.rename(root.with_name(root.name + "_b"))
                self.mark(whole, version, files)
                root.mkdir(mode=0o700)
                shutil.copy2(whole / install.MARKER, root / install.MARKER)

            for what, change, message in (
                    ("the launcher names another release", lambda: named(f"wsl-resource-{other}-abc"), None),
                    ("the same, and the version file agrees with it",
                     lambda: (version_line(other), named(f"wsl-resource-{other}-abc")), None),
                    ("the same, and the marker says so too, for the old folder", lambda: (
                        version_line(other), self.mark(named(f"wsl-resource-{other}-abc"), other, files,
                                                       directory=root.name)), None),
                    ("only the folder's name is another's, and the marker was made for it", lambda: self.mark(
                        named(f"wsl-resource-{other}-abc"), version, files), None),
                    ("the launcher names this release", lambda: named(f"wsl-resource-{VERSION}-abc"), disagree),
                    ("the launcher names a folder that is not there", lambda: self.tool.write_text(
                        self.tool.read_text().replace(root.name, f"wsl-resource-{version}-abc")), "No such file"),
                    ("the launcher starts another folder", lambda: self.tool.write_text(
                        self.tool.read_text().replace(f"/{root.name}/", "/other/")), modified),
                    ("the version file names this release", lambda: version_line(VERSION), disagree),
                    ("the same, and the marker was made for it", lambda: (
                        version_line(VERSION), self.mark(root, VERSION, files)), disagree),
                    ("the marker names another release", lambda: self.mark(root, other, files), modified),
                    ("the marker names another folder", lambda: self.mark(root, version, files, directory="x"), modified),
                    ("the marker lacks a file", lambda: self.mark(root, version, files[:-1]), modified),
                    ("the marker has a file more", lambda: (
                        (root / "extra").write_text("mine"), self.mark(root, version, (*files, "extra"))), modified),
                    ("the marker is empty", lambda: (root / install.MARKER).write_text(""), modified),
                    ("the marker says it in other bytes", lambda: (root / install.MARKER).write_text(json.dumps(
                        json.loads((root / install.MARKER).read_text()))), modified),
                    ("the package has the new name",
                     lambda: (root / "delta_resource").rename(root / "wsl_resource"), disagree),
                    ("the folder is writable by others", lambda: root.chmod(0o770), "writable by others at "),
                    ("its package is gone", lambda: shutil.rmtree(root / "delta_resource"), "No such file"),
                    ("its package cannot be changed", lambda: (root / "delta_resource").chmod(0o500),
                     "Expected a writable installation directory at "),
                    ("its package is writable by others", lambda: (root / "delta_resource").chmod(0o777),
                     "writable by others at "),
                    ("its static folder is", lambda: (root / "delta_resource/static").chmod(0o702), "writable by others"),
                    ("a whole folder that is not the one named", elsewhere, "No such file"),
                    *((f"both packages: {kind}", partial(both, kind), disagree)
                      for kind in ("folder", "file", "fifo", "link", "dangling", "whole"))):
                with self.subTest(version=version, what=what):
                    root = self.earlier(version)
                    change()
                    self.refused(message or f"{disagree}|{modified}|No such file")
                    if (root / "delta_resource").is_dir():
                        (root / "delta_resource").chmod(0o700)  # Or the next one could not clear the prefix.

    def test_a_wrong_entry_in_the_table_only_refuses(self):
        for version in ("0.3.0", "0.9.2"):
            release = install.RELEASES[version]
            files, folders = release.files, release.directories
            for wrong in (files[:-1], files[1:], (*files, "delta_resource/extra.py"), (*files, "../other"),
                          (*files[:-1], "delta_resource/static/other.css"), ()):
                with self.subTest(version=version, files=wrong[-1:]):
                    self.earlier(version)
                    with patch.dict(install.RELEASES, {version: install.Release(version, folders, wrong)}):
                        self.refused("No such file|modified or is unowned")

    def test_what_an_earlier_release_did_not_install_stays(self):
        for version, args in product(("0.3.0", "0.9.2"), ((), ("--uninstall",))):
            outside = self.base / f"outside {version} {args}"
            outside.mkdir()
            (outside / "keep").write_text("mine")
            old = self.earlier(version)
            own = {old / name for name in (*install.RELEASES[version].files, install.MARKER)}
            (old / "delta_resource/static/notes.txt").write_text("mine")
            (old / "delta_resource/cli.pyc").write_text("mine")
            (old / "delta_resource/plugins/deep").mkdir(parents=True)
            (old / "delta_resource/plugins/deep/mine.py").write_text("mine")
            (old / "delta_resource/link").symlink_to(outside)
            (old / "bin/empty").mkdir()
            strangers = {path: body for path, body in self.snapshot().items() if path not in own
                         and self.tool.parent not in path.parents and path != self.tool.parent}
            code, out, _ = self.main(*args)
            self.assertEqual(code, 0)
            self.assertIn(f"\nLeft the folder {old}: it holds files that {version} did not install.\n", out)
            after = self.snapshot()
            self.assertFalse(own & after.keys())
            for path, (inode, mode, links, body, changed) in strangers.items():
                self.assertEqual((after[path][:2], after[path][3:]), ((inode, mode), (body, changed)), path)
            if args:
                self.assertFalse(self.tool.exists())
            else:
                self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)

    def usable(self, old, before):
        """What must hold after any interruption: the launcher starts one whole installation, the old
        one untouched or the new one, and lib/ holds at most one more folder."""
        launcher = self.tool.read_bytes()
        self.assertEqual(self.tool.stat().st_nlink, 1)
        root = self.prefix / "lib" / re.match(rb"#!/bin/sh\n# (\S+)\n", launcher)[1].decode()
        marker = json.loads((root / install.MARKER).read_text())
        self.assertEqual(marker["launcher_sha256"], hashlib.sha256(launcher).hexdigest())
        self.assertEqual(marker["files"], {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                                           for name in install.RELEASES[marker["version"]].files})
        self.assertIn(marker["version"], (VERSION, old.name.split("-")[2]))
        if root == old:
            now = self.snapshot()
            self.assertEqual({path: now.get(path) for path in before}, before)
        self.assertLessEqual(len(set((self.prefix / "lib").iterdir()) - {root}), 1)
        # Ctrl-C right after the staged launcher got its name can leave that one hidden file.
        staged = [path.name for path in self.tool.parent.iterdir() if path != self.tool]
        self.assertTrue(len(staged) <= 1 and all(name.startswith(".wsl-resource-") for name in staged), staged)
        return root

    def test_a_failure_at_every_step_leaves_one_whole_installation(self):
        # Each call that changes the disk fails once, by its place in the run. fchmod comes just
        # before each file is written. One run more than there are calls shows that none is missing.
        version = "0.9.2"
        written, removed = len(install.RUNTIME) + 2, len(install.RELEASES[version].files) + 1
        for name, calls in (("mkdir", 4), ("fchmod", written), ("replace", 1), ("unlink", removed), ("rmdir", 4)):
            real = getattr(os, name)
            for number in range(1, calls + 2):
                old = self.earlier(version)
                before = {path: entry for path, entry in self.snapshot().items() if old in (path, *path.parents)}
                count = 0

                def fail(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == number:
                        raise OSError(errno.EIO, f"injected at {name} {number}")
                    return real(*args, **kwargs)

                with self.subTest(call=name, number=number):
                    with patch.object(os, name, fail):
                        code, _, err = self.main()
                    if number > calls:
                        self.assertEqual((code, count), (0, calls), err)
                        continue
                    self.assertEqual(code, 2)
                    self.assertIn(f"injected at {name} {number}", err)
                    published = self.usable(old, before) != old
                    self.assertEqual(published, name in ("unlink", "rmdir"))
                    if not published:  # Nothing that was staged is left behind.
                        self.assertEqual(list((self.prefix / "lib").iterdir()), [old])
                    self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
                    self.assertEqual(self.main()[0], 0)
                    self.assertNotEqual(self.usable(old, before), old)

    def test_a_failed_removal_deletes_nothing_else(self):
        # The command goes first. Up to then the installation is whole, from then on it has no command.
        version = "0.9.2"
        listed = [*install.RELEASES[version].files, install.MARKER]
        for name, calls in (("unlink", 1 + len(listed)), ("rmdir", 4)):
            real = getattr(os, name)
            for number in range(1, calls + 1):
                old = self.earlier(version)
                before, count = self.snapshot(), 0

                def fail(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == number:
                        raise OSError(errno.EIO, "injected")
                    return real(*args, **kwargs)

                with self.subTest(call=name, number=number):
                    with patch.object(os, name, fail):
                        code, _, err = self.main("--uninstall")
                    self.assertEqual(code, 2)
                    self.assertIn("injected", err)
                    gone = before.keys() - self.snapshot().keys()
                    if name == "unlink":
                        self.assertEqual(gone, set([self.tool, *(old / one for one in listed)][:number - 1]))
                    else:
                        folders = [old / one for one in reversed(install.RELEASES[version].directories)]
                        self.assertEqual(gone, {self.tool, *(old / one for one in listed), *folders[:number - 1]})
                    self.refused_uninstall("No installation at ") if gone else self.usable(old, {})
                    self.assertEqual(self.main()[0], 0)  # And a new installation is always possible.

    def test_an_interrupt_at_every_line_leaves_one_whole_installation(self):
        # Ctrl-C before each line of the functions that change the disk: the first time the line
        # runs, and once more halfway through the times it runs.
        version = "0.3.0"
        watched = {getattr(install, name).__code__ for name in ("change", "publish", "retire", "remove_empty", "mkdir")}

        def run(stop=None):
            seen = {}

            def trace(frame, event, arg):
                if frame.f_code not in watched:
                    return None
                if event == "line":
                    where = frame.f_code.co_name, frame.f_lineno
                    seen[where] = seen.get(where, 0) + 1
                    if stop == (*where, seen[where]):
                        raise KeyboardInterrupt
                return trace

            previous = sys.gettrace()
            with patch.dict(os.environ, self.env, clear=True), patch.object(sys, "stdout", io.StringIO()):
                try:
                    sys.settrace(trace)
                    install.change(self.prefix, False)
                except KeyboardInterrupt:
                    self.assertIsNotNone(stop)
                    return None
                finally:
                    sys.settrace(previous)
            return seen

        def end():  # The end of the installer's process would release what an interrupt left open.
            for descriptor in map(int, os.listdir("/proc/self/fd")):
                with suppress(OSError):
                    if os.readlink(f"/proc/self/fd/{descriptor}").startswith(str(self.prefix)):
                        os.close(descriptor)

        self.earlier(version)
        lines = run()
        self.assertGreater(len(lines), 60)
        stops = {(*where, number) for where, count in lines.items() for number in (1, count // 2 + 1)}
        outcomes = set()
        for stop in sorted(stops):
            with self.subTest(stop=stop):
                old = self.earlier(version)
                before = {path: entry for path, entry in self.snapshot().items() if old in (path, *path.parents)}
                with warnings.catch_warnings(action="ignore", category=ResourceWarning):
                    self.assertIsNone(run(stop))
                end()
                outcomes.add(self.usable(old, before) == old)
                self.assertEqual(self.main()[0], 0)
                self.assertNotEqual(self.usable(old, before), old)
        self.assertEqual(outcomes, {True, False})

    def test_an_installation_that_changes_during_staging_is_left_alone(self):
        publish = install.publish
        for version, other in (("0.9.2", "0.9.1"), ("0.3.0", "0.9.2"), ("0.9.2", VERSION)):
            for what in ("one file", "the launcher"):
                old = self.earlier(version)
                launcher, changed = self.tool.read_bytes(), {}

                def change(prefix, command, files, root):
                    self.assertEqual(root, old)
                    if what == "one file":
                        (old / "delta_resource/cli.py").write_text("changed since the first check")
                    elif other == VERSION:  # Whole again under another name, with nothing removed.
                        publish(prefix, command, files, root)
                    else:
                        self.earlier(other, beside=True)
                    changed.update(self.contents())
                    return publish(prefix, command, files, root)

                with self.subTest(version=version, other=other, what=what), patch.object(install, "publish", change):
                    code, _, err = self.main()
                    self.assertEqual(code, 2)
                    self.assertRegex(err, "changed during staging at " if what != "one file" else "was modified")
                    self.assertEqual(self.contents(), changed)  # Nothing staged stays, nothing is removed.
                    self.assertEqual(self.tool.read_bytes() == launcher, what == "one file")
                    self.assertEqual(len(list((self.prefix / "lib").iterdir())), 1 if what == "one file" else 2)

    def test_only_listed_paths_are_removed_and_the_records_are_never_opened(self):
        # Python itself reports every path it opens, lists, creates, renames or removes.
        probe = textwrap.dedent("""\
            import json, os, runpy, sys
            events, sys.argv = [], sys.argv[1:]
            def hook(event, args):
                if event.partition(".")[0] in ("open", "os", "shutil", "subprocess", "sqlite3"):
                    events.append((event, [str(arg) for arg in args]))
            sys.addaudithook(hook)
            try:
                runpy.run_path(sys.argv[0], run_name="__main__")
            finally:
                log = list(events)
                print("\\n" + json.dumps(log))
            """)
        for version, args in product(("0.3.0", "0.9.2"), ((), ("--uninstall",))):
            with self.subTest(version=version, args=args):
                old = self.earlier(version)
                self.state.mkdir(mode=0o700, parents=True)
                (self.state / "index.sqlite3").write_bytes(b"records")
                (old / "delta_resource/extra.py").write_text("mine")
                (self.prefix / "bin/delta-resource").write_text("mine")
                release = install.RELEASES[version]
                result = self.invoke(*PYTHON, "-c", probe, ROOT / "install.py", "--prefix", self.prefix, *args)
                events = json.loads(result.stdout.splitlines()[-1])
                self.assertEqual([args[0] for event, args in events if event == "os.remove"],
                                 [str(self.tool)] * len(args)
                                 + [str(old / name) for name in (*release.files, install.MARKER)])
                self.assertEqual([args[0] for event, args in events if event == "os.rmdir"],
                                 [*(str(old / name) for name in reversed(release.directories)), str(old)])
                self.assertFalse([event for event, _ in events if event.startswith("shutil.")])
                for untouched in (self.state, self.prefix / "bin/delta-resource"):
                    self.assertFalse([event for event in events if str(untouched) in " ".join(event[1])])

    def test_a_marker_exchanged_after_the_last_check_selects_nothing(self):
        for args, call in (((), "replace"), (("--uninstall",), "unlink")):
            old = self.earlier("0.9.2")
            mine = [old / "delta_resource/mine.py", self.prefix / "bin/other"]
            for path in mine:
                path.write_text("mine")
            real, calls = getattr(os, call), []

            def exchange(*arguments, **options):  # The first such call comes right after the last check.
                real(*arguments, **options)
                calls.append(arguments)
                if len(calls) == 1:
                    (old / install.MARKER).write_text(json.dumps(
                        {"directory": "..", "files": {"delta_resource/mine.py": "", "../../bin/other": ""}}))

            with self.subTest(args=args), patch.object(os, call, exchange):
                self.assertEqual(self.main(*args)[0], 0)
                self.assertEqual([path.read_text() for path in mine], ["mine"] * 2)
                self.assertEqual([path for path in old.rglob("*") if path.is_file()], mine[:1])

    def test_running_jobs_keep_an_earlier_release_until_overridden(self):
        calls = self.fake_manager()
        for version, args in product(("0.3.0", "0.9.2"), ((), ("--uninstall",))):  # 0.3.0 did not check.
            old = self.earlier(version)
            self.answer("".join(UNITS))
            before = {path: entry for path, entry in self.snapshot().items() if path != calls}
            code, out, err = self.main(*args)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("2 controlled jobs are still running, and "
                          f"{'removing' if args else 'replacing'} this installation", err)
            self.assertEqual({path: entry for path, entry in self.snapshot().items() if path != calls}, before)
            code, _, err = self.main(*args, "--ignore-running-jobs")
            self.assertEqual(code, 0)
            self.assertIn("Warning: 2 controlled jobs are still running", err)
            self.assertFalse(old.exists())
            self.assertEqual(self.tool.exists(), not args)

    def test_an_installation_that_changes_during_the_job_check_is_not_removed(self):
        # The user manager may take seconds to answer. What happens to the installation meanwhile counts.
        for version, other in (("0.3.0", "0.9.2"), ("0.9.2", "0.9.1"), (VERSION, "0.9.2")):
            for what in ("one file", "the command names another installation", "the command is gone"):
                with self.subTest(version=version, what=what), ExitStack() as stack:
                    if version == VERSION:
                        shutil.rmtree(self.prefix, ignore_errors=True)
                        self.assertEqual(self.main()[0], 0)
                        root = self.generation()
                    else:
                        root = self.earlier(version)
                    file = root / install.RELEASES[version].directories[1] / "config.py"
                    if what == "one file":  # The stand-in for systemctl does it, while the installer waits.
                        script = self.base / "slow-systemctl"
                        script.write_text(f"#!/bin/sh\necho '# my change' >> {shlex.quote(str(file))}\n")
                        script.chmod(0o700)
                        stack.enter_context(patch.object(install, "SYSTEMCTL", str(script)))
                        stack.enter_context(patch.object(install, "running_jobs", RUNNING_JOBS))
                        expected = self.snapshot()
                        changed = file.read_bytes() + b"# my change\n"
                    else:
                        def meanwhile():
                            if what == "the command is gone":
                                self.tool.unlink()
                            else:
                                self.earlier(other, beside=True)
                            expected.update(self.snapshot())
                            return 0

                        expected = {}
                        stack.enter_context(patch.object(install, "running_jobs", meanwhile))
                    code, out, err = self.main("--uninstall")
                    self.assertEqual((code, out), (2, ""))
                    after = self.snapshot()
                    if what == "one file":
                        self.assertRegex(err, "Installation was modified or is unowned at ")
                        self.assertEqual(after[file][3], changed)
                        self.assertEqual(after.pop(file)[:3], expected.pop(file)[:3])
                    else:
                        self.assertRegex(err, "Installation changed during the check for running jobs at ")
                    self.assertEqual(after, expected)

    def test_two_installers_at_once_over_an_earlier_release(self):
        old = self.earlier("0.9.2")
        lock = os.open(self.prefix, os.O_DIRECTORY)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = [str(part) for part in (*PYTHON, ROOT / "install.py", "--prefix", self.prefix)]
        both = [self.enterContext(subprocess.Popen(command, cwd=self.base, env=self.env, text=True,
                                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)) for _ in range(2)]
        self.addCleanup(fcntl.flock, lock, fcntl.LOCK_UN)  # Before the clean-up waits for them.

        def waits(one):  # It opens the prefix only to lock it, before it looks at the installation.
            with suppress(OSError):
                return str(self.prefix) in map(os.readlink, Path(f"/proc/{one.pid}/fd").iterdir())
            return False

        deadline = time.monotonic() + 20
        while not all(map(waits, both)):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertTrue(old.is_dir())
        fcntl.flock(lock, fcntl.LOCK_UN)
        for one in both:
            out, err = one.communicate(timeout=20)
            self.assertEqual(one.returncode, 0, err)
            self.assertIn(f"Installed WSL Resource Monitor {VERSION}", out)
        self.assertEqual(list((self.prefix / "lib").iterdir()), [self.generation()])
        self.assertEqual(list(self.tool.parent.iterdir()), [self.tool])
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)

    def test_package_under_the_old_name_is_another_version_whatever_it_says(self):
        self.installer()
        root = self.generation()
        init = (root / "wsl_resource").rename(root / "delta_resource") / "__init__.py"
        self.assertIn(f'__version__ = "{VERSION}"', init.read_text().splitlines())
        self.refused("Package and installer versions disagree. Use the matching installer")
        init.write_bytes(b"")
        self.refused("Package and installer versions disagree. Use the matching installer")

    def test_version_file_of_092_passes_the_ownership_checks_first(self):
        root = self.earlier("0.9.2")
        init = root / "delta_resource/__init__.py"
        saved = init.rename(self.base / "saved")
        init.symlink_to(saved)
        self.refused("Expected a regular file without links")
        init.unlink()
        init.hardlink_to(saved)
        self.refused("Expected a regular file without links")
        saved.unlink()
        init.chmod(0o666)
        self.refused("Unsafe installed file")
        init.chmod(0o600)
        lstat = Path.lstat

        def foreign(path):  # another user's file, which a test cannot make
            info = lstat(path)
            return os.stat_result((*info[:4], os.getuid() + 1, *info[5:])) if path == init else info

        with patch.object(Path, "lstat", foreign):
            for uninstall in (False, True):
                with self.assertRaisesRegex(ValueError, "Unsafe installed file"):
                    install.change(self.prefix, uninstall)
        for folder in (root / "delta_resource/static", root / "delta_resource"):
            moved = folder.rename(self.base / "elsewhere")
            folder.symlink_to(moved)
            self.refused("Expected a directory without symlinks")
            folder.unlink()
            moved.rename(folder)
        self.assertEqual(self.main()[0], 0)  # Undamaged again, so it is replaced.
        self.assertFalse(root.exists())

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
        gate = root / "wsl_resource/_gate.py"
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
        asset = source / "wsl_resource/static/app.js"
        asset.unlink()
        asset.symlink_to(ROOT / "wsl_resource/static/app.js")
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
