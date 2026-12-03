from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp

from .api import QQAPIError, QQOfficialAPIClient
from .config import QQBotConfig

logger = logging.getLogger("qq_official.ws")

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# Fatal close codes that should NOT spin-loop rapidly
FATAL_CLOSE_CODES = {
    4004: "鉴权失败，请检查 QQBOT_APPID / QQBOT_SECRET 或开放平台 IP 白名单",
    4010: "无效的 Shard 参数",
    4011: "需要更多分片",
    4012: "无效的 Gateway 版本",
    4013: "无效的 Intents",
    4014: "Intents 权限未开通（请确认开放平台已开启群聊/单聊能力）",
    4914: "机器人已下架，仅可在沙箱环境连接（或检查 QQBOT_SANDBOX 配置）",
    4915: "机器人已被封禁",
}


EventHandler = Callable[[str, Dict[str, Any]], Awaitable[None]]


class QQBotWebSocketClient:
    """Native aiohttp WebSocket client for QQ Official Bot V2 Gateway."""

    def __init__(
        self,
        config: QQBotConfig,
        api: QQOfficialAPIClient,
        on_event: EventHandler,
    ):
        self.config = config
        self.api = api
        self.on_event = on_event

        self._stop_event = asyncio.Event()
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._ws_session: Optional[aiohttp.ClientSession] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._background_tasks: set[asyncio.Task] = set()

        self.session_id: Optional[str] = None
        self.last_seq: Optional[int] = None
        self.bot_user: Dict[str, Any] = {}
        self.connected: bool = False
        self.started_at: float = time.time()
        self.last_heartbeat_ack: float = 0.0
        self.last_error: str = ""

    def status_snapshot(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "session_id": bool(self.session_id),
            "last_seq": self.last_seq,
            "bot_username": self.bot_user.get("username", ""),
            "uptime_seconds": int(time.time() - self.started_at),
            "last_heartbeat_ack": self.last_heartbeat_ack,
            "last_error": self.last_error,
        }

    async def stop(self) -> None:
        self._stop_event.set()
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._ws_session and not self._ws_session.closed:
            await self._ws_session.close()
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        self.connected = False

    def _spawn_event(self, event_type: str, data: Dict[str, Any]) -> None:
        async def _runner():
            try:
                await self.on_event(event_type, data)
            except Exception:
                logger.exception("Unhandled error in QQBot event handler (%s)", event_type)

        task = asyncio.create_task(_runner())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_json(self, ws: aiohttp.ClientWebSocketResponse, payload: Dict[str, Any]) -> None:
        if not ws.closed:
            await ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse, interval_ms: int) -> None:
        interval = max(interval_ms / 1000.0, 5.0)
        try:
            while not self._stop_event.is_set() and not ws.closed:
                await asyncio.sleep(interval)
                if ws.closed or self._stop_event.is_set():
                    break
                await self._send_json(ws, {"op": OP_HEARTBEAT, "d": self.last_seq})
                logger.debug("Sent WS heartbeat (seq=%s)", self.last_seq)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("WS heartbeat loop crashed")

    async def _identify_or_resume(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        token = await self.api.get_access_token()
        auth_token = f"QQBot {token}"
        if self.session_id and self.last_seq is not None:
            logger.info("Resuming QQBot WS session %s at seq=%s", self.session_id, self.last_seq)
            await self._send_json(
                ws,
                {
                    "op": OP_RESUME,
                    "d": {
                        "token": auth_token,
                        "session_id": self.session_id,
                        "seq": self.last_seq,
                    },
                },
            )
        else:
            logger.info("Identifying QQBot WS session with intents=%s", self.config.intents)
            await self._send_json(
                ws,
                {
                    "op": OP_IDENTIFY,
                    "d": {
                        "token": auth_token,
                        "intents": self.config.intents,
                        "shard": [0, 1],
                        "properties": {
                            "$os": platform.system().lower() or "linux",
                            "$browser": "autopcr-qq-official",
                            "$device": "autopcr-qq-official",
                        },
                    },
                },
            )

    async def _run_once(self) -> float:
        """Run one WS session. Returns recommended backoff seconds before reconnect."""
        ws_url = await self.api.get_gateway()
        logger.info("Connecting to QQBot WebSocket gateway: %s", ws_url)

        if self._ws_session is None or self._ws_session.closed:
            self._ws_session = aiohttp.ClientSession()

        async with self._ws_session.ws_connect(ws_url, heartbeat=None, autoping=True) as ws:
            self._ws = ws
            self.last_error = ""
            try:
                async for msg in ws:
                    if self._stop_event.is_set():
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(msg.data)
                        op = payload.get("op")
                        seq = payload.get("s")
                        if seq is not None:
                            self.last_seq = int(seq)

                        if op == OP_HELLO:
                            interval_ms = int((payload.get("d") or {}).get("heartbeat_interval", 30000))
                            if self._heartbeat_task and not self._heartbeat_task.done():
                                self._heartbeat_task.cancel()
                            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws, interval_ms))
                            await self._identify_or_resume(ws)

                        elif op == OP_HEARTBEAT_ACK:
                            self.last_heartbeat_ack = time.time()

                        elif op == OP_DISPATCH:
                            event_type = str(payload.get("t") or "")
                            event_data = payload.get("d") or {}
                            if event_type == "READY":
                                self.session_id = event_data.get("session_id")
                                self.bot_user = event_data.get("user") or {}
                                self.connected = True
                                logger.info(
                                    "QQBot READY: user=%s session_id=%s",
                                    self.bot_user.get("username"),
                                    self.session_id,
                                )
                            elif event_type == "RESUMED":
                                self.connected = True
                                logger.info("QQBot session RESUMED")
                            else:
                                self._spawn_event(event_type, event_data)

                        elif op == OP_RECONNECT:
                            logger.warning("QQBot gateway requested RECONNECT (op=7)")
                            return 2.0

                        elif op == OP_INVALID_SESSION:
                            can_resume = bool(payload.get("d"))
                            logger.warning("QQBot INVALID_SESSION (op=9, resumable=%s)", can_resume)
                            if not can_resume:
                                self.session_id = None
                                self.last_seq = None
                                await self.api.get_access_token(force_refresh=True)
                            return 3.0

                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                        break
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise RuntimeError(f"WS error: {ws.exception()}")
            finally:
                self.connected = False
                if self._heartbeat_task and not self._heartbeat_task.done():
                    self._heartbeat_task.cancel()
                    self._heartbeat_task = None

            close_code = ws.close_code
            if close_code in FATAL_CLOSE_CODES:
                reason = FATAL_CLOSE_CODES[close_code]
                self.last_error = f"WS closed ({close_code}): {reason}"
                logger.error(self.last_error)
                self.session_id = None
                self.last_seq = None
                return 30.0
            if close_code in (4006, 4007, 4009):
                logger.warning("WS close_code=%s, clearing session state before reconnect", close_code)
                self.session_id = None
                self.last_seq = None
                return 2.0
            logger.warning("QQBot WS closed with code=%s, reconnecting...", close_code)
            return 3.0

    async def run_forever(self) -> None:
        if not self.config.app_id or not self.config.client_secret:
            self.last_error = "未配置 QQBOT_APPID / QQBOT_SECRET，QQ官方机器人未启动"
            logger.warning(self.last_error)
            return

        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                recommended = await self._run_once()
                backoff = recommended
            except QQAPIError as exc:
                self.last_error = str(exc)
                logger.error("QQBot API error during WS connect: %s", exc)
                backoff = min(backoff * 2, 60.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.last_error = str(exc)
                logger.exception("QQBot WS loop error: %s", exc)
                backoff = min(backoff * 2, 60.0)

            if self._stop_event.is_set():
                break
            logger.info("Reconnecting QQBot WebSocket in %.1fs...", backoff)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
