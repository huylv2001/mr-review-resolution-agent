"""Polling scheduler (spec §5.7): each pass collects every MR's threads, then processes the MRs one by one."""
from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

import httpx

from mr_agent import trust
from mr_agent.collector import collect
from mr_agent.delivery import redact
from mr_agent.gitlab.base import AuthError
from mr_agent.lock import LockTimeout
from mr_agent.models import WorkItem
from mr_agent.notices import deliver_notices
from mr_agent.orchestrator import Context, cleanup_closed, maybe_rebase, process_mr
from mr_agent.owner import OwnerNotFound, owner_id
from mr_agent.ui_verify.spawn import maybe_spawn_verify

AUTH_MESSAGE = "mr-agent: GitLab rejected the token - run `mr-agent setup`"
BACKOFF_MAX_S = 600  # the longest wait between passes while GitLab is unreachable or the agent keeps failing


def backoff_seconds(poll_seconds: int, failures: int) -> float:
    """Wait before the next pass after `failures` consecutive failed passes: the poll interval, doubling, capped."""
    return min(poll_seconds * 2 ** (max(failures, 1) - 1), BACKOFF_MAX_S)


def is_transient(e: Exception) -> bool:
    """A network-level failure or a GitLab 5xx (the REST client raises RuntimeError("GitLab ... failed: HTTP n"))."""
    return isinstance(e, httpx.HTTPError) or (isinstance(e, RuntimeError) and str(e).startswith("GitLab "))

NO_PROJECTS_MESSAGE = "mr-agent: no projects configured - nothing is monitored; re-run `mr-agent setup` and add a project"


def notify_macos(msg: str) -> None:
    """Best-effort macOS notification; any failure is ignored."""
    text = " ".join(msg.split()).replace("\\", "\\\\").replace('"', '\\"')
    try:
        subprocess.run(["osascript", "-e", f'display notification "{text}" with title "mr-agent"'],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _on_reopened(ctx: Context, item: WorkItem) -> None:
    trust.mark(ctx.store, item.id, "reopened", True)
    if item.category is not None:
        trust.demote(ctx.store, str(item.category), "reopened", notify=ctx.notify)


async def run_pass(ctx: Context) -> None:
    """One round. Collect finishes for all MRs before any delivery (collector assumes DONE => resolved)."""
    me = ctx.gl.current_user()
    collect(ctx.gl, ctx.store, ctx.cfg, me, on_reopened=lambda item: _on_reopened(ctx, item))
    open_mrs = ctx.gl.list_open_mrs(owner_id(ctx.gl, ctx.cfg, me) if ctx.cfg.only_own_mrs else None,
                                    list(ctx.cfg.projects))
    cleanup_closed(ctx, {(m.project_id, m.iid) for m in open_mrs})
    for mr in open_mrs:
        if ctx.store.get_flag("paused"):
            return
        try:
            await process_mr(ctx, mr)
            deliver_notices(ctx, mr)
            maybe_rebase(ctx, mr)
            maybe_spawn_verify(ctx.store, ctx.cfg, mr.project_id, mr.iid, now=ctx.now(), home=ctx.home)
        except AuthError:
            raise
        except Exception as e:  # one broken MR must not stop the others
            try:
                secrets = ctx.secrets()
            except Exception:
                secrets = []
            ctx.store.audit("error", {"project": mr.project_id, "mr": mr.iid,
                                      "error": redact(f"{type(e).__name__}: {e}", secrets)[:500]})


def _report_failure(ctx: Context, e: Exception, failures: int, first: bool) -> None:
    """Audit every failed pass; notify and print only when an outage starts (not on every retry)."""
    try:
        secrets = ctx.secrets()
    except Exception:
        secrets = []
    detail = redact(f"{type(e).__name__}: {e}", secrets)[:300]
    if is_transient(e):
        if first:
            ctx.store.audit("outage_started", {"error": detail})
            msg = (f"mr-agent: GitLab is unreachable or failing ({detail}); retrying with a growing wait "
                   f"(at most {BACKOFF_MAX_S}s)")
            print(msg, file=sys.stderr)
            ctx.notify(msg)
        return
    ctx.store.audit("error", {"error": detail, "pass": failures})
    if first:
        msg = f"mr-agent: an unexpected error stopped a pass ({detail}); the agent keeps running"
        print(msg, file=sys.stderr)
        ctx.notify(msg)


async def run_loop(ctx: Context, once: bool,
                   lock: Callable[[], AbstractContextManager] | None = None) -> None:
    """Run passes every poll_seconds. An auth failure ends the pass and is reported once per outage.

    Any other failure of a pass (the network is down, GitLab answers 5xx, a bug) is contained: the loop keeps running,
    waits longer after each consecutive failure (`backoff_seconds`), reports the outage once and its end once. With
    `once` the exception is raised instead (a script wants to see the failure)."""
    auth_reported = False
    owner_reported = False
    failures = 0
    outage_reported = False
    if not ctx.cfg.projects:  # I5
        msg = NO_PROJECTS_MESSAGE
        print(msg, file=sys.stderr)
        ctx.notify(msg)
    while True:
        delay = ctx.cfg.poll_seconds
        try:
            with (lock or nullcontext)():  # a CLI command holding the lock delays the pass; it is retried later
                await run_pass(ctx)
            auth_reported = False
            if failures:
                ctx.store.audit("outage_ended", {"failed_passes": failures})
                ctx.notify(f"mr-agent: recovered after {failures} failed pass(es)")
                failures, outage_reported = 0, False
        except LockTimeout:
            pass
        except OwnerNotFound as e:  # I7: reported once, retried next pass
            if not owner_reported:
                print(str(e), file=sys.stderr)
                ctx.notify(str(e))
                owner_reported = True
        except AuthError:
            if not auth_reported:
                print(AUTH_MESSAGE, file=sys.stderr)
                ctx.notify(AUTH_MESSAGE)
                auth_reported = True
        except Exception as e:
            if once:
                raise
            failures += 1
            delay = backoff_seconds(ctx.cfg.poll_seconds, failures)
            _report_failure(ctx, e, failures, first=not outage_reported)
            outage_reported = True
        if once:
            return
        await ctx.sleep(delay)
