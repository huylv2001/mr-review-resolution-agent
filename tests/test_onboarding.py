import httpx
import pytest

from mr_agent import config, credentials, onboarding
from mr_agent.gitlab.base import AuthError
from mr_agent.models import User


@pytest.fixture
def keystore(monkeypatch):
    store = {}
    monkeypatch.setattr("keyring.get_password", lambda svc, name: store.get((svc, name)))
    monkeypatch.setattr("keyring.set_password", lambda svc, name, pw: store.__setitem__((svc, name), pw))
    return store


class StubClient:
    def __init__(self, url, token):
        self.token = token

    def current_user(self):
        if self.token != "good-token":
            raise AuthError("bad")
        return User(1, "me")


def make_prompt(answers):
    it = iter(answers)

    def prompt(text, default=None):
        a = next(it)
        return default if a is None else a

    return prompt


def test_onboarding_retries_bad_token_then_saves(home, keystore):
    tokens = iter(["wrong-token", "good-token"])
    cfg = onboarding.run(
        prompt=make_prompt([None, "42, 43", "/repo/a", "/repo/b"]),
        secret_prompt=lambda text: next(tokens),
        client_factory=StubClient,
    )
    assert credentials.get_token("https://gitlab.com") == "good-token"
    assert keystore
    toml = (home / "config.toml").read_text()
    assert "good-token" not in toml and "wrong-token" not in toml
    assert cfg.gitlab_url == "https://gitlab.com"
    assert cfg.only_own_mrs is True
    assert {k: v.local_path for k, v in cfg.projects.items()} == {42: "/repo/a", 43: "/repo/b"}
    assert config.load().projects[42].local_path == "/repo/a"


def test_onboarding_no_projects_and_unreachable_url(home, keystore):
    calls = []

    def factory(url, token):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectError("boom")
        return StubClient(url, token)

    cfg = onboarding.run(
        prompt=make_prompt(["https://nowhere", "https://gl.example.com/", "", "7", "/repo/x"]),
        secret_prompt=lambda text: "good-token",
        client_factory=factory,
    )
    assert cfg.gitlab_url == "https://gl.example.com"
    assert list(cfg.projects) == [7]
    assert credentials.get_token("https://gl.example.com") == "good-token"


def test_onboarding_reprompts_until_a_project_is_given(home, keystore):
    cfg = onboarding.run(
        prompt=make_prompt([None, "", "abc", "5", "/repo/p"]),
        secret_prompt=lambda text: "good-token",
        client_factory=StubClient,
    )
    assert list(cfg.projects) == [5]


def test_onboarding_asks_owner_for_bot_token(home, keystore):
    class BotClient(StubClient):
        def current_user(self):
            return User(1, "project_1_bot", bot=True)

    cfg = onboarding.run(
        prompt=make_prompt([None, "alice", "5", "/repo/p"]),
        secret_prompt=lambda text: "good-token",
        client_factory=BotClient,
    )
    assert cfg.owner_username == "alice"
    assert config.load().owner_username == "alice"
