# Cost control — design (small change, approved in conversation 2026-12-01)

Why: a day of real use recorded $30 for about 52 agent calls (32 plans, about 20 implementations), and only the daily
total is stored, so nobody can say where the money goes.

Three parts:

1. **Cost per call.** Every agent call is recorded in a new `agent_calls` table: time, item, project, MR, role
   (`plan`, `implement`, `ui_verify`), model, usd, and `ok` (False for a failed call, which is charged its whole
   budget). `mr-agent cost [--days N]` prints totals by role, model and item, plus the failed-call penalty and today's
   spend against the daily limit. The daily total in the `cost` table is unchanged.
2. **Models per role.** New config keys `plan_model`, `implement_model`, `review_model`, `retry_model`; an empty value
   means "use `model`" (so nothing changes unless set). `plan` runs the Resolution agent, `implement` the Poteto
   agent and its coder subagent on the first attempt, `retry` the same agent from the second attempt on (so with only
   `implement_model` set, retries fall back to the stronger `model`), `review` the read-only tester subagent that
   checks the diff.
3. **Skip low-value comments.** `ignore_authors` (usernames) and `skip_patterns` (case-insensitive regexes searched in
   the note body). A matching note creates no item and costs nothing; it is audited once as `filtered_comment`.
   Invalid regexes are a config error that names the key.

Non-goals: no change to the safety checks (the independent validation, the tester, human approval), no automatic model
switching beyond "retry uses `retry_model`", no per-call turn counts (the runner returns only the cost).
Quality note: a smaller `implement_model` is a trade the user makes; the tester stays on `review_model`.
