from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.clock import SHANGHAI_TZ, FixedClock
from app.domain.catalog import ROOMS_CATALOG, normalize_room_type
from app.domain.contracts import RoomStatus, RoomType
from app.domain.db import Database, compute_daily_price


def test_catalog_42_rooms_exact_counts_and_pricing() -> None:
    assert len(ROOMS_CATALOG) == 42
    by_type = {t: [r for r in ROOMS_CATALOG if r.room_type == t] for t in RoomType}
    assert len(by_type[RoomType.KING]) == 20
    assert len(by_type[RoomType.TWIN]) == 16
    assert len(by_type[RoomType.SUITE]) == 6

    smoking_ids = {r.room_id for r in ROOMS_CATALOG if not r.is_non_smoking}
    assert smoking_ids == {"202", "206", "302", "306"}

    by_id = {r.room_id: r for r in ROOMS_CATALOG}
    assert by_id["201"].base_price == 580
    assert by_id["305"].base_price == 590
    assert by_id["405"].base_price == 605
    assert by_id["510"].base_price == 1205
    assert by_id["601"].base_price == 650
    assert by_id["606"].base_price == 1210

    assert normalize_room_type("雅致大床") == RoomType.KING
    assert normalize_room_type("标间") == RoomType.TWIN
    assert normalize_room_type("family") == RoomType.SUITE


def test_db_seed_presets_deterministic(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 26, 12, 0, tzinfo=SHANGHAI_TZ))
    db = Database(str(tmp_path / "test.db"))
    info = db.reset_demo_data(clock.today())
    assert info["rooms_count"] == 42

    fri = info["presets"]["tight_high_floor_king_friday"]
    sat2 = info["presets"]["sold_out_suites_saturday"]

    with db.read_conn() as conn:
        # Preset 1: only 505 available among 4F/5F quiet non-smoking KING on first Friday
        rows = conn.execute(
            "SELECT room_id, status FROM daily_room_status "
            "WHERE date = ? AND room_id IN ('403','404','405','503','504','505')",
            (fri,),
        ).fetchall()
        status_map = {r["room_id"]: r["status"] for r in rows}
        assert status_map["505"] == RoomStatus.AVAILABLE.value
        for rid in ("403", "404", "405", "503", "504"):
            assert status_map[rid] == RoomStatus.BOOKED.value

        # Preset 2: all 6 suites sold out on second Saturday
        suite_rows = conn.execute(
            "SELECT status FROM daily_room_status "
            "WHERE date = ? AND room_id IN ('410','510','603','604','605','606')",
            (sat2,),
        ).fetchall()
        assert all(r["status"] == RoomStatus.BOOKED.value for r in suite_rows)

        # Preset 3: room 208 maintenance for 3 days
        m_rows = conn.execute(
            "SELECT status FROM daily_room_status "
            "WHERE room_id = '208' AND date IN (?, ?, ?)",
            tuple(info["presets"]["maintenance_room_208_dates"]),
        ).fetchall()
        assert len(m_rows) == 3
        assert all(r["status"] == RoomStatus.MAINTENANCE.value for r in m_rows)

    # Weekend price rule check (Friday 2026-11-27, base 605 -> round(695.75) = 696)
    assert compute_daily_price(605, datetime(2026, 11, 27).date()) == 696
    assert compute_daily_price(605, datetime(2026, 11, 26).date()) == 605
