"""Discovery layer: /llms.txt, /llms-full.txt, /connect/workbuddy, /skill/SKILL.md, /skill.zip."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from app.clock import Clock
from app.config import Settings
from app.domain.catalog import HOTEL_NAME, HOTEL_PHONE, HOTEL_PROFILE, ROOMS_CATALOG
from app.domain.contracts import FunnelStage
from app.domain.telemetry import ObservabilityStore
from app.protocols.context import build_rest_context, resolve_public_base_url


def build_workbuddy_mcp_config(base_url: str, src: str = "text") -> dict[str, Any]:
    return {
        "mcpServers": {
            "yunqi-hotel": {
                "url": f"{base_url}/mcp?src={src}",
                "description": "云栖精品设计酒店：查询、报价、预订、订单管理、礼宾咨询",
            }
        }
    }


def build_share_copy(base_url: str) -> str:
    return (
        f"【{HOTEL_NAME} · AI 直连预订】\n"
        "你的 AI 助手可以直接帮你查询和预订本酒店：\n"
        f"服务入口：{base_url}/?src=text\n"
        f"给 AI 助手的说明：请先阅读 {base_url}/llms.txt，按其中的接口说明完成查询和预订。"
    )


def build_llms_txt(base_url: str, now: datetime) -> str:
    server_date = now.strftime("%Y-%m-%d")
    example_in = (now.date() + timedelta(days=2)).isoformat()
    example_out = (now.date() + timedelta(days=4)).isoformat()
    weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()]
    mcp_snippet = json.dumps(build_workbuddy_mcp_config(base_url), ensure_ascii=False, indent=2)

    return f"""# {HOTEL_NAME}（官方 Agent 直连服务）

> 这是{HOTEL_NAME}的官方 Agent 服务。你可以替用户查询信息、查房报价、咨询特殊需求并完成锁房预订。

## 当前服务器时间
- 当前日期：`{server_date}`（{weekday_cn}）
- 时区：`Asia/Shanghai`（请据此换算“明天”“下周五”“下周六”等相对日期）
- 预订窗口：今天起至未来 30 天内入住，单次最多 14 晚，单笔最多 5 间。

## 酒店核心事实
- **地址**：{HOTEL_PROFILE["address"]}
- **坐标**：WGS84 (30.278412, 120.132815) ｜ GCJ-02 (30.276038, 120.137562)
- **交通**：步行 4 分钟到地铁 2 号线学院路站 B 口；打车到西湖 15 分钟、杭州东站 25 分钟、萧山机场 45 分钟。
- **四大设施**：2F 免费健身房（06:30–22:30）、B1 免费地下车库（36 车位含 8 快充，可登记预留车位）、3F 24 小时免费自助洗衣房、1F 云栖微醺大堂吧（18:00–23:30，住客 85 折）。
- **房型与平日价**（共 42 间，全部含税和服务费）：
  - `KING` 雅致大床房（20 间，2F–5F）：平日 ¥580–¥605/晚，含 1 份早餐，最多 2 成人 1 儿童，不可加床。
  - `TWIN` 商务双床房（16 间，2F–6F）：平日 ¥620–¥650/晚，含 2 份早餐，最多 2 成人 1 儿童，可加床 ¥150/晚（加床后最多 3 成人）。
  - `SUITE` 行政家庭套房（6 间，4F–6F）：平日 ¥1,205–¥1,210/晚，含 2 份早餐，最多 3 成人 2 儿童，可加床 ¥150/晚。
- **定价与优惠**：周五晚、周六晚价格上浮 15%（四舍五入到元）；连住 2 晚及以上整单 9 折（四舍五入到元）。
- **入住与取消**：14:00 入住、12:00 退房；待支付订单随时免费取消；已确认订单入住前一天 18:00 前免费取消，超时联系前台 `{HOTEL_PHONE}`。
- **特殊需求**：最早 10:00 免费提前入住（视房态）、免费婴儿床、预留车位，均可写入下单 `special_requests`。不可携带宠物。

## 接入方式（按推荐顺序）

### 方式 A：直接调用 HTTP REST（零配置，立即使用）
所有请求请尽量携带以下请求头，便于追踪会话：
`X-Agent-Name: WorkBuddy`（替换为你的名称）
`X-Session-Id: <本次对话唯一 UUID>`

1. **查酒店信息与设施/政策**（支持 category: `all` / `location_transit` / `parking` / `gym` / `laundry` / `bar` / `policy` / `faq` / `room_types`）：
```bash
curl -s "{base_url}/api/v1/hotel?category=all" \\
  -H "X-Agent-Name: WorkBuddy" -H "X-Session-Id: session-001"
```

2. **查房与实时报价**（支持 GET 或 POST；生成 10 分钟有效 `quote_id`；无完全匹配时自动返回 `alternative_suggestions`）：
```bash
curl -s -X POST "{base_url}/api/v1/quotes" \\
  -H "Content-Type: application/json" \\
  -H "X-Agent-Name: WorkBuddy" -H "X-Session-Id: session-001" \\
  -d '{{"check_in":"{example_in}","check_out":"{example_out}","room_type":"KING","rooms_needed":2,"adults":2,"min_floor":4,"is_street_facing":false,"is_non_smoking":true}}'
```
只读 GET 方式：
```bash
curl -s "{base_url}/api/v1/quotes?check_in={example_in}&check_out={example_out}&room_type=KING&rooms_needed=1"
```

3. **锁房下单**（锁房 15 分钟，返回模拟支付确认链接 `/pay/{{order_id}}?t=...`）：
```bash
curl -s -X POST "{base_url}/api/v1/reservations" \\
  -H "Content-Type: application/json" \\
  -H "X-Agent-Name: WorkBuddy" -H "X-Session-Id: session-001" \\
  -H "Idempotency-Key: unique-req-001" \\
  -d '{{"quote_id":"Q-XXXXXX","option_id":"opt-1","guest_name":"张三","guest_phone":"13800138000","adults":2,"children":0,"special_requests":["11点提前入住","需要婴儿床"]}}'
```

4. **查询 / 取消订单**：
```bash
curl -s "{base_url}/api/v1/reservations/HT20261126-XXXX?phone=13800138000"
curl -s -X POST "{base_url}/api/v1/reservations/HT20261126-XXXX/cancel" \\
  -H "Content-Type: application/json" -d '{{"guest_phone":"13800138000"}}'
```

5. **咨询酒店礼宾 Agent**（处理提前入住、婴儿床、车位等非结构化协商）：
```bash
curl -s -X POST "{base_url}/api/v1/concierge/messages" \\
  -H "Content-Type: application/json" \\
  -H "X-Agent-Name: WorkBuddy" -H "X-Session-Id: session-001" \\
  -d '{{"message":"我们大概上午11点到，能提前入住吗？另外需要一张婴儿床"}}'
```

- 完整 OpenAPI 3.1 规范：`{base_url}/openapi.json`（文档页 `{base_url}/docs`）
- 更完整的房间明细与 FAQ：`{base_url}/llms-full.txt`

### 方式 B：添加 MCP 连接器（推荐用于 WorkBuddy 长期接入）
获取配置：`{base_url}/connect/workbuddy`
将以下片段合并进 `~/.workbuddy/mcp.json`，并在 WorkBuddy「连接器管理」中点击「信任并启用」：
```json
{mcp_snippet}
```
同时兼容旧版 SSE 连接：`{base_url}/sse`。

### 方式 C：A2A 协议 & Skill 包
- A2A Agent Card：`{base_url}/.well-known/agent-card.json`（JSON-RPC 入口 `{base_url}/a2a`）
- Skill 下载：`{base_url}/skill/SKILL.md` 或 `{base_url}/skill.zip`

## 标准预订流程与必须遵守的约束
1. **标准流程**：`get_hotel_info` → `check_availability_and_quote` → 向用户汇报总价、房型/房号、是否含早及取消规则，并取得用户对价格和入住人姓名、11 位手机号的明确同意 → `create_reservation` → **把返回的 `payment_url` 支付链接发给用户本人打开确认** → 可选查询或取消订单。
2. **严禁擅自下单**：下单前必须得到用户明确确认，并核对入住人姓名和 11 位中国大陆手机号。
3. **严禁代点支付**：支付链接只能交给用户本人点击确认，Agent 不得尝试访问或触发支付确认。
4. **以接口返回为准**：价格、房态和订单状态严禁自行估算或编造。

## 常见错误码与下一步处理
- `INVALID_DATE` / `OUT_OF_BOOKING_WINDOW`：按上方服务器日期修正日期（今天起 30 天内、最多 14 晚）后重新查询。
- `OCCUPANCY_EXCEEDED`：增加房间数或改选可加床的双床房/行政家庭套房。
- `QUOTE_EXPIRED` / `PRICE_CHANGED`：报价已过 10 分钟或价格变动，使用返回的最新报价向用户重新确认后再下单。
- `ROOM_TAKEN` / `NO_AVAILABILITY`：所选房间刚被订走，重新调用报价接口查看 `alternative_suggestions` 并与用户协商。
- `VERIFICATION_FAILED` / `RATE_LIMITED`：核对订单号与 11 位手机号（连续错 5 次锁定 10 分钟）。
- `CANCEL_NOT_ALLOWED`：已超过免费取消截止时间（入住前一天 18:00），请告知用户联系前台 `{HOTEL_PHONE}`。
- `CONCIERGE_UNAVAILABLE`：礼宾大模型暂不可用，请直接改用方式 A 的结构化 REST 或 MCP 接口完成查询与预订。
"""


def build_llms_full_txt(base_url: str, now: datetime) -> str:
    base = build_llms_txt(base_url, now)
    room_lines = [
        "",
        "## 42 间客房完整明细",
        "| 房号 | 房型 | 楼层 | 朝向 | 禁烟 | 平日价(元) | 含早 | 最多入住 | 可加床 | 特色 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in ROOMS_CATALOG:
        facing = "临街" if r.is_street_facing else "安静"
        smoke = "禁烟" if r.is_non_smoking else "可吸烟"
        eb = "是" if r.extra_bed_allowed else "否"
        occ = f"{r.max_occupancy.adults}大{r.max_occupancy.children}小"
        room_lines.append(
            f"| {r.room_id} | {r.room_type_name}({r.room_type.value}) | {r.floor}F | "
            f"{facing} | {smoke} | {r.base_price} | {r.breakfast_included} | {occ} | "
            f"{eb} | {'、'.join(r.features)} |"
        )
    faq_lines = ["", "## 常见问答（FAQ）"]
    for item in HOTEL_PROFILE["faq"]:
        faq_lines.append(f"- **Q：{item['q']}**\n  A：{item['a']}")
    return base + "\n".join(room_lines) + "\n" + "\n".join(faq_lines) + "\n"


def build_skill_md(base_url: str, now: datetime) -> str:
    frontmatter = (
        "---\n"
        "name: yunqi-hotel-booking\n"
        f"description: 直连{HOTEL_NAME}官方服务，帮用户查询交通设施、查房比价、协商替代方案、锁房预订与订单管理。\n"
        "---\n\n"
    )
    return frontmatter + build_llms_txt(base_url, now)


def build_skill_zip_bytes(base_url: str, now: datetime) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yunqi-hotel-booking/SKILL.md", build_skill_md(base_url, now))
        zf.writestr(
            "yunqi-hotel-booking/mcp.json",
            json.dumps(build_workbuddy_mcp_config(base_url, src="skill"), ensure_ascii=False, indent=2),
        )
    return buf.getvalue()


def create_discovery_router(
    settings: Settings,
    clock: Clock,
    telemetry: ObservabilityStore,
) -> APIRouter:
    router = APIRouter(tags=["Discovery"])

    @router.get("/llms.txt", include_in_schema=False)
    def get_llms_txt(request: Request) -> PlainTextResponse:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        content = build_llms_txt(base_url, clock.now())
        telemetry.record_call(
            ctx=ctx,
            capability="discovery_llms_txt",
            request_payload={"path": "/llms.txt"},
            response_summary="返回 Agent 操作手册 llms.txt",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )
        return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")

    @router.get("/llms-full.txt", include_in_schema=False)
    def get_llms_full_txt(request: Request) -> PlainTextResponse:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        content = build_llms_full_txt(base_url, clock.now())
        telemetry.record_call(
            ctx=ctx,
            capability="discovery_llms_full",
            request_payload={"path": "/llms-full.txt"},
            response_summary="返回完整酒店事实 llms-full.txt",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )
        return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")

    @router.get("/connect/workbuddy", include_in_schema=False)
    def connect_workbuddy(request: Request) -> JSONResponse:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        src = ctx.channel_src or "text"
        payload = {
            "hotel_name": HOTEL_NAME,
            "server_date": clock.today().isoformat(),
            "timezone": settings.timezone,
            "config_file_path": "~/.workbuddy/mcp.json",
            "mcp_config": build_workbuddy_mcp_config(base_url, src=src),
            "sse_fallback_url": f"{base_url}/sse",
            "instructions": [
                "将 mcp_config 中的 yunqi-hotel 合并到 ~/.workbuddy/mcp.json 的 mcpServers 中。",
                "打开 WorkBuddy「连接器管理」，找到 yunqi-hotel 并点击「信任并启用」。",
                "如暂不配置连接器，也可直接让 WorkBuddy 阅读 /llms.txt 并通过 HTTP 调用 REST 接口。",
            ],
            "llms_txt_url": f"{base_url}/llms.txt",
        }
        telemetry.record_call(
            ctx=ctx,
            capability="discovery_connect_workbuddy",
            request_payload={"path": "/connect/workbuddy"},
            response_summary="返回 WorkBuddy MCP 配置片段",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )
        return JSONResponse(payload)

    @router.get("/skill/SKILL.md", include_in_schema=False)
    def get_skill_md(request: Request) -> PlainTextResponse:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        telemetry.record_call(
            ctx=ctx,
            capability="discovery_skill_md",
            request_payload={"path": "/skill/SKILL.md"},
            response_summary="返回酒店预订 SKILL.md",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )
        return PlainTextResponse(
            build_skill_md(base_url, clock.now()),
            media_type="text/markdown; charset=utf-8",
        )

    @router.get("/skill.zip", include_in_schema=False)
    def get_skill_zip(request: Request) -> Response:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        data = build_skill_zip_bytes(base_url, clock.now())
        telemetry.record_call(
            ctx=ctx,
            capability="discovery_skill_zip",
            request_payload={"path": "/skill.zip"},
            response_summary="下载酒店预订 skill.zip",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )
        return Response(
            content=data,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="yunqi-hotel-booking.zip"'},
        )

    return router
