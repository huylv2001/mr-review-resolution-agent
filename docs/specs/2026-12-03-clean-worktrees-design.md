# Cleaning finished worktrees (ask first)

Date: 2026-12-03. Status: draft for approval. Decision by the user: **ask before deleting, with an approve button.**

## Why
`cleanup_closed` already removes the worktree of an MR that GitLab reports merged or closed. A worktree stays when its
MR is still open but every item of it is finished (DONE / REJECTED / SKIPPED / FAILED), and when it has no item at all
(orphan). On the user's machine `~/.config/mr-agent/worktrees` is 942 MB, ~418 MB of it from MRs whose items are all
finished. Nothing tells the user, and nothing lets them clear it.

## Goals
- A scan finds the candidates: worktrees under `<home>/worktrees/<project>-<iid>` whose items are all terminal, or that have
  no item. Each reports its size and whether deleting it is safe.
- The agent tells the user once per new set of candidates ("2 finished MR worktrees, 418 MB, can be deleted").
- The user approves: `mr-agent clean` asks per worktree (interactive), `mr-agent clean --yes ID...` deletes the named ones, and
  the Mac app has a **Cleanup** tab with a Delete button per row (and a Delete all safe). Clicking a notification opens that tab.

## Non-goals
Deleting automatically; UI build caches (`ui-build*`) and evidence (they have their own retention); the worktree of an MR with
any non-terminal item (including DELIVERED / AWAITING_CI); changing `cleanup_closed`.

## Anti-goals
Never delete a worktree that holds work that exists nowhere else: uncommitted changes or commits not on any remote ref are
reported `safe: false` and are not deletable by `--yes` or the app (the user can resolve them by hand). Never delete without an
explicit approval for that worktree. Never follow a path that is not a direct child of `<home>/worktrees` (no symlink or `..`).

## Approaches
1. **Scan + notify + explicit approve in CLI and app (chosen).** 2. Auto-delete finished worktrees and just report: rejected by
the user. 3. A macOS notification with action buttons only: needs the app running and cannot show sizes or safety.

## Design
- `clean.py`: `candidates(store, cfg, home) -> list[Candidate]` (`id` = dir name, `project_id`, `mr_iid`, `kind` finished|orphan,
  `bytes`, `states` {state: n}, `safe`, `reason`); `delete(store, cfg, home, id)` re-checks everything at delete time, removes the
  worktree with `git worktree remove --force` + `prune` from the project's repo and deletes the local MR branch it was on.
  An orphan whose project is not configured is reported but not deletable (`safe: false`, "project not configured").
- CLI: `clean` (list, then ask per worktree), `clean --json` (list only), `clean --yes ID...` (delete those, `@locked`, exit 1 if any
  refused); output of the others unchanged.
- Agent: after `cleanup_closed` each pass, `announce_cleanup`: when the safe candidate ids differ from the last announced set
  (flag `cleanup_announced`), notify once (the flag is written after the notification, so a failed one is retried). An empty set
  resets the flag. The scan runs at most every 30 minutes (flag `cleanup_scanned_at`).
- App: `CLIClient.clean()` / `clean(ids:)`, a `CleanupModel` (refresh with the other polls, serialised deletes, banner on refusal),
  a Cleanup tab polled about every 5 minutes. The app sends no notification of its own (the agent announces). The refresh button
  runs `clean --json --fetch`; "Delete all safe" deletes exactly the ids shown in its confirmation.

## Decisions I made
Size is `du`-style recursive file size. Safe means: `git status --porcelain --untracked-files=all` empty, HEAD on branch
`mr-agent/<id>`, and both HEAD and that branch have 0 commits `--not --remotes`. Delivery pushes by URL, so tracking refs lag:
`clean` (interactive, `--yes`) and `--json --fetch` run `git fetch origin` per project first; a failed fetch keeps worktrees unsafe; the local branch is deleted with the worktree (as `remove_worktree` does today); ids are directory names.

## Risks
A stale scan: delete re-checks state and safety, so a worktree that became active again is refused. `git worktree remove --force`
discards ignored files (build products), which is the point.
