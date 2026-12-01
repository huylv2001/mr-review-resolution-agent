"""Cross-process lock: one agent pass or one mutating CLI command at a time (flock on <home>/run.lock)."""
from __future__ import annotations

import fcntl
import time
from contextlib import contextmanager
from pathlib import Path


class LockTimeout(Exception):
    pass


@contextmanager
def run_lock(home: Path, timeout_s: float = 30):
    """Hold an exclusive flock on <home>/run.lock; raise LockTimeout if it stays taken for timeout_s."""
    with open(Path(home) / "run.lock", "a") as f:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"{f.name} is held by another process") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
