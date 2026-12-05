from __future__ import annotations

import asyncio
import datetime
import logging
import re
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from itertools import combinations
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from PIL import Image

# IMPORTANT: Initialize autopcr.core.apiclient before autopcr.db.database
# to avoid core <-> db circular initialization (same pattern as jjc_server.py).
from autopcr.core import apiclient as _apiclient  # noqa: F401
from autopcr.constants import ALLOW_REGISTER, BSDK
from autopcr.core.clientpool import instance as clientpool
from autopcr.db.database import db
from autopcr.http_server.validator import validate_dict
from autopcr.jjc_server.jjc import (
    JJCHotTeam,
    JJCRecord,
    eJJCStatus,
    format_matrix_text,
    format_pjjc_blind_groups_text,
    format_team_name,
    instance as jjc_server,
)
from autopcr.module.accountmgr import (
    BATCHINFO,
    Account,
    AccountBatch,
    AccountManager,
    TaskResultInfo,
    instance as usermgr,
)
from autopcr.module.modulebase import eResultStatus
from autopcr.util import aiorequests
from autopcr.util.draw import instance as drawer
from autopcr.util.excel_export import export_excel
from autopcr.util.pcr_data import get_id_from_name
from autopcr.util.roster import roster

from .api import QQOfficialAPIClient
from .config import QQBotConfig
from .context import QQEventContext, ReplyAbort
from .media import TempMediaStore, extract_cq_images, stitch_images_vertical
from .storage import BindingStore

logger = logging.getLogger("qq_official.commands")

BLIND_MAX_DEFEND_TEAMS = 8
PROXY_QID_RE = re.compile(r"^代(g?\d{5,12})$")

HELP_LINES = [
    "=== AutoPCR QQ官方机器人指令菜单（支持 / 或 # 或无前缀）===",
    "【账号绑定（群内扫码即可，无需私聊、不暴露密码）】",
    "- /绑定                群内获取专属扫码页，安全绑定已有网页账号",
    "- /注册                群内获取专属扫码页，一键注册新账号并自动绑定",
    "- /我的账号 | /解绑 | /我的id",
    "- /绑定群 <群号> | /解绑群 | /代绑 <openid> <QQ号>  （管理员）",
    "【日常与定时】",
    "- /配置日常  获取网页端配置二维码",
    "- /清日常 [昵称] | /清日常所有",
    "- /日常记录 | /日常报告 [昵称] [0|1|2|3]",
    "- /定时日志 [错误|警告|成功] [昨日|今日] | /定时状态 [昨日] | /定时统计",
    "- /运行状态 | /卡池 | /识图 [附带图片]",
    "【工具与规划（支持前缀 导出 / 群 / 昵称|所有|批量）】",
    "- /查角色 <角色> | /查缺角色 | /查缺称号 | /刷新box | /查box [所有|角色...]",
    "- /查装备 [rank] [fav] | /刷图推荐 [rank] [fav] | /查ex装备 [会战]",
    "- /查心碎 | /查记忆碎片 [可刷取|大师币] | /查纯净碎片 | /查sp碎片",
    "- /查探险编队 | /查兑换角色碎片 [开换] | /职阶计算 <职能-节点-等级.星级>",
    "- /查深域 | /查公会深域 | /黎明界开局 <公会名> | /公会支援 | /半月刊",
    "- /一键编队 [面板] [队伍] [拉满] <阵容...> | /免费十连 [卡池id] | /来发十连 <参数>",
    "【竞技场 JJC / PJJC（支持文字昵称或附带图片）】",
    "- /jjc模拟 <进攻...> vs <防守...> | /jjc矩阵 <进攻...> vs <防守...>",
    "- /jjc建议 <防守...> | /jjc盲打 <防守...> | /pjjc盲打 <防守...>",
    "- /jjc热门防守 | /jjc热门进攻 | /pjjc热门防守 | /pjjc热门进攻",
]


@dataclass
class ToolSpec:
    name: str
    key: str
    config_parser: Callable[[QQEventContext, List[str], str], Awaitable[Dict[str, Any]]]
    require_super_admin: bool = False


def _pop_flag(tokens: List[str], flag: str) -> bool:
    if flag in tokens:
        tokens.remove(flag)
        return True
    return False


def _recover_text_by_tokens(raw_text: str, tokens: List[str]) -> str:
    if not tokens:
        return ""
    pattern = r"\s+".join(re.escape(token) for token in tokens)
    match = re.search(pattern, raw_text, flags=re.S)
    if match:
        return raw_text[match.start():match.end()]
    return " ".join(tokens)


def _strip_leading_prefix(text: str) -> str:
    cleaned = text.strip()
    while cleaned.startswith(("/", "#")):
        cleaned = cleaned[1:].lstrip()
    return cleaned


def _extract_image_urls(attachments: Any) -> List[str]:
    urls: List[str] = []
    if not isinstance(attachments, list):
        return urls
    for att in attachments:
        if not isinstance(att, dict):
            continue
        url = att.get("url")
        ctype = str(att.get("content_type") or "").lower()
        if url and (not ctype or ctype.startswith("image/")):
            if url.startswith("//"):
                url = "https:" + url
            urls.append(url)
    return urls


def _format_hot_teams(title: str, teams: List[JJCHotTeam], limit: int = 8) -> str:
    if not teams:
        return f"{title}\n暂无数据"
    lines = [title]
    for idx, item in enumerate(teams[:limit], 1):
        lines.append(f"{idx}. ({item.count}次) {format_team_name(item.team)}")
    return "\n".join(lines)


def _build_pjjc_hot_combinations(
    teams: List[JJCHotTeam],
    limit: int = 8,
) -> List[Tuple[int, Tuple[JJCHotTeam, JJCHotTeam, JJCHotTeam]]]:
    candidates: List[Tuple[int, Tuple[JJCHotTeam, JJCHotTeam, JJCHotTeam]]] = []
    for combo in combinations(teams, 3):
        team_a, team_b, team_c = combo
        units = set(team_a.team)
        if units & set(team_b.team):
            continue
        units |= set(team_b.team)
        if units & set(team_c.team):
            continue
        score = team_a.count + team_b.count + team_c.count
        candidates.append((score, combo))

    candidates.sort(
        key=lambda item: (
            -item[0],
            -item[1][0].count,
            -item[1][1].count,
            -item[1][2].count,
        )
    )
    return candidates[:limit]


def _format_pjjc_hot_combinations(
    title: str,
    combos: List[Tuple[int, Tuple[JJCHotTeam, JJCHotTeam, JJCHotTeam]]],
) -> str:
    if not combos:
        return f"{title}\n暂无可用组合"
    lines = [title]
    for idx, (score, combo) in enumerate(combos, 1):
        lines.append(f"{idx}. 总查询{score}次")
        for i, item in enumerate(combo, 1):
            lines.append(f"  {i}队({item.count}次): {format_team_name(item.team)}")
    return "\n".join(lines)


def _truncate_caption(text: str, max_len: int = 900) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 20].rstrip() + "\n...(详见下方图片)"


class QQCommandRouter:
    """Standalone Scheme-B command router for QQ Official Bot."""

    def __init__(
        self,
        config: QQBotConfig,
        api: QQOfficialAPIClient,
        storage: BindingStore,
        media_store: TempMediaStore,
    ):
        self.config = config
        self.api = api
        self.storage = storage
        self.media_store = media_store

        if self.config.enable_jjc:
            jjc_server.configure_simulator(self.config.jjc_simulator_url)

        self.tools: Dict[str, ToolSpec] = {}
        self._register_all_tools()

    # ------------------------------------------------------------------
    # Incoming Gateway Event Entry
    # ------------------------------------------------------------------

    async def handle_gateway_event(self, event_type: str, data: Dict[str, Any]) -> None:
        if event_type == "GROUP_AT_MESSAGE_CREATE":
            author = data.get("author") or {}
            user_openid = str(author.get("member_openid") or author.get("id") or "")
            group_openid = str(data.get("group_openid") or "")
            if not user_openid or not group_openid:
                return
            ctx = QQEventContext(
                api=self.api,
                config=self.config,
                storage=self.storage,
                media_store=self.media_store,
                scene="group",
                user_openid=user_openid,
                group_openid=group_openid,
                msg_id=str(data.get("id") or ""),
                raw_text=str(data.get("content") or ""),
                image_urls=_extract_image_urls(data.get("attachments")),
                author_name=str(author.get("username") or ""),
            )
            await self.dispatch_context(ctx)

        elif event_type == "C2C_MESSAGE_CREATE":
            author = data.get("author") or {}
            user_openid = str(author.get("user_openid") or author.get("id") or "")
            if not user_openid:
                return
            ctx = QQEventContext(
                api=self.api,
                config=self.config,
                storage=self.storage,
                media_store=self.media_store,
                scene="c2c",
                user_openid=user_openid,
                msg_id=str(data.get("id") or ""),
                raw_text=str(data.get("content") or ""),
                image_urls=_extract_image_urls(data.get("attachments")),
                author_name=str(author.get("username") or ""),
            )
            await self.dispatch_context(ctx)

        elif event_type == "INTERACTION_CREATE":
            await self._handle_interaction(data)

        elif event_type in ("GROUP_ADD_ROBOT", "FRIEND_ADD"):
            logger.info("QQBot relation event %s: %s", event_type, data)

    async def _handle_interaction(self, data: Dict[str, Any]) -> None:
        interaction_id = str(data.get("id") or "")
        if interaction_id:
            try:
                await self.api.ack_interaction(interaction_id, code=0)
            except Exception:
                logger.exception("Failed to ACK interaction %s", interaction_id)

        chat_type = data.get("chat_type")
        group_openid = data.get("group_openid")
        if chat_type == 1 or group_openid:
            scene = "group"
            user_openid = str(data.get("group_member_openid") or data.get("user_openid") or "")
        else:
            scene = "c2c"
            user_openid = str(data.get("user_openid") or data.get("group_member_openid") or "")

        if not user_openid or (scene == "group" and not group_openid):
            logger.warning("Ignoring interaction without openid: %s", data)
            return

        payload_data = data.get("data") or {}
        resolved = payload_data.get("resolved") or {}
        candidates = [
            resolved.get("button_data"),
            resolved.get("feature_id"),
            resolved.get("button_id"),
            payload_data.get("button_data"),
            payload_data.get("feature_id"),
            data.get("feature_id"),
        ]
        command_text = ""
        for item in candidates:
            if not item:
                continue
            key = str(item).strip()
            mapped = self.storage.get_interaction_command(key) or self.config.interaction_map.get(key)
            if mapped:
                command_text = mapped
                break
            command_text = key
            break

        if not command_text:
            logger.info("Interaction %s had no resolvable command payload: %s", interaction_id, data)
            return

        ctx = QQEventContext(
            api=self.api,
            config=self.config,
            storage=self.storage,
            media_store=self.media_store,
            scene=scene,
            user_openid=user_openid,
            group_openid=str(group_openid) if group_openid else None,
            event_id=interaction_id or None,
            raw_text=command_text,
            is_interaction=True,
        )
        await self.dispatch_context(ctx)

    async def dispatch_context(self, ctx: QQEventContext) -> None:
        cleaned = _strip_leading_prefix(ctx.raw_text)
        if not cleaned:
            await self._cmd_help(ctx)
            return

        tokens = cleaned.split()
        ctx.tokens = tokens
        try:
            handled = await self._route_command(ctx, cleaned, tokens)
            if not handled and ctx.scene == "c2c":
                await ctx.reply_text("未识别该指令，发送 /帮助 查看完整功能列表。")
        except ReplyAbort:
            return
        except Exception as exc:
            logger.exception("Command execution error for raw=%r: %s", ctx.raw_text, exc)
            try:
                await ctx.reply_text(f"执行失败: {exc}")
            except Exception:
                logger.exception("Failed to send error reply")

    async def _route_command(self, ctx: QQEventContext, cleaned: str, tokens: List[str]) -> bool:
        head = tokens[0]
        head_lower = head.lower()
        rest = tokens[1:]

        # 1. Exact & account-binding commands
        if head in ("帮助", "菜单", "帮助自动清日常", "help", "menu"):
            await self._cmd_help(ctx)
            return True
        if head in ("配置日常", "登录", "网页"):
            await self._cmd_config_daily(ctx)
            return True
        if head == "注册":
            await self._cmd_register(ctx, rest)
            return True
        if head == "绑定":
            await self._cmd_bind(ctx, rest)
            return True
        if head == "群绑定码":
            await self._cmd_create_bind_code(ctx)
            return True
        if head == "绑定码":
            await self._cmd_use_bind_code(ctx, rest)
            return True
        if head == "解绑":
            await self._cmd_unbind(ctx)
            return True
        if head in ("我的账号", "账号信息"):
            await self._cmd_my_account(ctx)
            return True
        if head_lower in ("我的id", "openid", "id"):
            await self._cmd_my_id(ctx)
            return True
        if head == "绑定群":
            await self._cmd_bind_group(ctx, rest)
            return True
        if head == "解绑群":
            await self._cmd_unbind_group(ctx)
            return True
        if head == "查绑定":
            await self._cmd_list_bindings(ctx)
            return True
        if head == "代绑":
            await self._cmd_admin_bind(ctx, rest)
            return True
        if head == "同步面板":
            await self._cmd_sync_panels(ctx)
            return True

        # 2. Daily, cron, status, gacha, OCR commands
        if head == "清日常所有":
            await self._cmd_clean_daily_all(ctx, rest)
            return True
        if head == "清日常":
            await self._cmd_clean_daily(ctx, rest)
            return True
        if head == "日常记录":
            await self._cmd_daily_record(ctx, rest)
            return True
        if head == "日常报告":
            await self._cmd_daily_report(ctx, rest)
            return True
        if head == "定时日志":
            await self._cmd_cron_log(ctx, rest)
            return True
        if head == "定时状态":
            await self._cmd_cron_status(ctx, rest)
            return True
        if head == "定时统计":
            await self._cmd_cron_statistic(ctx)
            return True
        if head == "运行状态":
            await self._cmd_service_status(ctx)
            return True
        if head == "查禁用":
            await self._cmd_query_clan_forbid(ctx)
            return True
        if head == "卡池":
            await self._cmd_gacha_current(ctx)
            return True
        if head == "识图":
            await self._cmd_ocr_team(ctx)
            return True

        # 3. JJC / PJJC commands (full parity with jjc_server.py)
        if self.config.enable_jjc:
            jjc_handled = await self._try_route_jjc(ctx, cleaned, head_lower, rest)
            if jjc_handled:
                return True

        # 4. Registered tool commands (supports 导出 + 群 + tool_name + optional 代<qid> + account)
        return await self._try_route_tool(ctx, cleaned, tokens)

    # ------------------------------------------------------------------
    # Captcha Watcher (reuses AutoPCR's in-process validate_dict)
    # ------------------------------------------------------------------

    async def _watch_validate(self, ctx: QQEventContext, qid: str, cnt: int = 1) -> None:
        try:
            for _ in range(360):
                if qid in validate_dict and validate_dict[qid]:
                    validate = validate_dict[qid].pop()
                    if validate.status == "ok":
                        validate_dict.pop(qid, None)
                        cnt -= 1
                        if cnt <= 0:
                            break
                        continue
                    full_url = self.config.build_daily_url(validate.url)
                    await ctx.reply_url(
                        full_url,
                        title="PCR登录验证码（120秒内有效）",
                        hint="检测到登录需要极验验证，请扫码完成认证",
                    )
                else:
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Captcha watcher error for qid=%s", qid)

    # ------------------------------------------------------------------
    # Account Resolution Helpers
    # ------------------------------------------------------------------

    async def _resolve_target_qid(
        self,
        ctx: QQEventContext,
        args: List[str],
        *,
        use_group: bool = False,
        require_super_if_other: bool = False,
    ) -> Tuple[str, str]:
        """Return (sender_qid_or_empty, target_qid), consuming optional `代<qid>` token."""
        sender_qid = ctx.bound_qid() or ""

        if use_group:
            if not await ctx.is_admin():
                await ctx.finish("仅管理员可以操作群账号")
            group_qid = ctx.bound_group_qid()
            if not group_qid:
                await ctx.finish("当前群尚未绑定群账号，请管理员先发送：/绑定群 <群号>")
            if group_qid not in set(usermgr.qids()):
                await ctx.finish(f"未找到群账号 {group_qid}，请先在网页端注册 {group_qid}")
            return sender_qid, group_qid

        explicit_target: Optional[str] = None
        if args:
            m = PROXY_QID_RE.fullmatch(args[0])
            if m:
                explicit_target = m.group(1)
                del args[0]

        if explicit_target:
            if explicit_target != sender_qid:
                if require_super_if_other:
                    if not await ctx.is_super_admin():
                        await ctx.finish("仅超级管理员可代他人执行此指令")
                elif not await ctx.is_admin():
                    await ctx.finish("只有管理员可以操作他人账号")
            target_qid = explicit_target
        else:
            if not sender_qid:
                if ctx.scene == "group":
                    await ctx.finish(
                        "您尚未在本群绑定 AutoPCR 账号（无需私聊机器人即可完成）：\n"
                        "• 已有网页账号：直接在本群发 @机器人 /绑定\n"
                        "• 首次使用新用户：直接在本群发 @机器人 /注册\n"
                        "机器人会发送专属绑定二维码，手机长按扫码即可在加密网页中安全完成注册与绑定！"
                    )
                else:
                    await ctx.finish(
                        "您尚未绑定 AutoPCR 账号。\n"
                        "• 扫码绑定/注册：发送 /绑定 或 /注册\n"
                        "• 直接指令绑定：/绑定 <QQ号> <密码> 或 /注册 <QQ号> <密码>"
                    )
            target_qid = sender_qid

        if target_qid not in set(usermgr.qids()):
            await ctx.finish(f"未找到 {target_qid} 的账号，请先发送 /配置日常 完成注册")
        return sender_qid, target_qid

    async def _select_account_alias(
        self,
        ctx: QQEventContext,
        accmgr: AccountManager,
        args: List[str],
    ) -> Tuple[str, bool]:
        alias = args[0] if args else ""
        use_all = False
        accounts = list(accmgr.accounts())

        if alias == "所有":
            alias = BATCHINFO
            use_all = True
            del args[0]
        elif alias == "批量":
            alias = BATCHINFO
            use_all = False
            del args[0]
        elif alias in accounts:
            del args[0]
        else:
            alias = accmgr.default_account

        if alias != BATCHINFO and len(accounts) == 1:
            alias = accounts[0]

        if alias != BATCHINFO and alias not in accounts:
            if alias:
                await ctx.finish(f"未找到昵称为【{alias}】的账号")
            await ctx.finish("存在多账号且未设置默认账号，请指定账号昵称或在网页端设置默认账号")
        return alias, use_all

    # ------------------------------------------------------------------
    # Binding & Help Commands
    # ------------------------------------------------------------------

    async def _cmd_help(self, ctx: QQEventContext) -> None:
        img = await drawer.draw_msgs(HELP_LINES)
        await ctx.finish_image(img, text="AutoPCR 指令帮助（群聊需 @机器人，私聊可直接发送）")

    async def _cmd_config_daily(self, ctx: QQEventContext) -> None:
        login_url = self.config.daily_login_url
        if not login_url:
            await ctx.finish("服务器未配置公网访问地址（AUTOPCR_PUBLIC_ADDRESS / QQBOT_PUBLIC_URL）")
        await ctx.reply_url(
            login_url,
            title="AutoPCR 网页配置后台",
            hint="长按识别二维码打开配置页面（注册后请私聊发送 /绑定 <QQ号> <密码>）",
        )

    async def _send_web_bind_qr(
        self,
        ctx: QQEventContext,
        *,
        default_mode: str,
        leaked_password_in_group: bool = False,
    ) -> None:
        if not self.config.public_url:
            await ctx.finish("服务器未配置公网访问地址（AUTOPCR_PUBLIC_ADDRESS），暂无法生成扫码绑定页")

        token = await self.storage.create_web_bind_token(
            ctx.user_openid,
            scene=ctx.scene,
            group_openid=ctx.group_openid,
            default_mode=default_mode,
            ttl_seconds=300,
        )
        bind_url = self.config.build_bind_url(token)
        mode_title = "AutoPCR 注册并绑定（5分钟内有效）" if default_mode == "register" else "AutoPCR 账号绑定（5分钟内有效）"

        hint_lines = []
        if leaked_password_in_group:
            hint_lines.append("⚠️ 请尽快撤回刚才包含密码的消息！为保护安全，请勿在群里直接发密码。")
        hint_lines.append("请【本人】手机长按识别下方二维码，在网页中安全完成绑定/注册（无需私聊机器人）：")
        if default_mode == "register":
            hint_lines.append("1. 输入 5~12 位数字 QQ 号并设置网页登录密码，一键注册并自动绑定")
            hint_lines.append("2. 已有账号也可直接点「绑定已有账号」页签完成关联")
        else:
            hint_lines.append("1. 已有网页账号：直接输入 QQ 号 + 网页密码 确认绑定")
            hint_lines.append("2. 新用户：点击页内「注册新账号并绑定」即可一站完成")
        hint_lines.append("3. 提交成功后即可回群发 @机器人 /清日常 或前往网页端配置小号")

        await ctx.reply_url(
            bind_url,
            title=mode_title,
            hint="\n".join(hint_lines),
        )

    async def _cmd_register(self, ctx: QQEventContext, args: List[str]) -> None:
        if not ALLOW_REGISTER:
            await ctx.finish("当前服务器已关闭新用户注册，请联系管理员")
        if ctx.scene == "group":
            await self._send_web_bind_qr(
                ctx,
                default_mode="register",
                leaked_password_in_group=len(args) >= 2,
            )
            return
        if len(args) < 2:
            if self.config.public_url:
                await self._send_web_bind_qr(ctx, default_mode="register")
                return
            await ctx.finish("用法：/注册 <5~12位数字QQ号> <网页登录密码>")
        qid, password = args[0].strip(), args[1].strip()
        try:
            usermgr.create(qid, password)
        except Exception as exc:
            await ctx.finish(f"注册失败：{exc}")
        await self.storage.bind_user(ctx.user_openid, qid)
        code = await self.storage.create_bind_code(qid)
        await ctx.finish(
            f"注册并绑定成功！账号ID：{qid}\n"
            f"1. 如需在QQ群里使用，可在群里直接发 @机器人 /绑定 扫码，或在5分钟内发 @机器人 /绑定码 {code}\n"
            f"2. 发送 /配置日常 扫码登录网页端添加游戏账号与日常配置"
        )

    async def _cmd_bind(self, ctx: QQEventContext, args: List[str]) -> None:
        if ctx.scene == "group":
            await self._send_web_bind_qr(
                ctx,
                default_mode="bind",
                leaked_password_in_group=len(args) >= 2,
            )
            return
        if len(args) < 2:
            if self.config.public_url:
                await self._send_web_bind_qr(ctx, default_mode="bind")
                return
            await ctx.finish("用法：/绑定 <网页登录QQ号> <网页登录密码>")
        qid, password = args[0].strip(), args[1].strip()
        if not usermgr.validate_password(qid, password):
            await ctx.finish("QQ号或密码错误（若尚未注册，请先发送 /注册 <QQ号> <密码> 或前往网页端注册）")
        if not usermgr.check_enabled(qid):
            await ctx.finish("该账号已被禁用，请联系管理员")
        await self.storage.bind_user(ctx.user_openid, qid)
        code = await self.storage.create_bind_code(qid)
        await ctx.finish(
            f"私聊绑定成功！已关联账号：{qid}\n"
            f"若要在QQ群内使用，可在群里发 @机器人 /绑定 扫码，或在5分钟内发 @机器人 /绑定码 {code}"
        )

    async def _cmd_admin_bind(self, ctx: QQEventContext, args: List[str]) -> None:
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以使用 /代绑 指令")
        if len(args) < 2:
            await ctx.finish("用法：/代绑 <用户OpenID> <5~12位数字QQ号>（让对方先发 /我的id 获取 OpenID）")
        target_openid, qid = args[0].strip(), args[1].strip()
        if qid not in set(usermgr.qids()):
            await ctx.finish(f"账号 {qid} 尚未注册，请先让对方发 /注册 扫码注册或在网页端创建")
        try:
            await self.storage.bind_user(target_openid, qid)
        except ValueError as exc:
            await ctx.finish(str(exc))
            return
        await ctx.finish(f"代绑成功！已将 OpenID({target_openid[:8]}...) 关联至账号 {qid}")

    async def _cmd_sync_panels(self, ctx: QQEventContext) -> None:
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以同步指令面板与菜单")
        from .panel_sync import sync_menu_and_panels

        results = await sync_menu_and_panels(self.api, self.config, force=True)
        lines = ["指令面板与自定义菜单同步结果："] + [f"- {k}: {v}" for k, v in results.items()]
        await ctx.finish("\n".join(lines))

    async def _cmd_create_bind_code(self, ctx: QQEventContext) -> None:
        if ctx.scene == "group":
            await ctx.finish("请私聊机器人发送 /群绑定码 获取绑定码")
        qid = ctx.bound_qid()
        if not qid:
            await ctx.finish("请先在私聊发送 /绑定 <QQ号> <密码> 完成绑定")
        code = await self.storage.create_bind_code(qid)
        await ctx.finish(
            f"已为账号 {qid} 生成一次性群绑定码：{code}（5分钟内有效）\n"
            f"请在群里发送：@机器人 /绑定码 {code}"
        )

    async def _cmd_use_bind_code(self, ctx: QQEventContext, args: List[str]) -> None:
        if not args:
            await ctx.finish("用法：/绑定码 <6位数字绑定码>（先私聊机器人发 /群绑定码 获取）")
        qid = await self.storage.consume_bind_code(args[0], ctx.user_openid)
        if not qid:
            await ctx.finish("绑定码无效或已过期，请私聊机器人发送 /群绑定码 重新获取")
        await ctx.finish(f"绑定成功！当前聊天已关联账号：{qid}")

    async def _cmd_unbind(self, ctx: QQEventContext) -> None:
        old = await self.storage.unbind_user(ctx.user_openid)
        if not old:
            await ctx.finish("当前聊天未绑定任何账号")
        await ctx.finish(f"已解除与账号 {old} 的绑定")

    async def _cmd_my_id(self, ctx: QQEventContext) -> None:
        lines = [
            f"场景：{ctx.scene}",
            f"用户 OpenID：{ctx.user_openid}",
        ]
        if ctx.group_openid:
            lines.append(f"群 OpenID：{ctx.group_openid}")
            g_qid = ctx.bound_group_qid()
            lines.append(f"群绑定账号：{g_qid or '未绑定'}")
        lines.append(f"当前绑定账号：{ctx.bound_qid() or '未绑定'}")
        await ctx.finish("\n".join(lines))

    async def _cmd_my_account(self, ctx: QQEventContext) -> None:
        qid = ctx.bound_qid()
        if not qid:
            await ctx.finish("尚未绑定账号。私聊发 /绑定 <QQ号> <密码>，群聊请用 /绑定码 <6位码>。")
        if qid not in set(usermgr.qids()):
            await ctx.finish(f"已绑定 {qid}，但该账号目录不存在，请重新注册或解绑")
        async with usermgr.load(qid, readonly=True) as accmgr:
            accounts = list(accmgr.accounts())
            default_acc = accmgr.default_account or (accounts[0] if len(accounts) == 1 else "未设置")
            role = "超级管理员" if await ctx.is_super_admin() else ("管理员" if await ctx.is_admin() else "普通用户")
        lines = [
            f"绑定ID：{qid}（{role}）",
            f"默认小号：{default_acc}",
            f"游戏账号列表（{len(accounts)}个）：{', '.join(accounts) if accounts else '暂无，请前往网页端添加'}",
        ]
        if ctx.group_openid:
            lines.append(f"本群绑定：{ctx.bound_group_qid() or '未绑定'}")
        await ctx.finish("\n".join(lines))

    async def _cmd_bind_group(self, ctx: QQEventContext, args: List[str]) -> None:
        if ctx.scene != "group" or not ctx.group_openid:
            await ctx.finish("请在需要绑定的QQ群内发送 /绑定群 <群号>")
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以绑定群账号")
        if not args:
            await ctx.finish("用法：/绑定群 <5~12位数字群号>")
        try:
            g_qid = await self.storage.bind_group(ctx.group_openid, args[0])
        except ValueError as exc:
            await ctx.finish(str(exc))
            return
        exists = g_qid in set(usermgr.qids())
        hint = "（账号已存在，可直接用 /群查box 等指令）" if exists else f"（提示：请先在网页端注册 {g_qid} 并配置公会账号）"
        await ctx.finish(f"本群已绑定至 {g_qid} {hint}")

    async def _cmd_unbind_group(self, ctx: QQEventContext) -> None:
        if ctx.scene != "group" or not ctx.group_openid:
            await ctx.finish("请在QQ群内发送 /解绑群")
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以解绑群账号")
        old = await self.storage.unbind_group(ctx.group_openid)
        if not old:
            await ctx.finish("本群未绑定群账号")
        await ctx.finish(f"已解除本群与 {old} 的绑定")

    async def _cmd_list_bindings(self, ctx: QQEventContext) -> None:
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以查看绑定列表")
        users = self.storage.list_user_bindings()
        groups = self.storage.list_group_bindings()
        lines = [f"用户绑定数：{len(users)}，群绑定数：{len(groups)}"]
        for oid, qid in users[:40]:
            lines.append(f"用户 {qid} <- {oid[:8]}...{oid[-6:]}")
        for goid, gqid in groups[:20]:
            lines.append(f"群聊 {gqid} <- {goid[:8]}...{goid[-6:]}")
        img = await drawer.draw_msgs(lines)
        await ctx.finish_image(img)

    # ------------------------------------------------------------------
    # Daily, Cron, Status, Gacha, OCR Commands
    # ------------------------------------------------------------------

    async def _cmd_clean_daily(self, ctx: QQEventContext, args: List[str]) -> None:
        args = list(args)
        _, target_qid = await self._resolve_target_qid(ctx, args)
        if args and args[0] == "所有":
            await self._cmd_clean_daily_all(ctx, [f"代{target_qid}"] if target_qid != (ctx.bound_qid() or "") else [])
            return
        async with usermgr.load(target_qid, readonly=True) as accmgr:
            alias, use_all = await self._select_account_alias(ctx, accmgr, args)
            if alias == BATCHINFO:
                await ctx.finish("批量清理所有账号请直接使用：/清日常所有")
            if args:
                await ctx.finish("未知的参数：【" + " ".join(args) + "】")
            async with accmgr.load(alias, force_use_all=use_all) as acc:
                await ctx.reply_text(f"开始为 {acc.alias} 清理日常...")
                is_admin_call = await ctx.is_admin()
                watcher = asyncio.create_task(self._watch_validate(ctx, acc.qq))
                try:
                    res = await acc.do_daily(is_admin_call)
                    resp = res.get_result()
                    img = await drawer.draw_tasks_result(resp)
                    await ctx.reply_image(img, text=f"{acc.alias} 日常清理完成（{res.status.value}）")
                except Exception as exc:
                    logger.exception("do_daily failed for %s", acc.alias)
                    await ctx.reply_text(f"{acc.alias} 清理异常：{exc}")
                finally:
                    watcher.cancel()

    async def _cmd_clean_daily_all(self, ctx: QQEventContext, args: List[str]) -> None:
        args = list(args)
        _, target_qid = await self._resolve_target_qid(ctx, args)
        is_admin_call = await ctx.is_admin()
        async with usermgr.load(target_qid, readonly=True) as accmgr:
            aliases = list(accmgr.accounts())
            if not aliases:
                await ctx.finish("该账号下暂无配置的游戏账号，请先发 /配置日常 添加")

            await ctx.reply_text(f"开始为 {', '.join(aliases)} 清理日常...")
            watcher = asyncio.create_task(self._watch_validate(ctx, accmgr.qid, len(aliases)))

            async def _run_one(alias_name: str):
                async with accmgr.load(alias_name) as acc:
                    return await acc.do_daily(is_admin_call)

            try:
                resps: List[Union[TaskResultInfo, BaseException]] = await asyncio.gather(
                    *[_run_one(a) for a in aliases],
                    return_exceptions=True,
                )
            finally:
                watcher.cancel()

            header = ["昵称", "清日常结果", "状态"]
            content = []
            for i, daily_result in enumerate(resps):
                if isinstance(daily_result, TaskResultInfo):
                    content.append([
                        aliases[i],
                        daily_result.get_result().get_last_result().log,
                        "#" + daily_result.status.value,
                    ])
                else:
                    content.append([aliases[i], str(daily_result), "#" + eResultStatus.ERROR.value])
            img = await drawer.draw(header, content)
            await ctx.reply_image(img, text="全部账号日常清理完成")

    async def _cmd_daily_record(self, ctx: QQEventContext, args: List[str]) -> None:
        args = list(args)
        _, target_qid = await self._resolve_target_qid(ctx, args)
        content = []
        async with usermgr.load(target_qid, readonly=True) as accmgr:
            for alias in accmgr.accounts():
                async with accmgr.load(alias, readonly=True) as acc:
                    content += [
                        [acc.alias, r.time, "#" + r.status.value]
                        for r in acc.get_daily_result_list()
                    ]
        if not content:
            await ctx.finish("暂无日常记录")
        img = await drawer.draw(["昵称", "清日常时间", "状态"], content)
        await ctx.finish_image(img)

    async def _cmd_daily_report(self, ctx: QQEventContext, args: List[str]) -> None:
        args = list(args)
        _, target_qid = await self._resolve_target_qid(ctx, args)
        async with usermgr.load(target_qid, readonly=True) as accmgr:
            alias, use_all = await self._select_account_alias(ctx, accmgr, args)
            result_id = 0
            if args:
                try:
                    result_id = int(args[0])
                except ValueError:
                    pass
            async with accmgr.load(alias, readonly=True, force_use_all=use_all) as acc:
                resp = await acc.get_daily_result_from_id(result_id)
                if not resp:
                    await ctx.finish("未找到日常报告")
                img = await drawer.draw_tasks_result(resp)
                await ctx.finish_image(img, text=f"{acc.alias} 日常报告 #{result_id}")

    async def _cmd_cron_log(self, ctx: QQEventContext, args: List[str]) -> None:
        from autopcr.module.crons import CRONLOG_PATH, CronLog
        try:
            with open(CRONLOG_PATH, "r", encoding="utf-8") as f:
                logs = [CronLog.from_json(line.strip()) for line in f if line.strip()]
        except FileNotFoundError:
            await ctx.finish("暂无定时日志")
            return
        args = list(args)
        cur = datetime.datetime.now()
        if _pop_flag(args, "错误"):
            logs = [log for log in logs if log.status == eResultStatus.ERROR]
        if _pop_flag(args, "警告"):
            logs = [log for log in logs if log.status == eResultStatus.WARNING]
        if _pop_flag(args, "成功"):
            logs = [log for log in logs if log.status == eResultStatus.SUCCESS]
        if _pop_flag(args, "昨日"):
            cur -= datetime.timedelta(days=1)
            logs = [log for log in logs if log.time.date() == cur.date()]
        if _pop_flag(args, "今日"):
            logs = [log for log in logs if log.time.date() == cur.date()]
        lines = [str(log) for log in logs[-40:][::-1]] or ["暂无定时日志"]
        img = await drawer.draw_msgs(lines)
        await ctx.finish_image(img)

    async def _cmd_cron_status(self, ctx: QQEventContext, args: List[str]) -> None:
        from autopcr.module.crons import CRONLOG_PATH, CronLog, eCronOperation
        try:
            with open(CRONLOG_PATH, "r", encoding="utf-8") as f:
                logs = [CronLog.from_json(line.strip()) for line in f if line.strip()]
        except FileNotFoundError:
            await ctx.finish("暂无定时记录")
            return
        args = list(args)
        cur = datetime.datetime.now()
        day_label = "今日"
        if _pop_flag(args, "昨日"):
            cur -= datetime.timedelta(days=1)
            day_label = "昨日"
        start_logs = [l for l in logs if l.operation == eCronOperation.START and l.time.date() == cur.date()]
        finish_logs = [l for l in logs if l.operation == eCronOperation.FINISH and l.time.date() == cur.date()]
        status = Counter([l.status for l in finish_logs])
        lines = [f"{day_label}定时任务：启动{len(start_logs)}个，完成{len(finish_logs)}个"]
        lines += [f"{k.value}: {v}" for k, v in status.items()]
        img = await drawer.draw_msgs(lines)
        await ctx.finish_image(img)

    async def _cmd_cron_statistic(self, ctx: QQEventContext) -> None:
        cnt_clanbattle: Counter = Counter()
        cnt: Counter = Counter()
        for qq in usermgr.qids():
            async with usermgr.load(qq, readonly=True) as accmgr:
                for alias in accmgr.accounts():
                    async with accmgr.load(alias, readonly=True) as acc:
                        for i in range(1, 7):
                            suf = f"cron{i}"
                            if acc.data.config.get(suf, False):
                                t = acc.data.config.get(f"time_{suf}", "00:00")
                                if t.count(":") == 2:
                                    t = ":".join(t.split(":")[:2])
                                cnt[t] += 1
                                if acc.data.config.get(f"clanbattle_run_{suf}", False):
                                    cnt_clanbattle[t] += 1
        content = [[k, str(v), str(cnt_clanbattle[k])] for k, v in sorted(cnt.items())]
        content.append(["总计", str(sum(cnt.values())), str(sum(cnt_clanbattle.values()))])
        img = await drawer.draw(["时间", "定时任务数", "公会战任务数"], content)
        await ctx.finish_image(img)

    async def _cmd_service_status(self, ctx: QQEventContext) -> None:
        sema, farm_sema = clientpool.sema_status()
        lines = [
            f"运行状态{i}：{running}/{max_count}正在运行，{waiting}等待中"
            for i, (running, waiting, max_count) in enumerate([sema, farm_sema])
        ]
        await ctx.finish("\n".join(lines))

    async def _cmd_query_clan_forbid(self, ctx: QQEventContext) -> None:
        if not await ctx.is_admin():
            await ctx.finish("仅管理员可以调用")
        content = ["会战期间仅管理员调用"]
        for qq in usermgr.qids():
            async with usermgr.load(qq, readonly=True) as accmgr:
                for alias in accmgr.accounts():
                    async with accmgr.load(alias, readonly=True) as acc:
                        if acc.is_clan_battle_forbidden():
                            content.append(f"{acc.qq}  {acc.alias}")
        img = await drawer.draw_msgs(content)
        await ctx.finish_image(img)

    async def _cmd_gacha_current(self, ctx: QQEventContext) -> None:
        msg = "\n".join(db.get_mirai_gacha())
        await ctx.finish(msg or "暂无卡池信息")

    async def _load_unit_recognizer(self, ctx: QQEventContext):
        try:
            from autopcr.util.unit_recognizer import instance as unit_recognizer
            return unit_recognizer
        except ImportError as exc:
            await ctx.finish(f"角色识图依赖未安装（缺少 {exc.name or exc}，请安装 opencv-python-headless）")

    async def _cmd_ocr_team(self, ctx: QQEventContext) -> None:
        if not ctx.image_urls:
            await ctx.finish("请在发送 /识图 时同时附带截图！")
        unit_recognizer = await self._load_unit_recognizer(ctx)
        result = []
        preview_imgs: List[Image.Image] = []
        notes: List[str] = []
        for idx, img_url in enumerate(ctx.image_urls, 1):
            try:
                resp = await aiorequests.get(img_url, timeout=20)
                resp.raise_for_status()
                image = Image.open(BytesIO(await resp.content))
            except Exception as exc:
                notes.append(f"图片{idx}下载失败: {exc}")
                continue
            try:
                box, summary = await unit_recognizer.recognize(image)
            finally:
                image.close()
            _, summary_imgs = extract_cq_images(summary)
            preview_imgs.extend(summary_imgs)
            if box:
                result += box
                team_desc = " / ".join(
                    " ".join(db.get_unit_name(uid * 100 + 1) for uid in team)
                    for team in box
                )
                notes.append(f"图片{idx}识别结果: {team_desc}")
            else:
                notes.append(f"图片{idx}未识别到任何队伍！")

        if not result:
            msg = "\n".join(notes) + "\n未识别到任何队伍！"
            if preview_imgs:
                await ctx.finish_image(stitch_images_vertical(preview_imgs), text=msg)
            await ctx.finish(msg)

        team_lines = "\n".join(
            f"队伍{idx} {' '.join(db.get_unit_name(uid * 100 + 1) for uid in team)}"
            for idx, team in enumerate(result)
        )
        final_text = "\n".join(notes) + f"\n\n/一键编队 1 1\n{team_lines}"
        if preview_imgs:
            await ctx.finish_image(stitch_images_vertical(preview_imgs), text=final_text)
        await ctx.finish(final_text)

    # ------------------------------------------------------------------
    # Tool Registration & Execution (full parity with server.py)
    # ------------------------------------------------------------------

    def _register_tool(
        self,
        name: str,
        key: str,
        parser: Callable[[QQEventContext, List[str], str], Awaitable[Dict[str, Any]]],
        *,
        require_super_admin: bool = False,
    ) -> None:
        self.tools[name] = ToolSpec(
            name=name,
            key=key,
            config_parser=parser,
            require_super_admin=require_super_admin,
        )

    def _register_all_tools(self) -> None:
        async def _empty(ctx, msg, raw):
            return {}

        async def _memory(ctx, msg, raw):
            mode = "所有"
            if _pop_flag(msg, "可刷取"):
                mode = "地图可刷取"
            elif _pop_flag(msg, "大师币"):
                mode = "大师币商店"
            return {"memory_demand_consider_unit": mode}

        async def _role_mastery(ctx, msg, raw):
            targets = " ".join(msg)
            del msg[:]
            if not targets:
                await ctx.finish("请提供职阶要求，例如：/职阶计算 攻击型-4-4.2 治疗型-所有-4.2")
            return {"role_mastery_targets": targets}

        async def _gacha_start(ctx, msg, raw):
            pool_id = msg.pop(0) if msg else ""
            cc_until_get = _pop_flag(msg, "抽到出")
            really_do = _pop_flag(msg, "开抽")
            single_ticket = _pop_flag(msg, "单抽券")
            single = _pop_flag(msg, "单抽")
            small_first = _pop_flag(msg, "编号小优先")

            current_gacha = {g.split(":")[0]: g for g in db.get_cur_gacha()}
            if pool_id not in current_gacha:
                await ctx.finish(f"未找到卡池 {pool_id}，请先发 /卡池 查询卡池id")
            pool_id = current_gacha[pool_id]
            if single_ticket and single:
                await ctx.finish("单抽券和单抽只能选一个")

            gacha_method = "单抽券" if single_ticket else ("单抽" if single else "十连")
            if not really_do:
                lines = [f"卡池：{pool_id}"]
                if cc_until_get:
                    lines.append("抽到出")
                if small_first:
                    lines.append("编号小优先")
                lines.append(f"方式：{gacha_method}")
                lines.append("确认无误后请在指令末尾加上【开抽】即可开始抽卡")
                await ctx.finish("\n".join(lines))

            return {
                "pool_id": pool_id,
                "cc_until_get": cc_until_get,
                "gacha_method": gacha_method,
                "gacha_start_auto_select_pickup_min_first": small_first,
            }

        async def _rank_fav(ctx, msg, raw):
            like_unit_only = _pop_flag(msg, "fav")
            start_rank = None
            if msg:
                try:
                    start_rank = int(msg[0])
                    del msg[0]
                except ValueError:
                    pass
            return {"start_rank": start_rank, "like_unit_only": like_unit_only}

        async def _search_unit(ctx, msg, raw):
            unit_name = msg.pop(0) if msg else ""
            unit = get_id_from_name(unit_name) if unit_name else None
            if not unit:
                await ctx.finish(f"未知角色昵称：{unit_name}")
            return {"search_unit_id": unit * 100 + 1}

        async def _ex_equip_info(ctx, msg, raw):
            return {"ex_equip_info_cb_only": _pop_flag(msg, "会战")}

        async def _redeem_unit_swap(ctx, msg, raw):
            return {"redeem_unit_swap_do": _pop_flag(msg, "开换")}

        async def _labyrinth_reroll(ctx, msg, raw):
            guild_id = 0
            if msg:
                for guild in db.labyrinth_enter_guild.values():
                    if msg[0] in guild.guild_name.replace(r"\n", ""):
                        guild_id = guild.guild_id
                        del msg[0]
                        break
            if guild_id == 0:
                names = "\n".join(g.guild_name.replace(r"\n", "") for g in db.labyrinth_enter_guild.values())
                await ctx.finish(f"未找到公会，请输入包含以下公会名字：\n{names}")
            return {"labyrinth_reroll_guild_id": guild_id}

        async def _box_table(ctx, msg, raw):
            box_all_unit = _pop_flag(msg, "所有")
            known_units = []
            unknown_units = []
            while msg:
                name = msg.pop(0)
                unit = get_id_from_name(name)
                if unit:
                    known_units.append(unit * 100 + 1)
                else:
                    unknown_units.append(name)
            if unknown_units:
                await ctx.finish(f"未知昵称：{', '.join(unknown_units)}")
            if not known_units and not box_all_unit:
                await ctx.finish("请指定角色或添加【所有】参数")
            return {"box_unit": known_units, "box_all_unit": box_all_unit}

        async def _free_gacha(ctx, msg, raw):
            gacha_id = 0
            if msg:
                try:
                    gacha_id = int(msg[0])
                    del msg[0]
                except ValueError:
                    pass
            return {
                "free_gacha_select_ids": [gacha_id],
                "today_end_gacha_no_do": False,
            }

        async def _set_my_party2(ctx, msg, raw):
            tab_start_num = 1
            party_start_num = 1
            if msg:
                try:
                    tab_start_num = int(msg[0])
                    del msg[0]
                except ValueError:
                    pass
            if msg:
                try:
                    party_start_num = int(msg[0])
                    del msg[0]
                except ValueError:
                    pass
            is_to_max = _pop_flag(msg, "拉满")
            teams_text = _recover_text_by_tokens(raw, msg)
            del msg[:]
            return {
                "tab_start_num2": tab_start_num,
                "party_start_num2": party_start_num,
                "set_my_party_text2": teams_text,
                "set_my_party2_to_max": is_to_max,
            }

        self._register_tool("公会支援", "get_clan_support_unit", _empty)
        self._register_tool("查心碎", "get_need_xinsui", _empty)
        self._register_tool("查记忆碎片", "get_need_memory", _memory)
        self._register_tool("查纯净碎片", "get_need_pure_memory", _empty)
        self._register_tool("查sp碎片", "get_need_sp_memory", _empty)
        self._register_tool("职阶计算", "role_mastery_calculation", _role_mastery)
        self._register_tool("来发十连", "gacha_start", _gacha_start, require_super_admin=True)
        self._register_tool("查装备", "get_need_equip", _rank_fav)
        self._register_tool("刷图推荐", "get_normal_quest_recommand", _rank_fav)
        self._register_tool("查缺角色", "missing_unit", _empty)
        self._register_tool("查缺称号", "missing_emblem", _empty)
        self._register_tool("查角色", "search_unit", _search_unit)
        self._register_tool("刷新box", "refresh_box", _empty)
        self._register_tool("查探险编队", "travel_team_view", _empty)
        self._register_tool("查ex装备", "ex_equip_info", _ex_equip_info)
        self._register_tool("查兑换角色碎片", "redeem_unit_swap", _redeem_unit_swap)
        self._register_tool("半月刊", "half_schedule", _empty)
        self._register_tool("黎明界开局", "labyrinth_start_reroll", _labyrinth_reroll)
        self._register_tool("查深域", "find_talent_quest", _empty)
        self._register_tool("查公会深域", "find_clan_talent_quest", _empty)
        self._register_tool("查box", "get_box_table", _box_table)
        self._register_tool("免费十连", "free_gacha", _free_gacha)
        self._register_tool("一键编队", "set_my_party2", _set_my_party2)

    async def _try_route_tool(self, ctx: QQEventContext, cleaned: str, tokens: List[str]) -> bool:
        args = list(tokens)
        head = args[0]

        export = False
        if head.startswith("导出"):
            export = True
            head = head[len("导出"):]

        use_group = False
        if head.startswith("群"):
            use_group = True
            head = head[len("群"):]

        matched_tool: Optional[ToolSpec] = None
        # Match longest tool name first to avoid prefix collisions
        for tool_name in sorted(self.tools.keys(), key=len, reverse=True):
            if head.startswith(tool_name):
                matched_tool = self.tools[tool_name]
                remainder = head[len(tool_name):]
                if remainder:
                    args[0] = remainder
                else:
                    del args[0]
                break

        if matched_tool is None:
            return False

        _, target_qid = await self._resolve_target_qid(
            ctx,
            args,
            use_group=use_group,
            require_super_if_other=matched_tool.require_super_admin,
        )

        async with usermgr.load(target_qid, readonly=True) as accmgr:
            alias, use_all = await self._select_account_alias(ctx, accmgr, args)
            # Ergonomic handling: `/查box 所有` or `/导出群查box 所有` (single "所有")
            # should also enable `box_all_unit` instead of requiring repeating "所有 所有".
            if matched_tool.key == "get_box_table" and use_all and not args:
                args.append("所有")
            config = await matched_tool.config_parser(ctx, args, cleaned)
            if args:
                await ctx.finish("未知的参数：【" + " ".join(args) + "】")

            async with accmgr.load(alias, force_use_all=use_all) as acc:
                is_admin_call = await ctx.is_admin()
                await ctx.reply_text(f"开始为 {acc.alias} 执行【{matched_tool.name}】...")
                watcher = asyncio.create_task(self._watch_validate(ctx, acc.qq))
                try:
                    res = await acc.do_from_key(config, matched_tool.key, is_admin_call)
                    if isinstance(res, list):
                        if not res:
                            await ctx.reply_text("未选择账号！请到网页端批量运行选择账号后重试")
                            return True
                        res = res[0]
                    mod_res = res.get_result()
                    if export:
                        excel_io = await export_excel(mod_res.table)
                        ts = db.format_time_safe(datetime.datetime.now())
                        filename = f"{matched_tool.name}_{acc.alias}_{ts}.xlsx"
                        await ctx.reply_excel(excel_io, filename, title=f"{acc.alias} - {matched_tool.name}")
                    else:
                        img = await drawer.draw_task_result(mod_res)
                        await ctx.reply_image(img, text=f"{acc.alias}【{matched_tool.name}】")
                except Exception as exc:
                    logger.exception("Tool %s failed for %s", matched_tool.name, acc.alias)
                    await ctx.reply_text(f"{acc.alias} 执行【{matched_tool.name}】失败：{exc}")
                finally:
                    watcher.cancel()
        return True

    # ------------------------------------------------------------------
    # JJC / PJJC Commands (full parity with jjc_server.py)
    # ------------------------------------------------------------------

    async def _parse_defend_teams(self, ctx: QQEventContext, body_text: str) -> List[List[int]]:
        defends: List[List[int]] = []
        if ctx.image_urls:
            unit_recognizer = await self._load_unit_recognizer(ctx)
            notes: List[str] = []
            preview_imgs: List[Image.Image] = []
            for idx, img_url in enumerate(ctx.image_urls, 1):
                try:
                    resp = await aiorequests.get(img_url, timeout=30)
                    resp.raise_for_status()
                    image = Image.open(BytesIO(await resp.content))
                except Exception as exc:
                    notes.append(f"图片{idx}下载失败: {exc}")
                    continue
                try:
                    box, summary = await unit_recognizer.recognize(image)
                finally:
                    image.close()
                _, summary_imgs = extract_cq_images(summary)
                preview_imgs.extend(summary_imgs)
                if not box:
                    err_text = f"图片{idx}未识别到任何队伍！"
                    if preview_imgs:
                        await ctx.finish_image(stitch_images_vertical(preview_imgs), text=err_text)
                    await ctx.finish(err_text)
                team_desc = " / ".join(
                    f"({len(team)}人) " + " ".join(db.get_unit_name(uid * 100 + 1) for uid in team)
                    for team in box
                )
                notes.append(f"图片{idx}识别: {team_desc}")
                defends += box
            if preview_imgs:
                await ctx.reply_image(stitch_images_vertical(preview_imgs), text="\n".join(notes))
            elif notes:
                await ctx.reply_text("\n".join(notes))
        else:
            compact = "".join(body_text.split())
            if not compact:
                await ctx.finish("请输入防守阵容角色昵称，或在指令中附带游戏截图！")
            enemy_ids, unknown_units = roster.parse_team(compact)
            if unknown_units:
                await ctx.finish(f"未知昵称：{unknown_units}")
            defends = [enemy_ids[i : i + 5] for i in range(0, len(enemy_ids), 5)]

        if not defends:
            await ctx.finish("未识别到任何队伍！")
        return [
            [uid if uid > 100000 else uid * 100 + 1 for uid in defend]
            for defend in defends
        ]

    async def _format_pjjc_candidates(
        self,
        candidates: List[List[JJCRecord]],
        limit: int = 5,
    ) -> Tuple[List[str], Optional[Image.Image]]:
        top = candidates[:limit]
        if not top:
            return [], None
        formatted = [
            "\n".join(res.description(include_attack=True, include_defend=False) for res in group)
            for group in top
        ]
        img = await drawer.draw_pjjc_suggestion(top)
        return formatted, img

    async def _try_route_jjc(
        self,
        ctx: QQEventContext,
        cleaned: str,
        head_lower: str,
        rest: List[str],
    ) -> bool:
        # Exact hot-team queries
        if head_lower == "jjc热门防守" and not rest:
            teams = await jjc_server.get_hot_defend_teams(days=7, limit=8)
            await ctx.finish(_format_hot_teams("近7天JJC热门防守 Top 8", teams, limit=8))
            return True
        if head_lower == "jjc热门进攻" and not rest:
            teams = await jjc_server.get_hot_attack_teams(days=7, limit=8)
            await ctx.finish(_format_hot_teams("近7天JJC热门进攻 Top 8", teams, limit=8))
            return True
        if head_lower == "pjjc热门防守" and not rest:
            teams = await jjc_server.get_hot_defend_teams(days=7, limit=32)
            combos = _build_pjjc_hot_combinations(teams, limit=8)
            await ctx.finish(_format_pjjc_hot_combinations("近7天PJJC热门防守组合 Top 8", combos))
            return True
        if head_lower == "pjjc热门进攻" and not rest:
            teams = await jjc_server.get_hot_attack_teams(days=7, limit=32)
            combos = _build_pjjc_hot_combinations(teams, limit=8)
            await ctx.finish(_format_pjjc_hot_combinations("近7天PJJC热门进攻组合 Top 8", combos))
            return True

        # Prefix JJC commands (supports both `/jjc建议 角色...` and `/jjc建议角色...`)
        lower_cleaned = cleaned.lower()
        for prefix_key, handler in (
            ("pjjc盲打", self._cmd_pjjc_blind),
            ("jjc盲打", self._cmd_jjc_blind),
            ("jjc矩阵", self._cmd_jjc_matrix),
            ("jjc建议", self._cmd_jjc_suggestion),
            ("jjc模拟", self._cmd_jjc_simulator),
        ):
            if lower_cleaned.startswith(prefix_key):
                body = cleaned[len(prefix_key):].strip()
                await handler(ctx, body)
                return True
        return False

    async def _cmd_jjc_blind(self, ctx: QQEventContext, body: str) -> None:
        defends = await self._parse_defend_teams(ctx, body)
        attacks = await asyncio.gather(
            *[jjc_server.pick_confidence_attack_team(defend) for defend in defends]
        )
        hot_teams = await jjc_server.get_hot_attack_teams(days=7, limit=8)
        attacks.append([t.team for t in hot_teams])
        if attacks:
            counts = "+".join(str(len(t)) for t in attacks)
            await ctx.reply_text(
                "防守方「"
                + "\n".join(format_team_name(deck) for deck in defends)
                + f"」\n根据历史数据分析，筛选了{counts}支进攻队伍，正在组合中..."
            )
        deduped = [list(team) for team in dict.fromkeys(tuple(team) for group in attacks for team in group)]
        if not deduped:
            await ctx.finish("未筛到可用的进攻队伍")

        result = await jjc_server.build_jjc_matrix(attacks=deduped, defends=defends)
        result = result.truncate(8)
        text = _truncate_caption(format_matrix_text(results=result))
        matrix_img = await drawer.draw_jjc_blind_matrix(result=result)
        await ctx.reply_image(matrix_img, text=text)

    async def _cmd_jjc_matrix(self, ctx: QQEventContext, body: str) -> None:
        parts = re.split(r"vs", "".join(body.split()), flags=re.IGNORECASE)
        if len(parts) != 2:
            await ctx.finish("请指定双方角色，格式如：/jjc矩阵 角色1 角色2 vs 角色A 角色B")
        attacks_flat, unknown_a = roster.parse_team(parts[0])
        defends_flat, unknown_d = roster.parse_team(parts[1])
        unknown = unknown_a + unknown_d
        if unknown:
            await ctx.finish(f"未知昵称：{unknown}")

        attacks = [attacks_flat[i : i + 5] for i in range(0, len(attacks_flat), 5)]
        defends = [defends_flat[i : i + 5] for i in range(0, len(defends_flat), 5)]
        if not attacks or not defends:
            await ctx.finish("请指定双方角色，格式如：/jjc矩阵 角色1 角色2 vs 角色A 角色B")
        if len(attacks) > BLIND_MAX_DEFEND_TEAMS or len(defends) > BLIND_MAX_DEFEND_TEAMS:
            await ctx.finish(f"jjc矩阵进攻和防守阵容数量都不能超过{BLIND_MAX_DEFEND_TEAMS}队")

        await ctx.reply_text(
            f"识别到进攻{len(attacks)}队、防守{len(defends)}队，开始计算矩阵，共{len(attacks) * len(defends)}组对阵..."
        )
        result = await jjc_server.build_jjc_matrix(attacks=attacks, defends=defends)
        text = _truncate_caption(format_matrix_text(results=result))
        matrix_img = await drawer.draw_jjc_blind_matrix(result=result)
        await ctx.reply_image(matrix_img, text=text)

    async def _cmd_pjjc_blind(self, ctx: QQEventContext, body: str) -> None:
        defends = await self._parse_defend_teams(ctx, body)
        attacks = await asyncio.gather(
            *[jjc_server.pick_confidence_attack_team(defend) for defend in defends]
        )
        hot_teams = await jjc_server.get_hot_attack_teams(days=7, limit=8)
        attacks.append([t.team for t in hot_teams])
        if attacks:
            counts = "+".join(str(len(t)) for t in attacks)
            await ctx.reply_text(
                "防守方「"
                + "\n".join(format_team_name(deck) for deck in defends)
                + f"」\n根据历史数据分析，筛选了{counts}支进攻队伍，正在组合中..."
            )
        deduped = [list(team) for team in dict.fromkeys(tuple(team) for group in attacks for team in group)]
        if not deduped:
            await ctx.finish("未筛到可用的进攻队伍")

        result = await jjc_server.build_pjjc_matrix(attacks=deduped, defends=defends)
        if not result.attacks:
            await ctx.finish("未找到角色无冲突的三队组合")
        result = result.truncate(8)
        text = _truncate_caption(format_pjjc_blind_groups_text(result=result))
        pjjc_img = await drawer.draw_pjjc_blind_matrix(result=result)
        await ctx.reply_image(pjjc_img, text=text)

    async def _cmd_jjc_suggestion(self, ctx: QQEventContext, body: str) -> None:
        defends = await self._parse_defend_teams(ctx, body)
        if len(defends) > 3:
            await ctx.finish("JJC/PJJC建议最多支持3队防守阵容")
        if any(len(team) != 5 or len(set(team)) != 5 for team in defends):
            await ctx.finish("每队请选择5位不同的角色")

        if len(defends) == 1:
            enemy_ids = defends[0]
            await ctx.reply_text(f"防守方「{format_team_name(enemy_ids)}」\n正在获取建议...")
            try:
                results = await jjc_server.get_attack_recommendations(enemy_ids)
            except Exception as exc:
                await ctx.finish(f"获取JJC建议失败: {exc}")
                return
            if not results:
                await ctx.finish("未找到可行的拆法")
            msg = "推荐拆法:\n" + "\n".join(
                r.description(include_attack=True, include_defend=False) for r in results[:10]
            )
            img = await drawer.draw_jjc_suggestion(results[:10])
            await ctx.reply_image(img, text=_truncate_caption(msg))
        else:
            await ctx.reply_text(
                "防守方「"
                + "\n".join(format_team_name(deck) for deck in defends)
                + "」\n正在获取建议..."
            )
            try:
                candidates = await jjc_server.get_pjjc_recommendations(defends)
            except Exception as exc:
                await ctx.finish(f"获取PJJC建议失败: {exc}")
                return
            msgs, img = await self._format_pjjc_candidates(candidates)
            if not msgs or img is None:
                await ctx.finish("未找到可行的拆法")
            await ctx.reply_image(img, text=_truncate_caption("\n\n".join(msgs)))

    async def _cmd_jjc_simulator(self, ctx: QQEventContext, body: str) -> None:
        parts = re.split(r"vs", "".join(body.split()), flags=re.IGNORECASE)
        if len(parts) != 2:
            await ctx.finish("请指定双方角色，格式如：/jjc模拟 角色1 角色2 vs 角色A 角色B")
        player_ids, unknown_a = roster.parse_team(parts[0])
        enemy_ids, unknown_d = roster.parse_team(parts[1])
        unknown = unknown_a + unknown_d
        if unknown:
            await ctx.finish(f"未知昵称：{unknown}")
        if not player_ids or not enemy_ids:
            await ctx.finish("请指定双方角色，格式如：/jjc模拟 角色1 角色2 vs 角色A 角色B")

        player_ids = [i * 100 + 1 for i in player_ids]
        enemy_ids = [i * 100 + 1 for i in enemy_ids]
        results = await jjc_server.simulate_battle_multiple(player_ids, enemy_ids, use_cache=False)

        attack_names = " ".join(db.get_unit_name(uid) for uid in player_ids)
        defense_names = " ".join(db.get_unit_name(uid) for uid in enemy_ids)
        summary = f"{attack_names} vs {defense_names}\n" + "\n".join(
            f"耗时 {r.duration:.1f}s | 结果 {eJJCStatus(r.result).name}" for r in results.results
        )
        img = await drawer.draw_jjc_vs(results.results)
        await ctx.reply_image(img, text=_truncate_caption(summary))
