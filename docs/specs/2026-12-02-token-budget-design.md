# Token budget (replaces dollars) — design

Status: draft for approval · 2026-12-02. First of four pieces the user asked for, in this order: **token budget**, then
`ui-verify --all`, then UI verification on Android emulator, web and real devices (each its own spec and branch).

## Intent
The user works under a Claude plan's usage limits, not a per-dollar bill, so budgets should be in **tokens**. Dollars
stay only as an informational estimate in `mr-agent cost`; no limit uses them any more.

## Goals / non-goals
- Daily limit, per-call limit and the UI verifier's budget are all in tokens.
- A per-call token cap that is actually enforced (the SDK has no token option, only `max_budget_usd` and `max_turns`).
- Failed calls are charged what was really used, not a flat penalty, wherever that is known.
- Non-goals: a model-weighted token (a Haiku token and a Sonnet token count the same; `mr-agent cost` shows tokens
  per model so the user can see the mix); predicting the plan's real quota (its formula is not public, so a token
  budget is a proxy).

## What counts as a token
`tokens = input_tokens + output_tokens + cache_creation_input_tokens` of the call. Cache **reads** (the same context
re-read on every turn) dominate the raw count but weigh little, so they are excluded by default and shown separately;
`limits.count_cache_reads = true` adds them. My call; the user can flip it.
Source: the final `ResultMessage.usage` is authoritative. While a call runs, a running count is built from the
streamed `AssistantMessage.usage` (latest value per `message_id`) to enforce the cap.

## Behaviour
- `limits.tokens_per_call` (default 600 000): `SdkRunner.run(prompt, options, max_tokens=N)` stops the query (the same
  cancel-scope path as the thread timeout) once the running count passes N. The call ends as a failed call charged its
  tokens so far, reported like any agent error.
- `limits.tokens_per_day` (default 5 000 000): checked before every call; the budget of a call is
  `min(tokens_per_call, tokens left today)`; at 0 the agent pauses with `limit:tokens_per_day`. Delivery's push/reply
  steps use the same pause check.
- A call that raises, times out or is cancelled is charged the running count at that moment (a lower bound that is
  accurate to one message). A call with nothing streamed yet is charged 0 (no flat penalty).
- The UI verifier reserves its whole `ui_verify.max_tokens` (default 1 000 000) when the agent session starts and
  refunds the unused part on a normal end, so a killed run is still charged in full (unchanged idea, tokens).
- Defaults come from an estimate (about $0.58 per call in the first day of use is roughly 150–200k fresh tokens on
  Sonnet), not from measurements: the first days of `mr-agent cost` will give real numbers to tune.

## Interfaces
- `agents/runner.py`: `Spend(tokens: int, usd: float)`; `AgentRunner.run(prompt, options, max_tokens=None) ->
  (output | None, Spend)`. The agents take `budget_tokens: int` (no more `budget_usd`) and no longer set
  `max_budget_usd`.
- Store: new table `usage(day, tokens)` and `agent_calls.tokens` (ALTER TABLE migration); `add_usage(tokens)`,
  `tokens_today()`. The old `cost` table and `agent_calls.usd` are kept as the dollar estimate.
- Config: `Limits` loses `usd_per_day`, `usd_per_call`; gains `tokens_per_day`, `tokens_per_call`, `count_cache_reads`.
  `UiVerifyConfig.max_usd` becomes `max_tokens`. A legacy key in an existing `config.toml` is ignored with a specific
  warning that names its replacement (so nothing crashes on upgrade, and the new defaults apply).
- `mr-agent cost`: tokens first (by role, model, item, failed calls), dollars as "≈ $x (estimate)", today against
  `tokens_per_day`.

## Migration of the user's config
`limits.usd_per_day = 60` is ignored with a warning after the upgrade; the new default (5M tokens) applies until the
user sets `limits.tokens_per_day`. I will set the user's config explicitly after merging.

## Open items (a spike inside the plan, not decisions)
- The exact shape of `AssistantMessage.usage` and how it relates to `ResultMessage.usage` in a real stream (one small
  real call), including whether several messages share a `message_id`.
- Whether cancelling the query at the cap leaves the CLI child cleaned up (the existing timeout path says it does).
