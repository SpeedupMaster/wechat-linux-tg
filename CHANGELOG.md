# Changelog

All notable changes to `wechat-linux-tg` are documented in this file.
This project adheres to [Semantic Versioning](https://semver.org/).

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
