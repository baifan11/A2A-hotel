"""Frozen domain contracts shared across engine, concierge, protocols, and web UI.

DO NOT MODIFY THIS FILE from worker branches (enforced by scripts/guard-scope.sh).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol, get_args

from pydantic import BaseModel, Field


class RoomType(StrEnum):
    KING = "KING"
    TWIN = "TWIN"
    SUITE = "SUITE"


class RoomStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    HELD = "HELD"
    BOOKED = "BOOKED"
    MAINTENANCE = "MAINTENANCE"


class OrderStatus(StrEnum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class PaymentStatus(StrEnum):
    UNPAID = "UNPAID"
    PAID = "PAID"
    REFUNDED = "REFUNDED"


HotelInfoCategory = Literal[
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
HOTEL_INFO_CATEGORIES = get_args(HotelInfoCategory)


class FunnelStage(StrEnum):
    DISCOVERY = "DISCOVERY"
    INQUIRY = "INQUIRY"
    QUOTE = "QUOTE"
    RESERVATION = "RESERVATION"
    PAYMENT = "PAYMENT"
    COMPLETED = "COMPLETED"


FUNNEL_ORDER: dict[str, int] = {
    FunnelStage.DISCOVERY: 1,
    FunnelStage.INQUIRY: 2,
    FunnelStage.QUOTE: 3,
    FunnelStage.RESERVATION: 4,
    FunnelStage.PAYMENT: 5,
    FunnelStage.COMPLETED: 6,
}


class ErrorCode(StrEnum):
    INVALID_PARAM = "INVALID_PARAM"
    INVALID_DATE = "INVALID_DATE"
    OUT_OF_BOOKING_WINDOW = "OUT_OF_BOOKING_WINDOW"
    OCCUPANCY_EXCEEDED = "OCCUPANCY_EXCEEDED"
    NO_AVAILABILITY = "NO_AVAILABILITY"
    QUOTE_EXPIRED = "QUOTE_EXPIRED"
    PRICE_CHANGED = "PRICE_CHANGED"
    ROOM_TAKEN = "ROOM_TAKEN"
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    CANCEL_NOT_ALLOWED = "CANCEL_NOT_ALLOWED"
    RATE_LIMITED = "RATE_LIMITED"
    CONCIERGE_UNAVAILABLE = "CONCIERGE_UNAVAILABLE"


ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.INVALID_PARAM: 400,
    ErrorCode.INVALID_DATE: 400,
    ErrorCode.OUT_OF_BOOKING_WINDOW: 400,
    ErrorCode.OCCUPANCY_EXCEEDED: 422,
    ErrorCode.NO_AVAILABILITY: 409,
    ErrorCode.QUOTE_EXPIRED: 409,
    ErrorCode.PRICE_CHANGED: 409,
    ErrorCode.ROOM_TAKEN: 409,
    ErrorCode.ORDER_NOT_FOUND: 404,
    ErrorCode.VERIFICATION_FAILED: 403,
    ErrorCode.CANCEL_NOT_ALLOWED: 409,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.CONCIERGE_UNAVAILABLE: 503,
}


class HotelError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        hint: str,
        details: dict[str, Any] | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}
        self.http_status = http_status or ERROR_HTTP_STATUS.get(code, 400)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code.value,
                "message": self.message,
                "hint": self.hint,
                "details": self.details,
            }
        }


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 11:
        return f"{digits[:3]}****{digits[-4:]}"
    if len(digits) >= 7:
        return f"{digits[:3]}****{digits[-2:]}"
    return "****"


@dataclass(frozen=True)
class RequestContext:
    protocol: str  # REST | MCP | A2A | PAY | DASH
    agent_name: str | None = None
    client_version: str | None = None
    session_id: str = "anonymous"
    channel_src: str | None = None
    ip: str = "127.0.0.1"
    request_id: str = ""


class MaxOccupancy(BaseModel):
    adults: int
    children: int


class RoomSpec(BaseModel):
    room_id: str
    room_type: RoomType
    room_type_name: str
    floor: int
    is_street_facing: bool
    is_non_smoking: bool
    base_price: int
    breakfast_included: int
    max_occupancy: MaxOccupancy
    extra_bed_allowed: bool
    features: list[str]


class NightlyPrice(BaseModel):
    date: str
    price: int
    is_weekend: bool


class DiscountInfo(BaseModel):
    code: str
    description: str
    amount: int


class RoomSnapshot(BaseModel):
    room_id: str
    room_type: RoomType
    room_type_name: str
    floor: int
    is_street_facing: bool
    is_non_smoking: bool
    features: list[str]
    nightly_prices: list[NightlyPrice] = Field(default_factory=list)


class QuoteOption(BaseModel):
    option_id: str
    room_type: RoomType
    room_type_name: str
    check_in: str
    check_out: str
    nights: int
    rooms: list[RoomSnapshot]
    other_candidate_room_ids: list[str] = Field(default_factory=list)
    nightly_breakdown: list[NightlyPrice]
    subtotal: int
    discount: DiscountInfo | None = None
    total: int
    breakfast_included: int
    max_occupancy: MaxOccupancy
    extra_bed_needed: bool = False
    extra_bed_fee_per_night: int = 0


class AlternativeOption(QuoteOption):
    relaxed: list[str]
    price_delta: int
    explanation: str


class QuoteRequest(BaseModel):
    check_in: str
    check_out: str
    room_type: str | None = None
    rooms_needed: int = 1
    adults: int = 2
    children: int = 0
    min_floor: int | None = None
    max_floor: int | None = None
    is_street_facing: bool | None = None
    is_non_smoking: bool | None = None


class QuoteResponse(BaseModel):
    quote_id: str
    expires_at: str
    server_date: str
    timezone: str = "Asia/Shanghai"
    nights: int
    query_echo: dict[str, Any]
    exact_matches: list[QuoteOption]
    alternative_suggestions: list[AlternativeOption]
    summary: str


class HotelInfoResponse(BaseModel):
    category: str
    server_date: str
    timezone: str = "Asia/Shanghai"
    data: dict[str, Any]
    summary: str


class CreateReservationRequest(BaseModel):
    # Way 1: from quote
    quote_id: str | None = None
    option_id: str | None = None
    room_ids: list[str] | None = None
    # Way 2: direct booking
    check_in: str | None = None
    check_out: str | None = None
    room_type: str | None = None
    rooms_count: int = 1
    min_floor: int | None = None
    max_floor: int | None = None
    is_street_facing: bool | None = None
    is_non_smoking: bool | None = None
    # Common guest fields
    guest_name: str
    guest_phone: str
    adults: int = 2
    children: int = 0
    special_requests: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None


class ReservationCard(BaseModel):
    order_id: str
    hotel_name: str
    check_in: str
    check_out: str
    nights: int
    assigned_rooms: list[RoomSnapshot]
    adults: int
    children: int
    guest_name: str
    guest_phone_masked: str
    special_requests: list[str]
    subtotal: int
    discount_applied: DiscountInfo | None = None
    total_amount: int
    quote_id: str | None = None
    protocol_source: str
    order_status: OrderStatus
    payment_status: PaymentStatus
    hold_expires_at: str | None = None
    payment_url: str | None = None
    created_at: str
    paid_at: str | None = None
    cancelled_at: str | None = None
    server_date: str
    timezone: str = "Asia/Shanghai"
    user_action_notice: str
    summary: str


class CancelResult(BaseModel):
    order_id: str
    order_status: OrderStatus
    payment_status: PaymentStatus
    released_rooms: list[str]
    cancelled_at: str
    server_date: str
    timezone: str = "Asia/Shanghai"
    summary: str


class PayResult(BaseModel):
    order_id: str
    order_status: OrderStatus
    payment_status: PaymentStatus
    paid_at: str
    total_amount: int
    server_date: str
    timezone: str = "Asia/Shanghai"
    summary: str


class ConciergeResponse(BaseModel):
    reply: str
    session_id: str
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    state: Literal["completed", "input_required"] = "completed"
    server_date: str
    timezone: str = "Asia/Shanghai"


class RoomMatrixItem(BaseModel):
    room_id: str
    room_type: RoomType
    room_type_name: str
    floor: int
    is_street_facing: bool
    is_non_smoking: bool
    status: RoomStatus
    daily_price: int
    reservation_id: str | None = None
    held_until: str | None = None
    features: list[str]


class HotelEngine(Protocol):
    def get_hotel_info(self, category: str, ctx: RequestContext) -> HotelInfoResponse: ...

    def check_availability_and_quote(
        self, req: QuoteRequest, ctx: RequestContext
    ) -> QuoteResponse: ...

    def create_reservation(
        self, req: CreateReservationRequest, ctx: RequestContext
    ) -> ReservationCard: ...

    def query_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> ReservationCard: ...

    def cancel_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> CancelResult: ...

    def get_reservation_for_payment(self, order_id: str, pay_token: str) -> ReservationCard: ...

    def confirm_payment(
        self,
        order_id: str,
        pay_token: str,
        ctx: RequestContext,
        *,
        expected_amount: int | None = None,
    ) -> PayResult: ...

    def expire_holds(self) -> int: ...

    def set_room_maintenance(self, room_id: str, target_date: str, maintenance: bool) -> None: ...

    def get_room_matrix(self, target_date: str) -> list[RoomMatrixItem]: ...

    def list_orders(self, limit: int = 100) -> list[ReservationCard]: ...

    def reset_demo(self) -> dict[str, Any]: ...


class ConciergeService(Protocol):
    async def ask(
        self, message: str, session_id: str | None, ctx: RequestContext
    ) -> ConciergeResponse: ...
