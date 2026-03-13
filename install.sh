#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "Installing PyYAML..."
pip install pyyaml

echo "Installing Claude Code skills..."
mkdir -p ~/.claude/commands
cp "$SCRIPT_DIR/skills/local-review.md" ~/.claude/commands/

echo "Creating lcr symlink..."
ln -sf "$SCRIPT_DIR/local_code_review.py" /usr/local/bin/lcr

echo "Done. Run 'lcr review' from any git repo on a feature branch."
