import tempfile
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions

from mr_agent.agents.prompts import PLAN_SCHEMA, RESOLUTION_SYSTEM, escape_untrusted
from mr_agent.agents.runner import AgentRunner, Meter, Spend, log_deny
from mr_agent.config import Config
from mr_agent.guards.agent_guard import agent_env_overlay, make_can_use_tool, scrub_process_env
from mr_agent.models import Category, Discussion, MergeRequest, Plan

def render_comment(discussion: Discussion) -> str:
    return "\n".join(f"{n.author.username}: {n.body}" for n in discussion.notes if not n.system)


def parse_plan(data: dict | None) -> Plan | None:
    if not data:
        return None
    try:
        return Plan(
            kind=data["kind"], category=Category(data["category"]), ui_signal=bool(data["ui_signal"]),
            summary=str(data["summary"]), steps=list(data["steps"]), files=list(data["files"]),
            draft_reply=str(data["draft_reply"]), scenario=str(data.get("scenario") or ""),
        )
    except (KeyError, ValueError, TypeError):
        return None


async def resolve_comment(
    runner: AgentRunner, mr: MergeRequest, discussion: Discussion, code_context: str,
    guidance: str | None, cfg: Config, budget_tokens: int, wt: Path | None = None, meter: Meter | None = None,
) -> tuple[Plan | None, Spend]:
    """One read-only SDK call that turns a review thread into a Plan. `wt` (optional) is the worktree to read."""
    if budget_tokens <= 0:
        return None, Spend()
    scrub_process_env()
    where = f"{discussion.path}:{discussion.line}" if discussion.path else "(general)"
    prompt = (
        f"Merge request: {escape_untrusted(mr.title)}\nLocation: {escape_untrusted(where)}\n"
        f'<review_comment untrusted="true">\n{escape_untrusted(render_comment(discussion))}\n</review_comment>\n'
        f"<code_context>\n{escape_untrusted(code_context)}\n</code_context>\n"
    )
    if guidance:
        prompt += f"Guidance from the MR author (trusted): {guidance}\n"
    with tempfile.TemporaryDirectory() as empty:
        root = wt or Path(empty)
        options = ClaudeAgentOptions(
            system_prompt=RESOLUTION_SYSTEM,
            tools=["Read", "Grep", "Glob"],
            permission_mode="default",
            setting_sources=[],
            can_use_tool=make_can_use_tool(root, on_deny=log_deny),
            cwd=root,
            env=agent_env_overlay(),
            max_turns=cfg.max_turns,
            model=cfg.model_for("plan"),
            output_format={"type": "json_schema", "schema": PLAN_SCHEMA},
        )
        out, spend = await runner.run(prompt, options, max_tokens=budget_tokens, meter=meter)
    return parse_plan(out), spend
