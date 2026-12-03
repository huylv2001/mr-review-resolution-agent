"""Try a project's UI-verify build command once, without an MR, an agent or any tokens (the Setup tab's "Test build command").

It builds the current HEAD of the project's clone in a throwaway detached copy, under the same sandbox as a real
verification, checks that the app path exists afterwards, and removes the copy."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from mr_agent import worktree as wtm
from mr_agent.config import Config
from mr_agent.ui_verify.build import find_artifact, make_build_copy, remove_build_copy, run_build, run_prepare


class BuildCheckRefused(Exception):
    """The build cannot be tried (the message says why)."""


def check_build(cfg: Config, home: Path, project_id: int, platform: str,
                build: Callable[..., tuple[bool, str]] = run_build,
                prepare: Callable[..., tuple[bool, str]] = run_prepare) -> dict:
    project = cfg.projects.get(project_id)
    uv = project.ui_verify if project else None
    if uv is None or not uv.enabled:
        raise BuildCheckRefused(f"UI verification is not set up for project {project_id}: save the settings first.")
    targets = uv.resolved_targets()
    if platform not in targets:
        raise BuildCheckRefused(f"{platform} is not set up for project {project_id} (set up: {', '.join(targets) or 'none'}).")
    target = targets[platform]
    clone = Path(project.local_path)
    sha = wtm._git(clone, "rev-parse", "HEAD").stdout.strip()
    home = Path(home)
    copy = home / "ui-build" / str(project_id) / platform / f"test-{sha}"
    build_dir = home / "ui-build-cache" / str(project_id)
    build_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        make_build_copy(clone, sha, copy)
        if target.prepare_cmd:
            ok, tail = prepare(copy, target.prepare_cmd, build_dir, sha, target.device, uv.build_timeout_s)
            if not ok:
                return {"ok": False, "stage": "prepare", "sha": sha, "seconds": round(time.monotonic() - started, 1),
                        "message": f"The prepare command failed: {tail.strip()[-600:]}"}
        ok, tail = build(copy, target.build_cmd, build_dir, sha, target.device, uv.build_timeout_s)
        found = ok and find_artifact(copy, target.app_path) is not None
    finally:
        remove_build_copy(clone, copy)
    took = round(time.monotonic() - started, 1)
    if not ok:
        return {"ok": False, "stage": "build", "sha": sha, "seconds": took, "message": f"The build failed: {tail.strip()[-600:]}"}
    if not found:
        return {"ok": False, "stage": "artifact", "sha": sha, "seconds": took,
                "message": f"The build succeeded but produced nothing at {target.app_path} (it must end up inside the build copy)."}
    return {"ok": True, "stage": "built", "sha": sha, "seconds": took,
            "message": f"Built {target.app_path} in {took:.0f}s from {sha[:8]}."}
