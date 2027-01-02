#!/bin/sh
set -eu

# Enforce zero process injection: never allow LD_PRELOAD or LD_AUDIT to leak into WeChat.
unset LD_PRELOAD
unset LD_AUDIT

WECHAT_HOME="${WECHAT_HOME:-/var/lib/wechat}"
mkdir -p "${WECHAT_HOME}/.config/openbox" "${WECHAT_HOME}/.local/share" "${WECHAT_HOME}/.wxbridge"
if [ -f /etc/xdg/openbox/rc.xml ]; then
    cp -f /etc/xdg/openbox/rc.xml "${WECHAT_HOME}/.config/openbox/rc.xml"
fi

# Per-instance persistent random machine-id so prebuilt GHCR images never share a static D-Bus ID.
MACHINE_ID_FILE="${WECHAT_HOME}/.wxbridge/machine-id"
MACHINE_ID=""
if [ -s "${MACHINE_ID_FILE}" ]; then
    CAND_ID="$(tr -d ' \t\r\n' < "${MACHINE_ID_FILE}" | tr '[:upper:]' '[:lower:]')"
    case "${CAND_ID}" in
        [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f])
            MACHINE_ID="${CAND_ID}"
            ;;
    esac
fi
if [ -z "${MACHINE_ID}" ]; then
    MACHINE_ID="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \t\r\n')"
    TMP_MID="${MACHINE_ID_FILE}.tmp.$$"
    printf '%s\n' "${MACHINE_ID}" > "${TMP_MID}"
    chmod 0644 "${TMP_MID}"
    mv -f "${TMP_MID}" "${MACHINE_ID_FILE}"
fi
for TARGET_MID in /etc/machine-id /var/lib/dbus/machine-id; do
    TARGET_DIR="$(dirname "${TARGET_MID}")"
    if [ -d "${TARGET_DIR}" ] && [ -w "${TARGET_DIR}" ]; then
        printf '%s\n' "${MACHINE_ID}" > "${TARGET_MID}" 2>/dev/null || true
    fi
done

export HOME="${WECHAT_HOME}"
export XDG_CONFIG_HOME="${WECHAT_HOME}/.config"
export XDG_DATA_HOME="${WECHAT_HOME}/.local/share"
export DISPLAY="${DISPLAY:-:1}"
export NO_AT_BRIDGE=0
export GTK_MODULES="gail:atk-bridge"
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
export QT_ACCESSIBILITY=1
export ACCESSIBILITY_ENABLED=1
export QTWEBENGINE_DISABLE_SANDBOX="${QTWEBENGINE_DISABLE_SANDBOX:-1}"

# Official Flathub / container pattern: Chromium-based WeChatAppEx (Channels / Mini-Programs)
# aborts when spawned by root or inside Docker without `--no-sandbox` (crbug.com/638180), and
# without `--disable-gpu --renderer-process-limit=3` can leak 20+ renderers & spin SwiftShader CPU.
APPEX_PATH="/opt/wechat/RadiumWMPF/runtime/WeChatAppEx"
if [ -f "${APPEX_PATH}" ] && [ ! -L "${APPEX_PATH}" ]; then
    if [ ! -f "${APPEX_PATH}.bin" ]; then
        mv "${APPEX_PATH}" "${APPEX_PATH}.bin"
    fi
    if [ -f "${APPEX_PATH}.bin" ]; then
        printf '#!/bin/sh\nexec "$(dirname "$0")/WeChatAppEx.bin" --no-sandbox --disable-gpu --renderer-process-limit=3 "$@"\n' > "${APPEX_PATH}"
        chmod 0755 "${APPEX_PATH}"
    fi
fi

exec /opt/venv/bin/python -m wechat_box "$@"
