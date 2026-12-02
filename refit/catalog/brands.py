"""
Нормализация брендов, которые пользователь вводит в профиле (S1-03).

Бренды в профиле приводятся к тем же каноническим именам, что и бренды,
извлечённые из постов (extractor.KNOWN_BRANDS + BRAND_ALIASES). Иначе опечатка
или русское написание («левис», «Levis») ломает мэтчинг.

Порядок распознавания одного введённого бренда:
1. точное совпадение со словарём или алиасом (латиница, без учёта регистра);
2. русское написание из RUSSIAN_ALIASES («найк», «стоник»);
3. похожее написание (опечатка) — difflib, порог FUZZY_CUTOFF;
4. иначе бренд сохраняется как есть, а пользователю показывается предупреждение.
"""

import difflib
import re

from refit.catalog.extractor import BRAND_ALIASES, KNOWN_BRANDS, canonical_brand

FUZZY_CUTOFF = 0.8

RUSSIAN_ALIASES = {
    "зара": "zara",
    "манго": "mango",
    "бершка": "bershka",
    "страдивариус": "stradivarius",
    "пулл энд бир": "pull&bear",
    "пул энд бир": "pull&bear",
    "пулл энд беар": "pull&bear",
    "массимо дутти": "massimo dutti",
    "юникло": "uniqlo",
    "эйч энд эм": "h&m",
    "хм": "h&m",
    "найк": "nike",
    "найки": "nike",
    "адидас": "adidas",
    "пума": "puma",
    "рибок": "reebok",
    "асикс": "asics",
    "конверс": "converse",
    "ванс": "vans",
    "саломон": "salomon",
    "нью бэланс": "new balance",
    "нью беланс": "new balance",
    "нью баланс": "new balance",
    "левис": "levi's",
    "левайс": "levi's",
    "ливайс": "levi's",
    "стон айленд": "stone island",
    "стоун айленд": "stone island",
    "стоник": "stone island",
    "рик оуэнс": "rick owens",
    "рик овенс": "rick owens",
    "маржела": "maison margiela",
    "маржиела": "maison margiela",
    "ёджи ямамото": "yohji yamamoto",
    "йоджи ямамото": "yohji yamamoto",
    "иссей мияке": "issey miyake",
    "норт фейс": "the north face",
    "тнф": "the north face",
    "ральф лорен": "ralph lauren",
    "поло": "polo",
    "томми хилфигер": "tommy hilfiger",
    "томми": "tommy hilfiger",
    "кельвин кляйн": "calvin klein",
    "келвин кляйн": "calvin klein",
    "мартинсы": "dr. martens",
    "доктор мартинс": "dr. martens",
    "вивьен вествуд": "vivienne westwood",
    "офф вайт": "off-white",
    "палм энджелс": "palm angels",
    "фир оф гад": "fear of god",
    "луи виттон": "louis vuitton",
    "дольче габбана": "dolce&gabbana",
    "маккуин": "alexander mcqueen",
    "кархарт": "carhartt",
    "стусси": "stussy",
    "стасси": "stussy",
    "суприм": "supreme",
    "бейп": "bape",
    "кензо": "kenzo",
    "дизель": "diesel",
    "прада": "prada",
    "миу миу": "miu miu",
    "гуччи": "gucci",
    "баленсиага": "balenciaga",
    "диор": "dior",
    "шанель": "chanel",
    "версаче": "versace",
    "барберри": "burberry",
    "бербери": "burberry",
    "монклер": "moncler",
    "артерикс": "arc'teryx",
    "арктерикс": "arc'teryx",
    "патагония": "patagonia",
    "лакост": "lacoste",
    "фред перри": "fred perry",
    "дикис": "dickies",
    "чемпион": "champion",
    "фила": "fila",
    "каппа": "kappa",
    "гесс": "guess",
    "вранглер": "wrangler",
    "джордан": "jordan",
    "изи": "yeezy",
    "андеркавер": "undercover",
    "капитал": "kapital",
    "раф симонс": "raf simons",
    "хельмут ланг": "helmut lang",
    "джил сандер": "jil sander",
    "лоеве": "loewe",
    "селин": "celine",
    "боттега": "bottega veneta",
    "ветеманс": "vetements",
    "хром хартс": "chrome hearts",
    "эвису": "evisu",
    "тру релиджн": "true religion",
    "акне": "acne studios",
    "комм де гарсон": "comme des garcons",
    "кдг": "comme des garcons",
}

# Красивое написание для карточек и профиля (по умолчанию — Title Case)
DISPLAY_NAMES = {
    "levi's": "Levi's",
    "h&m": "H&M",
    "pull&bear": "Pull&Bear",
    "c.p. company": "C.P. Company",
    "dr. martens": "Dr. Martens",
    "dolce&gabbana": "Dolce&Gabbana",
    "off-white": "Off-White",
    "arc'teryx": "Arc'teryx",
    "a.p.c.": "A.P.C.",
    "cos": "COS",
    "bape": "BAPE",
    "erd": "ERD",
    "the north face": "The North Face",
    "fear of god": "Fear of God",
    "ami paris": "AMI Paris",
    "comme des garcons": "Comme des Garçons",
    "enfants riches deprimes": "Enfants Riches Déprimés",
    "stussy": "Stüssy",
    "abercrombie & fitch": "Abercrombie & Fitch",
    "g-star": "G-Star RAW",
    "l.g.b.": "L.G.B.",
    "y-3": "Y-3",
    "c2h4": "C2H4",
    "huf": "HUF",
    "dsquared2": "Dsquared2",
    "edc": "EDC",
    "acme de la vie": "ADLV",
}

_KNOWN = {canonical_brand(b) for b in KNOWN_BRANDS}
# Все латинские написания: канонические + алиасы
_LATIN_LOOKUP = {b: b for b in _KNOWN} | dict(BRAND_ALIASES)
# Для поиска опечаток сравниваем «сжатые» строки: без пробелов, апострофов, точек
_SQUEEZED = {}
for _variant, _canon in list(_LATIN_LOOKUP.items()) + list(RUSSIAN_ALIASES.items()):
    _SQUEEZED.setdefault(re.sub(r"[\s'’`.\-&]", "", _variant), _canon)


def display_brand(brand: str | None) -> str:
    if not brand:
        return ""
    canon = canonical_brand(brand)
    return DISPLAY_NAMES.get(canon) or canon.title()


def is_known_brand(brand: str) -> bool:
    return canonical_brand(brand) in _KNOWN


def normalize_brand(raw: str) -> tuple[str | None, str]:
    """
    Возвращает (бренд, как_распознан): как_распознан ∈ exact | russian | typo | unknown.
    Для unknown возвращается очищенный ввод в нижнем регистре.
    """
    text = re.sub(r"\s+", " ", (raw or "").strip().lower().replace("’", "'").replace("`", "'"))
    text = text.strip(" .,;")
    if not text:
        return None, "unknown"
    if text in _LATIN_LOOKUP:
        return _LATIN_LOOKUP[text], "exact"
    yo = text.replace("ё", "е")
    for variant, canon in RUSSIAN_ALIASES.items():
        if variant.replace("ё", "е") == yo:
            return canon, "russian"
    squeezed = re.sub(r"[\s'’`.\-&]", "", text)
    if squeezed in _SQUEEZED:
        return _SQUEEZED[squeezed], "exact"
    # Короткие слова не исправляем: «lee» ↔ «lea» слишком легко ошибиться
    if len(squeezed) >= 4:
        close = difflib.get_close_matches(squeezed, list(_SQUEEZED), n=1, cutoff=FUZZY_CUTOFF)
        if close:
            return _SQUEEZED[close[0]], "typo"
    return text, "unknown"


def parse_brands(text: str) -> dict:
    """
    Разбирает строку «Zara, левис, Stne Island, MyLocalBrand».
    Возвращает {"brands": [...канонические без повторов...],
                "corrected": [(ввод, бренд)], "unknown": [ввод]}.
    """
    result = {"brands": [], "corrected": [], "unknown": []}
    for part in re.split(r"[,;\n]+", text or ""):
        raw = part.strip()
        if not raw:
            continue
        brand, how = normalize_brand(raw)
        if not brand:
            continue
        if how in ("russian", "typo"):
            result["corrected"].append((raw, brand))
        elif how == "unknown":
            result["unknown"].append(raw)
        if brand not in result["brands"]:
            result["brands"].append(brand)
    return result


def split_brands(stored: str | None) -> list[str]:
    """Бренды из колонки users.brands (через запятую) → список канонических имён."""
    return [canonical_brand(b.strip()) for b in (stored or "").split(",") if b.strip()]
