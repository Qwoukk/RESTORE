"""SQLite persistence for seller moderation, support, and channel subscriptions."""
import calendar
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import database as db


SCHEMA = """
CREATE TABLE IF NOT EXISTS seller_profiles (
    telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS seller_applications (
    id INTEGER PRIMARY KEY,
    seller_id INTEGER NOT NULL REFERENCES seller_profiles(telegram_id),
    username TEXT NOT NULL COLLATE NOCASE,
    shop TEXT NOT NULL,
    representative TEXT NOT NULL,
    assortment TEXT NOT NULL,
    city TEXT,
    comment TEXT,
    terms_version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer_id INTEGER,
    telegram_chat_id INTEGER,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS seller_application_open_channel
ON seller_applications(username) WHERE status NOT IN ('rejected', 'needs_revision');
CREATE INDEX IF NOT EXISTS seller_application_owner ON seller_applications(seller_id, id);
CREATE TABLE IF NOT EXISTS seller_application_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    last_id INTEGER NOT NULL
);
INSERT OR IGNORE INTO seller_application_sequence
SELECT 1, COALESCE(MAX(id), 0) FROM seller_applications;
CREATE TABLE IF NOT EXISTS support_dialogs (
    application_id INTEGER PRIMARY KEY REFERENCES seller_applications(id),
    is_open INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dialog_messages (
    id INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES support_dialogs(application_id),
    sender_id INTEGER NOT NULL,
    from_admin INTEGER NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_id TEXT,
    source_message_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(sender_id, source_message_id)
);
CREATE INDEX IF NOT EXISTS dialog_history ON dialog_messages(application_id, id);
CREATE TABLE IF NOT EXISTS subscriptions (
    application_id INTEGER PRIMARY KEY REFERENCES seller_applications(id),
    channel_id INTEGER UNIQUE REFERENCES channels(id),
    status TEXT NOT NULL DEFAULT 'pending_payment',
    expires_at TEXT,
    refresh_reference TEXT
);
CREATE TABLE IF NOT EXISTS subscription_payments (
    reference TEXT PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES subscriptions(application_id),
    admin_id INTEGER NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0),
    paid_on TEXT NOT NULL,
    months INTEGER NOT NULL CHECK(months BETWEEN 1 AND 12),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS subscription_expiry ON subscriptions(status, expires_at);
CREATE TABLE IF NOT EXISTS subscription_reminders (
    application_id INTEGER NOT NULL REFERENCES subscriptions(application_id),
    expires_at TEXT NOT NULL,
    days INTEGER NOT NULL,
    PRIMARY KEY(application_id, expires_at, days)
);
"""


class SellerError(ValueError):
    pass


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def channel_name(text):
    match = re.fullmatch(
        r"(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/|@)?"
        r"([a-z][a-z0-9_]{3,31})/?",
        text.strip(), re.IGNORECASE | re.ASCII,
    )
    if not match or match[1].lower() in {"joinchat", "share", "proxy", "login", "addstickers"}:
        return None
    return match[1].lower()


@contextmanager
def transaction():
    db.ensure_db()
    with db.get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def choose_role(user_id, role):
    if role not in {"buyer", "seller"}:
        raise SellerError("Выберите роль из меню.")
    with transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO users(telegram_id, role) VALUES (?, ?)", (user_id, role))
        if role == "seller":
            conn.execute("INSERT OR IGNORE INTO seller_profiles(telegram_id) VALUES (?)", (user_id,))


def has_seller_profile(user_id):
    db.ensure_db()
    with db.get_connection() as conn:
        return conn.execute("SELECT 1 FROM seller_profiles WHERE telegram_id = ?", (user_id,)).fetchone() is not None


SUBSCRIPTION_STATUS = """CASE
    WHEN s.status = 'active' AND s.expires_at <= datetime('now') THEN 'expired'
    WHEN c.is_active = 0 AND s.status = 'active' THEN 'suspended'
    ELSE s.status END"""


def _application(conn, application_id, actor_id=None):
    row = conn.execute(
        f"""SELECT a.*, d.is_open, s.expires_at, s.channel_id, c.last_error,
                  {SUBSCRIPTION_STATUS} AS subscription_status
           FROM seller_applications a JOIN support_dialogs d ON d.application_id = a.id
           LEFT JOIN subscriptions s ON s.application_id = a.id
           LEFT JOIN channels c ON c.id = s.channel_id
           WHERE a.id = ? AND (? IS NULL OR a.seller_id = ?)""",
        (application_id, actor_id, actor_id),
    ).fetchone()
    if row is None:
        raise SellerError("Заявка недоступна.")
    return dict(row)


def application(application_id, actor_id=None):
    db.ensure_db()
    with db.get_connection() as conn:
        return _application(conn, application_id, actor_id)


def submit(seller_id, form):
    username = channel_name(form["username"])
    if username is None:
        raise SellerError("Укажите публичный Telegram-канал.")
    with transaction() as conn:
        if not conn.execute("SELECT 1 FROM seller_profiles WHERE telegram_id = ?", (seller_id,)).fetchone():
            raise SellerError("Заявка доступна продавцу.")
        if conn.execute("SELECT 1 FROM channels WHERE lower(username) = ?", (username,)).fetchone():
            raise SellerError("Канал уже есть в базе. Обратитесь к администратору.")
        if conn.execute(
            "SELECT 1 FROM seller_applications WHERE username = ? AND status NOT IN ('rejected', 'needs_revision')",
            (username,),
        ).fetchone():
            raise SellerError("На этот канал уже подана заявка.")
        number = conn.execute(
            """UPDATE seller_application_sequence SET last_id =
               max(last_id, (SELECT COALESCE(MAX(id), 0) FROM seller_applications)) + 1
               WHERE singleton = 1 RETURNING last_id"""
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO seller_applications
               (id, seller_id, username, shop, representative, assortment, city, comment, terms_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (number, seller_id, username, form["shop"], form["representative"], form["assortment"],
             form.get("city"), form.get("comment")),
        )
        conn.execute("INSERT INTO support_dialogs(application_id) VALUES (?)", (number,))
        return number


def listing(view, owner=None, before=None, limit=9):
    queries = {
        "applications": "1=1",
        "review": "a.status IN ('pending', 'reviewing')",
        "payments": "a.status = 'awaiting_payment' OR (s.status = 'active' AND s.expires_at <= datetime('now')) OR s.status = 'expired'",
        "dialogs": "EXISTS (SELECT 1 FROM support_dialogs d WHERE d.application_id = a.id)",
        "subscriptions": "s.application_id IS NOT NULL",
    }
    db.ensure_db()
    with db.get_connection() as conn:
        rows = conn.execute(
            f"""SELECT a.id, a.username, a.status, {SUBSCRIPTION_STATUS} AS subscription_status
                FROM seller_applications a
                LEFT JOIN subscriptions s ON s.application_id = a.id
                LEFT JOIN channels c ON c.id = s.channel_id
                WHERE ({queries[view]}) AND (? IS NULL OR a.seller_id = ?) AND (? IS NULL OR a.id < ?)
                ORDER BY a.id DESC LIMIT ?""",
            (owner, owner, before, before, limit),
        )
        return list(rows)


def admin_counts():
    db.ensure_db()
    with db.get_connection() as conn:
        return conn.execute(
            """SELECT
                 COUNT(CASE WHEN a.status IN ('pending', 'reviewing') THEN 1 END) AS review,
                 COUNT(CASE WHEN a.status = 'awaiting_payment' THEN 1 END) AS unpaid
               FROM seller_applications a"""
        ).fetchone()


def sellers(before=None, limit=9):
    db.ensure_db()
    with db.get_connection() as conn:
        return list(conn.execute(
            """SELECT p.telegram_id, COUNT(a.id) AS total FROM seller_profiles p
               LEFT JOIN seller_applications a ON a.seller_id = p.telegram_id
               WHERE (? IS NULL OR p.telegram_id < ?) GROUP BY p.telegram_id
               ORDER BY p.telegram_id DESC LIMIT ?""", (before, before, limit),
        ))


def moderate(application_id, admin_id, status, reason=None, chat_id=None):
    if status not in {"reviewing", "awaiting_payment", "rejected", "needs_revision"}:
        raise SellerError("Неизвестное решение.")
    if status in {"rejected", "needs_revision"} and not (reason or "").strip():
        raise SellerError("Укажите причину решения.")
    with transaction() as conn:
        app = _application(conn, application_id)
        if app["status"] not in {"pending", "reviewing"} or app["status"] == status:
            raise SellerError("Статус заявки уже изменился.")
        conn.execute(
            """UPDATE seller_applications SET status = ?, reviewer_id = ?, reason = ?, telegram_chat_id = ?
               WHERE id = ?""",
            (status, admin_id, reason, chat_id, application_id),
        )
        if status == "awaiting_payment":
            conn.execute("INSERT INTO subscriptions(application_id) VALUES (?)", (application_id,))
        return app["seller_id"]


def set_dialog(application_id, is_open):
    with transaction() as conn:
        _application(conn, application_id)
        conn.execute("UPDATE support_dialogs SET is_open = ? WHERE application_id = ?", (is_open, application_id))


def save_message(application_id, sender_id, from_admin, body, kind, file_id, message_id):
    with transaction() as conn:
        app = _application(conn, application_id, None if from_admin else sender_id)
        if not app["is_open"]:
            raise SellerError("Диалог закрыт.")
        changed = conn.execute(
            """INSERT INTO dialog_messages
               (application_id, sender_id, from_admin, body, kind, file_id, source_message_id)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(sender_id, source_message_id) DO NOTHING""",
            (application_id, sender_id, from_admin, body, kind, file_id, message_id),
        )
        return app["seller_id"] if changed.rowcount else None


def history(application_id, actor_id=None, before=None, limit=9):
    db.ensure_db()
    with db.get_connection() as conn:
        app = _application(conn, application_id, actor_id)
        rows = conn.execute(
            """SELECT * FROM dialog_messages WHERE application_id = ?
               AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?""",
            (application_id, before, before, limit),
        ).fetchall()
        return app, rows


def add_months(start, months):
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    month += 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


def confirm_payment(application_id, admin_id, reference, amount, paid_on, months, now=None):
    now = now or utcnow()
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", reference) or not 0 < amount <= 100_000_000
            or not 1 <= months <= 12 or not date(2000, 1, 1) <= paid_on <= now.date()):
        raise SellerError("Проверьте номер платежа, сумму, дату и период.")
    with transaction() as conn:
        app = _application(conn, application_id)
        if conn.execute("SELECT 1 FROM subscription_payments WHERE reference = ?", (reference,)).fetchone():
            raise SellerError("Платёж с этим номером уже учтён.")
        if app["status"] not in {"awaiting_payment", "approved"}:
            raise SellerError("Сначала одобрите заявку.")
        expiry = datetime.fromisoformat(app["expires_at"]) if app["expires_at"] else now
        starts_at = max(now, expiry)
        expires_at = add_months(starts_at, months).isoformat(sep=" ")
        channel_id = app["channel_id"]
        if channel_id is None:
            if conn.execute("SELECT 1 FROM channels WHERE lower(username) = ?", (app["username"],)).fetchone():
                raise SellerError("Канал уже подключён. Оплата не записана.")
            channel_id = conn.execute(
                """INSERT INTO channels(username, is_active, added_at, added_by)
                   VALUES (?, 1, CURRENT_TIMESTAMP, ?)""", (app["username"], admin_id),
            ).lastrowid
        conn.execute(
            """INSERT INTO subscription_payments
               (reference, application_id, admin_id, amount_kopecks, paid_on, months, starts_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (reference, application_id, admin_id, amount, paid_on.isoformat(), months,
             starts_at.isoformat(sep=" "), expires_at),
        )
        conn.execute(
            """UPDATE subscriptions SET status = 'active', channel_id = ?, expires_at = ?,
               refresh_reference = COALESCE(?, refresh_reference) WHERE application_id = ?""",
            (channel_id, expires_at, reference if app["expires_at"] and expiry <= now else None, application_id),
        )
        conn.execute("UPDATE seller_applications SET status = 'approved' WHERE id = ?", (application_id,))
        return app["seller_id"], expires_at


def subscriptions_due(now=None):
    now = now or utcnow()
    with transaction() as conn:
        conn.execute("UPDATE subscriptions SET status = 'expired' WHERE status = 'active' AND expires_at <= ?",
                     (now.isoformat(sep=" "),))
        return conn.execute(
            """SELECT s.application_id, s.expires_at, a.seller_id, a.username
               FROM subscriptions s JOIN seller_applications a ON a.id = s.application_id
               JOIN channels c ON c.id = s.channel_id
               WHERE s.status = 'active' AND c.is_active = 1 AND s.expires_at <= ?""",
            ((now + timedelta(days=7)).isoformat(sep=" "),),
        ).fetchall()


def reminder_days(subscription, now):
    remaining = datetime.fromisoformat(subscription["expires_at"]) - now
    if remaining <= timedelta():
        return None
    days = next(d for d in (1, 3, 7) if remaining <= timedelta(days=d))
    with db.get_connection() as conn:
        row = conn.execute(
            """SELECT 1 FROM subscriptions s JOIN channels c ON c.id = s.channel_id
               WHERE s.application_id = ? AND s.expires_at = ? AND s.status = 'active' AND c.is_active = 1
               AND NOT EXISTS (SELECT 1 FROM subscription_reminders r
                   WHERE r.application_id = s.application_id AND r.expires_at = s.expires_at AND r.days = ?)""",
            (subscription["application_id"], subscription["expires_at"], days),
        ).fetchone()
    return days if row else None


def record_reminder(subscription, days):
    with db.get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO subscription_reminders VALUES (?, ?, ?)",
                     (subscription["application_id"], subscription["expires_at"], days))


def statistics(application_id, seller_id):
    db.ensure_db()
    with db.get_connection() as conn:
        app = _application(conn, application_id, seller_id)
        if app["channel_id"] is None:
            raise SellerError("Статистика появится после подключения канала.")
        channel = (app["username"],)
        available = conn.execute(
            f"SELECT COUNT(*) FROM posts WHERE lower(channel_username) = ? AND {db.CATALOG_FILTER}", channel,
        ).fetchone()[0]
        counts = conn.execute(
            """SELECT e.event, COUNT(*) FROM events e JOIN posts p ON p.id = e.post_id
               WHERE lower(p.channel_username) = ? AND e.created_at >= datetime('now', '-30 days')
               GROUP BY e.event""", channel,
        )
        return available, dict(counts)



def verify_channel_identity(username, chat_id):
    with transaction() as conn:
        row = conn.execute(
            """SELECT a.id, a.telegram_chat_id FROM seller_applications a
               JOIN subscriptions s ON s.application_id = a.id
               JOIN channels c ON c.id = s.channel_id WHERE lower(c.username) = lower(?)""",
            (username,),
        ).fetchone()
        if row is None:
            return
        if chat_id is None:
            raise SellerError("Адрес должен вести на публичный канал")
        if row["telegram_chat_id"] is None:
            conn.execute("UPDATE seller_applications SET telegram_chat_id = ? WHERE id = ?", (chat_id, row["id"]))
        elif row["telegram_chat_id"] != chat_id:
            raise SellerError("Telegram вернул другой канал для адреса")


def payments(application_id, actor_id=None, before=None, limit=9):
    db.ensure_db()
    with db.get_connection() as conn:
        _application(conn, application_id, actor_id)
        return list(conn.execute(
            """SELECT rowid AS id, reference, amount_kopecks, paid_on, months, expires_at
               FROM subscription_payments WHERE application_id = ? AND (? IS NULL OR rowid < ?)
               ORDER BY rowid DESC LIMIT ?""", (application_id, before, before, limit),
        ))


def pending_refreshes():
    db.ensure_db()
    with db.get_connection() as conn:
        return dict(conn.execute(
            """SELECT c.username, s.refresh_reference FROM subscriptions s
               JOIN channels c ON c.id = s.channel_id WHERE s.refresh_reference IS NOT NULL"""
        ))


def finish_refresh(username, reference):
    with db.get_connection() as conn:
        conn.execute(
            """UPDATE subscriptions SET refresh_reference = NULL WHERE refresh_reference = ?
               AND channel_id = (SELECT id FROM channels WHERE username = ?)""",
            (reference, username),
        )
