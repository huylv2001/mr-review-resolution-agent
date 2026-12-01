"""Thin seam over the Claude Agent SDK so agents can be tested with a fake runner."""
import asyncio
import contextlib
import logging
from typing import Any, Protocol

import anyio
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

log = logging.getLogger(__name__)


def log_deny(tool: str, tool_input: dict, reason: str) -> None:
    log.warning("guard denied %s: %s", tool, reason)


class AgentRunner(Protocol):
    async def run(self, prompt: str, options: ClaudeAgentOptions) -> tuple[dict | None, float]:
        """Return (structured_output | None, cost_usd)."""


class SdkRunner:
    async def run(self, prompt: str, options: ClaudeAgentOptions) -> tuple[dict | None, float]:
        """Cancelling run() (e.g. the orchestrator's thread timeout) stops the agent CLI before it returns.

        The SDK's transport.close() terminates the CLI child inside an anyio shield, which a raw asyncio
        cancellation from wait_for can bypass (documented in SubprocessCLITransport.close). So the query runs in
        its own task under an anyio cancel scope; an outer cancellation is turned into an anyio cancel of that
        scope and run() waits for the query's cleanup to finish before re-raising."""
        scope = anyio.CancelScope()

        async def guarded() -> tuple[dict | None, float]:
            with scope:
                return await self._query(prompt, options)
            return None, 0.0  # only reached when the scope was cancelled

        task = asyncio.ensure_future(guarded())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            scope.cancel()
            await asyncio.wait({task})
            raise

    async def _query(self, prompt: str, options: ClaudeAgentOptions) -> tuple[dict | None, float]:
        result: ResultMessage | None = None
        async with contextlib.aclosing(query(prompt=prompt, options=options)) as messages:
            async for message in messages:
                if isinstance(message, ResultMessage):
                    result = message
        if result is None:  # cost unknown: charge the whole budget the call was allowed
            return None, float(getattr(options, "max_budget_usd", None) or 0.0)
        cost = result.total_cost_usd or 0.0
        out: Any = result.structured_output
        if result.subtype == "success" and not result.is_error and isinstance(out, dict):
            return out, cost
        return None, cost
