# wechat-linux-tg

面向海外 2GB+ `amd64` VPS 的**官方 Linux 微信 4.x ↔ Telegram MTProto** 独立双向桥接项目。

在容器内运行 **100% 原版官方 Linux 微信 4.x（`WeChatLinux_x86_64.deb`）**，通过**只读内存恢复密钥 + SQLCipher 4 实时读库接收**与 **AT-SPI2 + X11 XTEST 单锁串行 UI 发送**，实现零二进制修改、零进程注入的长期稳定桥接。

---

## 核心特性与安全不变量

- **零注入抗风控（Strict Anti-Goals）**：
  - 绝不修改微信二进制，绝不使用 `LD_PRELOAD`、`LD_AUDIT`、Frida、GDB 断点或 `proxychains4` 污染微信进程。
  - 仅以只读方式扫描 `/proc/<pid>/mem` 恢复 SQLCipher 4 密钥（支持 Salt-XOR 反推 + CodecContext 兜底 + Page 1 HMAC-SHA512 验真），持久化密钥文件权限严格为 `0600`。
  - 如需为微信单独走代理（`WECHAT_PROXY`），仅在 `wechat-box` 独立网络命名空间的网卡层启用 `hev-socks5-tunnel` (`tun2socks`) 透明接管，进程自身零感知、零注入。
- **2GB VPS 极简内存预算（`< 950 MiB`）**：
  - 淘汰 XFCE4、Selkies WebRTC、PyTorch/YOLO/OCR；采用 `Xtigervnc (1280x800x24) + openbox (无边框固定几何) + AT-SPI2 + noVNC`。
  - `wechat-box` 限制 `700m`、`tg-bridge` 限制 `250m`，通过共享卷 Unix Domain Socket (`/run/wxbridge/wechatd.sock`) 与 32 字节 Bearer Token (`0600`) 通信。
  - noVNC 端口严格仅绑定 `127.0.0.1:6080`，禁止公网暴露。
- **防发错群双重核验与高频体验全面对齐**：
  - 所有 UI 发送经单一异步锁串行执行，严禁并发争抢 X11 焦点；切换会话后强制通过 AT-SPI2 核验右侧聊天顶栏标题，不一致立即中止并返回 `target_mismatch`。
  - **微信风格高清视觉卡片引擎（Pillow 800px，零外部重依赖）**：默认将分享链接/小程序（含矢量品牌角标与圆角缩略图）、`49/19` 合并转发聊天记录、个人/公众号名片（自动拉取微信头像）、微信转账与微信红包渲染为原生微信视觉卡片；**单聊好友转账 `[💸 确认收款]` / 单聊红包 `[🧧 拆开红包]` 点击领取后卡片原地从亮橙色 `#EB9338` 变暗为已收款暗橙色 `#AF6E2A`**（群红包遵循官方桌面端限制仅做提醒）。
  - **社交分享口令净化、短链解析与内置轻量阅读器**：自动识别抖音、小红书、哔哩哔哩、快手纯文本分享口令并剥离乱码噪声升级为清爽链接卡片；趁 `xsec_token` 新鲜自动预取小红书 `window.__INITIAL_STATE__` 无水印原图/H.264 视频流并解析 `b23.tv` / `v.douyin.com` 短链（支持独立 `ARTICLE_PROXY`）；可选配置 `WEB_APP_URL` 启用仅绑定本机 `127.0.0.1:8780` 的轻量阅读器（支持小红书多图/视频直读、抖音/B站官方免登录内嵌播放与 `49/19` 合并转发在线浏览，兼容 Telegram Mini App）。
  - 支持文本、引用回复、群聊真 `@`（收到 `@自己` / `@所有人` 自动高亮 **`🔔@我`** 并响铃；手机自发消息静音 `silent=True` 同步免打扰；`//` 开头消息仅留 TG 内部备忘不发微信）、全量微信 8.0+ 小黄脸（简/繁/英/旧版斜杠/SoftBank PUA）双向转换、图片/贴纸（TG「以文件发送」静态图自动按微信原图送达）、视频/文件、原生 **Telegram Venue 地点卡片**、**公众号文章原始高清封面图直出**、基于用户态 PulseAudio 虚拟麦克风的 **Telegram → 微信原生「按住说话」语音条**（`<1.1s` 自动补静音、`>60s` 自动按 `58s` 切片，超长录音或环境不支持时无缝降级为 `.m4a` 文件）、**远程消息撤回**（支持回复 `/recall` 撤回或直接删除单条 TG 消息自动联动撤回，覆盖 TG 发出的消息与手机微信发出同步到 TG 的消息）以及**微信表情收藏与自动归集 Telegram Sticker Pack**（回复 `/addsticker` 或配置 `sticker_pack_auto`）。
  - **全量 WCDB 4.x 读库解析与跨库联动**：支持微信专属 **`WXGF`（HEVC+Alpha 双流）动态表情**自动解密转码 VP9 `.webm` 贴纸与 `emoticon.db` CDN 回退、`openim_contact.db` 企业微信联系人/机构名及多类型名片（个人/公众号/企微/客服/视频号 + HTTP 头像兜底）、VoIP 音视频通话记录、视频号动态与视频号直播、公众号多图文同推（`2..N` 副篇列表）与微信支付/服务通知结构化卡片、小程序折叠元数据（`AppID` / 页面路径）、群接龙、群公告、收藏笔记、群收款、实时位置共享、递归富消息引用与局部选段引用（`<partialtext>`）、多层嵌套合并转发（`<details>` 折叠）、`<sysmsgtemplate>` 系统模板渲染以及尾部窗口**原地行变更追踪**（文件上传 `49/74 → 49/6` 转正与原地撤回通知检测）。
  - 发送完成后回查 SQLCipher 对应 `Msg_<md5>` 表新增 `is_sender=1` 记录，写入 `sent` / `msgmap` 表避免自发回推重复。
- **原生无损兼容旧版 `wechat-telegram-bridge` 与配额治理**：
  - 完整兼容 `bridge.db` 核心表（`kv`、`threads`、`topics`、`msgmap`、`sent`、`article_cache`、`chat_histories`、`tg_outbox`、`sticker_packs`、`sticker_pack_items`）及 Telethon `user.session` / `bot.session`，支持 `groups` / `topics` 双模式与 `/oaforum` 公众号聚合话题路由。
  - `groups` 模式默认新建 **Telegram 普通群（Basic Group）**（不占用账号 500 超级群配额，手动升级超级群自动无缝迁移群 ID 与消息映射），`topics` 模式子话题被删后收到新消息自动自愈重建。

---

## 容器拓扑

```text
token-init (alpine:3.20) ──▶ 生成 /run/wxbridge/token (0600) & staging/ (0700)
                                    │
        ┌───────────────────────────┴───────────────────────────┐
        ▼                                                       ▼
wechat-box (wx_net · 700 MiB)                          tg-bridge (tg_net · 250 MiB)
  • 官方 Linux 微信 4.x (/opt/wechat/wechat)             • Telethon MTProto (User + Bot)
  • Xtigervnc + openbox + noVNC (127.0.0.1:6080)        • BridgeCore + Pillow Card Engine
  • KeyExtractor + DBWatcher + UIController             • SocialLinkFetcher + StickerPackManager
  • wechatd HTTP+SSE (/run/wxbridge/wechatd.sock)       • 可选 ReaderServer (127.0.0.1:8780)
  • 可选 hev-socks5-tunnel (WECHAT_PROXY)               • SQLite bridge.db (/app/data)
```

---

## 快速部署（Linux amd64 VPS）

### 1. 环境初始化

```bash
git clone https://github.com/SpeedupMaster/wechat-linux-tg.git
cd wechat-linux-tg
chmod +x setup.sh
./setup.sh
```

编辑生成的 `.env`，填入 `TG_API_ID`、`TG_API_HASH`、`TG_BOT_TOKEN`（海外 VPS 留空 `TG_PROXY` 与 `WECHAT_PROXY` 即可）。

### 2. 启动双容器（默认使用 GitHub Actions 预构建 GHCR 镜像）

仓库已配置 GitHub Actions 自动构建并发布 `linux/amd64` 镜像至 GHCR，2GB VPS 无需本地编译：

```bash
docker compose pull
docker compose up -d
docker compose ps
```

如需在本地从源码构建（例如锁定自定义 `WECHAT_DEB_URL` / `WECHAT_DEB_SHA256`），可叠加 `compose.build.yaml`：

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

### 3. 安全配对、登录与应急远程桌面

- **首次安全配对**：查看日志获取一次性配对码（连续输错 10 次自动锁定防抢绑）：
  ```bash
  docker compose logs tg-bridge | grep "PAIRING CODE"
  ```
  私聊你的 Telegram Bot 发送 `/login <配对码>` 完成主人绑定。
- **登录 Telegram 个人号与微信**：发送 `/login tg`（零明文数字键盘）或 `/login tg qr`（手机 Telegram 扫码）完成个人号授权，随后发送 `/login` 获取微信二维码或触发一键重登。
- 如需排查登录验证弹窗，可在本地通过 SSH 隧道安全访问 `127.0.0.1:6080`：
  ```bash
  ssh -L 6080:127.0.0.1:6080 <user>@<vps-ip>
  # 浏览器访问 http://127.0.0.1:6080/vnc.html
  ```

---

## 旧版 `wechat-telegram-bridge` 无损迁移

如果你此前运行过 `wechat-telegram-bridge`，可保留已有 Telegram 群绑定与会话文件：

```bash
./setup.sh --migrate /path/to/legacy-bridge-data
```

脚本会自动校验：
1. `bridge.db` 中 `threads`、`topics`、`msgmap`、`sent` 等核心表完整性；
2. `user.session` 与 `bot.session` 是否存在；
3. `kv.oa_forum_chat` 是否已绑定——若尚未绑定且旧库包含大量 `gh_*` 公众号，会在迁移前发出提示，建议启动后第一时间在目标话题群发送 `/oaforum` 避免公众号消息触发批量建群。

---

## Telegram Bot 命令一览（启动时自动按私聊/群聊注册 `/` 菜单）

| 命令 | 说明 |
| :--- | :--- |
| `/find [关键词]` | 搜索微信联系人/群聊（支持零依赖中文拼音首字母，如 `zs` 搜 `张三`）并点按钮一键打开会话（别名 `/search`） |
| `/open <关键词\|wxid>` | 主动为尚未发来消息的好友或微信群创建/定位 Telegram 群组或话题 |
| `/chats [关键词]` | 查看当前已绑定的所有微信会话列表与直达链接（别名 `/list`） |
| `/wx` | 在已绑定群/话题内查看对应的微信备注、昵称、微信号与原始会话 ID |
| `/members [关键词]` | 在微信群内列出群成员（支持拼音筛选与分页），点按代码块即可复制 `@昵称`（别名 `/at`） |
| `/link [关键词\|wxid]` | 在目标群/话题内弹出交互式候选按钮点选绑定，或直接指定 `wxid` 绑定 |
| `/unlink` | 解除当前 Telegram 群/话题绑定 |
| `/rename` | 单独拉取最新微信备注/群名并同步为当前群或话题标题（别名 `/title`） |
| `/avatar` | 单独重新拉取微信头像并同步为当前独立 Telegram 群头像 |
| `/sync` | 批量同步全部已绑定会话的微信联系人/群名备注与头像 |
| `/recall` | 回复自己发出的消息撤回微信端消息（直接删除单条 TG 消息也会自动联动撤回） |
| `/addsticker [包名] [Emoji]` | 回复表情或图片消息收藏到专属 Telegram Sticker Pack（支持 120 张自动分卷） |
| `/login [tg \| tg qr]` | 触发微信一键重登/扫码；加 `tg` 启动数字键盘或 `tg qr` 扫码登录 TG 个人号 |
| `/mode [groups\|topics]` | 查看或切换独立群模式与单超级群话题模式 |
| `/forum` | 在 `topics` 模式下绑定当前超级群为总话题群 |
| `/oaforum [off]` | 绑定当前话题群为 `gh_*` 公众号聚合话题群（在 `groups` 模式下同样生效） |
| `/status` | 查看微信进程、登录态、SQLCipher 解密就绪度、贴纸包归集与桥接状态 |
| `/screen` | 实时截取 `:1` 虚拟桌面完整 PNG 用于秒级排障 |
| `/vnc` | 查看本地 SSH 隧道与 noVNC 访问指引 |

---

## Phase 0 自检与开发测试

### 容器内纯净度与 AT-SPI2 控件树自检

```bash
docker compose exec wechat-box python /app/scripts/inspect_atspi.py \
  --check-purity \
  --dump-atspi \
  --verify-keys
```

### 本地代码检查与测试

```bash
uv sync
uv run ruff check .
uv run pytest
```
