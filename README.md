# 云栖精品设计酒店 · Agent 直连服务验证 Demo（v2）

单进程 FastAPI 服务，同时暴露零配置发现层（`/`、`/llms.txt`、`/openapi.json`、`/connect/workbuddy`、`/skill.zip`）、REST `/api/v1/*`、MCP（Streamable HTTP `/mcp` + SSE `/sse`）、A2A（`/.well-known/agent-card.json` + `/a2a`）、DeepSeek 礼宾 Agent、模拟支付确认页与实时验证仪表盘。

## 快速启动
- 安装依赖：`uv sync`
- 运行全套检查（ruff + pyright + pytest）：`sh scripts/check.sh`
- 本地启动：`./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log`
- 带公网 HTTPS 隧道一键启动（供 WorkBuddy 实测）：`sh scripts/dev-tunnel.sh`

## 常用环境变量
- `PUBLIC_BASE_URL`：对外公网 HTTPS 地址（默认 `http://127.0.0.1:8000`）
- `ADMIN_TOKEN`：验证仪表盘 `/dashboard` 管理员口令（仅本机默认 `yunqi-admin-demo`）。公网地址或非本机监听必须配置非空、非默认的随机口令，并设置 `PUBLIC_BASE_URL`；`REQUIRE_PUBLIC_URL=1` 时要求非本机 HTTPS 地址。
- `DEEPSEEK_API_KEY`：DeepSeek 模型密钥（未配置时自动降级，不影响结构化预订）
- `DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）、`DEEPSEEK_MODEL`（默认 `deepseek-chat`）
- `DB_PATH`：SQLite 文件路径（默认 `yunqi_hotel.db`）

启动校验读取 `HOST` 环境变量；自行指定 Uvicorn `--host` 或通过反向代理暴露时，应使配置与实际监听一致，并在对外提供服务前设置随机管理员口令。

匿名 A2A 续聊使用服务生成的高随机性任务 ID；持有任务 ID 的调用方可继续或读取该任务，故请将 ID 当作秘密。需要按调用方隔离任务列表时，请使用固定且保密的 `X-A2A-Caller-Token`（或 `Authorization` / `X-Session-Id`）；服务仅用该值划分作用域，并不验证持有人身份。任务数据在服务重启后不会保留。

报告中的会话耗时是首次到末次记录的时间跨度，单次调用可能为零；平均响应时间单独列出。

旧数据库首次启动时，只修正与旧周末舍入结果完全相同的未来可售房价；有订单占用的房态待释放后处理，既有订单和报价记录不改写。若曾手工设定与旧舍入值恰好相同的房价，升级前需要核对，因为无法从数值区分它和旧数据。
