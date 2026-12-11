"""Trust ladder (spec §5.3b): per-category autonomy levels backed by recorded evidence.

Nothing here promotes automatically; only the public `promote` changes a level upward,
and only the CLI user invokes it.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from mr_agent.store import Store

DAY = 86400.0
MAX_LEVEL = 3
MIN_CI_RATE = 0.95
MIN_MRS = 3
WINDOW_S = 14 * DAY
# next_level -> (min consecutive approved_unchanged tasks, min span in days between first and last)
_THRESHOLDS = {2: (20, 0), 3: (50, 30)}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trust_levels (
  category TEXT PRIMARY KEY, level INTEGER NOT NULL, updated_at REAL NOT NULL,
  streak_reset_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trust_evidence (
  item_id INTEGER PRIMARY KEY, category TEXT NOT NULL, mr_key TEXT NOT NULL,
  approved_unchanged INTEGER NOT NULL, ci_green_first_try INTEGER,
  reopened INTEGER, reverted INTEGER, created_at REAL NOT NULL,
  source TEXT NOT NULL DEFAULT 'human'
);
"""


class NotEligible(Exception):
    pass


@dataclass
class Eligibility:
    eligible: bool
    next_level: int
    missing: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def _init(store: Store) -> None:
    store.conn.executescript(_SCHEMA)
    cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(trust_evidence)")}
    if "source" not in cols:  # a database from before the evidence knew who approved: those were all human approvals
        store.conn.execute("ALTER TABLE trust_evidence ADD COLUMN source TEXT NOT NULL DEFAULT 'human'")
        store.conn.commit()


def _now(now: float | None) -> float:
    return time.time() if now is None else now


def _row(store: Store, category: str):
    _init(store)
    return store.conn.execute("SELECT * FROM trust_levels WHERE category=?", (category,)).fetchone()


def level(store: Store, category: str, floor: int = 1) -> int:
    """The category's level. `floor` (config `autonomy_level`) is the level of a category that has no stored level yet;
    once a category has one (a promotion, or a demotion after a rejection/reopen/red CI) the stored level wins."""
    r = _row(store, category)
    return r["level"] if r else max(1, floor)


def record(store: Store, item_id: int, category: str, approved_unchanged: bool, mr_key: str,
           now: float | None = None, source: Literal["human", "auto"] = "human") -> None:
    """Evidence of one delivered item. `source` is who approved it: only `human` rows can extend a promotion streak."""
    _init(store)
    with store.conn:
        store.conn.execute(
            "INSERT INTO trust_evidence (item_id, category, mr_key, approved_unchanged, created_at, source)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET"
            " category=excluded.category, mr_key=excluded.mr_key, approved_unchanged=excluded.approved_unchanged,"
            " source=excluded.source",
            (item_id, str(category), mr_key, int(approved_unchanged), _now(now), source))


def mark(store: Store, item_id: int, field: Literal["ci_green_first_try", "reopened", "reverted"],
         value: bool) -> None:
    if field not in ("ci_green_first_try", "reopened", "reverted"):
        raise ValueError(field)
    _init(store)
    with store.conn:
        store.conn.execute(f"UPDATE trust_evidence SET {field}=? WHERE item_id=?", (int(value), item_id))


def eligibility(store: Store, category: str, now: float | None = None) -> Eligibility:
    category = str(category)
    now = _now(now)
    cur = level(store, category)
    nxt = min(cur + 1, MAX_LEVEL)
    if category == "other":
        return Eligibility(False, nxt, ["category 'other' is never promoted"], {})
    if cur >= MAX_LEVEL:
        return Eligibility(False, cur, [f"already at max level L{MAX_LEVEL}"], {})

    r = _row(store, category)
    reset_at = r["streak_reset_at"] if r else 0.0
    rows = store.conn.execute(
        "SELECT * FROM trust_evidence WHERE category=? AND created_at>? ORDER BY created_at DESC, item_id DESC",
        (category, reset_at)).fetchall()
    streak = []
    auto_delivered = 0  # clean, but nobody reviewed them: they neither extend nor break the streak
    for row in rows:
        if not row["approved_unchanged"] or row["reopened"] or row["reverted"]:
            break  # bad evidence counts whoever approved it
        if row["source"] == "auto":
            auto_delivered += 1
            continue
        streak.append(row)

    need_n, need_days = _THRESHOLDS[nxt]
    mrs = len({x["mr_key"] for x in streak})
    span_days = (streak[0]["created_at"] - streak[-1]["created_at"]) / DAY if streak else 0.0
    known = [x["ci_green_first_try"] for x in streak if x["ci_green_first_try"] is not None]
    ci_rate = sum(known) / len(known) if known else None
    recent_flags = sum(1 for x in rows if (x["reopened"] or x["reverted"]) and now - x["created_at"] <= WINDOW_S)

    missing = []
    if len(streak) < need_n:
        missing.append(f"{need_n - len(streak)} more consecutive approved-unchanged tasks (need {need_n})")
    if mrs < MIN_MRS:
        missing.append(f"tasks from {MIN_MRS - mrs} more distinct MRs (need {MIN_MRS})")
    if need_days and span_days < need_days:
        missing.append(f"{need_days - span_days:.1f} more days (need {need_days} days across tasks)")
    if recent_flags:
        missing.append(f"{recent_flags} reopen/revert within 14 days (need 0)")
    if category not in ("answer_question", "skip") and (ci_rate is None or ci_rate < MIN_CI_RATE):  # a reply has no CI to run
        have = "no CI data" if ci_rate is None else f"{ci_rate:.0%}"
        missing.append(f"first-try green CI rate >= {MIN_CI_RATE:.0%} (have {have})")
    stats = {"streak": len(streak), "mrs": mrs, "span_days": span_days, "ci_green_rate": ci_rate,
             "reopen_revert_14d": recent_flags, "auto_delivered": auto_delivered}
    return Eligibility(not missing, nxt, missing, stats)


def promote(store: Store, category: str, now: float | None = None) -> int:
    category = str(category)
    now = _now(now)
    e = eligibility(store, category, now)
    if not e.eligible:
        raise NotEligible("; ".join(e.missing))
    frm = level(store, category)
    _set_level(store, category, e.next_level, now, "trust_promote", {"from": frm, "stats": e.stats})
    return e.next_level


def demote(store: Store, category: str, reason: str, now: float | None = None,
           notify: Callable[[str], None] | None = None) -> int:
    """Lower the category one level (minimum L1) and reset its streak. `notify` gets a one-line message."""
    category = str(category)
    frm = level(store, category)
    to = max(1, frm - 1)
    _set_level(store, category, to, _now(now), "trust_demote", {"from": frm, "reason": reason})
    if notify is not None:
        notify(f"trust: {category} demoted to L{to} ({reason})")
    return to


def _set_level(store: Store, category: str, to: int, now: float, kind: str, extra: dict) -> None:
    _init(store)
    with store.conn:
        store.conn.execute(
            "INSERT INTO trust_levels (category, level, updated_at, streak_reset_at) VALUES (?,?,?,?)"
            " ON CONFLICT(category) DO UPDATE SET level=excluded.level, updated_at=excluded.updated_at,"
            " streak_reset_at=excluded.streak_reset_at",
            (category, to, now, now))
        store._audit_sql(kind, {"category": category, "to": to, **extra})
