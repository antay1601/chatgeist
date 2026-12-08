"""Пересчёт детерминированных проверок для сохранённых results.json (без вызовов API).

    uv run python -m promptopt.rescore promptopt/runs/<dir> [...]
"""
import json
import sys
from pathlib import Path

from promptopt import scoring
from promptopt.runner import load_cases



def main(dirs: list[str]) -> None:
    cases = {c["id"]: c for c in load_cases("dossier")}
    for d in dirs:
        f = Path(d) / "results.json"
        results = json.loads(f.read_text(encoding="utf-8"))
        for r in results:
            if r.get("skipped"):
                continue
            r["checks"] = scoring.run_checks(cases[r["case_id"]], r)
            r["det_score"] = scoring.det_score(r["checks"])
            failed = [k for k, v in r["checks"].items() if not v["ok"]]
            print(f"{Path(d).name:<12} {r['case_id']:<14} det={r['det_score']:.2f} "
                  f"{'FAIL: ' + ', '.join(failed) if failed else 'ok'}")
        f.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
