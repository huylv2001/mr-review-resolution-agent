"""Where UI evidence lives. Every path component is validated: nothing from a commit or an item may escape."""
from __future__ import annotations

import re
from pathlib import Path

from mr_agent.config import PLATFORMS

_SHA = re.compile(r"^[0-9a-f]{40}$")


def evidence_dir(home: Path, item_id: int, tip_sha: str, platform: str) -> Path:
    """`<home>/evidence/<item_id>/<tip_sha>/<platform>`, created `0700`. Raises ValueError for a bad item id, sha or platform."""
    if not isinstance(item_id, int) or item_id <= 0:
        raise ValueError(f"bad item id {item_id!r}")
    if not isinstance(tip_sha, str) or not _SHA.fullmatch(tip_sha):
        raise ValueError(f"bad sha {tip_sha!r}")
    if platform not in PLATFORMS:
        raise ValueError(f"bad platform {platform!r}")
    root = Path(home) / "evidence"
    d = root / str(item_id) / tip_sha / platform
    for parent in (root, root / str(item_id), root / str(item_id) / tip_sha, d):
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
    return d
