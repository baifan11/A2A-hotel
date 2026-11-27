#!/bin/sh
set -eu

PORT="${PORT:-8000}"

# 公网暴露禁止使用默认口令；未显式设置时自动生成高熵随机口令
if [ -z "${ADMIN_TOKEN:-}" ] || [ "${ADMIN_TOKEN:-}" = "yunqi-admin-demo" ]; then
  ADMIN_TOKEN="$(./.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(18))')"
  export ADMIN_TOKEN
  echo "已自动生成本次公网运行的随机管理员口令（ADMIN_TOKEN）：${ADMIN_TOKEN}"
fi

# Do not inherit ~/.cloudflared/config.yml (it can contain another tunnel's ingress).
# Each invocation owns a private directory, including its log and empty config.
TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/yunqi-cloudflared.XXXXXXXX")"
CONFIG_FILE="${TEMP_DIR}/config.yml"
LOG_FILE="${TEMP_DIR}/cloudflared.log"
TUNNEL_PID=""
APP_PID=""

cleanup() {
  status=$?
  trap - 0 HUP INT TERM
  if [ -n "${APP_PID}" ]; then kill "${APP_PID}" 2>/dev/null || true; fi
  if [ -n "${TUNNEL_PID}" ]; then kill "${TUNNEL_PID}" 2>/dev/null || true; fi
  if [ -n "${APP_PID}" ]; then wait "${APP_PID}" 2>/dev/null || true; fi
  if [ -n "${TUNNEL_PID}" ]; then wait "${TUNNEL_PID}" 2>/dev/null || true; fi
  rm -f "${CONFIG_FILE}" "${LOG_FILE}"
  rmdir "${TEMP_DIR}" 2>/dev/null || true
  exit "${status}"
}
trap cleanup 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

printf '{}\n' >"${CONFIG_FILE}"

report_tunnel_failure() {
  echo "隧道未能正常运行，cloudflared 最近日志：" >&2
  if [ -s "${LOG_FILE}" ]; then tail -n 20 "${LOG_FILE}" >&2; fi
}

echo "1) 正在启动 cloudflared 临时公网 HTTPS 隧道 -> http://127.0.0.1:${PORT} ..."
cloudflared tunnel --config "${CONFIG_FILE}" --url "http://127.0.0.1:${PORT}" --no-autoupdate >"${LOG_FILE}" 2>&1 &
TUNNEL_PID=$!

PUBLIC_URL=""
for _ in $(seq 1 30); do
  PUBLIC_URL="$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "${LOG_FILE}" | head -n 1 || true)"
  if [ -n "${PUBLIC_URL}" ]; then
    break
  fi
  if ! kill -0 "${TUNNEL_PID}" 2>/dev/null; then
    wait "${TUNNEL_PID}" 2>/dev/null || true
    TUNNEL_PID=""
    report_tunnel_failure
    exit 1
  fi
  sleep 1
done

if [ -z "${PUBLIC_URL}" ]; then
  echo "未能从 cloudflared 日志解析公网地址。" >&2
  report_tunnel_failure
  exit 1
fi
if ! kill -0 "${TUNNEL_PID}" 2>/dev/null; then
  wait "${TUNNEL_PID}" 2>/dev/null || true
  TUNNEL_PID=""
  report_tunnel_failure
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

./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" --no-access-log &
APP_PID=$!

# Supervise both children so a stopped tunnel does not leave a misleading demo running.
while kill -0 "${APP_PID}" 2>/dev/null; do
  if ! kill -0 "${TUNNEL_PID}" 2>/dev/null; then
    wait "${TUNNEL_PID}" 2>/dev/null || true
    TUNNEL_PID=""
    report_tunnel_failure
    exit 1
  fi
  sleep 1
done
app_status=0
wait "${APP_PID}" || app_status=$?
APP_PID=""
exit "${app_status}"
