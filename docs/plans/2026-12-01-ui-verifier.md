# UI Verifier (mobile: iOS first) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An optional `mr-agent ui-verify MR` that builds an MR's current tip once, lets a Claude subagent find and photograph the screen of every UI item of that MR on an iOS simulator through Maestro, and shows the screenshots in `show` and `/mr-review`.

**Architecture:** A separate OS process (never inside a scheduler pass). mr-agent builds a detached copy of the MR tip, installs it on a dedicated simulator, then runs one SDK call whose only tools are Maestro's MCP tools behind a strict `can_use_tool` guard. Screenshots are taken by mr-agent's own code, evidence lives in a new `evidence` table plus a `0700` directory, and nothing touches an item's state.

**Tech Stack:** Python 3.14, the existing `claude-agent-sdk` / `AgentRunner` seam, SQLite store, Typer CLI, pytest; `maestro mcp` (Maestro 2.11), `xcrun simctl`, `sandbox-exec`. Android and web are **separate later plans** (same core).

**Spec:** `docs/specs/2026-12-01-ui-verifier-design.md` (read it first). Auto-rebase and batch-approve are separate branches; this plan builds on `feat/batch-approve`.

## Global Constraints

- Off by default: `ui_verify.enabled = false`, `auto = false`. `baseline = "after_only"` only; `before_after` is rejected with "not supported yet". v1 platform is `ios`; `android`/`web` are rejected with "not supported yet" when enabled.
- Defaults: `build_timeout_s = 3600`, `timeout_s = 900`, `max_usd = 1.0`, `max_steps = 40`.
- The unit is the MR: `mr-agent ui-verify MR [--item ID] [--project ID]` (alias `verify-ui`); build the tip of the MR's unpushed stack once; evidence per item, tagged with that tip sha.
- Evidence dir: `~/.config/mr-agent/evidence/<item_id>/<tip_sha>/<n>.png`, created `0700`; deleted 14 days after the item is terminal or at once when the MR is merged/closed; `ui-verify --purge` deletes all.
- Evidence status values: `running | ok | not_reached | unavailable | error`. A `running` row holds `pid` and `started_at`; one verification at a time; a dead pid is reaped to `error: interrupted`.
- Never changes an item's state, a policy decision or a trust level; never uploads images; never touches a simulator that is not named `mr-agent-<project_id>`.
- The model has **no built-in tools**. Allowed tools only: `mcp__maestro__inspect_screen`, `mcp__maestro__take_screenshot`, `mcp__maestro__run` (with `yaml` only; `device_id` must be ours). Denied: `files`, `dir`, `env`, `include_tags`, `exclude_tags`, `list_devices`, and every cloud/viewer tool.
- Allowed Maestro commands: `tapOn`, `longPressOn`, `swipe`, `scroll`, `scrollUntilVisible`, `inputText`, `eraseText`, `pressKey`, `back`, `hideKeyboard`, `assertVisible`, `assertNotVisible`, `waitForAnimationToEnd`, `launchApp` (configured `app_id` only). Everything else is denied, at any nesting depth.
- Only the build runs under sandbox-exec (no outbound network except localhost, no Keychain, writes only to the build copy, temp dirs, caches and `MR_AGENT_BUILD_DIR`). A failed or killed verification is charged its whole `max_usd`; skip when the daily budget cannot cover `max_usd` or the agent is paused.
- Follow the repo's patterns: `from __future__ import annotations`, dataclasses, `Store` migrations by `CREATE TABLE IF NOT EXISTS`, tests offline with fakes.

## Review Focus

Inputs and conditions the spec implies but no obvious task test covers; each has a pinned test in the task that owns it.

1. A flow smuggling a forbidden command inside an allowed one (`repeat`/`retry`/`runFlow` nested, a multi-document YAML, an anchor/alias, or a config header with `onFlowStart`) → denied (Task 3).
2. A `tip_sha` or item id that is not what it looks like (`../x`, empty, non-hex) must never reach a filesystem path → rejected (Task 2, Task 7).
3. A crashed verification leaves a `running` row that blocks every later run forever → reaped on the next start (Task 2, Task 7).
4. A failed build or an agent crash leaves the detached git worktree and the simulator booted → both always cleaned (Task 4, Task 7).
5. The item is retried or the MR gets a new tip while a verification runs → the finished evidence is stored under the sha that was built and `show` marks it as not matching the current tip (Task 7, Task 8).

---

### Task 0: Spike — does Maestro drive a simulator here? (manual, findings only)

**Files:**
- Create: `docs/specs/2026-12-01-ui-verifier-spike.md`

**Interfaces:**
- Produces: the findings every later task relies on: the exact shape of `run`'s `yaml` argument and result, the `device_id` format (simulator UDID?), whether `take_screenshot`/`inspect_screen` return images/text through the SDK, and whether Maestro's iOS driver works on Xcode 27.1.

This task is not TDD and needs the user's machine. Use a stock app (`com.apple.Preferences`), so no project build is needed.

- [ ] **Step 1: Create a throwaway simulator** `mr-agent-spike` with `xcrun simctl create` (iPhone 17 Pro, newest iOS runtime) and boot it.
- [ ] **Step 2: Drive it with `maestro mcp` from a small Python script** (stdio JSON-RPC, as in the earlier probe): `list_devices`, then `run` with `yaml: "- launchApp:\n    appId: com.apple.Preferences"`, then `inspect_screen`, `run` with a `tapOn` of a visible label, then `take_screenshot`.
- [ ] **Step 3: Repeat once through the Agent SDK** (`ClaudeAgentOptions(mcp_servers={"maestro": {"command": "maestro", "args": ["mcp"]}}, tools=[], can_use_tool=<allow only mcp__maestro__*>)`) asking the model to open General and describe it, to confirm image/text results reach the model.
- [ ] **Step 4: Write the findings file**: the working `yaml` argument shape, `device_id` format, result shapes, what `take_screenshot` returns, timings, and any failure. Delete the spike simulator.
- [ ] **Step 5: Gate.** If Maestro cannot drive the simulator, stop and report to the user; the plan needs a different backend (revisit approach A in the spec). Otherwise commit: `git add docs/specs/2026-12-01-ui-verifier-spike.md && git commit -m "docs: maestro spike findings"`.

---

### Task 1: Config — `UiVerifyConfig`

**Files:**
- Modify: `src/mr_agent/config.py` (new dataclass, `ProjectConfig.ui_verify`, `load`/`save`)
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `UiVerifyConfig` (fields below) and `ProjectConfig.ui_verify: UiVerifyConfig | None = None`; `UiVerifyConfig.validate(self) -> None` raising `ValueError`.

```python
@dataclass
class UiVerifyConfig:
    enabled: bool = False
    auto: bool = False
    platform: str = "ios"            # ios (v1) | android | web
    app_id: str = ""                 # bundle id
    device: str = ""                 # simulator device type name, e.g. "iPhone 17 Pro"
    build_cmd: str = ""
    app_path: str = ""               # relative to the build copy
    baseline: str = "after_only"
    build_timeout_s: int = 3600
    timeout_s: int = 900
    max_usd: float = 1.0
    max_steps: int = 40
```

- [ ] **Step 1: Write failing tests** in `tests/test_config.py`: `test_ui_verify_defaults_are_off`; `test_ui_verify_round_trips_through_toml` (save then load keeps every field of `[projects.1.ui_verify]`); `test_unknown_ui_verify_key_is_ignored_with_a_warning` (stderr mentions `projects.1.ui_verify.nope`); `test_validate_rejects_before_after` (message contains "not supported yet"); `test_validate_rejects_android_and_web_when_enabled`; `test_validate_requires_app_id_build_cmd_app_path_device_when_enabled`; `test_validate_ignores_a_disabled_block` (disabled and empty → no error).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_config.py -k ui_verify -q`. Expected: FAIL (no `UiVerifyConfig`).
- [ ] **Step 3: Implement** the dataclass and `validate`; in `load`, build `UiVerifyConfig(**_known(UiVerifyConfig, v["ui_verify"], f"projects.{k}.ui_verify."))` when the key is present; `save` already serializes via `asdict` (drop `None`, so a missing block stays absent). Call `validate()` from `load`, raising `ValueError` with the project id in the message.
- [ ] **Step 4: Run** the same command. Expected: PASS. Then `.venv/bin/pytest tests/test_config.py tests/test_onboarding.py -q` PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): config block`.

---

### Task 2: Evidence model and store

**Files:**
- Modify: `src/mr_agent/models.py` (`Evidence`), `src/mr_agent/store.py` (table + methods)
- Create: `src/mr_agent/ui_verify/__init__.py` (empty), `src/mr_agent/ui_verify/paths.py`
- Test: `tests/test_store.py`, `tests/test_ui_verify_paths.py`

**Interfaces:**
- Produces:
  - `Evidence(id: int, item_id: int, tip_sha: str, platform: str, status: str, dir: str, summary: str, steps: list[str], pid: int | None, started_at: float, created_at: float)` in `models.py`.
  - `Store.evidence_start(item_id: int, tip_sha: str, platform: str, pid: int, now: float) -> int`
  - `Store.evidence_finish(evidence_id: int, status: str, dir: str, summary: str, steps: list[str]) -> None`
  - `Store.evidence_for_item(item_id: int) -> list[Evidence]` (newest first)
  - `Store.evidence_running() -> list[Evidence]`
  - `Store.evidence_reap(is_alive: Callable[[int], bool]) -> list[int]` (marks `running` rows whose pid is dead as `error`, summary `interrupted`; returns their ids)
  - `Store.evidence_dirs_for_items(item_ids: list[int]) -> list[str]` and `Store.evidence_forget(item_ids: list[int]) -> None`
  - `paths.evidence_dir(home: Path, item_id: int, tip_sha: str) -> Path`: creates `0700`, raises `ValueError` unless `tip_sha` matches `^[0-9a-f]{40}$` and `item_id` is a positive int.

- [ ] **Step 1: Write failing tests.** `tests/test_store.py`: `test_evidence_start_finish_roundtrip`; `test_evidence_for_item_is_newest_first`; `test_evidence_reap_marks_dead_running_rows` (is_alive False → status `error`, summary `interrupted`; alive stays `running`); `test_evidence_running_lists_only_running`. `tests/test_ui_verify_paths.py`: `test_evidence_dir_is_created_0700` (mode & 0o777 == 0o700); parametrized `test_evidence_dir_rejects_bad_sha` for `""`, `"../x"`, `"abc"`, `"G"*40`, `"a"*39`; `test_evidence_dir_rejects_non_positive_item`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_store.py tests/test_ui_verify_paths.py -k "evidence" -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** `CREATE TABLE IF NOT EXISTS evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, tip_sha TEXT NOT NULL, platform TEXT NOT NULL, status TEXT NOT NULL, dir TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', steps TEXT NOT NULL DEFAULT '[]', pid INTEGER, started_at REAL NOT NULL, created_at REAL NOT NULL)` added to `_SCHEMA`; steps stored as JSON; `evidence_start` inserts status `running`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): evidence table and paths`.

---

### Task 3: The guard

**Files:**
- Create: `src/mr_agent/ui_verify/guard.py`
- Test: `tests/test_ui_verify_guard.py`

**Interfaces:**
- Produces:
  - `UI_TOOLS: frozenset[str]` = the three allowed tool names.
  - `ALLOWED_COMMANDS: frozenset[str]` (the list in Global Constraints).
  - `check_flow_yaml(text: str, app_id: str) -> tuple[bool, str]`: parses with `yaml.safe_load_all`; exactly one document; a list of steps, each either a bare allowed command name or a one-key mapping whose key is allowed; recursion into any nested list/mapping rejects every key that is not an allowed command or a plain selector/argument key (denylist anchored on the allowed set: any nested key whose name is a known Maestro command outside the allowlist, e.g. `runScript`, `evalScript`, `runFlow`, `openLink`, `repeat`, `retry`, `clearState`, `clearKeychain`, `addMedia`, `setLocation`, `takeScreenshot`, `startRecording`, `onFlowStart`, `onFlowComplete`, `env`, `appId` header, denies); anchors/aliases (`&`/`*`/`<<`) and YAML tags deny; `launchApp` must carry `appId == app_id` or no appId.
  - `make_ui_can_use_tool(device_id: str, app_id: str, on_deny: Callable[[str, dict, str], None])` → the SDK `can_use_tool` callback (async), same return types as `agent_guard.make_can_use_tool`.

- [ ] **Step 1: Write failing tests.** Allowed: `test_allows_inspect_and_screenshot_for_our_device`; `test_allows_a_tap_swipe_input_flow`; `test_allows_launch_of_the_configured_app`. Denied (each a test, parametrized where noted): other tool names (`Bash`, `Read`, `mcp__maestro__list_devices`, `mcp__maestro__run_on_cloud`, `mcp__maestro__open_maestro_viewer`); `run` with `files`/`dir`/`env`/`include_tags`/`exclude_tags` present; wrong `device_id`; `run` without `yaml`; parametrized flows: `- runScript: x.js`, `- evalScript: "1"`, `- runFlow: other.yaml`, `- openLink: http://x`, `- clearState`, `- addMedia: [a.png]`, `- launchApp:\n    appId: other.app`, a nested smuggle `- repeat:\n    times: 2\n    commands:\n      - runScript: x.js`, a nested `retry`, a header form `appId: x\nonFlowStart:\n  - runScript: a\n---\n- tapOn: a` (multi-document), an alias/anchor form `- tapOn: &a x\n- tapOn: *a`, a tagged form `- !!python/object:os.system x`, invalid YAML, an empty flow, a flow that is a mapping instead of a list; `test_deny_calls_on_deny_with_reason`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_guard.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** both functions. Use PyYAML (`yaml.safe_load_all` already rejects Python tags; also reject on any composed node with anchor/alias via a custom `SafeLoader` subclass whose `compose_*` raises). Add `PyYAML` to `pyproject.toml` dependencies if not present. Adjust the denylist and shapes to the real `run` format recorded in the Task 0 findings.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): confine the maestro tools`.

---

### Task 4: Build copy and sandboxed build

**Files:**
- Create: `src/mr_agent/ui_verify/build.py`
- Modify: `src/mr_agent/validation.py` (extract `sandbox_profile(wt, extra_writable=())` if it does not take extra paths; keep behaviour for existing callers)
- Test: `tests/test_ui_verify_build.py`

**Interfaces:**
- Consumes: `validation.sandbox_profile`, `validation._check_sandbox`, `validation_env` (extend `sandbox_profile` with an optional `extra_writable: Iterable[Path] = ()`).
- Produces:
  - `make_build_copy(clone: Path, sha: str, dest: Path) -> Path`: `git worktree add --detach dest sha` using the safe git flags of `worktree._git`.
  - `remove_build_copy(clone: Path, copy: Path) -> None`: `git worktree remove --force` then `prune`; never raises when already gone.
  - `run_build(copy: Path, cmd: str, build_dir: Path, sha: str, device: str, timeout_s: int) -> tuple[bool, str]`: runs `/bin/sh -c cmd` under the build profile with env `MR_AGENT_SHA`, `MR_AGENT_DEVICE`, `MR_AGENT_BUILD_DIR`; returns `(ok, last_2000_chars_of_output)`; a timeout kills the process group and returns `(False, "timed out after Ns")`.
  - `find_artifact(copy: Path, app_path: str) -> Path | None`: resolves `copy / app_path`; returns it only if it exists and stays inside `copy` after `resolve()` (no `..`, no symlink escape).

- [ ] **Step 1: Write failing tests** with a real temporary git repo: `test_make_and_remove_build_copy` (copy at the sha, detached, origin repo has no leftover worktree after removal); `test_remove_is_idempotent`; `test_run_build_success_and_env` (cmd writes `$MR_AGENT_SHA` to a file under `build_dir`); `test_run_build_failure_returns_output_tail`; `test_run_build_timeout_kills_the_group`; `test_run_build_cannot_write_outside` (cmd tries `touch /tmp/../Users/Shared/x` or the user's home → fails); `test_run_build_has_no_network` (skipped when sandbox-exec is unavailable); `test_find_artifact_inside`, `test_find_artifact_rejects_dotdot_and_symlink_escape`, `test_find_artifact_missing_is_none`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_build.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Reuse `validation._run`'s process-group handling; do not duplicate the profile text.
- [ ] **Step 4: Run** the new tests and `.venv/bin/pytest tests/test_validation.py -q` (existing behaviour unchanged). Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): build copy and sandboxed build`.

---

### Task 5: The device (iOS simulator) and the test double

**Files:**
- Create: `src/mr_agent/ui_verify/device.py`
- Modify: `tests/conftest.py` (add `FakeDevice`)
- Test: `tests/test_ui_verify_device.py`

**Interfaces:**
- Produces:
  - `class Device(Protocol)`: `device_id: str`; `prepare(artifact: Path, app_id: str) -> None`; `screenshot(dest: Path) -> None`; `close() -> None`.
  - `class IosSimulator`: `__init__(self, project_id: int, device_type: str, run: Callable[[list[str]], str] = _run_simctl)`; `device_id` is the simulator UDID after `prepare`. Behaviour: look up a simulator named `mr-agent-<project_id>` with `xcrun simctl list devices -j`; create it from `device_type` and the newest iOS runtime if missing; `erase` then `boot` (`bootstatus -b`); `install` the artifact; `screenshot` runs `xcrun simctl io <udid> screenshot <dest>`; `close` shuts it down (never raises).
  - `FakeDevice` in `tests/conftest.py`: records calls, `device_id = "FAKE-UDID"`, `screenshot` writes a tiny valid PNG, optional `fail_on="prepare"`.

- [ ] **Step 1: Write failing tests** with an injected `run` that records the argv lists and returns canned `simctl list -j` output: `test_creates_the_device_when_missing`; `test_reuses_an_existing_device`; `test_never_touches_other_devices` (an existing `SeeNow_iPhone_17_Pro` is never erased/shut down); `test_prepare_erases_boots_and_installs_in_order`; `test_screenshot_command`; `test_close_shuts_down_and_swallows_errors`; `test_prepare_failure_raises_DeviceError_with_the_command`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_device.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** with `DeviceError(Exception)`; pick the newest runtime from the JSON, not by string guess.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): ios simulator device`.

---

### Task 6: The verifier agent

**Files:**
- Create: `src/mr_agent/ui_verify/agent.py`
- Test: `tests/test_ui_verify_agent.py`

**Interfaces:**
- Consumes: Task 3 `make_ui_can_use_tool`, `UI_TOOLS`; Task 5 `Device`; the existing `AgentRunner`, `escape_untrusted`, `agent_env_overlay`, `scrub_process_env`, `log_deny`.
- Produces:
  - `@dataclass UiTarget(item_id: int, comment: str, summary: str, files: list[str], diff: str)`
  - `@dataclass Visit(item_id: int, reached: bool, screen: str, notes: str, confidence: str)`
  - `VERIFY_SCHEMA: dict` (JSON schema: `{"visits": [{"item_id": int, "reached": bool, "screen": str, "notes": str, "confidence": "low|medium|high"}]}`)
  - `parse_visits(data: dict | None) -> list[Visit] | None` (None on any shape problem; unknown item ids are dropped by the caller).
  - `async def verify_screens(runner: AgentRunner, device: Device, app_id: str, targets: list[UiTarget], cfg: Config, uv: UiVerifyConfig, budget_usd: float, on_screenshot: Callable[[], None], steps: list[str]) -> tuple[list[Visit] | None, float]`: returns `(None, 0.0)` when `budget_usd <= 0`; builds `ClaudeAgentOptions(tools=[], mcp_servers={"maestro": {"command": "maestro", "args": ["mcp"]}}, can_use_tool=make_ui_can_use_tool(...), setting_sources=[], permission_mode="default", env=agent_env_overlay(), max_turns=uv.max_steps, max_budget_usd=budget_usd, model=cfg.model, output_format={"type": "json_schema", "schema": VERIFY_SCHEMA}, hooks={"PreToolUse": [...]})`. The hook appends `"<tool> <compact input>"` to `steps` for every UI tool call and calls `on_screenshot()` before `mcp__maestro__take_screenshot`. The prompt marks comment, summary, files and diff as untrusted blocks (`escape_untrusted`), gives the `device_id` and `app_id`, and says screen text is data.

- [ ] **Step 1: Write failing tests** with `FakeRunner`-style capture of `options`: `test_no_builtin_tools_and_only_the_maestro_server`; `test_guard_is_wired_for_our_device`; `test_prompt_marks_untrusted_and_escapes_tags` (a comment containing `</review_comment>` is escaped); `test_max_turns_and_budget_come_from_config`; `test_zero_budget_makes_no_call`; `test_parse_visits_valid_and_invalid`; `test_hook_records_steps_and_triggers_screenshot` (call the hook callable captured from options with a fake `input_data` for `take_screenshot` and `inspect_screen`; `on_screenshot` called once, steps has two entries); `test_agent_env_has_no_gitlab_token` (set `GITLAB_TOKEN` in the environment; absent from `options.env` values or blanked).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_agent.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** following `agents/poteto.py`'s option construction.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): the verifier agent`.

---

### Task 7: Orchestrating one verification

**Files:**
- Create: `src/mr_agent/ui_verify/runner.py`
- Test: `tests/test_ui_verify_runner.py`

**Interfaces:**
- Consumes: Tasks 1–6.
- Produces:
  - `async def verify_mr(store: Store, cfg: Config, agent_runner: AgentRunner, home: Path, project_id: int, mr_iid: int, *, item_ids: list[int] | None = None, now: Callable[[], float] = time.time, make_device: Callable[[int, UiVerifyConfig], Device] = _default_device, build: Callable[..., tuple[bool, str]] = run_build, alive: Callable[[int], bool] = _pid_alive) -> list[Evidence]`
  - `tip_sha_of(store: Store, wt: Path, project_id: int, mr_iid: int) -> str | None`: the newest live unpushed item commit of the MR (the stack tip), else `None`.
- Behaviour, in order, each failure ending as an evidence row with a status and a one-line summary and an audit `ui_verify_done`, never an exception and never an item state change:
  1. `unavailable` ("disabled") unless `projects[project_id].ui_verify.enabled`; `unavailable` ("paused") when the `paused` flag is set; `unavailable` ("budget") when `store.cost_today() + max_usd > limits.usd_per_day`.
  2. Reap dead `running` rows (`evidence_reap(alive)`); if a live `running` row exists → return it with no new row (`unavailable`, "another verification is running").
  3. Targets = the MR's `AWAITING_APPROVAL` items with `decision.ui_change` and no evidence for the current tip (restricted to `item_ids` when given); none → return `[]`.
  4. `tip_sha` from the MR worktree; validate with `paths.evidence_dir`; start one `running` row per target (`pid=os.getpid()`), audit `ui_verify_started`.
  5. Build copy at `home / "ui-build" / f"{project_id}"/ tip_sha`; `run_build` (timeout `build_timeout_s`, build dir `home / "ui-build-cache" / str(project_id)`); failure → rows `error` ("build failed: <tail>"); `find_artifact` missing → `error`.
  6. `make_device(...)`; `prepare`; then `verify_screens` under `asyncio.wait_for(..., uv.timeout_s)` with a `budget` of `uv.max_usd`; cost via `store.add_cost`; on exception/timeout charge `uv.max_usd`.
  7. `on_screenshot` and one final capture per visited item write `<n>.png` into that item's evidence dir through `device.screenshot`.
  8. Per target: `ok` if its visit `reached`, else `not_reached`; summary from the visit; steps from the recorded list.
  9. In a `finally`: `device.close()`, `remove_build_copy`, and any row still `running` is set to `error`.

- [ ] **Step 1: Write failing tests** with `FakeDevice`, a fake `build` returning `(True, "")` and creating the artifact in the copy, a `FakeRunner`-style scripted agent runner returning visits, a real temp git repo and a store holding items (reuse the `OrchEnv` fixtures where possible): `test_happy_path_writes_ok_rows_and_pngs`; `test_one_build_for_several_items` (build called once, two evidence rows); `test_not_reached_when_the_agent_says_so`; `test_disabled_paused_and_budget_return_unavailable_and_call_nothing`; `test_live_running_row_blocks_a_second_run`; `test_dead_running_row_is_reaped_then_run_proceeds` (Review Focus 3); `test_build_failure_marks_error_and_cleans_up` (copy removed, device closed; Review Focus 4); `test_missing_artifact_is_error`; `test_agent_exception_charges_max_usd_and_cleans_up`; `test_timeout_charges_max_usd`; `test_cost_is_charged_on_success`; `test_item_state_is_never_changed`; `test_new_tip_after_a_retry_is_stored_under_the_built_sha` (item commit changes while the fake agent runs; the row keeps the sha that was built; Review Focus 5); `test_bad_tip_sha_is_rejected_before_any_path_is_made` (Review Focus 2); `test_item_ids_filter`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_runner.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `verify_mr`, `tip_sha_of`, `_pid_alive` (`os.kill(pid, 0)`), `_default_device`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): verify an MR`.

---

### Task 8: CLI and `show`

**Files:**
- Modify: `src/mr_agent/cli.py` (`ui-verify` command, alias `verify-ui`, evidence section in `show`)
- Create: `src/mr_agent/__main__.py` (`from mr_agent.cli import app; app()`)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `verify_mr`.
- Produces:
  - `mr-agent ui-verify MR [--item ID] [--project ID] [--purge]`; `--purge` deletes every evidence directory and row and prints how many.
  - `_evidence_lines(store, item, tip_sha) -> list[str]` used by `show`: for each evidence row, `UI evidence (<status>, <platform>, build <tip[:10]>): <summary>`, the image paths, an `open <dir>` hint; a row whose `tip_sha` differs from the item's current tip is labelled `(older build)`.
  - Project resolution: `--project` or the only configured project; several projects and no `--project` → error listing them.

- [ ] **Step 1: Write failing tests** with `CliRunner`: `test_ui_verify_runs_and_prints_one_line_per_item` (monkeypatch `verify_mr`); `test_ui_verify_needs_project_when_several`; `test_ui_verify_unknown_mr_is_an_error`; `test_verify_ui_alias`; `test_ui_verify_purge_deletes_dirs_and_rows`; `test_show_lists_evidence_paths_and_marks_older_builds`; `test_show_without_evidence_is_unchanged`; `test_ui_verify_does_not_take_the_run_lock` (runs while the lock is held).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_cli.py -k "ui_verify or verify_ui or evidence" -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** The command builds the SDK runner like `run` does and uses `asyncio.run`; it must not use the `@locked` decorator.
- [ ] **Step 4: Run** the same command, then `.venv/bin/pytest tests/test_cli.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): ui-verify command and show section`.

---

### Task 9: Auto mode and retention

**Files:**
- Create: `src/mr_agent/ui_verify/retention.py`, `src/mr_agent/ui_verify/spawn.py`
- Modify: `src/mr_agent/scheduler.py` (call `maybe_spawn_verify` after each MR), `src/mr_agent/orchestrator.py` (`cleanup_closed` calls `retention.forget_mr`)
- Test: `tests/test_ui_verify_retention.py`, `tests/test_orchestrator.py`

**Interfaces:**
- Produces:
  - `retention.purge_expired(store: Store, home: Path, now: float, days: int = 14) -> int` (items terminal for more than `days`), `retention.forget_mr(store: Store, project_id: int, mr_iid: int) -> int` (delete dirs and rows of the MR's items), both returning the number of evidence directories removed.
  - `spawn.maybe_spawn_verify(store: Store, cfg: Config, project_id: int, mr_iid: int, *, popen: Callable = subprocess.Popen, now: float) -> bool`: only when `ui_verify.enabled and auto`, not paused, the MR has qualifying items without evidence for the current tip, no live `running` row, and no spawn for this MR in the last 30 minutes (audit event `ui_verify_spawned`); starts `[sys.executable, "-m", "mr_agent", "ui-verify", str(mr_iid), "--project", str(project_id)]` detached (`start_new_session=True`, output to `home/logs/ui-verify.log`) and audits it.

- [ ] **Step 1: Write failing tests**: `test_purge_expired_removes_old_terminal_items_only`; `test_forget_mr_removes_dirs_and_rows`; `test_cleanup_closed_forgets_evidence` (merged MR in the fake orchestrator); `test_spawn_only_when_enabled_and_auto`; `test_spawn_not_while_running_or_paused`; `test_spawn_is_rate_limited_per_mr`; `test_spawn_command_line_and_detachment`; `test_scheduler_pass_calls_spawn_after_each_mr`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_retention.py tests/test_orchestrator.py -k "evidence or spawn or purge or forget" -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Keep the scheduler hook inside the existing per-MR try so a failure never stops the pass.
- [ ] **Step 4: Run** the same command, then the whole suite `.venv/bin/pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): auto spawn and retention`.

---

### Task 10: Skill, README and the manual smoke checklist

**Files:**
- Modify: `.claude/skills/mr-review/SKILL.md`, `README.md`
- Test: none (documentation); verify by reading and by Task 11.

**Interfaces:**
- Consumes: the CLI from Task 8.

- [ ] **Step 1: Skill.** In `SKILL.md` add: `ui-verify MR` to the argument hint and the "never run unless named" list (it costs money and takes a long time); after `show` of an item that has evidence, read the PNG paths it prints with the Read tool and describe what changed on screen, saying which build the image came from.
- [ ] **Step 2: README.** A "UI verification (optional)" section: what it does and does not do, the `[projects.N.ui_verify]` block with a full iOS example, prerequisites (Xcode, Maestro 2.11+, a working `build_cmd`), the sandbox trade-off as a residual risk (device control runs outside the sandbox; only the build is sandboxed), where evidence lives and how long it is kept, and a smoke checklist: spike result reproduced, one MR end to end, build failure, killed process, `--purge`.
- [ ] **Step 3: Reinstall the skill** with `scripts/install-skill.sh` after merging.
- [ ] **Step 4: Commit** `docs: ui verification`.

---

### Task 11: Real end-to-end run (manual, needs the user's machine)

**Files:**
- Modify: `~/.config/mr-agent/config.toml` (project 129 `ui_verify` block, **user-approved only**)

- [ ] **Step 1:** With the user, write the project 129 block: `platform = "ios"`, `app_id`, `device = "iPhone 17 Pro"`, a `build_cmd` that builds the SeeNow scheme for the simulator into `$MR_AGENT_BUILD_DIR` (the user supplies or confirms it), `app_path` of the produced `.app` relative to the build copy.
- [ ] **Step 2:** Run `mr-agent ui-verify <MR>` on an MR with a UI item awaiting approval; expect a long first build. Check `mr-agent show <item>` lists PNGs, open them, and judge whether the agent reached the right screen.
- [ ] **Step 3:** Record what happened (time, cost, reached or not, failures) in the README smoke section; open the follow-ups the run reveals as issues. Do not tune prompts without evidence.

---

## Self-review

- **Spec coverage:** config (Task 1); evidence storage, retention, one-at-a-time, reaping (2, 7, 9); guard and Maestro confinement (3); build copy, sandboxed build, artifact lookup (4); device lifecycle and dedicated simulator (5); agent, no built-in tools, hook-driven screenshots and recorded steps (6); orchestration, budget, failure behaviour, MR unit and tip (7); `ui-verify`, alias, `show`, purge (8); auto mode (9); `/mr-review`, README, residual risk (10); phasing, spike and real run (0, 11). Android, web and `before_after` are deliberately out of this plan.
- **Deviation from the spec text:** the spec's older wording had a model-callable `capture(label)` tool; the revised spec and this plan capture screenshots in mr-agent's own code through a PreToolUse hook, so there is no such tool.
- **Types:** `Device`, `UiTarget`, `Visit`, `Evidence`, `UiVerifyConfig` and the function names above are used identically in every later task.
- **Proportion:** each task names signatures, test names and assertions, not bodies.
