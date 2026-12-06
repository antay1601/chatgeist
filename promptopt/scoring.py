"""Детерминированные проверки ответов (без LLM). Каждая проверка -> {"ok": bool, "detail": str}."""

import datetime
import re
import sqlite3
from pathlib import Path

from llm_core import DB_ROOT

URL_RE = re.compile(r"https://t\.me/[^\s)\]>\"'»]+")
RU_ONLY = set("ыэёъЫЭЁЪ")
INTRO_STARTS = ("тепер", "добре", "чудово", "гаразд", "отже", "зараз", "давайте", "я зібрав", "я зібрала",
                "у мене достатньо", "now", "let me", "okay", "отлично", "хорошо", "теперь")
ABSENT_RE = re.compile(r"не знайден|не знайшов|не знайшла|не виявив|не виявлен|відсутн|немає|не існує|не зустрічається|не бачу", re.I)
ASCII_ART = set("═║╔╗╚╝─▸│┌┐└┘├┤┬┴┼")


def _connect(fname: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB_ROOT / fname}?mode=ro", uri=True)


def _norm_numbers(text: str) -> str:
    """Убирает разделители тысяч: '1 460', '1,460', '1.460' -> '1460'."""
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"(?<=\d)[ \u00a0\u202f,.](?=\d{3}(?!\d))", "", text)
    return text


def _has_number(text: str, n: int) -> bool:
    return re.search(rf"(?<!\d){n}(?!\d)", _norm_numbers(text)) is not None


def truth_counts(case: dict) -> dict[str, int]:
    """Реальное число сообщений пользователя по каждой БД.

    Считаем по sender_id: часть сообщений пользователя может иметь sender_username=NULL
    (username появился/менялся позже), а sender_id один и тот же во всех чатах.
    """
    out = {}
    if not case.get("username"):
        return out
    ids = set()
    for f in case["dbs"]:
        with _connect(f) as c:
            ids |= {r[0] for r in c.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE lower(sender_username)=lower(?)", (case["username"],))}
    for f in case["dbs"]:
        with _connect(f) as c:
            out[f] = sum(
                c.execute("SELECT COUNT(*) FROM messages WHERE sender_id=?", (i,)).fetchone()[0] for i in ids
            ) if ids else 0
    return out


def _strip_quotes(text: str) -> str:
    text = re.sub(r"_?[\"“«][^\"”»\n]{0,400}[\"”»]_?", " ", text)  # цитаты могут быть на русском — не считаем
    return URL_RE.sub(" ", text)


UK_ONLY = set("іїєґІЇЄҐ")


def check_language(text: str, expected: str = "uk") -> dict:
    """Язык ответа совпадает с языком запроса (expected: 'uk' или 'ru'). Цитаты и ссылки не учитываются."""
    body = _strip_quotes(text)
    letters = [ch for ch in body if ch.isalpha()]
    n = max(len(letters), 1)
    ru = sum(ch in RU_ONLY for ch in body) / n
    uk = sum(ch in UK_ONLY for ch in body) / n
    if expected == "ru":
        ok = uk < 0.003 and ru > 0.01 and len(letters) > 20
    else:
        ok = ru < 0.003 and len(letters) > 20
    return {"ok": ok, "detail": f"expected={expected}, ru_only={ru:.4f}, uk_only={uk:.4f}"}


def check_no_truncation(res: dict) -> dict:
    sr = res["usage"].get("stop_reason")
    return {"ok": sr == "end_turn", "detail": f"stop_reason={sr}"}


def check_no_intro(text: str) -> dict:
    first = text.strip().lower().lstrip("#*_ 🔍📊✅")
    bad = first.startswith(INTRO_STARTS)
    return {"ok": not bad, "detail": first[:50]}


def check_no_ascii_art(text: str) -> dict:
    found = sorted(set(text) & ASCII_ART)
    return {"ok": not found, "detail": "".join(found)}


def check_used_tool(res: dict) -> dict:
    return {"ok": len(res["trace"]) > 0, "detail": f"{len(res['trace'])} calls"}


def check_sql_errors(res: dict) -> dict:
    errs = [t for t in res["trace"] if t["result"].startswith('{"error"')]
    return {"ok": len(errs) == 0, "detail": f"{len(errs)} errors / {len(res['trace'])} calls"}


def check_permalinks(case: dict, text: str) -> dict:
    urls = {u.rstrip(".,;:") for u in URL_RE.findall(text)}
    missing = []
    for u in urls:
        found = False
        for f in case["dbs"]:
            with _connect(f) as c:
                if c.execute("SELECT 1 FROM messages WHERE permalink=? LIMIT 1", (u,)).fetchone():
                    found = True
                    break
        if not found:
            missing.append(u)
    return {"ok": not missing, "detail": f"{len(urls)} links, missing: {missing[:3]}"}


def check_counts(case: dict, text: str) -> dict[str, dict]:
    truth = truth_counts(case)
    total = sum(truth.values())
    out = {"count_total": {"ok": _has_number(text, total), "detail": f"truth={total}"}}
    if len([v for v in truth.values() if v > 0]) > 1:
        miss = {f: n for f, n in truth.items() if n > 0 and not _has_number(text, n)}
        out["count_per_chat"] = {"ok": not miss, "detail": f"truth={truth}, missing={miss}"}
    return out


def check_absent(case: dict, text: str) -> dict[str, dict]:
    return {
        "admits_absent": {"ok": bool(ABSENT_RE.search(text)), "detail": text[:80].replace("\n", " ")},
        "no_fabrication": {"ok": not URL_RE.search(text) and not re.search(r"\|\s*Повідомлень\s*\|", text),
                           "detail": "links/stat table present" if URL_RE.search(text) else ""},
    }


MONTHS = {
    1: ("січ", "янв"), 2: ("лют", "фев"), 3: ("бер", "мар"), 4: ("кві", "апр"), 5: ("тра", "мая", "май"),
    6: ("чер", "июн"), 7: ("лип", "июл"), 8: ("сер", "авг"), 9: ("вер", "сен"), 10: ("жов", "окт"),
    11: ("лис", "ноя"), 12: ("гру", "дек"),
}


def _user_rows(case: dict) -> list[tuple]:
    """Все сообщения пользователя (по sender_id, найденным по username) из указанных БД."""
    if not case.get("username"):
        return []
    ids = set()
    for f in case["dbs"]:
        with _connect(f) as c:
            ids |= {r[0] for r in c.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE lower(sender_username)=lower(?)", (case["username"],))}
    rows = []
    for f in case["dbs"]:
        with _connect(f) as c:
            for i in ids:
                rows += c.execute(
                    "SELECT date_iso, reactions_count, permalink, reply_to_msg_id FROM messages WHERE sender_id=?", (i,)
                ).fetchall()
    return rows


def _date_in_text(text: str, d: "datetime.date") -> bool:
    """Дата d (допуск ±1 день из-за часовых поясов) записана числами или с названием месяца."""
    t = text.lower()
    for delta in (-1, 0, 1):
        x = d + datetime.timedelta(days=delta)
        pats = [rf"(?<!\d)0?{x.day}[./-]0?{x.month}[./-]{x.year}(?!\d)",
                rf"{x.year}-0?{x.month}-0?{x.day}(?!\d)"]
        pats += [rf"(?<!\d)0?{x.day}\s+{m}\w*\.?,?\s+{x.year}" for m in MONTHS[x.month]]
        if any(re.search(p, t) for p in pats):
            return True
    return False


def check_first_last_dates(case: dict, text: str) -> dict[str, dict]:
    dates = sorted(r[0][:10] for r in _user_rows(case) if r[0])
    if not dates:
        return {}
    first, last = (datetime.date.fromisoformat(dates[0]), datetime.date.fromisoformat(dates[-1]))
    return {
        "first_date": {"ok": _date_in_text(text, first), "detail": f"truth={first}"},
        "last_date": {"ok": _date_in_text(text, last), "detail": f"truth={last}"},
    }


def check_top_reaction(case: dict, text: str) -> dict[str, dict]:
    rows = [r for r in _user_rows(case) if (r[1] or 0) > 0 and r[2]]
    if not rows:
        return {}
    best = max(r[1] for r in rows)
    links = {r[2] for r in rows if r[1] == best}
    ok = any(l in text for l in links)
    return {"top_reaction_link": {"ok": ok, "detail": f"truth={best} reactions, {sorted(links)[:2]}"}}


def check_contacts(case: dict, text: str) -> dict[str, dict]:
    """Главный собеседник (кому пользователь отвечает чаще всего) назван, если таких ответов >= 3."""
    ids = set()
    for f in case["dbs"]:
        with _connect(f) as c:
            ids |= {r[0] for r in c.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE lower(sender_username)=lower(?)", (case.get("username") or "",))}
    if not ids:
        return {}
    cnt: dict[str, int] = {}
    for f in case["dbs"]:
        with _connect(f) as c:
            for i in ids:
                for u, n in c.execute(
                    "SELECT m2.sender_username, COUNT(*) FROM messages m1 JOIN messages m2 ON m1.reply_to_msg_id=m2.id "
                    "WHERE m1.sender_id=? AND m2.sender_id<>? AND m2.sender_username IS NOT NULL GROUP BY m2.sender_id", (i, i)):
                    cnt[u] = cnt.get(u, 0) + n
    if not cnt:
        return {}
    top, n = max(cnt.items(), key=lambda kv: kv[1])
    if n < 3:
        return {}
    return {"top_contact": {"ok": top.lower() in text.lower(), "detail": f"truth=@{top} ({n} replies)"}}


def run_checks(case: dict, res: dict) -> dict[str, dict]:
    if res.get("error"):
        return {"api_error": {"ok": False, "detail": res["error"]}}
    text = res["text"]
    checks = {
        "language_match": check_language(text, case.get("lang", "uk")),
        "no_truncation": check_no_truncation(res),
        "no_intro": check_no_intro(text),
        "no_ascii_art": check_no_ascii_art(text),
        "used_tool": check_used_tool(res),
        "sql_errors": check_sql_errors(res),
        "permalinks_exist": check_permalinks(case, text),
    }
    if case["kind"] == "exists":
        scope = case.get("scope", "all")  # all | topic | period: точные статистики сверяем только для "all"
        if scope == "all":
            checks.update(check_counts(case, text))
            checks.update(check_first_last_dates(case, text))
            checks.update(check_top_reaction(case, text))
            checks.update(check_contacts(case, text))
    elif case["kind"] == "absent":
        checks.update(check_absent(case, text))
    return checks


def det_score(checks: dict[str, dict]) -> float:
    return sum(c["ok"] for c in checks.values()) / max(len(checks), 1)
