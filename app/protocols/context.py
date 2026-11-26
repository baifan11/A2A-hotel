"""Shared protocol helpers: RequestContext extraction, trusted-proxy IP, base URL & rate limiting."""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable
from urllib.parse import parse_qs, urlparse

from starlette.requests import Request

from app.clock import Clock
from app.config import Settings
from app.domain.contracts import ErrorCode, HotelError, RequestContext
from app.domain.telemetry import resolve_fallback_session_id

SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")
DEFAULT_TRUSTED_PROXIES: tuple[str, ...] = ("127.0.0.1", "::1")


def extract_client_ip(
    request: Request,
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> str:
    peer_ip = request.client.host if request.client else "127.0.0.1"
    if peer_ip in set(trusted_proxies):
        forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
        if forwarded:
            candidate = forwarded.split(",")[0].strip()
            if candidate:
                return candidate
    return peer_ip


def extract_channel_src(request: Request) -> str | None:
    src = request.query_params.get("src")
    if src and src.strip():
        return src.strip()[:32]
    referer = request.headers.get("referer")
    if referer:
        qs = parse_qs(urlparse(referer).query)
        ref_src = qs.get("src")
        if ref_src and ref_src[0].strip():
            return ref_src[0].strip()[:32]
    return None


def resolve_public_base_url(request: Request, settings: Settings) -> str:
    """Use configured PUBLIC_BASE_URL when non-local; else infer from forwarded/Host headers."""
    configured = settings.public_base_url.rstrip("/")
    if not (
        configured.startswith("http://127.0.0.1")
        or configured.startswith("http://localhost")
        or configured.startswith("http://testserver")
    ):
        return configured

    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    if proto not in ("http", "https"):
        proto = "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        host = host.split(",")[0].strip()
        if SAFE_HOST_RE.fullmatch(host):
            return f"{proto}://{host}".rstrip("/")
    return configured


def build_rest_context(
    request: Request,
    clock: Clock,
    protocol: str = "REST",
    trusted_proxies: Iterable[str] = DEFAULT_TRUSTED_PROXIES,
) -> RequestContext:
    ip = extract_client_ip(request, trusted_proxies)
    ua = request.headers.get("user-agent", "")
    agent_name = request.headers.get("x-agent-name") or _guess_agent_from_ua(ua)
    session_id = request.headers.get("x-session-id") or resolve_fallback_session_id(ip, ua, clock)
    channel_src = extract_channel_src(request)
    return RequestContext(
        protocol=protocol,
        agent_name=agent_name,
        client_version=request.headers.get("x-agent-version"),
        session_id=session_id.strip()[:128],
        channel_src=channel_src,
        ip=ip,
        request_id=str(uuid.uuid4())[:12],
    )


def _guess_agent_from_ua(user_agent: str) -> str:
    lower = user_agent.lower()
    if "workbuddy" in lower:
        return "WorkBuddy"
    if "claude" in lower:
        return "Claude"
    if "curl" in lower:
        return "curl"
    if "python-httpx" in lower or "httpx" in lower:
        return "httpx-client"
    if "mozilla" in lower:
        return "Browser"
    return user_agent[:40] if user_agent else "Unknown"


class SlidingWindowRateLimiter:
    """Thread-safe in-memory per-IP sliding window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str) -> None:
        if self.max_requests <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                raise HotelError(
                    ErrorCode.RATE_LIMITED,
                    "请求过于频繁，请稍后再试",
                    f"请等待 {self.window_seconds} 秒后重试，或减少单次对话的重复调用。",
                    details={"limit": self.max_requests, "window_seconds": self.window_seconds},
                )
            bucket.append(now)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
