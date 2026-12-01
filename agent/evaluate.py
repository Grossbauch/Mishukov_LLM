"""Compare criterion scores from real grading runs against fixed labels."""

import json
from datetime import datetime
from uuid import uuid4

from grading_trace import GradingTrace, open_langfuse
from run_grader import DEFAULT_RUBRIC, DEFAULT_TRACE_DIR, EXAMPLES, create_model, grade_file


def main() -> int:
    from check_env import model_id

    expected = json.loads((EXAMPLES / "expected.json").read_text(encoding="utf-8"))
    model = create_model()
    name = model_id()
    langfuse = open_langfuse()
    results = []
    completed = True
    try:
        for filename, reference in expected.items():
            trace = GradingTrace(DEFAULT_TRACE_DIR, name, langfuse)
            report = grade_file(EXAMPLES / filename, DEFAULT_RUBRIC, model, trace)
            actual = {grade["criterion_id"]: grade["points"] for grade in report.get("grades", [])}
            success = actual == reference
            results.append({
                "case": filename,
                "expected": reference,
                "actual": actual,
                "success": success,
                "status": report["status"],
                "reason": report.get("reason"),
                "trace_id": trace.id,
                "langfuse_url": trace.langfuse_url,
                "cost_rub": trace.cost_rub,
            })
            print(f"{filename}: {'OK' if success else 'FAIL'} {actual} | {trace.id}", flush=True)
            if report.get("http_status") == 503:
                completed = False
                print(report["reason"], flush=True)
                break
    finally:
        if langfuse:
            langfuse.flush()

    count = sum(case["success"] for case in results)
    summary = {
        "date": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model": name,
        "passed": count,
        "total": len(expected),
        "attempted": len(results),
        "completed": completed,
        "cases": results,
    }
    file = DEFAULT_TRACE_DIR / f"evaluation-{uuid4().hex}.json"
    file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if not summary["completed"]:
        print(f"Замер прерван. Запущено примеров: {len(results)}/{len(expected)}. Подробности: {file}")
        return 1
    print(f"Совпадение по всем критериям: {count}/{len(expected)}. Результаты: {file}")
    return 0 if count == len(expected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
