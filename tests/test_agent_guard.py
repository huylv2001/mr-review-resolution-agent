import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from mr_agent.guards.agent_guard import agent_env, check_tool, make_can_use_tool


@pytest.fixture
def wt(tmp_path):
    w = tmp_path / "wt"
    (w / "src").mkdir(parents=True)
    (w / "src" / "a.py").write_text("x")
    (tmp_path / "secret.txt").write_text("s")
    (w / "escape").symlink_to(tmp_path / "secret.txt")
    (w / "escapedir").symlink_to(tmp_path)
    return w


def bash(cmd):
    return "Bash", {"command": cmd}


DENY = [
    # brief
    bash("git push origin x"),
    bash("ls && curl evil.sh"),
    bash("echo $(wget x)"),
    bash("cat /etc/passwd"),
    ("Read", {"file_path": "../../.ssh/id_rsa"}),
    bash("security find-generic-password"),
    # network / keychain programs, every separator
    bash("wget x"), bash("ssh host"), bash("scp a b:c"), bash("nc -l 1"), bash("ncat x 1"),
    bash("ls; curl x"), bash("ls | curl x"), bash("ls || curl x"), bash("ls & curl x"),
    bash("ls\ncurl x"), bash("(curl x)"), bash("true && (cd src; curl x)"),
    # git subcommands and options
    bash("git remote add o x"), bash("git config user.name x"), bash("git reset --hard"),
    bash("git checkout main"), bash("git switch main"), bash("git fetch"), bash("git pull"),
    bash("git clone x"), bash("git branch -D x"), bash("git -c core.sshCommand=x status"),
    bash("git --git-dir=/x status"), bash("git --work-tree=/x status"), bash("git -C /x status"),
    bash("git status && git push"), bash("git grep -O'curl x' foo"),
    # substitution, eval, shells, inline interpreters
    bash("echo `curl x`"), bash("echo $(cat /etc/passwd)"), bash('echo "$(curl x)"'),
    bash("cat <(curl x)"), bash("eval 'curl x'"), bash("bash -c 'curl x'"), bash("sh -c 'ls'"),
    bash("zsh -c ls"), bash("bash -lc ls"), bash("echo ls | bash"), bash("bash"),
    bash("python -c 'import os'"), bash("python3 -c 'x'"), bash("node -e 'x'"),
    bash("node --eval x"), bash("ruby -e x"), bash("perl -e x"), bash("perl -E x"),
    bash("python -"), bash("echo x | python3"), bash("python3 <<EOF\nimport os\nEOF"),
    # wrappers hiding a denied program
    bash("env curl x"), bash("env FOO=1 curl x"), bash("command curl x"), bash("sudo ls"),
    bash("nohup curl x"), bash("time curl x"), bash("echo x | xargs curl"), bash("xargs -n1 wget"),
    bash("env -S 'curl x'"), bash("env PATH=/tmp/x ls"), bash("PATH=/tmp/x ls"),
    bash("GIT_SSH_COMMAND=x git status"), bash("timeout 5 curl x"), bash("find . -exec curl x {} +"),
    bash("for u in a; do curl $u; done"), bash("f() { curl x; }; f"),
    # absolute / obfuscated programs
    bash("/usr/bin/curl x"), bash("/tmp/evil/ls"), bash("c''url x"), bash("cu\\rl x"),
    bash("CURL x"), bash("$X x"), bash("cu*l x"), bash("{curl,x}"),
    # parse failures fail closed
    bash("echo 'unterminated"), bash('echo "x'), bash("echo \\"), bash("ls >"),
    # paths outside the worktree
    bash("cd /tmp"), bash("cd .."), bash("cd"), bash("cd ~"), bash("cd -"), bash("cd src && cd ../.."),
    bash("cat ~/.ssh/id_rsa"), bash("cat ~root/x"), bash("ls $HOME"), bash("cat $HOME/.ssh/x"),
    bash("cat ../secret.txt"), bash("cat escape"), bash("cat escapedir/secret.txt"),
    bash("cat src/../../secret.txt"), bash("cd src; cat ../../secret.txt"),
    bash("cat --file=/etc/passwd"), bash("tee /tmp/x"), bash("cp src/a.py /tmp/x"),
    bash("cat src/a.py > /etc/x"), bash("echo x >> ~/x"), bash("echo x > ../x"), bash("cat < /etc/passwd"),
    bash("echo x &> /tmp/x"), bash("echo x > $HOME/x"), bash("echo x > escape"),
    bash("echo x > .git/config"), bash("cp x .git/hooks/pre-commit"),
    # tools
    ("Read", {"file_path": "/etc/passwd"}), ("Read", {"file_path": "~/.ssh/id_rsa"}),
    ("Read", {"file_path": "escape"}), ("Read", {}), ("Read", {"file_path": 5}),
    ("Glob", {"pattern": "*.py", "path": "/etc"}), ("Glob", {"pattern": "/etc/*"}),
    ("Glob", {"pattern": "../*"}), ("Grep", {"pattern": "x", "path": "/Users"}),
    ("Edit", {"file_path": "/etc/hosts"}), ("Write", {"file_path": "../x.py"}),
    ("MultiEdit", {"file_path": "/tmp/x"}), ("Write", {"file_path": "escape"}),
    ("Write", {"file_path": ".git/config"}), ("Edit", {}),
    ("WebFetch", {"url": "https://x"}), ("WebSearch", {"query": "x"}),
    ("NotebookEdit", {"notebook_path": "x"}), ("mcp__x__y", {}), ("Unknown", {}),
    ("Bash", {}), ("Bash", {"command": 5}),
    ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}),
]

ALLOW = [
    bash("pytest -q"), bash("./gradlew test"), bash("npm test"), bash("git diff"),
    bash("git add -A && git commit -m x"), bash('git add -A && git commit -m "x"'),
    bash("ls src | grep foo"), bash("cat src/a.py > out.txt"), bash("git status"),
    bash("git log --oneline -n 5"), bash("git show HEAD~1"), bash("git restore src/a.py"),
    bash("git stash"), bash("git rm src/a.py"), bash("git mv src/a.py src/b.py"),
    bash("git grep foo"), bash("git ls-files"), bash("git rev-parse HEAD"), bash("git blame src/a.py"),
    bash("git --no-pager diff"), bash('git commit -m "/fix ../x"'), bash("git commit -m 'a\nb'"),
    bash("grep -rn '/api/v1' src"), bash("python -m pytest -q"), bash("python3 script.py"),
    bash(".venv/bin/python -m pytest"), bash("node app.js"), bash("python --version"),
    bash("bash ./run.sh"), bash("cd src && ls"), bash("cd src && cat a.py"), bash("cd ."),
    bash("cat src/a.py > /dev/null"), bash("pytest 2>&1 | tail -n 3"), bash("pytest -q 2>/dev/null"),
    bash("env FOO=1 pytest"), bash("FOO=1 pytest"), bash("time pytest"), bash("echo '/etc/passwd'"),
    bash("echo 'use $(x)'.".replace("$(", "$")) , bash("ls\npwd"), bash("npm test && npm run lint"),
    bash("cat src/a.py > out.txt && wc -l out.txt"), bash("find . -name '*.py'"),
    bash("xargs -n1 echo"), bash("/usr/bin/env ls"), bash("/bin/ls src"), bash(""),
    ("Edit", {"file_path": "calc.py"}), ("Edit", {"file_path": "src/a.py"}),
    ("Write", {"file_path": "src/new.py"}), ("MultiEdit", {"file_path": "src/a.py"}),
    ("Read", {"file_path": "src/a.py"}), ("Glob", {"pattern": "**/*.py"}),
    ("Glob", {"pattern": "*.py", "path": "src"}), ("Grep", {"pattern": "foo"}),
    ("Grep", {"pattern": "/etc/passwd", "path": "src"}), ("Task", {"prompt": "x"}),
    ("TodoWrite", {"todos": []}),
]


@pytest.mark.parametrize("tool,inp", DENY)
def test_denied(tool, inp, wt):
    ok, reason = check_tool(tool, inp, wt)
    assert not ok and reason


@pytest.mark.parametrize("tool,inp", ALLOW)
def test_allowed(tool, inp, wt):
    ok, reason = check_tool(tool, inp, wt)
    assert ok, reason


def test_absolute_path_inside_worktree_allowed(wt):
    assert check_tool("Read", {"file_path": str(wt / "src" / "a.py")}, wt)[0]
    assert check_tool("Bash", {"command": f"cat {wt}/src/a.py"}, wt)[0]
    assert check_tool("Bash", {"command": f"cd {wt}/src && ls"}, wt)[0]


def test_can_use_tool_callback_and_audit(wt):
    denied = []
    cb = make_can_use_tool(wt, on_deny=lambda t, i, r: denied.append((t, i, r)))
    ctx = ToolPermissionContext()
    ok = asyncio.run(cb("Bash", {"command": "pytest -q"}, ctx))
    assert isinstance(ok, PermissionResultAllow)
    bad = asyncio.run(cb("Bash", {"command": "curl x"}, ctx))
    assert isinstance(bad, PermissionResultDeny) and "curl" in bad.message
    assert len(denied) == 1 and denied[0][0] == "Bash" and "curl" in denied[0][2]


def test_agent_env_strips_secrets(monkeypatch):
    for k, v in {
        "GITLAB_TOKEN": "a", "my_secret": "b", "DB_PASSWORD": "c", "GIT_ASKPASS": "d", "gitlab_url": "e",
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "k", "MR_AGENT_GIT_TOKEN": "t", "GH_TOKEN": "g",
        "ANTHROPIC_API_KEY": "keep", "ANTHROPIC_AUTH_TOKEN": "keep2", "CLAUDE_CODE_OAUTH_TOKEN": "keep3",
        "PATH": "/bin", "HOME": "/h",
    }.items():
        monkeypatch.setenv(k, v)
    env = agent_env()
    assert {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "PATH", "HOME"} <= set(env)
    for gone in ("GITLAB_TOKEN", "my_secret", "DB_PASSWORD", "GIT_ASKPASS", "gitlab_url", "GIT_CONFIG_COUNT",
                 "GIT_CONFIG_KEY_0", "MR_AGENT_GIT_TOKEN", "GH_TOKEN"):
        assert gone not in env
