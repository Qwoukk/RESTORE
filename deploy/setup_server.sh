#!/usr/bin/env bash
# Первичная настройка сервера (Ubuntu 22.04/24.04 или Debian 12).
# Запускается на сервере от root:  bash /tmp/refit/deploy/setup_server.sh
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"   # распакованный архив с проектом
APP_DIR=/opt/refit

echo "==> Устанавливаю Python"
apt-get update -y
apt-get install -y python3 python3-venv python3-pip

echo "==> Создаю пользователя refit"
id refit >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin refit

echo "==> Копирую проект в $APP_DIR"
mkdir -p "$APP_DIR"
# .env, базу, сессию и фото не перезаписываем, если они уже есть на сервере
for f in "$SRC_DIR"/*.py "$SRC_DIR"/requirements.txt "$SRC_DIR"/README.md; do
  cp "$f" "$APP_DIR/"
done
mkdir -p "$APP_DIR/tests" "$APP_DIR/deploy"
cp -r "$SRC_DIR"/tests/*.py "$APP_DIR/tests/" 2>/dev/null || true
cp -r "$SRC_DIR"/deploy/* "$APP_DIR/deploy/"
for f in .env refit.db refit_session.session; do
  if [ -f "$SRC_DIR/$f" ] && [ ! -f "$APP_DIR/$f" ]; then
    cp "$SRC_DIR/$f" "$APP_DIR/$f"
    echo "    скопирован $f"
  fi
done

echo "==> Проверяю прямой доступ к Telegram"
if timeout 5 bash -c "exec 3<>/dev/tcp/149.154.167.51/443" 2>/dev/null; then
  echo "    Telegram доступен напрямую — прокси не нужен"
  if grep -qE '^(MTPROXY|PROXY_URL)=' "$APP_DIR/.env" 2>/dev/null; then
    sed -i -E 's/^(MTPROXY|PROXY_URL)=/# \1=/' "$APP_DIR/.env"
    echo "    строки MTPROXY/PROXY_URL в .env закомментированы"
  fi
else
  echo "    Прямого доступа к Telegram нет — будет использован прокси из .env"
fi

echo "==> Виртуальное окружение и зависимости"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip -q
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

chown -R refit:refit "$APP_DIR"
chmod 600 "$APP_DIR/.env" 2>/dev/null || true

echo "==> Служба systemd"
cp "$APP_DIR/deploy/refit-bot.service" /etc/systemd/system/refit-bot.service
systemctl daemon-reload
systemctl enable refit-bot

if [ ! -f "$APP_DIR/refit_session.session" ]; then
  echo
  echo "!!! Нет файла refit_session.session — нужно один раз войти в Telegram вручную:"
  echo "    cd $APP_DIR && sudo -u refit venv/bin/python main.py"
  echo "    (ввести телефон и код, дождаться 'Бот @... запущен', нажать Ctrl+C)"
  echo "    затем: systemctl start refit-bot"
else
  systemctl restart refit-bot
  sleep 5
  systemctl --no-pager status refit-bot | head -15
fi

echo
echo "Готово. Логи: journalctl -u refit-bot -f"
