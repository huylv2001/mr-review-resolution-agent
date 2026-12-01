from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import tomli_w


@dataclass
class ProjectConfig:
    local_path: str
    build_cmd: str | None = None
    test_cmd: str | None = None
    lint_cmd: str | None = None
    policy_overrides: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.local_path = os.path.expanduser(self.local_path)  # I6


@dataclass
class PolicyConfig:
    max_lines: int = 200
    max_files: int = 10
    max_retries: int = 2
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


def load() -> Config | None:
    p = _path()
    if not p.exists():
        return None
    d = _known(Config, tomllib.loads(p.read_text()), "")
    d["projects"] = {int(k): ProjectConfig(**_known(ProjectConfig, v, f"projects.{k}."))
                     for k, v in d.get("projects", {}).items()}
    d["policy"] = PolicyConfig(**_known(PolicyConfig, d.get("policy", {}), "policy."))
    d["limits"] = Limits(**_known(Limits, d.get("limits", {}), "limits."))
    return Config(**d)
