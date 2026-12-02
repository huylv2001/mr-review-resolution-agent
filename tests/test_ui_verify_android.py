import pytest

from mr_agent.ui_verify.android import AndroidEmulator, avd_name, image_dir, sdk_root
from mr_agent.ui_verify.device import Device, DeviceError

IMAGE = "system-images;android-35;google_apis;arm64-v8a"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


class FakeProc:
    def __init__(self):
        self.killed = False
        self.terminated = False

    def poll(self):
        return 0 if self.killed else None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.killed = True
        return 0


class Env:
    """A scripted command double: records every argv and answers the ones the driver issues."""

    def __init__(self, tmp_path, *, avds=(), devices="", avd_of=None, boot_after=1, install_ok=True, image=True):
        self.sdk = tmp_path / "sdk"
        if image:
            image_dir(self.sdk, IMAGE).mkdir(parents=True, exist_ok=True)
        self.calls, self.avds, self.devices = [], list(avds), devices
        self.avd_of = avd_of or {}
        self.polls, self.boot_after, self.install_ok = 0, boot_after, install_ok
        self.procs, self.png = [], PNG
        self.now = 0.0
        self.start_dies, self.started_as = False, "mr-agent-7"

    def run(self, argv):
        self.calls.append(argv)
        s = " ".join(argv)
        if "avdmanager" in argv[0]:
            return "\n".join(self.avds)
        if "avdmanager" in argv[0]:
            self.avds.append(argv[argv.index("-n") + 1])
            return ""
        if argv[1:] == ["devices"]:
            return "List of devices attached\n" + self.devices
        if "emu" in argv and "kill" in argv:
            self.devices = "".join(l + "\n" for l in self.devices.splitlines() if not l.startswith(argv[2]))
            return "OK"
        if "emu" in argv and "avd" in argv:
            return self.avd_of.get(argv[2], "") + "\nOK\n"
        if "getprop" in argv:
            self.polls += 1
            return "1\n" if self.polls >= self.boot_after else "\n"
        if "install" in argv:
            if not self.install_ok:
                raise DeviceError(f"{s} failed: INSTALL_FAILED")
            return "Success"
        return ""

    def run_bytes(self, argv):
        self.calls.append(argv)
        return self.png

    def start(self, argv):
        self.calls.append(argv)
        p = FakeProc()
        self.procs.append(p)
        if self.start_dies:
            p.killed = True  # the process exits at once (AVD lock, port taken)
        else:
            serial = f"emulator-{argv[argv.index('-port') + 1]}"
            self.devices += f"{serial}\tdevice\n"
            self.avd_of.setdefault(serial, self.started_as)
        return p

    def sleep(self, s):
        self.now += s

    def driver(self, **kw):
        return AndroidEmulator(7, "pixel_6", IMAGE, run=self.run, run_bytes=self.run_bytes, start=self.start,
                               sdk=self.sdk, sleep=self.sleep, clock=lambda: self.now, **kw)

    def argvs(self, word):
        return [c for c in self.calls if word in " ".join(c)]


def test_image_dir_maps_the_package_id(tmp_path):
    assert image_dir(tmp_path, IMAGE) == tmp_path / "system-images" / "android-35" / "google_apis" / "arm64-v8a"


@pytest.mark.parametrize("bad", ["", "x", "system-images;android-35", "../../x;a;b;c"])
def test_image_dir_rejects_a_malformed_package_id(tmp_path, bad):
    with pytest.raises(DeviceError):
        image_dir(tmp_path, bad)


def test_names_and_sdk_root(monkeypatch, tmp_path):
    assert avd_name(7) == "mr-agent-7"
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    assert sdk_root() == tmp_path
    monkeypatch.delenv("ANDROID_HOME")
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path / "b"))
    assert sdk_root() == tmp_path / "b"


def test_a_missing_system_image_names_the_sdkmanager_command(tmp_path):
    env = Env(tmp_path, image=False)
    with pytest.raises(DeviceError, match='sdkmanager "system-images;android-35;google_apis;arm64-v8a"'):
        env.driver().prepare(tmp_path / "a.apk", "x")
    assert env.calls == [] and env.procs == []


def test_the_avd_is_created_from_the_sdk_avdmanager(tmp_path):
    env = Env(tmp_path)
    env.driver().prepare(tmp_path / "a.apk", "x")
    [create] = env.argvs("avdmanager")
    assert create[0].startswith(str(env.sdk / "cmdline-tools" / "latest" / "bin")) and "mr-agent-7" in create


def test_every_tool_comes_from_the_sdk_not_from_path(tmp_path):
    env = Env(tmp_path)
    env.driver().prepare(tmp_path / "a.apk", "x")
    assert all(c[0].startswith(str(env.sdk)) for c in env.calls)


def test_prepare_starts_our_emulator_on_a_free_even_port(tmp_path):
    env = Env(tmp_path, devices="emulator-5580\tdevice\nemulator-5582\tdevice\n",
              avd_of={"emulator-5580": "Pixel_Mine", "emulator-5582": "Pixel_Other"})
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    [start] = env.argvs("-port")
    assert start[start.index("-port") + 1] == "5584" and d.device_id == "emulator-5584"
    for flag in ("-no-window", "-no-audio", "-no-snapshot", "-wipe-data"):
        assert flag in start


def test_prepare_waits_for_boot_completed_then_installs(tmp_path):
    env = Env(tmp_path, boot_after=3)
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    kinds = ["start" if "-port" in c else "poll" if "getprop" in c else "install" if "install" in c else "" for c in env.calls]
    kinds = [k for k in kinds if k]
    assert kinds == ["start", "poll", "poll", "poll", "install"]
    [install] = env.argvs("install")
    assert install[1:3] == ["-s", "emulator-5580"] and install[-1] == str(tmp_path / "a.apk") and "-r" in install


def test_boot_timeout_kills_the_process_and_raises(tmp_path):
    env = Env(tmp_path, boot_after=10**9)
    with pytest.raises(DeviceError, match="did not boot in 30s"):
        env.driver(boot_timeout_s=30).prepare(tmp_path / "a.apk", "x")
    assert env.procs[0].killed and env.argvs("install") == []


def test_a_leftover_emulator_of_ours_is_killed_first_and_a_foreign_one_is_never_touched(tmp_path):
    env = Env(tmp_path, devices="emulator-5554\tdevice\nemulator-5556\tdevice\n",
              avd_of={"emulator-5554": "Pixel_Mine", "emulator-5556": "mr-agent-7"})
    env.driver().prepare(tmp_path / "a.apk", "x")
    kills = [c for c in env.calls if "kill" in c]
    assert [c[2] for c in kills] == ["emulator-5556"]
    assert not any("emulator-5554" in c and "kill" in c for c in env.calls)
    assert not any(c[1:3] == ["-s", "emulator-5554"] and ("install" in c or "exec-out" in c) for c in env.calls)


def test_a_physical_device_in_adb_devices_is_never_used(tmp_path):
    env = Env(tmp_path, devices="R58M123ABC\tdevice\n0123456789ABCDEF\tdevice\n")
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    assert d.device_id == "emulator-5580"
    assert not any("R58M123ABC" in " ".join(c) for c in env.calls)


def test_install_failure_raises_with_the_command(tmp_path):
    env = Env(tmp_path, install_ok=False)
    with pytest.raises(DeviceError, match="install"):
        env.driver().prepare(tmp_path / "a.apk", "x")


def test_screenshot_writes_a_png_and_rejects_other_bytes(tmp_path):
    env = Env(tmp_path)
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    d.screenshot(tmp_path / "1.png")
    assert (tmp_path / "1.png").read_bytes() == PNG
    env.png = b"not a png"
    with pytest.raises(DeviceError, match="PNG"):
        d.screenshot(tmp_path / "2.png")
    assert not (tmp_path / "2.png").exists()


def test_close_kills_the_emulator_even_when_adb_fails(tmp_path):
    env = Env(tmp_path)
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    env.run = lambda argv: (_ for _ in ()).throw(DeviceError("adb gone"))
    d._run = env.run
    d.close()
    assert env.procs[0].killed


def test_close_before_prepare_does_nothing(tmp_path):
    env = Env(tmp_path)
    env.driver().close()
    assert env.calls == []


def test_android_emulator_satisfies_the_device_protocol(tmp_path):
    assert isinstance(Env(tmp_path).driver(), Device)


# --- final review fixes ---

def test_a_dead_emulator_process_fails_fast_not_after_the_boot_timeout(tmp_path):
    env = Env(tmp_path, boot_after=10**9)
    env.start_dies = True
    with pytest.raises(DeviceError, match="exited"):
        env.driver(boot_timeout_s=240).prepare(tmp_path / "a.apk", "x")
    assert env.now < 30 and env.argvs("install") == []


def test_a_foreign_emulator_that_took_our_port_is_never_driven_or_killed(tmp_path):
    env = Env(tmp_path)
    env.started_as = "Pixel_Mine"  # whoever answers on the port is not our AVD
    with pytest.raises(DeviceError, match="not ours"):
        env.driver().prepare(tmp_path / "a.apk", "x")
    assert env.argvs("install") == []
    assert not [c for c in env.calls if "kill" in c and "-s" in c]
    assert env.procs[0].killed  # only our own process is stopped


def test_close_does_not_kill_a_serial_that_is_not_ours(tmp_path):
    env = Env(tmp_path)
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    env.avd_of[d.device_id] = "Pixel_Mine"
    d.close()
    assert not [c for c in env.calls if "kill" in c and "-s" in c]
    assert env.procs[0].killed


def test_a_failing_start_leaves_no_serial_to_kill_on_close(tmp_path):
    env = Env(tmp_path)

    def boom(argv):
        raise OSError("no such file")
    d = env.driver()
    d._start = boom
    with pytest.raises(OSError):
        d.prepare(tmp_path / "a.apk", "x")
    d.close()
    assert not [c for c in env.calls if "kill" in c]


def test_the_leftover_is_waited_for_until_it_is_gone(tmp_path):
    env = Env(tmp_path, devices="emulator-5580\tdevice\n", avd_of={"emulator-5580": "mr-agent-7"})
    real = env.run
    state = {"lingering": 3}

    def run(argv):
        out = real(argv)
        if "emu" in argv and "kill" in argv:
            state["lingering"] = 3
            env.devices = "emulator-5580\toffline\n"  # still listed for a while after the kill
        if argv[1:] == ["devices"] and "offline" in env.devices:
            state["lingering"] -= 1
            if state["lingering"] <= 0:
                env.devices = ""
        return out
    env.run = run
    d = env.driver()
    d._run = run
    d.prepare(tmp_path / "a.apk", "x")
    [start] = env.argvs("-port")
    assert start[start.index("-port") + 1] == "5580"  # the old port was free by the time we picked one


def test_an_offline_leftover_is_not_skipped(tmp_path):
    env = Env(tmp_path, devices="emulator-5580\toffline\n")
    d = env.driver()
    d.prepare(tmp_path / "a.apk", "x")
    assert d.device_id != "emulator-5580"  # offline entries count as busy ports


def test_close_during_prepare_stops_the_emulator_that_prepare_goes_on_to_start(tmp_path):
    env = Env(tmp_path)
    d = env.driver()
    real = env.run

    def run(argv):
        if "avdmanager" in argv[0]:
            d.close()  # a Ctrl-C arrives while prepare is still in its first commands
        return real(argv)
    d._run = run
    with pytest.raises(DeviceError, match="closed"):
        d.prepare(tmp_path / "a.apk", "x")
    assert env.procs == [] or env.procs[0].killed


def test_an_existing_avd_is_recreated_so_a_changed_image_or_a_broken_avd_cannot_stick(tmp_path):
    env = Env(tmp_path, avds=["mr-agent-7"])
    env.driver().prepare(tmp_path / "a.apk", "x")
    [create] = env.argvs("avdmanager")
    assert "--force" in create
