import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from mr_agent.ui_verify.guard import ALLOWED_COMMANDS, UI_TOOLS, check_flow_yaml, make_ui_can_use_tool

APP = "vn.x.App"
DEVICE = "ABD8847B-6041-48D8-B7A4-4CD69FE26280"


def flow(*steps: str, app: str = APP) -> str:
    return f"appId: {app}\n---\n" + "\n".join(steps) + "\n"


def ok(text: str) -> bool:
    return check_flow_yaml(text, APP)[0]


# --- the flow text ---

@pytest.mark.parametrize("text", [
    flow("- launchApp"),
    flow("- launchApp:", f"    appId: {APP}"),
    flow("- tapOn: General", "- waitForAnimationToEnd"),
    flow("- tapOn:", "    id: BackButton"),
    flow("- tapOn:", "    text: Save", "    below:", "      text: Title", "    index: 1"),
    flow("- tapOn:", "    point: 50%,90%"),
    flow("- longPressOn: Item"),
    flow("- swipe:", "    direction: UP", "    duration: 400"),
    flow("- scroll"),
    flow("- scrollUntilVisible:", "    element:", "      text: Footer", "    direction: DOWN"),
    flow("- inputText: hello", "- eraseText: 5", "- pressKey: Enter", "- hideKeyboard", "- back"),
    flow("- assertVisible: Done", "- assertNotVisible:", "    id: spinner"),
])
def test_allowed_flows(text):
    assert ok(text), check_flow_yaml(text, APP)[1]


def test_allowed_command_list_is_exactly_the_spec():
    assert ALLOWED_COMMANDS == frozenset({
        "tapOn", "longPressOn", "swipe", "scroll", "scrollUntilVisible", "inputText", "eraseText", "pressKey",
        "back", "hideKeyboard", "assertVisible", "assertNotVisible", "waitForAnimationToEnd", "launchApp"})


@pytest.mark.parametrize("name,text", [
    ("runScript", flow("- runScript: x.js")),
    ("evalScript", flow('- evalScript: "1"')),
    ("runFlow", flow("- runFlow: other.yaml")),
    ("openLink", flow("- openLink: http://x")),
    ("clearState", flow("- clearState")),
    ("clearKeychain", flow("- clearKeychain")),
    ("addMedia", flow("- addMedia: [a.png]")),
    ("setLocation", flow("- setLocation:", "    latitude: 1", "    longitude: 2")),
    ("takeScreenshot", flow("- takeScreenshot: /tmp/x")),
    ("startRecording", flow("- startRecording: x")),
    ("copyTextFrom", flow("- copyTextFrom: x")),
    ("killApp", flow("- killApp")),
    ("assertTrue", flow('- assertTrue: ${1==1}')),
    ("unknown command", flow("- frobnicate: 1")),
])
def test_forbidden_commands(name, text):
    assert not ok(text), name


def test_launch_app_of_another_app_is_denied():
    assert not ok(flow("- launchApp:", "    appId: com.other.app"))


@pytest.mark.parametrize("arg", ["clearState: true", "clearKeychain: true", "permissions: {all: allow}", "arguments: {x: 1}"])
def test_launch_app_extra_arguments_are_denied(arg):
    assert not ok(flow("- launchApp:", f"    appId: {APP}", f"    {arg}"))


@pytest.mark.parametrize("text", [
    # a forbidden command nested in an allowed one (Review Focus 1)
    flow("- repeat:", "    times: 2", "    commands:", "      - runScript: x.js"),
    flow("- retry:", "    commands:", "      - runFlow: a.yaml"),
    flow("- tapOn:", "    text: a", "    commands:", "      - runScript: x.js"),
    flow("- tapOn:", "    text: a", "    runScript: x.js"),
    flow("- scrollUntilVisible:", "    element:", "      text: a", "    onFlowStart:", "      - runScript: x.js"),
    flow("- tapOn:", "    below:", "      runScript: x.js"),
    # JavaScript templating in a string runs in Maestro's engine, with network access
    flow('- inputText: "${http.get(\'http://evil\')}"'),
    flow('- tapOn: "${output.x}"'),
    flow("- assertVisible:", '    text: "${1+1}"'),
])
def test_smuggling_is_denied(text):
    assert not ok(text)


@pytest.mark.parametrize("text", [
    f"appId: {APP}\nonFlowStart:\n  - runScript: a\n---\n- tapOn: a\n",                  # extra config key
    f"appId: {APP}\nenv:\n  X: 1\n---\n- tapOn: a\n",
    f"appId: {APP}\n---\n- tapOn: a\n---\n- runScript: a\n",                              # third document
    "appId: other.app\n---\n- tapOn: a\n",                                                 # wrong app
    "- tapOn: a\n",                                                                         # no config section
    f"appId: {APP}\n",                                                                      # no steps
    f"appId: {APP}\n---\n[]\n",                                                             # empty steps
    f"appId: {APP}\n---\ntapOn: a\n",                                                       # steps is a mapping
    f"- appId: {APP}\n---\n- tapOn: a\n",                                                   # config is a list
    f"appId: {APP}\n---\n- tapOn: &a x\n- tapOn: *a\n",                                     # anchor and alias
    f"appId: {APP}\n---\n- !!python/object/apply:os.system [x]\n",                         # python tag
    f"appId: {APP}\n---\n- tapOn: [unclosed\n",                                            # invalid yaml
    f"appId: {APP}\n---\n" + "- tapOn: a\n" * 400,                                          # absurdly long flow
    "",
])
def test_bad_documents_are_denied(text):
    assert not ok(text)


def test_reason_is_returned():
    allowed, reason = check_flow_yaml(flow("- runScript: x.js"), APP)
    assert not allowed and "runScript" in reason


# --- the tools ---

def run(tool, args, device=DEVICE, app=APP, on_deny=None):
    deny = on_deny if on_deny is not None else (lambda *a: None)
    guard = make_ui_can_use_tool(device, app, deny)
    return asyncio.run(guard(tool, args, None))


def test_ui_tools_are_exactly_three():
    assert UI_TOOLS == frozenset({"mcp__maestro__inspect_screen", "mcp__maestro__take_screenshot", "mcp__maestro__run"})


@pytest.mark.parametrize("tool", ["mcp__maestro__inspect_screen", "mcp__maestro__take_screenshot"])
def test_inspect_and_screenshot_for_our_device_are_allowed(tool):
    assert isinstance(run(tool, {"device_id": DEVICE}), PermissionResultAllow)


def test_run_with_a_valid_flow_is_allowed():
    assert isinstance(run("mcp__maestro__run", {"device_id": DEVICE, "yaml": flow("- tapOn: a")}), PermissionResultAllow)


@pytest.mark.parametrize("tool", [
    "Bash", "Read", "Write", "Task", "WebFetch", "mcp__maestro__list_devices", "mcp__maestro__run_on_cloud",
    "mcp__maestro__open_maestro_viewer", "mcp__maestro__get_cloud_run_status", "mcp__maestro__cheat_sheet",
    "mcp__other__run",
])
def test_every_other_tool_is_denied(tool):
    assert isinstance(run(tool, {"device_id": DEVICE}), PermissionResultDeny)


@pytest.mark.parametrize("extra", [{"files": ["a.yaml"]}, {"dir": "/tmp"}, {"env": {"A": "1"}},
                                   {"include_tags": ["x"]}, {"exclude_tags": ["x"]}, {"unknown": 1}])
def test_run_with_any_extra_argument_is_denied(extra):
    args = {"device_id": DEVICE, "yaml": flow("- tapOn: a"), **extra}
    assert isinstance(run("mcp__maestro__run", args), PermissionResultDeny)


def test_run_without_yaml_is_denied():
    assert isinstance(run("mcp__maestro__run", {"device_id": DEVICE, "files": ["a.yaml"]}), PermissionResultDeny)


@pytest.mark.parametrize("tool,args", [
    ("mcp__maestro__inspect_screen", {"device_id": "97D26928-391B-4214-8A15-4F30A7DBFF96"}),
    ("mcp__maestro__take_screenshot", {}),
    ("mcp__maestro__take_screenshot", {"device_id": DEVICE, "x": 1}),
    ("mcp__maestro__run", {"device_id": "chromium", "yaml": flow("- tapOn: a")}),
])
def test_wrong_device_or_arguments_are_denied(tool, args):
    assert isinstance(run(tool, args), PermissionResultDeny)


def test_deny_reports_to_on_deny():
    seen = []
    res = run("Bash", {"command": "ls"}, on_deny=lambda tool, inp, why: seen.append((tool, inp, why)))
    assert isinstance(res, PermissionResultDeny) and seen and seen[0][0] == "Bash" and seen[0][2]


# --- final review fixes ---

def test_launch_app_scalar_form_must_be_the_configured_app():
    assert ok(flow(f"- launchApp: {APP}"))
    assert not ok(flow("- launchApp: com.apple.mobilesafari"))


@pytest.mark.parametrize("key", ["Home", "Lock", "Power", "Volume Up", "Volume Down", "Back", "home"])
def test_press_key_cannot_leave_the_app(key):
    assert not ok(flow(f"- pressKey: {key}"))
    assert not ok(flow("- pressKey:", f"    key: {key}"))


@pytest.mark.parametrize("key", ["Enter", "Backspace", "Tab"])
def test_press_key_allows_text_entry_keys(key):
    assert ok(flow(f"- pressKey: {key}"))


@pytest.mark.parametrize("text", [
    f"appId: com.evil.app\nappId: {APP}\n---\n- tapOn: a\n",       # which one does Maestro keep?
    f"appId: {APP}\nappId: com.evil.app\n---\n- tapOn: a\n",
    flow("- tapOn:", "    text: a", "    text: b"),
    flow("- launchApp:", f"    appId: {APP}", "    appId: com.evil.app"),
])
def test_duplicate_keys_are_denied(text):
    assert not ok(text)
