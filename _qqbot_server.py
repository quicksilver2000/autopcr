"""Standalone entrypoint: AutoPCR HTTP Server + Cron + QQ Official Bot (WebSocket).

Run:
    python3 _qqbot_server.py

Zero upstream files are modified by this plugin; all QQ Official Bot code lives
in qq_official/ and this entrypoint.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

# 1. Load .env.qqbot / .env BEFORE importing autopcr.constants so env vars take effect
ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from qq_official.config import QQBotConfig, load_env_files

load_env_files(ROOT_DIR)

# 2. Import core/apiclient before db/database to avoid upstream circular imports
from autopcr.core import apiclient as _apiclient  # noqa: F401, E402
from autopcr.constants import CACHE_DIR, SERVER_HOST, SERVER_PORT  # noqa: E402
from autopcr.db.dbstart import db_start  # noqa: E402
from autopcr.http_server.httpserver import HttpServer  # noqa: E402
from autopcr.module.crons import queue_crons  # noqa: E402
from autopcr.util.logger import instance as autopcr_logger  # noqa: E402

from qq_official.api import QQOfficialAPIClient  # noqa: E402
from qq_official.commands import QQCommandRouter  # noqa: E402
from qq_official.media import TempMediaStore, create_qqbot_blueprint  # noqa: E402
from qq_official.panel_sync import sync_menu_and_panels  # noqa: E402
from qq_official.storage import BindingStore  # noqa: E402
from qq_official.ws_client import QQBotWebSocketClient  # noqa: E402


def _configure_logging() -> None:
    qq_logger = logging.getLogger("qq_official")
    qq_logger.setLevel(logging.INFO)
    if not qq_logger.handlers:
        for handler in autopcr_logger.handlers:
            qq_logger.addHandler(handler)
        if not qq_logger.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            qq_logger.addHandler(stream_handler)


def build_application():
    _configure_logging()
    config = QQBotConfig.from_env(cache_dir=CACHE_DIR)
    storage = BindingStore(config.data_dir)
    media_store = TempMediaStore()
    api_client = QQOfficialAPIClient(config)
    router = QQCommandRouter(config, api_client, storage, media_store)
    ws_client = QQBotWebSocketClient(config, api_client, router.handle_gateway_event)

    server = HttpServer(host=SERVER_HOST, port=SERVER_PORT)
    qqbot_bp = create_qqbot_blueprint(
        media_store,
        status_provider=ws_client.status_snapshot,
        storage=storage,
        config=config,
    )
    server.quart.register_blueprint(qqbot_bp)

    runtime_tasks: list[asyncio.Task] = []

    @server.quart.before_serving
    async def _startup():
        logging.getLogger("qq_official").info(
            "Starting AutoPCR + QQ Official Bot (public_url=%s, jjc=%s)",
            config.public_url or "(unset)",
            config.enable_jjc,
        )
        queue_crons()
        runtime_tasks.append(asyncio.create_task(db_start(), name="autopcr_db_start"))
        runtime_tasks.append(asyncio.create_task(ws_client.run_forever(), name="qqbot_ws"))
        if config.sync_menu_panel and config.app_id and config.client_secret:
            runtime_tasks.append(
                asyncio.create_task(sync_menu_and_panels(api_client, config), name="qqbot_panel_sync")
            )

    @server.quart.after_serving
    async def _shutdown():
        await ws_client.stop()
        await api_client.close()
        for task in runtime_tasks:
            if not task.done():
                task.cancel()

    return server


def main() -> None:
    server = build_application()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    server.run_forever(loop)


if __name__ == "__main__":
    main()
