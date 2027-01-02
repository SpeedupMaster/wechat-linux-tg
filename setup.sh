#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# wechat-linux-tg VPS 部署与旧版 wechat-telegram-bridge 无损迁移校验脚本
# 用法:
#   ./setup.sh                        # 常规环境自检 + 生成 .env / config.toml
#   ./setup.sh --migrate /path/to/old # 校验旧版 bridge.db / *.session 并引导无损迁移
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIGRATE_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --migrate)
      MIGRATE_DIR="${2:-}"
      if [[ -z "${MIGRATE_DIR}" ]]; then
        echo "[ERROR] --migrate 需要指定旧项目数据目录路径" >&2
        exit 1
      fi
      shift 2
      ;;
    -h|--help)
      echo "用法: $0 [--migrate <legacy_data_dir>]"
      exit 0
      ;;
    *)
      echo "[ERROR] 未知参数: $1" >&2
      exit 1
      ;;
  esac
done

log_info() { echo "[INFO]  $*"; }
log_warn() { echo "[WARN]  $*"; }
log_err()  { echo "[ERROR] $*" >&2; }

check_arch_and_docker() {
  local arch target_platform
  arch="$(uname -m)"
  case "${arch}" in
    x86_64|amd64)
      target_platform="linux/amd64"
      ;;
    aarch64|arm64)
      target_platform="linux/arm64"
      ;;
    *)
      log_err "当前仅支持 x86_64 (linux/amd64) 与 aarch64 (linux/arm64) 架构，当前架构为: ${arch}"
      exit 1
      ;;
  esac
  log_info "CPU 架构检查通过: ${arch} (${target_platform})"

  if ! command -v docker >/dev/null 2>&1; then
    log_err "未检测到 docker，请先安装 Docker Engine。"
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    log_err "未检测到 Docker Compose v2 插件 (docker compose)。"
    exit 1
  fi
  log_info "Docker 与 Docker Compose v2 检查通过。"
}

check_memory_and_swap() {
  if [[ ! -r /proc/meminfo ]]; then
    log_warn "无法读取 /proc/meminfo，跳过内存与 Swap 检查。"
    return
  fi

  local mem_kb swap_kb mem_mb swap_mb
  mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
  swap_kb="$(awk '/^SwapTotal:/ {print $2}' /proc/meminfo)"
  mem_mb=$((mem_kb / 1024))
  swap_mb=$((swap_kb / 1024))

  log_info "检测到物理内存: ${mem_mb} MiB，Swap: ${swap_mb} MiB（双容器内存上限合计 2816 MiB：wechat-box 2048 MiB + tg-bridge 768 MiB）"
  if (( mem_mb < 1800 )); then
    log_warn "物理内存低于 2 GiB，建议至少配置 1~2 GiB Swap 以防系统 OOM。"
  fi
  if (( swap_mb == 0 )); then
    log_warn "当前未启用 Swap。对于 2 GiB VPS，建议执行以下命令创建 2G Swap:"
    echo "        sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile"
  fi
}

init_config_files() {
  cd "${ROOT_DIR}"
  if [[ ! -f .env ]]; then
    cp .env.example .env
    chmod 600 .env
    log_info "已从 .env.example 生成 .env（权限 600），请编辑填入 TG_BOT_TOKEN（可选填入 TG_API_ID / TG_API_HASH）。"
  else
    log_info "检测到已有 .env，跳过覆盖。"
  fi

  if [[ -d config.toml ]] && [[ -z "$(ls -A config.toml)" ]]; then
    rmdir config.toml
  fi
  if [[ ! -f config.toml ]]; then
    cp config.example.toml config.toml
    log_info "已从 config.example.toml 生成 config.toml。"
  else
    log_info "检测到已有 config.toml，跳过覆盖。"
  fi
}

verify_legacy_migration() {
  local src_dir="$1"
  local db_file="${src_dir}/bridge.db"
  local user_sess="${src_dir}/user.session"
  local bot_sess="${src_dir}/bot.session"

  log_info "开始校验旧版 wechat-telegram-bridge 数据目录: ${src_dir}"
  if [[ ! -f "${db_file}" ]]; then
    log_err "未找到旧版数据库: ${db_file}"
    exit 1
  fi

  if [[ -f "${user_sess}" ]]; then
    log_info "发现 Telethon 用户会话: ${user_sess}"
  else
    log_warn "未发现 user.session，启动后需通过 Telegram 内联键盘重新登录个人号。"
  fi

  if [[ -f "${bot_sess}" ]]; then
    log_info "发现 Telethon Bot 会话: ${bot_sess}"
  else
    log_warn "未发现 bot.session，首次启动将自动用 TG_BOT_TOKEN 创建。"
  fi

  if command -v python3 >/dev/null 2>&1; then
    python3 - "${db_file}" <<'PY'
import sqlite3
import sys

db_path = sys.argv[1]
required_tables = {"threads", "topics", "msgmap", "sent"}
optional_tables = {"kv", "article_cache", "tg_outbox"}

conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
try:
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    missing = sorted(required_tables - tables)
    if missing:
        print(f"[ERROR] bridge.db 缺少必需的核心表: {', '.join(missing)}", file=sys.stderr)
        sys.exit(2)

    present_opt = sorted(optional_tables & tables)
    print(f"[INFO]  核心表校验通过: {', '.join(sorted(required_tables))}")
    print(f"[INFO]  扩展表检测结果: {', '.join(present_opt) if present_opt else '无（启动后自动建表）'}")

    for tbl in ("threads", "topics", "msgmap", "sent"):
        cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        print(f"[INFO]    - {tbl}: {cnt} 条记录")

    # 检查是否存在公众号 (gh_*) 绑定以及 kv 中是否配置了 oa_forum_chat
    gh_threads = 0
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()]
        wx_col = next((c for c in ("wx_thread", "wx_id", "thread_id", "peer_id") if c in cols), cols[0] if cols else None)
        if wx_col:
            gh_threads = conn.execute(
                f"SELECT COUNT(*) FROM threads WHERE {wx_col} LIKE 'gh_%'"
            ).fetchone()[0]
    except sqlite3.Error:
        pass

    oa_forum_chat = None
    if "kv" in tables:
        try:
            row = conn.execute("SELECT value FROM kv WHERE key='oa_forum_chat'").fetchone()
            if row and row[0]:
                oa_forum_chat = row[0]
        except sqlite3.Error:
            pass

    if oa_forum_chat:
        print(f"[INFO]  已检测到公众号聚合话题群 oa_forum_chat={oa_forum_chat}（迁移后不会轰炸新建公众号独立群）。")
    else:
        print(
            "[WARN]  未检测到 kv.oa_forum_chat 配置！"
            f"（当前旧库含 {gh_threads} 个 gh_* 公众号绑定）。\n"
            "        强烈建议启动后先在目标 Telegram 话题群发送 /oaforum 绑定公众号聚合话题群，"
            "避免大量 gh_* 公众号消息触发新建独立群刷屏！"
        )
finally:
    conn.close()
PY
  elif command -v sqlite3 >/dev/null 2>&1; then
    local found_tables
    found_tables="$(sqlite3 "${db_file}" ".tables")"
    for tbl in threads topics msgmap sent; do
      if ! grep -qw "${tbl}" <<<"${found_tables}"; then
        log_err "bridge.db 缺少必需的核心表: ${tbl}"
        exit 1
      fi
    done
    log_info "核心表 (threads, topics, msgmap, sent) 校验通过。"
    log_warn "建议启动后使用 /oaforum 确认公众号 (gh_*) 聚合话题群绑定。"
  else
    log_err "需要 python3 或 sqlite3 以校验 bridge.db 表结构。"
    exit 1
  fi

  local project_name volume_name
  project_name="$(basename "${ROOT_DIR}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
  volume_name="${COMPOSE_PROJECT_NAME:-${project_name}}_bridge_data"
  log_info "无损导入命令参考（不修改原目录文件，先创建目标卷并复制）："
  echo "  docker volume create ${volume_name}"
  echo "  docker run --rm -v \"${src_dir}:/src:ro\" -v \"${volume_name}:/dst\" alpine:3.20 \\"
  echo "    sh -c 'cp -a /src/bridge.db /dst/ && [ -f /src/user.session ] && cp -a /src/user.session /dst/ || true; [ -f /src/bot.session ] && cp -a /src/bot.session /dst/ || true'"
}

main() {
  check_arch_and_docker
  check_memory_and_swap
  init_config_files
  if [[ -n "${MIGRATE_DIR}" ]]; then
    verify_legacy_migration "${MIGRATE_DIR}"
  fi

  cat <<'EOF'

================================================================================
下一步操作指引:
  1. 编辑 .env，填写必填项 TG_BOT_TOKEN（留空 TG_API_ID / TG_API_HASH 自动走纯 Bot API 话题模式，一并填入则启用个人号增强；可选 WECHAT_PROXY）。
  2. 拉取 GitHub Actions 预构建镜像并启动双容器（免本地编译，推荐 2GB VPS 使用）:
       docker compose pull && docker compose up -d
     （如需在本地从源码构建镜像：docker compose -f compose.yaml -f compose.build.yaml up -d --build）
  3. 通过 Telegram 私聊 Bot 发送 /login <配对码> 完成绑定，再发 /login 扫码登录微信。
  4. 如需应急查看容器桌面，请在本地通过 SSH 隧道映射 127.0.0.1:6080 并私聊机器人发送 /vnc 获取一次性鉴权链接:
       ssh -L 6080:127.0.0.1:6080 <user>@<vps-ip>
  5. Phase 0 进程纯净度与 AT-SPI2 自检:
       docker compose exec wechat-box python /app/scripts/inspect_atspi.py --check-purity --dump-atspi
================================================================================
EOF
}

main "$@"
