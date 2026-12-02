import os
import signal

import pytest

from mr_agent import agent_proc


def test_no_pid_file_means_not_running(home):
    assert agent_proc.read_agent(home) is None


def test_a_live_mr_agent_pid_is_running(home):
    agent_proc.write_pid(home, 4242)
    assert agent_proc.read_agent(home, is_agent=lambda pid: pid == 4242) == 4242


def test_a_dead_or_foreign_pid_is_not_running_and_the_file_is_removed(home):
    agent_proc.write_pid(home, 4242)
    assert agent_proc.read_agent(home, is_agent=lambda pid: False) is None
    assert not agent_proc.pid_path(home).exists()


def test_garbage_in_the_pid_file_is_ignored(home):
    agent_proc.pid_path(home).write_text("not a number")
    assert agent_proc.read_agent(home) is None and not agent_proc.pid_path(home).exists()


def test_the_default_check_rejects_a_process_that_is_not_mr_agent(home):
    assert agent_proc.is_mr_agent(os.getpid()) is False  # pytest is not mr-agent
    assert agent_proc.is_mr_agent(99999999) is False


def test_clear_pid_only_removes_our_own_file(home):
    agent_proc.write_pid(home, 1111)
    agent_proc.clear_pid(home, 2222)
    assert agent_proc.pid_path(home).exists()
    agent_proc.clear_pid(home, 1111)
    assert not agent_proc.pid_path(home).exists()


def test_stop_signals_only_a_verified_agent(home, monkeypatch):
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    agent_proc.write_pid(home, 4242)
    assert agent_proc.stop(home, is_agent=lambda pid: False) is False and sent == []  # a recycled pid: never signalled
    agent_proc.write_pid(home, 4242)
    assert agent_proc.stop(home, is_agent=lambda pid: True) is True and sent == [(4242, signal.SIGINT)]


def test_start_refuses_when_running_and_otherwise_spawns_detached(home, monkeypatch):
    calls = {}

    class P:
        pid = 777

    def popen(argv, **kw):
        calls["argv"], calls["kw"] = argv, kw
        return P()
    monkeypatch.setattr(agent_proc.subprocess, "Popen", popen)
    agent_proc.write_pid(home, 4242)
    with pytest.raises(agent_proc.AlreadyRunning):
        agent_proc.start(home, is_agent=lambda pid: True)
    assert agent_proc.start(home, is_agent=lambda pid: False) == 777
    assert calls["argv"][-2:] == ["mr_agent", "run"] and calls["kw"]["start_new_session"] is True
    assert (home / "agent.log").exists() and agent_proc.pid_path(home).read_text().strip() == "777"


@pytest.mark.parametrize("cmd,expected", [
    ("/opt/homebrew/Cellar/python/bin/python3 -m mr_agent run", True),
    ("/x/.venv/bin/python /x/.venv/bin/mr-agent run", True),
    ("/opt/homebrew/bin/mr-agent run", True),
    ("python -m mr_agent run --fake f --remote r", True),
    ("python -m mr_agent run --once", False),           # a one-off pass is not the background agent
    ("/opt/homebrew/bin/mr-agent ui-verify 552", False),
    ("/opt/homebrew/bin/mr-agent queue", False),
    ("tail -f /Users/x/.config/mr-agent/agent.log", False),
    ("vim /Users/x/.config/mr-agent", False),
    ("sqlite3 /Users/x/.config/mr-agent/state.db", False),
    ("", False),
])
def test_only_the_background_run_command_counts_as_the_agent(cmd, expected):
    assert agent_proc.is_agent_command(cmd) is expected


def test_the_macos_python_app_binary_counts_as_the_agent():
    # sys.executable on macOS (homebrew) is .../Python.app/Contents/MacOS/Python, with a capital P
    cmd = "/opt/homebrew/Cellar/python@3.14/3.14.7/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python -m mr_agent run"
    assert agent_proc.is_agent_command(cmd)
    assert not agent_proc.is_agent_command(cmd + " --once")
    assert not agent_proc.is_agent_command("/x/Python.app/Contents/MacOS/Python -m mr_agent queue")
