"""Paired evaluation on unseen submissions with a frozen teacher-approved playbook."""

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from grading.service import grade_submission
from grading.grader import Rubric
from observability.grading_trace import GradingTrace, open_langfuse
from memory.playbook import Playbook
from llm.config import EXAMPLES, create_model, load_config, model_id
from observability.usage_report import DEFAULT_TRACE_DIR, describe, totals, usage_record


def read_cases(path, rubric):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    keys = [c.id for c in rubric.criteria]
    if (data["rubric_id"], data["version"], data["order"]) != (rubric.id, rubric.version, keys):
        raise ValueError("Набор и рубрика расходятся по ID, версии или порядку критериев.")
    cases = data["cases"]
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Нужен непустой набор с уникальными ID работ.")
    for case in cases:
        labels = case["expected"]
        if not case["submission"].strip() or len(labels) != len(keys) or any(
            type(n) not in (int, float) or n not in c.levels for n, c in zip(labels, rubric.criteria)
        ):
            raise ValueError(f"Некорректная разметка: {case['id']}")
    return cases


def compare(model, name, rubric, cases, rules, repeats, trace_dir, langfuse=None):
    if not rules or repeats < 1:
        raise ValueError("Нужны подтверждённые правила и хотя бы один повтор.")
    pairs = []
    summary = {"model": name, "started_at": datetime.now().astimezone().isoformat(),
               "rubric": rubric.model_dump(mode="json"), "rules": rules, "repeats": repeats,
               "planned_pairs": len(cases) * repeats, "pairs": pairs}
    modes = ("baseline", "ace")
    usage = {mode: [] for mode in modes}
    stop = False
    for repeat in range(repeats):
        for index, case in enumerate(cases):
            pair = {"case": case["id"], "repeat": repeat + 1, "expected": case["expected"]}
            pairs.append(pair)
            order = modes if (repeat + index) % 2 == 0 else tuple(reversed(modes))
            for mode in order:
                trace = GradingTrace(trace_dir, name, langfuse, mode=f"comparison-{mode}")
                report = grade_submission(case["submission"], case["id"], rubric, model, trace,
                                          (lambda _: rules) if mode == "ace" else None)
                usage[mode].append(usage_record(trace.data))
                actual = [g["points"] for g in report.get("grades", [])]
                success = report["status"] == "proposed" and actual == case["expected"]
                trace.score_match(success)
                pair[mode] = {"actual": actual, "status": report["status"], "reason": report.get("reason"),
                              "success": success, "langfuse_url": trace.langfuse_url,
                              "cost_rub": trace.cost_rub, "trace_id": trace.id}
                print(f"{case['id']} #{repeat+1} {mode}: {report['status']} {actual}", flush=True)
                if report.get("http_status") == 503:
                    stop = True
                    break
            if stop:
                break
        if stop:
            break
    complete = [p for p in pairs if all(m in p for m in modes)]
    summary["complete_pairs"] = len(complete)
    summary["completed"] = len(complete) == summary["planned_pairs"]
    passed = {m: sum(p[m]["success"] for p in complete) for m in modes}
    summary["passed_on_complete_pairs"] = passed
    summary["errors"] = {m: sum(m in p and p[m]["status"] == "error" for p in pairs) for m in modes}
    summary["cost_rub"] = {}
    summary["usage"] = {mode: totals(records) for mode, records in usage.items()}
    for m in modes:
        costs = [p[m]["cost_rub"] for p in pairs if m in p]
        summary["cost_rub"][m] = round(sum(costs), 8) if costs and None not in costs else None
    summary["delta_pp"] = (round(100 * (passed["ace"] - passed["baseline"]) / len(complete), 2)
                           if summary["completed"] and not any(summary["errors"].values()) else None)
    for label, winner, loser in [("improved", "ace", "baseline"), ("worsened", "baseline", "ace")]:
        summary[label] = [[p["case"], p["repeat"]] for p in complete
                          if p[winner]["success"] and not p[loser]["success"]
                          and p[loser]["status"] != "error"]
    return summary


def main():
    parser = argparse.ArgumentParser(description="Сравнить точность без памяти и с подтверждённым плейбуком.")
    parser.add_argument("--rubric", type=Path, default=EXAMPLES / "count-rubric.json")
    parser.add_argument("--cases", type=Path, default=EXAMPLES / "ace-holdout.json")
    parser.add_argument("--playbook", type=Path, default=DEFAULT_TRACE_DIR / "playbook.sqlite3")
    parser.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--model")
    args = parser.parse_args()
    try:
        rubric = Rubric.model_validate_json(args.rubric.read_text(encoding="utf-8-sig"))
        cases = read_cases(args.cases, rubric)
        rules = Playbook(args.playbook).rules_for(rubric)
        if not rules or args.repeats < 1:
            parser.error("Сначала подтверди правило для этой рубрики в --chat --ace. Число повторов должно быть ≥1.")
        load_config()
        name = args.model or model_id()
        model = create_model(name)
        client = open_langfuse()
        try:
            result = compare(model, name, rubric, cases, rules, args.repeats, args.trace_dir, client)
            path = args.trace_dir / f"ace-comparison-{uuid4().hex}.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            for mode, stats in result["usage"].items():
                print(f"{mode} — {describe(stats)}")
            print(f"Полных пар: {result['complete_pairs']}/{result['planned_pairs']}. "
                  f"Совпадения: {result['passed_on_complete_pairs']}. Отчёт: {path}")
            if result["delta_pp"] is not None:
                print(f"Разница в точности с ACE: {result['delta_pp']:+.2f} п. п.")
            else:
                print(f"Для вывода о разнице нужен полный прогон без технических ошибок: {result['errors']}.")
            return 0 if result["delta_pp"] is not None else 1
        finally:
            if client:
                client.flush()
    except (KeyError, ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
