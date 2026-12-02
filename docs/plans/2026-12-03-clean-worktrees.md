# Cleaning finished worktrees Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Find finished worktrees, tell the user once, and delete each only after an explicit approval (CLI and Mac app).
**Architecture:** `clean.py` (scan + guarded delete), `clean` CLI, a once-per-change announcement in the run loop, and a Cleanup tab in the app.
**Tech Stack:** Python 3.14 / Typer / pytest; Swift 6.4 / SwiftUI / Swift Testing.
**Spec:** `docs/specs/2026-12-03-clean-worktrees-design.md`

## Global Constraints
Ask before every delete; delete re-checks state and safety; only direct children of `<home>/worktrees`; items in any non-terminal
state (incl. DELIVERED, AWAITING_CI) protect their worktree; text output of existing commands unchanged; JSON additive.

## Review Focus
1. A worktree with uncommitted changes or unpushed commits is never deletable (T1). 2. An MR that gets an active item between scan and delete is refused (T1). 3. A symlink or odd directory name under `worktrees/` is never followed or deleted (T1). 4. An orphan of an unconfigured project is listed, not deletable (T1). 5. The announcement fires once per change, not every pass (T2).

### Task 1: scan and guarded delete + `clean` CLI
**Files:** Create `src/mr_agent/clean.py`, `tests/test_clean.py`; Modify `src/mr_agent/cli.py`.
**Interfaces:** `Candidate` dataclass; `candidates(store, cfg, home) -> list[Candidate]`; `delete(store, cfg, home, cid) -> None` raising `CleanRefused(reason)`; CLI `clean [--json] [--yes ID...]`.
- [ ] Failing tests with real git repos: finished MR (all items terminal) is a candidate with size and states; an MR with one non-terminal or DELIVERED item is not; an orphan is `kind=orphan`; dirty tree and unpushed commit → `safe=false`; `delete` removes the worktree dir, prunes, deletes the branch; delete refuses unsafe / active / symlink / unknown id / unconfigured project; `clean --json` lists only; `clean --yes 129-597` deletes and `--yes` of an unsafe id exits 1 leaving it; interactive `clean` deletes only on `y`.
- [ ] Implement; `pytest tests/test_clean.py tests/test_cli.py -q` → PASS. Commit `feat: clean finished worktrees`.

### Task 2: announce once per change
**Files:** Modify `src/mr_agent/scheduler.py` (or orchestrator), `tests/test_scheduler_resilience.py`/`tests/test_clean.py`.
**Interfaces:** `announce_cleanup(ctx)` called after `cleanup_closed` each pass.
- [ ] Failing tests: first pass with 2 safe candidates notifies once with count and MB; a second pass with the same set does not; a new candidate notifies again; an empty set resets so the same set later notifies again; unsafe-only sets do not notify; a failure inside never stops the pass.
- [ ] Implement with flag `cleanup_announced`; `pytest -q` → PASS. Commit `feat: announce deletable worktrees`.

### Task 3: Mac app Cleanup tab
**Files:** Modify `macapp/Sources/MrAgentKit/{Models,CLIClient}.swift`; Create `CleanupModel.swift`, tests, a fixture from the real CLI (`make_fixtures.py`); Modify `Sources/MrAgentBar/{MainView,App}.swift`, `Tests/.../CLIClientTests.swift`.
**Interfaces:** `CleanCandidate`, `CLIClient.clean() -> [CleanCandidate]`, `clean(ids:) -> String`, `CleanupModel` (`items`, `refresh()`, `delete(_ id)`, `deleteAllSafe()`, `banner`, `busy`).
- [ ] Failing tests: decodes the fixture; argv exactly `["clean","--json"]` and `["clean","--yes","129-597"]`; unsafe rows cannot be deleted from the model; deletes are serialised and refresh after; refusal shows the CLI message; a new candidate notifies once (first load silent).
- [ ] Implement the tab (rows with size, states, safe/why, Delete…, a confirmation sheet naming the path, Delete all safe); `swift test`, rebuild, real run on a throwaway home with a seeded finished worktree. Update README. Commit `feat(macapp): cleanup tab`.
