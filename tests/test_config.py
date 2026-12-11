import pytest

from mr_agent import config
from mr_agent.config import Config, ProjectConfig


def test_save_load_roundtrip_has_no_token(home):
    assert config.load() is None
    cfg = Config(gitlab_url="https://gitlab.example.com",
                 projects={7: ProjectConfig(local_path="/x", build_cmd="make", test_cmd=None, lint_cmd=None)},
                 trusted_reviewers=["bob"])
    config.save(cfg)
    text = (config.home() / "config.toml").read_text()
    keys = {line.split("=")[0].strip() for line in text.splitlines() if "=" in line}
    assert not keys & {"token", "private_token", "gitlab_token", "access_token"}  # `tokens_per_day` is a budget, not a secret
    assert config.load() == cfg
    assert list(config.load().projects) == [7]


def test_default_home(monkeypatch, tmp_path):
    monkeypatch.delenv("MR_AGENT_HOME", raising=False)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert config.home() == tmp_path / ".config" / "mr-agent"


def test_unknown_keys_warn_and_are_ignored(home, capsys):
    (config.home() / "config.toml").write_text(
        'gitlab_url = "https://gl.example.com"\nbogus = 1\n'
        '[limits]\ntokens_per_call = 2000\nweird = true\n'
        '[policy]\nmax_lines = 50\nnope = 1\n'
        '[projects.3]\nlocal_path = "/x"\nextra = "y"\n')
    cfg = config.load()
    assert cfg.limits.tokens_per_call == 2000 and cfg.policy.max_lines == 50 and cfg.projects[3].local_path == "/x"
    err = capsys.readouterr().err
    for key in ("bogus", "limits.weird", "policy.nope", "projects.3.extra"):
        assert key in err


def test_token_limits_have_defaults():
    lim = Config(gitlab_url="x").limits
    assert (lim.tokens_per_day, lim.tokens_per_call, lim.count_cache_reads) == (5_000_000, 600_000, False)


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
    assert (uv.build_timeout_s, uv.timeout_s, uv.max_tokens, uv.max_steps) == (3600, 900, 1_000_000, 40)
    assert ProjectConfig(local_path="/x").ui_verify is None


def test_ui_verify_round_trips_through_toml(home):
    uv = _enabled(auto=True, timeout_s=300, max_tokens=250_000)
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


def test_validate_rejects_web_when_enabled():
    with pytest.raises(ValueError, match="not supported yet"):
        _enabled(platform="web").validate()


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


# --- per-platform targets (Android) ---

from mr_agent.config import PlatformTarget  # noqa: E402

ANDROID = dict(app_id="vn.x.app", device="pixel_6", build_cmd="./gradlew assembleDebug",
               app_path="app/build/outputs/apk/debug/app-debug.apk", image="system-images;android-35;google_apis;arm64-v8a")
IOS = dict(app_id="vn.x.App", device="iPhone 17 Pro", build_cmd="make", app_path="build/App.app")


def _write(home_, body):
    (config.home() / "config.toml").write_text('gitlab_url = "https://gl.example.com"\n[projects.7]\nlocal_path = "/x"\n' + body)


def _tables(**platforms) -> UiVerifyConfig:
    return UiVerifyConfig(enabled=True, targets={k: PlatformTarget(**v) for k, v in platforms.items()})


def test_flat_ios_config_still_loads_and_resolves_to_one_target():
    uv = _enabled()
    uv.validate()
    assert uv.resolved_targets() == {"ios": PlatformTarget(**IOS)}


def test_platform_tables_load_into_targets(home):
    _write(home, '[projects.7.ui_verify]\nenabled = true\n[projects.7.ui_verify.ios]\napp_id = "vn.x.App"\n'
                 'device = "iPhone 17 Pro"\nbuild_cmd = "make"\napp_path = "build/App.app"\n'
                 '[projects.7.ui_verify.android]\napp_id = "vn.x.app"\ndevice = "pixel_6"\n'
                 'build_cmd = "./gradlew assembleDebug"\napp_path = "app/build/outputs/apk/debug/app-debug.apk"\n'
                 'image = "system-images;android-35;google_apis;arm64-v8a"\n')
    uv = config.load().projects[7].ui_verify
    assert uv.resolved_targets() == {"ios": PlatformTarget(**IOS), "android": PlatformTarget(**ANDROID)}


def test_platform_tables_round_trip_through_toml(home):
    uv = _tables(ios=IOS, android=ANDROID)
    config.save(Config(gitlab_url="https://gl.example.com", projects={7: ProjectConfig(local_path="/x", ui_verify=uv)}))
    text = (config.home() / "config.toml").read_text()
    assert "[projects.7.ui_verify.android]" in text and "targets" not in text
    assert config.load().projects[7].ui_verify == uv


def test_flat_android_config_is_accepted():
    uv = UiVerifyConfig(enabled=True, platform="android", **ANDROID)
    uv.validate()
    assert uv.resolved_targets() == {"android": PlatformTarget(**ANDROID)}


def test_mixing_flat_and_tables_is_rejected():
    uv = _tables(android=ANDROID)
    uv.app_id = "vn.x.App"
    with pytest.raises(ValueError, match="flat form.*ui_verify.android"):
        uv.validate()


def test_web_is_still_rejected_in_either_form():
    with pytest.raises(ValueError, match="not supported yet"):
        _enabled(platform="web").validate()
    with pytest.raises(ValueError, match="not supported yet"):
        _tables(web=IOS).validate()


@pytest.mark.parametrize("missing", ["app_id", "device", "build_cmd", "app_path", "image"])
def test_android_requires_an_image_and_the_other_fields(missing):
    with pytest.raises(ValueError, match=f"android.*{missing}|{missing}.*android"):
        _tables(android={**ANDROID, missing: ""}).validate()


def test_an_unknown_platform_table_is_rejected(home):
    _write(home, '[projects.7.ui_verify]\nenabled = true\n[projects.7.ui_verify.symbian]\napp_id = "x"\n')
    with pytest.raises(ValueError, match="symbian"):
        config.load()


def test_unknown_keys_inside_a_platform_table_warn(home, capsys):
    _write(home, '[projects.7.ui_verify.android]\nnope = 1\n')
    config.load()
    assert "projects.7.ui_verify.android.nope" in capsys.readouterr().err


def test_disabled_blocks_are_not_validated():
    UiVerifyConfig(enabled=False, targets={"android": PlatformTarget()}).validate()


@pytest.mark.parametrize("image", ["x", "system-images;android-35", "system-images;android-35;a;b;c", "../x;a;b;c"])
def test_a_malformed_android_image_id_is_rejected(image):
    with pytest.raises(ValueError, match="image"):
        _tables(android={**ANDROID, "image": image}).validate()


# --- token budgets ---

def _load(home_, body):
    (config.home() / "config.toml").write_text('gitlab_url = "https://gl.example.com"\n' + body)
    return config.load()


def test_limits_round_trip_through_toml(home):
    cfg = Config(gitlab_url="https://gl.example.com",
                 limits=config.Limits(tokens_per_day=1_000_000, tokens_per_call=50_000, count_cache_reads=True))
    config.save(cfg)
    assert config.load().limits == cfg.limits


@pytest.mark.parametrize("old,new", [("usd_per_day", "limits.tokens_per_day"), ("usd_per_call", "limits.tokens_per_call")])
def test_a_legacy_usd_limit_is_ignored_with_a_warning_that_names_the_replacement(home, capsys, old, new):
    cfg = _load(home, f"[limits]\n{old} = 60\n")
    err = capsys.readouterr().err
    assert f"limits.{old}" in err and new in err
    assert cfg.limits.tokens_per_day == 5_000_000 and cfg.limits.tokens_per_call == 600_000


def test_ui_verify_max_usd_is_renamed(home, capsys):
    cfg = _load(home, '[projects.1]\nlocal_path = "/x"\n[projects.1.ui_verify]\nmax_usd = 2.0\n')
    err = capsys.readouterr().err
    assert "projects.1.ui_verify.max_usd" in err and "ui_verify.max_tokens" in err
    assert cfg.projects[1].ui_verify.max_tokens == 1_000_000


def test_ui_verify_max_tokens_round_trips(home):
    uv = _enabled(max_tokens=123_456)
    config.save(Config(gitlab_url="https://gl.example.com", projects={1: ProjectConfig(local_path="/x", ui_verify=uv)}))
    assert config.load().projects[1].ui_verify.max_tokens == 123_456


@pytest.mark.parametrize("key", ["tokens_per_day", "tokens_per_call"])
@pytest.mark.parametrize("value", [0, -5])
def test_a_non_positive_token_limit_is_rejected(home, key, value):
    with pytest.raises(ValueError, match=key):
        _load(home, f"[limits]\n{key} = {value}\n")


def test_a_non_positive_ui_verify_max_tokens_is_rejected():
    with pytest.raises(ValueError, match="max_tokens"):
        _enabled(max_tokens=0).validate()


def test_autonomy_level_defaults_to_1_round_trips_and_rejects_other_values(home):
    assert Config(gitlab_url="u").autonomy_level == 1
    config.save(Config(gitlab_url="https://gl.example.com", autonomy_level=2))
    assert config.load().autonomy_level == 2
    for bad in ("0", "3", "true"):
        (config.home() / "config.toml").write_text(f'gitlab_url = "https://gl.example.com"\nautonomy_level = {bad}\n')
        with pytest.raises(ValueError, match="autonomy_level"):
            config.load()


def test_ui_signal_auto_lines_defaults_off_round_trips_and_rejects_bad_values(home):
    assert Config(gitlab_url="u").policy.ui_signal_auto_lines == 0
    cfg = Config(gitlab_url="https://gl.example.com")
    cfg.policy.ui_signal_auto_lines = 20
    config.save(cfg)
    assert config.load().policy.ui_signal_auto_lines == 20
    for bad in ("-1", "true", '"20"'):
        (config.home() / "config.toml").write_text(
            f'gitlab_url = "https://gl.example.com"\n[policy]\nui_signal_auto_lines = {bad}\n')
        with pytest.raises(ValueError, match="ui_signal_auto_lines"):
            config.load()
