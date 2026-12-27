#!/bin/sh
set -eu
umask 077
export XDG_RUNTIME_DIR=/tmp/xdg
mkdir -p "$HOME" "$XDG_RUNTIME_DIR"
# This login collection and its dummy unlock string die with the container.
printf '%s' test-only | gnome-keyring-daemon --unlock --components=secrets > /dev/null
exec python3 -IBu tests/gateway/keyring.py /bin/mrassistant /bin/mrassistant-gateway /bin/traefik
