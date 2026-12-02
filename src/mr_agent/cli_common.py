"""Helpers shared by the CLI command modules."""
from __future__ import annotations

import functools
import re
from typing import NoReturn

import typer

from mr_agent import config, credentials
from mr_agent.guards.secret_scan import delivery_secrets
from mr_agent.lock import LockTimeout, run_lock
from mr_agent.models import WorkItem
from mr_agent.store import Store

LOCK_TIMEOUT_S = 120  # a pass can run the agent for minutes: a command waits for it instead of failing at once
_TERMINAL_UNSAFE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
                              r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def terminal_safe(text: str) -> str:
    """Strip ANSI escape sequences and control characters (except newline and tab) from untrusted text."""
    return _TERMINAL_UNSAFE.sub("", text)


def known_secrets() -> list[str]:
    """The GitLab token (when available) and the model credentials from the environment."""
    cfg = config.load()
    try:
        token = (credentials.get_token(cfg.gitlab_url) if cfg else None) or ""
    except Exception:  # no usable keychain: redact with the environment credentials only
        token = ""
    return delivery_secrets(token)


def fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


def locked(fn):
    """Run a mutating command while holding the run lock, so it never races a pass of `mr-agent run`."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            with run_lock(config.home(), LOCK_TIMEOUT_S):
                return fn(*args, **kwargs)
        except LockTimeout:
            fail("the agent is mid-pass and still busy after waiting; try again in a moment.")
    return wrapper


def open_store() -> Store:
    return Store(config.home() / "state.db")


def get_item(store: Store, item_id: int) -> WorkItem:
    try:
        return store.get(item_id)
    except KeyError:
        fail(f"No item {item_id}. Run `mr-agent queue` to see the items waiting for you.")


def print_json(doc, sanitise: bool = True) -> None:
    """Print a JSON document with every string terminal-safe and known secrets redacted (the Mac app shows it as is)."""
    import json

    from mr_agent.delivery import redact
    if not sanitise:  # the user's own settings: shown verbatim so a save writes back exactly what they had
        typer.echo(json.dumps(doc, ensure_ascii=False))
        return
    secrets = known_secrets()

    def walk(v):
        if isinstance(v, str):
            return redact(terminal_safe(v), secrets)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v
    typer.echo(json.dumps(walk(doc), ensure_ascii=False))
