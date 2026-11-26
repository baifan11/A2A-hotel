from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_ADMIN_TOKEN = "yunqi-admin-demo"


def is_local_host(host: str | None) -> bool:
    """Only explicit loopback names/addresses count as local, never hostname prefixes."""
    if not host:
        return False
    host = host.rstrip(".").lower()
    if host in ("localhost", "testserver"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_public_settings(settings: Settings) -> None:
    try:
        parsed = urlparse(settings.public_base_url)
        host, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise RuntimeError("PUBLIC_BASE_URL 格式无效。") from exc
    if (
        parsed.scheme not in ("http", "https") or not host or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise RuntimeError("PUBLIC_BASE_URL 必须是有效的 HTTP(S) 基础地址，不能包含凭据、查询串或片段。")
    local_url = is_local_host(host)
    if settings.require_public_url and (local_url or parsed.scheme != "https"):
        raise RuntimeError("REQUIRE_PUBLIC_URL=1 时，PUBLIC_BASE_URL 必须是非本机 HTTPS 地址。")
    if (settings.require_public_url or not local_url or not is_local_host(settings.host)) and (
        not settings.admin_token.strip() or settings.admin_token.strip() == DEFAULT_ADMIN_TOKEN
    ):
        raise RuntimeError("非本机地址或监听配置禁止使用空值或默认管理员口令（ADMIN_TOKEN）。")


@dataclass(frozen=True)
class Settings:
    public_base_url: str
    db_path: str
    admin_token: str
    deepseek_api_key: str | None
    deepseek_base_url: str
    deepseek_model: str
    host: str
    port: int
    timezone: str
    rate_limit_rest_per_min: int
    rate_limit_mcp_per_min: int
    rate_limit_concierge_per_hour: int
    require_public_url: bool
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")

    @property
    def public_host(self) -> str:
        parsed = urlparse(self.public_base_url)
        return parsed.hostname or "127.0.0.1"


def load_settings() -> Settings:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    raw_base = os.getenv("PUBLIC_BASE_URL", f"http://127.0.0.1:{port}").rstrip("/")
    deepseek_key = os.getenv("DEEPSEEK_API_KEY", "").strip() or None
    raw_proxies = os.getenv("TRUSTED_PROXIES", "127.0.0.1,::1")
    trusted = tuple(p.strip() for p in raw_proxies.split(",") if p.strip())
    return Settings(
        public_base_url=raw_base,
        db_path=os.getenv("DB_PATH", "yunqi_hotel.db"),
        admin_token=os.getenv("ADMIN_TOKEN", DEFAULT_ADMIN_TOKEN),
        deepseek_api_key=deepseek_key,
        deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
        deepseek_model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        host=host,
        port=port,
        timezone="Asia/Shanghai",
        rate_limit_rest_per_min=int(os.getenv("RATE_LIMIT_REST_PER_MIN", "60")),
        rate_limit_mcp_per_min=int(os.getenv("RATE_LIMIT_MCP_PER_MIN", "240")),
        rate_limit_concierge_per_hour=int(os.getenv("RATE_LIMIT_CONCIERGE_PER_HOUR", "30")),
        require_public_url=os.getenv("REQUIRE_PUBLIC_URL", "0") == "1",
        trusted_proxies=trusted,
    )
