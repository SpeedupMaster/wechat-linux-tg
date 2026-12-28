"""Zero-dependency Chinese Pinyin initials & ranked contact/member search matcher.

Uses GB2312 Level-1 Hanzi pinyin boundaries (3,755 most common simplified characters,
strictly pinyin-ordered) plus polyphonic surname overrides and frequent Level-2 Hanzi.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

# GB2312 Level-1 Hanzi pinyin boundaries (strictly pinyin-ordered).
_GBK_PINYIN_BOUNDS: tuple[tuple[int, str], ...] = (
    (0xB0A1, "A"),
    (0xB0C5, "B"),
    (0xB2C1, "C"),
    (0xB4EE, "D"),
    (0xB6EA, "E"),
    (0xB7A2, "F"),
    (0xB8C1, "G"),
    (0xB9FE, "H"),
    (0xBBF7, "J"),
    (0xBFA6, "K"),
    (0xC0AC, "L"),
    (0xC2E8, "M"),
    (0xC4C3, "N"),
    (0xC5B6, "O"),
    (0xC5BE, "P"),
    (0xC6DA, "Q"),
    (0xC8BB, "R"),
    (0xC8F6, "S"),
    (0xCBFA, "T"),
    (0xCDDA, "W"),
    (0xCEF4, "X"),
    (0xD1B9, "Y"),
    (0xD4D1, "Z"),
)

# Polyphonic surnames & frequent Level-2 Hanzi (surnames + modern given-name characters).
_EXTRA_PINYIN_INITIALS: dict[str, str] = {
    # Common polyphonic surnames
    "曾": "Z", "单": "S", "仇": "Q", "查": "Z", "区": "O", "解": "X", "朴": "P",
    "盖": "G", "乐": "Y", "种": "C", "繁": "P", "秘": "B", "冼": "X", "覃": "Q",
    "折": "S", "尉": "Y", "翟": "Z", "缪": "M", "柏": "B", "晟": "S", "长": "C",
    "重": "C", "沈": "S", "叶": "Y",
    # GB2312 Level-2 surnames
    "褚": "C", "窦": "D", "滕": "T", "邬": "W", "臧": "Z", "闵": "M", "昝": "Z",
    "裘": "Q", "贲": "B", "嵇": "J", "荀": "X", "於": "Y", "芮": "R", "羿": "Y",
    "邴": "B", "隗": "W", "宓": "M", "郗": "X", "栾": "L", "钭": "T", "郜": "G",
    "邰": "T", "蔺": "L", "胥": "X", "莘": "S", "逄": "P", "郦": "L", "璩": "Q",
    "濮": "P", "扈": "H", "郏": "J", "晏": "Y", "瞿": "Q", "庾": "Y", "暨": "J",
    "阙": "Q", "殳": "S", "夔": "K", "厍": "S", "晁": "C", "訾": "Z", "阚": "K",
    "乜": "N", "蒯": "K", "竺": "Z", "逯": "L", "岑": "C", "闫": "Y", "佟": "T",
    "佘": "S", "谌": "C", "亓": "Q", "仝": "T", "鄢": "Y", "佴": "N", "沐": "M",
    # Frequent modern given-name / Traditional Hanzi characters
    "梓": "Z", "宸": "C", "茗": "M", "岚": "L", "曜": "Y", "璟": "J", "皓": "H",
    "昊": "H", "鑫": "X", "淼": "M", "焱": "Y", "垚": "Y", "琪": "Q", "婷": "T",
    "婧": "J", "婕": "J", "茜": "Q", "萱": "X", "怡": "Y", "馨": "X", "昱": "Y",
    "晔": "Y", "曦": "X", "晖": "H", "炫": "X", "璇": "X", "瑜": "Y", "瑾": "J",
    "睿": "R", "哲": "Z", "瀚": "H", "涵": "H", "轩": "X", "泽": "Z", "恺": "K",
    "祺": "Q", "瑞": "R", "瑶": "Y", "璐": "L", "薇": "W", "菲": "F", "楠": "N",
    "榕": "R", "栩": "X", "桐": "T", "桦": "H", "霖": "L", "雯": "W", "霏": "F",
    "霆": "T", "骁": "X", "骏": "J", "骐": "Q", "麟": "L", "麒": "Q",
    "張": "Z", "陳": "C", "劉": "L", "楊": "Y", "黃": "H", "趙": "Z", "吳": "W",
    "鄭": "Z", "孫": "S", "馬": "M", "朱": "Z", "胡": "H", "許": "X", "鄧": "D",
}


@lru_cache(maxsize=4096)
def char_pinyin_initial(ch: str) -> str:
    """Return uppercase `'A'`..`'Z'`, digit `'0'`..`'9'`, or `'#'` for a single character."""
    if not ch:
        return "#"
    c = ch[0]
    if "a" <= c <= "z" or "A" <= c <= "Z":
        return c.upper()
    if "0" <= c <= "9":
        return c
    hit = _EXTRA_PINYIN_INITIALS.get(c)
    if hit:
        return hit
    try:
        raw = c.encode("gb2312")
    except UnicodeEncodeError:
        return "#"
    if len(raw) != 2:
        return "#"
    code = (raw[0] << 8) | raw[1]
    if code < 0xB0A1 or code > 0xD7F9:
        return "#"
    letter = "#"
    for bound, cand in _GBK_PINYIN_BOUNDS:
        if code >= bound:
            letter = cand
        else:
            break
    return letter


@lru_cache(maxsize=2048)
def pinyin_initials(text: str, *, py_hint: str = "") -> str:
    """Return lowercase pinyin/alphanumeric initials for `text` (e.g. `'张三'` -> `'zs'`)."""
    hint = "".join(ch for ch in (py_hint or "").strip().lower() if ch.isalnum())
    computed = "".join(
        ini.lower()
        for ch in (text or "").strip()[:48]
        if (ini := char_pinyin_initial(ch)) != "#"
    )
    if hint and hint != computed:
        return f"{computed} {hint}".strip()
    return computed


def match_contact_score(item: dict[str, Any], query: str) -> int | None:
    """Return a match rank (lower = better match) if `item` matches `query`, else `None`.

    Supports multi-token space-separated queries across remark, display_name, nickname,
    alias, wxid, full pinyin (`quan_pin`), and zero-dep pinyin initials (`zs` -> `张三`).
    """
    q = (query or "").strip().lower()
    if not q:
        return 100

    terms = [t for t in q.split() if t]
    if not terms:
        return 100

    wxid = str(item.get("wxid") or item.get("id") or "").strip()
    remark = str(item.get("remark") or "").strip()
    disp = str(item.get("display_name") or "").strip()
    nickname = str(item.get("nickname") or "").strip()
    alias = str(item.get("alias") or "").strip()
    quan_pin = str(item.get("quan_pin") or item.get("quanPin") or "").strip().lower()
    py_hint = str(item.get("pinyin_initial") or item.get("pyInitial") or "").strip().lower()

    primary_names = [s for s in (remark, disp, nickname) if s]
    py_fields = [pinyin_initials(s, py_hint=py_hint) for s in primary_names]
    if py_hint and py_hint not in py_fields:
        py_fields.append(py_hint)

    # Exact matches rank highest
    if wxid.lower() == q:
        return 0
    if alias and alias.lower() == q:
        return 1
    for idx, name in enumerate(primary_names):
        if name.lower() == q:
            return 2 + idx
    for py in py_fields:
        if q in py.split():
            return 6
    if quan_pin and quan_pin == q:
        return 7

    haystacks_primary = [s.lower() for s in primary_names]
    haystacks_secondary = [s.lower() for s in (alias, wxid, quan_pin) if s]
    all_blobs = haystacks_primary + py_fields + haystacks_secondary

    best_score = 50
    for term in terms:
        if any(h.startswith(term) for h in haystacks_primary):
            best_score = min(best_score, 10)
        elif any(any(tok.startswith(term) for tok in py.split()) for py in py_fields):
            best_score = min(best_score, 15)
        elif any(h.startswith(term) for h in haystacks_secondary):
            best_score = min(best_score, 20)
        elif any(term in b for b in all_blobs):
            best_score = min(best_score, 30)
        else:
            return None

    return best_score


def search_contacts_ranked(contacts: list[dict[str, Any]], query: str, *, limit: int = 15) -> list[dict[str, Any]]:
    """Filter and rank contacts/members by `match_contact_score`."""
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for c in contacts:
        score = match_contact_score(c, query)
        if score is not None:
            sort_name = str(c.get("remark") or c.get("display_name") or c.get("nickname") or c.get("wxid") or "")
            scored.append((score, sort_name, c))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[: max(1, limit)]]
