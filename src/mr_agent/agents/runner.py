"""Thin seam over the Claude Agent SDK so agents can be tested with a fake runner."""
import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any, Protocol

import anyio
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, query

log = logging.getLogger(__name__)


def log_deny(tool: str, tool_input: dict, reason: str) -> None:
    log.warning("guard denied %s: %s", tool, reason)


@dataclass(frozen=True)
class Spend:
    """What a call used. `tokens` is what budgets count; `usd` is an informational estimate; `capped` means the
    call was stopped because it reached its token cap."""
    tokens: int = 0
    usd: float = 0.0
    capped: bool = False


@dataclass
class Meter:
    """Owned by the caller and updated live by the runner, so a call that fails, times out or is cancelled can still
    be charged what it really used."""
    tokens: int = 0


def count_tokens(usage: dict | None, count_cache_reads: bool = False) -> int:
    u = usage or {}
    n = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens"))
    return n + (int(u.get("cache_read_input_tokens") or 0) if count_cache_reads else 0)


class AgentRunner(Protocol):
    async def run(self, prompt: str, options: ClaudeAgentOptions, max_tokens: int | None = None,
                  meter: Meter | None = None) -> tuple[dict | None, Spend]:
        """Return (structured_output | None, Spend). Stops the call when `max_tokens` is exceeded."""


class SdkRunner:
    def __init__(self, count_cache_reads: bool = False):
        self.count_cache_reads = count_cache_reads

    async def run(self, prompt: str, options: ClaudeAgentOptions, max_tokens: int | None = None,
                  meter: Meter | None = None) -> tuple[dict | None, Spend]:
        """Cancelling run() (e.g. the orchestrator's thread timeout) stops the agent CLI before it returns.

        The SDK's transport.close() terminates the CLI child inside an anyio shield, which a raw asyncio
        cancellation from wait_for can bypass (documented in SubprocessCLITransport.close). So the query runs in
        its own task under an anyio cancel scope; an outer cancellation is turned into an anyio cancel of that
        scope and run() waits for the query's cleanup to finish before re-raising."""
        scope = anyio.CancelScope()
        meter = meter if meter is not None else Meter()

        capped = [False]

        async def guarded() -> tuple[dict | None, Spend]:
            with scope:
                return await self._query(prompt, options, max_tokens, meter, scope, capped)
            return None, Spend(tokens=meter.tokens, capped=capped[0])  # only reached when the scope was cancelled

        task = asyncio.ensure_future(guarded())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            scope.cancel()
            await asyncio.wait({task})
            raise

    async def _query(self, prompt: str, options: ClaudeAgentOptions, max_tokens: int | None,
                     meter: Meter, scope: anyio.CancelScope, capped: list[bool]) -> tuple[dict | None, Spend]:
        result: ResultMessage | None = None
        seen: dict[str, int] = {}  # one API message arrives once per content block: keep the latest usage per id
        async with contextlib.aclosing(query(prompt=prompt, options=options)) as messages:
            async for message in messages:
                if capped[0]:
                    await anyio.sleep(0)  # a source with no checkpoint of its own: deliver the cancellation here
                if isinstance(message, AssistantMessage):
                    key = message.message_id or message.uuid or f"anon-{len(seen)}"
                    seen[key] = count_tokens(message.usage, self.count_cache_reads)
                    meter.tokens = sum(seen.values())
                    if max_tokens is not None and meter.tokens > max_tokens:
                        # Stop through the same cancel-scope path as a thread timeout: the cancellation travels through
                        # every generator of the SDK, so the CLI child is shut down before run() returns (a plain
                        # return would leave the inner generator to be finalised later, with the child still alive).
                        capped[0] = True
                        scope.cancel()
                        continue  # the next read delivers the cancellation inside the SDK's generators
                elif isinstance(message, ResultMessage):
                    result = message
        if result is None:
            return None, Spend(tokens=meter.tokens)
        spend = Spend(tokens=max(count_tokens(result.usage, self.count_cache_reads), meter.tokens),
                      usd=result.total_cost_usd or 0.0)
        meter.tokens = max(meter.tokens, spend.tokens)
        out: Any = result.structured_output
        if result.subtype == "success" and not result.is_error and isinstance(out, dict):
            return out, spend
        return None, spend
