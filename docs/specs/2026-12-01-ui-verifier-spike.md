# UI Verifier spike — findings (2026-12-01)

Machine: Xcode 27.1, Maestro 2.11.0, simulator runtime iOS 27.0, throwaway device `mr-agent-spike` (deleted). Stock app
`com.apple.Preferences`. Two probes: a raw JSON-RPC client against `maestro mcp`, and the Agent SDK with
`mcp_servers={"maestro": {"command": "maestro", "args": ["mcp"]}}`, `tools=[]` and a `can_use_tool` allowing only
`mcp__maestro__*` for our device.

**Verdict: Maestro drives the simulator. Approach A is feasible.**

## What works
- `device_id` is the simulator **UDID**. `list_devices` returns *every* simulator on the machine (including the
  user's own `SeeNow_iPhone_17_Pro`) plus a `chromium` browser: the guard must deny `list_devices`.
- `inspect_screen` returns compact JSON (`ui_schema` + `elements`, keys abbreviated `b`, `txt`, `rid`, `a11y`, `c`).
- `take_screenshot` returns an **image block** (`image/jpeg`, ~170–330 KB base64). The model read the title text from it
  ("About"), so image results reach the model through the SDK.
- `run` with `yaml` executes flows. Results are JSON text: `{"success": true, "device_id": ..., "commands_executed": N, ...}`.
- A 4-turn session (inspect, one multi-command flow, screenshot, answer) cost **$0.49**. `max_usd = 1.0` is tight for
  several UI items in one MR.
- Timing: first `run` on a fresh simulator ~46 s (Maestro installs its iOS driver), later runs 8–12 s.

## What differs from the plan (rulings in the ledger)
1. **The `yaml` argument must be a Maestro flow with a config section**: a first document `appId: <id>`, then `---`,
   then the list of commands. A bare command list fails with "Config Section Required". The guard validates exactly
   this two-document shape: document 1 is a mapping whose only key is `appId`, equal to the configured `app_id`;
   document 2 is a list of steps.
2. **Selectors are nested mappings** (`tapOn: {id: BackButton}`, `text`, `point`, `index`). The guard must allow
   selector/argument keys and deny by command name, not by "any nested mapping".
3. **Pick the simulator runtime by compatibility, not by recency.** iPhone 17 Pro cannot be created on iOS 27.1 here
   ("Incompatible device"); only iOS 27.0 lists it in `supportedDeviceTypes`. Choose the newest runtime whose
   `supportedDeviceTypes` contains the configured device type.
4. Tool results contain instruction-like text ("Maestro Viewer is available at http://127.0.0.1:9999/ ... surface this
   link"). Treat tool-result text as data; the prompt says so. `maestro mcp` also starts a local viewer server on
   127.0.0.1:9999.
5. The `simulator-server` stderr lines ("SimulatorKit could not be loaded ... Failed to initialize iOS simulator
   bridge") are noise from the viewer's streaming component; `inspect_screen`, `take_screenshot` and `run` worked.
