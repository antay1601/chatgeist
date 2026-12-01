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
from llm_core import DB_ROOT, run_tool_loop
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


def load_cases(skill: str, split: str | None = None, ids: list[str] | None = None) -> list[dict]:
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]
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


def db_list(case: dict) -> list[dict]:
    return [{"name": Path(f).stem, "filename": f, "path": str(DB_ROOT / f)} for f in case["dbs"]]


async def run_case(client, case: dict, prompts_dir: Path, model: str,
                   use_cache: bool = True, max_rounds: int = 15) -> dict:
    key = hashlib.sha256(
        f"{prompts_hash(prompts_dir)}|{case['id']}|{case['query']}|{client.provider}|{model}".encode()
    ).hexdigest()[:24]
    cache_file = CACHE_DIR / f"{key}.json"
    if use_cache and cache_file.exists():
        res = json.loads(cache_file.read_text(encoding="utf-8"))
        res["cached"] = True
        return res

    dbs = db_list(case)
    started = time.time()
    try:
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
        "error": error, "cached": False,
    }
    if error is None:  # ошибки в кеш не кладём
        CACHE_DIR.mkdir(exist_ok=True)
        cache_file.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


async def run_all(cases: list[dict], prompts_dir: Path, model: str, budget_usd: float,
                  use_cache: bool = True, concurrency: int = 3, provider: str | None = None) -> list[dict]:
    client = make_client(provider)
    sem = asyncio.Semaphore(concurrency)
    spent = 0.0

    async def one(case):
        nonlocal spent
        async with sem:
            if spent >= budget_usd:
                return {"case_id": case["id"], "skipped": "budget", "cost_usd": 0.0}
            res = await run_case(client, case, prompts_dir, model, use_cache)
            spent += 0.0 if res["cached"] else res["cost_usd"]
            res["checks"] = scoring.run_checks(case, res)
            res["det_score"] = scoring.det_score(res["checks"])
            return res

    return await asyncio.gather(*(one(c) for c in cases))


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
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--out", type=Path, help="каталог артефактов (по умолчанию promptopt/runs/<ts>)")
    args = ap.parse_args()

    cases = load_cases(args.skill, args.split, args.ids)
    if not cases:
        sys.exit("Нет кейсов")
    results = asyncio.run(run_all(cases, args.prompts_dir, args.model, args.budget_usd, not args.no_cache,
                                  provider=args.provider))

    out = args.out or ROOT / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    total = sum(r.get("cost_usd", 0) for r in results if not r.get("cached"))
    for r in results:
        if r.get("skipped"):
            print(f"{r['case_id']:<14} SKIPPED ({r['skipped']})")
            continue
        failed = [k for k, v in r["checks"].items() if not v["ok"]]
        print(f"{r['case_id']:<14} det={r['det_score']:.2f} ${r['cost_usd']:.3f} "
              f"{'(cache) ' if r['cached'] else ''}{'FAIL: ' + ', '.join(failed) if failed else 'ok'}")
    scored = [r for r in results if not r.get("skipped")]
    print(f"\nmean det = {sum(r['det_score'] for r in scored) / max(len(scored), 1):.3f}  "
          f"cost = ${total:.3f}  -> {out}")


if __name__ == "__main__":
    main()
