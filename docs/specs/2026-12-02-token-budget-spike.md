# Token budget: spike findings (Task 0)

Date: 2026-12-02. `claude_agent_sdk` 0.2.189, clean env (`env -i HOME USER PATH`), model haiku, tools Read+Grep, 2 turns.

## What a stream reports
- `AssistantMessage.usage` keys: `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`
  (plus `cache_creation`, `service_tier`, ...). `AssistantMessage.message_id` is set.
- **One API message is delivered once per content block with the same `message_id` and the same usage** (two
  `AssistantMessage`s, same id, identical usage). Rule: keep the latest usage per `message_id`, never add duplicates.
- `AssistantMessage.usage.output_tokens` is a streaming snapshot (16 and 4) and excludes thinking tokens.
- `ResultMessage.usage` has the same four keys, cumulative for the call (output 580, thinking 204 inside);
  `ResultMessage.total_cost_usd` and `model_usage` (camelCase keys) are available.

## Running total vs the final total
Deduped running sum of input + output + cache_creation = 4 + 20 + 23265 = 23289; final `ResultMessage` = 4 + 580 + 23265 = 23849.
Gap 2.4 %, all of it output/thinking tokens (the running sum is a slight under-count; input and cache creation, which
dominate, match exactly). Within the 10 % gate. Cache reads were 2327 and are excluded by default.

## Child cleanup
Stopping the loop with `break` inside `contextlib.aclosing(query(...))` after the second `AssistantMessage` leaves no new
`claude ... stream-json` process (process list identical before and after, 3 s later).

## Consequences
- Count with dedupe by `message_id`; fall back to the message `uuid` when there is no id.
- The cap is enforced on the running total, so a call can overshoot the cap by up to one message and the final total
  can exceed the running total by the not-yet-streamed output; charge the final `ResultMessage` usage when there is
  one, else the meter.
