import pytest

from mr_agent.guards.diff_checks import (
    finalize_reply, is_ui_change, matches_any, reply_violations,
    scope_violations, test_weakening as weakening,
)
from mr_agent.models import Plan

SIGNATURE = "\n\n— 🤖 drafted by mr-agent"


def make_plan(ui_signal=False, files=()):
    return Plan(kind="code_change", category="style", ui_signal=ui_signal, summary="s",
                steps=[], files=list(files), draft_reply="r")


def diff_for(path, added=(), removed=()):
    body = "".join(f"-{l}\n" for l in removed) + "".join(f"+{l}\n" for l in added)
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,3 +1,3 @@\n context\n{body}")


def test_scope_flags_unplanned_file():
    out = scope_violations(["a.py", "b.py", "src/x/c.py"], ["./a.py", "src/x/c.py"])
    assert out == ["b.py: changed file is not in the plan"]


@pytest.mark.parametrize("marker", [
    "@skip", "@Ignore", "xit(", "it.skip", "@pytest.mark.skip", "XCTSkip", "@Disabled"])
def test_detects_added_skip_markers(marker):
    out = weakening(diff_for("tests/test_a.py", added=[f"  {marker}('x')"]))
    assert len(out) == 1 and "tests/test_a.py" in out[0]


def test_detects_removed_assert_without_replacement():
    out = weakening(diff_for("tests/test_a.py", removed=["    assert x == 1"]))
    assert len(out) == 1 and "tests/test_a.py" in out[0]


def test_replaced_assert_is_fine():
    d = diff_for("tests/test_a.py", removed=["    assert x == 1"], added=["    assert x == 2"])
    assert weakening(d) == []


def test_detects_deleted_test_file():
    d = ("diff --git a/tests/test_a.py b/tests/test_a.py\ndeleted file mode 100644\n"
         "--- a/tests/test_a.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-assert 1\n-assert 2\n")
    out = weakening(d)
    assert any("tests/test_a.py" in v and "deleted" in v for v in out)


def test_rename_and_non_test_files_ignored():
    d = ("diff --git a/src/a.py b/src/b.py\nsimilarity index 90%\nrename from src/a.py\n"
         "rename to src/b.py\n--- a/src/a.py\n+++ b/src/b.py\n@@ -1 +1 @@\n-assert x\n+y\n")
    assert weakening(d) == []


def test_reply_mention_blocked():
    assert reply_violations("thanks @bob, fixed")
    assert reply_violations("mail me at a@b.com") == []


def test_reply_promise_blocked():
    assert reply_violations("will do it Tomorrow")
    assert reply_violations("before the DEADLINE")
    assert reply_violations("next week")
    assert reply_violations("Fixed the null check.") == []


def test_reply_too_long_blocked():
    assert reply_violations("x" * 1501)
    assert reply_violations("x" * 1500) == []


def test_finalize_reply_idempotent():
    once = finalize_reply("Done.")
    assert once == "Done." + SIGNATURE
    assert finalize_reply(once) == once


def test_ui_glob_compose_screen():
    globs = ["**/*Screen*.kt", "**/ui/**", "**/res/layout/**/*.xml", "**/*.{css,scss}"]
    assert is_ui_change(["app/src/ui/HomeScreen.kt"], make_plan(), globs)
    assert not is_ui_change(["app/src/data/Repo.kt"], make_plan(), globs)
    assert is_ui_change(["app/src/data/Repo.kt"], make_plan(ui_signal=True), globs)


def test_matches_any_semantics():
    assert matches_any("ui/x.kt", ["**/ui/**"])
    assert matches_any("a/ui/b/x.kt", ["**/ui/**"])
    assert matches_any("x.swift", ["*.{kt,swift}"])
    assert not matches_any("a/x.kt", ["*.kt"])
    assert matches_any("app/res/layout/a/b.xml", ["**/res/layout/**/*.xml"])
    assert matches_any("app/res/layout/b.xml", ["**/res/layout/**/*.xml"])
    assert matches_any(".gitlab-ci.yml", ["**/.gitlab-ci.yml"])


def test_scope_glob_in_plan_does_not_whitelist():
    assert scope_violations(["a.py"], ["**"]) == ["a.py: changed file is not in the plan"]


def test_exit_calls_are_not_skip_markers():
    for line in ["sys.exit(1)", "process.exit(1)", "System.exit(0)", "exit(2)", "edit.skip()"]:
        assert weakening(diff_for("src/cli.py", added=[line])) == []
    assert weakening(diff_for("web/app.spec.js", added=["xit('x', () => {})"]))


def _rename(old, new, removed, added):
    return (f"diff --git a/{old} b/{new}\nsimilarity index 80%\nrename from {old}\n"
            f"rename to {new}\n--- a/{old}\n+++ b/{new}\n@@ -1 +1 @@\n"
            + "".join(f"-{l}\n" for l in removed) + "".join(f"+{l}\n" for l in added))


def test_rename_test_to_non_test_flagged():
    out = weakening(_rename("tests/test_a.py", "src/a.py", ["assert x"], ["assert x"]))
    assert any("tests/test_a.py" in v for v in out)


def test_rename_assert_removal_checked_via_old_path():
    out = weakening(_rename("tests/test_a.py", "src/a.py", ["assert x"], []))
    assert any("assertions removed" in v for v in out)
    out = weakening(_rename("src/a.py", "tests/test_a.py", ["assert x"], []))
    assert any("assertions removed" in v for v in out)
