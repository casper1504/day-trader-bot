#!/usr/bin/env bash
set -euo pipefail

BOT_DIR="/home/antigravity/day-trader-bot"
LOG_FILE="$BOT_DIR/trader/cron.log"
mkdir -p "$BOT_DIR/trader"

# Load .env if present (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, etc.)
if [ -f "$BOT_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$BOT_DIR/.env"
  set +a
fi

{
  echo "=== $(date -u '+%Y-%m-%d %H:%M:%S UTC') ==="
  /usr/bin/python3 "$BOT_DIR/bot.py" --auto-paper --telegram --set-alerts
} >> "$LOG_FILE" 2>&1 || true
