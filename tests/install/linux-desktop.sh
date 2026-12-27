#!/bin/bash
# Run only under an isolated test user, with a private session bus.
set -euo pipefail
umask 077
if [[ -z "$XDG_RUNTIME_DIR" || -z "$DBUS_SESSION_BUS_ADDRESS" ]]; then
    echo 'Start a private session bus and set XDG_RUNTIME_DIR.' >&2
    exit 2
fi
printf '%s' test-only | gnome-keyring-daemon --unlock --components=secrets > /dev/null
exec python3 -IBu "$@"
