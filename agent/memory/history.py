"""Local grade history. Teacher decisions are append-only and independent of ACE."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from grading.scoring import calculate, parse_points, point_sum
from observability.usage_report import DEFAULT_TRACE_DIR


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "history.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS submissions (
            id TEXT PRIMARY KEY, created TEXT NOT NULL, label TEXT NOT NULL,
            rubric TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL,
            model TEXT, proposal TEXT, mode TEXT
        );
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY, submission_id TEXT NOT NULL REFERENCES submissions(id),
            created TEXT NOT NULL, source TEXT NOT NULL, comment TEXT, result TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS by_submission ON decisions(submission_id, id);
    """)
    return db


def append_decision(db, key, source, comment, result, created):
    db.execute("INSERT INTO decisions(submission_id,created,source,comment,result) VALUES (?,?,?,?,?)",
               (key, created, source, comment, json.dumps(result, ensure_ascii=False)))


def record_trace(db, trace):
    report = trace.get("report") or {}
    if report.get("status") != "proposed" or not report.get("grades"):
        return
    key = trace["trace_id"]
    inserted = db.execute(
        "INSERT INTO submissions VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (key, trace["started_at"], trace["submission"], report["rubric_id"], report["rubric_version"],
         "submitted", trace["model"], json.dumps(report, ensure_ascii=False), trace.get("mode")),
    )
    if not inserted.rowcount:
        return
    review = trace.get("teacher_review") or {}
    if review.get("status") in ("accepted", "reviewed"):
        points = {g["criterion_id"]: g["points"] for g in report["grades"]}
        if review["status"] == "reviewed":
            points[review["criterion_id"]] = review["teacher_points"]
        result = calculate(report["grades"], points)
        append_decision(db, key, "chat", review.get("reason"), result,
                        review.get("created_at", trace["started_at"]))


def save_trace(directory, trace):
    if (trace.get("report") or {}).get("status") == "proposed":
        with closing(connect(directory)) as db, db:
            record_trace(db, trace)


def import_previous(db, directory):
    existing = {row[0] for row in db.execute("SELECT id FROM submissions")}
    for path in directory.glob("[0-9a-f]" * 32 + ".json"):
        if path.stem in existing:
            continue
        try:
            trace = json.loads(path.read_text(encoding="utf-8-sig"))
            if trace["trace_id"] == path.stem:
                with db:
                    record_trace(db, trace)
        except (ValueError, OSError, KeyError, TypeError) as error:
            print(f"Пропущен трейс {path.name} ({type(error).__name__}).", file=sys.stderr)


def find(db, prefix):
    if len(prefix) < 6 or any(c not in "0123456789abcdef" for c in prefix):
        raise ValueError("Укажи ID записи или хотя бы 6 первых символов.")
    rows = db.execute("SELECT * FROM submissions WHERE id LIKE ? LIMIT 2", (prefix + "%",)).fetchall()
    if len(rows) != 1:
        raise ValueError("Нужен ID ровно одной существующей записи.")
    return rows[0]


def decisions(db, key):
    rows = db.execute("SELECT * FROM decisions WHERE submission_id=? ORDER BY id", (key,))
    return [{**json.loads(row["result"]), "created": row["created"], "comment": row["comment"],
             "source": row["source"]} for row in rows]


def review(db, key, changes, *, solvers=None, bonus=None, multiplier=None, comment=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = find(db, key)
        if row["status"] == "absent":
            raise ValueError("Для пропуска нет работы и оценки.")
        report = json.loads(row["proposal"])
        previous = decisions(db, row["id"])
        last = previous[-1] if previous else {}
        points = last.get("points", {g["criterion_id"]: g["points"] for g in report["grades"]})
        for criterion, value in changes.items():
            if criterion not in points:
                raise ValueError(f"Нет критерия {criterion}.")
            points[criterion] = parse_points(value)
        result = calculate(
            report["grades"], points, solvers=solvers if solvers is not None else last.get("solvers"),
            multiplier=parse_points(multiplier) if multiplier is not None else last.get("multiplier", 1),
            bonus=parse_points(bonus) if bonus is not None else last.get("bonus", 0),
        )
        if previous and all(last[k] == v for k, v in result.items()) and last["comment"] == comment:
            return
        append_decision(db, row["id"], "local", comment, result, now())


def mark_absent(db, label, rubric):
    if not label.strip():
        raise ValueError("Укажи код пропущенной работы.")
    key = uuid4().hex
    with db:
        db.execute("INSERT INTO submissions(id,created,label,rubric,version,status) VALUES (?,?,?,?,?,?)",
                   (key, now(), label, rubric.id, rubric.version, "absent"))
    return key


def show(db, row, *, detail=False):
    print(f"{row['id']}  {row['created']}  {row['label']}  {row['rubric']} v{row['version']}")
    if row["status"] == "absent":
        print("  Пропуск. Балл отсутствует.")
        return
    report = json.loads(row["proposal"])
    print(f"  Агент: {report['total']}/{report['maximum']} по рубрике. Режим: {row['mode'] or 'архив'}.")
    if detail:
        print(f"  Модель: {row['model']}")
        for grade in report["grades"]:
            print(f"  {grade['criterion_id']} — {grade['title']}: {grade['points']}/{grade['maximum']}. "
                  f"{grade['reason']}")
    revisions = decisions(db, row["id"])
    if not revisions:
        print("  Решение преподавателя ожидается.")
        if any(g.get("divide_by_solvers") for g in report["grades"]):
            print("  Для расчёта итога требуется число решивших (--solvers).")
    for index, change in enumerate(revisions, start=1):
        if not detail and index < len(revisions):
            continue
        total = "ожидается число решивших" if change["total"] is None else f"итог {change['total']}"
        if change["total"] is not None and "/" in change["exact_total"]:
            total = f"итог {change['exact_total']} (≈ {change['total']:.6g})"
        print(f"  Решение №{index} от {change['created']} · по рубрике {change['raw_total']} · {total}")
        if detail:
            print(f"    Изменение по рубрике относительно агента: "
                  f"{point_sum([change['raw_total'], -report['total']]):+}")
            for key, value in change["points"].items():
                component = change["components"][key]
                print(f"    {key}: {value} → вклад {component if component is not None else 'ожидается'}")
            print(f"    Решивших: {change['solvers'] or '—'}, множитель ×{change['multiplier']}, "
                  f"бонус +{change['bonus']}. Комментарий: {change['comment'] or '—'}")


def main():
    parser = argparse.ArgumentParser(description="История оценок и поправок преподавателя без обращения к модели.")
    parser.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--show", metavar="ID")
    action.add_argument("--review", metavar="ID", help="Подтвердить или скорректировать оценку.")
    action.add_argument("--absent", metavar="КОД", help="Отметить пропуск пятиминутки.")
    parser.add_argument("--rubric", type=Path)
    parser.add_argument("--set", action="append", default=[], metavar="КРИТЕРИЙ=БАЛЛ")
    parser.add_argument("--solvers", type=int)
    parser.add_argument("--bonus")
    parser.add_argument("--multiplier")
    parser.add_argument("--comment")
    args = parser.parse_args()
    if (args.absent is not None) != (args.rubric is not None):
        parser.error("Для пропуска укажи вместе --absent и --rubric.")
    if args.review is None and (args.set or any(v is not None for v in
                                   [args.solvers, args.bonus, args.multiplier, args.comment])):
        parser.error("Укажи --review ID для записи решения.")
    try:
        with closing(connect(args.trace_dir)) as db:
            import_previous(db, args.trace_dir)
            key = args.show
            if args.absent is not None:
                from grading.grader import Rubric

                rubric = Rubric.model_validate_json(args.rubric.read_text(encoding="utf-8-sig"))
                key = mark_absent(db, args.absent, rubric)
            if args.review is not None:
                key = args.review
                changes = {}
                for item in args.set:
                    criterion, sep, value = item.partition("=")
                    if not sep or not criterion or criterion in changes:
                        raise ValueError("Для каждого критерия укажи один раз --set ID=балл.")
                    changes[criterion] = value
                review(db, key, changes, solvers=args.solvers, bonus=args.bonus,
                       multiplier=args.multiplier, comment=args.comment)
            if key is not None:
                show(db, find(db, key), detail=True)
            else:
                rows = db.execute("SELECT * FROM submissions ORDER BY created DESC, rowid DESC LIMIT 30")
                for row in rows:
                    show(db, row)
    except (ValueError, OSError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
