"""Pre-push secret scan (spec §5.13 item 2, R10/R14): literal secrets in encoded forms, known token patterns,
and high-entropy runs. Violations never echo the secret itself."""
from __future__ import annotations

import base64
import math
import os
import re
import urllib.parse
from collections import Counter

MIN_SECRET_LEN = 8
ENTROPY_MIN_RUN = 32
ENTROPY_THRESHOLD = 4.0

_PATTERNS = {
    "GitLab token pattern": re.compile(r"glpat-[\w-]{20,}"),
    "GitHub token pattern": re.compile(r"ghp_[A-Za-z0-9]{36}"),
    "GitHub fine-grained token pattern": re.compile(r"github_pat_\w{20,}"),
    "Anthropic key pattern": re.compile(r"sk-ant-[\w-]{20,}"),
    "AWS access key pattern": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}
_ENV_CREDENTIALS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{%d,}" % ENTROPY_MIN_RUN)


def secret_forms(secret: str) -> dict[str, str]:
    raw = secret.encode()
    b64 = base64.b64encode(raw).decode()
    b64u = base64.urlsafe_b64encode(raw).decode()
    return {
        "literal": secret,
        "base64": b64,
        "base64 unpadded": b64.rstrip("="),
        "base64url": b64u,
        "base64url unpadded": b64u.rstrip("="),
        "hex": raw.hex(),
        "hex upper": raw.hex().upper(),
        "reversed": secret[::-1],
        "url-encoded": urllib.parse.quote(secret, safe=""),
        "url-encoded (plus)": urllib.parse.quote_plus(secret),
    }


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _has_high_entropy(text: str) -> bool:
    for run in _RUN.findall(text):
        if _entropy(run) >= ENTROPY_THRESHOLD:
            return True
        # A long low-entropy run may hide a short high-entropy payload: check every minimal window.
        if len(run) > ENTROPY_MIN_RUN and any(
                _entropy(run[i:i + ENTROPY_MIN_RUN]) >= ENTROPY_THRESHOLD
                for i in range(len(run) - ENTROPY_MIN_RUN + 1)):
            return True
    return False


def secret_scan(texts: list[str], secrets: list[str]) -> list[str]:
    """Return violation descriptions for `texts` (one entry per kind of finding per text)."""
    candidates = []  # (label, needle)
    for i, secret in enumerate(s for s in secrets if len(s) >= MIN_SECRET_LEN):
        seen: set[str] = set()
        for name, needle in secret_forms(secret).items():
            if needle not in seen:
                seen.add(needle)
                candidates.append((f"known secret #{i + 1} ({name})", needle))
    out: list[str] = []
    for t, text in enumerate(texts, 1):
        where = f"text #{t}"
        for label, needle in candidates:
            if needle in text:
                out.append(f"{label} found in {where}")
        for name, pat in _PATTERNS.items():
            if pat.search(text):
                out.append(f"{name} found in {where}")
        if _has_high_entropy(text):
            out.append(f"possible encoded secret (high-entropy run) in {where}")
    return out


def added_lines(diff: str) -> str:
    """Content of the added lines of a git diff (file headers excluded), without the leading '+'."""
    out, in_hunk = [], False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            out.append(line[1:])
    return "\n".join(out)


def delivery_secrets(gl_token: str) -> list[str]:
    """The GitLab token plus the agent's model credentials (not ANTHROPIC_BASE_URL/MODEL etc.) from the environment."""
    env = [os.environ.get(k, "") for k in _ENV_CREDENTIALS]
    return [s for s in [gl_token, *env] if s]
