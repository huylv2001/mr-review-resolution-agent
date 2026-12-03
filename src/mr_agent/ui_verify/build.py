"""Build copy and sandboxed build for the UI verifier.

The MR worktree is never built in: the verifier makes its own detached copy of the tip commit, builds there under
the validation sandbox (no outbound network except localhost, no Keychain, writes only to the copy, temp dirs, the
usual caches and the build cache dir), and removes the copy afterwards.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.ui_verify.ios_prepare import prepare_copy
from mr_agent.validation import SANDBOX_EXEC, _check_sandbox, sandbox_profile, validation_env

_SHA = re.compile(r"^[0-9a-f]{40}$")
TAIL_CHARS = 2000
_RUNNING: set[subprocess.Popen] = set()  # builds started by this process, so an interrupt can kill them
_LOCK = threading.Lock()


def kill_all() -> None:
    """Kill the process group of every build this process started (used on Ctrl-C / SIGTERM)."""
    with _LOCK:
        procs = list(_RUNNING)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def make_build_copy(clone: Path, sha: str, dest: Path) -> Path:
    """`git worktree add --detach dest sha` from the project clone, made self-contained for iOS builds (see
    ios_prepare). Leaves nothing behind when it fails."""
    if not _SHA.fullmatch(sha):
        raise ValueError(f"bad sha {sha!r}")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        wtm._git(clone, "worktree", "add", "--detach", str(dest), sha)
        prepare_copy(clone, dest)   # iOS: Pods and Package.resolved from the clone; a no-op for anything else
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        wtm._git(clone, "worktree", "prune", check=False)
        raise
    return dest


def remove_build_copy(clone: Path, copy: Path) -> None:
    """Remove the copy and its worktree registration. Never raises: it also runs after failures."""
    try:
        if Path(copy).exists():
            wtm._git(clone, "worktree", "remove", "--force", str(copy), check=False)
        shutil.rmtree(copy, ignore_errors=True)
        wtm._git(clone, "worktree", "prune", check=False)
    except Exception:
        pass


def run_build(copy: Path, cmd: str, build_dir: Path, sha: str, device: str, timeout_s: int) -> tuple[bool, str]:
    """Run `cmd` through `/bin/sh -c` in `copy` under the sandbox. Returns (ok, last 2000 characters of output).

    The command sees MR_AGENT_SHA, MR_AGENT_DEVICE and MR_AGENT_BUILD_DIR (a persistent per-project cache).
    Raises ValidationSandboxUnavailable when sandbox-exec is missing or broken: nothing is built unsandboxed."""
    profile = sandbox_profile(copy, [build_dir])
    _check_sandbox(profile)
    env = {**validation_env(), "MR_AGENT_SHA": sha, "MR_AGENT_DEVICE": device, "MR_AGENT_BUILD_DIR": str(build_dir)}
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen([SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c", cmd], cwd=copy, env=env,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        with _LOCK:
            _RUNNING.add(proc)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            return False, f"timed out after {timeout_s}s"
        finally:
            with _LOCK:
                _RUNNING.discard(proc)
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 4 * TAIL_CHARS))
        tail = out.read().decode("utf-8", "replace")[-TAIL_CHARS:]
    return proc.returncode == 0, tail


def run_prepare(copy: Path, cmd: str, build_dir: Path, sha: str, device: str, timeout_s: int) -> tuple[bool, str]:
    """Run the project's `prepare_cmd` in `copy` WITHOUT the sandbox, so it can use the network and the user's git
    credentials to fetch dependencies. It gets the validation environment (no model credentials, no SSH/GPG agent) and
    the same MR_AGENT_* variables as the build. Returns (ok, last 2000 characters of output)."""
    env = {**validation_env(), "MR_AGENT_SHA": sha, "MR_AGENT_DEVICE": device, "MR_AGENT_BUILD_DIR": str(build_dir)}
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=copy, env=env, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True)
        with _LOCK:
            _RUNNING.add(proc)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            return False, f"timed out after {timeout_s}s"
        finally:
            with _LOCK:
                _RUNNING.discard(proc)
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 4 * TAIL_CHARS))
        tail = out.read().decode("utf-8", "replace")[-TAIL_CHARS:]
    return proc.returncode == 0, tail


def find_artifact(copy: Path, app_path: str) -> Path | None:
    """`copy / app_path` if it exists and stays inside `copy` once symlinks are resolved; else None."""
    if not app_path or os.path.isabs(app_path):
        return None
    root = Path(copy).resolve()
    candidate = (root / app_path).resolve()
    if not candidate.exists() or candidate == root:
        return None
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate
