"""Collector: turn GitLab discussions into work items and apply the reviewer trust filter."""

from __future__ import annotations

import re
from collections.abc import Callable

from .config import Config
from .gitlab.base import GitLabClient
from .owner import owner_id
from .notices import notice_text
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


def _filter_reason(cfg: Config, note: Note) -> str | None:
    """Why this note must never become an item (cost control), or None. Costs no API call."""
    if note.author.username in cfg.ignore_authors:
        return f"author {note.author.username} is ignored"
    for pattern in cfg.skip_patterns:
        if re.search(pattern, note.body or "", re.IGNORECASE):
            return f"skip_patterns matched {pattern!r}"
    return None


def _audit_filtered(store, mr, d: Discussion, note: Note, reason: str) -> None:
    if any(e["kind"] == "filtered_comment" and e["note"] == note.id for e in store.audit_log()):
        return
    store.audit("filtered_comment", {"project": mr.project_id, "mr": mr.iid, "discussion": d.id, "note": note.id,
                                     "author": note.author.username, "reason": reason})


def _audit_ignored(store, mr, d: Discussion, note: Note) -> None:
    if any(e["kind"] == "ignored_untrusted" and e["note"] == note.id for e in store.audit_log()):
        return
    store.audit("ignored_untrusted", {
        "project": mr.project_id, "mr": mr.iid, "discussion": d.id,
        "note": note.id, "author": note.author.username,
    })


def _already_reopened(store, item: WorkItem) -> bool:
    return any(e["kind"] == "reopened" and e["item_id"] == item.id for e in store.audit_log())


def collect(gl: GitLabClient, store, cfg: Config, me: User,
            on_reopened: Callable[[WorkItem], None] = lambda item: None) -> list[WorkItem]:
    """Sync open-MR discussions into the store; return the newly created (NEW) items.

    `on_reopened` is called (at most once per DONE item) with a DONE item whose thread is unresolved again (a new
    note is not required); the latest trusted note then starts a new item.
    """
    created: list[WorkItem] = []
    mrs = gl.list_open_mrs(owner_id(gl, cfg, me) if cfg.only_own_mrs else None, list(cfg.projects))
    for mr in mrs:
        for d in gl.list_discussions(mr.project_id, mr.iid):
            if not d.resolvable:
                continue
            item = store.find(mr.project_id, mr.iid, d.id)
            if d.resolved:
                if item is not None and item.state not in TERMINAL:
                    store.transition(item, State.SKIPPED, "resolved_by_human")
                continue
            reopened = item is not None and item.state == State.DONE
            if reopened and not _already_reopened(store, item):
                store.audit("reopened", {"item_id": item.id, "discussion_id": d.id})
                on_reopened(item)
            note = _actionable_note(d, me)
            if note is None:
                continue
            if (why := _filter_reason(cfg, note)):
                _audit_filtered(store, mr, d, note, why)
                if cfg.skip_notices:
                    store.notice_add(mr.project_id, mr.iid, d.id, "filtered", note.id, notice_text("filtered", why), True)
                continue
            if not _is_trusted(gl, cfg, mr.project_id, note):
                _audit_ignored(store, mr, d, note)
                continue
            if item is not None and not reopened:
                if note.id <= item.last_note_id:
                    continue
                if item.state not in TERMINAL:
                    store.transition(item, State.SKIPPED, "superseded")
            created.append(store.upsert_item(mr.project_id, mr.iid, d.id, note.id,
                                             base_sha=mr.sha, force_new=reopened,
                                             comment_text=note.body, comment_author=note.author.username))
    return created
