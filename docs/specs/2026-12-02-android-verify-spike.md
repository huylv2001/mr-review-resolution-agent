# Android UI verification: spike findings (Task 0)

Date: 2026-12-02. Throwaway AVD `mr-agent-spike`, deleted afterwards.

## Environment
- SDK at `~/Library/Android/sdk`: emulator 37.2.12, platform-tools 37.0.1, cmdline-tools/latest,
  system-images android-35 (google_apis, google_apis_playstore) arm64-v8a.
- Homebrew ships a *different* SDK (avdmanager/sdkmanager/adb 35) that does not see these images.
  `avdmanager` from PATH fails with "Package path is not valid ... null".
  **Rule: always use `$SDK/emulator/emulator`, `$SDK/platform-tools/adb`, `$SDK/cmdline-tools/latest/bin/avdmanager`; never PATH.**
  Preflight: check those three files exist, the chosen system image directory exists, and `maestro` is on PATH.

## Results
- Headless boot (`-no-window -no-audio -no-snapshot -port 5580`): ready in about 25 s.
- Device id seen by Maestro and adb: `emulator-<port>`; the AVD name is readable with `adb -s emulator-<port> emu avd name`
  (used to prove a serial is our `mr-agent-<id>` AVD before touching it).
- Maestro MCP drives it: `run` (launch, tapOn), `inspect_screen`, `take_screenshot` all worked.
- Screenshots taken by mr-agent: `adb -s <serial> exec-out screencap -p` returns a valid PNG.
- Model through the Agent SDK (clean env, same guard/allowlist idea as iOS): task "back, open Display, report title and first row"
  succeeded in 11 turns for **$0.177**; answer `{"title": "Display & touch", "first_row": "Brightness level"}`.
  A first attempt with a $0.5 cap hit `Reached maximum budget`, so the cap stays a hard stop and a single Android screen costs
  a few tenths of a dollar with several retries (the model retried `tapOn` and scrolled four times).
- `appId` for Maestro flows on Android is the package name (`com.android.settings`); flows need two YAML documents as on iOS.

## Consequences for the plan
- All Android tool paths come from the SDK root, resolved once (`sdk_root()`), not from PATH.
- Stop = `adb -s <serial> emu kill`, then confirm the process is gone; delete is `avdmanager delete avd -n <name>`.
- Token budgets must allow roughly 11 turns per screen; the default `ui_verify.max_tokens` is kept.
