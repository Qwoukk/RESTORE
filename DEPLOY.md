# Запуск ReFit на сервере через Docker

Понадобятся Docker Engine и Docker Compose. Выполняйте команды из корня проекта на сервере.
Создайте `.env` в корне проекта и заполните `BOT_TOKEN`, `API_ID`, `API_HASH`, `ADMIN_IDS` и
`POSTGRES_PASSWORD`. Для прямого подключения оставьте параметры прокси пустыми.
Адрес `127.0.0.1` внутри контейнера указывает на сам контейнер. Для прокси используйте адрес,
доступный из контейнера.

Compose передаёт боту адрес и пароль своего PostgreSQL. PostgreSQL опубликован на `127.0.0.1:55432` для локального подключения, например из pgAdmin.

## Перенос базы

На время переноса остановите старого бота. Сначала соберите образ и дождитесь запуска PostgreSQL.

```bash
docker compose build bot
docker compose up -d --wait postgres
```

Если бот уже использует PostgreSQL, сделайте дамп старой базы через `pg_dump` и восстановите его
в пустую базу контейнера. Используйте дамп в SQL-формате с параметрами `--no-owner --no-acl`.

```bash
docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U refit -d refit < refit.sql
```

## Сессия Telegram и запуск

Чтобы использовать существующую сессию Telethon, скопируйте её на сервер и загрузите во время
остановки старого бота.

```bash
docker compose run --rm --no-deps -T bot sh -c 'umask 077; cat > "$TELETHON_SESSION.session"' \
  < refit_session.session
```

Если сессии ещё нет, выполните `docker compose run --rm bot` в интерактивном терминале,
войдите в Telegram и остановите разовый запуск через Ctrl+C. Сессия сохранится в томе.
После этого запустите службу в фоне.

```bash
docker compose up -d
docker compose logs -f bot
```

Запускайте только один экземпляр бота с этим токеном и сессией Telegram.

## Обновление и резервная копия

```bash
docker compose up -d --build
docker compose exec -T postgres pg_dump --no-owner --no-acl -U refit -d refit > refit.sql
```

База и сессия сохраняются в именованных томах. Команда `docker compose down -v` удаляет эти тома.
Для ранее установленного systemd-сервиса укажите `DATABASE_URL` в его `.env` и завершите перенос
перед запуском обновлённого кода.
