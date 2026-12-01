import json
from pathlib import Path

import pytest

from mr_agent.ui_verify.device import Device, DeviceError, IosSimulator, device_name

USER_UDID = "97D26928-391B-4214-8A15-4F30A7DBFF96"
OURS = "ABD8847B-6041-48D8-B7A4-4CD69FE26280"

RUNTIMES = {"runtimes": [
    {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-4", "name": "iOS 18.4", "version": "18.4",
     "isAvailable": True, "platform": "iOS",
     "supportedDeviceTypes": [{"name": "iPhone 16", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16"}]},
    {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-0", "name": "iOS 27.0", "version": "27.0",
     "isAvailable": True, "platform": "iOS",
     "supportedDeviceTypes": [{"name": "iPhone 17 Pro", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"}]},
    {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-1", "name": "iOS 27.1", "version": "27.1",
     "isAvailable": True, "platform": "iOS",
     "supportedDeviceTypes": [{"name": "iPhone 17", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17"}]},
    {"identifier": "com.apple.CoreSimulator.SimRuntime.watchOS-12-0", "name": "watchOS 12.0", "version": "12.0",
     "isAvailable": True, "platform": "watchOS",
     "supportedDeviceTypes": [{"name": "iPhone 17 Pro", "identifier": "x"}]},
]}


def devices(*named):
    return {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0":
                        [{"name": n, "udid": u, "state": "Booted", "isAvailable": True} for n, u in named]}}


class Simctl:
    """Records every argv and answers `simctl list` from canned JSON."""

    def __init__(self, existing=(), fail_on=None):
        self.calls: list[list[str]] = []
        self.existing = list(existing)
        self.fail_on = fail_on

    def __call__(self, argv: list[str]) -> str:
        self.calls.append(argv)
        sub = argv[2:]
        if self.fail_on and self.fail_on in sub[:2]:
            raise DeviceError(f"{' '.join(argv)} failed: boom")
        if sub[:3] == ["list", "devices", "-j"]:
            return json.dumps(devices(*self.existing))
        if sub[:3] == ["list", "runtimes", "-j"]:
            return json.dumps(RUNTIMES)
        if sub[0] == "create":
            self.existing.append((sub[1], OURS))
            return OURS + "\n"
        return ""

    def verbs(self):
        return [c[2] for c in self.calls if c[2] != "list"]


def sim(simctl, project=129, device_type="iPhone 17 Pro"):
    return IosSimulator(project, device_type, run=simctl)


def test_device_name():
    assert device_name(129) == "mr-agent-129"


def test_ios_simulator_satisfies_the_device_protocol():
    assert isinstance(sim(Simctl()), Device)


def test_creates_the_device_on_the_newest_runtime_that_supports_the_type():
    simctl = Simctl(existing=[("SeeNow_iPhone_17_Pro", USER_UDID)])
    s = sim(simctl)
    s.prepare(Path("/tmp/App.app"), "vn.x.App")
    create = next(c for c in simctl.calls if c[2] == "create")
    # iPhone 17 Pro is only on iOS 27.0 (not the newer 27.1, not the watchOS runtime)
    assert create[3:] == ["mr-agent-129", "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro",
                          "com.apple.CoreSimulator.SimRuntime.iOS-27-0"]
    assert s.device_id == OURS


def test_no_runtime_for_the_device_type_is_an_error():
    with pytest.raises(DeviceError, match="iPhone 99"):
        sim(Simctl(), device_type="iPhone 99").prepare(Path("/tmp/App.app"), "vn.x.App")


def test_reuses_an_existing_device():
    simctl = Simctl(existing=[("mr-agent-129", OURS)])
    s = sim(simctl)
    s.prepare(Path("/tmp/App.app"), "vn.x.App")
    assert "create" not in simctl.verbs() and s.device_id == OURS


def test_never_touches_other_devices():
    simctl = Simctl(existing=[("SeeNow_iPhone_17_Pro", USER_UDID), ("mr-agent-129", OURS)])
    s = sim(simctl)
    s.prepare(Path("/tmp/App.app"), "vn.x.App")
    s.screenshot(Path("/tmp/x.png"))
    s.close()
    assert not any(USER_UDID in part for c in simctl.calls for part in c)


def test_prepare_erases_boots_and_installs_in_order():
    simctl = Simctl(existing=[("mr-agent-129", OURS)])
    sim(simctl).prepare(Path("/tmp/App.app"), "vn.x.App")
    v = simctl.verbs()
    assert v.index("erase") < v.index("boot") < v.index("bootstatus") < v.index("install")
    install = next(c for c in simctl.calls if c[2] == "install")
    assert install[3:] == [OURS, "/tmp/App.app"]


def test_screenshot_command():
    simctl = Simctl(existing=[("mr-agent-129", OURS)])
    s = sim(simctl)
    s.prepare(Path("/tmp/App.app"), "vn.x.App")
    s.screenshot(Path("/tmp/ev/1.png"))
    assert simctl.calls[-1] == ["xcrun", "simctl", "io", OURS, "screenshot", "--type=png", "/tmp/ev/1.png"]


def test_close_shuts_down_and_swallows_errors():
    simctl = Simctl(existing=[("mr-agent-129", OURS)])
    s = sim(simctl)
    s.prepare(Path("/tmp/App.app"), "vn.x.App")
    simctl.fail_on = "shutdown"
    s.close()  # must not raise
    assert simctl.calls[-1][2] == "shutdown"


def test_close_before_prepare_does_nothing():
    simctl = Simctl()
    sim(simctl).close()
    assert simctl.calls == []


def test_prepare_failure_raises_with_the_command():
    simctl = Simctl(existing=[("mr-agent-129", OURS)], fail_on="install")
    with pytest.raises(DeviceError, match="install"):
        sim(simctl).prepare(Path("/tmp/App.app"), "vn.x.App")
