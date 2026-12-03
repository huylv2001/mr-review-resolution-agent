"""`mr-agent config show|apply` and `mr-agent doctor`: the settings the Mac app edits, validated here, never in the app."""
from __future__ import annotations

import copy
import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import typer

from mr_agent import agent_proc, config, credentials
from mr_agent.agents.poteto import SandboxUnavailable, check_sandbox_support
from mr_agent.cli_common import fail, print_json
from mr_agent.config import Config, PlatformTarget, ProjectConfig, UiVerifyConfig
from mr_agent.gitlab.rest import RestGitLab

MAX_DOC_BYTES = 256 * 1024
_TOP = ("gitlab_url", "poll_seconds", "only_own_mrs", "skip_notices", "auto_rebase", "limits", "projects")
_LIMITS = ("push_per_hour", "reply_per_day", "tokens_per_day", "tokens_per_call")
_PROJECT = ("local_path", "build_cmd", "test_cmd", "lint_cmd", "ci_required", "ui_verify")
_COMMANDS = ("build_cmd", "test_cmd", "lint_cmd")
_PLATFORM_FIELDS = {"ios": ("app_id", "device", "build_cmd", "app_path"),
                    "android": ("app_id", "device", "build_cmd", "app_path", "image")}

config_app = typer.Typer(help="Show or change the settings the Mac app edits.", no_args_is_help=True)


def editable(cfg: Config) -> dict:
    """The settings the app may edit (everything else in config.toml is left alone)."""
    projects = {}
    for pid, p in cfg.projects.items():
        uv = p.ui_verify
        targets = uv.resolved_targets() if uv is not None and (uv.enabled or uv.targets or uv._flat_used()) else {}
        projects[str(pid)] = {
            "local_path": p.local_path, "build_cmd": p.build_cmd or "", "test_cmd": p.test_cmd or "",
            "lint_cmd": p.lint_cmd or "", "ci_required": p.ci_required,
            "ui_verify": {"enabled": bool(uv and uv.enabled), "auto": bool(uv and uv.auto),
                          **{plat: ({f: getattr(targets[plat], f) for f in fields} if plat in targets else None)
                             for plat, fields in _PLATFORM_FIELDS.items()}}}
    return {"gitlab_url": cfg.gitlab_url, "poll_seconds": cfg.poll_seconds, "only_own_mrs": cfg.only_own_mrs,
            "skip_notices": cfg.skip_notices, "auto_rebase": cfg.auto_rebase,
            "limits": {k: getattr(cfg.limits, k) for k in _LIMITS}, "projects": projects}


def _int(v, where: str, minimum: int, current: int | None = None) -> int:
    """An integer of at least `minimum`; the value already in the config is accepted as it is (it loaded fine)."""
    if isinstance(v, bool) or not isinstance(v, int) or (v < minimum and v != current):
        raise ValueError(f"{where} must be an integer of at least {minimum}")
    return v


def _bool(v, where: str) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"{where} must be true or false")
    return v


def _str(v, where: str) -> str:
    if not isinstance(v, str) or "\x00" in v:
        raise ValueError(f"{where} must be text")
    return v


def _only(d, allowed: tuple, where: str) -> dict:
    if not isinstance(d, dict):
        raise ValueError(f"{where} must be an object")
    for k in d:
        if k not in allowed:
            raise ValueError(f"{where}.{k}: unknown setting" if where else f"{k}: unknown setting")
    return d


def _ui_verify(old: UiVerifyConfig | None, d: dict, where: str) -> UiVerifyConfig | None:
    d = _only(d, ("enabled", "auto", "ios", "android"), where)
    targets = {}
    for plat, fields in _PLATFORM_FIELDS.items():
        t = d.get(plat)
        if t is None:
            continue
        t = _only(t, fields, f"{where}.{plat}")
        targets[plat] = PlatformTarget(**{f: _str(t.get(f, ""), f"{where}.{plat}.{f}") for f in fields})
        if old is not None and plat in old.targets:   # not editable here: kept as it is, never wiped by a save
            targets[plat].prepare_cmd = old.targets[plat].prepare_cmd
    enabled, auto = _bool(d.get("enabled", False), f"{where}.enabled"), _bool(d.get("auto", False), f"{where}.auto")
    if old is None and not targets and not enabled and not auto:
        return None
    flat_cleared = dict(app_id="", device="", build_cmd="", app_path="", image="", prepare_cmd="")
    uv = replace(old or UiVerifyConfig(), enabled=enabled, auto=auto, targets=targets, **flat_cleared)
    uv.validate()
    return uv


def _project(old: ProjectConfig | None, d: dict, where: str) -> ProjectConfig:
    d = _only(d, _PROJECT, where)
    path = os.path.expanduser(_str(d.get("local_path", old.local_path if old else ""), f"{where}.local_path"))
    if not os.path.isabs(path) or not os.path.isdir(path):
        raise ValueError(f"{where}.local_path: {path!r} is not an existing absolute directory")
    p = copy.deepcopy(old) if old else ProjectConfig(local_path=path)
    p.local_path = path
    for name in _COMMANDS:
        if name in d:
            setattr(p, name, _str(d[name], f"{where}.{name}").strip() or None)
    if "ci_required" in d:
        p.ci_required = _bool(d["ci_required"], f"{where}.ci_required")
    if "ui_verify" in d:
        try:
            p.ui_verify = _ui_verify(p.ui_verify, d["ui_verify"], f"{where}.ui_verify")
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from e
    return p


def apply(cfg: Config, doc: dict) -> Config:
    """A new Config with the edited settings merged in. Raises ValueError("<field path>: <problem>") and changes nothing."""
    doc = _only(doc, _TOP, "")
    new = copy.deepcopy(cfg)
    if "gitlab_url" in doc:
        url = _str(doc["gitlab_url"], "gitlab_url").strip()
        if not url.startswith(("http://", "https://")) or " " in url:
            raise ValueError("gitlab_url must start with http:// or https://")
        new.gitlab_url = url
    if "poll_seconds" in doc:
        new.poll_seconds = _int(doc["poll_seconds"], "poll_seconds", 10, cfg.poll_seconds)
    for name in ("only_own_mrs", "skip_notices", "auto_rebase"):
        if name in doc:
            setattr(new, name, _bool(doc[name], name))
    if "limits" in doc:
        for k, v in _only(doc["limits"], _LIMITS, "limits").items():
            setattr(new.limits, k, _int(v, f"limits.{k}", 1, getattr(cfg.limits, k)))
        new.limits.validate()
    if "projects" in doc:
        if not isinstance(doc["projects"], dict):
            raise ValueError("projects must be an object")
        for key, pd in doc["projects"].items():
            if not (isinstance(key, str) and key.isascii() and key.isdigit() and int(key) > 0):
                raise ValueError(f"projects.{key}: the project id must be a positive integer")
            new.projects[int(key)] = _project(cfg.projects.get(int(key)), pd, f"projects.{key}")
    return new


@config_app.command("show")
def show(json_out: bool = typer.Option(True, "--json/--no-json", hidden=True)) -> None:
    """Print the editable settings as JSON."""
    cfg = config.load()
    if cfg is None:
        fail("No configuration yet. Run `mr-agent setup`.")
    print_json(editable(cfg), sanitise=False)


@config_app.command("apply")
def apply_cmd() -> None:
    """Read the edited settings (JSON, as printed by `config show`) from stdin, validate, back up and save."""
    raw = sys.stdin.read(MAX_DOC_BYTES + 1)
    if len(raw) > MAX_DOC_BYTES:
        fail("the settings document is too large")
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("the settings document must be a JSON object")
    except ValueError as e:
        fail(f"not a valid settings document: {e}")
    cfg = config.load()
    if cfg is None:
        fail("No configuration yet. Run `mr-agent setup`.")
    try:
        new = apply(cfg, doc)
        new.validate()
    except ValueError as e:
        fail(str(e))
    backup = config.backup()
    config.save(new)
    print_json({"saved": True, "backup": str(backup) if backup else None,
                "restart_needed": agent_proc.read_agent(config.home()) is not None})


def doctor_checks(cfg: Config | None, get_token: Callable[[str], str | None],
                  make_gitlab: Callable[[str, str], object], check_sandbox: Callable[[], None]) -> list[dict]:
    out: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        out.append({"name": name, "ok": ok, "detail": detail})

    if cfg is None:
        add("config", False, "no configuration yet; run `mr-agent setup`")
        return out
    add("config", True, str(config.home() / "config.toml"))
    try:
        token = get_token(cfg.gitlab_url)
    except Exception as e:  # no usable keychain
        token, detail = None, f"Keychain error: {e}"
    else:
        detail = "found in the Keychain" if token else "missing; run `mr-agent setup`"
    add("token", bool(token), detail)
    if token:
        try:
            add("gitlab", True, f"{cfg.gitlab_url}: connected as {make_gitlab(cfg.gitlab_url, token).current_user().username}")
        except Exception as e:
            add("gitlab", False, f"{cfg.gitlab_url}: {e}")
    else:
        add("gitlab", False, "not checked (no token)")
    for pid, p in cfg.projects.items():
        path = Path(p.local_path)
        add(f"project {pid}", (path / ".git").exists(), p.local_path if (path / ".git").exists()
            else f"{p.local_path} is not a git repository")
    try:
        check_sandbox()
        add("sandbox", True, "available")
    except SandboxUnavailable as e:
        add("sandbox", False, str(e))
    return out


def doctor(json_out: bool = typer.Option(False, "--json", help="Machine-readable output (used by the Mac app).")) -> None:
    """Check the configuration, the GitLab token and connection, the project folders and the agent sandbox."""
    try:
        cfg = config.load()
    except Exception as e:
        checks = [{"name": "config", "ok": False, "detail": str(e)}]
    else:
        checks = doctor_checks(cfg, credentials.get_token, RestGitLab, check_sandbox_support)
    if json_out:
        print_json({"checks": checks})
        return
    for c in checks:
        typer.echo(f"{'ok  ' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}")
    if not all(c["ok"] for c in checks):
        raise typer.Exit(1)
