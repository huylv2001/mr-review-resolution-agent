"""How long UI evidence is kept: until the MR is merged or closed, or 14 days after its item reached a terminal state.

Directories are only ever deleted when they are inside `<home>/evidence`; a path stored in the database that points
anywhere else is forgotten (the row is removed) but never touched on disk.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from mr_agent import config
from mr_agent.models import TERMINAL
from mr_agent.store import Store

DAY_S = 86400


def _remove_dirs(store: Store, item_ids: list[int], home: Path) -> int:
    root = (Path(home) / "evidence").resolve()
    removed = 0
    for d in store.evidence_dirs_for_items(item_ids):  # recorded directories (kept only if inside the root)
        p = Path(d).resolve()
        if p.is_dir() and root in p.parents and p.parent != root:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    for i in item_ids:  # everything under <item_id>, including screenshots of an interrupted run no row names
        tree = root / str(i)
        if tree.is_dir() and root in tree.parents:
            removed += sum(1 for c in tree.iterdir() if c.is_dir())
            shutil.rmtree(tree, ignore_errors=True)
    store.evidence_forget(item_ids)
    return removed


def forget_mr(store: Store, project_id: int, mr_iid: int, home: Path | None = None) -> int:
    """Delete the evidence of every item of the MR; returns the directories removed."""
    ids = [i.id for i in store.list() if (i.project_id, i.mr_iid) == (project_id, mr_iid)]
    return _remove_dirs(store, ids, home or config.home())


def purge_expired(store: Store, home: Path, now: float, days: int = 14) -> int:
    """Delete the evidence of items that have been terminal for more than `days` days."""
    last_terminal: dict[int, float] = {}
    for e in store.audit_log():
        if e["kind"] == "transition" and e.get("to") in {s.value for s in TERMINAL}:
            last_terminal[e["item"]] = e["ts"]
    terminal = {i.id for i in store.list() if i.state in TERMINAL}
    expired = [i for i in store.evidence_item_ids()
               if i in terminal and i in last_terminal and now - last_terminal[i] > days * DAY_S]
    return _remove_dirs(store, expired, home)
