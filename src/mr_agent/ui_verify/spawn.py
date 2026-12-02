"""Auto mode: start `mr-agent ui-verify` as a detached process for an MR that has UI items without evidence.

Only when `ui_verify.enabled and ui_verify.auto`, the agent is not paused, no verification is running, and none was
started for this MR in the last 30 minutes (a failing build would otherwise loop). The scheduler never waits for it.
"""
from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from mr_agent import config
from mr_agent.store import Store
from mr_agent.ui_verify.runner import _pid_alive, pending_items

SPAWN_COOLDOWN_S = 30 * 60


def maybe_spawn_verify(store: Store, cfg, project_id: int, mr_iid: int, *, popen: Callable = subprocess.Popen,
                       now: float, home: Path | None = None) -> bool:
    project = cfg.projects.get(project_id)
    uv = project.ui_verify if project else None
    if uv is None or not (uv.enabled and uv.auto) or store.get_flag("paused"):
        return False
    home = Path(home) if home else config.home()
    store.evidence_reap(_pid_alive)
    if store.evidence_running():
        return False
    if any(e["kind"] == "ui_verify_spawned" and e.get("project") == project_id and e.get("mr") == mr_iid
           and now - e["ts"] < SPAWN_COOLDOWN_S for e in store.audit_log()):
        return False
    if not any(pending_items(store, home, project_id, mr_iid, p) for p in uv.resolved_targets()):
        return False
    log_dir = home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "ui-verify.log", "ab")
    popen([sys.executable, "-m", "mr_agent", "ui-verify", str(mr_iid), "--project", str(project_id)],
          start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    store.audit("ui_verify_spawned", {"project": project_id, "mr": mr_iid})
    return True
