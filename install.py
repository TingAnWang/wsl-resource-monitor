"""Offline per-user installation of WSL Resource Monitor. Requires only Linux and Python 3.12+."""

import sys

if sys.version_info < (3, 12):
    raise SystemExit("WSL Resource Monitor requires Python 3.12 or newer.")
if sys.platform != "linux":
    raise SystemExit("Run the installer on Linux inside WSL 2.")

import argparse
from contextlib import ExitStack
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from typing import NamedTuple


VERSION = "0.10.0"
SOURCE = Path(__file__).absolute().parent
RUNTIME = (
    "bin/wsl-resource",
    "wsl_resource/__init__.py",
    "wsl_resource/__main__.py",
    "wsl_resource/_gate.py",
    "wsl_resource/_limit_payload.py",
    "wsl_resource/agent_evidence.py",
    "wsl_resource/agent_state.py",
    "wsl_resource/alerts.py",
    "wsl_resource/backend.py",
    "wsl_resource/capabilities.py",
    "wsl_resource/cli.py",
    "wsl_resource/config.py",
    "wsl_resource/dashboard.py",
    "wsl_resource/gpu_stream.py",
    "wsl_resource/limit_tests.py",
    "wsl_resource/local_sessions.py",
    "wsl_resource/monitor.py",
    "wsl_resource/process_monitor.py",
    "wsl_resource/records.py",
    "wsl_resource/runner.py",
    "wsl_resource/sampling.py",
    "wsl_resource/session_cache.py",
    "wsl_resource/session_identity.py",
    "wsl_resource/session_monitor.py",
    "wsl_resource/session_records.py",
    "wsl_resource/session_sources.py",
    "wsl_resource/static/app.js",
    "wsl_resource/static/index.html",
    "wsl_resource/static/style.css",
)
DIRECTORIES = ("bin", "wsl_resource", "wsl_resource/static")
MARKER = ".wsl-resource-install.json"
# What each earlier release installed: the RUNTIME of that release's own install.py, copied line by
# line. Releases with the same list share it. An installation is compared with the list of the release
# that its folder's name gives, and nothing but the names on that list is deleted. The marker proves
# those names: with one more or one less, the installation is refused. It proves neither the folders of
# an entry nor that a name stands only once. Such a mistake is not refused: a folder left out is never
# checked, one too many can be removed, and a name given twice stops the removal halfway. The test
# test_an_entry_names_each_file_once_and_exactly_the_folders_of_its_files guards against all three.
FILES_030 = (
    "bin/wsl-resource",
    "delta_resource/__init__.py",
    "delta_resource/__main__.py",
    "delta_resource/_gate.py",
    "delta_resource/backend.py",
    "delta_resource/capabilities.py",
    "delta_resource/cli.py",
    "delta_resource/config.py",
    "delta_resource/dashboard.py",
    "delta_resource/monitor.py",
    "delta_resource/process_monitor.py",
    "delta_resource/records.py",
    "delta_resource/runner.py",
    "delta_resource/session_identity.py",
    "delta_resource/session_monitor.py",
    "delta_resource/session_records.py",
    "delta_resource/static/app.js",
    "delta_resource/static/index.html",
    "delta_resource/static/style.css",
)
FILES_050 = (
    "bin/wsl-resource",
    "delta_resource/__init__.py",
    "delta_resource/__main__.py",
    "delta_resource/_gate.py",
    "delta_resource/_limit_payload.py",
    "delta_resource/backend.py",
    "delta_resource/capabilities.py",
    "delta_resource/cli.py",
    "delta_resource/config.py",
    "delta_resource/dashboard.py",
    "delta_resource/limit_tests.py",
    "delta_resource/monitor.py",
    "delta_resource/process_monitor.py",
    "delta_resource/records.py",
    "delta_resource/runner.py",
    "delta_resource/session_identity.py",
    "delta_resource/session_monitor.py",
    "delta_resource/session_records.py",
    "delta_resource/static/app.js",
    "delta_resource/static/index.html",
    "delta_resource/static/style.css",
)
FILES_070 = (
    "bin/wsl-resource",
    "delta_resource/__init__.py",
    "delta_resource/__main__.py",
    "delta_resource/_gate.py",
    "delta_resource/_limit_payload.py",
    "delta_resource/backend.py",
    "delta_resource/capabilities.py",
    "delta_resource/cli.py",
    "delta_resource/config.py",
    "delta_resource/dashboard.py",
    "delta_resource/limit_tests.py",
    "delta_resource/monitor.py",
    "delta_resource/process_monitor.py",
    "delta_resource/records.py",
    "delta_resource/runner.py",
    "delta_resource/sampling.py",
    "delta_resource/session_identity.py",
    "delta_resource/session_monitor.py",
    "delta_resource/session_records.py",
    "delta_resource/static/app.js",
    "delta_resource/static/index.html",
    "delta_resource/static/style.css",
)
FILES_080 = (
    "bin/wsl-resource",
    "delta_resource/__init__.py",
    "delta_resource/__main__.py",
    "delta_resource/_gate.py",
    "delta_resource/_limit_payload.py",
    "delta_resource/backend.py",
    "delta_resource/capabilities.py",
    "delta_resource/cli.py",
    "delta_resource/config.py",
    "delta_resource/dashboard.py",
    "delta_resource/gpu_stream.py",
    "delta_resource/limit_tests.py",
    "delta_resource/monitor.py",
    "delta_resource/process_monitor.py",
    "delta_resource/records.py",
    "delta_resource/runner.py",
    "delta_resource/sampling.py",
    "delta_resource/session_cache.py",
    "delta_resource/session_identity.py",
    "delta_resource/session_monitor.py",
    "delta_resource/session_records.py",
    "delta_resource/static/app.js",
    "delta_resource/static/index.html",
    "delta_resource/static/style.css",
)
FILES_090 = (
    "bin/wsl-resource",
    "delta_resource/__init__.py",
    "delta_resource/__main__.py",
    "delta_resource/_gate.py",
    "delta_resource/_limit_payload.py",
    "delta_resource/agent_evidence.py",
    "delta_resource/backend.py",
    "delta_resource/capabilities.py",
    "delta_resource/cli.py",
    "delta_resource/config.py",
    "delta_resource/dashboard.py",
    "delta_resource/gpu_stream.py",
    "delta_resource/limit_tests.py",
    "delta_resource/local_sessions.py",
    "delta_resource/monitor.py",
    "delta_resource/process_monitor.py",
    "delta_resource/records.py",
    "delta_resource/runner.py",
    "delta_resource/sampling.py",
    "delta_resource/session_cache.py",
    "delta_resource/session_identity.py",
    "delta_resource/session_monitor.py",
    "delta_resource/session_records.py",
    "delta_resource/session_sources.py",
    "delta_resource/static/app.js",
    "delta_resource/static/index.html",
    "delta_resource/static/style.css",
)
EARLIER_DIRECTORIES = ("bin", "delta_resource", "delta_resource/static")
SYSTEMCTL = "/usr/bin/systemctl"
# Controlled-job units as wsl_resource.backend names them. Until a unit has
# run its post-stop step, it needs the gate helper of the installation that
# launched it, and its launcher keeps running from the same files.
JOB_UNIT = re.compile(r"delta-resource-[0-9a-f]{32}\.service")
IGNORE_JOBS = "--ignore-running-jobs"
DISAGREE = "Package and installer versions disagree. Use the matching installer for each version."


class Release(NamedTuple):
    """What one release installs under lib/. The second of its directories is its package."""

    version: str
    directories: tuple
    files: tuple


THIS = Release(VERSION, DIRECTORIES, RUNTIME)
# A new release adds the one before it, with that release's own DIRECTORIES and RUNTIME.
EARLIER = (
    Release("0.3.0", EARLIER_DIRECTORIES, FILES_030),
    Release("0.4.0", EARLIER_DIRECTORIES, FILES_030),
    Release("0.5.0", EARLIER_DIRECTORIES, FILES_050),
    Release("0.6.0", EARLIER_DIRECTORIES, FILES_050),
    Release("0.7.0", EARLIER_DIRECTORIES, FILES_070),
    Release("0.7.1", EARLIER_DIRECTORIES, FILES_070),
    Release("0.8.0", EARLIER_DIRECTORIES, FILES_080),
    Release("0.9.0", EARLIER_DIRECTORIES, FILES_090),
    Release("0.9.1", EARLIER_DIRECTORIES, FILES_090),
    Release("0.9.2", EARLIER_DIRECTORIES, FILES_090),
)
RELEASES = {release.version: release for release in (*EARLIER, THIS)}


class RunningJobs(ValueError):
    """Live controlled jobs would lose their result if the installation changed now."""


def check_directory(path, *, owned=False, source=False):
    """Check each existing component before descending, including dangling links."""
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Expected a directory without symlinks at {part}")
        # A trusted, extracted source tree can inherit a group-writable umask.
        # Destination checks apply to every component of the installation path.
        if source:
            continue
        private = owned and part == path
        if info.st_uid not in (0, os.getuid()) or (private and info.st_uid != os.getuid()):
            raise ValueError(f"Unexpected directory owner at {part}")
        # Allow a root-owned sticky ancestor such as /tmp.
        if info.st_mode & 0o022 and (private or info.st_uid or not info.st_mode & stat.S_ISVTX):
            raise ValueError(f"Refusing a directory writable by others at {part}")
        if private and not os.access(part, os.W_OK | os.X_OK):
            raise ValueError(f"Expected a writable installation directory at {part}")
    return True


def read_file(path, *, owned=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Expected a regular file without links at {path}")
    if owned and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError(f"Unsafe installed file at {path}")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError(f"File changed during inspection at {path}")
        return stream.read()


def runtime(root, release=THIS, *, owned=False):
    for directory in release.directories:
        check_directory(root / directory, owned=owned, source=not owned)
    files = {}
    for name in release.files:
        files[name] = read_file(root / name, owned=owned)
        if name == f"{release.directories[1]}/__init__.py" and (
                f'__version__ = "{release.version}"'.encode() not in files[name].splitlines()):
            raise ValueError(DISAGREE)
    return files


def manifest(root, files, launcher, release=THIS):
    data = {
        "format": "wsl-resource-install-v1",
        "directory": root.name,
        "version": release.version,
        "launcher_sha256": hashlib.sha256(launcher).hexdigest(),
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
    }
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()


def installed_release(root):
    """The release whose installer made the folder ROOT: what is checked there, and what is removed.

    The folder's name alone decides, so the same folder always means the same release. Nothing in
    the folder has a say in it.
    """
    match = re.fullmatch(r"wsl-resource-([0-9.]+)-[a-z0-9_]+", root.name)
    release = RELEASES.get(match[1]) if match else None
    if release is None:
        raise ValueError(DISAGREE)
    return release


def check_package(root, release):
    """Refuse a folder with the package folder of another release than its name says."""
    old, new = EARLIER_DIRECTORIES[1], DIRECTORIES[1]
    if release.directories[1] == old:
        mixed = os.path.lexists(root / new)
    else:  # A stray folder under the old name, beside the package, is nobody's. It stays.
        mixed = os.path.lexists(root / old) and not os.path.lexists(root / new)
    if mixed:
        raise ValueError(DISAGREE)


def existing_install(prefix, command):
    try:
        launcher = read_file(command, owned=True)
    except FileNotFoundError:
        return None
    match = re.match(rb"#!/bin/sh\n# (wsl-resource-[0-9.]+-[a-z0-9_]+)\n", launcher)
    if not match:
        raise ValueError(f"Unrecognized command at {command}")
    root = prefix / "lib" / match[1].decode("ascii")
    release = installed_release(root)
    check_directory(root, owned=True)
    check_package(root, release)
    # Recompute from fixed paths. Never take deletion targets from a manifest.
    expected = manifest(root, runtime(root, release, owned=True), launcher, release)
    if read_file(root / MARKER, owned=True) != expected:
        raise ValueError(f"Installation was modified or is unowned at {root}")
    return root


def remove_empty(path):
    try:
        path.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        if error.errno != errno.ENOTEMPTY:
            raise


def retire(root):
    """Remove what the release of the verified folder ROOT put there, and its folders if they are empty."""
    release = installed_release(root)
    for name in (*release.files, MARKER):
        (root / name).unlink()
    for name in reversed(release.directories):
        remove_empty(root / name)
    remove_empty(root)


def mkdir(path, rollback):
    path.mkdir(mode=0o700)
    rollback.callback(remove_empty, path)


def published(command, staged):
    """Check the public name itself without following a competing symlink."""
    try:
        return os.path.samestat(command.lstat(), staged)
    except FileNotFoundError:
        return False


def publish(prefix, command, files, old):
    # Each generation is immutable. The one public entry point is the commit.
    with ExitStack() as handles, ExitStack() as rollback:
        for directory in (prefix / "bin", prefix / "lib"):
            if not check_directory(directory, owned=True):
                mkdir(directory, rollback)
        root = Path(tempfile.mkdtemp(dir=prefix / "lib", prefix=f"wsl-resource-{VERSION}-"))
        rollback.callback(remove_empty, root)
        for name in DIRECTORIES:
            mkdir(root / name, rollback)
        launcher = (
            f"#!/bin/sh\n# {root.name}\n"
            f'exec {shlex.quote(sys.executable)} -I -S -B '
            f'"${{0%/*}}/../lib/{root.name}/bin/wsl-resource" "$@"\n'
        ).encode()
        for name, data in {**files, MARKER: manifest(root, files, launcher)}.items():
            path = root / name
            with path.open("xb") as stream:
                rollback.callback(path.unlink)
                os.fchmod(stream.fileno(), 0o700 if name == "bin/wsl-resource" else 0o600)
                stream.write(data)
        if old:
            fd, tmp = tempfile.mkstemp(dir=command.parent, prefix=".wsl-resource-")
            rollback.callback(os.unlink, tmp)
        else:
            # Stage without a name. A failed unlink after linking a named file
            # would leave two aliases that our ownership checks rightly refuse.
            directory_fd = os.open(command.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            handles.callback(os.close, directory_fd)
            try:
                fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o700, dir_fd=directory_fd)
            except (AttributeError, OSError) as error:
                raise ValueError(f"Cannot stage an anonymous file in {command.parent} "
                                 f"(Linux O_TMPFILE required): {error}") from error
        with os.fdopen(fd, "wb") as stream:
            stream.write(launcher)
            os.fchmod(fd, 0o700)
            staged = os.fstat(fd)
            if not old:
                # Hold a read-only reference so the writer closes before exec.
                ready = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY)
                handles.callback(os.close, ready)
        # The same folder is also the same release: see installed_release().
        if old and existing_install(prefix, command) != old:
            raise ValueError(f"Installation changed during staging at {command}")
        try:
            if old:
                os.replace(tmp, command)
            else:
                # linkat follows only our kernel descriptor reference. The destination
                # must be absent. Its first and only name is the public command.
                os.link(f"/proc/self/fd/{ready}", command.name, dst_dir_fd=directory_fd,
                        follow_symlinks=True)
            rollback.pop_all()
        except BaseException:
            # SIGINT can arrive after the syscall succeeds but before Python
            # disarms rollback. Detach first so an inconclusive stat also keeps
            # the runtime. Only roll back a known unpublished candidate.
            pending = rollback.pop_all()
            if not published(command, staged):
                pending.close()
            elif old:
                retire(old)
            raise


def compile_cache():
    """The dashboard's Node compile cache for the Orca CLI. It is rebuilt on demand."""
    base = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
    return base / "wsl-resource/orca-cli"


def remove_cache(path):
    """Remove the dashboard's compile cache at path, <base>/wsl-resource/orca-cli.

    The base must be this user's and not writable by others, as the dashboard
    requires. Both levels below it must be real directories this user owns. All
    checks and the removal go through descriptors of the checked directories, so
    a path swapped after a check cannot redirect the removal.
    """
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        base = os.open(path.parent.parent, os.O_RDONLY | os.O_DIRECTORY)  # a linked ~/.cache is fine
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(base)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError(f"Kept the compile cache below {path.parent.parent}, which others can change")
        try:
            parent = os.open(path.parent.name, nofollow, dir_fd=base)
        except FileNotFoundError:
            return False
        except OSError as error:
            if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            raise ValueError(f"Kept an unexpected entry at {path.parent}") from None
        try:
            if os.fstat(parent).st_uid != os.getuid():
                raise ValueError(f"Kept an unexpected entry at {path.parent}")
            try:
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError(f"Kept an unexpected entry at {path}")
            # Descriptor-based on Linux: it never follows a link, at the top or in the tree.
            shutil.rmtree(path.name, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            os.rmdir(path.parent.name, dir_fd=base)
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.ENOENT, errno.ENOTDIR):
                raise
        return True
    finally:
        os.close(base)


def running_jobs():
    """Count this user's controlled-job units that are not inactive, or None if unknown.

    Units of every installation count: their names do not say which files
    they use. None means the user manager could not be asked or gave an
    answer this function does not understand.
    """
    try:
        result = subprocess.run(
            [SYSTEMCTL, "--user", "--no-pager", "--plain", "--no-legend", "--full",
             "list-units", "--all", "--type=service", "--", "delta-resource-*.service"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
        if result.returncode or len(result.stdout) > 1 << 20:
            return None
        lines = result.stdout.decode("utf-8").splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    units = set()
    for line in lines:
        fields = line.split()
        if fields and fields[0] in ("●", "*"):  # A marker some versions print before a unit.
            del fields[0]
        if not fields:
            continue
        # UNIT LOAD ACTIVE SUB DESCRIPTION
        if len(fields) < 4 or not JOB_UNIT.fullmatch(fields[0]):
            return None
        if fields[2] not in ("inactive", "failed"):
            units.add(fields[0])
    return len(units)


def check_jobs(uninstall, ignore):
    """Refuse to remove program files that live controlled jobs still need."""
    action = "removing" if uninstall else "replacing"
    count = running_jobs()
    if count is None:
        print("Could not check for running controlled jobs: the systemd user manager did not "
              f"answer. Continuing with {action} the installation. A controlled job still running "
              "from it would end with outcome unknown.", file=sys.stderr)
        return
    if not count:
        return
    one = count == 1
    jobs = "1 controlled job is" if one else f"{count} controlled jobs are"
    them = "it" if one else "them"
    effect = (f"{'It' if one else 'Each'} keeps running, but systemd cannot start its post-stop step "
              "once the files are gone, so it ends with outcome unknown and exit 125, and its own "
              "exit code is lost.")
    if ignore:
        print(f"Warning: {jobs} still running. Continuing because of {IGNORE_JOBS}. {effect}",
              file=sys.stderr)
        return
    raise RunningJobs(
        f"{jobs} still running, and {action} this installation now would delete files that "
        f"{'it uses' if one else 'they use'}. {effect} Wait for {them} to finish, or stop {them} "
        f"with 'wsl-resource stop JOB_ID' ('wsl-resource status' lists job IDs), then run the "
        f"installer again. To accept the loss and continue, add {IGNORE_JOBS}.")


def report_earlier(root, uninstall):
    """Say which earlier release is gone, and what a program that still runs from its files does."""
    version = installed_release(root).version
    print(f"{'Removed' if uninstall else 'Replaced'} WSL Resource Monitor {version}.")
    if os.path.lexists(root):
        print(f"Left the folder {root}: it holds files that {version} did not install.")
    if not uninstall:
        # The dashboard reads its page once, when it starts. A job needs its gate helper once more, at its end.
        print(f"A dashboard of {version} that is still running keeps showing {version}: stop it with Ctrl-C and start "
              f"it again. If a controlled job of {version} is still running, it runs to its end, but its record "
              "will say outcome unknown and exit 125.")


def change(prefix, uninstall, *, ignore_jobs=False):
    if prefix.anchor != "/" or prefix == Path("/") or ".." in prefix.parts:
        raise ValueError("Use an absolute per-user prefix without '..' components")
    for path in (str(prefix), sys.executable):
        if not path.isprintable() or any(c in path for c in '"%$\\'):
            raise ValueError(f"Unsupported character in Python or installation path {path!r}")
    if not os.path.isabs(sys.executable) or not os.access(sys.executable, os.X_OK):
        raise ValueError("A persistent executable Python interpreter is required")
    if re.match(r"^/mnt/[a-zA-Z](/|$)", str(prefix)):
        raise ValueError("Use the Linux filesystem for the installation prefix")
    files = None if uninstall else runtime(SOURCE)
    command = prefix / "bin/wsl-resource"
    with ExitStack() as rollback, ExitStack() as lock:
        present = check_directory(prefix, owned=True)
        if not uninstall:
            check_directory(command.parent, owned=True)
            mount = next(parent for parent in command.parents if parent.exists())
            if os.statvfs(mount).f_flag & (os.ST_NOEXEC | os.ST_RDONLY):
                raise ValueError(f"Choose a writable filesystem that permits execution instead of {mount}")
        if not present:
            if uninstall:
                raise ValueError(f"No installation at {prefix}")
            for directory in (*reversed(prefix.parents), prefix):
                if not check_directory(directory, owned=directory == prefix):
                    mkdir(directory, rollback)
        fd = os.open(prefix, os.O_DIRECTORY | os.O_NOFOLLOW)
        lock.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        for directory in (prefix / "bin", prefix / "lib"):
            check_directory(directory, owned=True)
        old = existing_install(prefix, command)
        if uninstall and old is None:
            raise ValueError(f"No installation at {prefix}")
        if old is not None:
            # Only a replacement or removal deletes files a running job may use.
            check_jobs(uninstall, ignore_jobs)
        if uninstall:
            # The user manager may have taken seconds to answer. Check again, as publish() does.
            if existing_install(prefix, command) != old:
                raise ValueError(f"Installation changed during the check for running jobs at {command}")
            command.unlink()
        else:
            publish(prefix, command, files, old)
        rollback.pop_all()
        if old:
            retire(old)
    if old and installed_release(old) is not THIS:
        report_earlier(old, uninstall)
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--prefix", type=Path, default=Path.home() / ".local",
                        help="absolute per-user Linux path (default ~/.local)")
    parser.add_argument("--uninstall", action="store_true",
                        help="remove verified program files and the Orca CLI compile cache, "
                             "preserving monitoring records")
    parser.add_argument(IGNORE_JOBS, action="store_true",
                        help="replace or remove the installation even while controlled jobs run; "
                             "those jobs then end as failed with outcome unknown")
    args = parser.parse_args()
    try:
        command = change(args.prefix, args.uninstall, ignore_jobs=args.ignore_running_jobs)
    except KeyboardInterrupt:
        parser.exit(130, f"Installer interrupted. Check {args.prefix / 'bin/wsl-resource'} "
                         "before retrying.\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.uninstall:
        print(f"Removed {command}. Monitoring records preserved.")
        try:
            if remove_cache(compile_cache()):
                print("Removed the Orca CLI compile cache.")
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Kept the Orca CLI compile cache: {error}", file=sys.stderr)
    else:
        quoted = shlex.quote(str(command))
        print(f"Installed WSL Resource Monitor {VERSION} at {command}")
        print(f"{quoted} doctor")
        print(f"{quoted} dashboard")
        legacy = command.with_name("delta-resource")
        if os.path.lexists(legacy):
            print(f"Left {legacy} alone. If it is Delta Resource 0.2.0, that release's own uninstaller removes it.")


if __name__ == "__main__":
    main()
