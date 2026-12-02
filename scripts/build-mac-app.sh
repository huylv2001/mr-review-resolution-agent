#!/bin/bash
# Build macapp/build/MrAgentBar.app (a menu bar app with a Dock icon, so it can never be lost behind a crowded menu bar). Needs Xcode's command line tools (swift).
set -euo pipefail
cd "$(dirname "$0")/../macapp"
command -v swift >/dev/null || { echo "swift not found: install Xcode or the Xcode command line tools." >&2; exit 1; }
swift build -c release
BIN="$(swift build -c release --show-bin-path)/MrAgentBar"
APP="build/MrAgentBar.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp "$BIN" "$APP/Contents/MacOS/MrAgentBar"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>app.mragent.bar</string>
  <key>CFBundleName</key><string>mr-agent</string>
  <key>CFBundleDisplayName</key><string>mr-agent</string>
  <key>CFBundleExecutable</key><string>MrAgentBar</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><false/>
  <key>NSAppleEventsUsageDescription</key><string>mr-agent opens Terminal so you can enter your GitLab token there.</string>
</dict></plist>
PLIST
# An ad-hoc signature changes with every build, so macOS treats each build as a new app and asks for Desktop, Terminal
# and notification access again. Set MR_AGENT_SIGN_IDENTITY to a code-signing identity of yours (see
# `security find-identity -v -p codesigning`) and the permissions you allow once are remembered across rebuilds.
IDENTITY="${MR_AGENT_SIGN_IDENTITY:--}"
codesign --force --sign "$IDENTITY" "$APP"
[ "$IDENTITY" = "-" ] && echo "Signed ad hoc: macOS will ask for permissions again after every rebuild (set MR_AGENT_SIGN_IDENTITY to avoid that)." >&2
codesign --verify --strict "$APP"
echo "Built $(pwd)/$APP"
echo "Run it:    open \"$(pwd)/$APP\""
echo "Install:   cp -R \"$(pwd)/$APP\" /Applications/"
