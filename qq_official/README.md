# AutoPCR QQ 官方机器人插件（WebSocket 模式）

本插件完全独立于上游 `autopcr/`、`server.py`、`jjc_server.py`、`Dockerfile`、`requirements.txt` 等文件，**对原仓库 0 侵入**，未来执行 `git merge upstream/main` 不会产生冲突。

## 核心特性

- **原生 WebSocket 长连接**：基于 `aiohttp` 直接对接 QQ 开放平台 V2 Gateway（自动刷新 AccessToken、心跳维持、断线 `Resume` 重连），无需把回调接口暴露给腾讯 Webhook，适合家庭 NAS 部署。
- **充分利用你的公网隧道域名（如 `https://autopcr.simon-sun.cn`）**：
  - `/配置日常` 与极验人工验证码链接自动生成**二维码图片**发送，规避 QQ 官方纯文本 URL 拦截；
  - 图片优先使用 5MB 内 Base64（`file_data`）直传，超限或失败时自动回退到本机 `/qqbot/media/<token>` 一次性临时路由中转上传；
  - `/导出...` 生成的 Excel（`.xlsx`）通过临时随机链接 + 二维码直接扫码下载（10 分钟后自动过期）。
- **QQ 群 + 单聊（C2C）全场景支持**：
  - 安全绑定流：私聊发送 `/绑定 <QQ号> <密码>` 获取 6 位一次性群绑定码，再在群里发 `@机器人 /绑定码 <6位码>`，**全程不在群聊暴露密码**，同时兼容 QQ 群 `member_openid` 与单聊 `user_openid` 不同的特性。
- **完整保留所有业务指令与竞技场功能**：
  - 日常、定时、23 个工具与规划指令（支持 `导出`、`群`、`所有`、`批量`、管理员 `代<QQ号>`）、角色识图；
  - 全部 9 个 JJC / PJJC 指令（模拟、建议、盲打、矩阵、热门防守/进攻，均支持发文字或附带图片）。
- **兼容 QQ 开放平台「菜单与指令」**：
  - 所有指令同时兼容 `/`、`#`、无前缀；
  - 内置 `INTERACTION_CREATE` 互动事件应答与快捷按钮/自定义菜单指令映射。

---

## 1. 快速部署（GitHub Actions 构建 ARM64 镜像 + NAS Compose 推荐）

### 方式一：GitHub Actions 自动构建镜像（推荐，适合 ARM64 NAS）

1. 将插件提交推送到你 fork 仓库的 `qqbot` 分支后，[.github/workflows/build_qqbot_docker_image.yml](../.github/workflows/build_qqbot_docker_image.yml) 会自动在原生 ARM64 Runner（`ubuntu-24.04-arm`）上构建多架构镜像（`linux/arm64` + `linux/amd64`）并推送至：
   - `ghcr.io/quicksilver2000/autopcr:qqbot`（不会触发原工作流、也不覆盖 `:latest`，复用同一个 GHCR Package）
   - 也可在 GitHub 仓库 **Actions → Build And Push QQBot Docker Image → Run workflow** 手动触发构建（分支选择 `qqbot`）。
2. 如你的 GHCR 包目前为私有，请在 GitHub 个人主页 **Packages → autopcr → Package settings** 将其设为 Public，或在 NAS 上先 `docker login ghcr.io`。
3. 在 NAS 原来的 `docker-compose.yml` 同目录下直接使用 [docker-compose.qqbot.yml](../docker-compose.qqbot.yml)（直接复用你现有的 `./cache`、`./result`、`./log` 目录，所有旧账号和数据库配置无缝继承）：
   - 可将 `QQBOT_APPID`、`QQBOT_SECRET` 等填到 `.env.qqbot` 后运行：
     ```bash
     docker compose -f docker-compose.qqbot.yml --env-file .env.qqbot pull
     docker compose -f docker-compose.qqbot.yml --env-file .env.qqbot up -d
     ```
   - 或者在 NAS 的 Docker Compose 面板里直接把 `image:` 换成 `ghcr.io/quicksilver2000/autopcr:qqbot` 并加上 `QQBOT_*` 环境变量即可。
4. **健康检查**：
   浏览器或 curl 访问 `http://localhost:13200/qqbot/health`（或 `https://autopcr.simon-sun.cn/qqbot/health`），看到 `"connected": true` 即表示 WebSocket 已连上 QQ 开放平台。

> ⚠️ 安全提示：请勿把包含真实密钥的 `.env.qqbot` 提交到 Git 仓库（可把 `.env.qqbot` 加入本地 `.git/info/exclude`）。

### 方式二：本地 Python 直接运行（非 Docker）

```bash
pip install -r requirements.txt -r requirements-qqbot.txt
python3 _download_web.py
python3 _download_data.py   # 需要识图或角色图标时运行一次
python3 _qqbot_server.py
```

---

## 2. QQ 开放平台后台配置清单

前往 [QQ 开放平台](https://q.qq.com/) 对应机器人后台：

1. **开发管理 → IP 白名单**：添加你家 NAS 出口的公网 IP（如为动态家宽 IP，可通过定时脚本或开放平台控制台更新；若走固定出口 VPS 隧道则填 VPS 出口 IP）。
2. **开发管理 → 回调配置**：保持使用 **WebSocket** 模式（不要强制切换仅 Webhook）。
3. **沙箱配置**：添加你的测试 QQ 群与测试 QQ 号（沙箱阶段即可在测试群和单聊内完整使用）。

---

## 3. 「菜单与指令」推荐配置（可直接照抄到 QQ 开放平台后台）

进入 QQ 开放平台后台 → **功能配置 / 菜单与指令**，按以下推荐项填写即可在输入框输入 `/` 或点击单聊底部菜单直接唤出功能。

### A. 群聊 / 单聊「斜杠指令面板」（聊天框输入 `/` 或 `@机器人` 弹出）

| 指令名称 | 使用场景 | 指令说明（描述） | 是否带参数 | 效果说明 |
|---|---|---|---|---|
| `/清日常` | 群聊 & 单聊 | 清理当前绑定账号的日常（可选填小号昵称） | 选填 | 执行日常并出报告图 |
| `/清日常所有` | 群聊 & 单聊 | 清理名下所有小号的日常 | 无 | 并行清所有小号并汇总出图 |
| `/日常报告` | 群聊 & 单聊 | 查看最近一次清日常报告（可填 `0~3`） | 选填 | 发送上次日常报告图 |
| `/日常记录` | 群聊 & 单聊 | 查看历史清日常状态记录 | 无 | 发送状态汇总表 |
| `/配置日常` | 群聊 & 单聊 | 获取 AutoPCR 网页配置二维码 | 无 | 发送登录页二维码 |
| `/卡池` | 群聊 & 单聊 | 查看当前与近期卡池信息 | 无 | 输出卡池 ID 与时间 |
| `/半月刊` | 群聊 & 单聊 | 查看近期活动日程半月刊 | 无 | 发送日程图 |
| `/查装备` | 群聊 & 单聊 | 查询角色缺口装备（可选 `rank` / `fav`） | 选填 | 输出缺口装备表图 |
| `/刷图推荐` | 群聊 & 单聊 | 根据装备缺口计算最优刷图方案 | 选填 | 输出刷图推荐图 |
| `/查角色` | 群聊 & 单聊 | 查询指定角色练度（填角色昵称） | 必填 | 输出角色详细练度 |
| `/查深域` | 群聊 & 单聊 | 查看个人深域通关进度 | 无 | 输出深域进度图 |
| `/识图` | 群聊 & 单聊 | 附带游戏阵容截图识别角色并生成编队文本 | 附带图片 | OCR 识图输出编队指令 |
| `/jjc建议` | 群聊 & 单聊 | 输入防守阵容或发图，AI 推荐拆解阵容 | 必填/附图 | 推荐 JJC/PJJC 进攻队 |
| `/jjc盲打` | 群聊 & 单聊 | 根据防守阵容生成盲打胜率矩阵 | 必填/附图 | 输出盲打矩阵图 |
| `/pjjc盲打` | 群聊 & 单聊 | 针对多队防守生成无冲突三队盲打方案 | 必填/附图 | 输出 PJJC 盲打矩阵图 |
| `/jjc模拟` | 群聊 & 单聊 | 模拟指定对阵（格式：`进攻 vs 防守`） | 必填 | 调用模拟器返回胜负与耗时 |
| `/jjc热门防守` | 群聊 & 单聊 | 查看近7天 JJC 热门防守 Top 8 | 无 | 文本列出热门防守 |
| `/jjc热门进攻` | 群聊 & 单聊 | 查看近7天 JJC 热门进攻 Top 8 | 无 | 文本列出热门进攻 |
| `/pjjc热门防守` | 群聊 & 单聊 | 查看近7天 PJJC 热门防守三队组合 | 无 | 文本列出热门防守组合 |
| `/我的账号` | 群聊 & 单聊 | 查看当前绑定状态与小号列表 | 无 | 输出绑定与小号信息 |
| `/帮助` | 群聊 & 单聊 | 查看全部指令说明图 | 无 | 发送完整帮助图 |

### B. 单聊「自定义底部菜单」（C2C 窗口底部，最多 10 项）

建议配置为「点击发送文本消息」模式（最通用、无需额外按钮权限）：

| 菜单按钮文案 | 动作类型 | 发送内容（或回调 `feature_id`） |
|---|---|---|
| 一键清日常 | 发送文本 | `/清日常`（回调键：`daily`） |
| 清全部小号 | 发送文本 | `/清日常所有`（回调键：`daily_all`） |
| 日常报告 | 发送文本 | `/日常报告`（回调键：`daily_report`） |
| 网页配置 | 发送文本 | `/配置日常`（回调键：`config`） |
| 获取群绑定码 | 发送文本 | `/群绑定码` |
| 当前卡池 | 发送文本 | `/卡池`（回调键：`gacha`） |
| 半月刊 | 发送文本 | `/半月刊`（回调键：`schedule`） |
| JJC热门防守 | 发送文本 | `/jjc热门防守`（回调键：`jjc_hot_def`） |
| 我的账号 | 发送文本 | `/我的账号`（回调键：`my_account`） |
| 指令帮助 | 发送文本 | `/帮助`（回调键：`help`） |

> 如果你在开放平台将某些菜单项配置为「回调事件（`INTERACTION_CREATE`）」，插件已内置上面括号中的 `feature_id` 默认映射，并会在 3 秒内自动调用 `PUT /interactions/{id}` 响应，你也可以通过环境变量 `QQBOT_INTERACTION_MAP` 自定义任意映射 JSON。

---

## 4. 首次注册与绑定流程（无需私聊，群内扫码即可）

1. **群友在 QQ 群内直接发送**：
   - 已有 AutoPCR 网页账号：`@机器人 /绑定`
   - 新用户：`@机器人 /注册`
2. 机器人会回复一张 **5 分钟有效、一次性专属二维码**（不会在群里暴露任何密码）。
3. 群友在手机 QQ 长按识别二维码，在打开的网页中即可：
   - **绑定已有账号**（输入 QQ 号 + 网页密码）；或
   - **一键注册新账号并自动绑定**（输入 QQ 号 + 设置密码，提交后页面直接提供跳转 `/daily/login` 的按钮去添加游戏小号）。
4. **管理员兜底代绑（可选）**：如极个别群友不便扫码，让其发 `@机器人 /我的id`，管理员发送 `@机器人 /代绑 <对方OpenID> <QQ号>` 即可。
5. **群公会账号（可选，管理员专用）**：在群内发送 `@机器人 /绑定群 <群号>` 后，即可使用 `/群查box`、`/群查深域`、`/导出群查装备` 等群账号指令。

---

## 5. 未来同步原仓库更新（零冲突）

推荐保持 `main` 分支与上游 `cc004/autopcr:main` 100% 一致，插件代码留在 `qqbot` 分支：

1. 在 GitHub 你的 fork 仓库页面点击 **Sync fork → Update branch**，一键将 `main` 快进同步至最新上游版本；
2. 本地拉取并合并到 `qqbot` 分支，推送后会自动重新构建最新 ARM64 镜像：
   ```bash
   git fetch origin
   git checkout qqbot
   git merge origin/main
   git push origin qqbot
   ```

因为本插件所有代码都在新增文件（`qq_official/`、`_qqbot_server.py`、`requirements-qqbot.txt`、`.env.qqbot.example`、`Dockerfile.qqbot`、`docker-compose.qqbot.yml`、`.github/workflows/build_qqbot_docker_image.yml`）中，合并上游更新不会发生冲突。
