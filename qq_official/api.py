from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import Any, Dict, Optional

import aiohttp

from .config import QQBotConfig

logger = logging.getLogger("qq_official.api")


class QQAPIError(RuntimeError):
    def __init__(self, message: str, status: int = 0, code: int = 0, body: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body


class QQOfficialAPIClient:
    """Async QQ Official Bot OpenAPI V2 client built purely on aiohttp."""

    def __init__(self, config: QQBotConfig):
        self.config = config
        self._session: Optional[aiohttp.ClientSession] = None
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def get_access_token(self, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at - 120:
            return self._token

        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._token and now < self._token_expires_at - 120:
                return self._token

            if not self.config.app_id or not self.config.client_secret:
                raise QQAPIError("未配置 QQBOT_APPID 或 QQBOT_SECRET")

            session = await self._ensure_session()
            payload = {
                "appId": self.config.app_id,
                "clientSecret": self.config.client_secret,
            }
            async with session.post(self.config.auth_url, json=payload) as resp:
                text = await resp.text()
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    raise QQAPIError(f"获取 AccessToken 失败 (HTTP {resp.status}): {text}", status=resp.status)

                token = data.get("access_token")
                if not token:
                    code = int(data.get("code", 0) or 0)
                    msg = data.get("message") or data.get("msg") or text
                    raise QQAPIError(
                        f"获取 AccessToken 失败 (HTTP {resp.status}, code={code}): {msg}",
                        status=resp.status,
                        code=code,
                        body=data,
                    )

                expires_in = int(data.get("expires_in", 7200) or 7200)
                self._token = str(token)
                self._token_expires_at = time.monotonic() + max(expires_in, 180)
                logger.info("QQBot AccessToken refreshed, expires_in=%ss", expires_in)
                return self._token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        retry_auth: bool = True,
        timeout_seconds: float = 30.0,
    ) -> Any:
        token = await self.get_access_token()
        session = await self._ensure_session()
        url = f"{self.config.api_base}{path}"
        headers = {
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with session.request(method, url, json=json_body, headers=headers, timeout=timeout) as resp:
            if resp.status == 401 and retry_auth:
                logger.warning("QQBot API 401 on %s %s, refreshing token and retrying", method, path)
                await self.get_access_token(force_refresh=True)
                return await self._request(
                    method,
                    path,
                    json_body=json_body,
                    retry_auth=False,
                    timeout_seconds=timeout_seconds,
                )

            raw_text = await resp.text()
            if resp.status == 204 or not raw_text.strip():
                if 200 <= resp.status < 300:
                    return {}
                raise QQAPIError(f"QQ API error HTTP {resp.status}", status=resp.status)

            try:
                data = await resp.json(content_type=None)
            except Exception:
                if 200 <= resp.status < 300:
                    return {"raw": raw_text}
                raise QQAPIError(
                    f"QQ API error HTTP {resp.status}: {raw_text}",
                    status=resp.status,
                    body=raw_text,
                )

            if resp.status >= 400:
                code = int(data.get("code", 0) or 0) if isinstance(data, dict) else 0
                err_msg = data.get("message", raw_text) if isinstance(data, dict) else raw_text
                raise QQAPIError(
                    f"QQ API {method} {path} failed (HTTP {resp.status}, code={code}): {err_msg}",
                    status=resp.status,
                    code=code,
                    body=data,
                )
            return data

    async def get_gateway(self) -> str:
        data = await self._request("GET", "/gateway")
        ws_url = data.get("url") if isinstance(data, dict) else None
        if not ws_url:
            raise QQAPIError(f"无法获取 WebSocket 网关地址: {data}")
        return str(ws_url)

    async def ack_interaction(self, interaction_id: str, code: int = 0) -> None:
        await self._request(
            "PUT",
            f"/interactions/{interaction_id}",
            json_body={"code": code},
            timeout_seconds=5.0,
        )

    async def upload_media(
        self,
        scene: str,
        target_openid: str,
        *,
        file_type: int = 1,
        file_data: Optional[bytes] = None,
        url: Optional[str] = None,
        file_name: Optional[str] = None,
        srv_send_msg: bool = False,
    ) -> Dict[str, Any]:
        if scene == "group":
            path = f"/v2/groups/{target_openid}/files"
        elif scene == "c2c":
            path = f"/v2/users/{target_openid}/files"
        else:
            raise ValueError(f"Unsupported scene: {scene}")

        body: Dict[str, Any] = {
            "file_type": file_type,
            "srv_send_msg": srv_send_msg,
        }
        if file_data is not None:
            body["file_data"] = base64.b64encode(file_data).decode("ascii")
            if file_name:
                body["file_name"] = file_name
        elif url is not None:
            body["url"] = url
            if file_name:
                body["file_name"] = file_name
        else:
            raise ValueError("upload_media requires either file_data or url")

        return await self._request("POST", path, json_body=body, timeout_seconds=45.0)

    async def send_message(
        self,
        scene: str,
        target_openid: str,
        *,
        content: str = "",
        msg_type: int = 0,
        media: Optional[Dict[str, Any]] = None,
        msg_id: Optional[str] = None,
        event_id: Optional[str] = None,
        msg_seq: int = 1,
    ) -> Dict[str, Any]:
        if scene == "group":
            path = f"/v2/groups/{target_openid}/messages"
        elif scene == "c2c":
            path = f"/v2/users/{target_openid}/messages"
        else:
            raise ValueError(f"Unsupported scene: {scene}")

        body: Dict[str, Any] = {
            "msg_type": msg_type,
            "msg_seq": msg_seq,
        }
        if content:
            body["content"] = content
        elif msg_type == 0:
            body["content"] = " "

        if media is not None:
            body["media"] = media
        if msg_id:
            body["msg_id"] = msg_id
        elif event_id:
            body["event_id"] = event_id

        return await self._request("POST", path, json_body=body, timeout_seconds=30.0)

    # ------------------------------------------------------------------
    # Custom Menu (/v2/menu) & Command Panels (/v2/panels)
    # ------------------------------------------------------------------

    async def get_menu(self) -> Dict[str, Any]:
        return await self._request("GET", "/v2/menu", timeout_seconds=15.0)

    async def put_menu(self, menu: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request("PUT", "/v2/menu", json_body={"menu": menu}, timeout_seconds=15.0)

    async def list_panels(self, scope: str, limit: int = 50) -> Dict[str, Any]:
        return await self._request("GET", f"/v2/panels?scope={scope}&limit={limit}", timeout_seconds=15.0)

    async def create_panel(
        self,
        scope: str,
        panel: Dict[str, Any],
        *,
        target_type: str = "all",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "scope": scope,
            "target_type": target_type,
            "panel": panel,
        }
        return await self._request("POST", "/v2/panels", json_body=body, timeout_seconds=15.0)

    async def update_panel(self, panel_id: str, panel: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request(
            "PUT",
            f"/v2/panels/{panel_id}",
            json_body={"panel": panel},
            timeout_seconds=15.0,
        )
