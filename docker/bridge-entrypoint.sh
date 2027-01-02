#!/bin/sh
set -eu

if [ "$(id -u)" = "0" ]; then
    mkdir -p /app/data /tmp/wxbridge-home
    chmod 0700 /tmp/wxbridge-home
    chown 10001:10001 /tmp/wxbridge-home
    export HOME=/tmp/wxbridge-home

    if [ "$(stat -c '%u:%g' /app/data 2>/dev/null || true)" != "10001:10001" ] \
        || [ -n "$(find /app/data \( ! -user 10001 -o ! -group 10001 \) -print -quit 2>/dev/null || true)" ]; then
        chown -R 10001:10001 /app/data
    fi

    cfg_src="${WXBRIDGE_CONFIG:-/etc/wxbridge/config.toml}"
    if [ -f "$cfg_src" ] && ! setpriv --reuid=10001 --regid=10001 --clear-groups test -r "$cfg_src"; then
        install -d -m 0700 -o 10001 -g 10001 /tmp/wxbridge-runtime
        install -m 0400 -o 10001 -g 10001 "$cfg_src" /tmp/wxbridge-runtime/config.toml
        export WXBRIDGE_CONFIG=/tmp/wxbridge-runtime/config.toml
    fi

    exec setpriv --reuid=10001 --regid=10001 --clear-groups "$@"
fi

exec "$@"
