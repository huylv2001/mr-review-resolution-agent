# Token Budget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace every dollar limit (daily, per call, UI verifier) with a token budget that is actually enforced, and show tokens in `mr-agent cost`.

**Architecture:** The runner returns a `Spend(tokens, usd, capped)` instead of a float and takes a `max_tokens` cap that it enforces by counting streamed `AssistantMessage.usage`; a caller-owned `Meter` exposes the running count so failed, timed-out or cancelled calls are charged what was really used. The store gets a `usage(day, tokens)` table; dollars stay as an informational estimate only.

**Tech Stack:** Python 3.14, `claude-agent-sdk` (0.2.189), SQLite, Typer, pytest.

**Spec:** `docs/specs/2026-12-02-token-budget-design.md` (read it first). Depends on nothing else; do it after the P0 branch is merged to avoid conflicts in `delivery.py`.

## Global Constraints

- A call's tokens = `input_tokens + output_tokens + cache_creation_input_tokens`, plus `cache_read_input_tokens` only when `limits.count_cache_reads` is true; missing keys count as 0.
- `Limits`: remove `usd_per_day`, `usd_per_call`; add `tokens_per_day: int = 5_000_000`, `tokens_per_call: int = 600_000`, `count_cache_reads: bool = False`. `UiVerifyConfig.max_usd` becomes `max_tokens: int = 1_000_000`.
- Legacy keys in an existing `config.toml` (`limits.usd_per_day`, `limits.usd_per_call`, `projects.<id>.ui_verify.max_usd`) are ignored with a warning that **names the replacement**; nothing crashes.
- Pause flag value: `limit:tokens_per_day` (was `limit:usd_per_day`).
- A failed, timed-out or cancelled call is charged `meter.tokens` (what was streamed); nothing streamed means 0. There is no flat penalty any more. The UI verifier still reserves its whole `max_tokens` when the session starts and refunds the unused part on a normal end.
- The agents no longer set `max_budget_usd`; `max_turns` stays.
- Dollars (`Spend.usd`, `agent_calls.usd`, the `cost` table) are kept as an estimate, never as a limit.
- Existing databases migrate with `ALTER TABLE` / `CREATE TABLE IF NOT EXISTS`.
- Follow the repo's patterns; tests are offline (`FakeRunner`), run with `.venv/bin/pytest -q`.

## Review Focus

1. Several `AssistantMessage`s sharing one `message_id` must not be counted twice (Task 1).
2. A call stopped at the cap must not leave a CLI child process behind (Task 1).
3. A call that raises or is cancelled after streaming some tokens is charged those tokens, not 0 and not a penalty (Tasks 1, 4).
4. The day rolls over while a UI verification holds its reservation: the refund must go to the day it was charged (Task 5).
5. An old `config.toml` with `usd_per_day` and an old database without `agent_calls.tokens` open and run (Tasks 2, 3).

---

### Task 0: Spike — what does a real stream report? (needs the user's Claude login; about a few cents)

**Files:**
- Create: `docs/specs/2026-12-02-token-budget-spike.md`

**Interfaces:**
- Produces: the facts Tasks 1 and 4 rely on: the key names of `AssistantMessage.usage` and `ResultMessage.usage`, whether several `AssistantMessage`s share a `message_id`, how the sum of per-message usage relates to the final `ResultMessage.usage`, and that closing the generator at a cap kills the CLI child.

- [ ] **Step 1:** In a clean environment (`env -i HOME USER PATH`, like the real agent) run a small SDK query with `tools=["Read", "Grep"]` over a few files and `max_turns=6`, printing for every `AssistantMessage` its `message_id`, `usage` and number of content blocks, and for the `ResultMessage` its `usage`, `total_cost_usd` and `model_usage`.
- [ ] **Step 2:** Re-run with a loop that stops iterating after the second `AssistantMessage` (`break` inside `contextlib.aclosing`) and check with `pgrep -f "claude"` that no child outlives the loop.
- [ ] **Step 3:** Write the findings file: exact key names, the dedupe rule that makes the running total match the final total (or the size of the gap), and the child-cleanup result.
- [ ] **Step 4: Gate.** If the running total cannot be made to track the final total within about 10 %, or the child survives, stop and report to the user; Task 1 must be re-planned. Otherwise commit `docs: token budget spike findings`.

---

### Task 1: `Spend`, `Meter` and an enforced cap in `SdkRunner`

**Files:**
- Modify: `src/mr_agent/agents/runner.py`, `tests/conftest.py` (`FakeRunner`)
- Test: `tests/test_runner.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Spend: tokens: int = 0; usd: float = 0.0; capped: bool = False`
  - `class Meter: tokens: int = 0` (mutable; updated live by the runner)
  - `count_tokens(usage: dict | None, count_cache_reads: bool = False) -> int`
  - `AgentRunner.run(self, prompt: str, options: ClaudeAgentOptions, max_tokens: int | None = None, meter: Meter | None = None) -> tuple[dict | None, Spend]`
  - `SdkRunner(count_cache_reads: bool = False)`
  - `FakeRunner(..., tokens=1000, cost=0.1)` returns `Spend(tokens=self.tokens, usd=self.cost)` and accepts and ignores the two new keyword arguments.

- [ ] **Step 1: Write the failing tests** in `tests/test_runner.py`, driving `SdkRunner._query` with a fake `query` (as the existing tests do): `test_count_tokens_excludes_cache_reads_by_default`; `test_count_tokens_can_include_cache_reads`; `test_count_tokens_ignores_missing_keys_and_none`; `test_run_returns_the_final_usage_as_spend` (a `ResultMessage` with usage and `total_cost_usd`); `test_the_meter_follows_the_stream` (after each `AssistantMessage` the meter holds the running total); `test_messages_sharing_a_message_id_are_counted_once_using_the_latest_usage` (Review Focus 1); `test_the_cap_stops_the_query_and_returns_capped_spend` (`max_tokens` below the streamed total: the generator is closed, result is `(None, Spend(tokens>=cap, capped=True))`); `test_no_result_message_charges_what_was_streamed` (replaces the old "whole budget" test); `test_the_cap_does_not_trigger_at_exactly_the_limit`; `test_cancelling_keeps_the_meter_value`; `test_a_failed_result_returns_none_with_the_real_spend`. In `FakeRunner` tests (`tests/test_agents.py` helpers) nothing new yet.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_runner.py -q`. Expected: FAIL (names missing).
- [ ] **Step 3: Implement** `Spend`, `Meter`, `count_tokens`; in `SdkRunner._query` keep `seen: dict[str, int]` keyed by `message_id` (messages without an id use their `uuid`), update `meter.tokens = sum(seen.values())` after each `AssistantMessage`, break out of the `async for` when `max_tokens` is set and the total exceeds it (the `aclosing` context closes the generator and with it the CLI), and build the `Spend` from the final `ResultMessage` (`count_tokens(result.usage)`, `total_cost_usd`). Update `FakeRunner`.
- [ ] **Step 4: Run** the same file. Expected: PASS. (Other suites fail until Tasks 4 and 5; that is expected on this branch.)
- [ ] **Step 5: Commit** `feat(runner): Spend, Meter and an enforced token cap`.

---

### Task 2: Config — token limits and legacy keys

**Files:**
- Modify: `src/mr_agent/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Limits.tokens_per_day`, `Limits.tokens_per_call`, `Limits.count_cache_reads`; `UiVerifyConfig.max_tokens`; a `RENAMED_KEYS: dict[str, str]` consulted by `_known` so the "ignoring unknown config key" warning ends with `use <new key>`.

- [ ] **Step 1: Write the failing tests:** `test_token_limits_have_defaults` (5 000 000 / 600 000 / False); `test_limits_round_trip_through_toml`; `test_a_legacy_usd_limit_is_ignored_with_a_warning_that_names_the_replacement` (`limits.usd_per_day = 60` → stderr contains `limits.usd_per_day` and `limits.tokens_per_day`; the config loads with defaults, Review Focus 5); same for `usd_per_call`; `test_ui_verify_max_usd_is_renamed` (warning names `max_tokens`); `test_ui_verify_max_tokens_round_trips`; `test_a_non_positive_token_limit_is_rejected` (`tokens_per_day <= 0`, `tokens_per_call <= 0`, `max_tokens <= 0` raise `ValueError` naming the key when loaded or validated). Update the tests that build `Limits(usd_per_day=...)` / `UiVerifyConfig(max_usd=...)` (`grep -rn "usd_per\|max_usd" tests`).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the fields, validation, and the rename hint (`RENAMED_KEYS = {"limits.usd_per_day": "limits.tokens_per_day", "limits.usd_per_call": "limits.tokens_per_call", "ui_verify.max_usd": "ui_verify.max_tokens"}` matched on the key's suffix after the project id).
- [ ] **Step 4: Run** the same file. Expected: PASS.
- [ ] **Step 5: Commit** `feat(config): token limits replace dollar limits`.

---

### Task 3: Store — `usage` table and tokens in the call log

**Files:**
- Modify: `src/mr_agent/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Produces: `Store.add_usage(tokens: int, day: str | None = None) -> None` (`day` defaults to today, ISO date); `Store.tokens_today() -> int`; `Store.record_call(item_id, project_id, mr_iid, role, model, usd, ok, now=None, tokens=0)`; `calls_since` rows carry `tokens`. `add_cost`/`cost_today` stay (dollar estimate).

- [ ] **Step 1: Write the failing tests:** `test_add_usage_accumulates_per_day`; `test_tokens_today_is_zero_without_rows`; `test_add_usage_with_a_negative_amount_refunds`; `test_add_usage_for_an_explicit_day_does_not_touch_today` (Review Focus 4); `test_record_call_stores_tokens_and_defaults_to_zero`; `test_an_old_database_without_the_tokens_column_is_migrated` (create `agent_calls` by SQL without the column, insert a row, open `Store`, read it back with `tokens == 0`).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_store.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, tokens INTEGER NOT NULL)`, the `ALTER TABLE agent_calls ADD COLUMN tokens INTEGER NOT NULL DEFAULT 0` migration next to the existing ones, and the three methods.
- [ ] **Step 4: Run** the same file. Expected: PASS.
- [ ] **Step 5: Commit** `feat(store): daily token usage and tokens in the call log`.

---

### Task 4: Orchestrator and delivery budgets in tokens

**Files:**
- Modify: `src/mr_agent/orchestrator.py` (`_budget`, `_agent_call`, `_plan`, `_implement_and_validate`), `src/mr_agent/delivery.py` (`_pause_if_over`, its three callers), `src/mr_agent/agents/resolution.py`, `src/mr_agent/agents/poteto.py`
- Test: `tests/test_orchestrator.py`, `tests/test_delivery.py`, `tests/test_agents.py`

**Interfaces:**
- Consumes: Task 1 (`Spend`, `Meter`), Task 3 (`add_usage`, `tokens_today`, `record_call(..., tokens=)`), Task 2 (`Limits`).
- Produces:
  - `orchestrator._budget(ctx) -> int` = `min(tokens_per_call, tokens_per_day - tokens_today())`; at 0 it sets the pause flag `limit:tokens_per_day`, audits `paused`, notifies "daily token budget used up" and raises `_Paused`.
  - `orchestrator._agent_call(ctx, call: Callable[[int, Meter], Awaitable[tuple]], role, model, item)`: builds a `Meter`, calls `call(budget, meter)`, charges `spend.tokens` (and `spend.usd` via `add_cost`), logs the call with `tokens`, `ok = not spend.capped`; on any raised exception it charges `meter.tokens`, logs `ok=False`, then raises `_AgentError`.
  - `resolve_comment(runner, mr, discussion, code_context, guidance, cfg, budget_tokens: int, wt=None, meter=None)` and `implement(runner, wt, plan, comment, cfg, budget_tokens: int, attempt=0, meter=None)`: return `(result, Spend)`, return `(None, Spend())` when `budget_tokens <= 0`, pass `max_tokens=budget_tokens, meter=meter` to `runner.run`, and no longer set `max_budget_usd`.
  - `delivery._pause_if_over` knows `"tokens_per_day"` (`store.tokens_today() >= limits.tokens_per_day`); its three callers use it.

- [ ] **Step 1: Write the failing tests.** `test_orchestrator.py`: `test_the_budget_is_the_per_call_cap_when_plenty_is_left`; `test_the_budget_shrinks_to_what_is_left_today`; `test_an_exhausted_daily_token_budget_pauses` (flag `limit:tokens_per_day`, notification mentions tokens); `test_each_call_is_charged_its_tokens_and_logged` (`FakeRunner(tokens=1234)`: `tokens_today() == 2468` after plan and implement, `calls_since` rows carry 1234, usd still recorded); `test_a_failed_call_before_any_output_is_charged_nothing` (replaces the "charged in full" test: `FakeRunner(fail=("resolve",))` → row `ok False`, `tokens 0`); `test_a_call_that_fails_after_streaming_is_charged_what_was_streamed` (a runner that sets `meter.tokens = 777` then raises; Review Focus 3); `test_a_capped_call_is_logged_as_not_ok` (runner returns `Spend(tokens=5, capped=True)`). `test_delivery.py`: update the daily-limit tests to `tokens_per_day`. `test_agents.py`: `test_agents_do_not_set_a_dollar_budget` (`options.max_budget_usd is None`), `test_agents_pass_the_cap_and_meter_to_the_runner` (a runner recording `max_tokens`/`meter`), `test_zero_token_budget_makes_no_call`. Update every call that passes a dollar budget (`grep -rn "budget" tests/test_agents.py`) to an int such as `100_000`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_orchestrator.py tests/test_delivery.py tests/test_agents.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the signatures above. In `_agent_call` the usd of a failed call is 0 (unknown).
- [ ] **Step 4: Run** the three files, then `.venv/bin/pytest tests/test_cli.py tests/test_runner.py -q`. Expected: PASS except the UI verifier and `cost` tests handled in Tasks 5 and 6.
- [ ] **Step 5: Commit** `feat: budgets in tokens for planning, implementation and delivery`.

---

### Task 5: UI verifier in tokens

**Files:**
- Modify: `src/mr_agent/ui_verify/agent.py`, `src/mr_agent/ui_verify/runner.py`
- Test: `tests/test_ui_verify_agent.py`, `tests/test_ui_verify_runner.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces: `verify_screens(runner, device, app_id, targets, cfg, uv, budget_tokens: int, on_screenshot, steps, meter=None) -> tuple[list[Visit] | None, Spend]`. In `verify_mr`: `_gate` refuses when `store.tokens_today() + uv.max_tokens > limits.tokens_per_day` (message starts with `budget:`); the session reserves `uv.max_tokens` with `add_usage` and, on a normal end, adds `spent - uv.max_tokens` (a refund when negative), always against the day of the reservation; each item gets `remaining = uv.max_tokens - spent`; a failure adds only `max(0, spent - uv.max_tokens)` on top of the reservation; calls are logged with `tokens`.

- [ ] **Step 1: Write the failing tests** by converting the existing cost tests: `test_cost_is_charged_on_success` becomes tokens (`FakeRunner`-style `Scripted` runner returning `Spend(tokens=…)`, `tokens_today() == sum of items`, not the reservation); `test_the_unused_reservation_is_refunded_on_a_normal_end`; `test_a_killed_run_is_charged_the_whole_budget` (tokens); `test_the_budget_is_shared_between_items` and `test_each_agent_call_gets_the_remaining_budget` (budgets are ints); `test_an_exhausted_budget_leaves_the_rest_not_reached`; `test_agent_exception_charges_the_rest_of_max_tokens`; `test_timeout_charges_max_tokens`; `test_disabled_paused_and_budget_return_unavailable...` (budget uses tokens); `test_each_ui_verify_call_is_recorded_with_tokens`; `test_the_refund_goes_to_the_day_of_the_reservation` (monkeypatch the day between reservation and refund; Review Focus 4). `test_ui_verify_agent.py`: budgets are ints and the cap/meter reach the runner.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_agent.py tests/test_ui_verify_runner.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the changes in `agent.py` and `runner.py` (`uv.max_tokens` everywhere `uv.max_usd` was used; reservation and refund through `add_usage(..., day=reserved_day)`).
- [ ] **Step 4: Run** the two files. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): token budget`.

---

### Task 6: `mr-agent cost`, the CLI runner flag and the README

**Files:**
- Modify: `src/mr_agent/cli.py` (`cost`, the two `SdkRunner()` constructions), `README.md`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `mr-agent cost` prints tokens first (`N agent calls, T tokens (≈ $U estimate)`, by role, by model, failed or capped calls, the five most expensive items) and `Today against the daily limit: X of Y tokens`; `SdkRunner(count_cache_reads=cfg.limits.count_cache_reads)` in `run` and `ui-verify`.

- [ ] **Step 1: Write the failing tests:** convert the `cost` tests to seed `record_call(..., tokens=...)` and expect token figures, the "≈ $" estimate, the failed/capped line, the daily line in tokens; `test_run_builds_the_runner_with_the_cache_read_setting` (monkeypatch `cli.SdkRunner` and read its argument for `count_cache_reads = true`); `test_ui_verify_builds_the_runner_with_the_cache_read_setting`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_cli.py -q -k "cost or runner"`. Expected: FAIL.
- [ ] **Step 3: Implement** the command output and the two constructions; update the README (Configuration: `tokens_per_day`, `tokens_per_call`, `count_cache_reads`, `ui_verify.max_tokens`; Keeping costs down: tokens first, dollars are an estimate; a migration note: legacy `usd_*` keys are ignored with a warning, set the new keys).
- [ ] **Step 4: Run** the whole suite `.venv/bin/pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(cost): tokens in mr-agent cost, README`.

---

## Self-review

- **Spec coverage:** counting rule and enforcement → Tasks 0–1; limits and legacy keys → Task 2; daily table and call log → Task 3; budgets and failed-call charging → Task 4; UI verifier reservation → Task 5; `cost` output, runner flag, docs → Task 6. The migration of the user's own `config.toml` is done by the executor with the user after merging, not by code.
- **Types:** `Spend`, `Meter`, `count_tokens`, `budget_tokens`, `max_tokens`, `tokens_today`, `add_usage` are spelled the same in every task.
- **Proportion:** tasks name signatures, tests and assertions; bodies are left to the implementer.
