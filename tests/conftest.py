import subprocess
from pathlib import Path

import pytest

from mr_agent.gitlab.fake import FakeGitLab

FIXTURE = Path(__file__).parent / "fixtures" / "sample_mr.json"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MR_AGENT_HOME", str(tmp_path))
    return tmp_path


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


@pytest.fixture
def repos(tmp_path):
    """(bare remote, clone) with `main` and `feature/x` pushed."""
    return make_repo(tmp_path)


@pytest.fixture
def fake_gl(repos):
    return FakeGitLab.from_fixture(FIXTURE, repos[0])
