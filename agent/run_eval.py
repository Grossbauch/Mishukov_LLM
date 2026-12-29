"""Compare saved SMART grades in the bot export and the reference workbook."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook


WORK_COLUMNS = (
    "Название проекта", "Описание проекта (кратко о чем проект)",
    "Описание проблемы", "Цель проекта по SMART",
)
SMART_SECTION = re.compile(r"(?im)^\s*4[.)]\s*Цель проекта по SMART[^\n]*\n")
SMART_TOTAL = re.compile(r"(?im)^\s*Оценка\s*:\s*([0-5](?:[.,]\d+)?)\s*/\s*5\b")
SMART_CRITERION = re.compile(
    r"(?m)^\s*([SMART])\s*(?:[—–\-:]|\()[^\n]*?(?<![\d.,])(\d+(?:[.,]\d+)?)\s*/\s*1(?!\d)"
)


def read_rows(path, score_header, comment_header):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book.active.values
        header = [str(value or "").strip().casefold() for value in next(rows)]
        names = (*WORK_COLUMNS, score_header, comment_header)
        if any(header.count(name.casefold()) != 1 for name in names):
            raise ValueError(f"{path.name}: отсутствует или повторяется один из столбцов {names}.")
        *work, score, comment = [header.index(name.casefold()) for name in names]
        result = {}
        for number, row in enumerate(rows, start=2):
            key = tuple(" ".join(str(row[index] or "").split()) for index in work)
            if not any(key):
                continue
            if key in result:
                raise ValueError(f"{path.name}: одинаковые ответы в строках {result[key][0]} и {number}.")
            value = row[score]
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= 5):
                raise ValueError(f"{path.name}: некорректный балл в строке {number}.")
            result[key] = (number, value, str(row[comment] or ""))
        return result
    finally:
        book.close()


def reference_section(comment):
    marker = SMART_SECTION.search(comment)
    section = comment[marker.end():] if marker else ""
    return re.split(r"(?im)^\s*(?:Итоговая оценка|Рекомендация для студента)\s*:", section, maxsplit=1)[0]


def criterion_scores(comment):
    values = {}
    for key, raw in SMART_CRITERION.findall(comment):
        value = float(raw.replace(",", "."))
        if key in values or not 0 <= value <= 1:
            raise ValueError(f"Повторный или некорректный балл SMART по критерию {key}.")
        values[key] = value
    return values


def compare(model_path, reference_path):
    model = read_rows(model_path, "балл", "комментарий")
    reference = read_rows(reference_path, "Столбец 1", "Столбец 2")
    results = []
    for key, (model_row, actual, comment) in model.items():
        if key not in reference:
            continue
        ref_row, overall, reference_comment = reference[key]
        section = reference_section(reference_comment)
        match = SMART_TOTAL.search(section)
        expected = float(match[1].replace(",", ".")) if match else None
        predicted, gold = criterion_scores(comment), criterion_scores(section)
        results.append({
            "model_row": model_row, "reference_row": ref_row, "model_smart": actual,
            "reference_smart": expected, "reference_project_total": overall,
            "model_criteria": predicted, "reference_criteria": gold,
        })
    totals = [row for row in results if row["model_smart"] is not None and row["reference_smart"] is not None]
    criteria = [(row["model_criteria"].get(key), value) for row in totals
                for key, value in row["reference_criteria"].items()]
    errors = [row["model_smart"] - row["reference_smart"] for row in totals]
    return {
        "matched": len(results),
        "only_model_rows": [row[0] for key, row in model.items() if key not in reference],
        "only_reference_rows": [row[0] for key, row in reference.items() if key not in model],
        "missing_model_scores": [row["model_row"] for row in results if row["model_smart"] is None],
        "missing_reference_scores": [row["reference_row"] for row in results if row["reference_smart"] is None],
        "total_correct": errors.count(0),
        "total_count": len(totals),
        "total_exact": errors.count(0) / len(errors) if errors else None,
        "mean_absolute_error": sum(map(abs, errors)) / len(errors) if errors else None,
        "score_differences": dict(sorted(Counter(errors).items())),
        "criteria_correct": sum(a == b for a, b in criteria),
        "criteria_count": len(criteria),
        "criteria_accuracy": sum(a == b for a, b in criteria) / len(criteria) if criteria else None,
        "rows": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--output", type=Path, help="Сохранить JSON с номерами строк и баллами.")
    args = parser.parse_args()
    try:
        report = compare(args.model, args.reference)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({key: value for key, value in report.items() if key != "rows"},
                         ensure_ascii=False, indent=2))
    except (OSError, ValueError, StopIteration) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
