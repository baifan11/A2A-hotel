"""REST API v1 router (/api/v1/*) — thin adapter over HotelEngine and ConciergeService."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.clock import Clock
from app.domain.contracts import (
    CancelResult,
    ConciergeResponse,
    ConciergeService,
    CreateReservationRequest,
    HotelEngine,
    HotelInfoCategory,
    HotelInfoResponse,
    QuoteRequest,
    QuoteResponse,
    ReservationCard,
)
from app.protocols.context import SlidingWindowRateLimiter, build_rest_context


class CancelBody(BaseModel):
    guest_phone: str = Field(..., description="下单时预留的 11 位中国大陆手机号")


class ConciergeBody(BaseModel):
    message: str = Field(..., min_length=1, description="自然语言咨询或协商消息")
    session_id: str | None = Field(default=None, description="多轮对话会话 ID，不传自动创建")


def create_rest_router(
    engine: HotelEngine,
    concierge: ConciergeService,
    clock: Clock,
    rest_limiter: SlidingWindowRateLimiter,
    concierge_limiter: SlidingWindowRateLimiter,
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1"),
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["Hotel Agent API"])

    @router.get("/hotel", response_model=HotelInfoResponse, summary="查询酒店档案、交通、设施与政策")
    async def get_hotel_info(
        request: Request,
        category: HotelInfoCategory = Query(
            default="all",
            description="分类：all / location_transit / parking / gym / laundry / bar / policy / faq / room_types",
        ),
    ) -> HotelInfoResponse:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        return await asyncio.to_thread(engine.get_hotel_info, category, ctx)

    @router.get("/quotes", response_model=QuoteResponse, summary="查房与实时报价（只读 GET）")
    async def get_quote(
        request: Request,
        check_in: str = Query(..., description="入住日期 YYYY-MM-DD"),
        check_out: str = Query(..., description="退房日期 YYYY-MM-DD"),
        room_type: str | None = Query(default=None, description="房型，如 KING/TWIN/SUITE/大床/双床/套房"),
        rooms_needed: int = Query(default=1, ge=1, le=5),
        adults: int = Query(default=2, ge=1),
        children: int = Query(default=0, ge=0),
        min_floor: int | None = Query(default=None),
        max_floor: int | None = Query(default=None),
        is_street_facing: bool | None = Query(default=None),
        is_non_smoking: bool | None = Query(default=None),
    ) -> QuoteResponse:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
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
        return await asyncio.to_thread(engine.check_availability_and_quote, req, ctx)

    @router.post("/quotes", response_model=QuoteResponse, summary="查房与实时报价（POST）")
    async def post_quote(request: Request, body: QuoteRequest) -> QuoteResponse:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        return await asyncio.to_thread(engine.check_availability_and_quote, body, ctx)

    @router.post(
        "/reservations",
        response_model=ReservationCard,
        status_code=201,
        summary="锁房下单并返回模拟支付链接",
    )
    async def create_reservation(
        request: Request,
        body: CreateReservationRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        effective_body = body
        if idempotency_key and not body.idempotency_key:
            effective_body = body.model_copy(update={"idempotency_key": idempotency_key})
        card = await asyncio.to_thread(engine.create_reservation, effective_body, ctx)
        return JSONResponse(status_code=201, content=card.model_dump(mode="json"))

    @router.get(
        "/reservations/{order_id}",
        response_model=ReservationCard,
        summary="查询订单详情与状态",
    )
    async def query_reservation(
        request: Request,
        order_id: str,
        phone: str = Query(..., description="下单时预留的 11 位中国大陆手机号"),
    ) -> ReservationCard:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        return await asyncio.to_thread(engine.query_reservation, order_id, phone, ctx)

    @router.post(
        "/reservations/{order_id}/cancel",
        response_model=CancelResult,
        summary="取消订单并释放库存",
    )
    async def cancel_reservation(
        request: Request,
        order_id: str,
        body: CancelBody,
    ) -> CancelResult:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        return await asyncio.to_thread(engine.cancel_reservation, order_id, body.guest_phone, ctx)

    @router.post(
        "/concierge/messages",
        response_model=ConciergeResponse,
        summary="与酒店 DeepSeek 礼宾 Agent 对话协商",
    )
    async def ask_concierge(request: Request, body: ConciergeBody) -> ConciergeResponse:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=trusted_proxies)
        rest_limiter.check(ctx.ip)
        concierge_limiter.check(ctx.ip)
        return await concierge.ask(body.message, body.session_id, ctx)

    @router.get("/health", include_in_schema=False)
    def health() -> dict[str, Any]:
        return {"ok": True, "server_date": clock.today().isoformat(), "timezone": "Asia/Shanghai"}

    return router
