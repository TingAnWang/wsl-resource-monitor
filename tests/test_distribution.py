"""Offline release checks. No system packages, user install or service launches."""

import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import tomllib
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import install


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.2.0"
NAME = f"delta-resource-{VERSION}"
PYTHON = (sys.executable, "-I", "-S", "-B")


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefix = self.base / "user's private tools"
        self.tool = self.prefix / "bin/delta-resource"
        self.state = self.prefix / "state/delta-resource"
        # Neither cwd nor PYTHONPATH can supply the installed package.
        (self.base / "delta_resource.py").write_text("raise AssertionError('wrong package')")
        self.env = dict(os.environ, PYTHONPATH=str(self.base), DELTA_RESOURCE_STATE_DIR=str(self.state),
                        ORCA_CLI_COMMAND=str(self.base / "absent"))

    def invoke(self, *cmd, codes=(0,)):
        result = subprocess.run(cmd, cwd=self.base, env=self.env, capture_output=True,
                                text=True, timeout=20)
        self.assertIn(result.returncode, codes, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def installer(self, *args, source=ROOT, codes=(0,)):
        return self.invoke(*PYTHON, source / "install.py", "--prefix", self.prefix, *args, codes=codes)

    def generation(self):
        root, = (self.prefix / "lib").glob(f"delta-resource-{VERSION}-*")
        return root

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
        self.assertEqual(project["readme"], "DISTRIBUTION_README.md")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual((source / "README.md").read_bytes(),
                         (ROOT / project["readme"]).read_bytes())
        files = {str(p.relative_to(source)): p for p in source.rglob("*") if p.is_file()}
        self.assertEqual({name for name in files if "/" not in name}, {
            "README.md", "DISTRIBUTION_README.md", "install.py", "pyproject.toml", "MANIFEST.sha256"})
        self.assertEqual({name for name in files if name.startswith(("delta_resource/", "bin/"))},
                         set(install.RUNTIME))
        self.assertIn("docs/INSTALL_WSL.md", files)
        self.assertIn("tests/test_capabilities.py", files)
        for name in files.keys() - set(install.RUNTIME):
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
        self.assertEqual(self.invoke(source / "bin/delta-resource", "--version").stdout.strip(), VERSION)
        # Exercise the same allowlist after extraction, including lookalikes in public folders.
        for extra in ("README.md", "delta_resource/extra.py", "delta_resource/static/extra.js",
                      "docs/PRIVATE.md", "tests/test_extra.py", "evidence/raw.json", ".env"):
            path = source / extra
            path.parent.mkdir(exist_ok=True)
            path.write_text("local only")
        rebuilt = self.base / "rebuilt"
        self.invoke(*PYTHON, source / "scripts/build_release.py", "--output-dir", rebuilt)
        self.assertEqual((rebuilt / bundle.name).read_bytes(), bundle.read_bytes())

    def test_install_moved_source_and_prefix_real_commands_and_assets(self):
        source = self.extract().rename(self.base / "extracted release")
        output = self.installer(source=source).stdout
        for cmd in ("doctor", "dashboard"):
            self.assertIn(f"{shlex.quote(str(self.tool))} {cmd}", output.splitlines())
        source = source.rename(self.base / "source removed from original path")
        self.prefix = self.prefix.rename(self.base / "moved installation")
        self.tool = self.prefix / "bin/delta-resource"
        self.state = self.prefix / "state/delta-resource"
        self.env["DELTA_RESOURCE_STATE_DIR"] = str(self.state)
        self.assertEqual(self.invoke(self.tool, "--version").stdout.strip(), VERSION)
        result = self.invoke(self.tool, "doctor", "--json", codes=(0, 1))
        data = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if data["preflight_ok"] else 1)
        self.assertTrue(data["capabilities"]["dashboard"]["assets_readable"])
        self.assertTrue(data["capabilities"]["controlled_jobs"]["helper_supported"])
        self.assertFalse(self.state.exists())
        self.check_dashboard(source)
        self.installer("--uninstall", source=source)
        self.assertFalse(self.tool.exists())
        self.assertFalse(list((self.prefix / "lib").iterdir()))

    def check_dashboard(self, source):
        proc = subprocess.Popen([self.tool, "dashboard", "--port", "0"], env=self.env,
                                cwd=self.base, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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
            auth = {"Authorization": "Bearer " + url.fragment.removeprefix("token=")}
            frame = json.loads(request("/api/snapshot", headers=auth))
            self.assertEqual(frame["schema"], "delta-resource/dashboard-v1")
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
        for path in extra:
            path.write_text("unrelated")
        self.installer("--uninstall")
        self.assertEqual({p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}, history)
        self.assertEqual([p.read_text() for p in extra], ["unrelated"] * len(extra))
        self.assertFalse(self.tool.exists())
        self.assertFalse((root / install.MARKER).exists())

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
        change.assert_called_once_with(Path.home() / ".local", False)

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
        alias = self.tool.parent / ".delta-resource-unrelated"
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
            if Path(path).name.startswith(".delta-resource-") and self.tool.exists():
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
