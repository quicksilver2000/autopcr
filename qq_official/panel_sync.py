from __future__ import annotations

import logging
from typing import Any, Dict, List

from .api import QQAPIError, QQOfficialAPIClient
from .config import QQBotConfig

logger = logging.getLogger("qq_official.panel_sync")


def _cmd_item(name: str, desc: str, *, only_admin: bool = False) -> Dict[str, Any]:
    return {
        "name": name,
        "desc": desc,
        "type": "command",
        "only_admin": only_admin,
    }


def build_default_c2c_menu(enable_jjc: bool = True) -> Dict[str, Any]:
    """Build global C2C bottom custom menu (max 10 items, name <= 10 weighted chars)."""
    items: List[Dict[str, Any]] = [
        {"name": "一键清日常", "type": "send_message", "send_message": "/清日常"},
        {"name": "清全部小号", "type": "send_message", "send_message": "/清日常所有"},
        {"name": "日常报告", "type": "send_message", "send_message": "/日常报告"},
        {"name": "网页配置", "type": "send_message", "send_message": "/配置日常"},
        {
            "name": "账号绑定",
            "type": "menu",
            "sub_menu_items": [
                {"name": "绑定账号", "type": "send_message", "send_message": "/绑定"},
                {"name": "注册账号", "type": "send_message", "send_message": "/注册"},
                {"name": "我的账号", "type": "send_message", "send_message": "/我的账号"},
                {"name": "群绑定码", "type": "send_message", "send_message": "/群绑定码"},
            ],
        },
        {
            "name": "日常工具",
            "type": "menu",
            "sub_menu_items": [
                {"name": "当前卡池", "type": "send_message", "send_message": "/卡池"},
                {"name": "半月刊", "type": "send_message", "send_message": "/半月刊"},
                {"name": "查装备", "type": "send_message", "send_message": "/查装备"},
                {"name": "刷图推荐", "type": "send_message", "send_message": "/刷图推荐"},
                {"name": "查深域", "type": "send_message", "send_message": "/查深域"},
            ],
        },
    ]
    if enable_jjc:
        items.append(
            {
                "name": "竞技场",
                "type": "menu",
                "sub_menu_items": [
                    {"name": "热门防守", "type": "send_message", "send_message": "/jjc热门防守"},
                    {"name": "热门进攻", "type": "send_message", "send_message": "/jjc热门进攻"},
                    {"name": "PJJC防守", "type": "send_message", "send_message": "/pjjc热门防守"},
                    {"name": "PJJC进攻", "type": "send_message", "send_message": "/pjjc热门进攻"},
                ],
            }
        )
    items.append({"name": "指令帮助", "type": "send_message", "send_message": "/帮助"})
    return {"items": items[:10]}


def build_default_group_panel_items(enable_jjc: bool = True) -> List[Dict[str, Any]]:
    """Build global Group slash command panel items (max 20 items, name<=14, desc<=30 weighted chars)."""
    items: List[Dict[str, Any]] = [
        _cmd_item("绑定", "扫码绑定已有AutoPCR账号"),
        _cmd_item("注册", "扫码注册新账号并自动绑定"),
        _cmd_item("清日常", "清理默认小号日常(可选昵称)"),
        _cmd_item("清日常所有", "并行清理名下所有小号日常"),
        _cmd_item("日常报告", "查看最近一次清日常报告图"),
        _cmd_item("日常记录", "查看历史清日常状态记录"),
        _cmd_item("配置日常", "获取网页端配置二维码"),
        _cmd_item("卡池", "查看当前与近期卡池信息"),
        _cmd_item("半月刊", "查看近期活动日程半月刊"),
        _cmd_item("查装备", "查缺口装备(可选rank/fav)"),
        _cmd_item("刷图推荐", "计算缺口装备最优刷图方案"),
        _cmd_item("查角色", "查指定角色练度(填昵称)"),
        _cmd_item("查深域", "查看个人深域通关情况"),
        _cmd_item("识图", "附带截图识别角色生成编队"),
    ]
    if enable_jjc:
        items.extend(
            [
                _cmd_item("jjc建议", "输入防守或附图获取拆解建议"),
                _cmd_item("jjc盲打", "输入防守或附图生成盲打矩阵"),
                _cmd_item("pjjc盲打", "多队防守生成三队盲打矩阵"),
                _cmd_item("jjc模拟", "模拟5v5对阵(进攻 vs 防守)"),
                _cmd_item("jjc热门防守", "查看近7天JJC热门防守Top8"),
            ]
        )
    items.append(_cmd_item("帮助", "查看全部指令完整说明图"))
    return items[:20]


def build_default_c2c_panel_items(enable_jjc: bool = True) -> List[Dict[str, Any]]:
    """Build global C2C slash command panel items (max 20 items, name<=14, desc<=30 weighted chars)."""
    items: List[Dict[str, Any]] = [
        _cmd_item("绑定", "扫码或输入账号密码绑定"),
        _cmd_item("注册", "注册新AutoPCR账号并绑定"),
        _cmd_item("我的账号", "查看已绑定账号与小号列表"),
        _cmd_item("清日常", "清理默认小号日常(可选昵称)"),
        _cmd_item("清日常所有", "并行清理名下所有小号日常"),
        _cmd_item("日常报告", "查看最近一次清日常报告图"),
        _cmd_item("日常记录", "查看历史清日常状态记录"),
        _cmd_item("配置日常", "获取网页端配置二维码"),
        _cmd_item("卡池", "查看当前与近期卡池信息"),
        _cmd_item("半月刊", "查看近期活动日程半月刊"),
        _cmd_item("查装备", "查缺口装备(可选rank/fav)"),
        _cmd_item("刷图推荐", "计算缺口装备最优刷图方案"),
        _cmd_item("查角色", "查指定角色练度(填昵称)"),
        _cmd_item("查深域", "查看个人深域通关情况"),
        _cmd_item("识图", "附带截图识别角色生成编队"),
    ]
    if enable_jjc:
        items.extend(
            [
                _cmd_item("jjc建议", "输入防守或附图获取拆解建议"),
                _cmd_item("jjc盲打", "输入防守或附图生成盲打矩阵"),
                _cmd_item("pjjc盲打", "多队防守生成三队盲打矩阵"),
                _cmd_item("jjc模拟", "模拟5v5对阵(进攻 vs 防守)"),
            ]
        )
    items.append(_cmd_item("帮助", "查看全部指令完整说明图"))
    return items[:20]


def _normalize_panel_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized = []
    for item in items or []:
        normalized.append(
            {
                "name": str(item.get("name") or ""),
                "desc": str(item.get("desc") or ""),
                "type": str(item.get("type") or "command"),
                "only_admin": bool(item.get("only_admin", False)),
                **({"link": str(item["link"])} if item.get("link") else {}),
            }
        )
    return normalized


async def _sync_one_panel(
    api: QQOfficialAPIClient,
    *,
    scope: str,
    items: List[Dict[str, Any]],
    remark: str,
) -> str:
    resp = await api.list_panels(scope)
    records = resp.get("records") if isinstance(resp, dict) else []
    existing = next(
        (rec for rec in (records or []) if isinstance(rec, dict) and rec.get("target_type") == "all"),
        None,
    )
    desired_norm = _normalize_panel_items(items)

    if existing is not None:
        panel_id = str(existing.get("panel_id") or "")
        current_panel = existing.get("panel") or {}
        current_norm = _normalize_panel_items(current_panel.get("items") or [])
        if current_norm == desired_norm:
            return f"unchanged (panel_id={panel_id})"
        payload: Dict[str, Any] = {"items": items, "remark": remark}
        old_ver = current_panel.get("version")
        if old_ver is None:
            old_ver = existing.get("version")
        if old_ver is not None:
            payload["version"] = int(old_ver) + 1
        try:
            await api.update_panel(panel_id, payload)
        except QQAPIError as exc:
            if "version" in payload:
                logger.warning("PUT /v2/panels/%s with incremented version failed (%s), retrying without version", panel_id, exc)
                payload.pop("version", None)
                await api.update_panel(panel_id, payload)
            else:
                raise
        return f"updated (panel_id={panel_id}, items={len(items)})"

    created = await api.create_panel(
        scope,
        {"items": items, "remark": remark},
        target_type="all",
    )
    panel_id = created.get("panel_id", "") if isinstance(created, dict) else ""
    return f"created (panel_id={panel_id}, items={len(items)})"


async def _sync_c2c_menu(api: QQOfficialAPIClient, menu: Dict[str, Any]) -> str:
    try:
        current = await api.get_menu()
        current_items = (current.get("menu") or {}).get("items") if isinstance(current, dict) else None
        if current_items == menu.get("items"):
            return f"unchanged (items={len(menu.get('items', []))})"
    except QQAPIError as exc:
        # Some bots return 404 or empty before the first menu is set; continue to PUT.
        logger.debug("GET /v2/menu returned %s, proceeding with PUT", exc)

    await api.put_menu(menu)
    return f"updated (items={len(menu.get('items', []))})"


async def sync_menu_and_panels(
    api: QQOfficialAPIClient,
    config: QQBotConfig,
    *,
    force: bool = False,
) -> Dict[str, str]:
    """Idempotently initialize/sync QQ Official Bot C2C menu and Group/C2C command panels."""
    if not config.app_id or not config.client_secret:
        return {"skipped": "QQBOT_APPID / QQBOT_SECRET 未配置"}
    if not force and not config.sync_menu_panel:
        return {"skipped": "QQBOT_SYNC_MENU_PANEL=false"}

    results: Dict[str, str] = {}

    # 1. Group slash command panel
    try:
        results["group_panel"] = await _sync_one_panel(
            api,
            scope="group",
            items=build_default_group_panel_items(config.enable_jjc),
            remark="AutoPCR 群聊全局指令面板（自动同步）",
        )
    except Exception as exc:
        logger.warning("Failed to sync group command panel: %s", exc)
        results["group_panel"] = f"error: {exc}"

    # 2. C2C slash command panel
    try:
        results["c2c_panel"] = await _sync_one_panel(
            api,
            scope="c2c",
            items=build_default_c2c_panel_items(config.enable_jjc),
            remark="AutoPCR 单聊全局指令面板（自动同步）",
        )
    except Exception as exc:
        logger.warning("Failed to sync c2c command panel: %s", exc)
        results["c2c_panel"] = f"error: {exc}"

    # 3. C2C bottom custom menu
    try:
        results["c2c_menu"] = await _sync_c2c_menu(
            api,
            build_default_c2c_menu(config.enable_jjc),
        )
    except Exception as exc:
        logger.warning("Failed to sync c2c custom menu: %s", exc)
        results["c2c_menu"] = f"error: {exc}"

    logger.info("QQBot menu & panel sync summary: %s", results)
    return results
