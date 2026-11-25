"""
Telegram-бот на aiogram v3: диалог регистрации профиля пользователя
(US1.1, US1.2 из бэклога), каталог товаров из каналов и обработка кнопок
обратной связи (US4.1).

Запуск отдельно для проверки регистрации: python bot.py
Совместно со слушателем каналов — через main.py.
"""
import asyncio
import logging
import os
import random
import re
import socket
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandStart
from aiogram.methods import AnswerCallbackQuery, GetUpdates
from aiogram.types import ErrorEvent
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

import database as db
import stats
from brands import display_brand, parse_brands, split_brands
from extractor import CATEGORY_TITLES, canonical_brand, format_condition, format_measurements, guess_category
from matching import user_categories
from fsm_storage import SQLiteStorage
from sizing import FITS, NO_FIT, RANGES, fit_label, fit_verdict, parse_measurements, profile_sizes_text, user_waist

load_dotenv(override=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bot")
# menu_router подключается первым: кнопки нижней панели работают в любой момент,
# даже посреди заполнения профиля
menu_router = Router()
router = Router()


def require_env(name: str) -> str:
    value = os.getenv(name)
    if value is None or not value.strip():
        raise RuntimeError(
            f"Отсутствует переменная окружения {name}. "
            f"Добавьте её в файл .env. Пример: {name}=your_value"
        )
    return value.strip()


# ---------- Администраторы (S1-12, S1-13) ----------
def admin_ids() -> set[int]:
    """ADMIN_IDS в .env: telegram id через запятую."""
    ids = set()
    for part in (os.getenv("ADMIN_IDS") or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def is_admin(user_id: int) -> bool:
    return user_id in admin_ids()


async def alert_admins(bot: Bot, text: str) -> None:
    """Сообщение всем админам (например, слушатель каналов упал). Ошибки отправки не роняют бота."""
    for admin_id in admin_ids():
        try:
            await bot.send_message(admin_id, text)
        except Exception as exc:
            logger.warning("Не удалось отправить сообщение админу %s: %s", admin_id, exc)


# ---------- Устойчивость к плохой сети ----------
async def safe_answer(callback: CallbackQuery, text: str | None = None, **kwargs) -> None:
    """
    Ответ на нажатие кнопки. Если сеть тормозит и нажатие дошло до бота позже 15 секунд,
    Telegram отвечает «query is too old» — раньше из-за этого падал весь обработчик
    и каталог не открывался. Теперь такая ошибка просто пропускается.
    """
    try:
        await callback.answer(text, **kwargs)
    except (TelegramBadRequest, TelegramNetworkError) as exc:
        logger.info("Не удалось ответить на нажатие (сеть тормозит): %s", exc)


# Фото в Telegram не загружаем: карточка уходит сразу текстом, а фото поста Telegram
# показывает сам в превью ссылки. Раньше бот ждал загрузку фото до UPLOAD_TIMEOUT секунд.


def post_preview(link: str | None) -> LinkPreviewOptions | None:
    if link and link.startswith("https://t.me/") and link != "https://t.me/":
        return LinkPreviewOptions(url=link, prefer_large_media=True, show_above_text=True)
    return None


class RetryOnNetworkError(BaseRequestMiddleware):
    """Повторяет запрос к Telegram при обрыве соединения (WinError 121/64 и т.п.)."""

    def __init__(self, attempts: int = 3, delay: float = 1.5):
        self.attempts = attempts
        self.delay = delay

    async def __call__(self, make_request, bot, method):
        # getUpdates повторяет сам диспетчер; ответ на нажатие через 15 с уже бесполезен
        if isinstance(method, (GetUpdates, AnswerCallbackQuery)):
            return await make_request(bot, method)
        for attempt in range(1, self.attempts + 1):
            try:
                return await make_request(bot, method)
            except TelegramNetworkError as exc:
                if attempt == self.attempts:
                    raise
                logger.warning("Сеть: %s. Повтор %s/%s через %.1f с",
                               exc, attempt, self.attempts - 1, self.delay * attempt)
                await asyncio.sleep(self.delay * attempt)


# ---------- Состояния диалога регистрации ----------
class Registration(StatesGroup):
    gender = State()
    age = State()        # S1-01
    height = State()
    chest = State()
    hips = State()
    foot_size = State()
    categories = State()  # S1-02
    brands = State()


class EditProfile(StatesGroup):
    """Правка одного поля профиля без повторной анкеты (S1-04)."""
    value = State()       # число или бренды; какое поле — в state data["field"]
    categories = State()


CATALOG_CATEGORIES = ["top", "bottom", "shoes", "accessories", "other"]
CATALOG_BATCH_SIZE = 5

# user_id -> category -> список уже показанных post_id (чтобы "Ещё 5" показывало новые).
# Это кэш в памяти; копия лежит в таблице catalog_seen и переживает перезапуск (S1-15).
CATALOG_SEEN: dict[int, dict[str, list[int]]] = {}


def seen_list(user_id: int, section: str) -> list[int]:
    if user_id not in CATALOG_SEEN:
        CATALOG_SEEN[user_id] = db.load_catalog_seen(user_id)
    return CATALOG_SEEN[user_id].setdefault(section, [])


def save_seen(user_id: int, section: str) -> None:
    db.save_catalog_seen(user_id, section, CATALOG_SEEN.get(user_id, {}).get(section, []))


# ---------- Каталог ----------
def guess_post_category(text: str) -> str:
    """Оставлено для совместимости: категория поста по тексту."""
    return guess_category(text)


def _make_item_name(text: str, brand: str) -> str:
    name = ""
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            name = line
            break

    name = re.sub(r"https?://\S+", " ", name)
    name = re.sub(r"[#@]\w+", " ", name)
    name = re.sub(
        r"\b(?:size|размер|brand|бренд|price|цена)\b.*", "", name, flags=re.IGNORECASE
    )
    name = re.sub(r"\s+", " ", name).strip(" -:;,.#!/|•")
    if not name:
        name = f"{brand} — товар" if brand != "Товар" else "Товар"
    if len(name) > 80:
        name = name[:77].rstrip() + "..."
    return name


def card_fit_line(user: dict | None, row: dict) -> str | None:
    """Отметка «подойдёт / не подойдёт» для карточки (S1-06). У аксессуаров без размера — не показываем."""
    category = row.get("category") or guess_category(row.get("text") or "")
    m = row.get("measurements")
    if category == "accessories" and fit_verdict(user, row.get("size_label"), category, m) != FITS:
        return None
    return fit_label(user, row.get("size_label"), category, m)


def build_catalog_item_from_db_row(row: dict, user: dict | None = None) -> dict:
    text = (row.get("text") or "").strip()
    raw_brand = (row.get("brand") or "").strip()
    brand = display_brand(raw_brand) if raw_brand and raw_brand.lower() != "none" else "Товар"

    price = row.get("price")
    price = f"{int(price)} ₽" if price else "Цена по ссылке"

    return {
        "post_id": row.get("id"),
        "name": _make_item_name(text, brand),
        "brand": brand,
        "price": price,
        "size": row.get("size_label"),
        "condition": format_condition(row.get("condition"), row.get("condition_score")),
        "text": text,
        "link": row.get("link") or "https://t.me/",
        "source_channel": row.get("channel_username") or "channel",
        "photo_path": row.get("photo_path"),
        "tg_file_id": row.get("tg_file_id"),
        "category": row.get("category") or guess_category(text),
        "fit": card_fit_line(user, row),
        "measurements": format_measurements(parse_measurements(row.get("measurements"))),
    }


def get_catalog_posts_from_db(category: str | None = None, limit: int = 30, user: dict | None = None):
    rows = db.get_posts(category=category, limit=limit)
    return [build_catalog_item_from_db_row(row, user) for row in rows]


# ---------- Фильтры каталога (S1-08) ----------
# Ключ выдачи: категория (top, bottom, …), "mine" — под мой профиль, "brand:<бренд>" — один бренд
MINE_KEY = "mine"
BRAND_KEY_PREFIX = "brand:"


def catalog_key_title(key: str) -> str:
    if key == MINE_KEY:
        return "Под мой профиль"
    if key.startswith(BRAND_KEY_PREFIX):
        return display_brand(key[len(BRAND_KEY_PREFIX):])
    return CATEGORY_TITLES.get(key, key)


def is_valid_catalog_key(key: str) -> bool:
    return key in CATALOG_CATEGORIES or key == MINE_KEY or (
        key.startswith(BRAND_KEY_PREFIX) and len(key) > len(BRAND_KEY_PREFIX)
    )


def get_profile_items(user: dict | None, limit: int = 200) -> list[dict]:
    """
    «Под мой профиль»: мои бренды и мои категории, без вещей, которые по размеру «скорее не подойдут».
    Сначала идут «скорее подойдёт», потом — без указанного размера.
    """
    if not user:
        return []
    cats = sorted(user_categories(user))
    rows = db.get_posts(brands=split_brands(user.get("brands")), categories=cats or None, limit=limit)
    items = []
    for row in rows:
        category = row.get("category") or "other"
        verdict = fit_verdict(user, row.get("size_label"), category, row.get("measurements"))
        if verdict == NO_FIT:
            continue
        item = build_catalog_item_from_db_row(row, user)
        item["fits"] = verdict == FITS
        items.append(item)
    return items


def get_items_for_key(user_id: int, key: str, user: dict | None = None) -> list[dict]:
    if key == MINE_KEY:
        return get_profile_items(user)
    if key.startswith(BRAND_KEY_PREFIX):
        rows = db.get_posts(brands=[canonical_brand(key[len(BRAND_KEY_PREFIX):])], limit=100)
        return [build_catalog_item_from_db_row(row, user) for row in rows]
    return get_catalog_posts_from_db(category=key, limit=100, user=user)


def get_catalog_batch(user_id: int, category: str, count: int = CATALOG_BATCH_SIZE, user: dict | None = None):
    seen = seen_list(user_id, category)
    if user is None:
        user = db.get_user(user_id)
    db_items = get_items_for_key(user_id, category, user)

    if not db_items:
        return []

    remaining = [item for item in db_items if item["post_id"] not in seen]
    if not remaining:
        # всё уже показали — начинаем круг заново
        seen.clear()
        remaining = db_items[:]

    if category == MINE_KEY:
        # сначала то, что скорее подойдёт по размеру
        fitting = [i for i in remaining if i.get("fits")]
        other = [i for i in remaining if not i.get("fits")]
        random.shuffle(fitting)
        random.shuffle(other)
        batch = (fitting + other)[:count]
    else:
        batch = random.sample(remaining, k=min(count, len(remaining)))
    seen.extend(item["post_id"] for item in batch)
    save_seen(user_id, category)
    return batch


def build_catalog_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Перейти в каталог", callback_data="catalog:open")]]
    )


def build_catalog_category_keyboard() -> InlineKeyboardMarkup:
    counts = db.count_posts_by_category()

    def btn(cat: str) -> InlineKeyboardButton:
        n = counts.get(cat, 0)
        return InlineKeyboardButton(text=f"{CATEGORY_TITLES[cat]} ({n})", callback_data=f"catalog:cat:{cat}")

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("top"), btn("bottom"), btn("shoes")],
            [btn("accessories"), btn("other")],
            [
                InlineKeyboardButton(text="🎯 Под мой профиль", callback_data="catalog:mine"),
                InlineKeyboardButton(text="🏷 По бренду", callback_data="catalog:brands"),
            ],
        ]
    )


def build_brand_filter_keyboard(limit: int = 24) -> InlineKeyboardMarkup:
    """Бренды, которые сейчас есть в каталоге, по 3 в ряд, с количеством товаров."""
    buttons = []
    for brand, n in db.count_posts_by_brand(limit=limit):
        data = f"catalog:cat:{BRAND_KEY_PREFIX}{brand}"
        if len(data.encode()) > 64:  # ограничение Telegram на callback_data
            continue
        buttons.append(InlineKeyboardButton(text=f"{display_brand(brand)} ({n})", callback_data=data))
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton(text="← Категории", callback_data="catalog:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_catalog_more_keyboard(category: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"Ещё {CATALOG_BATCH_SIZE} товаров", callback_data=f"catalog:more:{category}"),
                InlineKeyboardButton(text="Другой раздел", callback_data="catalog:open"),
            ]
        ]
    )


def build_card_caption(item: dict) -> str:
    return (
        (f"<b>{_escape(item['status_note'])}</b>\n" if item.get("status_note") else "")
        + f"<b>{_escape(item['brand'])}</b> — {_escape(item['name'])}\n"
        f"Цена: {_escape(item['price'])}\n"
        + (f"Размер: {_escape(item['size'])}\n" if item.get("size") else "")
        + (f"Замеры: {_escape(item['measurements'])}\n" if item.get("measurements") else "")
        + (f"{_escape(item['fit'])}\n" if item.get("fit") else "")
        + f"Состояние: {_escape(item.get('condition') or format_condition(None))}\n"
        + f"Источник: @{_escape(item['source_channel'])}\n"
        f"{_escape(item['link'])}"
    )


async def send_catalog_card(message: Message, item: dict, is_fav: bool | None = None, user_id: int | None = None,
                            source: str = "catalog", feedback: str | None = None, with_feedback: bool = False):
    """
    Карточка товара. Фото не загружаем и не ждём: сообщение уходит сразу,
    а фото поста Telegram показывает в превью ссылки.
    """
    if item.get("source_channel") and not db.channel_visible(item["source_channel"]):
        return
    if is_fav is None:
        is_fav = bool(user_id) and item.get("post_id") in db.get_favorite_ids(user_id)
    keyboard = build_item_keyboard(item, is_fav, source=source, feedback=feedback, with_feedback=with_feedback)
    await message.answer(
        build_card_caption(item), parse_mode="HTML", reply_markup=keyboard,
        link_preview_options=post_preview(item.get("link")),
    )
    if user_id and item.get("post_id"):
        db.log_event(user_id, "card_view", item["post_id"], source)


def _escape(value) -> str:
    return (
        str(value if value is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ---------- Остановка выдачи каталога ----------
# Карточки отправляются по одной, и при медленной сети пачка из 5 штук идёт долго.
# Бот обрабатывает нажатия параллельно, поэтому если пользователь ушёл из каталога
# (в профиль, избранное, другой раздел), начатая выдача должна остановиться.
# У каждого пользователя есть номер «текущей выдачи»: новая выдача или выход
# из каталога увеличивают его, и старая выдача видит, что она устарела.
CATALOG_GEN: dict[int, int] = {}


def start_catalog_session(user_id: int) -> int:
    CATALOG_GEN[user_id] = CATALOG_GEN.get(user_id, 0) + 1
    return CATALOG_GEN[user_id]


def stop_catalog(user_id: int) -> None:
    CATALOG_GEN[user_id] = CATALOG_GEN.get(user_id, 0) + 1


def catalog_session_active(user_id: int, gen: int) -> bool:
    return CATALOG_GEN.get(user_id) == gen


# Нажатия, которые НЕ прерывают выдачу: новая пачка сама перезапускает выдачу,
# а «В избранное» нажимают прямо на приходящих карточках
_KEEP_CATALOG_PREFIXES = ("catalog:cat:", "catalog:more:", "fav:", "feedback:", "go:")


async def stop_catalog_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is not None:
        payload = getattr(event, "data", None)  # у нажатия кнопки
        if not (isinstance(payload, str) and payload.startswith(_KEEP_CATALOG_PREFIXES)):
            stop_catalog(user.id)
    return await handler(event, data)


async def show_catalog_batch(callback: CallbackQuery, category: str):
    user_id = callback.from_user.id
    gen = start_catalog_session(user_id)
    user = db.get_user(user_id)
    if category == MINE_KEY and not (user and user.get("brands")):
        await callback.message.answer(
            "Чтобы подбирать вещи под вас, заполните профиль: замеры и любимые бренды.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✏️ Заполнить профиль", callback_data="profile:restart")
            ]]),
        )
        return
    items = get_catalog_batch(user_id, category, user=user)
    if not items:
        if category == MINE_KEY:
            text = ("Под ваш профиль (бренды, категории и размер) сейчас ничего нет. "
                    "Пришлю уведомление, как только появится. Можно добавить брендов в профиле.")
        else:
            text = (f"В разделе «{catalog_key_title(category)}» пока нет товаров из каналов.\n"
                    "Если бот запущен только что — подождите минуту, пока загрузятся последние посты.")
        await callback.message.answer(text, reply_markup=build_catalog_category_keyboard())
        return

    favorite_ids = db.get_favorite_ids(user_id)
    for index, item in enumerate(items):
        if not catalog_session_active(user_id, gen):
            # пользователь ушёл из каталога — не досылаем, а неотправленные
            # карточки не считаем просмотренными, чтобы они попали в следующую выдачу
            seen = CATALOG_SEEN.get(user_id, {}).get(category, [])
            for skipped in items[index:]:
                if skipped["post_id"] in seen:
                    seen.remove(skipped["post_id"])
            save_seen(user_id, category)
            logger.info("Выдача каталога для %s остановлена: пользователь ушёл из каталога", user_id)
            return
        try:
            await send_catalog_card(callback.message, item, is_fav=item["post_id"] in favorite_ids,
                                    user_id=user_id, source="catalog")
        except Exception as exc:
            logger.warning("Не удалось отправить карточку %s: %s", item.get("post_id"), exc)
    if not catalog_session_active(user_id, gen):
        return
    await callback.message.answer(
        f"«{catalog_key_title(category)}»: показать ещё или выбрать другой раздел?",
        reply_markup=build_catalog_more_keyboard(category),
    )


# ---------- Нижняя панель (главное меню) ----------
BTN_CATALOG = "🛍 Каталог"
BTN_PROFILE = "👤 Профиль"
BTN_FAVORITES = "⭐ Избранное"

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_CATALOG), KeyboardButton(text=BTN_PROFILE)],
        [KeyboardButton(text=BTN_FAVORITES)],
    ],
    resize_keyboard=True,
    is_persistent=True,
    input_field_placeholder="Выберите раздел",
)

BOT_COMMANDS = [
    BotCommand(command="seller", description="Кабинет продавца"),
    BotCommand(command="buyer", description="Меню покупателя"),
    BotCommand(command="catalog", description="Каталог"),
    BotCommand(command="favorites", description="Избранное"),
    BotCommand(command="profile", description="Профиль"),
    BotCommand(command="notify", description="Уведомления: вкл/выкл и лимит"),
    BotCommand(command="start", description="Начать / заполнить профиль"),
]


# ---------- Избранное ----------
FAVORITES_PAGE_SIZE = 10


FEEDBACK_OPTIONS = [("fits", "Подошло"), ("small", "Мало"), ("big", "Велико")]
FEEDBACK_TITLES = dict(FEEDBACK_OPTIONS)
SOURCE_CODES = {"catalog": "c", "favorites": "f", "notification": "n"}
SOURCE_BY_CODE = {v: k for k, v in SOURCE_CODES.items()}


def build_feedback_row(post_id: int, selected: str | None = None) -> list[InlineKeyboardButton]:
    """«Подошло / Мало / Велико»; выбранный вариант отмечен галочкой (S1-10)."""
    return [
        InlineKeyboardButton(text=("✅ " if code == selected else "") + title,
                             callback_data=f"feedback:{post_id}:{code}")
        for code, title in FEEDBACK_OPTIONS
    ]


def build_item_keyboard(item: dict, is_fav: bool, source: str = "catalog", feedback: str | None = None,
                        with_feedback: bool = False) -> InlineKeyboardMarkup:
    """
    Кнопки под карточкой: избранное и «К продавцу». «К продавцу» — кнопка бота, а не прямая
    ссылка: так переход попадает в статистику (S1-14), а бот сразу присылает ссылку на пост.
    В избранном и уведомлениях добавляется строка обратной связи по посадке.
    """
    post_id = item["post_id"]
    fav_button = InlineKeyboardButton(
        text="✅ В избранном (убрать)" if is_fav else "⭐ В избранное",
        callback_data=f"fav:{'del' if is_fav else 'add'}:{post_id}",
    )
    rows = [[fav_button]]
    link = item.get("link") or ""
    if link.startswith("https://t.me/") and link != "https://t.me/":
        rows[0].append(InlineKeyboardButton(
            text="🛒 К продавцу", callback_data=f"go:{post_id}:{SOURCE_CODES.get(source, 'c')}"))
    if with_feedback or feedback:
        rows.append(build_feedback_row(post_id, feedback))
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_favorites(message: Message, user_id: int, offset: int = 0):
    total = db.count_favorites(user_id)
    if total == 0:
        await message.answer(
            "В избранном пока пусто. Нажмите «⭐ В избранное» под понравившимся товаром в каталоге.",
            reply_markup=MAIN_MENU,
        )
        return

    rows = db.get_favorites(user_id, limit=FAVORITES_PAGE_SIZE, offset=offset)
    user = db.get_user(user_id)
    feedback = db.get_feedback_map(user_id, [r["id"] for r in rows])
    if offset == 0:
        await message.answer(f"⭐ Избранное: {total}", reply_markup=MAIN_MENU)
    for row in rows:
        item = build_catalog_item_from_db_row(row, user)
        status = row.get("status") or "available"
        if status == "sold":
            item["status_note"] = "❌ Продано / неактуально"
        elif status == "deleted":
            item["status_note"] = "❌ Пост удалён из канала"
        try:
            await send_catalog_card(message, item, is_fav=True, user_id=user_id, source="favorites",
                                    feedback=feedback.get(row["id"]), with_feedback=True)
        except Exception as exc:
            logger.warning("Не удалось отправить карточку избранного %s: %s", item.get("post_id"), exc)

    next_offset = offset + FAVORITES_PAGE_SIZE
    if next_offset < total:
        await message.answer(
            f"Показано {next_offset} из {total}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Показать ещё", callback_data=f"favlist:{next_offset}")
            ]]),
        )


GENDER_TITLES = {"female": "женский", "male": "мужской"}
PROFILE_CATEGORIES = ["top", "bottom", "shoes", "accessories"]

# Числовые поля профиля: (подпись, единица, пример, вопрос в анкете)
NUMBER_FIELDS = {
    "age": ("Возраст", "", "21", "Сколько тебе лет?"),
    "height_cm": ("Рост", "см", "168", "Рост в см? (например, 168)"),
    "chest_cm": ("Обхват груди", "см", "88", "Обхват груди в см? (например, 88)"),
    "hips_cm": ("Обхват бёдер", "см", "96", "Обхват бёдер в см? (например, 96)"),
    "waist_cm": ("Обхват талии", "см", "72", "Обхват талии в см? (например, 72) — нужен для подбора брюк по замерам"),
    "foot_size": ("Размер ноги", "", "38", "Размер ноги, RU (например, 38 или 37,5)?"),
}


def format_categories(stored: str | None) -> str:
    cats = [c for c in (stored or "").split(",") if c.strip()]
    return ", ".join(CATEGORY_TITLES.get(c.strip(), c) for c in cats) if cats else "все"


def format_brands(stored: str | None) -> str:
    return ", ".join(display_brand(b) for b in split_brands(stored)) or "—"


def _fmt_number(value, unit: str = "") -> str:
    if value is None:
        return "—"
    text = f"{float(value):g}".replace(".", ",")
    return f"{text} {unit}".strip()


def _waist_text(user: dict) -> str:
    waist, estimated = user_waist(user)
    if waist is None:
        return "—"
    if estimated:
        return f"не указана (≈ {_fmt_number(round(waist))} см по бёдрам)"
    return _fmt_number(waist, "см")


def build_profile_text(user: dict, favorites: int = 0) -> str:
    return (
        "👤 Ваш профиль\n\n"
        f"Пол: {GENDER_TITLES.get(user.get('gender'), user.get('gender') or '—')}\n"
        f"Возраст: {_fmt_number(user.get('age'))}\n"
        f"Рост: {_fmt_number(user.get('height_cm'), 'см')}\n"
        f"Грудь: {_fmt_number(user.get('chest_cm'), 'см')}\n"
        f"Бёдра: {_fmt_number(user.get('hips_cm'), 'см')}\n"
        f"Талия: {_waist_text(user)}\n"
        f"Нога: {_fmt_number(user.get('foot_size'))}\n"
        f"Ваши размеры: {profile_sizes_text(user)}\n"
        f"Категории: {format_categories(user.get('categories'))}\n"
        f"Бренды: {format_brands(user.get('brands'))}\n"
        f"Уведомления: {notify_status_text(user)}\n"
        f"В избранном: {favorites}"
    )


def build_profile_edit_keyboard() -> InlineKeyboardMarkup:
    """Кнопка на каждое поле профиля (S1-04)."""
    def b(text, field):
        return InlineKeyboardButton(text=text, callback_data=f"pedit:{field}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("Пол", "gender"), b("Возраст", "age"), b("Рост", "height_cm")],
        [b("Грудь", "chest_cm"), b("Талия", "waist_cm"), b("Бёдра", "hips_cm")],
        [b("Нога", "foot_size"), b("Категории", "categories"), b("Бренды", "brands")],
        [InlineKeyboardButton(text="🔄 Заполнить заново", callback_data="profile:restart"),
         InlineKeyboardButton(text="← Профиль", callback_data="profile:show")],
    ])


async def show_profile(message: Message, user_id: int):
    user = db.get_user(user_id)
    seller_button = InlineKeyboardButton(text="Кабинет продавца", callback_data="s3:home")
    if not user or not user.get("brands"):
        await message.answer(
            "Профиль ещё не заполнен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Заполнить профиль", callback_data="profile:restart")],
                [seller_button],
            ]),
        )
        return
    await message.answer(
        build_profile_text(user, db.count_favorites(user_id)),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Изменить профиль", callback_data="profile:edit"),
             InlineKeyboardButton(text="🔔 Уведомления", callback_data="notify:show")],
            [InlineKeyboardButton(text="⭐ Избранное", callback_data="favlist:0"),
             InlineKeyboardButton(text="🛍 Каталог", callback_data="catalog:open")],
            [seller_button],
        ]),
    )


async def start_registration(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Registration.gender)
    await message.answer("Укажи пол:", reply_markup=GENDER_KB)


@menu_router.message(F.text == BTN_CATALOG)
@menu_router.message(Command("catalog"))
async def menu_catalog(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Выбери категорию:", reply_markup=build_catalog_category_keyboard())


@menu_router.message(F.text == BTN_PROFILE)
@menu_router.message(Command("profile"))
async def menu_profile(message: Message, state: FSMContext):
    await state.clear()
    await show_profile(message, message.from_user.id)


@menu_router.message(F.text == BTN_FAVORITES)
@menu_router.message(Command("favorites"))
async def menu_favorites(message: Message, state: FSMContext):
    await state.clear()
    await show_favorites(message, message.from_user.id)


@menu_router.callback_query(F.data.startswith("fav:"))
async def toggle_favorite(callback: CallbackQuery):
    try:
        _, action, post_id = callback.data.split(":")
        post_id = int(post_id)
    except ValueError:
        await safe_answer(callback)
        return

    post = db.get_post(post_id, visible_only=True)
    if post is None:
        await safe_answer(callback, "Товар не найден", show_alert=True)
        return

    user_id = callback.from_user.id
    if action == "add":
        db.add_favorite(user_id, post_id)
        db.log_event(user_id, "fav_add", post_id)
        await safe_answer(callback, "Добавлено в избранное ⭐")
    else:
        db.remove_favorite(user_id, post_id)
        await safe_answer(callback, "Убрано из избранного")

    # Перерисовываем кнопку под карточкой (кнопки обратной связи в уведомлениях сохраняем)
    item = build_catalog_item_from_db_row(post)
    is_fav = action == "add"
    try:
        old_rows = callback.message.reply_markup.inline_keyboard if callback.message.reply_markup else []
        extra_rows = [row for row in old_rows if not any((b.callback_data or "").startswith("fav:") for b in row)]
        source = next((SOURCE_BY_CODE.get(b.callback_data.split(":")[2], "catalog")
                       for row in old_rows for b in row
                       if (b.callback_data or "").startswith("go:") and b.callback_data.count(":") == 2), "catalog")
        new_markup = build_item_keyboard(item, is_fav, source=source)
        new_markup.inline_keyboard.extend(extra_rows)
        await callback.message.edit_reply_markup(reply_markup=new_markup)
    except Exception as exc:  # например, сообщение слишком старое
        logger.debug("Не удалось обновить кнопки: %s", exc)


@menu_router.callback_query(F.data.startswith("favlist:"))
async def favorites_page(callback: CallbackQuery):
    await safe_answer(callback)
    try:
        offset = int(callback.data.split(":", 1)[1])
    except ValueError:
        offset = 0
    await show_favorites(callback.message, callback.from_user.id, offset)


@menu_router.callback_query(F.data == "profile:edit")
async def profile_edit(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    await state.clear()
    user = db.get_user(callback.from_user.id)
    if not user or not user.get("brands"):
        await start_registration(callback.message, state)
        return
    await callback.message.answer("Что изменить?", reply_markup=build_profile_edit_keyboard())


@menu_router.callback_query(F.data == "profile:restart")
async def profile_restart(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    await start_registration(callback.message, state)


@menu_router.callback_query(F.data == "profile:show")
async def profile_show(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    await state.clear()
    await show_profile(callback.message, callback.from_user.id)


@menu_router.callback_query(F.data.startswith("pedit:"))
async def profile_edit_field(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    field = callback.data.split(":", 1)[1]
    user = db.get_user(callback.from_user.id) or {}
    await state.clear()
    if field == "gender":
        await callback.message.answer("Укажи пол:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Женский", callback_data="pgender:female"),
            InlineKeyboardButton(text="Мужской", callback_data="pgender:male"),
        ]]))
    elif field == "categories":
        selected = sorted(user_categories(user))
        await state.set_state(EditProfile.categories)
        await state.update_data(categories=selected)
        await callback.message.answer(CATEGORIES_QUESTION, reply_markup=build_categories_keyboard(selected))
    elif field == "brands":
        await state.set_state(EditProfile.value)
        await state.update_data(field="brands")
        await callback.message.answer(
            f"Сейчас: {format_brands(user.get('brands'))}\n"
            "Напишите любимые бренды через запятую — список заменится целиком."
        )
    elif field in NUMBER_FIELDS:
        title, unit, _, question = NUMBER_FIELDS[field]
        await state.set_state(EditProfile.value)
        await state.update_data(field=field)
        await callback.message.answer(f"Сейчас: {_fmt_number(user.get(field), unit)}\n{question}")


@menu_router.callback_query(F.data.startswith("pgender:"))
async def profile_set_gender(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback, "Сохранено")
    gender = callback.data.split(":", 1)[1]
    if gender in GENDER_TITLES:
        db.upsert_user_field(callback.from_user.id, gender=gender)
    await show_profile(callback.message, callback.from_user.id)


@router.message(EditProfile.value)
async def profile_save_value(message: Message, state: FSMContext):
    data = await state.get_data()
    field = data.get("field")
    if field == "brands":
        parsed = await _read_brands(message)
        if parsed is None:
            return
        db.upsert_user_field(message.from_user.id, brands=", ".join(parsed["brands"]))
    elif field in NUMBER_FIELDS:
        value = await _read_measure(message, field)
        if value is None:
            return
        db.upsert_user_field(message.from_user.id, **{field: value})
    await state.clear()
    await message.answer("Сохранено ✅", reply_markup=MAIN_MENU)
    await show_profile(message, message.from_user.id)


# ---------- Регистрация ----------
GENDER_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="Женский", callback_data="gender:female"),
            InlineKeyboardButton(text="Мужской", callback_data="gender:male"),
        ]
    ]
)


@menu_router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    if message.chat.type != "private":
        await message.answer("Откройте личный чат с ботом и отправьте /start.")
        return
    await state.clear()
    from seller import role_menu, seller_home

    user = db.get_user(message.from_user.id)
    if not user:
        await role_menu(message, state)
        return
    if user["role"] == "seller":
        await seller_home(message)
        return
    await buyer_home(message, message.from_user.id, state)


async def buyer_home(message: Message, user_id: int, state: FSMContext):
    user = db.get_user(user_id)
    if user and user.get("brands"):
        await state.clear()
        await message.answer("Меню покупателя", reply_markup=MAIN_MENU)
    else:
        await start_registration(message, state)


@router.callback_query(Registration.gender, F.data.startswith("gender:"))
async def process_gender(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    gender = callback.data.split(":")[1]
    await state.update_data(gender=gender)
    await state.set_state(Registration.age)
    await callback.message.answer(NUMBER_FIELDS["age"][3])


def parse_measure(field: str, text: str) -> tuple[float | int | None, str | None]:
    """
    Число из ответа пользователя с проверкой диапазона (S1-04).
    Возвращает (значение, None) или (None, текст ошибки).
    """
    title, unit, example, _ = NUMBER_FIELDS[field]
    raw = (text or "").strip().replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        return None, f"Введите число, например {example}"
    if field == "foot_size":
        if value * 2 != int(value * 2):
            return None, "Размер ноги — целый или с половинкой, например 38 или 37,5"
    elif value != int(value):
        return None, f"Введите целое число, например {example}"
    lo, hi = RANGES[field]
    if not lo <= value <= hi:
        unit_text = f" {unit}" if unit else ""
        return None, f"{title} должен быть от {lo} до {hi}{unit_text}. Проверьте, пожалуйста"
    return (int(value) if value == int(value) else value), None


async def _read_measure(message: Message, field: str):
    value, error = parse_measure(field, message.text)
    if error:
        await message.answer(error)
        return None
    return value


# Порядок числовых шагов анкеты: состояние → (поле, следующее состояние)
_NUMBER_STEPS = {
    Registration.age.state: ("age", Registration.height),
    Registration.height.state: ("height_cm", Registration.chest),
    Registration.chest.state: ("chest_cm", Registration.hips),
    Registration.hips.state: ("hips_cm", Registration.foot_size),
    Registration.foot_size.state: ("foot_size", Registration.categories),
}
_STATE_TO_FIELD = {Registration.height.state: "height_cm", Registration.chest.state: "chest_cm",
                   Registration.hips.state: "hips_cm", Registration.foot_size.state: "foot_size"}


@router.message(Registration.age)
@router.message(Registration.height)
@router.message(Registration.chest)
@router.message(Registration.hips)
@router.message(Registration.foot_size)
async def process_number_step(message: Message, state: FSMContext):
    field, next_state = _NUMBER_STEPS[await state.get_state()]
    value = await _read_measure(message, field)
    if value is None:
        return
    await state.update_data(**{field: value})
    await state.set_state(next_state)
    if next_state.state == Registration.categories.state:
        await state.update_data(categories=[])
        await message.answer(CATEGORIES_QUESTION, reply_markup=build_categories_keyboard([]))
    else:
        await message.answer(NUMBER_FIELDS[_STATE_TO_FIELD[next_state.state]][3])


# ---------- Категории: мультивыбор кнопками (S1-02) ----------
CATEGORIES_QUESTION = (
    "Какие категории интересны? Отметьте одну или несколько и нажмите «Готово».\n"
    "Если ничего не отметить — буду присылать все."
)


def build_categories_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    def b(cat):
        mark = "✅ " if cat in selected else ""
        return InlineKeyboardButton(text=f"{mark}{CATEGORY_TITLES[cat]}", callback_data=f"pcat:t:{cat}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("top"), b("bottom")],
        [b("shoes"), b("accessories")],
        [InlineKeyboardButton(text="Готово ➡️", callback_data="pcat:done")],
    ])


@router.callback_query(Registration.categories, F.data.startswith("pcat:"))
@router.callback_query(EditProfile.categories, F.data.startswith("pcat:"))
async def process_categories(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = list(data.get("categories") or [])
    if callback.data.startswith("pcat:t:"):
        cat = callback.data.rsplit(":", 1)[1]
        if cat in PROFILE_CATEGORIES:
            selected.remove(cat) if cat in selected else selected.append(cat)
        selected = [c for c in PROFILE_CATEGORIES if c in selected]
        await state.update_data(categories=selected)
        await safe_answer(callback)
        try:
            await callback.message.edit_reply_markup(reply_markup=build_categories_keyboard(selected))
        except TelegramBadRequest:
            pass
        return

    # «Готово»
    await safe_answer(callback)
    value = ",".join(selected)
    if await state.get_state() == EditProfile.categories.state:
        db.upsert_user_field(callback.from_user.id, categories=value)
        await state.clear()
        await show_profile(callback.message, callback.from_user.id)
        return
    await state.set_state(Registration.brands)
    await callback.message.answer(
        f"Категории: {format_categories(value)}\n\n"
        "Любимые бренды через запятую (например: Zara, Levi's, Stone Island)"
    )


# ---------- Бренды по словарю (S1-03) ----------
async def _read_brands(message: Message) -> dict | None:
    parsed = parse_brands(message.text or "")
    if not parsed["brands"]:
        await message.answer("Напишите хотя бы один бренд, например: Zara, Nike")
        return None
    notes = []
    if parsed["corrected"]:
        fixes = ", ".join(f"«{raw}» → {display_brand(b)}" for raw, b in parsed["corrected"])
        notes.append(f"Распознал: {fixes}")
    if parsed["unknown"]:
        notes.append(
            "⚠️ Не знаю бренд: " + ", ".join(f"«{u}»" for u in parsed["unknown"])
            + ". Сохранил как есть, но совпадений может не быть — проверьте написание"
        )
    if notes:
        await message.answer("\n".join(notes))
    return parsed


@router.message(Registration.brands)
async def process_brands(message: Message, state: FSMContext):
    parsed = await _read_brands(message)
    if parsed is None:
        return

    data = await state.get_data()
    db.upsert_user_field(
        message.from_user.id,
        gender=data.get("gender"),
        age=data.get("age"),
        height_cm=data.get("height_cm"),
        chest_cm=data.get("chest_cm"),
        hips_cm=data.get("hips_cm"),
        foot_size=data.get("foot_size"),
        categories=",".join(data.get("categories") or []),
        brands=", ".join(parsed["brands"]),
    )
    await state.clear()
    user = db.get_user(message.from_user.id) or {}
    await message.answer(
        f"Профиль сохранён! Ваши размеры: {profile_sizes_text(user)}.\n"
        "Пришлю уведомление, когда в каналах появится вещь ваших брендов и категорий, "
        "которая скорее подойдёт по размеру.\n\n"
        "Каталог, профиль и избранное — на кнопках внизу 👇",
        reply_markup=MAIN_MENU,
    )


# ---------- Каталог: хендлеры ----------
# Важно: хендлеры каталога НЕ привязаны к состоянию FSM. Раньше кнопки категорий
# работали только в состоянии Catalog.category, а оно хранится в памяти и теряется
# при перезапуске бота — после этого нажатие на кнопку не обрабатывалось вообще,
# и у пользователя "крутились часики".
@router.callback_query(F.data == "catalog:open")
async def open_catalog(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    await state.clear()
    await callback.message.answer("Выбери категорию:", reply_markup=build_catalog_category_keyboard())


@router.callback_query(F.data.startswith("catalog:cat:") | F.data.startswith("catalog:more:"))
async def process_catalog_category(callback: CallbackQuery):
    # Отвечаем на callback сразу, иначе при долгой отправке фото у пользователя висят "часики"
    await safe_answer(callback)
    key = callback.data.split(":", 2)[2]
    if not is_valid_catalog_key(key):
        await callback.message.answer("Раздел не найден.", reply_markup=build_catalog_category_keyboard())
        return
    await show_catalog_batch(callback, key)


@router.callback_query(F.data == "catalog:mine")
async def process_catalog_mine(callback: CallbackQuery):
    await safe_answer(callback)
    await show_catalog_batch(callback, MINE_KEY)


@router.callback_query(F.data == "catalog:brands")
async def process_catalog_brands(callback: CallbackQuery):
    await safe_answer(callback)
    await callback.message.answer("Выбери бренд:", reply_markup=build_brand_filter_keyboard())


# Совместимость со старыми кнопками вида catalog:bottom (из уже отправленных сообщений)
@router.callback_query(F.data.in_({"catalog:bottom", "catalog:top", "catalog:shoes"}))
async def process_catalog_legacy(callback: CallbackQuery):
    await safe_answer(callback)
    await show_catalog_batch(callback, callback.data.split(":", 1)[1])


@menu_router.callback_query(F.data.startswith("feedback:"))
async def process_feedback(callback: CallbackQuery):
    """callback_data: feedback:<post_id>:<fits|small|big>. Повторное нажатие меняет отзыв (S1-10)."""
    try:
        _, post_id, verdict = callback.data.split(":")
        post_id = int(post_id)
    except ValueError:
        await safe_answer(callback)
        return
    if verdict not in FEEDBACK_TITLES:
        await safe_answer(callback)
        return
    post = db.get_post(post_id, visible_only=True)
    if not post:
        await safe_answer(callback)
        return
    user_id = callback.from_user.id
    previous = db.get_feedback(user_id, post_id)
    db.save_feedback(
        user_telegram_id=user_id,
        post_id=post_id,
        brand=post.get("brand"),
        size_label=post.get("size_label"),
        verdict=verdict,
    )
    db.log_event(user_id, "feedback", post_id)
    text = "Спасибо, учли!" if previous is None else f"Изменили отзыв: {FEEDBACK_TITLES[verdict].lower()}"
    await safe_answer(callback, text)
    # Отмечаем выбранный вариант прямо в кнопках
    try:
        markup = callback.message.reply_markup
        if markup:
            rows = [
                build_feedback_row(post_id, verdict)
                if any((b.callback_data or "").startswith("feedback:") for b in row) else row
                for row in markup.inline_keyboard
            ]
            await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception as exc:
        logger.debug("Не удалось отметить отзыв в кнопках: %s", exc)


@menu_router.callback_query(F.data.startswith("go:"))
async def process_go_to_seller(callback: CallbackQuery):
    """«🛒 К продавцу»: считаем переход (S1-14) и присылаем ссылку на пост продавца."""
    parts = callback.data.split(":")
    try:
        post_id = int(parts[1])
    except (IndexError, ValueError):
        await safe_answer(callback)
        return
    source = SOURCE_BY_CODE.get(parts[2] if len(parts) > 2 else "c", "catalog")
    await safe_answer(callback)
    post = db.get_post(post_id, visible_only=True)
    if not post or not (post.get("link") or "").startswith("https://t.me/"):
        await callback.message.answer("Пост не найден — возможно, его удалили из канала.")
        return
    db.log_event(callback.from_user.id, "click", post_id, source)
    note = ""
    if post.get("status") == "sold":
        note = "⚠️ Продавец отметил вещь как проданную.\n"
    elif post.get("status") == "deleted":
        note = "⚠️ Пост удалён из канала.\n"
    await callback.message.answer(
        f"{note}Пост продавца в @{post['channel_username']} — контакты для покупки в нём:\n{post['link']}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть пост ↗", url=post["link"])
        ]]),
        link_preview_options=post_preview(post["link"]),
    )


# ---------- Настройка уведомлений (S1-11) ----------
DEFAULT_NOTIFY_LIMIT = int(os.getenv("NOTIFY_DAILY_LIMIT", "10"))
NOTIFY_LIMIT_OPTIONS = [3, 5, 10, 20, 0]  # 0 — без лимита


def user_notify_limit(user: dict) -> int:
    """Сколько уведомлений в сутки можно прислать; 0 — без ограничения."""
    value = user.get("notify_limit")
    return DEFAULT_NOTIFY_LIMIT if value is None else int(value)


def notify_status_text(user: dict) -> str:
    if user.get("notify_enabled") == 0:
        return "выключены"
    limit = user_notify_limit(user)
    return "включены, " + (f"не больше {limit} в день" if limit else "без лимита")


def can_notify(user: dict) -> bool:
    """Включены ли уведомления и не исчерпан ли дневной лимит."""
    if user.get("notify_enabled") == 0:
        return False
    limit = user_notify_limit(user)
    return not limit or db.count_notified_today(user["telegram_id"]) < limit


def build_notify_keyboard(user: dict) -> InlineKeyboardMarkup:
    enabled = user.get("notify_enabled") != 0
    limit = user_notify_limit(user)
    toggle = InlineKeyboardButton(
        text="🔕 Выключить уведомления" if enabled else "🔔 Включить уведомления",
        callback_data="notify:off" if enabled else "notify:on",
    )
    limits = [
        InlineKeyboardButton(
            text=("✅ " if n == limit else "") + (str(n) if n else "∞"),
            callback_data=f"notify:limit:{n}",
        )
        for n in NOTIFY_LIMIT_OPTIONS
    ]
    return InlineKeyboardMarkup(inline_keyboard=[[toggle], limits])


def build_notify_text(user: dict) -> str:
    sent_today = db.count_notified_today(user["telegram_id"])
    return (
        f"🔔 Уведомления о новых вещах: {notify_status_text(user)}.\n"
        f"Сегодня отправлено: {sent_today}.\n\n"
        "Лимит в день — сколько уведомлений присылать максимум (∞ — без ограничения):"
    )


@menu_router.message(Command("notify"))
async def cmd_notify(message: Message, state: FSMContext):
    await state.clear()
    db.upsert_user_field(message.from_user.id)
    user = db.get_user(message.from_user.id)
    await message.answer(build_notify_text(user), reply_markup=build_notify_keyboard(user))


@menu_router.callback_query(F.data.startswith("notify:"))
async def process_notify(callback: CallbackQuery):
    user_id = callback.from_user.id
    db.upsert_user_field(user_id)
    parts = callback.data.split(":")
    if parts[1] == "on":
        db.upsert_user_field(user_id, notify_enabled=1)
        await safe_answer(callback, "Уведомления включены")
    elif parts[1] == "off":
        db.upsert_user_field(user_id, notify_enabled=0)
        await safe_answer(callback, "Уведомления выключены")
    elif parts[1] == "limit" and len(parts) == 3 and parts[2].isdigit():
        db.upsert_user_field(user_id, notify_limit=int(parts[2]), notify_enabled=1)
        await safe_answer(callback, "Лимит сохранён")
    else:
        await safe_answer(callback)
    user = db.get_user(user_id)
    if parts[1] == "show":
        await callback.message.answer(build_notify_text(user), reply_markup=build_notify_keyboard(user))
        return
    try:
        await callback.message.edit_text(build_notify_text(user), reply_markup=build_notify_keyboard(user))
    except TelegramBadRequest:
        pass


# ---------- Админ: каналы и статистика (S1-12, S1-13) ----------
UNKNOWN_COMMAND_TEXT = "Неизвестная команда. Доступно: /catalog, /favorites, /profile, /notify"


def format_channels_list() -> str:
    rows = db.get_channels_info()
    if not rows:
        return "Каналов нет. Добавьте: /addchannel username"
    lines = ["📡 Каналы (в продаже / всего постов):"]
    for r in rows:
        state = "" if r["is_active"] else " — выключен"
        err = f"\n    ⚠️ {r['last_error']}" if r.get("last_error") else ""
        lines.append(f"• @{r['username']}: {r['available'] or 0} / {r['total'] or 0}{state}{err}")
    lines.append("\nДобавить: /addchannel username или ссылка\nУбрать: /delchannel username")
    return "\n".join(lines)


@menu_router.message(Command("channels"))
async def cmd_channels(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer(UNKNOWN_COMMAND_TEXT, reply_markup=MAIN_MENU)
        return
    await message.answer(format_channels_list())


@menu_router.message(Command("addchannel"))
async def cmd_addchannel(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer(UNKNOWN_COMMAND_TEXT, reply_markup=MAIN_MENU)
        return
    arg = (message.text or "").split(maxsplit=1)[1:] or [""]
    username = db.normalize_channel(arg[0])
    if not username:
        await message.answer("Укажите канал: /addchannel username, @username или ссылку t.me/username")
        return
    if db.add_channel(username, added_by=message.from_user.id):
        await message.answer(
            f"Канал @{username} добавлен. Слушатель подхватит его в течение минуты без перезапуска "
            "и загрузит последние посты. Если канал не найдётся — пришлю сообщение."
        )
    else:
        await message.answer(f"@{username} уже в списке.")


@menu_router.message(Command("delchannel"))
async def cmd_delchannel(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer(UNKNOWN_COMMAND_TEXT, reply_markup=MAIN_MENU)
        return
    arg = (message.text or "").split(maxsplit=1)[1:] or [""]
    username = db.normalize_channel(arg[0])
    if not username:
        await message.answer("Укажите канал: /delchannel username")
        return
    if db.remove_channel(username):
        await message.answer(f"Канал @{username} выключен: его посты убраны из каталога и рассылки. "
                             f"Вернуть: /addchannel {username}")
    else:
        await message.answer(f"@{username} нет среди активных каналов.")


@menu_router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer(UNKNOWN_COMMAND_TEXT, reply_markup=MAIN_MENU)
        return
    await message.answer(stats.format_stats(stats.collect_stats()))


@router.message()
async def fallback_message(message: Message):
    if message.text and message.text.startswith("/"):
        await message.answer(UNKNOWN_COMMAND_TEXT, reply_markup=MAIN_MENU)
        return
    user = db.get_user(message.from_user.id)
    if user and user.get("brands"):
        await message.answer("Выберите раздел на кнопках внизу 👇", reply_markup=MAIN_MENU)
    else:
        await message.answer("Для начала заполните профиль командой /start")


@router.callback_query()
async def fallback_callback(callback: CallbackQuery):
    # Любая неизвестная кнопка: обязательно отвечаем, чтобы не висели "часики"
    await safe_answer(callback, "Кнопка устарела, откройте /catalog", show_alert=False)


def build_notification_keyboard(post_id: int, link: str | None = None) -> InlineKeyboardMarkup:
    """Кнопки под уведомлением: избранное, «К продавцу» и обратная связь по посадке."""
    item = {"post_id": post_id, "link": link or ""}
    return build_item_keyboard(item, is_fav=False, source="notification", with_feedback=True)


# ---------- Подключение к Bot API ----------
PROXY_ENV_VARS = ("PROXY_URL", "HTTP_PROXY", "HTTPS_PROXY", "SOCKS5_PROXY")
_proxy_warned: set[str] = set()


def normalize_proxy_url(raw: str | None, source: str = "PROXY_URL") -> str | None:
    """
    Приводит адрес прокси к виду схема://хост:порт. «127.0.0.1:10809» без схемы
    считаем HTTP-прокси. Если хост или порт не разобрать — прокси не используем
    (иначе Telethon падал с «http://None:None»), а в лог пишем, откуда взялся адрес.
    """
    value = (raw or "").strip().strip('"').strip("'")
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if not parsed.hostname or not port:
        if source not in _proxy_warned:
            _proxy_warned.add(source)
            logger.warning(
                "Прокси из переменной %s не распознан: %r. Нужен вид socks5://127.0.0.1:10808 "
                "или http://127.0.0.1:8080. Подключаюсь без прокси.", source, raw)
        return None
    return value


def get_proxy_url() -> str | None:
    """Первая заданная переменная из PROXY_ENV_VARS (.env или переменные Windows)."""
    for name in PROXY_ENV_VARS:
        raw = os.getenv(name)
        if raw and raw.strip():
            value = raw.strip()
            # «host:port:secret» — это MTProto-прокси: им пользуется только чтение каналов (Telethon),
            # Bot API через MTProto не работает
            if "://" not in value and value.count(":") == 2 and value.split(":")[1].strip().isdigit():
                continue
            return normalize_proxy_url(raw, name)
    return None


def build_bot_session() -> AiohttpSession:
    custom_api_url = (os.getenv("TELEGRAM_BASE_URL") or "").strip().rstrip("/")
    api_kwargs = {"api": TelegramAPIServer.from_base(custom_api_url)} if custom_api_url else {}

    proxy_url = get_proxy_url()
    if proxy_url and urlparse(proxy_url).scheme.lower().startswith("socks"):
        # aiogram сам создаёт ProxyConnector из aiohttp-socks, если передать proxy
        session = AiohttpSession(proxy=proxy_url, **api_kwargs)
    elif proxy_url:
        session = AiohttpSession(proxy=proxy_url, **api_kwargs)
    else:
        session = AiohttpSession(**api_kwargs)
        # Принудительно IPv4: на некоторых сетях IPv6 до Telegram "висит" до таймаута.
        # В aiogram 3.13 атрибут называется _connector_init (раньше тут был connector_init
        # без подчёркивания — из-за этого бот падал с AttributeError при старте).
        session._connector_init["family"] = socket.AF_INET
    # Не переиспользуем соединения: при замедлении Cloudflare «долгоживущие» соединения
    # замерзают (WinError 121 «Превышен таймаут семафора»), а новые проходят
    session._connector_init["force_close"] = True
    return session


def create_bot() -> Bot:
    session = build_bot_session()
    session.middleware(RetryOnNetworkError())
    return Bot(token=require_env("BOT_TOKEN"), session=session)


async def on_error(event: ErrorEvent):
    exc = event.exception
    if isinstance(exc, TelegramNetworkError):
        logger.warning("Сеть до Telegram оборвалась при обработке нажатия: %s", exc)
    elif isinstance(exc, TelegramBadRequest) and "query is too old" in str(exc):
        logger.info("Нажатие пришло слишком поздно (медленная сеть), пропускаю")
    else:
        logger.exception("Ошибка при обработке сообщения", exc_info=exc)
    return True


def create_dispatcher() -> Dispatcher:
    # Состояния анкеты и правки профиля хранятся в SQLite и переживают перезапуск (S1-15)
    dp = Dispatcher(storage=SQLiteStorage())
    dp.errors.register(on_error)
    # Любое сообщение или нажатие вне каталога останавливает начатую выдачу карточек
    dp.message.outer_middleware(stop_catalog_middleware)
    dp.callback_query.outer_middleware(stop_catalog_middleware)
    from seller import create_router

    dp.include_router(create_router())
    dp.include_router(menu_router)
    dp.include_router(router)
    return dp


async def run_bot_polling(bot: Bot | None = None):
    db.init_db()
    bot = bot or create_bot()
    dp = create_dispatcher()
    me = await bot.get_me()
    try:
        await bot.set_my_commands(BOT_COMMANDS)  # меню команд слева от поля ввода
    except Exception as exc:
        logger.warning("Не удалось установить команды бота: %s", exc)
    logger.info("Бот @%s запущен, жду сообщения", me.username)
    await bot.delete_webhook(drop_pending_updates=False)
    from subscriptions import monitor_subscriptions

    subscription_check = asyncio.create_task(monitor_subscriptions(bot))
    try:
        await dp.start_polling(bot, handle_signals=False)
    finally:
        subscription_check.cancel()
        await asyncio.gather(subscription_check, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(run_bot_polling())
