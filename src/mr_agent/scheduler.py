"""Polling scheduler (spec §5.7): each pass collects every MR's threads, then processes the MRs one by one."""
from __future__ import annotations

import re
import subprocess
import sys
import traceback
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

import httpx

from mr_agent import clean as cleaning, config, trust
from mr_agent.collector import collect
from mr_agent.delivery import lift_expired_limit_pause, redact
from mr_agent.gitlab.base import AuthError
from mr_agent.lock import LockTimeout
from mr_agent.models import WorkItem
from mr_agent.notices import deliver_notices
from mr_agent.orchestrator import Context, cleanup_closed, maybe_rebase, process_mr
from mr_agent.owner import OwnerNotFound, owner_id
from mr_agent.ui_verify.spawn import maybe_spawn_verify

AUTH_MESSAGE = "mr-agent: GitLab rejected the token - run `mr-agent setup`"
RENOTIFY_S = 3600  # a failure that goes on is announced again this often (and at once when its kind changes)
BACKOFF_MAX_S = 600  # the longest wait between passes while GitLab is unreachable or the agent keeps failing


def backoff_seconds(poll_seconds: int, failures: int) -> float:
    """Wait before the next pass after `failures` consecutive failed passes: the poll interval, doubling, capped."""
    return min(poll_seconds * 2 ** (max(failures, 1) - 1), BACKOFF_MAX_S)


def is_transient(e: Exception) -> bool:
    """A network-level failure, a GitLab 5xx or a 429 (the REST client raises RuntimeError("GitLab ... failed: HTTP n")).

    Any other 4xx (403, 404...) is not transient: it will not fix itself, so it is reported as an error."""
    if isinstance(e, httpx.HTTPError):
        return True
    if isinstance(e, RuntimeError) and str(e).startswith("GitLab "):
        m = re.search(r"HTTP (\d{3})", str(e))
        return bool(m) and (int(m.group(1)) >= 500 or int(m.group(1)) == 429)
    return False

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


def announce_cleanup(ctx: Context, min_interval: int = 1800) -> None:
    """Tell the user, once per change, that finished worktrees can be deleted (they approve with `mr-agent clean` or the app).
    Scans at most every `min_interval` seconds; a failed notification is retried on the next scan."""
    try:
        now = ctx.now()
        scanned = float(ctx.store.get_flag("cleanup_scanned_at") or 0)
        if min_interval and now - scanned < min_interval:
            return
        ctx.store.set_flag("cleanup_scanned_at", str(now))
        safe = [c for c in cleaning.candidates(ctx.store, ctx.cfg, ctx.home or config.home()) if c.safe]
        ids = {c.id for c in safe}
        last = set(filter(None, (ctx.store.get_flag("cleanup_announced") or "").split(",")))
        if ids - last:  # something new; a shrinking set is not news, an empty one resets
            mb = sum(c.bytes for c in safe) / 1_000_000
            ctx.notify(f"mr-agent: {len(safe)} finished MR worktree(s), {mb:,.0f} MB, can be deleted. "
                       "Open the mr-agent app (Cleanup tab) or run `mr-agent clean`.")
        ctx.store.set_flag("cleanup_announced", ",".join(sorted(ids)))
    except Exception as e:  # housekeeping must never stop a pass
        try:
            ctx.store.audit("error", {"error": f"cleanup scan: {type(e).__name__}: {e}"[:300]})
        except Exception:
            pass


async def run_pass(ctx: Context) -> None:
    """One round. Collect finishes for all MRs before any delivery (collector assumes DONE => resolved)."""
    if lift_expired_limit_pause(ctx.store, ctx.cfg):
        ctx.notify("mr-agent resumed: the usage limit that paused it no longer applies")
    me = ctx.gl.current_user()
    collect(ctx.gl, ctx.store, ctx.cfg, me, on_reopened=lambda item: _on_reopened(ctx, item))
    open_mrs = ctx.gl.list_open_mrs(owner_id(ctx.gl, ctx.cfg, me) if ctx.cfg.only_own_mrs else None,
                                    list(ctx.cfg.projects))
    cleanup_closed(ctx, {(m.project_id, m.iid) for m in open_mrs})
    announce_cleanup(ctx)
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


def _report_failure(ctx: Context, e: Exception, failures: int, seen: dict) -> None:
    """Announce a failed pass: when its kind first appears, when the kind changes, and again every RENOTIFY_S while
    it goes on; between those, retries are silent (a transient failure writes nothing, an unexpected error is audited
    every pass). An unexpected error also prints its traceback (redacted)."""
    try:
        secrets = ctx.secrets()
    except Exception:
        secrets = []
    detail = redact(f"{type(e).__name__}: {e}", secrets)[:300]
    transient = is_transient(e)
    key = (transient, type(e).__name__)
    now = ctx.now()
    new_kind = seen.get("key") != key
    due = new_kind or now - seen.get("at", 0.0) >= RENOTIFY_S
    if transient:
        if new_kind:
            ctx.store.audit("outage_started", {"error": detail})
        elif due:
            ctx.store.audit("outage_continues", {"failed_passes": failures, "error": detail})
    else:
        ctx.store.audit("error", {"error": detail, "pass": failures})
    if not due:
        return
    seen.update(key=key, at=now)
    if transient:
        msg = (f"mr-agent: GitLab is unreachable or failing ({detail}); retrying with a growing wait "
               f"(at most {BACKOFF_MAX_S}s)")
    else:
        msg = f"mr-agent: an unexpected error stopped a pass ({detail}); the agent keeps running"
        tb = redact("".join(traceback.format_exception(e)), secrets)
        print(tb, file=sys.stderr)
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
    seen: dict = {}  # what was last announced: the kind of failure and when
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
                failures = 0
                seen.clear()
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
            try:
                _report_failure(ctx, e, failures, seen)
            except Exception as report_error:  # a locked database or a full disk must not end the loop either
                print(f"mr-agent: could not record a failed pass ({type(report_error).__name__}); "
                      f"the failure was {type(e).__name__}", file=sys.stderr)
        if once:
            return
        await ctx.sleep(delay)
