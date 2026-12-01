"""GitLab REST (/api/v4) implementation of GitLabClient. The token never leaves this object
except through the PRIVATE-TOKEN header and the env returned by git_env()."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from urllib.parse import quote

import httpx

from mr_agent.gitlab.base import AuthError
from mr_agent.models import Discussion, MergeRequest, Note, User

_AUTH_MSG = "GitLab token invalid or expired — run `mr-agent setup`"
_ASKPASS = """#!/bin/sh
case "$1" in
  Username*) echo oauth2 ;;
  *) printf '%s\\n' "$MR_AGENT_GIT_TOKEN" ;;
esac
"""


def _user(d: dict) -> User:
    return User(d["id"], d.get("username", ""), bool(d.get("bot", False)))


class RestGitLab:
    def __init__(self, base_url: str, token: str, transport: httpx.BaseTransport | None = None):
        self._base = base_url.rstrip("/")
        self._token = token
        self._http = httpx.Client(
            base_url=f"{self._base}/api/v4", headers={"PRIVATE-TOKEN": token},
            transport=transport, timeout=30.0,
        )
        self._askpass_dir: str | None = None

    def __repr__(self) -> str:
        return f"RestGitLab(base_url={self._base!r})"

    # --- HTTP plumbing ---
    def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None,
                 ok_404: bool = False) -> httpx.Response:
        r = self._http.request(method, path, params=params, json=json)
        if r.status_code == 401:
            raise AuthError(_AUTH_MSG)
        if r.status_code == 404 and ok_404:
            return r
        if r.is_error:
            raise RuntimeError(f"GitLab {method} {path} failed: HTTP {r.status_code}")
        return r

    def _paginate(self, path: str, params: dict | None = None) -> list[dict]:
        out: list[dict] = []
        page = "1"
        while page:
            r = self._request("GET", path, params={**(params or {}), "per_page": 100, "page": page})
            out.extend(r.json())
            page = r.headers.get("x-next-page", "")
        return out

    # --- GitLabClient ---
    def current_user(self) -> User:
        return _user(self._request("GET", "/user").json())

    def find_user(self, username: str) -> User | None:
        users = self._request("GET", "/users", params={"username": username}).json()
        return _user(users[0]) if users else None

    @staticmethod
    def _mr(d: dict) -> MergeRequest:
        return MergeRequest(d["project_id"], d["iid"], d["title"], d["source_branch"], d["target_branch"],
                            d["state"], d["author"]["id"], d.get("sha") or "", d["web_url"],
                            d.get("source_project_id", d["project_id"]),
                            d.get("detailed_merge_status") or ("conflict" if d.get("has_conflicts") else ""))

    def list_open_mrs(self, author_id: int | None, project_ids: list[int]) -> list[MergeRequest]:
        params: dict = {"state": "opened"}
        if author_id is not None:
            params["author_id"] = author_id
        return [self._mr(d) for p in project_ids
                for d in self._paginate(f"/projects/{p}/merge_requests", params)]

    def rebase(self, project_id: int, iid: int) -> None:
        self._request("PUT", f"/projects/{project_id}/merge_requests/{iid}/rebase")

    def get_mr(self, project_id: int, iid: int) -> MergeRequest:
        return self._mr(self._request("GET", f"/projects/{project_id}/merge_requests/{iid}").json())

    def list_discussions(self, project_id: int, iid: int) -> list[Discussion]:
        out = []
        for d in self._paginate(f"/projects/{project_id}/merge_requests/{iid}/discussions"):
            raw = d["notes"]
            notes = [Note(n["id"], _user(n["author"]), n["body"], n["created_at"], bool(n.get("system", False)))
                     for n in raw]
            resolvable_notes = [n for n in raw if n.get("resolvable")]
            pos = raw[0].get("position") or {}
            out.append(Discussion(
                id=d["id"], resolvable=bool(resolvable_notes),
                resolved=bool(resolvable_notes) and all(n.get("resolved") for n in resolvable_notes),
                notes=notes, path=pos.get("new_path"), line=pos.get("new_line"),
            ))
        return out

    def access_level(self, project_id: int, user_id: int) -> int:
        r = self._request("GET", f"/projects/{project_id}/members/all/{user_id}", ok_404=True)
        return 0 if r.status_code == 404 else int(r.json().get("access_level", 0))

    def branch_info(self, project_id: int, name: str) -> tuple[bool, bool]:
        r = self._request("GET", f"/projects/{project_id}/repository/branches/{quote(name, safe='')}")
        d = r.json()
        return bool(d.get("protected")), bool(d.get("default"))

    def pipeline_status(self, project_id: int, sha: str) -> str | None:
        r = self._request("GET", f"/projects/{project_id}/pipelines", params={"sha": sha, "per_page": 1})
        items = r.json()
        return items[0]["status"] if items else None

    def reply(self, project_id: int, iid: int, discussion_id: str, body: str) -> int:
        r = self._request("POST", f"/projects/{project_id}/merge_requests/{iid}/discussions/{discussion_id}/notes",
                          json={"body": body})
        return int(r.json()["id"])

    def resolve(self, project_id: int, iid: int, discussion_id: str) -> None:
        self._request("PUT", f"/projects/{project_id}/merge_requests/{iid}/discussions/{discussion_id}",
                      params={"resolved": "true"})

    def push_url(self, project_id: int) -> str:
        return self._request("GET", f"/projects/{project_id}").json()["http_url_to_repo"]

    def git_env(self) -> dict[str, str]:
        """Env for `git push` only. The askpass script reads the token from the env var, so it is never on disk."""
        if self._askpass_dir is None:
            d = tempfile.mkdtemp(prefix="mr-agent-")  # mkdtemp creates the dir with mode 0700
            atexit.register(shutil.rmtree, d, True)
            script = os.path.join(d, "askpass.sh")
            with open(script, "w") as f:
                f.write(_ASKPASS)
            os.chmod(script, 0o700)
            self._askpass_dir = d
        # Neutralise credential helpers (e.g. osxkeychain) so git neither answers from nor stores into them.
        n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
        return {
            **os.environ,
            "GIT_ASKPASS": os.path.join(self._askpass_dir, "askpass.sh"),
            "GIT_TERMINAL_PROMPT": "0",
            "MR_AGENT_GIT_TOKEN": self._token,
            "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "credential.helper",
            f"GIT_CONFIG_VALUE_{n}": "",
        }
