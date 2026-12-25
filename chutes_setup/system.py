"""Reading this machine and running its tools."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Every path below starts at one of these, so a test can use a scratch tree.
ROOT = Path("/")
PROC = Path("/proc")
SYS = Path("/sys")
# This program runs as root: its tools come from the system's own directories only.
TOOLS = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
TOOL_SECONDS = 60


class SetupError(Exception):
    """A plain sentence for the person at the keyboard."""


def read(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def has(tool: str) -> bool:
    return shutil.which(tool, path=TOOLS["PATH"]) is not None


def output(*argv: str) -> str | None:
    """What a tool that only reads prints; None when it is missing, fails or takes too long."""
    if not has(argv[0]):
        return None
    if argv[0] == "nvidia-smi" and not (SYS / "module" / "nvidia").is_dir():
        return None  # as root it would load NVIDIA's driver
    try:
        return subprocess.run(
            argv,
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TOOL_SECONDS,
            env=TOOLS,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None


def run(*argv: str) -> str:
    """A tool that changes something: it must succeed. Returns what it prints."""
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", env=TOOLS
    )
    if result.returncode:
        said = " ".join((result.stderr or result.stdout).split())[-300:]
        raise SetupError(f"{argv[0]} failed: {said or f'exit code {result.returncode}'}")
    return result.stdout


def unit_active(name: str) -> bool:
    return (output("systemctl", "show", "-p", "ActiveState", "--value", name) or "").strip() in {
        "active",
        "activating",
        "deactivating",
    }


def kernel_log() -> str:
    """The kernel's messages since the start. The kernel's own buffer drops the first ones after a
    while; the journal keeps them."""
    log = output("dmesg") or ""
    if "Linux version" in log:
        return log
    return (output("journalctl", "-k", "-b", "-o", "cat", "--no-pager") or "") + log


def processes() -> list[str]:
    return [read(entry / "comm") for entry in PROC.iterdir() if re.fullmatch(r"[0-9]+", entry.name)]


def own_command() -> str:
    """This program's own path: it goes into the sudo rule and the key line of the access."""
    path = os.path.abspath(sys.argv[0])
    if not re.fullmatch(r"/[A-Za-z0-9._/+-]+", path):
        raise SetupError(f"chutes-setup is installed at an unusual path ({path})")
    return path


def as_root() -> None:
    """Run this same command again through sudo."""
    if os.geteuid() == 0:
        return
    if not has("sudo"):
        raise SetupError("this needs administrator rights: run it as root")
    print("This reads disks and firmware settings, so it needs administrator rights (sudo).")
    sys.stdout.flush()
    os.execvp("sudo", ["sudo", own_command(), *sys.argv[1:]])
