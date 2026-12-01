import subprocess
from pathlib import Path


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(tmp: Path) -> tuple[Path, Path]:
    """Create a bare remote and a clone with `main` and `feature/x` pushed. Returns (remote, clone)."""
    remote, clone = tmp / "remote.git", tmp / "clone"
    _git(tmp, "init", "--bare", "-b", "main", str(remote))
    _git(tmp, "clone", str(remote), str(clone))
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "user.email", "test@example.com")
    _git(clone, "checkout", "-b", "main")
    (clone / "tests").mkdir()
    (clone / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (clone / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "init")
    _git(clone, "push", "origin", "main")
    _git(clone, "checkout", "-b", "feature/x")
    _git(clone, "push", "origin", "feature/x")
    return remote, clone
