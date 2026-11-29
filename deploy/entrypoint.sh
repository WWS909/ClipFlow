#!/bin/sh
# Starts as root only to make the mounted ./data writable, then drops to the
# unprivileged "app" user. With BROWSER_HEADFUL=1 a virtual screen (Xvfb) is
# started for the browser that publishes videos.
set -e
umask 077
mkdir -p /app/data
if [ "$(id -u)" = "0" ]; then
    chown -R app:app /app/data
    chmod 700 /app/data
    if [ "${BROWSER_HEADFUL:-0}" = "1" ] || [ "${BROWSER_HEADFUL:-}" = "true" ]; then
        exec setpriv --reuid=app --regid=app --init-groups \
            xvfb-run -a -s "-screen 0 1366x900x24" "$@"
    fi
    exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
