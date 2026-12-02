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


from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage  # noqa: E402

from mr_agent.agents.runner import Meter, Spend, count_tokens  # noqa: E402


def usage(i=0, o=0, cc=0, cr=0):
    return {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": cc, "cache_read_input_tokens": cr}


def assistant(mid, **u):
    return AssistantMessage(content=[], model="m", usage=usage(**u), message_id=mid)


def result(out=None, cost=0.25, error=False, **u):
    return ResultMessage(subtype="error_during_execution" if error else "success", duration_ms=1, duration_api_ms=1,
                         is_error=error, num_turns=1, session_id="s", total_cost_usd=cost, usage=usage(**u),
                         structured_output=out)


def drive(monkeypatch, messages, **kw):
    state = {"closed": False, "yielded": 0}

    async def fake_query(prompt, options):
        try:
            for m in messages:
                state["yielded"] += 1
                yield m
        finally:
            state["closed"] = True

    monkeypatch.setattr(runner_mod, "query", fake_query)
    meter = kw.pop("meter", Meter())
    out = asyncio.run(SdkRunner(**kw.pop("runner_kw", {})).run("p", ClaudeAgentOptions(), meter=meter, **kw))
    return out, meter, state


def test_count_tokens_excludes_cache_reads_by_default():
    assert count_tokens(usage(i=1, o=2, cc=4, cr=100)) == 7


def test_count_tokens_can_include_cache_reads():
    assert count_tokens(usage(i=1, o=2, cc=4, cr=100), count_cache_reads=True) == 107


def test_count_tokens_ignores_missing_keys_and_none():
    assert count_tokens(None) == 0 and count_tokens({}) == 0 and count_tokens({"input_tokens": 5}) == 5


def test_run_returns_the_final_usage_as_spend(monkeypatch):
    (out, spend), _, _ = drive(monkeypatch, [assistant("a", i=1, o=1), result({"x": 1}, cost=0.4, i=10, o=20, cc=30, cr=999)])
    assert out == {"x": 1} and spend == Spend(tokens=60, usd=0.4, capped=False)


def test_the_meter_follows_the_stream(monkeypatch):
    seen = []
    meter = Meter()

    async def fake_query(prompt, options):
        yield assistant("a", i=5, o=5)
        seen.append(meter.tokens)
        yield assistant("b", i=3, o=2)
        seen.append(meter.tokens)

    monkeypatch.setattr(runner_mod, "query", fake_query)
    asyncio.run(SdkRunner().run("p", ClaudeAgentOptions(), meter=meter))
    assert seen == [10, 15]


def test_messages_sharing_a_message_id_are_counted_once_using_the_latest_usage(monkeypatch):
    msgs = [assistant("a", i=2, o=16, cc=100), assistant("a", i=2, o=16, cc=100), assistant("a", i=2, o=30, cc=100)]
    _, meter, _ = drive(monkeypatch, msgs)
    assert meter.tokens == 132


def test_the_cap_stops_the_query_and_returns_capped_spend(monkeypatch):
    msgs = [assistant("a", i=60), assistant("b", i=60), assistant("c", i=60), result({"x": 1}, i=180)]
    (out, spend), meter, state = drive(monkeypatch, msgs, max_tokens=100)
    assert out is None and spend.capped and spend.tokens == 120 == meter.tokens
    assert state["closed"] and meter.tokens == 120  # the third message was never counted


def test_the_cap_does_not_trigger_at_exactly_the_limit(monkeypatch):
    (out, spend), _, state = drive(monkeypatch, [assistant("a", i=100), result({"x": 1}, i=100)], max_tokens=100)
    assert out == {"x": 1} and not spend.capped and state["yielded"] == 2


def test_no_result_message_charges_what_was_streamed(monkeypatch):
    (out, spend), _, _ = drive(monkeypatch, [assistant("a", i=7, o=3)])
    assert out is None and spend == Spend(tokens=10, usd=0.0, capped=False)


def test_nothing_streamed_is_charged_nothing(monkeypatch):
    (out, spend), _, _ = drive(monkeypatch, [])
    assert out is None and spend == Spend()


def test_cancelling_keeps_the_meter_value():
    meter = Meter()

    async def main():
        async def fake_query(prompt, options):
            yield assistant("a", i=42)
            await anyio.sleep(60)
            yield None
        runner_mod.query = fake_query
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(SdkRunner().run("p", ClaudeAgentOptions(), meter=meter), timeout=0.3)

    orig = runner_mod.query
    try:
        asyncio.run(main())
    finally:
        runner_mod.query = orig
    assert meter.tokens == 42


def test_a_failed_result_returns_none_with_the_real_spend(monkeypatch):
    (out, spend), _, _ = drive(monkeypatch, [assistant("a", i=5), result(error=True, cost=0.1, i=9)])
    assert out is None and spend == Spend(tokens=9, usd=0.1)


def test_the_runner_can_count_cache_reads(monkeypatch):
    (_, spend), meter, _ = drive(monkeypatch, [assistant("a", i=1, cr=50), result({"x": 1}, i=1, cr=50)],
                                 runner_kw={"count_cache_reads": True})
    assert spend.tokens == 51 and meter.tokens == 51


def test_a_capped_call_shuts_down_a_nested_generator_before_run_returns(monkeypatch):
    """The real query() wraps an inner generator whose finally closes the CLI; it must have finished by then."""
    state = {"inner_done": False}

    async def inner():
        try:
            for mid in "abc":
                await anyio.sleep(0)  # waiting for the CLI's output: a checkpoint, as in the real SDK
                yield assistant(mid, i=60)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.sleep(0.2)  # like transport.close(): terminate the child, wait for it
            state["inner_done"] = True

    async def outer(prompt, options):
        async for m in inner():
            yield m

    monkeypatch.setattr(runner_mod, "query", outer)
    out, spend = asyncio.run(SdkRunner().run("p", ClaudeAgentOptions(), max_tokens=100))
    assert out is None and spend.capped and state["inner_done"]


def test_the_final_charge_is_never_below_what_the_meter_counted(monkeypatch):
    """Subagent messages are streamed (and counted) even if the final usage were to omit them."""
    (_, spend), meter, _ = drive(monkeypatch, [assistant("a", i=500), result({"x": 1}, i=10)])
    assert spend.tokens == 500 == meter.tokens
