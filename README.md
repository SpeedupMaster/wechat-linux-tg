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
- **防发错群双重核验与外发闭环**：
  - 所有 UI 发送经单一异步锁串行执行，严禁并发争抢 X11 焦点。
  - 切换会话后强制通过 AT-SPI2 核验右侧聊天顶栏标题，不一致立即中止并返回 `target_mismatch`。
  - 支持文本、引用回复、群聊真 `@`、图片/贴纸、视频/文件、基于用户态 PulseAudio 虚拟麦克风的 **Telegram → 微信原生「按住说话」语音条**（`<1.1s` 自动补静音、`>60s` 自动按 `58s` 切片，超长录音或环境不支持时无缝降级为 `.m4a` 文件）、**远程消息撤回**（支持回复 `/recall` 撤回或直接删除单条 TG 消息自动联动撤回，覆盖 TG 发出的消息与手机微信发出同步到 TG 的消息），以及**单聊好友转账 `[💸 确认收款]` / 单聊红包 `[🧧 拆开红包]` 手动按钮点击领取**（群红包遵循官方桌面端限制仅做提醒，若遇 Linux 客户端支付限制直接提示在手机上查看）。
  - 发送完成后回查 SQLCipher 对应 `Msg_<md5>` 表新增 `is_sender=1` 记录，写入 `sent` / `msgmap` 表避免自发回推重复。
- **原生无损兼容旧版 `wechat-telegram-bridge`**：
  - 完整兼容 `bridge.db` 核心表（`kv`、`threads`、`topics`、`msgmap`、`sent`、`article_cache`、`tg_outbox`）及 Telethon `user.session` / `bot.session`，支持 `groups` / `topics` 双模式与 `/oaforum` 公众号聚合话题路由。

---

## 容器拓扑

```text
token-init (alpine:3.20) ──▶ 生成 /run/wxbridge/token (0600) & staging/ (0700)
                                    │
        ┌───────────────────────────┴───────────────────────────┐
        ▼                                                       ▼
wechat-box (wx_net · 700 MiB)                          tg-bridge (tg_net · 250 MiB)
  • 官方 Linux 微信 4.x (/opt/wechat/wechat)             • Telethon MTProto (User + Bot)
  • Xtigervnc + openbox + noVNC (127.0.0.1:6080)        • BridgeCore (groups/topics/oaforum)
  • KeyExtractor + DBWatcher + UIController             • MediaPipeline (SILK->Opus / WebM / HTML)
  • wechatd HTTP+SSE (/run/wxbridge/wechatd.sock)       • SQLite bridge.db (/app/data)
  • 可选 hev-socks5-tunnel (WECHAT_PROXY)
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

### 3. 登录与应急远程桌面

- 私聊你的 Telegram Bot，按提示通过内联数字键盘完成个人号登录，随后发送 `/login` 获取微信二维码或触发一键重登。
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

## Telegram Bot 命令一览

| 命令 | 说明 |
| :--- | :--- |
| `/login` | 触发微信一键重登或返回最新扫码二维码 |
| `/screen` | 实时截取 `:1` 虚拟桌面完整 PNG 用于秒级排障 |
| `/vnc` | 查看本地 SSH 隧道与 noVNC 访问指引 |
| `/status` | 查看微信进程、登录态、SQLCipher 解密就绪度及桥接状态 |
| `/search <关键词>` | 搜索微信联系人/群聊并发起绑定 |
| `/mode <groups\|topics>` | 切换独立群模式或单超级群话题模式 |
| `/forum` | 在 `topics` 模式下绑定当前超级群为总话题群 |
| `/oaforum` | 绑定当前话题群为 `gh_*` 公众号聚合话题群 |
| `/link <wx_id>` | 将当前 Telegram 群/话题与指定微信会话手动绑定 |
| `/unlink` | 解除当前 Telegram 群/话题绑定 |
| `/recall` | 回复自己发出的消息撤回微信端消息（直接删除单条 TG 消息也会自动联动撤回） |
| `/sync` | 同步微信联系人/群名称备注与头像到已绑定的 Telegram 群 |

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
