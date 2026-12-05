from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


QID_PATTERN = re.compile(r"^g?\d{5,12}$")
GROUP_NUM_PATTERN = re.compile(r"^\d{5,12}$")


@dataclass
class WebBindSession:
    token: str
    openid: str
    scene: str
    group_openid: Optional[str]
    default_mode: str  # "bind" or "register"
    expires_at: float
    attempts_left: int = 5


class BindingStore:
    """Persist OpenID <-> AutoPCR QID and GroupOpenID <-> g<group_num> mappings."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.file_path = self.data_dir / "bindings.json"
        self._lock = asyncio.Lock()
        self._users: Dict[str, str] = {}
        self._groups: Dict[str, str] = {}
        self._interaction_map: Dict[str, str] = {}
        # Ephemeral one-time bind codes: code -> (qid, expires_at)
        self._bind_codes: Dict[str, Tuple[str, float]] = {}
        # Ephemeral one-time web bind/register sessions: token -> WebBindSession
        self._web_bind_sessions: Dict[str, WebBindSession] = {}
        self._load_sync()

    def _load_sync(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.file_path.exists():
            return
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._users = {str(k): str(v) for k, v in raw.get("users", {}).items()}
                self._groups = {str(k): str(v) for k, v in raw.get("groups", {}).items()}
                self._interaction_map = {
                    str(k): str(v) for k, v in raw.get("interaction_map", {}).items()
                }
        except Exception:
            self._users = {}
            self._groups = {}
            self._interaction_map = {}

    def _save_sync(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "users": self._users,
            "groups": self._groups,
            "interaction_map": self._interaction_map,
        }
        tmp_path = self.file_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.file_path)

    def get_user_qid(self, openid: str) -> Optional[str]:
        return self._users.get(openid)

    def get_group_qid(self, group_openid: str) -> Optional[str]:
        return self._groups.get(group_openid)

    def get_openids_for_qid(self, qid: str) -> List[str]:
        return [oid for oid, bound in self._users.items() if bound == qid]

    def list_user_bindings(self) -> List[Tuple[str, str]]:
        return sorted(self._users.items(), key=lambda x: (x[1], x[0]))

    def list_group_bindings(self) -> List[Tuple[str, str]]:
        return sorted(self._groups.items(), key=lambda x: (x[1], x[0]))

    def get_interaction_command(self, key: str) -> Optional[str]:
        return self._interaction_map.get(key)

    async def bind_user(self, openid: str, qid: str) -> None:
        if not QID_PATTERN.fullmatch(qid):
            raise ValueError("无效的账号ID（需为5~12位数字，或 g+5~12位数字）")
        async with self._lock:
            self._users[openid] = qid
            self._save_sync()

    async def unbind_user(self, openid: str) -> Optional[str]:
        async with self._lock:
            old = self._users.pop(openid, None)
            if old is not None:
                self._save_sync()
            return old

    async def bind_group(self, group_openid: str, group_num: str) -> str:
        cleaned = group_num.lstrip("gG").strip()
        if not GROUP_NUM_PATTERN.fullmatch(cleaned):
            raise ValueError("无效的群编号（需为5~12位数字）")
        g_qid = f"g{cleaned}"
        async with self._lock:
            self._groups[group_openid] = g_qid
            self._save_sync()
        return g_qid

    async def unbind_group(self, group_openid: str) -> Optional[str]:
        async with self._lock:
            old = self._groups.pop(group_openid, None)
            if old is not None:
                self._save_sync()
            return old

    async def set_interaction_command(self, key: str, command: str) -> None:
        async with self._lock:
            self._interaction_map[key] = command
            self._save_sync()

    def _prune_bind_codes(self) -> None:
        now = time.monotonic()
        expired = [code for code, (_, exp) in self._bind_codes.items() if exp <= now]
        for code in expired:
            self._bind_codes.pop(code, None)

    async def create_bind_code(self, qid: str, ttl_seconds: int = 300) -> str:
        """Create a single-use 6-digit code so users can bind group openids without exposing passwords."""
        async with self._lock:
            self._prune_bind_codes()
            for _ in range(20):
                code = f"{secrets.randbelow(1_000_000):06d}"
                if code not in self._bind_codes:
                    self._bind_codes[code] = (qid, time.monotonic() + ttl_seconds)
                    return code
            raise RuntimeError("生成绑定码失败，请稍后重试")

    async def consume_bind_code(self, code: str, openid: str) -> Optional[str]:
        """Consume a valid bind code and bind openid -> qid."""
        cleaned = code.strip()
        async with self._lock:
            self._prune_bind_codes()
            entry = self._bind_codes.pop(cleaned, None)
            if not entry:
                return None
            qid, _ = entry
            self._users[openid] = qid
            self._save_sync()
            return qid

    def _prune_web_bind_sessions(self) -> None:
        now = time.monotonic()
        expired = [
            tok
            for tok, sess in self._web_bind_sessions.items()
            if sess.expires_at <= now or sess.attempts_left <= 0
        ]
        for tok in expired:
            self._web_bind_sessions.pop(tok, None)
        if len(self._web_bind_sessions) > 256:
            oldest = sorted(self._web_bind_sessions.items(), key=lambda kv: kv[1].expires_at)
            for tok, _ in oldest[: len(self._web_bind_sessions) - 256]:
                self._web_bind_sessions.pop(tok, None)

    async def create_web_bind_token(
        self,
        openid: str,
        *,
        scene: str = "group",
        group_openid: Optional[str] = None,
        default_mode: str = "bind",
        ttl_seconds: int = 300,
        max_attempts: int = 5,
    ) -> str:
        """Create a single-use web bind/register token bound to a specific user openid."""
        async with self._lock:
            self._prune_web_bind_sessions()
            token = secrets.token_urlsafe(24)
            self._web_bind_sessions[token] = WebBindSession(
                token=token,
                openid=openid,
                scene=scene,
                group_openid=group_openid,
                default_mode="register" if default_mode == "register" else "bind",
                expires_at=time.monotonic() + ttl_seconds,
                attempts_left=max_attempts,
            )
            return token

    def get_web_bind_session(self, token: str) -> Optional[WebBindSession]:
        self._prune_web_bind_sessions()
        sess = self._web_bind_sessions.get(token)
        if sess is None or sess.expires_at <= time.monotonic() or sess.attempts_left <= 0:
            self._web_bind_sessions.pop(token, None)
            return None
        return sess

    async def record_web_bind_failure(self, token: str) -> int:
        async with self._lock:
            self._prune_web_bind_sessions()
            sess = self._web_bind_sessions.get(token)
            if sess is None:
                return 0
            sess.attempts_left -= 1
            remaining = max(0, sess.attempts_left)
            if remaining <= 0:
                self._web_bind_sessions.pop(token, None)
            return remaining

    async def complete_web_bind(self, token: str, qid: str) -> Optional[WebBindSession]:
        if not QID_PATTERN.fullmatch(qid):
            raise ValueError("无效的账号ID（需为5~12位数字，或 g+5~12位数字）")
        async with self._lock:
            self._prune_web_bind_sessions()
            sess = self._web_bind_sessions.pop(token, None)
            if sess is None or sess.expires_at <= time.monotonic() or sess.attempts_left <= 0:
                return None
            self._users[sess.openid] = qid
            self._save_sync()
            return sess
