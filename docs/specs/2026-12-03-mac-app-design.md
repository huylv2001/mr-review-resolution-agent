# mr-agent for the Mac menu bar (F1: review and decide)

Date: 2026-12-03. Status: draft for approval.

## Why
Deciding on the agent's work means typing `queue`, `show 12`, `approve 12`, `reject 12 --note ...`, remembering IDs and
reading a long diff in a terminal. The user is an iOS developer who lives in a terminal anyway but finds this clumsy and
only learns about new work by polling. A small native app should make "what waits for me, what is it, yes or no" a
click, and tell the user when something new waits.

## Goals (F1)
- A menu bar icon with the number of items waiting for approval or escalated (a dot when the agent is paused).
- A list of those items; selecting one opens a detail window: reviewer comment, plan, checks, reviewer notes,
  violations, policy reasons, diff, draft reply, UI evidence screenshots.
- Buttons: **Approve**, **Reject** (optional note), **Skip** (optional note). Several items can be approved at once.
- A macOS notification when a new item starts waiting.
- Refreshes itself every 30 seconds and on demand.

## Non-goals (F1)
Editing the reply (`approve --edit-reply`), `ui-verify`, `retry`, `implement`, `reply`, `pause/resume`, token usage,
starting or stopping `mr-agent run`, a web UI, Windows/Linux, App Store distribution. They come later (F2).

## Anti-goals
- The app must never become a second brain: it holds no state of its own and never opens the SQLite database.
  Every read and every decision goes through the `mr-agent` CLI, so the agent stays the only writer and every guard,
  policy and audit entry keeps working exactly as from the terminal.
- It must never render untrusted text as anything but plain text (no Markdown, HTML, link following).
- It must never approve, reject or skip without a click on that exact button for that exact item.

## Approaches
1. **Native SwiftUI menu bar app over the CLI with a JSON contract (chosen).** `MenuBarExtra` plus a detail window;
   `mr-agent queue --json` and `mr-agent show ID --json` are the read contract; decisions run the existing commands.
2. Python `rumps` app: quicker, but diffs and images look poor.
3. Local web dashboard: nicest for screenshots, but adds a server, a port and its security surface.

## Design
**Contract (Python side, new).**
- `mr-agent queue --json` → `{"paused": "<reason or empty>", "items": [{id, project_id, mr_iid, state, category, ui_change, reason}]}`.
- `mr-agent show ID --json` → `{id, project_id, mr_iid, discussion_id, state, ui_change, comment: {author, text} | null,
  plan: {kind, category, summary, steps[], files[]} | null, checks: "<the Checks line>" | null, reviewer: {verdict, notes} | null,
  violations[], diff, policy: {action, reasons[]} | null, draft_reply, last_reason, evidence: [{status, platform, tip, older_build,
  summary, images[] (absolute paths), dir}], missing_evidence: [platform], commit: {sha, base} | null}`.
- Every string passes through the same `terminal_safe` and `redact` as the text output. Unknown fields are ignored by the app;
  the app ignores a missing optional field. Adding fields is compatible; renaming one is not.
- Decisions: `mr-agent approve ID...`, `mr-agent reject ID --note TEXT`, `mr-agent skip ID --note TEXT`; the app reads the exit code
  and stdout/stderr and shows the message verbatim.

**App (Swift, new, in `macapp/`).** A Swift package (macOS 14+) with a library target `MrAgentKit` (models, CLI client,
view model; unit-tested with `swift test`) and an executable target `MrAgentBar` (SwiftUI). `scripts/build-mac-app.sh`
wraps the executable in `MrAgentBar.app` (Info.plist with `LSUIElement`, a bundle id for notifications) so it runs as a
menu bar app without a Dock icon; the package also opens in Xcode.
- **Finding the CLI:** a saved path in settings, else the first existing of `/opt/homebrew/bin/mr-agent`, `/usr/local/bin/mr-agent`,
  `~/.local/bin/mr-agent` (what `scripts/install-cli.sh` creates); if none, the window says so and shows that command.
- **Running it:** `Process` with a clean fixed environment (`HOME`, `PATH`), argument arrays only (never a shell string), a 60 s timeout.
  Decisions are serialised: one at a time, buttons disabled while one runs.
- **Refresh:** `queue --json` every 30 s and when the window opens; a changed set of ids that contains an id never seen before
  posts a notification ("!552 needs you: item 29"). The first load after launch notifies nothing.
- **Evidence images:** shown only if the file is under `~/.config/mr-agent/evidence/`.
- **Errors:** a CLI failure never crashes the app: it shows the command's message in a banner and keeps the last good list.

## Decisions I made (not the user's)
Menu bar plus window rather than one big window; SwiftPM plus a bundling script rather than a hand-written Xcode project
(no generator dependency, reviewable text); 30 s polling rather than file watching; no reply editing in F1.

## Residual risks
The app runs unsandboxed (it must run `mr-agent` and read `~/.config/mr-agent`), like the CLI. A malicious reviewer comment is
displayed as plain text only. The JSON contract is a new public surface of the CLI; its tests pin it.
