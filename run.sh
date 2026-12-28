#!/bin/sh
cd "$(dirname "$0")" || exit 1
set -a
[ -f .env ] && . ./.env
set +a
exec python3 staatsoper_watcher.py
