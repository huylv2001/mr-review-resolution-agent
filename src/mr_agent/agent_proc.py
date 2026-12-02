"""Start, stop and detect the background `mr-agent run` (used by `status`, `start` and `stop`, and so by the Mac app).

The agent records its pid in <home>/agent.pid. A pid is only believed when that process is alive AND its command line
is mr-agent, so a stale file or a recycled pid never makes `stop` signal a stranger."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path


class AlreadyRunning(Exception):
    def __init__(self, pid: int):
        super().__init__(f"the agent is already running (pid {pid})")
        self.pid = pid


def pid_path(home: Path) -> Path:
    return Path(home) / "agent.pid"


def write_pid(home: Path, pid: int | None = None) -> None:
    pid_path(home).write_text(f"{pid if pid is not None else os.getpid()}\n")


def clear_pid(home: Path, pid: int | None = None) -> None:
    """Remove the pid file, but only if it still names `pid` (default: this process): never another agent's."""
    p = pid_path(home)
    try:
        if p.read_text().strip() == str(pid if pid is not None else os.getpid()):
            p.unlink()
    except OSError:
        pass


def is_agent_command(cmd: str) -> bool:
    """True only for the long-running `mr-agent run` (not `run --once`, other subcommands, or a tool that merely has
    mr-agent in a path such as `tail -f ~/.config/mr-agent/agent.log`)."""
    tokens = cmd.split()
    if not tokens:
        return False
    base = [os.path.basename(t).lower() for t in tokens]   # macOS runs Python.app/Contents/MacOS/Python (capital P)
    if base[0].startswith("python") and "-m" in tokens and tokens.index("-m") + 1 < len(tokens) \
            and tokens[tokens.index("-m") + 1] == "mr_agent":
        args = tokens[tokens.index("-m") + 2:]
    elif base[0] == "mr-agent":
        args = tokens[1:]
    elif base[0].startswith("python") and len(tokens) > 1 and base[1] == "mr-agent":
        args = tokens[2:]
    else:
        return False
    return bool(args) and args[0] == "run" and "--once" not in args


def is_mr_agent(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # someone else's process, so not ours
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return is_agent_command(cmd.strip())


def read_agent(home: Path, is_agent: Callable[[int], bool] | None = None) -> int | None:
    """The pid of the running agent, or None (a stale or foreign pid file is removed)."""
    is_agent = is_agent or is_mr_agent  # looked up at call time, so tests can replace it
    p = pid_path(home)
    try:
        pid = int(p.read_text().strip())
    except (OSError, ValueError):
        p.unlink(missing_ok=True)
        return None
    if is_agent(pid):
        return pid
    p.unlink(missing_ok=True)
    return None


def start(home: Path, is_agent: Callable[[int], bool] | None = None) -> int:
    """Launch `mr-agent run` detached (its output goes to <home>/agent.log). Returns its pid."""
    if (pid := read_agent(home, is_agent)) is not None:
        raise AlreadyRunning(pid)
    with open(Path(home) / "agent.log", "ab") as log:
        proc = subprocess.Popen([sys.executable, "-m", "mr_agent", "run"], stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, start_new_session=True)
    write_pid(home, proc.pid)
    return proc.pid


def stop(home: Path, is_agent: Callable[[int], bool] | None = None) -> bool:
    """Ask the running agent to stop (SIGINT, which the run loop handles). False when it is not running."""
    pid = read_agent(home, is_agent)
    if pid is None:
        return False
    os.kill(pid, signal.SIGINT)
    return True
