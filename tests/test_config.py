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


# --- ui_verify ---

import pytest  # noqa: E402

from mr_agent.config import UiVerifyConfig  # noqa: E402


def _enabled(**kw) -> UiVerifyConfig:
    base = dict(enabled=True, platform="ios", app_id="vn.x.App", device="iPhone 17 Pro",
                build_cmd="make", app_path="build/App.app")
    return UiVerifyConfig(**{**base, **kw})


def test_ui_verify_defaults_are_off():
    uv = UiVerifyConfig()
    assert (uv.enabled, uv.auto, uv.platform, uv.baseline) == (False, False, "ios", "after_only")
    assert (uv.build_timeout_s, uv.timeout_s, uv.max_usd, uv.max_steps) == (3600, 900, 1.0, 40)
    assert ProjectConfig(local_path="/x").ui_verify is None


def test_ui_verify_round_trips_through_toml(home):
    uv = _enabled(auto=True, timeout_s=300, max_usd=2.5)
    cfg = Config(gitlab_url="https://gl.example.com", projects={1: ProjectConfig(local_path="/x", ui_verify=uv)})
    config.save(cfg)
    assert "[projects.1.ui_verify]" in (config.home() / "config.toml").read_text()
    assert config.load().projects[1].ui_verify == uv


def test_missing_ui_verify_block_stays_none(home):
    config.save(Config(gitlab_url="https://gl.example.com", projects={1: ProjectConfig(local_path="/x")}))
    assert config.load().projects[1].ui_verify is None


def test_unknown_ui_verify_key_is_ignored_with_a_warning(home, capsys):
    (config.home() / "config.toml").write_text(
        'gitlab_url = "https://gl.example.com"\n[projects.1]\nlocal_path = "/x"\n'
        '[projects.1.ui_verify]\nnope = 1\n')
    assert config.load().projects[1].ui_verify == UiVerifyConfig()
    assert "projects.1.ui_verify.nope" in capsys.readouterr().err


def test_validate_rejects_before_after():
    with pytest.raises(ValueError, match="not supported yet"):
        _enabled(baseline="before_after").validate()


@pytest.mark.parametrize("platform", ["android", "web"])
def test_validate_rejects_other_platforms_when_enabled(platform):
    with pytest.raises(ValueError, match="not supported yet"):
        _enabled(platform=platform).validate()


def test_validate_rejects_an_unknown_platform():
    with pytest.raises(ValueError, match="platform"):
        _enabled(platform="symbian").validate()


@pytest.mark.parametrize("missing", ["app_id", "device", "build_cmd", "app_path"])
def test_validate_requires_these_when_enabled(missing):
    with pytest.raises(ValueError, match=missing):
        _enabled(**{missing: ""}).validate()


def test_validate_ignores_a_disabled_block():
    UiVerifyConfig().validate()
    UiVerifyConfig(enabled=False, platform="web").validate()


def test_load_validates_and_names_the_project(home):
    (config.home() / "config.toml").write_text(
        'gitlab_url = "https://gl.example.com"\n[projects.4]\nlocal_path = "/x"\n'
        '[projects.4.ui_verify]\nenabled = true\n')
    with pytest.raises(ValueError, match="project 4"):
        config.load()


# --- cost control: models per role and comment filters ---

@pytest.mark.parametrize("role", ["plan", "implement", "review", "retry"])
def test_role_models_default_to_the_general_model(role):
    cfg = Config(gitlab_url="u", model="claude-sonnet-5-5")
    assert cfg.model_for(role) == "claude-sonnet-5-5"


def test_role_models_override_only_their_role():
    cfg = Config(gitlab_url="u", model="m", implement_model="haiku-x")
    assert (cfg.model_for("plan"), cfg.model_for("implement"), cfg.model_for("review")) == ("m", "haiku-x", "m")
    assert cfg.model_for("retry") == "m"  # a retry does not inherit the cheap model: it falls back to `model`


def test_unknown_role_is_an_error():
    with pytest.raises(ValueError, match="role"):
        Config(gitlab_url="u").model_for("dream")


def test_role_models_and_filters_round_trip_through_toml(home):
    cfg = Config(gitlab_url="https://gl.example.com", plan_model="a", implement_model="b", review_model="c",
                 retry_model="d", ignore_authors=["bot"], skip_patterns=["· low\\]", "nit:"])
    config.save(cfg)
    assert config.load() == cfg


def test_filters_default_to_empty():
    cfg = Config(gitlab_url="u")
    assert cfg.ignore_authors == [] and cfg.skip_patterns == []


def test_an_invalid_skip_pattern_is_a_config_error_naming_the_key(home):
    (config.home() / "config.toml").write_text('gitlab_url = "https://gl.example.com"\nskip_patterns = ["(unclosed"]\n')
    with pytest.raises(ValueError, match="skip_patterns"):
        config.load()


def test_skip_notices_is_off_by_default_and_round_trips(home):
    assert Config(gitlab_url="u").skip_notices is False
    cfg = Config(gitlab_url="https://gl.example.com", skip_notices=True)
    config.save(cfg)
    assert config.load().skip_notices is True


def test_ci_required_defaults_true_and_round_trips(home):
    assert ProjectConfig(local_path="/x").ci_required is True
    cfg = Config(gitlab_url="https://gl.example.com", projects={1: ProjectConfig(local_path="/x", ci_required=False)})
    config.save(cfg)
    assert config.load().projects[1].ci_required is False


def test_a_config_without_ci_required_loads_with_the_default(home):
    (config.home() / "config.toml").write_text(
        'gitlab_url = "https://gl.example.com"\n[projects.1]\nlocal_path = "/x"\n')
    assert config.load().projects[1].ci_required is True


def test_require_checks_defaults_true_and_overrides_per_project():
    from mr_agent.config import PolicyConfig
    from mr_agent.orchestrator import _policy_cfg
    assert PolicyConfig().require_checks is True
    cfg = Config(gitlab_url="u")
    off = ProjectConfig(local_path="/x", policy_overrides={"require_checks": False})
    assert _policy_cfg(cfg, off).require_checks is False
    assert _policy_cfg(cfg, ProjectConfig(local_path="/x")).require_checks is True
