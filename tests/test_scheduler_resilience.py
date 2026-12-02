import asyncio

import httpx
import pytest
from conftest import TOKEN

from mr_agent import scheduler
from mr_agent.gitlab.base import AuthError
from mr_agent.models import State


class StopLoop(Exception):
    pass


def drive(o, stop_after_sleeps):
    """Run the real loop; `ctx.sleep` records its argument and stops the loop after N sleeps."""
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) >= stop_after_sleeps:
            raise StopLoop

    o.ctx.sleep = sleep
    o.cfg.poll_seconds = 60
    with pytest.raises(StopLoop):
        asyncio.run(scheduler.run_loop(o.ctx, once=False))
    return slept


def failing_then_working(real, errors):
    """Raise each error in turn, then behave like `real`."""
    pending = iter(errors)

    def call(*args, **kwargs):
        try:
            err = next(pending)
        except StopIteration:
            return real(*args, **kwargs)
        raise err

    return call


def notes_with(o, word):
    return [n for n in o.notes if word in n]


# --- backoff ---

def test_backoff_doubles_and_is_capped():
    assert scheduler.backoff_seconds(60, 1) == 60
    assert scheduler.backoff_seconds(60, 2) == 120
    assert scheduler.backoff_seconds(60, 3) == 240
    assert scheduler.backoff_seconds(60, 5) == scheduler.BACKOFF_MAX_S == 600
    assert scheduler.backoff_seconds(60, 99) == 600
    assert scheduler.backoff_seconds(900, 1) == 600  # the poll interval itself never exceeds the cap


@pytest.mark.parametrize("err,transient", [
    (httpx.ConnectError("boom"), True),
    (httpx.ReadTimeout("slow"), True),
    (RuntimeError("GitLab GET /x failed: HTTP 502"), True),
    (RuntimeError("something else"), False),
    (ValueError("bug"), False),
])
def test_is_transient(err, transient):
    assert scheduler.is_transient(err) is transient


# --- the loop survives ---

def test_a_connect_error_at_the_top_of_a_pass_does_not_end_the_loop(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user,
                                             [httpx.ConnectError("boom"), httpx.ConnectError("boom")])
    assert drive(o, 3) == [60, 120, 60]  # two failures back off, the good pass returns to the poll interval
    assert o.item("d1").state == State.AWAITING_APPROVAL  # and the work got done once the network was back


def test_an_outage_is_reported_once_and_recovery_once(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("x")] * 3)
    drive(o, 4)
    assert len(notes_with(o, "unreachable")) == 1 and len(notes_with(o, "recovered")) == 1
    kinds = [e["kind"] for e in o.store.audit_log()]
    assert kinds.count("outage_started") == 1 and kinds.count("outage_ended") == 1
    assert "3 failed" in notes_with(o, "recovered")[0]


def test_a_second_outage_is_reported_again(make_orch):
    o = make_orch()
    real = o.gl.current_user
    o.gl.current_user = failing_then_working(real, [httpx.ConnectError("x")])
    drive(o, 2)
    o.gl.current_user = failing_then_working(real, [httpx.ConnectError("x")])
    drive(o, 2)
    assert len(notes_with(o, "unreachable")) == 2


def test_a_gitlab_5xx_runtime_error_is_transient(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [RuntimeError("GitLab GET /x failed: HTTP 502")])
    assert drive(o, 2) == [60, 60]
    assert len(notes_with(o, "unreachable")) == 1 and not [e for e in o.store.audit_log() if e["kind"] == "error"]


def test_an_unexpected_exception_is_contained_and_audited_as_an_error(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [ValueError("bug in the agent")])
    drive(o, 2)
    errors = [e for e in o.store.audit_log() if e["kind"] == "error"]
    assert len(errors) == 1 and "ValueError" in errors[0]["error"] and "bug in the agent" in errors[0]["error"]
    assert len(notes_with(o, "unexpected")) == 1


def test_a_repeated_unexpected_exception_notifies_once_per_outage(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [ValueError("bug")] * 3)
    drive(o, 4)
    assert len(notes_with(o, "unexpected")) == 1


def test_the_message_never_leaks_the_token(make_orch, capsys):
    o = make_orch()
    o.gl.current_user = failing_then_working(
        o.gl.current_user, [RuntimeError(f"GitLab GET /x?private_token={TOKEN} failed: HTTP 500"),
                            ValueError(f"oops {TOKEN}")])
    drive(o, 3)
    everything = " ".join(o.notes) + str(o.store.audit_log()) + capsys.readouterr().err
    assert TOKEN not in everything


# --- what must not change ---

def test_once_reraises(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("boom")])
    with pytest.raises(httpx.ConnectError):
        asyncio.run(scheduler.run_loop(o.ctx, once=True))


def test_keyboard_interrupt_is_not_swallowed(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(scheduler.run_loop(o.ctx, once=False))


def test_auth_error_handling_is_unchanged(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [AuthError("no"), AuthError("no")])
    assert drive(o, 2) == [60, 60]  # no backoff growth for auth errors
    assert len(notes_with(o, scheduler.AUTH_MESSAGE)) == 1


def test_pause_is_still_honoured_after_an_outage(make_orch):
    o = make_orch()
    o.store.set_flag("paused", "user")
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("x")])
    drive(o, 2)
    assert o.runner.calls == [] and o.gl.calls == []  # collected, but no agent work and nothing posted
    assert len(notes_with(o, "recovered")) == 1


# --- consistency ---

def test_a_pass_that_fails_after_collect_leaves_a_consistent_store(make_orch):
    o = make_orch()
    o.gl.list_open_mrs = failing_then_working(o.gl.list_open_mrs, [httpx.ConnectError("mid-pass")])
    drive(o, 2)
    items = o.store.list()
    assert len(items) == 1 and items[0].state == State.AWAITING_APPROVAL  # no duplicate, the work completed


# --- final review fixes ---

import sqlite3  # noqa: E402


def drive_with_clock(o, n):
    """Like `drive`, but the context clock advances by every sleep (so hour-long outages run instantly)."""
    clock = [1_000_000.0]
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds
        if len(slept) >= n:
            raise StopLoop

    o.ctx.sleep, o.ctx.now = sleep, lambda: clock[0]
    o.cfg.poll_seconds = 60
    with pytest.raises(StopLoop):
        asyncio.run(scheduler.run_loop(o.ctx, once=False))
    return slept


@pytest.mark.parametrize("code,transient", [(500, True), (502, True), (503, True), (429, True),
                                            (400, False), (401, False), (403, False), (404, False)])
def test_only_server_side_gitlab_errors_are_transient(code, transient):
    assert scheduler.is_transient(RuntimeError(f"GitLab GET /x failed: HTTP {code}")) is transient


def test_a_permanent_4xx_is_reported_as_an_error_not_as_an_outage(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [RuntimeError("GitLab GET /x failed: HTTP 404")])
    drive(o, 2)
    assert not notes_with(o, "unreachable") and len(notes_with(o, "unexpected")) == 1
    assert [e["kind"] for e in o.store.audit_log()].count("error") == 1


def test_a_persistent_failure_is_reported_again_after_an_hour(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("down")] * 40)
    drive_with_clock(o, 14)  # 60+120+240+480 then 600 each: well over an hour of failing
    assert len(notes_with(o, "unreachable")) == 2  # once at the start, once an hour later, not on every retry
    kinds = [e["kind"] for e in o.store.audit_log()]
    assert kinds.count("outage_started") == 1 and kinds.count("outage_continues") == 1


def test_a_new_kind_of_failure_is_reported_even_inside_the_same_outage(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("x"), ValueError("a real bug")])
    drive(o, 3)
    assert len(notes_with(o, "unreachable")) == 1 and len(notes_with(o, "unexpected")) == 1


def test_a_bug_followed_by_an_outage_audits_the_start_of_the_outage(make_orch):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [ValueError("bug"), httpx.ConnectError("down")])
    drive(o, 3)
    kinds = [e["kind"] for e in o.store.audit_log()]
    assert "outage_started" in kinds and kinds.index("outage_started") < kinds.index("outage_ended")


def test_a_non_transient_failure_prints_its_traceback(make_orch, capsys):
    o = make_orch()
    o.gl.current_user = failing_then_working(o.gl.current_user, [ValueError("a real bug")])
    drive(o, 2)
    err = capsys.readouterr().err
    assert "Traceback" in err and "ValueError: a real bug" in err


def test_a_failing_report_does_not_end_the_loop(make_orch, capsys):
    o = make_orch()
    real_audit = o.store.audit

    def audit(kind, payload):
        if kind in ("outage_started", "error"):
            raise sqlite3.OperationalError("database is locked")
        return real_audit(kind, payload)

    o.store.audit = audit
    o.gl.current_user = failing_then_working(o.gl.current_user, [httpx.ConnectError("down")])
    drive(o, 2)  # StopLoop, not OperationalError
    assert "could not record" in capsys.readouterr().err
