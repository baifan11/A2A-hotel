#!/bin/sh
set -eu

if [ "$#" -lt 2 ]; then
  echo "用法: sh scripts/guard-scope.sh <base-ref> <target-ref> <allowed-prefix...>" >&2
  exit 1
fi

BASE_REF="$1"
TARGET_REF="$2"
shift 2

CHANGED="$(git diff --name-only "${BASE_REF}...${TARGET_REF}")"
if [ -z "$CHANGED" ]; then
  echo "范围检查失败：${TARGET_REF} 相对 ${BASE_REF} 没有任何改动。" >&2
  exit 1
fi

VIOLATIONS=""
for file in $CHANGED; do
  if [ "$file" = "app/domain/contracts.py" ] || [ "$file" = "pyproject.toml" ] || [ "$file" = "uv.lock" ]; then
    VIOLATIONS="${VIOLATIONS}\n  - ${file}（冻结契约/依赖文件，禁止修改）"
    continue
  fi
  MATCHED=0
  for prefix in "$@"; do
    case "$file" in
      "${prefix}"*)
        MATCHED=1
        break
        ;;
    esac
  done
  if [ "$MATCHED" -eq 0 ]; then
    VIOLATIONS="${VIOLATIONS}\n  - ${file}（超出允许目录范围：$*）"
  fi
done

if [ -n "$VIOLATIONS" ]; then
  printf "范围检查未通过：\n违规文件：%b\n请还原上述文件后重试。\n" "$VIOLATIONS" >&2
  exit 1
fi

echo "范围检查通过（${BASE_REF}...${TARGET_REF}）。"
