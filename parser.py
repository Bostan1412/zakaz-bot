"""Разбор свободного текста заказа Эмиля на позиции."""
import re
from datetime import date, timedelta
from difflib import SequenceMatcher

from catalog import ITEMS, STOPWORDS

_DIGRAPHS = [("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("yo", "ё"), ("ya", "я"), ("yu", "ю"),
             ("ts", "ц"), ("kh", "х"), ("o'", "о"), ("g'", "г")]
_SINGLE = dict(zip("abcdefghijklmnopqrstuvwxyz",
                   "абкдефгхижклмнопкрстуввхйз"))
assert len(_SINGLE) == 26

DATE_WORDS = ("сегодня", "суббот", "воскрес", "понедельн", "вторник", "сред", "четверг", "пятниц",
              "послезавтра")
SKIP_PREFIXES = ("общ", "итог", "всего")

QTY_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(кг|kg|шт|g|г|л)\b\.?", re.I)
QTY_ANY = re.compile(r"(?<![№\d])(\d+(?:[.,]\d+)?)(?!\s*%)")
NUMBER_SIGN = re.compile(r"№\s*\d+")


def translit(s: str) -> str:
    s = s.lower()
    for a, b in _DIGRAPHS:
        s = s.replace(a, b)
    return "".join(_SINGLE.get(ch, ch) for ch in s)


def normalize(s: str) -> str:
    s = translit(s).replace("ё", "е")
    s = re.sub(r"[^а-я0-9=\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _word_matches(word: str, stem: str) -> bool:
    if stem.startswith("="):
        return word == stem[1:]
    if word.startswith(stem):
        return True
    return False


def _word_fuzzy(word: str, stem: str) -> bool:
    """Совпадение с опечаткой: только для длинных основ и слов не короче основы."""
    if stem.startswith("=") or len(stem) < 4 or len(word) < len(stem) or word[:1] != stem[:1]:
        return False
    return SequenceMatcher(None, word[:len(stem)], stem).ratio() >= 0.75


def _pattern_score(words, pattern):
    total = 0.0
    for stem in pattern:
        weight = 0.5 if stem.startswith("=") else 1.0
        if any(_word_matches(w, stem) for w in words):
            total += len(stem.lstrip("=")) * weight
        elif any(_word_fuzzy(w, stem) for w in words):
            total += len(stem) * 0.6      # опечатка весит меньше точного совпадения
        else:
            return 0
    return total


def match_item(name: str, learned: dict | None = None):
    """Возвращает (key, None) при уверенном совпадении, (None, [кандидаты]) иначе."""
    norm = normalize(name)
    if learned and norm in learned:
        return learned[norm], []
    words = norm.split()
    scores = {}
    for key, (_, _, patterns) in ITEMS.items():
        best = max((_pattern_score(words, p) for p in patterns), default=0)
        if best:
            scores[key] = best
    if not scores:
        return None, suggest(norm)
    top = max(scores.values())
    leaders = [k for k, v in scores.items() if v == top]
    if len(leaders) == 1:
        return leaders[0], []
    return None, leaders


def suggest(norm: str, n: int = 3):
    """Ближайшие позиции для непонятной строки (для кнопок)."""
    words = [w for w in norm.split() if w not in STOPWORDS and not w.isdigit()]
    if not words:
        return []
    res = []
    for key, (_, title, patterns) in ITEMS.items():
        stems = [s.lstrip("=") for p in patterns for s in p] + normalize(title).split()
        best = max(SequenceMatcher(None, w[:len(s) + 1], s).ratio() for w in words for s in stems)
        res.append((best, key))
    res.sort(reverse=True)
    return [k for score, k in res[:n] if score >= 0.4]


def parse_qty(line: str):
    """(количество, единица, строка без количества)."""
    clean = NUMBER_SIGN.sub(" ", line)
    clean = re.sub(r"\b0\s+(\d)\s*(кг|kg)", r"0,\1 \2", clean, flags=re.I)
    clean = re.sub(r"(росто|роста|rosta|rosto)\s*-?\s*41", r"\1", clean, flags=re.I)
    m = None
    for m_ in QTY_UNIT.finditer(clean):
        m = m_
    unit = "кг"
    if m:
        unit = "шт" if m.group(2).lower() == "шт" else "кг"
        if m.group(2).lower() in ("g", "г"):
            unit = "г"
    else:
        found = list(QTY_ANY.finditer(clean))
        if not found:
            return None, None, line
        m = found[-1]
    qty = float(m.group(1).replace(",", "."))
    rest = (clean[:m.start()] + " " + clean[m.end():]).strip()
    return qty, unit, rest


def fmt_qty(qty: float, unit: str) -> str:
    q = int(qty) if qty == int(qty) else str(qty).replace(".", ",")
    return f"{q} {unit}"


DATE_RE = re.compile(r"\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b")
DATE_PARTS = re.compile(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b")
WEEKDAY_STEMS = [("понедельн", 0), ("вторник", 1), ("сред", 2), ("четверг", 3), ("пятниц", 4),
                 ("суббот", 5), ("воскресен", 6)]


def detect_day(line: str, base: date | None):
    """Какой день упомянут в строке.

    None — день не назван (значит, как обычно: завтра);
    "YYYY-MM-DD" — конкретная дата; "?" — названо несколько дней или не понять.
    """
    words = normalize(line).split()
    found = set()
    for m in DATE_PARTS.finditer(line):
        d, mth, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if not (1 <= d <= 31 and 1 <= mth <= 12):
            continue
        year = (int(y) + 2000 if y and len(y) == 2 else int(y)) if y else (base.year if base else None)
        try:
            dt = date(year, mth, d)
            if base and not y and dt < base - timedelta(days=60):
                dt = date(year + 1, mth, d)     # «05.01», сказанное в декабре
            found.add(dt.isoformat())
        except (TypeError, ValueError):
            found.add("?")
    if not found:
        for stem, wd in WEEKDAY_STEMS:
            if any(w.startswith(stem) for w in words):
                found.add((base + timedelta(days=(wd - base.weekday() - 1) % 7 + 1)).isoformat()
                          if base else "?")
        if "сегодня" in words or any(w.startswith("сегодняшн") for w in words):
            found.add(base.isoformat() if base else "?")
        if "послезавтра" in words:
            found.add((base + timedelta(days=2)).isoformat() if base else "?")
    if not found:
        return None
    if base and found == {(base + timedelta(days=1)).isoformat()}:
        return None                             # «на четверг», когда завтра и есть четверг
    return found.pop() if len(found) == 1 else "?"


def parse_message(text: str, learned: dict | None = None, base: date | None = None) -> dict:
    """Разбирает сообщение.

    Возвращает dict:
      items:   [{key, qty, unit, note, line, warn}]
      unknown: [{line, qty, unit, note, candidates, name}]
      comments:[строки без количества, похожие на пояснения]
      extra:   True, если это доп. заказ
      warn:    True, если в сообщении есть другая дата (сегодня, суббота, 13.11 …)
    У каждой позиции day: None — на завтра, "YYYY-MM-DD" — на этот день, "?" — непонятно.
    base — дата сообщения (по Ташкенту), от неё считаются «среда», «сегодня» и т. п.
    """
    result = {"items": [], "unknown": [], "comments": [], "extra": False, "warn": False}
    low = text.lower()
    if "доп" in low or "добав" in low or "до закаж" in low:
        result["extra"] = True
    pending_name = None          # «тимьян добавьте пожалуйста» + следующая строка «5 кг»
    section_day = None           # строка-заголовок «На среду:» действует на строки ниже
    for raw in text.splitlines():
        line = raw.strip().strip(";").strip()
        if not line or line.startswith("@"):
            continue
        nline = normalize(line)
        if nline.startswith(SKIP_PREFIXES):
            continue
        line_day = detect_day(line, base)
        if line_day is not None:
            result["warn"] = True
        if not QTY_UNIT.search(line) and (line_day is not None or re.search(r"\bзавтра\b", nline)) \
                and not parse_qty(line)[0] or (DATE_RE.search(line) and not QTY_UNIT.search(line)):
            section_day = line_day                   # заголовок «На среду:», «пятница 13.11.26», «На завтра»
            if line_day is not None:
                result["comments"].append(line)
            continue
        if len(nline.split()) > 8 and not QTY_UNIT.search(line):
            result["comments"].append(line)           # длинное пояснение, а не позиция
            continue
        qty, unit, rest = parse_qty(line)
        if qty is None:
            key, _ = match_item(rest, learned)
            pending_name = rest if key else None
            if key or len(nline.split()) >= 3 and not _is_greeting(nline):
                result["comments"].append(line)
            continue
        note_parts = re.findall(r"\(([^)]*)\)", rest)
        name = re.sub(r"\([^)]*\)", " ", rest)
        if not normalize(name) and pending_name:
            name = pending_name                       # количество на отдельной строке
            if result["comments"] and result["comments"][-1].endswith(pending_name.strip()):
                result["comments"].pop()
        pending_name = None
        key, cands = match_item(name, learned)
        if key is None and len(normalize(name).split()) > 6:
            result["comments"].append(line)   # длинная фраза с числом — это пояснение
            continue
        note = "; ".join(p.strip() for p in note_parts if p.strip())
        tail = normalize(name)
        for kw, word in (("охл", "охлаждённый"), ("зам", "замороженный")):
            if re.search(rf"\b{kw}", tail) and word not in note:
                note = (note + "; " if note else "") + word
        check = any(not re.match(r"^(охл|зам|круп|свеж)", normalize(p_)) for p_ in note_parts if p_.strip())
        alert = None
        if key == "salmon":                     # лосось заказываем только охлаждённый
            rest_notes = [p_.strip() for p_ in note_parts
                          if p_.strip() and not re.search(r"зам|охл", normalize(p_))]
            note = "; ".join(["охлаждённый"] + rest_notes)
            if re.search(r"\bзам", normalize(line)):
                check = True
                alert = "⚠️ Эмиль написал «зам» — поставщику уходит «охлаждённый»"
        day = line_day if line_day is not None else section_day
        if key:
            result["items"].append({"key": key, "qty": qty, "unit": unit, "note": note, "line": line,
                                    "check": check, "day": day, "alert": alert})
        else:
            result["unknown"].append({"line": line, "qty": qty, "unit": unit, "note": note,
                                      "candidates": cands, "name": normalize(name), "day": day})
    return result


def _is_greeting(nline: str) -> bool:
    return bool(re.match(r"^(д?обр|здрав|ассал|ассалому|салом|хормелар|на завтра|на сегодня|"
                         r"прошу|спасибо|рахмат|доп заказ|до закаж|сейчас|минутку|"
                         r"примите|все|нет|да|ок)", nline))
