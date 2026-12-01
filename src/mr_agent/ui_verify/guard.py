"""Confinement of the Maestro MCP tools used by the UI verifier (spec 2026-12-01-ui-verifier-design.md, Security).

The verifier model has no built-in tools. Its only tools are three Maestro MCP tools, and `run` is accepted only
with an inline `yaml` flow of the shape Maestro requires (a config section with `appId`, then `---`, then a list of
steps) that uses allowlisted commands with allowlisted arguments. This is an allowlist at every level, not a list
of forbidden words: anything not named here is denied. In particular `runScript`/`evalScript`/`${...}` (JavaScript
with network access), `runFlow`, `openLink`, state/keychain/media/location commands, file arguments and the cloud
and viewer tools are all out.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import yaml
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

UI_TOOLS = frozenset({"mcp__maestro__inspect_screen", "mcp__maestro__take_screenshot", "mcp__maestro__run"})

ALLOWED_COMMANDS = frozenset({
    "tapOn", "longPressOn", "swipe", "scroll", "scrollUntilVisible", "inputText", "eraseText", "pressKey",
    "back", "hideKeyboard", "assertVisible", "assertNotVisible", "waitForAnimationToEnd", "launchApp",
})

_MAX_CHARS = 8000
_MAX_STEPS = 100
_MAX_DEPTH = 6

# Selector keys of tapOn / longPressOn / assert* and of the nested relative selectors.
_RELATIVE = {"below", "above", "leftOf", "rightOf", "containsChild", "childOf"}
_SELECTOR = {"text", "id", "point", "index", "enabled", "checked", "focused", "selected", "traits", "label",
             "optional", "repeat", "delay", "retryTapIfNoChange", "waitToSettle", "containsDescendants"} | _RELATIVE
_SWIPE = {"direction", "start", "end", "from", "duration", "label", "text", "id", "point"}
_SCROLL_UNTIL = {"element", "direction", "timeout", "speed", "visibilityPercentage", "centerElement", "label"}

# command -> keys its mapping argument may carry (None = a bare name / scalar only)
_ARG_KEYS: dict[str, set[str] | None] = {
    "tapOn": _SELECTOR, "longPressOn": _SELECTOR, "assertVisible": _SELECTOR, "assertNotVisible": _SELECTOR,
    "swipe": _SWIPE, "scroll": set(), "scrollUntilVisible": _SCROLL_UNTIL,
    "inputText": {"text", "label"}, "eraseText": {"charactersToErase", "label"}, "pressKey": {"key", "label"},
    "back": set(), "hideKeyboard": set(), "waitForAnimationToEnd": {"timeout"}, "launchApp": {"appId"},
}


_KEYS = frozenset({"Enter", "Backspace", "Tab"})  # text-entry keys only: Home/Lock/Power/Volume leave the app


class _NoAnchorLoader(yaml.SafeLoader):
    """SafeLoader that refuses anchors, aliases (and with them merge keys) and duplicate mapping keys, so a flow is
    plain data and means the same to every YAML reader (a duplicated `appId` is read differently by different ones)."""

    def construct_mapping(self, node, deep=False):  # noqa: ANN001
        seen: set = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.YAMLError(f"duplicate key {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)

    def compose_node(self, parent, index):  # noqa: ANN001
        event = self.peek_event()
        if isinstance(event, yaml.events.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError("anchors and aliases are not allowed")
        return super().compose_node(parent, index)


def _walk(value: Any, keys: set[str] | None, path: str, depth: int = 0) -> str | None:
    """Return a reason if `value` is not an acceptable argument; None if it is."""
    if depth > _MAX_DEPTH:
        return f"{path}: too deeply nested"
    if isinstance(value, str):
        return f"{path}: JavaScript templating is not allowed" if "${" in value else None
    if value is None or isinstance(value, (bool, int, float)):
        return None
    if isinstance(value, list):
        for i, v in enumerate(value):
            if (why := _walk(v, keys, f"{path}[{i}]", depth + 1)):
                return why
        return None
    if isinstance(value, dict):
        if keys is None:
            return f"{path}: arguments are not accepted here"
        for k, v in value.items():
            if not isinstance(k, str) or k not in keys:
                return f"{path}: argument {k!r} is not allowed"
            nested = _SELECTOR if k in _RELATIVE or k in ("element", "from") else keys
            if (why := _walk(v, nested, f"{path}.{k}", depth + 1)):
                return why
        return None
    return f"{path}: unsupported value"


def _check_step(step: Any, app_id: str, n: int) -> str | None:
    where = f"step {n}"
    if isinstance(step, str):
        name, arg = step, None
    elif isinstance(step, dict) and len(step) == 1:
        name, arg = next(iter(step.items()))
    else:
        return f"{where}: a step is a command name or a one-key mapping"
    if name not in ALLOWED_COMMANDS:
        return f"{where}: command {name!r} is not allowed"
    keys = _ARG_KEYS[name]
    if name == "launchApp" and isinstance(arg, str) and arg != app_id:
        return f"{where}: launchApp may only launch {app_id!r}"  # the scalar form is an appId too
    if name == "pressKey":
        key = arg.get("key") if isinstance(arg, dict) else arg
        if key not in _KEYS:
            return f"{where}: pressKey {key!r} is not allowed (only {', '.join(sorted(_KEYS))})"
    if isinstance(arg, dict):
        if (why := _walk(arg, keys, f"{where}.{name}")):
            return why
        if name == "launchApp" and arg.get("appId", app_id) != app_id:
            return f"{where}: launchApp may only launch {app_id!r}"
        return None
    return _walk(arg, keys, f"{where}.{name}")


def check_flow_yaml(text: str, app_id: str) -> tuple[bool, str]:
    """(allowed, reason). `text` must be exactly: a config document {appId: app_id}, `---`, a list of steps."""
    if not isinstance(text, str) or not text.strip():
        return False, "empty flow"
    if len(text) > _MAX_CHARS:
        return False, "flow is too long"
    try:
        docs = list(yaml.load_all(text, Loader=_NoAnchorLoader))
    except yaml.YAMLError as e:
        return False, f"invalid flow: {str(e).splitlines()[0] if str(e) else 'yaml error'}"
    if len(docs) != 2:
        return False, "a flow is a config section (appId), then ---, then the steps"
    config, steps = docs
    if not isinstance(config, dict) or set(config) != {"appId"} or config["appId"] != app_id:
        return False, f"the config section must be exactly {{appId: {app_id}}}"
    if not isinstance(steps, list) or not steps:
        return False, "the steps must be a non-empty list"
    if len(steps) > _MAX_STEPS:
        return False, "too many steps"
    for n, step in enumerate(steps, 1):
        if (why := _check_step(step, app_id, n)):
            return False, why
    return True, ""


def make_ui_can_use_tool(device_id: str, app_id: str, on_deny: Callable[[str, dict, str], None]):
    """Build the SDK `can_use_tool` callback; `on_deny(tool, input, reason)` is called on every deny (audit)."""

    def decide(tool_name: str, tool_input: dict[str, Any]) -> str | None:
        if tool_name not in UI_TOOLS:
            return f"tool {tool_name!r} is not available to the UI verifier"
        if tool_input.get("device_id") != device_id:
            return "device_id is not the verifier's device"
        if tool_name.endswith("__run"):
            if set(tool_input) != {"device_id", "yaml"}:
                return "run accepts only device_id and an inline yaml flow"
            allowed, why = check_flow_yaml(tool_input["yaml"], app_id)
            return None if allowed else why
        if set(tool_input) != {"device_id"}:
            return f"{tool_name} accepts only device_id"
        return None

    async def can_use_tool(tool_name: str, tool_input: dict[str, Any], context: Any):
        reason = decide(tool_name, tool_input)
        if reason is None:
            return PermissionResultAllow()
        try:
            on_deny(tool_name, tool_input, reason)
        except Exception:  # an audit failure must never turn a deny into an allow
            pass
        return PermissionResultDeny(message=f"mr-agent ui guard: {reason}")

    return can_use_tool
