"""Official MCP Python SDK v2.3.0 server exposing Streamable HTTP (/mcp) + SSE (/sse) compat."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterable, MutableMapping
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from app.domain.catalog import HOTEL_NAME, HOTEL_PROFILE
from app.domain.contracts import (
    CancelResult,
    ConciergeResponse,
    ConciergeService,
    CreateReservationRequest,
    HotelEngine,
    HotelError,
    HotelInfoCategory,
    HotelInfoResponse,
    QuoteRequest,
    QuoteResponse,
    RequestContext,
    ReservationCard,
)
from app.domain.telemetry import redact_phones
from app.protocols.context import DEFAULT_TRUSTED_PROXIES, SlidingWindowRateLimiter


def _build_mcp_context(
    mcp_ctx: Context | None,
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> RequestContext:
    session_id = ""
    agent_name = "MCP-Client"
    client_version: str | None = None
    channel_src: str | None = None
    ip = "127.0.0.1"

    if mcp_ctx is not None:
        headers = mcp_ctx.headers or {}
        lower_headers = {k.lower(): v for k, v in headers.items()}
        if lower_headers.get("mcp-session-id"):
            session_id = str(lower_headers["mcp-session-id"])
        if lower_headers.get("x-agent-name"):
            agent_name = lower_headers["x-agent-name"]

        req_ctx_inner = getattr(mcp_ctx, "request_context", None)
        http_req = getattr(req_ctx_inner, "request", None) if req_ctx_inner is not None else None
        if http_req is not None:
            peer_ip = http_req.client.host if getattr(http_req, "client", None) else "127.0.0.1"
            ip = peer_ip
            if peer_ip in set(trusted_proxies):
                if lower_headers.get("cf-connecting-ip"):
                    ip = lower_headers["cf-connecting-ip"].split(",")[0].strip()
                elif lower_headers.get("x-forwarded-for"):
                    ip = lower_headers["x-forwarded-for"].split(",")[0].strip()
            if hasattr(http_req, "query_params"):
                src = http_req.query_params.get("src")
                if src:
                    channel_src = str(src).strip()[:32]
                if not session_id:
                    q_sid = http_req.query_params.get("session_id")
                    if q_sid:
                        session_id = f"mcp-sse-{q_sid}"

        session = getattr(mcp_ctx, "session", None)
        if not session_id and session is not None:
            session_id = f"mcp-conn-{id(session):x}"
        client_params = getattr(session, "client_params", None) if session is not None else None
        # MCP v2.3.0 uses snake_case `client_info` (keep `clientInfo` fallback for older clients)
        client_info = (
            getattr(client_params, "client_info", None)
            or getattr(client_params, "clientInfo", None)
            if client_params
            else None
        )
        if client_info is not None:
            if getattr(client_info, "name", None):
                agent_name = str(client_info.name)
            if getattr(client_info, "version", None):
                client_version = str(client_info.version)

    if not session_id:
        session_id = f"mcp-{uuid.uuid4().hex[:12]}"

    return RequestContext(
        protocol="MCP",
        agent_name=agent_name,
        client_version=client_version,
        session_id=session_id,
        channel_src=channel_src,
        ip=ip,
        request_id=str(uuid.uuid4())[:12],
    )


def _format_hotel_error(exc: HotelError) -> ToolError:
    payload = json.dumps(redact_phones(exc.to_dict()), ensure_ascii=False)
    summary = str(redact_phones(f"[{exc.code.value}] {exc.message}。建议：{exc.hint}"))
    return ToolError(f"{summary} | {payload}")


def build_mcp_server(
    engine: HotelEngine,
    concierge: ConciergeService,
    mcp_limiter: SlidingWindowRateLimiter,
    concierge_limiter: SlidingWindowRateLimiter,
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> MCPServer:
    server = MCPServer(
        name="yunqi-hotel",
        title=f"{HOTEL_NAME}官方 Agent 服务",
        description="提供云栖精品设计酒店的信息查询、实时查房报价、锁房预订、订单查询/取消与礼宾协商能力。",
        version="0.2.0",
        instructions=(
            "调用 create_reservation 前必须先通过 check_availability_and_quote 获取报价，"
            "并取得用户对价格、房型及入住人姓名、11 位手机号的明确同意。"
            "下单后会返回模拟支付链接 payment_url，请交由用户本人打开确认，切勿代点支付。"
        ),
    )

    @server.tool(
        name="get_hotel_info",
        description=(
            "查询云栖精品设计酒店的位置交通、停车、健身房、洗衣房、大堂吧、入住取消政策、FAQ 与房型说明。"
            "适用于用户首次了解酒店或咨询具体设施政策。"
        ),
        structured_output=True,
    )
    async def get_hotel_info(
        ctx: Context,
        category: HotelInfoCategory = "all",
    ) -> HotelInfoResponse:
        req_ctx = _build_mcp_context(ctx, trusted_proxies)
        try:
            mcp_limiter.check(req_ctx.ip)
            return await asyncio.to_thread(engine.get_hotel_info, category, req_ctx)
        except HotelError as exc:
            raise _format_hotel_error(exc) from exc

    @server.tool(
        name="check_availability_and_quote",
        description=(
            "按入住/退房日期、房型偏好（支持中文别名）、房间数、人数与楼层/安静/禁烟偏好查询真实可售房态并生成 10 分钟报价单。"
            "若无完全匹配，会自动按规则生成替代方案并标注差价。下单前应先调用本工具向用户报价确认。"
        ),
        structured_output=True,
    )
    async def check_availability_and_quote(
        ctx: Context,
        check_in: str,
        check_out: str,
        room_type: str | None = None,
        rooms_needed: int = 1,
        adults: int = 2,
        children: int = 0,
        min_floor: int | None = None,
        max_floor: int | None = None,
        is_street_facing: bool | None = None,
        is_non_smoking: bool | None = None,
    ) -> QuoteResponse:
        req_ctx = _build_mcp_context(ctx, trusted_proxies)
        req = QuoteRequest(
            check_in=check_in,
            check_out=check_out,
            room_type=room_type,
            rooms_needed=rooms_needed,
            adults=adults,
            children=children,
            min_floor=min_floor,
            max_floor=max_floor,
            is_street_facing=is_street_facing,
            is_non_smoking=is_non_smoking,
        )
        try:
            mcp_limiter.check(req_ctx.ip)
            return await asyncio.to_thread(engine.check_availability_and_quote, req, req_ctx)
        except HotelError as exc:
            raise _format_hotel_error(exc) from exc

    @server.tool(
        name="create_reservation",
        description=(
            "锁定房间 15 分钟并生成待支付订单及支付确认链接。"
            "前置要求：必须先向用户说明方案总价，并取得用户对价格与入住人姓名、11 位手机号的明确确认。"
            "下单后请把 payment_url 交给用户本人点击确认，不要代用户支付。"
        ),
        structured_output=True,
    )
    async def create_reservation(
        ctx: Context,
        guest_name: str,
        guest_phone: str,
        quote_id: str | None = None,
        option_id: str | None = None,
        room_ids: list[str] | None = None,
        check_in: str | None = None,
        check_out: str | None = None,
        room_type: str | None = None,
        rooms_count: int = 1,
        adults: int = 2,
        children: int = 0,
        min_floor: int | None = None,
        max_floor: int | None = None,
        is_street_facing: bool | None = None,
        is_non_smoking: bool | None = None,
        special_requests: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> ReservationCard:
        req_ctx = _build_mcp_context(ctx, trusted_proxies)
        req = CreateReservationRequest(
            quote_id=quote_id,
            option_id=option_id,
            room_ids=room_ids,
            check_in=check_in,
            check_out=check_out,
            room_type=room_type,
            rooms_count=rooms_count,
            min_floor=min_floor,
            max_floor=max_floor,
            is_street_facing=is_street_facing,
            is_non_smoking=is_non_smoking,
            guest_name=guest_name,
            guest_phone=guest_phone,
            adults=adults,
            children=children,
            special_requests=special_requests or [],
            idempotency_key=idempotency_key,
        )
        try:
            mcp_limiter.check(req_ctx.ip)
            return await asyncio.to_thread(engine.create_reservation, req, req_ctx)
        except HotelError as exc:
            raise _format_hotel_error(exc) from exc

    @server.tool(
        name="manage_reservation",
        description=(
            "查询或取消已创建的预订订单。需提供订单号 order_id 与下单时预留的 11 位手机号。"
            "action 取 query（查询）或 cancel（取消并释放库存）。"
        ),
        structured_output=True,
    )
    async def manage_reservation(
        ctx: Context,
        action: str,
        order_id: str,
        guest_phone: str,
    ) -> ReservationCard | CancelResult:
        req_ctx = _build_mcp_context(ctx, trusted_proxies)
        try:
            mcp_limiter.check(req_ctx.ip)
            normalized = action.strip().lower()
            if normalized == "query":
                return await asyncio.to_thread(
                    engine.query_reservation, order_id, guest_phone, req_ctx
                )
            if normalized == "cancel":
                return await asyncio.to_thread(
                    engine.cancel_reservation, order_id, guest_phone, req_ctx
                )
            raise ValueError("action 仅支持 query 或 cancel")
        except HotelError as exc:
            raise _format_hotel_error(exc) from exc

    @server.tool(
        name="ask_concierge",
        description=(
            "用自然语言与酒店礼宾 Agent 对话，适用于提前入住、婴儿床、预留车位等非结构化协商与政策咨询。"
            "若礼宾模型暂不可用，请回退使用上面的结构化工具。"
        ),
        structured_output=True,
    )
    async def ask_concierge(
        ctx: Context,
        message: str,
        session_id: str | None = None,
    ) -> ConciergeResponse:
        req_ctx = _build_mcp_context(ctx, trusted_proxies)
        try:
            mcp_limiter.check(req_ctx.ip)
            concierge_limiter.check(req_ctx.ip)
            return await concierge.ask(message, session_id, req_ctx)
        except HotelError as exc:
            raise _format_hotel_error(exc) from exc

    @server.resource("yunqi://hotel/profile", name="酒店完整档案", mime_type="application/json")
    def hotel_profile_resource() -> str:
        return json.dumps(HOTEL_PROFILE, ensure_ascii=False, indent=2)

    @server.prompt(name="book_hotel", description="标准酒店查询与预订引导模板")
    def book_hotel_prompt(check_in: str, check_out: str, preferences: str = "") -> str:
        return (
            f"请帮我查询{HOTEL_NAME} {check_in} 至 {check_out} 的可售房源与报价。"
            f"偏好：{preferences or '无特殊偏好'}。"
            "请先列出精确匹配方案（如无则说明替代方案和差价），等我确认价格并提供姓名、手机号后再帮我锁房下单。"
        )

    return server


def build_transport_security() -> TransportSecuritySettings:
    """Disable strict localhost-only host filter so Cloudflare Tunnel / custom domains never 421."""
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


class CompositeMcpApp:
    """ASGI dispatcher serving /mcp and /mcp/ directly (no 404/redirect) alongside legacy /sse."""

    def __init__(self, streamable_app: Any, sse_app: Any) -> None:
        self.streamable_app = streamable_app
        self.sse_app = sse_app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = str(scope.get("path", ""))
            if path in ("/mcp", "/mcp/"):
                normalized = dict(scope)
                normalized["path"] = "/mcp"
                normalized["raw_path"] = b"/mcp"
                await self.streamable_app(normalized, receive, send)
                return
        await self.sse_app(scope, receive, send)


def create_mcp_apps(
    engine: HotelEngine,
    concierge: ConciergeService,
    mcp_limiter: SlidingWindowRateLimiter,
    concierge_limiter: SlidingWindowRateLimiter,
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> tuple[MCPServer, Any, MCPServer, Any, CompositeMcpApp]:
    """Create Streamable HTTP (/mcp) and legacy SSE (/sse) MCP apps plus unified dispatcher."""
    security = build_transport_security()

    http_mcp = build_mcp_server(engine, concierge, mcp_limiter, concierge_limiter, trusted_proxies)
    streamable_app = http_mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=security,
    )

    sse_mcp = build_mcp_server(engine, concierge, mcp_limiter, concierge_limiter, trusted_proxies)
    sse_app = sse_mcp.sse_app(
        sse_path="/sse",
        message_path="/messages/",
        transport_security=security,
    )

    composite = CompositeMcpApp(streamable_app, sse_app)
    return http_mcp, streamable_app, sse_mcp, sse_app, composite
