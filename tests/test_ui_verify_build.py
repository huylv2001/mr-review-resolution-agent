import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from mr_agent.ui_verify.build import find_artifact, make_build_copy, remove_build_copy, run_build

needs_sandbox = pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="sandbox-exec is macOS only")
PY = shutil.which("python3") or sys.executable


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def clone(tmp_path):
    repo = tmp_path / "clone"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "one")
    return repo


def head(repo):
    return git(repo, "rev-parse", "HEAD")


# --- the build copy ---

def test_make_and_remove_build_copy(clone, tmp_path):
    sha = head(clone)
    (clone / "a.txt").write_text("two\n")
    git(clone, "commit", "-qam", "two")
    copy = make_build_copy(clone, sha, tmp_path / "ui-build" / "1" / sha)
    assert (copy / "a.txt").read_text() == "one\n" and head(copy) == sha
    assert git(copy, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached
    remove_build_copy(clone, copy)
    assert not copy.exists() and str(copy) not in git(clone, "worktree", "list")


def test_remove_is_idempotent(clone, tmp_path):
    copy = make_build_copy(clone, head(clone), tmp_path / "c")
    remove_build_copy(clone, copy)
    remove_build_copy(clone, copy)
    remove_build_copy(clone, tmp_path / "never-existed")


def test_a_failed_make_leaves_nothing_behind(clone, tmp_path):
    with pytest.raises(subprocess.CalledProcessError):
        make_build_copy(clone, "f" * 40, tmp_path / "c")
    assert not (tmp_path / "c").exists()


# --- running the build ---

@needs_sandbox
def test_run_build_success_and_environment(clone, tmp_path):
    sha = head(clone)
    build_dir = tmp_path / "cache"
    build_dir.mkdir()
    ok, tail = run_build(clone, 'printf "%s|%s|%s" "$MR_AGENT_SHA" "$MR_AGENT_DEVICE" "$MR_AGENT_BUILD_DIR" > "$MR_AGENT_BUILD_DIR/env.txt"; echo built',
                         build_dir, sha, "iPhone 17 Pro", 60)
    assert ok and "built" in tail
    assert (build_dir / "env.txt").read_text() == f"{sha}|iPhone 17 Pro|{build_dir}"


@needs_sandbox
def test_run_build_failure_returns_the_output_tail(clone, tmp_path):
    ok, tail = run_build(clone, "echo compiling; echo 'error: boom' >&2; exit 3", tmp_path, head(clone), "d", 60)
    assert not ok and "error: boom" in tail


@needs_sandbox
def test_run_build_tail_is_bounded(clone, tmp_path):
    ok, tail = run_build(clone, f"{PY} -c \"print('x' * 50000)\"", tmp_path, head(clone), "d", 60)
    assert ok and len(tail) <= 2000


@needs_sandbox
def test_run_build_timeout_kills_the_process_group(clone, tmp_path):
    marker = tmp_path / "still-running"
    t0 = time.time()
    ok, tail = run_build(clone, f"(sleep 3; touch {marker}) & sleep 30", tmp_path, head(clone), "d", 1)
    assert not ok and "timed out after 1s" in tail and time.time() - t0 < 10
    time.sleep(3.5)
    assert not marker.exists()  # the background child died with the group


@needs_sandbox
def test_run_build_cannot_write_outside_its_places(clone, tmp_path):
    probe = Path.home() / f".mr-agent-sandbox-probe-{uuid.uuid4().hex}"
    try:
        ok, tail = run_build(clone, f"touch {probe}", tmp_path, head(clone), "d", 60)
        assert not ok and not probe.exists()
    finally:
        probe.unlink(missing_ok=True)


@needs_sandbox
def test_run_build_can_write_to_the_copy_and_the_build_dir(clone, tmp_path):
    build_dir = tmp_path / "cache"
    build_dir.mkdir()
    ok, _ = run_build(clone, 'touch inside-copy.txt "$MR_AGENT_BUILD_DIR/inside-cache.txt"', build_dir, head(clone), "d", 60)
    assert ok and (clone / "inside-copy.txt").exists() and (build_dir / "inside-cache.txt").exists()


@needs_sandbox
def test_run_build_has_no_outbound_network_except_localhost(clone, tmp_path):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    threading.Thread(target=lambda: server.accept(), daemon=True).start()
    code = ("import socket,sys\n"
            f"socket.create_connection(('127.0.0.1', {port}), 3).close(); print('local ok')\n"
            "try:\n    socket.create_connection(('1.1.1.1', 53), 3)\n    print('EXTERNAL REACHED')\n"
            "except OSError as e:\n    print('external blocked:', e.errno)\n")
    script = tmp_path / "net.py"
    script.write_text(code)
    ok, tail = run_build(clone, f"{PY} {script}", tmp_path, head(clone), "d", 60)
    server.close()
    assert ok and "local ok" in tail and "EXTERNAL REACHED" not in tail and "external blocked" in tail


# --- the artifact ---

def test_find_artifact_inside_the_copy(tmp_path):
    (tmp_path / "build" / "App.app").mkdir(parents=True)
    assert find_artifact(tmp_path, "build/App.app") == (tmp_path / "build" / "App.app").resolve()


def test_find_artifact_missing_is_none(tmp_path):
    assert find_artifact(tmp_path, "build/App.app") is None


@pytest.mark.parametrize("rel", ["../outside", "build/../../outside", "/etc/passwd", ""])
def test_find_artifact_rejects_paths_that_leave_the_copy(tmp_path, rel):
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    copy = tmp_path / "copy"
    copy.mkdir()
    assert find_artifact(copy, rel) is None


def test_find_artifact_rejects_a_symlink_escape(tmp_path):
    copy = tmp_path / "copy"
    copy.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(target, copy / "App.app")
    assert find_artifact(copy, "App.app") is None


@needs_sandbox
def test_kill_all_stops_a_running_build(clone, tmp_path):
    from mr_agent.ui_verify.build import kill_all
    marker = tmp_path / "survived"
    out = []
    t = threading.Thread(target=lambda: out.append(run_build(clone, f"sleep 30; touch {marker}", tmp_path, head(clone), "d", 60)))
    t0 = time.time()
    t.start()
    time.sleep(1.5)
    kill_all()
    t.join(10)
    assert not t.is_alive() and time.time() - t0 < 15
    assert out and out[0][0] is False
