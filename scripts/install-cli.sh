#!/usr/bin/env bash
# Put `mr-agent` on your PATH, so you can run it from any folder without activating the virtualenv.
#
# It makes a symlink to this checkout's .venv/bin/mr-agent in a folder that is already on your PATH
# (/opt/homebrew/bin, /usr/local/bin or ~/.local/bin). The code still runs from this checkout, so a `git pull` updates
# it; do not move or delete the checkout or its .venv (re-run this script if you do).
#
#   scripts/install-cli.sh               install (safe to run again)
#   scripts/install-cli.sh --uninstall   remove the link
#
# MR_AGENT_BIN_DIR=/some/folder picks the folder yourself.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo/.venv/bin/mr-agent"
name="mr-agent"

on_path() { case ":$PATH:" in *":$1:"*) return 0 ;; *) return 1 ;; esac; }

pick_dir() {
  if [ -n "${MR_AGENT_BIN_DIR:-}" ]; then echo "$MR_AGENT_BIN_DIR"; return; fi
  for d in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
    if [ -d "$d" ] && [ -w "$d" ] && on_path "$d"; then echo "$d"; return; fi
  done
  echo "$HOME/.local/bin"  # not on PATH yet: we create it and say what to add
}

dir="$(pick_dir)"
dest="$dir/$name"

if [ "${1:-}" = "--uninstall" ]; then
  if [ -L "$dest" ]; then
    if [ "$(readlink "$dest")" = "$src" ]; then
      rm "$dest"
      echo "Removed $dest"
    else
      echo "$dest points somewhere else ($(readlink "$dest")): not ours, left alone."
    fi
  elif [ -e "$dest" ]; then
    echo "$dest is not a symlink: left alone."
  else
    echo "Nothing to remove: $dest does not exist."
  fi
  exit 0
fi

if [ ! -x "$src" ]; then
  echo "mr-agent was not found at $src." >&2
  echo "Create the virtualenv first:  python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi

if [ -e "$dest" ] && [ ! -L "$dest" ]; then
  echo "$dest exists and is not a symlink: not overwriting it. Move it away or set MR_AGENT_BIN_DIR." >&2
  exit 1
fi

mkdir -p "$dir"
ln -sfn "$src" "$dest"
echo "Linked $dest -> $src"

if on_path "$dir"; then
  echo "Open a new terminal (or run \`hash -r\`) and type: mr-agent --help"
else
  echo "Note: $dir is not on your PATH. Add it, for example:"
  echo "  echo 'export PATH=\"$dir:\$PATH\"' >> ~/.zshrc && source ~/.zshrc"
fi
