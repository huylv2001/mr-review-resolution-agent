import asyncio
import re
import subprocess
from pathlib import Path

import pytest
from conftest import FakeDevice

from mr_agent.config import Config, Limits, ProjectConfig, UiVerifyConfig
from mr_agent.models import Decision, State
from mr_agent.store import Store
from mr_agent.ui_verify import build as build_mod
from mr_agent.agents.runner import Spend
from mr_agent.ui_verify.runner import tip_sha_of, verify_mr

PID = 4242


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Env:
    """A real clone with base -> c1 -> c2, an MR worktree, a store with two UI items, and scripted fakes."""

    def __init__(self, tmp_path, **uv_kw):
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.clone = tmp_path / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "-q", "-b", "main")
        git(self.clone, "config", "user.email", "t@t")
        git(self.clone, "config", "user.name", "t")
        self.shas = []
        for n in range(3):
            (self.clone / "a.txt").write_text(f"{n}\n")
            git(self.clone, "add", "-A")
            git(self.clone, "commit", "-qm", f"c{n}")
            self.shas.append(git(self.clone, "rev-parse", "HEAD"))
        self.base, self.c1, self.c2 = self.shas
        (self.home / "worktrees").mkdir()
        git(self.clone, "worktree", "add", "-q", "--detach", str(self.home / "worktrees" / "1-7"), self.c2)
        uv = dict(enabled=True, app_id="vn.x.App", device="iPhone 17 Pro", build_cmd="make", app_path="out/App.app",
                  max_tokens=1000, timeout_s=30)
        uv.update(uv_kw)
        self.cfg = Config(gitlab_url="https://gl.example.com", limits=Limits(tokens_per_day=20_000),
                          projects={1: ProjectConfig(local_path=str(self.clone), ui_verify=UiVerifyConfig(**uv))})
        self.store = Store(self.home / "state.db")
        self.items = [self.item("d1", self.c1), self.item("d2", self.c2)]
        self.device = FakeDevice()
        self.builds = []
        self.runner = Scripted(self)

    def item(self, did, sha, state=State.AWAITING_APPROVAL, ui=True):
        it = self.store.upsert_item(1, 7, did, 100, base_sha=self.base)
        it.state, it.commit_sha = state, sha
        it.decision = Decision("require_approval", ["UI change"], ui_change=ui)
        it.comment_text = f"comment of {did}"
        self.store.save(it)
        return it

    def build(self, copy, cmd, build_dir, sha, device, timeout_s):
        self.builds.append((Path(copy), sha, Path(build_dir)))
        (Path(copy) / "out" / "App.app").mkdir(parents=True)
        return True, ""

    def run(self, **kw):
        now = kw.pop("now", lambda: 1000.0)
        kw.setdefault("make_device", lambda project_id, platform, target: self.device)
        kw.setdefault("build", self.build)
        kw.setdefault("alive", lambda pid: False)
        kw.setdefault("which", lambda name: f"/usr/bin/{name}")
        return asyncio.run(verify_mr(self.store, self.cfg, self.runner, self.home, 1, 7, now=now, **kw))


class Scripted:
    """An AgentRunner: for the one item in the prompt it fires a screenshot through the hook and answers."""

    def __init__(self, env):
        self.env, self.calls, self.reached, self.cost, self.tokens = env, 0, {}, 0.2, 200
        self.budgets = []
        self.on_call = None
        self.raise_on = None

    async def run(self, prompt, options, max_tokens=None, meter=None):
        self.calls += 1
        self.budgets.append(max_tokens)
        item_id = int(re.search(r'<ui_item id="(\d+)"', prompt).group(1))
        if self.on_call:
            self.on_call(item_id)
        if self.raise_on == item_id:
            raise RuntimeError("agent crashed")
        [matcher] = options.hooks["PreToolUse"]
        await matcher.hooks[0]({"tool_name": "mcp__maestro__run", "tool_input": {"yaml": "x"}}, "t", None)
        await matcher.hooks[0]({"tool_name": "mcp__maestro__take_screenshot", "tool_input": {}}, "t", None)
        ok = self.reached.get(item_id, True)
        return {"visits": [{"item_id": item_id, "reached": ok, "screen": f"screen of {item_id}",
                            "notes": "n", "confidence": "high"}]}, Spend(tokens=self.tokens, usd=self.cost)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def rows(env):
    return {i.id: env.store.evidence_for_item(i.id) for i in env.items}


# --- the tip ---

def test_tip_is_the_item_commit_that_contains_the_others(env):
    wt = env.home / "worktrees" / "1-7"
    assert tip_sha_of(env.store, wt, 1, 7) == env.c2


def test_tip_ignores_items_that_are_not_waiting_and_other_mrs(env):
    other = env.store.upsert_item(1, 8, "x", 1, base_sha=env.base)
    other.state, other.commit_sha = State.AWAITING_APPROVAL, env.c2
    env.store.save(other)
    for it in env.items:
        it.state = State.DELIVERED
        env.store.save(it)
    assert tip_sha_of(env.store, env.home / "worktrees" / "1-7", 1, 7) is None


def test_tip_is_none_when_the_commits_diverge(env):
    git(env.clone, "checkout", "-q", "-b", "side", env.base)
    (env.clone / "b.txt").write_text("x")
    git(env.clone, "add", "-A")
    git(env.clone, "commit", "-qm", "side")
    side = git(env.clone, "rev-parse", "HEAD")
    it = env.item("d3", side)
    assert it.commit_sha == side
    assert tip_sha_of(env.store, env.home / "worktrees" / "1-7", 1, 7) is None


# --- the happy path ---

def test_happy_path_writes_ok_rows_and_pngs(env):
    out = env.run()
    assert [e.status for e in out] == ["ok", "ok"]
    for it in env.items:
        [row] = env.store.evidence_for_item(it.id)
        assert row.status == "ok" and row.tip_sha == env.c2 and row.platform == "ios" and "screen of" in row.summary
        d = Path(row.dir)
        assert d == env.home / "evidence" / str(it.id) / env.c2 / "ios" and (d.stat().st_mode & 0o777) == 0o700
        assert sorted(p.name for p in d.glob("*.png")) == ["1.png", "2.png"]  # the hook's one + the final capture
        assert [s.split()[0] for s in row.steps] == ["mcp__maestro__run", "mcp__maestro__take_screenshot"]
    audit = [e["kind"] for e in env.store.audit_log()]
    assert audit.count("ui_verify_started") == 1 and audit.count("ui_verify_done") == 1


def test_one_build_for_several_items(env):
    env.run()
    assert len(env.builds) == 1
    copy, sha, build_dir = env.builds[0]
    assert sha == env.c2 and copy == env.home / "ui-build" / "1" / "ios" / env.c2 and build_dir == env.home / "ui-build-cache" / "1"
    assert env.runner.calls == 2  # one agent call per item on the same device
    prepares = [c for c in env.device.calls if c[0] == "prepare"]
    assert len(prepares) == 1 and prepares[0][2] == "vn.x.App"


def test_the_build_copy_and_the_device_are_cleaned_up(env):
    env.run()
    assert not (env.home / "ui-build" / "1" / "ios" / env.c2).exists()
    assert "ui-build" not in git(env.clone, "worktree", "list")
    assert env.device.calls[-1] == ("close",)


def test_not_reached_when_the_agent_says_so(env):
    env.runner.reached = {env.items[1].id: False}
    out = env.run()
    assert [e.status for e in out] == ["ok", "not_reached"]


def test_item_state_is_never_changed(env):
    before = {i.id: (env.store.get(i.id).state, env.store.get(i.id).decision, env.store.get(i.id).commit_sha) for i in env.items}
    env.run()
    after = {i.id: (env.store.get(i.id).state, env.store.get(i.id).decision, env.store.get(i.id).commit_sha) for i in env.items}
    assert before == after
    assert not [e for e in env.store.audit_log() if e["kind"] in ("transition", "trust_demote", "trust_promote")]


def test_item_ids_filter(env):
    out = env.run(item_ids=[env.items[0].id])
    assert [e.item_id for e in out] == [env.items[0].id] and env.runner.calls == 1


def test_an_item_that_is_not_a_ui_change_is_skipped(env):
    env.item("d3", env.c1, ui=False)
    out = env.run()
    assert len(out) == 2


def test_settled_items_are_not_verified_again_but_failed_ones_are(env):
    env.run()
    assert env.run() == [] and len(env.builds) == 1  # all settled: nothing to do, no build
    [row] = env.store.evidence_for_item(env.items[0].id)
    env.store.evidence_finish(row.id, "error", "", "build failed", [])
    out = env.run()
    assert [e.item_id for e in out] == [env.items[0].id]


# --- cost ---

def test_tokens_are_charged_on_success(env):
    env.run()
    assert env.store.tokens_today() == 400 and env.store.cost_today() == pytest.approx(0.4)  # not the reserved 1000


def test_the_budget_is_shared_between_items(env):
    env.runner.tokens = 700  # the first item uses 700 of 1000; the second may only use the remaining 300
    out = env.run()
    assert [e.status for e in out] == ["ok", "ok"] and env.store.tokens_today() == 1400
    # (the scripted runner ignores its cap; the real one is stopped at max_tokens, see test_runner.py)


def test_each_agent_call_gets_the_remaining_budget(env):
    env.runner.tokens = 600
    env.run()
    assert env.runner.budgets == [1000, 400]


def test_an_exhausted_budget_leaves_the_rest_not_reached(env):
    env.runner.tokens = 1000
    out = env.run()
    assert [e.status for e in out] == ["ok", "not_reached"] and "budget" in out[1].summary and env.runner.calls == 1


def test_agent_exception_charges_the_rest_of_max_tokens_and_cleans_up(env):
    env.runner.raise_on = env.items[1].id
    out = env.run()
    assert [e.status for e in out] == ["ok", "error"] and "agent" in out[1].summary
    assert env.store.tokens_today() == 1000  # 200 spent + the 800 that was left
    assert env.device.calls[-1] == ("close",) and not (env.home / "ui-build" / "1" / "ios" / env.c2).exists()


def test_timeout_charges_max_tokens_and_marks_the_rest(tmp_path):
    env = Env(tmp_path, timeout_s=1)

    class Slow(Scripted):
        async def run(self, prompt, options, max_tokens=None, meter=None):
            await asyncio.sleep(5)

    env.runner = Slow(env)
    out = env.run()
    assert [e.status for e in out] == ["error", "error"] and all("timed out" in e.summary for e in out)
    assert env.store.tokens_today() == 1000 and env.device.calls[-1] == ("close",)


# --- gates ---

@pytest.mark.parametrize("setup,why", [
    (lambda e: setattr(e.cfg.projects[1].ui_verify, "enabled", False), "disabled"),
    (lambda e: e.store.set_flag("paused", "user"), "paused"),
    (lambda e: e.store.add_usage(19_500), "budget"),
])
def test_disabled_paused_and_budget_return_unavailable_and_call_nothing(env, setup, why):
    setup(env)
    out = env.run()
    assert [e.status for e in out] == ["unavailable", "unavailable"] and all(why in e.summary for e in out)
    assert env.builds == [] and env.runner.calls == 0 and env.device.calls == []


def test_no_project_config_returns_nothing(env):
    env.cfg.projects[1].ui_verify = None
    assert env.run() == [] and env.builds == []


# --- one at a time, and a crashed run ---

def test_a_live_running_row_blocks_a_second_run(env):
    env.store.evidence_start(env.items[0].id, env.c1, "ios", PID, 1.0)
    out = env.run(alive=lambda pid: True)
    assert len(out) == 1 and out[0].status == "running" and env.builds == [] and env.runner.calls == 0


def test_a_dead_running_row_is_reaped_then_the_run_proceeds(env):
    stale = env.store.evidence_start(env.items[0].id, env.c1, "ios", PID, 1.0)
    out = env.run(alive=lambda pid: False)
    assert [e.status for e in out] == ["ok", "ok"]
    reaped = next(e for e in env.store.evidence_for_item(env.items[0].id) if e.id == stale)
    assert (reaped.status, reaped.summary) == ("error", "interrupted")


# --- failures ---

def test_build_failure_marks_error_and_cleans_up(env):
    def failing(copy, cmd, build_dir, sha, device, timeout_s):
        env.builds.append(copy)
        return False, "error: no such module"

    out = env.run(build=failing)
    assert [e.status for e in out] == ["error", "error"] and "build failed" in out[0].summary and "no such module" in out[0].summary
    assert env.runner.calls == 0 and env.device.calls == []
    assert not (env.home / "ui-build" / "1" / "ios" / env.c2).exists() and "ui-build" not in git(env.clone, "worktree", "list")


def test_build_exception_is_an_error_row_not_a_crash(env):
    def boom(*a, **k):
        raise RuntimeError("sandbox-exec missing")

    out = env.run(build=boom)
    assert [e.status for e in out] == ["error", "error"] and "sandbox-exec missing" in out[0].summary


def test_missing_artifact_is_an_error(env):
    out = env.run(build=lambda *a, **k: (True, ""))
    assert [e.status for e in out] == ["error", "error"] and "no artifact" in out[0].summary
    assert not (env.home / "ui-build" / "1" / "ios" / env.c2).exists()


def test_device_failure_is_an_error_and_cleans_up(env):
    env.device = FakeDevice(fail_on="prepare")
    out = env.run()
    assert [e.status for e in out] == ["error", "error"] and "device" in out[0].summary
    assert env.device.calls[-1] == ("close",) and env.runner.calls == 0


def test_no_row_is_left_running(env):
    env.runner.raise_on = env.items[0].id
    env.run()
    assert env.store.evidence_running() == []


# --- the sha that was built ---

def test_a_new_tip_during_the_run_is_stored_under_the_built_sha(env):
    def retry_item(item_id):  # the user retries item 2 while the agent works: its commit changes
        it = env.store.get(env.items[1].id)
        it.commit_sha = env.c1
        env.store.save(it)

    env.runner.on_call = retry_item
    env.run()
    assert {e.tip_sha for i in env.items for e in env.store.evidence_for_item(i.id)} == {env.c2}


def test_a_bad_commit_sha_never_reaches_a_path_or_a_row(env):
    bad = env.item("d9", "../../x")
    assert bad.commit_sha == "../../x"
    # the item with the bad sha is not part of the tip, and nothing is created for it
    out = env.run()
    assert all(e.item_id != bad.id for e in out)
    assert not (env.home / "evidence" / str(bad.id)).exists()
    assert env.store.evidence_for_item(bad.id) == []
    for it in env.items:
        for e in env.store.evidence_for_item(it.id):
            assert ".." not in e.dir


# --- final review fixes ---

def test_a_killed_run_is_charged_the_whole_budget(env):
    class Killed(Scripted):
        async def run(self, prompt, options, max_tokens=None, meter=None):
            raise KeyboardInterrupt  # Ctrl-C / SIGTERM turned into an exception

    env.runner = Killed(env)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.store.tokens_today() == 1000
    assert env.store.evidence_running() == []
    assert not (env.home / "ui-build" / "1" / "ios" / env.c2).exists() and env.device.calls[-1] == ("close",)


def test_the_unused_reservation_is_refunded_on_a_normal_end(env):
    env.runner.tokens = 100
    env.run()
    assert env.store.tokens_today() == 200  # 2 items x 100, not the reserved 1000


def test_a_live_pid_with_an_ancient_row_does_not_block_forever(env):
    env.store.evidence_start(env.items[0].id, env.c1, "ios", PID, 1.0)  # started at t=1, "now" is 1000+
    out = env.run(alive=lambda pid: True, now=lambda: 1.0 + 3600 + 900 + 600 + 5)
    assert [e.status for e in out] == ["ok", "ok"]


def test_stale_build_copies_of_other_tips_are_swept(env):
    stale = env.home / "ui-build" / "1" / "ios" / env.c1
    git(env.clone, "worktree", "add", "-q", "--detach", str(stale), env.c1)
    env.run()
    assert not stale.exists() and str(stale) not in git(env.clone, "worktree", "list")


def after_build(env, change):
    """A make_device that first applies `change` (runs on the event-loop thread, right after the build)."""
    def make(project_id, platform, target):
        change()
        return env.device
    return make


def test_pause_during_the_build_stops_before_the_agent(env):
    out = env.run(make_device=after_build(env, lambda: env.store.set_flag("paused", "user")))
    assert [e.status for e in out] == ["unavailable", "unavailable"] and "paused" in out[0].summary
    assert env.runner.calls == 0 and env.store.tokens_today() == 0 and env.device.calls[-1] == ("close",)


def test_a_used_up_daily_budget_during_the_build_stops_before_the_agent(env):
    out = env.run(make_device=after_build(env, lambda: env.store.add_usage(19_500)))
    assert [e.status for e in out] == ["unavailable", "unavailable"] and "budget" in out[0].summary
    assert env.runner.calls == 0 and env.store.tokens_today() == 19_500


def test_pause_between_items_leaves_the_rest_unavailable(env):
    env.runner.on_call = lambda item_id: env.store.set_flag("paused", "user") if item_id == env.items[0].id else None
    out = env.run()
    assert [e.status for e in out] == ["ok", "unavailable"] and env.runner.calls == 1


def test_a_timeout_keeps_the_screenshot_directory_in_the_row(tmp_path):
    env = Env(tmp_path, timeout_s=1)

    class ShootThenHang(Scripted):
        async def run(self, prompt, options, max_tokens=None, meter=None):
            [matcher] = options.hooks["PreToolUse"]
            await matcher.hooks[0]({"tool_name": "mcp__maestro__take_screenshot", "tool_input": {}}, "t", None)
            await asyncio.sleep(5)

    env.runner = ShootThenHang(env)
    out = env.run()
    first = out[0]
    assert first.status == "error" and first.dir == str(env.home / "evidence" / str(env.items[0].id) / env.c2 / "ios")
    assert (Path(first.dir) / "1.png").exists()


@pytest.mark.parametrize("missing", ["maestro", "xcrun"])
def test_a_missing_tool_is_unavailable_before_the_build(env, missing):
    out = env.run(which=lambda name: None if name == missing else f"/usr/bin/{name}")
    assert [e.status for e in out] == ["unavailable", "unavailable"] and missing in out[0].summary
    assert env.builds == [] and env.runner.calls == 0 and env.store.evidence_running() == []


def test_an_interrupt_during_the_build_kills_it_and_cleans_up(env, monkeypatch):
    killed = []
    monkeypatch.setattr(build_mod, "kill_all", lambda: killed.append(1))

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        env.run(build=interrupted)
    assert killed and not (env.home / "ui-build" / "1" / "ios" / env.c2).exists() and env.store.evidence_running() == []


def test_each_ui_verify_call_is_recorded_with_tokens(env):
    env.run()
    rows = env.store.calls_since(0)
    assert [r["tokens"] for r in rows] == [200, 200]
    assert [(r["role"], r["item_id"], r["ok"]) for r in rows] == [("ui_verify", i.id, True) for i in env.items]
    assert all(r["usd"] == pytest.approx(0.2) and r["model"] == env.cfg.model for r in rows)


# --- per platform ---

from mr_agent.config import PlatformTarget  # noqa: E402
from mr_agent.ui_verify.runner import pending_items  # noqa: E402


def two_platforms(env):
    ios = PlatformTarget(app_id="vn.x.App", device="iPhone 17 Pro", build_cmd="make", app_path="out/App.app")
    android = PlatformTarget(app_id="vn.x.app", device="pixel_6", build_cmd="gradle", app_path="out/App.app",
                             image="system-images;android-35;google_apis;arm64-v8a")
    uv = env.cfg.projects[1].ui_verify
    env.cfg.projects[1].ui_verify = UiVerifyConfig(enabled=True, max_tokens=1000, timeout_s=30,
                                                   targets={"ios": ios, "android": android})
    return uv


def test_settled_on_ios_does_not_hide_missing_android_evidence(env):
    two_platforms(env)
    env.run(platform="ios")
    assert pending_items(env.store, env.home, 1, 7, "ios") == []
    assert [i.id for i in pending_items(env.store, env.home, 1, 7, "android")] == [i.id for i in env.items]


def test_a_failed_row_of_the_same_platform_is_retried(env):
    two_platforms(env)
    env.run(platform="ios", build=lambda *a: (False, "boom"))
    assert len(pending_items(env.store, env.home, 1, 7, "ios")) == 2


def test_build_copies_and_evidence_are_per_platform(env):
    two_platforms(env)
    out = env.run(platform="android")
    assert env.builds[0][0] == env.home / "ui-build" / "1" / "android" / env.c2
    assert all(e.platform == "android" and Path(e.dir).name == "android" for e in out)


def test_several_platforms_without_a_choice_is_an_error(env):
    two_platforms(env)
    with pytest.raises(ValueError, match="which one"):
        env.run()


def test_retention_removes_the_platform_directories(env):
    from mr_agent.ui_verify.retention import forget_mr
    two_platforms(env)
    env.run(platform="ios")
    env.run(platform="android")
    removed = forget_mr(env.store, 1, 7, env.home)
    assert removed and not (env.home / "evidence" / str(env.items[0].id)).exists()


# --- android ---

from mr_agent.ui_verify.android import AndroidEmulator  # noqa: E402
from mr_agent.ui_verify.device import DeviceUnavailable  # noqa: E402
from mr_agent.ui_verify.runner import _default_device  # noqa: E402


def test_android_run_uses_the_android_target(env):
    two_platforms(env)
    seen = []
    env.run(platform="android", make_device=lambda pid, plat, target: seen.append((pid, plat, target)) or env.device,
            sdk_missing=lambda: [], image_installed=lambda i: True)
    [(pid, plat, target)] = seen
    assert (pid, plat, target.build_cmd, target.app_id) == (1, "android", "gradle", "vn.x.app")
    assert env.device.calls[0][0] == "prepare" and env.device.calls[0][2] == "vn.x.app"


def test_the_default_device_is_chosen_by_platform():
    t = PlatformTarget(app_id="a", device="pixel_6", image="system-images;android-35;google_apis;arm64-v8a")
    assert isinstance(_default_device(1, "android", t), AndroidEmulator)
    assert not isinstance(_default_device(1, "ios", t), AndroidEmulator)


def test_two_platforms_run_one_after_the_other_with_separate_budgets(env):
    two_platforms(env)
    env.run(platform="ios")
    after_ios = env.store.tokens_today()
    env.run(platform="android", sdk_missing=lambda: [], image_installed=lambda i: True)
    assert env.store.tokens_today() == after_ios + 400  # 2 items x 200 each, reservation refunded
    assert {e.platform for i in env.items for e in env.store.evidence_for_item(i.id)} == {"ios", "android"}


@pytest.mark.parametrize("tool", ["adb", "emulator", "avdmanager"])
def test_a_missing_android_tool_is_unavailable_before_the_build(env, tool):
    two_platforms(env)
    out = env.run(platform="android", sdk_missing=lambda: [tool], image_installed=lambda i: True)
    assert {e.status for e in out} == {"unavailable"} and tool in out[0].summary and env.builds == []


def test_a_missing_maestro_is_unavailable_for_android_too(env):
    two_platforms(env)
    out = env.run(platform="android", which=lambda n: None if n == "maestro" else "/x", sdk_missing=lambda: [], image_installed=lambda i: True)
    assert {e.status for e in out} == {"unavailable"} and "maestro" in out[0].summary


def test_a_missing_system_image_is_unavailable_with_the_fix(env):
    two_platforms(env)

    class NoImage:
        device_id = "emulator-5580"

        def prepare(self, artifact, app_id):
            raise DeviceUnavailable('the system image is not installed; run: sdkmanager "system-images;android-35"')

        def close(self):
            pass

    out = env.run(platform="android", make_device=lambda *a: NoImage(), sdk_missing=lambda: [], image_installed=lambda i: True)
    assert {e.status for e in out} == {"unavailable"} and 'sdkmanager "system-images;android-35"' in out[0].summary


def test_an_unconfigured_platform_returns_nothing(env):
    assert env.run(platform="android") == []


def test_the_flat_ios_config_works_unchanged(env):
    out = env.run()
    assert [e.status for e in out] == ["ok", "ok"] and {e.platform for e in out} == {"ios"}


def test_a_missing_system_image_is_unavailable_before_the_build(env):
    two_platforms(env)
    out = env.run(platform="android", sdk_missing=lambda: [], image_installed=lambda i: False)
    assert {e.status for e in out} == {"unavailable"} and env.builds == []
    assert 'sdkmanager "system-images;android-35;google_apis;arm64-v8a"' in out[0].summary


def test_the_refund_goes_to_the_day_of_the_reservation(env, monkeypatch):
    day = ["2026-12-01"]
    monkeypatch.setattr(type(env.store), "today", staticmethod(lambda: day[0]))
    env.runner.on_call = lambda item_id: day.__setitem__(0, "2026-12-02")  # midnight passes during the session
    env.runner.tokens = 100
    env.run()
    rows = dict(env.store.conn.execute("SELECT day, tokens FROM usage").fetchall())
    assert rows == {"2026-12-01": 200}  # reserved 1000, refunded 800 on the same day; nothing on the new day
