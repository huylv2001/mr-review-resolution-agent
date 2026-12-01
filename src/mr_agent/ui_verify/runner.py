"""Run one UI verification of an MR (spec 2026-12-01-ui-verifier-design.md).

The unit is the MR: its current tip is built once, the app is installed on a dedicated device, and the agent visits
the screen of each UI item in turn (one agent call per item, so screenshots and steps belong to the right item).

Every problem ends as evidence rows with a status and a one-line summary and an audit entry. It never raises, never
changes an item's state, a policy decision or a trust level.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable
from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.config import Config, UiVerifyConfig
from mr_agent.agents.runner import AgentRunner
from mr_agent.models import Evidence, State, WorkItem
from mr_agent.store import Store
from mr_agent.ui_verify.agent import UiTarget, verify_screens
from mr_agent.ui_verify.build import find_artifact, make_build_copy, remove_build_copy, run_build
from mr_agent.ui_verify.device import Device, IosSimulator
from mr_agent.ui_verify.paths import evidence_dir

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_WAITING = {State.AWAITING_APPROVAL, State.APPROVED}
_SETTLED = ("ok", "not_reached")
SUMMARY_CHARS = 300


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _default_device(project_id: int, uv: UiVerifyConfig) -> Device:
    return IosSimulator(project_id, uv.device)


def tip_sha_of(store: Store, wt: Path, project_id: int, mr_iid: int) -> str | None:
    """The MR's stack tip: the waiting item commit that contains every other one. None if there is none, if the
    stack diverges, or if the worktree is gone. Only 40-hex shas are considered."""
    if not Path(wt).exists():
        return None
    commits = list(dict.fromkeys(
        i.commit_sha for i in store.list()
        if (i.project_id, i.mr_iid) == (project_id, mr_iid) and i.state in _WAITING
        and i.commit_sha and _HEX40.fullmatch(i.commit_sha)))
    for c in commits:
        if all(o == c or wtm.is_ancestor(wt, o, c) for o in commits):
            return c
    return None


def _targets(store: Store, wt: Path, project_id: int, mr_iid: int, tip: str, item_ids: list[int] | None) -> list[WorkItem]:
    out = []
    for i in store.list():
        if (i.project_id, i.mr_iid) != (project_id, mr_iid) or i.state != State.AWAITING_APPROVAL:
            continue
        if not (i.decision and i.decision.ui_change) or not i.commit_sha or not _HEX40.fullmatch(i.commit_sha):
            continue
        if i.commit_sha != tip and not wtm.is_ancestor(wt, i.commit_sha, tip):
            continue
        if item_ids is not None and i.id not in item_ids:
            continue
        if any(e.tip_sha == tip and e.status in _SETTLED for e in store.evidence_for_item(i.id)):
            continue
        out.append(i)
    return out


def pending_items(store: Store, home: Path, project_id: int, mr_iid: int,
                  item_ids: list[int] | None = None) -> list[WorkItem]:
    """The items `verify_mr` would verify now (empty when the MR has no usable tip)."""
    wt = Path(home) / "worktrees" / f"{project_id}-{mr_iid}"
    tip = tip_sha_of(store, wt, project_id, mr_iid)
    return [] if tip is None else _targets(store, wt, project_id, mr_iid, tip, item_ids)


def _record(store: Store, item: WorkItem, tip: str, platform: str, status: str, summary: str, now: float) -> None:
    eid = store.evidence_start(item.id, tip, platform, os.getpid(), now)
    store.evidence_finish(eid, status, "", summary[:SUMMARY_CHARS], [])


def _latest(store: Store, item: WorkItem) -> Evidence:
    return store.evidence_for_item(item.id)[0]


async def verify_mr(
    store: Store, cfg: Config, agent_runner: AgentRunner, home: Path, project_id: int, mr_iid: int, *,
    item_ids: list[int] | None = None, now: Callable[[], float] = time.time,
    make_device: Callable[[int, UiVerifyConfig], Device] = _default_device,
    build: Callable[..., tuple[bool, str]] = run_build, alive: Callable[[int], bool] = _pid_alive,
) -> list[Evidence]:
    """Verify the UI items of the MR. Returns one evidence row per verified item (or the live `running` rows when
    another verification is already going; `[]` when there is nothing to do)."""
    project = cfg.projects.get(project_id)
    uv = project.ui_verify if project else None
    if uv is None:
        return []
    home = Path(home)
    wt = home / "worktrees" / f"{project_id}-{mr_iid}"
    tip = tip_sha_of(store, wt, project_id, mr_iid)
    if tip is None:
        return []
    targets = _targets(store, wt, project_id, mr_iid, tip, item_ids)
    if not targets:
        return []

    gate = None
    if not uv.enabled:
        gate = "disabled: ui_verify is not enabled for this project"
    elif store.get_flag("paused"):
        gate = "paused: the agent is paused"
    elif store.cost_today() + uv.max_usd > cfg.limits.usd_per_day:
        gate = "budget: the daily limit cannot cover another verification"
    if gate:
        for t in targets:
            _record(store, t, tip, uv.platform, "unavailable", gate, now())
        store.audit("ui_verify_done", {"project": project_id, "mr": mr_iid, "tip": tip, "unavailable": gate})
        return [_latest(store, t) for t in targets]

    store.evidence_reap(alive)
    if (running := store.evidence_running()):
        return running

    rows = {t.id: store.evidence_start(t.id, tip, uv.platform, os.getpid(), now()) for t in targets}
    store.audit("ui_verify_started", {"project": project_id, "mr": mr_iid, "tip": tip, "items": [t.id for t in targets]})

    results: dict[int, tuple[str, str, list[str], str]] = {}  # item id -> (status, summary, steps, dir)
    spent = 0.0
    clone = Path(project.local_path)
    copy = home / "ui-build" / str(project_id) / tip
    device: Device | None = None

    def fail_rest(status: str, summary: str) -> None:
        for t in targets:
            results.setdefault(t.id, (status, summary[:SUMMARY_CHARS], [], ""))

    async def session(dev: Device) -> None:
        nonlocal spent
        for t in targets:
            remaining = uv.max_usd - spent
            if remaining <= 1e-6:
                results[t.id] = ("not_reached", "the verification budget was used up before this item", [], "")
                continue
            d = evidence_dir(home, t.id, tip)
            count = [0]

            def shot(d=d, count=count) -> None:
                count[0] += 1
                dev.screenshot(d / f"{count[0]}.png")

            steps: list[str] = []
            plan, report = t.plan, t.report
            target = UiTarget(t.id, t.comment_text or "", plan.summary if plan else "", list(plan.files) if plan else [],
                              report.diff if report else "")
            visits, cost = await verify_screens(agent_runner, dev, uv.app_id, [target], cfg, uv, remaining, shot, steps)
            spent += cost
            store.add_cost(cost)
            visit = visits[0] if visits else None
            if visit is None:
                results[t.id] = ("not_reached", "the agent returned no result", steps, str(d))
                continue
            if visit.reached:
                shot()  # the final capture of the screen the agent reached
            text = (visit.screen or visit.notes or "").strip()
            if visit.reached and visit.notes:
                text = f"{text} ({visit.notes})"
            results[t.id] = ("ok" if visit.reached else "not_reached", text[:SUMMARY_CHARS] or "no description", steps, str(d))

    try:
        await asyncio.to_thread(remove_build_copy, clone, copy)  # a leftover of a crashed run
        await asyncio.to_thread(make_build_copy, clone, tip, copy)
        build_dir = home / "ui-build-cache" / str(project_id)
        build_dir.mkdir(parents=True, exist_ok=True)
        ok, tail = await asyncio.to_thread(build, copy, uv.build_cmd, build_dir, tip, uv.device, uv.build_timeout_s)
        if not ok:
            fail_rest("error", f"build failed: {tail.strip()[-200:]}")
        elif (artifact := find_artifact(copy, uv.app_path)) is None:
            fail_rest("error", f"the build produced no artifact at {uv.app_path}")
        else:
            device = make_device(project_id, uv)
            try:
                await asyncio.to_thread(device.prepare, artifact, uv.app_id)
            except Exception as e:
                fail_rest("error", f"device: {e}")
            else:
                try:
                    await asyncio.wait_for(session(device), uv.timeout_s)
                except TimeoutError:
                    fail_rest("error", f"timed out after {uv.timeout_s}s")
                    store.add_cost(max(0.0, uv.max_usd - spent))
                except Exception as e:  # the agent or the screenshot failed: its real cost is unknown
                    fail_rest("error", f"agent error: {type(e).__name__}: {e}")
                    store.add_cost(max(0.0, uv.max_usd - spent))
    except Exception as e:
        fail_rest("error", f"{type(e).__name__}: {e}")
    finally:
        if device is not None:
            await asyncio.to_thread(device.close)
        await asyncio.to_thread(remove_build_copy, clone, copy)
        for t in targets:
            status, summary, steps, d = results.get(t.id, ("error", "interrupted", [], ""))
            store.evidence_finish(rows[t.id], status, d, summary, steps)
        store.audit("ui_verify_done", {"project": project_id, "mr": mr_iid, "tip": tip,
                                       "statuses": {str(t.id): results.get(t.id, ("error",))[0] for t in targets}})
    return [_latest(store, t) for t in targets]
