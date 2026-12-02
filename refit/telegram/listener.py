"""
Слушатель Telegram-каналов через Telethon (US2.1, US2.2, US2.3, US3.1).

Читает каналы под вашим личным аккаунтом (без необходимости быть админом канала),
извлекает бренд/размер/цену/категорию из текста, сохраняет посты в базу (из неё
строится каталог бота) и рассылает уведомления пользователям, чей профиль
совпадает по бренду.

При старте подгружаются последние HISTORY_LIMIT постов каждого канала — иначе
каталог был бы пустым, пока в каналах не выйдут новые посты.

Первый запуск запросит номер телефона и код подтверждения — дальше сессия
сохраняется в файле refit_session.session, повторный вход не требуется.
"""

import asyncio
import contextlib
import logging
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

from aiogram import Bot
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon import utils as tg_utils
from telethon.errors import FloodWaitError
from telethon.tl.custom.message import Message as TgMessage
from telethon.tl.types import Channel

from refit import stats
from refit.catalog.brands import display_brand
from refit.catalog.extractor import extract_all, format_condition, format_measurements
from refit.catalog.matching import match_reason
from refit.catalog.sizing import fit_label
from refit.storage import database as db
from refit.storage.seller_store import finish_refresh, pending_refreshes, verify_channel_identity
from refit.telegram.bot import (
    alert_admins,
    build_notification_keyboard,
    can_notify,
    post_preview,
    require_env,
)

load_dotenv(override=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("listener")

SESSION_NAME = os.getenv("TELETHON_SESSION", "refit_session")
# Сколько последних постов каждого канала загружать при старте
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "50"))
# Как часто (в минутах) перепроверять каналы на правки вида SOLD и удалённые посты
SYNC_INTERVAL_MIN = int(os.getenv("SYNC_INTERVAL_MIN", "30"))
RECHECK_INTERVAL_SEC = 60
RECHECK_BATCH_SIZE = 50
# Как часто (в секундах) проверять список каналов в базе: новый канал от админа подхватывается без перезапуска
CHANNEL_RELOAD_SEC = int(os.getenv("CHANNEL_RELOAD_SEC", "30"))
# Сообщать админу, если слушатель не на связи дольше стольких секунд
LISTENER_ALERT_SEC = int(os.getenv("LISTENER_ALERT_SEC", "120"))

# Стартовый список каналов. При первом запуске он переносится в таблицу channels,
# дальше каналы меняются командами админа /addchannel и /delchannel (S1-12)
CHANNELS = [
    "g82store",
    "availableunkill",
    "holyblondes",
    "ovprjct",
    "unk1998",
    "pahanywear",
    "antresolclo",
    "consultantdaemoni",
    "KIM4IKSHOP",
    "boundlessnesscl",
    "godgavekudos",
    "Sizzhkaa",
    "vintagestaffmsc",
]


def get_proxy_url() -> str | None:
    from refit.telegram.bot import (
        get_proxy_url as bot_proxy_url,  # одна логика разбора прокси для бота и слушателя
    )

    return bot_proxy_url()


def build_telethon_proxy():
    """Прокси в формате, который понимает Telethon (dict)."""
    proxy_url = get_proxy_url()
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.lower()
    if scheme.startswith("socks5"):
        proxy_type = "socks5"
    elif scheme.startswith("socks4"):
        proxy_type = "socks4"
    else:
        proxy_type = "http"
    proxy = {
        "proxy_type": proxy_type,
        "addr": parsed.hostname,
        "port": parsed.port,
        "rdns": True,
    }
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
        proxy["password"] = unquote(parsed.password or "")
    return proxy


def normalize_mtproxy_secret(secret: str) -> str | None:
    """
    Секрет MTProto-прокси в hex, как его ждёт Telethon. Принимает hex и base64
    («EERighJJvXrFGRMCIMJdCQ»). Telethon понимает только обычные секреты (16 байт)
    и dd-секреты; ee-секреты (маскировка под TLS, «...google.com») не поддерживает.
    """
    import base64
    import binascii

    value = secret.strip().strip(",;").strip()
    data = None
    if len(value) % 2 == 0:
        try:
            data = bytes.fromhex(value)
        except ValueError:
            data = None
    if data is None:
        try:
            data = base64.urlsafe_b64decode(
                value.replace("+", "-").replace("/", "_") + "=" * (-len(value) % 4)
            )
        except (binascii.Error, ValueError):
            return None
    if data[:1] == b"\xee":
        raise ValueError(
            "у этого MTProto-прокси ee-секрет (маскировка под TLS) — Telethon такие не поддерживает. "
            "Нужен прокси с обычным секретом (32 hex-символа) или с секретом, начинающимся на dd"
        )
    if len(data) == 16 or (len(data) == 17 and data[0] == 0xDD):
        return data.hex()
    return None


def looks_like_mtproxy(raw: str | None) -> bool:
    """«host:port:secret» или ссылка t.me/proxy — это MTProto, а не HTTP/SOCKS."""
    value = (raw or "").strip()
    if value.startswith(("tg://proxy", "https://t.me/proxy", "http://t.me/proxy", "t.me/proxy")):
        return True
    return "://" not in value and value.count(":") == 2 and value.split(":")[1].strip().isdigit()


def _split_mtproxy(raw: str) -> tuple[str, int, str]:
    if "proxy?" in raw:
        from urllib.parse import parse_qs

        q = parse_qs(urlparse(raw if "://" in raw else "https://" + raw).query)
        return q["server"][0], int(q["port"][0]), q["secret"][0]
    host, port, secret = raw.rsplit(":", 2)
    return host.strip(), int(port), secret


def parse_mtproxy():
    """
    MTProto-прокси для чтения каналов: MTPROXY=host:port:secret или ссылка t.me/proxy?server=...
    Можно перечислить несколько через «;» — возьмётся первый, который поддерживает Telethon.
    Если MTPROXY пуст, а в PROXY_URL записан MTProto-прокси, берётся он.
    """
    raw = (os.getenv("MTPROXY") or "").strip()
    if not raw and looks_like_mtproxy(os.getenv("PROXY_URL")):
        raw = os.getenv("PROXY_URL").strip()
        logger.info(
            "В PROXY_URL записан MTProto-прокси — использую его для чтения каналов "
            "(правильнее перенести в MTPROXY=...)"
        )
    if not raw:
        return None
    for candidate in [c.strip() for c in raw.replace("\n", ";").split(";") if c.strip()]:
        try:
            host, port, secret = _split_mtproxy(candidate)
            hex_secret = normalize_mtproxy_secret(secret)
        except ValueError as exc:
            logger.warning("MTProto-прокси %s пропущен: %s", candidate.split(":")[0], exc)
            continue
        except (KeyError, IndexError):
            logger.warning(
                "MTProto-прокси не разобран: %r — нужен вид host:port:secret", candidate[:60]
            )
            continue
        if not hex_secret:
            logger.warning(
                "MTProto-прокси %s пропущен: секрет не похож на 16 байт в hex или base64", host
            )
            continue
        return host, port, hex_secret
    return None


def create_client() -> TelegramClient:
    kwargs = dict(
        # не ждём бесконечно: 3 попытки по 10 секунд, дальше понятная ошибка
        connection_retries=3,
        retry_delay=2,
        timeout=10,
    )
    mtproxy = parse_mtproxy()
    if mtproxy:
        from telethon import connection

        # dd-секрет — только «рандомизированный» режим; обычный секрет — обычный Intermediate
        kwargs["connection"] = (
            connection.ConnectionTcpMTProxyRandomizedIntermediate
            if mtproxy[2].lower().startswith("dd")
            else connection.ConnectionTcpMTProxyIntermediate
        )
        kwargs["proxy"] = mtproxy
        logger.info("Telethon: подключение через MTProto-прокси %s:%s", mtproxy[0], mtproxy[1])
    else:
        proxy = build_telethon_proxy()
        if proxy:
            kwargs["proxy"] = proxy
            logger.info(
                "Telethon: подключение через прокси %s://%s:%s",
                proxy["proxy_type"],
                proxy["addr"],
                proxy["port"],
            )
    return TelegramClient(
        SESSION_NAME, int(require_env("API_ID")), require_env("API_HASH"), **kwargs
    )


CONNECT_HELP = (
    "Не удалось подключиться к серверам Telegram для чтения каналов (Telethon).\n"
    "Прямое подключение к Telegram или указанный прокси сейчас не работает (провайдер блокирует).\n"
    "Бот (кнопки, каталог) при этом работает, но новые посты из каналов не загружаются.\n"
    "Решение — добавить в .env ОДНУ из строк:\n"
    "  PROXY_URL=socks5://127.0.0.1:10808   (локальный SOCKS5 вашего VPN-клиента: v2rayN, Hiddify, Nekoray и т.п.;\n"
    "                                        порт смотрите в настройках клиента)\n"
    "  MTPROXY=host:port:secret              (MTProto-прокси для Telegram)\n"
    "Либо просто включите VPN в режиме TUN / «для всей системы» и перезапустите main.py."
)


async def _safe_disconnect(client: TelegramClient) -> None:
    # Закрываем соединение до конца, иначе при выходе сыпятся «Task was destroyed but it is pending!»
    with contextlib.suppress(Exception):
        await asyncio.wait_for(client.disconnect(), timeout=10)


async def start_client(
    client: TelegramClient, connect_timeout: float = 45, allow_login: bool = True
) -> TelegramClient:
    """
    Подключение и авторизация Telethon. Вызывается ДО запуска бота: при первом входе
    Telethon спрашивает телефон и код через input(), а это блокирует весь event loop.
    allow_login=False — для фоновых повторов: если входа нет, не спрашивать код.
    """
    try:
        await asyncio.wait_for(client.connect(), timeout=connect_timeout)
        # соединение может «установиться» и сразу оборваться — проверяем, что сервер отвечает
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=connect_timeout)
    except sqlite3.OperationalError as exc:
        if "database is locked" in str(exc).lower():
            raise RuntimeError(
                "Файл refit_session.session занят другим процессом. Скорее всего бот уже "
                "запущен в другом окне/терминале (или в PyCharm висит старый запуск). "
                "Остановите все копии и запустите main.py заново."
            ) from exc
        raise
    except Exception as exc:
        # Таймаут, обрыв, ошибка прокси (python_socks бросает свои исключения) — бот должен
        # продолжить работу без чтения каналов, а не падать целиком
        logger.warning("Подключение Telethon не удалось: %s: %s", type(exc).__name__, exc)
        await _safe_disconnect(client)
        raise ConnectionError(CONNECT_HELP) from exc

    # Подключились — теперь вход (если сессия уже есть, ничего не спросит)
    if not authorized and not allow_login:
        await _safe_disconnect(client)
        raise RuntimeError("Telethon не авторизован — перезапустите main.py и войдите в Telegram")
    if not authorized and not sys.stdin.isatty():
        raise RuntimeError(
            "Telethon не авторизован, а ввести телефон и код негде (бот запущен как служба). "
            "Один раз запустите вручную: cd /opt/refit && sudo -u refit venv/bin/python main.py"
        )
    await client.start()
    me = await client.get_me()
    logger.info("Telethon авторизован как %s", getattr(me, "username", None) or me.id)
    return client


# ---------- Сохранение постов ----------
async def store_message(
    client: TelegramClient, msg: TgMessage, channel: str
) -> tuple[int | None, dict, bool]:
    """
    Сохраняет пост в базу или обновляет его, если текст поменялся (например, дописали SOLD).
    Возвращает (post_id, извлечённые поля, is_new).
    """
    text = msg.raw_text or ""
    fields = extract_all(text)
    updated = getattr(msg, "edit_date", None) or msg.date
    post_id, is_new = await db.run(
        db.save_post,
        channel_username=channel,
        message_id=msg.id,
        text=text,
        photo_id=str(msg.photo.id) if msg.photo else None,
        link=f"https://t.me/{channel}/{msg.id}",
        fields=fields,
        require_channel=True,
        source_updated_at=updated.astimezone(UTC).isoformat(sep=" ", timespec="seconds")
        if updated
        else None,
        posted_at=msg.date.strftime("%Y-%m-%d %H:%M:%S") if msg.date else None,
    )
    # Фото не скачиваем: в карточке бот даёт ссылку на пост, и Telegram сам показывает фото в превью
    return post_id, fields, is_new


def is_product_post(msg: TgMessage) -> bool:
    # Посты без текста (вторая и далее фотографии альбома, стикеры) в каталог не берём:
    # по ним нельзя понять ни категорию, ни бренд
    return bool((msg.raw_text or "").strip())


async def sync_channel(client: TelegramClient, username: str, entity) -> tuple[int, int, int]:
    """
    Читает последние HISTORY_LIMIT постов канала: добавляет новые, обновляет изменённые
    (например, с пометкой SOLD) и помечает удалёнными те, которых в канале больше нет.
    Возвращает (новых, стало_продано, удалено).
    """
    new_count = sold_count = 0
    seen_ids = []
    async for msg in client.iter_messages(entity, limit=HISTORY_LIMIT):
        seen_ids.append(msg.id)
        if not is_product_post(msg):
            continue
        before = await db.run(db.get_post_status, username, msg.id)
        _, fields, is_new = await store_message(client, msg, username)
        new_count += is_new
        if before == "available" and fields["is_sold"]:
            sold_count += 1

    deleted = 0
    if seen_ids:
        deleted = await db.run(db.mark_missing_posts_deleted, username, min(seen_ids), seen_ids)
    return new_count, sold_count, deleted


async def load_history(client: TelegramClient, channels: dict[str, object]):
    """Подгружает/обновляет последние посты каналов (при старте и потом периодически)."""
    totals = [0, 0, 0]
    for username, entity in list(channels.items()):  # список могут менять, пока идёт синхронизация
        if not await db.run(db.channel_visible, username):
            continue
        try:
            counts = await sync_channel(client, username, entity)
        except Exception as exc:
            logger.warning("Не удалось прочитать историю @%s: %s", username, exc)
            continue
        totals = [a + b for a, b in zip(totals, counts, strict=True)]
        if any(counts):
            logger.info("@%s: новых %s, продано %s, удалено %s", username, *counts)
    logger.info(
        "Каналы синхронизированы: новых %s, стало продано %s, удалено %s. В каталоге: %s",
        *totals,
        await db.run(db.count_posts_by_category),
    )


async def periodic_sync(client: TelegramClient, channels: dict[str, object]):
    # Пометку SOLD магазины дописывают редактированием; правки, пока бот был выключен,
    # подтягиваем повторной синхронизацией
    await load_history(client, channels)
    while True:
        await asyncio.sleep(SYNC_INTERVAL_MIN * 60)
        try:
            await load_history(client, channels)
        except Exception:
            logger.exception("Ошибка периодической синхронизации")


async def recheck_old_posts(client: TelegramClient, channels: dict[str, object]) -> None:
    cutoff = (datetime.now(UTC) - timedelta(minutes=SYNC_INTERVAL_MIN)).isoformat(
        sep=" ", timespec="seconds"
    )
    for username, entity in list(channels.items()):
        try:
            if not await db.run(db.channel_visible, username):
                continue
            ids = await db.run(db.posts_due_for_recheck, username, cutoff, RECHECK_BATCH_SIZE)
            if not ids:
                continue
            messages = await client.get_messages(entity, ids=ids)
            pairs = list(zip(ids, messages, strict=True))
            if any(
                message is not None and message.id != message_id for message_id, message in pairs
            ):
                raise ValueError("Telegram вернул сообщения в неожиданном порядке")
            deleted = []
            for message_id, message in pairs:
                if message is None:
                    deleted.append(message_id)
                else:
                    await store_message(client, message, username)
            if deleted:
                await db.run(db.mark_posts_deleted, username, deleted)
        except FloodWaitError:
            raise
        except Exception:
            logger.exception("Не удалось перепроверить старые объявления @%s", username)


async def periodic_recheck(client: TelegramClient, channels: dict[str, object]) -> None:
    while True:
        delay = RECHECK_INTERVAL_SEC
        if client.is_connected():
            try:
                await recheck_old_posts(client, channels)
            except FloodWaitError as exc:
                delay = max(delay, exc.seconds)
                logger.warning("Telegram попросил отложить перепроверку объявлений на %s с", delay)
        await asyncio.sleep(delay)


# ---------- Уведомления ----------
async def notify_matching_users(
    bot: Bot, post_id: int, channel_username: str, message_id: int, text: str, fields: dict
):
    """
    Мэтчинг (S1-07): бренд + категория + размер по замерам. Неструктурированные посты
    (без бренда или размера) в автомэтчинге не участвуют (S1-09) — см. matching.py.
    Уведомление не уходит, если пользователь выключил их или исчерпал дневной лимит (S1-11).
    Фото не загружаем: сообщение уходит сразу, фото поста Telegram показывает в превью ссылки.
    """
    brand = fields.get("brand")
    if not brand or fields.get("is_sold") or not fields.get("is_product"):
        return
    link = f"https://t.me/{channel_username}/{message_id}"

    post = await db.run(db.get_post, post_id, visible_only=True)
    if not post or not await db.run(db.channel_visible, channel_username):
        return
    candidate = {**post, **fields}

    for user in await db.run(db.get_all_users):
        reason = match_reason(user, candidate)
        if reason is not None:
            if reason == "unstructured":
                return  # для всех пользователей одинаково
            continue
        if await db.run(db.was_notified, user["telegram_id"], post_id):
            continue
        if not await db.run(can_notify, user):
            continue

        caption = (
            f"Похоже, подходит под ваш профиль:\n\n"
            f"{(text or '')[:300]}\n\n"
            f"Бренд: {display_brand(brand)} | Размер: {fields.get('size_label') or '—'} | "
            f"Цена: {fields.get('price') or '—'}\n"
            + (
                f"Замеры: {format_measurements(fields.get('measurements'))}\n"
                if fields.get("measurements")
                else ""
            )
            + f"{fit_label(user, fields.get('size_label'), fields.get('category'), fields.get('measurements'))}\n"
            f"Состояние: {format_condition(fields.get('condition'), fields.get('condition_score'))}\n"
            f"Ссылка: {link}"
        )
        if not await db.run(db.channel_visible, channel_username):
            return
        try:
            await bot.send_message(
                chat_id=user["telegram_id"],
                text=caption,
                reply_markup=build_notification_keyboard(post_id, link),
                link_preview_options=post_preview(link),
            )
            await db.run(db.mark_notified, user["telegram_id"], post_id)
            await db.run(db.log_event, user["telegram_id"], "notify", post_id, "notification")
        except Exception as e:
            logger.warning("Не удалось отправить уведомление %s: %s", user["telegram_id"], e)


# ---------- Основной цикл ----------
async def resolve_channels(
    client: TelegramClient, usernames: list[str]
) -> tuple[dict[str, object], dict[str, str]]:
    """Находит каналы по username. Возвращает (найденные, {username: ошибка})."""
    resolved, failed = {}, {}
    for username in usernames:
        try:
            entity = await client.get_entity(username)
            public_channel = (
                isinstance(entity, Channel)
                and entity.broadcast
                and (entity.username or "").lower() == username.lower()
            )
            await db.run(
                verify_channel_identity,
                username,
                tg_utils.get_peer_id(entity) if public_channel else None,
            )
            resolved[username] = entity
        except Exception as exc:
            failed[username] = str(exc)[:200]
            logger.warning("Канал @%s не найден или недоступен: %s", username, exc)
    return resolved, failed


def _same(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _peer_ids(entity) -> set[int]:
    """id канала в обоих форматах: 123456 и -100123456 (так приходит event.chat_id)."""
    ids = {entity.id}
    with contextlib.suppress(TypeError, ValueError):
        ids.add(tg_utils.get_peer_id(entity))
    return ids


async def reload_channels(
    client: TelegramClient, bot: Bot, channels: dict, entity_ids: dict, once: bool = False
):
    """
    Сверяет слушаемые каналы с таблицей channels (S1-12): новые от админа подхватываются
    без перезапуска (и сразу загружается их история), выключенные перестают слушаться.
    """
    alerted_errors: set[str] = set()
    while True:
        try:
            wanted = await db.run(db.get_channels, active_only=True)
            refreshes = await db.run(pending_refreshes)
            # Отключённые каналы и каналы, которые нужно подключить заново после просрочки.
            for name in list(channels):
                if name not in refreshes and any(_same(name, w) for w in wanted):
                    continue
                entity = channels.pop(name)
                for peer_id in _peer_ids(entity):
                    entity_ids.pop(peer_id, None)
                logger.info("Канал @%s выключен — больше не слушаю", name)
            # новые
            new = [w for w in wanted if not any(_same(w, n) for n in channels)]
            if new:
                resolved, failed = await resolve_channels(client, new)
                for name, entity in resolved.items():
                    channels[name] = entity
                    for peer_id in _peer_ids(entity):
                        entity_ids[peer_id] = name
                    await db.run(db.set_channel_error, name, None)
                    alerted_errors.discard(name.lower())
                    try:
                        counts = await sync_channel(client, name, entity)
                    except Exception as exc:
                        logger.warning("Не удалось загрузить историю @%s: %s", name, exc)
                        counts = (0, 0, 0)
                    else:
                        if name in refreshes:
                            await db.run(finish_refresh, name, refreshes[name])
                    logger.info("Подхвачен канал @%s: загружено новых постов %s", name, counts[0])
                    if not once:
                        await alert_admins(
                            bot, f"✅ Канал @{name} подключён, загружено постов: {counts[0]}"
                        )
                for name, error in failed.items():
                    await db.run(db.set_channel_error, name, "не найден или нет доступа")
                    if name.lower() not in alerted_errors and not once:
                        alerted_errors.add(name.lower())
                        await alert_admins(
                            bot,
                            f"⚠️ Канал @{name} не найден или недоступен: {error}\n"
                            f"Проверьте username или уберите: /delchannel {name}",
                        )
                stats.set_listener_connected(
                    stats.LISTENER_STATUS["connected"], channels=len(channels)
                )
        except Exception:
            logger.exception("Ошибка при обновлении списка каналов")
        if once:
            return
        await asyncio.sleep(CHANNEL_RELOAD_SEC)


async def connection_watchdog(client: TelegramClient, bot: Bot, check_sec: int = 15):
    """
    Следит за связью Telethon (S1-13): если слушатель не на связи дольше LISTENER_ALERT_SEC,
    админы получают сообщение; когда связь вернулась — ещё одно.
    """
    down_since = None
    alerted = False
    while True:
        connected = client.is_connected()
        stats.set_listener_connected(connected)
        if connected:
            if alerted:
                await alert_admins(bot, "🟢 Слушатель каналов снова на связи.")
            down_since, alerted = None, False
        else:
            down_since = down_since or time.monotonic()
            if not alerted and time.monotonic() - down_since >= LISTENER_ALERT_SEC:
                alerted = True
                await alert_admins(
                    bot,
                    f"🔴 Слушатель каналов не на связи больше {LISTENER_ALERT_SEC // 60} мин: "
                    "новые посты не загружаются, уведомления не уходят. Бот и каталог работают. "
                    "Проверьте прокси/VPN и логи: journalctl -u refit-bot -f",
                )
        await asyncio.sleep(check_sec)


async def run_listener(client: TelegramClient | None = None, bot: Bot | None = None):
    await db.run(db.ensure_db)
    if client is None:
        client = await start_client(create_client())
    if bot is None:
        from refit.telegram.bot import create_bot

        bot = create_bot()

    # Первый запуск: стартовый список из кода переносится в таблицу channels
    await db.run(db.seed_channels, CHANNELS)
    channels: dict[str, object] = {}
    entity_ids: dict[int, str] = {}
    await reload_channels(client, bot, channels, entity_ids, once=True)
    logger.info("Слушаю %s каналов: %s", len(channels), list(channels))
    if not channels:
        logger.warning("Нет ни одного активного канала — добавьте командой /addchannel в боте.")

    def is_tracked(event) -> bool:
        # Обработчики подписаны на все чаты, а фильтр — по текущему списку каналов:
        # так добавленный админом канал начинает слушаться без перезапуска
        return event.chat_id in entity_ids

    async def handle_new_post(event):
        if not is_tracked(event):
            return
        try:
            msg = event.message
            if not is_product_post(msg):
                return
            channel_username = entity_ids[event.chat_id]
            if not await db.run(db.channel_visible, channel_username):
                return
            post_id, fields, is_new = await store_message(client, msg, channel_username)
            if not is_new:
                return  # такой пост уже обрабатывался (дубликат)
            stats.LISTENER_STATUS["last_post_at"] = time.time()
            logger.info(
                "Новый пост из @%s: категория=%s бренд=%s состояние=%s продано=%s",
                channel_username,
                fields["category"],
                fields["brand"],
                fields["condition"],
                fields["is_sold"],
            )
            await notify_matching_users(
                bot, post_id, channel_username, msg.id, msg.raw_text, fields
            )
        except Exception:
            logger.exception("Ошибка при обработке нового поста")

    async def handle_edited_post(event):
        # Магазины обычно отмечают продажу правкой поста: "SOLD", "❗️ПРОДАНО❗️"
        if not is_tracked(event):
            return
        try:
            msg = event.message
            channel_username = entity_ids[event.chat_id]
            if not await db.run(db.channel_visible, channel_username):
                return
            _, fields, _ = await store_message(client, msg, channel_username)
            if fields["is_sold"]:
                logger.info(
                    "@%s/%s помечен как проданный — убран из каталога", channel_username, msg.id
                )
        except Exception:
            logger.exception("Ошибка при обработке изменённого поста")

    async def handle_deleted_posts(event):
        try:
            username = entity_ids.get(event.chat_id)
            if username:
                n = await db.run(db.mark_posts_deleted, username, list(event.deleted_ids))
                if n:
                    logger.info("@%s: удалено постов %s — убраны из каталога", username, n)
        except Exception:
            logger.exception("Ошибка при обработке удалённых постов")

    client.add_event_handler(handle_new_post, events.NewMessage())
    client.add_event_handler(handle_edited_post, events.MessageEdited())
    client.add_event_handler(handle_deleted_posts, events.MessageDeleted())
    # История, периодическая перепроверка, список каналов и связь — в фоне
    background = [
        asyncio.create_task(periodic_sync(client, channels)),
        asyncio.create_task(periodic_recheck(client, channels)),
        asyncio.create_task(reload_channels(client, bot, channels, entity_ids)),
        asyncio.create_task(connection_watchdog(client, bot)),
    ]

    try:
        while True:
            try:
                if not client.is_connected():
                    await client.connect()
                stats.set_listener_connected(True, channels=len(channels))
                await client.run_until_disconnected()
                logger.warning("Telethon отключился. Переподключение через 10 секунд...")
            except ConnectionError as exc:
                logger.warning(
                    "Не удалось подключиться к Telegram: %s. Повтор через 10 секунд.", exc
                )
            except Exception:
                logger.exception("Listener упал с ошибкой. Перезапуск через 10 секунд.")
            stats.set_listener_connected(False)
            await asyncio.sleep(10)
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(run_listener())
    finally:
        db.close_pools()
