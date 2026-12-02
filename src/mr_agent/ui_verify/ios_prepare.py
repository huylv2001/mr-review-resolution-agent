"""Make an iOS build copy self-contained before the sandboxed build, so the build command does not have to reach
back into the user's checkout.

A build copy is a clean checkout of the MR's tip, but the untracked things a build needs (CocoaPods' `Pods/`, SwiftPM's
`Package.resolved`) only exist in the user's working clone. This runs in the trusted parent process, before the
sandbox, and never executes MR code:

* `Pods/` is cloned (copy-on-write) into the copy, so build scripts can write to it and the checkout is never
  touched. If the MR changes the pods themselves, the build is refused with a clear message instead of building the
  wrong thing; a difference only in spec checksums is harmless and the copy's `Podfile.lock` is aligned.
* `Package.resolved` is taken from the clone, with each revision-pinned package set to the revision this MR's
  project file asks for (the clone may be on another branch).

Projects without Pods or SwiftPM are left alone, and so are files the repository itself tracks."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

_SKIP_DIRS = {"Pods", "build", "DerivedData", "node_modules", ".git"}
_SECTION = re.compile(r"^([A-Z][A-Z ]+):", re.M)
_REVISION_PIN = re.compile(
    r'repositoryURL = "([^"]+)";\s*requirement = \{\s*kind = revision;\s*revision = ([0-9a-f]+);')


class PrepareError(Exception):
    """The build copy cannot be made ready (the message says why and what to do)."""


def prepare_copy(clone: Path, copy: Path) -> None:
    clone, copy = Path(clone), Path(copy)
    for lock in _find(copy, lambda p: p.name == "Podfile.lock"):
        _prepare_pods(clone, copy, lock.parent)
    for ws in _find(copy, lambda p: p.suffix == ".xcworkspace" and p.is_dir()):
        _prepare_resolved(clone, copy, ws, sorted(ws.parent.glob("*.xcodeproj/project.pbxproj")))
    for proj in _find(copy, lambda p: p.suffix == ".xcodeproj" and p.is_dir()):
        _prepare_resolved(clone, copy, proj / "project.xcworkspace", [proj / "project.pbxproj"])


def _find(root: Path, keep) -> list[Path]:
    out: list[Path] = []
    def walk(d: Path) -> None:
        for p in sorted(d.iterdir()):
            if p.name in _SKIP_DIRS or p.is_symlink():
                continue
            if keep(p):
                out.append(p)
            elif p.is_dir() and p.suffix not in (".xcworkspace", ".xcodeproj", ".xcassets"):
                walk(p)
    walk(root)
    return out


# --- CocoaPods ---------------------------------------------------------------------------------------------------

def _sections(text: str) -> dict[str, str]:
    parts = _SECTION.split(text)
    return {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}


def _prepare_pods(clone: Path, copy: Path, d: Path) -> None:
    rel = d.relative_to(copy)
    pods, source = d / "Pods", clone / rel / "Pods"
    if not pods.exists():
        if not (source / "Manifest.lock").is_file():
            return   # no pods installed in the clone: nothing to share (the build will say so itself)
        # `cp -c` clones on APFS (instant, no extra space); plain copy elsewhere
        if subprocess.run(["cp", "-Rc", str(source), str(pods)], capture_output=True).returncode != 0:
            shutil.rmtree(pods, ignore_errors=True)
            shutil.copytree(source, pods, symlinks=True)
    manifest = pods / "Manifest.lock"
    if not manifest.is_file():
        return
    mine, installed = (d / "Podfile.lock").read_text(), manifest.read_text()
    if mine == installed:
        return
    a, b = _sections(mine), _sections(installed)
    a.pop("SPEC CHECKSUMS", None); b.pop("SPEC CHECKSUMS", None)
    if a != b:
        diff = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
        raise PrepareError(f"this MR changes the CocoaPods dependencies ({', '.join(diff)} in {rel / 'Podfile.lock'}), "
                           f"so the Pods installed in {clone / rel} do not match it: run `pod install` for it first")
    (d / "Podfile.lock").write_text(installed)   # only checksums differed: align the throwaway copy


# --- SwiftPM -----------------------------------------------------------------------------------------------------

def _prepare_resolved(clone: Path, copy: Path, workspace: Path, pbxprojs: list[Path]) -> None:
    rel = Path("xcshareddata/swiftpm/Package.resolved")
    dest = workspace / rel
    if dest.exists():
        return   # the repository tracks it: it is the MR's own
    src = clone / workspace.relative_to(copy) / rel
    if not src.is_file():
        return
    try:
        doc = json.loads(src.read_text())
        pins = doc["pins"]
    except (ValueError, KeyError, TypeError):
        return
    want: dict[str, str] = {}
    for pbx in pbxprojs:
        want.update({_norm(u): r for u, r in _REVISION_PIN.findall(pbx.read_text(errors="replace"))})
    for pin in pins:
        rev = want.get(_norm(pin.get("location", "")))
        if rev and pin.get("state", {}).get("revision") != rev:
            pin["state"] = {"revision": rev}
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(doc, indent=2))


def _norm(url: str) -> str:
    return url.removesuffix(".git").lower()
