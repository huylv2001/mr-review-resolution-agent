# UI verification on Android (and several platforms per project) — design

Status: draft for approval · 2026-12-02. Builds on `2026-12-01-ui-verifier-design.md`. Web and real devices are separate,
later pieces; `ui-verify --all` is another.

## Intent
The user wants to **choose the verification platform**, and projects differ: some are iOS only, some Android only, and a
Kotlin Multiplatform app needs both. So a project can enable several platforms, each with its own app id, device and build,
and the user can pick one on the command line.

## Goals / non-goals
- Android emulator support through the same Maestro backend, same agent, same guard, same evidence.
- A project configures one or more platforms; `mr-agent ui-verify MR [--platform ios|android]` runs the chosen one, or all
  configured ones, one after the other (one device at a time on the machine).
- Existing single-platform configs keep working unchanged.
- Non-goals: web, real devices (Android over `adb` is a natural next piece), parallel platforms.

## Configuration
The common settings stay in `[projects.N.ui_verify]` (`enabled`, `auto`, the budget and timeouts). Each platform is its own
sub-table:

```toml
[projects.7.ui_verify]
enabled = true
max_usd = 1.0

[projects.7.ui_verify.ios]
app_id = "com.example.MyApp"
device = "iPhone 17 Pro"
build_cmd = "..."          # leaves the .app inside the build copy
app_path = "out/MyApp.app"

[projects.7.ui_verify.android]
app_id = "com.example.myapp"             # the package name
device = "pixel_6"                        # avdmanager device profile of the dedicated AVD
image = "system-images;android-35;google_apis;arm64-v8a"   # must already be installed (no downloads)
build_cmd = "./gradlew :app:assembleDebug && mkdir -p out && cp app/build/outputs/apk/debug/app-debug.apk out/"
app_path = "out/app-debug.apk"
```
**Compatibility:** the old flat form (`platform`, `app_id`, `device`, `build_cmd`, `app_path` directly under
`[projects.N.ui_verify]`) is read as a single target of that platform. Mixing the flat form and a platform sub-table is a
config error. `platform = "web"` is still rejected ("not supported yet").

## The Android driver
A dedicated AVD `mr-agent-<project id>` (never the user's own), created with `avdmanager create avd` from `image` and
`device` if it does not exist. If the system image is not installed, verification is `unavailable` with the exact
`sdkmanager "<image>"` command to run; nothing is downloaded by mr-agent.
- **Start:** `emulator -avd mr-agent-<id> -port <even port> -no-window -no-audio -no-boot-anim -wipe-data
  -no-snapshot` on a fixed port, so the serial (`emulator-<port>`) is known; wait for `adb wait-for-device` and
  `sys.boot_completed`, with a timeout. Exact flags for Apple silicon are fixed by the spike.
- **Install:** `adb -s <serial> install -r -t <apk>`. **Screenshot:** `adb -s <serial> exec-out screencap -p` into the
  evidence file (mr-agent's own code, as on iOS). **Close:** `adb -s <serial> emu kill`, never raising.
- Maestro's `device_id` is the serial. The same `Device` protocol as iOS, so the agent, guard, runner and evidence do not change.
- Tools needed on `PATH`: `maestro`, `adb`, `emulator`, `avdmanager` (iOS: `maestro`, `xcrun`); a missing one is `unavailable` before any build.

## What changes in shared code
- `UiVerifyConfig` gains per-platform targets; `verify_mr(..., platform)` verifies one platform; the CLI loops platforms.
- **Evidence is per platform:** a row for (item, tip, platform); "settled" means ok or not_reached **on that platform**.
  The evidence directory gains a platform level, `evidence/<item>/<tip>/<platform>/N.png` (rows keep their stored `dir`, so
  existing iOS evidence stays readable). The build copy is per platform: `ui-build/<project>/<platform>/<tip>`.
- `show` already prints the platform of every evidence row.
- The one-verification-at-a-time rule stays global (one claim for the whole run, all platforms in turn).
- Budget: each (MR, platform) run has its own `max_usd` reservation.

## Security
The same guard and flows apply (the package name is pinned by `launchApp`). Android specifics to document as residual risk:
the emulator reaches the Mac's loopback through the alias `10.0.2.2` (so a service listening on localhost on the Mac,
including Maestro's viewer on port 9999, is reachable from the app, as it already is from an iOS simulator), and the Back
navigation can leave the app like Home on iOS. The AVD is erased at every start.

## Open items (a spike inside the plan)
- The `avdmanager`/`emulator` flags that boot a headless arm64 AVD reliably and how long it takes.
- That Maestro's Android driver installs and drives that emulator (`list_devices`, `inspect_screen`, `take_screenshot`, `run`
  with the same two-document flow), with a stock app (`com.android.settings`), before any project build.
- The serial/port handling when the user already runs an emulator on the default port.
