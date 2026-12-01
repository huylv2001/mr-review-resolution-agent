"""SdkRunner cancellation: the agent subprocess must be gone before run() returns control."""
import asyncio
import subprocess

import anyio
import pytest

from mr_agent.agents import runner as runner_mod
from mr_agent.agents.runner import SdkRunner


def test_cancelled_run_closes_query_and_child_before_returning(monkeypatch):
    state = {}

    async def fake_query(prompt, options):
        proc = subprocess.Popen(["sleep", "60"])
        state["proc"] = proc
        try:
            await anyio.sleep(60)
            yield None
        finally:
            # Like the SDK's transport.close(): a shielded scope with awaits before the child is terminated.
            with anyio.CancelScope(shield=True):
                await anyio.sleep(0.05)
                proc.terminate()
                proc.wait()
            state["closed"] = True

    monkeypatch.setattr(runner_mod, "query", fake_query)

    async def main():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(SdkRunner().run("p", None), timeout=0.2)
        return state["proc"].poll()

    assert asyncio.run(main()) is not None and state["closed"]


def test_no_result_message_charges_the_whole_budget(monkeypatch):
    from claude_agent_sdk import ClaudeAgentOptions

    async def empty_query(prompt, options):
        if False:
            yield None

    monkeypatch.setattr(runner_mod, "query", empty_query)
    out, cost = asyncio.run(SdkRunner().run("p", ClaudeAgentOptions(max_budget_usd=2.5)))
    assert out is None and cost == 2.5
