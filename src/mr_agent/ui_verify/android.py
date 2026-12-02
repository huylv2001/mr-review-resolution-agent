"""The Android device the UI verifier drives: a dedicated headless emulator, AVD `mr-agent-<project_id>`.

Every tool is taken from the Android SDK itself (never PATH: Homebrew ships another SDK that does not see the user's
system images). Only the serial of the emulator we started is ever used, and a leftover emulator is only killed when
its AVD name is ours, so the user's own emulators and physical devices are never touched.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mr_agent.ui_verify.device import DeviceError, DeviceUnavailable

PORTS = range(5580, 5681, 2)
_IMAGE = re.compile(r"^system-images;(android-[\w.]+);([\w-]+);([\w-]+)$")
_PNG = b"\x89PNG\r\n\x1a\n"


def sdk_root() -> Path:
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            return Path(os.environ[var])
    return Path.home() / "Library" / "Android" / "sdk"


def image_dir(sdk: Path, image: str) -> Path:
    m = _IMAGE.fullmatch(image)
    if not m:
        raise DeviceError(f"android image {image!r} is not a system-images;android-<api>;<variant>;<abi> package id")
    return Path(sdk) / "system-images" / m.group(1) / m.group(2) / m.group(3)


def missing_sdk_tools(sdk: Path | None = None) -> list[str]:
    """The SDK tools the driver needs that are not there (`adb`, `emulator`, `avdmanager`)."""
    sdk = Path(sdk) if sdk else sdk_root()
    needed = {"adb": sdk / "platform-tools" / "adb", "emulator": sdk / "emulator" / "emulator",
              "avdmanager": sdk / "cmdline-tools" / "latest" / "bin" / "avdmanager"}
    return [name for name, path in needed.items() if not path.exists()]


def image_installed(image: str, sdk: Path | None = None) -> bool:
    try:
        return image_dir(Path(sdk) if sdk else sdk_root(), image).is_dir()
    except DeviceError:
        return False


def avd_name(project_id: int) -> str:
    return f"mr-agent-{project_id}"


def _run(argv: list[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600, input="no\n")
    except (OSError, subprocess.SubprocessError) as e:
        raise DeviceError(f"{' '.join(argv)} failed: {e}") from e
    if proc.returncode != 0:
        raise DeviceError(f"{' '.join(argv)} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout


def _run_bytes(argv: list[str]) -> bytes:
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise DeviceError(f"{' '.join(argv)} failed: {e}") from e
    if proc.returncode != 0:
        raise DeviceError(f"{' '.join(argv)} failed: {proc.stderr.decode(errors='replace').strip()[:300]}")
    return proc.stdout


def _start(argv: list[str]) -> Any:
    return subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class AndroidEmulator:
    def __init__(self, project_id: int, device_profile: str, image: str, *,
                 run: Callable[[list[str]], str] = _run, run_bytes: Callable[[list[str]], bytes] = _run_bytes,
                 start: Callable[[list[str]], Any] = _start, sdk: Path | None = None, boot_timeout_s: float = 240.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self._name, self._profile, self._image = avd_name(project_id), device_profile, image
        self._run, self._run_bytes, self._start = run, run_bytes, start
        self._sdk = Path(sdk) if sdk else sdk_root()
        self._timeout, self._sleep, self._clock = boot_timeout_s, sleep, clock
        self._proc: Any = None
        self._closed = False
        self.device_id = ""

    def _adb(self, *args: str) -> str:
        return self._run([str(self._sdk / "platform-tools" / "adb"), *args])

    def _serials(self) -> list[str]:
        """Emulator serials only: a physical device in `adb devices` is never ours to use."""
        out = []
        for line in self._adb("devices").splitlines()[1:]:
            parts = line.split()
            if parts and parts[0].startswith("emulator-"):
                out.append(parts[0])
        return out

    def _ours(self, serial: str) -> bool:
        """True only if the emulator behind `serial` runs our AVD."""
        try:
            return self._adb("-s", serial, "emu", "avd", "name").splitlines()[0].strip() == self._name
        except (DeviceError, IndexError):
            return False

    def _check_open(self) -> None:
        if self._closed:
            self._stop()
            raise DeviceError("the device was closed while it was being prepared")

    def _kill_leftovers(self) -> None:
        """Kill every emulator running our AVD (a crashed run's) and wait until adb no longer lists it."""
        killed = []
        for serial in self._serials():
            if self._ours(serial):
                killed.append(serial)
                try:
                    self._adb("-s", serial, "emu", "kill")
                except DeviceError:
                    pass
        deadline = self._clock() + 30.0
        while killed and set(killed) & set(self._serials()):
            if self._clock() >= deadline:
                raise DeviceError(f"a leftover emulator ({', '.join(killed)}) did not stop in 30s")
            self._sleep(1.0)

    def _free_port(self) -> int:
        busy = {int(s.split("-")[1]) for s in self._serials() if s.split("-")[1].isdigit()}
        for port in PORTS:
            if port not in busy and port + 1 not in busy:
                return port
        raise DeviceError("no free emulator port between 5580 and 5680")

    def prepare(self, artifact: Path, app_id: str) -> None:
        self._check_open()
        if not image_dir(self._sdk, self._image).is_dir():
            raise DeviceUnavailable(f'the system image is not installed; run: sdkmanager "{self._image}"')
        emulator = str(self._sdk / "emulator" / "emulator")
        self._kill_leftovers()
        self._check_open()
        # Always recreate: the AVD is wiped at every start anyway, and a changed image or profile in the config (or a
        # half-created AVD of a crashed run) must not stick.
        self._run([str(self._sdk / "cmdline-tools" / "latest" / "bin" / "avdmanager"), "create", "avd",
                   "-n", self._name, "-k", self._image, "-d", self._profile, "--force"])
        self._check_open()
        port = self._free_port()
        self._proc = self._start([emulator, "-avd", self._name, "-port", str(port), "-no-window", "-no-audio",
                                  "-no-boot-anim", "-no-snapshot", "-wipe-data"])
        serial = f"emulator-{port}"
        self._check_open()
        deadline = self._clock() + self._timeout
        while True:
            if self._proc.poll() is not None:
                raise DeviceError("the emulator exited before it booted (another instance of the AVD, or the port was taken)")
            try:
                if self._adb("-s", serial, "shell", "getprop", "sys.boot_completed").strip() == "1":
                    break
            except DeviceError:
                pass  # adb does not know the emulator yet
            if self._clock() >= deadline:
                self._stop()
                raise DeviceError(f"emulator did not boot in {int(self._timeout)}s")
            self._sleep(2.0)
            self._check_open()
        if not self._ours(serial) or self._proc.poll() is not None:
            self._stop()  # whoever answered on that port is not ours: never drive or kill it
            raise DeviceError(f"{serial} is not ours (another emulator took the port)")
        self.device_id = serial
        self._adb("-s", serial, "install", "-r", "-t", str(artifact))

    def screenshot(self, dest: Path) -> None:
        data = self._run_bytes([str(self._sdk / "platform-tools" / "adb"), "-s", self.device_id, "exec-out", "screencap", "-p"])
        if not data.startswith(_PNG):
            raise DeviceError("adb screencap did not return a PNG")
        Path(dest).write_bytes(data)

    def _stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def close(self) -> None:
        self._closed = True
        if self.device_id and self._ours(self.device_id):  # never `emu kill` a serial we did not prove is ours
            try:
                self._adb("-s", self.device_id, "emu", "kill")
                self._sleep(2.0)
            except Exception:
                pass
        try:
            self._stop()
        except Exception:
            pass
