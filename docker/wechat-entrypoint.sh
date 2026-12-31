#!/bin/sh
set -eu

# Enforce zero process injection: never allow LD_PRELOAD or LD_AUDIT to leak into WeChat.
unset LD_PRELOAD
unset LD_AUDIT

WECHAT_HOME="${WECHAT_HOME:-/var/lib/wechat}"
mkdir -p "${WECHAT_HOME}/.config/openbox" "${WECHAT_HOME}/.local/share"
if [ -f /etc/xdg/openbox/rc.xml ]; then
    cp -f /etc/xdg/openbox/rc.xml "${WECHAT_HOME}/.config/openbox/rc.xml"
fi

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
export ELECTRON_DISABLE_SANDBOX="${ELECTRON_DISABLE_SANDBOX:-1}"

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
