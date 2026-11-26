"""FastAPI application entrypoint wiring Discovery, REST, MCP (Streamable HTTP + SSE), A2A & Web UI."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.clock import Clock, SystemClock
from app.concierge.agent import DeepSeekConciergeService
from app.config import DEFAULT_ADMIN_TOKEN, Settings, load_settings
from app.domain.contracts import ConciergeService, ErrorCode, HotelEngine, HotelError
from app.domain.db import Database
from app.domain.engine import DefaultHotelEngine
from app.domain.telemetry import ObservabilityStore, redact_phones
from app.protocols.a2a_server import mount_a2a_routes
from app.protocols.context import SlidingWindowRateLimiter
from app.protocols.discovery import create_discovery_router
from app.protocols.mcp_server import create_mcp_apps
from app.protocols.rest import create_rest_router
from app.web.routes import create_web_router

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    clock: Clock | None = None,
    db: Database | None = None,
    engine: HotelEngine | None = None,
    concierge: ConciergeService | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    clk: Clock = clock or SystemClock()

    if cfg.require_public_url:
        if (
            cfg.public_base_url.startswith("http://127.0.0.1")
            or cfg.public_base_url.startswith("http://localhost")
        ):
            raise RuntimeError(
                "REQUIRE_PUBLIC_URL=1 已启用，但 PUBLIC_BASE_URL 仍指向本机地址。"
                "请先启动公网隧道（如 sh scripts/dev-tunnel.sh）并设置公网 HTTPS 地址。"
            )
        if not cfg.admin_token.strip() or cfg.admin_token.strip() == DEFAULT_ADMIN_TOKEN:
            raise RuntimeError(
                "REQUIRE_PUBLIC_URL=1 已启用，禁止使用空值或默认管理员口令（ADMIN_TOKEN）。"
                "请设置高熵随机 ADMIN_TOKEN 后再对外暴露服务。"
            )

    database = db or Database(cfg.db_path)
    telemetry = ObservabilityStore(database, clk)
    hotel_engine: HotelEngine = engine or DefaultHotelEngine(
        db=database,
        telemetry=telemetry,
        clock=clk,
        public_base_url=cfg.public_base_url,
    )
    concierge_service: ConciergeService = concierge or DeepSeekConciergeService(
        engine=hotel_engine,
        db=database,
        telemetry=telemetry,
        api_key=cfg.deepseek_api_key,
        base_url=cfg.deepseek_base_url,
        model=cfg.deepseek_model,
        clock=clk,
    )

    rest_limiter = SlidingWindowRateLimiter(cfg.rate_limit_rest_per_min, 60)
    mcp_limiter = SlidingWindowRateLimiter(cfg.rate_limit_mcp_per_min, 60)
    concierge_limiter = SlidingWindowRateLimiter(cfg.rate_limit_concierge_per_hour, 3600)

    # Build MCP apps BEFORE lifespan so session_manager exists when lifespan runs
    http_mcp, _streamable_mcp_app, _sse_mcp, _sse_mcp_app, composite_mcp_app = create_mcp_apps(
        hotel_engine,
        concierge_service,
        mcp_limiter,
        concierge_limiter,
        trusted_proxies=cfg.trusted_proxies,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        database.ensure_seeded(clk.today())
        await asyncio.to_thread(hotel_engine.expire_holds)

        stop_event = asyncio.Event()

        async def _reap_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=20.0)
                except TimeoutError:
                    try:
                        await asyncio.to_thread(hotel_engine.expire_holds)
                    except Exception:
                        logger.exception("后台释放过期锁房失败")

        reaper_task = asyncio.create_task(_reap_loop())
        try:
            async with http_mcp.session_manager.run():
                yield
        finally:
            stop_event.set()
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="云栖精品设计酒店 · Agent 直连服务 API",
        description="支持零配置 REST/OpenAPI、MCP（Streamable HTTP + SSE）与 A2A 的酒店直连验证服务。",
        version="0.2.0",
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.clock = clk
    app.state.db = database
    app.state.telemetry = telemetry
    app.state.engine = hotel_engine
    app.state.concierge = concierge_service
    app.state.rest_limiter = rest_limiter
    app.state.mcp_limiter = mcp_limiter
    app.state.concierge_limiter = concierge_limiter

    @app.exception_handler(HotelError)
    async def handle_hotel_error(_request: Request, exc: HotelError) -> JSONResponse:
        payload = exc.to_dict()
        payload["server_date"] = clk.today().isoformat()
        payload["timezone"] = cfg.timezone
        return JSONResponse(status_code=exc.http_status, content=payload)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": ErrorCode.INVALID_PARAM.value,
                    "message": "请求参数格式不正确。",
                    "hint": "请对照 /openapi.json 或 /llms.txt 检查必填字段与类型后重试。",
                    "details": {"issues": redact_phones(exc.errors())},
                },
                "server_date": clk.today().isoformat(),
                "timezone": cfg.timezone,
            },
        )

    # 1. Business REST API, Discovery, Web UI, A2A routes registered BEFORE mounts
    app.include_router(create_discovery_router(cfg, clk, telemetry))
    app.include_router(
        create_rest_router(
            hotel_engine,
            concierge_service,
            clk,
            rest_limiter,
            concierge_limiter,
            trusted_proxies=cfg.trusted_proxies,
        )
    )
    app.include_router(create_web_router(hotel_engine, database, telemetry, cfg, clk))
    mount_a2a_routes(
        app,
        cfg.public_base_url,
        concierge_service,
        concierge_limiter,
        trusted_proxies=cfg.trusted_proxies,
    )

    # 2. Composite MCP mount handles /mcp, /mcp/, /sse, and /messages/ directly without 404/redirect
    app.mount("/", composite_mcp_app)

    return app


app = create_app()
