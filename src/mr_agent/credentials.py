"""GitLab token storage in the OS keychain (macOS Keychain via `keyring`)."""

from __future__ import annotations

import keyring

SERVICE = "mr-agent"


def _name(url: str) -> str:
    return url.rstrip("/")


def get_token(url: str) -> str | None:
    return keyring.get_password(SERVICE, _name(url))


def set_token(url: str, token: str) -> None:
    keyring.set_password(SERVICE, _name(url), token)
