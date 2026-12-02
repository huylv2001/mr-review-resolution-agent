import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "install-cli.sh"


@pytest.fixture
def repo(tmp_path):
    """A fake checkout: scripts/install-cli.sh and a (dummy) .venv/bin/mr-agent."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "install-cli.sh")
    exe = root / ".venv" / "bin" / "mr-agent"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\necho hello from mr-agent\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return root


def run(repo, bin_dir, *args, path_has_bin_dir=True):
    env = {**os.environ, "MR_AGENT_BIN_DIR": str(bin_dir)}
    if path_has_bin_dir:
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return subprocess.run(["bash", str(repo / "scripts" / "install-cli.sh"), *args], env=env,
                          capture_output=True, text=True)


def test_install_creates_a_symlink_to_the_checkouts_venv(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    r = run(repo, bin_dir)
    assert r.returncode == 0, r.stderr
    link = bin_dir / "mr-agent"
    assert link.is_symlink() and link.resolve() == (repo / ".venv" / "bin" / "mr-agent").resolve()
    assert "mr-agent" in r.stdout
    out = subprocess.run([str(link)], capture_output=True, text=True)  # it really runs, with no venv activated
    assert out.stdout.strip() == "hello from mr-agent"


def test_the_bin_dir_is_created_when_missing(repo, tmp_path):
    bin_dir = tmp_path / "does" / "not" / "exist"
    assert run(repo, bin_dir).returncode == 0 and (bin_dir / "mr-agent").is_symlink()


def test_install_is_idempotent(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    assert run(repo, bin_dir).returncode == 0 and run(repo, bin_dir).returncode == 0
    assert (bin_dir / "mr-agent").is_symlink()


def test_an_old_symlink_to_somewhere_else_is_replaced(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mr-agent").symlink_to(tmp_path / "old-checkout" / "mr-agent")
    assert run(repo, bin_dir).returncode == 0
    assert (bin_dir / "mr-agent").resolve() == (repo / ".venv" / "bin" / "mr-agent").resolve()


def test_a_regular_file_is_never_overwritten(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mr-agent").write_text("precious")
    r = run(repo, bin_dir)
    assert r.returncode == 1 and "not a symlink" in r.stderr
    assert (bin_dir / "mr-agent").read_text() == "precious"


def test_a_missing_venv_gives_the_fix(repo, tmp_path):
    shutil.rmtree(repo / ".venv")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    r = run(repo, bin_dir)
    assert r.returncode == 1 and "pip install" in r.stderr and not (bin_dir / "mr-agent").exists()


def test_a_bin_dir_outside_path_is_called_out(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    r = run(repo, bin_dir, path_has_bin_dir=False)
    assert r.returncode == 0 and "PATH" in r.stdout and "export PATH" in r.stdout


def test_uninstall_removes_our_link_only(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    run(repo, bin_dir)
    assert run(repo, bin_dir, "--uninstall").returncode == 0 and not (bin_dir / "mr-agent").exists()


def test_uninstall_leaves_a_link_that_points_elsewhere(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mr-agent").symlink_to(tmp_path / "other" / "mr-agent")
    r = run(repo, bin_dir, "--uninstall")
    assert r.returncode == 0 and (bin_dir / "mr-agent").is_symlink() and "not ours" in r.stdout


def test_uninstall_with_nothing_installed_is_fine(repo, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    assert run(repo, bin_dir, "--uninstall").returncode == 0
