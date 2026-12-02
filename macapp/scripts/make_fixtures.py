"""Capture the JSON the Mac app decodes from the REAL mr-agent CLI, on a seeded throwaway home.

Run from the repo root:  .venv/bin/python macapp/scripts/make_fixtures.py
The fixtures pin the contract: if the CLI output changes shape, regenerate and let the Swift tests tell you what broke."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "macapp" / "Tests" / "MrAgentKitTests" / "Fixtures"
sys.path.insert(0, str(ROOT / "src"))

home = Path(tempfile.mkdtemp(prefix="mr-agent-fixtures-"))
os.environ["MR_AGENT_HOME"] = str(home)

from mr_agent import config  # noqa: E402
from mr_agent.config import Config, ProjectConfig, UiVerifyConfig  # noqa: E402
from mr_agent.models import Category, Decision, Plan, State, ValidationReport  # noqa: E402
from mr_agent.store import Store  # noqa: E402

def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


remote, repo = home / "remote.git", home / "repo129"
git(home, "init", "--bare", "-b", "main", str(remote))
git(home, "clone", str(remote), str(repo))
git(repo, "checkout", "-b", "main")
(repo / "a.txt").write_text("a")
git(repo, "add", ".")
git(repo, "commit", "-m", "init")
git(repo, "push", "origin", "main")
cfg = Config(gitlab_url="https://gitlab.example.com")
cfg.projects[129] = ProjectConfig(local_path=str(repo), lint_cmd="lint it",
                                  ui_verify=UiVerifyConfig(enabled=True, app_id="vn.app", device="iPhone 17", build_cmd="xb", app_path="x.app"))
config.save(cfg)

store = Store(home / "state.db")


def item(discussion, state, kind, category, ui=False, code=True, mr=552):
    i = store.upsert_item(129, mr, discussion, 100, base_sha="b" * 40)
    i.plan = Plan(kind, category, False, "Wrap the title", ["Change lineLimit"], ["HomeBannerCell.swift"], "Done: it wraps now.")
    i.category, i.state = category, state
    i.comment_text, i.comment_author = "The title is cut off on SE.", "an.nguyen"
    if code:
        i.report = ValidationReport(True, True, False, False, "resolves", "Looks right.", "--- a/x\n+++ b/x\n@@\n-old\n+new", 3,
                                    ["HomeBannerCell.swift"], [])
        i.decision = Decision("require_approval", ["UI change - needs visual check"], ui_change=ui)
    store.save(i)
    return i


code_item = item("d1", State.AWAITING_APPROVAL, "code_change", Category.small_refactor, ui=True)
item("d2", State.AWAITING_APPROVAL, "question", Category.answer_question, code=False, mr=553)
item("d3", State.ESCALATED, "optional_suggestion", Category.other, code=False, mr=547)
shot = home / "evidence" / "ev1"
shot.mkdir(parents=True)
(shot / "iphone.png").write_bytes(bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002"
    "000001e221bc330000000049454e44ae426082"))
ev = store.evidence_start(code_item.id, "t" * 40, "ios", 1, 1.0)
store.evidence_finish(ev, "ok", str(shot), "The title wraps on SE.", [])
store.transition(store.get(3), State.ESCALATED, "needs a human") if store.get(3).state != State.ESCALATED else None
store.add_usage(1234, store.today())

# two finished MRs with a worktree each: !597 is clean (deletable), !601 has uncommitted work (kept)
for iid, state in ((597, State.DONE), (601, State.SKIPPED)):
    wt = home / "worktrees" / f"129-{iid}"
    wt.parent.mkdir(exist_ok=True)
    git(repo, "worktree", "add", "--track", "-B", f"mr-agent/129-{iid}", str(wt), "origin/main")
    it = store.upsert_item(129, iid, f"d{iid}", 100, base_sha="b" * 40)
    it.state = state
    store.save(it)
(home / "worktrees" / "129-601" / "wip.txt").write_text("unsaved work")


def cli(*args):
    r = subprocess.run([sys.executable, "-m", "mr_agent", *args], capture_output=True, text=True, env=os.environ | {"PYTHONPATH": str(ROOT / "src")})
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout


OUT.mkdir(parents=True, exist_ok=True)
for name, args in {"queue": ["queue", "--json"], "show-code": ["show", str(code_item.id), "--json"], "show-reply": ["show", "2", "--json"],
                   "show-escalated": ["show", "3", "--json"], "status": ["status", "--json"], "config": ["config", "show", "--json"],
                   "doctor": ["doctor", "--json"], "clean": ["clean", "--json"]}.items():
    out = cli(*args)
    # evidence image paths point into the throwaway home; keep them (the tests only check decoding)
    (OUT / f"{name}.json").write_text(json.dumps(json.loads(out), indent=2, ensure_ascii=False) + "\n")
    print("wrote", name)
print("home", home)
