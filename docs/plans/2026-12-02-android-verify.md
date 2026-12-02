# UI Verification on Android (several platforms per project) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a project verify UI on an Android emulator as well as an iOS simulator, with the platforms configured per project and chosen on the command line.

**Architecture:** A new `AndroidEmulator` implements the existing `Device` protocol (dedicated AVD, headless boot, `adb` install and screenshot, Maestro for the interaction). The config gains per-platform targets (`[projects.N.ui_verify.ios]`, `.android`) while the old flat form keeps working. `verify_mr` verifies exactly one platform; the CLI loops the configured platforms. Evidence, build copies and the "settled" check become per platform.

**Tech Stack:** Python 3.14, Maestro 2.11 (`maestro mcp`), Android SDK command-line tools (`adb`, `emulator`, `avdmanager`), existing `claude-agent-sdk` seam, SQLite, Typer, pytest.

**Spec:** `docs/specs/2026-12-02-android-verify-design.md` (read it first) and `docs/specs/2026-12-01-ui-verifier-design.md`.

## Global Constraints

- Platforms: `ios` and `android` are supported; `web` stays rejected with "not supported yet". `baseline` stays `after_only`.
- Config shape: common keys in `[projects.N.ui_verify]` (`enabled`, `auto`, budgets, timeouts); per-platform keys in `[projects.N.ui_verify.<platform>]`: `app_id`, `device`, `build_cmd`, `app_path` and, for android only, `image` (an installed `system-images;android-<api>;<variant>;<abi>` package id). The old flat form (`platform` + `app_id`, `device`, `build_cmd`, `app_path`, `image` directly under `ui_verify`) is read as one target. Mixing the flat form and a platform sub-table is a `ValueError`.
- The dedicated AVD is named `mr-agent-<project id>`; the dedicated simulator stays `mr-agent-<project id>`. Never touch, attach to or kill a device that is not ours.
- Tools required before any build: ios `maestro`, `xcrun`; android `maestro`, `adb`, `emulator`, `avdmanager`. A missing tool or an uninstalled system image is `unavailable` with the exact fix, and nothing is downloaded.
- Android serial is `emulator-<port>` with an even port in 5580–5680 that is free; Maestro's `device_id` is that serial.
- Evidence directory: `<home>/evidence/<item_id>/<tip_sha>/<platform>/N.png` (mode `0700`); `platform` must be one of the supported platforms. Existing rows keep their stored `dir`.
- Build copy: `<home>/ui-build/<project id>/<platform>/<tip_sha>`.
- "Settled" (not verified again for a tip) is per platform: an `ok` or `not_reached` row for **that** platform.
- One verification at a time (the atomic claim) and the per-(MR, platform) budget reservation are unchanged.
- The guard, the allowed Maestro commands and the screenshot-by-mr-agent rule are unchanged.
- Follow the repo's patterns; tests are offline with fakes; `.venv/bin/pytest -q`.

## Review Focus

1. A project that still has the old flat iOS config must verify exactly as before; a config mixing both forms must be rejected (Task 1).
2. Evidence settled on one platform must not hide missing evidence on the other (Task 2).
3. A crashed run can leave our emulator running or a stale AVD lock: the next `prepare` must cope, and `close` must always stop our emulator process (Task 3).
4. A device that is not ours (the user's own emulator on the default port, a physical device) must never be used or killed (Task 3).
5. The `platform` path component must not allow path tricks (Task 2).

---

### Task 0: Spike — does Maestro drive a headless arm64 emulator here? (manual, needs this Mac; no download)

**Files:**
- Create: `docs/specs/2026-12-02-android-verify-spike.md`

**Interfaces:**
- Produces: the exact `avdmanager create avd` and `emulator` flags that boot a headless arm64 AVD from `system-images;android-35;google_apis;arm64-v8a` (already installed), the boot time, how to wait for `sys.boot_completed`, how Maestro names the device and drives it (`list_devices`, `inspect_screen`, `take_screenshot`, `run` with the two-document flow), how `adb exec-out screencap -p` behaves, and how to stop the emulator cleanly.

- [ ] **Step 1:** Create a throwaway AVD `mr-agent-spike` from the installed image with `avdmanager` (device profile `pixel_6`), boot it with `emulator -avd mr-agent-spike -port 5580 -no-window -no-audio -no-boot-anim -no-snapshot -wipe-data` and wait for `adb -s emulator-5580 shell getprop sys.boot_completed` to print `1`. Record the working flags and the time.
- [ ] **Step 2:** Drive it with `maestro mcp` from a small Python JSON-RPC client (as in the iOS spike): `list_devices` (must show `emulator-5580`), then `run` with `appId: com.android.settings` / `---` / `- launchApp` and a `tapOn`, `inspect_screen`, `take_screenshot`. Note the first-run driver installation time.
- [ ] **Step 3:** Repeat once through the Agent SDK with `tools=[]`, the Maestro MCP server and a `can_use_tool` that allows only `mcp__maestro__*` for that device, asking the model to open one Settings screen and name its title (small budget).
- [ ] **Step 4:** Check `adb -s emulator-5580 exec-out screencap -p > /tmp/x.png` produces a valid PNG; stop with `adb -s emulator-5580 emu kill` and confirm no `qemu`/`emulator` process remains; delete the AVD.
- [ ] **Step 5: Gate.** Write the findings file. If Maestro cannot drive the emulator or it will not boot headless, stop and report to the user. Otherwise commit `docs: android spike findings`.

---

### Task 1: Config — per-platform targets and Android

**Files:**
- Modify: `src/mr_agent/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `@dataclass PlatformTarget: app_id: str = ""; device: str = ""; build_cmd: str = ""; app_path: str = ""; image: str = ""`
  - `UiVerifyConfig.targets: dict[str, PlatformTarget]` (filled from the `ios`/`android` sub-tables) and a new flat field `image: str = ""`
  - `UiVerifyConfig.resolved_targets(self) -> dict[str, PlatformTarget]`: the sub-table targets, or the flat form as one target keyed by `self.platform`
  - `validate()`: when enabled, platforms must be `ios` or `android` (`web` → "not supported yet"); mixing → `ValueError` naming both forms; required fields per target (ios: `app_id`, `device`, `build_cmd`, `app_path`; android: the same plus `image`)
  - `save()` writes the user-facing shape (`[projects.N.ui_verify.android]`), dropping the empty flat keys when targets exist.

- [ ] **Step 1: Write the failing tests:** `test_flat_ios_config_still_loads_and_resolves_to_one_target` (the existing round trip stays green); `test_platform_tables_load_into_targets` (both `ios` and `android` sub-tables); `test_platform_tables_round_trip_through_toml` (save then load equals, and the file contains `[projects.7.ui_verify.android]`, not `targets`); `test_flat_android_config_is_accepted` (flat with `platform = "android"` and `image`); `test_mixing_flat_and_tables_is_rejected` (Review Focus 1); `test_web_is_still_rejected_in_either_form`; `test_android_requires_an_image_and_the_other_fields` (parametrized over each missing field, message names the platform and field); `test_an_unknown_platform_table_is_rejected` (`[ui_verify.symbian]`); `test_unknown_keys_inside_a_platform_table_warn` (`projects.7.ui_verify.android.nope`); `test_disabled_blocks_are_not_validated`. Update `test_validate_rejects_android_and_web_when_enabled` (android is now valid).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the dataclass, the loader (pop `ios`/`android` sub-tables from the `ui_verify` dict before building `UiVerifyConfig`; reject any other dict-valued key), `resolved_targets`, the validation and the `save()` reshaping.
- [ ] **Step 4: Run** the same file. Expected: PASS.
- [ ] **Step 5: Commit** `feat(config): per-platform ui_verify targets, android allowed`.

---

### Task 2: Per-platform evidence, build copies and the settled check

**Files:**
- Modify: `src/mr_agent/ui_verify/paths.py`, `src/mr_agent/ui_verify/runner.py` (`_targets`, `pending_items`, the build-copy path), `src/mr_agent/ui_verify/spawn.py`
- Test: `tests/test_ui_verify_paths.py`, `tests/test_ui_verify_runner.py`, `tests/test_ui_verify_retention.py`

**Interfaces:**
- Produces: `PLATFORMS = ("ios", "android")` in `paths.py`; `evidence_dir(home, item_id, tip_sha, platform) -> Path` (`<home>/evidence/<item_id>/<tip_sha>/<platform>`, every level `0700`, `ValueError` unless `platform in PLATFORMS`); `runner.pending_items(store, home, project_id, mr_iid, platform: str, item_ids=None)`; `_targets(..., platform)` treats a row as settled only when `e.platform == platform`.

- [ ] **Step 1: Write the failing tests:** `test_evidence_dir_has_a_platform_level_and_is_0700`; parametrized `test_evidence_dir_rejects_an_unknown_platform` for `""`, `"web"`, `"../x"`, `"ios/../../x"`, `"IOS"` (Review Focus 5); `test_settled_on_ios_does_not_hide_missing_android_evidence` (Review Focus 2: an `ok` iOS row for the tip, `pending_items(..., "android")` still returns the item and `(..., "ios")` returns none); `test_a_failed_row_of_the_same_platform_is_retried`; `test_build_copies_are_per_platform` (the fake `build` records the copy path `.../ui-build/1/android/<tip>`); `test_retention_removes_the_platform_directories` (`forget_mr` deletes the whole item tree, existing behaviour with the new depth); update the existing runner tests that read `evidence/<item>/<tip>/N.png` to the new depth.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_paths.py tests/test_ui_verify_runner.py tests/test_ui_verify_retention.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the changes; `verify_mr` receives `platform` in Task 4, so in this task the runner takes it from `uv.resolved_targets()` when there is exactly one target (keeps current callers working).
- [ ] **Step 4: Run** the same files. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): evidence and build copies per platform`.

---

### Task 3: The Android driver

**Files:**
- Create: `src/mr_agent/ui_verify/android.py`
- Test: `tests/test_ui_verify_android.py`

**Interfaces:**
- Consumes: `Device`, `DeviceError` (`device.py`).
- Produces:
  - `sdk_root() -> Path` (`ANDROID_HOME`, then `ANDROID_SDK_ROOT`, then `~/Library/Android/sdk`)
  - `image_dir(sdk: Path, image: str) -> Path` (`system-images;android-35;google_apis;arm64-v8a` → `<sdk>/system-images/android-35/google_apis/arm64-v8a`)
  - `avd_name(project_id: int) -> str` (`mr-agent-<id>`)
  - `class AndroidEmulator(project_id: int, device_profile: str, image: str, *, run: Callable[[list[str]], str] = ..., run_bytes: Callable[[list[str]], bytes] = ..., start: Callable[[list[str]], Any] = ..., sdk: Path | None = None, boot_timeout_s: float = 240.0, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic)` with `device_id` (set by `prepare` to `emulator-<port>`), `prepare(artifact: Path, app_id: str) -> None`, `screenshot(dest: Path) -> None`, `close() -> None`. Satisfies the `Device` protocol.
  - Behaviour of `prepare`, using the flags the Task 0 findings record: (1) the system image directory must exist, else `DeviceError` containing `sdkmanager "<image>"`; (2) create the AVD `mr-agent-<id>` with `avdmanager` if `emulator -list-avds` lacks it; (3) if `adb devices` shows an emulator whose AVD name (`adb -s <serial> emu avd name`) is ours, kill it first; never touch another serial; (4) pick a free even port in 5580–5680 from `adb devices`; (5) start the emulator process with the spike's flags (always `-wipe-data -no-snapshot -no-window -no-audio`); (6) wait until `sys.boot_completed` is `1` or `boot_timeout_s` passes (`DeviceError("emulator did not boot in Ns")`, process killed); (7) `adb -s <serial> install -r -t <apk>`. `screenshot` writes `adb -s <serial> exec-out screencap -p` bytes and validates the PNG signature. `close` runs `adb -s <serial> emu kill`, waits briefly, kills the process if still alive, and never raises.

- [ ] **Step 1: Write the failing tests** with a scripted command double (records every argv, answers `emulator -list-avds`, `adb devices`, `emu avd name`, `getprop`, `install` from canned text, and a fake process object): `test_image_dir_maps_the_package_id`; `test_a_missing_system_image_names_the_sdkmanager_command` (nothing is started); `test_the_avd_is_created_when_missing_and_reused_when_present`; `test_prepare_starts_our_emulator_on_a_free_even_port` (ports 5580 and 5582 busy → 5584); `test_prepare_waits_for_boot_completed_then_installs` (order: start, polls, install; the serial is `emulator-<port>`); `test_boot_timeout_kills_the_process_and_raises` (fake clock); `test_a_leftover_emulator_of_ours_is_killed_first_and_a_foreign_one_is_never_touched` (Review Focus 3 and 4: two serials, only the one whose `avd name` is ours is killed, no argv names the other serial); `test_a_physical_device_in_adb_devices_is_never_used` (a serial not starting with `emulator-`); `test_install_failure_raises_with_the_command`; `test_screenshot_writes_a_png_and_rejects_other_bytes`; `test_close_kills_the_emulator_even_when_adb_fails` and `test_close_before_prepare_does_nothing`; `test_android_emulator_satisfies_the_device_protocol`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_android.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `android.py`, with real default `run`/`run_bytes`/`start` (`subprocess`, `start_new_session=True` so the emulator is not killed by a terminal signal and can be killed as a group).
- [ ] **Step 4: Run** the same file. Expected: PASS. Then `.venv/bin/pytest tests/test_ui_verify_device.py -q`. Expected: PASS (iOS unchanged).
- [ ] **Step 5: Commit** `feat(ui-verify): android emulator driver`.

---

### Task 4: One platform per run, in the runner and the agent

**Files:**
- Modify: `src/mr_agent/ui_verify/runner.py`, `src/mr_agent/ui_verify/agent.py`
- Test: `tests/test_ui_verify_runner.py`, `tests/test_ui_verify_agent.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `verify_mr(store, cfg, agent_runner, home, project_id, mr_iid, *, platform: str | None = None, item_ids=None, now=..., make_device: Callable[[int, str, PlatformTarget], Device] = _default_device, build=..., alive=..., which=...) -> list[Evidence]`: `platform=None` means the project's only target (and `[]` with an `unavailable` row set when several are configured); an unconfigured platform returns `[]`.
  - `_default_device(project_id, platform, target)`: `IosSimulator(project_id, target.device)` or `AndroidEmulator(project_id, target.device, target.image)`.
  - `TOOLS_BY_PLATFORM = {"ios": ("maestro", "xcrun"), "android": ("maestro", "adb", "emulator", "avdmanager")}` replaces `_TOOLS`; the missing-tool summary names the tool.
  - Rows, the build command (`uv`'s target `build_cmd`), the artifact lookup (`target.app_path`), the app id passed to the agent and the evidence directory all use the chosen platform.
  - `verify_screens(..., platform: str = "ios")`: the prompt says "an iOS simulator" or "an Android emulator" and, for Android, that the app id is a package name.

- [ ] **Step 1: Write the failing tests** by parametrizing the existing runner tests over both platforms where it is cheap (`FakeDevice` is reused): `test_android_run_uses_the_android_target` (its `build_cmd`, `app_path`, app id, device class chosen by `make_device(project_id, "android", target)`); `test_each_platform_has_its_own_rows_and_directories`; `test_two_platforms_run_one_after_the_other_with_separate_budgets` (two `verify_mr` calls, each reserving and refunding its own `max_usd`); `test_a_missing_android_tool_is_unavailable_before_the_build` (per tool: `adb`, `emulator`, `avdmanager`); `test_a_missing_system_image_is_unavailable_with_the_fix` (the driver raises `DeviceError` with the sdkmanager command; the row summary contains it); `test_platform_none_with_several_targets_does_nothing_and_says_why`; `test_an_unconfigured_platform_returns_nothing`; `test_the_flat_ios_config_works_unchanged` (Review Focus 1); agent tests: `test_the_prompt_names_the_platform` and `test_default_platform_wording_is_unchanged_for_ios`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_ui_verify_runner.py tests/test_ui_verify_agent.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the changes; keep `make_device` injectable (tests pass a lambda).
- [ ] **Step 4: Run** the same files, then `.venv/bin/pytest tests/test_ui_verify_retention.py tests/test_orchestrator.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui-verify): verify one platform per run, android included`.

---

### Task 5: CLI — `--platform`

**Files:**
- Modify: `src/mr_agent/cli.py` (`ui_verify`)
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `mr-agent ui-verify MR [--platform ios|android] [--item ID] [--project ID] [--purge]`. Without `--platform` every configured platform of the project runs in config order, each as its own `verify_mr(..., platform=p)`; a platform that is not configured is an error listing the configured ones; each printed line is `item <id> [<platform>]: <status> — <summary>`; the exit code is 1 when any row is `error` or `unavailable`. Auto mode (`spawn.maybe_spawn_verify`) is unchanged: the child runs without `--platform`.

- [ ] **Step 1: Write the failing tests** (monkeypatch `cli.verify_mr` as the existing tests do): `test_ui_verify_runs_every_configured_platform_in_order`; `test_platform_option_runs_only_that_platform`; `test_an_unconfigured_platform_is_an_error_listing_the_configured_ones`; `test_lines_carry_the_platform`; `test_exit_code_is_1_if_any_platform_failed_but_the_others_still_ran`; `test_a_single_platform_project_needs_no_option` (backward compatibility); `test_nothing_to_verify_message_names_the_platform`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_cli.py -q -k "ui_verify or platform"`. Expected: FAIL.
- [ ] **Step 3: Implement** the loop and the option.
- [ ] **Step 4: Run** `.venv/bin/pytest tests/test_cli.py tests/test_ui_verify_retention.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cli): ui-verify --platform`.

---

### Task 6: Documentation and the smoke checklist

**Files:**
- Modify: `README.md`, `.claude/skills/mr-review/SKILL.md`

- [ ] **Step 1: README.** In "UI verification": the per-platform config with an iOS and an Android example (placeholders, not any real app), prerequisites for Android (`maestro`, `adb`, `emulator`, `avdmanager`, an installed system image and the exact `sdkmanager` line), what the agent creates (`mr-agent-<id>` AVD), `--platform`, the per-platform evidence layout, and the Android residual risk (emulator reaches the Mac's loopback through `10.0.2.2`; Back can leave the app; the AVD is erased at each start). Extend the smoke checklist with an Android pass.
- [ ] **Step 2: Skill.** `ui-verify MR` mentions `--platform` and that several platforms may run.
- [ ] **Step 3:** Validate that both README config examples load through `UiVerifyConfig` (extract the TOML and call `validate()`), then run `.venv/bin/pytest -q`. Expected: all pass.
- [ ] **Step 4: Commit** `docs: android ui verification`.

---

### Task 7: A real Android run (manual, needs the user's Android project and build command)

**Files:**
- Modify: `~/.config/mr-agent/config.toml` (the project's `ui_verify.android` table, **user-approved only**)

- [ ] **Step 1:** With the user, write the `[projects.N.ui_verify.android]` block for one real project: package name, `image`, a `build_cmd` that leaves the debug APK inside the build copy, `app_path`.
- [ ] **Step 2:** Run `mr-agent ui-verify <MR> --platform android` on an MR with a UI item awaiting approval; open the screenshots; check the emulator is gone afterwards (`adb devices`, `pgrep -f "emulator.*mr-agent"`).
- [ ] **Step 3:** Record time, tokens or cost, and any failure in the README smoke section; open follow-ups the run reveals.

---

## Self-review

- **Spec coverage:** config shape and compatibility → Task 1; per-platform evidence, build copies and settled → Task 2; the Android driver, AVD creation, port choice, boot wait, install, screenshot, cleanup, foreign devices → Task 3; one platform per run, tools preflight, prompt wording → Task 4; `--platform` and looping → Task 5; README, residual risk, smoke → Task 6; the real run → Task 7; the spike gate → Task 0. Web, real devices, `--all` and the token budget are other pieces.
- **Types:** `PlatformTarget`, `resolved_targets`, `PLATFORMS`, `TOOLS_BY_PLATFORM`, `evidence_dir(..., platform)`, `AndroidEmulator`, `verify_mr(..., platform)` are spelled the same in every task.
- **Proportion:** tasks name signatures, behaviours and test names; bodies are left to the implementer.
