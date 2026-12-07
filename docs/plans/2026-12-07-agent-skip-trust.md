# Agent skip under the trust ladder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** A model-written skip reason is posted only after approval, or automatically once the `skip` category earns trust level 2.
**Architecture:** new `Category.skip`; `policy.decide` rule; `_agent_skip` routes through the existing reply-only path; trust and delivery unchanged.
**Tech Stack:** Python 3.14 / pytest.
**Spec:** `docs/specs/2026-12-07-agent-skip-trust-design.md`

## Global Constraints
`skip_notices` off behaves exactly as today; an invalid reason still escalates as `unclear`; the decision lives in `policy.decide`, not in a prompt; no new GitLab call path (reuse `_reply_only_step`); `agent_skipped` rows are no longer written to `notices`; existing test names for user `skip`/`reject` notices pass unchanged.

## Review Focus
1. A `skip` plan can never reach code-change rules or produce a commit (T1). 2. With `skip_notices` on, nothing is posted or resolved before approval at level < 2 (T2). 3. The model cannot pick the trust category: `skip` is forced (T2). 4. Rejecting a proposed skip never posts a notice or resolves the thread (T3).

### Task 1: category, policy rule, trust exemption
**Files:** Modify `src/mr_agent/models.py`, `src/mr_agent/policy.py`, `src/mr_agent/trust.py`, `src/mr_agent/agents/prompts.py` (only if the plan schema enumerates `Category`: `skip` must not be offered as a model answer); Test `tests/test_policy.py`, `tests/test_trust.py`.
**Interfaces:** `Category.skip`; `trust_category(plan)` returns it for kind `skip`; `eligibility` skips the CI-rate requirement for `skip`.
- [ ] Failing tests: kind `skip` at L1 -> `require_approval`; at L2 -> `auto_deliver`; with violations or reviewer verdict problems -> `escalate`; a `skip` plan with a code category and files is `escalate` (inconsistent); `skip` is promotable to L2 with 20 approved-unchanged tasks over 3 MRs and no CI data; the plan JSON schema does not list `skip` as a category.
- [ ] Implement; `pytest tests/test_policy.py tests/test_trust.py -q` -> PASS. Commit `feat: skip is a trust category decided by policy.decide`.

### Task 2: route the agent skip through the reply-only path
**Files:** Modify `src/mr_agent/orchestrator.py` (`_plan`, `_agent_skip`); Test `tests/test_orchestrator.py` (replace the tests added in 868fe08), `tests/test_notices.py`, `tests/test_e2e_fake.py`.
**Interfaces:** with `skip_notices` on and a valid reason: `plan.draft_reply = notice_text("agent_skipped", reason)`, `item.category = plan.category = Category.skip`, state `PLANNED`, then the existing reply-only flow. With `skip_notices` off: `SKIPPED` as before.
- [ ] Failing tests: L1 -> `AWAITING_APPROVAL`, no `gl.reply`, no `gl.resolve`, no `notices` row; `approve` then the next pass -> one reply, thread resolved, `DONE`, trust evidence recorded; L2 -> delivered in one pass with an `auto_deliver` audit event and evidence `source="auto"`; edited reason -> demotes `skip`; `skip_notices` off -> `SKIPPED`, audit `agent_skipped`, nothing posted; short reason / @mention / secret -> `ESCALATED` as `unclear` (as today); the model answering `category: "rename_typo"` with kind `skip` still ends up as `skip`; a reviewer reopening the DONE thread demotes `skip`.
- [ ] Implement; `pytest -q` -> PASS. Commit `feat: an agent skip is approved or earned, never posted on its own`.

### Task 3: reject of a proposed skip, docs
**Files:** Modify `src/mr_agent/cli.py` (`reject`), `docs/specs/2026-12-01-skip-notices-design.md`, `README.md`; Test `tests/test_cli.py`.
**Interfaces:** `reject ID` on an `AWAITING_APPROVAL` item whose plan kind is `skip`: demote `skip` (`diff_rejected`), move to `ESCALATED` with kind `unclear`, queue no notice.
- [ ] Failing tests: `reject` of a proposed skip posts and resolves nothing, item `ESCALATED`, `skip` demoted one level, `implement ID` is accepted afterwards; `reject` of every other item behaves as before.
- [ ] Implement; fix the skip-notices spec table (an agent skip needs approval or trust L2; "no model-written text" now reads "model-written text only through the trust ladder") and the README line from 3ddc044; `pytest -q` -> PASS. Commit `feat: rejecting a proposed skip sends it back to a person; docs`.
