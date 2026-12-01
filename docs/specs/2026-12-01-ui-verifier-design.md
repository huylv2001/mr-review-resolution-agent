# UI Verifier (optional computer-use evidence) — design

Status: draft for approval · 2026-12-01 · builds on `2026-12-01-mr-review-resolution-agent-design.md`

## Intent

A UI change proposed by mr-agent is approved today without anyone having seen it: the `show` output says
"UI change — needs visual check" and the validation report says "build ok" even when nothing was built. The UI
Verifier is an **optional** step in which a Claude subagent opens the changed app (iOS simulator, Android
emulator or a web page), finds the affected screen **by itself**, and captures screenshots. The human looks at
them in `mr-agent show` / `/mr-review` and still makes the decision. Evidence only: it never changes a policy
decision, a state transition, a trust level or what is delivered.

## Goals, non-goals, anti-goals

Goals
- One core for **mobile first (iOS, then Android)**, web later, chosen per project in config; off by default.
- The agent navigates on its own from the review comment, the plan and the changed files; no per-screen recipe.
- Evidence (screenshots, the steps taken, a short description) stored locally and shown in `show`.
- Reuses what exists: `AgentRunner`, budget/cost accounting, audit log, the guard and sandbox ideas.

Non-goals (v1)
- No automatic pass/fail verdict on the visuals; no image diffing.
- No upload of screenshots to GitLab (they may contain data that must not leave the machine; revisit later).
- No test generation (XCUITest/Espresso/Playwright scripts), no pixel-perfect or accessibility audits.
- No parallel verification of several items.

Anti-goals (a failure even if it "works")
- Verification blocks, delays or fails an item, or silently influences approval (it must never turn into a gate).
- Anything seen on screen (app text, web page content) steering the agent or reaching GitLab/credentials.
- Touching the user's own simulators, emulators, browser profile or logged-in sessions.

## Constraints from the existing code

- Agent calls go through `AgentRunner.run(prompt, options) -> (structured_output, cost)` and
  `orchestrator._agent_call`, which charges cost (and the whole budget on failure) and honours the daily limit.
- `_advance` runs under `thread_timeout_s` (default 1200 s); a build alone can exceed that, so verification
  must run **outside** the item's work timeout.
- The validation sandbox (`validation.sandbox_profile`) denies network and Keychain and only allows writes to the
  worktree, temp dirs and known caches. Device control needs more than that, so it cannot reuse that profile as is.
- `Store` migrates by `ALTER TABLE ... ADD COLUMN` and `CREATE TABLE IF NOT EXISTS`; the audit log is append-only.
- Existing tool guard (`agent_guard.check_tool`) is built around a worktree and Bash/Edit tools; the verifier
  needs a different, much smaller tool set.
- Build time: the SeeNow iOS project takes about an hour for a clean build.

## Approaches considered

- **A. Subagent with per-platform tool bundles (chosen).** Same SDK pattern as Resolution/Poteto; each platform
  is a driver exposing one common tool set; the model sees screenshots and a UI-tree text.
- B. Anthropic's generic computer-use tool on a virtual display. One mechanism for all platforms, but needs a
  display or macOS screen-recording permission, coordinates drift, slower and costlier, harder to confine.
- C. Agent writes UI test code. Deterministic and cheap to re-run, but needs a test target per project, runs new
  code, and is not "the agent finds the screen itself".

Chosen by the user: A (conversation, 2026-12-01).

## Design

### Where it runs
A separate step, not part of the item's work. **The unit is the MR, not the item** (revised 2026-12-01 at the
user's request): the build is the expensive part, and the items of an MR are stacked on one branch, so the MR's
current tip is built **once** and the agent visits the screen of each UI item in a single device session.
It runs as its **own OS process**, `mr-agent ui-verify MR [--item ID] [--project ID]` (alias `verify-ui`), never
inside a scheduler pass: the pass holds the run lock and runs under `thread_timeout_s`, and a verification can
take an hour. The process does not take the run lock, so CLI commands and other items are never delayed.

- On demand: the user runs `mr-agent ui-verify 597` (the MR number; `--project` only when several projects are
  monitored). It covers every `AWAITING_APPROVAL` item of the MR with `decision.ui_change` that has no evidence for
  the current tip yet; `--item ID` limits it to one. With `ui_verify.auto = true` (default **false**) the scheduler
  starts the same command detached for an MR that has such items and `ui_verify.enabled`.
- The built commit is the tip of the MR's unpushed stack (the newest live item commit, which contains the older
  ones). Evidence is stored per item, tagged with that tip, so `show` can tell which build it came from. The
  screenshots of one item were taken on a build that also contains the other items' commits (accepted trade-off).
- **One at a time.** The `evidence` row has status `running` plus the pid and start time. A new run refuses
  (manual) or is skipped (auto) while a live `running` row exists. A `running` row whose pid is dead is marked
  `error: interrupted` on the next check.
- Cost: checked against the daily limit before starting and charged with `store.add_cost` (a failed or killed run
  is charged its whole `max_usd`, like other agent calls). SQLite is the shared state, so this works across
  processes.
- The item's state is never touched; the human may approve before the evidence is ready.

### Config (per project, default off)
```toml
[projects.129.ui_verify]
enabled = false
auto = false
platform = "ios"            # ios | android | web
app_id = "vn.vtvprime.SeeNow"   # bundle id / package name / (web: start_url)
device = "iPhone 17 Pro"    # simulator name / AVD name / (web: ignored)
build_cmd = "..."           # builds the app (see "What is built"); runs sandboxed
app_path = "..."            # where build_cmd leaves the .app / .apk (web: unused); relative to the build copy
build_timeout_s = 3600      # the build alone
timeout_s = 900             # the agent's session on the running app, build excluded
max_usd = 1.0
max_steps = 40
# web only
allowed_origins = ["http://localhost:3000"]
storage_state = ""          # optional Playwright storage-state file for a test account, made by the user
```
`before_after` (also building `base_sha` and pairing screenshots) is **out of v1**: config validation rejects it
with "not supported yet". v1 is "after only".

### What is built, and from where
The item's commit lives in the MR worktree (`~/.config/mr-agent/worktrees/<project>-<mr>`), which is cleaned when
an MR is merged/closed and is reset by other items. So the verifier makes its **own detached copy** of
`item.commit_sha` (`git worktree add --detach` under `~/.config/mr-agent/ui-build/<project>/`), never touching the
MR worktree, and removes it afterwards. `build_cmd` runs in that copy with these variables: `MR_AGENT_SHA`,
`MR_AGENT_DEVICE`, `MR_AGENT_BUILD_DIR` (a persistent per-project build cache, e.g. for DerivedData, so builds
are incremental). The driver installs the artifact found at `app_path`. For web, `build_cmd` only prepares (for
example installs dependencies); the page itself is served from the URL in `app_id`, which the user keeps running
(a local dev server or a preview deployment), and the verifier opens it with the requested change checked out.

### Driver (one per platform)
A driver prepares a **dedicated device/session** (`mr-agent-<project>`; never the user's own), installs the built
artifact, and exposes: `launch`, `screenshot`, `ui_tree` (text of the accessibility/DOM tree), `tap`
(by element id or coordinates), `swipe`, `type_text`, `back`, `open_link`, `close`. **Mobile backend: Maestro** (checked on this machine: Maestro 2.11.0, Xcode 27.1, `adb`, `avdmanager` and the
Android emulator are installed; `idb`/`AXe` are not, and `xcrun simctl` has no tap/swipe). Maestro drives both
iOS simulators and Android emulators through one interface and ships an MCP server (`maestro mcp`, tools
`inspect_screen`, `take_screenshot`, `run`, ...). mr-agent's own code handles what Maestro does not: building,
creating/booting/erasing the dedicated device, installing the artifact, storing evidence. The agent talks to
`maestro mcp` as an MCP server and a `can_use_tool` guard confines it (see Security). Web (later) uses Playwright
(optional extra `[ui-web]`).

### Verifier agent
`ui_verify/agent.py` runs one SDK call with **no built-in tools**; its only tools are the driver's tools: for
mobile the Maestro MCP tools `inspect_screen` and `take_screenshot` plus `run` limited to an allowlist of
interaction commands; for web an in-process MCP server over Playwright. Tool results return the UI-tree as text and the
screenshot as an image block (the installed `claude-agent-sdk` passes `{"type": "image", "data", "mimeType"}`
blocks through MCP results; if a model or SDK version refuses images, the tool falls back to UI-tree text only).
**Screenshots are captured by mr-agent's own trusted code, never by the model or Maestro**: with
`xcrun simctl io <udid> screenshot` (Android: `adb exec-out screencap`) at every call of the model's
`take_screenshot` tool (a PreToolUse hook, like the existing tester snapshot) and once more at the end of each
item's visit. They are written to `~/.config/mr-agent/evidence/<item_id>/<commit_sha>/<n>-<label>.png`. The model gets the review
comment, the plan, the changed files and the diff (all marked untrusted) and must return structured output:
`reached` (bool), `screen` (short description), `captures` (labels), `notes`, `confidence`. The list of steps
taken is **recorded by the driver layer** from the actual tool calls, not reported by the model. A `can_use_tool` guard allows only those tools (see Security). Cost goes through `_agent_call`.

### Evidence storage
New table `evidence(item_id, commit_sha, platform, status, dir, summary, steps, created_at)`, created with
`CREATE TABLE IF NOT EXISTS`; one row per (item, built tip sha) so a retried item or a new tip is verified again. Status is
`running | ok | not_reached | unavailable | error`; `running` rows also hold `pid` and `started_at`.
**Retention:** evidence directories are created `0700`; they are deleted 14 days after the item is terminal or
immediately by `cleanup_closed` when the MR is merged/closed, and `mr-agent ui-verify --purge` deletes all. Events go to the audit log (`ui_verify_started`, `ui_verify_done`).

### Showing it
`mr-agent show ID` adds a section: status, platform, summary, image paths and an `open` hint.
`/mr-review` reads the PNGs and describes what changed on screen. No images are sent to GitLab.

### Failure behaviour
Any problem (missing tool, build failure, device won't boot, budget, timeout, the agent not finding the screen)
ends as `unavailable`/`error`/`not_reached` with a reason in the evidence row and the audit log. Never an
exception that stops the pass, never a state change on the item.

## Security

- **Only the build is sandboxed** (profile derived from the validation one: no outbound network except localhost,
  no Keychain, writes only to the build copy/temp/caches plus `MR_AGENT_BUILD_DIR`). Device control (`simctl`,
  `adb`, the emulator, the browser) needs local daemons, Mach services and a display, so it runs **unsandboxed but
  as mr-agent's own trusted code**; the model has no shell and can only call the fixed tool set. This is a
  deliberate trade-off and is recorded as a residual risk in the README. Dependency resolution that needs
  the network must already be cached; otherwise verification reports `unavailable`.
- Device control code is mr-agent's own (trusted) and runs outside the model's reach; the model only calls the
  tool set above. `agent_env` strips GitLab credentials; `ANTHROPIC_*`/`CLAUDE_CODE_OAUTH_TOKEN` stay as for the
  other agents.
- The app under test is untrusted (it contains the agent's change). Web: a fresh browser context, no stored
  cookies or credentials of the user's browser, requests restricted to `allowed_origins`, no `file://`; the only
  credential it may use is the optional `storage_state` file of a **test account** the user supplies.
- Screen content (UI-tree text, page text) and screenshots are data. The prompt says so, and the output is only
  displayed, never fed back to the Resolution/Poteto agents or used in a reply.
- The verifier cannot edit code, run shell commands or reach the repository.
- **Maestro confinement (guard on the MCP tools).** Denied outright: `run_on_cloud`, `get_cloud_run_status`,
  `describe_cloud_run`, `list_cloud_devices`, `open_maestro_viewer` (they upload the app/flows or open external
  services). `run` is allowed only with a command list that parses as YAML and uses an allowlist: `tapOn`,
  `longPressOn`, `swipe`, `scroll`, `scrollUntilVisible`, `inputText`, `eraseText`, `pressKey`, `back`,
  `hideKeyboard`, `assertVisible`, `assertNotVisible`, `waitForAnimationToEnd`, `launchApp` (the configured
  `app_id` only). Everything else is denied: notably `runScript`/`evalScript` (JavaScript with network access),
  `runFlow`, `openLink`, `clearState`, `clearKeychain`, `addMedia`, `setLocation`, file-path arguments. Raw flow
  file arguments are denied. The guard is covered by tests.

## Phasing (revised: the user wants mobile)
1. Core (config, evidence table, build copy and cache, agent, guard, `show`, `ui-verify` command) and the
   **iOS** driver on Maestro, proved on the SeeNow project. Includes a short spike first: one scripted Maestro
   session on a simulator (launch app, inspect, tap, screenshot) to confirm Maestro's iOS driver works with the
   project's simulator and Xcode 27.
2. **Android** driver (same Maestro backend; adds AVD/emulator handling and APK install).
3. **Web** driver on Playwright (not committed; needs the login/backend question answered first).

## Testing
Driver protocol contract tests against a scripted `FakeDriver` (a small screen graph); the verifier loop tested by
a scripted runner that calls the tool functions; guard tests (anything but `mcp__ui__*` denied); evidence table
and `show` output; failure paths (build fails, device missing, budget, timeout, agent never reaches the screen).
Real simulators/emulators/browsers are not in CI: a short manual smoke checklist per platform goes in the README.

## Device lifecycle
iOS: the simulator `mr-agent-<project>` is created on demand with `xcrun simctl create` from `ui_verify.device`
if missing, erased before each run, shut down afterwards. Android: the AVD named in `device` must already exist
(system images are large); if it does not, the status is `unavailable` with the setup instruction. Web: a new
browser context per run. One verification at a time (see "Where it runs"), so no cross-project contention.

## Where `/mr-review` changes
It is the skill file `.claude/skills/mr-review/SKILL.md` in this repo (installed copy via
`scripts/install-skill.sh`): a prompt edit that tells Claude to read the PNG paths printed by `show` and describe
them; no code.

## Left to the builder
Tool and prompt wording, the evidence file naming, how many captures to keep, the retry policy when a step fails.

## Open items (need a spike, not a decision)
- **Resolved:** iOS input injection. `xcrun simctl` cannot tap/swipe; Maestro (installed, with its MCP server)
  does, for iOS and Android. Maestro becomes a documented prerequisite for mobile verification.
- Not yet verified: that `maestro mcp`'s `run` works against the project's simulator (only its tool list was
  checked), and the exact YAML shape of its `commands` argument, which the guard must parse.
- Whether the iOS build under the sandbox can resolve Swift packages/pods offline from the project's caches.
- The user's existing simulator `SeeNow_iPhone_17_Pro` is in use; the verifier must create its own device and
  never touch that one.
