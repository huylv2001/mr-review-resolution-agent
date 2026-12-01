from mr_agent import config
from mr_agent.config import Config, ProjectConfig


def test_save_load_roundtrip_has_no_token(home):
    assert config.load() is None
    cfg = Config(gitlab_url="https://gitlab.example.com",
                 projects={7: ProjectConfig(local_path="/x", build_cmd="make", test_cmd=None, lint_cmd=None)},
                 trusted_reviewers=["bob"])
    config.save(cfg)
    text = (config.home() / "config.json").read_text()
    assert "token" not in text.lower()
    assert config.load() == cfg
