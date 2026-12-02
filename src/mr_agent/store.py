from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .models import ALLOWED, Category, Decision, Evidence, Plan, State, ValidationReport, WorkItem


class InvalidTransition(Exception):
    pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL, mr_iid INTEGER NOT NULL, discussion_id TEXT NOT NULL,
  last_note_id INTEGER NOT NULL, state TEXT NOT NULL,
  plan TEXT, report TEXT, decision TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  commit_sha TEXT, diff_hash TEXT, reply_hash TEXT, reply_text TEXT, guidance TEXT,
  base_sha TEXT NOT NULL DEFAULT '', category TEXT, approved_sha TEXT,
  comment_text TEXT, comment_author TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, tip_sha TEXT NOT NULL, platform TEXT NOT NULL,
  status TEXT NOT NULL, dir TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
  steps TEXT NOT NULL DEFAULT '[]', pid INTEGER, started_at REAL NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, item_id INTEGER, project_id INTEGER, mr_iid INTEGER,
  role TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL, ok INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, mr_iid INTEGER NOT NULL,
  discussion_id TEXT NOT NULL, kind TEXT NOT NULL, ref INTEGER NOT NULL, text TEXT NOT NULL,
  resolve INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, done_at REAL,
  UNIQUE (project_id, mr_iid, discussion_id, kind, ref)
);
CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cost (day TEXT PRIMARY KEY, usd REAL NOT NULL);
CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, tokens INTEGER NOT NULL);
"""


def _dump(obj) -> str | None:
    return None if obj is None else json.dumps(asdict(obj))


def _plan(s: str | None) -> Plan | None:
    if s is None:
        return None
    d = json.loads(s)
    d["category"] = Category(d["category"])
    return Plan(**d)


def _load(cls, s: str | None):
    return None if s is None else cls(**json.loads(s))


class Store:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
        for col in ("approved_sha", "comment_text", "comment_author"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE items ADD COLUMN {col} TEXT")
        call_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(agent_calls)")}
        if "tokens" not in call_cols:
            self.conn.execute("ALTER TABLE agent_calls ADD COLUMN tokens INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    def _item(self, r: sqlite3.Row) -> WorkItem:
        return WorkItem(
            id=r["id"], project_id=r["project_id"], mr_iid=r["mr_iid"], discussion_id=r["discussion_id"],
            last_note_id=r["last_note_id"], state=State(r["state"]),
            plan=_plan(r["plan"]), report=_load(ValidationReport, r["report"]),
            decision=_load(Decision, r["decision"]), attempts=r["attempts"],
            commit_sha=r["commit_sha"], diff_hash=r["diff_hash"], reply_hash=r["reply_hash"],
            reply_text=r["reply_text"], guidance=r["guidance"], base_sha=r["base_sha"],
            category=Category(r["category"]) if r["category"] else None, approved_sha=r["approved_sha"],
            comment_text=r["comment_text"], comment_author=r["comment_author"],
        )

    def upsert_item(self, project_id: int, mr_iid: int, discussion_id: str,
                    last_note_id: int, base_sha: str = "", force_new: bool = False,
                    comment_text: str | None = None, comment_author: str | None = None) -> WorkItem:
        """Return the latest item for the thread if it covers last_note_id, else start a new round.

        force_new starts a new round even if the latest item already covers last_note_id."""
        cur = self.find(project_id, mr_iid, discussion_id)
        if cur is not None and cur.last_note_id >= last_note_id and not force_new:
            return cur
        c = self.conn.execute(
            "INSERT INTO items (project_id, mr_iid, discussion_id, last_note_id, state, base_sha,"
            " comment_text, comment_author) VALUES (?,?,?,?,?,?,?,?)",
            (project_id, mr_iid, discussion_id, last_note_id, State.NEW.value, base_sha,
             comment_text, comment_author))
        self.conn.commit()
        return self.get(c.lastrowid)

    def get(self, id: int) -> WorkItem:
        r = self.conn.execute("SELECT * FROM items WHERE id=?", (id,)).fetchone()
        if r is None:
            raise KeyError(id)
        return self._item(r)

    def find(self, project_id: int, mr_iid: int, discussion_id: str) -> WorkItem | None:
        r = self.conn.execute(
            "SELECT * FROM items WHERE project_id=? AND mr_iid=? AND discussion_id=? ORDER BY id DESC LIMIT 1",
            (project_id, mr_iid, discussion_id)).fetchone()
        return self._item(r) if r else None

    def list(self, states: set[State] | None = None) -> list[WorkItem]:
        items = [self._item(r) for r in self.conn.execute("SELECT * FROM items ORDER BY id")]
        return [i for i in items if states is None or i.state in states]

    def _save_sql(self, item: WorkItem, state: State):
        self.conn.execute(
            "UPDATE items SET last_note_id=?, state=?, plan=?, report=?, decision=?, attempts=?, commit_sha=?,"
            " diff_hash=?, reply_hash=?, reply_text=?, guidance=?, base_sha=?, category=?, approved_sha=?,"
            " comment_text=?, comment_author=? WHERE id=?",
            (item.last_note_id, state.value, _dump(item.plan), _dump(item.report), _dump(item.decision),
             item.attempts, item.commit_sha, item.diff_hash, item.reply_hash, item.reply_text, item.guidance,
             item.base_sha, item.category.value if item.category else None, item.approved_sha,
             item.comment_text, item.comment_author, item.id))

    def save(self, item: WorkItem) -> None:
        with self.conn:
            self._save_sql(item, item.state)

    def transition(self, item: WorkItem, to: State, reason: str) -> WorkItem:
        if to not in ALLOWED[item.state]:
            raise InvalidTransition(f"{item.state} -> {to}")
        frm = item.state
        with self.conn:  # one transaction: state change and audit row commit together or not at all
            self._save_sql(item, to)
            self._audit_sql("transition", {"item": item.id, "from": frm.value, "to": to.value, "reason": reason})
        item.state = to
        return item

    def _audit_sql(self, kind: str, payload: dict) -> None:
        self.conn.execute("INSERT INTO audit (ts, kind, payload) VALUES (?,?,?)",
                          (time.time(), kind, json.dumps(payload)))

    def audit(self, kind: str, payload: dict) -> None:
        with self.conn:
            self._audit_sql(kind, payload)

    def audit_log(self) -> list[dict]:
        return [{"ts": r["ts"], "kind": r["kind"], **json.loads(r["payload"])}
                for r in self.conn.execute("SELECT * FROM audit ORDER BY id")]

    def count_events(self, kind: str, since_s: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM audit WHERE kind=? AND ts>=?",
                                 (kind, time.time() - since_s)).fetchone()[0]

    # --- notices: reasons to post on threads the agent did not act on ---

    def notice_add(self, project_id: int, mr_iid: int, discussion_id: str, kind: str, ref: int, text: str,
                   resolve: bool, now: float | None = None) -> bool:
        """Queue a notice; False if the same (MR, thread, kind, reference) was queued before."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO notices (project_id, mr_iid, discussion_id, kind, ref, text, resolve, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (project_id, mr_iid, discussion_id, kind, ref, text, int(resolve), time.time() if now is None else now))
        self.conn.commit()
        return cur.rowcount == 1

    @staticmethod
    def _notice(r: sqlite3.Row) -> dict:
        return {**dict(r), "resolve": bool(r["resolve"])}

    def notices_list(self) -> list[dict]:
        return [self._notice(r) for r in self.conn.execute("SELECT * FROM notices ORDER BY id")]

    def notices_pending(self, project_id: int, mr_iid: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM notices WHERE project_id=? AND mr_iid=? AND status='pending' ORDER BY id",
                                 (project_id, mr_iid)).fetchall()
        return [self._notice(r) for r in rows]

    def notice_finish(self, notice_id: int, status: str, detail: str = "") -> None:
        self.conn.execute("UPDATE notices SET status=?, detail=?, done_at=? WHERE id=?",
                          (status, detail, time.time(), notice_id))
        self.conn.commit()

    def notice_attempt(self, notice_id: int) -> int:
        self.conn.execute("UPDATE notices SET attempts = attempts + 1 WHERE id=?", (notice_id,))
        self.conn.commit()
        return self.conn.execute("SELECT attempts FROM notices WHERE id=?", (notice_id,)).fetchone()[0]

    # --- cost log: one row per agent call, to see where the money goes ---

    def record_call(self, item_id: int | None, project_id: int | None, mr_iid: int | None, role: str, model: str,
                    usd: float, ok: bool, now: float | None = None, tokens: int = 0) -> None:
        self.conn.execute("INSERT INTO agent_calls (ts, item_id, project_id, mr_iid, role, model, usd, ok, tokens)"
                          " VALUES (?,?,?,?,?,?,?,?,?)",
                          (time.time() if now is None else now, item_id, project_id, mr_iid, role, model, usd, int(ok),
                           tokens))
        self.conn.commit()

    def calls_since(self, ts: float) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM agent_calls WHERE ts >= ? ORDER BY id", (ts,)).fetchall()
        return [{**dict(r), "ok": bool(r["ok"])} for r in rows]

    # --- UI verifier evidence ---

    @staticmethod
    def _evidence(r: sqlite3.Row) -> Evidence:
        return Evidence(id=r["id"], item_id=r["item_id"], tip_sha=r["tip_sha"], platform=r["platform"],
                        status=r["status"], dir=r["dir"], summary=r["summary"], steps=json.loads(r["steps"]),
                        pid=r["pid"], started_at=r["started_at"], created_at=r["created_at"])

    def evidence_start(self, item_id: int, tip_sha: str, platform: str, pid: int, now: float) -> int:
        cur = self.conn.execute(
            "INSERT INTO evidence (item_id, tip_sha, platform, status, pid, started_at, created_at)"
            " VALUES (?,?,?,?,?,?,?)", (item_id, tip_sha, platform, "running", pid, now, now))
        self.conn.commit()
        return cur.lastrowid

    def evidence_finish(self, evidence_id: int, status: str, dir: str, summary: str, steps: list[str]) -> None:
        self.conn.execute("UPDATE evidence SET status=?, dir=?, summary=?, steps=?, pid=NULL WHERE id=?",
                          (status, dir, summary, json.dumps(steps), evidence_id))
        self.conn.commit()

    def evidence_for_item(self, item_id: int) -> list[Evidence]:
        rows = self.conn.execute("SELECT * FROM evidence WHERE item_id=? ORDER BY id DESC", (item_id,)).fetchall()
        return [self._evidence(r) for r in rows]

    def evidence_running(self) -> list[Evidence]:
        rows = self.conn.execute("SELECT * FROM evidence WHERE status='running' ORDER BY id").fetchall()
        return [self._evidence(r) for r in rows]

    @staticmethod
    def _stale(e: Evidence, is_alive, now: float | None, max_age_s: float | None) -> bool:
        """A `running` row is stale when its process is gone, or it is older than any run can last (a recycled pid)."""
        return (e.pid is None or not is_alive(e.pid)
                or (max_age_s is not None and now is not None and now - e.started_at > max_age_s))

    def evidence_claim(self, item_ids: list[int], tip_sha: str, platform: str, pid: int, now: float, is_alive,
                       max_age_s: float | None = None) -> list[int] | None:
        """Atomically: reap stale `running` rows, and if none is live start one `running` row per item.

        Returns the new row ids, or None when a live verification already runs. One `BEGIN IMMEDIATE` transaction,
        so two processes starting at the same moment cannot both win."""
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            live = False
            for e in [self._evidence(r) for r in self.conn.execute("SELECT * FROM evidence WHERE status='running'")]:
                if self._stale(e, is_alive, now, max_age_s):
                    self.conn.execute("UPDATE evidence SET status='error', summary='interrupted', pid=NULL WHERE id=?",
                                      (e.id,))
                else:
                    live = True
            if live:
                self.conn.commit()
                return None
            ids = [self.conn.execute(
                "INSERT INTO evidence (item_id, tip_sha, platform, status, pid, started_at, created_at)"
                " VALUES (?,?,?,?,?,?,?)", (i, tip_sha, platform, "running", pid, now, now)).lastrowid
                for i in item_ids]
            self.conn.commit()
            return ids
        except BaseException:
            self.conn.rollback()
            raise

    def evidence_reap(self, is_alive, now: float | None = None, max_age_s: float | None = None) -> list[int]:
        """Mark stale `running` rows as `error: interrupted`; return their ids."""
        dead = [e.id for e in self.evidence_running() if self._stale(e, is_alive, now, max_age_s)]
        for eid in dead:
            self.evidence_finish(eid, "error", "", "interrupted", [])
        return dead

    def evidence_item_ids(self) -> list[int]:
        return [r["item_id"] for r in self.conn.execute("SELECT DISTINCT item_id FROM evidence")]

    def evidence_dirs_for_items(self, item_ids: list[int]) -> list[str]:
        if not item_ids:
            return []
        marks = ",".join("?" * len(item_ids))
        rows = self.conn.execute(f"SELECT DISTINCT dir FROM evidence WHERE item_id IN ({marks}) AND dir != ''",
                                 item_ids).fetchall()
        return [r["dir"] for r in rows]

    def evidence_forget(self, item_ids: list[int]) -> None:
        if item_ids:
            self.conn.execute(f"DELETE FROM evidence WHERE item_id IN ({','.join('?' * len(item_ids))})", item_ids)
            self.conn.commit()

    def add_cost(self, usd: float) -> None:
        self.conn.execute("INSERT INTO cost (day, usd) VALUES (?,?)"
                          " ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd",
                          (date.today().isoformat(), usd))
        self.conn.commit()

    def cost_today(self) -> float:
        r = self.conn.execute("SELECT usd FROM cost WHERE day=?", (date.today().isoformat(),)).fetchone()
        return r["usd"] if r else 0.0

    @staticmethod
    def today() -> str:
        return date.today().isoformat()

    def add_usage(self, tokens: int, day: str | None = None) -> None:
        """Add (or, negative, refund) tokens on `day` (default today). A reservation that spans midnight refunds the
        day it was charged."""
        self.conn.execute("INSERT INTO usage (day, tokens) VALUES (?,?)"
                          " ON CONFLICT(day) DO UPDATE SET tokens = tokens + excluded.tokens",
                          (day or self.today(), int(tokens)))
        self.conn.commit()

    def tokens_today(self) -> int:
        r = self.conn.execute("SELECT tokens FROM usage WHERE day=?", (self.today(),)).fetchone()
        return r["tokens"] if r else 0

    def get_flag(self, name: str) -> str | None:
        r = self.conn.execute("SELECT value FROM flags WHERE name=?", (name,)).fetchone()
        return r["value"] if r else None

    def set_flag(self, name: str, value: str) -> None:
        self.conn.execute("INSERT INTO flags (name, value) VALUES (?,?)"
                          " ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, value))
        self.conn.commit()
