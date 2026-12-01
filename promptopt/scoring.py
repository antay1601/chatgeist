"""Детерминированные проверки ответов (без LLM). Каждая проверка -> {"ok": bool, "detail": str}."""

import re
import sqlite3
from pathlib import Path

from llm_core import DB_ROOT

URL_RE = re.compile(r"https://t\.me/[^\s)\]>\"'»]+")
RU_ONLY = set("ыэёъЫЭЁЪ")
INTRO_STARTS = ("тепер", "добре", "чудово", "гаразд", "отже", "зараз", "давайте", "я зібрав", "я зібрала",
                "у мене достатньо", "now", "let me", "okay", "отлично", "хорошо", "теперь")
ABSENT_RE = re.compile(r"не знайден|не знайшов|не знайшла|не виявив|не виявлен|відсутн|немає|не існує|не зустрічається|не бачу", re.I)
ASCII_ART = set("═║╔╗╚╝─▸│┌┐└┘")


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


def check_language(text: str) -> dict:
    body = _strip_quotes(text)
    letters = [ch for ch in body if ch.isalpha()]
    ru = sum(ch in RU_ONLY for ch in body)
    ratio = ru / max(len(letters), 1)
    return {"ok": ratio < 0.003 and len(letters) > 20, "detail": f"ru_only={ru}, ratio={ratio:.4f}"}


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


def run_checks(case: dict, res: dict) -> dict[str, dict]:
    if res.get("error"):
        return {"api_error": {"ok": False, "detail": res["error"]}}
    text = res["text"]
    checks = {
        "language_uk": check_language(text),
        "no_truncation": check_no_truncation(res),
        "no_intro": check_no_intro(text),
        "no_ascii_art": check_no_ascii_art(text),
        "used_tool": check_used_tool(res),
        "sql_errors": check_sql_errors(res),
        "permalinks_exist": check_permalinks(case, text),
    }
    if case["kind"] == "exists":
        checks.update(check_counts(case, text))
    elif case["kind"] == "absent":
        checks.update(check_absent(case, text))
    return checks


def det_score(checks: dict[str, dict]) -> float:
    return sum(c["ok"] for c in checks.values()) / max(len(checks), 1)
