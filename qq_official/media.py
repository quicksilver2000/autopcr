from __future__ import annotations

import base64
import io
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont
from quart import Blueprint, Response

from .config import QQBotConfig

logger = logging.getLogger("qq_official.media")

URL_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
CQ_IMAGE_B64_RE = re.compile(r"\[CQ:image,file=base64://([A-Za-z0-9+/=\r\n]+)\]")


def extract_cq_images(text: str) -> Tuple[str, List[Image.Image]]:
    """Extract embedded [CQ:image,file=base64://...] segments into PIL Images."""
    images: List[Image.Image] = []

    def _replace(match: re.Match) -> str:
        raw_b64 = match.group(1)
        try:
            raw_bytes = base64.b64decode(raw_b64)
            img = Image.open(io.BytesIO(raw_bytes))
            img.load()
            images.append(img.convert("RGB"))
        except Exception as exc:
            logger.warning("Failed to decode embedded CQ base64 image: %s", exc)
        return ""

    cleaned = CQ_IMAGE_B64_RE.sub(_replace, text)
    # Collapse excessive blank lines left after removing CQ tags
    cleaned = "\n".join(line for line in cleaned.splitlines() if line.strip()).strip()
    return cleaned, images


def stitch_images_vertical(images: List[Image.Image], padding: int = 12, bg_color=(255, 255, 255)) -> Image.Image:
    """Vertically combine multiple PIL images into a single image to save QQ passive reply quota."""
    if len(images) == 1:
        return images[0]
    max_w = max(img.width for img in images)
    total_h = sum(img.height for img in images) + padding * (len(images) + 1)
    canvas = Image.new("RGB", (max_w + padding * 2, total_h), bg_color)
    y = padding
    for img in images:
        rgb = img.convert("RGB")
        x = (canvas.width - rgb.width) // 2
        canvas.paste(rgb, (x, y))
        y += rgb.height + padding
    return canvas


@dataclass
class _MediaEntry:
    data: bytes
    mimetype: str
    filename: str
    expires_at: float


class TempMediaStore:
    """In-memory TTL store served through AutoPCR's existing Quart server.

    Used for:
      1. Fallback URL media upload when an image exceeds QQ's 5 MB base64 limit
         (or if file_data is rejected by QQ's server).
      2. Temporary download links for exported Excel (.xlsx) reports.
    """

    def __init__(self, max_items: int = 128):
        self._items: Dict[str, _MediaEntry] = {}
        self._max_items = max_items

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for k in expired:
            self._items.pop(k, None)
        if len(self._items) > self._max_items:
            oldest = sorted(self._items.items(), key=lambda kv: kv[1].expires_at)
            for k, _ in oldest[: len(self._items) - self._max_items]:
                self._items.pop(k, None)

    def put(self, data: bytes, mimetype: str, filename: str, ttl_seconds: int = 300) -> str:
        self._prune()
        token = secrets.token_urlsafe(24)
        self._items[token] = _MediaEntry(
            data=data,
            mimetype=mimetype,
            filename=filename,
            expires_at=time.monotonic() + ttl_seconds,
        )
        return token

    def get(self, token: str) -> Optional[_MediaEntry]:
        self._prune()
        entry = self._items.get(token)
        if entry is None or entry.expires_at <= time.monotonic():
            self._items.pop(token, None)
            return None
        return entry


def create_qqbot_blueprint(
    media_store: TempMediaStore,
    status_provider: Optional[Callable[[], Dict]] = None,
    storage=None,
    config: Optional[QQBotConfig] = None,
) -> Blueprint:
    bp = Blueprint("qq_official", __name__, url_prefix="/qqbot")

    @bp.route("/health", methods=["GET"])
    async def health():
        payload = {"status": "ok"}
        if status_provider is not None:
            payload["bot"] = status_provider()
        return payload, 200

    @bp.route("/media/<string:token>", methods=["GET"])
    @bp.route("/media/<string:token>/<path:filename>", methods=["GET"])
    async def serve_media(token: str, filename: str = ""):
        entry = media_store.get(token)
        if entry is None:
            return "Media not found or expired", 404
        headers = {"Cache-Control": "no-store"}
        if entry.mimetype.startswith("application/"):
            from urllib.parse import quote
            safe_name = quote(entry.filename or filename or "download.bin")
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{safe_name}"
        return Response(entry.data, mimetype=entry.mimetype, headers=headers)

    if storage is not None:
        from .web_bind import register_web_bind_routes
        register_web_bind_routes(bp, storage, config)

    return bp


def encode_image_for_qq(img: Image.Image, max_bytes: int = 4_800_000) -> Tuple[bytes, str, str]:
    """Encode a PIL Image into JPEG/PNG bytes trying to stay within max_bytes."""
    rgb = img.convert("RGB") if img.mode not in ("RGB", "L") else img
    for quality in (90, 82, 72, 60):
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        raw = buf.getvalue()
        if len(raw) <= max_bytes or quality == 60:
            return raw, "image/jpeg", "result.jpg"
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=60)
    return buf.getvalue(), "image/jpeg", "result.jpg"


def _load_caption_font(size: int = 24) -> ImageFont.ImageFont:
    try:
        from autopcr.constants import DATA_DIR
        font_path = os.path.join(DATA_DIR, "微软雅黑.ttf")
        if os.path.exists(font_path):
            return ImageFont.truetype(font_path, size=size)
    except Exception:
        pass
    return ImageFont.load_default()


def make_qr_image(url: str, caption: str = "") -> Optional[Image.Image]:
    """Render a URL into a scannable QR code PIL image with an optional Chinese caption."""
    try:
        import qrcode
    except ImportError:
        logger.warning("qrcode package not installed; cannot render QR image for URL")
        return None

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")

    if not caption:
        return qr_img

    font = _load_caption_font(22)
    dummy = ImageDraw.Draw(qr_img)
    lines = [line.strip() for line in caption.splitlines() if line.strip()]
    line_heights = []
    max_text_w = 0
    for line in lines:
        bbox = dummy.textbbox((0, 0), line, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        max_text_w = max(max_text_w, w)
        line_heights.append(h)

    pad = 16
    line_gap = 8
    text_block_h = sum(line_heights) + line_gap * max(len(lines) - 1, 0) + pad * 2
    canvas_w = max(qr_img.width, max_text_w + pad * 2)
    canvas_h = qr_img.height + text_block_h

    canvas = Image.new("RGB", (canvas_w, canvas_h), "white")
    canvas.paste(qr_img, ((canvas_w - qr_img.width) // 2, 0))
    draw = ImageDraw.Draw(canvas)

    y = qr_img.height + pad // 2
    for line, lh in zip(lines, line_heights):
        bbox = draw.textbbox((0, 0), line, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((canvas_w - tw) // 2, y), line, fill="black", font=font)
        y += lh + line_gap
    return canvas


def format_safe_url_text(url: str, config: QQBotConfig) -> str:
    """Format a URL safely for QQ Official Bot text messages.

    QQ Official Bot aggressively blocks raw URLs in plain text unless whitelisted.
    When allow_text_url is False, strip scheme and replace dots with full-width dots
    so the message is never rejected while still readable to humans.
    """
    if config.allow_text_url:
        return url
    stripped = URL_SCHEME_RE.sub("", url)
    return stripped.replace(".", "。")
