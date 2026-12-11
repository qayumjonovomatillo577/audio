#!/bin/bash
set -e

# Load from local-api.env if present, otherwise use env vars
if [[ -f /opt/bot/local-api.env ]]; then
  set -a
  source /opt/bot/local-api.env
  set +a
fi

API_ID="${API_ID:-}"
API_HASH="${API_HASH:-}"
PORT="${PORT:-8081}"
DIR="${DIR:-/var/lib/telegram-bot-api}"
LOG="${LOG:-/var/log/telegram-bot-api.log}"

if [[ -z "$API_ID" || -z "$API_HASH" ]]; then
  echo "❌ API_ID va API_HASH kerak (env vars yoki /opt/bot/local-api.env)"
  exit 1
fi

mkdir -p "$DIR" "$(dirname "$LOG")"

# --local rejimida server: fayllarni o'z diskida saqlaydi.
/usr/local/bin/telegram-bot-api \
  --api-id="$API_ID" \
  --api-hash="$API_HASH" \
  --http-port="$PORT" \
  --dir="$DIR" \
  --log="$LOG" \
  --local \
  --verbosity=1 &
SERVER_PID=$!

# Server ishlayganida bot ishga tushiriladi.
for _ in $(seq 1 30); do
  if curl -s -o /dev/null "http://127.0.0.1:$PORT/"; then
    break
  fi
  sleep 1
done

exec /opt/venv/bin/python /opt/bot/bot.py
