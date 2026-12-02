"""
Простое извлечение бренда / размера / цены / категории из текста поста.
Для MVP — словарь + regex, без ML. Этого достаточно, чтобы проверить
жизнеспособность идеи; в следующей итерации можно заменить на NER-модель.
"""

import re
from itertools import pairwise

from refit.catalog.sections import guess_subcategory

# Расширяйте этот список под бренды, которые реально встречаются в ваших каналах.
# Сначала идут более длинные названия, чтобы "massimo dutti" находилось раньше, чем что-то короткое.
KNOWN_BRANDS = [
    "massimo dutti",
    "pull&bear",
    "pull and bear",
    "stone island",
    "c.p. company",
    "cp company",
    "rick owens",
    "maison margiela",
    "comme des garcons",
    "yohji yamamoto",
    "issey miyake",
    "acne studios",
    "our legacy",
    "the north face",
    "ralph lauren",
    "tommy hilfiger",
    "calvin klein",
    "levi's",
    "levis",
    "dr. martens",
    "dr martens",
    "new balance",
    "vivienne westwood",
    "off-white",
    "palm angels",
    "fear of god",
    "essentials",
    "louis vuitton",
    "dolce&gabbana",
    "dolce & gabbana",
    "alexander mcqueen",
    "zara",
    "h&m",
    "bershka",
    "stradivarius",
    "mango",
    "uniqlo",
    "nike",
    "adidas",
    "puma",
    "reebok",
    "asics",
    "converse",
    "vans",
    "salomon",
    "reserved",
    "cropp",
    "asos",
    "cos",
    "arket",
    "topshop",
    "carhartt",
    "stussy",
    "stüssy",
    "supreme",
    "bape",
    "kenzo",
    "diesel",
    "prada",
    "miu miu",
    "gucci",
    "balenciaga",
    "dior",
    "chanel",
    "versace",
    "burberry",
    "moncler",
    "arc'teryx",
    "arcteryx",
    "patagonia",
    "lacoste",
    "fred perry",
    "dickies",
    "champion",
    "fila",
    "kappa",
    "guess",
    "polo",
    "wrangler",
    "lee",
    "jordan",
    "yeezy",
    "undercover",
    "kapital",
    "raf simons",
    "helmut lang",
    "jil sander",
    "loewe",
    "celine",
    "bottega veneta",
    "vetements",
    "ami paris",
    "a.p.c.",
    "apc",
    "carne bollente",
    "erd",
    "enfants riches deprimes",
    "chrome hearts",
    "hysteric glamour",
    "number nine",
    "evisu",
    "true religion",
    "tnf",
    "cdg",
    # S1-16: бренды, которые часто встречаются в ресейл-каналах
    "abercrombie & fitch",
    "abercrombie",
    "hollister",
    "superdry",
    "g-star raw",
    "g-star",
    "esprit",
    "edc by esprit",
    "acme de la vie",
    "adlv",
    "trussardi",
    "casablanca",
    "casa blanca",
    "valentino",
    "red valentino",
    "buffalo london",
    "lonsdale",
    "bench",
    "ed hardy",
    "mustang",
    "oakley",
    "armani",
    "emporio armani",
    "armani jeans",
    "armani exchange",
    "angel blue",
    "rocawear",
    "allsaints",
    "all saints",
    "l.g.b.",
    "lgb",
    "camp david",
    "von dutch",
    "nautica",
    "umbro",
    "ellesse",
    "sergio tacchini",
    "napapijri",
    "timberland",
    "columbia",
    "quiksilver",
    "billabong",
    "ecko unltd",
    "sean john",
    "fubu",
    "avirex",
    "schott",
    "alpha industries",
    "barbour",
    "belstaff",
    "hugo boss",
    "paul & shark",
    "iceberg",
    "moschino",
    "dsquared2",
    "dsquared",
    "givenchy",
    "junya watanabe",
    "tommy jeans",
    "gant",
    "ted baker",
    "replay",
    "pepe jeans",
    "benetton",
    "gallery dept",
    "y-3",
    "maharishi",
    "a bathing ape",
    "neighborhood",
    "wtaps",
    "visvim",
    "kith",
    "palace",
    "obey",
    "huf",
    "thrasher",
    "volcom",
    "fucking awesome",
    "anti social social club",
    "cav empt",
    "gosha rubchinskiy",
    "paccbet",
    "c2h4",
    "mastermind",
    "realtree",
    "marithe francois girbaud",
    "girbaud",
    "vivienne tam",
    "jean paul gaultier",
    "dolce&gabbana",
    "just cavalli",
    "roberto cavalli",
    "bikkembergs",
    "stone island shadow project",
    "karen millen",
    "juicy couture",
    "everlast",
    "miss sixty",
    "baby phat",
    "dkny",
    "michael kors",
]

# Буквенные размеры и размеры с явной подписью ("размер 42", "р. 42", "EU 42", "size 32")
LETTER_SIZE_PATTERN = re.compile(
    # апостроф перед буквой — это «LEVI'S», а не размер S
    r"(?<![A-Za-zА-Яа-я'’`])(XXXL|XXL|XL|XXS|XS|S|M|L|ONE SIZE|OS)(?![A-Za-zА-Яа-я'’`])"
)
NUMERIC_SIZE_PATTERN = re.compile(
    r"(?:размер|разм\.?|р-р|size|sz|eu|us|uk|w)[ \t]*[:\-]?[ \t]*(\d{1,2}(?:[.,]5)?)\b",
    re.IGNORECASE,
)
# "41 размер", "42 р-р", "43 EU"
NUMERIC_SIZE_AFTER_PATTERN = re.compile(
    r"\b(\d{2}(?:[.,]5)?)[ \t]*(?:размер|разм|р-р|eu|ru)(?![A-Za-zА-Яа-я])",
    re.IGNORECASE,
)

# "3 990 ₽", "3990р", "3990 руб", "3990 rub", "цена: 3990"
_NUMBER = r"(?<![\d.,])(\d{1,3}(?:[ .\u00a0\u202f]\d{3})+|\d{2,7})"
PRICE_PATTERN = re.compile(_NUMBER + r"\s*(?:руб|р\b|р\.|₽|rub|rur)", re.IGNORECASE)
PRICE_EMOJI_PATTERN = re.compile(r"📁\s*(\d{1,3}(?:[ .]\d{3})+|\d{3,7})\s*📁")
PRICE_LABEL_PATTERN = re.compile(r"(?:цена|price|стоимость)\s*[:\-—]?\s*" + _NUMBER, re.IGNORECASE)


# Варианты написания одного бренда → каноническое имя (как сохраняется в базе).
# Благодаря этому «Levis» в посте и «levi's» в профиле — один и тот же бренд.
BRAND_ALIASES = {
    "levis": "levi's",
    "pull and bear": "pull&bear",
    "cp company": "c.p. company",
    "dr martens": "dr. martens",
    "dolce & gabbana": "dolce&gabbana",
    "stüssy": "stussy",
    "arcteryx": "arc'teryx",
    "apc": "a.p.c.",
    "tnf": "the north face",
    "cdg": "comme des garcons",
    "abercrombie": "abercrombie & fitch",
    "g-star raw": "g-star",
    "edc by esprit": "esprit",
    "adlv": "acme de la vie",
    "casa blanca": "casablanca",
    "red valentino": "valentino",
    "buffalo london": "buffalo",
    "emporio armani": "armani",
    "armani jeans": "armani",
    "armani exchange": "armani",
    "all saints": "allsaints",
    "lgb": "l.g.b.",
    "dsquared": "dsquared2",
    "a bathing ape": "bape",
    "girbaud": "marithe francois girbaud",
    "roberto cavalli": "just cavalli",
}


def canonical_brand(brand: str | None) -> str | None:
    if not brand:
        return brand
    key = brand.strip().lower()
    return BRAND_ALIASES.get(key, key)


def _brand_regex(brand: str) -> re.Pattern:
    # Ищем бренд как отдельное слово, чтобы "cos" не находился в "cosmos", а "lee" — в "sleeve"
    return re.compile(r"(?<![\w])" + re.escape(brand) + r"(?![\w])", re.IGNORECASE)


_BRAND_PATTERNS = [(b, _brand_regex(b)) for b in sorted(KNOWN_BRANDS, key=len, reverse=True)]


# Русские написания брендов в тексте поста («зипка адидас»). Берём только длинные и
# однозначные: «поло» — это фасон, «чемпион», «капитал», «манго» — обычные слова.
_RU_POST_STOPLIST = {"поло", "чемпион", "капитал", "манго", "томми", "пума", "гесс", "изи", "акне"}
_RU_BRAND_PATTERNS: list | None = None


def _ru_brand_patterns() -> list:
    global _RU_BRAND_PATTERNS
    if _RU_BRAND_PATTERNS is None:
        from refit.catalog.brands import (
            RUSSIAN_ALIASES,  # brands импортирует extractor — поэтому импорт здесь
        )

        aliases = [
            (a, b) for a, b in RUSSIAN_ALIASES.items() if len(a) >= 5 and a not in _RU_POST_STOPLIST
        ]
        _RU_BRAND_PATTERNS = [
            (
                brand,
                re.compile(r"(?<![а-яёa-z])" + re.escape(alias) + r"(?![а-яёa-z])", re.IGNORECASE),
            )
            for alias, brand in sorted(aliases, key=lambda x: len(x[0]), reverse=True)
        ]
    return _RU_BRAND_PATTERNS


def extract_brand(text: str) -> str | None:
    if not text:
        return None
    for brand, pattern in _BRAND_PATTERNS:
        if pattern.search(text):
            return canonical_brand(brand)
    for brand, pattern in _ru_brand_patterns():
        if pattern.search(text):
            return canonical_brand(brand)
    return None


LABELED_LETTER_SIZE_PATTERN = re.compile(
    r"(?:size[ \t]*tag|tag|size|размер|разм\.?|р-р)[ \t]*[:\-]?[ \t]*"
    r"((?:XXXL|XXL|2XL|3XL|XL|XXS|XS|S|M|L|O/S|OS)(?:\s*[/\-,]\s*(?:XXL|XL|XS|S|M|L))?)(?![A-Za-z])",
    re.IGNORECASE,
)
# «размер л-хл», «размер М» — буквы набраны кириллицей
CYRILLIC_LETTER_SIZE_PATTERN = re.compile(
    r"(?:размер|разм\.?|р-р)[ \t]*[:\-]?[ \t]*"
    r"((?:ххл|хл|хс|с|м|л)(?:\s*[/\-]\s*(?:ххл|хл|хс|с|м|л))?)(?![а-яёa-z])",
    re.IGNORECASE,
)
_CYR_TO_LAT = str.maketrans({"х": "X", "с": "S", "м": "M", "л": "L"})


def extract_size(text: str) -> str | None:
    if not text:
        return None
    match = LABELED_LETTER_SIZE_PATTERN.search(text)
    if match:
        return re.sub(r"\s+", "", match.group(1)).upper().replace(",", "/")
    match = CYRILLIC_LETTER_SIZE_PATTERN.search(text)
    if match:
        return re.sub(r"\s+", "", match.group(1)).lower().translate(_CYR_TO_LAT)
    match = NUMERIC_SIZE_PATTERN.search(text) or NUMERIC_SIZE_AFTER_PATTERN.search(text)
    if match:
        return match.group(1).replace(",", ".")
    match = LETTER_SIZE_PATTERN.search(text.upper())
    return match.group(1) if match else None


def _to_int(number: str) -> int | None:
    digits = re.sub(r"\D", "", number)
    return int(digits) if digits else None


_PRICE_ONLY_LINE = re.compile(
    r"^\s*" + _NUMBER + r"\s*(?:руб\.?|р\.?|₽|rub|rur)\s*$", re.IGNORECASE
)


def extract_price(text: str) -> int | None:
    if not text:
        return None
    # Скидка: две строки подряд «2500₽» / «1999₽» — берём новую (вторую) цену
    lines = [line for line in text.splitlines() if line.strip()]
    for first, second in pairwise(lines):
        m1, m2 = _PRICE_ONLY_LINE.match(first), _PRICE_ONLY_LINE.match(second)
        if m1 and m2:
            old_price, new_price = _to_int(m1.group(1)), _to_int(m2.group(1))
            if old_price and new_price and new_price < old_price:
                return new_price
    match = (
        PRICE_PATTERN.search(text)
        or PRICE_LABEL_PATTERN.search(text)
        or PRICE_EMOJI_PATTERN.search(text)
    )
    return _to_int(match.group(1)) if match else None


# ---------- Категории каталога ----------
# Ключи — категории каталога, значения — начала слов (основы), по которым определяем категорию.
CATEGORY_KEYWORDS = {
    "shoes": [
        "кроссов",
        "ботин",
        "туфл",
        "сапог",
        "кед",
        "сандал",
        "обув",
        "лофер",
        "ботильон",
        "мокасин",
        "слипон",
        "шлепан",
        "шлёпан",
        "сланц",
        "челси",
        "дерби",
        "берц",
        "угги",
        "сабо",
        "балетк",
        "мюли",
        "сникер",
        "стельк",
        "new rock",
        "flats",
        "clogs",
        "mules",
        "sneaker",
        "shoe",
        "boot",
        "loafer",
        "sandal",
        "slides",
        "trainer",
        "air max",
        "air force",
        "jordan",
        "yeezy",
        "dunk",
    ],
    "top": [
        "свитер",
        "свитш",
        "топ",
        "худи",
        "кофт",
        "рубаш",
        "куртк",
        "майк",
        "джемпер",
        "кардиган",
        "толстовк",
        "футболк",
        "лонгслив",
        "поло",
        "пиджак",
        "жакет",
        "пальто",
        "пуховик",
        "ветровк",
        "бомбер",
        "жилет",
        "блуз",
        "водолазк",
        "анорак",
        "парк",
        "плащ",
        "тренч",
        "дублен",
        "шуб",
        "зип",
        "косух",
        "курточ",
        "бомб",
        "джекет",
        "тишк",
        "олимпийк",
        "джерси",
        "кофточ",
        "рубах",
        "кроп",
        "адидас",
        "рукав",
        "подмых",
        "подмыш",
        "raincoat",
        "jersey",
        "bomber",
        "windbreaker",
        "trench",
        "fleece",
        "hoodie",
        "hoody",
        "sweater",
        "sweatshirt",
        "crewneck",
        "shirt",
        "tee",
        "t-shirt",
        "jacket",
        "coat",
        "longsleeve",
        "zip",
        "cardigan",
        "jumper",
        "blazer",
        "vest",
        "parka",
        "anorak",
        "puffer",
        "knit",
    ],
    "bottom": [
        "джинс",
        "брюк",
        "юбк",
        "шорт",
        "штан",
        "кюлот",
        "деним",
        "легинс",
        "лосин",
        "карго",
        "полупояс",
        "полуталия",
        "п/о талии",
        "шагов",
        "выход",
        "посадк",
        "джогер",
        "джоггер",
        "чинос",
        "бридж",
        "платье",
        "комбинезон",
        "jeans",
        "denim",
        "pants",
        "trousers",
        "shorts",
        "skirt",
        "cargo",
        "jogger",
        "chinos",
        "dress",
        "sweatpants",
    ],
    "accessories": [
        "сумк",
        "рюкзак",
        "кепк",
        "шапк",
        "панам",
        "ремень",
        "ремн",
        "очки",
        "кошел",
        "шарф",
        "перчат",
        "бейсболк",
        "часы",
        "кольц",
        "цепь",
        "цепоч",
        "серьг",
        "браслет",
        "носк",
        "украшен",
        "подвес",
        "bag",
        "backpack",
        "cap",
        "beanie",
        "belt",
        "wallet",
        "scarf",
        "glasses",
        "sunglasses",
        "ring",
        "chain",
        "necklace",
        "bracelet",
        "hat",
        "socks",
    ],
}

CATEGORY_TITLES = {
    "top": "Верх",
    "bottom": "Низ",
    "shoes": "Обувь",
    "accessories": "Аксессуары",
    "other": "Другое",
}

_CATEGORY_PATTERNS = {
    category: [re.compile(r"(?<![\w])" + re.escape(k), re.IGNORECASE) for k in keywords]
    for category, keywords in CATEGORY_KEYWORDS.items()
}


def guess_category(text: str) -> str:
    """Возвращает top / bottom / shoes / accessories, либо 'other', если не удалось понять."""
    if not text:
        return "other"
    scores = {}
    for category, patterns in _CATEGORY_PATTERNS.items():
        score = sum(1 for p in patterns if p.search(text))
        if score:
            scores[category] = score
    if not scores:
        return "other"
    # Порядок в словаре задаёт приоритет при равенстве (обувь > верх > низ > аксессуары)
    order = list(CATEGORY_KEYWORDS)
    return max(scores, key=lambda c: (scores[c], -order.index(c)))


# ---------- Продано / неактуально ----------
# Маркеры, которыми магазины помечают проданные вещи (обычно редактируют старый пост)
SOLD_PATTERNS = [
    r"\bsold(?:\s*out)?\b",
    r"(?<!\w)продан(?:о|а|ы|ные|ная|ное)?(?!\w)",
    r"(?<!\w)проданн\w*",
    r"(?<!\w)забрал[аи]?(?!\w)",  # "кто-то забрал быстрее тебя", "уже забрали"
    r"(?<!\w)успел[аи]?\s+(?:купить|забрать)",  # "кто-то успел купить быстрее тебя"
    r"(?<!\w)не\s*актуальн\w*",
    r"(?<!\w)неактуальн\w*",
    r"(?<!\w)не\s*активн\w*",
    r"(?<!\w)нет\s+в\s+наличии",
    r"(?<!\w)(?:ушл[аио]|уш[её]л)(?!\w)",
    r"(?<!\w)(?:забронирован\w*|в\s+брони|на\s+брони)(?!\w)",
]
_SOLD_RE = re.compile("|".join(SOLD_PATTERNS), re.IGNORECASE)
# Пункт списка в подборке: "1. ...", "2) ..."
_LIST_ITEM_RE = re.compile(r"^[^\S\n]*\d{1,2}[^\S\n]*[.)][^\S\n]*", re.MULTILINE)


def is_sold(text: str) -> bool:
    """
    True, если вещь помечена как проданная / неактуальная / в брони.
    В подборках ("1. M 2000₽ / 2. Продано") пост остаётся в каталоге,
    пока в нём есть хотя бы одна не проданная позиция с ценой.
    """
    text = re.sub(
        r"(?<!\w)не\s+продан[аоы]?(?!\w)|\bnot\s+sold\b", "", text or "", flags=re.IGNORECASE
    )
    if not _SOLD_RE.search(text):
        return False
    items = list(_LIST_ITEM_RE.finditer(text))
    if len(items) < 2:
        return True
    if _SOLD_RE.search(text[: items[0].start()]):
        return True
    if any(
        re.fullmatch(
            r"[\W_]*(?:(?:вс[её](?:\s+(?:вещи|позиции|товары))?|товар|вещь)\s+)?"
            r"(?:продан[аоы]?|sold(?:\s+out)?)[\W_]*",
            line,
            re.IGNORECASE,
        )
        for line in text[items[-1].end() :].splitlines()[1:]
    ):
        return True
    for index, item in enumerate(items):
        end = items[index + 1].start() if index + 1 < len(items) else len(text)
        block = text[item.end() : end]
        if not _SOLD_RE.search(block) and (
            PRICE_PATTERN.search(block) or re.search(r"\d{3,}", block)
        ):
            return False
    return True


def is_product_text(text: str) -> bool:
    """Отсекает посты без текста (например, просто «✖️») — их нельзя показать в каталоге."""
    return len(re.findall(r"[A-Za-zА-Яа-яЁё]", text or "")) >= 3


# ---------- Состояние вещи ----------
# key: (подпись, расшифровка, диапазон оценки)
CONDITIONS = {
    "perfect": ("perfect/ideal", "идеальное состояние", "9,5–10/10"),
    "excellent": ("excellent", "без дефектов", "9–9,5/10"),
    "great": ("great", "очень хорошее, возможны незначительные дефекты", "8–9/10"),
    "good": ("good", "хорошее, есть лёгкие дефекты", "~7–8/10"),
    "above_mid": ("above mid", "выше среднего, есть дефекты", "~5,5–6,5/10"),
    "mid": ("mid/average", "так себе, есть нюансы", "~5/10"),
    "bad": ("bad", "плохое, есть значительные дефекты", "<4,5/10"),
    "on_photos": ("on photos", "состояние видно на фото — уточняйте у продавца", None),
    "unknown": ("не указано", "уточняйте у продавца", None),
}

# Синонимы: порядок важен — более длинные/конкретные варианты раньше
_CONDITION_WORDS = [
    ("above_mid", r"above\s*(?:mid|average)|выше\s+среднего"),
    ("on_photos", r"on\s*photos?|see\s*photos?|по\s+фото|на\s+фото"),
    (
        "perfect",
        r"perfect|ideal|идеальн\w*|new\s+with\s+tags|nwt|нов(?:ое|ая|ые|ый)|с\s+бирк\w*|deadstock",
    ),
    ("excellent", r"excellent|отличн\w*|без\s+дефектов"),
    ("great", r"great|очень\s+хорош\w*"),
    ("good", r"good|хорош\w*"),
    ("mid", r"mid|average|средн\w*|так\s+себе"),
    ("bad", r"bad|плох\w*"),
]
_CONDITION_WORD_RES = [
    (k, re.compile(r"(?<![A-Za-zА-Яа-яЁё])(?:" + p + r")(?![A-Za-zА-Яа-яЁё])", re.IGNORECASE))
    for k, p in _CONDITION_WORDS
]
# Строка, в которой речь о состоянии: "cond great", "condition: 9/10", "состояние: отличное", "📊 good"
_CONDITION_CONTEXT_RE = re.compile(r"📊|\bcond(?:ition)?\b|состояни\w*|\bсост\.", re.IGNORECASE)
# "9/10", "9,5/10", "9.5 из 10"
_SCORE_RE = re.compile(r"(?<![\d/])(\d{1,2}(?:[.,]\d)?)\s*(?:/|из)\s*10(?!\d)", re.IGNORECASE)


def _grade_from_score(score: float) -> str:
    if score >= 9.5:
        return "perfect"
    if score >= 9:
        return "excellent"
    if score >= 8:
        return "great"
    if score >= 7:
        return "good"
    if score >= 5.5:
        return "above_mid"
    if score >= 4.5:
        return "mid"
    return "bad"


def _find_grade(fragment: str) -> str | None:
    best = None
    for key, regex in _CONDITION_WORD_RES:
        m = regex.search(fragment)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), key)
    return best[1] if best else None


def extract_condition(text: str) -> dict:
    """
    Возвращает {"condition": ключ из CONDITIONS или None, "score": float|None, "raw": исходная строка}.
    None — про состояние в посте ничего нет; "unknown" — слово «состояние» есть, а оценки нет.
    """
    result = {"condition": None, "score": None, "raw": None}
    if not text:
        return result

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    context_lines = [line for line in lines if _CONDITION_CONTEXT_RE.search(line)]

    # 1. Числовая оценка: "9/10 cond", "состояние 8,5/10" (сначала в строках про состояние)
    for line in context_lines + lines:
        m = _SCORE_RE.search(line)
        if m:
            score = float(m.group(1).replace(",", "."))
            if 0 <= score <= 10:
                result.update(score=score, condition=_grade_from_score(score), raw=line[:80])
                return result

    # 2. Словесная оценка в строке про состояние: "cond great", "📊 excellent", "в отличном состоянии"
    for line in context_lines:
        grade = _find_grade(line)
        if grade:
            result.update(condition=grade, raw=line[:80])
            return result

    # 3. Отдельная строка, состоящая только из оценки ("excellent", "perfect/ideal")
    for line in lines:
        cleaned = re.sub(r"[^\w\s/]", "", line).strip()
        if cleaned and len(cleaned) <= 20:
            grade = _find_grade(cleaned)
            if grade and re.fullmatch(r"[A-Za-z\s/]+", cleaned):
                result.update(condition=grade, raw=line[:80])
                return result

    # 4. Слово «состояние»/cond есть, а оценки нет — надо уточнять
    if context_lines:
        result.update(condition="unknown", raw=context_lines[0][:80])
    return result


def format_condition(condition: str | None, score: float | None = None) -> str:
    """Текст для карточки: «great — очень хорошее, ... (8–9/10)»."""
    if not condition or condition not in CONDITIONS:
        return "не указано — уточняйте у продавца"
    label, description, score_range = CONDITIONS[condition]
    if condition in ("on_photos", "unknown"):
        return f"{label} — {description} ⚠️"
    if score is not None:
        score_text = f"{score:g}".replace(".", ",")
        return f"{score_text}/10 — {description}"
    return f"{label} — {description} ({score_range})"


def extract_all(text: str) -> dict:
    condition = extract_condition(text)
    category = guess_category(text)
    fields = {
        "brand": extract_brand(text),
        "size_label": extract_size(text),
        "price": extract_price(text),
        "category": category,
        "subcategory": guess_subcategory(text, category),
        "condition": condition["condition"],
        "condition_score": condition["score"],
        "is_sold": is_sold(text),
        "measurements": extract_measurements(text),
    }
    # Служебные посты («наличие паханов», анонсы, «скидки» без цен) — не товар:
    # непонятно что это, нет ни цены, ни размера, ни состояния
    looks_like_service_post = (
        fields["category"] == "other"
        and not fields["price"]
        and not fields["size_label"]
        and not fields["condition"]
        and not fields["measurements"]
    )
    fields["is_product"] = is_product_text(text) and not looks_like_service_post
    return fields


# ---------- Замеры изделия ----------
# В постах замеры почти всегда указаны «в половину» (вещь лежит на столе):
# «ширина 48» — это полуобхват груди, т. е. обхват изделия 96 см; «полупояс 41» — талия 82 см.
# Ключ → (регулярка названия, тип). Тип: half — всегда половина обхвата;
# auto — половина, если число небольшое (полуталия 41), иначе полный обхват (талия 82);
# length — длина как есть.
_MEASURE_NUM = r"(\d{2,3}(?:[.,]\d)?)(?:\s*[-–—]\s*(\d{2,3}(?:[.,]\d)?))?"
_MEASURE_KEYS = [
    # порядок важен: «длина по стельке» и «длина рукава» раньше просто «длины»
    ("insole", r"(?:длина\s+по\s+)?стельк[аеи]", "length"),
    ("sleeve", r"(?:длина\s+)?рукав(?:а)?", "length"),
    ("inseam", r"(?:длина\s+по\s+)?(?:шаговый|шагов\w*|шаг|внутренн\w+\s+шв\w*)", "length"),
    ("rise", r"(?:высота\s+)?посадк[аи]|подъ[её]м", "length"),
    (
        "length",
        r"длина(?:\s+(?:изделия|штанов|брюк|джинс\w*|по\s+спин\w*|по\s+боку|по\s+внешн\w+\s+шв\w*))?",
        "length",
    ),
    ("shoulders", r"плеч[иа]|ширина\s+плеч", "length"),
    (
        "chest",
        r"ширина(?:\s+по\s+груди)?|пог|п/о\s*груди|полуобхват\s+груди|подмых\w*|подмыш\w*"
        r"|от\s+подмыш\w+\s+до\s+подмыш\w+|грудь",
        "half",
    ),
    ("waist", r"полуталия|полупояс|пп|пот|п/о\s*тали[ия]|полуобхват\s+талии|талия|пояс", "auto"),
    ("hips", r"поб|п/о\s*б[её]дер|полуобхват\s+б[её]дер|б[её]дра", "auto"),
    ("thigh", r"б[её]дро|ширина\s+бедра", "length"),
    ("leg_opening", r"выход|низ\s+штанин\w*|ширина\s+низа", "length"),
]
_HALF_KEYS = {"полуталия", "полупояс", "пп", "пот", "поб"}
# «длина 60», «Длина - 103см», «п/о талии-42», а также «68 длина»
_MEASURE_LINE_RES = [
    (
        key,
        kind,
        re.compile(
            r"(?<![\w/])(" + pattern + r")\s*[:\-–—=]?\s*" + _MEASURE_NUM + r"\s*(?:см|cm)?",
            re.IGNORECASE,
        ),
    )
    for key, pattern, kind in _MEASURE_KEYS
]
_MEASURE_BEFORE_RES = [
    (
        key,
        kind,
        re.compile(
            r"(?<![\d.,])" + _MEASURE_NUM + r"\s*(?:см|cm)?\s+(" + pattern + r")(?![\w])",
            re.IGNORECASE,
        ),
    )
    for key, pattern, kind in _MEASURE_KEYS
    if key in ("length", "chest")
]
_STRETCH_RE = re.compile(
    r"тян\w*|стрейч|stretch|эластичн\w*|резинк\w*|затян\w*|утяжк\w*|регулир\w*|кулиск\w*",
    re.IGNORECASE,
)
_ANY_WAIST_RE = re.compile(
    r"(?:талия|пояс)\s*[:\-–—]?\s*(?:любая|на\s+резинке|резинка)", re.IGNORECASE
)
_OUTERWEAR_RE = re.compile(
    r"куртк|пальто|пуховик|парк[аи]|бомбер|ветровк|плащ|тренч|анорак|jacket|coat|parka|puffer",
    re.IGNORECASE,
)
# Пределы правдоподобных значений полного обхвата / длины, см
_MEASURE_LIMITS = {
    "chest": (60, 180),
    "waist": (50, 160),
    "hips": (70, 180),
    "length": (15, 150),
    "sleeve": (15, 100),
    "inseam": (40, 110),
    "rise": (15, 45),
    "shoulders": (30, 70),
    "thigh": (15, 50),
    "leg_opening": (10, 60),
    "insole": (18, 33),
}


def _to_float(value: str | None) -> float | None:
    return float(value.replace(",", ".")) if value else None


def _full_girth(key: str, label: str, kind: str, value: float) -> float:
    if kind == "half":
        return value * 2
    if kind == "auto":
        label = re.sub(r"\s+", "", label.lower())
        if label in _HALF_KEYS or label.startswith(("п/о", "полуобхват")):
            return value * 2
        # «талия 41» — в постах это почти всегда полуталия; полный обхват был бы ≥ 55
        threshold = 55 if key == "waist" else 75
        return value * 2 if value < threshold else value
    return value


def extract_measurements(text: str) -> dict:
    """
    Замеры изделия из текста поста. Обхваты (chest, waist, hips) — ПОЛНЫЕ, в см
    (полуобхваты из поста умножены на 2); длины — как в посте.
    Для диапазона «талия 39-45 (тянется)» дополнительно waist_max.
    Флаги: stretch — тянется / на резинке / можно затянуть; any_waist — «талия любая»;
    outerwear — верхняя одежда (у неё больше свободы по груди).
    """
    result: dict = {}
    if not text:
        return result
    for line in text.splitlines():
        line = line.strip()
        if not line or len(line) > 60:  # длинные строки — описание, а не замеры
            continue
        taken = []
        for key, kind, regex in _MEASURE_LINE_RES:
            for m in regex.finditer(line):
                if any(a < m.end() and m.start() < b for a, b in taken):
                    continue  # этот кусок строки уже разобран более точным ключом
                taken.append((m.start(), m.end()))
                if key in result:
                    continue
                low, high = _to_float(m.group(2)), _to_float(m.group(3))
                label = m.group(1)
                low = _full_girth(key, label, kind, low)
                high = _full_girth(key, label, kind, high) if high else None
                lo_lim, hi_lim = _MEASURE_LIMITS[key]
                if not lo_lim <= low <= hi_lim:
                    continue
                result[key] = low
                if high and high > low:
                    result[f"{key}_max"] = high
        for key, kind, regex in _MEASURE_BEFORE_RES:
            m = regex.search(line)
            if m and key not in result and not any(a < m.end() and m.start() < b for a, b in taken):
                value = _full_girth(key, m.group(3), kind, _to_float(m.group(1)))
                if _MEASURE_LIMITS[key][0] <= value <= _MEASURE_LIMITS[key][1]:
                    result[key] = value
    if _ANY_WAIST_RE.search(text):
        result["any_waist"] = True
    if result and _STRETCH_RE.search(text):
        result["stretch"] = True
    if _OUTERWEAR_RE.search(text):
        result["outerwear"] = True
    if not any(k in result for k in _MEASURE_LIMITS):
        return {}
    return result


_MEASURE_TITLES = [
    ("length", "длина"),
    ("chest", "грудь"),
    ("shoulders", "плечи"),
    ("sleeve", "рукав"),
    ("waist", "талия"),
    ("hips", "бёдра"),
    ("thigh", "бедро"),
    ("rise", "посадка"),
    ("inseam", "шаговый"),
    ("leg_opening", "выход"),
    ("insole", "стелька"),
]


def format_measurements(m: dict | None) -> str:
    """«длина 60, грудь 96 (обхват)» — для карточки."""
    if not m:
        return ""
    parts = []
    for key, title in _MEASURE_TITLES:
        if key in m:
            value = f"{m[key]:g}".replace(".", ",")
            if f"{key}_max" in m:
                value += "–" + f"{m[key + '_max']:g}".replace(".", ",")
            if key in ("chest", "waist", "hips"):
                value += " в обхвате"
            parts.append(f"{title} {value}")
    return ", ".join(parts)
