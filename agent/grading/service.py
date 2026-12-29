import sqlite3
from pathlib import Path

from langchain_core.exceptions import LangChainException
from openai import APIConnectionError, APIError, APITimeoutError

from grading.grader import Rubric, build_graph
from observability.grading_trace import GradingTrace
from memory.history import now
from memory.playbook import teacher_review


def grade_file(path: Path, rubric: Path, model, trace: GradingTrace, rules_for=None) -> dict:
    try:
        submission = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        with trace.run(path.name) as run:
            report = {"status": "error", "reason": str(error)}
            run["report"] = report
        return report
    return grade_submission(submission, path.name, rubric, model, trace, rules_for)


def grade_submission(submission: str, name: str, rubric: Path | Rubric, model, trace: GradingTrace,
                     rules_for=None, review_book=None, *, context=None) -> dict:
    with trace.run(name) as run:
        try:
            submission = submission.strip()
            if not submission or len(submission) > 12_000:
                raise ValueError("Нужен текст работы длиной от 1 до 12000 символов.")
            graph = build_graph(model, rubric, trace, rules_for, context=context)
            result = graph.invoke({"submission": submission})
            if result["validation_error"]:
                report = {"status": "manual_review", "reason": result["validation_error"]}
            else:
                report = result["report"]
                if review_book is not None:
                    print_report(report)
                    run["teacher_review"] = teacher_review(model, trace, result["rubric"], submission, report, review_book)
                    run["teacher_review"]["created_at"] = now()
        except APITimeoutError:
            report = {"status": "error", "error_kind": "timeout", "reason": "Модель не ответила вовремя."}
        except APIConnectionError:
            report = {"status": "error", "error_kind": "connection", "reason": "Нет связи с провайдером модели."}
        except APIError as error:
            http_status = getattr(error, "status_code", None)
            details = f" (HTTP {http_status})" if http_status else ""
            report = {"status": "error", "reason": f"Ошибка API: {type(error).__name__}{details}"}
            if http_status is not None:
                report["http_status"] = http_status
            if http_status == 503:
                report["reason"] = "API вернул HTTP 503: модель или её провайдер сейчас недоступны."
        except (OSError, ValueError, LangChainException, sqlite3.Error) as error:
            report = {"status": "error", "reason": str(error)}
        run["report"] = report
    return report


def print_report(report: dict):
    if report["status"] != "proposed":
        print(f"Требуется проверка преподавателем. {report['reason']}")
        return

    print(f"Рубрика: {report['rubric_id']} v{report['rubric_version']}")
    for grade in report["grades"]:
        print(f"{grade['title']}: {grade['points']}/{grade['maximum']}. {grade['reason']}")
        if grade["evidence"] is not None:
            print(f"  Из работы: «{grade['evidence']}»")
    print(f"Предложение преподавателю: {report['total']}/{report['maximum']}")
    if any(grade.get("divide_by_solvers") for grade in report["grades"]):
        print("Это исходные баллы. Для расчёта итога укажи число решивших в python -m memory.history --review ID --solvers N.")
