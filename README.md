# wechat-linux-tg

[![Build & Publish GHCR Images](https://github.com/SpeedupMaster/wechat-linux-tg/actions/workflows/image.yml/badge.svg)](https://github.com/SpeedupMaster/wechat-linux-tg/actions/workflows/image.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform linux/amd64 | linux/arm64](https://img.shields.io/badge/platform-linux%2Famd64%20%7C%20linux%2Farm64-2496ED?logo=docker&logoColor=white)](./compose.yaml)
[![Stability First · Zero Injection](https://img.shields.io/badge/RAM_Caps-2048M_%2B_768M-2EA043)](./compose.yaml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

面向 `2 GiB+` `linux/amd64` / `linux/arm64` VPS 的**官方原版 Linux 微信 4.x ↔ Telegram MTProto** 独立双向桥接服务。

在隔离容器内运行 **100% 未修改的官方 `WeChatLinux_x86_64.deb` / `WeChatLinux_arm64.deb`**，通过**只读内存恢复密钥 + SQLCipher 4 实时读库收信**与 **AT-SPI2 无障碍树 + X11 XTEST 单锁串行 UI 发信**，实现零二进制篡改、零进程注入、防发错群闭环核验的长期稳定桥接。

[核心设计原则](#核心设计原则) · [架构与数据流](#架构与数据流) · [双向功能矩阵](#双向功能矩阵) · [快速部署](#快速部署) · [路由模式与配额治理](#路由模式与配额治理) · [日常使用与命令](#日常使用与命令) · [进阶配置](#进阶配置) · [旧版无损迁移](#旧版无损迁移) · [排障与开发](#排障与开发)

---

## 核心设计原则

### 1. 零注入抗风控（Strict Zero-Injection）
- **原版二进制直跑**：按目标架构直接安装官方 `WeChatLinux_x86_64.deb` 或 `WeChatLinux_arm64.deb`（支持 `SHA-256` 哈希锁定），容器入口主动清空 `LD_PRELOAD` 与 `LD_AUDIT`，严禁使用 Frida、GDB、`ptrace` 或 `proxychains4` 触碰微信进程。
- **纯只读密钥恢复**：仅以 `O_RDONLY` 只读扫描 `/proc/<pid>/mem` 恢复 SQLCipher 4 密钥（Tier 1 Salt-XOR 混淆字面量反推 + Tier 2 `CodecContext` 堆结构对齐扫描），所有候选密钥均经 **Page 1 `HMAC-SHA512` 密码学验真**后以 `0600` 权限缓存。
- **网卡层透明代理**：如需为微信单独配置代理（`WECHAT_PROXY`），仅在 `wechat-box` 独立网络命名空间（`wx_net`）的虚拟网卡层通过 `hev-socks5-tunnel`（`tun2socks`）接管路由，微信进程空间 100% 纯净零感知，且不影响 `tg-bridge` 直连 Telegram。

### 2. 轻量无桌面膨胀与稳定性优先隔离
- **去重型桌面与视觉模型**：彻底剔除 XFCE4、Selkies WebRTC 及 PyTorch / YOLO / OCR 等高内存依赖，精简为 `Xtigervnc (1280×800×24) + Openbox (无边框固定几何) + AT-SPI2 + noVNC`。
- **双容器安全限额与僵尸回收**：`wechat-box` 默认内存上限 `2048 MiB`（`shm_size: 1024 MiB`，彻底避免内置 WebEngine / VoIP 共享内存撞线 OOM），`tg-bridge` 默认内存上限 `768 MiB`，双容器均启用 `init: true` 自动回收孤儿与僵尸子进程（Pillow 渲染引擎按需懒加载，内置阅读器未配置时零端口/零内存占用）。
- **最小暴露面**：双容器仅通过共享卷上的 Unix Domain Socket（`/run/wxbridge/wechatd.sock`）与一次性生成的 32 字节 Bearer Token（`0600`）通信；应急 `noVNC` 严格仅绑定宿主机 `127.0.0.1:6080`，杜绝公网裸奔。

### 3. 防发错群双重闭环核验
- **单锁串行 UI 队列**：所有 X11 / AT-SPI2 交互（切会话、发文本/媒体/原生语音、确认收款、撤回、发朋友圈、截图）经单一 `asyncio.Lock` 串行调度并注入拟人微抖动，彻底消除焦点争抢。
- **顶栏标题强校验**：切换目标会话后强制通过 AT-SPI2 读取右侧聊天主面板顶栏标题二次比对；一旦不匹配立即发送 `Escape` 中止，**绝不粘贴剪贴板、绝不敲击回车**，直接向 TG 返回 `target_mismatch`。
- **出站落库确认**：点击发送后回查 SQLCipher 对应 `Msg_<md5>` / `SnsTimeLine` 表新增记录并写入 `sent` / `msgmap` 映射，既确保真实发出又杜绝自发消息重复回推。

### 4. Telethon MTProto 双引擎与老数据兼容
- **User + Bot 协同**：结合 Bot 富交互内联按钮与 Telethon MTProto 用户态会话，突破 Bot API 体积限制，支持 `512 KiB × 多连接` 并发大文件传输、首次登录 `MAX(local_id)` 高水位防刷屏保护与 `tg_outbox` 持久化退避重试队列。
- **100% 兼容旧版数据库**：原生兼容 `wechat-telegram-bridge` 的 `bridge.db` 表结构（含 `moment_notices`）与 `user.session` / `bot.session`，支持一键校验无损迁移。

---

## 架构与数据流

```text
                       token-init (alpine:3.20)
         初始化共享卷 /run/wxbridge: token (0600) + staging/ (0700)
                                  │
       ┌──────────────────────────┴──────────────────────────┐
       ▼                                                     ▼
┌─────────────────────────────────────┐     ┌─────────────────────────────────────┐
│ wechat-box (wx_net · 上限 2048 MiB) │     │ tg-bridge (tg_net · 上限 768 MiB)   │
│                                     │     │                                     │
│ • 官方 Linux 微信 4.x (/opt/wechat) │     │ • Telethon MTProto (User+Bot+Relay) │
│ • Xtigervnc + Openbox + AT-SPI2     │     │ • PyTgCalls 单聊原生 1v1 电话桥接   │
│ • PulseAudio 双隔离虚拟声卡(零回声) │     │ • BridgeCore 路由 / 相册聚合 / 队列 │
│ • VoipManager 实时音视频捕获与推流  │     │ • Pillow 800px 微信风格高清卡片引擎 │
│ • KeyExtractor (/proc/<pid>/mem RO) │     │ • SocialLinkFetcher 社交口令/预取   │
│ • DBWatcher + SnsManager (ISAAC-64) │     │ • StickerPackManager 贴纸包自动归集 │
│ • UIQueue (单锁串行 + 标题强核验)   │     │ • ReaderServer + 朋友圈 Mini App    │
│ • noVNC 应急桌面 (仅 127.0.0.1:6080)│     │ • SQLite 状态库 (/app/data/bridge.db)│
│ • 可选 hev-socks5-tunnel / v4l2 虚拟摄│     │                                     │
└─────────────────┬───────────────────┘     └─────────────────▲───────────────────┘
                  │   Unix Domain Socket + Bearer Token       │
                  └────── /run/wxbridge/wechatd.sock ─────────┘
                   (REST 控制/媒体流 + SSE 事件流 + VoIP 全双工 WS)
```

- **收信链路（微信 → Telegram）**：Linux `inotify` 结合 WAL 轮询亚秒级感知微信落库 → SQLCipher 4 连接池解密并解压 WCDB Zstd 字段 → XML + Wire Protobuf 解析器提取结构化消息，配合 `.dat`（V3 XOR / V4 AES-128-ECB+XOR）与 `WXGF` 动态表情实时解密 → 写入持久化环形事件表并通过 SSE（支持 `after=<cursor>` 断线续传）推送至 `tg-bridge` 渲染投递。
- **发信链路（Telegram → 微信）**：`tg-bridge` 解析 TG 消息、回复映射或媒体文件，暂存至 `/run/wxbridge/staging` 后调用 `wechatd` REST 接口 → `UIQueue` 串行获取锁、定位会话并通过 AT-SPI2 核验聊天顶栏标题 → 通过剪贴板 / XTEST 键鼠 / PulseAudio 虚拟麦克风执行发送 → `DBWatcher` 确认 `Msg_<md5>` 新增 `is_sender=1` 记录后闭环返回。

---

## 双向功能矩阵

### 微信 → Telegram（收信与全量 WCDB 4.x 解析）

| 消息类型 | 桥接呈现与增强处理 |
| :--- | :--- |
| **文本、Emoji、`@` 与免打扰/已读同步** | 全量微信 8.0+ 小黄脸（简/繁/英/旧版斜杠/SoftBank PUA）转 Unicode Emoji；**同步 `contact.db` / `session.db` 微信免打扰群静默投递**（收到 `@自己` / `@所有人` 自动破除静默并高亮 **`🔔@我`** 响铃）；**手机微信阅读消息后自动消除对应 TG 群/话题未读红点**；手机自发消息带 `📱 我` 标识静默同步 |
| **引用与局部选段引用** | 已映射消息自动转为 Telegram 原生回复；历史未映射消息、递归富消息引用及微信 4.x `<partialtext>` 局部选段引用自动渲染为 HTML 引用块 |
| **图片、视频、相册与按需回传** | 实时流式解密 V3 / V4 `.dat` 加密媒体；连续多图/视频自动在防抖窗口内聚合为 Telegram 相册；超出自动下载阈值未落盘的超大文件/原视频回退缩略图并附 **`[📥 让微信下载并回传]` 按钮**（点击触发微信原生下载后立即释放 UI 锁，落盘完成自动经 MTProto 多连接直传回 TG） |
| **语音消息与云端转文字** | 微信 `SILK v3` 实时转码为 `32 kbps` Opus 原生可倍速语音条；在 `.env` 配置 `CF_ACCOUNT_ID` 与 `CF_API_TOKEN` 后，**默认开启 `voice_stt_auto = "non_muted"`（私聊与未免打扰群收到语音即直接通过 Cloudflare Workers AI `@cf/openai/whisper-large-v3-turbo` 异步转文字，零桌面切窗、不受滚出可视区限制）**，免打扰群或失败回退保留 `[📝 转文字]` 按钮，结果原地回填为 `<blockquote>📝 ...</blockquote>`（超 `1024` UTF-16 自动降级静默回复；未配置 CF 凭据时自动静默停用） |
| **动态表情与 `WXGF` 贴纸** | 支持 GIF 及微信专属 **`WXGF`（HEVC + Alpha 透明双流）** 动态表情自动解密合成透明 `VP9 .webm` 原生贴纸（含 `emoticon.db` CDN 兜底），可自动或手动归集至专属 Telegram Sticker Pack |
| **分享链接、公众号与小程序** | 默认使用 **Pillow 渲染 800px 微信风格横版卡片**（带矢量品牌角标与圆角缩略图）；公众号推送支持原始高清封面图直出及 `2..N` 多图文副篇列表；小程序卡片附带可折叠 `AppID` 与页面路径元数据 |
| **社交口令净化与内容预取** | 自动识别抖音、小红书、哔哩哔哩、快手纯文本分享口令，剥离乱码与追踪参数升级为清爽链接卡片；趁 `xsec_token` 有效自动预取小红书 `window.__INITIAL_STATE__` 正文、无水印原图与 H.264 视频流，并解析 `b23.tv` / `v.douyin.com` 短链 |
| **`49/19` 合并转发记录** | 渲染微信风格白底聊天记录摘要卡，支持 **Mini App / 签名网页阅读器（`/history/<hid>`）** 与升级版离线 HTML 档案：完整还原微信原生排版（毛玻璃日期跨度顶栏、`36×36` 圆角方形真实头像与同人连续发言留白、`昵称 (备注)` + 右对齐单日/跨日时间、多层嵌套视图栈返回），并支持本地已缓存子消息图片灯箱（含 `.dat` 解密与 `WXGF` 转码）、`206 Range` 视频流播与附件下载 |
| **多类型名片** | 联动 `contact.db` 与 `openim_contact.db`（企业微信联系人与机构后缀），自动拉取微信头像（含 HTTP URL 兜底）渲染高清名片卡，覆盖个人、公众号、企业微信、微信客服与视频号名片 |
| **微信转账与红包** | 渲染 800px 亮橙色 `#EB9338` 视觉卡片：**单聊好友转账附 `[💸 确认收款]`、单聊红包附 `[🧧 拆开红包]` 按钮**，点击领取后卡片原地切换为已收款暗橙色 `#AF6E2A`；群红包遵循官方桌面端限制仅提示前往手机查看 |
| **位置与实时位置** | 静态位置以原生 **Telegram Venue 地点卡片**（含地标名、详细地址与地图坐标）发送；实时位置共享发送状态提醒 |
| **单聊实时音视频通话** | 基于用户态**收发隔离双虚拟声卡（零回声全双工）+ `x11grab` 实时画面捕获**，收到微信好友单聊语音/视频来电时，通过**辅助 Telegram 小号（Relay）直接触发手机原生 TG 电话全屏响铃**，接起即可双向实时语音及观看对方实时视频（支持动态显示来电好友昵称与一键静音/拒接/挂断；严格仅限单聊，保持 100% 零注入抗风控） |
| **微信朋友圈（实时通知与 Mini App）** | `sns/sns.db` 实时解析 `<TimelineObject>` / `<LocalExtraInfo>`（文字、九宫格多图、短视频、公众号文章、外部链接、视频号/直播、音乐/听一听、笔记、小程序、定位），内置纯 Python 64 位 `ISAAC-64` 流式解密代理与 `WXGF` 自动转码；**好友点赞/评论/回复/提交通知实时推送至 Bot 私聊**（到期自动清理），内置完整 `moments.html` Mini App 浏览时间线与好友/个人相册 |
| **视频号原视频直放、直播与丰富通知** | **`49/51` 视频号作品基于 `ISAAC-64` 实时流式解密，在 TG 直出原生可播放 MP4 视频与多图相册**（超限自动无损回退封面卡）；同时完整解析视频号直播卡片、VoIP 通话记录、群接龙、群公告、收藏笔记、群收款、微信支付/服务通知卡片、拍一拍及 `<sysmsgtemplate>` 系统消息 |
| **新的朋友 / 好友验证申请** | 实时解析 `type=37` / `fmessage` 好友验证申请（昵称、微信号、地区、添加场景与打招呼留言）推送至 Bot 私聊，附 **`[✅ 通过验证]`** 与 **`[✏️ 通过并设备注]`** 按钮（也可使用 `/accept <申请码> [备注]`），经 AT-SPI2 核验申请人昵称通过并确认 `contact.db` 落库 |
| **原地行变更与撤回追踪** | 持续追踪数据库尾部窗口原地更新：大文件上传完成（`49/74 → 49/6`）自动触发正式文件投递；对方撤回消息（含原地状态变更）实时推送撤回提示并引用原消息 |

### Telegram → 微信（发信与双向联动）

| Telegram 操作 | 微信端效果与处理机制 |
| :--- | :--- |
| **发起单聊实时语音/视频通话** | 在已绑定单聊好友会话发送 `/call`（语音）或 `/vcall`（视频），或在私聊发送 `/call <好友名/拼音>`：辅助 TG 号先回拨你的 Telegram 原生电话，接起后经防发错人标题强核验自动呼叫微信好友（宿主机可选挂载 `v4l2loopback` 开启双向摄像头上行） |
| **发表朋友圈（`/moments` / `/pyq`）** | 通过 Mini App 发布器或 `/pyq <网页/公众号链接> [配文]` 串行触发桌面微信发表朋友圈：支持**长按相机纯文字**、**`1..9` 图九宫格**、**短视频**、**链接分享草稿**及公开/仅自己可见隐私安全守卫，发表后自动核验 `sns.db` 落库 `tid`（给他人动态点赞/评论遵循零注入边界暂不启用） |
| **发送文本与 Emoji** | 直发对应微信好友或群聊；可在 `config.toml` 开启 `emoji_to_wechat = true` 将常见 Unicode Emoji 反向转换为微信 `[微笑]` 等原生小黄脸代码 |
| **`//` 内部备忘消息** | 在已绑定群或话题内发送以 **`//` 开头**的任意文本，仅保留在 Telegram 内作为个人备忘录，**绝不会转发至微信** |
| **原生引用回复（`49/57`）与群聊真 `@`** | 在 TG 回复近期可视区消息时自动触发微信右键「引用」，发出**微信原生可点击灰色引用块（`49/57`）**（滚出可视区自动无损降级为文本引用前缀）；在群内输入 `@昵称`（可通过 `/members` 点按复制）自动唤起微信 `@` 候选列表完成真艾特 |
| **发送语音（原生按住说话）** | 默认通过容器内用户态 PulseAudio 虚拟麦克风触发**微信原生「按住说话」语音条**（需微信 `>= 4.1.13`）：`< 1.1s` 自动补齐静音防吞字、`≤ 120s` 自动按 `58s` 切片连发；超长语音或不支持环境无缝回退为 `.m4a` 音频文件秒发 |
| **发送照片、相册、原图与视频** | 普通照片按图片发送；**Telegram 多图/多视频相册（`grouped_id`）自动聚合排序并经多文件剪贴板（`≤ 9` 项自动分块）单锁批量粘贴外发**，附言/引用/`@` 一并送达，每张独立保留撤回映射，部分未确认自动附 `[🔄 重试未发送项]` 按钮；选择**「以文件发送」静态图片**自动按**微信原图**送达 |
| **发送地理位置（坐标纠偏与逆地理编码）** | 支持中国大陆 `WGS-84 ↔ GCJ-02` 火星坐标双向纠偏（消除 `~500m` 偏移），纯坐标定位针默认免 Key 自动通过 **OpenStreetMap Nominatim**（可选配腾讯位置服务 / 高德 Key）补全中文地标名与街道门牌，完整保留 `Venue` 详细地址与回复引用，并附带微信内置免拦截直开的腾讯地图一键导航短链 |
| **Telegram 原生 Forward 识别与多条合并整理** | 自动通过 `tg_fwd_index` + 只读 WCDB 查询识别桥接消息：单条转发精准还原原图/原文件/真实分享链接 URL（绝不误发 800px Pillow 卡片截图，并自动剥离群发送者头部）；**多选转发（`≥ 2` 条，含桥接会话与外部 TG 频道/好友转发）**在 `0.4s` 防抖窗口内自动整理为 `📋 ...聊天记录` 合并文本并合并批量粘贴媒体（同时豁免 `/` 与 `//` 前缀误吞） |
| **发送 Telegram 贴纸** | 静态贴纸自动转码 PNG、动态/视频贴纸自动转码 GIF 表情发往微信 |
| **主动拍一拍（`/pat` / `👋` 表情回应）** | 在群或单聊中回复对方消息发送 `/pat`（单聊可直接发 `/pat`），或**直接给消息点 `👋` Emoji Reaction**，自动右键对应头像触发微信原生「拍一拍」并核验落库 |
| **消息撤回与编辑自动重发** | 支持回复消息发 `/recall`（或 `/revoke`）撤回、**在 TG 删除单条消息自动联动撤回**（覆盖 TG 与手机微信自发消息），以及**在 TG 编辑 `2 分钟` 内的自发纯文本消息自动单锁原子撤回并重发新内容**（自动忽略 TG 链接预览附加事件防误撤） |

---

## 快速部署

### 前置准备

1. **服务器要求**：`x86_64`（`linux/amd64`）或 `aarch64`（`linux/arm64`）架构 Linux VPS（GHCR 预构建镜像与本地构建均原生支持双架构），建议物理内存 `≥ 2 GiB`（若物理内存较小且未开 Swap，初始化脚本会给出 `2G Swap` 创建命令），已安装 Docker Engine 与 Docker Compose v2。
2. **Telegram API 凭据**：前往 [my.telegram.org/apps](https://my.telegram.org/apps) 创建应用获取 `TG_API_ID` 与 `TG_API_HASH`。
3. **Telegram Bot Token**：私聊 [@BotFather](https://t.me/BotFather) 发送 `/newbot` 创建机器人获取 `TG_BOT_TOKEN`，并在 Bot 设置中**关闭 Group Privacy（隐私模式）**（`/setprivacy` → `Disable`），确保机器人在群内能接收普通消息。

### 1. 初始化环境与配置

```bash
git clone https://github.com/SpeedupMaster/wechat-linux-tg.git
cd wechat-linux-tg
chmod +x setup.sh
./setup.sh
```

`setup.sh` 会自动检查 CPU 架构、Docker 环境、物理内存与 Swap，并生成权限为 `0600` 的 `.env` 与 `config.toml`。编辑 `.env` 填入必填凭据：

```dotenv
TG_API_ID=12345678
TG_API_HASH=0123456789abcdef0123456789abcdef
TG_BOT_TOKEN=123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij
```

> 海外 VPS 直连 Telegram 无需填写 `TG_PROXY`；`WECHAT_PROXY` 同样可留空直连，仅在需要固定国内/住宅出口降低异地登录验证概率时按需配置。

### 2. 启动容器

**方式 A：拉取 GitHub Actions 预构建 GHCR 镜像（推荐，2 GiB VPS 免编译秒启）**

```bash
docker compose pull
docker compose up -d
docker compose ps
```

**方式 B：本地从源码构建镜像（适用于自定义代码或锁定特定微信安装包 `WECHAT_DEB_SHA256`）**

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

### 3. 安全配对与双端登录

1. **绑定主人账号（防抢绑一次性配对码）**  
   首次启动尚未绑定主人时，从日志获取一次性配对码（连续输错 10 次自动锁定）：
   ```bash
   docker compose logs tg-bridge | grep "PAIRING CODE"
   ```
   在 Telegram 私聊你的 Bot 发送 `/login <配对码>` 完成主人绑定。

2. **授权 Telegram 个人号（MTProto User Session）**  
   私聊 Bot 选择以下任一方式完成授权：
   - **零明文数字键盘登录**：发送 `/login tg`，通过内联数字键盘点击输入手机号与验证码（全程不在聊天记录留下明文验证码；若开启两步验证，输入 2FA 密码后消息会被自动立即删除）。
   - **扫码登录**：发送 `/login tg qr`，使用手机 Telegram 客户端「设置 → 设备 → 连接桌面设备」扫码授权。

3. **扫码登录 Linux 微信**  
   私聊 Bot 发送 `/login`，机器人会自动截取微信登录二维码发回（若此前已登录过，会自动触发「进入微信」一键重登）；手机微信扫码确认后，`KeyExtractor` 与 `DBWatcher` 将自动提取密钥并就绪，可通过 `/status` 查看实时状态。

4. **（可选，当前默认关闭）授权辅助通话 Telegram 小号（开启单聊原生音视频电话）**  
   > ⚠️ **注意**：当前音视频通话功能存在问题，默认已关闭（`CALL_RELAY_ENABLED=0`），**暂时不要开启**；微信来电将仅推送提醒卡片，建议直接在手机微信接听。
   
   如需尝鲜测试，先在 `.env` 设置 `CALL_RELAY_ENABLED=1` 并重启 `tg-bridge`，再准备一个**独立的辅助 Telegram 小号**，私聊 Bot 发送 `/login relay`（零明文数字键盘）或 `/login relay qr`（扫码）完成登录。授权后系统会自动在主人号与辅助号之间建立通讯录互信并动态同步来电好友昵称。

### 4. 应急远程桌面（可选）

如遇新设备滑块或安全验证弹窗，除了直接发 `/screen` 查看桌面截图外，也可在本地电脑通过 SSH 端口转发安全访问容器内的 `noVNC` 桌面（仅监听 `127.0.0.1:6080`）：

```bash
ssh -L 6080:127.0.0.1:6080 <user>@<vps-ip>
```

随后在本机浏览器打开 `http://127.0.0.1:6080/vnc.html` 即可交互操作。

---

## 路由模式与配额治理

`tg-bridge` 支持两种主会话路由模式（通过 `config.toml` 中的 `bridge.mode` 或运行时 `/mode` 命令切换），并可随时叠加**公众号聚合话题群（`/oaforum`）**：

| 模式 | 会话组织方式 | 核心优势与自愈机制 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **`groups` 模式**<br>（默认） | 每个活跃微信好友或微信群对应一个独立的 **Telegram 普通群（Basic Group）** | • **零超级群配额消耗**：普通群不占用 Telegram 账号 500 个超级群/频道上限；且内置 `20s` 建群限速防 `FloodWait`<br>• **升级自动无缝迁移**：若手动将某普通群升级为超级群，桥接自动捕获迁移事件并无损更新群 ID 与历史消息映射<br>• **独立微信头像**：每个群自动同步对应微信好友或群聊头像 | 追求类似原生 IM 独立会话列表、置顶/归档自由度高的大多数用户 |
| **`topics` 模式** | 所有微信会话集中在一个开启了 **话题（Topics / Forum）** 的 Telegram 超级群内，按私聊/群聊/公众号自动着不同话题图标色 | • **单群收纳不刷屏**：Telegram 主列表永远只占一个群入口<br>• **删话题自动自愈**：若在 TG 手动删除某个子话题，下次该联系人发来新消息时自动重建新话题并重新绑定 | 微信会话极多、希望统一收纳在单个工作台超级群内的用户 |
| **`/oaforum` 公众号聚合**<br>（强烈推荐） | 将所有 `gh_*` 微信公众号推送集中路由至指定的**公众号话题超级群**（每个公众号一个子话题） | • **跨模式通用**：无论主模式是 `groups` 还是 `topics` 均可独立生效<br>• **彻底防建群轰炸**：避免几十上百个公众号推送瞬间触发批量新建独立群 | **所有用户均建议启用**（新建一个开启 Topics 的超级群，拉入 Bot 并给管理权限后在群内发送 `/oaforum` 即可） |

> **如何切换到 `topics` 模式？**  
> 在 Telegram 新建一个超级群并在群设置中开启 **Topics（话题）**，将你的 Bot 拉入群内并赋予**管理员权限（需包含管理话题 `Manage Topics` 权限）**，在该群内发送 `/forum` 设为总群，随后发送 `/mode topics` 即可生效。

---

## 日常使用与命令

### 高频实用技巧

- **拼音首字母极速找人**：无需打开微信客户端，私聊 Bot 发送 `/find zs` 即可通过零依赖汉字拼音引擎匹配「张三」并点击内联按钮一键创建/跳转对应 Telegram 群或话题。
- **主动发起新对话**：对尚未发来过消息的微信好友或群聊，使用 `/find <关键词>` 点选或直接 `/open <关键词|wxid>` 即可立即建好会话开始发消息。
- **单聊原生实时音视频对讲**：授权 `/login relay` 后，微信好友打来语音或视频时手机 Telegram 会像接普通电话一样全屏响铃；主动呼叫只需在好友群/话题发 `/call`（语音）或 `/vcall`（视频），接起回拨即可实时对讲。
- **群聊真 `@` 成员**：在微信群对应的 TG 群/话题内发送 `/members`（或 `/at`，支持拼音筛选如 `/at lisi`），点按返回的 `@昵称` 代码块即可复制，粘贴发出后自动触发微信原生 `@` 弹窗选中对应群友。
- **`//` 内部备忘不外发**：在任何已绑定的微信群/话题中，发送 `// 待会儿记得回他合同` 等以 `//` 开头的消息，桥接会自动忽略外发，方便在聊天上下文里随手记备忘。
- **删消息即撤回**：发现发错消息时，除了回复 `/recall`，**直接在 Telegram 里删除刚刚发出的那条单条消息（勾选为所有人删除）**，桥接就会自动在微信端执行撤回，并在 `5 秒` 后自动清理「`↩️ 已从微信撤回`」静默提示（手机微信发出的消息同步到 TG 后同样支持远程撤回）。
- **一键攒微信表情包**：遇到喜欢的微信表情或图片，回复它发送 `/addsticker`（可指定包名与 Emoji，如 `/addsticker 常用斗图 😂`），即可自动转码归集到你专属的 Telegram Sticker Pack（满 120 张自动分卷）。

### Telegram Bot 命令全表

Bot 启动时会自动按「私聊」与「群聊/话题群」注册不同作用域的 `/` 快捷菜单，仅响应已配对主人账号的操作：

#### 📒 导航、朋友圈与会话查询
| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/moments [好友\|me\|动态ID]` | `/pyq` | 打开微信朋友圈 Mini App 浏览时间线、我的/好友相册并发表动态（在单聊好友会话内执行 `/pyq` 默认直达该好友相册） |
| `/pyq <链接> [配文]` | — | 抓取网页或公众号文章生成朋友圈分享卡片草稿并发表（在群/话题内也可直接**回复链接消息**发送 `/pyq`） |
| `/find [关键词]` | `/search` | 搜索微信联系人/群聊（支持中文、备注、微信号及**拼音首字母**），点击按钮一键打开或创建会话 |
| `/open <关键词\|wxid>` | — | 主动为指定联系人或微信群创建/定位 Telegram 群组或子话题 |
| `/chats [关键词]` | `/list` | 分页查看当前已绑定的全部微信会话列表与一键跳转链接 |
| `/wx` | — | 在已绑定群或话题内查看对应的微信备注、昵称、微信号与原始会话 ID（1v1 好友附带 `📸 朋友圈` 快捷入口） |
| `/members [关键词]` | `/at` | 在微信群会话内列出群成员（支持拼音首字母筛选与分页），点按代码块即可复制 `@昵称` |

#### 📞 单聊实时音视频通话

> ⚠️ **注意**：当前音视频通话功能存在问题，默认已关闭（`CALL_RELAY_ENABLED=0`），**暂时不要开启**。

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/login relay [qr]` | — | 授权**辅助通话 Telegram 小号**（零明文数字键盘或扫码），开启单聊原生音视频来电响铃与外呼 |
| `/call [关键词\|wxid]` | `/voip` | 向当前绑定单聊好友（或私聊拼音/关键词检索好友）发起**实时语音通话** |
| `/vcall [关键词\|wxid]` | — | 向当前绑定单聊好友（或私聊拼音/关键词检索好友）发起**实时视频通话** |
| `/hangup` | `/endcall` | 立即挂断当前正在进行的微信单聊通话与 Telegram 通话腿 |

#### 🔗 绑定、外观与消息操作
| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/recall` | `/revoke` | 在群/话题内**回复**一条自己发出的消息，立即从微信端撤回该消息 |
| `/pat` | — | 在群/话题内**回复**对方消息触发微信原生「拍一拍」（单聊可直接发 `/pat`，也可给消息点 `👋` 表情） |
| `/accept <申请码\|wxid> [备注]` | — | 私聊通过新的微信好友验证申请并可选直接设置微信备注名 |
| `/addsticker [包名] [Emoji]` | — | **回复**一条微信表情或图片消息，将其收藏至专属 Telegram 贴纸包 |
| `/rename` | `/title` | 拉取最新微信备注名/群名，立即刷新当前群或话题标题 |
| `/avatar` | — | 重新拉取微信头像并同步为当前独立 Telegram 群头像 |
| `/sync` | — | 批量同步所有已绑定会话的最新微信备注/群名与群头像 |
| `/link [关键词\|wxid]` | — | 在当前群/话题内弹出候选按钮交互式绑定，或直接指定 `wxid` 手动绑定 |
| `/unlink` | — | 解除当前 Telegram 群或子话题与微信会话的绑定关系 |

#### ⚙️ 登录、路由模式与运维排障
| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/login` | `/wxlogin` | 触发 Linux 微信扫码登录或已登录账号一键重登 |
| `/login tg [qr]` | — | 授权 Telegram 个人号：`/login tg` 启动零明文数字键盘；`/login tg qr` 生成二维码供手机 TG 扫码 |
| `/mode [groups\|topics]` | — | 查看或切换 `groups`（独立普通群）与 `topics`（单超级群多话题）路由模式 |
| `/forum` | — | 在开启话题的超级群内执行，将其绑定为 `topics` 模式的默认总群 |
| `/oaforum [off]` | — | 在开启话题的超级群内执行，将其设为 `gh_*` 公众号聚合群（传 `off` 取消绑定） |
| `/status` | — | 查看微信进程 PID、登录态、SQLCipher 解密就绪度、全双工虚拟声卡、辅助通话号与绑定统计 |
| `/screen` | — | 实时截取 `:1` 虚拟桌面完整 PNG 发回 Telegram，用于秒级查看弹窗或排障 |
| `/vnc` | — | 查看本地 SSH 隧道映射 `noVNC` 应急桌面的完整命令提示 |
| `/help` | — | 查看完整命令帮助指南 |

---

## 进阶配置

配置采用**单一配置源分工（互不重复）**：
- **`.env`**：仅存放密钥凭据、可能含账号密码的网络代理，以及宿主机/Docker 编排级参数（权限 `0600`）；
- **`config.toml`**：存放所有业务行为、路由模式、媒体/通话画质与日志参数（由 `./setup.sh` 生成，[`compose.yaml`](./compose.yaml) 默认已只读挂载至双容器 `/etc/wxbridge/config.toml`）。

### 1. `.env` 环境变量（密钥、代理与宿主机编排）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TG_API_ID` | *必填* | Telegram MTProto `api_id`（从 [my.telegram.org](https://my.telegram.org/apps) 获取） |
| `TG_API_HASH` | *必填* | Telegram MTProto `api_hash` |
| `TG_BOT_TOKEN` | *必填* | Telegram Bot Token（从 `@BotFather` 获取） |
| `TG_PROXY` | *空（直连）* | `tg-bridge` 连接 Telegram 的代理，支持 `socks5://user:pass@host:port` 或 `http://host:port` |
| `WECHAT_PROXY` | *空（直连）* | `wechat-box` 容器网卡层透明 SOCKS5 代理（`socks5://[user:pass@]host:port`），由 `hev-socks5-tunnel` 接管 |
| `NOVNC_PORT` | `6080` | 宿主机仅绑定 `127.0.0.1` 的应急 `noVNC` 端口 |
| `WECHAT_HOSTNAME` | `wechat-linux` | 可选：自定义微信「登录设备管理」显示的容器主机名（仅限英文字母、数字与连字符 `-`），固定后重建容器不会变为随机容器 ID |
| `WECHAT_V4L2_DEVICE` | *空（仅下行看对方）* | 可选宿主机 `v4l2loopback` 虚拟摄像头设备（如 `/dev/video0`），开启后支持把 TG 摄像头画面实时注入微信视频通话上行 |
| `CALL_RELAY_ENABLED` | `0`（关闭） | 是否开启使用辅助 Telegram 小号（Relay）接打单聊音视频通话；⚠️ **当前音视频通话功能存在问题，默认关闭，暂时不要开启**（关闭时不连接 `relay.session`，微信来电仅发送卡片通知，可在手机微信接听；设为 `1` / `true` 并重启可启用） |
| `WECHAT_DAT_AES_KEY` | *空（自动只读提取）* | 可选：Linux 微信 4.x `V4 V2` `.dat` 图片解密的 16 字节 AES-128-ECB 密钥手动兜底（填 16 位 ASCII 或 32 位十六进制；留空时由 `KeyExtractor` 自动从只读进程内存提取并以 `0600` 缓存） |
| `TZ` | `Asia/Shanghai` | 双容器系统时区 |
| `WECHAT_DEB_URL` | *空（按架构自动选择）* | 本地源码构建（`compose.build.yaml`）时可选自定义的官方微信 `.deb` 地址；留空则按架构自动下载 `WeChatLinux_x86_64.deb` 或 `WeChatLinux_arm64.deb` |
| `WECHAT_DEB_SHA256` | *空* | 本地源码构建时可选的微信 `.deb` 包 `SHA-256` 完整性校验值 |
| `CF_ACCOUNT_ID` | *空（关闭转文字）* | 可选：Cloudflare 账号 ID，与 `CF_API_TOKEN` 一起启用 Workers AI `@cf/openai/whisper-large-v3-turbo` 语音转文字 |
| `CF_API_TOKEN` | *空（关闭转文字）* | 可选：具有 Cloudflare Workers AI Run 权限的 API Token |
| `CLOUDFLARE_TUNNEL_TOKEN` | *空（可选不启用）* | 可选：配合 `compose.yaml` 中 `cloudflared` 模块（`profiles: [cloudflare]`）将内置阅读器 / 朋友圈 Mini App 免开放端口暴露为 HTTPS |

### 2. `config.toml` 功能与运行参数

`./setup.sh` 会在项目根目录生成精简的 `config.toml`（仅保留常用偏好项，容器路径、防风控抖动、防抖窗口、重传队列与底层音视频参数均已内置合理默认值，如需微调仍可按原键名手动覆盖；模板见 [`config.example.toml`](./config.example.toml)），修改后执行 `docker compose restart` 即可生效。常用参数如下：

| `config.toml` 键名 | 默认值 | 功能说明 |
| :--- | :--- | :--- |
| `bridge.mode` | `"groups"` | 默认路由模式：`"groups"`（独立普通群）或 `"topics"`（单超级群多话题，也可在 TG 用 `/mode` 实时切换） |
| `bridge.title_direct` / `title_group` | `"{name}"` / `"👥 {name}"` | 私聊与群聊对应的 Telegram 群名/话题名模板 |
| `bridge.skip_threads` | `["weixin"]` | 忽略不桥接的系统会话 ID 列表 |
| `bridge.render_image_cards` | `true` | 使用 Pillow 渲染 800px 微信风格分享链接、合并转发、名片、转账与红包高清图片卡 |
| `bridge.voice_stt_auto` | `"non_muted"` | 收到微信语音后自动调用 Cloudflare Workers AI `@cf/openai/whisper-large-v3-turbo` 转文字：`"off"` / `"direct"` / `"non_muted"`（私聊+未免打扰群）/ `"all"`（需在 `.env` 配置 `CF_ACCOUNT_ID` 与 `CF_API_TOKEN`，未配置时自动停用） |
| `bridge.emoji_to_wechat` | `false` | 将 TG 发出的常见 Unicode Emoji（如 `🙂`）反向转换为微信小黄脸代码（`[微笑]`） |
| `bridge.sticker_pack_auto` | `"off"` | 收到微信表情自动归集至 TG 贴纸包策略：`"off"`（仅手动 `/addsticker`）、`"direct"`（仅私聊）、`"all"`（全部） |
| `bridge.auto_relogin` | `false` | 微信掉线后拟人随机延迟（`45~180s`）自动点击「进入微信」重登一次（需手机开启「自动登录该设备」；防顶号跳过、失败不循环、内置 `3600s` 持久化冷却） |
| `bridge.web_app_url` | `""` | 内置轻量阅读器与微信朋友圈 Mini App 公网 HTTPS 根地址（留空则不启动 HTTP 服务，零内存/零端口开销） |
| `bridge.web_app_name` | `""` | 在 `@BotFather` 创建的 Telegram Mini App 短名（配置后支持 TG 内嵌一键弹窗阅读与浏览朋友圈） |
| `bridge.web_app_listen` | `"127.0.0.1:8780"` | 内置阅读器在 `tg-bridge` 容器内的监听地址（若使用可选 `cloudflared` 模块或映射宿主机端口反代，请设为 `"0.0.0.0:8780"`；映射宿主机端口时另在 `compose.override.yaml` 暴露 `127.0.0.1:8780:8780`） |
| `bridge.location_coord_system` | `"gcj02"` | TG 发送地理位置坐标基准（`"gcj02"` 或 `"wgs84"`）；可选配 `tencent_map_key` / `amap_key` 提升国内商户逆地理编码精度（留空默认走 OSM） |
| `media.voip_video_quality` | `"360p"` | 单聊实时视频通话画质档位：`"240p"`（`"eco"`，`12fps`）、`"360p"`（`15fps`）、`"480p"`（`20fps`）或 `"720p"`（`24fps`） |
| `media.native_voice_out` | `true` | 开启 Telegram → 微信 PulseAudio 虚拟麦克风原生「按住说话」语音条（`false` 则发 `.m4a` 音频文件） |
| `media.original_grace_s` | `0.0` | 普通图片先落盘时额外异步等待高清原图（`_h.dat`）的宽限秒数（`0` 表示关闭） |
| `media.auto_fetch_self_images` | `true` | 允许对手机等其他设备同步来的自发图片（含文件传输助手）主动触发原图下载（内置三重 TG 出站回显防循环保护） |
| `logging.level` | `"INFO"` | 双容器日志级别（`"DEBUG"` / `"INFO"` / `"WARNING"` / `"ERROR"`） |

### 3. 可选：内置轻量阅读器与微信朋友圈 Telegram Mini App

当配置了 `web_app_url`（例如通过 Cloudflare Tunnel 或 Nginx/Caddy 反向代理转发至公网 HTTPS 域名 `https://read.example.com`）时，`tg-bridge` 会启动极简无状态阅读与朋友圈服务：
- **微信朋友圈时间线、相册与在线发表**（`/moments/<eid>`）：基于 Telegram `initData` HMAC-SHA256 与短期签名票据鉴权，仅允许配对主人本人浏览朋友圈时间线、好友/个人相册、互动消息盒并在线发表纯文字 / 九宫格多图 / 短视频 / 网页分享朋友圈（自动通过 `ISAAC-64` 流式解密图片与视频并支持 `Range` 分段播放）。
- **小红书多图/视频免登录直读**（`/read/<aid>`）：直接展示收到分享当下趁 `xsec_token` 新鲜预取缓存在本地 SQLite 的无水印高清多图画廊、正文与 H.264 视频，彻底告别在 TG 内点开链接跳登录墙或令牌过期。
- **抖音 / 哔哩哔哩官方无登录内嵌播放**（`/read/<aid>`）：自动展开短链并渲染响应式全屏官方播放器。
- **`49/19` 合并转发记录在线浏览**（`/history/<hid>`）：基于 `initData` / HMAC 签名与短期票据鉴权，完整还原微信原生合并转发界面（起止日期副标题、发送者真实头像/首字彩标、`昵称 (备注)`、右对齐时间、嵌套记录整页跳转栈，以及本地已缓存图片灯箱、`206 Range` 视频流播与文件下载），卡片底部自动附带「`📜 查看聊天记录`」按钮。
- **Telegram Mini App 内嵌打开**：若同时在 `@BotFather`（`/newapp`）为该 Bot 绑定了同域名的 Mini App 并将短名填入 `web_app_name`，所有朋友圈、阅读与聊天记录按钮将升级为 `https://t.me/<bot>/<short_name>?startapp=...` 链接，在 Telegram 客户端内直接丝滑弹出，无需跳出外部浏览器。
- **内置可选 Cloudflare Tunnel 模块**：[`compose.yaml`](./compose.yaml) 已内置标记为可选（`profiles: [cloudflare]`）的 `cloudflared` 服务（默认 `docker compose up -d` 不会启动，零资源占用）。如需免开放宿主机端口直接暴露 HTTPS：
  1. 在 Cloudflare Zero Trust Dashboard 创建 Tunnel，添加 Public Hostname 指向 `http://tg-bridge:8780`；
  2. 在 `config.toml` 设置 `bridge.web_app_url = "https://read.example.com"` 与 `bridge.web_app_listen = "0.0.0.0:8780"`；
  3. 在 `.env` 填入 `CLOUDFLARE_TUNNEL_TOKEN`，执行 `docker compose --profile cloudflare up -d`（或在 `.env` 取消 `# COMPOSE_PROFILES=cloudflare` 注释后直接 `docker compose up -d`）。

### 4. 单聊视频通话画质档位、横竖屏自适应与双向摄像头（`v4l2loopback`）

#### 画质档位与手机竖屏自动适配

由于绝大多数 VPS 无独立显卡硬件编码（WebRTC 视频全靠 CPU 软编），系统内置四档画质（在 `config.toml` 的 `[media]` 段修改 `voip_video_quality`），并默认开启**横竖屏自动适配**（`voip_video_auto_orientation = true`：微信好友用手机竖屏呼叫时自动以 `9:16` 竖屏推流铺满你的手机 TG 全屏，中途旋转手机横屏或电脑横屏呼叫时自动检测黑边无感切换 `16:9` 横屏；`480p`/`720p` 档位下虚拟画布高度自动按需扩展，通话卡片支持中途一键开关己方画面与切到语音）：

| 画质档位 (`media.voip_video_quality`) | 手机竖屏输出 (`9:16`) | 电脑横屏输出 (`16:9`) | 帧率 | V4L2 上行摄像头规格（默认竖屏） | 推荐 VPS 算力 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`"240p"`**（`"eco"`） | `240 × 426` | `426 × 240` | `12 fps` | `240 × 426` | 1 核共享 CPU / 极致省资源小鸡 |
| **`"360p"`**（默认） | `360 × 640` | `640 × 360` | `15 fps` | `360 × 640` | 1~2 核共享 CPU 轻量 VPS（省 CPU 与内存） |
| **`"480p"`** | `480 × 854` | `854 × 480` | `20 fps` | `480 × 854` | 2 核常规 VPS（清晰度与流畅度均衡） |
| **`"720p"`** | `720 × 1280` | `1280 × 720` | `24 fps` | `720 × 1280` | 2~4 核高性能/独享 CPU VPS（高清细腻） |

#### 双向摄像头上行（宿主机可选挂载 `v4l2loopback`）

**不挂载 `v4l2loopback` 也完全可以开箱即用！** 由于本项目坚持 100% 零注入（不 Hook 官方微信进程），音频由容器内纯用户态 PulseAudio 双虚拟声卡承载，而官方 Linux 微信读取摄像头仅识别内核级 V4L2 设备（`/dev/video*`）。因此宿主机挂载与否的差异**仅限「微信好友能否看到你的摄像头画面」**：

| 单聊通话场景 / 媒体流方向 | 默认（宿主机零改动，不挂载） | 宿主机挂载 `v4l2loopback` 后 |
| :--- | :---: | :---: |
| **语音通话（双向实时说话 + 听对方）** | **完全正常** | **完全正常** |
| **视频通话：双向实时语音对讲** | **完全正常** | **完全正常** |
| **视频通话：你在 TG 看微信好友实时画面** | **完全正常**（走容器内 `x11grab` 抓帧） | **完全正常** |
| **视频通话：微信好友看你的 TG 摄像头画面** | 无画面（自动跳过上行推流，不报错、不中断通话） | **完全正常（双向露脸）** |

如果你希望在视频通话中把自己在 Telegram 侧的摄像头画面也实时传给微信好友，绝大多数主流 VPS（KVM / Xen / 独立物理机）均可直接通过 DKMS 加载 `v4l2loopback` 模块，**无需替换系统内核，也无需重启 VPS**：

1. **一秒确认 VPS 虚拟化架构是否支持**  
   在 VPS 终端执行：
   ```bash
   systemd-detect-virt
   ```
   - 输出 `kvm`、`qemu`、`xen`、`vmware`、`oracle`、`microsoft` 或 `none`（阿里云、腾讯云、AWS、甲骨文、搬瓦工、DMIT、Vultr、Hetzner、DigitalOcean、RackNerd 等主流云服务器均在此列）：**支持直接安装**。
   - 输出 `openvz` 或 `lxc`（共享母鸡内核的容器型小鸡）：不支持加载内核模块，保持默认无挂载模式即可。

2. **KVM VPS（Debian / Ubuntu）一键安装并设置开机自动加载**  
   > 许多云厂商精简镜像默认未预装内核头文件，需同时安装 `linux-headers-$(uname -r)`，否则 DKMS 会跳过编译：
   ```bash
   # 安装当前内核头文件与 v4l2loopback 模块
   sudo apt update
   sudo apt install -y linux-headers-$(uname -r) v4l2loopback-dkms

   # 立即加载虚拟摄像头（免重启生成 /dev/video0）
   sudo modprobe v4l2loopback devices=1 video_nr=0 card_label="WeChatCam" exclusive_caps=1

   # 写入开机自动加载与模块参数持久化配置
   echo "v4l2loopback" | sudo tee /etc/modules-load.d/v4l2loopback.conf
   echo 'options v4l2loopback devices=1 video_nr=0 card_label="WeChatCam" exclusive_caps=1' \
     | sudo tee /etc/modprobe.d/v4l2loopback.conf

   # 确认设备节点已就绪
   ls -l /dev/video0
   ```
   *(注：若 `apt` 提示找不到 `linux-headers-$(uname -r)`，说明当前运行的是云镜像旧内核而软件源中仅保留新内核头文件，执行一次 `sudo apt install -y linux-image-$(dpkg --print-architecture) linux-headers-$(dpkg --print-architecture) && sudo reboot` 升级内核重启后再运行上述命令即可。)*

3. **映射进 `wechat-box` 容器并启用**  
   在项目目录新建或编辑 `compose.override.yaml`（避免直接修改主 `compose.yaml` 影响后续 `git pull`）：
   ```yaml
   services:
     wechat-box:
       devices:
         - /dev/video0:/dev/video0
   ```
   并在 `.env` 中开启配置后重建容器即可生效（可通过 `/status` 确认虚拟摄像头状态）：
   ```dotenv
   WECHAT_V4L2_DEVICE=/dev/video0
   ```
   ```bash
   docker compose up -d
   ```

---

## 旧版无损迁移

如果你此前运行过旧版 `wechat-telegram-bridge`，可完整保留全部已绑定的 Telegram 群组/话题、历史消息映射与 Telethon 登录会话，无需重新建群或重新授权 TG：

### 1. 执行只读迁移前校验

```bash
./setup.sh --migrate /path/to/legacy-bridge-data
```

脚本会以只读模式自动核查：
1. `bridge.db` 中 `threads`、`topics`、`msgmap`、`sent` 等核心表完整性与记录数（新版 SSE 游标独立存储于 `kv.wechatd_cursor`，绝不与旧版 `kv.cursor` 冲突）；
2. `user.session` 与 `bot.session` 会话文件是否存在；
3. 是否存在未归拢的 `gh_*` 公众号——若旧库未绑定 `kv.oa_forum_chat` 且含大量公众号会话，脚本会提前发出告警。

### 2. 导入数据至 Docker 卷并启动

按脚本输出的命令将旧数据无损拷入 `bridge_data` 命名卷（不修改原目录文件）：

```bash
docker volume create wechat-linux-tg_bridge_data
docker run --rm \
  -v "/path/to/legacy-bridge-data:/src:ro" \
  -v "wechat-linux-tg_bridge_data:/dst" \
  alpine:3.20 \
  sh -c 'cp -a /src/bridge.db /dst/ && [ -f /src/user.session ] && cp -a /src/user.session /dst/ || true; [ -f /src/bot.session ] && cp -a /src/bot.session /dst/ || true'

docker compose pull && docker compose up -d
```

> **提示**：若旧库此前未配置公众号聚合群，建议启动后在扫码登录微信前，先在目标话题超级群发送 `/oaforum` 完成绑定，防止登录瞬间公众号消息触发新建独立群。

---

## 排障与开发

### Phase 0 容器纯净度、AT-SPI2 树与密钥恢复自检

`wechat-box` 内置只读诊断工具 [`scripts/inspect_atspi.py`](./scripts/inspect_atspi.py)，可随时一键核验微信进程零注入纯净度、AT-SPI2 控件树可见性与 SQLCipher 4 Page 1 `HMAC-SHA512` 解密状态：

```bash
docker compose exec wechat-box python /app/scripts/inspect_atspi.py \
  --check-purity \
  --dump-atspi \
  --verify-keys
```

### 常见问题（FAQ）

- **发送 `/login` 后扫码提示新设备安全验证或界面无响应？**  
  先私聊 Bot 发送 `/screen` 查看当前 `:1` 虚拟桌面实时截图；若出现滑块或手机端二次确认提示，按 [应急远程桌面](#4-应急远程桌面可选) 建立本地 SSH 隧道打开 `http://127.0.0.1:6080/vnc.html` 点选通过即可。
- **在 TG 发消息提示 `target_mismatch`？**  
  这是防发错群安全机制正常介入：说明微信端通过搜索定位到的会话顶栏标题与预期备注/群名不一致（例如联系人刚改名尚未同步，或存在同名会话）。可在该群内发送 `/wx` 检查绑定信息，或通过 `/status`、`/screen` 确认微信窗口未被弹窗遮挡。
- **TG 发出的语音在微信端显示为 `.m4a` 文件而非原生语音条？**  
  原生「按住说话」语音条依赖官方 Linux 微信 `>= 4.1.13`、容器内用户态 PulseAudio 虚拟麦克风就绪（可通过 `/status` 查看 `virtual_mic_ready` 状态）且单条语音总时长 `≤ native_voice_max_s`（默认 `120s`）。任一条件不满足时会自动无损降级为 `.m4a` 音频文件发送，确保消息绝不丢失。
- **为什么群聊红包没有一键拆开按钮？**  
  官方 Linux 微信 4.x 桌面端本身不支持在电脑上拆群红包（仅支持单聊好友转账收款与单聊红包领取），桥接严格遵循官方客户端原生行为，绝不使用任何协议破解或外挂接口，因此群红包仅在 TG 渲染卡片提醒前往手机微信领取。

### 仓库目录结构

```text
.
├── wechat_box/              # wechat-box 容器守护进程（运行于 Linux 微信侧）
│   ├── key_extractor.py     # /proc/<pid>/mem 只读 SQLCipher 4 密钥提取与 Page 1 HMAC 验真
│   ├── sqlcipher_pool.py    # SQLCipher 4 只读连接池（含纯 Python WAL 页叠加与 Zstd 解压）
│   ├── db_watcher.py        # Linux inotify + WAL 监控、首登高水位保护与持久化事件环
│   ├── parser.py            # WCDB 4.x 全量消息解析（XML + 零代码生成 Wire Protobuf）
│   ├── dat_decrypt.py       # 微信 V3 XOR / V4 AES-128-ECB+XOR .dat 媒体流式解密
│   ├── atspi_tree.py        # AT-SPI2 无障碍树探针、登录态检测与聊天顶栏标题提取
│   ├── x11_input.py         # X11 XTEST 拟人键鼠、多目标剪贴板、截图与 PulseAudio 虚拟麦播音
│   ├── ui_queue.py          # 单锁串行 UI 队列、防发错群核验与 is_sender=1 出站确认闭环
│   ├── voip.py              # 单聊实时音视频通话守护、双虚拟声卡/x11grab/v4l2 媒体流与全双工 WS
│   ├── process.py           # Xtigervnc / Openbox / 双声卡 / 微信进程监管与可选 tun2socks 代理
│   └── server.py            # Unix Socket HTTP REST + SSE + VoIP WS 服务端 (wechatd)
├── tg_bridge/               # tg-bridge 容器桥接引擎（运行于 Telegram MTProto 侧）
│   ├── core.py              # SSE 消费、双模式路由、相册防抖、出站队列与双向消息调度
│   ├── calls.py             # 辅助 TG 号 (Relay) PyTgCalls 单聊原生 1v1 音视频电话桥接引擎
│   ├── cards.py             # Pillow 800px 微信风格高清卡片渲染与纯文本社交分享口令提取
│   ├── social.py            # 小红书笔记趁鲜预取、b23.tv/抖音短链解析与追踪参数清洗
│   ├── reader.py            # 可选本机轻量阅读器、官方内嵌播放器与 Telegram Mini App 服务
│   ├── media.py             # SILK v3 <-> Opus/PCM、WXGF HEVC+Alpha -> VP9 .webm 媒体转码
│   ├── sticker_packs.py     # 微信表情自动归集与 /addsticker Telegram 贴纸包分卷管理
│   ├── commands.py          # Bot 斜杠命令路由、交互式选择器与公私聊作用域菜单注册
│   ├── pinyin.py            # 零外部依赖 GB2312 汉字拼音首字母与联系人权重检索
│   ├── login.py             # 一次性安全配对守卫、TG 零明文数字键盘/扫码登录与微信扫码流
│   ├── tgtransfer.py        # Telethon MTProto 多连接 512 KiB 分块并发大文件传输
│   └── store.py             # 100% 兼容旧版 bridge.db 的 SQLite 状态存储
├── docker/                  # Openbox 无边框固定窗口规则与零注入容器入口脚本
├── scripts/inspect_atspi.py # Phase 0 进程纯净度、AT-SPI2 树与密钥恢复只读自检工具
├── tests/                   # 基础设施反目标审计、数据解密解析、运行时与跨服务 E2E 测试集
├── compose.yaml             # 生产环境双容器编排（默认拉取 GHCR 预构建镜像）
├── compose.build.yaml       # 本地源码构建覆盖编排文件
└── setup.sh                 # VPS 环境检查、配置初始化与旧版数据库无损迁移校验脚本
```

### 本地开发与测试

项目使用 [`uv`](https://docs.astral.sh/uv/) 管理 Python 3.12+ 依赖，所有核心解析、纯 Python SQLCipher 4 解密、卡片渲染与 E2E 测试均可在无微信客户端的 CI 环境中离线运行：

```bash
uv sync --dev
uv run ruff check .
uv run pytest -v
```

---

## 许可证与声明

本项目基于 [MIT License](./LICENSE) 开源。

- 本项目仅提供无障碍辅助操作与本地个人数据互操作工具，**不包含**任何微信客户端二进制文件（镜像构建时均直接从腾讯官方分发地址拉取原版安装包），亦**不包含**任何协议逆向破解、二进制补丁或进程注入代码。
- 请仅将本项目用于您本人合法持有的个人账号消息同步，遵守所在地法律法规及对应平台服务条款。
