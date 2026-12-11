"""Orchestrator (spec §5.2, §5.9): drives one MR's work items through the state machine.

One worktree per MR; threads are processed sequentially by item id, each code change as one stacked commit
whose base_sha is the worktree HEAD when the item starts implementing. stack.reconcile_stack brings the worktree
in line with the live items' commits at the start of every pass. Nothing here talks to GitLab on the
user's behalf: approved items are handed to delivery.deliver_step.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from mr_agent import config, credentials, delivery, policy, stack, trust, worktree as wtm
from mr_agent.agents.poteto import SandboxUnavailable, implement
from mr_agent.agents.resolution import render_comment, resolve_comment
from mr_agent.agents.runner import AgentRunner, Meter, Spend
from mr_agent.collector import _is_trusted
from mr_agent.config import Config, PolicyConfig, ProjectConfig
from mr_agent.gitlab.base import AuthError, GitLabClient
from mr_agent.guards.diff_checks import reply_violations
from mr_agent.guards.secret_scan import added_lines, delivery_secrets, secret_scan
from mr_agent.notices import notice_text
from mr_agent.owner import owner_id
from mr_agent.models import TERMINAL, Category, Discussion, MergeRequest, State, ValidationReport, WorkItem
from mr_agent.store import Store
from mr_agent.ui_verify import retention
from mr_agent.validation import (ValidationSandboxUnavailable, build_report, configured_checks, regression_report,
                                 run_checks)

WORK_STATES = {State.NEW, State.TRIAGED, State.PLANNED, State.IMPLEMENTING, State.VALIDATING}
PUSHED_STATES = stack.PUSHED_STATES
DELIVERY_STATES = {State.APPROVED} | PUSHED_STATES
CONTEXT_LINES = 20
REVERT_WINDOW_S = 14 * 86400
_ITEM_TRAILER = "mr-agent-item:"


@dataclass
class Context:
    gl: GitLabClient
    store: Store
    cfg: Config
    runner: AgentRunner
    now: Callable[[], float]
    notify: Callable[[str], None]
    home: Path | None = None  # defaults to config.home()
    token_provider: Callable[[], str] | None = None  # defaults to the keychain
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def token(self) -> str:
        return self.token_provider() if self.token_provider else credentials.get_token(self.cfg.gitlab_url) or ""

    def secrets(self) -> list[str]:
        return delivery_secrets(self.token())


class _Paused(Exception):
    """The daily AI budget ran out; stop processing until the user resumes."""


def commit_message(item: WorkItem) -> str:
    return f"mr-agent: address review thread {item.discussion_id}\n\n{_ITEM_TRAILER} {item.id}\n"


async def process_mr(ctx: Context, mr: MergeRequest) -> None:
    """Advance every non-terminal item of the MR: agent work in id order, then delivery, then revert checks."""
    store = ctx.store
    project = ctx.cfg.projects.get(mr.project_id)
    if store.get_flag("paused") or project is None:
        return
    mine = [i for i in store.list() if (i.project_id, i.mr_iid) == (mr.project_id, mr.iid)]
    active = [i for i in mine if i.state not in TERMINAL]
    reverts = _revert_candidates(ctx, mine)
    if not active and not reverts:
        return
    wt = wtm.ensure_worktree(project, mr, ctx.home or config.home())
    stack.reconcile_stack(store, mr, wt)

    discussions = {d.id: d for d in ctx.gl.list_discussions(mr.project_id, mr.iid)}
    for item in active:
        if store.get_flag("paused"):  # `mr-agent pause` is lock-free: honour it between items
            return
        item = store.get(item.id)
        if item.state in WORK_STATES:
            try:
                await _run_item(ctx, mr, project, wt, item, discussions.get(item.discussion_id))
            except _Paused:
                return
    for item in _delivery_items(ctx, mr, DELIVERY_STATES):
        if store.get_flag("paused"):
            return
        _deliver(ctx, mr, wt, item)
    _check_reverts(ctx, mr, wt, reverts)


# --- agent work: NEW -> ... -> AWAITING_APPROVAL / APPROVED / ESCALATED ---

async def _run_item(ctx, mr, project, wt, item, discussion) -> None:
    try:
        await asyncio.wait_for(_advance(ctx, mr, project, wt, item, discussion), timeout=ctx.cfg.thread_timeout_s)
    except TimeoutError:
        item = _discard_attempt(ctx, wt, item)
        if item.state in WORK_STATES:
            ctx.store.transition(item, State.FAILED, "timeout")
            ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} timed out")
    except _AgentError as e:
        err = e.__cause__
        item = _discard_attempt(ctx, wt, item)
        ctx.store.audit("error", {"item": item.id, "state": item.state.value,
                                  "error": delivery.redact(f"{type(err).__name__}: {err}", _safe_secrets(ctx))[:500]})
        item.attempts += 1
        if item.attempts > _policy_cfg(ctx.cfg, project).max_retries:
            ctx.store.transition(item, State.FAILED, f"agent error: {type(err).__name__}")
            ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} failed: agent error")
        else:
            ctx.store.save(item)  # same state: the call is retried next pass


def _discard_attempt(ctx, wt, item: WorkItem) -> WorkItem:
    """Reload the item and drop any half-done edits of an interrupted implementation."""
    item = ctx.store.get(item.id)
    if item.state in (State.IMPLEMENTING, State.VALIDATING):
        wtm.reset_to(wt, item.base_sha)
    return item


def _safe_secrets(ctx) -> list[str]:
    try:
        return ctx.secrets()
    except Exception:
        return []


class _AgentError(Exception):
    """An agent call raised; the original exception is the __cause__."""


async def _agent_call(ctx, call: Callable[[int, Meter], Awaitable[tuple]], role: str = "agent", model: str = "",
                      item: WorkItem | None = None):
    """Run one agent call with today's remaining token budget and record what it used.

    `call(budget, meter)` returns (result, Spend). If it raises or is cancelled (thread timeout) it is charged the
    tokens the runner had streamed so far (`meter.tokens`; nothing streamed means 0). SandboxUnavailable is raised
    before any model call, so it costs nothing (`run` checks it at startup anyway)."""
    budget = _budget(ctx)
    meter = Meter()

    def log(spend: Spend, ok: bool) -> None:
        ctx.store.record_call(item.id if item else None, item.project_id if item else None,
                              item.mr_iid if item else None, role, model, spend.usd, ok, tokens=spend.tokens)

    try:
        out, spend = await call(budget, meter)
    except SandboxUnavailable as e:
        raise _AgentError() from e
    except BaseException as e:
        spend = Spend(tokens=meter.tokens)  # the dollar cost of a failed call is unknown
        ctx.store.add_usage(spend.tokens)
        log(spend, False)
        if isinstance(e, Exception):
            raise _AgentError() from e
        raise
    ctx.store.add_usage(spend.tokens)
    ctx.store.add_cost(spend.usd)
    log(spend, not spend.capped)
    return out


async def _advance(ctx, mr, project, wt, item: WorkItem, discussion: Discussion | None) -> None:
    store = ctx.store
    if discussion is None:
        store.transition(item, State.SKIPPED, "discussion_gone")
        return
    discussion = _trusted_view(ctx, mr, discussion)  # only trusted authors' notes reach the agents
    if item.state in (State.IMPLEMENTING, State.VALIDATING) and item.plan and item.plan.kind == "code_change":
        _resume_interrupted(ctx, mr, wt, item)
    if item.state == State.NEW:
        store.transition(item, State.TRIAGED, "triaged")
    if item.state == State.TRIAGED:
        await _plan(ctx, mr, wt, item, discussion)
        if item.state != State.PLANNED:
            return
    if item.plan.kind != "code_change":
        _reply_only(ctx, project, wt, item)
        return
    if item.state == State.PLANNED:
        _budget(ctx)
        item.base_sha, item.commit_sha, item.approved_sha, item.attempts = wtm.head(wt), None, None, 0
        store.transition(item, State.IMPLEMENTING, "implementing")
    while item.state == State.IMPLEMENTING:
        await _implement_and_validate(ctx, project, wt, item, discussion)


def _resume_interrupted(ctx, mr, wt, item: WorkItem) -> None:
    """An item found mid-implementation was interrupted (crash/restart). Uncommitted edits are already gone
    (ensure_worktree). If HEAD descends from base_sha and the commits above it belong to no other item (its own
    orphan commit, or anything foreign), reset to base_sha and implement again; if base_sha is not below HEAD or
    another item's commit is in between, plan again from the current HEAD."""
    head = wtm.head(wt)
    if head != item.base_sha:
        owned = {i.commit_sha for i in ctx.store.list() if (i.project_id, i.mr_iid) == (mr.project_id, mr.iid)
                 and i.id != item.id and i.state not in TERMINAL and i.commit_sha}
        if not (item.base_sha and wtm.is_ancestor(wt, item.base_sha, head)
                and owned.isdisjoint(wtm.rev_list(wt, f"{item.base_sha}..{head}"))):
            ctx.store.transition(item, State.TRIAGED, "base_moved")
            return
        wtm.reset_to(wt, item.base_sha)
    if item.state == State.VALIDATING:
        ctx.store.transition(item, State.IMPLEMENTING, "resumed")


def _trusted_view(ctx, mr, discussion: Discussion) -> Discussion:
    """The thread as the agents may see it: system notes are dropped by render_comment already; notes of
    untrusted authors (drive-by commenters, bots) are removed so they cannot steer the model. The agent's own
    earlier replies (written as the token's user) are kept for context."""
    me = ctx.gl.current_user()
    notes = [n for n in discussion.notes if n.system or n.author.id == me.id or _is_trusted(ctx.gl, ctx.cfg, mr.project_id, n)]
    return replace(discussion, notes=notes)


async def _plan(ctx, mr, wt, item, discussion) -> None:
    context = _code_context(wt, discussion)
    plan = await _agent_call(ctx, lambda budget, meter: resolve_comment(
        ctx.runner, mr, discussion, context, item.guidance, ctx.cfg, budget, wt=wt, meter=meter),
        role="plan", model=ctx.cfg.model_for("plan"), item=item)
    if plan is None:
        _escalate(ctx, item, "resolution agent returned no plan")
        return
    item.plan, item.category = plan, plan.category
    if plan.kind == "skip" and not _agent_skip(ctx, item, plan):
        return
    ctx.store.transition(item, State.PLANNED, f"plan: {plan.kind}")


def _agent_skip(ctx, item: WorkItem, plan) -> bool:
    """The resolution agent read the thread and the code and decided no action is needed. It must give a concrete
    reason; without one, or if the reason cannot be posted, a person decides instead.

    Without `skip_notices` nothing reaches GitLab: the item is SKIPPED here (returns False). With it, the reason is a
    model-written reply: the item becomes a reply-only item in the `skip` trust category (returns True), so
    `policy.decide` asks for approval, or delivers it once `skip` has earned trust level 2."""
    reason = (plan.summary or "").strip()
    text = notice_text("agent_skipped", reason)
    if len(reason) < 20 or (reply_violations(text) + secret_scan([text], ctx.secrets())):
        plan.kind = "unclear"  # a person decides: the escalated-item commands (skip, implement) know this kind
        _escalate(ctx, item, "agent wanted to skip without a postable reason")
        return False
    audit = {"project": item.project_id, "mr": item.mr_iid, "discussion": item.discussion_id, "item": item.id,
             "reason": reason}
    if not ctx.cfg.skip_notices:
        ctx.store.transition(item, State.SKIPPED, f"skipped by agent: {reason[:200]}")
        ctx.store.audit("agent_skipped", audit)
        return False
    plan.category = item.category = Category.skip  # never the model's choice: it must not borrow another category's trust
    plan.files, plan.steps, plan.draft_reply = [], [], text
    ctx.store.audit("agent_skipped", audit)
    return True


def _reply_only(ctx, project, wt, item) -> None:
    """Questions (and unclear/optional comments) never touch code: decide on an empty-diff report."""
    if item.state == State.PLANNED:
        ctx.store.transition(item, State.IMPLEMENTING, "reply only: no code change")
    if item.state == State.IMPLEMENTING:
        ctx.store.transition(item, State.VALIDATING, "reply only: no code change")
    draft = item.plan.draft_reply
    violations = reply_violations(draft) + _reply_secrets(ctx, draft)
    if item.plan.kind == "question" and not draft.strip():
        violations.append("reply is empty")
    report = ValidationReport(build_ok=True, tests_ok=True, flaky=False, lint_only=False,
                              reviewer_verdict="resolves", reviewer_notes="reply only: no code change", diff="",
                              lines_changed=0, files_changed=[], violations=violations)
    _decide(ctx, project, wt, item, report)


async def _implement_and_validate(ctx, project, wt, item, discussion) -> None:
    role = "retry" if item.attempts >= 1 else "implement"
    out = await _agent_call(ctx, lambda budget, meter: implement(
        ctx.runner, wt, item.plan, render_comment(discussion), ctx.cfg, budget, attempt=item.attempts, meter=meter),
        role="implement", model=ctx.cfg.model_for(role), item=item)
    ctx.store.transition(item, State.VALIDATING, "implemented")
    try:
        checks = run_checks(wt, project, ctx.cfg.thread_timeout_s)
    except ValidationSandboxUnavailable as e:
        wtm.reset_to(wt, item.base_sha)
        _escalate(ctx, item, f"validation sandbox unavailable: {e}")
        return
    report = build_report(wt, item.base_sha, item.plan, out or {}, checks, ctx.cfg)
    report.checks_run = configured_checks(project)
    if item.plan.kind == "code_change":
        report.regression_test, regression_violations = await asyncio.to_thread(
            regression_report, wt, item.base_sha, project, (out or {}).get("regression_test"), report.diff,
            ctx.cfg.thread_timeout_s)
        report.violations += regression_violations
    report.violations += _agent_violations(out) + _reply_secrets(ctx, item.plan.draft_reply)
    report.violations += [f"diff: {v}" for v in secret_scan([added_lines(report.diff)], ctx.secrets())]
    if not report.files_changed:
        report.violations.append("no changes were made")
    _decide(ctx, project, wt, item, report)


def _agent_violations(out: dict | None) -> list[str]:
    if out is None:
        return ["implementation agent returned no result"]
    violations = []
    if out.get("tester_modified"):
        violations.append("tester modified the worktree")
    if out.get("tester_ran") is False:
        violations.append("tester did not run")
    return violations


def _reply_secrets(ctx, draft: str) -> list[str]:
    return [f"reply: {v}" for v in secret_scan([draft], ctx.secrets())]


def _decide(ctx, project, wt, item: WorkItem, report: ValidationReport) -> None:
    store, code = ctx.store, item.plan.kind == "code_change"
    level = trust.level(store, str(policy.trust_category(item.plan)), ctx.cfg.autonomy_level)
    d = policy.decide(item.plan, report, _policy_cfg(ctx.cfg, project), level, item.attempts)
    item.report, item.decision = report, d
    reason = "; ".join(d.reasons)
    if d.action in ("retry", "escalate") and code:
        wtm.reset_to(wt, item.base_sha)  # the attempt is not kept; the next item stacks on a clean base
    if d.action == "retry":
        item.attempts += 1
        store.transition(item, State.IMPLEMENTING, reason)
        return
    if d.action == "escalate":
        _escalate(ctx, item, reason)
        return
    if code:
        try:
            item.commit_sha = wtm.commit(wt, commit_message(item), item.base_sha)
        except wtm.NothingToCommit:
            wtm.reset_to(wt, item.base_sha)
            _escalate(ctx, item, "empty diff: nothing to commit")
            return
    if d.action == "require_approval":
        store.transition(item, State.AWAITING_APPROVAL, reason)
        ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} awaiting approval (item {item.id})")
        return
    store.audit("auto_deliver", {"item": item.id, "reason": reason})
    delivery.approve(store, item, reply_text=item.plan.draft_reply, wt=wt, source="auto")


def _policy_cfg(cfg: Config, project: ProjectConfig) -> PolicyConfig:
    return PolicyConfig(**{**asdict(cfg.policy), **project.policy_overrides})


def _budget(ctx) -> int:
    """Token budget of the next agent call: what is left today, capped at limits.tokens_per_call. Pauses (and raises
    _Paused) once the daily limit is used up."""
    remaining = ctx.cfg.limits.tokens_per_day - ctx.store.tokens_today()
    if remaining <= 0:
        ctx.store.set_flag("paused", "limit:tokens_per_day")
        ctx.store.audit("paused", {"reason": "limit:tokens_per_day"})
        ctx.notify("mr-agent paused: daily token budget used up (mr-agent resume to continue)")
        raise _Paused
    return min(remaining, ctx.cfg.limits.tokens_per_call)


def _code_context(wt: Path, d: Discussion) -> str:
    """Lines around the commented line, read from the worktree only."""
    if not d.path:
        return ""
    root = wt.resolve()
    p = (root / d.path).resolve()
    if not p.is_relative_to(root) or not p.is_file():
        return ""
    lines = p.read_text(errors="replace").splitlines()
    lo = max(0, (d.line or 1) - 1 - CONTEXT_LINES)
    return "\n".join(f"{n}: {line}" for n, line in enumerate(lines[lo:lo + 2 * CONTEXT_LINES + 1], start=lo + 1))


def _escalate(ctx, item: WorkItem, reason: str) -> None:
    ctx.store.transition(item, State.ESCALATED, reason)
    if ctx.cfg.skip_notices and item.plan and item.plan.kind in ("optional_suggestion", "unclear"):
        ctx.store.notice_add(item.project_id, item.mr_iid, item.discussion_id, "escalated", item.id,
                             notice_text("escalated"), False)  # waiting for a human: say so, keep the thread open
    ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} escalated: {reason[:120]}")


# --- delivery and after-delivery checks ---

def _delivery_items(ctx, mr, states: set[State]) -> list[WorkItem]:
    return [i for i in ctx.store.list(states) if (i.project_id, i.mr_iid) == (mr.project_id, mr.iid)]


def _deliver(ctx, mr, wt: Path, item: WorkItem) -> None:
    """Run delivery steps until the item stops moving (APPROVED -> AWAITING_CI -> DONE can happen in one pass)."""
    while item.state in DELIVERY_STATES and not _waits_for_earlier_commit(ctx, wt, item):
        before = item.state
        item = delivery.deliver_step(ctx.gl, ctx.store, item, ctx.cfg, wt, ctx.now(),
                                     token_provider=ctx.token_provider, notify=ctx.notify)
        if item.state == before:
            return
        if item.state in (State.ESCALATED, State.AWAITING_APPROVAL, State.TRIAGED, State.SKIPPED):
            ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} needs you: {item.state.value}")


def _waits_for_earlier_commit(ctx, wt, item: WorkItem) -> bool:
    """A stacked commit is pushed only after the commits below it: its base is ahead of the remote branch."""
    if item.state != State.APPROVED or item.approved_sha is None:
        return False
    remote = ctx.gl.get_mr(item.project_id, item.mr_iid).sha
    if remote == item.base_sha or not wtm.is_ancestor(wt, remote, item.base_sha):
        return False
    seen = any(e["kind"] == "waiting_for_earlier_commit" and e["item"] == item.id and e["blocked_by"] == item.base_sha
               for e in ctx.store.audit_log())
    if not seen:
        ctx.store.audit("waiting_for_earlier_commit", {"item": item.id, "blocked_by": item.base_sha})
        ctx.notify(f"mr-agent: !{item.mr_iid} thread {item.discussion_id} waits for the commit below it "
                   f"({item.base_sha[:8]}) to be delivered")
    return True


def _revert_candidates(ctx, items: list[WorkItem]) -> list[WorkItem]:
    log = ctx.store.audit_log()
    done_at = {e["item"]: e["ts"] for e in log if e["kind"] == "transition" and e["to"] == State.DONE.value}
    seen = {e["item"] for e in log if e["kind"] == "reverted"}
    now = ctx.now()
    return [i for i in items if i.state == State.DONE and i.approved_sha and i.id not in seen
            and now - done_at.get(i.id, 0) <= REVERT_WINDOW_S]


def _check_reverts(ctx, mr, wt, items: list[WorkItem]) -> None:
    for item in items:
        if wtm.is_reverted(wt, item.approved_sha, mr.source_branch):
            trust.mark(ctx.store, item.id, "reverted", True)
            trust.demote(ctx.store, str(item.category or "other"), "reverted", notify=ctx.notify)
            ctx.store.audit("reverted", {"item": item.id, "sha": item.approved_sha})  # dedupe marker


def cleanup_closed(ctx: Context, open_keys: set[tuple[int, int]]) -> None:
    """MRs that are no longer open (merged or closed): skip their unfinished items and remove their worktree.

    `open_keys` are the (project, iid) pairs listed as open this pass. An MR missing from it may only be filtered
    out (not mine), so GitLab is asked before anything is touched."""
    home = ctx.home or config.home()
    items = ctx.store.list()
    try:  # housekeeping must never stop a pass
        if ctx.store.evidence_item_ids():
            retention.purge_expired(ctx.store, home, ctx.now())
    except Exception as e:
        ctx.store.audit("error", {"error": f"evidence purge: {type(e).__name__}: {e}"[:300]})
    keys = {(i.project_id, i.mr_iid) for i in items if i.state not in TERMINAL} - open_keys
    for key in sorted(keys):
        project = ctx.cfg.projects.get(key[0])
        if project is None:
            continue
        try:
            mr = ctx.gl.get_mr(*key)
        except Exception:
            continue  # GitLab hiccup: try again next pass
        if mr.state == "opened":
            continue
        for item in items:
            if (item.project_id, item.mr_iid) == key and item.state not in TERMINAL:
                ctx.store.transition(ctx.store.get(item.id), State.SKIPPED, f"mr_{mr.state}")
        retention.forget_mr(ctx.store, key[0], key[1], home)
        if wtm.worktree_exists(mr, home):
            try:
                wtm.remove_worktree(project, mr, home)
            except Exception as e:
                ctx.store.audit("error", {"project": mr.project_id, "mr": mr.iid, "error": f"worktree cleanup: {e}"[:300]})


# --- auto-rebase (spec 2026-12-01-auto-rebase-design.md) ---

REBASE_BUSY = {State.IMPLEMENTING, State.VALIDATING, State.AWAITING_APPROVAL, State.APPROVED} | PUSHED_STATES
REBASE_RETRY_S = 600


def _mr_events(ctx: Context, kind: str, mr: MergeRequest) -> list[dict]:
    return [e for e in ctx.store.audit_log()
            if e["kind"] == kind and e.get("project") == mr.project_id and e.get("mr") == mr.iid]


def maybe_rebase(ctx: Context, mr: MergeRequest) -> None:
    """Rebase an MR that GitLab says needs it, through GitLab's rebase API, when that cannot waste any work.

    Only when `auto_rebase` is on, the pass is not paused, the MR passes the delivery guard, and none of its items
    holds work on top of the old head (a rebase would send those back to planning). MRs with conflicts are only
    reported. Every refusal is silent except one audit/notification per (MR, head)."""
    cfg, store = ctx.cfg, ctx.store
    if not cfg.auto_rebase or store.get_flag("paused") or mr.state != "opened" or mr.merge_status not in (
            "need_rebase", "conflict") or mr.source_project_id != mr.project_id or mr.project_id not in cfg.projects:
        return
    if delivery.mr_guard(ctx.gl, cfg, mr, owner_id(ctx.gl, cfg, ctx.gl.current_user())):
        return
    payload = {"project": mr.project_id, "mr": mr.iid, "head": mr.sha}
    if mr.merge_status == "conflict":
        if not any(e.get("head") == mr.sha for e in _mr_events(ctx, "rebase_conflict", mr)):
            store.audit("rebase_conflict", payload)
            ctx.notify(f"mr-agent: !{mr.iid} has conflicts with {mr.target_branch}; rebase it by hand")
        return
    busy = [i for i in store.list() if (i.project_id, i.mr_iid) == (mr.project_id, mr.iid) and i.state in REBASE_BUSY]
    if busy:
        if not any(e.get("head") == mr.sha for e in _mr_events(ctx, "rebase_deferred", mr)):
            store.audit("rebase_deferred", {**payload, "items": [i.id for i in busy]})
        return
    last = max((e["ts"] for e in _mr_events(ctx, "rebase", mr)), default=0.0)
    if ctx.now() - last < REBASE_RETRY_S:
        return
    if store.count_events("push", 3600) + store.count_events("rebase", 3600) >= cfg.limits.push_per_hour:
        return
    try:
        ctx.gl.rebase(mr.project_id, mr.iid)
    except AuthError:
        raise
    except Exception as e:  # for example HTTP 403 (no permission): one notification per head, the pass goes on
        if not any(x.get("head") == mr.sha for x in _mr_events(ctx, "rebase_failed", mr)):
            store.audit("rebase_failed", {**payload, "error": delivery.redact(str(e), _safe_secrets(ctx))[:300]})
            ctx.notify(f"mr-agent: could not rebase !{mr.iid}: {delivery.redact(str(e), _safe_secrets(ctx))[:120]}")
        return
    store.audit("rebase", payload)
    ctx.notify(f"mr-agent: rebased !{mr.iid} onto {mr.target_branch}")
