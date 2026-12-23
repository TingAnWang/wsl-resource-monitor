"""Build a reproducible offline source bundle from reviewed paths only."""

import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path
import posixpath
import re
import sys
import tarfile
import tempfile
import tomllib

ROOT = Path(__file__).absolute().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
import install


NAME = f"wsl-resource-{install.VERSION}"
PUBLIC = (
    "DISTRIBUTION_README.md",
    "install.py",
    "pyproject.toml",
    "scripts/build_release.py",
    "bin/delta-resource",
    "docs/BEGINNER_RUNBOOK.md",
    "docs/DASHBOARD.md",
    "docs/DASHBOARD_API.md",
    "docs/INSTALL_WSL.md",
    "docs/MONITOR.md",
    "docs/PROCESSES.md",
    "docs/RECORDS.md",
    "docs/RUNBOOK.md",
    "docs/SESSIONS.md",
    "docs/SESSION_OBSERVATIONS.md",
    "docs/SESSION_RECORDS.md",
    "docs/VALIDATION.md",
    "examples/agents.toml",
    "tests/test_agent_evidence.py",
    "tests/test_agent_state.py",
    "tests/test_alerts.py",
    "tests/test_capabilities.py",
    "tests/test_census_recognised.py",
    "tests/test_controller_locking.py",
    "tests/test_core.py",
    "tests/test_core_recovery.py",
    "tests/test_dashboard.py",
    "tests/test_dashboard_compat.js",
    "tests/test_dashboard_frontend.js",
    "tests/test_dashboard_frontend.py",
    "tests/test_dashboard_idle.py",
    "tests/test_dashboard_limit_tests.py",
    "tests/test_dashboard_review.py",
    "tests/test_dashboard_statuses.py",
    "tests/test_distribution.py",
    "tests/test_gate.py",
    "tests/test_gpu_stream.py",
    "tests/test_history_cache.py",
    "tests/test_hotpath_equivalence.py",
    "tests/test_limit_tests.py",
    "tests/test_local_sessions.py",
    "tests/test_manager_queries.py",
    "tests/test_monitor.py",
    "tests/test_observation_batch.py",
    "tests/test_process_capabilities.py",
    "tests/test_process_cli.py",
    "tests/test_process_dashboard.py",
    "tests/test_process_monitor.py",
    "tests/test_process_review.py",
    "tests/test_records.py",
    "tests/test_sampling_backoff.py",
    "tests/test_scenarios.py",
    "tests/test_session_cache.py",
    "tests/test_session_cli.py",
    "tests/test_session_dashboard.py",
    "tests/test_session_monitor.py",
    "tests/test_session_record_compat.py",
    "tests/test_session_records.py",
    "tests/test_session_review.py",
    "tests/test_session_sources.py",
    "tests/test_supervision.py",
)


def collect():
    files = install.runtime(ROOT)
    for name in PUBLIC:
        path = ROOT / name
        install.check_directory(path.parent, source=True)
        files[name] = install.read_file(path)
    project = tomllib.loads(files["pyproject.toml"].decode())["project"]
    if (project["name"], project["version"], project["readme"]) != (
            "wsl-resource", install.VERSION, "DISTRIBUTION_README.md"):
        raise ValueError("Public package metadata disagrees with the installer")
    if project.get("scripts") != {"wsl-resource": "wsl_resource.cli:main"}:
        raise ValueError("The public command must invoke wsl_resource.cli:main")
    files["README.md"] = files["DISTRIBUTION_README.md"]
    for name, data in files.items():
        if name.endswith(".md"):
            for link in re.findall(r"\]\(([^)]+)\)", data.decode()):
                target = link.partition("#")[0]
                if target and not target.startswith(("https://", "http://")):
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                    if path not in files:
                        raise ValueError(f"Missing local document link in {name}: {link}")
    return files


def checksums(files, prefix=""):
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {prefix}{name}\n"
                   for name, data in sorted(files.items())).encode()


def archive(files):
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed:
        with tarfile.open(mode="w", fileobj=compressed, format=tarfile.USTAR_FORMAT) as tar:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(f"{NAME}/{name}")
                info.size = len(data)
                info.mode = 0o755 if name in ("bin/wsl-resource", "bin/delta-resource") else 0o644
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def build(output):
    files = collect()
    files["MANIFEST.sha256"] = checksums(files)
    bundle = f"{NAME}.tar.gz"
    data = archive(files)
    artifacts = {
        bundle: data,
        f"{bundle}.sha256": checksums({bundle: data}),
        f"{NAME}.manifest.sha256": checksums(files, prefix=f"{NAME}/"),
    }
    if not install.check_directory(output, owned=True):
        output.mkdir(parents=True, mode=0o755)
    for name in artifacts:
        try:
            install.read_file(output / name, owned=True)
        except FileNotFoundError:
            pass
    with tempfile.TemporaryDirectory(dir=output) as staging:
        for name, payload in artifacts.items():
            path = Path(staging) / name
            path.write_bytes(payload)
            path.chmod(0o644)
        for name in artifacts:
            os.replace(Path(staging) / name, output / name)
            print(output / name)
    print(f"{len(files)} files, SHA256 {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    try:
        build(parser.parse_args().output_dir.absolute())
    except (OSError, ValueError) as error:
        parser.error(str(error))
