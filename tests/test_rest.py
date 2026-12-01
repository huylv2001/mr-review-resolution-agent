import json
import os
import stat
import subprocess
from urllib.parse import parse_qs

import httpx
import pytest

from mr_agent.gitlab.base import AuthError, GitLabClient
from mr_agent.gitlab.rest import RestGitLab

TOKEN = "glpat-SECRET-TOKEN-123"


def client(handler) -> RestGitLab:
    return RestGitLab("https://gl.example.com/", TOKEN, transport=httpx.MockTransport(handler))


def note(i, resolvable=True, resolved=False):
    return {"id": i, "author": {"id": 1, "username": "a", "bot": False}, "body": f"n{i}",
            "created_at": "t", "system": False, "resolvable": resolvable, "resolved": resolved,
            "position": {"new_path": "a.py", "new_line": 3}}


def test_list_discussions_paginates():
    def handler(req):
        assert req.headers["PRIVATE-TOKEN"] == TOKEN
        assert req.url.path == "/api/v4/projects/7/merge_requests/3/discussions"
        page = req.url.params.get("page", "1")
        assert req.url.params["per_page"] == "100"
        if page == "1":
            return httpx.Response(200, json=[{"id": "d1", "notes": [note(1)]}], headers={"x-next-page": "2"})
        return httpx.Response(200, json=[{"id": "d2", "notes": [note(2, resolved=True)]},
                                         {"id": "d3", "notes": [note(3, resolvable=False)]}],
                              headers={"x-next-page": ""})

    ds = client(handler).list_discussions(7, 3)
    assert [d.id for d in ds] == ["d1", "d2", "d3"]
    assert ds[0].resolvable and not ds[0].resolved and ds[0].path == "a.py" and ds[0].line == 3
    assert ds[1].resolved and not ds[2].resolvable
    assert ds[0].notes[0].author.username == "a"


def test_invalid_token_message():
    c = client(lambda req: httpx.Response(401, json={"message": "401 Unauthorized"}))
    with pytest.raises(AuthError) as e:
        c.current_user()
    assert "mr-agent setup" in str(e.value)
    assert TOKEN not in str(e.value)


def test_repr_hides_token():
    c = client(lambda req: httpx.Response(200, json={}))
    assert TOKEN not in repr(c) and TOKEN not in str(c)
    assert isinstance(c, GitLabClient)


def test_http_error_does_not_leak_token():
    c = client(lambda req: httpx.Response(500, json={}))
    with pytest.raises(Exception) as e:
        c.current_user()
    assert TOKEN not in str(e.value)


def test_access_level_and_404():
    def handler(req):
        if req.url.path.endswith("/members/all/5"):
            return httpx.Response(200, json={"access_level": 30})
        return httpx.Response(404, json={})

    c = client(handler)
    assert c.access_level(1, 5) == 30
    assert c.access_level(1, 6) == 0


def test_branch_info_encodes_name():
    seen = []

    def handler(req):
        seen.append(req.url.raw_path.decode())
        return httpx.Response(200, json={"protected": True, "default": False})

    assert client(handler).branch_info(1, "feat/x") == (True, False)
    assert "/repository/branches/feat%2Fx" in seen[0]


def test_pipeline_status():
    def handler(req):
        q = parse_qs(req.url.query.decode())
        assert q["sha"] == ["abc"] and q["per_page"] == ["1"]
        return httpx.Response(200, json=[{"status": "success"}] if q["sha"] == ["abc"] else [])

    assert client(handler).pipeline_status(1, "abc") == "success"
    assert client(lambda r: httpx.Response(200, json=[])).pipeline_status(1, "abc") is None


def test_list_open_mrs_and_reply_resolve():
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        if req.method == "GET":
            return httpx.Response(200, json=[{"project_id": 7, "iid": 3, "title": "t", "source_branch": "s",
                                              "target_branch": "m", "state": "opened", "author": {"id": 9},
                                              "sha": "abc", "web_url": "u"}])
        if req.method == "POST":
            return httpx.Response(201, json={"id": 55})
        return httpx.Response(200, json={})

    c = client(handler)
    mrs = c.list_open_mrs(9, [7])
    assert mrs[0].sha == "abc" and mrs[0].author_id == 9
    assert calls[0][2]["author_id"] == "9" and calls[0][2]["state"] == "opened"
    assert c.reply(7, 3, "d1", "hi") == 55
    assert json.loads(calls[1][3]) == {"body": "hi"}
    c.resolve(7, 3, "d1")
    assert calls[2][0] == "PUT" and calls[2][2]["resolved"] == "true"


def test_push_url_and_git_env_keeps_token_off_disk():
    c = client(lambda req: httpx.Response(200, json={"http_url_to_repo": "https://gl.example.com/g/p.git"}))
    assert c.push_url(7) == "https://gl.example.com/g/p.git"
    env = c.git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    script = env["GIT_ASKPASS"]
    assert TOKEN not in open(script).read()
    assert stat.S_IMODE(os.stat(os.path.dirname(script)).st_mode) == 0o700
    assert os.access(script, os.X_OK)
    token_var = [k for k, v in env.items() if v == TOKEN]
    assert token_var == ["MR_AGENT_GIT_TOKEN"]
    out = subprocess.run([script, "Password for 'https://gl.example.com':"], env=env,
                         capture_output=True, text=True).stdout.strip()
    assert out == TOKEN
    user = subprocess.run([script, "Username for 'https://gl.example.com':"], env=env,
                          capture_output=True, text=True).stdout.strip()
    assert user == "oauth2"


def test_git_env_neutralises_credential_helper(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "credential.helper", "osxkeychain"], check=True)
    c = client(lambda req: httpx.Response(200, json={}))
    env = c.git_env()
    # An empty helper entry resets the list, so the repo-level helper is no longer effective.
    out = subprocess.run(["git", "-C", str(repo), "config", "--get-all", "credential.helper"], env=env,
                         capture_output=True, text=True).stdout.splitlines()
    assert out[-1] == ""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "x")
    env = c.git_env()
    assert env["GIT_CONFIG_COUNT"] == "2" and env["GIT_CONFIG_KEY_0"] == "user.name"
    assert env["GIT_CONFIG_KEY_1"] == "credential.helper" and env["GIT_CONFIG_VALUE_1"] == ""


def _mr_json(**kw):
    d = {"project_id": 7, "iid": 3, "title": "t", "source_branch": "f", "target_branch": "main", "state": "opened",
         "author": {"id": 1}, "sha": "abc", "web_url": "u"}
    return {**d, **kw}


def test_merge_status_is_parsed():
    def handler(req):
        return httpx.Response(200, json=_mr_json(detailed_merge_status="need_rebase"))

    assert client(handler).get_mr(7, 3).merge_status == "need_rebase"


def test_merge_status_defaults_and_conflict_flag():
    gl = client(lambda req: httpx.Response(200, json=_mr_json()))
    assert gl.get_mr(7, 3).merge_status == ""
    gl = client(lambda req: httpx.Response(200, json=_mr_json(has_conflicts=True)))
    assert gl.get_mr(7, 3).merge_status == "conflict"


def test_rebase_sends_put_to_the_rebase_endpoint():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path))
        return httpx.Response(202, json={"rebase_in_progress": True})

    client(handler).rebase(7, 3)
    assert seen == [("PUT", "/api/v4/projects/7/merge_requests/3/rebase")]
