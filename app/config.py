from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_ADMIN_TOKEN = "yunqi-admin-demo"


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
