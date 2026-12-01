# MR Review Resolution Agent

> **Status: under active development.** The design and implementation plan are final
> ([design](docs/specs/2026-12-01-mr-review-resolution-agent-design.md),
> [plan](docs/plans/2026-12-01-mr-review-resolution-agent.md)); the code is being built task by task
> on the `feat/mr-agent` branch. Commands described below land as their tasks complete.

`mr-agent` is a local CLI agent that watches your GitLab merge requests, picks up **unresolved review
comments**, understands what the reviewer is asking for, fixes the code, verifies the fix independently,
and — after **you** approve it — pushes the commit, waits for CI to go green, replies in the thread and
resolves it. Then it goes back to watching for new feedback.

## Why

Addressing review comments is repetitive work: read the comment, find the code, make a small change,
run the tests, push, reply, resolve. This agent takes that loop off your hands.

But an agent that talks to your colleagues on your behalf, or pushes risky changes to a shared branch,
is worse than no agent at all. So the core principle is:

> **Autonomy is earned with evidence, per kind of work, and you always decide when it grows.**
> The agent never speaks for you or ships a risky change before it has reached the trust level
> that allows it.

## How it works

```mermaid
flowchart TD
    S["Scheduler / Harness<br/>polling · queue · SQLite persistence"] --> O
    subgraph O["Central Orchestrator"]
        direction TB
        SM["Planner · State machine · Task router"]
        P["Autonomy & Policy Engine<br/>risk · permissions · trust ladder · escalation"]
    end
    O --> R["Retriever<br/>GitLab API"] --> C["Collector<br/>normalize + reviewer trust filter"] --> RES["Resolution Agent<br/>understand · classify · plan"]
    RES --> PT["Poteto methodology<br/>orchestrates engineering"]
    PT --> CODER["Coding subagent<br/>edits code"]
    PT --> TEST["Tester / Reviewer subagent<br/>read-only verification"]
    CODER --> V
    TEST --> V["Independent validation (Python)<br/>re-runs build & tests · diff checks · policy gates"]
    V --> H["Human-in-the-loop approval (CLI)"]
    H --> D["GitLab delivery<br/>push → wait for green CI → reply → resolve"]
    D --> S
```

### Who does what

| Role | Responsibility | Can edit code? |
|---|---|---|
| **Resolution Agent** | Reads the comment with the diff and surrounding code, classifies it, writes a plan and a draft reply | No (read-only tools) |
| **Poteto** | Runs the engineering process: picks playbooks/skills, delegates, insists on verification. Does not write code itself | No |
| **Coding subagent** | Implements the plan inside an isolated git worktree | Yes |
| **Tester / Reviewer subagent** | Runs tests and checks the diff actually resolves the comment. Sees only the original comment, the plan and the diff — not the coder's reasoning | **No** (`Edit`/`Write` disallowed by the SDK) |
| **Orchestrator** | Decides whether something may be delivered — **in code**, never in a prompt | — |

The deterministic parts (scheduler, state machine, policy, guardrails, delivery) are plain Python with
tests. Claude is used only where judgment is needed: understanding the comment and changing the code,
via the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk).

### Comment classification

| Kind | What happens |
|---|---|
| `code_change` | Full pipeline: plan → implement → validate → policy → approval → delivery |
| `question` | A draft answer is prepared; no code change; goes through approval |
| `optional_suggestion` | Escalated to you — you can `implement` it or `reply` instead |
| `unclear` | Escalated to you — the agent never asks the reviewer on its own |

### Lifecycle of a review thread

```
NEW → TRIAGED → PLANNED → IMPLEMENTING → VALIDATING → AWAITING_APPROVAL
    → APPROVED → AWAITING_CI → DONE
side exits: ESCALATED · REJECTED · SKIPPED · FAILED
```

- Every transition is written to an append-only audit log in SQLite.
- After a restart the agent resumes from the saved state; every delivery step is idempotent.
- A new note from the reviewer on a thread supersedes the pending work and starts a new cycle.
- Threads on the same MR are processed **sequentially** in one worktree, one commit per thread.

## Human in the loop

While something waits for you, **nothing touches GitLab**: the branch, patch and draft reply stay local.

```bash
mr-agent queue                 # what is waiting for you (UI changes are flagged)
mr-agent show 12               # comment, plan, diff, test results, reviewer notes, draft reply, policy reasons
mr-agent approve 12            # deliver as-is
mr-agent approve 12 --edit-reply
mr-agent reject 12 --note "wrong approach"
mr-agent retry 12 --guidance "use the existing formatter instead"
mr-agent implement 12          # do an optional suggestion anyway
mr-agent reply 12              # answer and resolve without changing code
mr-agent skip 12
```

Changes that touch UI (views, screens, layouts, styles — or comments about how something looks) are
marked **"UI change — needs visual check"** and are never delivered automatically, at any trust level.

## Delivery

After approval:

1. Commit (message references the thread) and push to the MR's source branch.
2. **Wait for the GitLab pipeline of that commit.**
3. CI green → reply in the thread → resolve it.
4. CI red → escalate to you; no reply, no resolve (the pushed commit stays on the branch).

Projects without pipelines skip step 2.

## Trust ladder

Autonomy is tracked **per category of work**, not globally:
`rename_typo`, `null_check`, `add_test`, `small_refactor`, `answer_question`, `other`.

| Level | Meaning |
|---|---|
| **L1** (default) | Every delivery waits for your approval |
| **L2** | That category may be delivered automatically |
| **L3** | Like L2, and questions may be answered/resolved without approval |

**Evidence is collected from day one.** For every item the agent records whether you approved it
unchanged, whether CI was green on the first try, and whether the reviewer reopened the thread or the
commit was reverted within 14 days.

**Promotion is suggested by the agent, decided by you:**

- L1 → L2: ≥ 20 consecutive items approved unchanged, across ≥ 3 MRs, no reopen/revert within 14 days,
  ≥ 95 % green CI on first try.
- L2 → L3: ≥ 50 items over ≥ 30 days, same other conditions.

```bash
mr-agent trust                     # levels, evidence, what is still missing
mr-agent trust promote rename_typo # only works when eligible; only you can run it
```

**Demotion is immediate and automatic:** a rejection, an edit to the diff or reply, a reopened thread,
red CI after push or a reverted commit drops that category one level and resets its counter.

**Hard ceilings:** UI changes, sensitive paths (migrations, auth, CI config, dependency manifests) and
the `other` category always behave as L1.

## Guardrails

| # | Risk | Guardrail |
|---|---|---|
| 1 | Review comments are untrusted input (prompt injection) | Comments are passed as marked data; Python compares the diff to the plan's file list — anything outside it escalates |
| 2 | Subagents have a shell | The GitLab token never enters the agent's environment or prompt. A tool guard blocks `git push/remote/config/reset/checkout`, `curl`, `wget`, `ssh`, keychain access, and any path outside the worktree. Only the Python delivery layer can push |
| 3 | What you approve is not what gets sent | Approval stores hashes of the diff and the reply; delivery re-checks them and asks again on mismatch |
| 4 | Anyone can comment | Only notes from project members with Developer access or higher (or an allow-list) drive the agent; bots are ignored |
| 5 | "Fixing" by weakening tests | Python rejects removed test files, new skip markers (`@skip`, `@Ignore`, `it.skip`, `XCTSkip`, `@Disabled`, …) and deleted asserts |
| 6 | Replies speak for you | Every reply is signed `— 🤖 drafted by mr-agent`; replies with @mentions, deadline promises or > 1500 chars are blocked |
| 7 | No brakes | `mr-agent pause` / `resume`; limits of 10 pushes/hour, 30 replies/day and USD 20/day of model usage — exceeding any pauses the agent |
| 8 | Pushing to the wrong place | Only the MR's source branch; never the default or a protected branch; MR must be open; **never force-push**; by default only MRs you authored |

## Getting started

### Requirements

- macOS (the token is stored in the Keychain)
- Python ≥ 3.11
- A GitLab Personal Access Token with the `api` scope
- Claude credentials usable by the Claude Agent SDK (e.g. a logged-in Claude Code, or `ANTHROPIC_API_KEY`)
- Optional: the `pstack` Claude Code plugin, which provides the Poteto methodology

### Install

```bash
git clone https://github.com/huylv2001/mr-review-resolution-agent.git
cd mr-review-resolution-agent
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

### First run

The first time you run `mr-agent`, it walks you through setup:

1. GitLab base URL (defaults to `https://gitlab.com`)
2. Personal Access Token — typed hidden, verified against `/api/v4/user`, stored in the macOS Keychain
3. Which MRs to watch (default: open MRs you authored)
4. The local clone path for each project (the agent works in its own `git worktree`, never in your
   working copy)

Re-run it any time with `mr-agent setup`.

### Run

```bash
mr-agent run            # poll every 5 minutes
mr-agent run --once     # a single pass
mr-agent run --once --fake tests/fixtures/sample_mr.json --remote /path/to/bare.git   # offline demo
```

You get a macOS notification when something needs your approval.

## Usage walkthrough

A typical day with `mr-agent`, from first install to a resolved thread.

**1. Set it up once.**

```bash
mr-agent setup
```

Enter your GitLab URL and token, then point each project at its local clone and (optionally) its
build/test/lint commands in `config.toml`. Without commands, the agent still runs but can only rely on
the reviewer subagent and CI.

**2. Start the watcher** in a terminal tab you leave open:

```bash
mr-agent run
```

Every 5 minutes it looks at your open MRs. For each unresolved thread from a trusted reviewer it plans,
implements and validates a fix in an isolated worktree. Nothing is posted to GitLab yet.

**3. Check what needs you.** When a notification pops up:

```bash
mr-agent queue
```

```
ID  MR        STATE              CATEGORY      NOTE
12  !482      AWAITING_APPROVAL  null_check
13  !482      AWAITING_APPROVAL  small_refactor  ⚠ UI change — needs visual check
14  !490      ESCALATED          —             unclear comment
```

**4. Inspect and decide.**

```bash
mr-agent show 12        # read the reviewer's comment, the plan, the diff, test results, draft reply
mr-agent approve 12     # ship it
```

- Reply wording not right? `mr-agent approve 12 --edit-reply` opens your `$EDITOR`.
- Wrong approach? `mr-agent reject 12 --note "..."`, or `mr-agent retry 12 --guidance "..."` to let it
  try again with your hint.
- Escalated because the comment was unclear or optional? `mr-agent implement 14` to do it anyway,
  `mr-agent reply 14` to only answer, or `mr-agent skip 14`.

**5. Let delivery finish.** On the next pass the agent pushes the approved commit, waits for the
pipeline, then replies (signed `— 🤖 drafted by mr-agent`) and resolves the thread. If CI fails, the
item comes back to your queue instead.

**6. Watch trust grow.** After a few weeks:

```bash
mr-agent trust
```

```
CATEGORY         LEVEL  STREAK  MRS  CI GREEN  STATUS
rename_typo      L1     23      5    100%      eligible for L2 → run: mr-agent trust promote rename_typo
null_check       L1     11      3     91%      needs 9 more unchanged approvals, CI ≥ 95%
other            L1     —       —     —        always L1
```

Promote only the categories you are comfortable with. Any rejection or reopened thread demotes the
category automatically.

**Emergency stop:** `mr-agent pause` stops all delivery immediately; `mr-agent resume` continues.
`mr-agent audit` shows everything the agent did and why.

## Configuration

`~/.config/mr-agent/config.toml` (override the directory with `MR_AGENT_HOME`). The token is **not**
stored here.

```toml
gitlab_url = "https://gitlab.com"
poll_seconds = 300
model = "claude-sonnet-5-5"
max_turns = 40
thread_timeout_s = 1200
only_own_mrs = true
trusted_reviewers = []

[policy]
max_lines = 200
max_files = 10
max_retries = 2
# sensitive_globs = [...]   # always escalate
# ui_globs = [...]          # flag as UI change

[limits]
push_per_hour = 10
reply_per_day = 30
usd_per_day = 20.0

[projects.12345]
local_path = "~/code/my-app"
build_cmd = "./gradlew assembleDebug"
test_cmd = "./gradlew test"
lint_cmd = "./gradlew ktlintCheck"
```

## Project layout

```
src/mr_agent/
  models.py, config.py, store.py   # domain types, config, SQLite + audit log
  gitlab/                          # GitLabClient protocol, REST client, offline fake
  credentials.py, onboarding.py    # Keychain + first-run setup
  collector.py                     # retrieve + normalize threads, reviewer trust filter
  guards/                          # diff/reply checks, agent tool guard
  policy.py, trust.py              # policy engine, trust ladder
  worktree.py, validation.py       # isolated worktrees, independent re-validation
  agents/                          # Resolution Agent + Poteto via Claude Agent SDK
  delivery.py                      # guarded push → CI → reply → resolve
  orchestrator.py, scheduler.py    # state machine driver, polling loop
  cli.py                           # Typer CLI
docs/
  specs/                           # design document
  plans/                           # implementation plan
```

## Development

```bash
.venv/bin/pytest -q
```

Every component is built test-first. GitLab is behind a `GitLabClient` protocol with an in-memory
fake backed by a real local git repository, and Claude is behind an `AgentRunner` protocol, so the
whole cycle can be tested offline without network access or model calls.

## Roadmap

- **Phase 1 (current):** everything above, all deliveries approved by you.
- **Phase 2:** UI Verifier subagent — builds the app, captures before/after screenshots in a
  simulator or browser and attaches them to `mr-agent show`. It gathers evidence only; you judge.
- Later: approval from GitLab or Slack, webhook triggers, server/CI deployment.
