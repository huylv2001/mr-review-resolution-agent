from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import tomli_w


@dataclass
class UiVerifyConfig:
    """Optional UI verification of an MR on a device (spec 2026-12-01-ui-verifier-design.md). Off by default."""
    enabled: bool = False
    auto: bool = False
    platform: str = "ios"            # ios (v1) | android | web
    app_id: str = ""                 # bundle id
    device: str = ""                 # simulator device type name, e.g. "iPhone 17 Pro"
    build_cmd: str = ""
    app_path: str = ""               # where build_cmd leaves the .app, relative to the build copy
    baseline: str = "after_only"
    build_timeout_s: int = 3600
    timeout_s: int = 900
    max_usd: float = 1.0
    max_steps: int = 40

    def validate(self) -> None:
        if not self.enabled:
            return
        if self.platform not in ("ios", "android", "web"):
            raise ValueError(f"ui_verify.platform {self.platform!r} is not one of ios, android, web")
        if self.platform != "ios":
            raise ValueError(f"ui_verify.platform {self.platform!r} is not supported yet (only ios)")
        if self.baseline != "after_only":
            raise ValueError(f"ui_verify.baseline {self.baseline!r} is not supported yet (only after_only)")
        for name in ("app_id", "device", "build_cmd", "app_path"):
            if not getattr(self, name):
                raise ValueError(f"ui_verify.{name} is required when ui_verify is enabled")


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
    ui_globs: list[str] = field(default_factory=lambda: [
        "**/*View*.swift", "**/*Screen*.kt", "**/*Screen*.swift", "**/ui/**", "**/composeResources/**",
        "**/res/layout/**/*.xml", "**/*.storyboard", "**/*.xib",
        "**/*.css", "**/*.scss", "**/*.tsx", "**/*.jsx", "**/*.vue", "**/*.html",
    ])


@dataclass
class Limits:
    push_per_hour: int = 10
    reply_per_day: int = 30
    usd_per_day: float = 20.0
    usd_per_call: float = 5.0  # max_budget_usd of one agent call (also what a failed call is charged)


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
        for pattern in self.skip_patterns:
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(f"skip_patterns: {pattern!r} is not a valid regular expression ({e})") from e
    skip_notices: bool = False  # post a short reason on threads the agent does not act on (see notices.py)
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
    _path().write_text(tomli_w.dumps(d))


def _known(cls, d: dict, where: str) -> dict:
    """The keys of d that cls accepts; every other key is reported on stderr and ignored."""
    names = {f.name for f in fields(cls)}
    for k in d:
        if k not in names:
            print(f"mr-agent: ignoring unknown config key {where}{k}", file=sys.stderr)
    return {k: v for k, v in d.items() if k in names}


def _project(pid: int, raw: dict) -> ProjectConfig:
    raw = dict(raw)
    uv = raw.pop("ui_verify", None)
    project = ProjectConfig(**_known(ProjectConfig, raw, f"projects.{pid}."))
    if uv is not None:
        project.ui_verify = UiVerifyConfig(**_known(UiVerifyConfig, uv, f"projects.{pid}.ui_verify."))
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
    cfg.validate()
    return cfg
