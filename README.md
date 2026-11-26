# 云栖精品设计酒店 · Agent 直连服务验证 Demo（v2）

单进程 FastAPI 服务，同时暴露零配置发现层（`/`、`/llms.txt`、`/openapi.json`、`/connect/workbuddy`、`/skill.zip`）、REST `/api/v1/*`、MCP（Streamable HTTP `/mcp` + SSE `/sse`）、A2A（`/.well-known/agent-card.json` + `/a2a`）、DeepSeek 礼宾 Agent、模拟支付确认页与实时验证仪表盘。

## 快速启动
- 安装依赖：`uv sync`
- 运行全套检查（ruff + pyright + pytest）：`sh scripts/check.sh`
- 本地启动：`./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000`
- 带公网 HTTPS 隧道一键启动（供 WorkBuddy 实测）：`sh scripts/dev-tunnel.sh`

## 常用环境变量
- `PUBLIC_BASE_URL`：对外公网 HTTPS 地址（默认 `http://127.0.0.1:8000`）
- `ADMIN_TOKEN`：验证仪表盘 `/dashboard` 管理员口令（默认 `yunqi-admin-demo`）
- `DEEPSEEK_API_KEY`：DeepSeek 模型密钥（未配置时自动降级，不影响结构化预订）
- `DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）、`DEEPSEEK_MODEL`（默认 `deepseek-chat`）
- `DB_PATH`：SQLite 文件路径（默认 `yunqi_hotel.db`）
