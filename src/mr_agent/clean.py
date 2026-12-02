"""Finding and deleting finished worktrees (spec 2026-12-03-clean-worktrees-design.md).

A worktree under <home>/worktrees/<project>-<iid> is a candidate when every item of that MR is finished (or it has no
item at all). Deleting it always needs an explicit approval, and is re-checked at delete time: a worktree that holds work
which exists nowhere else (uncommitted changes, commits on no remote ref) is never deletable."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.config import Config
from mr_agent.models import TERMINAL
from mr_agent.store import Store

_NAME = re.compile(r"^([0-9]+)-([0-9]+)$")


class CleanRefused(Exception):
    """This worktree may not be deleted (the message says why)."""


@dataclass
class Candidate:
    id: str
    project_id: int
    mr_iid: int
    kind: str                      # finished | orphan
    bytes: int
    states: dict[str, int] = field(default_factory=dict)
    safe: bool = True
    reason: str = ""
    path: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _count_unpushed(wt: Path, rev: str) -> int:
    return int(wtm._git(wt, "rev-list", "--count", rev, "--not", "--remotes").stdout.strip() or 0)


def _safety(cfg: Config, project_id: int, mr_iid: int, wt: Path) -> tuple[bool, str]:
    if project_id not in cfg.projects:
        return False, f"project {project_id} is not configured, so it cannot be removed safely"
    branch = f"mr-agent/{project_id}-{mr_iid}"
    try:
        if wtm._git(wt, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                    "--ignore-submodules=none").stdout.strip():
            return False, "it has uncommitted changes"
        head = wtm._git(wt, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        if head != branch:
            return False, f"HEAD is not on {branch} (it is on {head or 'a detached commit'})"
        if wtm._git(wt, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
            return False, f"branch {branch} is missing"
        ahead = max(_count_unpushed(wt, "HEAD"), _count_unpushed(wt, f"refs/heads/{branch}"))
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        return False, f"it cannot be inspected ({type(e).__name__})"
    if ahead:
        return False, f"it has {ahead} commit(s) that are not on any remote"
    return True, ""


def _fetch(cfg: Config, project_ids: set[int]) -> None:
    """Delivery pushes by URL, so remote-tracking refs lag: refresh them once per project. A failure is ignored
    (the scan then stays conservative)."""
    for pid in project_ids:
        project = cfg.projects.get(pid)
        if project is None:
            continue
        try:
            wtm._git(project.local_path, "fetch", "--quiet", "origin", check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def candidates(store: Store, cfg: Config, home: Path, fetch: bool = False) -> list[Candidate]:
    root = Path(home) / "worktrees"
    if not root.is_dir():
        return []
    by_mr: dict[tuple[int, int], list] = {}
    for i in store.list():
        by_mr.setdefault((i.project_id, i.mr_iid), []).append(i)
    if fetch:
        _fetch(cfg, {int(m.group(1)) for e in root.iterdir() if (m := _NAME.fullmatch(e.name))})
    out: list[Candidate] = []
    for entry in sorted(root.iterdir()):
        m = _NAME.fullmatch(entry.name)
        if not m or entry.is_symlink() or not entry.is_dir() or not (entry / ".git").exists():
            continue
        key = (int(m.group(1)), int(m.group(2)))
        its = by_mr.get(key, [])
        if any(i.state not in TERMINAL for i in its):
            continue
        states: dict[str, int] = {}
        for i in its:
            states[i.state.value] = states.get(i.state.value, 0) + 1
        safe, reason = _safety(cfg, key[0], key[1], entry)
        out.append(Candidate(entry.name, key[0], key[1], "finished" if its else "orphan", _size(entry), states,
                             safe, reason, str(entry)))
    return out


def delete(store: Store, cfg: Config, home: Path, cid: str, fetch: bool = True) -> None:
    """Remove one worktree (and the local branch of the MR) after re-checking that it is still deletable."""
    if not _NAME.fullmatch(cid):
        raise CleanRefused(f"{cid!r} is not a worktree id (expected <project>-<mr>, like 129-597)")
    match = next((c for c in candidates(store, cfg, home, fetch=fetch) if c.id == cid), None)
    if match is None:
        raise CleanRefused(f"{cid} is not a finished worktree (it is missing, in use, or still has an active item)")
    if not match.safe:
        raise CleanRefused(f"{cid} was not deleted: {match.reason}")
    wt = Path(match.path)
    project = cfg.projects[match.project_id]
    wtm._git(project.local_path, "worktree", "remove", "--force", str(wt))
    wtm._git(project.local_path, "worktree", "prune")
    wtm._git(project.local_path, "branch", "-D", f"mr-agent/{cid}", check=False)
