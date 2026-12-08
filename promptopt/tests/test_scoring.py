import datetime
import json
import sqlite3

import pytest

from promptopt import scoring


# ---------- числа и даты ----------

@pytest.mark.parametrize("raw,expected", [("1 460", "1460"), ("1,460", "1460"), ("1.460", "1460"),
                                          ("1\u00a0460", "1460"), ("1 234 567", "1234567"), ("12 345 abc", "12345 abc")])
def test_norm_numbers(raw, expected):
    assert scoring._norm_numbers(raw) == expected


def test_has_number_boundaries():
    assert scoring._has_number("Всього 1 460 повідомлень", 1460)
    assert not scoring._has_number("14600 повідомлень", 1460)
    assert not scoring._has_number("21460", 1460)


def test_date_in_text_formats_and_tolerance():
    d = datetime.date(2024, 3, 5)
    assert scoring._date_in_text("перше: 05.03.2024", d)
    assert scoring._date_in_text("перше: 2024-03-05", d)
    assert scoring._date_in_text("5 бер 2024", d)
    assert scoring._date_in_text("06.03.2024", d)  # допуск ±1 день
    assert not scoring._date_in_text("20.03.2024", d)


# ---------- текстовые проверки ----------

def test_language_uk_vs_ru():
    uk = "Це досьє на користувача, який активно пише про життя в Валенсії і допомагає іншим людям."
    ru = "Это досье на пользователя, который активно пишет про жизнь в Валенсии и помогает другим людям."
    assert scoring.check_language(uk, "uk")["ok"]
    assert not scoring.check_language(ru, "uk")["ok"]
    assert scoring.check_language(ru, "ru")["ok"]


def test_language_ignores_quotes_and_links():
    text = 'Користувач пише українською про багато різних речей щодня. "Это цитата на русском ыэъ" https://t.me/x/1'
    assert scoring.check_language(text, "uk")["ok"]


@pytest.mark.parametrize("text,ok", [("# Досьє\nтекст", True), ("Чудово! Тепер збираю дані", False),
                                     ("**Тепер** подивимось", False), ("Let me check", False)])
def test_no_intro(text, ok):
    assert scoring.check_no_intro(text)["ok"] is ok


def test_ascii_art():
    assert scoring.check_no_ascii_art("╔═══╗")["ok"] is False
    assert scoring.check_no_ascii_art("| a | b |")["ok"] is True


def test_truncation_and_sql_errors():
    assert scoring.check_no_truncation({"usage": {"stop_reason": "end_turn"}})["ok"]
    assert not scoring.check_no_truncation({"usage": {"stop_reason": "max_tokens"}})["ok"]
    assert not scoring.check_sql_errors({"trace": [{"result": '{"error": "x"}'}]})["ok"]
    assert scoring.check_sql_errors({"trace": [{"result": "[]"}]})["ok"]


def test_det_score():
    assert scoring.det_score({"a": {"ok": True}, "b": {"ok": False}}) == 0.5
    assert scoring.det_score({}) == 0.0


# ---------- факты из эталона ----------

@pytest.mark.parametrize("pat,text,ok", [
    ("прав", "обмін прав водія", True),
    ("прав", "справа", False),           # не подстрока
    ("=it", "він працює в it", True),
    ("=it", "city of italy", False),
    ("=син", "його син ходить", True),
    ("=син", "синій колір", False),
    ("канад", "жила у Канаді", True),    # префикс покрывает склонения
    ("канад", "ця банда", False),
])
def test_fact_matches(pat, text, ok):
    assert scoring._fact_matches(pat, text.lower()) is ok


def test_reference_facts_threshold(tmp_path, monkeypatch):
    f = tmp_path / "facts.json"
    f.write_text(json.dumps({"u": [{"id": str(i), "label": "", "any": [f"fact{i}"]} for i in range(5)]}), encoding="utf-8")
    monkeypatch.setattr(scoring, "FACTS_FILE", f)
    case = {"username": "u"}
    assert scoring.check_reference_facts(case, "fact0 fact1 fact2")["ref_facts"]["ok"]       # 3/5 = 60%
    assert not scoring.check_reference_facts(case, "fact0 fact1")["ref_facts"]["ok"]          # 2/5
    assert scoring.check_reference_facts({"username": "other"}, "x") == {}


# ---------- проверки по БД ----------

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(scoring, "DB_ROOT", tmp_path)
    scoring._sender_ids.cache_clear()
    for name, rows in {
        "a.db": [(1, "2024-01-01T10:00:00", "hi", 1, "bob", None, 5, "https://t.me/a/1"),
                 (2, "2024-02-01T10:00:00", "yo", 1, None, None, 0, "https://t.me/a/2")],  # username NULL, но sender_id тот же
        "b.db": [(1, "2024-03-01T10:00:00", "hey", 1, "bob", None, 9, "https://t.me/b/1"),
                 (2, "2024-03-02T10:00:00", "re", 2, "ann", 1, 0, "https://t.me/b/2")],
    }.items():
        c = sqlite3.connect(tmp_path / name)
        c.execute("CREATE TABLE messages (id INT, date_iso TEXT, message TEXT, sender_id INT, sender_username TEXT,"
                  " reply_to_msg_id INT, reactions_count INT, permalink TEXT)")
        c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)", rows)
        c.commit()
        c.close()
    yield tmp_path
    scoring._sender_ids.cache_clear()


def test_truth_counts_uses_sender_id(db):
    case = {"username": "BOB", "dbs": ["a.db", "b.db"]}
    assert scoring.truth_counts(case) == {"a.db": 2, "b.db": 1}  # NULL-username сообщение учтено


def test_truth_counts_unknown_user(db):
    assert scoring.truth_counts({"username": "nobody", "dbs": ["a.db"]}) == {"a.db": 0}


def test_check_counts_total_and_per_chat(db):
    case = {"username": "bob", "dbs": ["a.db", "b.db"]}
    out = scoring.check_counts(case, "Всього 3 повідомлення: 2 в a та 1 в b")
    assert out["count_total"]["ok"] and out["count_per_chat"]["ok"]
    assert not scoring.check_counts(case, "Всього 7")["count_total"]["ok"]


def test_permalinks(db):
    case = {"username": "bob", "dbs": ["a.db", "b.db"]}
    assert scoring.check_permalinks(case, "див. https://t.me/a/1 і https://t.me/b/1.")["ok"]
    assert not scoring.check_permalinks(case, "https://t.me/a/999")["ok"]


def test_dates_and_top_reaction(db):
    case = {"username": "bob", "dbs": ["a.db", "b.db"]}
    out = scoring.check_first_last_dates(case, "Перше: 01.01.2024, останнє: 01.03.2024")
    assert out["first_date"]["ok"] and out["last_date"]["ok"]
    assert scoring.check_top_reaction(case, "найкраще https://t.me/b/1")["top_reaction_link"]["ok"]
    assert not scoring.check_top_reaction(case, "https://t.me/a/1")["top_reaction_link"]["ok"]


def test_connections_are_closed(db):
    with scoring._connect("a.db") as c:
        c.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        c.execute("SELECT 1")


def test_missing_facts_warns_only_for_reference_cases(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(scoring, "FACTS_FILE", tmp_path / "absent.json")
    with caplog.at_level("WARNING", logger=scoring.logger.name):
        assert scoring.check_reference_facts({"id": "q1", "username": "u"}, "x") == {}
        assert not caplog.records                      # обычный кейс — тишина
        assert scoring.check_reference_facts({"id": "ref_u", "username": "u", "reference": "r.md"}, "x") == {}
    assert any("ref_facts" in r.getMessage() for r in caplog.records)
