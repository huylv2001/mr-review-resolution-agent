"""Collector: turn GitLab discussions into work items and apply the reviewer trust filter."""

from __future__ import annotations

from collections.abc import Callable

from .config import Config
from .gitlab.base import GitLabClient
from .models import TERMINAL, Discussion, Note, State, User, WorkItem

TRUSTED_ACCESS_LEVEL = 30  # Developer


def _actionable_note(d: Discussion, me: User) -> Note | None:
    """Last note that is neither a system note nor written by me."""
    return next((n for n in reversed(d.notes) if not n.system and n.author.id != me.id), None)


def _is_trusted(gl: GitLabClient, cfg: Config, project_id: int, note: Note) -> bool:
    if note.author.bot:
        return False
    return (note.author.username in cfg.trusted_reviewers
            or gl.access_level(project_id, note.author.id) >= TRUSTED_ACCESS_LEVEL)


def _audit_ignored(store, mr, d: Discussion, note: Note) -> None:
    if any(e["kind"] == "ignored_untrusted" and e["note"] == note.id for e in store.audit_log()):
        return
    store.audit("ignored_untrusted", {
        "project": mr.project_id, "mr": mr.iid, "discussion": d.id,
        "note": note.id, "author": note.author.username,
    })


def collect(gl: GitLabClient, store, cfg: Config, me: User,
            on_reopened: Callable[[WorkItem], None] = lambda item: None) -> list[WorkItem]:
    """Sync open-MR discussions into the store; return the newly created (NEW) items.

    `on_reopened` is called with a DONE item whose thread got a fresh reviewer note
    after the agent resolved it; that note is then handled like any new note.
    """
    created: list[WorkItem] = []
    mrs = gl.list_open_mrs(me.id if cfg.only_own_mrs else None, list(cfg.projects))
    for mr in mrs:
        for d in gl.list_discussions(mr.project_id, mr.iid):
            if not d.resolvable:
                continue
            item = store.find(mr.project_id, mr.iid, d.id)
            if d.resolved:
                if item is not None and item.state not in TERMINAL:
                    store.transition(item, State.SKIPPED, "resolved_by_human")
                continue
            note = _actionable_note(d, me)
            if note is None:
                continue
            if not _is_trusted(gl, cfg, mr.project_id, note):
                _audit_ignored(store, mr, d, note)
                continue
            if item is not None and note.id <= item.last_note_id:
                continue
            if item is not None:
                if item.state == State.DONE:
                    on_reopened(item)
                elif item.state not in TERMINAL:
                    store.transition(item, State.SKIPPED, "superseded")
            created.append(store.upsert_item(mr.project_id, mr.iid, d.id, note.id, base_sha=mr.sha))
    return created
