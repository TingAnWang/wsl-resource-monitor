"""Finite limits for a job and the shared slice. CPU 100 means one logical CPU."""

import argparse
import os
from pathlib import Path
import re
import shutil

MIB = 1024**2
PROFILES = {
    "agent": (200, 2048, 256, 7200),
    "review": (100, 1024, 128, 3600),
    "compute": (400, 4096, 256, 3600),
}
GROUP = (600, 8192, 1024)
THREAD_VARS = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
)
GPU_HIDE = {
    "CUDA_VISIBLE_DEVICES": "", "NVIDIA_VISIBLE_DEVICES": "void",
    "HIP_VISIBLE_DEVICES": "", "ROCR_VISIBLE_DEVICES": "",
}


def integer(low, high):
    def parse(value):
        if not re.fullmatch("[0-9]{1,10}", value) or not low <= int(value) <= high:
            raise argparse.ArgumentTypeError(f"expected an integer from {low} to {high}")
        return int(value)
    return parse


def add_limits(parser):
    parser.add_argument("--profile", choices=PROFILES, default="agent")
    for prefix, title in (("", "Job limits"), ("group-", "Aggregate slice limits")):
        options = parser.add_argument_group(title)
        options.add_argument(f"--{prefix}cpu-percent", type=integer(1, 100000),
                             help="100 = one CPU")
        options.add_argument(f"--{prefix}memory-mib", type=integer(16, 2**30))
        options.add_argument(f"--{prefix}swap-mib", type=integer(0, 2**30), default=0)
        options.add_argument(f"--{prefix}tasks", type=integer(1, 2**31 - 1))
    parser.add_argument("--wall-seconds", type=integer(1, 31536000))
    parser.add_argument("--nice", type=integer(0, 19), default=10)
    parser.add_argument("--threads", type=integer(1, 65536), default=1)
    parser.add_argument("--gpu", choices=("hide", "inherit"), default="hide",
                        help="cooperative visibility only")


def requested_limits(args):
    def limits(prefix, defaults):
        cpu, memory, tasks = defaults[:3]
        return {
            "cpu_percent": getattr(args, prefix + "cpu_percent") or cpu,
            "memory_max_bytes": (getattr(args, prefix + "memory_mib") or memory) * MIB,
            "memory_swap_max_bytes": getattr(args, prefix + "swap_mib") * MIB,
            "tasks_max": getattr(args, prefix + "tasks") or tasks,
        }

    profile = PROFILES[args.profile]
    return {
        **limits("", profile),
        "wall_seconds": args.wall_seconds or profile[3],
        "nice": args.nice, "threads": args.threads, "gpu_visibility": args.gpu,
        "aggregate": limits("group_", GROUP),
    }


def environment(job_id, limits):
    # Sent only to the verified helper. Never serialize this into service properties or records.
    env = os.environ.copy()
    for key in ("INVOCATION_ID", "NOTIFY_SOCKET", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID",
                "WATCHDOG_PID", "WATCHDOG_USEC", "LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        env.pop(key, None)
    env.update(dict.fromkeys(THREAD_VARS, str(limits["threads"])))
    if limits["gpu_visibility"] == "hide":
        env.update(GPU_HIDE)
    # The second name is the one up to 0.9.2, for commands that read it.
    env["WSL_RESOURCE_JOB_ID"] = env["DELTA_RESOURCE_JOB_ID"] = job_id
    return env


def executable(command):
    """Check both the supplied name and the actual file, including renamed PE binaries."""
    windows = re.compile(r"(?i)(?:^[a-z]:[\\/]|^\\\\|\.(?:exe|com|cmd|bat|ps1)$)")
    if windows.search(command):
        raise ValueError("a Windows command cannot be controlled as a Linux service")
    found = shutil.which(command)
    if not found:
        raise ValueError("executable not found or not executable")
    path = Path(found).absolute()
    if not path.is_file() or windows.search(str(path.resolve())):
        raise ValueError("expected a regular Linux executable")
    with path.open("rb") as stream:
        head = stream.read(256)
    if head.startswith(b"MZ") or (head.startswith(b"#!") and
                                re.search(rb"(?i)\.exe(?:\s|$)", head.split(b"\n")[0])):
        raise ValueError("Windows executables and Windows shebangs cannot be controlled")
    # Preserve symlink spelling for programs such as a venv's python.
    return str(path)
