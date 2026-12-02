# mr-agent for the Mac menu bar (F1: review, control, setup)

Date: 2026-12-03. Status: approved scope ("keep everything in F1"), mockup `docs/mockups/mac-app.html`.

## Why
Using the agent means typing `queue`, `show 12`, `approve 12`, `reject 12 --note ...`, `run`, `pause`, editing
`config.toml` by hand, and remembering IDs. The user lives in a terminal but finds this clumsy and learns about new
work only by polling. A small native app makes "what waits for me, what is it, yes or no" a click, runs the agent,
and edits the settings, and it tells the user when something new waits.

## Goals
- Menu bar icon with the count of items waiting (approval or escalated), a dot when paused; popover list.
- **Review tab:** list, detail (comment, plan, checks, reviewer notes, violations, policy, diff, draft reply, UI
  evidence images) and the actions Approve (several at once), Approve with an edited reply, Reject (note), Skip (note),
  Implement (escalated suggestions), Retry (guidance), ui-verify (platform). A command box that accepts the same
  commands as text. macOS notifications for new items.
- **Agent tab:** status (running, paused and why, pid), Start, Stop, Pause, Resume, tokens today against the limit,
  recent activity.
- **Setup tab:** GitLab URL and a connection test, projects (add and edit: id, local path, build/test/lint commands,
  CI required, UI verify per platform), limits, poll interval, only-own-MRs, notices; app options (CLI path, refresh
  interval, notification kinds); checklist of first-time steps.
- **Commands tab:** a cheat sheet of the CLI commands and the app control that does the same.
- Everything in English (macOS UI).

## Non-goals
Deleting a project, editing policy globs or per-role models, the GitLab token (the user runs `mr-agent setup` in
Terminal), Windows/Linux, App Store, a web UI, real devices.

## Anti-goals
- The app is never a second brain: no state of its own, never opens SQLite or writes `config.toml` itself. Every read
  and every change goes through the `mr-agent` CLI, so the agent stays the only writer and every guard, policy,
  lock and audit entry works exactly as from the terminal.
- It never renders untrusted text as anything but plain text, and never loads an image from outside the evidence folder.
- It never decides for the user: a decision runs only for the one item whose button was clicked.
- It never handles secrets: no GitLab token or API key passes through the app.

## Approaches
1. **Native SwiftUI menu bar app over a JSON CLI contract (chosen).** 2. Python `rumps`: quicker, poor diff/image UI.
3. Local web dashboard: a server, a port and a security surface for one user.

## CLI contract (Python, new; the app's only interface)
All JSON goes to stdout; every string passes `terminal_safe` then `redact`. Errors: exit 1, message on stderr.
- `queue --json` → `{"paused": str, "items": [{id, project_id, mr_iid, state, category|null, ui_change, reason}]}`.
- `show ID --json` → `{id, project_id, mr_iid, discussion_id, state, ui_change, comment: {author, text}|null,
  plan: {kind, category, summary, steps[], files[]}|null, checks: str|null, reviewer: {verdict, notes}|null,
  violations[], diff: str|null, policy: {action, reasons[]}|null, draft_reply: str|null, last_reason,
  evidence: [{status, platform, tip, older_build, summary, images[], dir}], missing_evidence: [platform],
  commit: {sha, base}|null, actions: [str]}` where `actions` lists what the item's state allows (approve, reject,
  skip, implement, retry, ui_verify) so the app never guesses state rules.
- `status --json` → `{running: bool, pid: int|null, paused: str, tokens_today, tokens_per_day, recent: [{ts, item, mr_iid, reason}]}`.
- `start` (detached `run`, log in `<home>/agent.log`, refuses if running), `stop` (SIGINT to the recorded pid, only if
  it is a mr-agent process), `run` records `<home>/agent.pid` and removes it on exit.
- `approve ID --reply-file FILE` (the edited reply, same checks as `--edit-reply`, replaces $EDITOR for the app).
- `config show --json` → the editable subset (below); `config apply` reads the same shape from stdin, merges it onto
  the current config (unknown and non-editable settings are kept), validates, backs up to `config.toml.bak-<ts>`, saves.
  Editable: `gitlab_url, poll_seconds, only_own_mrs, skip_notices, auto_rebase, limits{push_per_hour, reply_per_day,
  tokens_per_day, tokens_per_call}`, `projects{ID: {local_path, build_cmd, test_cmd, lint_cmd, ci_required,
  ui_verify{enabled, auto, ios{app_id, device, build_cmd, app_path}, android{app_id, device, build_cmd, app_path, image}}}}`.
- `doctor --json` → `{checks: [{name, ok, detail}]}`: config loads, GitLab token present, GitLab reachable (as which
  user), every project path is a git repo, sandbox support.
- Existing commands the app also runs: `reject ID --note`, `skip ID --note`, `implement ID`, `retry ID --guidance`,
  `pause`, `resume`, `ui-verify MR --platform P --item ID`.
Adding JSON fields is compatible; renaming or removing one is not; tests pin the shape.

## App (Swift, `macapp/`)
Swift package (macOS 14+): library `MrAgentKit` (models, `CLIClient`, `ReviewModel`/`AgentModel`/`SetupModel`;
unit-tested with `swift test` against scripted runners and fixtures captured from the real CLI) and executable
`MrAgentBar` (SwiftUI `MenuBarExtra` + window). `scripts/build-mac-app.sh` wraps it into `MrAgentBar.app`
(`LSUIElement`, ad-hoc signed). Finding the CLI: saved path, else `/opt/homebrew/bin/mr-agent`, `/usr/local/bin/mr-agent`,
`~/.local/bin/mr-agent`. Running it: `Process`, argument arrays only, fixed environment (`HOME`, `PATH`, `MR_AGENT_HOME`
when set, plus `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN` if the app itself has them, forwarded to the CLI only; the app never asks for or stores a key), 60 s timeout (`ui-verify` is a long build: 4 h timeout, runs beside other decisions, its output appears in the log when it ends, not streamed). Decisions are serialised.
Refresh every 30 s; a never-seen id after the first load notifies once. A CLI failure shows a banner and keeps the last
good state.

## Decisions I made (not the user's)
SwiftPM + a bundling script instead of a hand-written Xcode project; polling instead of file watching; the
`actions` list in `show --json`; `start/stop` as CLI commands (not app-side process juggling); `config apply` as a
whole-document merge with no project deletion; "Change token" opens Terminal with `mr-agent setup`.

## Residual risks
Unsandboxed, like the CLI. `config apply` can change `build_cmd`/`lint_cmd`, which the agent later runs: that is the
user's own trust boundary (same as editing the file) and is shown in a diff-style confirmation before saving.
`stop` sends SIGINT mid-pass: the run loop already handles it. The JSON contract is a new public surface.

## Known limits (from the final review, deferred)
`actions` may offer ui_verify when a project has none configured and approve when the worktree is missing (the CLI then says so); `status --json` lacks `mr_iid`; `config apply` rewrites the whole file (comments lost, symlink replaced, backups never pruned); start/stop have no lock against a simultaneous double start; `--reply-file` is unbounded; a bulk approve's partial-failure summary is dropped from the log.
