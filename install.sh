#!/usr/bin/env bash
# 将 review-board 技能以软链接方式安装到主流 Agent CLI 技能目录与 ~/.local/bin；
# 仅当显式传入 --preset <name> 时才调用 scripts/apply_preset.py 更新用户配置。
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SKILL_NAME="review-board"
PRESET_NAME=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --preset)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "错误: --preset 需要提供预设名称（例如: residential-egress）" >&2
        exit 2
      fi
      case "$2" in
        -*)
          echo "错误: 非法的预设名称: $2" >&2
          exit 2
          ;;
      esac
      PRESET_NAME="$2"
      shift 2
      ;;
    --preset=*)
      PRESET_NAME="${1#--preset=}"
      if [ -z "$PRESET_NAME" ]; then
        echo "错误: --preset 需要提供预设名称（例如: residential-egress）" >&2
        exit 2
      fi
      case "$PRESET_NAME" in
        -*)
          echo "错误: 非法的预设名称: $PRESET_NAME" >&2
          exit 2
          ;;
      esac
      shift
      ;;
    -h|--help)
      echo "用法: ./install.sh [--preset <preset-name>]"
      exit 0
      ;;
    *)
      echo "错误: 未知参数: $1" >&2
      exit 2
      ;;
  esac
done

# 若指定了预设，先校验并写入用户配置（非法预设名或配置冲突时直接退出，不改动现有软链接）
if [ -n "$PRESET_NAME" ]; then
  python3 "$HERE/scripts/apply_preset.py" "$PRESET_NAME"
fi

chmod +x "$HERE/scripts/board.py" "$HERE/scripts/apply_preset.py"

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
