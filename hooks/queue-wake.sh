#!/usr/bin/env bash
# Thin wrapper: all logic lives in bridge/hook.py (tested Python).
# Register with your agent scheduler every ~5 seconds; wake a worker
# ONLY when the printed JSON has "wake": true.
#   hooks/queue-wake.sh                  claim + emit wake JSON
#   hooks/queue-wake.sh --keepalive-only revive daemon, never claim (cron)
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
exec python3 -m bridge.hook "$@"
