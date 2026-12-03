#!/usr/bin/env bash
# Install the `arx` CLI (isolated) and run first-time setup.
#   ./install.sh                 # from a checkout
#   ./install.sh git+https://github.com/Russell-hci/arx
set -euo pipefail
SRC="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
if command -v uv >/dev/null 2>&1; then
  uv tool install --force --python ">=3.11" "$SRC"
elif command -v pipx >/dev/null 2>&1; then
  pipx install --force "$SRC"
else
  python3 -m pip install --user --upgrade "$SRC"
fi
command -v arx >/dev/null 2>&1 || { echo "Add ~/.local/bin to your PATH, then run: arx setup"; exit 0; }
command -v claude >/dev/null 2>&1 || echo "Note: install Claude Code first (https://code.claude.com)."
arx setup
