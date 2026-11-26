"""ConciergeService stub — to be implemented by Codex-B in app/concierge/."""

from __future__ import annotations

from app.clock import Clock, SystemClock
from app.domain.contracts import (
    ConciergeResponse,
    ErrorCode,
    HotelEngine,
    HotelError,
    RequestContext,
)
from app.domain.db import Database
from app.domain.telemetry import ObservabilityStore


class DeepSeekConciergeService:
    def __init__(
        self,
        engine: HotelEngine,
        db: Database,
        telemetry: ObservabilityStore,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        clock: Clock | None = None,
        client: object | None = None,
    ) -> None:
        self.engine = engine
        self.db = db
        self.telemetry = telemetry
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.clock: Clock = clock or SystemClock()
        self.client = client

    async def ask(
        self, message: str, session_id: str | None, ctx: RequestContext
    ) -> ConciergeResponse:
        raise HotelError(
            ErrorCode.CONCIERGE_UNAVAILABLE,
            "酒店礼宾助手暂未配置模型密钥",
            "请直接使用结构化接口：GET /api/v1/hotel、POST /api/v1/quotes、POST /api/v1/reservations",
        )
