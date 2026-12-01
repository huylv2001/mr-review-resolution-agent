# Auto-rebase — design (small change)

Status: draft for approval · 2026-12-01

## Intent
When GitLab says an MR of the user needs a rebase, mr-agent rebases it, so the MR stays mergeable without the user
doing it by hand. The user asked for this explicitly ("if the MR needs a rebase, rebase it").

## Goals / non-goals / anti-goals
- Goal: a needs-rebase MR (GitLab `detailed_merge_status == "need_rebase"`) is rebased through GitLab's own
  rebase API (`PUT /projects/:id/merge_requests/:iid/rebase`). No local force-push, no history rewriting by mr-agent.
- Non-goal: resolving conflicts. An MR with conflicts is never touched; the user gets one notification.
- Non-goal: choosing a merge strategy or rebasing onto anything other than the MR's target branch.
- Anti-goal: rebasing under an item and silently throwing its work away (see "When").
- Anti-goal: touching MRs that are not the owner's, forks, or protected/default source branches (the same
  `_mr_guard` the delivery uses).

## When (the key decision)
A rebase rewrites the remote branch, so any item that holds work on top of the old head is re-planned from scratch
(`remote_moved` / `stack_reset`), which costs money and approvals. Therefore an MR is rebased only when **none of its
items holds work**: no item in IMPLEMENTING, VALIDATING, AWAITING_APPROVAL, APPROVED, DELIVERED or AWAITING_CI. Items
that are NEW/TRIAGED/PLANNED, ESCALATED or terminal do not block it. If the MR needs a rebase but is busy, the agent
waits and records one `rebase_deferred` audit event per (MR, head sha), and rebases on a later pass.

## How
- `MergeRequest` gains `merge_status: str = ""` (from `detailed_merge_status`, empty if absent).
- `GitLabClient.rebase(project_id, iid) -> None`; REST: `PUT .../rebase`; GitLab answers 202 and rebases
  asynchronously. The Fake records the call and sets the MR to mergeable.
- `orchestrator.maybe_rebase(ctx, mr)` runs once per open MR in each pass, after `process_mr`:
  skip unless `cfg.auto_rebase`, not paused, and not within 10 minutes of the last `rebase` event of that MR;
  apply `_mr_guard`; `detailed_merge_status == "conflict"` or `has_conflicts` → one notification per head sha and no
  rebase; `need_rebase` and idle → call `gl.rebase`, audit `rebase` `{project, mr, head}`, count it in
  `push_per_hour`.
- Config: `auto_rebase: bool = False` (global). The user's own config sets it to `true`.
- Failure: any error (for example 403 no permission) is audited as `error` and notified once; never stops the pass.

## Testing
Fake-GitLab orchestrator tests: rebases an idle needs-rebase MR once (not again within 10 min); does nothing when an
item holds work (and records `rebase_deferred` once), when `auto_rebase` is off, when paused, when the MR is not the
owner's, or on a protected branch; conflict notifies once and does not rebase; a rebase error is audited and does not
stop the pass. REST tests: `detailed_merge_status` is parsed; `rebase` sends `PUT` to the right path.
