#!/usr/bin/env bash
# 将 review-board 技能以软链接方式安装到全部主流 Agent CLI 技能目录与 ~/.local/bin。
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SKILL_NAME="review-board"

chmod +x "$HERE/scripts/board.py"

SKILL_DIRS=(
  "$HOME/.claude/skills"
  "$HOME/.codex/skills"
  "$HOME/.agents/skills"
)

BACKUP_STAMP="$(date +%Y%m%dT%H%M%S)"

for base in "${SKILL_DIRS[@]}"; do
  mkdir -p "$base"
  target="$base/$SKILL_NAME"
  if [ -e "$target" ] && [ ! -L "$target" ]; then
    backup="${target}.bak-${BACKUP_STAMP}"
    mv "$target" "$backup"
    echo "backed up existing directory: $target -> $backup"
  fi
  ln -sfn "$HERE" "$target"
  echo "linked skill: $target -> $HERE"
done

mkdir -p "$HOME/.local/bin"
ln -sfn "$HERE/scripts/board.py" "$HOME/.local/bin/review-board"
echo "linked cli:   $HOME/.local/bin/review-board -> $HERE/scripts/board.py"
