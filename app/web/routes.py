"""Human-facing web pages: Landing (/), Payment Confirmation (/pay/{order_id}), Dashboard (/dashboard)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import re
import secrets
import unicodedata
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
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
from app.domain.catalog import HOTEL_NAME, HOTEL_PHONE, HOTEL_PROFILE, ROOMS_BY_ID
from app.domain.contracts import (
    ErrorCode,
    FunnelStage,
    HotelEngine,
    HotelError,
    OrderStatus,
    RequestContext,
    RoomStatus,
    mask_phone,
)
from app.domain.db import Database
from app.domain.telemetry import ObservabilityStore
from app.protocols.context import (
    build_rest_context,
    extract_client_ip,
    resolve_public_base_url,
)
from app.protocols.discovery import (
    build_llms_txt,
    build_share_copy,
    build_workbuddy_mcp_config,
)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
PAY_SESSION_COOKIE = "yunqi_pay_session"
ADMIN_SESSION_COOKIE = "yunqi_admin_token"

ROOM_STATUS_LABELS = {
    RoomStatus.AVAILABLE: "可售",
    RoomStatus.HELD: "锁定待支付",
    RoomStatus.BOOKED: "已售",
    RoomStatus.MAINTENANCE: "维修停售",
}

ROOM_STATUS_CLASSES = {
    RoomStatus.AVAILABLE: "available",
    RoomStatus.HELD: "held",
    RoomStatus.BOOKED: "booked",
    RoomStatus.MAINTENANCE: "maintenance",
}

ORDER_STATUS_LABELS = {
    OrderStatus.PENDING_PAYMENT: "待支付",
    OrderStatus.CONFIRMED: "已确认",
    OrderStatus.CANCELLED: "已取消",
    OrderStatus.EXPIRED: "已过期",
}

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

PHONE_IN_TEXT_RE = re.compile(
    r"(?<!\d)\(?(?:\+?86[\s.\-()/]*)?(1[3-9](?:[\s.\-()/]*\d){9})\)?(?!\d)"
)
NAME_SEPARATOR_CLASS = r"[\s·•.\-_/]*"


def _make_qr_svg(url: str) -> str:
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=5, border=2, xmldecl=False)
    return buf.getvalue().decode("utf-8")


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto.lower() == "https"


def _hash_secret(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _format_hold_remaining(held_until: str | None, now: datetime) -> str | None:
    if not held_until:
        return None
    try:
        deadline = datetime.fromisoformat(held_until)
    except ValueError:
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=now.tzinfo)
    remaining_seconds = max(0, int((deadline - now).total_seconds()))
    minutes, seconds = divmod(remaining_seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _mask_guest_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return "*"
    if len(cleaned) == 2:
        return f"{cleaned[0]}*"
    return f"{cleaned[0]}{'*' * (len(cleaned) - 2)}{cleaned[-1]}"


def _redact_special_request(text: str, guest_name: str, guest_phone: str) -> str:
    redacted = unicodedata.normalize("NFKC", text)
    normalized_name = unicodedata.normalize("NFKC", guest_name)
    name_chars = [re.escape(char) for char in normalized_name if char.isalnum()]
    if name_chars:
        redacted = re.sub(
            NAME_SEPARATOR_CLASS.join(name_chars),
            _mask_guest_name(normalized_name),
            redacted,
            flags=re.IGNORECASE,
        )
    if guest_phone:
        normalized_phone = unicodedata.normalize("NFKC", guest_phone)
        redacted = redacted.replace(normalized_phone, mask_phone(normalized_phone))

    def mask_match(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(1))
        return mask_phone(digits)

    return PHONE_IN_TEXT_RE.sub(mask_match, redacted)


def _extract_admin_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_tok = request.headers.get("x-admin-token")
    if header_tok:
        return header_tok.strip()
    cookie_tok = request.cookies.get(ADMIN_SESSION_COOKIE)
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
    db: Database,
    telemetry: ObservabilityStore,
    settings: Settings,
    clock: Clock,
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def _issue_payment_challenge(order_id: str, total_amount: int, cookie_secret: str) -> str:
        challenge_id = secrets.token_urlsafe(18)
        expires_at = (clock.now() + timedelta(minutes=15)).isoformat(timespec="seconds")
        with db.write_tx() as conn:
            conn.execute(
                "DELETE FROM payment_challenges WHERE expires_at <= ?",
                (clock.now().isoformat(timespec="seconds"),),
            )
            conn.execute(
                "INSERT INTO payment_challenges (challenge_id, order_id, total_amount, cookie_hash, expires_at, used) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (challenge_id, order_id, total_amount, _hash_secret(cookie_secret), expires_at),
            )
        return challenge_id

    def _consume_payment_challenge(
        challenge_id: str, order_id: str, expected_amount: int, cookie_secret: str
    ) -> bool:
        if not challenge_id or not cookie_secret:
            return False
        now_str = clock.now().isoformat(timespec="seconds")
        cookie_hash = _hash_secret(cookie_secret)
        with db.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM payment_challenges WHERE challenge_id = ?", (challenge_id,)
            ).fetchone()
            if row is None or int(row["used"]) != 0 or str(row["expires_at"]) <= now_str:
                return False
            if str(row["order_id"]) != order_id or int(row["total_amount"]) != expected_amount:
                return False
            if not hmac.compare_digest(str(row["cookie_hash"]), cookie_hash):
                return False
            cur = conn.execute(
                "UPDATE payment_challenges SET used = 1 WHERE challenge_id = ? AND used = 0",
                (challenge_id,),
            )
            return cur.rowcount == 1

    @router.get("/")
    def landing_page(request: Request) -> Response:
        ctx = build_rest_context(request, clock, protocol="REST", trusted_proxies=settings.trusted_proxies)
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

    @router.get("/rooms", response_class=HTMLResponse)
    async def rooms_page(
        request: Request,
        target_date: str | None = Query(default=None, alias="date"),
    ) -> Response:
        today = clock.today()
        error_message = ""
        status_code = 200
        selected_day = today

        if target_date:
            try:
                selected_day = datetime.fromisoformat(target_date).date()
            except ValueError:
                error_message = "日期格式不正确，请使用 YYYY-MM-DD。"
                status_code = 400

        room_matrix = await asyncio.to_thread(
            engine.get_room_matrix, selected_day.isoformat()
        )
        reservation_ids = list(
            dict.fromkeys(
                room.reservation_id
                for room in room_matrix
                if room.reservation_id
                and room.status in (RoomStatus.HELD, RoomStatus.BOOKED)
            )
        )
        reservations_by_id = {}
        if reservation_ids:
            placeholders = ",".join("?" for _ in reservation_ids)
            with db.read_conn() as conn:
                rows = conn.execute(
                    "SELECT order_id, guest_name, guest_phone, special_requests_json, order_status "
                    f"FROM reservations WHERE order_id IN ({placeholders})",
                    reservation_ids,
                ).fetchall()
            reservations_by_id = {str(row["order_id"]): row for row in rows}

        server_now = clock.now()
        status_counts = {status: 0 for status in RoomStatus}
        rooms_by_floor: dict[int, list[dict[str, Any]]] = {}

        for room in room_matrix:
            status_counts[room.status] += 1
            reservation = reservations_by_id.get(room.reservation_id or "")
            guest_name = str(reservation["guest_name"]) if reservation is not None else ""
            guest_phone = str(reservation["guest_phone"]) if reservation is not None else ""
            special_requests = []
            if reservation is not None:
                special_requests = [
                    _redact_special_request(str(request_text), guest_name, guest_phone)
                    for request_text in json.loads(reservation["special_requests_json"])
                ]
            hold_text = (
                _format_hold_remaining(room.held_until, server_now)
                if room.status == RoomStatus.HELD
                else None
            )
            rooms_by_floor.setdefault(room.floor, []).append(
                {
                    "room_id": room.room_id,
                    "room_type_name": room.room_type_name,
                    "is_street_facing": room.is_street_facing,
                    "is_non_smoking": room.is_non_smoking,
                    "daily_price": room.daily_price,
                    "status": room.status.value,
                    "status_class": ROOM_STATUS_CLASSES[room.status],
                    "status_label": ROOM_STATUS_LABELS[room.status],
                    "held_until": room.held_until if room.status == RoomStatus.HELD else None,
                    "hold_text": hold_text,
                    "breakfast_included": ROOMS_BY_ID[room.room_id].breakfast_included,
                    "has_order_details": reservation is not None,
                    "guest_name": _mask_guest_name(guest_name),
                    "guest_phone": mask_phone(guest_phone) if guest_phone else "",
                    "special_requests": special_requests,
                    "order_status": (
                        str(reservation["order_status"]) if reservation is not None else ""
                    ),
                    "order_status_label": (
                        ORDER_STATUS_LABELS[OrderStatus(reservation["order_status"])]
                        if reservation is not None
                        else ""
                    ),
                }
            )

        floor_sections = [
            {"floor": floor, "rooms": rooms_by_floor[floor]}
            for floor in sorted(rooms_by_floor)
        ]
        status_summary = [
            {
                "status": status.value,
                "status_class": ROOM_STATUS_CLASSES[status],
                "label": ROOM_STATUS_LABELS[status],
                "count": status_counts[status],
            }
            for status in RoomStatus
        ]

        response = TEMPLATES.TemplateResponse(
            request=request,
            name="rooms.html",
            context={
                "hotel_name": HOTEL_NAME,
                "hotel_phone": HOTEL_PHONE,
                "server_date": today.isoformat(),
                "selected_date": selected_day.isoformat(),
                "date_label": (
                    f"{selected_day.year}年{selected_day.month}月{selected_day.day}日"
                    f" · {WEEKDAY_LABELS[selected_day.weekday()]}"
                ),
                "status_summary": status_summary,
                "floor_sections": floor_sections,
                "room_count": len(room_matrix),
                "error_message": error_message,
            },
            status_code=status_code,
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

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
    ) -> Response:
        error_message: str | None = None
        card = None
        challenge_id = ""
        pay_cookie = request.cookies.get(PAY_SESSION_COOKIE) or secrets.token_urlsafe(24)

        if not t:
            error_message = "缺少支付验证令牌，请使用 AI 助手发给您的完整支付链接。"
        else:
            try:
                card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
                if card.order_status == OrderStatus.PENDING_PAYMENT:
                    challenge_id = await asyncio.to_thread(
                        _issue_payment_challenge, order_id, card.total_amount, pay_cookie
                    )
            except HotelError as exc:
                error_message = f"{exc.message}。{exc.hint}"

        resp = TEMPLATES.TemplateResponse(
            request=request,
            name="pay.html",
            context={
                "hotel_name": HOTEL_NAME,
                "hotel_phone": HOTEL_PHONE,
                "order_id": order_id,
                "pay_token": t,
                "challenge_id": challenge_id,
                "card": card,
                "error_message": error_message,
                "just_paid": False,
                "is_pending": bool(card and card.order_status == OrderStatus.PENDING_PAYMENT),
                "is_confirmed": bool(card and card.order_status == OrderStatus.CONFIRMED),
                "is_expired": bool(card and card.order_status == OrderStatus.EXPIRED),
                "is_cancelled": bool(card and card.order_status == OrderStatus.CANCELLED),
            },
        )
        if challenge_id:
            resp.set_cookie(
                PAY_SESSION_COOKIE,
                pay_cookie,
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
                max_age=1800,
            )
        return resp

    @router.post("/pay/{order_id}/confirm", response_class=HTMLResponse)
    async def confirm_payment_page(
        request: Request,
        order_id: str,
        t: str = Form(default=""),
        challenge_id: str = Form(default=""),
        confirm_amount: str = Form(default=""),
        human_confirmed: str = Form(default=""),
    ) -> Response:
        ctx = RequestContext(
            protocol="PAY",
            agent_name="Human-Guest",
            session_id=f"pay-{order_id}",
            ip=extract_client_ip(request, settings.trusted_proxies),
            request_id=order_id,
        )
        error_message: str | None = None
        just_paid = False
        card = None
        status_code = 200
        pay_cookie = request.cookies.get(PAY_SESSION_COOKIE, "")

        # Enforce interactive human confirmation bound to browser session cookie, order_id, and exact amount
        parsed_amount: int | None = None
        try:
            parsed_amount = int(confirm_amount.strip())
        except ValueError:
            parsed_amount = None

        challenge_ok = (
            human_confirmed == "yes"
            and parsed_amount is not None
            and await asyncio.to_thread(
                _consume_payment_challenge, challenge_id, order_id, parsed_amount, pay_cookie
            )
        )

        if not challenge_ok:
            status_code = 403
            error_message = (
                "未能核验本人页面确认凭证（请由入住人本人在浏览器打开支付链接、勾选核对确认框并点击按钮）。"
            )
            if t:
                try:
                    card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
                except HotelError:
                    card = None
        else:
            try:
                assert parsed_amount is not None
                await asyncio.to_thread(
                    engine.confirm_payment, order_id, t, ctx, expected_amount=parsed_amount
                )
                card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
                just_paid = True
            except HotelError as exc:
                status_code = exc.http_status
                error_message = f"{exc.message}。{exc.hint}"
                try:
                    card = await asyncio.to_thread(engine.get_reservation_for_payment, order_id, t)
                except HotelError:
                    card = None

        next_challenge = ""
        if card and card.order_status == OrderStatus.PENDING_PAYMENT:
            new_cookie = pay_cookie or secrets.token_urlsafe(24)
            next_challenge = await asyncio.to_thread(
                _issue_payment_challenge, order_id, card.total_amount, new_cookie
            )
            pay_cookie = new_cookie

        resp = TEMPLATES.TemplateResponse(
            request=request,
            name="pay.html",
            context={
                "hotel_name": HOTEL_NAME,
                "hotel_phone": HOTEL_PHONE,
                "order_id": order_id,
                "pay_token": t,
                "challenge_id": next_challenge,
                "card": card,
                "error_message": error_message,
                "just_paid": just_paid,
                "is_pending": bool(card and card.order_status == OrderStatus.PENDING_PAYMENT),
                "is_confirmed": bool(card and card.order_status == OrderStatus.CONFIRMED),
                "is_expired": bool(card and card.order_status == OrderStatus.EXPIRED),
                "is_cancelled": bool(card and card.order_status == OrderStatus.CANCELLED),
            },
            status_code=status_code,
        )
        if next_challenge:
            resp.set_cookie(
                PAY_SESSION_COOKIE,
                pay_cookie,
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
                max_age=1800,
            )
        return resp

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
                    "auth_error": "管理员口令错误，请重试。"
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
                ADMIN_SESSION_COOKIE,
                settings.admin_token,
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
                max_age=86400 * 7,
            )
        return resp

    @router.post("/dashboard/login")
    def dashboard_login(request: Request, token: str = Form(...)) -> Response:
        if hmac.compare_digest(token.strip(), settings.admin_token):
            resp = RedirectResponse(url="/dashboard", status_code=303)
            resp.set_cookie(
                ADMIN_SESSION_COOKIE,
                settings.admin_token,
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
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
            limit=200,
        )
        all_sessions = await asyncio.to_thread(telemetry.list_sessions, limit=None)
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
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
            telemetry.broker.register(loop, queue)
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=20.0)
                        data = json.dumps(evt, ensure_ascii=False)
                        yield f"event: update\ndata: {data}\n\n"
                    except TimeoutError:
                        yield ": ping\n\n"
            finally:
                telemetry.broker.unregister(loop, queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router
