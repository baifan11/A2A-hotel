"""Human-facing web pages: Landing (/), Payment Confirmation (/pay/{order_id}), Dashboard (/dashboard)."""

from __future__ import annotations

import asyncio
import hmac
import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import segno
from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.responses import StreamingResponse

from app.clock import Clock
from app.config import Settings
from app.domain.catalog import HOTEL_NAME, HOTEL_PHONE, HOTEL_PROFILE
from app.domain.contracts import (
    ErrorCode,
    FunnelStage,
    HotelEngine,
    HotelError,
    OrderStatus,
    RequestContext,
)
from app.domain.telemetry import ObservabilityStore
from app.protocols.context import build_rest_context, resolve_public_base_url
from app.protocols.discovery import (
    build_llms_txt,
    build_share_copy,
    build_workbuddy_mcp_config,
)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _make_qr_svg(url: str) -> str:
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=5, border=2, xmldecl=False)
    return buf.getvalue().decode("utf-8")


def _extract_admin_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_tok = request.headers.get("x-admin-token")
    if header_tok:
        return header_tok.strip()
    cookie_tok = request.cookies.get("yunqi_admin_token")
    if cookie_tok:
        return cookie_tok.strip()
    query_tok = request.query_params.get("token")
    if query_tok:
        return query_tok.strip()
    return None


def _is_admin_authorized(request: Request, settings: Settings) -> bool:
    provided = _extract_admin_token(request)
    if not provided:
        return False
    return hmac.compare_digest(provided, settings.admin_token)


class AnnotateBody(BaseModel):
    human_interventions: int
    notes: str = ""


class MaintenanceBody(BaseModel):
    room_id: str
    date: str
    maintenance: bool


def create_web_router(
    engine: HotelEngine,
    telemetry: ObservabilityStore,
    settings: Settings,
    clock: Clock,
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/")
    def landing_page(request: Request) -> Response:
        ctx = build_rest_context(request, clock, protocol="REST")
        base_url = resolve_public_base_url(request, settings)
        accept = request.headers.get("accept", "").lower()

        if "text/markdown" in accept and "text/html" not in accept:
            telemetry.record_call(
                ctx=ctx,
                capability="discovery_landing_markdown",
                request_payload={"path": "/", "accept": "text/markdown"},
                response_summary="按 Accept: text/markdown 返回 llms.txt",
                status="ok",
                error_code=None,
                latency_ms=1,
                funnel_stage=FunnelStage.DISCOVERY,
            )
            return PlainTextResponse(
                build_llms_txt(base_url, clock.now()),
                media_type="text/markdown; charset=utf-8",
            )

        telemetry.record_call(
            ctx=ctx,
            capability="discovery_landing",
            request_payload={"path": "/", "src": ctx.channel_src},
            response_summary="访问酒店落地页",
            status="ok",
            error_code=None,
            latency_ms=1,
            funnel_stage=FunnelStage.DISCOVERY,
        )

        qr_url = f"{base_url}/?src=qr"
        schema_org = {
            "@context": "https://schema.org",
            "@type": "Hotel",
            "name": HOTEL_NAME,
            "description": HOTEL_PROFILE["tagline"],
            "telephone": HOTEL_PHONE,
            "url": base_url,
            "address": {
                "@type": "PostalAddress",
                "streetAddress": "西湖区文三路 268 号",
                "addressLocality": "杭州市",
                "addressRegion": "浙江省",
                "addressCountry": "CN",
            },
            "geo": {
                "@type": "GeoCoordinates",
                "latitude": HOTEL_PROFILE["gps"]["wgs84"]["lat"],
                "longitude": HOTEL_PROFILE["gps"]["wgs84"]["lng"],
            },
        }

        return TEMPLATES.TemplateResponse(
            request=request,
            name="landing.html",
            context={
                "hotel": HOTEL_PROFILE,
                "base_url": base_url,
                "share_copy": build_share_copy(base_url),
                "mcp_config_json": json.dumps(
                    build_workbuddy_mcp_config(base_url, src=ctx.channel_src or "qr"),
                    ensure_ascii=False,
                    indent=2,
                ),
                "qr_svg": _make_qr_svg(qr_url),
                "schema_org_json": json.dumps(schema_org, ensure_ascii=False).replace("</", "<\\/"),
                "server_date": clock.today().isoformat(),
            },
        )

    @router.get("/qr.svg")
    def download_qr_svg(request: Request) -> Response:
        base_url = resolve_public_base_url(request, settings)
        svg = _make_qr_svg(f"{base_url}/?src=qr")
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Content-Disposition": 'attachment; filename="yunqi-hotel-qr.svg"'},
        )

    @router.get("/pay/{order_id}", response_class=HTMLResponse)
    async def payment_page(
        request: Request,
        order_id: str,
        t: str = Query(default=""),
    ) -> HTMLResponse:
        error_message: str | None = None
        card = None
        if not t:
            error_message = "缺少支付验证令牌，请使用 AI 助手发给您的完整支付链接。"
        else:
            try:
                card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
            except HotelError as exc:
                error_message = f"{exc.message}。{exc.hint}"

        return TEMPLATES.TemplateResponse(
            request=request,
            name="pay.html",
            context={
                "hotel_name": HOTEL_NAME,
                "hotel_phone": HOTEL_PHONE,
                "order_id": order_id,
                "pay_token": t,
                "card": card,
                "error_message": error_message,
                "just_paid": False,
                "is_pending": bool(card and card.order_status == OrderStatus.PENDING_PAYMENT),
                "is_confirmed": bool(card and card.order_status == OrderStatus.CONFIRMED),
                "is_expired": bool(card and card.order_status == OrderStatus.EXPIRED),
                "is_cancelled": bool(card and card.order_status == OrderStatus.CANCELLED),
            },
        )

    @router.post("/pay/{order_id}/confirm", response_class=HTMLResponse)
    async def confirm_payment_page(
        request: Request,
        order_id: str,
        t: str = Form(default=""),
    ) -> HTMLResponse:
        ctx = RequestContext(
            protocol="PAY",
            agent_name="Human-Guest",
            session_id=f"pay-{order_id}",
            ip=request.client.host if request.client else "127.0.0.1",
            request_id=order_id,
        )
        error_message: str | None = None
        just_paid = False
        card = None
        try:
            await asyncio.to_thread(engine.confirm_payment, order_id, t, ctx)
            card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
            just_paid = True
        except HotelError as exc:
            error_message = f"{exc.message}。{exc.hint}"
            try:
                card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
            except HotelError:
                card = None

        return TEMPLATES.TemplateResponse(
            request=request,
            name="pay.html",
            context={
                "hotel_name": HOTEL_NAME,
                "hotel_phone": HOTEL_PHONE,
                "order_id": order_id,
                "pay_token": t,
                "card": card,
                "error_message": error_message,
                "just_paid": just_paid,
                "is_pending": bool(card and card.order_status == OrderStatus.PENDING_PAYMENT),
                "is_confirmed": bool(card and card.order_status == OrderStatus.CONFIRMED),
                "is_expired": bool(card and card.order_status == OrderStatus.EXPIRED),
                "is_cancelled": bool(card and card.order_status == OrderStatus.CANCELLED),
            },
        )

    # ---------------- Dashboard (ADMIN_TOKEN protected) ----------------

    @router.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page(request: Request) -> Response:
        if not _is_admin_authorized(request, settings):
            return TEMPLATES.TemplateResponse(
                request=request,
                name="dashboard.html",
                context={
                    "authorized": False,
                    "hotel_name": HOTEL_NAME,
                    "auth_error": "请先输入管理员口令后查看验证仪表盘。"
                    if request.query_params.get("token")
                    else "",
                },
                status_code=401 if request.query_params.get("token") else 200,
            )

        base_url = resolve_public_base_url(request, settings)
        resp = TEMPLATES.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "authorized": True,
                "hotel_name": HOTEL_NAME,
                "base_url": base_url,
                "share_copy": build_share_copy(base_url),
                "mcp_config_json": json.dumps(
                    build_workbuddy_mcp_config(base_url, src="dashboard"),
                    ensure_ascii=False,
                    indent=2,
                ),
                "qr_svg": _make_qr_svg(f"{base_url}/?src=qr"),
                "today": clock.today().isoformat(),
                "concierge_enabled": bool(settings.deepseek_api_key),
            },
        )
        if request.query_params.get("token"):
            resp.set_cookie(
                "yunqi_admin_token",
                settings.admin_token,
                httponly=True,
                samesite="lax",
                max_age=86400 * 7,
            )
        return resp

    @router.post("/dashboard/login")
    def dashboard_login(token: str = Form(...)) -> Response:
        if hmac.compare_digest(token.strip(), settings.admin_token):
            resp = RedirectResponse(url="/dashboard", status_code=303)
            resp.set_cookie(
                "yunqi_admin_token",
                settings.admin_token,
                httponly=True,
                samesite="lax",
                max_age=86400 * 7,
            )
            return resp
        return RedirectResponse(url="/dashboard?token=invalid", status_code=303)

    def _require_admin(request: Request) -> None:
        if not _is_admin_authorized(request, settings):
            raise HotelError(
                ErrorCode.VERIFICATION_FAILED,
                "管理员身份校验失败",
                "请在请求头携带正确的 X-Admin-Token 或先在 /dashboard 登录。",
                http_status=401,
            )

    @router.get("/dashboard/api/state")
    async def dashboard_state(
        request: Request,
        target_date: str | None = Query(default=None, alias="date"),
        agent: str | None = Query(default=None),
        protocol: str | None = Query(default=None),
        src: str | None = Query(default=None),
    ) -> JSONResponse:
        _require_admin(request)
        query_date = target_date or clock.today().isoformat()
        rooms = await asyncio.to_thread(engine.get_room_matrix, query_date)
        orders = await asyncio.to_thread(engine.list_orders, 100)
        funnel = await asyncio.to_thread(
            telemetry.get_funnel,
            agent_name=agent or None,
            protocol=protocol or None,
            channel_src=src or None,
        )
        sessions = await asyncio.to_thread(
            telemetry.list_sessions,
            agent_name=agent or None,
            protocol=protocol or None,
            channel_src=src or None,
        )
        all_sessions = await asyncio.to_thread(telemetry.list_sessions)
        filter_options = {
            "agents": sorted({str(s["agent_name"]) for s in all_sessions if s.get("agent_name")}),
            "protocols": sorted({str(s["protocol"]) for s in all_sessions if s.get("protocol")}),
            "channels": sorted(
                {str(s["channel_src"]) for s in all_sessions if s.get("channel_src")}
            ),
        }
        return JSONResponse(
            {
                "server_now": clock.now().isoformat(timespec="seconds"),
                "date": query_date,
                "funnel": funnel,
                "sessions": sessions,
                "filter_options": filter_options,
                "rooms": [r.model_dump(mode="json") for r in rooms],
                "orders": [o.model_dump(mode="json") for o in orders],
            }
        )

    @router.get("/dashboard/api/sessions/{session_id}")
    async def dashboard_session_detail(request: Request, session_id: str) -> JSONResponse:
        _require_admin(request)
        detail = await asyncio.to_thread(telemetry.get_session_detail, session_id)
        if detail is None:
            return JSONResponse(status_code=404, content={"error": "未找到该会话"})
        return JSONResponse(detail)

    @router.post("/dashboard/api/sessions/{session_id}/annotate")
    async def dashboard_annotate(
        request: Request, session_id: str, body: AnnotateBody
    ) -> JSONResponse:
        _require_admin(request)
        ok = await asyncio.to_thread(
            telemetry.annotate_session, session_id, body.human_interventions, body.notes
        )
        if not ok:
            return JSONResponse(status_code=404, content={"error": "未找到该会话"})
        return JSONResponse({"ok": True})

    @router.post("/dashboard/api/rooms/maintenance")
    async def dashboard_toggle_maintenance(
        request: Request, body: MaintenanceBody
    ) -> JSONResponse:
        _require_admin(request)
        await asyncio.to_thread(
            engine.set_room_maintenance, body.room_id, body.date, body.maintenance
        )
        telemetry.broker.publish("room_updated", {"room_id": body.room_id, "date": body.date})
        return JSONResponse({"ok": True})

    @router.post("/dashboard/api/reset")
    async def dashboard_reset(request: Request) -> JSONResponse:
        _require_admin(request)
        result = await asyncio.to_thread(engine.reset_demo)
        telemetry.broker.publish("demo_reset", result)
        return JSONResponse({"ok": True, **result})

    @router.get("/dashboard/api/export.csv")
    async def dashboard_export_csv(request: Request) -> Response:
        _require_admin(request)
        content = await asyncio.to_thread(telemetry.export_report_csv)
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="yunqi-validation-report.csv"'},
        )

    @router.get("/dashboard/api/export.md")
    async def dashboard_export_md(request: Request) -> Response:
        _require_admin(request)
        content = await asyncio.to_thread(telemetry.export_report_markdown)
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="yunqi-validation-report.md"'},
        )

    @router.get("/dashboard/api/events")
    async def dashboard_sse(request: Request) -> StreamingResponse:
        _require_admin(request)

        async def event_stream() -> AsyncIterator[str]:
            yield "event: connected\ndata: {}\n\n"
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
            telemetry.broker._subscribers.add(queue)
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=20.0)
                        data = json.dumps(evt, ensure_ascii=False)
                        yield f"event: update\ndata: {data}\n\n"
                    except TimeoutError:
                        # 20s heartbeat prevents Cloudflare Tunnel idle disconnects
                        yield ": ping\n\n"
            finally:
                telemetry.broker._subscribers.discard(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router
