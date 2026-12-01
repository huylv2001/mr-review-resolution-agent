import dataclasses
import logging
import re
from pathlib import Path

from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions
from claude_agent_sdk.types import SandboxNetworkConfig, SandboxSettings

from mr_agent.agents import prompts
from mr_agent.agents.prompts import escape_untrusted
from mr_agent.agents.resolution import log_deny
from mr_agent.agents.runner import AgentRunner
from mr_agent.config import Config
from mr_agent.guards.agent_guard import agent_env, make_can_use_tool
from mr_agent.models import Plan

log = logging.getLogger(__name__)
_NEEDED_SANDBOX_KEYS = {"enabled", "autoAllowBashIfSandboxed", "allowUnsandboxedCommands", "network"}
_NEEDED_NETWORK_KEYS = {"allowedDomains", "allowMachLookup"}


class SandboxUnavailable(RuntimeError):
    pass


def _version_key(p: Path) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", p.name))


def find_pstack(base: Path | None = None) -> Path | None:
    """Newest pstack plugin dir under `<base>/*/pstack/*/` (default ~/.claude/plugins/cache)."""
    root = base if base is not None else Path.home() / ".claude" / "plugins" / "cache"
    candidates = [p for p in root.glob("*/pstack/*") if p.is_dir()]
    return max(candidates, key=_version_key, default=None)


def check_sandbox_support() -> None:
    """Raise SandboxUnavailable if the installed SDK cannot express the sandbox keys we depend on."""
    missing = _NEEDED_SANDBOX_KEYS - set(getattr(SandboxSettings, "__annotations__", {}))
    missing |= _NEEDED_NETWORK_KEYS - set(getattr(SandboxNetworkConfig, "__annotations__", {}))
    if missing:
        raise SandboxUnavailable(f"installed claude_agent_sdk lacks sandbox keys: {sorted(missing)}")


def sandbox_settings(wt: Path) -> dict:
    """OS sandbox for the agent's Bash (spec 5.13 R10). See the Task 9 report for what is/is not expressible."""
    return {
        "enabled": True,
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": [], "allowMachLookup": []},
        # Passed through to the CLI untyped; NOT verified with a live sandboxed run.
        # Not in the SDK's SandboxSettings TypedDict, but the CLI reads sandbox.filesystem from the settings JSON.
        "filesystem": {"allowWrite": [str(Path(wt).resolve())]},
    }


def _system_prompt(pstack: Path | None) -> str:
    skill = pstack / "skills" / "poteto-mode" / "SKILL.md" if pstack else None
    # SystemPromptFile cannot be combined with an appended part, so read the file and concatenate.
    base = skill.read_text() if skill and skill.is_file() else ""
    return base + prompts.POTETO_APPEND


async def implement(
    runner: AgentRunner, wt: Path, plan: Plan, comment: str, cfg: Config, budget_usd: float,
) -> tuple[dict | None, float]:
    check_sandbox_support()
    if budget_usd <= 0:
        return None, 0.0
    pstack = find_pstack()
    if pstack is None:
        log.warning("pstack plugin not found; running Poteto without it")
    plan_json = dataclasses.asdict(plan)
    plan_json["category"] = str(plan.category)
    prompt = (
        f'<review_comment untrusted="true">\n{escape_untrusted(comment)}\n</review_comment>\n'
        f"Plan (JSON): {plan_json}\n"
        f"Worktree: {Path(wt).resolve()}\n"
    )
    options = ClaudeAgentOptions(
        system_prompt=_system_prompt(pstack),
        tools=["Task", "Read", "Grep", "Glob", "TodoWrite"],
        agents={
            "coder": AgentDefinition(
                description="Implements the plan by editing code and running build/tests.",
                prompt=prompts.CODER, tools=["Read", "Edit", "Write", "Bash", "Grep", "Glob"],
            ),
            "tester_reviewer": AgentDefinition(
                description="Read-only verification of the diff against the comment and plan.",
                prompt=prompts.TESTER, tools=["Read", "Bash", "Grep", "Glob"], disallowedTools=["Edit", "Write"],
            ),
        },
        plugins=[{"type": "local", "path": str(pstack)}] if pstack else [],
        permission_mode="default",
        setting_sources=[],
        can_use_tool=make_can_use_tool(wt, on_deny=log_deny),
        sandbox=sandbox_settings(wt),
        cwd=wt,
        env=agent_env(),
        max_turns=cfg.max_turns,
        max_budget_usd=budget_usd,
        model=cfg.model,
        output_format={"type": "json_schema", "schema": prompts.VERDICT_SCHEMA},
    )
    return await runner.run(prompt, options)
