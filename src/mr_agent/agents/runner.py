"""Thin seam over the Claude Agent SDK so agents can be tested with a fake runner."""
import logging
from typing import Any, Protocol

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

log = logging.getLogger(__name__)


def log_deny(tool: str, tool_input: dict, reason: str) -> None:
    log.warning("guard denied %s: %s", tool, reason)


class AgentRunner(Protocol):
    async def run(self, prompt: str, options: ClaudeAgentOptions) -> tuple[dict | None, float]:
        """Return (structured_output | None, cost_usd)."""


class SdkRunner:
    async def run(self, prompt: str, options: ClaudeAgentOptions) -> tuple[dict | None, float]:
        result: ResultMessage | None = None
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                result = message
        if result is None:
            return None, 0.0
        cost = result.total_cost_usd or 0.0
        out: Any = result.structured_output
        if result.subtype == "success" and not result.is_error and isinstance(out, dict):
            return out, cost
        return None, cost
