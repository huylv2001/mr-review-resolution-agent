"""The `mr-agent` command line: setup, the run loop and every human-in-the-loop command."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import click
import typer

from mr_agent import config, credentials, delivery, onboarding, trust, worktree as wtm
from mr_agent.agents.runner import SdkRunner
from mr_agent.cli_common import LOCK_TIMEOUT_S, fail, get_item, known_secrets, locked, open_store, terminal_safe
from mr_agent.cli_trust import audit, trust_app
from mr_agent.config import Config, ProjectConfig
from mr_agent.delivery import redact
from mr_agent.gitlab.fake import FakeGitLab
from mr_agent.gitlab.rest import RestGitLab
from mr_agent.guards.diff_checks import SIGNATURE, finalize_reply
from mr_agent.models import TERMINAL, Category, State, WorkItem
from mr_agent.lock import run_lock
from mr_agent.orchestrator import PUSHED_STATES, Context
from mr_agent.scheduler import notify_macos, run_loop
from mr_agent.store import InvalidTransition, Store

UI_LABEL = "⚠ UI change — needs visual check"
FAKE_TOKEN = "fake-offline-token"

app = typer.Typer(help="Resolve GitLab MR review comments, with your approval.", no_args_is_help=True)
app.add_typer(trust_app, name="trust")
app.command("audit")(audit)


@app.command()
def setup() -> None:
    """Connect to GitLab, store the token in the Keychain and choose projects."""
    onboarding.run()
    typer.echo("Setup complete. Start the agent with `mr-agent run`.")


@app.command()
def run(once: bool = typer.Option(False, "--once", help="Do a single pass and exit."),
        fake: Path | None = typer.Option(None, "--fake", help="Offline GitLab fixture (JSON)."),
        remote: Path | None = typer.Option(None, "--remote", help="Bare git repository used with --fake.")) -> None:
    """Poll GitLab and work on review threads. Runs `setup` first when there is no config."""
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
    ctx = Context(gl, open_store(), cfg, SdkRunner(), now=time.time, notify=notify_macos,
                  token_provider=lambda: token)
    try:
        asyncio.run(run_loop(ctx, once, lock=lambda: run_lock(config.home(), LOCK_TIMEOUT_S)))
    except KeyboardInterrupt:
        typer.echo("Stopped.")


def _fake_gitlab(fixture: Path, remote: Path) -> tuple[FakeGitLab, Config]:
    """FakeGitLab plus an in-memory config (never saved). The project clone is made from `remote` if needed."""
    gl = FakeGitLab.from_fixture(fixture, remote)
    cfg = config.load() or Config(gitlab_url="https://fake.invalid")
    project_id = json.loads(fixture.read_text())["mr"]["project_id"]
    if project_id not in cfg.projects:
        clone = config.home() / "fake-clone"
        if not clone.exists():
            subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True, capture_output=True)
        cfg.projects[project_id] = ProjectConfig(local_path=str(clone))
    return gl, cfg


# --- reading the queue ---

def _last_reasons(store: Store) -> dict[int, str]:
    return {e["item"]: e["reason"] for e in store.audit_log() if e["kind"] == "transition"}


@app.command()
def queue() -> None:
    """List the items waiting for you (awaiting approval or escalated)."""
    store = open_store()
    reasons = _last_reasons(store)
    typer.echo(f"{'ID':<4} {'MR':<8} {'STATE':<18} {'CATEGORY':<16} REASON")
    for i in store.list({State.AWAITING_APPROVAL, State.ESCALATED}):
        ui = f"{UI_LABEL}; " if i.decision and i.decision.ui_change else ""
        typer.echo(f"{i.id:<4} {f'!{i.mr_iid}':<8} {i.state.value:<18} {str(i.category or '-'):<16} "
                   + terminal_safe(f"{ui}{reasons.get(i.id, '')}"))


@app.command()
def show(item_id: int = typer.Argument(..., metavar="ID")) -> None:
    """Show everything needed to decide: comment, plan, diff, checks, reviewer notes, draft reply."""
    store = open_store()
    i = get_item(store, item_id)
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
    if i.report:
        r = i.report
        out.append(f"\nChecks: build {'ok' if r.build_ok else 'FAILED'}, tests {'ok' if r.tests_ok else 'FAILED'}"
                   f"{' (flaky)' if r.flaky else ''}, {r.lines_changed} lines in {len(r.files_changed)} files")
        out.append(f"Reviewer ({r.reviewer_verdict}): {r.reviewer_notes}")
        if r.violations:
            out.append("Violations:\n" + "\n".join(f"  - {v}" for v in r.violations))
        out.append(f"\nDiff:\n{r.diff}")
    if i.decision:
        out.append(f"Policy: {i.decision.action}: {'; '.join(i.decision.reasons)}")
    if i.plan:
        out.append(f"\nDraft reply:\n{finalize_reply(i.plan.draft_reply)}")
    out.append(f"\nLast reason: {_last_reasons(store).get(i.id, '-')}")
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


def _approve(store: Store, item: WorkItem, edit: bool, reply_only: bool) -> None:
    if not reply_only and (item.plan is None or item.plan.kind == "code_change") and not _worktree(item).exists():
        fail(f"The MR worktree for item {item.id} is missing ({_worktree(item)}). Run `mr-agent run --once` to recreate it.")
    draft = finalize_reply(item.plan.draft_reply if item.plan else "")
    text = None
    if edit:
        edited = click.edit(text=draft)
        if edited is not None and edited.strip() != draft.strip():
            text = edited.strip()
            if not text.removesuffix(SIGNATURE.strip()).strip():
                fail("The edited reply is empty; nothing was approved.")
    try:
        delivery.approve(store, item, text, _worktree(item), reply_only=reply_only)
    except (ValueError, subprocess.CalledProcessError) as e:
        fail(f"Cannot approve item {item.id}: {e}")
    typer.echo(f"Item {item.id} approved. It will be delivered on the next pass of `mr-agent run`.")


@app.command()
@locked
def approve(item_id: int = typer.Argument(..., metavar="ID"),
            edit_reply: bool = typer.Option(False, "--edit-reply", help="Edit the draft reply in $EDITOR.")) -> None:
    """Approve the validated commit and reply. Delivery happens in `run`; nothing is pushed here."""
    store = open_store()
    item = get_item(store, item_id)
    if item.state != State.AWAITING_APPROVAL:
        fail(f"Item {item_id} is {item.state.value}; only AWAITING_APPROVAL items can be approved.")
    _approve(store, item, edit_reply, reply_only=False)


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
    """Reset the MR worktree to the item's base_sha (R19), discarding the item and every unpushed commit above it.

    Commits are never rebased or dropped one by one: a rewritten later commit would stay in the history that the
    next approved SHA is pushed with, unapproved and unscanned. Instead every later unpushed item that holds a
    commit (or is mid-implementation) goes back to TRIAGED with reason stack_reset and loses its commit_sha,
    approved_sha and base_sha, so it is planned again from scratch. ESCALATED items with a commit are re-triaged
    too; ESCALATED items without one wait for you as before. Items already pushed are never touched; items
    without a commit take their base when implementation starts, so they need no change."""
    if not item.commit_sha or item.state in PUSHED_STATES:
        return
    wt = _worktree(item)
    if not wt.exists() or not item.base_sha or not wtm.is_ancestor(wt, item.base_sha, "HEAD"):
        typer.echo(f"Warning: could not reset the worktree {wt} to {item.base_sha[:10] or '?'}; "
                   "check it by hand before approving other items of this MR.", err=True)
        return
    wtm.reset_to(wt, item.base_sha)
    for other in store.list():
        if ((other.project_id, other.mr_iid) != (item.project_id, item.mr_iid) or other.id <= item.id
                or other.state in TERMINAL | PUSHED_STATES
                or not (other.commit_sha or other.state in (State.IMPLEMENTING, State.VALIDATING))):
            continue
        other.commit_sha = other.approved_sha = None
        other.base_sha = ""
        _move(store, other, State.TRIAGED, "stack_reset")


@app.command()
@locked
def reject(item_id: int = typer.Argument(..., metavar="ID"), note: str = typer.Option("", "--note")) -> None:
    """Reject the work: drop its commit and demote the category one trust level."""
    store = open_store()
    item = get_item(store, item_id)
    _move(store, item, State.REJECTED, f"rejected: {note}" if note else "rejected")
    store.audit("reject", {"item": item.id, "note": note})
    trust.demote(store, str(item.category or (item.plan.category if item.plan else Category.other)), "rejected")
    _discard_commit(store, item)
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
def skip(item_id: int = typer.Argument(..., metavar="ID")) -> None:
    """Leave the thread to a human; drops the item's unpushed commit."""
    store = open_store()
    item = get_item(store, item_id)
    _move(store, item, State.SKIPPED, "skipped by user")
    _discard_commit(store, item)
    typer.echo(f"Item {item.id} skipped.")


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
@locked
def pause() -> None:
    """Stop all agent work and delivery until `resume`."""
    store = open_store()
    store.set_flag("paused", "user")
    store.audit("pause", {})
    typer.echo("Paused.")


@app.command()
@locked
def resume() -> None:
    """Clear the pause flag, including a pause set by a usage limit."""
    store = open_store()
    was = store.get_flag("paused") or ""
    store.set_flag("paused", "")
    store.audit("resume", {"was": was})
    typer.echo(f"Resumed (was paused: {was})." if was else "Resumed (it was not paused).")
