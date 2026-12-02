"""
Сопоставление объявлений с профилями покупателей (процесс 4, S1-07, S1-09).

Пост уходит пользователю в уведомлении, только если:
  1. пост структурирован: распознан бренд и размер — по бирке или по замерам изделия
     (у аксессуаров размер не обязателен);
  2. бренд поста совпадает с одним из брендов профиля (канонические имена, не подстрока);
  3. категория поста входит в выбранные категории (если пользователь их выбрал);
  4. вещь «скорее подойдёт» по замерам профиля (замеры изделия важнее бирки, см. sizing.py).
"""

from refit.catalog.brands import split_brands
from refit.catalog.extractor import canonical_brand
from refit.catalog.sizing import FITS, NO_PROFILE, fit_verdict, has_size_info

SIZE_OPTIONAL_CATEGORIES = {"accessories"}


def is_structured(fields: dict) -> bool:
    """Бренд и размер (бирка или замеры изделия) распознаны → пост участвует в автомэтчинге."""
    if not fields.get("brand"):
        return False
    if fields.get("category") in SIZE_OPTIONAL_CATEGORIES:
        return True
    return has_size_info(
        fields.get("size_label"), fields.get("measurements"), fields.get("category")
    )


def user_categories(user: dict) -> set[str]:
    return {c.strip() for c in (user.get("categories") or "").split(",") if c.strip()}


def category_selected(selected: set[str], category: str, subcategory: str | None) -> bool:
    return not selected or category in selected or f"{category}-{subcategory}" in selected


def match_reason(user: dict, post: dict) -> str | None:
    """None — подходит; иначе короткая причина, почему нет (для логов и тестов)."""
    if not is_structured(post):
        return "unstructured"
    if post.get("is_sold") or post.get("status") in ("sold", "deleted"):
        return "sold"
    if post.get("is_product") in (False, 0):
        return "not_product"
    brands = set(split_brands(user.get("brands")))
    if not brands:
        return "no_profile"
    if canonical_brand(post["brand"]) not in brands:
        return "brand"
    categories = user_categories(user)
    category = post.get("category") or "other"
    if not category_selected(categories, category, post.get("subcategory")):
        return "category"
    if category in SIZE_OPTIONAL_CATEGORIES:
        return None
    verdict = fit_verdict(user, post.get("size_label"), category, post.get("measurements"))
    if verdict not in (FITS, NO_PROFILE):
        return "size"
    return None


def matches(user: dict, post: dict) -> bool:
    return match_reason(user, post) is None
