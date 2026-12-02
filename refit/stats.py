"""
Метрики для команды /stats.

Все цифры считаются запросами к базе данных: users, posts, notified, feedback, events.
"""

import time
from datetime import UTC, date, datetime, timedelta

from refit.storage import database as db

# Состояние слушателя каналов: обновляет listener.py, читают /stats и алерты
LISTENER_STATUS = {
    "connected": False,
    "since": None,  # time.time() последней смены состояния
    "last_post_at": None,  # time.time() последнего нового поста
    "channels": 0,
}


def set_listener_connected(connected: bool, channels: int | None = None) -> bool:
    """Возвращает True, если состояние поменялось (нужно сообщить админу)."""
    changed = LISTENER_STATUS["connected"] != connected or LISTENER_STATUS["since"] is None
    if changed:
        LISTENER_STATUS["connected"] = connected
        LISTENER_STATUS["since"] = time.time()
    if channels is not None:
        LISTENER_STATUS["channels"] = channels
    return changed


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "—"


def _since_clause(column: str, days: int | None) -> str:
    if not days:
        return ""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    return f" AND {column} >= '{cutoff:%Y-%m-%d %H:%M:%S}'"


def collect_stats(days: int | None = None) -> dict:
    """days — только за последние N дней (для пилота); None — за всё время."""
    db.ensure_db()
    s: dict = {}
    with db.get_connection() as conn:

        def q(sql, *args):
            return conn.execute(f"SELECT ({sql}) AS total", args).fetchone()["total"] or 0

        s["users_total"] = q("SELECT COUNT(*) FROM users")
        s["users_profile"] = q(
            "SELECT COUNT(*) FROM users WHERE brands IS NOT NULL AND brands != ''"
        )
        s["users_notify_on"] = q(
            "SELECT COUNT(*) FROM users WHERE brands IS NOT NULL AND COALESCE(notify_enabled, 1) = 1"
        )
        s["users_new"] = q(
            "SELECT COUNT(*) FROM users WHERE 1=1" + _since_clause("created_at", days)
        )

        avail = f"FROM posts WHERE {db.CATALOG_FILTER}"
        s["posts_available"] = q(f"SELECT COUNT(*) {avail}")
        s["posts_brand"] = q(f"SELECT COUNT(*) {avail} AND brand IS NOT NULL")
        s["posts_size_label"] = q(f"SELECT COUNT(*) {avail} AND size_label IS NOT NULL")
        s["posts_size_any"] = q(
            f"SELECT COUNT(*) {avail} AND (size_label IS NOT NULL OR measurements IS NOT NULL)"
        )
        s["posts_structured"] = q(f"SELECT COUNT(*) {avail} AND is_structured = 1")
        s["posts_new"] = q(
            "SELECT COUNT(*) FROM posts WHERE 1=1" + _since_clause("created_at", days)
        )

        s["channels"] = [
            dict(r)
            for r in conn.execute(
                """
            SELECT c.username, c.is_active, c.last_error,
                   SUM(CASE WHEN COALESCE(p.status, 'available') = 'available'
                             AND COALESCE(p.is_product, 1) = 1 AND p.id IS NOT NULL THEN 1 ELSE 0 END) AS available,
                   SUM(CASE WHEN p.brand IS NOT NULL AND COALESCE(p.status, 'available') = 'available'
                             AND COALESCE(p.is_product, 1) = 1 THEN 1 ELSE 0 END) AS with_brand,
                   SUM(CASE WHEN p.is_structured = 1 AND COALESCE(p.status, 'available') = 'available'
                             AND COALESCE(p.is_product, 1) = 1 THEN 1 ELSE 0 END) AS structured
            FROM channels c LEFT JOIN posts p ON lower(p.channel_username) = lower(c.username)
            GROUP BY c.id ORDER BY c.is_active DESC, available DESC
            """
            ).fetchall()
        ]

        s["notified_total"] = q(
            "SELECT COUNT(*) FROM notified WHERE 1=1" + _since_clause("notified_at", days)
        )
        s["notified_today"] = q(
            "SELECT COUNT(*) FROM notified WHERE notified_at >= ?", date.today().isoformat()
        )
        s["notified_users"] = q(
            "SELECT COUNT(DISTINCT user_telegram_id) FROM notified WHERE 1=1"
            + _since_clause("notified_at", days)
        )

        s["feedback"] = {
            r["verdict"]: r["n"]
            for r in conn.execute(
                "SELECT verdict, COUNT(*) AS n FROM feedback WHERE 1=1"
                + _since_clause("created_at", days)
                + " GROUP BY verdict"
            ).fetchall()
        }

        ev = _since_clause("created_at", days)
        s["events"] = {
            r["event"]: r["n"]
            for r in conn.execute(
                "SELECT event, COUNT(*) AS n FROM events WHERE 1=1" + ev + " GROUP BY event"
            ).fetchall()
        }
        s["active_users"] = q("SELECT COUNT(DISTINCT user_telegram_id) FROM events WHERE 1=1" + ev)
        # Конверсия «уведомление → переход»: уведомления, по которым нажали «К продавцу»
        s["notify_clicked"] = q(
            "SELECT COUNT(*) FROM (SELECT DISTINCT user_telegram_id, post_id FROM events "
            "WHERE event = 'click' AND source = 'notification'" + ev + ") AS clicks"
        )
        s["notify_sent_events"] = q("SELECT COUNT(*) FROM events WHERE event = 'notify'" + ev)
        s["catalog_clicked"] = q(
            "SELECT COUNT(*) FROM (SELECT DISTINCT user_telegram_id, post_id FROM events "
            "WHERE event = 'click' AND source IN ('catalog', 'favorites')" + ev + ") AS clicks"
        )
        s["card_views"] = s["events"].get("card_view", 0)

        s["top_brands"] = [
            (r["brand"], r["n"])
            for r in conn.execute(
                f"SELECT brand, COUNT(*) AS n {avail} AND brand IS NOT NULL GROUP BY brand ORDER BY n DESC LIMIT 5"
            )
        ]
        s["fav_brands"] = [
            (r["brand"], r["n"])
            for r in conn.execute(
                "SELECT p.brand, COUNT(*) AS n FROM favorites f JOIN posts p ON p.id = f.post_id "
                "WHERE p.brand IS NOT NULL GROUP BY p.brand ORDER BY n DESC LIMIT 5"
            )
        ]
    s["days"] = days
    return s


def _ago(ts: float | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


def format_stats(s: dict) -> str:
    """Текст для /stats (обычный текст, без разметки)."""
    st = LISTENER_STATUS
    listener = ("🟢 подключён" if st["connected"] else "🔴 нет связи") + f" с {_ago(st['since'])}"
    fb = s["feedback"]
    fb_total = sum(fb.values())
    notify_conv = _pct(s["notify_clicked"], s["notified_total"])
    lines = [
        "📊 Статистика ReConsultant",
        "",
        f"Слушатель каналов: {listener}; последний новый пост: {_ago(st['last_post_at'])}",
        "",
        f"👥 Пользователи: {s['users_total']}, с профилем {s['users_profile']}, "
        f"уведомления включены у {s['users_notify_on']}",
        f"Активных (были действия): {s['active_users']}",
        "",
        f"🧾 Товаров в каталоге: {s['posts_available']}",
        f"Бренд распознан: {s['posts_brand']} ({_pct(s['posts_brand'], s['posts_available'])})",
        f"Размер (бирка или замеры): {s['posts_size_any']} ({_pct(s['posts_size_any'], s['posts_available'])}), "
        f"только бирка: {_pct(s['posts_size_label'], s['posts_available'])}",
        f"Участвуют в рассылке: {s['posts_structured']} ({_pct(s['posts_structured'], s['posts_available'])})",
        "",
        "📡 Каналы (в продаже / с брендом):",
    ]
    for ch in s["channels"]:
        mark = "" if ch["is_active"] else " — выключен"
        err = f" ⚠️ {ch['last_error']}" if ch.get("last_error") else ""
        lines.append(
            f"  @{ch['username']}: {ch['available'] or 0} / {ch['with_brand'] or 0}{mark}{err}"
        )
    lines += [
        "",
        f"🔔 Уведомлений: всего {s['notified_total']}, сегодня {s['notified_today']}, "
        f"получали {s['notified_users']} чел.",
        f"Конверсия «уведомление → переход»: {s['notify_clicked']} из {s['notified_total']} ({notify_conv})",
        f"Карточек показано: {s['card_views']}, переходов к продавцу из каталога: {s['catalog_clicked']}",
        f"Добавлений в избранное: {s['events'].get('fav_add', 0)}",
        "",
        f"📏 Отзывы по посадке: {fb_total} — подошло {fb.get('fits', 0)}, "
        f"мало {fb.get('small', 0)}, велико {fb.get('big', 0)}",
    ]
    return "\n".join(lines)
