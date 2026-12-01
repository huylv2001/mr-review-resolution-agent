#!/usr/bin/env bash
# Install (or update) the /mr-review skill for Claude Code in every project.
# Copies .claude/skills/mr-review to ~/.claude/skills/mr-review and records where this checkout's mr-agent lives.
# Re-run it after `git pull` to update. Remove with: rm -r ~/.claude/skills/mr-review
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bin="$repo/.venv/bin/mr-agent"
dest="${CLAUDE_SKILLS_DIR:-$HOME/.claude/skills}/mr-review"

[ -x "$bin" ] || { echo "mr-agent not found at $bin. Run: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2; exit 1; }

rm -rf "$dest"
mkdir -p "$dest"
cp "$repo/.claude/skills/mr-review/SKILL.md" "$dest/SKILL.md"
printf '\n## Installed copy\n\nThe CLI of this install is `%s` (use that path when `mr-agent` is not on PATH).\n' "$bin" >> "$dest/SKILL.md"

echo "Installed /mr-review to $dest"
echo "Open a new Claude Code session (or run /skills) and type /mr-review."
