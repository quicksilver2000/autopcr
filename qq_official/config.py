from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Set


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_csv_set(value: str | None) -> Set[str]:
    if not value:
        return set()
    return {item.strip() for item in value.split(",") if item.strip()}


def _load_dotenv_file(path: Path) -> None:
    """Minimal .env loader (does not overwrite already-set environment variables)."""
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val
    except Exception:
        # Never fail startup on optional dotenv parsing errors
        pass


def load_env_files(root_dir: str | Path | None = None) -> None:
    """Load optional .env.qqbot and .env files before reading constants/config."""
    base = Path(root_dir) if root_dir else Path(__file__).resolve().parent.parent
    # Prefer .env.qqbot values over .env, while keeping real OS env vars highest priority.
    _load_dotenv_file(base / ".env.qqbot")
    _load_dotenv_file(base / ".env")


# Default QQ Official Bot V2 Gateway Intents:
# - GROUP_AND_C2C_EVENT (1 << 25): GROUP_AT_MESSAGE_CREATE, C2C_MESSAGE_CREATE, etc.
# - INTERACTION (1 << 26): INTERACTION_CREATE (menus / inline buttons)
INTENT_GROUP_AND_C2C = 1 << 25
INTENT_INTERACTION = 1 << 26
DEFAULT_INTENTS = INTENT_GROUP_AND_C2C | INTENT_INTERACTION

DEFAULT_INTERACTION_MAP: Dict[str, str] = {
    "daily": "/清日常",
    "daily_all": "/清日常所有",
    "daily_record": "/日常记录",
    "daily_report": "/日常报告",
    "config": "/配置日常",
    "gacha": "/卡池",
    "schedule": "/半月刊",
    "status": "/运行状态",
    "cron_status": "/定时状态",
    "my_account": "/我的账号",
    "jjc_hot_def": "/jjc热门防守",
    "jjc_hot_atk": "/jjc热门进攻",
    "pjjc_hot_def": "/pjjc热门防守",
    "pjjc_hot_atk": "/pjjc热门进攻",
    "help": "/帮助",
    "menu": "/帮助",
}


@dataclass
class QQBotConfig:
    app_id: str
    client_secret: str
    api_base: str = "https://api.bot.qq.com"
    auth_url: str = "https://bots.qq.com/app/getAppAccessToken"
    intents: int = DEFAULT_INTENTS
    public_url: str = ""
    allow_text_url: bool = False
    enable_jjc: bool = True
    jjc_simulator_url: str = "http://localhost:8080"
    admin_openids: Set[str] = field(default_factory=set)
    superuser_openids: Set[str] = field(default_factory=set)
    interaction_map: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_INTERACTION_MAP))
    data_dir: Path = field(default_factory=lambda: Path("cache") / "qq_official")
    max_direct_upload_bytes: int = 4_800_000
    media_ttl_seconds: int = 300
    excel_ttl_seconds: int = 600
    prefer_file_data_upload: bool = True
    sync_menu_panel: bool = True

    @property
    def daily_login_url(self) -> str:
        if not self.public_url:
            return ""
        return f"{self.public_url.rstrip('/')}/daily/login"

    def build_daily_url(self, path: str) -> str:
        if not self.public_url:
            return path
        cleaned = path.lstrip("/")
        if not cleaned.startswith("daily/"):
            cleaned = f"daily/{cleaned}"
        return f"{self.public_url.rstrip('/')}/{cleaned}"

    def build_media_url(self, token: str, filename: str = "") -> str:
        if not self.public_url:
            return ""
        base = f"{self.public_url.rstrip('/')}/qqbot/media/{token}"
        if filename:
            from urllib.parse import quote
            return f"{base}/{quote(filename)}"
        return base

    def build_bind_url(self, token: str) -> str:
        if not self.public_url:
            return ""
        return f"{self.public_url.rstrip('/')}/qqbot/bind/{token}"

    @classmethod
    def from_env(cls, cache_dir: str | Path | None = None) -> "QQBotConfig":
        app_id = os.getenv("QQBOT_APPID", "").strip()
        client_secret = os.getenv("QQBOT_SECRET", "").strip()

        sandbox = _parse_bool(os.getenv("QQBOT_SANDBOX"), default=False)
        default_api_base = "https://sandbox.api.bot.qq.com" if sandbox else "https://api.bot.qq.com"
        api_base = os.getenv("QQBOT_API_BASE", default_api_base).strip().rstrip("/")
        auth_url = os.getenv("QQBOT_AUTH_URL", "https://bots.qq.com/app/getAppAccessToken").strip()

        intents_raw = os.getenv("QQBOT_INTENTS", "").strip()
        if intents_raw:
            intents = int(intents_raw, 0)
        else:
            intents = DEFAULT_INTENTS

        public_url = os.getenv("QQBOT_PUBLIC_URL", "").strip().rstrip("/")
        if not public_url:
            pub_addr = os.getenv("AUTOPCR_PUBLIC_ADDRESS", "").strip().rstrip("/")
            if pub_addr:
                if pub_addr.startswith(("http://", "https://")):
                    public_url = pub_addr
                else:
                    use_https = _parse_bool(os.getenv("AUTOPCR_USE_HTTPS"), default=True)
                    scheme = "https" if use_https else "http"
                    public_url = f"{scheme}://{pub_addr}"

        interaction_map = dict(DEFAULT_INTERACTION_MAP)
        custom_map_raw = os.getenv("QQBOT_INTERACTION_MAP", "").strip()
        if custom_map_raw:
            try:
                parsed = json.loads(custom_map_raw)
                if isinstance(parsed, dict):
                    interaction_map.update({str(k): str(v) for k, v in parsed.items()})
            except Exception:
                pass

        root_cache = Path(cache_dir) if cache_dir else Path(__file__).resolve().parent.parent / "cache"
        data_dir = Path(os.getenv("QQBOT_DATA_DIR", str(root_cache / "qq_official")))

        return cls(
            app_id=app_id,
            client_secret=client_secret,
            api_base=api_base,
            auth_url=auth_url,
            intents=intents,
            public_url=public_url,
            allow_text_url=_parse_bool(os.getenv("QQBOT_ALLOW_TEXT_URL"), default=False),
            enable_jjc=_parse_bool(os.getenv("QQBOT_ENABLE_JJC"), default=True),
            jjc_simulator_url=os.getenv("AUTOPCR_JJC_SIMULATOR_URL", "http://localhost:8080").strip(),
            admin_openids=_parse_csv_set(os.getenv("QQBOT_ADMIN_OPENIDS")),
            superuser_openids=_parse_csv_set(os.getenv("QQBOT_SUPERUSER_OPENIDS")),
            interaction_map=interaction_map,
            data_dir=data_dir,
            prefer_file_data_upload=_parse_bool(os.getenv("QQBOT_PREFER_FILE_DATA"), default=True),
            sync_menu_panel=_parse_bool(os.getenv("QQBOT_SYNC_MENU_PANEL"), default=True),
        )
