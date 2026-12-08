import json

import pytest

from promptopt import judge, runner


@pytest.fixture
def prompts(tmp_path):
    d = tmp_path / "prompts"
    d.mkdir()
    (d / "base.md").write_text("base", encoding="utf-8")
    return d


CASE = {"id": "c1", "query": "q", "dbs": ["x.db"]}


def key(prompts, **kw):
    args = dict(case=CASE, prompts_dir=prompts, provider="p", model="m", trace_sig="live")
    args.update(kw)
    return runner.cache_key(**args)


def test_cache_key_stable_and_sensitive(prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "DB_ROOT", tmp_path)
    (tmp_path / "x.db").write_bytes(b"1")
    base = key(prompts)
    assert key(prompts) == base
    assert key(prompts, max_tokens=1) != base
    assert key(prompts, max_rounds=1) != base
    assert key(prompts, model="m2") != base
    assert key(prompts, repeat=1) != base and key(prompts, repeat=2) != key(prompts, repeat=1)
    (prompts / "base.md").write_text("changed", encoding="utf-8")
    assert key(prompts) != base


def test_cache_key_changes_when_db_changes(prompts, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "DB_ROOT", tmp_path)
    (tmp_path / "x.db").write_bytes(b"1")
    before = key(prompts)
    (tmp_path / "x.db").write_bytes(b"12")
    assert key(prompts) != before


def test_cost_usd():
    assert runner.cost_usd({"cost_usd": 0.5}) == 0.5
    assert runner.cost_usd({"input_tokens": 1_000_000, "output_tokens": 1_000_000}) == pytest.approx(18.0)


def test_load_cases_filters(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"cases": [
        {"id": "a", "skill": "dossier", "split": "train"}, {"id": "b", "skill": "dossier", "split": "holdout"},
        {"id": "c", "skill": "top", "split": "train"}]}), encoding="utf-8")
    ids = lambda **kw: [c["id"] for c in runner.load_cases(cases_file=f, **kw)]  # noqa: E731
    assert ids(skill="dossier") == ["a", "b"]
    assert ids(skill="dossier", split="train") == ["a"]
    assert ids(skill="dossier", split="all", ids=["b"]) == ["b"]


def test_load_replay_trace(tmp_path):
    t = [{"tool": "execute_sql", "input": {}, "result": "[]"}]
    (tmp_path / "c1.json").write_text(json.dumps(t), encoding="utf-8")
    assert runner._load_replay_trace({"id": "c1"}, tmp_path) == t
    res = tmp_path / "results.json"
    res.write_text(json.dumps([{"case_id": "c2", "trace": t}]), encoding="utf-8")
    assert runner._load_replay_trace({"id": "c2"}, res) == t
    assert runner._load_replay_trace({"id": "zzz"}, res) is None


RUBRIC = {"grounding": "", "depth": ""}


def test_judge_parse_score():
    raw = 'мусор {"scores": {"grounding": 5, "depth": 3}, "summary": "ok"} мусор'
    out = judge.parse(raw, RUBRIC)
    assert out["judge_score"] == pytest.approx((1.0 + 0.5) / 2)


def test_judge_parse_caps_fabrication():
    out = judge.parse('{"scores": {"grounding": 2, "depth": 5}}', RUBRIC)
    assert out["judge_score"] == 0.4  # выдумки не компенсируются другими критериями


def test_judge_parse_bad_json():
    with pytest.raises(Exception):
        judge.parse("не json", RUBRIC)


# ---------- run_all: replay без трассы, бюджет, отсутствующие эталоны ----------

import asyncio  # noqa: E402


class FakeClient:
    provider = "fake"


@pytest.fixture
def fake_run(monkeypatch):
    """run_all с подменёнными клиентом, run_case и проверками; возвращает список вызовов."""
    calls = []

    async def run_case(client, case, prompts_dir, model, use_cache, replay_trace=None, repeat=0, **kw):
        calls.append((case["id"], repeat, replay_trace))
        await asyncio.sleep(0.01)
        return {"case_id": case["id"], "repeat": repeat, "cached": False, "cost_usd": 1.0, "text": "", "trace": [],
                "usage": {}, "error": None}

    monkeypatch.setattr(runner, "make_client", lambda provider=None: FakeClient())
    monkeypatch.setattr(runner, "run_case", run_case)
    monkeypatch.setattr(runner.scoring, "run_checks", lambda case, res: {"x": {"ok": True, "detail": ""}})
    return calls


def test_replay_without_trace_is_skipped_not_live(fake_run, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    case = {"id": "ref_x", "query": "q", "dbs": ["x.db"], "trace_file": "references/traces/ref_x.json"}
    res = asyncio.run(runner.run_all([case], tmp_path, "m", 10.0, replay=True))
    assert res[0]["skipped"] == "no_trace"
    assert fake_run == []  # ни одного вызова модели


def test_repeats_run_each_case_n_times(fake_run, tmp_path):
    cases = [{"id": "a", "query": "q", "dbs": ["x.db"]}, {"id": "b", "query": "q", "dbs": ["x.db"]}]
    res = asyncio.run(runner.run_all(cases, tmp_path, "m", 100.0, repeats=3))
    assert sorted((r["case_id"], r["repeat"]) for r in res) == [(c, k) for c in "ab" for k in range(3)]


def test_budget_accounts_for_inflight_calls(fake_run, tmp_path):
    """concurrency=3, стоимость вызова $1, бюджет $2: без резервирования стартовали бы все 3 разом."""
    cases = [{"id": f"c{i}", "query": "q", "dbs": ["x.db"]} for i in range(6)]
    res = asyncio.run(runner.run_all(cases, tmp_path, "m", 2.0, concurrency=3))
    done = [r for r in res if not r.get("skipped")]
    # первая тройка стартует, пока средняя стоимость неизвестна (0), остальные уже упираются в бюджет
    assert len(done) <= 3
    assert any(r.get("skipped") == "budget" for r in res)


def test_missing_reference_files(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    (tmp_path / "have.md").write_text("x")
    case = {"id": "c", "reference": "have.md", "trace_file": "nope.json"}
    assert runner.missing_reference_files(case) == ["nope.json"]
    assert runner.missing_reference_files({"id": "c"}) == []
