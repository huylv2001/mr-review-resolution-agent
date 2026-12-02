import subprocess

import pytest

from mr_agent import config
from mr_agent.ui_verify.testbuild import BuildCheckRefused, check_build as run_test_build


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "clone"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("x")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "one")
    uv = config.UiVerifyConfig(enabled=True, targets={"ios": config.PlatformTarget(
        app_id="com.x", device="iPhone 17 Pro", build_cmd="make", app_path="out/X.app")})
    cfg = config.Config(gitlab_url="https://g", projects={7: config.ProjectConfig(local_path=str(repo), ui_verify=uv)})
    return tmp_path / "home", repo, cfg


def make_artifact(copy):
    (copy / "out" / "X.app").mkdir(parents=True)


def test_a_good_build_reports_ok_and_leaves_no_copy_behind(env):
    home, repo, cfg = env
    seen = {}

    def build(copy, cmd, build_dir, sha, device, timeout_s):
        seen.update(cmd=cmd, device=device, sha=sha, exists=copy.exists())
        make_artifact(copy)
        return True, "done"
    r = run_test_build(cfg, home, 7, "ios", build=build)
    assert r["ok"] and r["stage"] == "built" and seen["cmd"] == "make" and seen["device"] == "iPhone 17 Pro"
    assert seen["sha"] == git(repo, "rev-parse", "HEAD") and r["sha"] == seen["sha"]
    assert not any((home / "ui-build").rglob("a.txt")) and "ui-build" not in git(repo, "worktree", "list")


def test_a_failing_build_reports_the_tail(env):
    home, repo, cfg = env
    r = run_test_build(cfg, home, 7, "ios", build=lambda *a: (False, "error: no such scheme"))
    assert not r["ok"] and r["stage"] == "build" and "no such scheme" in r["message"]


def test_a_build_that_leaves_no_app_at_the_path_says_so(env):
    home, repo, cfg = env
    r = run_test_build(cfg, home, 7, "ios", build=lambda *a: (True, ""))
    assert not r["ok"] and r["stage"] == "artifact" and "out/X.app" in r["message"]


def test_unconfigured_project_or_platform_is_refused(env):
    home, repo, cfg = env
    with pytest.raises(BuildCheckRefused, match="not set up"):
        run_test_build(cfg, home, 8, "ios")
    with pytest.raises(BuildCheckRefused, match="android"):
        run_test_build(cfg, home, 7, "android")
