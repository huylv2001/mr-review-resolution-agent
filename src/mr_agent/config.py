from __future__ import annotations

import os
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

import tomli_w


@dataclass
class ProjectConfig:
    local_path: str
    build_cmd: str | None = None
    test_cmd: str | None = None
    lint_cmd: str | None = None
    policy_overrides: dict = field(default_factory=dict)


@dataclass
class PolicyConfig:
    max_lines: int = 200
    max_files: int = 10
    max_retries: int = 2
    sensitive_globs: list[str] = field(default_factory=lambda: [
        "**/migrations/**", "**/auth/**",
        "**/.gitlab-ci.yml", "**/package.json", "**/*.gradle*", "**/Podfile*", "**/Package.swift",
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


def home() -> Path:
    p = Path(os.environ.get("MR_AGENT_HOME") or Path.home() / ".config" / "mr-agent")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _path() -> Path:
    return home() / "config.toml"


def save(cfg: Config) -> None:
    d = asdict(cfg)
    d["projects"] = {str(k): {kk: vv for kk, vv in v.items() if vv is not None} for k, v in d["projects"].items()}
    _path().write_text(tomli_w.dumps(d))


def load() -> Config | None:
    p = _path()
    if not p.exists():
        return None
    d = tomllib.loads(p.read_text())
    d["projects"] = {int(k): ProjectConfig(**v) for k, v in d.get("projects", {}).items()}
    d["policy"] = PolicyConfig(**d.get("policy", {}))
    d["limits"] = Limits(**d.get("limits", {}))
    return Config(**d)
