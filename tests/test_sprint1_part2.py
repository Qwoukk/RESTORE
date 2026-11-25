"""Тесты задач спринта 1: S1-10 … S1-15 и отправка карточек без фото."""
import asyncio
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_DB = str(ROOT / "refit_test.db")
os.environ["DB_PATH"] = TEST_DB

import database as db  # noqa: E402

db.DB_PATH = TEST_DB

import bot  # noqa: E402
import stats  # noqa: E402
from extractor import extract_all  # noqa: E402


def fresh_db():
    if os.path.exists(TEST_DB):
        conn = sqlite3.connect(TEST_DB)
        for table in ("posts", "notified", "users", "feedback", "channels", "favorites",
                      "events", "fsm_state", "catalog_seen"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()
    db._initialized_for = None
    db.init_db()
    bot.CATALOG_SEEN.clear()


def add_post(channel, mid, text):
    return db.save_post(channel, mid, text, None, f"https://t.me/{channel}/{mid}", extract_all(text))[0]


class FakeUser:
    def __init__(self, uid):
        self.id = uid


class FakeMessage:
    def __init__(self, uid=1, text=None, markup=None):
        self.from_user = FakeUser(uid)
        self.text = text
        self.reply_markup = markup
        self.sent = []          # (text, kwargs)
        self.edited_markup = None
        self.edited_text = None

    async def answer(self, text, **kw):
        self.sent.append((text, kw))

    async def answer_photo(self, *a, **kw):  # не должно вызываться
        raise AssertionError("фото больше не загружаем")

    async def edit_reply_markup(self, reply_markup=None):
        self.edited_markup = reply_markup
        self.reply_markup = reply_markup

    async def edit_text(self, text, reply_markup=None, **kw):
        self.edited_text = text
        self.reply_markup = reply_markup


class FakeCallback:
    def __init__(self, uid, data, message=None):
        self.from_user = FakeUser(uid)
        self.data = data
        self.message = message or FakeMessage(uid)
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append(text)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


# ---------- Карточки без фото ----------
class NoPhotoTest(unittest.IsolatedAsyncioTestCase):
    async def test_card_is_text_with_link_preview(self):
        fresh_db()
        pid = add_post("shop", 1, "Худи Stussy, размер M, 5000₽")
        item = bot.build_catalog_item_from_db_row(db.get_post(pid))
        msg = FakeMessage()
        started = time.monotonic()
        await bot.send_catalog_card(msg, item, is_fav=False, user_id=5)
        self.assertLess(time.monotonic() - started, 1)
        text, kw = msg.sent[0]
        self.assertIn("https://t.me/shop/1", text)
        self.assertEqual(kw["link_preview_options"].url, "https://t.me/shop/1")


# ---------- S1-10: обратная связь по посадке ----------
class FeedbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_db()
        self.pid = add_post("shop", 1, "Худи Stussy, размер M, 5000₽")

    async def test_one_review_per_user_post_and_marked(self):
        markup = bot.build_notification_keyboard(self.pid, "https://t.me/shop/1")
        msg = FakeMessage(7, markup=markup)
        await bot.process_feedback(FakeCallback(7, f"feedback:{self.pid}:small", msg))
        cb = FakeCallback(7, f"feedback:{self.pid}:fits", msg)
        await bot.process_feedback(cb)
        with db.get_connection() as conn:
            rows = conn.execute("SELECT verdict FROM feedback WHERE user_telegram_id = 7").fetchall()
        self.assertEqual([r["verdict"] for r in rows], ["fits"])   # изменили, а не добавили
        self.assertIn("Изменили отзыв", cb.answers[0])
        texts = [b.text for b in buttons(msg.edited_markup)]
        self.assertIn("✅ Подошло", texts)
        self.assertIn("Мало", texts)
        self.assertIn("⭐ В избранное", texts)                       # остальные кнопки на месте

    async def test_feedback_buttons_in_favorites(self):
        db.add_favorite(7, self.pid)
        db.save_feedback(7, self.pid, "stussy", "M", "big")
        msg = FakeMessage(7)
        await bot.show_favorites(msg, 7)
        card_markup = msg.sent[1][1]["reply_markup"]
        self.assertIn("✅ Велико", [b.text for b in buttons(card_markup)])

    def test_old_duplicates_collapsed(self):
        db.init_db()  # повторная миграция не падает на уникальном индексе
        db.save_feedback(8, self.pid, None, None, "small")
        db.save_feedback(8, self.pid, None, None, "big")
        self.assertEqual(db.get_feedback(8, self.pid), "big")


# ---------- S1-11: настройка уведомлений ----------
class NotifySettingsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_db()
        for uid in (1, 2):
            db.upsert_user_field(uid, gender="female", chest_cm=88, hips_cm=96, foot_size=38, brands="stussy")

    async def notify(self, mid, text):
        import listener
        fields = extract_all(text)
        pid, _ = db.save_post("shop", mid, text, None, f"https://t.me/shop/{mid}", fields)
        fake = FakeBot()
        await listener.notify_matching_users(fake, pid, "shop", mid, text, fields)
        return [c for c, _, _ in fake.sent]

    async def test_disabled_user_gets_nothing(self):
        await bot.process_notify(FakeCallback(2, "notify:off"))
        self.assertEqual(await self.notify(1, "Худи Stussy, размер S, 5000₽"), [1])

    async def test_daily_limit(self):
        await bot.process_notify(FakeCallback(2, "notify:limit:1"))
        self.assertEqual(await self.notify(1, "Худи Stussy, размер S, 5000₽"), [1, 2])
        self.assertEqual(await self.notify(2, "Футболка Stussy, размер S, 2000₽"), [1])  # у 2 лимит 1 в день
        self.assertEqual(db.count_notified_today(2), 1)

    async def test_notify_command_shows_status(self):
        msg = FakeMessage(1)

        class State:
            async def clear(self):
                pass
        await bot.cmd_notify(msg, State())
        text, kw = msg.sent[0]
        self.assertIn("включены, не больше 10 в день", text)
        self.assertIn("🔕 Выключить уведомления", [b.text for b in buttons(kw["reply_markup"])])
        self.assertIn("Уведомления: включены", bot.build_profile_text(db.get_user(1)))


# ---------- S1-12: каналы из таблицы, админ-команды ----------
class AdminChannelsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_db()
        os.environ["ADMIN_IDS"] = "100, 101"
        db.seed_channels(["shop", "other"])

    def tearDown(self):
        os.environ.pop("ADMIN_IDS", None)

    def test_normalize_channel(self):
        self.assertEqual(db.normalize_channel("@my_shop"), "my_shop")
        self.assertEqual(db.normalize_channel("https://t.me/my_shop/123"), "my_shop")
        self.assertEqual(db.normalize_channel("t.me/my_shop"), "my_shop")
        self.assertIsNone(db.normalize_channel("плохо"))
        self.assertIsNone(db.normalize_channel(""))

    async def test_non_admin_cannot_use(self):
        msg = FakeMessage(5, "/addchannel newshop")
        await bot.cmd_addchannel(msg)
        self.assertIn("Неизвестная команда", msg.sent[0][0])
        self.assertNotIn("newshop", db.get_channels())
        msg = FakeMessage(5, "/stats")
        await bot.cmd_stats(msg)
        self.assertIn("Неизвестная команда", msg.sent[0][0])

    async def test_add_list_remove(self):
        msg = FakeMessage(100, "/addchannel https://t.me/newshop")
        await bot.cmd_addchannel(msg)
        self.assertIn("newshop", db.get_channels())
        add_post("shop", 1, "Худи Stussy, размер M, 5000₽")
        msg = FakeMessage(100, "/channels")
        await bot.cmd_channels(msg)
        self.assertIn("@shop: 1 / 1", msg.sent[0][0])
        await bot.cmd_delchannel(FakeMessage(100, "/delchannel shop"))
        self.assertNotIn("shop", db.get_channels())
        self.assertEqual(bot.get_catalog_posts_from_db("top", limit=10), [])  # посты канала скрыты
        await bot.cmd_addchannel(FakeMessage(100, "/addchannel shop"))
        self.assertEqual(len(bot.get_catalog_posts_from_db("top", limit=10)), 1)

    async def test_listener_picks_up_new_channel_without_restart(self):
        import listener

        class Entity:
            def __init__(self, i, name):
                self.id, self.username = i, name

        class FakeClient:
            async def get_entity(self, name):
                if name == "missing":
                    raise ValueError("No user has \"missing\" as username")
                return Entity(abs(hash(name)) % 10**6, name)

            async def iter_messages(self, entity, limit):
                return
                yield  # пустая история

        channels, entity_ids, fake = {}, {}, FakeBot()
        await listener.reload_channels(FakeClient(), fake, channels, entity_ids, once=True)
        self.assertEqual(set(channels), {"shop", "other"})

        db.add_channel("newshop")
        db.add_channel("missing")
        db.remove_channel("other")
        listener.CHANNEL_RELOAD_SEC = 0.01
        task = asyncio.create_task(listener.reload_channels(FakeClient(), fake, channels, entity_ids))
        await asyncio.sleep(0.1)
        task.cancel()
        self.assertEqual(set(channels), {"shop", "newshop"})
        alerts = [t for _, t, _ in fake.sent]
        self.assertTrue(any("@newshop подключён" in t for t in alerts), alerts)
        self.assertEqual(sum("@missing не найден" in t for t in alerts) // 2, 1)  # одно сообщение на админа ×2
        info = {c["username"]: c for c in db.get_channels_info()}
        self.assertTrue(info["missing"]["last_error"])


# ---------- S1-13: /stats и сообщение при падении слушателя ----------
class StatsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fresh_db()
        os.environ["ADMIN_IDS"] = "100"
        db.seed_channels(["shop"])
        add_post("shop", 1, "Худи Stussy, размер M, 5000₽")
        add_post("shop", 2, "Худи без бренда, 5000₽")
        db.upsert_user_field(1, brands="stussy")
        db.mark_notified(1, 1)
        db.log_event(1, "notify", 1, "notification")
        db.log_event(1, "click", 1, "notification")
        db.save_feedback(1, 1, "stussy", "M", "small")

    def tearDown(self):
        os.environ.pop("ADMIN_IDS", None)

    async def test_stats_command_fast_and_complete(self):
        msg = FakeMessage(100, "/stats")
        started = time.monotonic()
        await bot.cmd_stats(msg)
        self.assertLess(time.monotonic() - started, 2)
        text = msg.sent[0][0]
        for needle in ["Пользователи: 1", "Товаров в каталоге: 2", "Бренд распознан: 1 (50%)",
                       "@shop: 2 / 1", "Конверсия «уведомление → переход»: 1 из 1 (100%)",
                       "мало 1", "Слушатель каналов"]:
            self.assertIn(needle, text)

    async def test_watchdog_alerts_admin_once(self):
        import listener

        class DownClient:
            connected = False

            def is_connected(self):
                return self.connected

        client, fake = DownClient(), FakeBot()
        listener.LISTENER_ALERT_SEC = 0
        task = asyncio.create_task(listener.connection_watchdog(client, fake, check_sec=0.01))
        await asyncio.sleep(0.05)
        client.connected = True
        await asyncio.sleep(0.05)
        task.cancel()
        texts = [t for _, t, _ in fake.sent]
        self.assertEqual(sum("не на связи" in t for t in texts), 1)
        self.assertEqual(sum("снова на связи" in t for t in texts), 1)
        self.assertTrue(stats.LISTENER_STATUS["connected"])


# ---------- S1-14: события ----------
class EventsTest(unittest.IsolatedAsyncioTestCase):
    async def test_events_logged(self):
        fresh_db()
        pid = add_post("shop", 1, "Худи Stussy, размер M, 5000₽")
        item = bot.build_catalog_item_from_db_row(db.get_post(pid))
        await bot.send_catalog_card(FakeMessage(3), item, is_fav=False, user_id=3, source="catalog")
        cb = FakeCallback(3, f"go:{pid}:c")
        await bot.process_go_to_seller(cb)
        self.assertIn("https://t.me/shop/1", cb.message.sent[0][0])
        await bot.toggle_favorite(FakeCallback(3, f"fav:add:{pid}"))
        await bot.process_feedback(FakeCallback(3, f"feedback:{pid}:fits"))
        with db.get_connection() as conn:
            events = [(r["event"], r["source"]) for r in conn.execute("SELECT event, source FROM events ORDER BY id")]
        self.assertEqual(events, [("card_view", "catalog"), ("click", "catalog"), ("fav_add", None), ("feedback", None)])


# ---------- S1-15: состояние в SQLite ----------
class PersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_registration_survives_restart(self):
        fresh_db()
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from fsm_storage import SQLiteStorage

        key = StorageKey(bot_id=1, chat_id=55, user_id=55)
        state = FSMContext(SQLiteStorage(), key)
        await state.set_state(bot.Registration.hips)
        await state.update_data(gender="female", age=21, height_cm=168, chest_cm=88)

        restarted = FSMContext(SQLiteStorage(), key)   # новый процесс — новое хранилище
        self.assertEqual(await restarted.get_state(), bot.Registration.hips.state)
        self.assertEqual((await restarted.get_data())["chest_cm"], 88)
        await restarted.clear()
        self.assertIsNone(await FSMContext(SQLiteStorage(), key).get_state())

    def test_catalog_seen_survives_restart(self):
        fresh_db()
        for i in range(4):
            add_post("shop", i, f"Худи Stussy {i}, размер M, 5000₽")
        first = {i["post_id"] for i in bot.get_catalog_batch(9, "top", count=2)}
        bot.CATALOG_SEEN.clear()                        # перезапуск
        second = {i["post_id"] for i in bot.get_catalog_batch(9, "top", count=2)}
        self.assertFalse(first & second)


if __name__ == "__main__":
    unittest.main()


# ---------- Прокси и падение подключения ----------
class ProxyTest(unittest.IsolatedAsyncioTestCase):
    def test_proxy_url_normalized(self):
        self.assertEqual(bot.normalize_proxy_url("127.0.0.1:10809", "T1"), "http://127.0.0.1:10809")
        self.assertEqual(bot.normalize_proxy_url("socks5://127.0.0.1:10808", "T2"), "socks5://127.0.0.1:10808")
        self.assertIsNone(bot.normalize_proxy_url("http://", "T3"))          # раньше давало http://None:None
        self.assertIsNone(bot.normalize_proxy_url("127.0.0.1", "T4"))        # без порта

    async def test_proxy_error_does_not_crash(self):
        import listener

        class ProxyError(Exception):
            pass

        class BrokenClient:
            async def connect(self):
                raise ProxyError("Can not connect to proxy None:None")

            async def disconnect(self):
                pass

        with self.assertRaises(ConnectionError):  # main.py ловит ConnectionError и запускает бота без каналов
            await listener.start_client(BrokenClient(), connect_timeout=1)


class MTProxyTest(unittest.TestCase):
    def setUp(self):
        for k in ("MTPROXY", "PROXY_URL", "HTTP_PROXY", "HTTPS_PROXY", "SOCKS5_PROXY"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.setUp()

    def test_base64_secret_and_ee_skipped(self):
        import listener
        os.environ["MTPROXY"] = ("telega.proxynet.tech:443:eecbfffe3110f43cc4c15de80f8474fabe64726976652e676f6f676c652e636f6d;"
                                 " pesar.nanaz.co.uk:8443:EERighJJvXrFGRMCIMJdCQ,   ")
        self.assertEqual(listener.parse_mtproxy(), ("pesar.nanaz.co.uk", 8443, "104462821249bd7ac519130220c25d09"))

    def test_mtproxy_in_proxy_url(self):
        import listener
        os.environ["PROXY_URL"] = "pesar.nanaz.co.uk:8443:104462821249bd7ac519130220c25d09"
        self.assertIsNone(bot.get_proxy_url())           # для Bot API это не прокси
        self.assertEqual(listener.parse_mtproxy()[0], "pesar.nanaz.co.uk")

    def test_tme_link(self):
        import listener
        os.environ["MTPROXY"] = "https://t.me/proxy?server=pesar.nanaz.co.uk&port=8443&secret=EERighJJvXrFGRMCIMJdCQ"
        self.assertEqual(listener.parse_mtproxy()[1], 8443)
