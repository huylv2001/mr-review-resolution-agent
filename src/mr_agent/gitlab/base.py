from __future__ import annotations

from typing import Protocol, runtime_checkable

from mr_agent.models import Discussion, MergeRequest, User


class AuthError(Exception):
    """Raised when GitLab rejects the credentials."""


@runtime_checkable
class GitLabClient(Protocol):
    def current_user(self) -> User: ...

    def find_user(self, username: str) -> User | None: ...

    def list_open_mrs(self, author_id: int | None, project_ids: list[int]) -> list[MergeRequest]: ...

    def rebase(self, project_id: int, iid: int) -> None:
        """Ask GitLab to rebase the MR's source branch onto its target (GitLab does it asynchronously)."""
        ...

    def get_mr(self, project_id: int, iid: int) -> MergeRequest: ...

    def list_discussions(self, project_id: int, iid: int) -> list[Discussion]: ...

    def access_level(self, project_id: int, user_id: int) -> int: ...

    def branch_info(self, project_id: int, name: str) -> tuple[bool, bool]:
        """Return (protected, default) for a branch."""
        ...

    def pipeline_status(self, project_id: int, sha: str) -> str | None:
        """success | failed | running | pending | canceled | None."""
        ...

    def reply(self, project_id: int, iid: int, discussion_id: str, body: str) -> int:
        """Post a reply; return the new note id."""
        ...

    def resolve(self, project_id: int, iid: int, discussion_id: str) -> None: ...

    def push_url(self, project_id: int) -> str: ...

    def git_env(self) -> dict[str, str]:
        """Environment used only for Delivery's `git push` subprocess."""
        ...
