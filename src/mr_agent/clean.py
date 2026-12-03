"""Finding and deleting finished worktrees (spec 2026-12-03-clean-worktrees-design.md), and the UI verifier's leftovers:
build copies a crashed run left behind, and the reproducible part of the build cache (never the fetched packages).

A worktree under <home>/worktrees/<project>-<iid> is a candidate when every item of that MR is finished (or it has no
item at all). Deleting it always needs an explicit approval, and is re-checked at delete time: a worktree that holds work
which exists nowhere else (uncommitted changes, commits on no remote ref) is never deletable."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from mr_agent import worktree as wtm
from mr_agent.config import Config
from mr_agent.models import TERMINAL
from mr_agent.store import Store

_NAME = re.compile(r"^([0-9]+)-([0-9]+)$")
_COPY = re.compile(r"^copy:([0-9]+)/(ios|android)/((?:test-)?[0-9a-f]{40})$")
_CACHE = re.compile(r"^cache:([0-9]+)$")
CACHE_KEEP = {"SourcePackages"}   # slow to fetch, and needed for the next build; everything else rebuilds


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


def _size(path: Path, disk: bool = False) -> int:
    """Bytes of the files under `path`. `disk`: what `du` reports (blocks really used, a hard-linked file counted once),
    which is what freeing space means for a build cache full of sparse and linked files."""
    total, seen = 0, set()
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            if disk:
                if st.st_nlink > 1 and (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
                total += st.st_blocks * 512
            else:
                total += st.st_size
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


def _verifier_busy(store: Store) -> str:
    """Why the UI verifier's directories must not be touched right now ('' when nothing is using them)."""
    for e in store.evidence_running():
        if e.pid is not None:
            try:
                os.kill(e.pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            return "a UI verification is running"
    probe = subprocess.run(["pgrep", "-x", "xcodebuild"], capture_output=True)
    if probe.returncode == 0:
        return "an xcodebuild is running"
    return ""


def _cache_children(home: Path, project_id: int) -> list[Path]:
    root = Path(home) / "ui-build-cache" / str(project_id)
    if not root.is_dir() or root.is_symlink():
        return []
    return [p for p in sorted(root.iterdir()) if p.name not in CACHE_KEEP]


def _leftovers(store: Store, cfg: Config, home: Path) -> list[Candidate]:
    busy = _verifier_busy(store)
    out: list[Candidate] = []
    builds = Path(home) / "ui-build"
    if builds.is_dir():
        for proj in sorted(builds.iterdir()):
            if not proj.name.isdigit() or not proj.is_dir() or proj.is_symlink():
                continue
            for plat in sorted(proj.iterdir()):
                if plat.is_symlink() or not plat.is_dir():
                    continue
                for copy in sorted(plat.iterdir()):
                    cid = f"copy:{proj.name}/{plat.name}/{copy.name}"
                    if not _COPY.fullmatch(cid) or copy.is_symlink() or not copy.is_dir():
                        continue
                    reason = busy or ("" if int(proj.name) in cfg.projects else f"project {proj.name} is not configured")
                    out.append(Candidate(cid, int(proj.name), 0, "build_copy", _size(copy, disk=True), {}, not reason, reason, str(copy)))
    cache = Path(home) / "ui-build-cache"
    if cache.is_dir():
        for proj in sorted(cache.iterdir()):
            if not proj.name.isdigit() or not proj.is_dir() or proj.is_symlink():
                continue
            size = sum(_size(p, disk=True) if p.is_dir() and not p.is_symlink() else 0 for p in _cache_children(home, int(proj.name)))
            if size:
                out.append(Candidate(f"cache:{proj.name}", int(proj.name), 0, "build_cache", size, {}, not busy, busy,
                                     str(proj)))
    return out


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
    out = _worktree_candidates(store, cfg, home, fetch)
    return out + _leftovers(store, cfg, home)


def _worktree_candidates(store: Store, cfg: Config, home: Path, fetch: bool) -> list[Candidate]:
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
    if _COPY.fullmatch(cid) or _CACHE.fullmatch(cid):
        return _delete_leftover(store, cfg, home, cid)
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


def _delete_leftover(store: Store, cfg: Config, home: Path, cid: str) -> None:
    """Remove one build copy, or the reproducible part of one project's build cache, after re-checking nothing uses it."""
    if (busy := _verifier_busy(store)):
        raise CleanRefused(f"{cid} was not deleted: {busy}")
    if (m := _COPY.fullmatch(cid)):
        project = cfg.projects.get(int(m.group(1)))
        if project is None:
            raise CleanRefused(f"{cid} was not deleted: project {m.group(1)} is not configured")
        root = (Path(home) / "ui-build").resolve()
        copy = (root / m.group(1) / m.group(2) / m.group(3))
        if copy.is_symlink() or not copy.is_dir() or root not in copy.resolve().parents:
            raise CleanRefused(f"{cid} is not a build copy")
        from mr_agent.ui_verify.build import remove_build_copy
        remove_build_copy(Path(project.local_path), copy)
        if copy.exists():
            raise CleanRefused(f"{cid} could not be removed completely")
        return
    pid = int(_CACHE.fullmatch(cid).group(1))
    root = (Path(home) / "ui-build-cache").resolve()
    for child in _cache_children(home, pid):
        if child.is_symlink() or root not in child.resolve().parents:
            continue   # never follow a link out of the cache
        shutil.rmtree(child) if child.is_dir() else child.unlink()
