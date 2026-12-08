"""Извлечение эталонных досье и SQL-трасс из PDF-образцов и локальных БД (без вызовов LLM API).

    # Пересобрать встроенные эталоны (TaniaReftso, alex_dht)
    uv run python -m promptopt.references

    # Добавить или обновить эталон из произвольного PDF (автопоиск пользователя в БД, сборка трассы и запись в cases.json)
    uv run python -m promptopt.references --add ~/chatgeist/prompts/prompt_templates/dossier_TaniaReftso.pdf
    uv run python -m promptopt.references --add ~/path/to/dossier.pdf --username some_user --split holdout
"""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from llm_core import DB_ROOT, execute_sql

ROOT = Path(__file__).resolve().parent
CASES_FILE = ROOT / "cases.json"
REF_DIR = ROOT / "references"
TRACES_DIR = REF_DIR / "traces"
PDF_DIR = Path.home() / "chatgeist" / "prompts" / "prompt_templates"

def pdf_to_text(pdf_path: Path) -> str:
    res = subprocess.run(["pdftotext", str(pdf_path), "-"], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def detect_username_from_text(text: str) -> str | None:
    """Находит первый @username в шапке текста PDF."""
    m = re.search(r"@([A-Za-z0-9_]{3,32})", text[:1500])
    return m.group(1) if m else None


def find_user_in_dbs(username: str, preferred_db: str | None = None) -> tuple[int, str, str, int]:
    """Ищет пользователя во всех БД и возвращает (sender_id, real_username, best_db_filename, msg_count)."""
    db_root = (ROOT.parent / DB_ROOT).resolve()
    dbs = [db_root / preferred_db] if preferred_db else sorted(db_root.glob("*.db"))
    best = None  # (cnt, sid, uname, db_name)
    for db in dbs:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
            row = c.execute(
                "SELECT sender_id, sender_username, COUNT(*) AS cnt FROM messages "
                "WHERE lower(sender_username) = lower(?) GROUP BY sender_id ORDER BY cnt DESC LIMIT 1",
                (username,),
            ).fetchone()
            if row and (best is None or row[2] > best[0]):
                best = (row[2], row[0], row[1] or username, db.name)
    if not best:
        sys.exit(f"Пользователь @{username} не найден ни в одной БД в {db_root}")
    cnt, sid, uname, db_name = best
    return sid, uname, db_name, cnt


def build_standard_trace(db_filename: str, username: str, sender_id: int) -> list[dict]:
    """Строит стандартную SQL-трассу из запросов prompts/skills/dossier.md на реальной БД."""
    db_path = str((ROOT.parent / DB_ROOT / db_filename).resolve())
    queries = [
        f"SELECT sender_id, sender_username, sender_display_name, COUNT(*) AS cnt FROM messages "
        f"WHERE lower(sender_username) = lower('{username}') GROUP BY sender_id ORDER BY cnt DESC LIMIT 10",
        f"SELECT COUNT(*) AS total, MIN(date_iso) AS first_message, MAX(date_iso) AS last_message, "
        f"CAST(AVG(LENGTH(message)) AS INTEGER) AS avg_len, SUM(reactions_count) AS reactions "
        f"FROM messages WHERE sender_id = {sender_id}",
        f"SELECT strftime('%w', date_iso) AS dow, COUNT(*) AS cnt "
        f"FROM messages WHERE sender_id = {sender_id} GROUP BY dow ORDER BY cnt DESC",
        f"SELECT strftime('%H', date_iso) AS hour, COUNT(*) AS cnt "
        f"FROM messages WHERE sender_id = {sender_id} GROUP BY hour ORDER BY cnt DESC LIMIT 5",
        f"SELECT substr(message, 1, 300) AS text, reactions_count, permalink, date_iso "
        f"FROM messages WHERE sender_id = {sender_id} AND message IS NOT NULL ORDER BY reactions_count DESC LIMIT 8",
        f"SELECT substr(message, 1, 300) AS text, date_iso, permalink "
        f"FROM messages WHERE sender_id = {sender_id} AND LENGTH(message) > 80 ORDER BY LENGTH(message) DESC LIMIT 25",
        f"SELECT substr(message, 1, 200) AS text, date_iso, permalink "
        f"FROM messages WHERE sender_id = {sender_id} AND LENGTH(message) > 40 ORDER BY date_iso DESC LIMIT 10",
        f"SELECT substr(message, 1, 300) AS text, date_iso, permalink "
        f"FROM messages WHERE sender_id = {sender_id} AND ("
        f"message LIKE '%чоловік%' OR message LIKE '%муж%' OR message LIKE '%дитин%' OR message LIKE '%ребен%' "
        f"OR message LIKE '%робот%' OR message LIKE '%работ%' OR message LIKE '%квартир%' OR message LIKE '%оренд%' "
        f"OR message LIKE '%канад%' OR message LIKE '%клуб%' OR message LIKE '%бригад%' OR message LIKE '%хестор%' "
        f"OR message LIKE '%кав%' OR message LIKE '%кофе%' OR message LIKE '%податк%' OR message LIKE '%налог%'"
        f") LIMIT 20",
        f"SELECT m2.sender_username AS replies_to, m2.sender_display_name AS name, COUNT(*) AS cnt "
        f"FROM messages m1 JOIN messages m2 ON m1.reply_to_msg_id = m2.id "
        f"WHERE m1.sender_id = {sender_id} GROUP BY m2.sender_id ORDER BY cnt DESC LIMIT 5",
        f"SELECT m1.sender_username AS replied_by, m1.sender_display_name AS name, COUNT(*) AS cnt "
        f"FROM messages m1 JOIN messages m2 ON m1.reply_to_msg_id = m2.id "
        f"WHERE m2.sender_id = {sender_id} GROUP BY m1.sender_id ORDER BY cnt DESC LIMIT 5",
    ]
    trace = []
    for idx, q in enumerate(queries, 1):
        trace.append({
            "round": idx,
            "tool": "execute_sql",
            "input": {"query": q},
            "database": db_filename,
            "result": execute_sql(db_path, q),
        })
    return trace


def add_or_update_pdf(
    pdf_paths: list[Path],
    username: str | None = None,
    case_id: str | None = None,
    db: str | None = None,
    split: str = "train",
    lang: str = "uk",
    query: str | None = None,
) -> None:
    """Извлекает текст из одного или нескольких PDF, находит пользователя в БД, строит SQL-трассу и обновляет cases.json."""
    REF_DIR.mkdir(exist_ok=True)
    TRACES_DIR.mkdir(exist_ok=True)

    parts = []
    for p in pdf_paths:
        if not p.exists():
            sys.exit(f"Файл не найден: {p}")
        parts.append(f"=== ИСТОЧНИК: {p.name} ===\n\n" + pdf_to_text(p))
    combined_text = "\n\n".join(parts)

    if not username:
        username = detect_username_from_text(combined_text)
        if not username:
            sys.exit("Не удалось автоматически определить @username из PDF. Укажите --username явно.")

    sid, real_username, best_db, cnt = find_user_in_dbs(username, db)
    cid = case_id or f"ref_{real_username.lower()}"

    ref_rel = f"references/{real_username}.md"
    trace_rel = f"references/traces/{cid}.json"

    (ROOT / ref_rel).write_text(combined_text + "\n", encoding="utf-8")
    trace = build_standard_trace(best_db, real_username, sid)
    (ROOT / trace_rel).write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Обновляем cases.json
    cases_data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    new_case = {
        "id": cid,
        "skill": "dossier",
        "split": split,
        "kind": "exists",
        "query": query or (f"досьє на @{real_username}" if lang == "uk" else f"досье на @{real_username}"),
        "dbs": [best_db],
        "username": real_username,
        "lang": lang,
        "reference": ref_rel,
        "trace_file": trace_rel,
    }
    cases_list = cases_data["cases"]
    idx = next((i for i, c in enumerate(cases_list) if c["id"] == cid), None)
    if idx is not None:
        cases_list[idx] = new_case
        action = "Обновлён"
    else:
        cases_list.append(new_case)
        action = "Добавлен"
    CASES_FILE.write_text(json.dumps(cases_data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print(f"{action} кейс '{cid}' (@{real_username}, sender_id={sid}, БД={best_db}, сообщений={cnt}):")
    print(f"  текст эталона -> promptopt/{ref_rel} ({len(combined_text)} симв.)")
    print(f"  SQL-трасса    -> promptopt/{trace_rel} ({len(trace)} запросов)")


def build_all() -> None:
    REF_DIR.mkdir(exist_ok=True)
    TRACES_DIR.mkdir(exist_ok=True)

    tania_pdfs = [PDF_DIR / f for f in ("dossier_TaniaReftso.pdf", "report_v1.pdf") if (PDF_DIR / f).exists()]
    if tania_pdfs:
        add_or_update_pdf(tania_pdfs, username="TaniaReftso", case_id="ref_tania", split="train")

    alex_pdf = PDF_DIR / "report_uaitinvalencia.pdf"
    if alex_pdf.exists():
        add_or_update_pdf([alex_pdf], username="alex_dht", case_id="ref_alex", split="holdout")


def main() -> None:
    ap = argparse.ArgumentParser(description="Управление PDF-эталонами и SQL-трассами для promptopt.")
    ap.add_argument("--add", nargs="+", type=Path, metavar="PDF",
                    help="путь к одному или нескольким PDF-файлам для добавления/обновления эталона")
    ap.add_argument("--username", help="Telegram username (если не указан — определяется из текста PDF автоматически)")
    ap.add_argument("--case-id", help="id кейса в cases.json (по умолчанию ref_<username>)")
    ap.add_argument("--db", help="имя файла БД (по умолчанию выбирается БД с наибольшим числом сообщений пользователя)")
    ap.add_argument("--split", default="train", choices=["train", "holdout"], help="сплит кейса (по умолчанию train)")
    ap.add_argument("--lang", default="uk", choices=["uk", "ru"], help="язык тестового запроса (по умолчанию uk)")
    ap.add_argument("--query", help="текст запроса (по умолчанию 'досьє на @<username>')")
    args = ap.parse_args()

    if args.add:
        add_or_update_pdf(args.add, username=args.username, case_id=args.case_id,
                          db=args.db, split=args.split, lang=args.lang, query=args.query)
    else:
        build_all()


if __name__ == "__main__":
    main()
