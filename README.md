<div align="center">

# wechat-linux-tg

**官方原版 Linux 微信 4.x ↔ Telegram（纯 Bot API 免 `API_ID` / MTProto 双模）独立双向桥接服务**

零进程注入 · `2 GiB+` VPS 轻量常驻 · `amd64 / arm64` 双架构 · 防发错群双重闭环

[![Build & Publish GHCR Images](https://github.com/SpeedupMaster/wechat-linux-tg/actions/workflows/image.yml/badge.svg)](https://github.com/SpeedupMaster/wechat-linux-tg/actions/workflows/image.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform linux/amd64 | linux/arm64](https://img.shields.io/badge/platform-linux%2Famd64%20%7C%20linux%2Farm64-2496ED?logo=docker&logoColor=white)](./compose.yaml)
[![RAM Caps 2048M + 768M](https://img.shields.io/badge/RAM_Caps-2048M_%2B_768M-2EA043)](./compose.yaml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

[核心特性](#核心特性) · [快速部署](#快速部署) · [功能速览](#功能速览) · [路由模式](#路由模式) · [常用命令](#常用命令) · [进阶配置](#进阶配置) · [架构原理](#架构原理) · [排障与迁移](#排障与迁移)

</div>

---

## 核心特性

| 安全与隔离底座 | 可靠性与交互体验 |
| :--- | :--- |
| 🛡️ **100% 零注入抗风控**<br>直跑未修改的官方 `WeChatLinux` 安装包并清空 `LD_PRELOAD`；仅以只读方式恢复数据库密钥，可选网卡层 `tun2socks` 透明代理，微信进程零感知。 | 🎯 **防发错群双重闭环**<br>单一异步锁串行调度 UI，外发前强制通过 AT-SPI2 核验聊天顶栏标题（不匹配立即 `Escape` 中止），外发后回查数据库确认真实落库。 |
| 🪶 **2 GiB VPS 轻量常驻**<br>剔除重型桌面与视觉模型，精简为 `Xtigervnc + Openbox + AT-SPI2`；双容器硬限额 `2048M + 768M`，内置周期性内存整理与空闲渲染进程回收。 | ⚡ **原生级双向富体验**<br>Telethon `User + Bot` 双引擎突破体积限制，支持高清分享卡、原生语音条、透明动态贴纸、合并转发阅读器及**朋友圈 / 通讯录 Mini App**。 |

---

## 快速部署

### 前置准备

- **服务器**：`x86_64`（`linux/amd64`）或 `aarch64`（`linux/arm64`）Linux VPS，建议内存 `≥ 2 GiB`，已安装 Docker 与 Docker Compose v2。
- **Telegram Bot（必填）**：私聊 [@BotFather](https://t.me/BotFather) 发送 `/newbot` 获取 `TG_BOT_TOKEN`（**仅填此项即可直接启动纯 HTTP Bot API 话题模式，免申请 `API_ID`**）。
- **Telegram API（可选进阶）**：前往 [my.telegram.org/apps](https://my.telegram.org/apps) 获取 `TG_API_ID` 与 `TG_API_HASH`，启用个人号 MTProto 增强（解锁自动新建独立群组、手机端自发消息右对齐、删消息联动撤回；后续随时补填也可无损平滑升级）。

> [!IMPORTANT]
> 创建 Bot 后，务必在 `@BotFather` 中发送 `/setprivacy` → 选择你的 Bot → **`Disable`**（关闭群组隐私模式），否则机器人在群聊中无法接收普通消息。

### 1. 初始化配置

```bash
git clone https://github.com/SpeedupMaster/wechat-linux-tg.git
cd wechat-linux-tg
chmod +x setup.sh && ./setup.sh
```

编辑生成的 `.env`（权限已自动设为 `0600`），至少填入 `TG_BOT_TOKEN`（`TG_API_ID` 与 `TG_API_HASH` 可留空走纯 Bot API 模式，或一并填入启用 MTProto 双客户端）：

```dotenv
TG_BOT_TOKEN=123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij
# 可选：留空 = 纯 HTTP Bot API 模式（默认 topics）；填入 = 启用 Telethon 个人号增强
TG_API_ID=
TG_API_HASH=
```

### 2. 启动容器

推荐使用 GitHub Actions 预构建的多架构镜像，免编译秒级启动：

```bash
docker compose pull
docker compose up -d
```

<details>
<summary>🛠️ 可选：从本地源码构建镜像（自定义代码或锁定微信安装包 SHA-256）</summary>

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

</details>

### 3. 安全配对与登录

1. **绑定主人账号**：查看日志获取一次性防抢绑配对码，私聊 Bot 发送 `/login <配对码>`：
   ```bash
   docker compose logs tg-bridge | grep "PAIRING CODE"
   ```
2. **（仅配置了 `TG_API_ID` 时）登录 Telegram 个人号**：私聊 Bot 发送 `/login tg`（内联数字键盘输入，聊天不留明文），或发送 `/login tg qr` 用手机 TG 扫码授权；纯 Bot API 模式下跳过此步。
3. **扫码登录微信**：私聊 Bot 发送 `/login`，用手机微信扫描返回的二维码（已登录过会自动点击「进入微信」重登）。完成后发 `/status` 即可查看就绪状态。

<details>
<summary>🖥️ 可选：遇到新设备滑块或安全验证？通过 SSH 隧道打开应急桌面</summary>

容器内 `noVNC` 严格仅监听宿主机 `127.0.0.1:6080`。除私聊发送 `/screen` 秒看截图外，可在本地电脑建立 SSH 隧道交互操作：

```bash
ssh -L 6080:127.0.0.1:6080 <user>@<vps-ip>
```

随后在机器人私聊中发送 `/vnc` 获取带一次性鉴权 `token` 的本地浏览器访问链接（`http://127.0.0.1:6080/?token=...`）。

</details>

---

## 功能速览

### 消息与媒体双向互通

| 场景 | 微信 → Telegram（收信） | Telegram → 微信（发信） |
| :--- | :--- | :--- |
| **文本与 Emoji** | 微信全量小黄脸转 Unicode；手机自发消息带 `📱 我` 同步 | 直发文本；可选 Emoji 转微信小黄脸；**`//` 开头仅留作 TG 备忘不外发** |
| **引用与 `@`** | 原生回复映射 + 局部选段引用块；免打扰群 `@我` 自动破静默响铃 | 回复近期消息触发**微信原生灰色引用块**；群内发 `@昵称` 唤起真艾特 |
| **免打扰与已读** | 自动同步微信群免打扰静默投递；**手机读消息自动消 TG 未读红点** | — |
| **图片、视频与相册** | 流式解密 `.dat` 并自动聚合成 TG 相册；未落盘大文件支持按钮按需回传 | 多图/视频相册自动分块批量粘贴；**「以文件发送」静态图按微信原图送达** |
| **语音消息** | `SILK v3 → Opus` 原生可倍速语音条；支持阿里云百炼 `qwen-audio-4-asr` / Cloudflare Whisper 自动转文字 | 虚拟麦克风触发**微信原生「按住说话」语音条**（超长自动切片或回退 `.m4a`） |
| **动态表情与贴纸** | GIF 与微信 `WXGF` 透明双流自动转 `VP9 .webm` 贴纸，可归集贴纸包 | 静态 / TGS 动态 / WebM 视频贴纸自动转码为 PNG / GIF 表情发出 |
| **合并转发与 Forward** | `49/19` 渲染白底摘要卡，支持 **Mini App / 网页原生排版阅读**与离线 HTML | 单条转发还原原文件/真链接；**多选转发自动合并聊天记录文本与媒体** |
| **地理位置** | 原生 Telegram Venue 地点卡片 + 实时位置共享提醒 | `WGS-84 ↔ GCJ-02` 自动纠偏 + 免 Key 逆地理编码补全中文地址与导航短链 |
| **撤回、编辑与拍一拍** | 对方撤回实时推送引用提示；大文件上传完成自动补推正式文件 | `/recall` 或**直接删 TG 消息联动撤回**；2 分钟内编辑自动撤回重发；点 `👋` 拍一拍 |

### 微信生态增强体验

| 能力模块 | 体验亮点 |
| :--- | :--- |
| **朋友圈（通知 + Mini App）** | 好友点赞/评论实时推送至 Bot 私聊；内置朋友圈 Mini App 浏览时间线与好友相册，支持通过 Mini App 或 `/pyq` 发表纯文字、九宫格、短视频与链接动态 |
| **通讯录与新朋友验证** | 内置仿微信通讯录 Mini App（`/contacts` / `/txl`）与联系人资料页（`/info`）；新好友申请实时推送，支持 **`[✅ 通过验证]` / `[✏️ 通过并设备注]`** |
| **高清卡片与视频号直放** | Pillow 渲染 800px 微信风横版卡片（公众号多图文、小程序、个人/企微名片）；**视频号作品流式解密，在 TG 直出可播放 MP4 原视频与多图相册** |
| **社交口令净化与预取** | 自动清洗小红书、抖音、B 站、快手分享口令中的乱码与追踪参数；趁令牌有效自动预取小红书无水印多图、正文与视频，告别登录墙 |
| **转账、红包与单聊来电** | 单聊转账与红包卡片附 **`[💸 确认收款]` / `[🧧 拆开红包]`** 按钮，领取后原地变色；单聊音视频来电实时推送提示卡，结束后原地更新通话时长 |

---

## 路由模式

桥接支持两种主会话组织方式（通过 `/mode` 随时切换），并强烈建议搭配 **`/oaforum` 公众号聚合**：

| 模式 | 组织方式 | 核心特点 | 推荐人群 |
| :--- | :--- | :--- | :--- |
| **`groups`**（配置 `API_ID` 时默认） | 每个活跃好友/微信群对应一个独立 **TG 普通群** | 不占 500 超级群配额上限；独立同步微信头像；手动升级超级群自动无损迁移 | 喜欢原生 IM 独立会话列表、已配置 `TG_API_ID` 的用户 |
| **`topics`（`Main + Archive` 双群分流，纯 Bot 默认）** | 支持 **Main 主话题群**（开通知）+ **Archive 归档话题群**（静音兜底） | 免个人号自动建群；配合 `/linkmany` 多选批量挑人入主群，其余会话静默归档；删话题自动保级重建 | 纯 Bot 免 `API_ID` 用户，或微信群极多、追求零噪音收件箱的用户 |
| **`/oaforum`**（推荐叠加） | 所有 `gh_*` 公众号推送集中路由至独立话题超级群 | 与 `groups` / `topics` 均可并存（显式选入 `Main` 的重要服务号仍留在主群） | **所有用户均强烈建议启用** |

> [!TIP]
> - **推荐 `Main + Archive` 双论坛零噪音工作流**：新建两个开启 **Topics（话题）** 的 TG 超级群，均拉入 Bot 设为管理员（勾选 `Manage Topics`）→ 在主群发 `/mainforum`（保持通知开启），在归档群发 `/forum`（整个群设为静音）→ 发送 `/linkmany` 多选勾选核心亲友和工作群一键迁入主群！日常随时用 `/tomain` 与 `/toarchive` 单键升降级。
> - **开启公众号聚合**：另建一个开启 **Topics** 的超级群 → 拉入 Bot 赋予 `Manage Topics` 管理员权限 → 在群内发送 `/oaforum`。
> - **topics 模式下按需拆出独立群**：已登录 TG 个人号时可在话题内发 `/togroup` 自动新建独立群；纯 Bot 模式下也可手动建群拉入 Bot 设为管理员后发 `/link` 绑定，随时发 `/totopic` 迁回话题。

---

## 常用命令

### 6 个高频顺手技巧

- **拼音极速找人**：私聊 Bot 发 `/find zs`，即可按拼音首字母匹配「张三」并一键打开或新建 TG 会话。
- **`//` 内部备忘**：在已绑定群/话题内发送 `// 待会儿回他合同`，仅保存在 TG 作为备忘，绝不发往微信。
- **删消息即撤回**：在 TG 直接**删除单条已发消息（勾选为所有人删除）**，微信端即自动联动撤回（手机微信发出的消息同步到 TG 后同样可远程撤回）。
- **表情回应拍一拍**：在群或单聊中直接给对方消息点一个 **`👋` Emoji Reaction**，即可触发微信原生「拍一拍」。
- **群聊真 `@` 群友**：群内发 `/members`（或 `/at lisi` 拼音筛选），点按返回的 `@昵称` 复制发出即可唤起微信真艾特。
- **一键攒微信表情包**：回复任意微信表情或图片发送 `/addsticker [包名] [Emoji]`，自动转码收藏至你的专属 TG 贴纸包。

### Bot 命令速查

Bot 会自动按「私聊」与「群聊/话题」注册快捷 `/` 菜单，仅响应已绑定主人账号：

#### 导航、通讯录与朋友圈

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/contacts` | `/txl` | 打开仿微信通讯录 Mini App（浏览好友、群聊、标签、企微、公众号与新朋友） |
| `/moments [好友\|me\|ID]` | `/pyq` | 打开朋友圈 Mini App 浏览时间线/相册并发表动态（好友会话内发 `/pyq` 直达其相册） |
| `/menu [off]` | `/keyboard` | 在 Bot 私聊输入框下方显示或隐藏常驻「📸 朋友圈 / 📒 通讯录」直达 Mini App 快捷按钮 |
| `/pyq <链接> [配文]` | — | 抓取网页/公众号生成朋友圈分享草稿并发表（群/话题内也可直接**回复链接**发 `/pyq`） |
| `/find [关键词]` | `/search` | 搜索微信联系人/群聊（支持中文、备注、微信号与**拼音首字母**），点击一键打开会话 |
| `/open <关键词\|wxid>` | — | 主动为尚未发来消息的好友或微信群创建/定位 Telegram 会话 |
| `/chats [关键词]` | `/list` | 分页查看全部已绑定的微信会话列表与一键跳转链接 |
| `/info` / `/wx` | — | 在已绑定会话内打开好友资料 Mini App 或查看微信备注、微信号与原始会话 ID |
| `/members [关键词]` | `/at` | 在微信群会话内列出群成员（支持拼音筛选），点按即可复制 `@昵称` |

#### 消息操作与会话管理

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/recall` | `/revoke` | **回复**一条自己发出的消息，立即从微信端撤回 |
| `/pat` | — | **回复**对方消息触发微信「拍一拍」（单聊可直接发 `/pat`，或点 `👋` 表情回应） |
| `/addsticker [包名] [Emoji]` | — | **回复**微信表情或图片，收藏至专属 Telegram 贴纸包（满 120 张自动分卷） |
| `/rename` | `/title` | 拉取最新微信备注/群名，刷新当前群或话题标题 |
| `/avatar` | — | 重新拉取微信头像并同步为当前独立群头像 |
| `/sync` | — | 批量同步所有已绑定会话的最新标题与头像 |
| `/link [关键词\|wxid]` | — | 在当前群/话题内弹出候选列表交互式绑定，或指定 `wxid` 绑定（`topics` 模式下在独立群内绑定会自动同步头像并关闭旧话题） |
| `/linkmany [关键词]` | — | 弹出多选分页勾选面板（支持好友/群聊/已在归档/公众号筛选与拼音检索），批量创建或迁移会话至 `Main` 主话题群 |
| `/unlink` | — | 解除当前群或子话题与微信会话的绑定 |
| `/tomain` / `/toarchive` | — | 在 `topics` 模式下将当前或指定会话一键升入 `Main` 主话题群，或归档回默认 `Archive`（公众号回 `oaforum`），自动关闭旧话题保留历史 |
| `/togroup [关键词\|wxid]` | — | `topics` 模式下按需将当前话题或指定会话自动拆出为独立群组（同步标题与头像，关闭旧话题保留历史） |
| `/totopic [关键词\|wxid]` | — | `topics` 模式下将独立群绑定的会话迁回默认话题群（公众号自动回 `oaforum`） |

#### 登录、路由与运维排障

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/login` | `/wxlogin` | 微信扫码登录或已登录设备一键重登（首次配对发送 `/login <配对码>`） |
| `/login tg [qr]` | — | 授权 TG 个人号（需配置 `TG_API_ID`）：默认启动零明文数字键盘；加 `qr` 扫码 |
| `/mode [groups\|topics]` | — | 查看或切换 `groups`（独立普通群）与 `topics`（超级群多话题）模式 |
| `/mainforum [off]` | — | 在话题超级群内执行，将其绑定为开启通知的 `Main` 主话题群（传 `off` 关闭分流） |
| `/forum` | — | 在话题超级群内执行，将其绑定为 `topics` 模式默认 / `Archive` 归档总群 |
| `/oaforum [off]` | — | 在话题超级群内执行，设为 `gh_*` 公众号聚合群（传 `off` 取消） |
| `/revoke_web [all]` | — | 一键轮换签名盐作废已泄露的朋友圈/通讯录 Mini App 链接（加 `all` 含历史记录页） |
| `/status` | — | 查看微信进程 PID、登录态、数据库解密、虚拟麦克风与双论坛绑定统计 |
| `/screen` | — | 实时截取虚拟桌面完整 PNG 发回 Telegram 秒级排障 |
| `/vnc` | — | 在机器人私聊获取带一次性鉴权 `token` 的本地 SSH 隧道 `noVNC` 访问链接 |
| `/help` | — | 查看完整命令帮助 |

---

## 进阶配置

配置采用**单一职责拆分**（互不重复）：
- **`.env`**：仅存放密钥凭据、可能含账号密码的代理地址及容器编排参数（权限 `0600`，模板见 [`.env.example`](./.env.example)）。
- **`config.toml`**：存放路由模式、功能开关与媒体策略（修改后执行 `docker compose restart` 生效，模板见 [`config.example.toml`](./config.example.toml)）。

### `.env` 环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TG_BOT_TOKEN` | *必填* | Telegram Bot Token（从 `@BotFather` 获取；仅填此项即可运行纯 HTTP Bot API 模式） |
| `TG_API_ID` / `TG_API_HASH` | *空（纯 Bot 模式）* | 可选：Telegram MTProto 凭据（从 [my.telegram.org](https://my.telegram.org/apps) 获取，填入后启用个人号增强） |
| `TG_PROXY` | *空（直连）* | `tg-bridge` 连 TG 代理，支持 `socks5://user:pass@host:port` 或 `http://host:port` |
| `WECHAT_PROXY` | *空（直连）* | `wechat-box` 网卡层透明 SOCKS5 代理（`hev-socks5-tunnel` 接管，零进程注入） |
| `STT_API_KEY` | *空（关闭）* | 推荐：填入阿里云百炼国内站 API Key 后启用最新 `qwen-audio-4-asr` 微信语音转文字（兼容 `DASHSCOPE_API_KEY` 及后续扩展模型） |
| `CF_ACCOUNT_ID` / `CF_API_TOKEN` | *空（关闭）* | 备选：填入后启用 Cloudflare Workers AI（`whisper-large-v3-turbo`）语音转文字（未配 `STT_API_KEY` 时自动回退） |
| `CLOUDFLARE_TUNNEL_TOKEN` | *空（不启用）* | 配合 `--profile cloudflare` 免开端口将 Mini App / 阅读器安全暴露为 HTTPS |
| `WECHAT_HOSTNAME` | `wechat-linux` | 自定义微信「登录设备管理」显示的固定主机名（仅限字母、数字与 `-`） |
| `NOVNC_PORT` | `6080` | 宿主机仅绑定 `127.0.0.1` 的应急 `noVNC` 端口 |
| `TZ` | `Asia/Shanghai` | 双容器系统时区 |
| `WECHAT_DAT_AES_KEY` | *空（自动提取）* | 微信 4.x `V4 V2` 图片 `.dat` 16 字节 AES 密钥手动兜底（默认只读内存自动提取） |
| `WECHAT_DEB_URL` / `WECHAT_DEB_SHA256` | *空（自动）* | 仅本地源码构建（`compose.build.yaml`）时自定义微信 `.deb` 下载地址与哈希校验 |

### `config.toml` 常用参数

| 键名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `bridge.mode` | `"auto"` | 默认路由模式：`"auto"`（配了 `API_ID` 时为 `"groups"`，纯 Bot 下为 `"topics"`）、`"groups"` 或 `"topics"` |
| `bridge.main_forum_chat` / `forum_chat` / `oa_forum_chat` | *未预设* | 可选：静态预置 `Main` 主话题群、`Archive` 归档群、`OA` 公众号群的负数超级群 ID（亦可用群内命令绑定） |
| `telegram.transport` / `bot_api_base_url` / `bot_api_max_upload_mb` | `"auto"` / 官方 API / `50` | 可选：强制指定传输层（`"auto"\|"bot_api"\|"mtproto"`）或接入自建 `telegram-bot-api` 解锁 `2000 MB` 大文件 |
| `bridge.title_direct` / `title_group` | `"{name}"` / `"👥 {name}"` | 私聊与群聊对应的 Telegram 群名/话题名模板 |
| `bridge.skip_threads` | `["weixin"]` | 忽略不桥接的系统会话 ID 列表 |
| `bridge.render_image_cards` | `true` | 使用 Pillow 渲染 800px 微信风高清分享、合并转发、名片与红包转账卡片 |
| `bridge.voice_stt_auto` | `"non_muted"` | 语音自动转文字范围：`"off"` / `"direct"` / `"non_muted"`（私聊+非免打扰群）/ `"all"`（可选 `[stt]` 段自定义 `provider` / `model` / `base_url` / `prompt`） |
| `bridge.emoji_to_wechat` | `false` | 将 TG 发出的常见 Unicode Emoji（如 `🙂`）反向转为微信 `[微笑]` 代码 |
| `bridge.sticker_pack_auto` | `"off"` | 收到微信表情自动归集贴纸包策略：`"off"` / `"direct"` / `"all"` |
| `bridge.auto_relogin` | `false` | 微信掉线后随机延迟 `45~180s` 自动点「进入微信」重登一次（防顶号，1 小时冷却） |
| `bridge.web_app_url` | `""` | 内置阅读器与朋友圈 / 通讯录 Mini App 公网 HTTPS 根地址（留空不启动 HTTP 服务） |
| `bridge.web_app_name` | `""` | `@BotFather` 创建的 Mini App 短名（配置后支持 TG 内嵌弹窗打开，无需跳外部浏览器） |
| `bridge.web_app_listen` | `"127.0.0.1:8780"` | 容器内 HTTP 监听地址（配合 `cloudflared` 或宿主机反代时改为 `"0.0.0.0:8780"`） |
| `bridge.location_coord_system` | `"gcj02"` | TG 发送定位坐标基准（`"gcj02"` / `"wgs84"`）；可另配 `tencent_map_key` / `amap_key` |
| `media.native_voice_out` | `true` | TG → 微信使用虚拟麦克风发送原生「按住说话」语音条（`false` 则发 `.m4a` 文件） |
| `media.original_grace_s` | `0.0` | 普通图先落盘时额外等待高清原图（`_h.dat`）的宽限秒数（`0` 关闭） |
| `media.auto_fetch_self_images` | `true` | 对手机等其他设备同步来的自发图片自动触发原图下载 |
| `logging.level` | `"INFO"` | 日志级别：`"DEBUG"` / `"INFO"` / `"WARNING"` / `"ERROR"` |

<details>
<summary>🌐 展开查看：启用朋友圈 / 通讯录 Telegram Mini App 与内置网页阅读器（支持 Cloudflare Tunnel 免开端口）</summary>

配置 `bridge.web_app_url` 后，`tg-bridge` 会启动轻量级无状态 Web 服务（基于 Telegram `initData` HMAC-SHA256 与短期签名票据鉴权，仅配对主人本人可访问）：

- **微信朋友圈 Mini App**（`/moments`）：浏览完整时间线、好友相册、互动通知，并在线发表纯文字 / 九宫格 / 短视频 / 链接动态。
- **微信通讯录 Mini App**（`/contacts` / `/info`）：按字母索引浏览好友、群聊、标签、企业微信、公众号与新朋友申请，一键发起 TG 会话。
- **`49/19` 合并转发阅读器**（`/history/<hid>`）：1:1 还原微信原生界面（头像、跨日时间、多层嵌套栈返回、图片灯箱与 `206 Range` 视频流播）。
- **社交内容免登录直读**（`/read/<aid>`）：展示本地趁鲜预取的小红书无水印多图/视频画廊，以及抖音 / B 站无登录内嵌播放器。

**使用内置 `cloudflared` 模块免开放公网端口接入：**

1. 在 Cloudflare Zero Trust 创建 Tunnel，添加 Public Hostname（如 `https://read.example.com`）指向 `http://tg-bridge:8780`。
2. 在 `config.toml` 的 `[bridge]` 段下更新对应配置：
   ```toml
   [bridge]
   web_app_url = "https://read.example.com"
   web_app_listen = "0.0.0.0:8780"
   web_app_name = "wxapp"   # 可选：在 @BotFather /newapp 绑定的同域名 Mini App 短名
   ```
3. 在 `.env` 填入 `CLOUDFLARE_TUNNEL_TOKEN`，启动服务：
   ```bash
   docker compose --profile cloudflare up -d
   ```

</details>

---

## 架构原理

```mermaid
flowchart LR
    subgraph WX["wechat-box (wx_net · 2048 MiB)"]
        direction TB
        W["官方原版 Linux 微信 4.x"]
        K["只读密钥恢复 + SQLCipher / ISAAC-64 解密"]
        U["单锁 UI 队列 (AT-SPI2 顶栏核验 + X11 / 虚拟麦)"]
        W -->|"inotify + WAL"| K
        U -->|"串行键鼠 / 剪贴板 / 语音"| W
    end

    SOCK(["Unix Socket + Bearer Token"])

    subgraph TG["tg-bridge (tg_net · 768 MiB)"]
        direction TB
        C["BridgeCore 路由与消息调度"]
        R["高清卡片渲染 + 音视频/贴纸转码 + 社交预取"]
        T["Telethon MTProto (User + Bot)"]
        A["Mini App 与网页阅读器 (可选)"]
        C <--> R
        C <--> T
        C <--> A
    end

    K -->|"SSE 实时事件流 (断线续传)"| SOCK --> C
    C -->|"REST 控制与暂存媒体"| SOCK --> U
```

- **只读密钥恢复与实时收信**：仅以 `O_RDONLY` 扫描 `/proc/<pid>/mem` 提取 SQLCipher 4 密钥（经 Page 1 `HMAC-SHA512` 密码学验真后 `0600` 缓存）；通过 `inotify` + WAL 轮询亚秒级感知微信落库，实时解压 WCDB Zstd 字段、解析 XML / Wire Protobuf，并流式解密 `.dat` 图片、`WXGF` 动态表情与 `ISAAC-64` 视频号/朋友圈媒体，经 SSE 推送至 `tg-bridge`。
- **单锁串行 UI 与闭环发信**：`tg-bridge` 将待发文本或暂存媒体提交至 `wechatd` REST 接口 → `UIQueue` 获取全局唯一锁、定位会话并通过 AT-SPI2 强校验右侧聊天顶栏标题 → 经多目标剪贴板、XTEST 拟人键鼠或 PulseAudio 虚拟麦克风执行发送 → `DBWatcher` 回查 `Msg_<md5>` 新增 `is_sender=1` 记录确认落库并防回环。
- **网络与权限最小化隔离**：`wechat-box`（`wx_net`）与 `tg-bridge`（`tg_net`）分属独立网络命名空间，仅通过共享卷上的 Unix Domain Socket（`/run/wxbridge/wechatd.sock`）与随机 32 字节 Bearer Token 通信，互不影响代理路由。

<details>
<summary>📂 展开查看：仓库目录结构与本地开发测试</summary>

```text
.
├── wechat_box/              # wechat-box 守护进程（运行于 Linux 微信容器侧）
│   ├── key_extractor.py     # /proc/<pid>/mem 只读 SQLCipher 4 密钥恢复与 HMAC 验真
│   ├── sqlcipher_pool.py    # SQLCipher 4 只读连接池（含 WAL 页叠加与 Zstd 解压）
│   ├── db_watcher.py        # inotify + WAL 监听、首登高水位保护与持久化事件环
│   ├── parser/ & parser.py  # WCDB 4.x 全量消息与联系人解析（XML + Wire Protobuf）
│   ├── sns/                 # 朋友圈 sns.db 解析、ISAAC-64 解密与发表调度
│   ├── dat_decrypt.py       # V3 XOR / V4 AES-128-ECB+XOR .dat 媒体流式解密
│   ├── atspi_tree.py        # AT-SPI2 无障碍树探针、登录态检测与顶栏标题提取
│   ├── x11_input.py         # X11 XTEST 键鼠、多文件剪贴板、截图与虚拟麦克风播音
│   ├── ui_queue.py          # 单锁串行 UI 队列、防发错群核验与出站落库闭环
│   ├── voip.py              # 只读单聊来电弹窗监测（call.offered / call.ended 事件）
│   └── server.py            # Unix Socket HTTP REST + SSE 服务端 (wechatd)
├── tg_bridge/               # tg-bridge 桥接引擎（运行于 Telegram MTProto 容器侧）
│   ├── core.py              # SSE 消费、双模式路由、相册聚合与出站重试队列
│   ├── inbound/ & outbound/ # 收发消息模块化处理器
│   ├── webapp/ & web/       # 朋友圈、通讯录 Mini App 与合并转发网页阅读器
│   ├── cards.py             # Pillow 800px 微信风高清卡片渲染引擎
│   ├── social.py & xhs.py   # 社交分享口令净化、短链展开与小红书无水印预取
│   ├── media.py & stickers* # SILK v3 <-> Opus、WXGF/TGS -> WebM/GIF 转码与贴纸包管理
│   ├── commands.py          # Bot 斜杠命令路由、拼音检索选择器与作用域菜单注册
│   ├── login.py             # 防抢绑配对码、TG 零明文数字键盘/扫码与微信登录流
│   ├── tgtransfer.py        # Telethon MTProto 多连接 512 KiB 并发大文件传输
│   └── store.py             # 兼容旧版 bridge.db 的 SQLite 状态与映射存储
├── docker/                  # Openbox 无边框窗口规则与零注入容器入口脚本
├── scripts/inspect_atspi.py # 进程纯净度、AT-SPI2 树与数据库密钥只读自检工具
├── compose.yaml             # 生产环境双容器编排（默认拉取 GHCR 预构建镜像）
├── compose.build.yaml       # 本地源码构建覆盖编排
└── setup.sh                 # 环境自检、配置初始化与旧版数据迁移校验脚本
```

**本地离线开发与测试**（基于 [`uv`](https://docs.astral.sh/uv/)，无需安装微信客户端即可跑通全套测试）：

```bash
uv sync --dev
uv run ruff check .
uv run pytest -v
```

</details>

---

## 排障与迁移

### 一键健康与纯净度自检

容器内置只读诊断脚本 [`scripts/inspect_atspi.py`](./scripts/inspect_atspi.py)，可随时核验微信进程零注入纯净度、AT-SPI2 控件树可见性与数据库密钥解密状态：

```bash
docker compose exec wechat-box python /app/scripts/inspect_atspi.py \
  --check-purity --dump-atspi --verify-keys
```

### 常见问题

- **扫码登录后无响应或提示新设备验证？**  
  先私聊 Bot 发 `/screen` 查看实时桌面截图；若有滑块或二次确认弹窗，通过 SSH 隧道 `ssh -L 6080:127.0.0.1:6080 <user>@<vps-ip>` 打开 `http://127.0.0.1:6080/vnc.html` 点选通过即可。
- **在 TG 发消息提示 `target_mismatch`？**  
  防发错群机制已拦截本次发送（微信定位到的顶栏标题与绑定名称不一致，常见于好友/群刚改名或窗口被弹窗遮挡）。在群内发 `/wx` 核对信息，或发 `/rename`、`/screen` 排查。
- **TG 发出的语音在微信显示为 `.m4a` 文件而非语音条？**  
  原生语音条需官方 Linux 微信 `>= 4.1.13`、虚拟麦克风就绪（`/status` 中 `virtual_mic_ready: true`）且时长 `≤ 120s`；不满足时会自动无损回退为 `.m4a` 音频文件，确保消息不丢失。
- **为什么群红包没有一键拆开按钮？**  
  官方 Linux 微信 4.x 桌面端本身不支持在电脑端拆群红包（仅支持单聊转账收款与单聊红包）。本项目严守零破解原则，群红包仅推送卡片提醒前往手机领取。

<details>
<summary>📦 从旧版 <code>wechat-telegram-bridge</code> 无损迁移</summary>

100% 兼容旧版 `bridge.db`（自动保留所有已绑定群组/话题与消息映射）及 `user.session` / `bot.session`，无需重新建群或重新登录 TG：

1. **只读校验旧数据目录**：
   ```bash
   ./setup.sh --migrate /path/to/legacy-bridge-data
   ```
2. **拷入 `./bridge_data` 数据目录并启动**（不修改原目录文件）：
   ```bash
   mkdir -p bridge_data
   cp -a /path/to/legacy-bridge-data/bridge.db ./bridge_data/
   cp -a /path/to/legacy-bridge-data/*.session ./bridge_data/ 2>/dev/null || true

   docker compose pull && docker compose up -d
   ```

> 若校验脚本提示旧库尚未绑定 `oa_forum_chat`，建议启动后**先在目标话题超级群发送 `/oaforum` 完成公众号聚合绑定**，再发送 `/login` 扫码登录微信，避免公众号历史推送触发新建独立群。

</details>

---

## 许可证与声明

本项目基于 [MIT License](./LICENSE) 开源。

- 本项目仅提供无障碍辅助交互与本地个人数据互操作工具，**不包含**任何微信客户端二进制文件（构建时均直接从腾讯官方渠道下载原版安装包），亦**不包含**任何协议逆向破解、二进制补丁或进程注入代码。
- 请仅将本项目用于您本人合法持有的个人账号消息同步，遵守所在地法律法规及对应平台服务条款。
