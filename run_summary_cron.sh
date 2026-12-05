#!/usr/bin/env bash
set -euo pipefail

BOT_DIR="/home/antigravity/day-trader-bot"
LOG_FILE="$BOT_DIR/trader/summary_cron.log"
mkdir -p "$BOT_DIR/trader"

if [ -f "$BOT_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$BOT_DIR/.env"
  set +a
fi

{
  echo "=== $(date -u '+%Y-%m-%d %H:%M:%S UTC') ==="
  /usr/bin/python3 "$BOT_DIR/daily_summary.py" --telegram
} >> "$LOG_FILE" 2>&1 || true
