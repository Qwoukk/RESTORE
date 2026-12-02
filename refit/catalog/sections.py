import re

SUBCATEGORIES = {
    "top": {
        "outer": (
            "Верхняя одежда",
            r"куртк|пальто|ветровк|пуховик|плащ|парка|бомбер|тренч|анорак|зип|zip[ -]?(?:up|hoodie)|jacket|coat|windbreaker|outerwear",
        ),
        "sweats": (
            "Толстовки и лонгсливы",
            r"толстовк|лонгслив|свитшот|худи|свитер|джемпер|hoodie|sweatshirt|long[ -]?sleeve|sweater",
        ),
        "tops": (
            "Топы и футболки",
            r"футболк|майк|топ|рубашк|блуз|поло|t[ -]?shirt|tee|tank(?:[ -]top)?|top|shirt|blouse|polo",
        ),
    },
    "bottom": {
        "shorts": ("Шорты", r"шорт|бермуд|shorts|bermuda"),
        "skirts": ("Юбки", r"юбк|skirt"),
        "pants": (
            "Штаны",
            r"штан|брюк|джинс|джоггер|леггинс|легинс|карго|pants|trousers|jeans|joggers|leggings|cargo",
        ),
    },
}

_PATTERNS = {
    group: {
        key: re.compile(r"(?<!\w)(?:" + pattern + r")[а-яё]*(?!\w)", re.IGNORECASE)
        for key, (_, pattern) in entries.items()
    }
    for group, entries in SUBCATEGORIES.items()
}


def guess_subcategory(text: str, category: str) -> str | None:
    patterns = _PATTERNS.get(category, {})
    for key, pattern in patterns.items():
        if pattern.search(text):
            return key
    return None


def recommendation_score(item: dict, favorite: dict) -> int:
    if item["category"] != favorite.get("category"):
        return 0
    score = 1
    if item.get("subcategory") and item["subcategory"] == favorite.get("subcategory"):
        score += 3
    if item.get("brand") and item["brand"] == favorite.get("brand"):
        score += 3
    if item.get("price") and favorite.get("price"):
        low, high = sorted((item["price"], favorite["price"]))
        score += int(high <= low * 1.3)
    return score
