"""Разбор свободного текста заказа Эмиля на позиции."""
import re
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


def parse_message(text: str, learned: dict | None = None) -> dict:
    """Разбирает сообщение.

    Возвращает dict:
      items:   [{key, qty, unit, note, line, warn}]
      unknown: [{line, qty, unit, note, candidates, name}]
      comments:[строки без количества, похожие на пояснения]
      extra:   True, если это доп. заказ
      warn:    True, если в сообщении есть другая дата (сегодня, суббота, 13.11 …)
    """
    result = {"items": [], "unknown": [], "comments": [], "extra": False, "warn": False}
    low = text.lower()
    if "доп" in low or "добав" in low or "до закаж" in low:
        result["extra"] = True
    pending_name = None          # «тимьян добавьте пожалуйста» + следующая строка «5 кг»
    for raw in text.splitlines():
        line = raw.strip().strip(";").strip()
        if not line or line.startswith("@"):
            continue
        nline = normalize(line)
        if nline.startswith(SKIP_PREFIXES):
            continue
        if any(w in nline for w in DATE_WORDS) or DATE_RE.search(line):
            result["warn"] = True
            if DATE_RE.search(line) and not QTY_UNIT.search(line):
                result["comments"].append(line)      # заголовок вида «пятница 13.11.26»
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
        if key:
            result["items"].append({"key": key, "qty": qty, "unit": unit, "note": note, "line": line,
                                    "check": check})
        else:
            result["unknown"].append({"line": line, "qty": qty, "unit": unit, "note": note,
                                      "candidates": cands, "name": normalize(name)})
    return result


def _is_greeting(nline: str) -> bool:
    return bool(re.match(r"^(д?обр|здрав|ассал|ассалому|салом|хормелар|на завтра|на сегодня|"
                         r"прошу|спасибо|рахмат|доп заказ|до закаж|сейчас|минутку|"
                         r"примите|все|нет|да|ок)", nline))
