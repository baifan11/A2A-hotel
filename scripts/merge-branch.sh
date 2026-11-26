#!/bin/sh
set -eu

if [ "$#" -lt 1 ]; then
  echo "用法: sh scripts/merge-branch.sh <branch> [--review-note \"<审查结论>\"]" >&2
  exit 1
fi

BRANCH="$1"
shift

REVIEW_NOTE=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --review-note)
      REVIEW_NOTE="${2:-}"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 1
      ;;
  esac
done

if [ -n "$(git status --porcelain)" ]; then
  echo "合并失败：工作区存在未提交改动，请先清理后再合并。" >&2
  exit 1
fi

echo "正在以 --no-ff 方式暂存合并分支 ${BRANCH}..."
if ! git merge --no-ff --no-commit "${BRANCH}"; then
  echo "合并冲突，已自动回滚。" >&2
  git merge --abort 2>/dev/null || true
  exit 1
fi

echo "合并前自动执行 ruff、pyright 与 pytest..."
if ! sh scripts/check.sh; then
  echo "检查未通过，已自动回滚合并（git merge --abort）。请修复后重试。" >&2
  git merge --abort 2>/dev/null || true
  exit 1
fi

CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
COMMIT_MSG="Merge branch '${BRANCH}' into ${CURRENT_BRANCH}"
if [ -n "${REVIEW_NOTE}" ]; then
  COMMIT_MSG="${COMMIT_MSG}

Review: ${REVIEW_NOTE}"
fi

git commit -m "${COMMIT_MSG}"
echo "合并成功：${BRANCH} 已通过全部检查并合入 ${CURRENT_BRANCH}。"
