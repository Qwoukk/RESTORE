import os
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_DB = str(ROOT / "refit_test.db")
os.environ["DB_PATH"] = TEST_DB

import database as db  # noqa: E402

db.DB_PATH = TEST_DB

import bot  # noqa: E402
from extractor import extract_all, guess_category  # noqa: E402


def create_old_schema_with_posts():
    """База в старом формате (без колонки category) — как сейчас у refit.db."""
    conn = sqlite3.connect(TEST_DB)
    try:
        for table in ("posts", "notified", "users", "feedback", "channels", "favorites",
                      "events", "fsm_state", "catalog_seen"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute('''
            CREATE TABLE posts (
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
            )
        ''')
        rows = [
            ('g82store', 101, 'Синие джинсы Zara size M 3990 ₽', 'zara', 'M', 3990),
            ('holyblondes', 202, 'Белый топ Mango 2490 ₽', 'mango', 'S', 2490),
            ('unk1998', 303, 'Кроссовки Nike Air Max 42 размер 7000р', 'nike', '42', 7000),
            ('ovprjct', 404, 'Stone Island hoodie, size L, цена 15 000 ₽', 'stone island', 'L', 15000),
            ('antresolclo', 505, 'Сумка через плечо, 1500 руб', None, None, 1500),
            ('ovprjct', 606, 'Adidas Zip\n9/10 cond,Tag S\nSOLD,Включайте уведомления 🔔', 'adidas', 'S', None),
            ('godgavekudos', 707, 'Лонгслив «АГНЕЦ»\nXXL\n❗️ПРОДАНО❗️', None, 'XXL', None),
            ('boundlessnesscl', 808, '✖️', None, None, None),
            ('holyblondes', 909, 'с радостью сообщаю о анонсе нашего бота', None, None, None),
        ]
        for ch, mid, text, brand, size, price in rows:
            conn.execute(
                "INSERT INTO posts (channel_username, message_id, text, photo_id, brand, size_label, price, link)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ch, mid, text, None, brand, size, price, f"https://t.me/{ch}/{mid}"),
            )
        conn.execute("PRAGMA user_version = 0")  # старая база ещё не пересчитана
        conn.commit()
    finally:
        conn.close()
    db._initialized_for = None  # заставляем выполнить миграцию


class ExtractorTest(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(guess_category("Джинсы Levi's 501 W32"), "bottom")
        self.assertEqual(guess_category("Худи Stussy, размер M"), "top")
        self.assertEqual(guess_category("Кроссовки New Balance 990"), "shoes")
        self.assertEqual(guess_category("Nike Dunk Low 43 EU"), "shoes")
        self.assertEqual(guess_category("Рюкзак Carhartt"), "accessories")
        self.assertEqual(guess_category("Лот 15, пишите в лс"), "other")
        self.assertEqual(guess_category(""), "other")

    def test_fields(self):
        f = extract_all("Куртка The North Face\nРазмер: L\nЦена: 12 500 ₽")
        self.assertEqual(f["brand"], "the north face")
        self.assertEqual(f["size_label"], "L")
        self.assertEqual(f["price"], 12500)
        self.assertEqual(f["category"], "top")
        # "cos" не должен находиться внутри других слов
        self.assertIsNone(extract_all("cosmos print tee")["brand"])


class CatalogFromChannelsTest(unittest.TestCase):
    def setUp(self):
        create_old_schema_with_posts()
        bot.CATALOG_SEEN.clear()

    def test_catalog_uses_channel_posts(self):
        items = bot.get_catalog_posts_from_db('bottom', limit=5)
        self.assertGreater(len(items), 0)
        self.assertTrue(any(item['source_channel'] == 'g82store' for item in items))
        self.assertTrue(all(item['link'].startswith('https://t.me/') for item in items))

    def test_every_category_gets_posts(self):
        counts = db.count_posts_by_category()
        self.assertEqual(counts.get("bottom"), 1)
        self.assertEqual(counts.get("top"), 2)
        self.assertEqual(counts.get("shoes"), 1)
        self.assertEqual(counts.get("accessories"), 1)

    def test_batches_do_not_repeat(self):
        first = bot.get_catalog_batch(1, "top", count=1)
        second = bot.get_catalog_batch(1, "top", count=1)
        self.assertNotEqual(first[0]["post_id"], second[0]["post_id"])


class CatalogHandlersTest(unittest.IsolatedAsyncioTestCase):
    """Нажатие на категорию должно отвечать на callback и присылать карточки — без FSM-состояния."""

    def setUp(self):
        create_old_schema_with_posts()
        bot.CATALOG_SEEN.clear()

    async def test_category_button_without_state(self):
        sent, answered = [], []

        class FakeMessage:
            async def answer(self, text, **kw):
                sent.append(text)

            async def answer_photo(self, photo, caption=None, **kw):
                sent.append(caption)

        class FakeUser:
            id = 777

        class FakeCallback:
            data = "catalog:cat:shoes"
            from_user = FakeUser()
            message = FakeMessage()

            async def answer(self, *a, **kw):
                answered.append(True)

        await bot.process_catalog_category(FakeCallback())
        self.assertTrue(answered)
        self.assertTrue(any("Nike" in s for s in sent), sent)


class SoldAndConditionTest(unittest.TestCase):
    def setUp(self):
        create_old_schema_with_posts()
        bot.CATALOG_SEEN.clear()

    def test_sold_and_service_posts_hidden(self):
        links = {item["link"] for item in bot.get_catalog_posts_from_db(limit=100)}
        self.assertIn("https://t.me/ovprjct/404", links)          # в продаже
        self.assertNotIn("https://t.me/ovprjct/606", links)       # SOLD
        self.assertNotIn("https://t.me/godgavekudos/707", links)  # ❗️ПРОДАНО❗️
        self.assertNotIn("https://t.me/boundlessnesscl/808", links)  # просто «✖️»
        self.assertNotIn("https://t.me/holyblondes/909", links)   # анонс, не товар

    def test_edit_to_sold_removes_from_catalog(self):
        text = "Stussy Zip-Hoodie\n9/10 cond,Tag M\n105BYN/3000RUB"
        post_id, is_new = db.save_post("ovprjct", 1000, text, None, "https://t.me/ovprjct/1000", extract_all(text))
        self.assertTrue(is_new)
        self.assertIn(post_id, [i["post_id"] for i in bot.get_catalog_posts_from_db("top", limit=100)])

        edited = "Stussy Zip-Hoodie\n9/10 cond,Tag M\nSOLD,Включайте уведомления 🔔"
        same_id, is_new = db.save_post("ovprjct", 1000, edited, None, "https://t.me/ovprjct/1000", extract_all(edited))
        self.assertEqual(same_id, post_id)
        self.assertFalse(is_new)
        self.assertNotIn(post_id, [i["post_id"] for i in bot.get_catalog_posts_from_db("top", limit=100)])

    def test_deleted_posts_hidden(self):
        db.mark_posts_deleted("g82store", [101])
        self.assertEqual(bot.get_catalog_posts_from_db("bottom", limit=100), [])

    def test_condition_in_card(self):
        text = "GUESS T-Shirt\n\ncond:great\n2000₽"
        db.save_post("pahanywear", 50, text, None, "https://t.me/pahanywear/50", extract_all(text))
        item = next(i for i in bot.get_catalog_posts_from_db("top", limit=100) if i["source_channel"] == "pahanywear")
        self.assertIn("great", item["condition"])
        self.assertIn("8–9/10", item["condition"])


class FavoritesTest(unittest.TestCase):
    def setUp(self):
        create_old_schema_with_posts()

    def test_add_list_remove(self):
        post = bot.get_catalog_posts_from_db("bottom", limit=1)[0]
        db.add_favorite(42, post["post_id"])
        db.add_favorite(42, post["post_id"])  # повторное добавление не дублирует
        self.assertEqual(db.count_favorites(42), 1)
        self.assertTrue(db.is_favorite(42, post["post_id"]))
        self.assertEqual(db.get_favorites(42)[0]["id"], post["post_id"])
        self.assertEqual(db.count_favorites(43), 0)  # у другого пользователя пусто

        # проданная вещь остаётся в избранном (с пометкой), но пропадает из каталога
        db.mark_posts_deleted("g82store", [101])
        self.assertEqual(db.get_favorites(42)[0]["status"], "deleted")

        db.remove_favorite(42, post["post_id"])
        self.assertEqual(db.count_favorites(42), 0)

    def test_card_keyboard(self):
        item = {"post_id": 7, "link": "https://t.me/ovprjct/404"}
        kb = bot.build_item_keyboard(item, is_fav=False)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "fav:add:7")
        # «К продавцу» — кнопка бота: переход считается в статистике, бот присылает ссылку
        self.assertEqual(kb.inline_keyboard[0][1].callback_data, "go:7:c")
        kb = bot.build_item_keyboard(item, is_fav=True)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "fav:del:7")


class StopCatalogTest(unittest.IsolatedAsyncioTestCase):
    """Если пользователь ушёл из каталога, начатая выдача карточек останавливается."""

    def setUp(self):
        create_old_schema_with_posts()
        bot.CATALOG_SEEN.clear()

    async def test_leaving_catalog_stops_cards(self):
        sent = []

        class FakeMessage:
            async def answer(self, text, **kw):
                sent.append(text)
                bot.stop_catalog(777)  # пользователь нажал «Профиль» после первой карточки

            async def answer_photo(self, photo, caption=None, **kw):
                sent.append(caption)

        class FakeUser:
            id = 777

        class FakeCallback:
            from_user = FakeUser()
            message = FakeMessage()

        await bot.show_catalog_batch(FakeCallback(), "top")
        self.assertEqual(len(sent), 1)  # вторая карточка и «показать ещё» не отправлены
        self.assertEqual(len(bot.CATALOG_SEEN[777]["top"]), 1)  # непоказанное вернётся в следующую выдачу


class ConditionExtractorTest(unittest.TestCase):
    def check(self, text, condition, score=None):
        from extractor import extract_condition
        result = extract_condition(text)
        self.assertEqual(result["condition"], condition, text)
        self.assertEqual(result["score"], score, text)

    def test_formats(self):
        self.check("Adidas Zip\n9/10 cond,Tag S", "excellent", 9.0)
        self.check("Куртка\nсостояние 8,5/10", "great", 8.5)
        self.check("cond excellent", "excellent")
        self.check("-cond ~good", "good")
        self.check("cond:great", "great")
        self.check("📊 perfect/ideal", "perfect")
        self.check("📊 above mid", "above_mid")
        self.check("📊 mid/average", "mid")
        self.check("📊 bad", "bad")
        self.check("📊 on photos", "on_photos")
        self.check("состояние:Отличное", "excellent")
        self.check("Джинсы\nсостояние: \n3000₽", "unknown")
        self.check("Худи good price 3000₽", None)

    def test_sold_markers(self):
        from extractor import is_sold
        for text in ["SOLD", "❗️ПРОДАНО❗️", "кто-то забрал быстрее тебя", "кто-то успел купить быстрее тебя",
                     "не активно , включайте уведомления", "Не актуально,больше вещей тут"]:
            self.assertTrue(is_sold("Худи\n" + text), text)
        self.assertFalse(is_sold("ВАЖНО\nпродажа личного гардероба\nбронь платная"))
        # в подборке ещё есть позиции в продаже
        self.assertFalse(is_sold("1. M 2000₽\n2. Продано\n3. L 2500₽"))


if __name__ == '__main__':
    unittest.main()
