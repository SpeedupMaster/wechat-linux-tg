# Changelog

All notable changes to `wechat-linux-tg` are documented in this file.
This project adheres to [Semantic Versioning](https://semver.org/).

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
