from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from app.clock import FixedClock
from app.domain.contracts import (
    CreateReservationRequest,
    ErrorCode,
    HotelError,
    QuoteRequest,
    RequestContext,
)
from app.domain.db import Database, compute_daily_price, next_weekday
from app.domain.engine import DefaultHotelEngine
from app.domain.pricing import apply_long_stay_discount
from app.domain.telemetry import ObservabilityStore

CTX = RequestContext(protocol="A2A", session_id="test")


@pytest.fixture
def env(tmp_path):
    clock = FixedClock(datetime(2026, 11, 26, 12))
    db = Database(str(tmp_path / "hotel.db"))
    db.reset_demo_data(clock.today())
    return DefaultHotelEngine(db, ObservabilityStore(db, clock), clock), clock, db


def quote(engine, day, **kwargs):
    return engine.check_availability_and_quote(
        QuoteRequest(
            check_in=day.isoformat(), check_out=(day + timedelta(days=1)).isoformat(), **kwargs
        ),
        CTX,
    )


def book(engine, q, phone="13800138000", **kwargs):
    return engine.create_reservation(
        CreateReservationRequest(
            quote_id=q.quote_id,
            option_id=q.exact_matches[0].option_id,
            guest_name="张三",
            guest_phone=phone,
            **kwargs,
        ),
        CTX,
    )


def token(card):
    assert card.payment_url
    return parse_qs(urlparse(card.payment_url).query)["t"][0]


def error(code, fn, *args, **kwargs):
    with pytest.raises(HotelError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == code
    return exc.value


def test_rooms_alias_and_pricing(env):
    engine, clock, db = env
    assert len(engine.get_room_matrix(clock.today().isoformat())) == 42
    friday = next_weekday(clock.today(), 4)
    q = engine.check_availability_and_quote(
        QuoteRequest(
            check_in=friday.strftime("%Y/%m/%d"),
            check_out=(friday + timedelta(days=2)).isoformat(),
            room_type="安静大床房",
        ),
        CTX,
    )
    assert q.exact_matches
    option = q.exact_matches[0]
    with db.read_conn() as conn:
        base = conn.execute(
            "SELECT base_price FROM rooms WHERE room_id=?", (option.rooms[0].room_id,)
        ).fetchone()[0]
    assert [n.price for n in option.rooms[0].nightly_prices] == [
        compute_daily_price(base, friday),
        compute_daily_price(base, friday + timedelta(days=1)),
    ]
    assert option.subtotal == sum(n.price for n in option.rooms[0].nightly_prices)
    exp_discount, exp_total = apply_long_stay_discount(option.subtotal, 2)
    assert option.discount and option.discount.amount == exp_discount
    assert option.total == exp_total


def test_floor_alternative_and_protected_constraints(env):
    engine, clock, _ = env
    friday = next_weekday(clock.today(), 4)
    q = engine.check_availability_and_quote(
        QuoteRequest(
            check_in=friday.isoformat(),
            check_out=(friday + timedelta(days=2)).isoformat(),
            room_type="大床",
            rooms_needed=2,
            adults=4,
            min_floor=4,
            is_street_facing=False,
            is_non_smoking=True,
        ),
        CTX,
    )
    assert not q.exact_matches
    alt = next(
        a for a in q.alternative_suggestions if {r.room_id for r in a.rooms} == {"304", "305"}
    )
    assert "floor" in alt.relaxed and "15元" in alt.explanation and alt.price_delta < 0
    old_subtotal = 4 * compute_daily_price(605, friday)
    new_subtotal = 4 * compute_daily_price(590, friday)
    _, old_total = apply_long_stay_discount(old_subtotal, 2)
    _, new_total = apply_long_stay_discount(new_subtotal, 2)
    assert alt.price_delta == new_total - old_total
    assert all(r.is_non_smoking for a in q.alternative_suggestions for r in a.rooms)
    assert all(a.max_occupancy.adults >= 4 for a in q.alternative_suggestions)
    error(ErrorCode.OCCUPANCY_EXCEEDED, quote, engine, friday, adults=5)


def test_suite_shifted_dates(env):
    engine, clock, _ = env
    saturday = next_weekday(clock.today(), 4) + timedelta(days=8)
    q = quote(engine, saturday, room_type="套房")
    assert not q.exact_matches
    assert {a.check_in for a in q.alternative_suggestions} >= {
        (saturday - timedelta(days=1)).isoformat(),
        (saturday + timedelta(days=1)).isoformat(),
    }


def test_concurrent_booking_rolls_back(env):
    engine, clock, db = env
    q = quote(engine, clock.today() + timedelta(days=3), room_type="大床")
    option = q.exact_matches[0]

    def attempt(i):
        try:
            return book(engine, q, phone=f"138{i:08d}")
        except HotelError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(attempt, range(20)))
    assert sum(r == ErrorCode.ROOM_TAKEN for r in results) == 19
    assert sum(not isinstance(r, ErrorCode) for r in results) == 1
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT status, reservation_id FROM daily_room_status WHERE room_id=? AND date=?",
            (option.rooms[0].room_id, option.check_in),
        ).fetchone()
        assert row["status"] == "HELD" and row["reservation_id"]
        assert conn.execute("SELECT count(*) FROM reservations").fetchone()[0] == 1


def test_quote_expiration_and_price_change(env):
    engine, clock, db = env
    day = clock.today() + timedelta(days=3)
    q = quote(engine, day)
    clock.advance(minutes=11)
    exc = error(ErrorCode.QUOTE_EXPIRED, book, engine, q)
    assert exc.details["new_quote"]["quote_id"] != q.quote_id
    q = quote(engine, day)
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE daily_room_status SET daily_price=daily_price+20 WHERE room_id=? AND date=?",
            (q.exact_matches[0].rooms[0].room_id, day.isoformat()),
        )
    exc = error(ErrorCode.PRICE_CHANGED, book, engine, q)
    assert exc.details["new_total"] == exc.details["old_total"] + 20


def test_hold_expiry_and_idempotency(env):
    engine, clock, db = env
    q = quote(engine, clock.today() + timedelta(days=3))
    card = book(engine, q, idempotency_key="unique")
    assert book(engine, q, idempotency_key="unique").order_id == card.order_id
    assert book(engine, q).order_id == card.order_id
    clock.advance(minutes=16)
    assert engine.query_reservation(card.order_id, "13800138000", CTX).order_status == "EXPIRED"
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT status, reservation_id FROM daily_room_status WHERE room_id=? AND date=?",
            (card.assigned_rooms[0].room_id, card.check_in),
        ).fetchone()
    assert row["status"] == "AVAILABLE" and row["reservation_id"] is None


def test_invalid_hotel_info_category_reports_supported_values(env):
    engine, _, _ = env

    exc = error(ErrorCode.INVALID_PARAM, engine.get_hotel_info, "位置", CTX)

    assert "location_transit" in exc.hint
    assert "room_types" in exc.hint
    assert "all" in exc.hint


def test_payment_and_token(env):
    engine, clock, db = env
    card = book(engine, quote(engine, clock.today() + timedelta(days=3)))
    error(ErrorCode.VERIFICATION_FAILED, engine.confirm_payment, card.order_id, "bad", CTX)
    pay = engine.confirm_payment(card.order_id, token(card), CTX)
    assert pay.order_status == "CONFIRMED" and pay.payment_status == "PAID"
    assert engine.confirm_payment(card.order_id, token(card), CTX) == pay
    with db.read_conn() as conn:
        assert (
            conn.execute(
                "SELECT status FROM daily_room_status WHERE reservation_id=?", (card.order_id,)
            ).fetchone()[0]
            == "BOOKED"
        )
        assert (
            conn.execute(
                "SELECT funnel_stage FROM agent_sessions WHERE session_id=?", (CTX.session_id,)
            ).fetchone()[0]
            == "COMPLETED"
        )


def test_phone_lock_and_cancellation_deadline(env):
    engine, clock, db = env
    day = clock.today() + timedelta(days=3)
    card = book(engine, quote(engine, day))
    engine.confirm_payment(card.order_id, token(card), CTX)
    for _ in range(5):
        error(
            ErrorCode.VERIFICATION_FAILED,
            engine.query_reservation,
            card.order_id,
            "13900139000",
            CTX,
        )
    error(ErrorCode.RATE_LIMITED, engine.query_reservation, card.order_id, "13800138000", CTX)
    clock.advance(minutes=10)
    clock.set(
        datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=17, minute=59)
    )
    result = engine.cancel_reservation(card.order_id, "13800138000", CTX)
    assert result.payment_status == "REFUNDED" and result.released_rooms
    with db.read_conn() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM daily_room_status WHERE reservation_id=?", (card.order_id,)
            ).fetchone()[0]
            == 0
        )
    day2 = clock.today() + timedelta(days=2)
    card2 = book(engine, quote(engine, day2))
    engine.confirm_payment(card2.order_id, token(card2), CTX)
    clock.set(datetime.combine(day2 - timedelta(days=1), datetime.min.time()).replace(hour=18))
    exc = error(
        ErrorCode.CANCEL_NOT_ALLOWED, engine.cancel_reservation, card2.order_id, "13800138000", CTX
    )
    assert exc.details["front_desk_phone"] == "0571-8890-2026"


def test_extra_bed_validation_and_candidate_selection(env):
    engine, clock, db = env
    day = clock.today() + timedelta(days=3)
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE daily_room_status SET status='AVAILABLE' WHERE date=?", (day.isoformat(),)
        )
    q = quote(engine, day, room_type="商务双床", adults=3)
    option = q.exact_matches[0]
    assert option.extra_bed_needed and option.extra_bed_fee_per_night == 150
    assert option.subtotal == sum(n.price for n in option.rooms[0].nightly_prices) + 150
    assert option.max_occupancy.adults == 3
    error(ErrorCode.INVALID_PARAM, quote, engine, day, room_type="不存在")
    error(ErrorCode.INVALID_PARAM, quote, engine, day, rooms_needed=6)
    error(ErrorCode.OUT_OF_BOOKING_WINDOW, quote, engine, day + timedelta(days=40))
    candidates = [o for o in q.exact_matches if o.other_candidate_room_ids]
    assert candidates
    chosen = candidates[0]
    card = engine.create_reservation(
        CreateReservationRequest(
            quote_id=q.quote_id,
            option_id=chosen.option_id,
            room_ids=[chosen.other_candidate_room_ids[0]],
            guest_name="李四",
            guest_phone="138-0013-8000",
            adults=3,
        ),
        CTX,
    )
    assert card.assigned_rooms[0].room_id == chosen.other_candidate_room_ids[0]
    assert card.guest_phone_masked == "138****8000"


def test_pending_cancel_and_maintenance(env):
    engine, clock, _ = env
    day = clock.today() + timedelta(days=3)
    card = book(engine, quote(engine, day))
    room = card.assigned_rooms[0].room_id
    error(ErrorCode.INVALID_PARAM, engine.set_room_maintenance, room, day.isoformat(), True)
    result = engine.cancel_reservation(card.order_id, "13800138000", CTX)
    assert result.payment_status == "UNPAID"
    engine.set_room_maintenance(room, day.isoformat(), True)
    assert (
        next(r for r in engine.get_room_matrix(day.isoformat()) if r.room_id == room).status
        == "MAINTENANCE"
    )
    engine.set_room_maintenance(room, day.isoformat(), False)
    assert engine.list_orders()[0].order_status == "CANCELLED"


def test_exact_half_up_rounding_and_rolling_window_and_idempotency(env):
    engine, clock, db = env

    # Blocker #5: Exact Decimal ROUND_HALF_UP (650 * 1.15 = 747.5 -> 748; 2095 * 0.90 = 1885.5 -> 1886)
    friday = next_weekday(clock.today(), 4)
    assert compute_daily_price(650, friday) == 748
    disc, total = apply_long_stay_discount(2095, 3)
    assert total == 1886 and disc == 209

    # Blocker #7: Advance 3 days, query day+30 for 14 nights -> rolling inventory window fills missing dates
    clock.advance(days=3)
    far_in = clock.today() + timedelta(days=30)
    far_out = far_in + timedelta(days=14)
    q_far = engine.check_availability_and_quote(
        QuoteRequest(check_in=far_in.isoformat(), check_out=far_out.isoformat()),
        CTX,
    )
    assert q_far.nights == 14
    with db.read_conn() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM daily_room_status WHERE date=?",
            ((far_out - timedelta(days=1)).isoformat(),),
        ).fetchone()[0]
    assert cnt == 42

    # Blocker #8: Idempotency key scoped by guest_phone + normalized fingerprint
    day = clock.today() + timedelta(days=2)
    q = quote(engine, day, room_type="KING")
    first_card = book(engine, q, phone="13800138000", idempotency_key="scoped-key-1")
    assert book(engine, q, phone="13800138000", idempotency_key="scoped-key-1").order_id == first_card.order_id
    # Same key with a different phone must NOT leak first_card!
    error(
        ErrorCode.INVALID_PARAM,
        book,
        engine,
        q,
        phone="13900139000",
        idempotency_key="scoped-key-1",
    )

    # Blocker #6: Crossing 15-minute hold expiry commits EXPIRED and releases room even on confirm_payment
    hold_card = book(engine, quote(engine, day + timedelta(days=1), room_type="KING"))
    pay_tok = token(hold_card)
    clock.advance(minutes=15, seconds=1)
    error(ErrorCode.CANCEL_NOT_ALLOWED, engine.confirm_payment, hold_card.order_id, pay_tok, CTX)
    with db.read_conn() as conn:
        st = conn.execute(
            "SELECT order_status FROM reservations WHERE order_id=?", (hold_card.order_id,)
        ).fetchone()[0]
        rm_st = conn.execute(
            "SELECT status FROM daily_room_status WHERE room_id=? AND date=?",
            (hold_card.assigned_rooms[0].room_id, hold_card.check_in),
        ).fetchone()[0]
    assert st == "EXPIRED" and rm_st == "AVAILABLE"

    # Blocker #8b: Concurrent direct booking retry with same idempotency_key on last available room
    only_day = clock.today() + timedelta(days=6)
    with db.write_tx() as conn:
        conn.execute("UPDATE daily_room_status SET status='BOOKED' WHERE date=?", (only_day.isoformat(),))
        conn.execute(
            "UPDATE daily_room_status SET status='AVAILABLE' WHERE room_id='505' AND date=?",
            (only_day.isoformat(),),
        )
    direct_req = CreateReservationRequest(
        check_in=only_day.isoformat(),
        check_out=(only_day + timedelta(days=1)).isoformat(),
        room_type="KING",
        rooms_count=1,
        guest_name="王五",
        guest_phone="13700137000",
        idempotency_key="direct-retry-505",
    )
    with ThreadPoolExecutor(max_workers=5) as pool:
        cards = list(pool.map(lambda _: engine.create_reservation(direct_req, CTX), range(5)))
    assert len({c.order_id for c in cards}) == 1


def test_legacy_upgrade_preserves_orders_and_runtime_price_changes(env):
    engine, clock, db = env
    saturday = next_weekday(clock.today(), 5)
    next_saturday = saturday + timedelta(days=7)
    historic = saturday - timedelta(days=7)
    with db.write_tx() as conn:
        conn.execute("UPDATE daily_room_status SET status='BOOKED' WHERE date=? AND room_id IN (SELECT room_id FROM rooms WHERE room_type='TWIN')", (saturday.isoformat(),))
        conn.execute(
            "UPDATE daily_room_status SET status='AVAILABLE', daily_price=747 WHERE room_id='601' AND date IN (?, ?)",
            (saturday.isoformat(), next_saturday.isoformat()),
        )
        conn.execute("INSERT INTO daily_room_status VALUES ('601', ?, 'BOOKED', 747, NULL, NULL)", (historic.isoformat(),))
    legacy_quote = quote(engine, saturday, room_type="TWIN")
    old_card = book(engine, legacy_quote)
    assert old_card.total_amount == 747 and old_card.assigned_rooms[0].room_id == "601"
    with db.write_tx() as conn:
        # The immediately preceding release had neither migration table.
        conn.execute("DROP TABLE app_migrations")
        conn.execute("DROP TABLE pending_price_upgrades")
        conn.execute("ALTER TABLE reservations DROP COLUMN request_fingerprint")
        conn.execute("ALTER TABLE agent_sessions DROP COLUMN visited_stages_json")
        before = dict(conn.execute("SELECT * FROM reservations WHERE order_id=?", (old_card.order_id,)).fetchone())
        quote_before = tuple(conn.execute("SELECT * FROM quotes WHERE quote_id=?", (legacy_quote.quote_id,)).fetchone())
    assert not db.ensure_seeded(clock.today())
    with db.read_conn() as conn:
        assert conn.execute("SELECT daily_price FROM daily_room_status WHERE room_id='601' AND date=?", (next_saturday.isoformat(),)).fetchone()[0] == 748
        assert conn.execute("SELECT daily_price FROM daily_room_status WHERE room_id='601' AND date=?", (saturday.isoformat(),)).fetchone()[0] == 747
        assert conn.execute("SELECT daily_price FROM daily_room_status WHERE room_id='601' AND date=?", (historic.isoformat(),)).fetchone()[0] == 747
        upgraded = dict(conn.execute("SELECT * FROM reservations WHERE order_id=?", (old_card.order_id,)).fetchone())
        assert all(upgraded[key] == value for key, value in before.items())
        assert tuple(conn.execute("SELECT * FROM quotes WHERE quote_id=?", (legacy_quote.quote_id,)).fetchone()) == quote_before

    # Once the old hold is released, its future inventory is corrected, while
    # deliberate later price changes survive every subsequent rolling-window call.
    engine.cancel_reservation(old_card.order_id, "13800138000", CTX)
    db.ensure_inventory_window(clock.today())
    upgraded_quote = quote(engine, saturday, room_type="TWIN")
    assert upgraded_quote.exact_matches[0].rooms[0].room_id == "601"
    assert upgraded_quote.exact_matches[0].total == 748
    assert book(engine, upgraded_quote, phone="13800138001").total_amount == 748
    with db.write_tx() as conn:
        assert conn.execute("SELECT daily_price FROM daily_room_status WHERE room_id='601' AND date=?", (saturday.isoformat(),)).fetchone()[0] == 748
        assert conn.execute("SELECT total_amount FROM reservations WHERE order_id=?", (old_card.order_id,)).fetchone()[0] == 747
        conn.execute("UPDATE daily_room_status SET daily_price=799 WHERE room_id='601' AND date=?", (next_saturday.isoformat(),))
    db.ensure_seeded(clock.today())
    db.ensure_inventory_window(clock.today())
    with db.read_conn() as conn:
        assert conn.execute("SELECT daily_price FROM daily_room_status WHERE room_id='601' AND date=?", (next_saturday.isoformat(),)).fetchone()[0] == 799


def test_midnight_quote_uses_shanghai_day(env):
    engine, clock, db = env
    clock.set(datetime(2026, 11, 26, 23, 58))
    today_day = clock.today()
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE daily_room_status SET status='AVAILABLE' WHERE room_id='505' AND date=?",
            (today_day.isoformat(),),
        )
    q_late = quote(engine, today_day, room_type="KING")
    assert q_late.exact_matches
    clock.set(datetime.fromisoformat("2026-11-26T16:02:00+00:00"))  # 00:02 in Shanghai
    error(ErrorCode.OUT_OF_BOOKING_WINDOW, book, engine, q_late)
    tomorrow = quote(engine, clock.today(), room_type="KING")
    assert book(engine, tomorrow).check_in == clock.today().isoformat()
