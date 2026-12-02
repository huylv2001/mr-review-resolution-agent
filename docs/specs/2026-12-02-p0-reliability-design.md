# P0 Reliability & Trust Correctness — design

Status: draft for approval · 2026-12-02. P1 (live testing, sandbox, prompt injection, UI Verifier) was tested by the user and
is out of scope. This is the first of the follow-ups; the token budget (separate spec) comes next, then the P2/P3 roadmap.

## Why
A review of `main` listed four problems. Each was checked against the code and is real:

1. **A network error ends `mr-agent run`.** `scheduler.run_loop` survives only `LockTimeout`, `OwnerNotFound` and
   `AuthError`. The calls at the top of every pass (`current_user`, `collect`, `list_open_mrs`, `cleanup_closed`) sit outside
   the per-MR `try`, so one `httpx.ConnectError` or a GitLab 5xx kills an unattended agent.
2. **"No CI" counts as green.** In `delivery._ci_step`, a pipeline that never appears (`None` after the 180 s grace) and a
   `skipped` pipeline both fall through to the green path: `ci_green_first_try = True`, reply, resolve. Reply-only items are
   also marked green, which pads the CI rate.
3. **Trust evidence cannot tell a human approval from an auto-delivery.** `delivery.approve` records "approved unchanged"
   for auto-delivered items too, and `trust_evidence` has no source column, so unreviewed work feeds the promotion streak.
4. **"No checks configured" reports success.** `validation._run` returns `True` for a missing command, so `show` prints
   "build ok, tests ok" and, at L2, a project with no lint/build/test command can auto-deliver having verified nothing.

## Decisions
1. **Contain every `Exception` in a pass.** The loop keeps running; a transient failure (`httpx.HTTPError`, or the
   `RuntimeError("GitLab ... failed: HTTP n")` that the REST client raises) is reported **once per outage** with
   `outage_started` / `outage_ended` audit entries and a "recovered" notification; the wait grows exponentially from
   `poll_seconds` up to 600 s and resets on the first good pass. An unexpected exception (a bug) is contained the same way
   but audited as `error`. `KeyboardInterrupt`/`CancelledError` still propagate. `run --once` re-raises (a script wants the
   failure).
2. **CI evidence is only ever "green" when a pipeline succeeded.** New `ProjectConfig.ci_required` (default **true**).
   No pipeline after the grace period, or `skipped`: with `ci_required` the item is **escalated** ("no CI result for the
   pushed commit") and nothing is posted; without it the item is delivered but the evidence stays **unknown** (NULL).
   Reply-only items write no CI evidence, and the CI-rate condition of a promotion is waived for `answer_question`
   (nothing there can run CI). *Behaviour change:* a project with no CI now stops at ESCALATED until `ci_required = false`.
3. **`trust_evidence.source` (`human` | `auto`).** Only human-approved clean rows extend a promotion streak. An auto-delivered
   clean row neither extends nor breaks it; any row of either source that was rejected, reopened or reverted still breaks
   it. `mr-agent trust` shows how many auto-delivered items were not counted. Existing databases are migrated with
   `ALTER TABLE` (existing rows are `human`: nothing could auto-deliver at L1).
4. **`ValidationReport.checks_run`** (`None` = not applicable or an older report, `[]` = applicable but nothing configured,
   `["lint", "test"]` = what ran). New `PolicyConfig.require_checks` (default **true**; per project via `policy_overrides`):
   a code change with `checks_run == []` is never auto-delivered ("no lint/build/test command is configured"). `show`
   prints `Checks: NOT RUN` instead of `build ok`.

## Non-goals
Changing the trust thresholds; retrying CI; making missing CI a hard failure for projects that opted out; any change to
how `build_ok`/`tests_ok` are computed when checks do run.
