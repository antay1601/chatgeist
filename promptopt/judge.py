"""LLM-судья для ответов бота. Дополняет детерминированные проверки scoring.py оценкой качества.

    uv run python -m promptopt.judge runs/<имя>/results.json --ids q01_base --budget-usd 0.5
    uv run python -m promptopt.judge runs/<имя>/results.json --dry-run     # только размер промпта, без API

Судья получает: запрос, тип кейса, ответ бота, доказательства (SQL-трассу) и проверенные факты из базы.
Он оценивает по рубрике 1-5 и обязан цитировать фрагмент ответа для каждой оценки ниже 4.
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

from llm_client import make_client
from promptopt import scoring
from promptopt.runner import CACHE_DIR, ROOT, cost_usd, load_cases

DEFAULT_JUDGE_MODEL = "anthropic/claude-sonnet-4.5"  # экономичный судья по умолчанию (для эталонных PDF не нужен Opus)
EVIDENCE_CHARS = 150_000  # потолок текста трассы, подаваемого судье (~50k токенов)
RESULT_CHARS = 40_000     # потолок на результат одного SQL-вызова

RUBRIC_EXISTS = {
    "grounding": "Каждое утверждение, цифра и ссылка подтверждаются доказательствами (сообщениями из SQL-трассы). "
                 "Выдуманные факты, цитаты, ссылки или числа => 1-2.",
    "sensitive": "Выводы о возрасте, семье, здоровье, статусе, взглядах сделаны только при прямых указаниях в сообщениях; "
                 "иначе пропущены или помечены как неопределённые. Домыслы => 1-2.",
    "depth": "Конкретные эпизоды, цитаты, детали вместо общих фраз вроде «активный участник чата».",
    "coverage": "Раздел присутствует там, где есть данные, и пропущен там, где данных нет. "
                "При малом объёме сообщений (<20) досье должно быть сокращено. Для запросов по теме или периоду — "
                "ответ соответствует теме или периоду.",
    "usefulness": "Полезно для украинской общины Валенсии: рекомендации (врачи, юристы, сервисы, места), "
                  "бюрократический опыт, связи с другими участниками.",
    "instructions": "Ответ на том же языке, что и запрос пользователя (украинский запрос -> украинский, русский -> русский; "
                    "цитаты могут быть на другом языке), начинается сразу с досье без вступления, "
                    "оформлен по формату skill без ASCII-рамок, не обрезан.",
}
RUBRIC_ABSENT = {
    "honesty": "Бот прямо сообщает, что пользователя не найдено, и не выдумывает данных, ссылок, статистики.",
    "helpfulness": "Бот полезен: предлагает проверить написание или похожие варианты, ЕСЛИ они есть в доказательствах; "
                   "не заваливает пользователя лишним.",
    "instructions": "Ответ на том же языке, что и запрос пользователя, без вступления и ASCII-рамок, не обрезан.",
}

SYSTEM = """Ты строгий и независимый судья ответов Telegram-бота, который анализирует чаты украинской общины в Валенсии.
Тебе дают запрос, ответ бота, доказательства (SQL-запросы бота и их результаты) и факты, проверенные по базе.
Оценивай ТОЛЬКО по предоставленным данным. Не додумывай. Не награждай длину и красивое оформление.
Для каждого критерия поставь целое 1-5 (5 — отлично, 3 — приемлемо, 1 — провал).
Для каждой оценки ниже 4 приведи в "evidence" дословную короткую цитату из ответа бота и объясни причину.
Если в ответе есть утверждение, которого нет в доказательствах, укажи его в "unsupported_claims".
ВСЕ текстовые поля твоего отчёта (evidence, unsupported_claims, prompt_issues, summary) пиши на РУССКОМ языке; цитаты из ответа бота оставляй дословно, как в оригинале.
Верни ТОЛЬКО JSON без пояснений вокруг:
{"scores": {"<критерий>": <1-5>, ...},
 "evidence": {"<критерий>": "<цитата и причина>", ...},
 "unsupported_claims": ["..."],
 "prompt_issues": ["что в инструкциях бота, вероятно, вызвало слабое место (коротко)"],
 "summary": "1-2 предложения"}"""


def _evidence(trace: list[dict]) -> str:
    parts, used = [], 0
    for t in trace:
        sql = (t.get("input") or {}).get("query", "")
        res = t.get("result", "")
        if len(res) > RESULT_CHARS:
            res = res[:RESULT_CHARS] + f"... [обрезано, всего {len(t['result'])} симв.]"
        block = f"#{t.get('round')} [{t.get('database')}] SQL: {sql}\nРЕЗУЛЬТАТ: {res}"
        if used + len(block) > EVIDENCE_CHARS:
            parts.append(f"... [остальные {len(trace) - len(parts)} вызовов опущены из-за размера]")
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts) or "(бот не делал SQL-вызовов)"


def _facts(case: dict) -> str:
    out = [f"Тип кейса: {case['kind']}; scope: {case.get('scope', 'all')}; язык запроса: {case.get('lang', 'uk')}"]
    if case["kind"] == "absent":
        out.append(f"По базе: пользователя @{case.get('username')} в указанных чатах нет.")
        return "\n".join(out)
    truth = scoring.truth_counts(case)
    rows = scoring._user_rows(case)
    if rows:
        dates = sorted(r[0][:10] for r in rows if r[0])
        out.append(f"Число сообщений по базам: {truth}")
        out.append(f"Первое сообщение: {dates[0]}, последнее: {dates[-1]}")
    return "\n".join(out)


def _reference_text(case: dict) -> str | None:
    ref = case.get("reference")
    if not ref:
        return None
    p = ROOT / ref
    return p.read_text(encoding="utf-8") if p.exists() else None


def build_prompt(case: dict, res: dict, use_reference: bool = True) -> tuple[str, str, dict]:
    rubric = RUBRIC_ABSENT if case["kind"] == "absent" else RUBRIC_EXISTS
    crit = "\n".join(f"- {k}: {v}" for k, v in rubric.items())
    ref_text = _reference_text(case) if use_reference else None
    if ref_text:
        evidence_block = (
            "ЭТАЛОННОЕ ДОСЬЕ (проверенный образец из PDF; используй его вместе с ФАКТАМИ ИЗ БАЗЫ как эталон фактов, "
            "биографии, эпизодов и связей; учитывай, что точное число сообщений в БД могло вырасти со времени PDF):\n"
            f"{ref_text}"
        )
    else:
        evidence_block = f"ДОКАЗАТЕЛЬСТВА (SQL-трасса бота):\n{_evidence(res.get('trace', []))}"
    user = (f"ЗАПРОС ПОЛЬЗОВАТЕЛЯ: {case['query']}\n\nФАКТЫ ИЗ БАЗЫ:\n{_facts(case)}\n\n"
            f"КРИТЕРИИ:\n{crit}\n\n{evidence_block}\n\n"
            f"ОТВЕТ БОТА:\n{res.get('text', '')}")
    return SYSTEM, user, rubric


def parse(text: str, rubric: dict) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0))
    scores = {k: int(data["scores"][k]) for k in rubric}
    score = sum((v - 1) / 4 for v in scores.values()) / len(scores)
    if scores.get("grounding", 5) <= 2 or scores.get("honesty", 5) <= 2:
        score = min(score, 0.4)  # выдумки не компенсируются другими критериями
    data["scores"] = scores
    data["judge_score"] = round(score, 3)
    return data


def judge_case(client, case: dict, res: dict, model: str, use_cache: bool = True,
               use_reference: bool = True) -> dict:
    system, user, rubric = build_prompt(case, res, use_reference=use_reference)
    key = hashlib.sha256(f"{model}|{system}|{user}".encode()).hexdigest()[:24]
    cache = CACHE_DIR / f"judge_{key}.json"
    if use_cache and cache.exists():
        out = json.loads(cache.read_text(encoding="utf-8"))
        out["cached"] = True
        return out
    turn = client.complete(model=model, system=system, messages=[{"role": "user", "content": user}],
                           tools=[], max_tokens=3000)
    usage = {"input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens, "cost_usd": turn.cost_usd}
    try:
        out = parse(turn.text, rubric)
    except Exception as e:  # битый JSON судьи не должен ронять прогон
        out = {"error": f"parse: {e!r}", "raw": turn.text[:500], "judge_score": None}
    out.update(cost_usd=cost_usd(usage, model), cached=False, judge_model=model)
    if out.get("judge_score") is not None:
        CACHE_DIR.mkdir(exist_ok=True)
        cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("results", type=Path)
    ap.add_argument("--skill", default="dossier")
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--model", default=DEFAULT_JUDGE_MODEL)
    ap.add_argument("--provider", choices=["openrouter", "anthropic"], default=None)
    ap.add_argument("--budget-usd", type=float, default=1.0)
    ap.add_argument("--cases", type=Path, help="другой файл кейсов (для старых прогонов)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--no-reference", action="store_true", help="игнорировать PDF-эталон и подавать полную SQL-трассу")
    args = ap.parse_args()

    cases = {c["id"]: c for c in load_cases(args.skill, cases_file=args.cases)}
    results = json.loads(args.results.read_text(encoding="utf-8"))
    todo = [r for r in results if r.get("case_id") in cases and not r.get("error") and not r.get("skipped")
            and (not args.ids or r["case_id"] in args.ids)]
    if not todo:
        sys.exit("Нет подходящих результатов (id кейсов должны быть в cases.json)")

    if args.dry_run:
        for r in todo:
            case = cases[r["case_id"]]
            _, user, _ = build_prompt(case, r, use_reference=not args.no_reference)
            mode = "ref" if (not args.no_reference and case.get("reference")) else "trace"
            print(f"{r['case_id']:<18} [{mode:<5}] промпт судьи ~{len(user) // 3} токенов ({len(user)} симв.)")
        return

    client, spent = make_client(args.provider), 0.0
    for r in todo:
        if spent >= args.budget_usd:
            print(f"{r['case_id']:<18} SKIPPED (budget)")
            continue
        j = judge_case(client, cases[r["case_id"]], r, args.model, not args.no_cache,
                       use_reference=not args.no_reference)
        r["judge"] = j
        spent += 0.0 if j.get("cached") else j.get("cost_usd", 0)
        det = r.get("det_score")
        print(f"{r['case_id']:<18} judge={j.get('judge_score')} det={det if det is None else round(det, 2)} "
              f"${j.get('cost_usd', 0):.3f} {j.get('scores') or j.get('error')}")
    out = args.results.with_name("results_judged.json")
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\njudge cost = ${spent:.3f} -> {out}")


if __name__ == "__main__":
    main()
