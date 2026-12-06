"""Автоматическая оптимизация промпта skill: оценка -> правка моделью-оптимизатором -> новая оценка -> принятие/откат.

    uv run python -m promptopt.optimize --start promptopt/variants/v3 --name v4 --iterations 3 --budget-usd 4
    uv run python -m promptopt.optimize --start promptopt/variants/v3 --name v4 --iterations 3 --budget-usd 4 --holdout
    uv run python -m promptopt.optimize --dry-run --results promptopt/runs/base_v3_train/results_judged.json

Что делает:
  1. Оценивает стартовый промпт на train (бот + детерминированные проверки + судья). Повторы берутся из кеша бесплатно.
  2. Просит модель-оптимизатор предложить правки по худшим кейсам и повторяющимся замечаниям судьи.
  3. Оценивает кандидата. Принимает, только если judge вырос не менее чем на --min-gain, а det не упал больше чем на 0.02.
  4. Останавливается по бюджету, числу итераций или после двух отказов подряд.
  5. С флагом --holdout один раз сравнивает старт и лучшего кандидата на holdout.

Пишет только в promptopt/variants/<name>* и promptopt/runs/opt_*; каталог prompts/ не трогает.
"""

import argparse
import asyncio
import difflib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from llm_client import make_client
from promptopt import judge as judge_mod
from promptopt import runner
from promptopt.runner import ROOT, cost_usd, load_cases

DEFAULT_OPT_MODEL = "anthropic/claude-opus-4.8"
EDITABLE = ("skills/{skill}.md", "base.md")  # что оптимизатор вправе менять
DET_TOLERANCE = 0.02
MAX_GROWTH = 1.2  # файл skill не должен вырасти больше чем на 20%
MAX_BASE_GROWTH = 1.1

OPT_SYSTEM = """Ты опытный инженер промптов. Тебе дают инструкции Telegram-бота (файлы промпта), результаты его тестов
и вердикты независимого судьи. Твоя задача: внести МИНИМАЛЬНЫЕ целевые правки в промпт, которые устранят
повторяющиеся причины слабых оценок, не ломая то, что уже работает.

Правила:
- Правь причины, а не симптомы: если несколько кейсов страдают от одного, исправь это одной общей инструкцией.
- Правки должны быть общими. ЗАПРЕЩЕНО вписывать в промпт конкретные username, имена, тексты запросов или факты из тестов.
- Не раздувай промпт: лучше заменить и сократить, чем дописать. Размер файла skill не должен вырасти больше чем на 20%.
- Сохраняй формат разделов, SQL-примеры (без `;` в конце запросов) и всё, что в тестах уже работало.
- Если правка из истории не помогла, не повторяй её; пробуй другой подход.
- base.md меняй только если без этого нельзя (например, правило про язык ответа). Он влияет и на другие skill.
- Языковое требование: язык ответа совпадает с языком запроса (украинский запрос -> украинский, русский -> русский).

Формат ответа, строго:
===ANALYSIS===
(3-8 строк: какие повторяющиеся причины ты нашёл и что меняешь)
===CHANGES===
- одна строка на каждую правку
===FILE: skills/<skill>.md===
(ПОЛНЫЙ новый текст файла)
===FILE: base.md===
(ПОЛНЫЙ новый текст файла; блок включай только если менял)
===END==="""


# ---------- оценка ----------

def evaluate(prompts_dir: Path, cases: list[dict], args, state: dict, label: str) -> dict:
    """Прогоняет кейсы, судит ответы. Возвращает метрики и сырые результаты. Деньги учитываются в state['spent']."""
    remaining = args.budget_usd - state["spent"]
    results = asyncio.run(runner.run_all(cases, prompts_dir, args.model, max(remaining, 0.01),
                                         provider=args.provider))
    by_id = {c["id"]: c for c in cases}
    for r in results:
        if r.get("skipped") or r.get("error"):
            continue
        state["spent"] += 0.0 if r.get("cached") else r.get("cost_usd", 0)
        if state["spent"] >= args.budget_usd:
            r["judge"] = {"judge_score": None, "error": "budget"}
            continue
        j = judge_mod.judge_case(state["judge_client"], by_id[r["case_id"]], r, args.judge_model)
        state["spent"] += 0.0 if j.get("cached") else j.get("cost_usd", 0)
        r["judge"] = j
    ok = [r for r in results if r.get("judge") and r["judge"].get("judge_score") is not None]
    det = [r["det_score"] for r in results if "det_score" in r]
    m = {
        "label": label,
        "det": sum(det) / len(det) if det else 0.0,
        "judge": sum(r["judge"]["judge_score"] for r in ok) / len(ok) if ok else 0.0,
        "n_judged": len(ok), "n": len(cases),
        "per_case": {r["case_id"]: {"det": r.get("det_score"), "judge": (r.get("judge") or {}).get("judge_score")}
                     for r in results},
        "complete": len(ok) == len(cases),
    }
    return {"metrics": m, "results": results}


# ---------- запрос к оптимизатору ----------

def _read_files(prompts_dir: Path, skill: str) -> dict[str, str]:
    return {rel.format(skill=skill): (prompts_dir / rel.format(skill=skill)).read_text(encoding="utf-8")
            for rel in EDITABLE}


def build_opt_prompt(prompts_dir: Path, skill: str, ev: dict, history: list[dict]) -> str:
    files = _read_files(prompts_dir, skill)
    results = [r for r in ev["results"] if r.get("judge") and r["judge"].get("judge_score") is not None]
    worst = sorted(results, key=lambda r: r["judge"]["judge_score"])[:3]

    crit: dict[str, list[int]] = {}
    for r in results:
        for k, v in (r["judge"].get("scores") or {}).items():
            crit.setdefault(k, []).append(v)
    crit_line = ", ".join(f"{k}={sum(v) / len(v):.2f}" for k, v in sorted(crit.items()))

    issues = []
    for r in results:
        for p in r["judge"].get("prompt_issues") or []:
            issues.append(f"[{r['case_id']}] {p}")

    parts = [f"=== ТЕКУЩИЕ ФАЙЛЫ ПРОМПТА ===\n"]
    for rel, text in files.items():
        parts.append(f"--- {rel} ({len(text)} симв.) ---\n{text}\n")
    m = ev["metrics"]
    parts.append(f"=== РЕЗУЛЬТАТЫ ===\nСредний judge={m['judge']:.3f}, det={m['det']:.3f}. Средние по критериям судьи: {crit_line}\n"
                 + "\n".join(f"{cid}: det={v['det']}, judge={v['judge']}" for cid, v in m["per_case"].items()))
    parts.append("=== ЗАМЕЧАНИЯ СУДЬИ К ПРОМПТУ (все кейсы) ===\n" + ("\n".join(issues) or "(нет)"))
    parts.append("=== ХУДШИЕ КЕЙСЫ ===")
    for r in worst:
        j = r["judge"]
        failed = [f"{k}: {v['detail']}" for k, v in r.get("checks", {}).items() if not v["ok"]]
        parts.append(
            f"--- {r['case_id']} (judge={j['judge_score']}) ---\nЗапрос: {r['query']}\n"
            f"Проваленные проверки: {failed or 'нет'}\nОценки: {j.get('scores')}\n"
            f"Выдумки/неподтверждённое: {j.get('unsupported_claims')}\nКритика судьи: {j.get('evidence')}\n"
            f"Резюме судьи: {j.get('summary')}\nОтвет бота (начало):\n{r['text'][:5000]}")
    if history:
        parts.append("=== ИСТОРИЯ ПОПЫТОК (не повторяй неудачные) ===\n" + "\n".join(
            f"итерация {h['iter']}: {'ПРИНЯТА' if h['accepted'] else 'ОТКЛОНЕНА'} "
            f"(judge {h['judge_before']:.3f} -> {h['judge_after']:.3f}, det {h['det_before']:.3f} -> {h['det_after']:.3f}); "
            f"правки: {h['changes']}" for h in history))
    return "\n\n".join(parts)


def parse_opt(text: str, skill: str) -> dict:
    def block(name: str, nxt: str) -> str | None:
        m = re.search(rf"===\s*{name}\s*===\s*\n(.*?)(?=\n===\s*(?:{nxt})|\Z)", text, re.S)
        return m.group(1).strip() if m else None

    files = {}
    for m in re.finditer(r"===FILE:\s*(.+?)===\s*\n(.*?)(?=\n===(?:FILE:|END)|\Z)", text, re.S):
        files[m.group(1).strip()] = m.group(2).strip("\n") + "\n"
    changes = block("CHANGES", "FILE:|END|ANALYSIS") or ""
    return {"analysis": block("ANALYSIS", "CHANGES|FILE:|END") or "", "changes": changes, "files": files}


def make_candidate(base_dir: Path, out_dir: Path, parsed: dict, skill: str) -> tuple[bool, str]:
    """Копирует base_dir в out_dir и применяет правки. Возвращает (ok, причина отказа)."""
    skill_rel = f"skills/{skill}.md"
    if skill_rel not in parsed["files"]:
        return False, "оптимизатор не вернул файл skill"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(base_dir, out_dir)
    for rel, new in parsed["files"].items():
        if rel not in [e.format(skill=skill) for e in EDITABLE]:
            return False, f"запрещённый файл {rel}"
        old = (base_dir / rel).read_text(encoding="utf-8")
        limit = MAX_GROWTH if rel == skill_rel else MAX_BASE_GROWTH
        if len(new) > len(old) * limit:
            return False, f"{rel}: рост {len(new) / len(old):.2f}x больше допустимых {limit}x"
        if len(new) < len(old) * 0.5:
            return False, f"{rel}: файл сократился более чем вдвое"
        if "{db_path}" in old and "{db_path}" not in new:
            return False, f"{rel}: пропал плейсхолдер {{db_path}}"
        (out_dir / rel).write_text(new, encoding="utf-8")
    return True, ""


# ---------- основной цикл ----------

def accepted(before: dict, after: dict, min_gain: float) -> bool:
    return (after["complete"] and after["judge"] >= before["judge"] + min_gain
            and after["det"] >= before["det"] - DET_TOLERANCE)


def diff_text(a: Path, b: Path, skill: str) -> str:
    out = []
    for rel in (f"skills/{skill}.md", "base.md"):
        x, y = (a / rel).read_text(encoding="utf-8").splitlines(), (b / rel).read_text(encoding="utf-8").splitlines()
        out += list(difflib.unified_diff(x, y, f"{a.name}/{rel}", f"{b.name}/{rel}", lineterm=""))
    return "\n".join(out)


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--skill", default="dossier")
    ap.add_argument("--start", type=Path, default=ROOT / "variants" / "v3")
    ap.add_argument("--name", default="v4", help="имя итогового варианта в variants/")
    ap.add_argument("--iterations", type=int, default=3)
    ap.add_argument("--budget-usd", type=float, default=4.0, help="общий потолок всех расходов этого запуска")
    ap.add_argument("--min-gain", type=float, default=0.03)
    ap.add_argument("--model", default=runner.DEFAULT_MODEL, help="модель бота")
    ap.add_argument("--judge-model", default=judge_mod.DEFAULT_JUDGE_MODEL)
    ap.add_argument("--opt-model", default=DEFAULT_OPT_MODEL)
    ap.add_argument("--provider", choices=["openrouter", "anthropic"], default=None)
    ap.add_argument("--holdout", action="store_true", help="в конце один раз сравнить старт и лучшего на holdout")
    ap.add_argument("--dry-run", action="store_true", help="только собрать промпт оптимизатора из --results (без API)")
    ap.add_argument("--results", type=Path, help="results_judged.json для --dry-run")
    args = ap.parse_args()

    if args.dry_run:
        if not args.results:
            sys.exit("--dry-run требует --results")
        res = json.loads(args.results.read_text(encoding="utf-8"))
        ok = [r for r in res if r.get("judge")]
        ev = {"results": res, "metrics": {
            "judge": sum(r["judge"]["judge_score"] for r in ok) / len(ok), "det": sum(r["det_score"] for r in res) / len(res),
            "per_case": {r["case_id"]: {"det": r.get("det_score"), "judge": r["judge"]["judge_score"]} for r in ok}}}
        prompt = build_opt_prompt(args.start, args.skill, ev, [])
        print(f"промпт оптимизатора: {len(prompt)} симв., ~{len(prompt) // 3} токенов; system: {len(OPT_SYSTEM)} симв.")
        return

    train = load_cases(args.skill, "train")
    if not train:
        sys.exit("нет train-кейсов")
    run_dir = ROOT / "runs" / f"opt_{datetime.now():%Y%m%d-%H%M%S}"
    run_dir.mkdir(parents=True)
    client = make_client(args.provider)
    state = {"spent": 0.0, "judge_client": client}
    log: list[dict] = []

    def save_eval(ev: dict, name: str) -> None:
        (run_dir / f"{name}.json").write_text(json.dumps(ev["results"], ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[start] оценка {args.start.name} на train ({len(train)} кейсов)")
    best_dir = args.start
    best = evaluate(best_dir, train, args, state, args.start.name)
    save_eval(best, "iter0_start")
    print(f"  judge={best['metrics']['judge']:.3f} det={best['metrics']['det']:.3f} потрачено ${state['spent']:.2f}")
    start_ev, history, rejects = best, [], 0

    for it in range(1, args.iterations + 1):
        if state["spent"] >= args.budget_usd * 0.85:
            print(f"[stop] бюджет: потрачено ${state['spent']:.2f} из ${args.budget_usd:.2f}")
            break
        if not best["metrics"]["complete"]:
            print("[stop] не все ответы оценены судьёй")
            break
        prompt = build_opt_prompt(best_dir, args.skill, best, history)
        turn = client.complete(model=args.opt_model, system=OPT_SYSTEM,
                               messages=[{"role": "user", "content": prompt}], tools=[], max_tokens=16000)
        state["spent"] += cost_usd({"input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens,
                                    "cost_usd": turn.cost_usd}, args.opt_model)
        parsed = parse_opt(turn.text, args.skill)
        (run_dir / f"iter{it}_optimizer_raw.txt").write_text(turn.text, encoding="utf-8")
        cand_dir = ROOT / "variants" / f"{args.name}_i{it}"
        okc, why = make_candidate(best_dir, cand_dir, parsed, args.skill)
        entry = {"iter": it, "changes": parsed["changes"], "analysis": parsed["analysis"],
                 "judge_before": best["metrics"]["judge"], "det_before": best["metrics"]["det"]}
        if not okc:
            print(f"[iter {it}] кандидат отклонён без оценки: {why}")
            entry.update(accepted=False, judge_after=best["metrics"]["judge"], det_after=best["metrics"]["det"], reason=why)
            history.append(entry); log.append(entry); rejects += 1
            if rejects >= 2:
                break
            continue
        ev = evaluate(cand_dir, train, args, state, cand_dir.name)
        save_eval(ev, f"iter{it}_candidate")
        a = accepted(best["metrics"], ev["metrics"], args.min_gain)
        entry.update(accepted=a, judge_after=ev["metrics"]["judge"], det_after=ev["metrics"]["det"],
                     per_case=ev["metrics"]["per_case"])
        print(f"[iter {it}] judge {entry['judge_before']:.3f} -> {entry['judge_after']:.3f}, "
              f"det {entry['det_before']:.3f} -> {entry['det_after']:.3f}: {'ПРИНЯТ' if a else 'ОТКЛОНЁН'} "
              f"(потрачено ${state['spent']:.2f})")
        history.append(entry); log.append(entry)
        if a:
            best, best_dir, rejects = ev, cand_dir, 0
        else:
            rejects += 1
            if rejects >= 2:
                print("[stop] два отказа подряд")
                break

    final_dir = ROOT / "variants" / args.name
    if final_dir.exists():
        shutil.rmtree(final_dir)
    shutil.copytree(best_dir, final_dir)

    hold = None
    if args.holdout and best_dir != args.start:
        hcases = load_cases(args.skill, "holdout")
        if hcases and state["spent"] < args.budget_usd:
            print(f"[holdout] {len(hcases)} кейсов: старт и {args.name}")
            hs = evaluate(args.start, hcases, args, state, args.start.name)
            hb = evaluate(final_dir, hcases, args, state, args.name)
            save_eval(hs, "holdout_start"); save_eval(hb, "holdout_best")
            hold = {"start": hs["metrics"], "best": hb["metrics"]}
            print(f"  start judge={hs['metrics']['judge']:.3f} det={hs['metrics']['det']:.3f}; "
                  f"{args.name} judge={hb['metrics']['judge']:.3f} det={hb['metrics']['det']:.3f}")

    # отчёт
    lines = [f"# Оптимизация {args.skill}: {args.start.name} -> {args.name}", "",
             f"Потрачено: ${state['spent']:.2f} из ${args.budget_usd:.2f}", "",
             f"Train: judge {start_ev['metrics']['judge']:.3f} -> {best['metrics']['judge']:.3f}, "
             f"det {start_ev['metrics']['det']:.3f} -> {best['metrics']['det']:.3f}", ""]
    for h in log:
        lines += [f"## Итерация {h['iter']}: {'принята' if h['accepted'] else 'отклонена'} "
                  f"(judge {h['judge_before']:.3f} -> {h['judge_after']:.3f})", "", h.get("analysis", ""), "",
                  "Правки:", h.get("changes", ""), ""]
        if h.get("reason"):
            lines.append(f"Причина отказа: {h['reason']}\n")
    if hold:
        lines += ["## Holdout (однократно)", "",
                  f"- {args.start.name}: judge {hold['start']['judge']:.3f}, det {hold['start']['det']:.3f}",
                  f"- {args.name}: judge {hold['best']['judge']:.3f}, det {hold['best']['det']:.3f}", ""]
    lines += ["## Diff (старт -> итог)", "", "```diff", diff_text(args.start, final_dir, args.skill), "```"]
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (run_dir / "log.json").write_text(json.dumps({"history": log, "holdout": hold, "spent": state["spent"]},
                                                 ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nитог: {final_dir}  (потрачено ${state['spent']:.2f})\nотчёт: {run_dir / 'report.md'}")


if __name__ == "__main__":
    main()
