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


def test_unknown_keys_warn_and_are_ignored(home, capsys):
    (config.home() / "config.toml").write_text(
        'gitlab_url = "https://gl.example.com"\nbogus = 1\n'
        '[limits]\nusd_per_call = 2.0\nweird = true\n'
        '[policy]\nmax_lines = 50\nnope = 1\n'
        '[projects.3]\nlocal_path = "/x"\nextra = "y"\n')
    cfg = config.load()
    assert cfg.limits.usd_per_call == 2.0 and cfg.policy.max_lines == 50 and cfg.projects[3].local_path == "/x"
    err = capsys.readouterr().err
    for key in ("bogus", "limits.weird", "policy.nope", "projects.3.extra"):
        assert key in err


def test_usd_per_call_default():
    assert Config(gitlab_url="x").limits.usd_per_call == 5.0


def test_local_path_tilde_is_expanded(home):
    import os
    assert config.ProjectConfig(local_path="~/code/x").local_path == os.path.expanduser("~/code/x")
