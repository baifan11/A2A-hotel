"""End-to-end integration tests: Discovery, REST, MCP, A2A, three-protocol consistency & Dashboard."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.clock import SHANGHAI_TZ, FixedClock
from app.concierge.agent import DeepSeekConciergeService
from app.config import Settings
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
            assert r_full.status_code == 200 and "606" in r_full.text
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
    # Blocker #2: Public mode refuses default ADMIN_TOKEN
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
        require_public_url=True,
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

            # Blocker #10: Failed REST quote logs error_code & pure-quote session does NOT inflate INQUIRY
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
            # quote-only-sess visited QUOTE, NOT INQUIRY
            assert f_quote_only["stages"]["INQUIRY"] == 0

            # Blocker #10b: 205 synthetic sessions all counted (no 200-row cap) & CSV formula escaped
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
            assert "138-0013-8000" not in json.dumps(
                telemetry.get_session_detail("syn-0"), ensure_ascii=False
            )
