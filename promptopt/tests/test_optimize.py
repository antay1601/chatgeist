import pytest

from promptopt import optimize


def parsed_text(skill="dossier"):
    return (f"===ANALYSIS===\nпричина\n===CHANGES===\n- правка 1\n- правка 2\n"
            f"===FILE: skills/{skill}.md===\nновий skill\n===FILE: base.md===\nновий base\n===END===")


def test_parse_opt():
    p = optimize.parse_opt(parsed_text(), "dossier")
    assert p["analysis"] == "причина"
    assert "правка 1" in p["changes"] and "правка 2" in p["changes"]
    assert set(p["files"]) == {"skills/dossier.md", "base.md"}
    assert p["files"]["skills/dossier.md"] == "новий skill\n"


def test_parse_opt_without_files():
    p = optimize.parse_opt("===ANALYSIS===\nx\n===CHANGES===\n- y\n===END===", "dossier")
    assert p["files"] == {}


@pytest.fixture
def prompts(tmp_path):
    base = tmp_path / "base"
    (base / "skills").mkdir(parents=True)
    (base / "base.md").write_text("b" * 1000 + "{db_path}", encoding="utf-8")
    (base / "skills" / "dossier.md").write_text("s" * 1000, encoding="utf-8")
    return base, tmp_path / "cand"


def test_make_candidate_ok(prompts):
    base, out = prompts
    ok, why = optimize.make_candidate(base, out, {"files": {"skills/dossier.md": "s" * 1100}}, "dossier")
    assert ok, why
    assert (out / "skills" / "dossier.md").read_text() == "s" * 1100
    assert (out / "base.md").read_text() == (base / "base.md").read_text()  # base скопирован без изменений


@pytest.mark.parametrize("files,reason", [
    ({}, "не вернул файл skill"),
    ({"skills/dossier.md": "s" * 1500}, "рост"),
    ({"skills/dossier.md": "s" * 300}, "вдвое"),
    ({"skills/dossier.md": "s" * 1000, "evil.md": "x"}, "запрещённый"),
    ({"skills/dossier.md": "s" * 1000, "base.md": "b" * 1000}, "db_path"),
])
def test_make_candidate_rejects(prompts, files, reason):
    base, out = prompts
    ok, why = optimize.make_candidate(base, out, {"files": files}, "dossier")
    assert not ok and reason in why


def metrics(judge, det=1.0, per_case=None, repeats=1, complete=True):
    return {"judge": judge, "det": det, "per_case": per_case or {}, "repeats": repeats, "complete": complete}


def test_accepted_basic():
    assert optimize.accepted(metrics(0.5), metrics(0.55), 0.03)
    assert not optimize.accepted(metrics(0.5), metrics(0.52), 0.03)                 # мало прироста
    assert not optimize.accepted(metrics(0.5, 1.0), metrics(0.6, 0.9), 0.03)        # det просел
    assert not optimize.accepted(metrics(0.5), metrics(0.9, complete=False), 0.03)  # не все оценены


def pc(*js):
    return {f"c{i}": {"det": 1.0, "judge": j} for i, j in enumerate(js)}


def test_accepted_requires_significance_with_repeats():
    before = metrics(0.50, per_case=pc(0.5, 0.5, 0.5, 0.5), repeats=3)
    consistent = metrics(0.60, per_case=pc(0.6, 0.62, 0.58, 0.6), repeats=3)
    noisy = metrics(0.55, per_case=pc(0.95, 0.15, 0.95, 0.15), repeats=3)  # среднее +0.05, но разброс огромен
    assert optimize.accepted(before, consistent, 0.03)
    assert not optimize.accepted(before, noisy, 0.03)


def test_paired_z_few_cases():
    assert optimize.paired_z(metrics(0, per_case=pc(0.5)), metrics(0, per_case=pc(0.9))) is None


def test_aggregate_per_case():
    res = [{"case_id": "a", "det_score": 1.0, "judge": {"judge_score": 0.5}},
           {"case_id": "a", "det_score": 0.5, "judge": {"judge_score": 0.7}},
           {"case_id": "b", "det_score": 1.0, "judge": {"error": "x", "judge_score": None}}]
    agg = optimize.aggregate_per_case(res)
    assert agg["a"] == {"det": 0.75, "judge": pytest.approx(0.6)}
    assert agg["b"]["judge"] is None
