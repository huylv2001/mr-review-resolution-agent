import json
from pathlib import Path

import pytest

from mr_agent.ui_verify.ios_prepare import PrepareError, prepare_copy

URL = "https://example.com/sdk.git"


def lock(pods="  - A (1.0)", checksum="a1"):
    return f"PODS:\n{pods}\n\nDEPENDENCIES:\n  - A\n\nSPEC CHECKSUMS:\n  A: {checksum}\n\nPODFILE CHECKSUM: p1\n\nCOCOAPODS: 1.15\n"


def pbx(rev):
    return f'repositoryURL = "{URL}";\n\t\t\trequirement = {{\n\t\t\t\tkind = revision;\n\t\t\t\trevision = {rev};\n\t\t\t}};\n'


def resolved(rev, other="x1"):
    pins = [{"identity": "sdk", "location": URL, "state": {"revision": rev}},
            {"identity": "o", "location": "https://example.com/o.git", "state": {"revision": other, "version": "1.0.0"}}]
    return json.dumps({"pins": pins, "version": 2})


def make(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


@pytest.fixture
def dirs(tmp_path):
    return tmp_path / "clone", tmp_path / "copy"


def test_pods_are_cloned_not_linked_and_checksum_only_differences_are_aligned(dirs):
    clone, copy = dirs
    make(clone, {"App/Pods/Manifest.lock": lock(checksum="local"), "App/Pods/x.txt": "x"})
    make(copy, {"App/Podfile.lock": lock(checksum="committed")})
    prepare_copy(clone, copy)
    pods = copy / "App" / "Pods"
    assert pods.is_dir() and not pods.is_symlink() and (pods / "x.txt").read_text() == "x"
    assert (copy / "App" / "Podfile.lock").read_text() == lock(checksum="local")
    (pods / "new.txt").write_text("n")                       # writable, and the clone stays untouched
    assert not (clone / "App" / "Pods" / "new.txt").exists()


def test_an_mr_that_changes_the_pods_is_refused_with_a_reason(dirs):
    clone, copy = dirs
    make(clone, {"Pods/Manifest.lock": lock("  - A (1.0)")})
    make(copy, {"Podfile.lock": lock("  - A (2.0)")})
    with pytest.raises(PrepareError, match="PODS.*pod install"):
        prepare_copy(clone, copy)


def test_pods_the_repository_tracks_are_left_alone(dirs):
    clone, copy = dirs
    make(clone, {"Pods/Manifest.lock": lock(checksum="other")})
    make(copy, {"Podfile.lock": lock(), "Pods/Manifest.lock": lock()})
    prepare_copy(clone, copy)
    assert (copy / "Pods" / "Manifest.lock").read_text() == lock()


def test_no_pods_in_the_clone_is_not_an_error(dirs):
    clone, copy = dirs
    make(clone, {"a.txt": "a"})
    make(copy, {"Podfile.lock": lock()})
    prepare_copy(clone, copy)
    assert not (copy / "Pods").exists()


def test_package_resolved_takes_the_mrs_revision_and_leaves_other_pins_alone(dirs):
    clone, copy = dirs
    ws = "App/App.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    make(clone, {ws: resolved("0d16")})
    make(copy, {"App/App.xcworkspace/contents.xcworkspacedata": "", "App/App.xcodeproj/project.pbxproj": pbx("52aa")})
    prepare_copy(clone, copy)
    pins = {p["identity"]: p["state"] for p in json.loads((copy / ws).read_text())["pins"]}
    assert pins["sdk"] == {"revision": "52aa"}
    assert pins["o"] == {"revision": "x1", "version": "1.0.0"}


def test_a_tracked_package_resolved_wins(dirs):
    clone, copy = dirs
    ws = "App.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    make(clone, {ws: resolved("0d16")})
    make(copy, {ws: resolved("tracked"), "App.xcodeproj/project.pbxproj": pbx("52aa")})
    prepare_copy(clone, copy)
    assert json.loads((copy / ws).read_text())["pins"][0]["state"]["revision"] == "tracked"


def test_a_project_without_a_workspace_uses_its_project_workspace(dirs):
    clone, copy = dirs
    rel = "App.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    make(clone, {rel: resolved("0d16")})
    make(copy, {"App.xcodeproj/project.pbxproj": pbx("52aa")})
    prepare_copy(clone, copy)
    assert json.loads((copy / rel).read_text())["pins"][0]["state"]["revision"] == "52aa"


def test_a_non_ios_copy_is_untouched(dirs):
    clone, copy = dirs
    make(clone, {"a.txt": "a"})
    make(copy, {"build.gradle": "x"})
    prepare_copy(clone, copy)
    assert sorted(p.name for p in copy.iterdir()) == ["build.gradle"]
