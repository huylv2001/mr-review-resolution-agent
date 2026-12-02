import asyncio
import copy
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mr_agent.gitlab.fake import FakeGitLab

FIXTURE = Path(__file__).parent / "fixtures" / "sample_mr.json"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MR_AGENT_HOME", str(tmp_path))
    return tmp_path


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(tmp: Path) -> tuple[Path, Path]:
    """Create a bare remote and a clone with `main` and `feature/x` pushed. Returns (remote, clone)."""
    remote, clone = tmp / "remote.git", tmp / "clone"
    _git(tmp, "init", "--bare", "-b", "main", str(remote))
    _git(tmp, "clone", str(remote), str(clone))
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "user.email", "test@example.com")
    _git(clone, "checkout", "-b", "main")
    (clone / "tests").mkdir()
    (clone / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (clone / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "init")
    _git(clone, "push", "origin", "main")
    _git(clone, "checkout", "-b", "feature/x")
    _git(clone, "push", "origin", "feature/x")
    return remote, clone


@pytest.fixture
def repos(tmp_path):
    """(bare remote, clone) with `main` and `feature/x` pushed."""
    return make_repo(tmp_path)


@pytest.fixture
def fake_gl(repos):
    return FakeGitLab.from_fixture(FIXTURE, repos[0])


# --- Orchestrator harness (Task 11) ---
TOKEN = "glpat-test-token-value-0000"
NONE_FIX = "def add(a, b):\n    return (a or 0) + (b or 0)\n"
CODE_PLAN = {
    "kind": "code_change", "category": "null_check", "ui_signal": False, "summary": "handle None",
    "steps": ["edit add"], "files": ["calc.py"], "draft_reply": "Handled None inputs in add().",
}


def write_none_fix(wt: Path) -> None:
    (wt / "calc.py").write_text(NONE_FIX)


class FakeRunner:
    """Stands in for the Claude Agent SDK.

    resolve (no `agents` in options) -> the next plan dict; implement -> runs the next edit in the worktree,
    then fires the tester PreToolUse hook (like the real tester dispatch) and returns the verdict.
    tester: "ran" | "skip" (hook never fires) | "modified" (worktree changes after the tester snapshot).
    delay: seconds to hang in the calls named in `slow` (implement hangs after its edit).
    fail: call kinds that raise RuntimeError.
    """

    def __init__(self, plans=None, edits=None, verdict=None, cost=0.1, tester="ran", delay=0.0,
                 slow=("resolve", "implement"), fail=(), tokens=1000, fail_tokens=0):
        self.plans = list(plans or [CODE_PLAN])
        self.edits = list(edits or [write_none_fix])
        self.verdict = verdict or {"reviewer_verdict": "resolves", "reviewer_notes": "looks right"}
        self.cost, self.tester, self.delay, self.slow, self.fail = cost, tester, delay, slow, fail
        self.tokens, self.fail_tokens = tokens, fail_tokens  # fail_tokens: streamed before a failing call raises
        self.caps: list = []
        self.calls: list[tuple[str, str, object]] = []

    @staticmethod
    def _next(seq):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    async def _hang(self, kind, meter=None):
        if kind in self.fail:
            if meter is not None:
                meter.tokens = self.fail_tokens
            raise RuntimeError(f"{kind} crashed")
        if meter is not None and self.delay and kind in self.slow:
            meter.tokens = self.fail_tokens
        if self.delay and kind in self.slow:
            await asyncio.sleep(self.delay)

    async def run(self, prompt, options, max_tokens=None, meter=None):
        if not options.agents:
            self.calls.append(("resolve", prompt, options))
            self.caps.append(max_tokens)
            await self._hang("resolve", meter)
            return copy.deepcopy(self._next(self.plans)), self._spend()
        self.calls.append(("implement", prompt, options))
        self.caps.append(max_tokens)
        wt = Path(options.cwd)
        self._next(self.edits)(wt)
        await self._hang("implement", meter)
        if self.tester in ("ran", "modified"):
            hook = options.hooks["PreToolUse"][0].hooks[0]
            await hook({"tool_input": {"subagent_type": "tester_reviewer"}}, None, None)
        if self.tester == "modified":
            (wt / "calc.py").write_text((wt / "calc.py").read_text() + "# touched by tester\n")
        return dict(self.verdict), self._spend()

    def _spend(self):
        from mr_agent.agents.runner import Spend
        return Spend(tokens=self.tokens, usd=self.cost)

    def kinds(self):
        return [c[0] for c in self.calls]


class OrchEnv:
    def __init__(self, repos, home: Path, gl: FakeGitLab, runner: FakeRunner | None = None, **cfg_kw):
        from mr_agent.config import Config, ProjectConfig
        from mr_agent.orchestrator import Context
        from mr_agent.store import Store

        self.remote, self.clone = repos
        self.home, self.gl = home, gl
        self.runner = runner or FakeRunner()
        project_kw = cfg_kw.pop("project", {})
        test_cmd = f'{shlex.quote(sys.executable)} -B -c "from calc import add; assert add(None, 2) == 2"'
        self.cfg = Config(gitlab_url="https://gl.example.com",
                          projects={1: ProjectConfig(local_path=str(self.clone), test_cmd=test_cmd, **project_kw)},
                          **cfg_kw)
        self.store = Store(home / "state.db")
        self.notes: list[str] = []
        self.base = self.remote_head()
        self.wt = home / "worktrees" / "1-7"
        self.ctx = Context(self.gl, self.store, self.cfg, self.runner, now=time.time,
                           notify=self.notes.append, home=home, token_provider=lambda: TOKEN)

    def run_once(self):
        from mr_agent.scheduler import run_loop
        asyncio.run(run_loop(self.ctx, once=True))

    def item(self, discussion="d1"):
        return self.store.find(1, 7, discussion)

    def remote_head(self) -> str:
        return subprocess.run(["git", "-C", str(self.remote), "rev-parse", "refs/heads/feature/x"],
                              check=True, capture_output=True, text=True).stdout.strip()

    def wt_head(self) -> str:
        return subprocess.run(["git", "-C", str(self.wt), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()

    def audit(self, kind):
        return [e for e in self.store.audit_log() if e["kind"] == kind]

    def reasons(self, item_id):
        return [e["reason"] for e in self.audit("transition") if e["item"] == item_id]


@pytest.fixture
def hermetic_agents(monkeypatch):
    """Keep agent internals from reading ~/.claude or mutating the test process env."""
    from mr_agent.agents import poteto, resolution
    monkeypatch.setattr(poteto, "find_pstack", lambda base=None: None)
    monkeypatch.setattr(poteto, "scrub_process_env", lambda: None)
    monkeypatch.setattr(resolution, "scrub_process_env", lambda: None)


@pytest.fixture
def make_orch(repos, home, hermetic_agents):
    def make(gl=None, runner=None, data=None, **cfg_kw):
        if gl is None:
            gl = FakeGitLab(data, repos[0]) if data else FakeGitLab.from_fixture(FIXTURE, repos[0])
        return OrchEnv(repos, home, gl, runner, **cfg_kw)
    return make


@pytest.fixture
def orch(make_orch):
    return make_orch()


def fixture_data() -> dict:
    return json.loads(FIXTURE.read_text())


# --- UI verifier test double ---

_PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002"
    "000001e221bc330000000049454e44ae426082")


class FakeDevice:
    """Stands in for a simulator: records calls, writes a tiny PNG for each screenshot."""

    def __init__(self, fail_on: str | None = None):
        self.device_id = "FAKE-UDID"
        self.fail_on = fail_on
        self.calls: list[tuple] = []

    def prepare(self, artifact, app_id):
        from mr_agent.ui_verify.device import DeviceError
        self.calls.append(("prepare", str(artifact), app_id))
        if self.fail_on == "prepare":
            raise DeviceError("prepare failed: boom")

    def screenshot(self, dest):
        self.calls.append(("screenshot", str(dest)))
        Path(dest).write_bytes(_PNG_1X1)

    def close(self):
        self.calls.append(("close",))
