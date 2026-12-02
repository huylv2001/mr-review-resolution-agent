import dataclasses
import json
import logging
import re
from pathlib import Path

from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, HookMatcher
from claude_agent_sdk.types import SandboxNetworkConfig, SandboxSettings

from mr_agent.agents import prompts
from mr_agent.agents.prompts import escape_untrusted
from mr_agent.agents.runner import AgentRunner, Meter, Spend, log_deny
from mr_agent.config import Config
from mr_agent.guards.agent_guard import agent_env_overlay, make_can_use_tool, scrub_process_env
from mr_agent.models import Plan
from mr_agent.worktree import UNFINGERPRINTABLE, worktree_fingerprint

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
    runner: AgentRunner, wt: Path, plan: Plan, comment: str, cfg: Config, budget_tokens: int, attempt: int = 0,
    meter: Meter | None = None,
) -> tuple[dict | None, Spend]:
    check_sandbox_support()
    if budget_tokens <= 0:
        return None, Spend()
    scrub_process_env()
    pstack = find_pstack()
    if pstack is None:
        log.warning("pstack plugin not found; running Poteto without it")
    plan_json = json.dumps(dataclasses.asdict(plan))
    prompt = (
        f'<review_comment untrusted="true">\n{escape_untrusted(comment)}\n</review_comment>\n'
        f'<plan untrusted="true">\n{escape_untrusted(plan_json)}\n</plan>\n'
        f"Worktree: {Path(wt).resolve()}\n"
    )
    pre_tester: list[str] = []
    work_model = cfg.model_for("retry" if attempt >= 1 else "implement")  # orchestrator and coder
    review_model = cfg.model_for("review")  # the read-only tester that checks the diff

    async def snapshot_before_tester(input_data, tool_use_id, context):
        # can_use_tool is never consulted for Task/Agent in default mode, so a PreToolUse hook takes the
        # snapshot at EVERY tester dispatch. It never blocks.
        if input_data.get("tool_input", {}).get("subagent_type") == "tester_reviewer":
            pre_tester.append(worktree_fingerprint(wt))
        return {}

    options = ClaudeAgentOptions(
        system_prompt=_system_prompt(pstack),
        tools=["Task", "Read", "Grep", "Glob", "TodoWrite", "Edit", "Write", "Bash"],
        agents={
            "coder": AgentDefinition(
                description="Implements the plan by editing code and running build/tests.",
                prompt=prompts.CODER, tools=["Read", "Edit", "Write", "Bash", "Grep", "Glob"], model=work_model,
            ),
            "tester_reviewer": AgentDefinition(
                description="Read-only verification of the diff against the comment and plan.",
                prompt=prompts.TESTER, tools=["Read", "Bash", "Grep", "Glob"], disallowedTools=["Edit", "Write"],
                model=review_model,
            ),
        },
        plugins=[{"type": "local", "path": str(pstack)}] if pstack else [],
        permission_mode="default",
        setting_sources=[],
        can_use_tool=make_can_use_tool(wt, on_deny=log_deny),
        hooks={"PreToolUse": [HookMatcher(matcher="Task|Agent", hooks=[snapshot_before_tester])]},
        sandbox=sandbox_settings(wt),
        cwd=wt,
        env=agent_env_overlay(),
        max_turns=cfg.max_turns,
        model=work_model,
        output_format={"type": "json_schema", "schema": prompts.VERDICT_SCHEMA},
    )
    out, spend = await runner.run(prompt, options, max_tokens=budget_tokens, meter=meter)
    if out is not None:
        final = worktree_fingerprint(wt)
        out = {**out, "worktree_fingerprint": final}
        if pre_tester:
            last = pre_tester[-1]
            out["tester_modified"] = (
                last != final or last.startswith(UNFINGERPRINTABLE) or final.startswith(UNFINGERPRINTABLE))
        else:
            out["tester_ran"] = False
    return out, spend
