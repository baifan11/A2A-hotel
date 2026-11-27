"""Hotel inventory, quoting, reservations, and payment workflows."""

from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import re
import secrets
import sqlite3
import string
import time as pytime
from datetime import date, datetime, time, timedelta
from typing import Any

from app.clock import SHANGHAI_TZ, Clock, SystemClock
from app.domain.catalog import (
    EXTRA_BED_PRICE_PER_NIGHT,
    HOTEL_NAME,
    HOTEL_PHONE,
    HOTEL_PROFILE,
    normalize_room_type,
)
from app.domain.contracts import (
    HOTEL_INFO_CATEGORIES,
    AlternativeOption,
    CancelResult,
    CreateReservationRequest,
    DiscountInfo,
    ErrorCode,
    FunnelStage,
    HotelError,
    HotelInfoResponse,
    MaxOccupancy,
    NightlyPrice,
    OrderStatus,
    PaymentStatus,
    PayResult,
    QuoteOption,
    QuoteRequest,
    QuoteResponse,
    RequestContext,
    ReservationCard,
    RoomMatrixItem,
    RoomSnapshot,
    RoomType,
    mask_phone,
)
from app.domain.db import Database
from app.domain.pricing import apply_long_stay_discount
from app.domain.telemetry import ObservabilityStore


def _request_fingerprint(req: CreateReservationRequest, phone: str) -> str:
    canonical = {
        "quote_id": req.quote_id,
        "option_id": req.option_id,
        "room_ids": sorted(req.room_ids) if req.room_ids else None,
        "check_in": req.check_in.replace("/", "-") if req.check_in else None,
        "check_out": req.check_out.replace("/", "-") if req.check_out else None,
        "room_type": str(normalize_room_type(req.room_type) or req.room_type or ""),
        "rooms_count": req.rooms_count,
        "min_floor": req.min_floor,
        "max_floor": req.max_floor,
        "is_street_facing": req.is_street_facing,
        "is_non_smoking": req.is_non_smoking,
        "guest_name": req.guest_name.strip(),
        "guest_phone": phone,
        "adults": req.adults,
        "children": req.children,
        "special_requests": list(req.special_requests),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _expire_holds_in_tx(conn: sqlite3.Connection, now_str: str) -> int:
    conn.execute(
        "UPDATE reservations SET order_status='EXPIRED' "
        "WHERE order_status='PENDING_PAYMENT' AND hold_expires_at <= ?",
        (now_str,),
    )
    cur = conn.execute(
        "UPDATE daily_room_status SET status='AVAILABLE', reservation_id=NULL, held_until=NULL "
        "WHERE status='HELD' AND held_until <= ?",
        (now_str,),
    )
    return cur.rowcount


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

    def _record_success(
        self,
        ctx: RequestContext,
        capability: str,
        payload: Any,
        summary: str,
        stage: FunnelStage,
        started: float,
        *,
        cancelled: bool = False,
    ) -> None:
        self.telemetry.record_call(
            ctx=ctx,
            capability=capability,
            request_payload=payload,
            response_summary=summary,
            status="success",
            error_code=None,
            latency_ms=int((pytime.monotonic() - started) * 1000),
            funnel_stage=stage,
            cancelled=cancelled,
        )

    def _record_error(
        self,
        ctx: RequestContext,
        capability: str,
        payload: Any,
        exc: HotelError,
        started: float,
    ) -> None:
        self.telemetry.record_call(
            ctx=ctx,
            capability=capability,
            request_payload=payload,
            response_summary=exc.message,
            status="error",
            error_code=exc.code.value,
            latency_ms=int((pytime.monotonic() - started) * 1000),
            funnel_stage=None,
        )

    def get_hotel_info(self, category: str, ctx: RequestContext) -> HotelInfoResponse:
        started = pytime.monotonic()
        try:
            if category == "all":
                data = HOTEL_PROFILE
            elif category in ("parking", "gym", "laundry", "bar"):
                data = {category: HOTEL_PROFILE["amenities"][category]}
            elif category in ("location_transit", "faq", "room_types", "policy"):
                key = "policies" if category == "policy" else category
                data = {category: HOTEL_PROFILE[key]}
            else:
                raise HotelError(
                    ErrorCode.INVALID_PARAM,
                    "信息类别不支持。",
                    f"可用类别：{', '.join(HOTEL_INFO_CATEGORIES)}。需要多个方面时直接使用 all。",
                )
            response = HotelInfoResponse(
                category=category,
                server_date=self.clock.today().isoformat(),
                data=data,
                summary="已找到酒店信息。",
            )
            self._record_success(
                ctx, "get_hotel_info", {"category": category}, response.summary, FunnelStage.INQUIRY, started
            )
            return response
        except HotelError as exc:
            self._record_error(ctx, "get_hotel_info", {"category": category}, exc, started)
            raise

    def check_availability_and_quote(self, req: QuoteRequest, ctx: RequestContext) -> QuoteResponse:
        started = pytime.monotonic()
        try:
            self.expire_holds()
            self.db.ensure_inventory_window(self.clock.today())
            response = self._compute_quote(req)
            self._record_success(
                ctx,
                "check_availability_and_quote",
                response.query_echo,
                response.summary,
                FunnelStage.QUOTE,
                started,
            )
            return response
        except HotelError as exc:
            self._record_error(ctx, "check_availability_and_quote", req.model_dump(), exc, started)
            raise

    def _compute_quote(self, req: QuoteRequest) -> QuoteResponse:
        try:
            start = date.fromisoformat(req.check_in.replace("/", "-"))
            end = date.fromisoformat(req.check_out.replace("/", "-"))
        except ValueError as exc:
            raise HotelError(
                ErrorCode.INVALID_DATE, "日期格式不正确。", "请使用年-月-日格式。"
            ) from exc
        nights = (end - start).days
        if nights <= 0:
            raise HotelError(ErrorCode.INVALID_DATE, "退房日期须晚于入住日期。", "请重新选择日期。")
        today = self.clock.today()
        if start < today or start > today + timedelta(days=30) or nights > 14:
            raise HotelError(
                ErrorCode.OUT_OF_BOOKING_WINDOW,
                "日期超出可预订范围。",
                "请选择未来30天内入住、最多14晚。",
            )
        if not 1 <= req.rooms_needed <= 5 or req.adults < 1 or req.children < 0:
            raise HotelError(
                ErrorCode.INVALID_PARAM,
                "房间数或入住人数不正确。",
                "请选择1至5间房并填写入住人数。",
            )
        room_type = normalize_room_type(req.room_type)
        if req.room_type and req.room_type.strip() and room_type is None:
            raise HotelError(
                ErrorCode.INVALID_PARAM, "房型不支持。", "请选择大床房、双床房或套房。"
            )
        # Strict Appendix A capacity ceiling: max is SUITE (3 base + 1 extra bed = 4 adults, 2 children)
        if req.adults > 4 * req.rooms_needed or req.children > 2 * req.rooms_needed:
            raise HotelError(
                ErrorCode.OCCUPANCY_EXCEEDED, "入住人数超过房间容量。", "请增加房间数量。"
            )

        echo = req.model_dump()
        echo.update(check_in=start.isoformat(), check_out=end.isoformat())
        exact, has_capacity = self._find_options(req, start, end, room_type, False, False, False)
        if not has_capacity and room_type is not None:
            # Requested room type itself cannot hold the party even with extra bed; allow upgrade check
            _, upgrade_capacity = self._find_options(
                req, start, end, room_type, True, True, True, upgrade=True
            )
            if not upgrade_capacity:
                raise HotelError(
                    ErrorCode.OCCUPANCY_EXCEEDED, "入住人数超过所选房型容量。", "请增加房间数或升级房型。"
                )

        alternatives: list[AlternativeOption] = []
        if not exact:
            baseline, _ = self._find_options(req, start, end, room_type, False, False, True)
            baseline_total = baseline[0].total if baseline else None
            stages = [
                (start, end, True, False, False, ["floor"]),
                (start, end, True, True, False, ["floor", "is_street_facing"]),
                (start, end, True, True, True, ["floor", "is_street_facing", "room_type"]),
            ]
            for offset in (-1, 1):
                shifted = start + timedelta(days=offset)
                if today <= shifted <= today + timedelta(days=30):
                    stages.append(
                        (
                            shifted,
                            end + timedelta(days=offset),
                            True,
                            True,
                            True,
                            ["floor", "is_street_facing", "room_type", "date"],
                        )
                    )
            seen: set[tuple[str, tuple[str, ...]]] = set()
            for s, e, floor, street, upgrade, relaxed in stages:
                options, _ = self._find_options(req, s, e, room_type, floor, street, False, upgrade)
                for option in options:
                    key = (option.check_in, tuple(r.room_id for r in option.rooms))
                    if key in seen:
                        continue
                    seen.add(key)
                    delta = option.total - baseline_total if baseline_total is not None else 0
                    actual_relaxed = []
                    if "floor" in relaxed and any(
                        (req.min_floor is not None and r.floor < req.min_floor)
                        or (req.max_floor is not None and r.floor > req.max_floor)
                        for r in option.rooms
                    ):
                        actual_relaxed.append("floor")
                    if (
                        "is_street_facing" in relaxed
                        and req.is_street_facing is not None
                        and any(r.is_street_facing != req.is_street_facing for r in option.rooms)
                    ):
                        actual_relaxed.append("is_street_facing")
                    if (
                        "room_type" in relaxed
                        and room_type is not None
                        and option.room_type != room_type
                    ):
                        actual_relaxed.append("room_type")
                    if "date" in relaxed:
                        actual_relaxed.append("date")
                    explanation = "可调整" + "、".join(actual_relaxed) + "后预订。"
                    if (
                        "floor" in relaxed
                        and req.min_floor in (4, 5)
                        and all(r.floor in (2, 3) for r in option.rooms)
                    ):
                        explanation += "低楼层基础房价每间每晚便宜15元，实际差价按日期计算。"
                    alternatives.append(
                        AlternativeOption(
                            **option.model_dump(),
                            relaxed=actual_relaxed,
                            price_delta=delta,
                            explanation=explanation,
                        )
                    )
                if alternatives and "date" not in relaxed:
                    break
            alternatives.sort(key=lambda o: (len(o.relaxed), o.total, [r.room_id for r in o.rooms]))

        now = self.clock.now()
        quote_id = "Q-" + "".join(
            secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6)
        )
        response = QuoteResponse(
            quote_id=quote_id,
            expires_at=(now + timedelta(minutes=10)).isoformat(timespec="seconds"),
            server_date=today.isoformat(),
            nights=nights,
            query_echo=echo,
            exact_matches=exact,
            alternative_suggestions=alternatives,
            summary="已找到可预订方案。"
            if exact
            else (
                "原条件无房，请查看替代方案。"
                if alternatives
                else "暂无可用房间，请调整条件后重试。"
            ),
        )
        with self.db.write_tx() as conn:
            conn.execute(
                "INSERT INTO quotes VALUES (?, ?, ?, ?, ?)",
                (
                    quote_id,
                    now.isoformat(timespec="seconds"),
                    response.expires_at,
                    json.dumps(echo, ensure_ascii=False),
                    json.dumps(
                        [o.model_dump(mode="json") for o in [*exact, *alternatives]],
                        ensure_ascii=False,
                    ),
                ),
            )
        return response

    def _find_options(
        self,
        req: QuoteRequest,
        start: date,
        end: date,
        room_type: RoomType | None,
        relax_floor: bool,
        relax_street: bool,
        include_unavailable: bool,
        upgrade: bool = False,
    ) -> tuple[list[QuoteOption], bool]:
        dates = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days)]
        with self.db.read_conn() as conn:
            rooms = conn.execute("SELECT * FROM rooms ORDER BY room_id").fetchall()
            rows = conn.execute(
                "SELECT * FROM daily_room_status WHERE date>=? AND date<? ORDER BY date",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        daily: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            daily.setdefault(row["room_id"], []).append(row)
        groups: dict[str, list[tuple[sqlite3.Row, list[sqlite3.Row]]]] = {}
        capacity = False
        rank = {RoomType.KING: 0, RoomType.TWIN: 1, RoomType.SUITE: 2}
        for room in rooms:
            typ = RoomType(room["room_type"])
            if room_type is not None and (
                typ != room_type if not upgrade else rank[typ] < rank[room_type]
            ):
                continue
            # Appendix A: KING max 2A+1C (no extra bed); TWIN max 2A+1C (extra bed -> 3A); SUITE max 3A+2C (extra bed -> 4A)
            max_adults_with_bed = room["max_adults"] + int(room["extra_bed_allowed"])
            if (
                req.children > room["max_children"] * req.rooms_needed
                or req.adults > max_adults_with_bed * req.rooms_needed
            ):
                continue
            capacity = True
            if not relax_floor and (
                (req.min_floor is not None and room["floor"] < req.min_floor)
                or (req.max_floor is not None and room["floor"] > req.max_floor)
            ):
                continue
            if (
                not relax_street
                and req.is_street_facing is not None
                and bool(room["is_street_facing"]) != req.is_street_facing
            ):
                continue
            if (
                req.is_non_smoking is not None
                and bool(room["is_non_smoking"]) != req.is_non_smoking
            ):
                continue
            prices = daily.get(room["room_id"], [])
            if len(prices) != len(dates) or (
                not include_unavailable and any(p["status"] != "AVAILABLE" for p in prices)
            ):
                continue
            groups.setdefault(typ.value, []).append((room, prices))

        result: list[QuoteOption] = []
        for group in groups.values():
            group.sort(
                key=lambda pair: (sum(p["daily_price"] for p in pair[1]), pair[0]["room_id"])
            )
            for combo in self._cheapest_combinations(group, req.rooms_needed):
                snapshots = [self._snapshot(room, prices) for room, prices in combo]
                price_signature = tuple(p.price for p in snapshots[0].nightly_prices)
                candidates = []
                if all(
                    tuple(p.price for p in r.nightly_prices) == price_signature for r in snapshots
                ):
                    used = {r.room_id for r in snapshots}
                    candidates = [
                        room["room_id"]
                        for room, prices in group
                        if room["room_id"] not in used
                        and tuple(p["daily_price"] for p in prices) == price_signature
                    ]
                first = combo[0][0]
                beds = max(0, req.adults - first["max_adults"] * req.rooms_needed)
                subtotal = (
                    sum(p.price for room in snapshots for p in room.nightly_prices)
                    + beds * EXTRA_BED_PRICE_PER_NIGHT * len(dates)
                )
                discount_amount, final_total = apply_long_stay_discount(subtotal, len(dates))
                discount = (
                    DiscountInfo(
                        code="LOS_2N_10OFF",
                        description="连住两晚及以上九折",
                        amount=discount_amount,
                    )
                    if discount_amount > 0
                    else None
                )
                effective_max_adults = first["max_adults"] * req.rooms_needed + beds
                result.append(
                    QuoteOption(
                        option_id="O-" + secrets.token_hex(6).upper(),
                        room_type=first["room_type"],
                        room_type_name=first["room_type_name"],
                        check_in=start.isoformat(),
                        check_out=end.isoformat(),
                        nights=len(dates),
                        rooms=snapshots,
                        other_candidate_room_ids=candidates,
                        nightly_breakdown=[
                            NightlyPrice(
                                date=day,
                                price=sum(r.nightly_prices[i].price for r in snapshots)
                                + beds * EXTRA_BED_PRICE_PER_NIGHT,
                                is_weekend=date.fromisoformat(day).weekday() in (4, 5),
                            )
                            for i, day in enumerate(dates)
                        ],
                        subtotal=subtotal,
                        discount=discount,
                        total=final_total,
                        breakfast_included=first["breakfast_included"] * req.rooms_needed,
                        max_occupancy=MaxOccupancy(
                            adults=effective_max_adults,
                            children=first["max_children"] * req.rooms_needed,
                        ),
                        extra_bed_needed=beds > 0,
                        extra_bed_fee_per_night=EXTRA_BED_PRICE_PER_NIGHT if beds else 0,
                    )
                )
        result.sort(key=lambda o: (o.total, [r.room_id for r in o.rooms]))
        return result[:40], capacity

    @staticmethod
    def _cheapest_combinations(
        group: list[tuple[sqlite3.Row, list[sqlite3.Row]]], count: int
    ) -> list[list[tuple[sqlite3.Row, list[sqlite3.Row]]]]:
        if len(group) < count:
            return []
        costs = [sum(row["daily_price"] for row in prices) for _, prices in group]
        initial = tuple(range(count))
        heap = [(sum(costs[i] for i in initial), initial)]
        seen = {initial}
        combinations = []
        while heap and len(combinations) < 40:
            _, indexes = heapq.heappop(heap)
            combinations.append([group[i] for i in indexes])
            for pos in range(count):
                nxt = list(indexes)
                nxt[pos] += 1
                if nxt[pos] >= len(group) or (pos + 1 < count and nxt[pos] >= nxt[pos + 1]):
                    continue
                candidate = tuple(nxt)
                if candidate not in seen:
                    seen.add(candidate)
                    heapq.heappush(heap, (sum(costs[i] for i in candidate), candidate))
        return combinations

    @staticmethod
    def _snapshot(room: sqlite3.Row, prices: list[sqlite3.Row]) -> RoomSnapshot:
        return RoomSnapshot(
            room_id=room["room_id"],
            room_type=room["room_type"],
            room_type_name=room["room_type_name"],
            floor=room["floor"],
            is_street_facing=bool(room["is_street_facing"]),
            is_non_smoking=bool(room["is_non_smoking"]),
            features=json.loads(room["features_json"]),
            nightly_prices=[
                NightlyPrice(
                    date=p["date"],
                    price=p["daily_price"],
                    is_weekend=date.fromisoformat(p["date"]).weekday() in (4, 5),
                )
                for p in prices
            ],
        )

    def create_reservation(
        self, req: CreateReservationRequest, ctx: RequestContext
    ) -> ReservationCard:
        started = pytime.monotonic()
        try:
            card = self._create_reservation_inner(req, ctx)
            self._record_success(
                ctx,
                "create_reservation",
                req.model_dump(),
                card.summary,
                FunnelStage.RESERVATION,
                started,
            )
            return card
        except HotelError as exc:
            self._record_error(ctx, "create_reservation", req.model_dump(), exc, started)
            raise

    def _create_reservation_inner(
        self, req: CreateReservationRequest, ctx: RequestContext
    ) -> ReservationCard:
        self.expire_holds()
        self.db.ensure_inventory_window(self.clock.today())
        phone = re.sub(r"[\s-]", "", req.guest_phone)
        if not req.guest_name.strip() or not re.fullmatch(r"1[3-9]\d{9}", phone):
            raise HotelError(
                ErrorCode.INVALID_PARAM, "姓名或手机号不正确。", "请填写姓名和11位大陆手机号。"
            )
        fingerprint = _request_fingerprint(req, phone)
        now = self.clock.now()
        cutoff = (now - timedelta(hours=24)).isoformat(timespec="seconds")
        with self.db.read_conn() as conn:
            existing = self._idempotent(conn, req, phone, fingerprint, cutoff)
        if existing:
            return self._card(existing)
        if bool(req.quote_id) != bool(req.option_id):
            raise HotelError(
                ErrorCode.INVALID_PARAM, "报价和方案需要一起提供。", "请重新选择报价方案。"
            )

        effective_req = req
        if not req.quote_id:
            if not req.check_in or not req.check_out:
                raise HotelError(
                    ErrorCode.INVALID_PARAM, "缺少入住或退房日期。", "请填写日期后重试。"
                )
            query = QuoteRequest(
                check_in=req.check_in,
                check_out=req.check_out,
                room_type=req.room_type,
                rooms_needed=req.rooms_count,
                adults=req.adults,
                children=req.children,
                min_floor=req.min_floor,
                max_floor=req.max_floor,
                is_street_facing=req.is_street_facing,
                is_non_smoking=req.is_non_smoking,
            )
            quote = self._compute_quote(query)
            if not quote.exact_matches:
                # Re-check idempotency in case a concurrent identical request just locked the last room
                with self.db.read_conn() as conn:
                    existing_after = self._idempotent(conn, req, phone, fingerprint, cutoff)
                if existing_after:
                    return self._card(existing_after)
                raise HotelError(
                    ErrorCode.NO_AVAILABILITY, "所选条件暂无房间。", "请调整条件或选择替代方案。"
                )
            effective_req = req.model_copy(
                update={"quote_id": quote.quote_id, "option_id": quote.exact_matches[0].option_id}
            )

        expired_query_json: str | None = None
        released_in_tx = 0
        created: sqlite3.Row | None = None

        with self.db.write_tx() as conn:
            tx_now = self.clock.now()
            tx_now_str = tx_now.isoformat(timespec="seconds")
            tx_cutoff = (tx_now - timedelta(hours=24)).isoformat(timespec="seconds")
            released_in_tx = _expire_holds_in_tx(conn, tx_now_str)

            existing = self._idempotent(conn, req, phone, fingerprint, tx_cutoff)
            if existing:
                return self._card(existing)

            row = conn.execute(
                "SELECT * FROM quotes WHERE quote_id=?", (effective_req.quote_id,)
            ).fetchone()
            if row is None:
                raise HotelError(ErrorCode.QUOTE_EXPIRED, "报价不存在或已过期。", "请重新查询报价。")
            if row["expires_at"] <= tx_now_str:
                expired_query_json = str(row["query_json"])
            else:
                options = [QuoteOption.model_validate(o) for o in json.loads(row["options_json"])]
                option = next((o for o in options if o.option_id == effective_req.option_id), None)
                if option is None:
                    raise HotelError(ErrorCode.INVALID_PARAM, "报价方案不存在。", "请重新选择方案。")
                if date.fromisoformat(option.check_in) < tx_now.astimezone(SHANGHAI_TZ).date():
                    raise HotelError(
                        ErrorCode.OUT_OF_BOOKING_WINDOW,
                        "入住日期已过，原报价已失效。",
                        "请按最新日期重新查询报价后再下单。",
                    )
                query_data = json.loads(row["query_json"])
                if req.adults != query_data["adults"] or req.children != query_data["children"]:
                    raise HotelError(
                        ErrorCode.INVALID_PARAM, "入住人数与报价不一致。", "请按实际人数重新报价。"
                    )
                selected = (
                    effective_req.room_ids
                    if effective_req.room_ids is not None
                    else [r.room_id for r in option.rooms]
                )
                allowed = {r.room_id: r for r in option.rooms}
                if effective_req.room_ids:
                    for room_id in option.other_candidate_room_ids:
                        if room_id not in effective_req.room_ids:
                            continue
                        candidate = conn.execute(
                            "SELECT * FROM rooms WHERE room_id=?", (room_id,)
                        ).fetchone()
                        if candidate is not None:
                            template = option.rooms[0]
                            allowed[room_id] = RoomSnapshot(
                                room_id=room_id,
                                room_type=candidate["room_type"],
                                room_type_name=candidate["room_type_name"],
                                floor=candidate["floor"],
                                is_street_facing=bool(candidate["is_street_facing"]),
                                is_non_smoking=bool(candidate["is_non_smoking"]),
                                features=json.loads(candidate["features_json"]),
                                nightly_prices=template.nightly_prices,
                            )
                if (
                    len(selected) != len(option.rooms)
                    or len(set(selected)) != len(selected)
                    or any(r not in allowed for r in selected)
                ):
                    raise HotelError(
                        ErrorCode.INVALID_PARAM, "选择的房间不在方案中。", "请重新选择报价中的房间。"
                    )
                rooms = [allowed[r] for r in selected]

                old_prices = sum(p.price for r in rooms for p in r.nightly_prices)
                new_prices = 0
                price_changed = False
                for room in rooms:
                    for night in room.nightly_prices:
                        current = conn.execute(
                            "SELECT daily_price FROM daily_room_status WHERE room_id=? AND date=?",
                            (room.room_id, night.date),
                        ).fetchone()
                        if current is None:
                            raise HotelError(ErrorCode.ROOM_TAKEN, "房间已不可用。", "请重新查询房态。")
                        new_prices += current["daily_price"]
                        price_changed = price_changed or current["daily_price"] != night.price
                if price_changed:
                    new_subtotal = option.subtotal - old_prices + new_prices
                    _, new_total = apply_long_stay_discount(new_subtotal, option.nights)
                    raise HotelError(
                        ErrorCode.PRICE_CHANGED,
                        "房价已变化。",
                        "请确认新价格后重新报价。",
                        {"old_total": option.total, "new_total": new_total},
                    )

                token = secrets.token_urlsafe(24)
                hold = (tx_now + timedelta(minutes=15)).isoformat(timespec="seconds")
                order_id = ""
                for _ in range(5):
                    candidate_id = (
                        "HT"
                        + tx_now.strftime("%Y%m%d")
                        + "-"
                        + "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(4))
                    )
                    if (
                        conn.execute(
                            "SELECT 1 FROM reservations WHERE order_id=?", (candidate_id,)
                        ).fetchone()
                        is None
                    ):
                        order_id = candidate_id
                        break
                if not order_id:
                    order_id = "HT" + tx_now.strftime("%Y%m%d") + "-" + secrets.token_hex(4).upper()

                changed = 0
                for room in rooms:
                    for night in room.nightly_prices:
                        cur = conn.execute(
                            "UPDATE daily_room_status SET status='HELD', reservation_id=?, held_until=? "
                            "WHERE room_id=? AND date=? AND status='AVAILABLE'",
                            (order_id, hold, room.room_id, night.date),
                        )
                        changed += cur.rowcount
                if changed != len(rooms) * option.nights:
                    raise HotelError(ErrorCode.ROOM_TAKEN, "房间刚被预订。", "请重新查询房态。")

                if effective_req.idempotency_key:
                    conn.execute(
                        "UPDATE reservations SET idempotency_key=NULL "
                        "WHERE idempotency_key=? AND created_at<?",
                        (effective_req.idempotency_key, tx_cutoff),
                    )
                conn.execute(
                    """INSERT INTO reservations (
                        order_id, check_in, check_out, nights, assigned_rooms_json,
                        adults, children, guest_name, guest_phone, special_requests_json,
                        subtotal, discount_json, total_amount, quote_id, option_id,
                        idempotency_key, request_fingerprint, protocol_source,
                        agent_session_id, agent_name, order_status, payment_status,
                        pay_token, hold_expires_at, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        order_id,
                        option.check_in,
                        option.check_out,
                        option.nights,
                        json.dumps([r.model_dump(mode="json") for r in rooms], ensure_ascii=False),
                        req.adults,
                        req.children,
                        req.guest_name.strip(),
                        phone,
                        json.dumps(req.special_requests, ensure_ascii=False),
                        option.subtotal,
                        option.discount.model_dump_json() if option.discount else None,
                        option.total,
                        effective_req.quote_id,
                        effective_req.option_id,
                        effective_req.idempotency_key,
                        fingerprint,
                        ctx.protocol,
                        ctx.session_id,
                        ctx.agent_name,
                        "PENDING_PAYMENT",
                        "UNPAID",
                        token,
                        hold,
                        tx_now_str,
                    ),
                )
                created = conn.execute(
                    "SELECT * FROM reservations WHERE order_id=?", (order_id,)
                ).fetchone()

        if released_in_tx > 0:
            self.telemetry.broker.publish("holds_expired", {"count": released_in_tx})

        if expired_query_json is not None:
            fresh = self._compute_quote(QuoteRequest.model_validate_json(expired_query_json))
            raise HotelError(
                ErrorCode.QUOTE_EXPIRED,
                "报价已过期。",
                "请确认新报价后下单。",
                {"new_quote": fresh.model_dump(mode="json")},
            )

        assert created is not None
        return self._card(created)

    @staticmethod
    def _idempotent(
        conn: sqlite3.Connection,
        req: CreateReservationRequest,
        phone: str,
        fingerprint: str,
        cutoff: str,
    ) -> sqlite3.Row | None:
        if req.idempotency_key:
            row = conn.execute(
                "SELECT * FROM reservations WHERE idempotency_key=? AND created_at>=?",
                (req.idempotency_key, cutoff),
            ).fetchone()
            if row:
                stored_fp = row["request_fingerprint"]
                same_phone = hmac.compare_digest(str(row["guest_phone"]), phone)
                same_fp = (stored_fp == fingerprint) if stored_fp else same_phone
                if not (same_phone and same_fp):
                    raise HotelError(
                        ErrorCode.INVALID_PARAM,
                        "幂等键已被其他预订请求使用。",
                        "请更换新的 Idempotency-Key 后重试。",
                    )
                return row
        if req.quote_id and req.option_id:
            return conn.execute(
                "SELECT * FROM reservations "
                "WHERE quote_id=? AND option_id=? AND guest_phone=? AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1",
                (req.quote_id, req.option_id, phone, cutoff),
            ).fetchone()
        return None

    def _card(self, row: sqlite3.Row) -> ReservationCard:
        return ReservationCard(
            order_id=row["order_id"],
            hotel_name=HOTEL_NAME,
            check_in=row["check_in"],
            check_out=row["check_out"],
            nights=row["nights"],
            assigned_rooms=json.loads(row["assigned_rooms_json"]),
            adults=row["adults"],
            children=row["children"],
            guest_name=row["guest_name"],
            guest_phone_masked=mask_phone(row["guest_phone"]),
            special_requests=json.loads(row["special_requests_json"]),
            subtotal=row["subtotal"],
            discount_applied=json.loads(row["discount_json"]) if row["discount_json"] else None,
            total_amount=row["total_amount"],
            quote_id=row["quote_id"],
            protocol_source=row["protocol_source"],
            order_status=row["order_status"],
            payment_status=row["payment_status"],
            hold_expires_at=row["hold_expires_at"],
            payment_url=f"{self.public_base_url}/pay/{row['order_id']}?t={row['pay_token']}"
            if row["order_status"] == "PENDING_PAYMENT"
            else None,
            created_at=row["created_at"],
            paid_at=row["paid_at"],
            cancelled_at=row["cancelled_at"],
            server_date=self.clock.today().isoformat(),
            user_action_notice="请把支付链接交给用户本人打开确认，不要代用户支付。",
            summary="订单状态：" + row["order_status"],
        )

    def query_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> ReservationCard:
        started = pytime.monotonic()
        try:
            self.expire_holds()
            row = self._verify_phone(order_id, guest_phone)
            card = self._card(row)
            self._record_success(
                ctx,
                "manage_reservation",
                {"action": "query", "order_id": order_id},
                card.summary,
                FunnelStage.RESERVATION,
                started,
            )
            return card
        except HotelError as exc:
            self._record_error(
                ctx, "manage_reservation", {"action": "query", "order_id": order_id}, exc, started
            )
            raise

    def cancel_reservation(
        self, order_id: str, guest_phone: str, ctx: RequestContext
    ) -> CancelResult:
        started = pytime.monotonic()
        try:
            self.expire_holds()
            self._verify_phone(order_id, guest_phone)
            released_in_tx = 0
            with self.db.write_tx() as conn:
                now = self.clock.now()
                now_str = now.isoformat(timespec="seconds")
                released_in_tx = _expire_holds_in_tx(conn, now_str)
                row = conn.execute(
                    "SELECT * FROM reservations WHERE order_id=?", (order_id,)
                ).fetchone()
                assert row is not None
                if row["order_status"] not in ("PENDING_PAYMENT", "CONFIRMED"):
                    raise HotelError(
                        ErrorCode.CANCEL_NOT_ALLOWED, "订单当前不能取消。", "请检查订单状态。"
                    )
                deadline = datetime.combine(
                    date.fromisoformat(row["check_in"]) - timedelta(days=1),
                    time(18),
                    tzinfo=SHANGHAI_TZ,
                )
                if row["order_status"] == "CONFIRMED" and now >= deadline:
                    raise HotelError(
                        ErrorCode.CANCEL_NOT_ALLOWED,
                        "已过免费取消时间。",
                        "请联系酒店前台。",
                        {"front_desk_phone": HOTEL_PHONE},
                    )
                payment = "REFUNDED" if row["order_status"] == "CONFIRMED" else row["payment_status"]
                cancelled_at = now_str
                conn.execute(
                    "UPDATE reservations SET order_status='CANCELLED', payment_status=?, cancelled_at=? WHERE order_id=?",
                    (payment, cancelled_at, order_id),
                )
                released = [
                    r["room_id"]
                    for r in conn.execute(
                        "SELECT DISTINCT room_id FROM daily_room_status WHERE reservation_id=? ORDER BY room_id",
                        (order_id,),
                    ).fetchall()
                ]
                conn.execute(
                    "UPDATE daily_room_status SET status='AVAILABLE', reservation_id=NULL, held_until=NULL WHERE reservation_id=?",
                    (order_id,),
                )
            if released_in_tx > 0:
                self.telemetry.broker.publish("holds_expired", {"count": released_in_tx})
            self._record_success(
                ctx,
                "manage_reservation",
                {"action": "cancel", "order_id": order_id},
                "订单已取消，房间已释放。",
                FunnelStage.RESERVATION,
                started,
                cancelled=True,
            )
            if row["agent_session_id"] and row["agent_session_id"] != ctx.session_id:
                self.telemetry.advance_session_stage(
                    row["agent_session_id"], FunnelStage.RESERVATION, cancelled=True
                )
            return CancelResult(
                order_id=order_id,
                order_status=OrderStatus.CANCELLED,
                payment_status=PaymentStatus(payment),
                released_rooms=released,
                cancelled_at=cancelled_at,
                server_date=self.clock.today().isoformat(),
                summary="订单已取消，房间已释放。",
            )
        except HotelError as exc:
            self._record_error(
                ctx, "manage_reservation", {"action": "cancel", "order_id": order_id}, exc, started
            )
            raise

    def _verify_phone(self, order_id: str, phone: str) -> sqlite3.Row:
        now = self.clock.now()
        error: ErrorCode | None = None
        row: sqlite3.Row | None = None
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE order_id=?", (order_id,)
            ).fetchone()
            if row is None:
                error = ErrorCode.ORDER_NOT_FOUND
            else:
                lock = conn.execute(
                    "SELECT * FROM verification_locks WHERE order_id=?", (order_id,)
                ).fetchone()
                if (
                    lock
                    and lock["locked_until"]
                    and lock["locked_until"] > now.isoformat(timespec="seconds")
                ):
                    error = ErrorCode.RATE_LIMITED
                elif not hmac.compare_digest(
                    row["guest_phone"].encode(), re.sub(r"[\s-]", "", phone).encode()
                ):
                    failures = (
                        lock["failed_attempts"] if lock and not lock["locked_until"] else 0
                    ) + 1
                    until = (
                        (now + timedelta(minutes=10)).isoformat(timespec="seconds")
                        if failures >= 5
                        else None
                    )
                    conn.execute(
                        "INSERT INTO verification_locks VALUES (?, ?, ?) "
                        "ON CONFLICT(order_id) DO UPDATE SET failed_attempts=excluded.failed_attempts, "
                        "locked_until=excluded.locked_until",
                        (order_id, failures, until),
                    )
                    error = ErrorCode.VERIFICATION_FAILED
                else:
                    conn.execute("DELETE FROM verification_locks WHERE order_id=?", (order_id,))
        if error == ErrorCode.ORDER_NOT_FOUND:
            raise HotelError(error, "订单不存在。", "请检查订单号。")
        if error == ErrorCode.RATE_LIMITED:
            raise HotelError(error, "验证次数过多。", "请10分钟后重试。")
        if error:
            raise HotelError(error, "手机号验证失败。", "请核对预订手机号。")
        assert row is not None
        return row

    def get_reservation_for_payment(self, order_id: str, pay_token: str) -> ReservationCard:
        self.expire_holds()
        with self.db.read_conn() as conn:
            row = self._payment_row(conn, order_id, pay_token, allow_closed=True)
        return self._card(row)

    def confirm_payment(
        self,
        order_id: str,
        pay_token: str,
        ctx: RequestContext,
        *,
        expected_amount: int | None = None,
    ) -> PayResult:
        started = pytime.monotonic()
        released_in_tx = 0
        closed_error: HotelError | None = None
        row: sqlite3.Row | None = None

        with self.db.write_tx() as conn:
            # Re-read clock and expire holds INSIDE write_tx so crossing deadline is atomic & committed!
            now_str = self.clock.now().isoformat(timespec="seconds")
            released_in_tx = _expire_holds_in_tx(conn, now_str)
            row = self._payment_row(conn, order_id, pay_token, allow_closed=True)
            if row["order_status"] not in ("PENDING_PAYMENT", "CONFIRMED"):
                closed_error = HotelError(
                    ErrorCode.CANCEL_NOT_ALLOWED,
                    "订单已过期或已取消。",
                    "锁房已释放，请回到 AI 助手重新查询并下单。",
                )
            elif expected_amount is not None and int(row["total_amount"]) != expected_amount:
                closed_error = HotelError(
                    ErrorCode.PRICE_CHANGED,
                    "确认金额与订单应付总额不一致。",
                    "请刷新页面核对最新金额后再确认。",
                )
            elif row["order_status"] == "PENDING_PAYMENT":
                changed = conn.execute(
                    "UPDATE daily_room_status SET status='BOOKED', held_until=NULL "
                    "WHERE reservation_id=? AND status='HELD'",
                    (order_id,),
                ).rowcount
                expected = len(json.loads(row["assigned_rooms_json"])) * row["nights"]
                if changed != expected:
                    raise HotelError(ErrorCode.ROOM_TAKEN, "锁房状态已变化。", "请联系前台处理。")
                conn.execute(
                    "UPDATE reservations SET order_status='CONFIRMED', payment_status='PAID', paid_at=? "
                    "WHERE order_id=?",
                    (now_str, order_id),
                )
                row = conn.execute(
                    "SELECT * FROM reservations WHERE order_id=?", (order_id,)
                ).fetchone()
                assert row is not None

        if released_in_tx > 0:
            self.telemetry.broker.publish("holds_expired", {"count": released_in_tx})

        if closed_error is not None:
            self._record_error(ctx, "confirm_payment", {"order_id": order_id}, closed_error, started)
            raise closed_error

        assert row is not None
        self.telemetry.advance_session_stage(row["agent_session_id"], FunnelStage.PAYMENT)
        self.telemetry.advance_session_stage(row["agent_session_id"], FunnelStage.COMPLETED)
        return PayResult(
            order_id=order_id,
            order_status=row["order_status"],
            payment_status=row["payment_status"],
            paid_at=row["paid_at"],
            total_amount=row["total_amount"],
            server_date=self.clock.today().isoformat(),
            summary="支付已确认，预订成功。",
        )

    @staticmethod
    def _payment_row(
        conn: sqlite3.Connection, order_id: str, token: str, *, allow_closed: bool = False
    ) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM reservations WHERE order_id=?", (order_id,)).fetchone()
        if row is None:
            raise HotelError(ErrorCode.ORDER_NOT_FOUND, "订单不存在。", "请检查订单号。")
        if not hmac.compare_digest(row["pay_token"].encode(), token.encode()):
            raise HotelError(
                ErrorCode.VERIFICATION_FAILED, "支付链接验证失败。", "请使用订单中的支付链接。"
            )
        if not allow_closed and row["order_status"] not in ("PENDING_PAYMENT", "CONFIRMED"):
            raise HotelError(ErrorCode.CANCEL_NOT_ALLOWED, "订单已取消或过期。", "请重新预订。")
        return row

    def expire_holds(self) -> int:
        with self.db.write_tx() as conn:
            now = self.clock.now().isoformat(timespec="seconds")
            released = _expire_holds_in_tx(conn, now)
        if released > 0:
            self.telemetry.broker.publish("holds_expired", {"count": released})
        return released

    def set_room_maintenance(self, room_id: str, target_date: str, maintenance: bool) -> None:
        self.expire_holds()
        self.db.ensure_inventory_window(self.clock.today())
        with self.db.write_tx() as conn:
            cur = conn.execute(
                "UPDATE daily_room_status SET status=? WHERE room_id=? AND date=? AND status=?",
                (
                    "MAINTENANCE" if maintenance else "AVAILABLE",
                    room_id,
                    target_date,
                    "AVAILABLE" if maintenance else "MAINTENANCE",
                ),
            )
            if cur.rowcount != 1:
                raise HotelError(
                    ErrorCode.INVALID_PARAM, "房态不能修改。", "请检查房号、日期和当前房态。"
                )

    def get_room_matrix(self, target_date: str) -> list[RoomMatrixItem]:
        self.expire_holds()
        self.db.ensure_inventory_window(self.clock.today())
        try:
            target_date = date.fromisoformat(target_date.replace("/", "-")).isoformat()
        except ValueError as exc:
            raise HotelError(
                ErrorCode.INVALID_DATE, "日期格式不正确。", "请使用年-月-日格式。"
            ) from exc
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT r.*, d.status, d.daily_price, d.reservation_id, d.held_until "
                "FROM rooms r JOIN daily_room_status d ON d.room_id=r.room_id "
                "WHERE d.date=? ORDER BY r.room_id",
                (target_date,),
            ).fetchall()
        return [
            RoomMatrixItem(
                room_id=row["room_id"],
                room_type=row["room_type"],
                room_type_name=row["room_type_name"],
                floor=row["floor"],
                is_street_facing=bool(row["is_street_facing"]),
                is_non_smoking=bool(row["is_non_smoking"]),
                status=row["status"],
                daily_price=row["daily_price"],
                reservation_id=row["reservation_id"],
                held_until=row["held_until"],
                features=json.loads(row["features_json"]),
            )
            for row in rows
        ]

    def list_orders(self, limit: int = 100) -> list[ReservationCard]:
        self.expire_holds()
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM reservations ORDER BY created_at DESC, order_id DESC LIMIT ?",
                (max(0, limit),),
            ).fetchall()
        return [self._card(row) for row in rows]

    def reset_demo(self) -> dict[str, Any]:
        return self.db.reset_demo_data(self.clock.today())
