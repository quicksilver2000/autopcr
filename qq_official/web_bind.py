from __future__ import annotations

import html
import logging
import time
from typing import Optional

from quart import Blueprint, Response, request

from .config import QQBotConfig
from .storage import BindingStore, QID_PATTERN

logger = logging.getLogger("qq_official.web_bind")


def _render_expired_page() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>AutoPCR 账号绑定</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 24px 16px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: #f3f5f9; color: #1f2937; display: flex; justify-content: center; align-items: center; min-height: 100vh; }
  .card { width: 100%; max-width: 420px; background: #fff; border-radius: 16px; padding: 28px 24px; box-shadow: 0 10px 30px rgba(15,23,42,0.08); text-align: center; }
  .icon { font-size: 42px; margin-bottom: 12px; }
  h1 { margin: 0 0 10px; font-size: 20px; }
  p { margin: 0 0 18px; color: #4b5563; line-height: 1.6; font-size: 14px; }
  .cmd { display: inline-block; background: #eef2ff; color: #3730a3; padding: 4px 10px; border-radius: 8px; font-weight: 600; }
  a.btn { display: inline-block; margin-top: 8px; padding: 10px 18px; background: #2563eb; color: #fff; text-decoration: none; border-radius: 10px; font-size: 14px; font-weight: 600; }
</style>
</head>
<body>
  <div class="card">
    <div class="icon">⏳</div>
    <h1>绑定链接已失效或已使用</h1>
    <p>为保障账号安全，每个绑定二维码仅在 5 分钟内有效且只能使用一次。<br>请回到 QQ 群重新发送 <span class="cmd">@机器人 /绑定</span> 或 <span class="cmd">@机器人 /注册</span> 获取新的二维码。</p>
    <a class="btn" href="/daily/login">前往 AutoPCR 网页端</a>
  </div>
</body>
</html>"""


def _render_bind_page(
    token: str,
    *,
    default_mode: str,
    allow_register: bool,
    scene: str,
    ttl_left_sec: int,
    existing_qid: Optional[str],
) -> str:
    safe_token = html.escape(token, quote=True)
    active_mode = "register" if (default_mode == "register" and allow_register) else "bind"
    scene_label = "QQ 群聊" if scene == "group" else "QQ 私聊"
    ttl_min = max(1, (ttl_left_sec + 59) // 60)
    existing_banner = ""
    if existing_qid:
        existing_banner = (
            f'<div class="notice info">当前聊天已绑定账号 <b>{html.escape(existing_qid)}</b>，'
            f'重新提交将覆盖为新账号。</div>'
        )
    reg_tab_html = (
        f'<button type="button" class="tab {"active" if active_mode == "register" else ""}" '
        f'data-mode="register">注册新账号并绑定</button>'
        if allow_register
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>AutoPCR QQ 账号绑定</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 20px 14px 36px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: #f3f5f9; color: #111827; display: flex; justify-content: center; align-items: flex-start; min-height: 100vh; }}
  .card {{ width: 100%; max-width: 440px; background: #fff; border-radius: 16px; padding: 24px 20px; box-shadow: 0 10px 30px rgba(15,23,42,0.08); margin-top: 12px; }}
  .header {{ text-align: center; margin-bottom: 18px; }}
  .header h1 {{ margin: 0 0 6px; font-size: 20px; color: #111827; }}
  .header .sub {{ margin: 0; font-size: 13px; color: #6b7280; }}
  .notice {{ font-size: 13px; line-height: 1.5; padding: 10px 12px; border-radius: 10px; margin-bottom: 14px; }}
  .notice.warn {{ background: #fffbeb; color: #92400e; border: 1px solid #fde68a; }}
  .notice.info {{ background: #eff6ff; color: #1e40af; border: 1px solid #bfdbfe; }}
  .tabs {{ display: flex; gap: 8px; background: #f3f4f6; padding: 4px; border-radius: 12px; margin-bottom: 18px; }}
  .tab {{ flex: 1; border: none; background: transparent; padding: 10px 8px; border-radius: 9px; font-size: 14px; font-weight: 600; color: #4b5563; cursor: pointer; transition: all .15s; }}
  .tab.active {{ background: #fff; color: #2563eb; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }}
  .field {{ margin-bottom: 14px; }}
  .field label {{ display: block; font-size: 13px; font-weight: 600; color: #374151; margin-bottom: 6px; }}
  .field input {{ width: 100%; padding: 11px 12px; font-size: 15px; border: 1px solid #d1d5db; border-radius: 10px; outline: none; transition: border-color .15s; }}
  .field input:focus {{ border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37,99,235,0.12); }}
  .hint {{ font-size: 12px; color: #6b7280; margin-top: 4px; }}
  .btn {{ width: 100%; padding: 12px; border: none; border-radius: 10px; background: #2563eb; color: #fff; font-size: 15px; font-weight: 600; cursor: pointer; margin-top: 6px; }}
  .btn:disabled {{ background: #93c5fd; cursor: not-allowed; }}
  .btn.secondary {{ display: block; text-align: center; text-decoration: none; background: #10b981; margin-top: 12px; }}
  .msg {{ margin-top: 12px; font-size: 13px; padding: 10px 12px; border-radius: 10px; display: none; line-height: 1.5; }}
  .msg.error {{ display: block; background: #fef2f2; color: #b91c1c; border: 1px solid #fecaca; }}
  .msg.ok {{ display: block; background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0; }}
  .hidden {{ display: none; }}
  .success-box {{ text-align: center; padding: 10px 4px; }}
  .success-box .icon {{ font-size: 46px; margin-bottom: 8px; }}
  .success-box h2 {{ margin: 0 0 8px; font-size: 19px; color: #065f46; }}
  .success-box p {{ margin: 0 0 12px; font-size: 14px; color: #374151; line-height: 1.6; }}
  .cmd {{ display: inline-block; background: #eef2ff; color: #3730a3; padding: 2px 8px; border-radius: 6px; font-weight: 600; }}
</style>
</head>
<body>
  <div class="card">
    <div id="form-view">
      <div class="header">
        <h1>AutoPCR 账号绑定</h1>
        <p class="sub">来源：{scene_label} · 约 {ttl_min} 分钟内有效</p>
      </div>

      <div class="notice warn">
        请确认此二维码是由<b>您本人</b>刚刚在 QQ 中向机器人发起的。账号密码仅通过 HTTPS 提交，不会出现在 QQ 聊天记录中。
      </div>
      {existing_banner}

      <div class="tabs">
        <button type="button" class="tab {"active" if active_mode == "bind" else ""}" data-mode="bind">绑定已有账号</button>
        {reg_tab_html}
      </div>

      <form id="bind-form" autocomplete="off">
        <div class="field">
          <label for="qid">AutoPCR 账号（QQ 号）</label>
          <input id="qid" name="qid" type="text" inputmode="numeric" placeholder="请输入 5~12 位数字 QQ 号" required>
          <div class="hint">与 AutoPCR 网页端登录使用的 QQ 号一致</div>
        </div>

        <div class="field">
          <label for="password" id="pwd-label">{"网页登录密码" if active_mode == "bind" else "设置网页登录密码"}</label>
          <input id="password" name="password" type="password" placeholder="请输入密码" required>
        </div>

        <div class="field {"" if active_mode == "register" else "hidden"}" id="confirm-group">
          <label for="confirm_password">确认密码</label>
          <input id="confirm_password" name="confirm_password" type="password" placeholder="请再次输入密码">
          <div class="hint">此密码仅用于登录 AutoPCR 网页后台，请勿直接填 QQ 密码</div>
        </div>

        <button type="submit" class="btn" id="submit-btn">{"注册并立即绑定" if active_mode == "register" else "确认绑定"}</button>
        <div class="msg" id="feedback"></div>
      </form>
    </div>

    <div id="success-view" class="success-box hidden">
      <div class="icon">✅</div>
      <h2 id="success-title">绑定成功！</h2>
      <p id="success-desc"></p>
      <p>现在可以回到 QQ 群直接发送：<br><span class="cmd">@机器人 /清日常</span> <span class="cmd">@机器人 /帮助</span></p>
      <a class="btn secondary" href="/daily/login">前往 AutoPCR 网页端配置日常</a>
    </div>
  </div>

<script>
(function() {{
  let mode = "{active_mode}";
  const tabs = document.querySelectorAll(".tab");
  const confirmGroup = document.getElementById("confirm-group");
  const confirmInput = document.getElementById("confirm_password");
  const pwdLabel = document.getElementById("pwd-label");
  const submitBtn = document.getElementById("submit-btn");
  const feedback = document.getElementById("feedback");
  const form = document.getElementById("bind-form");

  function setMode(nextMode) {{
    mode = nextMode;
    tabs.forEach(t => t.classList.toggle("active", t.dataset.mode === mode));
    const isReg = mode === "register";
    confirmGroup.classList.toggle("hidden", !isReg);
    confirmInput.required = isReg;
    pwdLabel.textContent = isReg ? "设置网页登录密码" : "网页登录密码";
    submitBtn.textContent = isReg ? "注册并立即绑定" : "确认绑定";
    feedback.className = "msg";
    feedback.textContent = "";
  }}

  tabs.forEach(t => t.addEventListener("click", () => setMode(t.dataset.mode)));

  form.addEventListener("submit", async (e) => {{
    e.preventDefault();
    feedback.className = "msg";
    feedback.textContent = "";
    const qid = document.getElementById("qid").value.trim();
    const password = document.getElementById("password").value;
    const confirmPassword = confirmInput.value;

    if (mode === "register" && password !== confirmPassword) {{
      feedback.className = "msg error";
      feedback.textContent = "两次输入的密码不一致，请重新确认。";
      return;
    }}

    submitBtn.disabled = true;
    const oldText = submitBtn.textContent;
    submitBtn.textContent = "提交中...";
    try {{
      const resp = await fetch("/qqbot/bind/{safe_token}", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          action: mode,
          qid: qid,
          password: password,
          confirm_password: confirmPassword
        }})
      }});
      const data = await resp.json();
      if (!resp.ok || !data.ok) {{
        feedback.className = "msg error";
        feedback.textContent = data.message || "操作失败，请检查输入后重试。";
        submitBtn.disabled = false;
        submitBtn.textContent = oldText;
        return;
      }}
      document.getElementById("form-view").classList.add("hidden");
      document.getElementById("success-view").classList.remove("hidden");
      document.getElementById("success-title").textContent = mode === "register" ? "注册并绑定成功！" : "绑定成功！";
      document.getElementById("success-desc").textContent =
        "已将当前 QQ 账号关联至 AutoPCR 账号：" + data.qid + "。如果尚未添加游戏小号，请点击下方按钮登录网页端配置。";
    }} catch (err) {{
      feedback.className = "msg error";
      feedback.textContent = "网络请求失败：" + err;
      submitBtn.disabled = false;
      submitBtn.textContent = oldText;
    }}
  }});
}})();
</script>
</body>
</html>"""


def register_web_bind_routes(
    bp: Blueprint,
    storage: BindingStore,
    config: Optional[QQBotConfig] = None,
) -> None:
    """Attach GET/POST /qqbot/bind/<token> routes onto the qq_official Blueprint."""

    @bp.route("/bind/<string:token>", methods=["GET"])
    async def web_bind_page(token: str):
        sess = storage.get_web_bind_session(token)
        if sess is None:
            return Response(
                _render_expired_page(),
                status=410,
                mimetype="text/html; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )
        from autopcr.constants import ALLOW_REGISTER

        ttl_left = max(1, int(sess.expires_at - time.monotonic()))
        existing_qid = storage.get_user_qid(sess.openid)
        page = _render_bind_page(
            token,
            default_mode=sess.default_mode,
            allow_register=bool(ALLOW_REGISTER),
            scene=sess.scene,
            ttl_left_sec=ttl_left,
            existing_qid=existing_qid,
        )
        return Response(
            page,
            status=200,
            mimetype="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @bp.route("/bind/<string:token>", methods=["POST"])
    async def web_bind_submit(token: str):
        sess = storage.get_web_bind_session(token)
        if sess is None:
            return {"ok": False, "message": "绑定链接已过期或已失效，请回群重新发送 /绑定"}, 410

        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            form = await request.form
            data = dict(form)

        action = str(data.get("action") or "bind").strip().lower()
        qid = str(data.get("qid") or "").strip()
        password = str(data.get("password") or "")
        confirm_password = str(data.get("confirm_password") or "")

        if not QID_PATTERN.fullmatch(qid):
            return {"ok": False, "message": "账号 ID 格式错误，请输入 5~12 位数字 QQ 号"}, 400
        if not password:
            return {"ok": False, "message": "请输入密码"}, 400

        from autopcr.constants import ALLOW_REGISTER
        from autopcr.module.accountmgr import instance as usermgr

        if action == "register":
            if not ALLOW_REGISTER:
                return {"ok": False, "message": "当前服务器已关闭新用户注册，请联系管理员"}, 403
            if confirm_password and password != confirm_password:
                return {"ok": False, "message": "两次输入的密码不一致"}, 400
            if len(password) < 4:
                return {"ok": False, "message": "密码长度至少需要 4 位"}, 400
            if qid in set(usermgr.qids()):
                return {"ok": False, "message": f"账号 {qid} 已存在，请切换到「绑定已有账号」直接绑定"}, 400
            try:
                usermgr.create(qid, password)
            except Exception as exc:
                return {"ok": False, "message": f"注册失败：{exc}"}, 400
        elif action == "bind":
            if not usermgr.validate_password(qid, password):
                remaining = await storage.record_web_bind_failure(token)
                if remaining <= 0:
                    return {
                        "ok": False,
                        "message": "密码错误次数过多，当前链接已失效，请回群重新发送 /绑定",
                    }, 400
                return {
                    "ok": False,
                    "message": f"QQ 号或密码错误（若未注册请切换「注册新账号」，还可尝试 {remaining} 次）",
                }, 400
            if not usermgr.check_enabled(qid):
                return {"ok": False, "message": "该账号已被管理员禁用，请联系管理员"}, 403
        else:
            return {"ok": False, "message": "未知操作类型"}, 400

        completed = await storage.complete_web_bind(token, qid)
        if completed is None:
            return {"ok": False, "message": "绑定链接已过期或已被使用，请回群重新发送 /绑定"}, 410

        logger.info(
            "Web bind succeeded: action=%s scene=%s openid=%s -> qid=%s",
            action,
            completed.scene,
            completed.openid,
            qid,
        )
        return {
            "ok": True,
            "qid": qid,
            "login_url": "/daily/login",
            "message": "注册并绑定成功！" if action == "register" else "绑定成功！",
        }, 200
