# Changelog

All notable changes to `wechat-linux-tg` are documented in this file.
This project adheres to [Semantic Versioning](https://semver.org/).

## [1.2.2] - 2027-01-03

### Added
- **Pluggable Speech-to-Text (`tg_bridge/stt.py`) & Alibaba Cloud Bailian `qwen-audio-4-asr`**: Replaced single-model `tg_bridge/whisper.py` with a vendor-neutral STT subsystem (`STTProvider` protocol, provider registry, magic-byte container sniffer `PreparedAudio`, `[stt]` config section, and dedicated direct `_get_stt_http_client()`). Added native support for **Alibaba Cloud Bailian (domestic DashScope) `qwen-audio-4-asr`** (`STT_API_KEY` / `DASHSCOPE_API_KEY`, auto-adapting across shared `/compatible-mode/v1`, `{WorkspaceId}.cn-beijing.maas.aliyuncs.com` bare/compatible workspace domains, and native `/api/v1/.../multimodal-generation/generation` routes, with ITN and `system` hotword/context biasing), alongside built-in generic `OpenAITranscriptionsProvider` (`[stt].provider = "openai"` for self-hosted `vLLM` / OpenAI-compatible `/audio/transcriptions`), dynamic `/status` engine labels, and 100% backward-compatible `CloudflareWhisperProvider` (`CF_ACCOUNT_ID` / `CF_API_TOKEN`) fallback with cross-provider `base_url` isolation.
- **Size-Capped Automatic Download for Incoming WeChat Videos & Files**: Added `[media]` `auto_fetch_video_max_mb` (default `50` MiB) and `auto_fetch_file_max_mb` (default `20` MiB, set `0` to disable) to automatically trigger background WeChat downloads and deliver full streaming videos (`supports_streaming=True`) and files (including eligible multi-item album videos without duplicate retry clicks on UI failure), while automatically capping against Bot API `max_upload_bytes` and skipping self-sent messages, Official Accounts (`gh_*`), unknown-size (`0 B`) items, and unmentioned messages in `Archive` forum supergroups.

## [1.2.1] - 2027-01-02

### Added
- **Historical Upward-Scroll Chat Bubble Locator & Automatic Bottom Restore**: Added contiguous WCDB window DP alignment with X11 wheel-up (`button=4`) scrolling, top-edge micro-nudge unclipping, strict ambiguity rejection (`require_unambiguous=True` for destructive recalls/edits), and guaranteed bottom viewport restoration (`button=5`) across native quote replies, recalls, edit-replaces (`/v1/replace_text`), pats (`拍一拍`), and on-demand media fetches (`[ui]` `history_max_offset` / `history_scroll_max_pages` / `history_scroll_wheel_clicks`).

### Fixed
- **Video & Large File On-Demand Download Reliability (`[📥 让微信下载并回传]`)**:
  - Trigger `video` (`43`/`62`) and `file` (`49/6`) downloads by **left-clicking** the message bubble/card first instead of opening a right-click `QMenu` context menu (whose Qt6 X11 pointer grab previously swallowed subsequent `Button1` clicks when WeChat 4.x had no `"下载"` menu item), falling back to right-click menu probing only for unlanded `file` cards when no viewer opened.
  - Extend `/v1/media/{uid}/fetch` landing waits for `video` and `file` past the `2.0s` image fast-bailout (up to `30s` initial + automatic renewal up to `timeout` while bytes grow on disk), index `<videomsg rawmd5>`, avoid premature `1.2s` `Escape` termination of streaming video players, and automatically dismiss any auto-opened Video Player window once the `.mp4` lands.
  - Preserve group sender headers on in-place video replacement and display explicit `⚠️` failure reasons in the Telegram caption on `WeChatdError` instead of wiping the warning line.
- **Temporary Download Suffix Filtering & Partial Chunk-Flush Guard**: Ignore in-progress temporary files (`.temp`, `.tmp`, `.part`, `.crdownload`, `.downloading`, `.aria2`, `.dl`) in `MediaFileLocator` so `*.temp` stems never shadow real filenames, and wait across mid-download TCP stalls whenever a `>= 64 KiB` `file`/`video` on disk is still `< 95%` of its declared `<totallen>`/`length`.

## [1.2.0] - 2027-01-02

### Added
- **Pure HTTP Bot-Only Mode without `TG_API_ID` / `TG_API_HASH`**: Allow deploying `tg-bridge` with **only `TG_BOT_TOKEN`** over pure HTTP Telegram Bot API (`httpx`, zero `TelegramClient` instances and zero `.session` files). Includes `HttpBotClient` (four-way Forum Topic `reply_to` disambiguation into `message_thread_id` + `reply_parameters`, Telethon 1.46+ inline & persistent Mini App `web_app` keyboard serialization, `sendMediaGroup` albums with partial oversize sibling preservation, smart `editMessageText` / `editMessageCaption` / `editMessageMedia` auto-fallback, and Local Bot API `bot_api_base_url` / `bot_api_max_upload_mb` support) and `BotApiPoller` (per-chat FIFO lanes + concurrent callbacks/reactions + at-most-once `kv` offset persistence). Default `bridge.mode = "auto"` selects `topics` in Bot-only mode and persists across progressive upgrades to MTProto when `TG_API_ID` / `TG_API_HASH` are added later.
- **`Main + Archive` Dual-Forum Supergroup Routing & `/linkmany` Batch Picker**: Added `main_forum_chat` (`/mainforum [off]`), `/tomain`, `/toarchive`, and `/linkmany` interactive multi-select paginated contact/group picker (5 filter tabs, pinyin search, `<= 24`-byte callback protocol, early `CallbackQuery` ack, and `FloodWait`-resilient checkpoint retry) plus `config.toml`-only `[bridge]` static slot pre-seeding (`main_forum_chat`, `forum_chat`, `oa_forum_chat`).
- **WebView Credential Revocation (`/revoke_web [all]`)**: Added one-command HMAC signature salt rotation to immediately invalidate leaked Moments, Contacts, Profile Mini App links and temporary WebView session cookies (`all` also rotates historical `/history/*` links) while refreshing the private reply keyboard.

### Security
- **noVNC WebSocket Token & Origin Authentication**: Require constant-time `?token=` verification (printed via `/vnc` in private chat) and loopback `Origin` checks on the built-in aiohttp noVNC WebSocket proxy.
- **Dial-Layer Public IP Pinning (DNS Rebinding SSRF Protection)**: Enforce connect-time resolved-IP validation across shared public HTTP clients and link/cover fetchers, and harden `wechatd` `/v1/media/{uid}/fetch` `thread_id` ownership verification.
- **Strict Fail-Closed Callback Ownership & Container Privilege Drop**: Enforce strict `is_strict_owner` gating across all inline button callbacks (`wxpay:`, `wxmb:`, `wxstt:`, `wxmf:`, `wxfr:`, `wxui:`) and `/addsticker` media downloads; drop `tg-bridge` container privileges to non-root `10001:10001` via `setpriv` with `2770`/`0660` UDS isolation and read-only `config.toml` staging fallback.

### Fixed
- **Container Hygiene & Linux Runtime Stability**: Isolate `PulseAudio` runtime `HOME` to `/var/lib/wechat`, persist a stable 32-hex `/etc/machine-id` across container rebuilds, gate idle VoIP AT-SPI polling on active calls, and preserve untitled WeChat dialog slots during renderer reaping.
- **Outbound UI Reliability & Quote Backfill**: Decouple `UIQueue` wait vs. execution timeouts, scrub X11 clipboard immediately after paste, verify caption input focus before typing media captions, eliminate duplicate `@mention` paste and support `@所有人` / `@all`, enforce `>= 3` humanized pointer motion frames, backfill delayed outbound `svr_id`, and summarize non-XML sticker quotes cleanly.

## [1.1.5] - 2027-01-01

### Fixed
- **Preserve Live `wechatd.sock` on Partial Container Updates**: Removed redundant `rm -f /run/wxbridge/wechatd.sock` from the `token-init` service in `compose.yaml` (`WeChatdServer.start` already unlinks stale sockets on bind), preventing standalone `tg-bridge` recreations from deleting an active `wechat-box` Unix domain socket.
- **Friendly `wechat-box` Disconnect Notices**: Added `is_wechatd_unreachable_error` / `format_wechatd_unreachable_notice` across auth callbacks (`/login`, `/wxlogin`, screenshot & retry buttons), `/screen`, `/status`, outgoing sends, and all Telegram inline button callbacks so temporary `wechat-box` restarts show clear Chinese guidance and concise warnings instead of unhandled `httpx.ConnectError: [Errno 2]` tracebacks.

## [1.1.4] - 2027-01-01

### Added
- **Clean Mini Program Cards**: Render WeChat Mini Programs (`49/33`, `49/36`) as clean image cards without redundant metadata footers or buttons.

### Fixed
- **Telegram Basic Group Dual-ID Quote Replies & Native Quote Matching**: Mirror and resolve independent `bot`/`user` message-ID spaces in Telegram Basic Groups (real-time mirroring with race buffer + on-demand `tg_fwd_index` fingerprint backfill) so replying to WeChat messages triggers native WeChat `49/57` quote replies instead of falling back to plain text; prevent leaking the Telegram Bot's display name (`WeChat`) into fallback quote prefixes by extracting real group sender headers or resolving DM contact names; harden desktop native quote targeting with full-width `QListView` row matching, whitespace-normalized multiline hints, retry click candidates, and diagnostic logging.
- **Service Notifications**: Remove the redundant detail link button from WeChat service notification messages.

## [1.1.3] - 2027-01-01

### Added
- **In-Place Red Packet & Transfer Card Status Updates**: Passively track WeChat red packet (`send_id`) and transfer (`transfer_id` / `paysubtype`) status transitions across `general.db` and `10000` system claim notices, updating existing Telegram cards in-place (both Bot messages and right-aligned `via_bot` inline cards, plus plain-text fallback cards) to settled/opened/expired states and removing claim buttons automatically.

### Fixed
- **Xiaohongshu Multi-CDN Image Failover & Probe-First Retry**: Preserve `xhscdn.com` fallback URLs (`urlDefault` / `url` / `infoList` / `urlPre`) in `Article` (including IPC serialization), expand `sns-na-i2.xhscdn.com` mirror hosts (`sns-img-qc`, `sns-img-hw`, `sns-img-bd`), normalize fallback WebP images to JPEG for Telegram albums, reuse a persistent XHS HTTP client, and probe the first image sequentially with per-host cooldown so a single dead/rate-limited `sns-na-i2` node automatically fails over instead of aborting the whole album.
- **Xiaohongshu Fallback Card Cover Thumbnail**: Stop copying non-HTTP WeChat `<appattach><cdnthumburl>` hex IDs into `link["thumb_url"]` (`appmsg.py`), ignore non-HTTP values when resolving `cover_url` (`handlers.py`), and fetch XHS fallback card covers through multi-CDN failover so fallback cards keep their cover thumbnail.

## [1.1.2] - 2027-01-01

### Changed
- **In-Place On-Demand Media Fetch Updates**: Clicking `[📥 让微信下载并回传]` now replaces existing Telegram media messages in-place via `edit_message(..., file=...)` instead of sending a second reply message; once the original image is fetched, all caption text and buttons are cleared (in both DM and group chats) so only the clean image remains. Text-only placeholders (e.g. unlanded files or images without thumbnails) send the replacement media and automatically delete the old placeholder.
- **Compact Contact Cards**: Refined contact card layout and added a copyable WeChat ID caption.
- **Friend Verification Simplification**: Removed the legacy `/accept` slash command in favor of inline approval buttons and the Contacts Mini App.

### Fixed
- **WXGF (HEVC) Native Resolution Decoding**: Fixed static WXGF chat, Moments, and chat-history photos being downscaled to sticker `max_edge=384` (e.g. `175×384`) and forced to 32-bit RGBA PNG by decoding static WXGF at native resolution (`max_edge=0`, `rgb24` when opaque).
- **WXGF Original Quality Detection**: Added header-only `.dat` MIME sniffing (`sniff_dat_mime`) so standard (non-HD) WXGF/HEVC `attach` images are no longer misclassified as incomplete due to smaller HEVC byte size vs. XML JPEG `length`, eliminating spurious preview-window popups and false `未在微信预览窗定位到「查看原图」按钮` warnings.
- **Avatar & Group Mosaic Fallbacks**: Fall back to HTTP `avatar_url` and synthesize WeChat-style group mosaic avatars when local DB avatars are missing.

## [1.1.1] - 2027-01-01

### Fixed
- **Persistent Mini App Reply Keyboard Auth**: Attach permanent HMAC-SHA256 `?sig=` parameters to the `/menu` / `/start` reply keyboard WebView URLs (`/moments/feed` and `/directory/main`) because Telegram's `KeyboardButtonSimpleWebView` (`messages.RequestSimpleWebView`) does not pass `initData` (`tgWebAppData`).

## [1.1.0] - 2027-01-01

### Added
- **Moments Interactions (Like / Unlike & Top-Level Comments)**: Enabled liking, unliking, and posting top-level comments on Moments directly from the Telegram Mini App via zero-injection AT-SPI2 post disambiguation + Pillow pixel verification (two-dot `..` pill, green focus border, and enabled `#07C160` Send button safety gate) with `sns.db` closed-loop confirmation, idempotency deduplication, and EN/ZH UI support (`POST/DELETE /v1/moments/{id}/like`, `POST /v1/moments/{id}/comments`).
- **Persistent Mini App Reply Keyboard**: Added `/menu` (`/keyboard`) persistent quick-launch reply keyboard for Moments and Contacts Mini Apps in Bot private chat, and aligned `/contacts` button sizing.
- **On-Demand Standalone Group Binding**: Added `/togroup` and `/totopic` commands to flexibly switch or bind WeChat sessions between Forum Topics and standalone Telegram groups.
- **Builtin System Session Avatars**: Added supersampled fallback icons for WeChat system sessions (`notifymessage`, `filehelper`, `weixin`, `brandsessionholder`, `brandservicesessionholder`, `fmessage`, `newsapp`, `mphelper`, `qqmail`, `medianote`) when no DB avatar exists.

### Fixed
- **Lazy Pillow Loading**: Deferred `PIL` imports inside `tg_bridge.system_avatars` so startup memory stays lean and `test_tg_bridge_media_modules_keep_pillow_lazy_and_core_trims_plugins` passes cleanly.

## [1.0.0] - 2027-01-01

First official stable release of **wechat-linux-tg** (zero-injection official Linux WeChat 4.x ↔ Telegram MTProto bidirectional bridge).

### Highlights
- **Bidirectional Messaging & Rich Content**: Real-time text, images, albums, videos, files, stickers (static/GIF/TGS/WebM), voice notes (SILK v3 ↔ Opus + optional Cloudflare Whisper STT + native hold-to-talk WeChat voice sending), quotes, mentions, edits, recalls, pats, and native combined forwards (`49/19`).
- **Mini Apps & Web Viewers**: Built-in Moments (`朋友圈`) feed & publishing, Contacts & Address Book (`通讯录`), combined chat history viewer, and Xiaohongshu / Douyin / Bilibili reader & embed player (with optional Cloudflare Tunnel profile).
- **Phone-Only Incoming Call Notifications**: Removed experimental VoIP media bridging (`py-tgcalls`/`ntgcalls`, archived in the `voip` branch) for stability and lean runtime footprint; kept read-only 1-on-1 incoming call detection with live blockquote call cards directing users to answer on mobile WeChat.
- **Image Size & Memory Optimizations**:
  - Multi-arch `linux/amd64` + `linux/arm64` GHCR images sharing a `debian:bookworm-slim` base with trimmed Python 3.12 runtime, source-built minimal `Pillow`, custom-built stripped FFmpeg 7.1.1, and `zstd` level-9 OCI compression.
  - Dropped unused `segno`, `iptables`, `pycairo`, `httpx` (in `wechat-box`), and `cryptography` wheel (in `tg-bridge`, replaced with system `libcrypto.so.3` + `pyaes` fallback).
  - Built-in aiohttp noVNC proxy (replacing standalone `websockify`), isolated idle-exiting `curl_cffi` worker subprocess, periodic memory hygiene (`malloc_trim`, `PRAGMA shrink_memory`, bounded LRU/TTL caches, idle WeChatAppEx renderer reaping), and `MALLOC_ARENA_MAX=2` / `MALLOC_MMAP_THRESHOLD_=131072`.
- **Release & Registry Management**:
  - Official versioned releases follow `vX.Y.Z` tags; GHCR publishes multi-arch (`linux/amd64`, `linux/arm64`) images tagged `latest` and `X.Y.Z` only, automatically pruning obsolete `sha-*` and unreferenced untagged package versions.
