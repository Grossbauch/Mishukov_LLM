"""Read attachments in memory. An uploaded filename is never used as a local path."""

import csv
import re
from io import BytesIO, StringIO
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from pypdf import PdfReader

from memory.workspace import Paper


MAX_BYTES = 4 * 1024 * 1024
MAX_MATERIAL = 120_000
FORMATS = {".txt", ".md", ".pdf", ".docx", ".xlsx", ".csv"}
TABLE_FORMATS = {".xlsx", ".csv"}


class InputError(ValueError):
    pass


def checked_suffix(filename, size):
    ext = Path(filename).suffix.lower()
    if ext not in FORMATS:
        raise InputError("Нужен файл TXT, MD, PDF, DOCX, XLSX или CSV.")
    if not size or size > MAX_BYTES:
        raise InputError("Нужен непустой файл до 4 МБ.")
    return ext


def table_rows(data, ext):
    if ext == ".csv":
        text = data.decode("utf-8-sig")
        header = text.splitlines()[0]
        sep = max((";", ",", "\t"), key=header.count)
        yield from csv.reader(StringIO(text), delimiter=sep)
    else:
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = book.worksheets[0]
            if (sheet.max_column or 0) > 100:
                raise InputError("Слишком много столбцов. Оставьте до 100 на первом листе.")
            yield from sheet.iter_rows(values_only=True)
        finally:
            book.close()


def table_values(data, ext):
    rows = table_rows(data, ext)
    values = []
    try:
        for row in rows:
            if len(row) > 100:
                raise InputError("Оставьте до 100 столбцов на первом листе.")
            values.append([v if v is None or isinstance(v, (str, int, float, bool)) else str(v) for v in row])
    finally:
        rows.close()
    return values


def check_archive(data):
    with ZipFile(BytesIO(data)) as archive:
        if sum(f.file_size for f in archive.infolist()) > 24 * MAX_BYTES:
            raise InputError("Документ слишком большой после распаковки.")


def text_value(value):
    return "" if value is None else str(value).strip()


def read_work_rows(filename, data):
    ext = checked_suffix(filename, len(data))
    try:
        if ext == ".xlsx":
            check_archive(data)
        rows = table_values(data, ext)
    except InputError:
        raise
    except Exception as exc:
        raise InputError("Не удалось прочитать таблицу. Пришлите XLSX или CSV в UTF-8.") from exc
    if len(rows) < 2 or not any(map(text_value, rows[0])):
        raise InputError("На первом листе нужны заголовки в первой строке и хотя бы одна строка работы.")
    width = max(map(len, rows))
    return [row + [None] * (width - len(row)) for row in rows]


def column_details(rows):
    return [
        {"number": i, "letter": get_column_letter(i), "header": text_value(header)[:160],
         "empty": not any(text_value(row[i-1]) for row in rows[1:])}
        for i, header in enumerate(rows[0], 1)
    ]


def work_papers(table, index):
    header = table.rows[0]
    answers = sorted(table.plan.answers)
    papers, skipped = [], 0
    for row_number, row in enumerate(table.rows[1:], 2):
        values = [text_value(row[i-1]) for i in answers]
        if not any(values):
            skipped += 1
            continue
        text = "\n".join(f"{text_value(header[i-1]) or get_column_letter(i)} — {value or '∅'}"
                         for i, value in zip(answers, values))
        if len(text) > 12000:
            raise InputError(f"В строке {row_number} больше 12 000 символов в выбранных столбцах.")
        papers.append(Paper(label=f"Таблица {index+1}, строка {row_number}", text=text,
                            table_index=index, row_index=row_number))
    if not papers:
        raise InputError("В выбранных столбцах нет ответов. Укажите, какие столбцы использовать.")
    return papers, skipped


def read_file(filename: str, data: bytes, *, works: bool):
    ext = checked_suffix(filename, len(data))
    try:
        if ext in {".docx", ".xlsx"}:
            check_archive(data)
        if ext in TABLE_FORMATS:
            text = "\n".join(" | ".join(map(text_value, row)) for row in table_values(data, ext))
        elif ext == ".docx":
            doc = Document(BytesIO(data))
            lines = [p.text for p in doc.paragraphs]
            lines.extend(" | ".join(c.text for c in row.cells) for t in doc.tables for row in t.rows)
            text = "\n".join(lines)
        elif ext == ".pdf":
            pdf = PdfReader(BytesIO(data))
            if pdf.is_encrypted or len(pdf.pages) > 80:
                raise InputError("Нужен PDF без пароля, до 80 страниц.")
            pages = [page.extract_text() or "" for page in pdf.pages]
            if any(not page.strip() for page in pages):
                raise InputError("Есть страницы без извлекаемого текста. Уберите пустые страницы или распознайте скан.")
            text = "\n".join(pages)
        else:
            text = data.decode("utf-8-sig")
    except InputError:
        raise
    except Exception as exc:
        raise InputError("Не удалось прочитать файл. Проверьте формат и кодировку UTF-8.") from exc
    text = text.strip()
    if not text or "\0" in text:
        raise InputError("Нужен документ с текстом. Для сканов требуется предварительное распознавание.")
    if works:
        if len(text) > 12000:
            raise InputError("Одна работа должна занимать не более 12 000 символов.")
        return [Paper(label=Path(filename).stem[:80], text=text)], 0
    return text


def write_row(sheet, row):
    sheet.append([re.sub(r"[\x00-\x08\x0b-\x1f]", "", s) if isinstance(s, str) else s for s in row])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def spreadsheet(space):
    book = Workbook()
    by_table = {}
    for paper in space.papers:
        by_table.setdefault(paper.table_index, []).append(paper)
    book.remove(book.active)
    for index, table in enumerate(space.tables):
        source = book.create_sheet(f"Таблица {index+1}")
        source.freeze_panes = "A2"
        for row in table.rows:
            write_row(source, row)
        score, comment = table.plan.score, table.plan.comment
        width = len(table.rows[0])
        if (score is None and comment is None and width >= 2
                and table.rows[0][-2:] == ["Столбец 1", "Столбец 2"]
                and all(i not in table.plan.answers for i in (width - 1, width))
                and all(not any(map(text_value, row[-2:])) for row in table.rows[1:])):
            score, comment = width - 1, width
        score = score or source.max_column + 1
        source.cell(1, score, table.plan.score_title or "Балл").data_type = "s"
        comment = comment or source.max_column + 1
        source.cell(1, comment, table.plan.comment_title or "Комментарий").data_type = "s"
        source.column_dimensions[get_column_letter(comment)].width = 65
        for paper in by_table.get(index, []):
            result = paper.result or {}
            if result.get("status") == "proposed":
                source.cell(paper.row_index, score, result["total"])
                write_comment(source, paper.row_index, comment, result)
    if None in by_table or not book.worksheets:
        sheet = book.create_sheet("Работы")
        sheet.column_dimensions["A"].width = 24
        sheet.column_dimensions["B"].width = 65
        sheet.column_dimensions["D"].width = 65
        write_row(sheet, ["Работа", "Ответ", "Балл", "Комментарий"])
        for row, paper in enumerate(by_table.get(None, []), 2):
            result = paper.result or {}
            write_row(sheet, [paper.label, paper.text, None, None])
            if result.get("status") == "proposed":
                sheet.cell(row, 3, result["total"])
                write_comment(sheet, row, 4, result)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def write_comment(sheet, row, column, result):
    details = [f"{grade['title']} — {grade['points']}/{grade['maximum']}. {grade['reason']}"
               for grade in result.get("grades", [])]
    if result.get("comment"):
        details.append(result["comment"])
    text = "\n".join(details)
    if text:
        cell = sheet.cell(row, column, re.sub(r"[\x00-\x08\x0b-\x1f]", "", text))
        cell.data_type = "s"
        cell.alignment = Alignment(wrap_text=True, vertical="top")
