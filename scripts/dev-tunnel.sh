#!/bin/sh
set -eu

PORT="${PORT:-8000}"
LOG_FILE="/tmp/yunqi-cloudflared.log"
rm -f "${LOG_FILE}"

# 公网暴露禁止使用默认口令；未显式设置时自动生成高熵随机口令
if [ -z "${ADMIN_TOKEN:-}" ] || [ "${ADMIN_TOKEN:-}" = "yunqi-admin-demo" ]; then
  ADMIN_TOKEN="$(./.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(18))')"
  export ADMIN_TOKEN
  echo "已自动生成本次公网运行的随机管理员口令（ADMIN_TOKEN）：${ADMIN_TOKEN}"
fi

echo "1) 正在启动 cloudflared 临时公网 HTTPS 隧道 -> http://127.0.0.1:${PORT} ..."
cloudflared tunnel --url "http://127.0.0.1:${PORT}" --no-autoupdate >"${LOG_FILE}" 2>&1 &
TUNNEL_PID=$!
trap 'kill "${TUNNEL_PID}" 2>/dev/null || true' EXIT INT TERM

PUBLIC_URL=""
for _ in $(seq 1 30); do
  PUBLIC_URL="$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "${LOG_FILE}" | head -n 1 || true)"
  if [ -n "${PUBLIC_URL}" ]; then
    break
  fi
  sleep 1
done

if [ -z "${PUBLIC_URL}" ]; then
  echo "未能从 cloudflared 日志解析公网地址，请查看 ${LOG_FILE}" >&2
  exit 1
fi

export PUBLIC_BASE_URL="${PUBLIC_URL}"
export REQUIRE_PUBLIC_URL="1"
echo "2) 公网 HTTPS 地址就绪：${PUBLIC_BASE_URL}"
echo "   - 落地页：${PUBLIC_BASE_URL}/?src=text"
echo "   - AI 手册：${PUBLIC_BASE_URL}/llms.txt"
echo "   - WorkBuddy MCP：${PUBLIC_BASE_URL}/connect/workbuddy"
echo "   - 验证仪表盘：${PUBLIC_BASE_URL}/dashboard（请使用上方 ADMIN_TOKEN 登录）"
echo "3) 正在启动酒店 Agent 服务（关闭含查询串的默认访问日志，避免手机号/令牌落盘）..."

exec ./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" --no-access-log
