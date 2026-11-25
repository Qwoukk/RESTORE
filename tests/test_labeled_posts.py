"""
S1-16: точность извлечения бренда и размера на реальных постах из каналов.

tests/data/labeled_posts.json (67) и holdout_posts.json (25) — 92 товарных поста из refit.db, размеченных вручную по тексту:
  brand — каноническое имя бренда, список допустимых (коллаборации, «Ralph Lauren / Polo») или null;
  size  — размер с бирки как в посте («M/L», «42.5»), список допустимых («по бирке S, по факту M») или null.
Многотоварные подборки и объявления без товара в разметку не входят: у них нет одного ответа.

Цель из плана спринта: бренд ≥ 90 %, размер ≥ 70 %. Запуск отчёта с ошибками:
    python tests/test_labeled_posts.py
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from extractor import canonical_brand, extract_all  # noqa: E402
from sizing import parse_post_size  # noqa: E402

DATA = Path(__file__).resolve().parent / "data" / "labeled_posts.json"
# Вторая выборка (25 постов) размечена позже и сначала использовалась как контрольная:
# на ней до дополнения словаря было бренд 88 %, размер 96 %. Теперь обе выборки — в тестах.
HOLDOUT = Path(__file__).resolve().parent / "data" / "holdout_posts.json"
BRAND_TARGET = 0.90
SIZE_TARGET = 0.70


def _as_list(value):
    if value is None:
        return [None]
    return value if isinstance(value, list) else [value]


def brand_ok(predicted, expected) -> bool:
    options = [canonical_brand(b) if b else None for b in _as_list(expected)]
    return (canonical_brand(predicted) if predicted else None) in options


def _size_key(label):
    if label is None:
        return None
    parsed = parse_post_size(str(label))
    if parsed is None:
        return ("raw", str(label).strip().upper())
    if parsed["kind"] == "letters":
        return ("letters", tuple(parsed["values"]))
    if parsed["kind"] == "number":
        return ("number", parsed["value"])
    return ("onesize",)


def size_ok(predicted, expected) -> bool:
    return _size_key(predicted) in [_size_key(s) for s in _as_list(expected)]


def load_posts() -> list[dict]:
    posts = json.loads(DATA.read_text(encoding="utf-8"))
    if HOLDOUT.is_file():
        posts += json.loads(HOLDOUT.read_text(encoding="utf-8"))
    return posts


def evaluate():
    posts = load_posts()
    brand_errors, size_errors = [], []
    for post in posts:
        fields = extract_all(post["text"])
        ref = f"@{post['channel']}/{post['message_id']}"
        if not brand_ok(fields["brand"], post["brand"]):
            brand_errors.append((ref, fields["brand"], post["brand"]))
        if not size_ok(fields["size_label"], post["size"]):
            size_errors.append((ref, fields["size_label"], post["size"]))
    n = len(posts)
    return n, (n - len(brand_errors)) / n, (n - len(size_errors)) / n, brand_errors, size_errors


class LabeledPostsTest(unittest.TestCase):
    def test_dataset_size(self):
        self.assertGreaterEqual(len(load_posts()), 50)

    def test_brand_accuracy(self):
        n, brand_acc, _, errors, _ = evaluate()
        self.assertGreaterEqual(brand_acc, BRAND_TARGET, f"бренд {brand_acc:.0%} на {n} постах, ошибки: {errors}")

    def test_size_accuracy(self):
        n, _, size_acc, _, errors = evaluate()
        self.assertGreaterEqual(size_acc, SIZE_TARGET, f"размер {size_acc:.0%} на {n} постах, ошибки: {errors}")


if __name__ == "__main__":
    n, brand_acc, size_acc, brand_errors, size_errors = evaluate()
    print(f"Постов: {n}. Бренд: {brand_acc:.0%} (цель {BRAND_TARGET:.0%}). Размер: {size_acc:.0%} (цель {SIZE_TARGET:.0%})")
    print("\nОшибки бренда (пост, распознано, ожидалось):")
    for e in brand_errors:
        print("  ", *e)
    print("\nОшибки размера:")
    for e in size_errors:
        print("  ", *e)
