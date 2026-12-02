"""Pure-function guardrail checks on diffs and replies (spec §5.13 items 1, 5, 6) and UI detection."""
import posixpath
import re

from mr_agent.models import Plan

SIGNATURE = "\n\n— 🤖 drafted by mr-agent"
MAX_REPLY_CHARS = 1500
SKIP_MARKERS = {
    "@skip": r"(?<![\w.])@skip\b",
    "@Ignore": r"(?<![\w.])@Ignore\b",
    "xit(": r"(?<![\w.])xit\(",
    "it.skip": r"(?<![\w.])it\.skip\b",
    "@pytest.mark.skip": r"(?<![\w.])@pytest\.mark\.skip",
    "XCTSkip": r"(?<!\w)XCTSkip",
    "@Disabled": r"(?<![\w.])@Disabled\b",
}

_MENTION = re.compile(r"(?<!\w)@[\w.-]+")
_PROMISE = re.compile(r"\b(?:tomorrow|next week|deadline)\b", re.IGNORECASE)
_ASSERT = re.compile(r"assert|expect\(|XCTAssert|\bshould", re.IGNORECASE)
_TEST_PATH = re.compile(r"test|spec", re.IGNORECASE)  # also covers "Tests"


def _glob_to_regex(glob: str) -> re.Pattern:
    out, i = [], 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "{" and "}" in glob[i:]:
            end = glob.index("}", i)
            out.append("(?:" + "|".join(re.escape(p) for p in glob[i + 1:end].split(",")) + ")")
            i = end + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches_any(path: str, globs: list[str]) -> bool:
    return any(_glob_to_regex(g).match(path) for g in globs)


def is_ui_change(files: list[str], plan: Plan, globs: list[str]) -> bool:
    return plan.ui_signal or any(matches_any(f, globs) for f in files)


def _norm(path: str) -> str:
    return posixpath.normpath(path.removeprefix("./"))


def scope_violations(changed: list[str], plan_files: list[str]) -> list[str]:
    """plan_files are literal repo-relative paths; globs are deliberately not honored."""
    allowed = {_norm(f) for f in plan_files}
    return [f"{f}: changed file is not in the plan" for f in changed if _norm(f) not in allowed]


def new_test_files(diff: str) -> list[str]:
    """Test files the diff creates (a regression test added for the comment); a changed test is not one."""
    return [f["path"] for f in _parse_diff(diff) if f["new"] and not f["deleted"] and _TEST_PATH.search(f["path"])]


def _parse_diff(diff: str) -> list[dict]:
    """Split a git unified diff into per-file dicts: path, deleted, added, removed."""
    files: list[dict] = []
    cur = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", line)
            cur = {"path": m.group(2) if m else line[11:], "old_path": None, "deleted": False,
                   "new": False, "added": [], "removed": [], "in_hunk": False}
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith("deleted file mode"):
            cur["deleted"] = True
        elif line.startswith("new file mode"):
            cur["new"] = True
        elif line.startswith("rename from "):
            cur["old_path"] = line[len("rename from "):]
        elif line.startswith("rename to "):
            cur["path"] = line[len("rename to "):]
        elif line.startswith("@@"):
            cur["in_hunk"] = True
        elif not cur["in_hunk"]:
            if line.startswith("+++ /dev/null"):
                cur["deleted"] = True
        elif line.startswith("+"):
            cur["added"].append(line[1:])
        elif line.startswith("-"):
            cur["removed"].append(line[1:])
    return files


def test_weakening(diff: str) -> list[str]:
    violations = []
    for f in _parse_diff(diff):
        path = f["path"]
        old = f["old_path"]
        is_test = bool(_TEST_PATH.search(path)) or bool(old and _TEST_PATH.search(old))
        if f["deleted"] and is_test:
            violations.append(f"{path}: test file deleted")
            continue
        if old and _TEST_PATH.search(old) and not _TEST_PATH.search(path):
            violations.append(f"{old}: test file removed (renamed to non-test path {path})")
        for marker, pattern in SKIP_MARKERS.items():
            if any(re.search(pattern, line) for line in f["added"]):
                violations.append(f"{path}: added skip marker {marker!r}")
        if is_test:
            removed = sum(bool(_ASSERT.search(l)) for l in f["removed"])
            added = sum(bool(_ASSERT.search(l)) for l in f["added"])
            if removed > added:
                violations.append(f"{path}: assertions removed ({removed}) without replacement ({added} added)")
    return violations


def reply_violations(text: str) -> list[str]:
    violations = []
    if _MENTION.search(text):
        violations.append("reply contains an @mention")
    if len(text) > MAX_REPLY_CHARS:
        violations.append(f"reply is {len(text)} characters (max {MAX_REPLY_CHARS})")
    if m := _PROMISE.search(text):
        violations.append(f"reply makes a deadline promise ({m.group(0)!r})")
    return violations


def finalize_reply(text: str) -> str:
    return text if text.endswith(SIGNATURE) else text + SIGNATURE
