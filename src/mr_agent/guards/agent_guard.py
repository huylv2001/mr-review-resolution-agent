"""Tool guard for Claude subagents that have a shell (spec §5.13 item 2).

Policy (controller ruling R11): Bash is governed by an ALLOWLIST of programs, not a denylist. Parsing
shell command lines to spot every dangerous program (wrappers, interpreters, case tricks, option
clusters) does not converge, so a segment's program must exactly match (case-sensitively) one of
ALLOWED_PROGRAMS, with per-program argument rules in `_check_program`. Everything else is denied,
including every shell, wrapper (env/nohup/time/command/...), interpreter and text tool (grep/sed/awk/
find/xargs); the agent has the Read/Grep/Glob tools for searching. The splitting, fail-closed parsing,
`$`/brace/glob/paren/`.git`/redirect/path rules and the env-prefix allowlist still apply on top.

To extend: add the program name to ALLOWED_PROGRAMS and, if its arguments can run code or reach outside
the worktree, add a branch in `_check_program`. Keep rules strict and simple.

This remains a best-effort policy layer, not a security boundary: the allowed build/test tools run
code from the worktree. The hard controls are the OS-level sandbox (Task 9: network off, filesystem
limits) and the pre-push secret scan (Task 10).

R13 keychain note (residual risk, honest version): the OS sandbox cannot deny Mach lookup of
com.apple.SecurityServer. `agent_env()` removes mr-agent's own interpreter dir from PATH and strips
VIRTUAL_ENV/PYTHON* variables, but that only removes the *convenient* `keyring` import path. On this machine
the venv python is a symlink to the same Homebrew binary `python3` resolves to, so `python3 -m pytest` still
runs a Keychain-trusted binary and a conftest.py could read the token via ctypes. The residual risk is
mitigated by network-off + the pre-push secret scan + human approval; the remaining decision is the user's.

The SDK builds the child env as {**os.environ, **options.env}, so dropping keys from a dict does nothing:
pass `agent_env_overlay()` as options.env (dropped keys blanked) and call `scrub_process_env()` first.
"""
import glob
import logging
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

ALLOWED_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "Glob", "Grep", "Bash", "Task", "Agent", "TodoWrite"}
log = logging.getLogger(__name__)
_READ_TOOLS = {"Read", "Glob", "Grep"}
_PATH_KEYS = ("file_path", "path", "notebook_path")
_WRITE_TOOLS = {"Edit", "Write", "MultiEdit"}
ALLOWED_PROGRAMS = {
    "ls", "cat", "head", "tail", "wc", "diff", "echo", "printf", "pwd", "true", "mkdir", "touch", "cp", "mv",
    "rm", "git", "pytest", "make", "./gradlew", "gradle", "./mvnw", "mvn", "npm", "yarn", "pnpm", "go",
    "cargo", "swift", "xcodebuild", "python", "python3", "cd",
}
ENV_ALLOWED = {"CI", "NODE_ENV", "TZ", "LANG", "LC_ALL", "RUST_BACKTRACE", "FORCE_COLOR", "NO_COLOR", "DEBUG"}
GIT_ALLOWED = {
    "status", "diff", "log", "show", "add", "commit", "rm", "mv", "restore", "stash",
    "ls-files", "rev-parse", "blame",
}
_JS_RUNNERS = {"npm", "yarn", "pnpm"}
_SUBCOMMANDS = {"go": {"test", "build", "vet"}, "cargo": {"test", "build", "check"}, "swift": {"test", "build"}}
# build tools: option prefixes that load scripts/settings/makefiles from elsewhere
# name -> (banned long options, banned short-option letters; a single-dash bundle containing any is denied)
_GRADLE = (("--init-script", "--settings-file", "--project-dir", "--build-file"), "Icpb")
_MVN = (("--settings", "--file", "--global-settings"), "sf")  # mvn -gs is covered by its "s"
_BUILD_BAD = {
    "gradle": _GRADLE, "./gradlew": _GRADLE, "mvn": _MVN, "./mvnw": _MVN,
    "make": (("--eval", "--file", "--makefile", "--directory", "--include-dir"), "CfIE"),
}
_GIT_BAD_LONG = ("--output", "--ext-diff", "--textconv")


def _long_opt_matches(arg: str, banned: str, min_len: int = 4) -> bool:
    """True if `arg` is `banned` or an abbreviation of it (tools accept unambiguous prefixes).

    Build tools take `--f` for `--file`, so they pass min_len=3; git rejects ambiguous prefixes.
    """
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) >= min_len and banned.startswith(name)


def _bad_short_letters(base: str, arg: str, banned: str) -> bool:
    """True if a single-dash option (bundle) sets any banned letter, e.g. `make -sC..`.

    gradle/mvn `-D`/`-P` take the rest of the word as a value (`-DskipTests`), so scanning stops there.
    """
    if not arg.startswith("-") or arg.startswith("--"):
        return False
    letters = arg[1:]
    if base != "make":
        letters = re.split(r"[DP]", letters, maxsplit=1)[0]
    return any(ch in banned for ch in letters)


def _short_bundle(arg: str) -> str | None:
    """Letters of a single-dash option bundle such as `-sC..` (None for `-x`, `--long`, `-`)."""
    return arg[1:] if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2 else None
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DOT_GLOB = re.compile(r"(^|/)\.[^/]*[*?\[]")
_WRITERS = {"cp", "mv", "rm", "mkdir", "touch"}
_OPS = set("();<>|&")


class _Deny(Exception):
    pass


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _resolve(value: str, base: Path) -> Path:
    expanded = os.path.expanduser(value)
    if expanded.startswith("~"):
        raise _Deny(f"unresolvable path {value!r}")
    p = Path(expanded)
    return (p if p.is_absolute() else base / p).resolve()


def _require_inside(value: str, bases: list[Path], root: Path) -> None:
    if value == "/dev/null":
        return
    for base in bases:
        resolved = _resolve(value, base)
        if not _inside(resolved, root):
            raise _Deny(f"path outside worktree: {value!r}")
        if any(part.lower() == ".git" for part in resolved.relative_to(root).parts):
            raise _Deny(f".git access denied: {value!r}")


def _path_like(v: str) -> bool:
    return v.startswith(("/", "~")) or ".." in v.split("/")


def _normalize(command: str) -> str:
    """Turn unquoted newlines into `;` and drop backslash-newline continuations."""
    out: list[str] = []
    quote = None
    i = 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            out.append(c)
            quote = None if c == "'" else quote
        elif quote == '"':
            if c == "\\" and i + 1 < len(command):
                out.append(c + command[i + 1])
                i += 1
            else:
                out.append(c)
                quote = None if c == '"' else quote
        elif c == "\\" and i + 1 < len(command):
            if command[i + 1] != "\n":
                out.append(c + command[i + 1])
            i += 1
        elif c in "'\"":
            quote = c
            out.append(c)
        else:
            out.append(" ; " if c == "\n" else c)
        i += 1
    return "".join(out)


def _scan_words(command: str) -> None:
    """Deny expansions that shlex cannot show us: `$` outside single quotes, brace lists, risky globs."""
    quote = None
    word: list[str] = []  # unquoted characters of the current word

    def end_word() -> None:
        u = "".join(word)
        word.clear()
        if "{" in u and ("," in u or ".." in u):
            raise _Deny("brace expansion is not allowed")
        if re.search(r"[*?\[]", u) and (".." in u or u.startswith(("/", "~")) or _DOT_GLOB.search(u)):
            raise _Deny("risky glob is not allowed")

    i = 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif quote == '"':
            if c == "\\":
                i += 1
            elif c == "$":
                raise _Deny("variable expansion is not allowed")
            elif c == '"':
                quote = None
        elif c == "\\":
            i += 1
        elif c == "$":
            raise _Deny("variable expansion is not allowed")
        elif c in "'\"":
            quote = c
        elif c in "()":
            raise _Deny("parentheses are not allowed")
        elif c.isspace() or c in _OPS:
            end_word()
        else:
            word.append(c)
        i += 1
    end_word()


def _is_op(tok: str) -> bool:
    return bool(tok) and all(ch in _OPS for ch in tok)


def _parse(command: str) -> tuple[list[list[str]], list[tuple[str, str]]]:
    if "`" in command or "$(" in command or "<(" in command or ">(" in command:
        raise _Deny("command substitution is not allowed")
    normalized = _normalize(command)
    _scan_words(normalized)
    try:
        lex = shlex.shlex(normalized, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError as e:
        raise _Deny(f"unparseable command: {e}") from e
    segments: list[list[str]] = [[]]
    redirects: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if _is_op(t):
            if "<" in t or ">" in t:
                if i + 1 >= len(tokens) or _is_op(tokens[i + 1]):
                    raise _Deny("malformed redirection")
                redirects.append((t, tokens[i + 1]))
                i += 2
                continue
            if t == "(" and i + 1 < len(tokens) and tokens[i + 1] == ")":
                raise _Deny("function definitions are not allowed")
            segments.append([])
        else:
            segments[-1].append(t)
        i += 1
    return segments, redirects


def _check_redirects(redirects: list[tuple[str, str]], bases: list[Path], root: Path) -> None:
    for op, target in redirects:
        if op in ("<<", "<<<") or (op.endswith("&") and (target.isdigit() or target == "-")):
            continue
        if "$" in target:
            raise _Deny(f"unresolvable redirection target {target!r}")
        _require_inside(target, bases, root)


def _check_assign(word: str) -> None:
    name = word.split("=", 1)[0]
    if name not in ENV_ALLOWED:
        raise _Deny(f"environment assignment {name} is not allowed")


def _strip_assignments(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and _ASSIGN.match(words[i]):
        _check_assign(words[i])
        i += 1
    return words[i:]


def _check_git(args: list[str]) -> None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] not in ("--no-pager", "-P"):
            raise _Deny(f"git option {args[i]} is not allowed")
        i += 1
    if i == len(args):
        return
    sub = args[i]
    if sub not in GIT_ALLOWED:
        raise _Deny(f"git {sub} is not allowed")
    rest = args[i + 1:]
    if any(_long_opt_matches(a, b) for a in rest for b in _GIT_BAD_LONG):
        raise _Deny("git --output/--ext-diff/--textconv are not allowed")

    def flags(*short: str) -> bool:
        return any(
            (a.startswith("-") and not a.startswith("--") and any(ch in short for ch in a[1:]))
            for a in rest
        )

    if sub == "commit":
        if not (flags("m", "F") or any(a.startswith(("--message", "--file")) for a in rest)):
            raise _Deny("git commit needs -m or -F")
        if flags("e") or any(a in ("--amend", "--edit") for a in rest):
            raise _Deny("git commit editor/amend is not allowed")
    if sub == "add" and (flags("e", "p", "i") or any(
            a in ("--edit", "--patch", "--interactive") for a in rest)):
        raise _Deny("interactive git add is not allowed")


def _check_program(base: str, args: list[str], bases: list[Path], root: Path) -> list[Path] | None:
    """Per-program argument rules. Returns new cwd bases for `cd`, else None."""
    if base in ("python", "python3"):
        if args[:1] != ["-m"] or args[1:2] not in (["pytest"], ["unittest"]):
            raise _Deny(f"{base} is only allowed as -m pytest / -m unittest")
    elif base in _JS_RUNNERS:
        if not args or args[0] not in ("test", "run"):
            raise _Deny(f"{base} subcommand is not allowed")
        if args[0] == "run" and not (len(args) > 1 and re.fullmatch(r"[\w:.-]+", args[1])):
            raise _Deny(f"{base} run needs a plain script name")
    elif base in _SUBCOMMANDS:
        if not args or args[0] not in _SUBCOMMANDS[base]:
            raise _Deny(f"{base} subcommand is not allowed")
    elif base == "xcodebuild" and "-exportArchive" in args:
        raise _Deny("xcodebuild -exportArchive is not allowed")
    elif base in _BUILD_BAD:
        longs, shorts = _BUILD_BAD[base]
        if any(_bad_short_letters(base, a, shorts) or any(_long_opt_matches(a, b, 3) for b in longs) for a in args):
            raise _Deny(f"{base} option loading external files is not allowed")
    elif base == "git":
        _check_git(args)
    elif base == "cd":
        targets = [a for a in args if a not in ("-P", "-L")]
        if len(targets) != 1 or targets[0] == "-":
            raise _Deny("cd needs exactly one explicit target")
        _require_inside(targets[0], bases, root)
        return bases + [_resolve(targets[0], bases[-1])]
    return None


def _check_segment(words: list[str], bases: list[Path], root: Path) -> list[Path]:
    """Check one simple command. Returns the (possibly updated) cwd bases."""
    words = _strip_assignments(words)
    if not words:
        return bases
    program, args = words[0], words[1:]
    if program not in ALLOWED_PROGRAMS:
        raise _Deny(f"program {program!r} is not on the allowlist")
    base = program
    new_bases = _check_program(base, args, bases, root)
    if new_bases is not None:
        return new_bases
    if base in ("echo", "printf"):
        return bases
    git_commit = base == "git" and next((a for a in args if not a.startswith("-")), None) == "commit"
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if git_commit and (a in ("-m", "--message") or re.fullmatch(r"-[A-Za-z]*m", a)):
            skip_next = True
            continue
        if git_commit and a.startswith(("-m", "--message=")):
            continue
        bundle = _short_bundle(a)
        if bundle is not None and any(s in bundle for s in ("/", "..", "~", "'", '"')):
            raise _Deny(f"option bundle with an attached path or quote is not allowed: {a!r}")
        values = [a]
        if "=" in a:
            values.append(a.split("=", 1)[1])
        if re.fullmatch(r"-[A-Za-z].+", a):
            values.append(a[2:])  # attached short-option value, e.g. -o/tmp/x
        if a.startswith("-") and "=" not in a and len(a) <= 2:
            continue
        for value in values:
            if ".git" in (part.lower() for part in value.split("/")):
                raise _Deny(f".git access denied: {value!r}")
            if _path_like(value) or base in _WRITERS:
                _require_inside(value, bases, root)
            elif value and any((b / value).exists() or (b / value).is_symlink() for b in bases):
                _require_inside(value, bases, root)
        if re.search(r"[*?\[]", a):
            for b in bases:
                for m in glob.glob(str(b / a)):
                    _require_inside(m, bases, root)
    return bases


def _check_bash(command: str, root: Path) -> None:
    segments, redirects = _parse(command)
    bases = [root]
    _check_redirects(redirects, bases, root)
    for words in segments:
        bases = _check_segment(words, bases, root)
        # Redirect targets are checked against every cwd the command could have had.
        _check_redirects(redirects, bases, root)


def _paths_of(tool_input: Mapping[str, Any]) -> dict[str, str]:
    found = {}
    for key in _PATH_KEYS:
        if key in tool_input:
            v = tool_input[key]
            if not isinstance(v, str) or not v:
                raise _Deny(f"invalid {key}")
            found[key] = v
    return found


def _check(tool_name: str, tool_input: Mapping[str, Any], root: Path) -> None:
    if tool_name not in ALLOWED_TOOLS:
        raise _Deny(f"tool {tool_name} is not allowed")
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            raise _Deny("Bash without a command")
        if tool_input.get("dangerouslyDisableSandbox"):
            raise _Deny("disabling the sandbox is not allowed")
        _check_bash(command, root)
    elif tool_name in _WRITE_TOOLS | _READ_TOOLS:
        paths = _paths_of(tool_input)
        if "file_path" not in paths and (tool_name in _WRITE_TOOLS or tool_name == "Read"):
            raise _Deny(f"{tool_name} without file_path")
        for v in paths.values():
            _require_inside(v, [root], root)
        for key in ("pattern", "glob"):
            pattern = tool_input.get(key)
            if tool_name == "Glob" and key == "pattern" or tool_name == "Grep" and key == "glob":
                if isinstance(pattern, str) and _path_like(pattern):
                    prefix = re.split(r"[*?\[{]", pattern)[0] or "/"
                    base = _resolve(paths["path"], root) if "path" in paths else root
                    _require_inside(prefix, [base], root)


def check_tool(tool_name: str, tool_input: Mapping[str, Any], worktree: Path) -> tuple[bool, str]:
    """Return (allowed, reason). Any unexpected error denies."""
    try:
        _check(tool_name, tool_input, Path(worktree).resolve())
    except _Deny as e:
        return False, str(e)
    except Exception as e:  # fail closed
        return False, f"guard error: {e!r}"
    return True, ""


def make_can_use_tool(worktree: Path, on_deny: Callable[[str, dict[str, Any], str], None]):
    """Build an SDK `can_use_tool` callback; `on_deny(tool, input, reason)` is called on every deny (audit)."""

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        ok, reason = check_tool(tool_name, tool_input, worktree)
        if ok:
            return PermissionResultAllow()
        try:
            on_deny(tool_name, tool_input, reason)
        except Exception:
            log.exception("on_deny callback failed; still denying %s", tool_name)
        return PermissionResultDeny(message=f"mr-agent guard: {reason}")

    return can_use_tool


_SHELL_STARTUP = {"CDPATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND"}
_SECRET_KEY = re.compile(r"TOKEN|GITLAB|SECRET|PASSWORD|GIT_ASKPASS", re.IGNORECASE)


_PYTHON_ENV = {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}


def _path_without_own_python(path: str) -> str:
    own = {Path(sys.prefix, "bin").resolve(), Path(sys.executable).parent.resolve()}
    kept = [d for d in path.split(os.pathsep) if d and Path(d).resolve() not in own]
    return os.pathsep.join(kept)


def agent_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy of the environment without credentials for the agent process.

    ANTHROPIC_* (API key/auth token) and CLAUDE_CODE_OAUTH_TOKEN are deliberately kept: the agent needs
    them to call the model, and they are not GitLab credentials. GITLAB* is always stripped. Inherited
    GIT_CONFIG_* is replaced by a pinned set that disables hooks and fsmonitor.
    """
    env = dict(os.environ if environ is None else environ)
    keep = {}
    for k, v in env.items():
        u = k.upper()
        if u in _SHELL_STARTUP or u.startswith("GIT_CONFIG_") or u == "MR_AGENT_GIT_TOKEN" or "GITLAB" in u:
            continue
        if _SECRET_KEY.search(k) and not (u.startswith("ANTHROPIC_") or u == "CLAUDE_CODE_OAUTH_TOKEN"):
            continue
        if u in _PYTHON_ENV:
            continue
        keep[k] = v
    keep["PATH"] = _path_without_own_python(keep["PATH"]) if "PATH" in keep else keep.get("PATH", "")
    if not keep["PATH"]:
        del keep["PATH"]
    # Neutralise repo-level code execution via git hooks and fsmonitor.
    keep.update({
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
    })
    return keep


def agent_env_overlay(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """`agent_env()` plus every key it dropped mapped to "" (the SDK merges options.env over os.environ)."""
    source = dict(os.environ if environ is None else environ)
    kept = agent_env(source)
    overlay = {**{k: "" for k in source if k not in kept}, **kept}
    if not overlay.get("PATH"):
        overlay["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    return overlay


def scrub_process_env() -> None:
    """Delete from os.environ the keys agent_env() drops (ANTHROPIC_*/CLAUDE_CODE_OAUTH_TOKEN are kept).

    GIT_CONFIG* is left alone: the child env is pinned by the overlay, and mr-agent's own git must keep the user's.
    """
    kept = agent_env()
    for k in list(os.environ):
        if k not in kept and not k.upper().startswith("GIT_CONFIG"):
            del os.environ[k]
