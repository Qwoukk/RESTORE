"""
Подбор размера по замерам профиля (S1-05) и отметка «подойдёт / не подойдёт» (S1-06).

Как считается размер по замерам тела:
  буква (XXS–XXXL) — по буквенному коду EN 13402-3: он задан по обхвату груди
      (женщины: S = 82–90 см, M = 90–98; мужчины: S = 86–94, M = 94–102);
  RU — половина обхвата груди: 88 → 44, 86 → 42–44 (между размерами — оба);
  EU — женский RU − 6 (RU 44 = EU 38), мужской EU = RU (обе системы — полуобхват груди);
  низ — по бёдрам и талии, пересчитанным в «эквивалентный обхват груди» по типовым
      пропорциям EN 13402-3 (женщины: грудь 88 ↔ талия 72 ↔ бёдра 96; мужчины: талия = грудь − 12);
  обувь — размер ноги из профиля считаем российским (RU), EU ≈ RU + 1.

Пример: обхват груди 86 см → S, RU 42–44, EU 36–38; по бирке может подойти и XS или M —
это зависит от бренда, поэтому соседний размер тоже считается «скорее подойдёт» с пояснением.
"""

import re

LETTERS = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL"]

# Буквенный код EN 13402-3: диапазоны обхвата груди, см (нижняя граница включительно).
# XXS–L — по стандарту; XL и больше у женщин — с тем же шагом, что у мужчин.
LETTER_RANGES = {
    "female": [
        ("XXS", 66, 74),
        ("XS", 74, 82),
        ("S", 82, 90),
        ("M", 90, 98),
        ("L", 98, 106),
        ("XL", 106, 114),
        ("XXL", 114, 126),
        ("XXXL", 126, 138),
    ],
    "male": [
        ("XXS", 70, 78),
        ("XS", 78, 86),
        ("S", 86, 94),
        ("M", 94, 102),
        ("L", 102, 110),
        ("XL", 110, 118),
        ("XXL", 118, 129),
        ("XXXL", 129, 141),
    ],
}
BOUNDARY_CM = 1  # у границы диапазона — оба размера («S/M»)
NEIGHBOR_CM = 4  # до соседнего размера ≤ 4 см — по бирке может подойти и он (зависит от бренда)

# Пересчёт талии и бёдер в «эквивалентный обхват груди» (типовые пропорции EN 13402-3)
EQUIV_CHEST = {
    "female": {"chest": 0, "hips": -8, "waist": 16},  # бюст 88 ↔ бёдра 96 ↔ талия 72
    "male": {"chest": 0, "hips": -6, "waist": 12},  # drop = талия − грудь = −12
}
# EU = RU − 6 (женские), EU = RU (мужские)
EU_OFFSET = {"female": 6, "male": 0}
# Размер джинсов W по RU-размеру низа (типовые таблицы магазинов)
W_SIZES = {
    "female": {
        38: [23, 24],
        40: [24, 25],
        42: [25, 26],
        44: [26, 27],
        46: [28, 29],
        48: [29, 30],
        50: [31, 32],
        52: [33, 34],
        54: [34, 36],
        56: [36, 38],
    },
    "male": {
        42: [27, 28],
        44: [28, 29],
        46: [30, 31],
        48: [31, 32],
        50: [33, 34],
        52: [34, 36],
        54: [36, 38],
        56: [38, 40],
        58: [40, 42],
    },
}

# Допустимые значения замеров (S1-04): (минимум, максимум)
RANGES = {
    "age": (12, 100),
    "height_cm": (120, 220),
    "chest_cm": (60, 160),
    "hips_cm": (60, 170),
    "waist_cm": (50, 160),
    "foot_size": (30, 50),
}


def _gender(user: dict) -> str:
    return "male" if (user or {}).get("gender") == "male" else "female"


def equivalent_chest(value: float, kind: str, gender: str) -> float:
    return float(value) + EQUIV_CHEST[gender][kind]


def letters_for_chest(chest: float, gender: str, tolerance: float = BOUNDARY_CM) -> list[str]:
    """Буквы EN 13402 для обхвата груди; у границы (± tolerance) — оба соседних размера."""
    ranges = LETTER_RANGES[gender]
    if chest < ranges[0][1]:
        return [ranges[0][0]]
    if chest >= ranges[-1][2]:
        return [ranges[-1][0]]
    return [name for name, lo, hi in ranges if lo - tolerance <= chest <= hi + tolerance]


def ru_for_chest(chest: float) -> list[int]:
    """RU = половина обхвата груди, только чётные: 88 → [44], 86 → [42, 44], 87 → [44]."""
    half = chest / 2
    return [n for n in range(36, 72, 2) if abs(n - half) <= 1]


def sizes_for_girth(value: float, kind: str, gender: str) -> dict:
    """{"letters": core, "letters_wide": с соседними размерами, "ru": [...], "eu": [...]} для обхвата тела."""
    chest = equivalent_chest(value, kind, gender)
    ru = ru_for_chest(chest)
    return {
        "letters": letters_for_chest(chest, gender),
        "letters_wide": letters_for_chest(chest, gender, NEIGHBOR_CM),
        "ru": ru,
        "eu": [n - EU_OFFSET[gender] for n in ru],
    }


def profile_sizes(user: dict) -> dict:
    """
    {"top": {"letters", "letters_wide", "ru", "eu"} | None,
     "bottom": {... + "w": [...]} | None,
     "shoes": {"ru": float, "eu": float} | None}
    Низ считается по бёдрам, а если указана талия — по обоим (берётся больший размер).
    """
    user = user or {}
    gender = _gender(user)
    result = {"top": None, "bottom": None, "shoes": None}
    if user.get("chest_cm"):
        result["top"] = sizes_for_girth(user["chest_cm"], "chest", gender)
    if user.get("hips_cm") or user.get("waist_cm"):
        candidates = []
        if user.get("hips_cm"):
            candidates.append(equivalent_chest(user["hips_cm"], "hips", gender))
        if user.get("waist_cm"):
            candidates.append(equivalent_chest(user["waist_cm"], "waist", gender))
        bottom = sizes_for_girth(max(candidates), "chest", gender)
        bottom["w"] = sorted({x for n in bottom["ru"] for x in W_SIZES[gender].get(n, [])})
        result["bottom"] = bottom
    if user.get("foot_size"):
        ru = float(user["foot_size"])
        result["shoes"] = {"ru": ru, "eu": ru + 1}
    return result


# ---------- Размер из поста ----------
_LETTER_ALIASES = {"2XL": "XXL", "3XL": "XXXL", "2XS": "XXS"}
_ONE_SIZE = {"ONESIZE", "OS", "O/S", "ONE"}


def parse_post_size(size_label: str | None) -> dict | None:
    """
    «S/M», «XS-S» → {"kind": "letters", "values": ["S", "M"]};
    «ONE SIZE», «O/S» → {"kind": "onesize"};  «42», «37.5» → {"kind": "number", "value": 42.0}.
    """
    if not size_label:
        return None
    label = size_label.strip().upper()
    if label.replace(" ", "") in _ONE_SIZE:
        return {"kind": "onesize"}
    parts = [p for p in re.split(r"\s*[/\-]\s*", label) if p]
    parts = [_LETTER_ALIASES.get(p, p) for p in parts]
    if parts and all(p in LETTERS for p in parts):
        idx = sorted(LETTERS.index(p) for p in parts)
        return {"kind": "letters", "values": LETTERS[idx[0] : idx[-1] + 1]}
    try:
        return {"kind": "number", "value": float(label.replace(",", "."))}
    except ValueError:
        return None


# ---------- Отметка «подойдёт / не подойдёт» ----------
FITS, NO_FIT, UNKNOWN, NO_PROFILE = "fits", "no", "unknown", "no_profile"
NEIGHBOR = (
    "neighbor"  # внутреннее: бирка на соседний размер — наружу отдаётся как FITS с пояснением
)


def _label_verdict(user: dict | None, size_label: str | None, category: str | None) -> str:
    """Отметка по размеру с бирки («S/M», «44», «42 EU»)."""
    if not user:
        return NO_PROFILE
    post_size = parse_post_size(size_label)
    if post_size is None:
        return UNKNOWN
    if post_size["kind"] == "onesize":
        return FITS
    sizes = profile_sizes(user)
    category = category or "other"

    if category == "shoes":
        if post_size["kind"] != "number":
            return UNKNOWN
        if not sizes["shoes"]:
            return NO_PROFILE
        n = post_size["value"]
        if not 30 <= n <= 50:
            return UNKNOWN
        # Размер ноги RU 38 → подходят 37,5…39 (EU у многих брендов на единицу больше)
        lo, hi = sizes["shoes"]["ru"] - 0.5, sizes["shoes"]["eu"]
        return FITS if lo <= n <= hi else NO_FIT

    if category == "accessories":
        return UNKNOWN  # у аксессуаров размер по замерам тела не сопоставить

    part = "bottom" if category == "bottom" else "top"
    mine = sizes[part]
    if not mine:
        return NO_PROFILE
    if post_size["kind"] == "letters":
        if set(post_size["values"]) & set(mine["letters"]):
            return FITS
        if set(post_size["values"]) & set(mine["letters_wide"]):
            return NEIGHBOR
        return NO_FIT

    n = post_size["value"]
    if n != int(n):
        return UNKNOWN  # «42.5» у одежды — скорее обувь, перепутанная категория
    n = int(n)
    candidates = set(mine["ru"]) | set(mine["eu"]) | set(mine.get("w", []))
    plausible = 23 <= n <= 60 if part == "bottom" else 32 <= n <= 60
    if not plausible:
        return UNKNOWN
    return FITS if n in candidates else NO_FIT


# ---------- Подбор по замерам изделия ----------
# Замеры из поста — это размеры ВЕЩИ, а в профиле — замеры ТЕЛА. Вещь всегда шире тела
# на «прибавку на свободное облегание». Прибавки взяты из практики конструирования одежды:
# по груди у трикотажа/толстовок прямого силуэта ≈ 6–10 см, у верхней одежды больше;
# по талии у брюк ≈ 0–4 см (джинсы сидят на талии почти без запаса).
EASE = {
    # (типичная прибавка — для оценки размера, минимум, максимум «ещё подойдёт», порог «свободно»)
    "top": (6, -2, 16, 10),
    "outerwear": (12, 2, 24, 18),
    "waist": (0, -2, 5, None),
    "hips": (6, 0, 18, None),
}
STRETCH_BONUS = 4  # тянется / на резинке — можно на столько меньше
# Длина брюк по боковому шву ≈ 0,62 роста, шаговый шов ≈ 0,46 роста
PANTS_LENGTH_RATIO = 0.62
INSEAM_RATIO = 0.46
LENGTH_TOO_SHORT, LENGTH_TOO_LONG = -6, 10  # см от ожидаемой длины
SHORTS_MAX_LENGTH = 70  # короче — шорты/юбка, длину с ростом не сравниваем


def _parse_measurements(m) -> dict:
    if not m:
        return {}
    if isinstance(m, str):
        import json

        try:
            return json.loads(m) or {}
        except ValueError:
            return {}
    return dict(m)


parse_measurements = _parse_measurements


def user_waist(user: dict) -> tuple[float | None, bool]:
    """Обхват талии пользователя: из профиля или оценка по бёдрам. Возвращает (см, это_оценка)."""
    if user.get("waist_cm"):
        return float(user["waist_cm"]), False
    if user.get("hips_cm"):
        g = EQUIV_CHEST[_gender(user)]
        return float(user["hips_cm"]) + g["hips"] - g[
            "waist"
        ], True  # бёдра 96 → талия 72 (женщины)
    return None, True


def _letters_for_body(body: float, gender: str, kind: str) -> list[str]:
    return letters_for_chest(equivalent_chest(body, kind, gender), gender)


def estimate_size_from_measurements(m, category: str | None, gender: str = "female") -> list[str]:
    """Примерный буквенный размер вещи по её замерам: ширина 48 (обхват 96) → S/M."""
    m = _parse_measurements(m)
    if category == "bottom":
        if m.get("waist"):
            # у тянущегося пояса «32-36» практический размер — по верхней границе
            waist = m.get("waist_max", m["waist"])
            return _letters_for_body(waist - EASE["waist"][0], gender, "waist")
        if m.get("hips"):
            return _letters_for_body(m["hips"] - EASE["hips"][0], gender, "hips")
        return []
    if category in ("top", "other", None) and m.get("chest"):
        ease = EASE["outerwear" if m.get("outerwear") else "top"][0]
        return _letters_for_body(m["chest"] - ease, gender, "chest")
    return []


def _measure_assessment(user: dict, m: dict, category: str) -> dict | None:
    """
    Отметка по замерам изделия. None — замеров для этой категории нет, тогда смотрим бирку.
    Возвращает {"verdict", "notes": [пояснения]}.
    """
    notes, verdict = [], None
    stretch = STRETCH_BONUS if m.get("stretch") else 0

    if category in ("top", "other") and m.get("chest"):
        if not user.get("chest_cm"):
            return {"verdict": NO_PROFILE, "notes": []}
        typical, lo, hi, loose = EASE["outerwear" if m.get("outerwear") else "top"]
        ease = m["chest"] - float(user["chest_cm"])
        if ease < lo - stretch:
            verdict = NO_FIT
            notes.append(f"по груди мала: {_num(m['chest'])} см в обхвате")
        elif ease > hi:
            verdict = NO_FIT
            notes.append(f"по груди сильно велика: {_num(m['chest'])} см в обхвате")
        else:
            verdict = FITS
            if ease > loose:
                notes.append("сядет свободно / оверсайз")
        return {"verdict": verdict, "notes": notes}

    if category != "bottom":
        return None
    if not any(k in m for k in ("waist", "hips", "length", "inseam", "any_waist")):
        return None
    checks = []

    if m.get("any_waist"):
        checks.append(FITS)
    elif m.get("waist"):
        waist, estimated = user_waist(user)
        if waist is None:
            return {"verdict": NO_PROFILE, "notes": []}
        _, lo, hi, _ = EASE["waist"]
        w_min, w_max = m["waist"], m.get("waist_max", m["waist"])
        # подходит, если талия пользователя попадает в [изделие − hi, изделие_max − lo + тянется]
        if waist > w_max - lo + stretch:
            checks.append(NO_FIT)
            notes.append(f"по талии мала: {_num(w_max)} см в обхвате")
        elif waist < w_min - hi:
            checks.append(NO_FIT)
            notes.append(f"по талии велика: {_num(w_min)} см в обхвате")
        else:
            checks.append(FITS)
        if estimated and checks[-1] != FITS:
            notes[-1] += " (талию оценил по бёдрам — укажите её в профиле)"
    if m.get("hips") and user.get("hips_cm"):
        _, lo, hi, _ = EASE["hips"]
        ease = m["hips"] - float(user["hips_cm"])
        if ease < lo - stretch:
            checks.append(NO_FIT)
            notes.append(f"по бёдрам мала: {_num(m['hips'])} см в обхвате")
        elif ease > hi:
            checks.append(NO_FIT)
            notes.append(f"по бёдрам велика: {_num(m['hips'])} см в обхвате")
        else:
            checks.append(FITS)

    height = user.get("height_cm")
    if height and m.get("length") and m["length"] >= SHORTS_MAX_LENGTH:
        diff = m["length"] - PANTS_LENGTH_RATIO * float(height)
        for_height = round(m["length"] / PANTS_LENGTH_RATIO / 5) * 5
        if diff > LENGTH_TOO_LONG:
            checks.append(NO_FIT)
            notes.append(f"длинные: {_num(m['length'])} см — на рост ~{for_height}")
        elif diff < LENGTH_TOO_SHORT:
            checks.append(NO_FIT)
            notes.append(f"короткие: {_num(m['length'])} см — на рост ~{for_height}")
        else:
            checks.append(FITS)
    elif height and m.get("inseam"):
        diff = m["inseam"] - INSEAM_RATIO * float(height)
        if diff > LENGTH_TOO_LONG or diff < LENGTH_TOO_SHORT:
            checks.append(NO_FIT)
            notes.append(f"шаговый шов {_num(m['inseam'])} см не под ваш рост")
        else:
            checks.append(FITS)

    if not checks:
        return None
    # По обхватам ничего не известно, только длина — этого мало, чтобы сказать «подойдёт»
    has_girth = m.get("any_waist") or m.get("waist") or (m.get("hips") and user.get("hips_cm"))
    if NO_FIT in checks:
        verdict = NO_FIT
    elif has_girth:
        verdict = FITS
    else:
        return None
    return {"verdict": verdict, "notes": notes}


def fit_assessment(
    user: dict | None, size_label: str | None, category: str | None, measurements=None
) -> dict:
    """
    {"verdict": fits|no|unknown|no_profile, "notes": [...], "estimated": ["S", "M"] | [], "by": "measurements"|"label"}
    Замеры изделия точнее бирки (у винтажа бирки «плавают»), поэтому при наличии замеров решают они.
    """
    category = category or "other"
    m = _parse_measurements(measurements)
    estimated = estimate_size_from_measurements(m, category, _gender(user or {})) if m else []
    if not user:
        return {"verdict": NO_PROFILE, "notes": [], "estimated": estimated, "by": "label"}
    if m and category not in ("shoes", "accessories"):
        result = _measure_assessment(user, m, category)
        if result is not None:
            return {**result, "estimated": estimated, "by": "measurements"}
    verdict = _label_verdict(user, size_label, category)
    notes = []
    if verdict == NEIGHBOR:
        verdict = FITS
        notes.append(f"на бирке {size_label} — у части брендов это ваш размер, сверьте замеры")
    return {"verdict": verdict, "notes": notes, "estimated": estimated, "by": "label"}


def _part(category: str | None) -> str:
    return "bottom" if category == "bottom" else "top"


def fit_verdict(
    user: dict | None, size_label: str | None, category: str | None, measurements=None
) -> str:
    """fits — скорее подойдёт, no — скорее нет, unknown — размер не указан/не понять, no_profile — нет замеров."""
    return fit_assessment(user, size_label, category, measurements)["verdict"]


def has_size_info(size_label: str | None, measurements=None, category: str | None = None) -> bool:
    """Есть бирка или замеры, по которым можно судить о размере (для is_structured)."""
    if size_label:
        return True
    m = _parse_measurements(measurements)
    if category == "bottom":
        return bool(m.get("waist") or m.get("hips") or m.get("any_waist"))
    return bool(m.get("chest") or m.get("waist") or m.get("hips"))


def _num(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def _letters_text(letters: list[str]) -> str:
    return "/".join(letters)


def _range_text(values: list) -> str:
    if not values:
        return ""
    values = sorted(values)
    return f"{values[0]}–{values[-1]}" if len(values) > 1 else str(values[0])


def _apparel_size_text(size: dict, *, include_jeans=False) -> str:
    letters = _letters_text(size["letters"])
    ranges = [("RU", size["ru"]), ("EU", size["eu"])]
    if include_jeans:
        ranges.append(("W", size["w"]))
    details = ", ".join(f"{scale} {_range_text(values)}" for scale, values in ranges if values)
    if details:
        return f"{letters} ({details})" if letters else details
    return letters


def your_size_text(user: dict | None, category: str | None) -> str:
    """«S/M (RU 44–46)» — ваш размер для категории товара."""
    sizes = profile_sizes(user or {})
    if category == "shoes":
        s = sizes["shoes"]
        return _num(s["ru"]) if s else ""
    s = sizes["bottom" if category == "bottom" else "top"]
    if not s:
        return ""
    return _apparel_size_text(s)


def fit_label(
    user: dict | None, size_label: str | None, category: str | None, measurements=None
) -> str:
    """Строка для карточки товара."""
    a = fit_assessment(user, size_label, category, measurements)
    verdict = a["verdict"]
    mine = your_size_text(user, category)
    details = list(a["notes"])
    if a["by"] == "measurements" and a["estimated"]:
        details.insert(0, f"по замерам ≈ {_letters_text(a['estimated'])}")
    if mine:
        details.append(f"ваш размер {mine}")
    suffix = f" ({'; '.join(details)})" if details else ""
    if verdict == FITS:
        return f"✅ Скорее подойдёт{suffix}"
    if verdict == NO_FIT:
        return f"❌ Скорее не подойдёт{suffix}"
    if verdict == NO_PROFILE:
        return "👤 Заполните замеры в профиле — подскажу, подойдёт ли"
    if a["estimated"]:
        return f"❔ По замерам ≈ {_letters_text(a['estimated'])}, точнее — уточняйте у продавца"
    return "❔ Размер не указан — уточняйте у продавца"


def profile_sizes_text(user: dict) -> str:
    """Сводка для /profile: «верх S/M (RU 44–46), низ M (RU 46, W 28–29), обувь 38»."""
    sizes = profile_sizes(user)
    parts = []
    if sizes["top"]:
        parts.append(f"верх {_apparel_size_text(sizes['top'])}")
    if sizes["bottom"]:
        parts.append(f"низ {_apparel_size_text(sizes['bottom'], include_jeans=True)}")
    if sizes["shoes"]:
        parts.append(f"обувь {_num(sizes['shoes']['ru'])}")
    return ", ".join(parts) or "—"
