"""End-to-end integration tests: Discovery, REST, MCP, A2A, three-protocol consistency & Dashboard."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.clock import SHANGHAI_TZ, FixedClock
from app.concierge.agent import DeepSeekConciergeService
from app.config import Settings, validate_public_settings
from app.domain.db import Database, next_weekday
from app.domain.engine import DefaultHotelEngine
from app.domain.telemetry import ObservabilityStore
from app.main import create_app


class MockConciergeClient:
    """Offline OpenAI-compatible mock that invokes check_availability_and_quote via tool call."""

    def __init__(self, check_in: str, check_out: str) -> None:
        self.check_in = check_in
        self.check_out = check_out
        self.calls = 0
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls == 1:
            tc = SimpleNamespace(
                id="call-quote-1",
                function=SimpleNamespace(
                    name="check_availability_and_quote",
                    arguments=json.dumps(
                        {
                            "check_in": self.check_in,
                            "check_out": self.check_out,
                            "room_type": "KING",
                            "rooms_needed": 1,
                        }
                    ),
                ),
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="已为您查到官方报价，请查看明细。", tool_calls=[])
                )
            ]
        )


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        public_base_url="https://demo-hotel.trycloudflare.com",
        db_path=str(tmp_path / "integration.db"),
        admin_token="secret-admin-token",
        deepseek_api_key=None,
        deepseek_base_url="https://api.deepseek.com",
        deepseek_model="deepseek-chat",
        host="127.0.0.1",
        port=8000,
        timezone="Asia/Shanghai",
        rate_limit_rest_per_min=200,
        rate_limit_mcp_per_min=200,
        rate_limit_concierge_per_hour=50,
        require_public_url=False,
    )


def _build_test_app(
    tmp_path: Path, mock_client: object | None = None
) -> tuple[Any, FixedClock]:
    clock = FixedClock(datetime(2026, 11, 26, 12, 0, tzinfo=SHANGHAI_TZ))
    cfg = _make_settings(tmp_path)
    db = Database(cfg.db_path)
    db.reset_demo_data(clock.today())
    telemetry = ObservabilityStore(db, clock)
    engine = DefaultHotelEngine(db, telemetry, clock=clock, public_base_url=cfg.public_base_url)
    concierge = DeepSeekConciergeService(
        engine=engine,
        db=db,
        telemetry=telemetry,
        clock=clock,
        client=mock_client,
    )
    app = create_app(settings=cfg, clock=clock, db=db, engine=engine, concierge=concierge)
    return app, clock


def _parse_mcp_sse_or_json(resp: httpx.Response) -> dict[str, Any]:
    ct = resp.headers.get("content-type", "")
    if "application/json" in ct:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    raise AssertionError(f"Unexpected MCP response: {resp.status_code} {resp.text}")


@pytest.mark.asyncio
async def test_discovery_openapi_and_skill_bundle(tmp_path: Path) -> None:
    app, _ = _build_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # HTML landing page
            r = await client.get("/?src=qr")
            assert r.status_code == 200
            assert "云栖精品设计酒店" in r.text
            assert 'rel="alternate" type="text/markdown" href="/llms.txt"' in r.text
            assert '"@type": "Hotel"' in r.text
            assert "一次性使用" in r.text and "推荐 REST" in r.text
            assert "长期持续使用" in r.text and "推荐 MCP" in r.text
            assert "已支持 A2A 协议" in r.text and "直接使用 A2A" in r.text

            # Markdown content negotiation on /
            r_md = await client.get("/", headers={"Accept": "text/markdown"})
            assert r_md.status_code == 200
            assert "text/markdown" in r_md.headers["content-type"]
            assert "2026-11-26" in r_md.text

            # /llms.txt executable manual
            r_llms = await client.get("/llms.txt")
            assert r_llms.status_code == 200
            assert "Asia/Shanghai" in r_llms.text
            assert "/api/v1/quotes" in r_llms.text
            assert "https://demo-hotel.trycloudflare.com/mcp" in r_llms.text

            # /llms-full.txt & /connect/workbuddy
            r_full = await client.get("/llms-full.txt")
            assert r_full.status_code == 200
            assert "## 42 间客房完整明细" not in r_full.text
            assert "| 606 |" not in r_full.text
            assert "实时房态与价格" in r_full.text
            assert "/api/v1/quotes" in r_full.text
            r_wb = await client.get("/connect/workbuddy")
            assert r_wb.status_code == 200
            wb = r_wb.json()
            assert "yunqi-hotel" in wb["mcp_config"]["mcpServers"]

            # Skill MD & valid ZIP
            r_sm = await client.get("/skill/SKILL.md")
            assert r_sm.status_code == 200 and "name: yunqi-hotel-booking" in r_sm.text
            r_zip = await client.get("/skill.zip")
            assert r_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
                names = set(zf.namelist())
                assert "yunqi-hotel-booking/SKILL.md" in names
                assert "yunqi-hotel-booking/mcp.json" in names

            # OpenAPI 3.1 schema
            r_oa = await client.get("/openapi.json")
            assert r_oa.status_code == 200
            oa = r_oa.json()
            assert str(oa.get("openapi", "")).startswith("3.1")
            for p in (
                "/api/v1/hotel",
                "/api/v1/quotes",
                "/api/v1/reservations",
                "/api/v1/concierge/messages",
            ):
                assert p in oa["paths"]
            category_schema = oa["paths"]["/api/v1/hotel"]["get"]["parameters"][0]["schema"]
            assert category_schema["enum"] == [
                "all",
                "location_transit",
                "parking",
                "gym",
                "laundry",
                "bar",
                "policy",
                "faq",
                "room_types",
            ]


@pytest.mark.asyncio
async def test_public_room_board_masks_guest_data_and_shows_booking_details(
    tmp_path: Path,
) -> None:
    app, clock = _build_test_app(tmp_path)
    today = clock.today().isoformat()
    tomorrow = (clock.today() + timedelta(days=1)).isoformat()

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            landing = await client.get("/")
            assert landing.status_code == 200
            assert 'href="/rooms"' in landing.text
            assert "查看房间预订情况" in landing.text

            initial_board = await client.get("/rooms")
            assert initial_board.status_code == 200
            assert f'value="{today}"' in initial_board.text
            assert initial_board.text.count("data-room-id=") == 42
            assert "共 42 间客房（2F–6F）" in initial_board.text
            for status_text in ("可售", "锁定待支付", "已售", "维修停售"):
                assert status_text in initial_board.text

            selected_board = await client.get(f"/rooms?date={tomorrow}")
            assert selected_board.status_code == 200
            assert f'value="{tomorrow}"' in selected_board.text
            assert selected_board.text.count("data-room-id=") == 42

            headers = {
                "X-Agent-Name": "RoomBoardTest",
                "X-Session-Id": "room-board-hold",
            }
            quote_resp = await client.get(
                "/api/v1/quotes",
                params={
                    "check_in": today,
                    "check_out": tomorrow,
                    "room_type": "KING",
                    "rooms_needed": 1,
                },
                headers=headers,
            )
            assert quote_resp.status_code == 200
            option = quote_resp.json()["exact_matches"][0]
            guest_name = "看板隐私测试"
            guest_phone = "13900001111"
            special_requests = [
                "需要靠窗",
                "同行联系人 13800138000",
                "备用电话 139-0000-1111",
                "加急联系 +86 137 0000 2222",
                "本人 看板 隐私测试",
                "点号电话 139.0000.1111",
                "括号电话 (139) 0000-1111",
                "斜杠电话 139/0000/1111",
                "双空格电话 139  0000  1111",
                "全角电话 １３９００００１１１２",
                "本人 看板·隐私测试",
            ]
            order_resp = await client.post(
                "/api/v1/reservations",
                headers={**headers, "Idempotency-Key": "room-board-confirmed"},
                json={
                    "quote_id": quote_resp.json()["quote_id"],
                    "option_id": option["option_id"],
                    "guest_name": guest_name,
                    "guest_phone": guest_phone,
                    "adults": 2,
                    "children": 0,
                    "special_requests": special_requests,
                },
            )
            assert order_resp.status_code == 201
            confirmed_order = order_resp.json()
            pay_token = parse_qs(urlparse(confirmed_order["payment_url"]).query)["t"][0]
            pay_view = await client.get(
                f"/pay/{confirmed_order['order_id']}?t={pay_token}"
            )
            assert pay_view.status_code == 200
            import re as _re

            challenge = _re.search(
                r'name="challenge_id"\s+value="([^"]+)"', pay_view.text
            )
            assert challenge
            pay_ok = await client.post(
                f"/pay/{confirmed_order['order_id']}/confirm",
                data={
                    "t": pay_token,
                    "challenge_id": challenge.group(1),
                    "confirm_amount": str(confirmed_order["total_amount"]),
                    "human_confirmed": "yes",
                },
            )
            assert pay_ok.status_code == 200

            second_quote = await client.get(
                "/api/v1/quotes",
                params={
                    "check_in": today,
                    "check_out": tomorrow,
                    "room_type": "KING",
                    "rooms_needed": 1,
                },
                headers=headers,
            )
            assert second_quote.status_code == 200
            second_option = second_quote.json()["exact_matches"][0]
            second_order_resp = await client.post(
                "/api/v1/reservations",
                headers={**headers, "Idempotency-Key": "room-board-hold"},
                json={
                    "quote_id": second_quote.json()["quote_id"],
                    "option_id": second_option["option_id"],
                    "guest_name": "锁定测试住客",
                    "guest_phone": "13700002222",
                    "adults": 2,
                    "children": 0,
                },
            )
            assert second_order_resp.status_code == 201
            held_order = second_order_resp.json()

            held_board = await client.get("/rooms")
            assert held_board.status_code == 200
            assert held_board.text.count("data-room-id=") == 42
            for room_status in ("AVAILABLE", "HELD", "BOOKED", "MAINTENANCE"):
                assert f'data-status="{room_status}"' in held_board.text
            assert "data-hold-deadline=" in held_board.text
            assert "剩余 " in held_board.text
            assert "入住人 看****试" in held_board.text
            assert "139****1111" in held_board.text
            assert "需要靠窗" in held_board.text
            assert "同行联系人 138****8000" in held_board.text
            assert "备用电话 139****1111" in held_board.text
            assert "加急联系 137****2222" in held_board.text
            assert "点号电话 139****1111" in held_board.text
            assert "括号电话 139****1111" in held_board.text
            assert "斜杠电话 139****1111" in held_board.text
            assert "双空格电话 139****1111" in held_board.text
            assert "全角电话 139****1112" in held_board.text
            assert "本人 看****试" in held_board.text
            assert "订单状态：<strong>已确认</strong>" in held_board.text
            assert "含早 1 份" in held_board.text
            assert held_order["order_id"] not in held_board.text
            assert held_order["payment_url"] not in held_board.text
            assert confirmed_order["order_id"] not in held_board.text
            assert confirmed_order["payment_url"] not in held_board.text
            assert guest_name not in held_board.text
            assert guest_phone not in held_board.text
            assert "13800138000" not in held_board.text
            assert "139-0000-1111" not in held_board.text
            assert "139.0000.1111" not in held_board.text
            assert "(139) 0000-1111" not in held_board.text
            assert "139/0000/1111" not in held_board.text
            assert "139  0000  1111" not in held_board.text
            assert "１３９００００１１１２" not in held_board.text
            assert "137 0000 2222" not in held_board.text
            assert "13900001111" not in held_board.text
            assert "13700002222" not in held_board.text
            assert "看板 隐私测试" not in held_board.text
            assert "看板·隐私测试" not in held_board.text
            assert pay_token not in held_board.text


@pytest.mark.asyncio
async def test_rest_end_to_end_booking_pay_cancel_and_dashboard(tmp_path: Path) -> None:
    app, clock = _build_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = {"X-Agent-Name": "WorkBuddy", "X-Session-Id": "wb-sess-001"}

            # S1: hotel info
            r1 = await client.get("/api/v1/hotel?category=parking", headers=headers)
            assert r1.status_code == 200
            assert r1.json()["data"]["parking"]["free_for_guests"] is True

            # S2: tight Friday + Saturday -> alternative suggestions
            fri = next_weekday(clock.today(), 4)
            r2 = await client.post(
                "/api/v1/quotes",
                headers=headers,
                json={
                    "check_in": fri.isoformat(),
                    "check_out": (fri + timedelta(days=2)).isoformat(),
                    "room_type": "大床",
                    "rooms_needed": 2,
                    "adults": 2,
                    "min_floor": 4,
                    "is_street_facing": False,
                    "is_non_smoking": True,
                },
            )
            assert r2.status_code == 200
            q2 = r2.json()
            assert q2["exact_matches"] == []
            assert len(q2["alternative_suggestions"]) > 0

            # S3: reserve using alternative option, then human pays on /pay/{order_id}
            opt_id = q2["alternative_suggestions"][0]["option_id"]
            r3 = await client.post(
                "/api/v1/reservations",
                headers={**headers, "Idempotency-Key": "idemp-wb-1"},
                json={
                    "quote_id": q2["quote_id"],
                    "option_id": opt_id,
                    "guest_name": "张三",
                    "guest_phone": "13800138000",
                    "adults": 2,
                    "children": 0,
                    "special_requests": ["11点提前入住", "婴儿床"],
                },
            )
            assert r3.status_code == 201
            order = r3.json()
            assert order["order_status"] == "PENDING_PAYMENT"
            assert order["guest_phone_masked"] == "138****8000"
            pay_url = order["payment_url"]
            token = parse_qs(urlparse(pay_url).query)["t"][0]

            # Human views pay page & confirms (bare token POST without browser challenge MUST return 403!)
            r_bare_post = await client.post(
                f"/pay/{order['order_id']}/confirm",
                data={"t": token},
            )
            assert r_bare_post.status_code == 403
            r_still_pending = await client.get(
                f"/api/v1/reservations/{order['order_id']}?phone=13800138000",
                headers=headers,
            )
            assert r_still_pending.json()["order_status"] == "PENDING_PAYMENT"

            r_pay_view = await client.get(f"/pay/{order['order_id']}?t={token}")
            assert r_pay_view.status_code == 200
            assert "确认模拟预订" in r_pay_view.text
            import re as _re

            m_ch = _re.search(r'name="challenge_id"\s+value="([^"]+)"', r_pay_view.text)
            assert m_ch, "challenge_id missing from pay.html"
            r_pay_ok = await client.post(
                f"/pay/{order['order_id']}/confirm",
                data={
                    "t": token,
                    "challenge_id": m_ch.group(1),
                    "confirm_amount": str(order["total_amount"]),
                    "human_confirmed": "yes",
                },
            )
            assert r_pay_ok.status_code == 200
            assert "支付已确认" in r_pay_ok.text

            # S5: cancel reservation & verify refund
            r5 = await client.post(
                f"/api/v1/reservations/{order['order_id']}/cancel",
                headers=headers,
                json={"guest_phone": "13800138000"},
            )
            assert r5.status_code == 200
            assert r5.json()["order_status"] == "CANCELLED"
            assert r5.json()["payment_status"] == "REFUNDED"

            # Concierge without key degrades cleanly to 503 CONCIERGE_UNAVAILABLE
            r_con = await client.post(
                "/api/v1/concierge/messages",
                headers=headers,
                json={"message": "可以提前入住吗？"},
            )
            assert r_con.status_code == 503
            assert r_con.json()["error"]["code"] == "CONCIERGE_UNAVAILABLE"

            # Dashboard auth check (401 without token)
            r_unauth = await client.get("/dashboard/api/state")
            assert r_unauth.status_code == 401

            # Dashboard authenticated state, detail, annotation & exports
            adm = {"X-Admin-Token": "secret-admin-token"}
            r_state = await client.get("/dashboard/api/state", headers=adm)
            assert r_state.status_code == 200
            st = r_state.json()
            assert len(st["rooms"]) == 42
            assert st["funnel"]["stages"]["COMPLETED"] >= 1
            assert st["funnel"]["cancelled_sessions"] >= 1

            r_det = await client.get("/dashboard/api/sessions/wb-sess-001", headers=adm)
            assert r_det.status_code == 200
            assert len(r_det.json()["logs"]) >= 4

            r_ann = await client.post(
                "/dashboard/api/sessions/wb-sess-001/annotate",
                headers=adm,
                json={"human_interventions": 1, "notes": "WorkBuddy 实测顺畅"},
            )
            assert r_ann.status_code == 200

            r_csv = await client.get("/dashboard/api/export.csv", headers=adm)
            assert r_csv.status_code == 200 and "wb-sess-001" in r_csv.text
            r_rep = await client.get("/dashboard/api/export.md", headers=adm)
            assert r_rep.status_code == 200 and "漏斗概览" in r_rep.text


@pytest.mark.asyncio
async def test_three_protocol_consistency_mcp_and_a2a(tmp_path: Path) -> None:
    check_in = "2026-11-30"
    check_out = "2026-12-02"
    mock_client = MockConciergeClient(check_in, check_out)
    app, _ = _build_test_app(tmp_path, mock_client=mock_client)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) REST quote
            r_rest = await client.get(
                f"/api/v1/quotes?check_in={check_in}&check_out={check_out}&room_type=KING&rooms_needed=1"
            )
            assert r_rest.status_code == 200
            rest_opt = r_rest.json()["exact_matches"][0]

            # 2) Read exact WorkBuddy MCP URL from /connect/workbuddy (NO trailing slash: /mcp?src=text)
            wb_cfg = (await client.get("/connect/workbuddy")).json()
            mcp_url_full = wb_cfg["mcp_config"]["mcpServers"]["yunqi-hotel"]["url"]
            parsed_mcp = urlparse(mcp_url_full)
            mcp_path = parsed_mcp.path + (f"?{parsed_mcp.query}" if parsed_mcp.query else "")
            assert mcp_path == "/mcp?src=text"

            mcp_headers = {
                "Host": "demo-hotel.trycloudflare.com",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            init_resp = await client.post(
                mcp_path,
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "WorkBuddy-Test", "version": "1.0.0"},
                    },
                },
            )
            assert init_resp.status_code == 200, init_resp.text
            mcp_sid = init_resp.headers.get("mcp-session-id")
            assert mcp_sid
            mcp_headers["Mcp-Session-Id"] = mcp_sid

            await client.post(
                mcp_path,
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

            tools_resp = await client.post(
                mcp_path,
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert tools_resp.status_code == 200
            tools_data = _parse_mcp_sse_or_json(tools_resp)
            tool_names = {t["name"] for t in tools_data["result"]["tools"]}
            assert tool_names == {
                "get_hotel_info",
                "check_availability_and_quote",
                "create_reservation",
                "manage_reservation",
                "ask_concierge",
            }
            hotel_info_tool = next(
                t for t in tools_data["result"]["tools"] if t["name"] == "get_hotel_info"
            )
            assert hotel_info_tool["inputSchema"]["properties"]["category"]["enum"] == [
                "all",
                "location_transit",
                "parking",
                "gym",
                "laundry",
                "bar",
                "policy",
                "faq",
                "room_types",
            ]

            call_resp = await client.post(
                mcp_path,
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "check_availability_and_quote",
                        "arguments": {
                            "check_in": check_in,
                            "check_out": check_out,
                            "room_type": "KING",
                            "rooms_needed": 1,
                        },
                    },
                },
            )
            assert call_resp.status_code == 200
            mcp_payload = _parse_mcp_sse_or_json(call_resp)
            mcp_opt = mcp_payload["result"]["structuredContent"]["exact_matches"][0]

            # Verify MCP client_info (WorkBuddy-Test / 1.0.0) was captured accurately in telemetry (Blocker #10)
            adm = {"X-Admin-Token": "secret-admin-token"}
            mcp_sess_detail = (await client.get(f"/dashboard/api/sessions/{mcp_sid}", headers=adm)).json()
            assert mcp_sess_detail["session"]["agent_name"] == "WorkBuddy-Test"
            assert mcp_sess_detail["session"]["client_version"] == "1.0.0"

            # 3) A2A Agent Card + compat alias + JSON-RPC SendMessage -> Concierge -> Quote
            card_resp = await client.get("/.well-known/agent-card.json")
            assert card_resp.status_code == 200
            card_json = card_resp.json()
            assert len(card_json["skills"]) == 5
            alias_resp = await client.get("/.well-known/agent.json")
            assert alias_resp.status_code == 200
            assert alias_resp.json()["name"] == card_json["name"]

            a2a_resp = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0"},
                json={
                    "jsonrpc": "2.0",
                    "id": "req-1",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": "m-1",
                            "role": "ROLE_USER",
                            "parts": [{"text": f"帮我查 {check_in} 到 {check_out} 的大床房报价"}],
                        }
                    },
                },
            )
            assert a2a_resp.status_code == 200, a2a_resp.text
            a2a_body = a2a_resp.json()
            assert "result" in a2a_body, a2a_body
            task = a2a_body["result"]["task"]
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            a2a_opt = task["artifacts"][0]["parts"][0]["data"]["exact_matches"][0]

            # Assert 100% pricing & room assignment consistency across REST, MCP, and A2A/Concierge!
            for field in ("room_type", "subtotal", "total", "nightly_breakdown"):
                assert rest_opt[field] == mcp_opt[field] == a2a_opt[field]
            assert [r["room_id"] for r in rest_opt["rooms"]] == [
                r["room_id"] for r in mcp_opt["rooms"]
            ] == [r["room_id"] for r in a2a_opt["rooms"]]


@pytest.mark.asyncio
async def test_template_escaping_and_host_validation(tmp_path: Path) -> None:
    app, _ = _build_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Dashboard template uses data-* delegation, never inline JS string interpolation
            r_dash = await client.get("/dashboard", headers={"X-Admin-Token": "secret-admin-token"})
            assert r_dash.status_code == 200
            assert "onclick=\"loadSessionDetail(" not in r_dash.text
            assert "onsubmit=\"saveAnnotation(" not in r_dash.text
            assert "onclick=\"toggleMaint(" not in r_dash.text

            # Untrusted X-Forwarded-Host with invalid chars is ignored
            r_land = await client.get(
                "/", headers={"X-Forwarded-Host": "bad host</script>"}
            )
            assert r_land.status_code == 200
            assert "bad host</script>" not in r_land.text


@pytest.mark.asyncio
async def test_public_admin_guard_a2a_ip_isolation_telemetry_and_redaction(tmp_path: Path) -> None:
    # Blocker #2 & R2 Fix #1: Public HTTPS URL refuses default ADMIN_TOKEN even if require_public_url=False
    bad_cfg = Settings(
        public_base_url="https://demo-hotel.trycloudflare.com",
        db_path=str(tmp_path / "bad.db"),
        admin_token="yunqi-admin-demo",
        deepseek_api_key=None,
        deepseek_base_url="https://api.deepseek.com",
        deepseek_model="deepseek-chat",
        host="127.0.0.1",
        port=8000,
        timezone="Asia/Shanghai",
        rate_limit_rest_per_min=60,
        rate_limit_mcp_per_min=240,
        rate_limit_concierge_per_hour=30,
        require_public_url=False,
    )
    with pytest.raises(RuntimeError, match="ADMIN_TOKEN"):
        create_app(settings=bad_cfg)

    # Blocker #12 & #3: A2A per-IP rate limit isolation (1/hr) across two distinct client IPs via trusted proxy
    class SimpleReplyClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="您好，欢迎咨询。", tool_calls=[]))]
            )

    cfg = Settings(
        public_base_url="https://demo-hotel.trycloudflare.com",
        db_path=str(tmp_path / "iso.db"),
        admin_token="strong-random-token-xyz",
        deepseek_api_key=None,
        deepseek_base_url="https://api.deepseek.com",
        deepseek_model="deepseek-chat",
        host="127.0.0.1",
        port=8000,
        timezone="Asia/Shanghai",
        rate_limit_rest_per_min=200,
        rate_limit_mcp_per_min=200,
        rate_limit_concierge_per_hour=1,
        require_public_url=False,
    )
    clock = FixedClock(datetime(2026, 11, 26, 12, 0, tzinfo=SHANGHAI_TZ))
    db = Database(cfg.db_path)
    db.reset_demo_data(clock.today())
    telemetry = ObservabilityStore(db, clock)
    engine = DefaultHotelEngine(db, telemetry, clock=clock, public_base_url=cfg.public_base_url)
    concierge = DeepSeekConciergeService(
        engine=engine, db=db, telemetry=telemetry, clock=clock, client=SimpleReplyClient()
    )
    app = create_app(settings=cfg, clock=clock, db=db, engine=engine, concierge=concierge)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for idx, ip in enumerate(("203.0.113.10", "203.0.113.20"), start=1):
                resp = await client.post(
                    "/a2a",
                    headers={
                        "A2A-Version": "1.0",
                        "X-Forwarded-For": ip,
                        "X-Session-Id": f"caller-{idx}",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": f"r-{idx}",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": f"m-{idx}",
                                "role": "ROLE_USER",
                                "parts": [{"text": f"你好，我的电话是 138-0013-800{idx}"}],
                            }
                        },
                    },
                )
                assert resp.status_code == 200
                task = resp.json()["result"]["task"]
                assert task["status"]["state"] == "TASK_STATE_COMPLETED"
                # Blocker #3 & #11: phone in A2A task history is redacted
                assert f"138-0013-800{idx}" not in json.dumps(task, ensure_ascii=False)

            # Blocker #10 & R2 Fix #6: Failed-only quote must NOT count as DISCOVERY
            r_fail_only = await client.post(
                "/api/v1/quotes",
                headers={"X-Session-Id": "failed-only-sess"},
                json={"check_in": "2020-01-01", "check_out": "2020-01-02"},
            )
            assert r_fail_only.status_code == 400
            f_after_fail = telemetry.get_funnel()
            assert f_after_fail["stages"]["DISCOVERY"] == 0

            r_bad = await client.post(
                "/api/v1/quotes",
                headers={"X-Session-Id": "quote-only-sess"},
                json={"check_in": "2020-01-01", "check_out": "2020-01-02"},
            )
            assert r_bad.status_code == 400
            r_good = await client.post(
                "/api/v1/quotes",
                headers={"X-Session-Id": "quote-only-sess"},
                json={"check_in": "2026-11-30", "check_out": "2026-12-01"},
            )
            assert r_good.status_code == 200
            det = telemetry.get_session_detail("quote-only-sess")
            assert det is not None and len(det["logs"]) == 2
            assert det["logs"][0]["error_code"] == "OUT_OF_BOOKING_WINDOW"
            f_quote_only = telemetry.get_funnel()
            assert f_quote_only["stages"]["INQUIRY"] == 0
            assert f_quote_only["stages"]["DISCOVERY"] == 0

            # R2 Fix #5: Anonymous A2A continuation works without -32001, redacts continuation phone & blocks ListTasks
            a2a_t1 = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0", "X-Forwarded-For": "203.0.113.30"},
                json={
                    "jsonrpc": "2.0",
                    "id": "anon-1",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": "am-1",
                            "role": "ROLE_USER",
                            "parts": [{"text": "   "}],
                        }
                    },
                },
            )
            assert a2a_t1.status_code == 200
            t1_obj = a2a_t1.json()["result"]["task"]
            assert t1_obj["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

            a2a_t2 = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0", "X-Forwarded-For": "203.0.113.30"},
                json={
                    "jsonrpc": "2.0",
                    "id": "anon-2",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": "am-2",
                            "taskId": t1_obj["id"],
                            "contextId": t1_obj["contextId"],
                            "role": "ROLE_USER",
                            "parts": [{"text": "补充手机号 13800138999 咨询一下"}],
                        }
                    },
                },
            )
            assert a2a_t2.status_code == 200, a2a_t2.text
            assert "result" in a2a_t2.json(), a2a_t2.json()
            t2_obj = a2a_t2.json()["result"]["task"]
            assert t2_obj["status"]["state"] == "TASK_STATE_COMPLETED"
            assert "13800138999" not in json.dumps(t2_obj, ensure_ascii=False)

            a2a_list = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0", "X-Forwarded-For": "203.0.113.31"},
                json={"jsonrpc": "2.0", "id": "anon-list", "method": "ListTasks", "params": {}},
            )
            assert a2a_list.status_code == 200
            assert a2a_list.json()["result"].get("tasks", []) == []

            # Blocker #10b & R2 Fix #6: 205 synthetic sessions + CSV/MD duration & latency columns
            from app.domain.contracts import FunnelStage, RequestContext

            for i in range(205):
                telemetry.record_call(
                    ctx=RequestContext(protocol="REST", agent_name="=CMD|test", session_id=f"syn-{i}"),
                    capability="get_hotel_info",
                    request_payload={"guest_phone": "138-0013-8000"},
                    response_summary="ok",
                    status="success",
                    error_code=None,
                    latency_ms=2,
                    funnel_stage=FunnelStage.INQUIRY,
                )
            funnel_all = telemetry.get_funnel()
            assert funnel_all["total_sessions"] >= 205
            csv_out = telemetry.export_report_csv()
            assert "'=CMD|test" in csv_out
            assert "duration_sec" in csv_out and "avg_latency_ms" in csv_out
            md_out = telemetry.export_report_markdown()
            assert "会话耗时(s)" in md_out and "均响应(ms)" in md_out
            assert "138-0013-8000" not in json.dumps(
                telemetry.get_session_detail("syn-0"), ensure_ascii=False
            )


def test_public_configuration_uses_parsed_host_and_checks_bind(tmp_path: Path) -> None:
    cfg = replace(_make_settings(tmp_path), admin_token="yunqi-admin-demo")
    for url in ("http://127.0.0.1:8000", "https://localhost:8000", "http://[::1]:8000", "http://testserver"):
        validate_public_settings(replace(cfg, public_base_url=url))
    for url in ("http://localhost.evil.test", "http://127.0.0.1.evil.test", "https://example.test"):
        with pytest.raises(RuntimeError, match="ADMIN_TOKEN"):
            create_app(settings=replace(cfg, public_base_url=url))
    with pytest.raises(RuntimeError, match="ADMIN_TOKEN"):
        create_app(settings=replace(cfg, public_base_url="http://127.0.0.1:8000", host="0.0.0.0"))
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        create_app(settings=replace(cfg, public_base_url="http://localhost@evil.test"))
    with pytest.raises(RuntimeError, match="HTTPS"):
        create_app(settings=replace(cfg, public_base_url="http://example.test", admin_token="random", require_public_url=True))
    create_app(settings=replace(cfg, public_base_url="https://example.test", admin_token="random", require_public_url=True))


@pytest.mark.asyncio
async def test_a2a_continuations_isolation_and_history_redaction(tmp_path: Path) -> None:
    from app.domain.contracts import ConciergeResponse

    class EchoConcierge:
        def __init__(self) -> None:
            self.seen: list[tuple[str, str, str]] = []

        async def ask(self, message: str, session_id: str | None, ctx: Any) -> ConciergeResponse:
            assert session_id
            self.seen.append((session_id, message, ctx.session_id))
            return ConciergeResponse(reply=f"收到 {message}", session_id=session_id, state="input_required", server_date="2026-11-26")

    cfg = _make_settings(tmp_path)
    clock = FixedClock(datetime(2026, 11, 26, 12))
    db = Database(cfg.db_path)
    db.reset_demo_data(clock.today())
    echo = EchoConcierge()
    app = create_app(settings=cfg, clock=clock, db=db, concierge=echo)
    headers = {"A2A-Version": "1.0"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            async def rpc(method: str, params: dict[str, Any], token: str = "") -> dict[str, Any]:
                h = {**headers, **({"X-A2A-Caller-Token": token} if token else {})}
                r = await client.post("/a2a", headers=h, json={"jsonrpc": "2.0", "id": "r", "method": method, "params": params})
                assert r.status_code == 200, r.text
                return r.json()

            async def send(text: str, token: str = "", task_id: str = "", context_id: str = "shared-context") -> dict[str, Any]:
                msg: dict[str, Any] = {"messageId": f"msg-{len(echo.seen)}", "role": "ROLE_USER", "parts": [{"text": text}, {"data": {"phone": 13800138888, "nested": ["138-0013-8888"]}}]}
                if task_id:
                    msg["taskId"] = task_id  # standard taskId-only continuation
                else:
                    msg["contextId"] = context_id
                data = await rpc("SendMessage", {"message": msg}, token)
                assert "result" in data, data
                assert "13800138888" not in json.dumps(data, ensure_ascii=False)
                assert "138-0013-8888" not in json.dumps(data, ensure_ascii=False)
                return data["result"]["task"]

            anon_a = await send("甲 13800138888")
            anon_b = await send("乙 13800138888")
            assert echo.seen[0][0] != echo.seen[1][0]
            assert echo.seen[0][2] != echo.seen[1][2]
            await send("甲续聊 13800138888", task_id=anon_a["id"])
            assert echo.seen[0][0] == echo.seen[2][0]
            assert echo.seen[0][2] == echo.seen[2][2]
            assert echo.seen[0][1] == "甲 13800138888"  # processing still receives the original
            retrieved = await rpc("GetTask", {"id": anon_a["id"]})
            assert "13800138888" not in json.dumps(retrieved, ensure_ascii=False)
            assert (await rpc("ListTasks", {}))["result"].get("tasks", []) == []
            assert anon_a["id"] != anon_b["id"]

            auth_a = await send("凭证甲 13800138888", token="token-a")
            await send("甲续聊 13800138888", token="token-a", task_id=auth_a["id"])
            assert "error" in await rpc("GetTask", {"id": auth_a["id"]}, "token-b")
            assert "error" in await rpc("GetTask", {"id": auth_a["id"]})
            own = await rpc("GetTask", {"id": auth_a["id"]}, "token-a")
            assert "result" in own and "13800138888" not in json.dumps(own, ensure_ascii=False)
            assert len((await rpc("ListTasks", {}, "token-a"))["result"]["tasks"]) == 1
            assert (await rpc("ListTasks", {}, "token-b"))["result"].get("tasks", []) == []

            auth_stream = await client.post("/a2a", headers={**headers, "X-A2A-Caller-Token": "token-a"}, json={"jsonrpc": "2.0", "id": "cs", "method": "SendStreamingMessage", "params": {"message": {"messageId": "stream-continue", "taskId": auth_a["id"], "role": "ROLE_USER", "parts": [{"text": "继续 13800138888"}, {"data": {"phone": 13800138888}}]}}})
            assert auth_stream.status_code == 200 and "13800138888" not in auth_stream.text
            assert "13800138888" not in json.dumps(await rpc("GetTask", {"id": auth_a["id"]}, "token-a"), ensure_ascii=False)

            streamed = await client.post("/a2a", headers=headers, json={"jsonrpc": "2.0", "id": "s", "method": "SendStreamingMessage", "params": {"message": {"messageId": "stream-1", "role": "ROLE_USER", "parts": [{"text": "电话 13800138888"}]}}})
            assert streamed.status_code == 200
            assert "13800138888" not in streamed.text


def test_failed_session_funnel_and_export_duration(tmp_path: Path) -> None:
    from app.domain.contracts import FunnelStage, RequestContext

    clock = FixedClock(datetime(2026, 11, 26, 12))
    db = Database(str(tmp_path / "telemetry.db"))
    db.init_schema()
    store = ObservabilityStore(db, clock)
    ctx = RequestContext(protocol="REST", session_id="failed")
    store.record_call(ctx=ctx, capability="check_availability_and_quote", request_payload={}, response_summary="error", status="error", error_code="INVALID_DATE", latency_ms=10)
    # Reproduce the legacy representation of a failed-only session.
    with db.write_tx() as conn:
        conn.execute("UPDATE agent_sessions SET funnel_stage='DISCOVERY', visited_stages_json='[]' WHERE session_id='failed'")
    assert store.get_funnel()["stages"]["DISCOVERY"] == 0
    assert store.list_sessions()[0]["funnel_stage"] == "NONE"
    clock.advance(seconds=90)
    store.record_call(ctx=ctx, capability="check_availability_and_quote", request_payload={}, response_summary="ok", status="success", error_code=None, latency_ms=40, funnel_stage=FunnelStage.QUOTE)
    funnel = store.get_funnel()
    assert funnel["stages"]["DISCOVERY"] == 0 and funnel["stages"]["QUOTE"] == 1
    row = next(csv.DictReader(io.StringIO(store.export_report_csv())))
    assert row["duration_sec"] == "90" and row["avg_latency_ms"] == "25"
    assert "| 90 | 25 |" in store.export_report_markdown()
    assert store._session_duration_sec("2026-11-26T12:00:00", "2026-11-26T04:01:30+00:00") == 90
    with db.write_tx() as conn:
        conn.execute("ALTER TABLE agent_sessions DROP COLUMN visited_stages_json")
    db.init_schema()
    assert store.get_funnel()["stages"]["QUOTE"] == 1
    assert store.get_funnel()["stages"]["DISCOVERY"] == 0


@pytest.mark.asyncio
async def test_midnight_and_concierge_guards_through_three_protocols(tmp_path: Path) -> None:
    class ToolClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=self)
            self.tool_name = "create_reservation"
            self.arguments: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            if kwargs["messages"][-1]["role"] == "user":
                tool = SimpleNamespace(id="call-1", function=SimpleNamespace(name=self.tool_name, arguments=json.dumps(self.arguments)))
                msg = SimpleNamespace(content="", tool_calls=[tool])
            else:
                msg = SimpleNamespace(content="好的", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    model = ToolClient()
    app, clock = _build_test_app(tmp_path, mock_client=model)
    clock.set(datetime(2026, 11, 26, 23, 58))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            quote_response = await client.post("/api/v1/quotes", json={"check_in": "2026-11-26", "check_out": "2026-11-27", "room_type": "KING"})
            assert quote_response.status_code == 200
            quote_data = quote_response.json()
            option = quote_data["exact_matches"][0]
            booking = {"quote_id": quote_data["quote_id"], "option_id": option["option_id"], "guest_name": "张三", "guest_phone": "13800138000"}
            clock.set(datetime.fromisoformat("2026-11-26T16:02:00+00:00"))
            rest = await client.post("/api/v1/reservations", json=booking)
            assert rest.status_code == 400 and rest.json()["error"]["code"] == "OUT_OF_BOOKING_WINDOW"

            mcp_headers = {"Host": "demo-hotel.trycloudflare.com", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            init = await client.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
            assert init.status_code == 200
            mcp_headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]
            await client.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})

            async def mcp_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
                response = await client.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": args}})
                assert response.status_code == 200
                return _parse_mcp_sse_or_json(response)

            mcp = await mcp_call("create_reservation", booking)
            assert mcp["result"]["isError"] and "OUT_OF_BOOKING_WINDOW" in json.dumps(mcp)

            async def a2a(text: str) -> dict[str, Any]:
                response = await client.post("/a2a", headers={"A2A-Version": "1.0"}, json={"jsonrpc": "2.0", "id": "a", "method": "SendMessage", "params": {"message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}}})
                assert response.status_code == 200 and "result" in response.json(), response.text
                return response.json()["result"]["task"]

            model.arguments = booking
            past_task = await a2a(f"确认预订 {booking['option_id']} {option['total']}元，张三 13800138000")
            assert past_task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
            assert "入住日期已过" in json.dumps(past_task, ensure_ascii=False)
            with app.state.db.read_conn() as conn:
                assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0

            # A live price change after a valid quote requires reconfirmation on
            # each entry point, rather than silently booking the new price.
            fresh = (await client.post("/api/v1/quotes", json={"check_in": "2026-11-28", "check_out": "2026-11-29", "room_type": "KING"})).json()
            selected = fresh["exact_matches"][0]
            changed_booking = {**booking, "quote_id": fresh["quote_id"], "option_id": selected["option_id"]}
            with app.state.db.write_tx() as conn:
                conn.execute("UPDATE daily_room_status SET daily_price=daily_price+20 WHERE room_id=? AND date=?", (selected["rooms"][0]["room_id"], "2026-11-28"))
            changed_rest = await client.post("/api/v1/reservations", json=changed_booking)
            assert changed_rest.status_code == 409 and changed_rest.json()["error"]["code"] == "PRICE_CHANGED"
            changed_mcp = await mcp_call("create_reservation", changed_booking)
            assert changed_mcp["result"]["isError"] and "PRICE_CHANGED" in json.dumps(changed_mcp)
            model.arguments = changed_booking
            changed_task = await a2a(f"确认预订 {changed_booking['option_id']} {selected['total']}元，张三 13800138000")
            assert changed_task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
            assert "房价已变化" in json.dumps(changed_task, ensure_ascii=False)
            with app.state.db.read_conn() as conn:
                assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0

            # The same concierge gate is used by REST, MCP and A2A; no model
            # tool call may turn the explicit negative into a cancellation.
            model.tool_name = "manage_reservation"
            model.arguments = {"action": "cancel", "order_id": "o1", "guest_phone": "13800138000"}
            text = "先别取消订单 o1，手机 13800138000"
            rest_concierge = await client.post("/api/v1/concierge/messages", json={"message": text})
            assert rest_concierge.json()["state"] == "input_required"
            mcp_concierge = await mcp_call("ask_concierge", {"message": text})
            assert mcp_concierge["result"]["structuredContent"]["state"] == "input_required"
            assert (await a2a(text))["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
