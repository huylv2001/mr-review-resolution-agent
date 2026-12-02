# P0 Reliability & Trust Correctness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the four verified P0 problems: the agent dies on a network error, "no CI" counts as green, trust evidence mixes human and automatic approvals, and "no checks configured" reports success.

**Architecture:** Four independent, test-first changes in `scheduler.py`, `delivery.py` + `trust.py`, `trust.py` + `orchestrator.py`, and `validation.py` + `policy.py` + `cli.py`. No new modules; two new columns/fields with migrations; three new config keys.

**Tech Stack:** Python 3.14, httpx, SQLite (`Store`), Typer, pytest. Offline tests with `FakeGitLab` and `FakeRunner`.

**Spec:** `docs/specs/2026-12-02-p0-reliability-design.md` (read it first).

## Global Constraints

- `ProjectConfig.ci_required: bool = True`; `PolicyConfig.require_checks: bool = True`. Both load from existing `config.toml` files that lack them.
- Backoff: `backoff_seconds(poll_seconds, failures) = min(poll_seconds * 2 ** (failures - 1), 600)`; `BACKOFF_MAX_S = 600`; `failures` resets to 0 after one good pass.
- One notification per outage and one on recovery; audit kinds `outage_started`, `outage_ended` (and `error` for an unexpected exception).
- `run_loop(ctx, once=True)` re-raises the exception; `KeyboardInterrupt` and `asyncio.CancelledError` are never swallowed.
- CI outcomes: `success` is the only green; `failed`/`canceled` unchanged (demote, escalate); `manual` unchanged (escalate); `None` after `NO_PIPELINE_GRACE_S` (180 s) and `skipped` are "no CI result"; anything unfinished waits.
- `trust_evidence.source` is `'human'` or `'auto'`, default `'human'`.
- `ValidationReport.checks_run: list[str] | None = None`, names in the order `lint`, `build`, `test`.
- Old rows and stored JSON written before this change must still load.
- Follow the repo's patterns: `from __future__ import annotations`, dataclasses, `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE` migrations, offline tests, `.venv/bin/pytest -q`.

## Review Focus

1. A pipeline that appears only after the grace period must not be reported green or lost: the item is escalated with a reason, evidence stays NULL (Task 2).
2. An error in the middle of a pass (after `collect` created items) must leave a consistent store and the next pass must finish the work (Task 1).
3. `pause` and `resume` keep working during an outage and the backoff never sleeps past a pause (Task 1).
4. A database created before this change (no `trust_evidence.source`, reports without `checks_run`) must open and behave as before (Tasks 3, 4).
5. A project that deliberately has no checks (`require_checks = false`) or no CI (`ci_required = false`) must still deliver, and say honestly what was not verified (Tasks 2, 4).

---

### Task 1: The scheduler survives network errors

**Files:**
- Modify: `src/mr_agent/scheduler.py` (`run_loop`, new `backoff_seconds`, `BACKOFF_MAX_S`)
- Test: `tests/test_scheduler_resilience.py` (new)

**Interfaces:**
- Produces: `backoff_seconds(poll_seconds: int, failures: int) -> float`; `BACKOFF_MAX_S: int = 600`; `is_transient(e: Exception) -> bool` (`httpx.HTTPError`, or `RuntimeError` whose message starts with `"GitLab "`).

- [ ] **Step 1: Write the failing tests** in `tests/test_scheduler_resilience.py` using the `make_orch` fixture and a `ctx.sleep` that records its argument and raises a private `StopLoop` after N sleeps: `test_backoff_doubles_and_is_capped` (`backoff_seconds(60, 1) == 60`, `(60, 2) == 120`, `(60, 5) == 600`, `(60, 99) == 600`); `test_a_connect_error_at_the_top_of_a_pass_does_not_end_the_loop` (`gl.current_user` raises `httpx.ConnectError("boom")` twice, then works; the loop runs a third pass, sleeps were `[60, 120, 60]`); `test_an_outage_is_reported_once_and_recovery_once` (`notes` contains exactly one "unreachable" and one "recovered"; audit has one `outage_started` and one `outage_ended`); `test_a_gitlab_5xx_runtime_error_is_transient` (`RuntimeError("GitLab GET /x failed: HTTP 502")`); `test_an_unexpected_exception_is_contained_and_audited_as_an_error` (`ValueError("bug")` → pass continues, audit `error` with `ValueError`, one notification); `test_the_message_never_leaks_the_token` (the exception text contains `TOKEN`; notes and audit show it redacted); `test_once_reraises` (`once=True` with a failing `current_user` raises `httpx.ConnectError`); `test_keyboard_interrupt_is_not_swallowed`; `test_auth_error_handling_is_unchanged` (existing behaviour: one message per outage); `test_pause_still_works_during_an_outage` (set the `paused` flag while failing: the next pass starts and returns at the pause check without a second sleep growth); `test_a_pass_that_fails_after_collect_leaves_a_consistent_store` (`list_open_mrs` raises once after `collect` created the items; the next pass processes them to AWAITING_APPROVAL, no duplicate items).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_scheduler_resilience.py -q`. Expected: FAIL (names missing, exceptions escape).
- [ ] **Step 3: Implement** `backoff_seconds`, `is_transient`, and in `run_loop` an `except Exception as e:` after the existing handlers (`raise` first when `once`), tracking `failures`, `outage_reported`, redacting with `delivery.redact(str(e), ctx.secrets())`, notifying through `ctx.notify` and `print(..., file=sys.stderr)`. On a good pass: if `failures` was positive, audit `outage_ended` and notify "recovered after N failed pass(es)". Sleep `backoff_seconds(poll, failures)` after a failure and `poll_seconds` otherwise.
- [ ] **Step 4: Run** the new file and `.venv/bin/pytest tests/test_orchestrator.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(scheduler): survive network errors with backoff and one notice per outage`.

---

### Task 2: CI evidence is only green when a pipeline succeeded

**Files:**
- Modify: `src/mr_agent/delivery.py` (`_ci_step`, `_reply_only_step`, new `_ci_required`), `src/mr_agent/config.py` (`ProjectConfig.ci_required`), `src/mr_agent/trust.py` (`eligibility` waives the CI rate for `answer_question`)
- Test: `tests/test_delivery.py`, `tests/test_trust.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `ProjectConfig.ci_required: bool = True`; `delivery._ci_required(cfg: Config, project_id: int) -> bool` (True when the project is unknown).
- Consumes: `trust.mark(store, item_id, "ci_green_first_try", value)`.

- [ ] **Step 1: Write the failing tests.** `tests/test_config.py`: `test_ci_required_defaults_true_and_round_trips`. `tests/test_delivery.py` (use the existing `env` harness and `env.gl.set_pipeline`): `test_no_pipeline_after_the_grace_period_escalates_when_ci_is_required` (state ESCALATED, reason mentions "no CI result", `env.gl.calls == []`, evidence `ci_green_first_try IS NULL`, no demotion); `test_a_skipped_pipeline_escalates_when_ci_is_required` (same); `test_no_pipeline_within_the_grace_period_still_waits`; `test_no_ci_delivers_without_claiming_green_when_ci_is_not_required` (`cfg.projects[1].ci_required = False`: DONE, reply and resolve posted, evidence NULL); `test_a_success_pipeline_is_the_only_green` (evidence 1); `test_a_pipeline_that_appears_after_escalation_changes_nothing` (Review Focus 1); `test_reply_only_items_write_no_ci_evidence` (evidence NULL, replaces the old "marked green" expectation: find and update the existing assertions with `grep -n "ci_green_first_try" tests/test_delivery.py`). `tests/test_trust.py`: `test_answer_question_can_be_promoted_without_ci_data` (all rows NULL, other conditions met → eligible) and `test_a_code_category_still_needs_ci_data`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_delivery.py tests/test_trust.py tests/test_config.py -q -k "ci or green or grace or answer_question"`. Expected: FAIL.
- [ ] **Step 3: Implement** `ProjectConfig.ci_required`; `_ci_required`; in `_ci_step` classify the status into `green | no_ci | wait` as in Global Constraints, escalate with `["no CI result for the pushed commit (no pipeline ran or it was skipped); check it by hand"]` when `no_ci` and required, otherwise continue to the reply without marking; mark green only on `success`. Remove the green mark from `_reply_only_step`. In `trust.eligibility` skip the CI-rate condition when `category == "answer_question"`.
- [ ] **Step 4: Run** the three test files fully, then `.venv/bin/pytest tests/test_orchestrator.py tests/test_cli.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(delivery): only a successful pipeline counts as green CI`.

---

### Task 3: Trust evidence knows who approved

**Files:**
- Modify: `src/mr_agent/trust.py` (`_init` migration, `record`, `eligibility`, `Eligibility.stats`), `src/mr_agent/delivery.py` (`approve` gains `source`), `src/mr_agent/orchestrator.py` (`_decide` auto-deliver), `src/mr_agent/cli_trust.py`
- Test: `tests/test_trust.py`, `tests/test_delivery.py`, `tests/test_orchestrator.py`

**Interfaces:**
- Produces: `trust.record(store, item_id, category, approved_unchanged, mr_key, now=None, source="human")`; `delivery.approve(store, item, reply_text, wt, reply_only=False, notify=None, source="human") -> WorkItem`; `Eligibility.stats["auto_delivered"]: int`.

- [ ] **Step 1: Write the failing tests.** `test_trust.py`: `test_record_stores_the_source` and default `human`; `test_auto_rows_do_not_extend_the_streak`; `test_auto_rows_neither_extend_nor_break_a_clean_streak`; `test_a_reopened_or_reverted_auto_row_breaks_the_streak`; `test_stats_count_the_auto_delivered_rows_that_were_skipped`; `test_a_database_without_the_source_column_is_migrated` (create the old table by SQL, insert a row, build `Store`, call `eligibility`, the old row counts as `human`). `test_delivery.py`: `test_approve_records_source_human_by_default` and `test_approve_with_source_auto`. `test_orchestrator.py`: `test_an_auto_delivered_item_is_recorded_as_auto` (set trust level 2 for the category with the existing `set_level` helper, run a pass, read `trust_evidence.source`). `test_cli.py`: `test_trust_listing_shows_how_many_auto_delivered_items_were_not_counted`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_trust.py tests/test_delivery.py tests/test_orchestrator.py tests/test_cli.py -q -k "source or auto or migrated"`. Expected: FAIL.
- [ ] **Step 3: Implement.** `_init` adds the column with `ALTER TABLE trust_evidence ADD COLUMN source TEXT NOT NULL DEFAULT 'human'` when `PRAGMA table_info` lacks it; `record` writes and, on conflict, updates `source`; `eligibility` loops the rows newest first: a row with `reopened`/`reverted`/not approved-unchanged breaks the streak whatever its source; a clean `auto` row is counted into `stats["auto_delivered"]` and skipped; a clean `human` row extends the streak. Thread `source` through `delivery.approve`; `orchestrator._decide` passes `source="auto"`; `cli_trust` prints the extra count.
- [ ] **Step 4: Run** the four test files fully. Expected: PASS.
- [ ] **Step 5: Commit** `fix(trust): auto-delivered items do not count toward promotion`.

---

### Task 4: "No checks configured" no longer looks like success

**Files:**
- Modify: `src/mr_agent/models.py` (`ValidationReport.checks_run`), `src/mr_agent/validation.py` (`configured_checks`), `src/mr_agent/orchestrator.py` (`_implement_and_validate`), `src/mr_agent/config.py` (`PolicyConfig.require_checks`), `src/mr_agent/policy.py` (`decide`), `src/mr_agent/cli.py` (`show`)
- Test: `tests/test_validation.py`, `tests/test_policy.py`, `tests/test_orchestrator.py`, `tests/test_cli.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `validation.configured_checks(project: ProjectConfig) -> list[str]`; `ValidationReport.checks_run: list[str] | None = None` (last field); `PolicyConfig.require_checks: bool = True`.
- Policy order after the build/test gate: UI approval, category `other`, **no checks** (`plan.kind == "code_change" and cfg.require_checks and report.checks_run == []` → `require_approval`, reason "no lint/build/test command is configured for this project: nothing verified the change"), trust level, question level, auto-deliver.

- [ ] **Step 1: Write the failing tests.** `test_validation.py`: `test_configured_checks_lists_only_the_configured_commands_in_order` (`[]`, `["test"]`, `["lint", "build", "test"]`). `test_policy.py`: `test_a_code_change_with_no_checks_needs_approval_even_at_level_2`; `test_the_same_change_with_a_check_auto_delivers_at_level_2`; `test_require_checks_false_allows_auto_delivery`; `test_reply_only_reports_are_not_affected` (`checks_run=None`); `test_the_no_checks_reason_shows_before_the_trust_level_reason`. `test_orchestrator.py`: `test_the_report_records_which_checks_ran` (project with `test_cmd` → `["test"]`; a project with none → `[]`); `test_a_reply_only_report_has_no_checks_run`. `test_cli.py`: `test_show_says_checks_were_not_run` (report with `checks_run=[]` prints "NOT RUN" and not "build ok"); `test_show_names_a_check_that_was_not_run` (`["lint"]` → "tests not run"); `test_show_without_checks_run_is_unchanged` (`None` keeps the old line); `test_an_older_stored_report_loads` (JSON without `checks_run`). `test_config.py`: `test_require_checks_defaults_true_and_overrides_per_project`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_validation.py tests/test_policy.py tests/test_orchestrator.py tests/test_cli.py tests/test_config.py -q -k "checks or not_run"`. Expected: FAIL.
- [ ] **Step 3: Implement** the field, `configured_checks`, `report.checks_run = validation.configured_checks(project)` right after `build_report` in `_implement_and_validate`, the policy rule, and the `show` lines (`build` is "not run" unless `lint` or `build` is in `checks_run`; `tests` unless `test` is).
- [ ] **Step 4: Run** the five test files fully, then the whole suite `.venv/bin/pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(validation): say when no checks ran and never auto-deliver on nothing`.

---

### Task 5: Documentation

**Files:**
- Modify: `README.md`

- [ ] **Step 1:** Document `ci_required` and `require_checks` (and the behaviour change for projects without CI), the outage handling and backoff, the evidence source and the `Checks: NOT RUN` line, in the Configuration, Trust ladder and Delivery sections.
- [ ] **Step 2:** Run `.venv/bin/pytest -q`. Expected: all pass.
- [ ] **Step 3: Commit** `docs: P0 reliability changes`.

## Self-review

- **Spec coverage:** decision 1 → Task 1; 2 → Task 2; 3 → Task 3; 4 → Task 4; README → Task 5. P1 is out of scope by the user's word; P2/P3 are in the roadmap document.
- **Types:** `source`, `checks_run`, `ci_required`, `require_checks`, `backoff_seconds`, `is_transient` are spelled the same in every task.
- **Proportion:** tasks name signatures and test names; bodies are left to the implementer.
