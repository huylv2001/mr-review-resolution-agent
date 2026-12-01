import base64
import urllib.parse

import pytest

from mr_agent.guards.secret_scan import added_lines, delivery_secrets, secret_forms, secret_scan

TOKEN = "??>>~~ tok/en+Secret=value"  # base64 has + and /, so base64url and url-encoding differ


def _forms(s: str) -> dict[str, str]:
    b = s.encode()
    return {
        "literal": s,
        "base64": base64.b64encode(b).decode(),
        "base64 unpadded": base64.b64encode(b).decode().rstrip("="),
        "base64url": base64.urlsafe_b64encode(b).decode(),
        "base64url unpadded": base64.urlsafe_b64encode(b).decode().rstrip("="),
        "hex": b.hex(),
        "hex upper": b.hex().upper(),
        "reversed": s[::-1],
        "url-encoded": urllib.parse.quote(s, safe=""),
    }


@pytest.mark.parametrize("form", list(_forms(TOKEN)))
def test_secret_forms_detected_without_echo(form):
    text = f"config = '{_forms(TOKEN)[form]}'"
    out = secret_scan([text], [TOKEN])
    assert out and form in out[0]
    assert all(TOKEN not in v and _forms(TOKEN)[form] not in v for v in out)


def test_short_and_empty_secrets_ignored():
    assert secret_scan(["abc 1234567 ab"], ["", "abc", "1234567"]) == []


@pytest.mark.parametrize("text", [
    "glpat-" + "a" * 20,
    "ghp_" + "A1" * 18,
    "github_pat_" + "x" * 22,
    "sk-ant-api03-" + "y" * 20,
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----",
])
def test_known_patterns(text):
    out = secret_scan([f"x = {text}"], [])
    assert out and text not in out[0]


def test_high_entropy_run_flagged():
    blob = "aZ3kQ9xLmP2vB7nT5wRc8YdF1gHj6sUe"  # 32 distinct-ish chars
    out = secret_scan([f"data = {blob}"], [])
    assert any("possible encoded secret" in v for v in out)


def test_ordinary_text_not_flagged():
    text = "def test_something_reasonably_long_identifier_name():\n    return 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'\n"
    assert secret_scan([text], []) == []


def test_high_entropy_window_inside_longer_low_entropy_run():
    blob = "aZ3kQ9xLmP2vB7nT5wRc8YdF1gHj6sUe"
    assert secret_scan(["a" * 200 + blob + "a" * 200], [])


def test_added_lines_only():
    diff = (
        "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n"
        " ctx glpat-" + "c" * 20 + "\n-old glpat-" + "d" * 20 + "\n+new line\n"
    )
    assert added_lines(diff) == "new line"
    assert secret_scan([added_lines(diff)], []) == []
    assert secret_scan([added_lines(diff + "+tok glpat-" + "e" * 20 + "\n")], [])


def test_added_line_starting_with_plusplus_content_is_kept():
    diff = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -0,0 +1,2 @@\n+++x\n++y\n"
    assert added_lines(diff) == "++x\n+y"  # file header dropped, content starting with '++' kept


def test_delivery_secrets_collects_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-key-value-1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token-value")
    monkeypatch.setenv("UNRELATED", "nope")
    s = delivery_secrets("gl-token")
    assert "gl-token" in s and "sk-ant-key-value-1" in s and "oauth-token-value" in s and "nope" not in s


def test_delivery_secrets_ignores_non_credential_anthropic_vars(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "auth-token-value")
    s = delivery_secrets("gl-token")
    assert "claude-sonnet-5-5" not in s and "https://api.anthropic.com" not in s and "auth-token-value" in s


def test_secret_forms_public():
    assert TOKEN in secret_forms(TOKEN).values() and len(secret_forms(TOKEN)) >= 9
