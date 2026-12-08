"""
Оффлайн-прогон кейсов через тот же tool-цикл, что и в боте (llm_core.run_tool_loop).

    uv run python -m promptopt.runner --skill dossier --prompts-dir prompts --split train
"""

import argparse
import asyncio
import hashlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from llm_client import make_client
from llm_core import DB_ROOT, DEFAULT_MAX_TOKENS, SQL_TOOL, SQL_TOOL_MULTI, build_system_prompt, run_tool_loop
from promptopt import scoring

ROOT = Path(__file__).resolve().parent
CASES_FILE = ROOT / "cases.json"
CACHE_DIR = ROOT / "cache"
DEFAULT_MODEL = "anthropic/claude-sonnet-4.5"  # id модели в OpenRouter

# Цены $/1M токенов (см. COST_CALCULATION.md); для неизвестных моделей — Sonnet
PRICES = {"default": (3.0, 15.0)}


def cost_usd(usage: dict, model: str = "default") -> float:
    if usage.get("cost_usd") is not None:  # реальная стоимость от OpenRouter
        return usage["cost_usd"]
    pin, pout = PRICES.get(model, PRICES["default"])
    return usage.get("input_tokens", 0) / 1e6 * pin + usage.get("output_tokens", 0) / 1e6 * pout


def load_cases(skill: str, split: str | None = None, ids: list[str] | None = None,
               cases_file: Path | None = None) -> list[dict]:
    cases = json.loads((cases_file or CASES_FILE).read_text(encoding="utf-8"))["cases"]
    cases = [c for c in cases if c["skill"] == skill]
    if split and split != "all":
        cases = [c for c in cases if c["split"] == split]
    if ids:
        cases = [c for c in cases if c["id"] in ids]
    return cases


def prompts_hash(prompts_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(Path(prompts_dir).rglob("*.md")):
        h.update(str(p.relative_to(prompts_dir)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def dbs_signature(case: dict) -> str:
    """Сигнатура состояния БД кейса (размер + mtime): при обновлении дампа кеш ответов инвалидируется."""
    parts = []
    for f in case["dbs"]:
        try:
            st = (DB_ROOT / f).stat()
            parts.append(f"{f}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append(f"{f}:missing")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def cache_key(case: dict, prompts_dir: Path, provider: str, model: str, trace_sig: str,
              max_tokens: int = DEFAULT_MAX_TOKENS, max_rounds: int = 15, repeat: int = 0) -> str:
    """Ключ кеша: промпты, кейс, провайдер/модель, трасса, лимиты и состояние БД. repeat>0 — независимые повторы."""
    raw = (f"{prompts_hash(prompts_dir)}|{case['id']}|{case['query']}|{provider}|{model}|{trace_sig}"
           f"|{max_tokens}|{max_rounds}|{dbs_signature(case)}")
    if repeat:
        raw += f"|r{repeat}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def db_list(case: dict) -> list[dict]:
    return [{"name": Path(f).stem, "filename": f, "path": str(DB_ROOT / f)} for f in case["dbs"]]


def _load_replay_trace(case: dict, traces_source: Path | None) -> list[dict] | None:
    """Находит предсохранённую SQL-трассу для кейса (из --replay-trace или case['trace_file'])."""
    if traces_source is not None:
        if traces_source.is_file():
            data = json.loads(traces_source.read_text(encoding="utf-8"))
            if isinstance(data, list) and data and "case_id" in data[0]:
                for r in data:
                    if r.get("case_id") == case["id"] and r.get("trace"):
                        return r["trace"]
                return None
            return data if isinstance(data, list) else None
        if traces_source.is_dir():
            cand = traces_source / f"{case['id']}.json"
            if cand.exists():
                return json.loads(cand.read_text(encoding="utf-8"))
            res_file = traces_source / "results.json"
            if res_file.exists():
                for r in json.loads(res_file.read_text(encoding="utf-8")):
                    if r.get("case_id") == case["id"] and r.get("trace"):
                        return r["trace"]
    if case.get("trace_file"):
        p = ROOT / case["trace_file"]
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    return None


async def _run_replay(client, case: dict, prompts_dir: Path, model: str, trace: list[dict]) -> tuple[str, list[dict], dict]:
    """Выполняет 1 финальный вызов LLM по готовой SQL-трассе без повторного tool-loop."""
    dbs = db_list(case)
    is_multi = len(dbs) > 1
    system_prompt, skill_name = build_system_prompt(
        dbs[0]["filename"], case["query"],
        multi_db=is_multi, available_databases=dbs if is_multi else None,
        prompts_dir=prompts_dir,
    )
    tool_calls = [{"id": f"replay_{i}", "name": t.get("tool", "execute_sql"), "input": t.get("input", {})}
                  for i, t in enumerate(trace, 1)]
    tool_results = [{"id": f"replay_{i}", "content": t.get("result", "")}
                    for i, t in enumerate(trace, 1)]
    messages = [
        {"role": "user", "content": case["query"]},
        {"role": "assistant", "content": "", "tool_calls": tool_calls},
        {"role": "tool_results", "results": tool_results},
    ]
    sql_tool = SQL_TOOL_MULTI if is_multi else SQL_TOOL
    loop = asyncio.get_running_loop()
    turn = await loop.run_in_executor(None, lambda: client.complete(
        model=model, system=system_prompt, messages=messages,
        tools=[sql_tool], max_tokens=DEFAULT_MAX_TOKENS,
    ))
    usage = {
        "input_tokens": turn.input_tokens,
        "output_tokens": turn.output_tokens,
        "cost_usd": turn.cost_usd,
        "api_calls": 1,
        "stop_reason": turn.stop,
        "skill": skill_name,
        "replay": True,
    }
    return turn.text or "", trace, usage


async def run_case(client, case: dict, prompts_dir: Path, model: str,
                   use_cache: bool = True, max_rounds: int = 15,
                   replay_trace: list[dict] | None = None, repeat: int = 0) -> dict:
    trace_sig = hashlib.sha256(json.dumps(replay_trace, sort_keys=True).encode()).hexdigest()[:8] if replay_trace else "live"
    key = cache_key(case, prompts_dir, client.provider, model, trace_sig,
                    DEFAULT_MAX_TOKENS, max_rounds, repeat)
    cache_file = CACHE_DIR / f"{key}.json"
    if use_cache and cache_file.exists():
        res = json.loads(cache_file.read_text(encoding="utf-8"))
        res["cached"] = True
        return res

    dbs = db_list(case)
    started = time.time()
    try:
        if replay_trace is not None:
            text, trace, usage = await _run_replay(client, case, prompts_dir, model, replay_trace)
        else:
            text, trace, usage = await run_tool_loop(
                client, case["query"], [], dbs[0]["filename"],
                model=model,
                multi_db_list=dbs if len(dbs) > 1 else None,
                prompts_dir=prompts_dir,
                max_rounds=max_rounds,
            )
        error = None
    except Exception as e:  # сетевые/API ошибки не должны ронять весь прогон
        text, trace, usage, error = "", [], {"input_tokens": 0, "output_tokens": 0, "stop_reason": "error"}, repr(e)

    res = {
        "case_id": case["id"], "query": case["query"], "text": text, "trace": trace,
        "usage": {k: v for k, v in usage.items() if k != "system_prompt"},
        "cost_usd": cost_usd(usage, model), "seconds": round(time.time() - started, 1),
        "error": error, "cached": False, "repeat": repeat,
    }
    if error is None:  # ошибки в кеш не кладём
        CACHE_DIR.mkdir(exist_ok=True)
        cache_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


def missing_reference_files(case: dict) -> list[str]:
    """Файлы эталона/трассы из кейса, которых нет на диске (references/ не в git)."""
    return [rel for rel in (case.get("reference"), case.get("trace_file")) if rel and not (ROOT / rel).exists()]


async def run_all(cases: list[dict], prompts_dir: Path, model: str, budget_usd: float,
                  use_cache: bool = True, concurrency: int = 3, provider: str | None = None,
                  replay: bool = False, traces_source: Path | None = None, repeats: int = 1) -> list[dict]:
    """Прогоняет каждый кейс `repeats` раз (независимые ответы модели; повтор №k кешируется отдельно)."""
    client = make_client(provider)
    sem = asyncio.Semaphore(concurrency)
    spent, inflight, finished = 0.0, 0, []  # finished — стоимость завершённых (не из кеша) вызовов

    async def one(case, repeat):
        nonlocal spent, inflight
        async with sem:
            rtrace = _load_replay_trace(case, traces_source) if (replay or traces_source) else None
            if (replay or traces_source) and rtrace is None:
                # без трассы run_case ушёл бы в дорогой live tool-loop — это не то, что просили флагом --replay
                return {"case_id": case["id"], "repeat": repeat, "skipped": "no_trace", "cost_usd": 0.0}
            # учитываем уже запущенные вызовы по средней стоимости, чтобы параллельность не пробивала бюджет
            reserve = inflight * (sum(finished) / len(finished) if finished else 0.0)
            if spent + reserve >= budget_usd:
                return {"case_id": case["id"], "repeat": repeat, "skipped": "budget", "cost_usd": 0.0}
            inflight += 1
            try:
                res = await run_case(client, case, prompts_dir, model, use_cache, replay_trace=rtrace, repeat=repeat)
            finally:
                inflight -= 1
            if not res["cached"]:
                finished.append(res["cost_usd"])
            spent += 0.0 if res["cached"] else res["cost_usd"]
            res["checks"] = scoring.run_checks(case, res)
            res["det_score"] = scoring.det_score(res["checks"])
            return res

    return await asyncio.gather(*(one(c, k) for c in cases for k in range(max(repeats, 1))))


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill", default="dossier")
    ap.add_argument("--prompts-dir", default="prompts", type=Path)
    ap.add_argument("--split", default="all", choices=["train", "holdout", "all"])
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--provider", choices=["openrouter", "anthropic"], default=None)
    ap.add_argument("--budget-usd", type=float, default=2.0)
    ap.add_argument("--repeats", type=int, default=1, help="сколько независимых прогонов на кейс (для оценки шума)")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--replay", action="store_true",
                    help="использовать сохранённую SQL-трассу кейса (1 запрос к модели вместо tool-loop)")
    ap.add_argument("--replay-from", type=Path,
                    help="каталог или results.json с сохранёнными SQL-трассами для replay")
    ap.add_argument("--out", type=Path, help="каталог артефактов (по умолчанию promptopt/runs/<ts>)")
    args = ap.parse_args()

    cases = load_cases(args.skill, args.split, args.ids)
    if not cases:
        sys.exit("Нет кейсов")
    for c in cases:
        if (miss := missing_reference_files(c)):
            print(f"[warn] {c['id']}: нет файлов {miss} — соберите: uv run python -m promptopt.references", file=sys.stderr)
    results = asyncio.run(run_all(
        cases, args.prompts_dir, args.model, args.budget_usd, not args.no_cache,
        provider=args.provider, replay=args.replay, traces_source=args.replay_from, repeats=args.repeats,
    ))

    out = args.out or ROOT / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    total = sum(r.get("cost_usd", 0) for r in results if not r.get("cached"))
    for r in results:
        if r.get("skipped"):
            print(f"{r['case_id']:<14} SKIPPED ({r['skipped']})")
            continue
        failed = [k for k, v in r["checks"].items() if not v["ok"]]
        rep_tag = f"#{r.get('repeat', 0)} " if args.repeats > 1 else ""
        print(f"{r['case_id']:<14} {rep_tag}det={r['det_score']:.2f} ${r['cost_usd']:.3f} "
              f"{'(cache) ' if r['cached'] else ''}{'FAIL: ' + ', '.join(failed) if failed else 'ok'}")
    scored = [r for r in results if not r.get("skipped")]
    print(f"\nmean det = {sum(r['det_score'] for r in scored) / max(len(scored), 1):.3f}  "
          f"cost = ${total:.3f}  -> {out}")


if __name__ == "__main__":
    main()
