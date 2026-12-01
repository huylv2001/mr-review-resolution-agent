"""Tool guard for Claude subagents that have a shell (spec §5.13 item 2).

This is a best-effort policy layer, not a security boundary. It is fail closed (anything it cannot
parse or prove to stay inside the worktree is denied) and prefers simple strict rules, but it cannot
see inside scripts the agent writes and runs. The hard controls are the OS-level sandbox (Task 9:
network off, filesystem limits) and the pre-push secret scan (Task 10).
"""
import glob
import logging
import os
import re
import shlex
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

ALLOWED_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "Glob", "Grep", "Bash", "Task", "TodoWrite"}
log = logging.getLogger(__name__)
_READ_TOOLS = {"Read", "Glob", "Grep"}
_PATH_KEYS = ("file_path", "path", "notebook_path")
_WRITE_TOOLS = {"Edit", "Write", "MultiEdit"}
DENY_PROGRAMS = {
    "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "socat", "telnet", "ftp",
    "tftp", "security", "osascript", "gh", "glab", "sudo", "doas", "su", "eval", "function",
    "pushd", "popd", "trap", "coproc", "noglob", "nocorrect", "stdbuf", "caffeinate", "arch", "xcrun",
    "script", "watch", "unbuffer", "parallel", "flock", "xargs", "expect", "sqlite3", "vi", "vim",
    "nvim", "ex", "emacs", "open", "nscurl", "openssl", "nslookup", "dig", "host", "ping",
    "traceroute", "export", "declare", "typeset", "set", "unset", "alias", "source", ".",
    "npx", "bunx", "uvx", "pipx",
}
_AWK = {"awk", "gawk", "mawk", "nawk"}
_INTERP_BAD_ARGS = {
    "-c", "-e", "-E", "--eval", "-p", "--print", "-r", "--require", "--import",
    "--experimental-loader", "--loader",
}
ENV_ALLOWED = {"CI", "NODE_ENV", "TZ", "LANG", "LC_ALL", "RUST_BACKTRACE", "FORCE_COLOR", "NO_COLOR", "DEBUG"}
GIT_ALLOWED = {
    "status", "diff", "log", "show", "add", "commit", "rm", "mv", "restore", "stash", "grep",
    "ls-files", "rev-parse", "blame",
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"}
# interpreter -> short option letters that take inline code
_INLINE_CODE = {"python": "c", "node": "ep", "nodejs": "ep", "ruby": "e", "perl": "eE", "php": "r", "lua": "e"}
_INTERPRETER = re.compile(r"^(python[\d.]*|pypy[\d.]*|node|nodejs|ruby|perl|php|lua)$")
# Wrappers: name -> options that consume a value. They are stripped to find the real program.
_WRAPPERS = {
    "env": {"-u", "--unset"}, "command": set(), "nohup": set(), "nice": {"-n"}, "exec": {"-a"},
    "builtin": set(), "time": set(), "setsid": set(), "timeout": {"-s", "-k", "--signal", "--kill-after"},
}
_KEYWORDS = {"!", "{", "}", "then", "do", "else", "elif", "if", "while", "until"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DOT_GLOB = re.compile(r"(^|/)\.[^/]*[*?\[]")
_SYSTEM_BIN = {"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/sbin", "/usr/sbin"}
_PATTERN_PROGS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk"}
_WRITERS = {
    "cp", "mv", "rm", "tee", "ln", "touch", "chmod", "install", "dd", "truncate", "patch", "tar", "unzip",
    "mkdir", "rsync",
}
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


def _strip_prefix(words: list[str]) -> list[str]:
    """Drop keywords, VAR=x assignments and wrappers (env, command, xargs, ...) to find the program."""
    i = 0
    while i < len(words):
        w = words[i]
        if w in _KEYWORDS:
            i += 1
        elif _ASSIGN.match(w):
            _check_assign(w)
            i += 1
        elif os.path.basename(w) in _WRAPPERS:
            name = os.path.basename(w)
            value_opts = _WRAPPERS[name]
            i += 1
            while i < len(words):
                o = words[i]
                if name == "env" and (o in ("-S", "-C", "--split-string", "--chdir") or o.startswith("-S")):
                    raise _Deny("env -S/-C is not allowed")
                if o.startswith("-") and o != "-":
                    i += 2 if o in value_opts else 1
                elif name == "env" and _ASSIGN.match(o):
                    _check_assign(o)
                    i += 1
                elif name == "timeout" and re.fullmatch(r"[\d.]+[smhd]?", o):
                    i += 1
                else:
                    break
        else:
            break
    return words[i:]


def _check_interpreter(base: str, args: list[str]) -> None:
    letters = "c" if base in _SHELLS else next(
        (v for k, v in _INLINE_CODE.items() if base.startswith(k)), "c"
    )
    for a in args:
        if a in _INTERP_BAD_ARGS or "data:" in a or a.startswith(("--eval", "--print", "--command")):
            raise _Deny(f"{base} option {a!r} is not allowed")
        if a == "-":
            raise _Deny(f"{base} reading code from stdin is not allowed")
    if base.startswith(("python", "pypy")) and "-m" in args:
        i = args.index("-m")
        if i + 1 < len(args) and args[i + 1] in ("pip", "pip3", "ensurepip"):
            raise _Deny("pip is not allowed")
    for a in args:
        if a in ("--version", "-V", "--help", "-h"):
            return
    has_script = False
    for a in args:
        if a.startswith("--"):
            continue
        if a.startswith("-"):
            if any(ch in letters for ch in a[1:]):
                raise _Deny(f"{base} inline code is not allowed")
            if base.startswith(("python", "pypy")) and a == "-m":
                return
            continue
        has_script = True
        break
    if not has_script:
        raise _Deny(f"{base} without a script file is not allowed")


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
    if sub == "grep" and any(a.startswith(("-O", "--open-files-in-pager")) for a in args[i + 1:]):
        raise _Deny("git grep pager option is not allowed")


def _check_segment(words: list[str], bases: list[Path], root: Path) -> list[Path]:
    """Check one simple command. Returns the (possibly updated) cwd bases."""
    words = _strip_prefix(words)
    if not words:
        return bases
    program, args = words[0], words[1:]
    if program.startswith(("=", "-")):
        raise _Deny(f"unresolvable program {program!r}")
    if re.search(r"[$*?\[{}]", program):
        raise _Deny(f"unresolvable program {program!r}")
    base = os.path.basename(program).lower()
    if "/" in program:
        resolved = _resolve(program, bases[-1])
        if not _inside(resolved, root) and str(resolved.parent) not in _SYSTEM_BIN:
            raise _Deny(f"program outside worktree: {program!r}")
    if base in DENY_PROGRAMS or base.startswith("ssh"):
        raise _Deny(f"{base} is not allowed")
    if base in _SHELLS or _INTERPRETER.match(base):
        _check_interpreter(base, args)
    if base == "git":
        _check_git(args)
    if base == "find" and any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in args):
        raise _Deny("find -exec is not allowed")
    if base in _AWK and any(re.search(r"system|\||getline", a) for a in args):
        raise _Deny("awk system/pipe/getline is not allowed")
    if base in ("pip", "pip3") and any(a in ("install", "download") for a in args):
        raise _Deny("pip install is not allowed")
    write = base in _WRITERS or (
        base == "sed" and any(a.startswith("--in-place") or (re.fullmatch(r"-[A-Za-z]*i[A-Za-z]*", a) is not None) for a in args)
    )
    if base == "cd":
        targets = [a for a in args if a not in ("-P", "-L")]
        if len(targets) != 1 or targets[0] == "-" or "$" in targets[0]:
            raise _Deny("cd needs exactly one explicit target")
        _require_inside(targets[0], bases, root)
        return bases + [_resolve(targets[0], bases[-1])]
    if base in ("echo", "printf"):
        return bases
    skip_pattern = base in _PATTERN_PROGS or (base == "git" and "grep" in args)
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if base == "git" and (a in ("-m", "--message") or re.fullmatch(r"-[A-Za-z]*m", a)):
            skip_next = True
            continue
        if base == "git" and a.startswith(("-m", "--message=")):
            continue
        values = [a]
        if "=" in a:
            values.append(a.split("=", 1)[1])
        if re.fullmatch(r"-[A-Za-z].+", a):
            values.append(a[2:])  # attached short-option value, e.g. -o/tmp/x
        if a.startswith("-") and "=" not in a and len(a) <= 2:
            continue
        if skip_pattern and not a.startswith("-"):
            skip_pattern = False
            continue
        for value in values:
            if ".git" in (part.lower() for part in value.split("/")):
                raise _Deny(f".git access denied: {value!r}")
            if _path_like(value) or write:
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


_SECRET_KEY = re.compile(r"TOKEN|GITLAB|SECRET|PASSWORD|GIT_ASKPASS", re.IGNORECASE)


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
        if u.startswith("GIT_CONFIG_") or u == "MR_AGENT_GIT_TOKEN" or "GITLAB" in u:
            continue
        if _SECRET_KEY.search(k) and not (u.startswith("ANTHROPIC_") or u == "CLAUDE_CODE_OAUTH_TOKEN"):
            continue
        keep[k] = v
    # Neutralise repo-level code execution via git hooks and fsmonitor.
    keep.update({
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
    })
    return keep
