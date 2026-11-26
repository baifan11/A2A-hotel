"""HotelEngine stub — to be implemented by Codex-A in app/domain/."""

from __future__ import annotations

from typing import Any

from app.clock import Clock, SystemClock
from app.domain.contracts import (
    CancelResult,
    CreateReservationRequest,
    ErrorCode,
    HotelError,
    HotelInfoResponse,
    PayResult,
    QuoteRequest,
    QuoteResponse,
    RequestContext,
    ReservationCard,
    RoomMatrixItem,
)
from app.domain.db import Database
from app.domain.telemetry import ObservabilityStore


class DefaultHotelEngine:
    def __init__(
        self,
        db: Database,
        telemetry: ObservabilityStore,
        clock: Clock | None = None,
        public_base_url: str = "http://127.0.0.1:8000",
    ) -> None:
        self.db = db
        self.telemetry = telemetry
        self.clock: Clock = clock or SystemClock()
        self.public_base_url = public_base_url.rstrip("/")

    def get_hotel_info(self, category: str, ctx: RequestContext) -> HotelInfoResponse:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def check_availability_and_quote(
        self, req: QuoteRequest, ctx: RequestContext
    ) -> QuoteResponse:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def create_reservation(
        self, req: CreateReservationRequest, ctx: RequestContext
    ) -> ReservationCard:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def query_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> ReservationCard:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def cancel_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> CancelResult:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def get_reservation_for_payment(self, order_id: str, pay_token: str) -> ReservationCard:
        raise HotelError(ErrorCode.ORDER_NOT_FOUND, "未实现", "待核心引擎实现")

    def confirm_payment(
        self, order_id: str, pay_token: str, ctx: RequestContext
    ) -> PayResult:
        raise HotelError(ErrorCode.ORDER_NOT_FOUND, "未实现", "待核心引擎实现")

    def expire_holds(self) -> int:
        return 0

    def set_room_maintenance(self, room_id: str, target_date: str, maintenance: bool) -> None:
        raise HotelError(ErrorCode.INVALID_PARAM, "未实现", "待核心引擎实现")

    def get_room_matrix(self, target_date: str) -> list[RoomMatrixItem]:
        return []

    def list_orders(self, limit: int = 100) -> list[ReservationCard]:
        return []

    def reset_demo(self) -> dict[str, Any]:
        return self.db.reset_demo_data(self.clock.today())
