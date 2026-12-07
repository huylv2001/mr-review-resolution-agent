"""The `mr-agent` command line: setup, the run loop and every human-in-the-loop command."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import click
import typer

from mr_agent import agent_proc, clean as cleaning, config, credentials, delivery, onboarding, stack, trust, worktree as wtm
from mr_agent.agents.poteto import SandboxUnavailable, check_sandbox_support
from mr_agent.agents.runner import SdkRunner
from mr_agent.cli_common import LOCK_TIMEOUT_S, fail, get_item, known_secrets, locked, open_store, print_json, terminal_safe
from mr_agent.cli_config import config_app, doctor
from mr_agent.cli_trust import audit, trust_app
from mr_agent.config import Config, ProjectConfig
from mr_agent.delivery import redact
from mr_agent.gitlab.fake import FakeGitLab
from mr_agent.gitlab.rest import RestGitLab
from mr_agent.guards.diff_checks import SIGNATURE, finalize_reply, reply_violations
from mr_agent.guards.secret_scan import secret_scan
from mr_agent.notices import notice_problems, notice_text
from mr_agent.models import ALLOWED, TERMINAL, Category, State, WorkItem
from mr_agent.lock import run_lock
from mr_agent.orchestrator import Context
from mr_agent.scheduler import notify_macos, run_loop
from mr_agent.stack import PUSHED_STATES
from mr_agent.store import InvalidTransition, Store
from mr_agent.ui_verify.runner import tip_sha_of, verify_mr
from mr_agent.ui_verify.testbuild import BuildCheckRefused, check_build

UI_LABEL = "⚠ UI change — needs visual check"
FAKE_TOKEN = "fake-offline-token"

app = typer.Typer(help="Resolve GitLab MR review comments, with your approval.", no_args_is_help=True)
app.add_typer(trust_app, name="trust")
app.add_typer(config_app, name="config")
app.command("doctor")(doctor)
app.command("audit")(audit)


@app.command()
def setup() -> None:
    """Connect to GitLab, store the token in the Keychain and choose projects."""
    onboarding.run()
    typer.echo("Setup complete. Start the agent with `mr-agent run`.")


def _notify(msg: str) -> None:
    """Terminal first (always visible), then the macOS banner."""
    typer.echo(terminal_safe(msg), err=True)
    notify_macos(msg)


@app.command()
def run(once: bool = typer.Option(False, "--once", help="Do a single pass and exit."),
        fake: Path | None = typer.Option(None, "--fake", help="Offline GitLab fixture (JSON)."),
        remote: Path | None = typer.Option(None, "--remote", help="Bare git repository used with --fake.")) -> None:
    """Poll GitLab and work on review threads. Runs `setup` first when there is no config."""
    try:
        check_sandbox_support()
    except SandboxUnavailable as e:
        fail(f"the agent sandbox is unavailable: {e}. Upgrade claude-agent-sdk.")
    if fake is not None:
        if remote is None:
            fail("--fake needs --remote PATH (a bare git repository)")
        gl, cfg = _fake_gitlab(fake, remote)
        token = FAKE_TOKEN
    else:
        cfg = config.load() or onboarding.run()
        token = credentials.get_token(cfg.gitlab_url)
        if not token:
            fail("No GitLab token found in the Keychain. Run `mr-agent setup`.")
        gl = RestGitLab(cfg.gitlab_url, token)
    ctx = Context(gl, open_store(), cfg, SdkRunner(count_cache_reads=cfg.limits.count_cache_reads), now=time.time, notify=_notify,
                  token_provider=lambda: token)
    if not once:  # a one-off pass must neither refuse because the agent runs nor clear its pid file
        if (other := agent_proc.read_agent(config.home())) not in (None, os.getpid()):
            fail(f"the agent is already running (pid {other}). Stop it with `mr-agent stop` first.")
        agent_proc.write_pid(config.home())
    try:
        asyncio.run(run_loop(ctx, once, lock=lambda: run_lock(config.home(), LOCK_TIMEOUT_S)))
    except KeyboardInterrupt:
        typer.echo("Stopped.")
    finally:
        if not once:
            agent_proc.clear_pid(config.home())


def _fake_gitlab(fixture: Path, remote: Path) -> tuple[FakeGitLab, Config]:
    """FakeGitLab plus an in-memory config (never saved). The project clone is made from `remote` if needed."""
    gl = FakeGitLab.from_fixture(fixture, remote)
    cfg = config.load() or Config(gitlab_url="https://fake.invalid")
    project_id = json.loads(fixture.read_text())["mr"]["project_id"]
    if project_id not in cfg.projects:
        clone = config.home() / "fake-clone"
        if not clone.exists():
            subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True, capture_output=True)
        cfg.projects[project_id] = ProjectConfig(local_path=str(clone), ci_required=False)  # the fixture has no pipelines
    return gl, cfg


# --- reading the queue ---

def _last_reasons(store: Store) -> dict[int, str]:
    return {e["item"]: e["reason"] for e in store.audit_log() if e["kind"] == "transition"}


@app.command()
def queue(json_out: bool = typer.Option(False, "--json", help="Machine-readable output (used by the Mac app).")) -> None:
    """List the items waiting for you (awaiting approval or escalated)."""
    store = open_store()
    reasons = _last_reasons(store)
    items = store.list({State.AWAITING_APPROVAL, State.ESCALATED})
    if json_out:
        print_json({"paused": store.get_flag("paused") or "", "items": [
            {"id": i.id, "project_id": i.project_id, "mr_iid": i.mr_iid, "state": i.state.value,
             "category": str(i.category) if i.category else None,
             "ui_change": bool(i.decision and i.decision.ui_change), "reason": reasons.get(i.id, "")} for i in items]})
        return
    typer.echo(f"{'ID':<4} {'MR':<8} {'STATE':<18} {'CATEGORY':<16} REASON")
    for i in items:
        ui = f"{UI_LABEL}; " if i.decision and i.decision.ui_change else ""
        typer.echo(f"{i.id:<4} {f'!{i.mr_iid}':<8} {i.state.value:<18} {str(i.category or '-'):<16} "
                   + terminal_safe(f"{ui}{reasons.get(i.id, '')}"))


def _approved_diff(i: WorkItem) -> str | None:
    """The diff of the exact commit that approval/delivery will use (base..commit), read from git."""
    sha = i.approved_sha or i.commit_sha
    wt = _worktree(i)
    if not (sha and i.base_sha and wt.exists()):
        return None
    try:
        return wtm.diff_range(wt, i.base_sha, sha)
    except (subprocess.CalledProcessError, OSError):
        return None


def _checks_line(r) -> str:
    """The `show` line about the checks. A check that did not run is never reported as ok."""
    size = f"{r.lines_changed} lines in {len(r.files_changed)} files"
    flaky = " (flaky)" if r.flaky else ""
    if r.checks_run is None:  # an older report, or a reply: nothing is known, keep the old wording
        return (f"\nChecks: build {'ok' if r.build_ok else 'FAILED'}, tests {'ok' if r.tests_ok else 'FAILED'}"
                f"{flaky}, {size}")
    if not r.checks_run:
        return (f"\nChecks: NOT RUN (no lint, build or test command is configured for this project; "
                f"nothing verified the change), {size}")

    def status(ran: bool, ok: bool) -> str:
        return "not run" if not ran else ("ok" if ok else "FAILED")

    build = status("lint" in r.checks_run or "build" in r.checks_run, r.build_ok)
    tests = status("test" in r.checks_run, r.tests_ok)
    return f"\nChecks: build {build}, tests {tests}{flaky}, {size}"


def _regression_line(r) -> str:
    """The `show` line about the regression test; a test that was not proven is never reported as proof."""
    t = r.regression_test
    if not t:
        return "Regression test: n/a"
    status, proof, files = t.get("status"), t.get("proof"), ", ".join(t.get("files") or []) or "-"
    note = f" ({t['note']})" if t.get("note") else ""
    if status == "added":
        what = {"verified": "added; FAILS on the original code, passes on the fix",
                "not_reproducing": "added, but it also PASSES on the original code: it does not reproduce the comment",
                "missing": "declared, but no test file is in the diff",
                "unverified": "added, NOT verified against the original code (no test command is configured for this project)"
                }.get(proof, "added")
        return f"Regression test: {what}: {files}"
    if status == "not_possible":
        return f"Regression test: none, could not be written{note}"
    if status == "not_needed":
        return f"Regression test: none needed{note}"
    return "Regression test: none (the agent did not say whether one is needed)"


def _evidence_rows(store: Store, i: WorkItem):
    """(newest rows, platforms with no evidence for the current build, the current tip) of an item's UI evidence."""
    all_rows = store.evidence_for_item(i.id)
    if not all_rows:
        return [], [], None
    per_platform: dict[str, int] = {}
    rows = []
    for e in all_rows:  # newest first: keep the newest three of EACH platform, so one never hides another
        if per_platform.get(e.platform, 0) < 3:
            per_platform[e.platform] = per_platform.get(e.platform, 0) + 1
            rows.append(e)
    wt = _worktree(i)
    tip = tip_sha_of(store, wt, i.project_id, i.mr_iid) if wt.exists() else None
    try:
        cfg = config.load()
        uv = cfg.projects[i.project_id].ui_verify if cfg and i.project_id in cfg.projects else None
    except Exception:
        uv = None
    missing = [p for p in (uv.resolved_targets() if uv is not None else {})
               if tip and not any(e.platform == p and e.tip_sha == tip for e in all_rows)]
    return rows, missing, tip


def _evidence_lines(store: Store, i: WorkItem) -> list[str]:
    """The UI evidence section of `show`: newest results first, older builds marked, image paths listed."""
    rows, missing, tip = _evidence_rows(store, i)
    out = [f"\nUI evidence: {p}: no evidence for the current build" for p in missing]
    for e in rows:
        older = " (older build)" if tip and e.tip_sha != tip else ""
        out.append(f"\nUI evidence ({e.status}, {e.platform}, build {e.tip_sha[:10]}){older}: {e.summary}")
        if e.dir:
            out += [f"  {p}" for p in sorted(Path(e.dir).glob("*.png"))]
            out.append(f'  open "{e.dir}"')
    return out


def _allowed_actions(i: WorkItem) -> list[str]:
    """What the CLI accepts for this item right now, in the order the Mac app shows the buttons."""
    out = []
    if i.state == State.AWAITING_APPROVAL:
        out.append("approve")
    if State.REJECTED in ALLOWED[i.state]:
        out.append("reject")
    if State.SKIPPED in ALLOWED[i.state]:
        out.append("skip")
    if i.state == State.ESCALATED and (i.plan is None or i.plan.kind in ("optional_suggestion", "unclear")):
        out.append("implement")
    if i.state not in TERMINAL and i.state not in PUSHED_STATES:
        out.append("retry")
    if i.state == State.AWAITING_APPROVAL and i.plan is not None and i.plan.kind == "code_change" \
            and i.decision is not None and i.decision.ui_change:
        out.append("ui_verify")
    return out


def _item_json(store: Store, i: WorkItem) -> dict:
    r, d, plan = i.report, i.decision, i.plan
    rows, missing, tip = _evidence_rows(store, i)
    return {
        "id": i.id, "project_id": i.project_id, "mr_iid": i.mr_iid, "discussion_id": i.discussion_id,
        "state": i.state.value, "ui_change": bool(d and d.ui_change),
        "comment": {"author": i.comment_author or "unknown", "text": i.comment_text} if i.comment_text is not None else None,
        "plan": {"kind": plan.kind, "category": str(plan.category), "summary": plan.summary,
                 "steps": list(plan.steps), "files": list(plan.files), "scenario": plan.scenario} if plan else None,
        "checks": _checks_line(r).strip() if r else None,
        "reviewer": {"verdict": r.reviewer_verdict, "notes": r.reviewer_notes} if r else None,
        "violations": list(r.violations) if r else [],
        "regression_test": r.regression_test if r else None,
        "diff": (_approved_diff(i) or r.diff) if r else None,
        "policy": {"action": d.action, "reasons": list(d.reasons)} if d else None,
        "draft_reply": finalize_reply(plan.draft_reply) if plan else None,
        "last_reason": _last_reasons(store).get(i.id, ""),
        "evidence": [{"status": e.status, "platform": e.platform, "tip": e.tip_sha,
                      "older_build": bool(tip and e.tip_sha != tip), "summary": e.summary, "dir": e.dir,
                      "images": [str(p) for p in sorted(Path(e.dir).glob("*.png"))] if e.dir else []} for e in rows],
        "missing_evidence": missing,
        "commit": {"sha": i.commit_sha, "base": i.base_sha} if i.commit_sha else None,
        "actions": _allowed_actions(i),
    }


@app.command()
def show(item_id: int = typer.Argument(..., metavar="ID"),
         json_out: bool = typer.Option(False, "--json", help="Machine-readable output (used by the Mac app).")) -> None:
    """Show everything needed to decide: comment, plan, diff, checks, reviewer notes, draft reply."""
    store = open_store()
    i = get_item(store, item_id)
    if json_out:
        print_json(_item_json(store, i))
        return
    out: list[str] = []
    out.append(f"Item {i.id}  !{i.mr_iid} (project {i.project_id})  thread {i.discussion_id}  {i.state.value}")
    if i.decision and i.decision.ui_change:
        out.append(UI_LABEL)
    if i.comment_text is not None:
        out.append(f"\nReviewer comment (untrusted text, from {terminal_safe(i.comment_author or 'unknown')}):")
        out.append("\n".join(f"  | {line}" for line in terminal_safe(i.comment_text).splitlines()))
    if i.plan:
        out.append(f"\nPlan ({i.plan.kind}, {i.plan.category}): {i.plan.summary}")
        out.append("\n".join(f"  - {s}" for s in i.plan.steps))
        out.append(f"Files: {', '.join(i.plan.files) or '-'}")
        if i.plan.scenario:
            out.append(f"Scenario: {i.plan.scenario}")
    if i.report:
        r = i.report
        out.append(_checks_line(r))
        out.append(f"Reviewer ({r.reviewer_verdict}): {r.reviewer_notes}")
        out.append(_regression_line(r))
        if r.violations:
            out.append("Violations:\n" + "\n".join(f"  - {v}" for v in r.violations))
        out.append(f"\nDiff:\n{_approved_diff(i) or r.diff}")
    if i.decision:
        out.append(f"Policy: {i.decision.action}: {'; '.join(i.decision.reasons)}")
    if i.plan:
        out.append(f"\nDraft reply:\n{finalize_reply(i.plan.draft_reply)}")
    out.append(f"\nLast reason: {_last_reasons(store).get(i.id, '-')}")
    out += _evidence_lines(store, i)
    if i.commit_sha and (wt := _worktree(i)).exists():
        out.append(f"Commit {i.commit_sha[:10]} (base {i.base_sha[:10]}); inspect: git -C {wt} show {i.commit_sha}")
    typer.echo(redact(terminal_safe("\n".join(out)), known_secrets()))


# --- decisions ---

def _worktree(item: WorkItem) -> Path:
    return config.home() / "worktrees" / f"{item.project_id}-{item.mr_iid}"


def _move(store: Store, item: WorkItem, to: State, reason: str) -> None:
    try:
        store.transition(item, to, reason)
    except InvalidTransition:
        fail(f"Item {item.id} is {item.state.value}; it cannot move to {to.value}.")


def _require_move(item: WorkItem, to: State) -> None:
    if to not in ALLOWED[item.state]:
        fail(f"Item {item.id} is {item.state.value}; it cannot move to {to.value}.")


_NOTICE_HINT = (" A reason will be posted on the thread and the thread resolved on the next pass of `mr-agent run`.")


def _notice_for(store: Store, item: WorkItem, kind: str, note: str) -> str | None:
    """The reply to post for `kind` when skip_notices is on (checked now, so a bad note changes nothing); else None."""
    cfg = config.load()
    if cfg is None or not cfg.skip_notices:
        return None
    text = notice_text(kind, note, pushed=delivery._push_audited(store, item) is not None)
    if (problems := notice_problems(text, known_secrets())):
        fail("The reason cannot be posted: " + "; ".join(problems))
    return text


def _queue_notice(store: Store, item: WorkItem, kind: str, text: str | None) -> bool:
    if text is None:
        return False
    return store.notice_add(item.project_id, item.mr_iid, item.discussion_id, kind, item.id, text, True)


def _approve(store: Store, item: WorkItem, edit: bool, reply_only: bool, reply_file: Path | None = None) -> None:
    if not reply_only and (item.plan is None or item.plan.kind == "code_change") and not _worktree(item).exists():
        fail(f"The MR worktree for item {item.id} is missing ({_worktree(item)}). Run `mr-agent run --once` to recreate it.")
    draft = finalize_reply(item.plan.draft_reply if item.plan else "")
    text = None
    if edit or reply_file is not None:
        if reply_file is not None:
            try:
                edited = reply_file.read_text()
            except (OSError, UnicodeDecodeError) as e:
                fail(f"Cannot read {reply_file}: {e}")
            if not edited.strip():
                fail("The edited reply is empty; nothing was approved.")
        else:
            edited = click.edit(text=draft)
        if edited is not None and edited.strip() != draft.strip():
            text = edited.strip()
            if not text.removesuffix(SIGNATURE.strip()).strip():
                fail("The edited reply is empty; nothing was approved.")
            # early feedback; delivery re-checks the reply before posting
            problems = reply_violations(finalize_reply(text)) + [f"secret: {v}" for v in secret_scan([text], known_secrets())]
            if problems:
                fail("The edited reply is not allowed: " + "; ".join(problems))
    try:
        delivery.approve(store, item, text, _worktree(item), reply_only=reply_only, notify=typer.echo)
    except (ValueError, subprocess.CalledProcessError) as e:
        fail(f"Cannot approve item {item.id}: {e}")
    typer.echo(f"Item {item.id} approved. It will be delivered on the next pass of `mr-agent run`.")


@app.command()
@locked
def approve(item_ids: list[int] = typer.Argument(..., metavar="ID..."),
            edit_reply: bool = typer.Option(False, "--edit-reply", help="Edit the draft reply in $EDITOR (one ID only)."),
            reply_file: Path | None = typer.Option(None, "--reply-file", help="Use the reply in this file instead of the draft (one ID only).")) -> None:
    """Approve the validated commit and reply of one or more items. Delivery happens in `run`; nothing is pushed here.

    With several IDs each item is approved on its own: one that cannot be approved is reported and skipped, the
    others still go through, and the exit code is 1 if any failed."""
    ids = list(dict.fromkeys(item_ids))
    if (edit_reply or reply_file is not None) and len(ids) > 1:
        fail("--edit-reply and --reply-file work on one item at a time.")
    if edit_reply and reply_file is not None:
        fail("Use either --edit-reply or --reply-file, not both.")
    store = open_store()
    failed: list[int] = []
    for item_id in ids:
        try:
            item = get_item(store, item_id)
            if item.state != State.AWAITING_APPROVAL:
                fail(f"Item {item_id} is {item.state.value}; only AWAITING_APPROVAL items can be approved.")
            _approve(store, item, edit_reply, reply_only=False, reply_file=reply_file)
        except typer.Exit:
            failed.append(item_id)
    if len(ids) > 1:
        typer.echo(f"Approved {len(ids) - len(failed)} of {len(ids)} items."
                   + (f" Not approved: {', '.join(map(str, failed))}." if failed else ""))
    if failed:
        raise typer.Exit(1)


@app.command()
@locked
def reply(item_id: int = typer.Argument(..., metavar="ID")) -> None:
    """Answer the thread and resolve it without changing code. Opens $EDITOR on the reply."""
    store = open_store()
    item = get_item(store, item_id)
    if item.state == State.ESCALATED and item.plan is not None:
        # ESCALATED has no direct edge to APPROVED: walk the normal path, each step audited.
        for to in (State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING, State.AWAITING_APPROVAL):
            _move(store, item, to, "user chose to reply only")
    elif item.state != State.AWAITING_APPROVAL:
        fail(f"Item {item_id} is {item.state.value}; reply works on AWAITING_APPROVAL or ESCALATED items with a plan.")
    try:
        _approve(store, item, edit=True, reply_only=True)
    except typer.Exit:
        if item.state == State.AWAITING_APPROVAL:  # reached it by walking: park it again, never leave it half-way
            store.transition(item, State.ESCALATED, "reply cancelled")
        raise
    _discard_commit(store, item)  # a reply-only approval must not leave an unapproved commit stacked in the worktree


def _discard_commit(store: Store, item: WorkItem) -> None:
    """Drop the item's unpushed commit and re-triage the items stacked on it (stack.discard_commit)."""
    if warning := stack.discard_commit(store, item, _worktree(item)):
        typer.echo(f"Warning: {warning}", err=True)


@app.command()
@locked
def reject(item_id: int = typer.Argument(..., metavar="ID"),
           note: str = typer.Option("", "--note", help="The reason; posted on the thread when skip_notices is on.")) -> None:
    """Reject the work: drop its commit and demote the category one trust level.

    Rejecting an agent's proposed skip posts nothing: the item is escalated instead."""
    store = open_store()
    item = get_item(store, item_id)
    _require_move(item, State.REJECTED)
    if item.plan is not None and item.plan.kind == "skip":
        # "Do not skip this": nothing is posted (the proposed reason was never sent); a person decides what to do next
        item.plan.kind = "unclear"
        _move(store, item, State.ESCALATED, f"agent skip rejected: {note}" if note else "agent skip rejected")
        store.audit("reject", {"item": item.id, "note": note})
        trust.demote(store, str(Category.skip), "rejected", notify=typer.echo)
        typer.echo(f"Item {item.id}: the proposed skip was rejected; it is escalated (`implement` or `skip` decide it).")
        return
    text = _notice_for(store, item, "rejected", note)
    _discard_commit(store, item)
    _move(store, item, State.REJECTED, f"rejected: {note}" if note else "rejected")
    store.audit("reject", {"item": item.id, "note": note})
    _queue_notice(store, item, "rejected", text)
    trust.demote(store, str(item.category or (item.plan.category if item.plan else Category.other)), "rejected",
                 notify=typer.echo)
    typer.echo(f"Item {item.id} rejected.")


@app.command()
@locked
def retry(item_id: int = typer.Argument(..., metavar="ID"),
          guidance: str = typer.Option(..., "--guidance", help="Your hint for the next attempt.")) -> None:
    """Plan and implement again with your guidance; the previous unpushed commit is dropped."""
    store = open_store()
    item = get_item(store, item_id)
    if item.state in TERMINAL or item.state in PUSHED_STATES:
        fail(f"Item {item_id} is {item.state.value}; it cannot be retried.")
    _discard_commit(store, item)
    item.guidance, item.attempts, item.commit_sha, item.approved_sha = guidance, 0, None, None
    store.audit("retry", {"item": item.id, "from": item.state.value})
    if item.state == State.TRIAGED:
        store.save(item)
    else:
        _move(store, item, State.TRIAGED, "retry with user guidance")
    typer.echo(f"Item {item.id} will be planned again on the next pass.")


@app.command()
@locked
def skip(item_id: int = typer.Argument(..., metavar="ID"),
         note: str = typer.Option("", "--note", help="The reason; posted on the thread when skip_notices is on.")) -> None:
    """Leave the thread to a human; drops the item's unpushed commit."""
    store = open_store()
    item = get_item(store, item_id)
    _require_move(item, State.SKIPPED)
    text = _notice_for(store, item, "skipped", note)
    _discard_commit(store, item)
    _move(store, item, State.SKIPPED, "skipped by user")
    queued = _queue_notice(store, item, "skipped", text)
    typer.echo(f"Item {item.id} skipped." + (_NOTICE_HINT if queued else ""))


@app.command()
@locked
def implement(item_id: int = typer.Argument(..., metavar="ID")) -> None:
    """Implement an escalated optional suggestion or unclear comment anyway."""
    store = open_store()
    item = get_item(store, item_id)
    if item.state != State.ESCALATED or (item.plan and item.plan.kind not in ("optional_suggestion", "unclear")):
        fail(f"Item {item_id} is not an escalated optional suggestion or unclear comment.")
    _move(store, item, State.TRIAGED, "user chose to implement")
    if item.plan:
        item.plan.kind = "code_change"
        store.save(item)
        _move(store, item, State.PLANNED, "user chose to implement")
    typer.echo(f"Item {item.id} will be implemented on the next pass.")


@app.command()
def status(json_out: bool = typer.Option(False, "--json", help="Machine-readable output (used by the Mac app).")) -> None:
    """Show whether the agent runs, whether it is paused and how many tokens it used today."""
    store = open_store()
    pid = agent_proc.read_agent(config.home())
    paused = store.get_flag("paused") or ""
    cfg = config.load()
    limit = cfg.limits.tokens_per_day if cfg else 0
    if json_out:
        recent = [{"ts": e["ts"], "item": e["item"], "reason": e["reason"]}
                  for e in reversed(store.audit_log()) if e["kind"] == "transition"][:8]
        print_json({"running": pid is not None, "pid": pid, "paused": paused, "tokens_today": store.tokens_today(),
                     "tokens_per_day": limit, "recent": recent})
        return
    typer.echo(f"Agent: {f'running (pid {pid})' if pid else 'not running'}" + (f", paused ({paused})" if paused else ""))
    typer.echo(f"Tokens today: {store.tokens_today():,}" + (f" of {limit:,}" if limit else ""))


@app.command()
def start() -> None:
    """Start `mr-agent run` in the background (log: <home>/agent.log)."""
    try:
        pid = agent_proc.start(config.home())
    except agent_proc.AlreadyRunning as e:
        fail(str(e))
    typer.echo(f"Agent started (pid {pid}).")


@app.command()
def stop() -> None:
    """Stop the background agent (it finishes cleanly, like Ctrl-C in `run`)."""
    typer.echo("Stop requested." if agent_proc.stop(config.home()) else "The agent is not running.")


def _mb(n: int) -> str:
    return f"{n / 1_000_000:,.0f} MB"


@locked
def _clean_delete(ids: list[str]) -> None:
    store, cfg = open_store(), config.load()
    if cfg is None:
        fail("No configuration yet. Run `mr-agent setup`.")
    refused = False
    for cid in ids:
        try:
            cleaning.delete(store, cfg, config.home(), cid)
            typer.echo(f"Deleted {cid}.")
        except cleaning.CleanRefused as e:
            typer.echo(f"Error: {e}", err=True)
            refused = True
        except (subprocess.CalledProcessError, OSError) as e:
            detail = (getattr(e, "stderr", "") or str(e)).strip()[:200]
            typer.echo(f"Error: {cid} could not be removed: {detail}", err=True)
            refused = True
    if refused:
        raise typer.Exit(1)


@app.command()
def clean(ids: list[str] = typer.Argument(None, metavar="[ID...]", help="Worktree ids, like 129-597."),
          json_out: bool = typer.Option(False, "--json", help="Machine-readable list (deletes nothing)."),
          yes: bool = typer.Option(False, "--yes", help="Delete the named worktrees without asking."),
          fetch: bool = typer.Option(False, "--fetch", help="Refresh remote refs first (slower, more accurate).")) -> None:
    """List finished worktrees and delete the ones you approve (never one with unsaved work)."""
    cfg = config.load()
    if cfg is None:
        fail("No configuration yet. Run `mr-agent setup`.")
    if yes and json_out:
        fail("--json lists only; it cannot be combined with --yes.")
    if yes:
        if not ids:
            fail("--yes needs the worktree ids to delete (see `mr-agent clean`).")
        _clean_delete(list(dict.fromkeys(ids)))
        return
    found = cleaning.candidates(open_store(), cfg, config.home(), fetch=fetch or not json_out)
    if json_out:
        print_json({"candidates": [c.to_dict() for c in found]})
        return
    if ids:
        found = [c for c in found if c.id in ids]
    if not found:
        typer.echo("Nothing to clean.")
        return
    for c in found:
        states = ", ".join(f"{n} {s}" for s, n in c.states.items()) or "no items"
        label = f"!{c.mr_iid}" if c.kind in ("finished", "orphan") else f"project {c.project_id}"
        typer.echo(f"{c.id}  {label}  {_mb(c.bytes)}  {c.kind} ({states})")
        if not c.safe:
            typer.echo(f"  kept: {c.reason}")
        elif typer.confirm(f"  Delete {c.path}?", default=False):
            _clean_delete([c.id])


@app.command()
def pause() -> None:
    """Stop all agent work and delivery until `resume`. Works mid-pass: the agent stops before its next item."""
    store = open_store()
    store.set_flag("paused", "user")
    store.audit("pause", {})
    typer.echo("Paused.")


@app.command()
def resume() -> None:
    """Clear the pause flag, including a pause set by a usage limit."""
    store = open_store()
    was = store.get_flag("paused") or ""
    store.set_flag("paused", "")
    store.audit("resume", {"was": was})
    typer.echo(f"Resumed (was paused: {was})." if was else "Resumed (it was not paused).")


# --- UI verification (optional) ---

def _raise_interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def _purge_evidence(store: Store) -> int:
    """Delete every evidence directory under the evidence root and every evidence row. Returns directories removed."""
    root = config.home() / "evidence"
    removed = 0
    if root.is_dir():
        for child in list(root.iterdir()):
            removed += sum(1 for _ in child.glob("*")) if child.is_dir() else 0
            shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
    store.evidence_forget(store.evidence_item_ids())
    return removed


@app.command("ui-verify")
def ui_verify(
    mr: int | None = typer.Argument(None, metavar="MR", help="MR number (!597 is 597)."),
    item: int | None = typer.Option(None, "--item", help="Only this item."),
    project: int | None = typer.Option(None, "--project", help="Project id (needed when several are monitored)."),
    platform: str | None = typer.Option(None, "--platform", help="Only this platform (ios or android); default: every configured one."),
    purge: bool = typer.Option(False, "--purge", help="Delete all UI evidence and exit."),
    test_build: bool = typer.Option(False, "--test-build", help="Only try the build command on the clone's HEAD (no MR, no agent, no tokens)."),
    json_out: bool = typer.Option(False, "--json", help="With --test-build: machine-readable result."),
) -> None:
    """Build an MR's current tip once and let the agent photograph the screen of each UI item that waits for approval.

    Optional and off by default (`[projects.N.ui_verify]`). It never changes an item; you still decide. Slow (a build)
    and it costs money: run it on purpose."""
    store = open_store()
    if purge:
        typer.echo(f"Purged {_purge_evidence(store)} evidence directories.")
        return
    if mr is None and not test_build:
        fail("Give the MR number, for example `mr-agent ui-verify 597`.")
    cfg = config.load()
    if cfg is None:
        fail("No configuration yet. Run `mr-agent setup`.")
    if project is None:
        if len(cfg.projects) != 1:
            fail(f"Several projects are monitored ({', '.join(map(str, cfg.projects)) or 'none'}); pass --project ID.")
        project = next(iter(cfg.projects))
    if test_build:
        if platform is None:
            fail("--test-build needs --platform (ios or android).")
        if store.evidence_running():
            fail("a UI verification is already running; try again when it ends.")
        try:
            result = check_build(cfg, config.home(), project, platform)
        except BuildCheckRefused as e:
            fail(str(e))
        except (subprocess.CalledProcessError, OSError) as e:
            fail(f"could not build: {(getattr(e, 'stderr', '') or str(e)).strip()[:300]}")
        if json_out:
            print_json(result)
        else:
            typer.echo(terminal_safe(result["message"]))
        if not result["ok"] and not json_out:   # --json callers (the app) read "ok" from the document
            raise typer.Exit(1)
        return
    if not any((i.project_id, i.mr_iid) == (project, mr) for i in store.list()):
        fail(f"No items for !{mr} in project {project}.")
    try:  # SIGTERM must unwind like Ctrl-C so the build is killed and the copy and simulator are cleaned up
        signal.signal(signal.SIGTERM, _raise_interrupt)
    except ValueError:  # not the main thread
        pass
    uv = cfg.projects[project].ui_verify if project in cfg.projects else None
    configured = list(uv.resolved_targets()) if uv is not None else []
    if platform is not None and platform not in configured:
        fail(f"Platform {platform!r} is not configured for project {project} (configured: "
             f"{', '.join(configured) or 'none'}).")
    platforms: list[str | None] = [platform] if platform else (configured or [None])
    failed = False
    for p in platforms:
        rows = asyncio.run(verify_mr(store, cfg, SdkRunner(count_cache_reads=cfg.limits.count_cache_reads),
                                     config.home(), project, mr, platform=p,
                                     item_ids=[item] if item is not None else None))
        label = f" on {p}" if p and len(configured) > 1 else ""
        if not rows and uv is None:
            fail(f"UI verification is not set up for project {project}: add a [projects.{project}.ui_verify] block "
                 "to config.toml (see the README, \"UI verification\").")
        if not rows:
            typer.echo(f"Nothing to verify for !{mr}{label}: no item waits for approval with a UI change and without "
                       "evidence for the current build.")
            continue
        if all(e.status == "running" for e in rows):
            typer.echo(f"Another verification is already running (pid {rows[0].pid}); try again when it ends.")
            break
        for e in rows:
            typer.echo(terminal_safe(f"item {e.item_id} [{e.platform}]: {e.status} — {e.summary}"))
        failed = failed or any(e.status in ("error", "unavailable") for e in rows)
    if failed:
        raise typer.Exit(1)


app.command("verify-ui", hidden=True)(ui_verify)


# --- cost ---

@app.command()
def cost(days: float = typer.Option(1.0, "--days", help="Look back this many days (default 1).")) -> None:
    """Show where the agent's tokens went: by role, by model, by item, and the failed or capped calls."""
    store = open_store()
    calls = store.calls_since(time.time() - days * 86400)
    if not calls:
        typer.echo(f"No agent calls recorded in the last {days:g} day(s).")
        return
    tokens = sum(c["tokens"] for c in calls)
    usd = sum(c["usd"] for c in calls)
    typer.echo(f"Last {days:g} day(s): {len(calls)} agent calls, {tokens:,} tokens (≈ ${usd:.2f} estimate)")

    def table(title: str, key) -> None:
        groups: dict[str, list[dict]] = {}
        for c in calls:
            groups.setdefault(key(c), []).append(c)
        typer.echo(f"\n{title}:")
        for name, cs in sorted(groups.items(), key=lambda kv: -sum(c["tokens"] for c in kv[1])):
            t = sum(c["tokens"] for c in cs)
            typer.echo(f"  {name:<14} {len(cs):>3} calls  {t:>11,} tokens  (avg {t // len(cs):,})  ≈ ${sum(c['usd'] for c in cs):.2f}")

    table("By role", lambda c: c["role"])
    table("By model", lambda c: c["model"] or "-")
    failed = [c for c in calls if not c["ok"]]
    if failed:
        typer.echo(f"\nFailed or capped calls (charged what they streamed): {len(failed)}, "
                   f"{sum(c['tokens'] for c in failed):,} tokens")
    items: dict[int, list] = {}
    for c in calls:
        if c["item_id"] is not None:
            items.setdefault(c["item_id"], []).append(c)
    if items:
        typer.echo("\nMost expensive items:")
        for item_id, cs in sorted(items.items(), key=lambda kv: -sum(c["tokens"] for c in kv[1]))[:5]:
            typer.echo(f"  item {item_id}  !{cs[0]['mr_iid']}  {sum(c['tokens'] for c in cs):,} tokens  ({len(cs)} calls)")
    cfg = config.load()
    if cfg is not None:
        typer.echo(f"\nToday against the daily limit: {store.tokens_today():,} of {cfg.limits.tokens_per_day:,} tokens")
