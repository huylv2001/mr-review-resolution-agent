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
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.config import Config, PlatformTarget, UiVerifyConfig
from mr_agent.agents.runner import AgentRunner
from mr_agent.models import Evidence, State, WorkItem
from mr_agent.store import Store
from mr_agent.ui_verify.agent import UiTarget, verify_screens
from mr_agent.ui_verify import build as _build
from mr_agent.ui_verify.build import find_artifact, make_build_copy, remove_build_copy, run_build, run_prepare
from mr_agent.ui_verify.android import AndroidEmulator, image_installed, missing_sdk_tools, sdk_root
from mr_agent.ui_verify.device import Device, DeviceUnavailable, IosSimulator
from mr_agent.ui_verify.paths import evidence_dir

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_WAITING = {State.AWAITING_APPROVAL, State.APPROVED}
_SETTLED = ("ok", "not_reached")
SUMMARY_CHARS = 300
TOOLS_BY_PLATFORM = {"ios": ("maestro", "xcrun"), "android": ("maestro",)}
_MARGIN_S = 600  # slack on top of build + session time before a `running` row counts as stale (a recycled pid)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _default_device(project_id: int, platform: str, target: PlatformTarget) -> Device:
    if platform == "android":
        return AndroidEmulator(project_id, target.device, target.image)
    return IosSimulator(project_id, target.device)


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


def _targets(store: Store, wt: Path, project_id: int, mr_iid: int, tip: str, item_ids: list[int] | None,
             platform: str) -> list[WorkItem]:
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
        if any(e.tip_sha == tip and e.platform == platform and e.status in _SETTLED for e in store.evidence_for_item(i.id)):
            continue
        out.append(i)
    return out


def pending_items(store: Store, home: Path, project_id: int, mr_iid: int, platform: str,
                  item_ids: list[int] | None = None) -> list[WorkItem]:
    """The items `verify_mr` would verify now on `platform` (empty when the MR has no usable tip)."""
    wt = Path(home) / "worktrees" / f"{project_id}-{mr_iid}"
    tip = tip_sha_of(store, wt, project_id, mr_iid)
    return [] if tip is None else _targets(store, wt, project_id, mr_iid, tip, item_ids, platform)


def _gate(store: Store, cfg: Config, uv: UiVerifyConfig) -> str | None:
    """Why a verification may not start (or go on) right now; None when it may."""
    if not uv.enabled:
        return "disabled: ui_verify is not enabled for this project"
    if store.get_flag("paused"):
        return "paused: the agent is paused"
    if store.tokens_today() + uv.max_tokens > cfg.limits.tokens_per_day:
        return "budget: the daily token limit cannot cover another verification"
    return None


def _sweep_copies(clone: Path, root: Path) -> None:
    """Remove every build copy of the project (a crashed run may have left one for any tip)."""
    if root.is_dir():
        for child in list(root.iterdir()):
            remove_build_copy(clone, child)
    shutil.rmtree(root, ignore_errors=True) if root.is_dir() and not any(root.iterdir()) else None


def _record(store: Store, item: WorkItem, tip: str, platform: str, status: str, summary: str, now: float) -> None:
    eid = store.evidence_start(item.id, tip, platform, os.getpid(), now)
    store.evidence_finish(eid, status, "", summary[:SUMMARY_CHARS], [])


def _latest(store: Store, item: WorkItem) -> Evidence:
    return store.evidence_for_item(item.id)[0]


async def verify_mr(
    store: Store, cfg: Config, agent_runner: AgentRunner, home: Path, project_id: int, mr_iid: int, *,
    platform: str | None = None, item_ids: list[int] | None = None, now: Callable[[], float] = time.time,
    make_device: Callable[[int, str, PlatformTarget], Device] = _default_device,
    build: Callable[..., tuple[bool, str]] = run_build, prepare: Callable[..., tuple[bool, str]] = run_prepare,
    alive: Callable[[int], bool] = _pid_alive,
    which: Callable[[str], str | None] = shutil.which, sdk_missing: Callable[[], list[str]] = missing_sdk_tools,
    image_installed: Callable[[str], bool] = image_installed,
) -> list[Evidence]:
    """Verify the UI items of the MR. Returns one evidence row per verified item (or the live `running` rows when
    another verification is already going; `[]` when there is nothing to do)."""
    project = cfg.projects.get(project_id)
    uv = project.ui_verify if project else None
    if uv is None:
        return []
    configured = uv.resolved_targets()
    if platform is None:
        if len(configured) != 1:
            raise ValueError("this project verifies several platforms: say which one")
        platform = next(iter(configured))
    if platform not in configured:
        return []
    ptarget = configured[platform]
    home = Path(home)
    wt = home / "worktrees" / f"{project_id}-{mr_iid}"
    tip = tip_sha_of(store, wt, project_id, mr_iid)
    if tip is None:
        return []
    targets = _targets(store, wt, project_id, mr_iid, tip, item_ids, platform)
    if not targets:
        return []

    gate = _gate(store, cfg, uv)
    if gate:
        for t in targets:
            _record(store, t, tip, platform, "unavailable", gate, now())
        store.audit("ui_verify_done", {"project": project_id, "mr": mr_iid, "tip": tip, "unavailable": gate})
        return [_latest(store, t) for t in targets]

    ids = store.evidence_claim([t.id for t in targets], tip, platform, os.getpid(), now(), alive,
                               max_age_s=uv.build_timeout_s + uv.timeout_s + _MARGIN_S)
    if ids is None:  # another verification is live: the claim is atomic, so two starters cannot both win
        return store.evidence_running()
    rows = dict(zip((t.id for t in targets), ids))
    store.audit("ui_verify_started", {"project": project_id, "mr": mr_iid, "tip": tip, "items": [t.id for t in targets]})

    results: dict[int, tuple[str, str, list[str], str]] = {}  # item id -> (status, summary, steps, dir)
    dirs: dict[int, str] = {}  # evidence directories created so far (kept in the row even if the run fails)
    spent = 0  # tokens
    reserved_day = ""
    clone = Path(project.local_path)
    copy = home / "ui-build" / str(project_id) / platform / tip
    device: Device | None = None

    def fail_rest(status: str, summary: str) -> None:
        for t in targets:
            results.setdefault(t.id, (status, summary[:SUMMARY_CHARS], [], ""))

    async def session(dev: Device) -> None:
        nonlocal spent
        for t in targets:
            if store.get_flag("paused"):  # `mr-agent pause` also stops a verification between items
                results[t.id] = ("unavailable", "paused: the agent is paused", [], "")
                continue
            remaining = uv.max_tokens - spent
            if remaining <= 0:
                results[t.id] = ("not_reached", "the verification budget was used up before this item", [], "")
                continue
            d = evidence_dir(home, t.id, tip, platform)
            dirs[t.id] = str(d)
            count = [0]

            def shot(d=d, count=count) -> None:
                count[0] += 1
                dev.screenshot(d / f"{count[0]}.png")

            steps: list[str] = []
            plan, report = t.plan, t.report
            target = UiTarget(t.id, t.comment_text or "", plan.summary if plan else "", list(plan.files) if plan else [],
                              report.diff if report else "", plan.scenario if plan else "")
            visits, spend = await verify_screens(agent_runner, dev, ptarget.app_id, [target], cfg, uv, remaining, shot, steps,
                                              platform)
            spent += spend.tokens
            store.add_cost(spend.usd)
            store.record_call(t.id, t.project_id, t.mr_iid, "ui_verify", cfg.model, spend.usd, not spend.capped,
                              tokens=spend.tokens)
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

    async def pipeline() -> None:
        nonlocal device
        await asyncio.to_thread(_sweep_copies, clone, copy.parent)  # leftovers of crashed runs, for any tip
        await asyncio.to_thread(make_build_copy, clone, tip, copy)
        build_dir = home / "ui-build-cache" / str(project_id)
        build_dir.mkdir(parents=True, exist_ok=True)
        if ptarget.prepare_cmd:
            ok, tail = await asyncio.to_thread(prepare, copy, ptarget.prepare_cmd, build_dir, tip, ptarget.device, uv.build_timeout_s)
            if not ok:
                fail_rest("error", f"prepare failed: {tail.strip()[-200:]}")
                return
        ok, tail = await asyncio.to_thread(build, copy, ptarget.build_cmd, build_dir, tip, ptarget.device, uv.build_timeout_s)
        if not ok:
            fail_rest("error", f"build failed: {tail.strip()[-200:]}")
        elif (artifact := find_artifact(copy, ptarget.app_path)) is None:
            fail_rest("error", f"the build produced no artifact at {ptarget.app_path}")
        else:
            device = make_device(project_id, platform, ptarget)
            prepared = True
            try:
                await asyncio.to_thread(device.prepare, artifact, ptarget.app_id)
            except DeviceUnavailable as e:
                fail_rest("unavailable", f"device: {e}")
                prepared = False
            except Exception as e:
                fail_rest("error", f"device: {e}")
                prepared = False
            if prepared and (why := _gate(store, cfg, uv)):  # pause / the daily limit may have changed in the build
                fail_rest("unavailable", why)
                prepared = False
            if prepared:
                # Reserve the whole budget first: a run that is killed (SIGKILL, crash, reboot) never gets to charge
                # anything, so it is already charged `max_tokens`. A normal end refunds what was not used, to the day
                # it was charged (the run may cross midnight).
                reserved_day = store.today()
                store.add_usage(uv.max_tokens, reserved_day)
                try:
                    await asyncio.wait_for(session(device), uv.timeout_s)
                except TimeoutError:
                    fail_rest("error", f"timed out after {uv.timeout_s}s")
                    store.add_usage(max(0, spent - uv.max_tokens), reserved_day)
                except Exception as e:  # the agent or the screenshot failed: its real usage is unknown
                    fail_rest("error", f"agent error: {type(e).__name__}: {e}")
                    store.add_usage(max(0, spent - uv.max_tokens), reserved_day)
                else:
                    store.add_usage(spent - uv.max_tokens, reserved_day)

    try:
        missing = [t for t in TOOLS_BY_PLATFORM[platform] if which(t) is None]
        sdk_gone = sdk_missing() if platform == "android" else []
        if missing:
            fail_rest("unavailable", f"missing tool: {', '.join(missing)} is not on PATH")
        elif sdk_gone:
            fail_rest("unavailable", f"missing tool: {', '.join(sdk_gone)} not found in the Android SDK ({sdk_root()}); "
                                     "install the platform-tools, emulator and cmdline-tools packages")
        elif platform == "android" and not image_installed(ptarget.image):
            fail_rest("unavailable", f'the system image is not installed; run: sdkmanager "{ptarget.image}"')
        else:
            await pipeline()
    except Exception as e:
        fail_rest("error", f"{type(e).__name__}: {e}")
    except BaseException:  # Ctrl-C / SIGTERM: do not leave a build running behind us
        _build.kill_all()
        raise
    finally:
        if device is not None:
            await asyncio.to_thread(device.close)
        await asyncio.to_thread(remove_build_copy, clone, copy)
        for t in targets:
            status, summary, steps, d = results.get(t.id, ("error", "interrupted", [], ""))
            store.evidence_finish(rows[t.id], status, d or dirs.get(t.id, ""), summary, steps)
        store.audit("ui_verify_done", {"project": project_id, "mr": mr_iid, "tip": tip,
                                       "statuses": {str(t.id): results.get(t.id, ("error",))[0] for t in targets}})
    return [_latest(store, t) for t in targets]
