# MR Review Resolution Agent

`mr-agent` is a local CLI that watches your GitLab merge requests, picks up **unresolved review
comments**, plans and implements a fix in an isolated git worktree, verifies it independently, and,
after **you** approve it, pushes the commit, waits for CI to go green, replies in the thread and
resolves it. Then it goes back to watching for new feedback.

Design: [docs/specs/2026-12-01-mr-review-resolution-agent-design.md](docs/specs/2026-12-01-mr-review-resolution-agent-design.md).
Implementation plan: [docs/plans/2026-12-01-mr-review-resolution-agent.md](docs/plans/2026-12-01-mr-review-resolution-agent.md).

> **Autonomy is earned with evidence, per kind of work, and you always decide when it grows.**
> Every delivery waits for your approval until you promote a category yourself.

> **Status: work in progress — not ready for production use.** All components are built and tested
> offline (fake GitLab, fake model), but a final review found issues that are only partly fixed and the
> agent has never been run against real GitLab or a real model. See [Project status](#project-status)
> before using it.

## How it works

```
scheduler (poll) -> collector (threads + reviewer trust filter) -> Resolution Agent (read-only: plan + draft reply)
  -> Poteto / coding subagent (edits the worktree) + tester subagent (read-only)
  -> independent validation in Python (build/test/lint, diff checks) -> policy engine
  -> you (CLI approval) -> delivery (push -> wait for CI -> reply -> resolve)
```

| Role | Responsibility | Can edit code? |
|---|---|---|
| Resolution Agent | Reads the comment, diff and surrounding code; classifies it; writes a plan and a draft reply | No (`Read`, `Grep`, `Glob` only) |
| Poteto + coding subagent | Implements the plan in the MR's worktree | Yes |
| Tester subagent | Checks that the diff resolves the comment | No (`Edit`/`Write` disallowed) |
| Orchestrator, policy, delivery | Decide whether anything may be delivered, in Python, never in a prompt | n/a |

Claude runs through the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk). Everything else
(scheduler, state machine, policy, guards, delivery) is plain tested Python.

### Comment classification

| Kind | What happens |
|---|---|
| `code_change` | plan, implement, validate, policy, approval, delivery |
| `question` | a draft answer is prepared, no code change; goes through approval |
| `optional_suggestion` | escalated to you: `implement` it, `reply` instead, or `skip` |
| `unclear` | escalated to you; the agent never asks the reviewer by itself |
| `skip` | the agent read the comment and the code and sees nothing to do. Without `skip_notices` the item is `SKIPPED` and nothing is posted. With it, its reason is a draft reply in the `skip` trust category: it waits for your approval, and is posted and resolved on its own only once `skip` reaches trust level 2 |

### Item states

```
NEW -> TRIAGED -> PLANNED -> IMPLEMENTING -> VALIDATING -> AWAITING_APPROVAL -> APPROVED
    -> DELIVERED -> AWAITING_CI -> DONE
other states: ESCALATED, REJECTED, SKIPPED, FAILED   (DONE, REJECTED, SKIPPED, FAILED are final)
```

- One work item per review thread (and per new reviewer note). Every transition is written to an
  append-only audit log in SQLite.
- After a restart the agent resumes from the saved state; delivery steps are idempotent.
- A new note from a trusted reviewer supersedes pending work for that thread.
- The threads of one MR are processed sequentially in one worktree, one commit per thread.
- The worktree for an MR lives in `<home>/worktrees/<project_id>-<mr_iid>` (branch
  `mr-agent/<project_id>-<mr_iid>`), never in your own clone's working tree.

## Install

Requirements: macOS (the token lives in the Keychain), Python >= 3.11, a GitLab Personal Access Token
(`api` scope; see the recommendation under [Residual risks](#residual-risks)), and Claude credentials
usable by the Claude Agent SDK. The `pstack` Claude Code plugin is optional: when found under
`~/.claude/plugins/cache`, it supplies the Poteto methodology.

```bash
git clone https://github.com/huylv2001/mr-review-resolution-agent.git
cd mr-review-resolution-agent
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'     # installs the `mr-agent` command into .venv/bin
```

### Run `mr-agent` from anywhere (no virtualenv to activate)

The command lives in `.venv/bin`, so out of the box you would have to type its full path or activate the virtualenv in
every terminal. One command puts it on your `PATH`:

```bash
scripts/install-cli.sh
```

It creates a symlink named `mr-agent` in a folder that is already on your `PATH` (`/opt/homebrew/bin`, `/usr/local/bin` or
`~/.local/bin`) pointing at this checkout's `.venv/bin/mr-agent`. Open a new terminal and type `mr-agent --help` in any
folder. It is safe to run again, never overwrites a real file, and tells you what to add to `PATH` if the folder it had to
pick is not on it. Remove it with `scripts/install-cli.sh --uninstall`.

Things to know:

- The code still runs from this checkout, so `git pull` updates it. **Do not move or delete the checkout or its `.venv`**
  (the link would break; re-run the script if you do).
- The manual equivalent is `ln -s "$PWD/.venv/bin/mr-agent" /opt/homebrew/bin/mr-agent`.
- The `/mr-review` skill (`scripts/install-skill.sh`) works either way: it uses `mr-agent` from the `PATH` and falls back to
  the venv path it recorded.
- Commands that start `mr-agent` by themselves (the auto UI verification) use the same Python as the running agent, so they
  do not depend on the link.

## First run: `mr-agent setup`

`mr-agent run` starts `setup` for you when no config exists. `mr-agent setup` asks for:

1. GitLab base URL (default `https://gitlab.com`).
2. Personal Access Token (hidden input). It is verified against GitLab and stored in the macOS Keychain,
   never in a file.
3. Extra project IDs to monitor (comma-separated, blank for none) and, for each, the local clone path.

It writes `config.toml` with `only_own_mrs = true` (only MRs you authored). Build, test and lint commands
are optional and set per project by editing the file (see [Configuration](#configuration)).

## Run

```bash
mr-agent run                 # poll every poll_seconds (default 300) until stopped
mr-agent run --once          # a single pass
```

You get a macOS notification when something needs you (approval, escalation, auth failure).
A rejected token ends the pass and asks you to run `mr-agent setup`; with no token in the Keychain `run`
tells you the same and exits.

### Offline trial run

No GitLab, network or token needed for GitLab itself: a JSON fixture plays the server and a bare git
repository plays the remote. (The agent still calls Claude.)

```bash
# 1. a bare remote with `main` and `feature/x`, as the fixture describes
mkdir /tmp/demo && cd /tmp/demo
git init -q --bare -b main remote.git && git clone -q remote.git seed && cd seed
git checkout -q -b main
printf 'def add(a, b):\n    return a + b\n' > calc.py
git add . && git commit -qm init && git push -q origin main
git checkout -q -b feature/x && git push -q origin feature/x && cd ..

# 2. one pass against the fixture, with a throw-away home
export MR_AGENT_HOME=/tmp/demo/home
mr-agent run --once --fake tests/fixtures/sample_mr.json --remote /tmp/demo/remote.git
mr-agent queue
```

With `--fake`, `--remote` is required, setup is never started, nothing is stored in the Keychain, and
(unless your config already lists that project) a clone of the remote is made in
`$MR_AGENT_HOME/fake-clone`. The fixture lives in `tests/fixtures/sample_mr.json`
(run the command from the repository root or give the full path).

## Approving work

While something waits for you, nothing touches GitLab: the branch, patch and draft reply stay local.

**A typical day.**

1. Leave `mr-agent run` going in a terminal tab. It watches your MRs, plans and implements each review thread, and
   (with `auto_rebase = true`) keeps idle MRs rebased.
2. Open a Claude Code session and type `/mr-review` (or run `mr-agent queue`): you get one card per item with the diff,
   the checks and the draft reply.
3. Approve what is right: `mr-agent approve 12 13`, or `/mr-review approve 12 13`. Items that change the UI need your
   eye first (optionally `mr-agent ui-verify <MR>` for screenshots). Use `reply`, `reject`, `retry` or `skip` for the
   rest.
4. The next pass of `run` pushes the approved commits, waits for CI and posts the replies.
5. From time to time run `mr-agent cost` and tune the models and filters in [Keeping costs down](#keeping-costs-down).

| Command | What it does |
|---|---|
| `mr-agent queue` | Items awaiting approval or escalated: id, MR, state, category, reason. Items touching UI are flagged `⚠ UI change — needs visual check` |
| `mr-agent show ID` | Reviewer comment, plan, checks, reviewer notes, violations, diff, policy reasons, draft reply, commit |
| `mr-agent approve ID... [--edit-reply]` | Approve the validated commit and reply of one or more items (`mr-agent approve 4 5 6`; one that cannot be approved is reported and skipped, the rest go through). `--edit-reply` opens `$EDITOR` and takes a single ID. Only for `AWAITING_APPROVAL` |
| `mr-agent reject ID [--note TEXT]` | Reject (final), drop its unpushed commit, demote the category one trust level. With `skip_notices` the note is posted on the thread and the thread resolved. Rejecting an agent's proposed skip posts nothing: the item is escalated and `skip` is demoted |
| `mr-agent retry ID --guidance TEXT` | Plan again from `TRIAGED` with your hint (attempts reset to 0); drops its unpushed commit |
| `mr-agent implement ID` | For an escalated `optional_suggestion` or `unclear` item: treat it as a `code_change` |
| `mr-agent reply ID` | Answer in the thread and resolve it without code changes; opens `$EDITOR` on the reply |
| `mr-agent skip ID [--note TEXT]` | Leave the thread to humans (final); drops its unpushed commit. With `skip_notices` the note (or a default reason) is posted and the thread **resolved** |
| `mr-agent pause` / `mr-agent resume` | Emergency brake; `resume` also clears a pause set by a usage limit |
| `mr-agent trust` / `mr-agent trust promote CATEGORY` | See [Trust ladder](#trust-ladder) |
| `mr-agent audit [--limit N]` | Newest audit entries first (default 50), known secrets redacted |
| `mr-agent cost [--days N]` | Where the tokens went: calls and tokens (with a dollar estimate) by role and model, failed or capped calls, the most expensive items, today against the daily token limit. See [Keeping costs down](#keeping-costs-down) |
| `mr-agent ui-verify MR [--platform ios\|android] [--item ID] [--project ID] [--purge]` | Optional: build the MR's tip once and photograph the screen of each UI item that waits for approval. Slow and costs money; see [UI verification](#ui-verification-optional) |

Notes:

- `approve`, `reply`, `reject` and the others **never push or post**. Approval records the commit and the
  reply you approved; the next pass of `mr-agent run` delivers it. The CLI prints
  "will be delivered on the next pass".
- `approve` of a code item needs its worktree. If it is gone, run `mr-agent run --once` to recreate it.
- If the reply text you saved in the editor equals the draft, the approval counts as "unchanged" trust
  evidence; any edit counts as changed.
- `reject`, `skip` and `retry` of an item with an unpushed commit **reset the MR worktree to that item's
  base commit**. This discards the item and every unpushed commit stacked above it; nothing is rebased, so
  no unapproved commit can ride along with a later push. Later unpushed items of the same MR that had a
  commit (or were mid-implementation, or escalated with a commit) go back to `TRIAGED` with reason
  `stack_reset` and are planned again from scratch. Pushed items are never touched. `retry` refuses
  items that are already pushed.
- Mutating commands (`approve`, `reply`, `reject`, `retry`, `skip`, `implement`, `trust promote`) take a
  lock (`<home>/run.lock`) that `mr-agent run` also holds during each pass. If a pass is running, the
  command waits up to 30 s, then fails with "the agent is mid-pass, try again". `pause` and `resume` never
  wait: they flip a flag that the running pass checks before every item and delivery step. Read-only
  commands (`queue`, `show`, `trust`, `audit`) never wait.
- `show` prints the reviewer's original comment (stored with the item, shown as untrusted text), the plan, checks, diff and draft reply.
  All output of `show`, `queue` and `audit` has ANSI escapes and control characters stripped and known
  secrets (the GitLab token, model credentials) redacted.

### Use it from Claude Code (`/mr-review`)

The repo ships a Claude Code skill, `.claude/skills/mr-review/`. It lists the queue, summarizes every item (diff,
checks, draft reply) with a recommendation, and runs `approve`, `reject`, `skip`, ... only when you name the
action and the item.

**Install (once, any project).** After the [Install](#install) steps above:

```bash
scripts/install-skill.sh
```

It copies the skill to `~/.claude/skills/mr-review` and records the path of this checkout's `mr-agent`, so the
command works from any folder. Then open a new Claude Code session and type `/mr-review`. Inside this repo the
skill is also available without installing.

**Update.** Pull and run the script again; it overwrites the installed copy.

```bash
git pull && .venv/bin/pip install -e '.[dev]' && scripts/install-skill.sh
```

**Uninstall:** `rm -r ~/.claude/skills/mr-review`.

Use it: `/mr-review` (queue), `/mr-review show 12`, `/mr-review approve 12`, `/mr-review approve 12 13 14`, `/mr-review approve all` (leaves out UI changes and escalated items), `/mr-review reject 12`,
`/mr-review retry 12 "keep the old signature"`, `/mr-review pause`. Keep the checkout in a permanent folder:
the installed skill points at it. `mr-agent run` (the poller) and anything that opens `$EDITOR`
(`approve --edit-reply`, `reply`) still run in a normal terminal.

## Keeping costs down

Budgets are counted in **tokens** (input + output + cache creation; cache reads are not counted unless you set
`limits.count_cache_reads = true`), not dollars: a subscription has no per-call price, and tokens are what you can
actually cap. Dollars appear only as an estimate next to the tokens.

`mr-agent cost [--days N]` shows where the tokens went (every agent call is logged with its role, model, tokens and
estimated cost): totals by role and model, the calls that failed or hit their cap (charged only the tokens they had
streamed), the most expensive items, and today's tokens against the daily limit. Use it before tuning anything.

Three levers, all in `config.toml`:

- **Models per role.** The expensive part is usually the implementation (many turns of reading, editing and running
  checks), while the plan is where the safety decisions are made (is this a code change? a UI change? which category?).
  A common split is a stronger model for planning and a cheaper one for the mechanical edits:
  ```toml
  model = "claude-sonnet-5-5"          # general default, also review and retries
  implement_model = "claude-haiku-5-5"  # first attempt of every implementation
  ```
  With only `implement_model` set, the tester stays on `model` (the reviewer should not be the weaker model) and a
  retry also uses `model`, so a cheap first attempt that fails is redone by the stronger one. Set `plan_model`,
  `review_model` and `retry_model` explicitly to change that. A smaller model is a quality trade-off: look closely at the
  first diffs it produces before you rely on it.
- **Skip comments that are not worth an agent call.** `ignore_authors = ["review-bot"]` drops every comment of a user;
  `skip_patterns = ["(?i)^nit:"]` drops comments whose body matches. Do not filter on a severity label such as `· low]`: a dropped thread is resolved without anyone reading it, and a low-labelled comment can still be a real bug (the agent reads it and escalates the optional ones to you). A skipped comment creates no item and
  costs nothing; it is written once to the audit log as `filtered_comment` (see `mr-agent audit`).
- **Limits.** `max_turns`, `limits.tokens_per_call` (default 600 000) and `limits.tokens_per_day` (default 5 000 000) cap a
  single call and a day. A call that reaches its cap is stopped.
- **Migrating from dollars.** `limits.usd_per_day`, `limits.usd_per_call` and `ui_verify.max_usd` are ignored with a
  warning that names the replacement; set `tokens_per_day`, `tokens_per_call` and `max_tokens` instead.

## Skip notices

A comment the agent does not act on leaves no trace on GitLab by default. With `skip_notices = true` the agent posts a
short reason on the thread, so the reviewer knows it was seen:

| Case | What is posted | Thread resolved? |
|---|---|---|
| a comment dropped by `ignore_authors` or `skip_patterns` | a fixed sentence naming the rule | yes |
| `mr-agent skip ID [--note TEXT]` | your note, or a default reason | yes |
| `mr-agent reject ID [--note TEXT]` | your note, or a default reason | yes |
| the agent skips a comment itself (`skip`) | the agent's own reason, after your approval (or at `skip` trust level 2) | yes, on delivery |
| an optional suggestion or unclear comment that is escalated | "waiting for the MR author to decide" | no (it is still open work) |

Notes:

- It is **off by default**, because it posts to GitLab without a per-comment approval. For skip and reject the approval is
  your own command; for filtered and escalated comments it is the setting itself. Every text is a fixed template plus
  your own note, signed like any reply. The one model-written text is the reason of an agent skip, and it goes through
  the trust ladder (the `skip` category) like any other reply: approval first, automatic only at level 2.
- `skip` now **resolves** the thread, so a reviewer who disagrees has to reopen it.
- Posting happens on the next pass of `mr-agent run`: not while paused, within `limits.reply_per_day` (shared with
  normal replies), only into threads that still exist and are open, and never twice. A note with an `@mention`, a
  deadline promise or a secret is refused when you run `skip` or `reject` (nothing changes), and a text that becomes
  unpostable later is recorded and notified once.
- `mr-agent audit` shows each post as a `reply` entry with a `notice` field.

## Auto-rebase

With `auto_rebase = true`, an MR of yours that GitLab reports as needing a rebase (`need_rebase`) is rebased
through GitLab's own rebase API: mr-agent never rewrites history or force-pushes. A rebase rewrites the branch, so
it only happens when **none of the MR's items holds work** (nothing being implemented, validated, awaiting
approval, approved, pushed or awaiting CI); otherwise it waits and rebases on a later pass. MRs with conflicts are
never touched: you get one notification. It follows the same guard as delivery (your MRs only, no forks, no
protected or default source branch) and counts toward `push_per_hour`. Failures (for example a token without
permission) are audited and notified once. Design: `docs/specs/2026-12-01-auto-rebase-design.md`.

## UI verification (optional)

`mr-agent ui-verify 597` builds the current tip of MR `!597` **once**, installs it on a dedicated iOS simulator or Android emulator
(`mr-agent-<project id>`, never your own devices), and lets a Claude subagent find the screen of each UI item that
waits for approval **by itself** and photograph it. `mr-agent show ID` lists the screenshots and `/mr-review` describes
them. It is evidence only: it never changes an item, a policy decision or a trust level, never uploads images to
GitLab, and you still decide. Off by default; iOS and Android are supported, several platforms per project (web comes later).

Prerequisites: `maestro` 2.11 or newer on `PATH` (the agent drives the device through `maestro mcp`), a `build_cmd` per
platform, and for iOS Xcode; for Android see [Android](#android) below.

```toml
[projects.12345.ui_verify]                    # one block per project; a project without it is never verified
enabled = true
# auto = false          # true: the scheduler starts it by itself (at most one run per MR per 30 minutes)
# build_timeout_s = 3600, timeout_s = 900, max_tokens = 1_000_000, max_steps = 40   # per platform run

[projects.12345.ui_verify.ios]                # one table per platform you want verified
app_id = "com.example.MyApp"                # bundle id of the app
device = "iPhone 17 Pro"                    # simulator device type
build_cmd = '''xcodebuild -scheme MyApp -destination "generic/platform=iOS Simulator" -derivedDataPath "$MR_AGENT_BUILD_DIR" build && rm -rf out && mkdir out && cp -R "$MR_AGENT_BUILD_DIR/Build/Products/Debug-iphonesimulator/MyApp.app" out/'''
app_path = "out/MyApp.app"                  # must end up INSIDE the build copy: copy it there, as above
```

The older flat form (`platform`, `app_id`, `device`, `build_cmd`, `app_path` directly under `[projects.N.ui_verify]`)
still works as a single target; it cannot be mixed with the per-platform tables.

### Android

```toml
[projects.12345.ui_verify.android]
app_id = "com.example.myapp"                # package name
device = "pixel_6"                          # avdmanager device profile
image = "system-images;android-35;google_apis;arm64-v8a"   # an image you have installed
build_cmd = "./gradlew assembleDebug && mkdir -p out && cp app/build/outputs/apk/debug/app-debug.apk out/"
app_path = "out/app-debug.apk"              # INSIDE the build copy, like iOS
```

Needs `maestro` on `PATH` and an Android SDK (`$ANDROID_HOME`, else `~/Library/Android/sdk`) with `platform-tools`,
`emulator` and `cmdline-tools`. mr-agent takes `adb`, `emulator` and `avdmanager` **from that SDK, never from `PATH`**
(Homebrew installs a different SDK that does not see your system images). It downloads nothing: install the image
yourself, `sdkmanager "system-images;android-35;google_apis;arm64-v8a"`; a missing one is reported with that line.
mr-agent creates its own AVD `mr-agent-<project id>`, boots it headless on a port from 5580 to 5680, erases it at every
start and stops it at the end. Your own emulators and physical devices are never used or killed.

`mr-agent ui-verify 597` runs every configured platform one after the other, each with its own budget; add
`--platform android` to run only one. Evidence of a platform never hides missing evidence of the other.

`build_cmd` runs in a detached copy of the commit (never in your MR worktree; `app_path` is looked up inside that copy and may not point outside it, so copy the `.app` there) with `MR_AGENT_SHA`, `MR_AGENT_DEVICE` and
`MR_AGENT_BUILD_DIR` (a persistent per-project cache, so later builds are incremental). Only the build is sandboxed
(no outbound network except localhost, no Keychain, writes only to the copy, temp dirs, caches and the build cache), so
dependencies must already be cached. `max_tokens` is the total token budget of one run (one Android screen took about 25 000 tokens in the spike; raise it
for MRs with several UI items). A call is stopped shortly after it reaches its cap, so the final count can exceed it by a
message or so. The whole `max_tokens` is reserved when the agent session starts and the unused part is refunded when it ends normally, so a failed, timed-out or killed run is charged all of it.

Evidence lives in `~/.config/mr-agent/evidence/<item>/<commit>/<platform>/` (mode `0700`). It is deleted when the MR is merged or
closed, 14 days after the item ends, or at once with `mr-agent ui-verify --purge`.

**Residual risk.** Controlling the simulator needs local daemons and a display, so the device tools run outside the
sandbox. They are mr-agent's own code; the model can only call three Maestro tools (`inspect_screen`, `take_screenshot`
and `run` with an inline flow), and every flow is checked against an allowlist: no scripts (JavaScript has network
access), no `runFlow`, `openLink`, state or keychain commands, no file arguments, no cloud tools. The app under test is
the agent's own change and runs on the simulator with your Mac's network. Through the UI the model can still reach
other apps on that simulator (Safari, Settings) and, with them, the network: `launchApp` is pinned to your app and
`pressKey` is limited to Enter, Backspace and Tab, but edge swipes and links inside the app cannot be blocked. Treat
the simulator as disposable (it is erased before every run) and do not sign in to anything on it. On Android the
emulator also reaches your Mac's loopback services through `10.0.2.2`, and Back can leave the app; the same advice
applies (the AVD is erased at every start).

Smoke checklist before relying on it: run the spike steps in `docs/specs/2026-12-01-ui-verifier-spike.md`; verify one
MR end to end and open the screenshots; break `build_cmd` on purpose (expect `error: build failed`); kill the process
mid-run and run again (the stale run is reaped); `ui-verify --purge`. For Android run the same checks with `--platform android`, plus: stop the Mac's own emulator
(if any) before and after and confirm it is untouched, and that no `qemu`/`emulator` process of ours stays running.

## Mac menu bar app (optional)

A small native app (`macapp/`, SwiftUI, macOS 14+) for people who find the commands clumsy. It lives in the menu bar
with a count of what waits for you, and has five tabs:

- **Review**: the list, every detail (comment, plan, checks, a GitLab-style diff with line numbers, UI screenshots, draft reply) and the buttons Approve
  (several at once), Edit reply & approve, Reject, Skip, Implement, Retry and ui-verify, plus a box that takes the same
  commands as text. macOS notifications announce new items.
- **Agent**: start, stop, pause and resume `mr-agent run`, tokens today against the limit, recent activity.
- **Cleanup**: finished merge requests whose worktree can be deleted, with sizes; each Delete asks first, and a
  worktree with unsaved work is kept. The same from the terminal: `mr-agent clean` (asks per worktree), `clean --json`,
  `clean --yes ID`. The agent announces new candidates once.
- **Setup**: GitLab URL and connection test, projects (id, repository, build/test/lint commands, UI verify per
  platform), limits and app options. Changes are shown first and saved through `mr-agent config apply` (validated, with a
  `config.toml.bak-<time>` backup). The GitLab token is typed in Terminal (`mr-agent setup`), never in the app.
  Under each platform's fields, **Test build command** tries the saved build once on the clone's HEAD (no agent, no tokens)
  and shows whether the app appeared at the app path; from the terminal: `mr-agent ui-verify --test-build --platform ios`
  (`--project ID` when several are monitored; `--json` for tools). The build runs sandboxed without network, so a project
  with Swift packages needs them resolved once into the build cache (`-clonedSourcePackagesDirPath`).
- **Commands**: a cheat sheet of the CLI command behind every button.

The app never opens the database and never writes the config itself: every read and change runs the `mr-agent` CLI
(`queue --json`, `show ID --json`, `status --json`, `config show|apply`, `doctor --json`, `start`, `stop`, `approve
--reply-file`, ...), so the guards, policy, locks and audit log behave exactly as in the terminal.

```bash
scripts/build-mac-app.sh            # builds macapp/build/MrAgentBar.app (needs Xcode's command line tools)
MR_AGENT_SIGN_IDENTITY="Apple Development: Your Name (TEAMID)" scripts/build-mac-app.sh   # stable signature: macOS asks for permissions only once
open macapp/build/MrAgentBar.app    # or copy it to /Applications
```

It finds `mr-agent` at `/opt/homebrew/bin`, `/usr/local/bin` or `~/.local/bin` (see `scripts/install-cli.sh`), or at the
path you set in Setup. Notes: an app started from Finder does not see your shell's environment, so if the agent needs
`ANTHROPIC_API_KEY` from your shell profile, start the agent from Terminal instead of the Agent tab. The app is ad-hoc
signed; the first launch may need right-click > Open. Tests: `cd macapp && swift test` (the JSON fixtures come from the
real CLI: `.venv/bin/python macapp/scripts/make_fixtures.py`).

## Delivery

Done by the next `mr-agent run` pass, in this order, each step idempotent:

1. Checks: MR still open, not a fork MR, source branch neither default nor protected, you are the MR
   author (while `only_own_mrs`), remote branch still at the commit the work was based on.
2. Verifies that the approved commit, diff hash and reply hash are unchanged, then scans commits and
   reply for secrets.
3. Pushes **exactly the approved SHA** as a fast-forward of the source branch (never `HEAD`, never
   force).
4. Waits for the GitLab pipeline of that commit. Only a **successful** pipeline counts as green. Red or
   canceled CI escalates the item and demotes the category; the commit stays on the branch and nothing is
   replied or resolved. If no pipeline appears within a 180 s grace period, or the pipeline was `skipped`,
   there is **no CI result**: with `ci_required = true` (the default) the item is escalated ("no CI result for
   the pushed commit") and nothing is posted; with `ci_required = false` (a project without CI) it is
   delivered, but the evidence stays unknown, never green.
5. Replies (signed `— 🤖 drafted by mr-agent`) and resolves the thread.

Reply-only items (questions, `mr-agent reply`) skip the push and CI steps and write no CI evidence.

If GitLab is unreachable (or answers 5xx) while `mr-agent run` is going, the agent does not stop: it notifies you once
("GitLab is unreachable or failing"), waits longer after each failed pass (`poll_seconds`, doubling, at most 10 minutes),
and notifies you once when it recovers. Any other unexpected error in a pass is contained the same way and written to the
audit log as `error`. `mr-agent run --once` still raises, so a script sees the failure.

## Trust ladder

Autonomy is tracked per category: `rename_typo`, `null_check`, `add_test`, `small_refactor`,
`answer_question`, `other`.

| Level | Meaning |
|---|---|
| L1 (default) | Every delivery waits for your approval |
| L2 | The category may be delivered automatically (only if policy has no other objection) |
| L3 | Like L2, and `answer_question` may be delivered without approval |

Evidence is recorded for every delivered item: approved unchanged or edited, first-try green CI (unknown when
no pipeline ran), thread reopened, commit reverted, and **who approved it**: `human` or `auto`. Only human-approved
items extend a promotion streak. An auto-delivered item that stays clean neither extends nor breaks the streak (nobody
reviewed it), but one that is reopened, reverted or rejected breaks it. `mr-agent trust` shows the AUTO count.

- **L1 to L2:** 20 consecutive approved-unchanged items from at least 3 distinct MRs, no reopen/revert
  within 14 days, first-try green CI rate >= 95 % (not required for `answer_question`: a reply has no CI).
- **L2 to L3:** 50 consecutive items, spanning at least 30 days, same other conditions.
- **Starting at L2 (`autonomy_level = 2`):** every category with no stored level starts at L2 instead of L1, so
  `mr-agent run` delivers it automatically without waiting for 20 approved items. Only a config edit turns this on,
  it accepts 1 or 2 (L3 is still earned per category), and it changes nothing else: ceilings, guards, checks and the
  policy above still apply (`other`, UI changes and `answer_question` still need you). A stored level always wins over
  it, so a demotion (rejection, reopened thread, red CI, revert) puts that category back at L1 until you promote it.
- `mr-agent trust` lists level, streak, MRs, CI rate and what is still missing for each category.
- `mr-agent trust promote CATEGORY` refuses (exit code 1, with the reasons) unless eligible, then asks
  `y/N`. Nothing is ever promoted automatically.
- **Demotion is automatic and immediate** (one level, streak counter reset): a rejection, a reopened
  thread, red CI after push, or a reverted commit.
- **Ceilings:** UI changes (see `ui_signal_auto_lines` for the one exception) and the `other` category always need approval. A plan of kind `question` is
  always judged under `answer_question`, whatever category the agent picked, and needs L3 to be delivered
  without approval. Plans whose kind and category contradict each other (a `code_change` filed under
  `answer_question`, or a `question` under a code category) escalate.

## Policy (what always needs a human)

A validated item is auto-delivered only if every rule allows it; otherwise it needs approval or is
escalated. Escalation happens on: guard violations, reviewer verdict other than "resolves", plan kind
`optional_suggestion`/`unclear`, a touched sensitive path, a diff larger than the limits, or failing
build/test (after retries for flaky or lint-only failures). UI changes, category `other` and any level
below L2 always require your approval.

**The one UI exception (`ui_signal_auto_lines`, off by default).** A UI flag has two sources: a changed file matching
`ui_globs`, and the model's own `ui_signal` on the plan. With `ui_signal_auto_lines = 20` under `[policy]`, an item
flagged *only* by the model (no changed file matches `ui_globs`) is auto-delivered when its category is at L2 or
higher, the diff is at most 20 lines, and every other rule passes (checks, reviewer, guards, `other` still gated). A
file that matches `ui_globs` always needs your visual check. `0` (default) keeps every UI flag gated; it can also be
set per project in `policy_overrides`.

**Checks that did not run are never reported as passing.** If a project has no `lint_cmd`, `build_cmd` or `test_cmd`,
`mr-agent show` prints `Checks: NOT RUN` (and `tests not run` when only some are configured) instead of "build ok", and
with `require_checks = true` (the default) a code change is never auto-delivered, whatever the trust level: nothing
verified it. A project that relies only on CI can opt out with
`policy_overrides = { require_checks = false }`.

## Security model

Review comments are untrusted input and the agent has a shell, so protection is layered. The command
guard is a best-effort policy layer; the controls that matter are the sandbox, the secret scan, and you.

1. **Reviewer trust filter.** Only notes from project members with Developer access (30) or higher, or
   listed in `trusted_reviewers`, drive the agent. Bot notes and your own notes are ignored. Ignored
   notes are audited.
2. **Comments as data.** Comments are passed in a marked untrusted block. Python compares the diff with
   the plan's file list; files outside it escalate.
3. **OS sandbox for the agent's shell** (Agent SDK `sandbox` settings): enabled, no auto-allow, unsandboxed
   commands not allowed, network with no allowed domains, `filesystem.allowWrite` limited to the
   worktree. If the installed SDK cannot express the needed keys, `implement` refuses to run.
4. **Tool guard (`can_use_tool`) with a Bash program allowlist.** A command is allowed only if every
   segment's program is exactly one of: `ls cat head tail wc diff echo printf pwd true mkdir touch cp mv
   rm git pytest make ./gradlew gradle ./mvnw mvn npm yarn pnpm go cargo swift xcodebuild python python3
   cd`, with per-program argument rules (for example `git` only `status diff log show add rm mv restore
   ls-files rev-parse blame`; no `commit` or `stash` — mr-agent makes the item commit itself — and no
   `push`, `remote`, `config`, `reset`, `checkout`).
   Shells, wrappers, `curl`, `wget`, `ssh`, `security`, `find`, `grep`, `sed` and `awk` are all denied.
   File tools may not leave the worktree or touch `.git`. **The allowlist is not configurable yet**;
   extending it means editing `ALLOWED_PROGRAMS` in `src/mr_agent/guards/agent_guard.py`.
5. **Sandboxed independent validation.** The project's `lint_cmd`, `build_cmd` and `test_cmd` run the
   agent's edited code, so they run under macOS `sandbox-exec`: no outbound network except localhost, no
   Keychain service lookup, file writes only inside the worktree, temp directories and common build caches
   (`~/.gradle`, `~/.m2`, `~/.npm`, `~/.cache`, `~/Library/Caches`, `~/.cargo`, `~/go`). Their environment
   drops the model credentials and `SSH_AUTH_SOCK`/`GPG_AGENT_INFO`. If `sandbox-exec` is missing or
   broken, the checks do not run and the item escalates. Builds that need to download dependencies must
   find them in the caches already.
6. **Agent environment.** The GitLab token is never in the agent's environment or prompt. Variables such
   as `GITLAB*`, shell-startup variables and `PYTHON*` are removed, mr-agent's own interpreter directory
   is removed from `PATH`, and git runs with `core.hooksPath=/dev/null` and `core.fsmonitor=false`
   pinned. Only the Python delivery layer can push, and it hands git the token through an askpass
   script that reads it from the environment.
7. **Test-weakening checks.** Removed test files, added skip markers (`@skip`, `@Ignore`, `xit(`,
   `it.skip`, `@pytest.mark.skip`, `XCTSkip`, `@Disabled`) and net-removed assertions escalate.
8. **Secret scan before every push.** The diff of every commit being pushed, commit messages,
   author/committer fields and the reply are checked for: the GitLab token and the agent's model
   credentials (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`) in literal,
   base64, base64 unpadded, base64url (with and without padding), hex (lower and upper), reversed and
   URL-encoded (two variants) forms; token patterns (`glpat-`, `ghp_`, `github_pat_`, `sk-ant-`, AWS
   `AKIA...`, private key blocks); and any run of 32 or more base64-like characters with Shannon entropy
   >= 4.0 ("possible encoded secret"). Merge commits and binary changes escalate. A hit escalates and never
   pushes; messages never echo the secret.
9. **Approved SHA binding.** Approval stores the item's own commit (`approved_sha`, never `HEAD`), the
   hash of the diff `base_sha..approved_sha` and the hash of the final reply. Delivery re-checks that
   the commit is still in the history, the diff and reply hashes match, and the remote has not moved;
   otherwise the item returns to `AWAITING_APPROVAL` or `TRIAGED`. Exactly that SHA is pushed.
10. **Transparent replies.** Every reply ends with `— 🤖 drafted by mr-agent`. Replies with an @mention,
   a deadline promise (`tomorrow`, `next week`, `deadline`) or more than 1500 characters are blocked.
11. **Brakes and quotas.** `mr-agent pause` / `resume`; defaults of 10 pushes per hour, 30 replies per day
    and 5 000 000 tokens per day of model usage (`[limits]`); exceeding one pauses the agent (`resume` to continue).
    Each agent call may use at most `tokens_per_call` (default 600 000) or what is left of the day, whichever is
    smaller, and is stopped when it reaches it; a failed or timed-out call is charged the tokens it had streamed. `mr-agent run` checks the agent
    sandbox once at startup and refuses to start without it, so a missing sandbox never costs budget.
13. **Commit stack reconciliation.** At the start of every pass over an MR, the worktree must equal the
    remote branch plus the commits of the MR's live, unpushed items, in order. Anything else (a commit left
    by a skipped item, a commit the agent made itself, a rebase or force-push of the branch) resets the
    worktree to the longest valid prefix and sends the items above it back to `TRIAGED` (`stack_reset`).
    The item commit is always created directly on the item's base commit.
12. **Right target only.** Only the MR's source branch; never the default or a protected branch; the MR
    must be open; never force-push; by default only MRs you authored; fork MRs are not supported and are
    escalated.

### Residual risks

- **Keychain access from agent-run code (accepted).** The sandbox cannot deny the Mach lookup of the
  Keychain service, and the Python that runs tests may be the same Keychain-trusted binary that stored the
  token. Test code run by the agent could therefore read the token. Mitigations: network off in the
  sandbox, the secret scan above, and human approval. **Recommendation:** use a dedicated GitLab bot
  account or a project access token limited to the watched projects, with a short expiry and minimal
  scopes (`api` is needed to reply and resolve), instead of your personal token.
- **`pstack` plugin hooks** (when the plugin is loaded for Poteto) run outside the agent sandbox.
- **`sandbox.filesystem.allowWrite`** is passed through to the CLI as untyped settings and has not been
  verified with a live sandboxed run.
- **The Bash allowlist is a policy layer, not a boundary:** allowed build and test tools execute code from
  the worktree.
- **Sandboxed validation has only been tested with simple commands.** Real Gradle, Xcode or npm builds
  may need more writable paths than the profile allows; such items will escalate until the profile is
  extended in `src/mr_agent/validation.py`.
- **Post-merge reverts are not detected.** Reverts are only noticed for 14 days after `DONE`, while the MR is
  still open, by checking the source branch.
- **Fork MRs are unsupported** (escalated).
- The Keychain is macOS only.

## Configuration

`config.toml` in `~/.config/mr-agent/` (override the directory with `MR_AGENT_HOME`; it also holds
`state.db` and `worktrees/`). The token is not stored here. Defaults shown:

```toml
gitlab_url = "https://gitlab.com"   # set by setup
poll_seconds = 300
model = "claude-sonnet-5-5"
max_turns = 40
thread_timeout_s = 1200            # also the timeout for each build/test/lint command
only_own_mrs = true
# Cost control (see "Keeping costs down"): models per role, empty = use `model`
plan_model = ""                    # Resolution agent: reads the thread and the code, classifies, drafts
implement_model = ""               # Poteto agent and its coder, first attempt
review_model = ""                  # the read-only tester subagent that checks the diff
retry_model = ""                   # implementation from the second attempt on (empty = `model`)
ignore_authors = []                # usernames whose comments never become items
skip_patterns = []                 # case-insensitive regexes: a matching comment never becomes an item
autonomy_level = 1                 # 1 = every delivery waits for approval; 2 = start every category at trust L2 (see Trust ladder)
skip_notices = false               # post a short reason on threads the agent does not act on (see Skip notices)
auto_rebase = false                # rebase an MR GitLab says needs it, when none of its items holds work
trusted_reviewers = []             # usernames trusted regardless of project access level

[policy]
max_lines = 200
max_files = 10
max_retries = 2
require_checks = true              # never auto-deliver a code change when no lint/build/test command is configured
ui_signal_auto_lines = 0           # >0: a UI flag raised only by the model (no ui_globs file) auto-delivers at L2+ up to this many lines
# sensitive_globs: always escalate. Default:
#   **/migrations/**, **/auth/**, **/.gitlab-ci.yml, **/package.json, **/*.gradle*, **/Podfile*, **/Package.swift
# ui_globs: flag as UI change. Default: **/*View*.swift, **/*Screen*.kt, **/*Screen*.swift, **/ui/**,
#   **/composeResources/**, **/res/layout/**/*.xml, **/*.storyboard, **/*.xib, **/*.css, **/*.scss,
#   **/*.tsx, **/*.jsx, **/*.vue, **/*.html

[limits]
push_per_hour = 10
reply_per_day = 30
tokens_per_day = 5_000_000         # input + output + cache creation, all agent calls of a day
tokens_per_call = 600_000          # cap of one agent call; the call is stopped when it reaches it
# count_cache_reads = false        # true: cache reads count too (they are cheap, so off by default)

[projects.12345]                    # one table per monitored project id
local_path = "/Users/you/code/my-app"   # required; absolute path (`~` is not expanded yet)
build_cmd = "./gradlew assembleDebug"   # optional
test_cmd = "./gradlew test"             # optional
lint_cmd = "./gradlew ktlintCheck"      # optional
# ci_required = true                    # false: a project without CI (delivered without claiming a green pipeline)
# policy_overrides = { max_lines = 50, require_checks = false }  # optional, per-project policy values
```

A fast, dependency-free check for an iOS project is a Swift syntax check of the files the agent changed
(it runs in the validation sandbox, takes about a second, and catches syntax errors but not type errors):

```toml
lint_cmd = "( git -c core.quotepath=off diff --name-only HEAD; git -c core.quotepath=off ls-files -o --exclude-standard ) | grep '[.]swift$' | sort -u | while IFS= read -r f; do if [ -f \"$f\" ]; then xcrun swiftc -parse \"$f\" || exit 1; fi; done"
```

Without `test_cmd`/`build_cmd`, validation relies on the tester subagent and CI. Unknown keys in
`config.toml` are ignored with a warning.

## Project layout

```
src/mr_agent/
  models.py, config.py, store.py   # domain types, config, SQLite + audit log
  gitlab/                          # GitLabClient protocol, REST client, offline fake
  credentials.py, onboarding.py    # Keychain + first-run setup
  collector.py                     # retrieve + normalize threads, reviewer trust filter
  guards/                          # diff/reply checks, secret scan, agent tool guard
  policy.py, trust.py              # policy engine, trust ladder
  worktree.py, validation.py       # isolated worktrees, sandboxed independent re-validation
  stack.py                         # commit-stack reconciliation and resets
  agents/                          # Resolution Agent + Poteto via Claude Agent SDK
  delivery.py                      # guarded push, CI wait, reply, resolve
  orchestrator.py, scheduler.py    # state machine driver, polling loop
  cli.py, cli_trust.py, cli_common.py   # Typer CLI
```

## Development

```bash
.venv/bin/pytest -q
```

Everything is built test-first. GitLab is behind a `GitLabClient` protocol with an in-memory fake backed
by a real local git repository, and Claude is behind an `AgentRunner` protocol, so the whole cycle is
tested offline with no network or model calls.

## Project status

Built and reviewed task by task (spec and quality review for every component, with an extra adversarial
security review for the command guard, the agent SDK wiring and delivery). A final whole-branch review
then found the issues below. Fixed so far:

- **C1** validation of agent-written code runs sandboxed (no network, no Keychain, no credentials, no SSH
  agent); git never runs repository hooks or fsmonitor.
- **C2–C4** commit-stack reconciliation: a follow-up review note, an agent-made commit, or a rebase /
  force-push of the MR branch no longer wedges the MR. The agent can no longer `git commit` or `git stash`.
- **I1** skipping or replying to a pushed item no longer resets the stack.
- **I2** `pause` works in the middle of a pass; `limits.tokens_per_call` caps each agent call; the agent sandbox is
  checked once at startup; unknown config keys no longer crash.
- **I3** questions always need `answer_question` at L3; contradictory plans escalate.
- **I4** an edited reply, or replying instead of approving a planned diff, demotes the category; demotions
  are announced; reply-only items (`answer_question`) now count as CI-green so they can be promoted.
- **I5** setup requires at least one project, and `run` warns when none is configured.
- **I6** `~` in `local_path` is expanded.
- **Polish** merged or closed MRs: unfinished items are skipped and the worktree removed; only trusted
  reviewers' notes reach the agents; an edited reply is checked (mentions, deadline promises, secrets) when
  you approve; `show` renders the exact commit diff; notifications are echoed to the terminal.
- **I7** new `owner_username` setting (asked during setup when the token belongs to a bot): MR ownership
  uses that user while the token's user stays "you" for filtering the agent's own notes.

**Not done yet** (do not rely on these behaviours):

- **Scoped re-review** of the fixes above has not run yet.
- **Live run.** The agent has never been run against real GitLab or a real Claude model. That run must
  confirm that the SDK sandbox (`filesystem.allowWrite`, network deny), the tester `PreToolUse` hook and the
  GitLab reply de-duplication behave as the offline tests assume.

## Roadmap

- **UI Verifier, next steps:** Android and web drivers, and before/after screenshots (the iOS driver is above).
- **Separate macOS user** for the agent, to close the Keychain residual risk.
- **Approval from GitLab or Slack** instead of the local CLI; webhook triggers; server/CI deployment.
- A configurable Bash allowlist.
