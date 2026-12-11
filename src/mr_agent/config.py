from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import tomli_w


PLATFORMS = ("ios", "android")
_IMAGE_ID = re.compile(r"^system-images;android-[\w.]+;[\w-]+;[\w-]+$")
_TARGET_FIELDS = ("app_id", "device", "build_cmd", "app_path", "image", "prepare_cmd")


@dataclass
class PlatformTarget:
    """Where and how to verify on one platform (the `[projects.N.ui_verify.<platform>]` table)."""
    app_id: str = ""                 # ios bundle id / android package name
    device: str = ""                 # ios: simulator device type name; android: avd device profile, e.g. "pixel_6"
    build_cmd: str = ""
    app_path: str = ""               # where build_cmd leaves the .app / .apk, relative to the build copy
    image: str = ""                  # android only: an installed system-images;android-<api>;<variant>;<abi> id
    # Optional: runs in the build copy BEFORE the sandboxed build, without the sandbox (so with network and your git
    # credentials) to fetch dependencies, e.g. `xcodebuild -resolvePackageDependencies ...`. It executes dependency
    # manifests of the MR, so set it only for projects you trust. Edit it in config.toml; the app does not show it.
    prepare_cmd: str = ""


@dataclass
class UiVerifyConfig:
    """Optional UI verification of an MR on a device (specs 2026-12-01-ui-verifier-design.md, 2026-12-02-android-verify-design.md). Off by default."""
    enabled: bool = False
    auto: bool = False
    platform: str = "ios"            # flat form only: ios | android (web is not supported yet)
    app_id: str = ""                 # flat form: bundle id
    device: str = ""                 # flat form: simulator device type name, e.g. "iPhone 17 Pro"
    build_cmd: str = ""
    app_path: str = ""               # where build_cmd leaves the .app, relative to the build copy
    image: str = ""                  # flat form, android only
    prepare_cmd: str = ""            # flat form: see PlatformTarget.prepare_cmd
    baseline: str = "after_only"
    build_timeout_s: int = 3600
    timeout_s: int = 900
    max_tokens: int = 1_000_000      # tokens of one verification run (see Limits.count_cache_reads)
    max_steps: int = 40
    targets: dict[str, PlatformTarget] = field(default_factory=dict)  # from the ios / android sub-tables

    def _flat_used(self) -> list[str]:
        return [n for n in _TARGET_FIELDS if getattr(self, n)]

    def resolved_targets(self) -> dict[str, PlatformTarget]:
        if self.targets:
            return dict(self.targets)
        return {self.platform: PlatformTarget(**{n: getattr(self, n) for n in _TARGET_FIELDS})}

    def validate(self) -> None:
        if self.max_tokens <= 0:
            raise ValueError(f"ui_verify.max_tokens must be positive (got {self.max_tokens})")
        if not self.enabled:
            return
        if self.baseline != "after_only":
            raise ValueError(f"ui_verify.baseline {self.baseline!r} is not supported yet (only after_only)")
        if self.targets and self._flat_used():
            raise ValueError("ui_verify mixes the flat form (" + ", ".join(self._flat_used())
                             + ") with per-platform tables ("
                             + ", ".join(f"ui_verify.{p}" for p in self.targets) + "); use one or the other")
        for platform, target in self.resolved_targets().items():
            if platform not in ("ios", "android", "web"):
                raise ValueError(f"ui_verify.platform {platform!r} is not one of ios, android, web")
            if platform not in PLATFORMS:
                raise ValueError(f"ui_verify.platform {platform!r} is not supported yet (only ios, android)")
            where = f"ui_verify.{platform}." if self.targets else "ui_verify."
            required = ("app_id", "device", "build_cmd", "app_path") + (("image",) if platform == "android" else ())
            for name in required:
                if not getattr(target, name):
                    raise ValueError(f"{where}{name} is required when ui_verify is enabled ({platform})")
            if platform == "android" and not _IMAGE_ID.fullmatch(target.image):
                raise ValueError(f"{where}image {target.image!r} is not a system-images;android-<api>;<variant>;<abi> package id")


@dataclass
class ProjectConfig:
    local_path: str
    build_cmd: str | None = None
    test_cmd: str | None = None
    lint_cmd: str | None = None
    policy_overrides: dict = field(default_factory=dict)
    ci_required: bool = True  # False: a project without CI; its items are delivered without claiming a green pipeline
    ui_verify: UiVerifyConfig | None = None

    def __post_init__(self) -> None:
        self.local_path = os.path.expanduser(self.local_path)  # I6


@dataclass
class PolicyConfig:
    max_lines: int = 200
    max_files: int = 10
    max_retries: int = 2
    require_checks: bool = True  # a code change is never auto-delivered when no lint/build/test command is configured
    sensitive_globs: list[str] = field(default_factory=lambda: [
        "**/migrations/**", "**/auth/**",
        "**/.gitlab-ci.yml", "**/package.json", "**/*.gradle*", "**/Podfile*", "**/Package.swift",
        "**/.gitlab/**", "**/Makefile", "**/Dockerfile*", "**/conftest.py", "**/pyproject.toml",
        "**/settings.gradle*",
    ])
    # A UI flag raised only by the model (the plan's ui_signal, with no changed file matching ui_globs) is auto-delivered
    # at trust level 2+ when the diff is at most this many lines. 0 = never: every UI flag needs a visual check.
    ui_signal_auto_lines: int = 0
    ui_globs: list[str] = field(default_factory=lambda: [
        "**/*View*.swift", "**/*Screen*.kt", "**/*Screen*.swift", "**/ui/**", "**/composeResources/**",
        "**/res/layout/**/*.xml", "**/*.storyboard", "**/*.xib",
        "**/*.css", "**/*.scss", "**/*.tsx", "**/*.jsx", "**/*.vue", "**/*.html",
    ])


@dataclass
class Limits:
    push_per_hour: int = 10
    reply_per_day: int = 30
    tokens_per_day: int = 5_000_000   # input + output + cache creation (cache reads only with count_cache_reads)
    tokens_per_call: int = 600_000    # cap of one agent call; the runner stops the call when it is exceeded
    count_cache_reads: bool = False

    def validate(self) -> None:
        for name in ("tokens_per_day", "tokens_per_call"):
            if getattr(self, name) <= 0:
                raise ValueError(f"limits.{name} must be positive (got {getattr(self, name)})")


@dataclass
class Config:
    gitlab_url: str
    poll_seconds: int = 300
    model: str = "claude-sonnet-5-5"
    max_turns: int = 40
    thread_timeout_s: int = 1200
    projects: dict[int, ProjectConfig] = field(default_factory=dict)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    limits: Limits = field(default_factory=Limits)
    trusted_reviewers: list[str] = field(default_factory=list)
    only_own_mrs: bool = True
    # Models per role; empty = use `model`. `retry` is used from the second attempt of an implementation, so with only
    # `implement_model` set a retry falls back to the (stronger) general model.
    plan_model: str = ""
    implement_model: str = ""
    review_model: str = ""
    retry_model: str = ""
    # Comments that never become items (they cost nothing): usernames, and case-insensitive regexes on the note body.
    ignore_authors: list[str] = field(default_factory=list)
    skip_patterns: list[str] = field(default_factory=list)

    _ROLES = ("plan", "implement", "review", "retry")

    def model_for(self, role: str) -> str:
        if role not in self._ROLES:
            raise ValueError(f"unknown model role {role!r} (one of {', '.join(self._ROLES)})")
        return getattr(self, f"{role}_model") or self.model

    def validate(self) -> None:
        n = self.policy.ui_signal_auto_lines
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError(f"policy.ui_signal_auto_lines must be 0 (off) or a positive number of lines (got {n!r})")
        if isinstance(self.autonomy_level, bool) or self.autonomy_level not in (1, 2):
            raise ValueError(f"autonomy_level must be 1 or 2 (got {self.autonomy_level!r}); level 3 is only earned per category")
        for pattern in self.skip_patterns:
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(f"skip_patterns: {pattern!r} is not a valid regular expression ({e})") from e
    skip_notices: bool = False  # post a short reason on threads the agent does not act on (see notices.py)
    # Starting trust level of every category with no stored level: 1 = each delivery waits for approval (default),
    # 2 = categories may be auto-delivered without 20 approved items first. A demotion still sticks (see trust.level).
    autonomy_level: int = 1
    auto_rebase: bool = False  # rebase an idle MR that GitLab says needs it (through GitLab's rebase API)
    owner_username: str | None = None  # whose MRs to work on when the token is a bot's (I7)


def home() -> Path:
    p = Path(os.environ.get("MR_AGENT_HOME") or Path.home() / ".config" / "mr-agent")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _path() -> Path:
    return home() / "config.toml"


def save(cfg: Config) -> None:
    d = {k: v for k, v in asdict(cfg).items() if v is not None}  # TOML has no null
    d["projects"] = {str(k): {kk: vv for kk, vv in v.items() if vv is not None} for k, v in d["projects"].items()}
    for project in d["projects"].values():
        uv = project.get("ui_verify")
        if uv is not None:
            targets = uv.pop("targets", {})
            if targets:  # user-facing shape: [projects.N.ui_verify.<platform>], no empty flat keys
                for name in _TARGET_FIELDS:
                    uv.pop(name, None)
                for platform, target in targets.items():
                    uv[platform] = {k: v for k, v in target.items() if v or k != "image"}
    tmp = _path().with_name("config.toml.tmp")
    tmp.write_text(tomli_w.dumps(d))
    os.replace(tmp, _path())  # atomic: a crash never leaves a half-written config


def backup() -> Path | None:
    """Copy config.toml to config.toml.bak-<timestamp>; None when there is nothing to back up."""
    import shutil
    import time
    if not _path().exists():
        return None
    dest = _path().with_name(f"config.toml.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(_path(), dest)
    return dest


RENAMED_KEYS = {  # keys of older versions: the warning says what replaces them (matched after `projects.<id>.`)
    "limits.usd_per_day": "limits.tokens_per_day",
    "limits.usd_per_call": "limits.tokens_per_call",
    "ui_verify.max_usd": "ui_verify.max_tokens",
}


def _known(cls, d: dict, where: str) -> dict:
    """The keys of d that cls accepts; every other key is reported on stderr and ignored."""
    names = {f.name for f in fields(cls)}
    for k in d:
        if k not in names:
            hint = RENAMED_KEYS.get(re.sub(r"^projects\.\d+\.", "", f"{where}{k}"))
            print(f"mr-agent: ignoring unknown config key {where}{k}" + (f" (use {hint})" if hint else ""), file=sys.stderr)
    return {k: v for k, v in d.items() if k in names}


def _project(pid: int, raw: dict) -> ProjectConfig:
    raw = dict(raw)
    uv = raw.pop("ui_verify", None)
    project = ProjectConfig(**_known(ProjectConfig, raw, f"projects.{pid}."))
    if uv is not None:
        uv = dict(uv)
        targets = {}
        for platform in [k for k, v in uv.items() if isinstance(v, dict)]:
            table = uv.pop(platform)
            if platform not in ("ios", "android", "web"):
                raise ValueError(f"project {pid}: ui_verify.{platform} is not a platform table (use ios or android)")
            targets[platform] = PlatformTarget(**_known(PlatformTarget, table, f"projects.{pid}.ui_verify.{platform}."))
        project.ui_verify = UiVerifyConfig(**_known(UiVerifyConfig, uv, f"projects.{pid}.ui_verify."), targets=targets)
        try:
            project.ui_verify.validate()
        except ValueError as e:
            raise ValueError(f"project {pid}: {e}") from e
    return project


def load() -> Config | None:
    p = _path()
    if not p.exists():
        return None
    d = _known(Config, tomllib.loads(p.read_text()), "")
    d["projects"] = {int(k): _project(int(k), v) for k, v in d.get("projects", {}).items()}
    d["policy"] = PolicyConfig(**_known(PolicyConfig, d.get("policy", {}), "policy."))
    d["limits"] = Limits(**_known(Limits, d.get("limits", {}), "limits."))
    cfg = Config(**d)
    cfg.limits.validate()
    cfg.validate()
    return cfg
