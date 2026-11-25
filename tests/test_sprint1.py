"""Тесты задач спринта 1: S1-01 … S1-09."""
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
from brands import display_brand, normalize_brand, parse_brands  # noqa: E402
from extractor import extract_all  # noqa: E402
from matching import is_structured, match_reason, matches  # noqa: E402
from sizing import FITS, NO_FIT, NO_PROFILE, UNKNOWN, fit_label, fit_verdict, parse_post_size, profile_sizes  # noqa: E402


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


def user(gender="female", chest=88, hips=96, foot=38, brands="", categories="", **extra):
    return {"telegram_id": extra.get("telegram_id", 1), "gender": gender, "chest_cm": chest, "hips_cm": hips,
            "foot_size": foot, "brands": brands, "categories": categories, "height_cm": 168, "age": 21}


# ---------- S1-03: бренды по словарю ----------
class BrandsTest(unittest.TestCase):
    def test_levis_variants_are_one_brand(self):
        for raw in ["левис", "Levis", "levi's", "LEVI’S", "Levi`s"]:
            self.assertEqual(normalize_brand(raw)[0], "levi's", raw)

    def test_typo_and_russian(self):
        self.assertEqual(normalize_brand("Stne Island"), ("stone island", "typo"))
        self.assertEqual(normalize_brand("адидас"), ("adidas", "russian"))
        self.assertEqual(normalize_brand("rick owen’s")[0], "rick owens")

    def test_unknown_brand_kept_with_warning(self):
        parsed = parse_brands("Zara, MyLocalBrand, zara")
        self.assertEqual(parsed["brands"], ["zara", "mylocalbrand"])  # без дублей
        self.assertEqual(parsed["unknown"], ["MyLocalBrand"])

    def test_short_words_not_autocorrected(self):
        self.assertEqual(normalize_brand("lea"), ("lea", "unknown"))

    def test_post_and_profile_use_same_name(self):
        self.assertEqual(extract_all("Джинсы Levis 501, size 32, 3000₽")["brand"], "levi's")
        self.assertEqual(extract_all("Худи Stüssy M 5000₽")["brand"], "stussy")
        self.assertEqual(display_brand("levi's"), "Levi's")

    def test_existing_profiles_normalized_on_start(self):
        fresh_db()
        db.upsert_user_field(5, brands="rick owen’s, Levis, balenciaga")
        db._initialized_for = None
        db.init_db()
        self.assertEqual(db.get_user(5)["brands"], "rick owens, levi's, balenciaga")


# ---------- S1-05: размеры по замерам ----------
class SizingTest(unittest.TestCase):
    # (пол, грудь, бёдра) → (буквы верха, буквы низа)
    # Буквы — по коду EN 13402-3 (женщины S = 82–90, M = 90–98; мужчины S = 86–94, M = 94–102)
    PROFILES = [
        ("female", 84, 92, ["S"], ["S"]),
        ("female", 88, 96, ["S"], ["S"]),
        ("female", 90, 98, ["S", "M"], ["S", "M"]),   # граница S/M
        ("female", 92, 100, ["M"], ["M"]),
        ("female", 100, 108, ["L"], ["L"]),
        ("female", 76, 84, ["XS"], ["XS"]),
        ("male", 92, 98, ["S"], ["S"]),
        ("male", 96, 102, ["M"], ["M"]),
        ("male", 101, 106, ["M", "L"], ["M"]),
        ("male", 120, 125, ["XXL"], ["XL", "XXL"]),
    ]

    def test_chest_86_is_s_ru_42_44(self):
        s = profile_sizes({"gender": "female", "chest_cm": 86})["top"]
        self.assertEqual(s["letters"], ["S"])
        self.assertEqual(s["ru"], [42, 44])
        self.assertEqual(s["eu"], [36, 38])
        self.assertEqual(s["letters_wide"], ["XS", "S", "M"])   # в зависимости от бренда
        u = user(chest=86)
        self.assertEqual(fit_verdict(u, "XS", "top"), FITS)
        self.assertIn("у части брендов", fit_label(u, "XS", "top"))
        self.assertEqual(fit_verdict(u, "L", "top"), NO_FIT)

    def test_ten_profiles(self):
        for gender, chest, hips, top, bottom in self.PROFILES:
            sizes = profile_sizes({"gender": gender, "chest_cm": chest, "hips_cm": hips})
            self.assertEqual(sizes["top"]["letters"], top, (gender, chest))
            self.assertEqual(sizes["bottom"]["letters"], bottom, (gender, hips))

    def test_ru_eu_w(self):
        f = profile_sizes({"gender": "female", "chest_cm": 88, "hips_cm": 96, "foot_size": 38})
        self.assertEqual((f["top"]["ru"], f["top"]["eu"]), ([44], [38]))
        self.assertEqual(f["bottom"]["w"], [26, 27])
        self.assertEqual(f["shoes"], {"ru": 38.0, "eu": 39.0})
        m = profile_sizes({"gender": "male", "chest_cm": 96, "hips_cm": 102})
        self.assertEqual((m["top"]["ru"], m["top"]["eu"]), ([48], [48]))   # мужской EU = RU

    def test_parse_post_size(self):
        self.assertEqual(parse_post_size("S/M"), {"kind": "letters", "values": ["S", "M"]})
        self.assertEqual(parse_post_size("XS-M")["values"], ["XS", "S", "M"])
        self.assertEqual(parse_post_size("2XL")["values"], ["XXL"])
        self.assertEqual(parse_post_size("O/S"), {"kind": "onesize"})
        self.assertEqual(parse_post_size("ONE SIZE"), {"kind": "onesize"})
        self.assertEqual(parse_post_size("37.5"), {"kind": "number", "value": 37.5})
        self.assertIsNone(parse_post_size(None))

    def test_verdicts(self):
        u = user()  # женский S, низ S, нога 38
        self.assertEqual(fit_verdict(u, "S/M", "top"), FITS)
        self.assertEqual(fit_verdict(u, "L", "top"), NO_FIT)
        self.assertEqual(fit_verdict(u, "44", "top"), FITS)      # RU
        self.assertEqual(fit_verdict(u, "38", "top"), FITS)      # EU
        self.assertEqual(fit_verdict(u, "27", "bottom"), FITS)   # W
        self.assertEqual(fit_verdict(u, "32", "bottom"), NO_FIT)
        self.assertEqual(fit_verdict(u, "38.5", "shoes"), FITS)
        self.assertEqual(fit_verdict(u, "42", "shoes"), NO_FIT)
        self.assertEqual(fit_verdict(u, None, "top"), UNKNOWN)
        self.assertEqual(fit_verdict(None, "M", "top"), NO_PROFILE)

    def test_labels(self):
        u = user()
        self.assertIn("Скорее подойдёт", fit_label(u, "S", "top"))
        self.assertIn("ваш размер S", fit_label(u, "S", "top"))
        self.assertIn("Скорее не подойдёт", fit_label(u, "XL", "top"))
        self.assertIn("уточняйте у продавца", fit_label(u, None, "top"))


# ---------- S1-04: валидация замеров ----------
class ValidationTest(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(bot.parse_measure("height_cm", "168"), (168, None))
        value, error = bot.parse_measure("height_cm", "500")
        self.assertIsNone(value)
        self.assertIn("от 120 до 220", error)
        self.assertIsNotNone(bot.parse_measure("chest_cm", "abc")[1])
        self.assertIsNotNone(bot.parse_measure("age", "21.5")[1])
        self.assertEqual(bot.parse_measure("foot_size", "37,5"), (37.5, None))
        self.assertIsNotNone(bot.parse_measure("foot_size", "37,3")[1])

    def test_profile_edit_keyboard_has_every_field(self):
        kb = bot.build_profile_edit_keyboard()
        fields = {b.callback_data for row in kb.inline_keyboard for b in row}
        for f in ["gender", "age", "height_cm", "chest_cm", "hips_cm", "foot_size", "categories", "brands"]:
            self.assertIn(f"pedit:{f}", fields)


# ---------- S1-01, S1-02: возраст и категории в профиле ----------
class ProfileTest(unittest.TestCase):
    def setUp(self):
        fresh_db()

    def test_age_and_categories_saved_and_shown(self):
        db.upsert_user_field(10, gender="female", age=23, height_cm=170, chest_cm=88, hips_cm=96,
                             foot_size=38, categories="top,shoes", brands="zara, levi's")
        u = db.get_user(10)
        self.assertEqual(u["age"], 23)
        text = bot.build_profile_text(u)
        self.assertIn("Возраст: 23", text)
        self.assertIn("Категории: Верх, Обувь", text)
        self.assertIn("Бренды: Zara, Levi's", text)
        self.assertIn("верх S", text)

    def test_categories_keyboard_marks_selected(self):
        kb = bot.build_categories_keyboard(["shoes"])
        texts = [b.text for row in kb.inline_keyboard for b in row]
        self.assertIn("✅ Обувь", texts)
        self.assertIn("Верх", texts)


# ---------- S1-07, S1-09: мэтчинг и неструктурированные посты ----------
class MatchingTest(unittest.TestCase):
    def test_nike_shoes_42_not_sent_to_foot_38(self):
        post = extract_all("Кроссовки Nike Air Max, 42 размер, 7000р")
        self.assertEqual((post["brand"], post["category"], post["size_label"]), ("nike", "shoes", "42"))
        no_shoes = user(foot=38, brands="nike", categories="top,bottom")
        self.assertEqual(match_reason(no_shoes, post), "category")
        small_foot = user(foot=38, brands="nike", categories="shoes")
        self.assertEqual(match_reason(small_foot, post), "size")
        self.assertTrue(matches(user(foot=41, brands="nike", categories="shoes"), post))

    def test_brand_exact_not_substring(self):
        post = extract_all("Футболка Lee, size S, 1500₽")
        self.assertFalse(matches(user(brands="sleepy"), post))
        self.assertTrue(matches(user(brands="lee"), post))

    def test_empty_categories_means_all(self):
        self.assertTrue(matches(user(brands="zara"), extract_all("Джинсы Zara, size S, 2000₽")))

    def test_unstructured(self):
        no_size = extract_all("Худи Stussy, 5000₽")
        no_brand = extract_all("Худи, размер M, 5000₽")
        self.assertFalse(is_structured(no_size))
        self.assertFalse(is_structured(no_brand))
        self.assertEqual(match_reason(user(brands="stussy"), no_size), "unstructured")
        self.assertTrue(is_structured(extract_all("Сумка Prada, 30000₽")))  # аксессуарам размер не нужен

    def test_is_structured_column(self):
        fresh_db()
        a = add_post("ch", 1, "Худи Stussy, размер M, 5000₽")
        b = add_post("ch", 2, "Худи без бренда, размер M, 5000₽")
        self.assertEqual(db.get_post(a)["is_structured"], 1)
        self.assertEqual(db.get_post(b)["is_structured"], 0)
        # в каталоге неструктурированный пост виден
        ids = [i["post_id"] for i in bot.get_catalog_posts_from_db("top", limit=10)]
        self.assertIn(b, ids)


class NotifyTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_matching_users_notified(self):
        fresh_db()
        import listener
        db.upsert_user_field(1, gender="male", chest_cm=96, hips_cm=102, foot_size=41,
                             brands="nike", categories="shoes")
        db.upsert_user_field(2, gender="female", chest_cm=88, hips_cm=96, foot_size=38,
                             brands="nike", categories="shoes")
        db.upsert_user_field(3, gender="male", chest_cm=96, hips_cm=102, foot_size=41,
                             brands="nike", categories="top")
        text = "Кроссовки Nike Air Max, 42 размер, 7000р"
        fields = extract_all(text)
        post_id, _ = db.save_post("shop", 9, text, None, "https://t.me/shop/9", fields)

        sent = []

        class FakeBot:
            async def send_message(self, chat_id, text, **kw):
                sent.append((chat_id, text))

        await listener.notify_matching_users(FakeBot(), post_id, "shop", 9, text, fields)
        self.assertEqual([c for c, _ in sent], [1])
        self.assertIn("Скорее подойдёт", sent[0][1])


# ---------- S1-06, S1-08: отметка в карточках и фильтры каталога ----------
class CatalogFiltersTest(unittest.TestCase):
    def setUp(self):
        fresh_db()
        self.fit = add_post("ch", 1, "Худи Stussy, размер S, 5000₽")
        self.big = add_post("ch", 2, "Худи Stussy, размер XL, 5000₽")
        self.nosize = add_post("ch", 3, "Свитер Stussy, 4000₽")
        self.other_brand = add_post("ch", 4, "Худи Zara, размер S, 2000₽")
        self.shoes = add_post("ch", 5, "Кроссовки Stussy x Nike, 38 размер, 9000₽")
        db.upsert_user_field(77, gender="female", age=20, height_cm=168, chest_cm=88, hips_cm=96,
                             foot_size=38, categories="top", brands="stussy")

    def test_fit_mark_in_cards(self):
        u = db.get_user(77)
        items = {i["post_id"]: i for i in bot.get_catalog_posts_from_db("top", limit=10, user=u)}
        self.assertIn("Скорее подойдёт", items[self.fit]["fit"])
        self.assertIn("Скорее не подойдёт", items[self.big]["fit"])
        self.assertIn("уточняйте у продавца", items[self.nosize]["fit"])

    def test_mine_filter(self):
        batch = bot.get_catalog_batch(77, bot.MINE_KEY, count=10)
        ids = [i["post_id"] for i in batch]
        self.assertEqual(ids[0], self.fit)              # сначала «скорее подойдёт»
        self.assertIn(self.nosize, ids)                 # без размера — показываем
        self.assertNotIn(self.big, ids)                 # не мой размер
        self.assertNotIn(self.other_brand, ids)         # не мой бренд
        self.assertNotIn(self.shoes, ids)               # не моя категория

    def test_brand_filter(self):
        ids = {i["post_id"] for i in bot.get_catalog_batch(77, "brand:zara", count=10)}
        self.assertEqual(ids, {self.other_brand})
        kb = bot.build_brand_filter_keyboard()
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("catalog:cat:brand:stussy", data)
        self.assertTrue(all(len(d.encode()) <= 64 for d in data))

    def test_category_keyboard_has_filters(self):
        kb = bot.build_catalog_category_keyboard()
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("catalog:mine", data)
        self.assertIn("catalog:brands", data)


if __name__ == "__main__":
    unittest.main()


# ---------- Замеры изделия вместо бирки ----------
ADIDAS_ZIP = """vintage rare adidas suisse 2008 rare zip

cond excellent
прекрасное состояние, редкий винтаж 2008 года, вышитые логотипы, изумительная посадка на теле, фирменная металлическая фурнитура с клевером

ЗАМЕРЫ:
длина 60
ширина 48

4000₽ / 140BYN"""

JEANS = """ideal straight jeans levis

cond: great
шикарные страйт джинсы, классное качество, отличный фит и превосходный необычный дизайн и классная фурнитура

ЗАМЕРЫ
длина 118
выход 18
талия 41(присутствуют лямки для ремня)

2490₽ / 88BYN"""


class MeasurementsTest(unittest.TestCase):
    def test_extract_formats(self):
        from extractor import extract_measurements as em
        self.assertEqual(em(ADIDAS_ZIP), {"length": 60, "chest": 96})
        self.assertEqual(em(JEANS), {"length": 118, "leg_opening": 18, "waist": 82})
        self.assertEqual(em("Длина - 103см\nП/о талия - 40см\nВыход - 20см")["waist"], 80)
        self.assertEqual(em("Длина 72 см\nРукав 57 см\nПодмыхи 63 см"), {"length": 72, "sleeve": 57, "chest": 126})
        self.assertEqual(em("68 длина\n64 ширина"), {"length": 68, "chest": 128})
        m = em("длина 103\nпп 32-36 тянется\nвыход 26")
        self.assertEqual((m["waist"], m["waist_max"], m["stretch"]), (64, 72, True))
        m = em("длина 108\nбедро 33\nпп 38\nвыход 23")
        self.assertEqual((m["thigh"], m["waist"]), (33, 76))   # «бедро» — ширина штанины, не обхват бёдер
        self.assertEqual(em("size 36×32\nдлина 103\nпп 45\nбедра 52")["hips"], 104)
        self.assertTrue(em("длина 108\nвыход 28\nталия любая")["any_waist"])
        self.assertEqual(em("размер 38, длина по стельке 24,5"), {"insole": 24.5})
        self.assertEqual(em("длина / ширина"), {})
        self.assertEqual(em("Худи Stussy, размер M, 5000₽"), {})

    def test_zip_hoodie_is_s_m(self):
        from sizing import estimate_size_from_measurements
        f = extract_all(ADIDAS_ZIP)
        self.assertEqual(f["category"], "top")
        self.assertEqual(estimate_size_from_measurements(f["measurements"], "top", "female"), ["S", "M"])
        self.assertTrue(is_structured(f))   # размера нет, но есть замеры
        self.assertEqual(fit_verdict(user(chest=88), None, "top", f["measurements"]), FITS)
        self.assertEqual(fit_verdict(user(chest=104), None, "top", f["measurements"]), NO_FIT)
        label = fit_label(user(chest=88), None, "top", f["measurements"])
        self.assertIn("по замерам ≈ S/M", label)

    def test_jeans_are_m_l_and_too_long_for_165(self):
        from sizing import estimate_size_from_measurements
        f = extract_all(JEANS)
        self.assertEqual(f["category"], "bottom")
        # талия 82 по EN 13402 ↔ бюст ≈ 98 — граница M/L
        self.assertEqual(estimate_size_from_measurements(f["measurements"], "bottom", "female"), ["M", "L"])
        girl = {**user(chest=96, hips=104), "height_cm": 165, "waist_cm": 80}
        label = fit_label(girl, None, "bottom", f["measurements"])
        self.assertIn("Скорее не подойдёт", label)
        self.assertIn("длинные: 118 см — на рост ~190", label)
        tall = {**girl, "height_cm": 188}
        self.assertEqual(fit_verdict(tall, None, "bottom", f["measurements"]), FITS)

    def test_measurements_beat_tag(self):
        # на бирке S, а по замерам вещь огромная — верим замерам
        self.assertEqual(fit_verdict(user(chest=88), "S", "top", {"chest": 126}), NO_FIT)

    def test_stretch_and_any_waist(self):
        u = {**user(), "waist_cm": 74}
        self.assertEqual(fit_verdict(u, None, "bottom", {"waist": 64, "waist_max": 72, "stretch": True}), FITS)
        self.assertEqual(fit_verdict(u, None, "bottom", {"waist": 64}), NO_FIT)
        self.assertEqual(fit_verdict(u, None, "bottom", {"any_waist": True, "length": 104}), FITS)
        # только длина — по ней одной «подойдёт» не говорим
        self.assertEqual(fit_verdict(u, None, "bottom", {"length": 104}), UNKNOWN)

    def test_waist_estimated_from_hips(self):
        from sizing import user_waist
        self.assertEqual(user_waist({"gender": "female", "hips_cm": 96}), (72, True))
        self.assertEqual(user_waist({"gender": "female", "hips_cm": 96, "waist_cm": 70}), (70, False))

    def test_saved_and_shown_in_card(self):
        fresh_db()
        post_id = add_post("pahanywear", 138, ADIDAS_ZIP)
        post = db.get_post(post_id)
        self.assertEqual(post["is_structured"], 1)
        db.upsert_user_field(5, gender="female", chest_cm=88, hips_cm=96, foot_size=38, height_cm=165,
                             brands="adidas")
        item = bot.build_catalog_item_from_db_row(post, db.get_user(5))
        self.assertEqual(item["measurements"], "длина 60, грудь 96 в обхвате")
        self.assertIn("Скорее подойдёт", item["fit"])
        self.assertTrue(matches(db.get_user(5), post))
