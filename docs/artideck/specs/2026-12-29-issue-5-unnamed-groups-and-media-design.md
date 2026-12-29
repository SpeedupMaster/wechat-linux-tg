# Issue #5 设计文档：未命名微信群外发校验、标题自动同步与原图转发优化

在不降低防错发校验底线的前提下支持未命名微信群从 Telegram 外发，补齐 `contact.updated` 首次入库事件并实现方案 B 通用备注/群名自动同步与临时群分段兜底轮询，以及提供 `[media]` 下的 `original_grace_s` 原图宽限期与 `auto_fetch_self_images` 跨设备自发图片主动下载。

- Design: `.artideck/artifacts/document/issue-5-unnamed-groups-and-media/doc.xml`
- Read: `node "C:\Users\Administrator\.gemini\config\plugins\adeck\skills\artifacts\app\adeck.cjs" get --artifact document/issue-5-unnamed-groups-and-media --detail --project-dir "f:\代码\wechat-linux-tg"`
- Boards: none
- Approved: 2026-12-29
