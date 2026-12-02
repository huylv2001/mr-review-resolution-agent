import subprocess
from pathlib import Path

import pytest

from mr_agent import validation as v
from mr_agent.config import ProjectConfig
from mr_agent.guards.diff_checks import new_test_files

NEW_TEST = "diff --git a/tests/test_x.py b/tests/test_x.py\nnew file mode 100644\n--- /dev/null\n+++ b/tests/test_x.py\n@@ -0,0 +1 @@\n+assert 1\n"
CHANGED_TEST = "diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1 +1 @@\n-a\n+b\n"
NEW_SRC = "diff --git a/src/x.py b/src/x.py\nnew file mode 100644\n--- /dev/null\n+++ b/src/x.py\n@@ -0,0 +1 @@\n+x\n"


def project(test_cmd=None):
    return ProjectConfig(project_id=1, local_path="/x", test_cmd=test_cmd) if "project_id" in ProjectConfig.__dataclass_fields__ \
        else ProjectConfig(local_path="/x", test_cmd=test_cmd)


def test_only_newly_created_test_files_count():
    assert new_test_files(NEW_TEST + NEW_SRC + CHANGED_TEST) == ["tests/test_x.py"]


@pytest.mark.parametrize("declared,status", [
    (None, "undeclared"), ({"status": "bogus"}, "undeclared"), ({"status": "not_needed", "note": "typo"}, "not_needed"),
    ({"status": "not_possible", "note": "no target"}, "not_possible")])
def test_a_declaration_that_is_not_an_added_test_adds_no_violation(declared, status):
    out, viol = v.regression_report(Path("/nope"), "0" * 40, project(), declared, NEW_SRC, 5)
    assert out["status"] == status and out["proof"] is None and viol == []


def test_added_but_no_test_file_in_the_diff_is_a_violation():
    out, viol = v.regression_report(Path("/nope"), "0" * 40, project(), {"status": "added", "note": ""}, NEW_SRC, 5)
    assert out["proof"] == "missing" and "no test file" in viol[0]


def test_added_without_a_test_command_is_unverified_never_proven():
    out, viol = v.regression_report(Path("/nope"), "0" * 40, project(), {"status": "added", "note": ""}, NEW_TEST, 5)
    assert out["proof"] == "unverified" and out["files"] == ["tests/test_x.py"] and viol == []


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "wt"
    r.mkdir()
    git(r, "init", "-q", "-b", "main"); git(r, "config", "user.email", "t@t"); git(r, "config", "user.name", "t")
    (r / "f.txt").write_text("old\n")
    git(r, "add", "-A"); git(r, "commit", "-qm", "base")
    return r, git(r, "rev-parse", "HEAD")


@pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").exists(), reason="sandbox-exec is macOS only")
def test_the_new_test_is_run_against_the_original_code(repo):
    wt, base = repo
    (wt / "f.txt").write_text("fixed\n")                       # the fix
    diff = "diff --git a/check_test.sh b/check_test.sh\nnew file mode 100644\n--- /dev/null\n+++ b/check_test.sh\n@@ -0,0 +1 @@\n+x\n"
    (wt / "check_test.sh").write_text('grep -q fixed f.txt\n')
    out, viol = v.regression_report(wt, base, project("sh check_test.sh"), {"status": "added", "note": ""}, diff, 60)
    assert out["proof"] == "verified" and viol == []           # fails on the original code
    (wt / "check_test.sh").write_text("true\n")                # a test that passes without the fix
    out, viol = v.regression_report(wt, base, project("sh check_test.sh"), {"status": "added", "note": ""}, diff, 60)
    assert out["proof"] == "not_reproducing" and "does not reproduce" in viol[0]
