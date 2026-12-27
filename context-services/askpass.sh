#!/bin/sh
# Called only by trusted Git. Credentials never appear in git arguments.
set -eu
case "$1" in
  Username*) printf '%s\n' "$MRA_USER" ;;
  Password*) cat "$MRA_FILE" ;;
  *) exit 1 ;;
esac
