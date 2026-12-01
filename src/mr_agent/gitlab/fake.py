"""Offline GitLab double backed by a JSON fixture and a local bare git repo.

Fixture shape (tests/fixtures/sample_mr.json):
{
  "current_user": {"id", "username", "bot"},
  "users": [{"id", "username", "bot"}, ...],
  "access_levels": {"<project_id>": {"<user_id>": level}},   # 30 = Developer
  "branches": {"<project_id>": {"<name>": {"protected": bool, "default": bool}}},
  "mr": {"project_id", "iid", "title", "source_branch", "target_branch",
         "state", "author_id", "web_url"},
  "discussions": [{"id", "resolvable", "resolved", "path", "line",
                   "notes": [{"id", "author_id", "body", "created_at", "system"}]}]
}
The MR `sha` is not stored: it is the live head of `source_branch` in the bare remote.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

from mr_agent.models import Discussion, MergeRequest, Note, User


class FakeGitLab:
    def __init__(self, data: dict, remote_repo: Path):
        self._remote = remote_repo
        self._users = {u["id"]: User(u["id"], u["username"], u.get("bot", False)) for u in data["users"]}
        self._me = self._users[data["current_user"]["id"]]
        self._access = {int(p): {int(u): lvl for u, lvl in m.items()} for p, m in data["access_levels"].items()}
        self._branches = {int(p): b for p, b in data["branches"].items()}
        self._mr = data["mr"]
        self._discussions = [
            Discussion(
                id=d["id"],
                resolvable=d["resolvable"],
                resolved=d["resolved"],
                path=d.get("path"),
                line=d.get("line"),
                notes=[
                    Note(n["id"], self._users[n["author_id"]], n["body"], n["created_at"], n.get("system", False))
                    for n in d["notes"]
                ],
            )
            for d in data["discussions"]
        ]
        self._pipelines: dict[str, str] = {}
        self._next_note_id = max((n.id for d in self._discussions for n in d.notes), default=0) + 1
        self.calls: list[tuple] = []

    @classmethod
    def from_fixture(cls, path: Path, remote_repo: Path) -> FakeGitLab:
        return cls(json.loads(Path(path).read_text()), remote_repo)

    # --- test helpers ---
    def add_note(self, discussion_id: str, author: User, body: str) -> int:
        d = self._find(discussion_id)
        note = Note(self._next_note_id, author, body, "2026-12-01T00:00:00Z")
        self._next_note_id += 1
        d.notes.append(note)
        return note.id

    def set_pipeline(self, sha: str, status: str) -> None:
        self._pipelines[sha] = status

    def _find(self, discussion_id: str) -> Discussion:
        for d in self._discussions:
            if d.id == discussion_id:
                return d
        raise KeyError(f"unknown discussion id: {discussion_id!r}")

    def _check_mr(self, project_id: int, iid: int) -> None:
        if (project_id, iid) != (self._mr["project_id"], self._mr["iid"]):
            raise KeyError(f"unknown merge request: project {project_id} iid {iid}")

    def _remote_head(self, branch: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(self._remote), "rev-parse", f"refs/heads/{branch}"],
            check=True, capture_output=True, text=True,
        )
        return out.stdout.strip()

    # --- GitLabClient ---
    def current_user(self) -> User:
        return self._me

    def find_user(self, username: str) -> User | None:
        return next((u for u in self._users.values() if u.username == username), None)

    def _mr_obj(self) -> MergeRequest:
        m = self._mr
        return MergeRequest(
            m["project_id"], m["iid"], m["title"], m["source_branch"], m["target_branch"],
            m["state"], m["author_id"], self._remote_head(m["source_branch"]), m["web_url"],
            m.get("source_project_id", m["project_id"]), m.get("detailed_merge_status", ""),
        )

    def list_open_mrs(self, author_id: int | None, project_ids: list[int]) -> list[MergeRequest]:
        mr = self._mr_obj()
        ok = mr.state == "opened" and mr.project_id in project_ids and author_id in (None, mr.author_id)
        return [mr] if ok else []

    def rebase(self, project_id: int, iid: int) -> None:
        self._check_mr(project_id, iid)
        self.calls.append(("rebase", project_id, iid))
        self._mr["detailed_merge_status"] = "mergeable"

    def get_mr(self, project_id: int, iid: int) -> MergeRequest:
        self._check_mr(project_id, iid)
        return self._mr_obj()

    def list_discussions(self, project_id: int, iid: int) -> list[Discussion]:
        self._check_mr(project_id, iid)
        return copy.deepcopy(self._discussions)

    def access_level(self, project_id: int, user_id: int) -> int:
        return self._access.get(project_id, {}).get(user_id, 0)

    def branch_info(self, project_id: int, name: str) -> tuple[bool, bool]:
        b = self._branches.get(project_id, {}).get(name, {})
        return b.get("protected", False), b.get("default", False)

    def pipeline_status(self, project_id: int, sha: str) -> str | None:
        return self._pipelines.get(sha)

    def reply(self, project_id: int, iid: int, discussion_id: str, body: str) -> int:
        self._check_mr(project_id, iid)
        self.calls.append(("reply", project_id, iid, discussion_id, body))
        return self.add_note(discussion_id, self._me, body)

    def resolve(self, project_id: int, iid: int, discussion_id: str) -> None:
        self._check_mr(project_id, iid)
        self.calls.append(("resolve", project_id, iid, discussion_id))
        self._find(discussion_id).resolved = True

    def push_url(self, project_id: int) -> str:
        return str(self._remote)

    def git_env(self) -> dict[str, str]:
        return {}
