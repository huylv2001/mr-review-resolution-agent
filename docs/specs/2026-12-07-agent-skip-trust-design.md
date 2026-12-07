# Agent skip under the trust ladder — design

Date: 2026-12-07 · Status: chosen in conversation (option C), awaiting go-ahead to implement

## Why

Commit 3ddc044 lets the resolution agent skip a comment itself (`plan.kind == "skip"`). With `skip_notices = true` the
reason it wrote is posted on the thread and the thread is resolved, with nobody approving. That contradicts two rules:

- the skip-notices spec (2026-12-01): "Non-goals: no model-written text";
- the main spec's anti-goal: the agent posts something to GitLab that the user has not approved.

Notices and `auto_rebase` are the only egress that bypasses `policy.decide`. This change closes the notice half for
model-written text. (`auto_rebase` writes no text and is out of scope.)

## What

A skip that would be posted is a **reply-only item in a new trust category `skip`**, decided by `policy.decide` like any
other item.

| `skip_notices` | Today | After |
|---|---|---|
| off | item `SKIPPED`, nothing posted | unchanged (no egress, nothing to approve) |
| on, trust level < 2 | reason posted and thread resolved at once | item `AWAITING_APPROVAL` with the reason as the draft reply; approving posts it and resolves the thread |
| on, trust level >= 2 | same | `auto_deliver` (audited `auto_deliver`, evidence `source="auto"`) |

An invalid reason (shorter than 20 characters, reply violations, a secret) still escalates as `unclear` (unchanged).

## How

- `Category.skip`; `policy.trust_category` returns it when `plan.kind == "skip"`; `_plan` forces `item.category` and
  `plan.category` to it, whatever the model answered.
- `policy.decide`: kind `skip` with a clean report is `require_approval` below level 2, `auto_deliver` from level 2.
  It never reaches code-change rules (no diff).
- The delivery path is the existing reply-only one: `approve(...)` then `_reply_only_step` (reply once, resolve, `DONE`).
  Its guards apply: `mr_guard`, `reply_per_day`, `reply_hash`, secret scan.
- `agent_skipped` is no longer queued in `notices`; `notice_text("agent_skipped", ...)` only builds the draft.
- Trust: a skip approved unchanged is evidence; an edited reason demotes (`edited`); a reviewer reopening the thread
  demotes (`reopened`, via the existing `_on_reopened`). Promotion thresholds are the standard ones, minus the CI-rate
  requirement (a reply has no CI), as for `answer_question`.

## Non-goals

`auto_rebase`; the user-driven `skip` / `reject` commands (their notices are fixed text or the user's own note).

## Open question (decide in T3)

`mr-agent reject` on an `AWAITING_APPROVAL` agent-skip item currently posts the `rejected` notice and resolves the thread,
which is the opposite of what the user means ("do not skip this"). Proposed: rejecting a proposed skip demotes `skip`
(`diff_rejected`-style) and moves the item to `ESCALATED` as `unclear`, so `implement` stays available.
