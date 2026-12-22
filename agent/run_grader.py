import argparse
import json
import sqlite3
import sys
from pathlib import Path

from langchain_core.exceptions import LangChainException
from openai import APIError

from grader import Rubric, build_graph
from grading_trace import GradingTrace, check_langfuse, open_langfuse
from history import now
from playbook import Playbook, teacher_review
from usage_report import DEFAULT_TRACE_DIR, describe, report_usage, totals, usage_record

ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"
DEFAULT_RUBRIC = EXAMPLES / "linear-equation.json"
DEFAULT_PLAYBOOK = DEFAULT_TRACE_DIR / "playbook.sqlite3"


def create_model(model_name: str | None = None, **kwargs):
    from check_env import chat_model

    return chat_model("cheap", model_name=model_name, max_tokens=1200, max_retries=2, **kwargs)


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
                     rules_for=None, review_book=None) -> dict:
    with trace.run(name) as run:
        try:
            submission = submission.strip()
            if not submission or len(submission) > 12_000:
                raise ValueError("Нужен текст работы длиной от 1 до 12000 символов.")
            graph = build_graph(model, rubric, trace, rules_for)
            result = graph.invoke({"submission": submission})
            if result["validation_error"]:
                report = {"status": "manual_review", "reason": result["validation_error"]}
            else:
                report = result["report"]
                if review_book is not None:
                    print_report(report)
                    run["teacher_review"] = teacher_review(model, trace, result["rubric"], submission, report, review_book)
                    run["teacher_review"]["created_at"] = now()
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
        print("Это исходные баллы. Для расчёта итога укажи число решивших в history.py --review ID --solvers N.")


def print_run(report: dict, trace: GradingTrace, *, show_report=True):
    if show_report:
        print_report(report)
    print(describe(totals([usage_record(trace.data)])))
    print(f"ID трейса: {trace.id}")
    print(f"Локальный трейс: {trace.path.resolve()}")
    if trace.langfuse_url:
        print(f"Langfuse: {trace.langfuse_url}")
    elif trace.data.get("langfuse_url_error"):
        print(f"Ссылка Langfuse недоступна: {trace.data['langfuse_url_error']}", file=sys.stderr)
    elif trace.langfuse is None:
        print("Langfuse выключен. Расходы записаны локально.")


def run_chat(rubric: Path, model, name: str, trace_dir: Path, langfuse, book=None) -> int:
    print(f"Агент: Проверяю по критериям из {rubric.name}.")
    print("Агент: Вставь текст синтетической работы. Команды /проверить и /выход вводятся отдельной строкой.")
    lines = []
    while True:
        try:
            line = input("Преподаватель: " if not lines else "")
        except EOFError:
            return 0
        command = line.strip().lower()
        if command == "/выход":
            return 0
        if command != "/проверить":
            lines.append(line)
            continue

        submission = "\n".join(lines).strip()
        lines.clear()
        if not submission:
            print("Агент: Сначала вставь текст работы.")
            continue
        trace = GradingTrace(trace_dir, name, langfuse, mode="chat-ace" if book else "chat")
        print("Агент:")
        report = grade_submission(submission, "Ввод в чате", rubric, model, trace,
                                  book.rules_for if book else None, book)
        if langfuse:
            langfuse.flush()
        print_run(report, trace, show_report=book is None or report["status"] != "proposed")
        print("Агент: Можно вставить следующую работу для этих же критериев или ввести /выход.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Предложить оценку синтетической работы.")
    parser.add_argument("submission", type=Path, nargs="?")
    parser.add_argument("--rubric", type=Path, default=DEFAULT_RUBRIC)
    parser.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
    parser.add_argument("--model", help="Выбрать модель для одного запуска.")
    parser.add_argument("--ace", action="store_true", help="Использовать подтверждённые правила преподавателя.")
    parser.add_argument("--playbook", type=Path, default=DEFAULT_PLAYBOOK, help="Путь к SQLite-плейбуку ACE.")
    trace_options = parser.add_mutually_exclusive_group()
    trace_options.add_argument("--usage", action="store_true", help="Собрать локальную статистику расходов без API.")
    trace_options.add_argument("--check-langfuse", action="store_true", help="Проверить запись в Langfuse без вызова модели.")
    trace_options.add_argument("--sync-langfuse", action="store_true", help="Передать статистику прошлых локальных проверок в Langfuse v3.")
    trace_options.add_argument("--show-trace", type=Path, help="Открыть локальный JSON-трейс без вызова модели.")
    trace_options.add_argument("--show-latest", action="store_true", help="Открыть последний трейс работы.")
    trace_options.add_argument("--chat", action="store_true", help="Вводить текст работ в терминале.")
    args = parser.parse_args()
    if args.chat and args.submission is not None:
        parser.error("В режиме --chat текст работы вводится в терминале.")

    if args.usage:
        report_usage(args.trace_dir)
        return 0

    if args.show_trace or args.show_latest:
        try:
            path = args.show_trace
            if args.show_latest:
                path = max(
                    args.trace_dir.glob("[0-9a-f]" * 32 + ".json"),
                    key=lambda item: item.stat().st_mtime_ns,
                    default=None,
                )
            if path is None:
                print(f"В {args.trace_dir} пока нет трейсов.", file=sys.stderr)
                return 1
            print(path.read_text(encoding="utf-8"))
            return 0
        except OSError as error:
            print(error, file=sys.stderr)
            return 1

    from check_env import ConfigError, model_id

    if args.check_langfuse:
        return check_langfuse()
    if args.sync_langfuse:
        from langfuse_history import sync_history

        return sync_history(args.trace_dir)

    try:
        name = args.model or model_id()
        print(f"Модель: {name}", flush=True)
        model = create_model(name)
        langfuse = open_langfuse()
        book = Playbook(args.playbook) if args.ace else None
        if args.chat:
            return run_chat(args.rubric, model, name, args.trace_dir, langfuse, book)

        trace = GradingTrace(args.trace_dir, name, langfuse, mode="ace" if book else "single")
        try:
            path = args.submission or EXAMPLES / "no-check.txt"
            report = grade_file(path, args.rubric, model, trace, book.rules_for if book else None)
        finally:
            if langfuse:
                langfuse.flush()
        print_run(report, trace)
        return 0 if report["status"] == "proposed" else 1
    except (ConfigError, ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
