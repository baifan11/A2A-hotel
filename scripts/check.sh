#!/bin/sh
set -eu

# 兼容 git worktree：若当前目录没有 .venv，则自动复用主仓库的 .venv
if [ ! -x "./.venv/bin/python" ]; then
  GIT_COMMON_DIR="$(git rev-parse --git-common-dir 2>/dev/null || true)"
  if [ -n "$GIT_COMMON_DIR" ]; then
    MAIN_ROOT="$(cd "$GIT_COMMON_DIR/.." && pwd)"
    # 若主仓库下有 .venv 或同级 vaquita 工作树下有 .venv，建立 gitignored 软链
    if [ -x "$MAIN_ROOT/.venv/bin/python" ] && [ ! -e "./.venv" ]; then
      ln -s "$MAIN_ROOT/.venv" "./.venv"
    elif [ -x "/Users/baifan/orca/workspaces/A2A-hotel/vaquita/.venv/bin/python" ] && [ ! -e "./.venv" ]; then
      ln -s "/Users/baifan/orca/workspaces/A2A-hotel/vaquita/.venv" "./.venv"
    fi
  fi
fi

if [ ! -x "./.venv/bin/python" ]; then
  echo "找不到 Python 虚拟环境 (.venv)，请先由总协调运行 uv sync。" >&2
  exit 1
fi

echo "[check] 1/3 代码规范检查 (ruff)..."
./.venv/bin/ruff check app tests

echo "[check] 2/3 静态类型检查 (pyright)..."
./.venv/bin/pyright --pythonpath ./.venv/bin/python

echo "[check] 3/3 自动化测试 (pytest)..."
./.venv/bin/pytest -q
