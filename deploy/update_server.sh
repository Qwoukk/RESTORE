#!/usr/bin/env bash
# Обновление кода на сервере без потери базы/сессии/.env:
#   bash /tmp/refit/deploy/update_server.sh
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR=/opt/refit
cp "$SRC_DIR"/*.py "$SRC_DIR"/requirements.txt "$APP_DIR/"
cp -r "$SRC_DIR"/deploy/* "$APP_DIR/deploy/"
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
chown -R refit:refit "$APP_DIR"
systemctl restart refit-bot
sleep 5
systemctl --no-pager status refit-bot | head -15
