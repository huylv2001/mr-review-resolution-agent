from mr_agent import config
from mr_agent.config import Config, ProjectConfig


def test_save_load_roundtrip_has_no_token(home):
    assert config.load() is None
    cfg = Config(gitlab_url="https://gitlab.example.com",
                 projects={7: ProjectConfig(local_path="/x", build_cmd="make", test_cmd=None, lint_cmd=None)},
                 trusted_reviewers=["bob"])
    config.save(cfg)
    text = (config.home() / "config.toml").read_text()
    assert "token" not in text.lower()
    assert config.load() == cfg
    assert list(config.load().projects) == [7]


def test_default_home(monkeypatch, tmp_path):
    monkeypatch.delenv("MR_AGENT_HOME", raising=False)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert config.home() == tmp_path / ".config" / "mr-agent"
