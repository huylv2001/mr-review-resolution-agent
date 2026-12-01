"""Whose MRs the agent works on (I7): the token's user, or `owner_username` when a bot token is used."""

from __future__ import annotations

from .config import Config
from .gitlab.base import GitLabClient
from .models import User


class OwnerNotFound(Exception):
    pass


def owner_id(gl: GitLabClient, cfg: Config, me: User | None = None) -> int:
    """User id whose MRs are monitored. With `owner_username` set, that user (the token may belong to a bot)."""
    if cfg.owner_username:
        user = gl.find_user(cfg.owner_username)
        if user is None:
            raise OwnerNotFound(f"owner_username {cfg.owner_username!r} was not found on GitLab")
        return user.id
    return (me or gl.current_user()).id
