"""
Слой работы с базой данных.
Используем sqlite3 в синхронном режиме — для MVP этого достаточно,
на реальной нагрузке в будущем можно перейти на PostgreSQL + aiosqlite/asyncpg.
"""
import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "refit.db")

_initialized_for = None


@contextmanager
def get_connection():
    # timeout — чтобы бот и слушатель не падали с "database is locked",
    # если одновременно пишут в базу
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _column_names(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def init_db():
    """Создаёт таблицы, если их ещё нет, и докидывает новые колонки в старую базу."""
    from seller_store import SCHEMA

    global _initialized_for
    with get_connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                gender TEXT,
                height_cm INTEGER,
                chest_cm INTEGER,
                hips_cm INTEGER,
                foot_size INTEGER,
                brands TEXT,          -- список брендов через запятую, для MVP этого достаточно
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL   -- например 'my_resale_channel' без @
            );

            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_username TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                text TEXT,
                photo_id TEXT,
                brand TEXT,
                size_label TEXT,
                price INTEGER,
                link TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(channel_username, message_id)
            );

            CREATE TABLE IF NOT EXISTS notified (
                user_telegram_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                PRIMARY KEY (user_telegram_id, post_id)
            );

            CREATE TABLE IF NOT EXISTS favorites (
                user_telegram_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_telegram_id, post_id)
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_telegram_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                brand TEXT,
                size_label TEXT,
                verdict TEXT,          -- 'fits' | 'small' | 'big'
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        # Миграция старой базы: новые колонки для каталога
        columns = _column_names(conn, "posts")
        new_columns = {
            "category": "TEXT",
            "photo_path": "TEXT",
            "posted_at": "TEXT",
            # available — в продаже, sold — продано/неактуально/бронь, deleted — пост удалён из канала
            "status": "TEXT DEFAULT 'available'",
            "is_product": "INTEGER DEFAULT 1",
            "condition": "TEXT",
            "condition_score": "REAL",
            "tg_file_id": "TEXT",  # file_id фото в Telegram — чтобы не загружать фото повторно
            # 1 — распознаны бренд и размер; только такие посты участвуют в автомэтчинге (S1-09)
            "is_structured": "INTEGER DEFAULT 0",
            # замеры изделия из текста (JSON): {"length": 60, "chest": 96, ...}, обхваты полные
            "measurements": "TEXT",
        }
        for name, sql_type in new_columns.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {sql_type}")

        user_columns = _column_names(conn, "users")
        for name, sql_type in {
            "role": "TEXT NOT NULL DEFAULT 'buyer' CHECK(role IN ('buyer', 'seller'))",
            "age": "INTEGER",            # S1-01
            "categories": "TEXT",        # S1-02: top,bottom,shoes,accessories через запятую
            "waist_cm": "INTEGER",       # необязательно; без неё талия оценивается по бёдрам
        }.items():
            if name not in user_columns:
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {sql_type}")
        for name, sql_type in {
            "notify_enabled": "INTEGER DEFAULT 1",   # S1-11: /notify вкл/выкл
            "notify_limit": "INTEGER",               # S1-11: уведомлений в день; NULL — по умолчанию
        }.items():
            if name not in _column_names(conn, "users"):
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {sql_type}")
        normalize_user_brands(conn)

        # S1-11: время уведомления — для дневного лимита (ALTER не умеет DEFAULT CURRENT_TIMESTAMP)
        if "notified_at" not in _column_names(conn, "notified"):
            conn.execute("ALTER TABLE notified ADD COLUMN notified_at TEXT")

        # S1-12: каналы управляются из бота; is_active = 0 — канал выключен админом
        channel_columns = _column_names(conn, "channels")
        for name, sql_type in {
            "is_active": "INTEGER DEFAULT 1",
            "added_at": "TEXT",
            "added_by": "INTEGER",
            "last_error": "TEXT",   # канал не найден / недоступен — пишет слушатель
        }.items():
            if name not in channel_columns:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {name} {sql_type}")

        # S1-10: один отзыв на пару пользователь–пост. Старые дубли схлопываем (оставляем последний)
        conn.execute(
            "DELETE FROM feedback WHERE id NOT IN "
            "(SELECT MAX(id) FROM feedback GROUP BY user_telegram_id, post_id)"
        )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_feedback_user_post ON feedback(user_telegram_id, post_id)")

        conn.executescript(
            """
            -- S1-14: действия пользователей для метрик пилота
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_telegram_id INTEGER,
                event TEXT NOT NULL,     -- card_view | notify | click | fav_add | feedback
                post_id INTEGER,
                source TEXT,             -- catalog | favorites | notification
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_events_event ON events(event, created_at);

            -- S1-15: состояние диалогов (анкета, правка профиля) переживает перезапуск
            CREATE TABLE IF NOT EXISTS fsm_state (
                key TEXT PRIMARY KEY,
                state TEXT,
                data TEXT
            );

            -- S1-15: какие карточки каталога пользователь уже видел (по разделам)
            CREATE TABLE IF NOT EXISTS catalog_seen (
                user_telegram_id INTEGER NOT NULL,
                section TEXT NOT NULL,
                post_ids TEXT NOT NULL,   -- JSON-список id
                PRIMARY KEY (user_telegram_id, section)
            );
            """
        )
        conn.executescript(SCHEMA)
        if "telegram_chat_id" not in _column_names(conn, "seller_applications"):
            conn.execute("ALTER TABLE seller_applications ADD COLUMN telegram_chat_id INTEGER")
        if "refresh_reference" not in _column_names(conn, "subscriptions"):
            conn.execute("ALTER TABLE subscriptions ADD COLUMN refresh_reference TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_channel_message_nocase "
                     "ON posts(channel_username COLLATE NOCASE, message_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status)")

        # Если правила разбора текста поменялись — пересчитываем все сохранённые посты
        current_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if current_version < PARSER_VERSION:
            reparse_posts(conn)
            conn.execute(f"PRAGMA user_version = {PARSER_VERSION}")
    _initialized_for = DB_PATH


# Увеличивайте при изменении extractor.py — тогда старые посты в базе пересчитаются при старте
# 4 — канонические имена брендов (BRAND_ALIASES) и колонка is_structured
# 5 — замеры изделия (длина, ширина, полуталия, выход…) в колонке measurements
# 6 — расширенный словарь брендов, русские названия брендов в постах, кириллические размеры (S1-16)
PARSER_VERSION = 6

_FIELD_COLUMNS = ("brand", "size_label", "price", "category", "condition", "condition_score")


def _fields_to_row(fields: dict) -> dict:
    from matching import is_structured

    import json

    row = {k: fields.get(k) for k in _FIELD_COLUMNS}
    row["measurements"] = json.dumps(fields["measurements"], ensure_ascii=False) if fields.get("measurements") else None
    row["is_product"] = 1 if fields.get("is_product", True) else 0
    row["status"] = "sold" if fields.get("is_sold") else "available"
    row["is_structured"] = 1 if is_structured(fields) else 0
    return row


def normalize_user_brands(conn) -> None:
    """Приводит бренды в уже сохранённых профилях к каноническим именам (S1-03)."""
    from brands import normalize_brand

    for row in conn.execute("SELECT id, brands FROM users WHERE brands IS NOT NULL").fetchall():
        normalized = []
        for raw in row["brands"].split(","):
            brand, _ = normalize_brand(raw)
            if brand and brand not in normalized:
                normalized.append(brand)
        value = ", ".join(normalized)
        if value != row["brands"]:
            conn.execute("UPDATE users SET brands = ? WHERE id = ?", (value, row["id"]))


def reparse_posts(conn) -> None:
    from extractor import extract_all

    rows = conn.execute("SELECT id, text, status FROM posts").fetchall()
    for row in rows:
        values = _fields_to_row(extract_all(row["text"] or ""))
        if row["status"] == "deleted":
            values["status"] = "deleted"
        conn.execute(
            f"UPDATE posts SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
            [*values.values(), row["id"]],
        )


def ensure_db():
    """Вызывает init_db один раз на процесс (и повторно, если поменяли DB_PATH)."""
    if _initialized_for != DB_PATH:
        init_db()


def upsert_user_field(telegram_id: int, **fields):
    """Создаёт пользователя при первом обращении и обновляет переданные поля."""
    ensure_db()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (telegram_id) VALUES (?)", (telegram_id,)
        )
        if fields:
            columns = ", ".join(f"{k} = ?" for k in fields)
            values = list(fields.values()) + [telegram_id]
            conn.execute(
                f"UPDATE users SET {columns} WHERE telegram_id = ?", values
            )


def get_user(telegram_id: int):
    ensure_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return dict(row) if row else None


def get_all_users():
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM users").fetchall()
        return [dict(r) for r in rows]


# ---------- Каналы (S1-12) ----------
def normalize_channel(raw: str) -> str | None:
    """«@shop», «t.me/shop», «https://t.me/shop/123» → «shop». None — не похоже на username."""
    import re

    text = (raw or "").strip()
    text = re.sub(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/", "", text, flags=re.IGNORECASE)
    text = text.lstrip("@").split("/")[0].split("?")[0]
    return text if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", text) else None


def seed_channels(usernames: list[str]) -> None:
    """Первый запуск: переносит список из кода в таблицу channels (только если она пустая)."""
    ensure_db()
    with get_connection() as conn:
        if conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO channels (username, is_active, added_at) VALUES (?, 1, datetime('now'))",
            [(u,) for u in usernames],
        )


def add_channel(username: str, added_by: int | None = None) -> bool:
    """Добавляет канал или включает выключенный. True — канал новый или был выключен."""
    ensure_db()
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            """SELECT 1 FROM seller_applications
               WHERE username = ? COLLATE NOCASE AND status IN ('pending', 'reviewing', 'awaiting_payment')""", (username,)
        ).fetchone():
            return False
        row = conn.execute(
            "SELECT is_active FROM channels WHERE lower(username) = lower(?)", (username,)
        ).fetchone()
        if row and row["is_active"]:
            return False
        if row:
            conn.execute(
                "UPDATE channels SET is_active = 1, last_error = NULL, added_by = ?, added_at = datetime('now') "
                "WHERE lower(username) = lower(?)",
                (added_by, username),
            )
        else:
            conn.execute(
                "INSERT INTO channels (username, is_active, added_at, added_by) VALUES (?, 1, datetime('now'), ?)",
                (username, added_by),
            )
        return True


def remove_channel(username: str) -> bool:
    """Выключает канал: его посты пропадают из каталога и рассылки. True — канал был активен."""
    ensure_db()
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE channels SET is_active = 0 WHERE lower(username) = lower(?) AND is_active = 1", (username,)
        )
        return cur.rowcount > 0


def get_channels(active_only: bool = True) -> list[str]:
    ensure_db()
    with get_connection() as conn:
        where = f"WHERE {ACTIVE_CHANNEL}" if active_only else ""
        rows = conn.execute(f"SELECT c.username FROM channels c {where} ORDER BY c.id").fetchall()
        return [r["username"] for r in rows]


def get_channels_info() -> list[dict]:
    """Каналы со статистикой постов — для /channels."""
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT c.username, ({ACTIVE_CHANNEL}) AS is_active, c.last_error,
                   COUNT(p.id) AS total,
                   SUM(CASE WHEN COALESCE(p.status, 'available') = 'available'
                             AND COALESCE(p.is_product, 1) = 1 THEN 1 ELSE 0 END) AS available
            FROM channels c LEFT JOIN posts p ON lower(p.channel_username) = lower(c.username)
            GROUP BY c.id ORDER BY c.is_active DESC, c.id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def set_channel_error(username: str, error: str | None) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE channels SET last_error = ? WHERE lower(username) = lower(?)", (error, username))


def save_post(channel_username, message_id, text, photo_id, link, fields: dict, posted_at=None):
    """
    Сохраняет пост или обновляет его, если текст изменился (магазин дописал SOLD и т.п.).
    Возвращает (post_id, is_new).
    """
    values = _fields_to_row(fields)
    ensure_db()
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id, text, status FROM posts WHERE channel_username = ? COLLATE NOCASE AND message_id = ?",
            (channel_username, message_id),
        ).fetchone()
        if existing is None:
            columns = ["channel_username", "message_id", "text", "photo_id", "link", "posted_at", *values]
            cur = conn.execute(
                f"INSERT INTO posts ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                (channel_username, message_id, text, photo_id, link, posted_at, *values.values()),
            )
            return cur.lastrowid, True

        if (existing["text"] or "") != (text or "") and existing["status"] != "deleted":
            conn.execute(
                f"UPDATE posts SET text = ?, {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                (text, *values.values(), existing["id"]),
            )
        return existing["id"], False


def get_post(post_id: int, *, visible_only: bool = False) -> dict | None:
    ensure_db()
    with get_connection() as conn:
        visibility = f" AND {CHANNEL_VISIBLE}" if visible_only else ""
        row = conn.execute(f"SELECT * FROM posts WHERE id = ?{visibility}", (post_id,)).fetchone()
    return dict(row) if row else None


def get_post_status(channel_username: str, message_id: int) -> str | None:
    ensure_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT status FROM posts WHERE channel_username = ? COLLATE NOCASE AND message_id = ?",
            (channel_username, message_id),
        ).fetchone()
    return row["status"] if row else None


def mark_missing_posts_deleted(channel_username: str, min_message_id: int, present_ids: list[int]) -> int:
    """Посты в диапазоне последних сообщений канала, которых там больше нет, — удалены."""
    ensure_db()
    with get_connection() as conn:
        cur = conn.execute(
            f"UPDATE posts SET status = 'deleted' WHERE channel_username = ? COLLATE NOCASE AND message_id >= ? "
            f"AND status != 'deleted' AND message_id NOT IN ({', '.join('?' * len(present_ids))})",
            (channel_username, min_message_id, *present_ids),
        )
        return cur.rowcount


def mark_posts_deleted(channel_username: str, message_ids: list[int]) -> int:
    if not message_ids:
        return 0
    ensure_db()
    with get_connection() as conn:
        cur = conn.execute(
            f"UPDATE posts SET status = 'deleted' WHERE channel_username = ? COLLATE NOCASE "
            f"AND message_id IN ({', '.join('?' * len(message_ids))})",
            (channel_username, *message_ids),
        )
        return cur.rowcount


def set_post_photo_path(post_id: int, photo_path: str):
    with get_connection() as conn:
        conn.execute("UPDATE posts SET photo_path = ? WHERE id = ?", (photo_path, post_id))


# В каталог попадают только товары, которые ещё продаются
ACTIVE_CHANNEL = """c.is_active = 1 AND NOT EXISTS (
    SELECT 1 FROM subscriptions s WHERE s.channel_id = c.id
    AND (s.status != 'active' OR s.expires_at IS NULL OR s.expires_at <= datetime('now'))
)"""
CHANNEL_VISIBLE = f"""lower(channel_username) NOT IN (
    SELECT lower(c.username) FROM channels c WHERE NOT ({ACTIVE_CHANNEL})
)"""


def channel_visible(username: str) -> bool:
    ensure_db()
    with get_connection() as conn:
        return not conn.execute(
            f"SELECT 1 FROM channels c WHERE lower(c.username) = lower(?) AND NOT ({ACTIVE_CHANNEL})",
            (username,),
        ).fetchone()


CATALOG_FILTER = (
    "COALESCE(status, 'available') = 'available' AND COALESCE(is_product, 1) = 1"
    # посты каналов, выключенных админом (S1-12), в каталоге не показываем
    f" AND {CHANNEL_VISIBLE}"
)


def get_posts(category: str | None = None, limit: int = 50, brands: list[str] | None = None,
              categories: list[str] | None = None) -> list[dict]:
    """
    Последние товары в продаже. Фильтры: одна категория, список категорий, список брендов
    (канонические имена, как в posts.brand).
    """
    ensure_db()
    where, params = [CATALOG_FILTER], []
    if category:
        where.append("category = ?")
        params.append(category)
    if categories:
        where.append(f"category IN ({', '.join('?' * len(categories))})")
        params.extend(categories)
    if brands is not None:
        if not brands:
            return []
        where.append(f"brand IN ({', '.join('?' * len(brands))})")
        params.extend(brands)
    order = "ORDER BY COALESCE(posted_at, created_at) DESC, id DESC"
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM posts WHERE {' AND '.join(where)} {order} LIMIT ?", (*params, limit)
        ).fetchall()
    return [dict(r) for r in rows]


def count_posts_by_brand(limit: int = 30) -> list[tuple[str, int]]:
    """Бренды в каталоге с количеством товаров — для фильтра «По бренду»."""
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT brand, COUNT(*) AS n FROM posts WHERE brand IS NOT NULL AND {CATALOG_FILTER} "
            f"GROUP BY brand ORDER BY n DESC, brand LIMIT ?",
            (limit,),
        ).fetchall()
    return [(r["brand"], r["n"]) for r in rows]


def count_posts_by_category() -> dict[str, int]:
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT COALESCE(category, 'other') AS c, COUNT(*) AS n FROM posts "
            f"WHERE {CATALOG_FILTER} GROUP BY c"
        ).fetchall()
    return {r["c"]: r["n"] for r in rows}


def mark_notified(user_telegram_id: int, post_id: int):
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO notified (user_telegram_id, post_id, notified_at) "
            "VALUES (?, ?, datetime('now', 'localtime'))",
            (user_telegram_id, post_id),
        )


def count_notified_today(user_telegram_id: int) -> int:
    """Сколько уведомлений пользователь получил с начала суток (по времени сервера) — S1-11."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM notified WHERE user_telegram_id = ? "
            "AND notified_at >= date('now', 'localtime')",
            (user_telegram_id,),
        ).fetchone()[0]


def was_notified(user_telegram_id: int, post_id: int) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM notified WHERE user_telegram_id = ? AND post_id = ?",
            (user_telegram_id, post_id),
        ).fetchone()
        return row is not None


def save_feedback(user_telegram_id: int, post_id: int, brand: str, size_label: str, verdict: str) -> None:
    """Один отзыв на пару пользователь–пост: повторное нажатие меняет отзыв (S1-10)."""
    ensure_db()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO feedback (user_telegram_id, post_id, brand, size_label, verdict)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_telegram_id, post_id) DO UPDATE SET
                verdict = excluded.verdict, brand = excluded.brand,
                size_label = excluded.size_label, created_at = CURRENT_TIMESTAMP
            """,
            (user_telegram_id, post_id, brand, size_label, verdict),
        )


def get_feedback(user_telegram_id: int, post_id: int) -> str | None:
    ensure_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT verdict FROM feedback WHERE user_telegram_id = ? AND post_id = ?",
            (user_telegram_id, post_id),
        ).fetchone()
        return row["verdict"] if row else None


def get_feedback_map(user_telegram_id: int, post_ids: list[int]) -> dict[int, str]:
    if not post_ids:
        return {}
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT post_id, verdict FROM feedback WHERE user_telegram_id = ? "
            f"AND post_id IN ({', '.join('?' * len(post_ids))})",
            (user_telegram_id, *post_ids),
        ).fetchall()
        return {r["post_id"]: r["verdict"] for r in rows}


# ---------- События (S1-14) ----------
def log_event(user_telegram_id: int | None, event: str, post_id: int | None = None,
              source: str | None = None) -> None:
    try:
        ensure_db()
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO events (user_telegram_id, event, post_id, source) VALUES (?, ?, ?, ?)",
                (user_telegram_id, event, post_id, source),
            )
    except sqlite3.Error:
        pass  # метрики не должны ломать работу бота


# ---------- Просмотренные карточки каталога (S1-15) ----------
def load_catalog_seen(user_telegram_id: int) -> dict[str, list[int]]:
    import json

    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT section, post_ids FROM catalog_seen WHERE user_telegram_id = ?", (user_telegram_id,)
        ).fetchall()
    return {r["section"]: json.loads(r["post_ids"]) for r in rows}


def save_catalog_seen(user_telegram_id: int, section: str, post_ids: list[int]) -> None:
    import json

    ensure_db()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO catalog_seen (user_telegram_id, section, post_ids) VALUES (?, ?, ?) "
            "ON CONFLICT(user_telegram_id, section) DO UPDATE SET post_ids = excluded.post_ids",
            (user_telegram_id, section, json.dumps(post_ids)),
        )


# ---------- Избранное ----------
def add_favorite(user_telegram_id: int, post_id: int) -> None:
    ensure_db()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO favorites (user_telegram_id, post_id) VALUES (?, ?)",
            (user_telegram_id, post_id),
        )


def remove_favorite(user_telegram_id: int, post_id: int) -> None:
    ensure_db()
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM favorites WHERE user_telegram_id = ? AND post_id = ?",
            (user_telegram_id, post_id),
        )


def is_favorite(user_telegram_id: int, post_id: int) -> bool:
    ensure_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM favorites WHERE user_telegram_id = ? AND post_id = ?",
            (user_telegram_id, post_id),
        ).fetchone()
    return row is not None


def get_favorite_ids(user_telegram_id: int) -> set[int]:
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT post_id FROM favorites WHERE user_telegram_id = ?", (user_telegram_id,)
        ).fetchall()
    return {r["post_id"] for r in rows}


def count_favorites(user_telegram_id: int) -> int:
    ensure_db()
    with get_connection() as conn:
        return conn.execute(
            f"""SELECT COUNT(*) FROM favorites f JOIN posts p ON p.id = f.post_id
                WHERE f.user_telegram_id = ? AND {CHANNEL_VISIBLE}""", (user_telegram_id,)
        ).fetchone()[0]


def get_favorites(user_telegram_id: int, limit: int = 10, offset: int = 0) -> list[dict]:
    """Избранные посты (в том числе уже проданные — чтобы пользователь видел, что вещь ушла)."""
    ensure_db()
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT p.* FROM favorites f
            JOIN posts p ON p.id = f.post_id
            WHERE f.user_telegram_id = ? AND {CHANNEL_VISIBLE}
            ORDER BY f.created_at DESC, f.rowid DESC
            LIMIT ? OFFSET ?
            """,
            (user_telegram_id, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def set_post_file_id(post_id: int, file_id: str | None) -> None:
    ensure_db()
    with get_connection() as conn:
        conn.execute("UPDATE posts SET tg_file_id = ? WHERE id = ?", (file_id, post_id))
