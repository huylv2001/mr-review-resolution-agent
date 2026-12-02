"""The device the UI verifier drives. v1: a dedicated iOS simulator, `mr-agent-<project_id>`.

Only commands that name this device's UDID are ever issued (plus read-only `list`), so the user's own simulators are
never erased, booted or shut down. Screenshots are taken here, by mr-agent's own code.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable


class DeviceError(Exception):
    """A device command failed; the message holds the command and what it said."""


class DeviceUnavailable(DeviceError):
    """The device cannot be used on this machine for a reason the user fixes (a missing system image, say)."""


@runtime_checkable
class Device(Protocol):
    device_id: str

    def prepare(self, artifact: Path, app_id: str) -> None: ...

    def screenshot(self, dest: Path) -> None: ...

    def close(self) -> None: ...


def device_name(project_id: int) -> str:
    return f"mr-agent-{project_id}"


def _run_simctl(argv: list[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        raise DeviceError(f"{' '.join(argv)} failed: {e}") from e
    if proc.returncode != 0:
        raise DeviceError(f"{' '.join(argv)} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split(".") if p.isdigit())


class IosSimulator:
    def __init__(self, project_id: int, device_type: str, run: Callable[[list[str]], str] = _run_simctl):
        self._name = device_name(project_id)
        self._type = device_type
        self._run = run
        self.device_id = ""

    def _simctl(self, *args: str) -> str:
        return self._run(["xcrun", "simctl", *args])

    def _find(self) -> str | None:
        listing = json.loads(self._simctl("list", "devices", "-j"))["devices"]
        for devs in listing.values():
            for d in devs:
                if d["name"] == self._name and d.get("isAvailable", True):
                    return d["udid"]
        return None

    def _create(self) -> str:
        """Create the device on the newest iOS runtime whose supportedDeviceTypes includes the device type."""
        runtimes = json.loads(self._simctl("list", "runtimes", "-j"))["runtimes"]
        best: tuple[tuple[int, ...], str, str] | None = None
        for r in runtimes:
            if r.get("platform", "iOS") != "iOS" or not r.get("isAvailable", True):
                continue
            for t in r.get("supportedDeviceTypes", []):
                if t["name"] == self._type:
                    key = (_version(r.get("version", "")), r["identifier"], t["identifier"])
                    best = max(best, key) if best else key
        if best is None:
            raise DeviceError(f"no available iOS runtime supports the device type {self._type!r}")
        return self._simctl("create", self._name, best[2], best[1]).strip()

    def prepare(self, artifact: Path, app_id: str) -> None:
        self.device_id = self._find() or self._create()
        try:
            self._simctl("shutdown", self.device_id)  # erase needs it shut down; fine if it already is
        except DeviceError:
            pass
        self._simctl("erase", self.device_id)
        self._simctl("boot", self.device_id)
        self._simctl("bootstatus", self.device_id, "-b")
        self._simctl("install", self.device_id, str(artifact))

    def screenshot(self, dest: Path) -> None:
        self._simctl("io", self.device_id, "screenshot", "--type=png", str(dest))

    def close(self) -> None:
        if not self.device_id:
            return
        try:
            self._simctl("shutdown", self.device_id)
        except Exception:
            pass
