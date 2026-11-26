"""Observability store: AgentSession funnel tracking, masked CallLog, thread-safe SSE & export."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
import threading
from collections.abc import AsyncIterator
from typing import Any

from app.clock import Clock
from app.domain.contracts import FUNNEL_ORDER, FunnelStage, RequestContext, mask_phone
from app.domain.db import Database

# Matches contiguous (13800138000) and spaced/hyphenated (138-0013-8000 / 138 0013 8000) CN mobile numbers
PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d[\s-]?\d{4}[\s-]?\d{4})(?!\d)")
SENSITIVE_KEY_TOKENS = ("phone", "pay_token", "admin_token", "api_key", "secret")


def redact_phones(value: Any, *, key_hint: str = "") -> Any:
    lower_key = key_hint.lower()
    if isinstance(value, str):
        if any(tok in lower_key for tok in ("pay_token", "admin_token", "api_key", "secret")):
            return "***REDACTED***"
        if "phone" in lower_key:
            return mask_phone(value)
        return PHONE_RE.sub(lambda m: mask_phone(m.group(1)), value)
    if isinstance(value, dict):
        return {k: redact_phones(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_phones(v, key_hint=key_hint) for v in value]
    return value


def _safe_csv_cell(value: Any) -> str:
    text = str(value if value is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _safe_md_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def resolve_fallback_session_id(ip: str, user_agent: str, clock: Clock) -> str:
    now = clock.now()
    bucket = int(now.timestamp()) // 1800  # 30-minute window
    raw = f"{ip}|{user_agent}|{bucket}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"auto-{digest}"


class EventBroker:
    """Thread-safe in-memory pub/sub pushing live updates onto each subscriber's event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()

    def register(
        self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        with self._lock:
            self._subscribers.add((loop, queue))

    def unregister(
        self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        with self._lock:
            self._subscribers.discard((loop, queue))

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        message = {"type": event_type, "payload": payload or {}}
        with self._lock:
            targets = list(self._subscribers)
        for loop, queue in targets:
            if loop.is_closed():
                continue

            def _put(q: asyncio.Queue[dict[str, Any]] = queue) -> None:
                try:
                    q.put_nowait(message)
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.register(loop, queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self.unregister(loop, queue)


def _parse_visited(raw: Any, fallback_stage: str | None = None) -> set[str]:
    visited: set[str] = set()
    if isinstance(raw, str) and raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                visited.update(str(x) for x in loaded)
        except json.JSONDecodeError:
            pass
    if not visited and fallback_stage:
        visited.add(fallback_stage)
    return visited


class ObservabilityStore:
    def __init__(self, db: Database, clock: Clock, broker: EventBroker | None = None) -> None:
        self.db = db
        self.clock = clock
        self.broker = broker or EventBroker()

    def record_call(
        self,
        *,
        ctx: RequestContext,
        capability: str,
        request_payload: Any,
        response_summary: str,
        status: str,
        error_code: str | None,
        latency_ms: int,
        funnel_stage: FunnelStage | None = None,
        cancelled: bool = False,
    ) -> None:
        ts = self.clock.now().isoformat(timespec="seconds")
        masked_req = json.dumps(redact_phones(request_payload), ensure_ascii=False)
        masked_summary = str(redact_phones(response_summary))
        stage = funnel_stage.value if funnel_stage else FunnelStage.DISCOVERY.value
        succeeded = error_code is None

        with self.db.write_tx() as conn:
            existing = conn.execute(
                "SELECT funnel_stage, visited_stages_json, channel_src, agent_name, client_version "
                "FROM agent_sessions WHERE session_id = ?",
                (ctx.session_id,),
            ).fetchone()

            if existing is None:
                visited = [stage] if (succeeded and funnel_stage is not None) else []
                conn.execute(
                    """
                    INSERT INTO agent_sessions (
                        session_id, agent_name, client_version, protocol, channel_src,
                        first_seen, last_seen, funnel_stage, visited_stages_json,
                        cancelled_count, error_count, call_count, human_interventions, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, '')
                    """,
                    (
                        ctx.session_id,
                        ctx.agent_name or "Unknown",
                        ctx.client_version,
                        ctx.protocol,
                        ctx.channel_src,
                        ts,
                        ts,
                        stage,
                        json.dumps(visited),
                        1 if cancelled else 0,
                        1 if error_code else 0,
                    ),
                )
            else:
                prev_stage = str(existing["funnel_stage"])
                visited_set = _parse_visited(existing["visited_stages_json"], prev_stage)
                if succeeded and funnel_stage is not None:
                    visited_set.add(stage)
                prev_rank = FUNNEL_ORDER.get(prev_stage, 1)
                new_rank = FUNNEL_ORDER.get(stage, 1)
                final_stage = (
                    stage if (succeeded and new_rank > prev_rank) else prev_stage
                )
                final_src = existing["channel_src"] or ctx.channel_src
                final_agent = (
                    ctx.agent_name
                    if ctx.agent_name and (existing["agent_name"] in (None, "", "Unknown", "MCP-Client"))
                    else existing["agent_name"]
                )
                final_ver = existing["client_version"] or ctx.client_version
                conn.execute(
                    """
                    UPDATE agent_sessions
                    SET last_seen = ?,
                        funnel_stage = ?,
                        visited_stages_json = ?,
                        channel_src = ?,
                        agent_name = ?,
                        client_version = ?,
                        cancelled_count = cancelled_count + ?,
                        error_count = error_count + ?,
                        call_count = call_count + 1
                    WHERE session_id = ?
                    """,
                    (
                        ts,
                        final_stage,
                        json.dumps(sorted(visited_set)),
                        final_src,
                        final_agent,
                        final_ver,
                        1 if cancelled else 0,
                        1 if error_code else 0,
                        ctx.session_id,
                    ),
                )

            conn.execute(
                """
                INSERT INTO call_logs (
                    ts, session_id, protocol, capability, request_json,
                    response_summary, status, error_code, latency_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    ctx.session_id,
                    ctx.protocol,
                    capability,
                    masked_req,
                    masked_summary,
                    status,
                    error_code,
                    max(0, int(latency_ms)),
                ),
            )

        self.broker.publish(
            "activity",
            {"session_id": ctx.session_id, "capability": capability, "status": status},
        )

    def advance_session_stage(
        self, session_id: str | None, stage: FunnelStage, cancelled: bool = False
    ) -> None:
        if not session_id:
            return
        ts = self.clock.now().isoformat(timespec="seconds")
        with self.db.write_tx() as conn:
            row = conn.execute(
                "SELECT funnel_stage, visited_stages_json FROM agent_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            prev_stage = str(row["funnel_stage"])
            visited_set = _parse_visited(row["visited_stages_json"], prev_stage)
            visited_set.add(stage.value)
            prev_rank = FUNNEL_ORDER.get(prev_stage, 1)
            new_rank = FUNNEL_ORDER.get(stage.value, 1)
            final_stage = stage.value if new_rank > prev_rank else prev_stage
            conn.execute(
                """
                UPDATE agent_sessions
                SET last_seen = ?,
                    funnel_stage = ?,
                    visited_stages_json = ?,
                    cancelled_count = cancelled_count + ?
                WHERE session_id = ?
                """,
                (ts, final_stage, json.dumps(sorted(visited_set)), 1 if cancelled else 0, session_id),
            )
        self.broker.publish("session_updated", {"session_id": session_id, "stage": stage.value})

    def annotate_session(
        self, session_id: str, human_interventions: int, notes: str
    ) -> bool:
        with self.db.write_tx() as conn:
            cur = conn.execute(
                "UPDATE agent_sessions SET human_interventions = ?, notes = ? WHERE session_id = ?",
                (max(0, human_interventions), notes.strip(), session_id),
            )
            updated = cur.rowcount > 0
        if updated:
            self.broker.publish("session_annotated", {"session_id": session_id})
        return updated

    def list_sessions(
        self,
        *,
        agent_name: str | None = None,
        protocol: str | None = None,
        channel_src: str | None = None,
        limit: int | None = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if agent_name:
            clauses.append("agent_name = ?")
            params.append(agent_name)
        if protocol:
            clauses.append("protocol = ?")
            params.append(protocol)
        if channel_src:
            clauses.append("channel_src = ?")
            params.append(channel_src)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM agent_sessions {where} ORDER BY last_seen DESC{limit_sql}",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_funnel(
        self,
        *,
        agent_name: str | None = None,
        protocol: str | None = None,
        channel_src: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate funnel over ALL matching sessions (no 200-row cap) using actual visited stages."""
        sessions = self.list_sessions(
            agent_name=agent_name, protocol=protocol, channel_src=channel_src, limit=None
        )
        counts = {stage.value: 0 for stage in FunnelStage}
        cancelled_sessions = 0
        total_calls = 0
        total_errors = 0
        for s in sessions:
            visited = _parse_visited(s.get("visited_stages_json"), str(s["funnel_stage"]))
            for stage in FunnelStage:
                if stage.value in visited:
                    counts[stage.value] += 1
            if int(s["cancelled_count"]) > 0:
                cancelled_sessions += 1
            total_calls += int(s["call_count"])
            total_errors += int(s["error_count"])
        return {
            "total_sessions": len(sessions),
            "stages": counts,
            "cancelled_sessions": cancelled_sessions,
            "total_calls": total_calls,
            "total_errors": total_errors,
            "error_rate": round(total_errors / total_calls, 4) if total_calls else 0.0,
        }

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        with self.db.read_conn() as conn:
            sess = conn.execute(
                "SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if sess is None:
                return None
            logs = conn.execute(
                "SELECT * FROM call_logs WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            messages = conn.execute(
                "SELECT role, content, created_at FROM concierge_messages "
                "WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return {
            "session": dict(sess),
            "logs": [dict(r) for r in logs],
            "concierge_messages": [dict(m) for m in messages],
        }

    def export_report_csv(self) -> str:
        sessions = self.list_sessions(limit=None)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "session_id",
                "agent_name",
                "protocol",
                "channel_src",
                "funnel_stage",
                "call_count",
                "error_count",
                "cancelled_count",
                "human_interventions",
                "first_seen",
                "last_seen",
                "notes",
            ]
        )
        for s in sessions:
            writer.writerow(
                [
                    _safe_csv_cell(s["session_id"]),
                    _safe_csv_cell(s["agent_name"]),
                    _safe_csv_cell(s["protocol"]),
                    _safe_csv_cell(s["channel_src"] or ""),
                    _safe_csv_cell(s["funnel_stage"]),
                    s["call_count"],
                    s["error_count"],
                    s["cancelled_count"],
                    s["human_interventions"],
                    s["first_seen"],
                    s["last_seen"],
                    _safe_csv_cell(s["notes"]),
                ]
            )
        return buf.getvalue()

    def export_report_markdown(self) -> str:
        funnel = self.get_funnel()
        sessions = self.list_sessions(limit=None)
        lines = [
            f"# 云栖精品设计酒店 Agent 接入验证报告（{self.clock.now().strftime('%Y-%m-%d %H:%M')}）",
            "",
            "## 漏斗概览",
            f"- 总接入会话：{funnel['total_sessions']}",
            f"- 发现：{funnel['stages']['DISCOVERY']} ｜ 咨询：{funnel['stages']['INQUIRY']} ｜ 报价：{funnel['stages']['QUOTE']} ｜ 下单：{funnel['stages']['RESERVATION']} ｜ 支付确认：{funnel['stages']['PAYMENT']} ｜ 完成：{funnel['stages']['COMPLETED']}",
            f"- 含取消会话：{funnel['cancelled_sessions']} ｜ 总调用：{funnel['total_calls']} ｜ 出错：{funnel['total_errors']}（出错率 {funnel['error_rate']*100:.1f}%）",
            "",
            "## 会话明细",
            "| 会话 ID | 接入方 | 协议 | 渠道 | 当前阶段 | 调用/出错 | 人工介入 | 备注 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for s in sessions:
            lines.append(
                f"| {_safe_md_cell(s['session_id'])} | {_safe_md_cell(s['agent_name'])} | "
                f"{_safe_md_cell(s['protocol'])} | {_safe_md_cell(s['channel_src'] or '-')} | "
                f"{_safe_md_cell(s['funnel_stage'])} | {s['call_count']}/{s['error_count']} | "
                f"{s['human_interventions']} | {_safe_md_cell(s['notes'] or '-')} |"
            )
        return "\n".join(lines) + "\n"
