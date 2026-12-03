from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from PIL import Image

from .api import QQAPIError, QQOfficialAPIClient
from .config import QQBotConfig
from .media import (
    TempMediaStore,
    encode_image_for_qq,
    extract_cq_images,
    format_safe_url_text,
    make_qr_image,
    stitch_images_vertical,
)
from .storage import BindingStore

logger = logging.getLogger("qq_official.context")


class ReplyAbort(Exception):
    """Control-flow exception raised by ctx.finish() to terminate command handling."""


@dataclass
class QQEventContext:
    api: QQOfficialAPIClient
    config: QQBotConfig
    storage: BindingStore
    media_store: TempMediaStore

    scene: str  # "group" or "c2c"
    user_openid: str
    group_openid: Optional[str] = None
    msg_id: Optional[str] = None
    event_id: Optional[str] = None
    raw_text: str = ""
    tokens: List[str] = field(default_factory=list)
    image_urls: List[str] = field(default_factory=list)
    author_name: str = ""
    is_interaction: bool = False

    _msg_seq: int = 0
    _seq_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def target_openid(self) -> str:
        if self.scene == "group":
            assert self.group_openid
            return self.group_openid
        return self.user_openid

    async def _next_seq(self) -> int:
        async with self._seq_lock:
            self._msg_seq += 1
            return self._msg_seq

    def bound_qid(self) -> Optional[str]:
        return self.storage.get_user_qid(self.user_openid)

    def bound_group_qid(self) -> Optional[str]:
        if not self.group_openid:
            return None
        return self.storage.get_group_qid(self.group_openid)

    async def is_super_admin(self) -> bool:
        if self.user_openid in self.config.superuser_openids:
            return True
        qid = self.bound_qid()
        if not qid:
            return False
        from autopcr.constants import SUPERUSER
        return bool(SUPERUSER) and qid == SUPERUSER

    async def is_admin(self) -> bool:
        if await self.is_super_admin():
            return True
        if self.user_openid in self.config.admin_openids:
            return True
        qid = self.bound_qid()
        if not qid:
            return False
        from autopcr.module.accountmgr import instance as usermgr
        if qid not in set(usermgr.qids()):
            return False
        try:
            async with usermgr.load(qid, readonly=True) as accmgr:
                return accmgr.is_admin()
        except Exception:
            return False

    async def reply_text(self, text: str) -> None:
        if not text:
            return
        if "[CQ:image,file=base64://" in text:
            cleaned_text, imgs = extract_cq_images(text)
            if imgs:
                combined = stitch_images_vertical(imgs)
                await self.reply_image(combined, text=cleaned_text)
                return
            text = cleaned_text
            if not text:
                return
        seq = await self._next_seq()
        try:
            await self.api.send_message(
                self.scene,
                self.target_openid,
                content=text,
                msg_type=0,
                msg_id=self.msg_id,
                event_id=self.event_id,
                msg_seq=seq,
            )
        except QQAPIError as exc:
            # If QQ blocks an embedded URL in plain text, retry once with dots neutralized.
            if not self.config.allow_text_url and ("http://" in text or "https://" in text or "url" in str(exc).lower()):
                safe = format_safe_url_text(text, self.config)
                logger.warning("QQ blocked text message (code=%s), retrying sanitized text", exc.code)
                seq2 = await self._next_seq()
                await self.api.send_message(
                    self.scene,
                    self.target_openid,
                    content=safe,
                    msg_type=0,
                    msg_id=self.msg_id,
                    event_id=self.event_id,
                    msg_seq=seq2,
                )
            else:
                raise

    async def _upload_image_bytes(self, raw: bytes, mimetype: str, filename: str) -> Dict[str, Any]:
        # Prefer base64 direct upload when under QQ's 5 MB limit
        if self.config.prefer_file_data_upload and len(raw) <= self.config.max_direct_upload_bytes:
            try:
                res = await self.api.upload_media(
                    self.scene,
                    self.target_openid,
                    file_type=1,
                    file_data=raw,
                    file_name=filename,
                    srv_send_msg=False,
                )
                if isinstance(res, dict) and res.get("file_info"):
                    return res
            except QQAPIError as exc:
                logger.warning("file_data upload failed (%s), attempting temp URL fallback", exc)

        # Fallback: host temporarily on AutoPCR's HTTPS domain for QQ servers to fetch
        if not self.config.public_url:
            raise QQAPIError("图片超过直传上限或直传失败，且未配置 QQBOT_PUBLIC_URL 作为中转地址")

        token = self.media_store.put(raw, mimetype, filename, ttl_seconds=self.config.media_ttl_seconds)
        media_url = self.config.build_media_url(token, filename)
        res = await self.api.upload_media(
            self.scene,
            self.target_openid,
            file_type=1,
            url=media_url,
            file_name=filename,
            srv_send_msg=False,
        )
        if not isinstance(res, dict) or not res.get("file_info"):
            raise QQAPIError(f"富媒体上传未返回 file_info: {res}")
        return res

    async def reply_image(self, img: Image.Image, text: str = "") -> None:
        raw, mimetype, filename = encode_image_for_qq(img, max_bytes=self.config.max_direct_upload_bytes)
        media_info = await self._upload_image_bytes(raw, mimetype, filename)
        seq = await self._next_seq()
        await self.api.send_message(
            self.scene,
            self.target_openid,
            content=text,
            msg_type=7,
            media={"file_info": media_info["file_info"]},
            msg_id=self.msg_id,
            event_id=self.event_id,
            msg_seq=seq,
        )

    async def reply_url(self, url: str, title: str, hint: str = "") -> None:
        """Send a URL safely to QQ Official Bot using a QR code image (or direct URL if allowed)."""
        if self.config.allow_text_url:
            lines = [title] if title else []
            if hint:
                lines.append(hint)
            lines.append(url)
            await self.reply_text("\n".join(lines))
            return

        qr_img = make_qr_image(url, caption=title)
        safe_url = format_safe_url_text(url, self.config)
        text_parts = [p for p in [hint, f"地址(将句号换为点): {safe_url}"] if p]
        caption_text = "\n".join(text_parts)
        if qr_img is not None:
            try:
                await self.reply_image(qr_img, text=caption_text)
                return
            except Exception as exc:
                logger.warning("Failed to send QR image (%s), falling back to safe text", exc)
        await self.reply_text(f"{title}\n{caption_text}")

    async def reply_excel(self, data: io.BytesIO, filename: str, title: str = "导出文件") -> None:
        raw = data.getvalue()
        if not self.config.public_url:
            await self.reply_text(f"{title}已生成（{filename}），但未配置公网地址无法提供下载链接")
            return
        token = self.media_store.put(
            raw,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename,
            ttl_seconds=self.config.excel_ttl_seconds,
        )
        download_url = self.config.build_media_url(token, filename)
        await self.reply_url(
            download_url,
            title=f"扫码下载 {filename}",
            hint=f"{title}（链接 {self.config.excel_ttl_seconds // 60} 分钟内有效）",
        )

    async def finish(self, text: str) -> None:
        await self.reply_text(text)
        raise ReplyAbort()

    async def finish_image(self, img: Image.Image, text: str = "") -> None:
        await self.reply_image(img, text=text)
        raise ReplyAbort()
