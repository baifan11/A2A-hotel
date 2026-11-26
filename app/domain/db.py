"""SQLite connection management, schema initialization, rolling window & deterministic demo seeding."""

from __future__ import annotations

import json
import random
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any

from app.domain.catalog import ROOMS_CATALOG
from app.domain.contracts import RoomStatus
from app.domain.pricing import compute_weekend_adjusted_price

DEMO_SEED = 20261126
INVENTORY_HORIZON_DAYS = 45  # covers 30-day check-in window + up to 14-night stay
PRICE_UPGRADE = "weekend_round_half_up_v1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rooms (
    room_id TEXT PRIMARY KEY,
    room_type TEXT NOT NULL,
    room_type_name TEXT NOT NULL,
    floor INTEGER NOT NULL,
    is_street_facing INTEGER NOT NULL,
    is_non_smoking INTEGER NOT NULL,
    base_price INTEGER NOT NULL,
    breakfast_included INTEGER NOT NULL,
    max_adults INTEGER NOT NULL,
    max_children INTEGER NOT NULL,
    extra_bed_allowed INTEGER NOT NULL,
    features_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_room_status (
    room_id TEXT NOT NULL,
    date TEXT NOT NULL,
    status TEXT NOT NULL,
    daily_price INTEGER NOT NULL,
    reservation_id TEXT,
    held_until TEXT,
    PRIMARY KEY (room_id, date),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id)
);

CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pending_price_upgrades (
    room_id TEXT NOT NULL,
    date TEXT NOT NULL,
    old_price INTEGER NOT NULL,
    new_price INTEGER NOT NULL,
    PRIMARY KEY (room_id, date)
);

CREATE INDEX IF NOT EXISTS idx_daily_status_date ON daily_room_status(date, status);
CREATE INDEX IF NOT EXISTS idx_daily_status_held ON daily_room_status(status, held_until);
CREATE INDEX IF NOT EXISTS idx_daily_status_res ON daily_room_status(reservation_id);

CREATE TABLE IF NOT EXISTS quotes (
    quote_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    query_json TEXT NOT NULL,
    options_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    order_id TEXT PRIMARY KEY,
    check_in TEXT NOT NULL,
    check_out TEXT NOT NULL,
    nights INTEGER NOT NULL,
    assigned_rooms_json TEXT NOT NULL,
    adults INTEGER NOT NULL,
    children INTEGER NOT NULL,
    guest_name TEXT NOT NULL,
    guest_phone TEXT NOT NULL,
    special_requests_json TEXT NOT NULL,
    subtotal INTEGER NOT NULL,
    discount_json TEXT,
    total_amount INTEGER NOT NULL,
    quote_id TEXT,
    option_id TEXT,
    idempotency_key TEXT UNIQUE,
    request_fingerprint TEXT,
    protocol_source TEXT NOT NULL,
    agent_session_id TEXT,
    agent_name TEXT,
    order_status TEXT NOT NULL,
    payment_status TEXT NOT NULL,
    pay_token TEXT NOT NULL,
    hold_expires_at TEXT,
    created_at TEXT NOT NULL,
    paid_at TEXT,
    cancelled_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_res_idemp_combo
    ON reservations(quote_id, option_id, guest_phone, created_at);
CREATE INDEX IF NOT EXISTS idx_res_status_hold
    ON reservations(order_status, hold_expires_at);

CREATE TABLE IF NOT EXISTS payment_challenges (
    challenge_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    total_amount INTEGER NOT NULL,
    cookie_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS verification_locks (
    order_id TEXT PRIMARY KEY,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);

CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT PRIMARY KEY,
    agent_name TEXT,
    client_version TEXT,
    protocol TEXT NOT NULL,
    channel_src TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    funnel_stage TEXT NOT NULL,
    visited_stages_json TEXT NOT NULL DEFAULT '[]',
    cancelled_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    call_count INTEGER NOT NULL DEFAULT 0,
    human_interventions INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    protocol TEXT NOT NULL,
    capability TEXT NOT NULL,
    request_json TEXT NOT NULL,
    response_summary TEXT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    latency_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_call_logs_session ON call_logs(session_id, id);

CREATE TABLE IF NOT EXISTS concierge_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_calls_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_concierge_session ON concierge_messages(session_id, id);
"""


def compute_daily_price(base_price: int, target_date: date) -> int:
    """Friday (4) and Saturday (5) nights get +15%, using exact Decimal ROUND_HALF_UP."""
    return compute_weekend_adjusted_price(base_price, target_date.weekday() in (4, 5))


def next_weekday(start: date, target_weekday: int, min_offset_days: int = 1) -> date:
    """Return the first date >= start + min_offset_days with the given weekday (0=Mon..6=Sun)."""
    cursor = start + timedelta(days=min_offset_days)
    delta = (target_weekday - cursor.weekday()) % 7
    return cursor + timedelta(days=delta)


class Database:
    """SQLite database helper with WAL mode and serialized BEGIN IMMEDIATE write transactions."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._write_lock = threading.RLock()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self._write_lock:
            conn = self.connect()
            try:
                conn.executescript(SCHEMA_SQL)
                # Lightweight schema migrations for existing SQLite files
                res_cols = {r["name"] for r in conn.execute("PRAGMA table_info(reservations)")}
                if "request_fingerprint" not in res_cols:
                    conn.execute("ALTER TABLE reservations ADD COLUMN request_fingerprint TEXT")
                sess_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_sessions)")}
                if "visited_stages_json" not in sess_cols:
                    conn.execute(
                        "ALTER TABLE agent_sessions ADD COLUMN visited_stages_json TEXT NOT NULL DEFAULT '[]'"
                    )
                    # Old databases only retained the highest stage. Rebuild
                    # stages supported by successful logs; a failed-only row's
                    # old default DISCOVERY is not evidence of discovery.
                    for session in conn.execute("SELECT session_id, funnel_stage FROM agent_sessions").fetchall():
                        visited: set[str] = set()
                        for log in conn.execute(
                            "SELECT capability FROM call_logs WHERE session_id=? AND status='success' AND error_code IS NULL",
                            (session["session_id"],),
                        ).fetchall():
                            capability = str(log["capability"])
                            if capability.startswith("discovery_"):
                                visited.add("DISCOVERY")
                            elif capability == "get_hotel_info":
                                visited.add("INQUIRY")
                            elif capability == "check_availability_and_quote":
                                visited.add("QUOTE")
                            elif capability in ("create_reservation", "manage_reservation"):
                                visited.add("RESERVATION")
                        if session["funnel_stage"] in ("PAYMENT", "COMPLETED"):
                            visited.add(str(session["funnel_stage"]))
                        conn.execute(
                            "UPDATE agent_sessions SET visited_stages_json=? WHERE session_id=?",
                            (json.dumps(sorted(visited)), session["session_id"]),
                        )
            finally:
                conn.close()

    def ensure_seeded(self, today: date) -> bool:
        """Seed demo data if rooms table is empty, and ensure rolling 45-day window is populated."""
        self.init_schema()
        with self.read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM rooms").fetchone()
            if not row or int(row["cnt"]) == 0:
                self.reset_demo_data(today)
                return True
        self._upgrade_legacy_prices(today)
        self.ensure_inventory_window(today)
        return False

    def _upgrade_legacy_prices(self, today: date) -> None:
        """Once only, correct recognizable legacy rounding without altering transactions."""
        with self.write_tx() as conn:
            if conn.execute("SELECT 1 FROM app_migrations WHERE name=?", (PRICE_UPGRADE,)).fetchone():
                return
            rows = conn.execute(
                "SELECT d.room_id, d.date, d.status, d.reservation_id, d.daily_price, r.base_price "
                "FROM daily_room_status d JOIN rooms r ON r.room_id=d.room_id WHERE d.date>=?",
                (today.isoformat(),),
            ).fetchall()
            for row in rows:
                day = date.fromisoformat(str(row["date"]))
                base = int(row["base_price"])
                old = int(round(base * 1.15)) if day.weekday() in (4, 5) else base
                new = compute_daily_price(base, day)
                if old == new or int(row["daily_price"]) != old:
                    continue
                key = (str(row["room_id"]), str(row["date"]))
                if row["status"] in ("AVAILABLE", "MAINTENANCE") and row["reservation_id"] is None:
                    conn.execute(
                        "UPDATE daily_room_status SET daily_price=? WHERE room_id=? AND date=?",
                        (new, *key),
                    )
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO pending_price_upgrades VALUES (?, ?, ?, ?)",
                        (*key, old, new),
                    )
            conn.execute("INSERT INTO app_migrations(name) VALUES (?)", (PRICE_UPGRADE,))

    def ensure_inventory_window(self, today: date, seed: int = DEMO_SEED) -> int:
        """Roll forward inventory and complete deferred upgrades only after rooms are released."""
        target_end = today + timedelta(days=INVENTORY_HORIZON_DAYS - 1)
        target_end_str = target_end.isoformat()
        today_str = today.isoformat()
        added = 0
        with self.write_tx() as conn:
            pending = conn.execute(
                "SELECT p.* FROM pending_price_upgrades p JOIN daily_room_status d "
                "ON p.room_id=d.room_id AND p.date=d.date "
                "WHERE p.date>=? AND d.status IN ('AVAILABLE', 'MAINTENANCE') AND d.reservation_id IS NULL",
                (today_str,),
            ).fetchall()
            for row in pending:
                conn.execute(
                    "UPDATE daily_room_status SET daily_price=? WHERE room_id=? AND date=? AND daily_price=?",
                    (row["new_price"], row["room_id"], row["date"], row["old_price"]),
                )
                conn.execute(
                    "DELETE FROM pending_price_upgrades WHERE room_id=? AND date=?",
                    (row["room_id"], row["date"]),
                )

            max_row = conn.execute("SELECT MAX(date) AS max_d FROM daily_room_status").fetchone()
            if max_row and max_row["max_d"] and str(max_row["max_d"]) >= target_end_str:
                return 0

            existing_dates = {
                str(r["date"])
                for r in conn.execute(
                    "SELECT DISTINCT date FROM daily_room_status WHERE date >= ?",
                    (today_str,),
                ).fetchall()
            }
            rows_to_insert: list[tuple[str, str, str, int, None, None]] = []
            for offset in range(INVENTORY_HORIZON_DAYS):
                day = today + timedelta(days=offset)
                day_str = day.isoformat()
                if day_str in existing_dates:
                    continue
                day_rng = random.Random(f"{seed}:{day_str}")
                occ_rate = 0.70 if day.weekday() in (4, 5) else 0.45
                for room in ROOMS_CATALOG:
                    price = compute_daily_price(room.base_price, day)
                    status = (
                        RoomStatus.BOOKED if day_rng.random() < occ_rate else RoomStatus.AVAILABLE
                    )
                    rows_to_insert.append((room.room_id, day_str, status.value, price, None, None))
            if rows_to_insert:
                cur = conn.executemany(
                    """
                    INSERT OR IGNORE INTO daily_room_status (
                        room_id, date, status, daily_price, reservation_id, held_until
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )
                added = cur.rowcount
        return added

    def reset_demo_data(self, today: date, seed: int = DEMO_SEED) -> dict[str, Any]:
        """Reset all tables and deterministically generate 45 days (today..today+44) + presets."""
        self.init_schema()
        rng = random.Random(seed)

        first_friday = next_weekday(today, 4, min_offset_days=1)
        first_saturday = first_friday + timedelta(days=1)
        second_saturday = first_saturday + timedelta(days=7)

        tight_king_rooms = {"403", "404", "405", "503", "504", "505"}
        tight_sold_out = {"403", "404", "405", "503", "504"}
        alt_3f_quiet_kings = {"304", "305"}
        suite_rooms = {"410", "510", "603", "604", "605", "606"}
        maint_dates = {today, today + timedelta(days=1), today + timedelta(days=2)}

        with self.write_tx() as conn:
            for tbl in (
                "call_logs",
                "agent_sessions",
                "concierge_messages",
                "verification_locks",
                "payment_challenges",
                "reservations",
                "quotes",
                "pending_price_upgrades",
                "daily_room_status",
                "rooms",
            ):
                conn.execute(f"DELETE FROM {tbl}")

            conn.executemany(
                """
                INSERT INTO rooms (
                    room_id, room_type, room_type_name, floor,
                    is_street_facing, is_non_smoking, base_price,
                    breakfast_included, max_adults, max_children,
                    extra_bed_allowed, features_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.room_id,
                        r.room_type.value,
                        r.room_type_name,
                        r.floor,
                        1 if r.is_street_facing else 0,
                        1 if r.is_non_smoking else 0,
                        r.base_price,
                        r.breakfast_included,
                        r.max_occupancy.adults,
                        r.max_occupancy.children,
                        1 if r.extra_bed_allowed else 0,
                        json.dumps(r.features, ensure_ascii=False),
                    )
                    for r in ROOMS_CATALOG
                ],
            )

            status_rows: list[tuple[str, str, str, int, None, None]] = []
            for offset in range(INVENTORY_HORIZON_DAYS):
                day = today + timedelta(days=offset)
                day_str = day.isoformat()
                is_weekend = day.weekday() in (4, 5)
                occ_rate = 0.70 if is_weekend else 0.45

                for room in ROOMS_CATALOG:
                    price = compute_daily_price(room.base_price, day)
                    booked = rng.random() < occ_rate
                    status = RoomStatus.BOOKED if booked else RoomStatus.AVAILABLE

                    # Preset 1: First Friday (+ Saturday for 2-night S2)
                    if day in (first_friday, first_saturday):
                        if room.room_id in tight_sold_out:
                            status = RoomStatus.BOOKED
                        elif room.room_id == "505":
                            status = RoomStatus.AVAILABLE
                        elif room.room_id in alt_3f_quiet_kings:
                            status = RoomStatus.AVAILABLE
                        elif room.room_id in tight_king_rooms:
                            status = RoomStatus.AVAILABLE

                    # Preset 2: Second Saturday: all 6 suites sold out; Fri/Sun open
                    if room.room_id in suite_rooms:
                        if day == second_saturday:
                            status = RoomStatus.BOOKED
                        elif day in (
                            second_saturday - timedelta(days=1),
                            second_saturday + timedelta(days=1),
                        ) and room.room_id in {"603", "604"}:
                            status = RoomStatus.AVAILABLE

                    # Preset 3: Room 208 under maintenance for today + next 2 days
                    if room.room_id == "208" and day in maint_dates:
                        status = RoomStatus.MAINTENANCE

                    status_rows.append((room.room_id, day_str, status.value, price, None, None))

            conn.executemany(
                """
                INSERT INTO daily_room_status (
                    room_id, date, status, daily_price, reservation_id, held_until
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                status_rows,
            )
            conn.execute("INSERT OR IGNORE INTO app_migrations(name) VALUES (?)", (PRICE_UPGRADE,))

        return {
            "reset_date": today.isoformat(),
            "rooms_count": len(ROOMS_CATALOG),
            "presets": {
                "tight_high_floor_king_friday": first_friday.isoformat(),
                "tight_high_floor_king_saturday": first_saturday.isoformat(),
                "sold_out_suites_saturday": second_saturday.isoformat(),
                "maintenance_room_208_dates": [d.isoformat() for d in sorted(maint_dates)],
            },
        }
