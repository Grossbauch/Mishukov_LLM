"""Route teacher messages to the grading workflow."""

import re
from dataclasses import dataclass
from pathlib import Path

from langchain_core.exceptions import LangChainException
from openai import APIError
from openpyxl.utils import column_index_from_string

from grading.grader import Criterion, Rubric
from llm.config import ConfigError
from memory.workspace import ColumnPlan, Paper, Workspace, WorkTable
from teaching.documents import (
    MAX_MATERIAL, TABLE_FORMATS, InputError, column_details,
    read_file, read_work_rows, spreadsheet, work_papers,
)
from teaching.planner import ModelError, wants_rounded_mean
from teaching.search import provider, web_search


WELCOME = """Здравствуйте! Пришлите условие задания или таблицу с ответами. Можно приложить лекцию и написать, что важно при проверке.

Я помогу составить критерии, а после вашего согласия проверю работы и подготовлю Excel с оценками и комментариями.

Чтобы начать другое задание, отправьте /new.

Используйте обезличенные работы. Текст сообщений и материалы для проверки обрабатывает провайдер модели."""
ASK = {
    "method": "Какую методику применить? Например, «Оцени формулировку цели по SMART».",
    "search": "Введите только публичное название и тему методики. Запрос уйдёт в поиск. Не указывайте личные данные.",
    "task": "Отправьте условие и, если есть, своё решение и критерии. Можно текстом или файлом.",
    "lecture": "Пришлите материал текстом или файлом. Разберу его при подготовке критериев.",
    "work": "Пришлите работу текстом или файлом. Для XLSX/CSV нужны заголовки в первой строке и одна работа на строку.",
    "rules": "Напишите критерии или пожелания к комментариям для этой домашней работы.",
    "global": "Напишите общие предпочтения для всех заданий.",
}


@dataclass
class Reply:
    text: str
    filename: str = ""
    data: bytes = b""


def status(space):
    scored = sum((p.result or {}).get("status") == "proposed" for p in space.papers)
    manual = sum((p.result or {}).get("status") == "manual_review" for p in space.papers)
    stage = "утверждены" if space.approved else "на согласовании"
    criteria = f"v{space.version}, {stage}" if space.rubric else "не составлены"
    if space.rubric:
        criteria += f". Итог — {space.rubric.calculation}, максимум {space.rubric.maximum}"
    waiting = len(space.papers) - scored - manual
    return (f"Работ — {len(space.papers)}. С оценкой — {scored}. В очереди — {waiting}. "
            f"Вручную — {manual}.\nКритерии — {criteria}.")


def draft_checklist(space):
    items = [
        "Проверьте, что учесть при составлении критериев",
        f"Задание — {space.assignment[:220] or 'предположу по столбцам и примерам работ'}",
        f"Материалы — {len(space.materials) or 'нет'}",
        f"Общие предпочтения — {space.preferences or 'нет'}",
        f"Указания к заданию — {space.instructions or 'нет'}",
        f"Примеры работ — {min(3, len(space.papers))} из {len(space.papers)}",
    ]
    if space.sources:
        items.append("Источники — " + ", ".join(hit["title"] for hit in space.sources))
    if space.found:
        items.append("Можно выбрать источник из последней выдачи перед составлением критериев.")
    items.append("\nВсё готово? Ответьте «Да» или дополните материалы и пожелания.")
    if not space.assignment:
        items.append("Если у вас есть исходное условие, пришлите его, чтобы я учёл точные требования.")
    return "\n".join(items)


def preview(space):
    rubric = space.rubric
    lines = [f"Критерии v{space.version} · максимум {rubric.maximum}",
             f"Итог — {rubric.calculation}."]
    for index, c in enumerate(rubric.criteria, 1):
        levels = []
        for score, condition in sorted(c.levels.items(), reverse=True):
            points = str(score).removesuffix(".0").replace(".", ",")
            number = re.escape(points).replace(",", "[,.]")
            condition = re.sub(rf"^\s*{number}\s*(?:балл(?:а|ов)?)?\s*[:—–-]\s*", "", condition, count=1, flags=re.I)
            levels.append(f"{points} б. — {' '.join(condition.split())}")
        lines.append(f"{index}. {c.title.strip()}\n" + "\n".join(levels))
    if not space.approved:
        lines.append("Подтвердите критерии или напишите, что изменить.")
    return "\n\n".join(lines)


def describe_paper(paper):
    report = paper.result
    if report["status"] == "manual_review":
        return f"{paper.label} · нужна ручная проверка. {report['reason']}"
    grades = "\n".join(f"• {g['title']} — {g['points']}/{g['maximum']}. {g['reason']}"
                       for g in report["grades"])
    return (f"{paper.label} · итог модели {report['total']}/{report['maximum']}\n{grades}\n"
            f"Комментарий студенту\n{report['comment']}")


def table_reply(space, message):
    failed = [p.label for p in space.papers if (p.result or {}).get("status") == "manual_review"]
    if failed:
        message += ("\nМодель не вернула корректную оценку для строк: " + ", ".join(failed)
                    + ". Для повтора напишите «Перепроверь работы для ручной проверки».")
    return Reply(message, f"grades-v{space.version}.xlsx", spreadsheet(space))

def append_rule(previous, text):
    unique = {}
    for line in (previous + "\n" + text).splitlines():
        line = re.sub(r"(?<=[.!?])\s*\d{1,2}:\d{2}\s*$", "", line.strip())
        line = re.sub(r"(?i)\bты знаешь[, ]+что это такое\??\s*$", "", line)
        line = re.sub(r"(?i)(?:^|(?<=[.!?]))\s*запомни(?: это)?[.!:, ]*", "", line)
        line = " ".join(line.split())
        key = line.casefold().replace("ё", "е").rstrip(".!?")
        if key:
            unique.setdefault(key, line)
    result = "\n".join(unique.values())
    if len(result) > 3500:
        raise InputError("Слишком много указаний. Сократите их или очистите настройки.")
    return result


def output_titles(text):
    rename = re.match(r"^(?:назови|переименуй)\s+(.+)", text, re.I)
    if not rename:
        return {}
    titles = {}
    labels = {"балл": "score_title", "комментарий": "comment_title"}
    phrase = re.sub(r",\s*без слова\s+агента[.!]?$", "", rename[1], flags=re.I)
    for part in phrase.split(","):
        pair = re.fullmatch(r"\s*(?:столбец\s+)?(балл|комментарий)\s*[:=–—-]\s*(.+)", part, re.I)
        if not pair:
            return {}
        title = re.sub(r"[\x00-\x1f]", " ", pair[2]).strip().strip('«»“”"').strip()
        if not 1 <= len(title) <= 100:
            raise InputError("Введите название длиной от 1 до 100 символов.")
        titles[labels[pair[1].casefold()]] = title
    return titles


def change_calculation(space, calculation, *, confirmed=False):
    rubric = space.rubric
    if not rubric:
        raise InputError("Сначала составьте критерии.")
    if rubric.aggregation == calculation:
        return Reply(preview(space))
    revised = rubric.model_copy(update={"version": str(space.version + 1), "aggregation": calculation,
                                        "formula": "", "final_maximum": None})
    updates = []
    for paper in space.papers:
        result = paper.result
        if not result or result["status"] != "proposed":
            continue
        grades = result.get("grades", [])
        points = {g["criterion_id"]: g["points"] for g in grades}
        if len(grades) != len(rubric.criteria) or any(
            points.get(c.id) not in c.levels for c in rubric.criteria
        ):
            raise InputError("Сохранённые баллы расходятся с критериями. Пересчёт отменён.")
        updates.append((result, revised.aggregate(points.values())))
    if updates and not confirmed:
        space.pending = "confirm_recalc_" + calculation
        return Reply(f"Новый итог — {revised.calculation}. Максимум {revised.maximum}. "
                     f"Пересчитать {len(updates)} оценок по сохранённым баллам без повторного вызова модели? "
                     f"Первый итог изменится с {updates[0][0]['total']} на {updates[0][1]}. "
                     "Работы и баллы по критериям сохранятся.")
    space.rubric = revised
    space.version += 1
    space.approved = confirmed
    space.instructions = append_rule(space.instructions, f"Итоговая формула: {revised.calculation}.")
    for result, score in updates:
        result.setdefault("original_total", result["total"])
        result.update(total=score, maximum=revised.maximum, rubric_version=revised.version,
                      recalculated=True)
    if updates:
        return table_reply(space, f"Пересчитано работ — {len(updates)}. Итог — {revised.calculation}. "
                           f"Максимум {revised.maximum}. Критерии v{space.version} утверждены.")
    return Reply(preview(space))


class Dialogue:
    def __init__(self, store, planner):
        self.store = store
        self.planner = planner

    def handle(self, teacher, message="", attachment=None, *, action="", progress=None):
        space = self.store.load(teacher)
        text = message.strip()
        if action:
            command = action
            count = 1
        elif text.partition("@")[0] in ("/start", "/new", "/status", "/smart", "/average") and not attachment:
            command, text, count = text.partition("@")[0][1:], "", 1
        elif text.startswith("/formula ") and not attachment:
            command, text, count = "formula", text.split(maxsplit=1)[1], 1
        elif text.startswith("/"):
            return Reply("Напишите обычным сообщением, что хотите сделать. " + ASK["task"])
        else:
            command, text, count = self._route(space, text, attachment)
            if command == "clarify":
                return Reply(text or "Уточните, что хотите сделать с заданием или работами.")

        if attachment and command not in ("task", "lecture", "work"):
            raise InputError("Пришлите файл с подписью, например «Это учебный материал» или «Это ответы студентов».")
        if command == "new" and (space.assignment or space.materials or space.instructions or space.sources
                                 or space.papers or space.pending_table or space.rubric):
            space.pending = "confirm_new"
            self.store.save(teacher, space)
            return Reply("Начать заново? После подтверждения я удалю текущее задание, критерии, работы и оценки. "
                         "Чтобы сначала сохранить результаты, напишите «Пришли Excel».")
        if command in ("confirm_new", "confirm_edit", "confirm_smart") and space.pending != command:
            raise InputError("Сначала попросите начать новое задание или пересмотреть оценки.")
        if command == "confirm_new":
            space = Workspace(preferences=space.preferences)
            command = "new"
        reply = self._respond(teacher, space, command, text, attachment, count, progress)
        self.store.save(teacher, space)
        return reply

    def _route(self, space, text, attachment):
        if attachment and Path(attachment[0]).suffix.lower() in TABLE_FORMATS:
            caption = text.casefold().strip(" .!:")
            if caption in ("это условие", "это условие задания", "условие задания"):
                return "task", "", 1
            if caption in ("это лекция", "это учебный материал", "лекция"):
                return "lecture", "", 1
            return "work", text, 1
        if attachment and not text:
            if space.pending in ("task", "lecture", "work"):
                return space.pending, "", 1
        if not attachment and space.tables and not space.pending_table and output_titles(text):
            return "rename_output", text, 1
        if not attachment and space.pending_table:
            if re.match(r"^(?:назови|переименуй)\s+(?:столбец\s+)?(?:балл|комментарий)\b", text, re.I):
                return "columns", text, 1
            match = re.fullmatch(r"(?:проверяй|проверить|возьми)\s+(?:столбцы?\s+)?([a-z,\s–-]+)[.!]?", text, re.I)
            if match:
                return "columns", match[1].strip(), 1
        if not attachment and re.fullmatch(r"(отмена|отмени|отменить|нет)[.!]?", text, re.I):
            return "cancel", "", 1
        if not attachment and re.fullmatch(r"(да|согласен|согласна|подтверждаю)[.!]?", text, re.I):
            return self._confirmation(space), "", 1
        if not attachment:
            if (space.rubric and not space.pending_table and wants_rounded_mean(text)
                    and not text.endswith("?") and not re.search(r"\b(?:добавь|убери|удали|замени)\b", text, re.I)
                    and re.search(r"итог|финальн|пересчит|оцени|балл|округл", text, re.I)):
                return "average", "", 1
            if (space.rubric and wants_rounded_mean(space.instructions)
                    and re.fullmatch(r"пересчитай(?:те)? (?:итог|итоги|оценки|баллы)[.!]?", text, re.I)):
                return "average", "", 1
            if space.rubric and ("средн" in space.instructions.lower() or space.rubric.aggregation == "mean"):
                limit = re.search(r"от\s+0\s+до\s+(\d+)\s*[.!]?$", text, re.I)
                if (re.fullmatch(r"(?:да,?\s*)?округл(?:ить|ять) арифметически[.!]?", text, re.I)
                        or (limit and "округл" in space.instructions.lower()
                            and re.search(r"максимум|итогов|финальн", text, re.I)
                            and all(max(c.levels) == int(limit[1]) for c in space.rubric.criteria))):
                    return "average", "", 1
            if re.fullmatch(r"(?:составь|составить|пересоставь) критерии[.!]?", text, re.I):
                return "draft", "", 1
            if re.fullmatch(r"(?:(?:начни|создай|начать|хочу начать)\s+)?новое задание[.!]?", text, re.I):
                return "new", "", 1
            if re.fullmatch(
                r"(?:хочу(?:,? чтобы ты)? )?(?:(?:проверь|проверить|проверил|оцени|оценить|оценил) )?"
                r"(?:новую работу|новая работа|другую работу|другая работа)[.!?]?",
                " ".join(text.split()), re.I,
            ):
                if space.pending_table:
                    return "clarify", "Сначала подтвердите или отмените загрузку таблицы. Для нового задания есть /new.", 1
                if space.assignment or space.papers or space.rubric or space.instructions or space.materials:
                    return "choose_assignment", "", 1
                return "task", "", 1
            if (re.search(r"\bsmart\b", text, re.I)
                    and re.search(r"\bот\s+0\s+до\s+5\b|\b0\s*[-–—]\s*5\b", text)
                    and re.search(r"сумм[ауы]\s+[^\n]*?\s*/\s*5\b", text, re.I)
                    and not re.search(r"округл|целым|целое|дробн|вес", text, re.I)):
                return "smart", "", 1
            smart = re.fullmatch(
                r"оценивай\s+(?:работу|цель(?: проекта)?)\s+по\s+(?:методологи[ие]\s+)?smart"
                r"(?:[.!?,]?\s+ты знаешь[, ]+что это такое[?])?[.!?,]?\s+"
                r"(?:за каждый (?:из )?(?:соблюд[её]нн(?:ых|ый)|выполненн(?:ых|ый)) критери(?:ев|й)\s+"
                r"(?:ученик должен получать\s+)?)"
                r"(\d{1,3})\s*балл(?:а|ов)?[.,]?\s+максимум\s*[-–—]?\s*(\d{1,3})"
                r"(?:\s*балл(?:а|ов)?)?\.?(?:\s+запомни(?: это)?)?[.!]?",
                " ".join(text.split()), re.I,
            )
            if smart:
                if space.pending == "confirm_new":
                    return "clarify", "Подтвердите новое задание словом «Да» или нажмите «Отмена».", 1
                points, maximum = map(int, smart.groups())
                if not 0 < points <= maximum:
                    return "clarify", "Укажите положительный балл за критерий и максимум не ниже этого балла.", 1
                rules = (f"Оценивать цель проекта по SMART.\nЗа каждый выполненный критерий начислять "
                         f"{points} б. Максимум — {maximum} б.")
                return "rules", rules, 1
            if re.fullmatch(r"(?:покажи\s+)?(?:критерии|рубрику)(?:\s+оценивания)?[.!?]?", text, re.I):
                return "show_rubric", "", 1
            if re.fullmatch(
                r"(?:что с проверкой(?:\s+а)?|покажи|статус|(?:попросите\s+)?(?:покажи|показать)\s+"
                r"(?:текущее\s+)?состояние(?:\s+задания)?)\s*[.!?*]?", text, re.I
            ):
                return "status", "", 1
            request = re.fullmatch(
                r"(?:проверь|проверить|проверяй|оцени|оценить|оценивай)\s+"
                r"(?:(первые|первых|следующие|следующих)\s+)?"
                r"([1-9]\d*|все(?: оставшиеся)?|оставшиеся)(?:\s+(?:работ[уыа]?|ответы?)(?: студентов)?)?[.!]?",
                text.casefold(),
            )
            if request:
                limit = int(request[2]) if request[2].isdigit() else None
                return ("grade_first" if request[1] in ("первые", "первых") else "grade"), "", limit
            if re.fullmatch(r"(?:повтори проверку|перепроверь) (?:работы )?(?:для ручной проверки|вручную)[.!]?", text, re.I):
                return "grade_manual", "", None
            if re.fullmatch(r"(?:пришли|отправь|покажи|выгрузи)\s+(?:результаты|оценки|таблицу|файл)?\s*(?:в\s+)?excel[.!]?", text, re.I):
                return "results", "", 1
        intent = self.planner.interpret(space, text, attachment[0] if attachment else "")
        command = intent.action
        if (space.rubric and not attachment and command in ("revise", "rules")
                and intent.calculation and "?" not in text):
            return "calculation", intent.calculation, 1
        if command == "clarify":
            if attachment:
                return "clarify", (intent.reply or "Это условие, материал или работа ученика?") + (
                    " Пришлите этот файл ещё раз с пояснением в подписи."
                ), 1
            return "clarify", intent.reply, 1
        if command in ("approve", "confirm") and re.search(
            r"\?|\b(но|кроме|если|не|нет|однако|только|изменить)\b", text.casefold()
        ):
            return "clarify", "Похоже, вы хотите что-то уточнить. Напишите, что нужно изменить.", 1
        if command == "grade" and re.search(r"\bне\s+(?:провер|оцени|запуска)", text, re.I):
            return "clarify", "Проверку отложил. Можно вернуться к ней в любой момент.", 1
        if command == "confirm":
            command = self._confirmation(space)
        if command == "grade" and intent.first:
            command = "grade_first"
        if command in ("rules", "local", "global", "revise", "method") and not attachment:
            if intent.await_input:
                return "clarify", ASK.get(command, ASK["rules"]), 1
            attr = "preferences" if command == "global" else "instructions"
            previous = getattr(space, attr)
            remaining = "\n".join(line for i, line in enumerate(previous.splitlines(), 1)
                                  if i not in intent.replace_rules)
            text = intent.guidance
            updated = append_rule(remaining, text)
            if set(previous.splitlines()) == set(updated.splitlines()):
                if (space.rubric and attr == "instructions" and wants_rounded_mean(updated)
                        and space.rubric.aggregation != "rounded_mean"):
                    return "average", "", 1
                return "clarify", "Это правило уже сохранено.\n" + updated, 1
            setattr(space, attr, remaining)
        if command in ("lookup", "use_sources"):
            text = intent.query
        elif command == "draft":
            text = intent.guidance
        elif command not in ("task", "lecture", "work", "columns", "method", "rules", "revise", "global", "local"):
            text = ""
        elif intent.await_input and not attachment:
            text = ""
        elif command in ("task", "lecture", "work") and attachment:
            text = intent.guidance if command == "work" else ""
        return command, text, intent.count

    def _confirmation(self, space):
        if space.pending.startswith("confirm_recalc_"):
            return space.pending
        actions = {"confirm_new": "confirm_new", "confirm_edit": "confirm_edit",
                   "confirm_draft": "generate", "confirm_search": "search", "confirm_smart": "confirm_smart"}
        if space.pending in actions:
            return actions[space.pending]
        if space.pending_table:
            return "use_table"
        if space.rubric and not space.approved and not space.pending:
            return "approve"
        return "clarify"

    def _respond(self, teacher, space, command, text, attachment, count, progress):
        pending = space.pending
        space.pending = ""
        if command in ("start", "help"):
            return Reply(WELCOME + ("\n\n" + status(space) if space.assignment else ""))
        if command == "new":
            return Reply("Начато новое задание. Общие предпочтения сохранены.\n" + ASK["task"])
        if command == "choose_assignment":
            space.pending = command
            return Reply("Начать новое задание или добавить работу к текущему? "
                         "При добавлении сохранятся утверждённые критерии и уже выставленные оценки.")
        if command == "status":
            if pending.startswith("confirm_") or pending == "choose_assignment":
                space.pending = pending
            note = "\nТаблица ждёт подтверждения столбцов." if space.pending_table else ""
            return Reply(status(space) + note)
        if command == "show_rubric":
            space.pending = pending
            return Reply(preview(space) if space.rubric else "Критерии пока не составлены.")
        if command == "show_rules":
            space.pending = pending
            return Reply(f"Общие настройки — {space.preferences or 'нет'}\n"
                         f"Для этого задания — {space.instructions or 'нет'}")
        if command == "edit":
            space.pending = "confirm_edit"
            return Reply("Сбросить оценки для пересмотра? Работы и текущие критерии сохранятся. "
                         "Можно сначала попросить файл с оценками.")
        if command == "cancel":
            if space.pending_table and not pending:
                space.pending_table = None
            return Reply("Отменено.")
        if command == "confirm_edit":
            for paper in space.papers:
                paper.result = None
            space.approved = False
            return Reply("Оценки сброшены. Напишите, что изменить в критериях.")
        if command.startswith("confirm_recalc_"):
            if pending != command:
                raise InputError("Предложение пересчёта устарело.")
            return change_calculation(space, command.removeprefix("confirm_recalc_"), confirmed=True)
        if command in ("average", "calculation"):
            return change_calculation(space, "rounded_mean" if command == "average" else text)
        if command == "formula":
            if not space.rubric:
                raise InputError("Сначала составьте критерии.")
            if any(p.result is not None for p in space.papers):
                raise InputError("Уже есть оценки. Сначала попросите пересмотреть их и подтвердите сброс.")
            parts = text.split(maxsplit=1)
            if len(parts) != 2 or not re.fullmatch(r"\d+(?:[.,]\d+)?", parts[0]):
                raise InputError("Пример: /formula 10 Первый критерий × 0,7 + второй × 0,3")
            maximum = float(parts[0].replace(",", "."))
            if not 0 < maximum <= 100000 or len(parts[1]) > 800:
                raise InputError("Максимум должен быть от 0 (исключая 0) до 100000, правило — до 800 символов.")
            changes = {"aggregation": "custom", "formula": parts[1], "final_maximum": maximum}
            if any(getattr(space.rubric, key) != value for key, value in changes.items()):
                space.version += 1
                space.rubric = space.rubric.model_copy(update={"version": str(space.version), **changes})
                space.approved = False
            return Reply(preview(space))
        if command in ("smart", "confirm_smart"):
            if pending in ("confirm_new", "confirm_edit"):
                space.pending = pending
                return Reply("Сначала завершите или отмените текущее подтверждение.")
            if command == "smart" and any(p.result is not None for p in space.papers):
                space.pending = "confirm_smart"
                return Reply("Перейти на SMART от 0 до 5? После подтверждения старые оценки будут сброшены, "
                             "а работы сохранятся. Можно сначала сказать «Пришли Excel».")
            return self._smart_rubric(space)
        graded = any(p.result for p in space.papers)
        if graded and command in (
            "lecture", "draft", "generate", "rules", "global", "clear_global", "method", "use_sources", "clear_search"
        ):
            raise InputError("Уже есть оценки. Если хотите изменить правила, сначала попросите пересмотреть оценки.")
        if command == "lookup":
            if not text:
                return Reply(ASK["search"])
            space.search_query = text
            space.pending = "confirm_search"
            return Reply(f"Отправить в {provider()} запрос «{text}»? Подтвердите или уточните тему.")
        if command == "search" and not text:
            text = space.search_query
        if command in ASK and not text and not attachment:
            space.pending = command
            return Reply(ASK[command])
        if command == "search":
            return self._search(space, text)
        if command == "use_sources":
            if not space.found:
                raise InputError("Сначала попросите найти источники по методике.")
            if text and text not in {str(i) for i in range(1, len(space.found)+1)}:
                raise InputError("Назовите номер источника или попросите использовать все.")
            space.sources = [space.found[int(text)-1]] if text else space.found
            space.found = []
            space.search_query = ""
            space.invalidate()
            return Reply(f"Выбрано источников — {len(space.sources)}. " +
                         ("Теперь можно составить критерии с этими источниками." if space.assignment else ASK["task"]))
        if command == "clear_search":
            if space.sources:
                space.invalidate()
            space.sources, space.found, space.search_query = [], [], ""
            return Reply("Источники и запрос удалены. Ваши указания сохранены.")
        if command == "method":
            return self._method(space, text)
        if command == "work":
            return self._add_papers(space, text, attachment)
        if command == "columns":
            table = space.pending_table
            if not table:
                raise InputError("Сначала пришлите таблицу с работами.")
            if not text:
                return Reply(self._table_preview(table))
            titles = output_titles(text)
            if titles:
                return self._save_table_plan(space, table.rows, table.plan.model_copy(update=titles))
            if re.fullmatch(r"[A-Za-z]{1,3}(?:\s*[-–,]\s*[A-Za-z]{1,3})*", text):
                numbers = [column_index_from_string(s.upper()) for s in re.findall(r"[A-Za-z]+", text)]
                if any(n > len(table.rows[0]) for n in numbers):
                    raise InputError("Такого столбца нет в таблице. Укажите буквы из списка заголовков.")
                answers = set(numbers)
                for start, end in re.findall(r"([A-Za-z]+)\s*[-–]\s*([A-Za-z]+)", text):
                    first, last = sorted(map(column_index_from_string, (start.upper(), end.upper())))
                    answers.update(range(first, last + 1))
                plan = table.plan.model_copy(update={"answers": sorted(answers)})
                return self._save_table_plan(space, table.rows, plan)
            return self._propose_table(space, table.rows, text, table.plan)
        if command == "rename_output":
            if len(space.tables) != 1:
                raise InputError("Переименование после импорта доступно для задания с одной таблицей.")
            table = space.tables[0]
            titles = output_titles(text)
            table.plan = table.plan.model_copy(update=titles)
            space.pending = pending
            names = ", ".join(f"«{name}»" for name in titles.values())
            return Reply(f"Сохранил названия столбцов для следующей выгрузки — {names}.")
        if command == "discard_table":
            space.pending_table = None
            return Reply("Входящая таблица отменена.")
        if command == "use_table":
            table = space.pending_table
            if not table or not table.plan.answers or text:
                raise InputError("Напишите, в каких столбцах находятся ответы.")
            papers, skipped = work_papers(table, len(space.tables))
            reply = self._save_papers(space, papers, skipped)
            space.tables.append(table)
            space.pending_table = None
            if not space.rubric:
                space.pending = "confirm_draft"
                return Reply(f"Принято работ — {len(papers)}. Пустых строк пропущено — {skipped}.\n\n"
                             + draft_checklist(space))
            return reply
        if command in ("task", "lecture"):
            value = read_file(*attachment, works=False) if attachment else text
            if command == "task":
                if space.assignment:
                    raise InputError("Текущее задание уже есть. Если это другое задание, попросите начать новое.")
                if graded:
                    raise InputError("Уже есть оценки. Сначала попросите пересмотреть их.")
                if len(value) > 16000:
                    raise InputError("Условие ограничено 16 000 символами. Пришлите материалы или таблицу с ответами "
                                     "отдельным файлом с пояснением.")
                space.assignment = value
                space.invalidate()
                if attachment and text:
                    space.instructions = append_rule(space.instructions, text)
                return Reply("Задание принял. Пришлите работы, материалы или пожелания. "
                             "Когда всё будет готово, попросите составить критерии.")
            if sum(map(len, space.materials)) + len(value) > MAX_MATERIAL:
                raise InputError("Материалы одного задания ограничены 120 000 символов.")
            space.materials.append(value)
            space.invalidate()
            return Reply(f"Добавлено материалов — {len(space.materials)}. "
                         + ("Если всё готово, можно составить критерии." if space.assignment else ASK["task"]))
        if space.pending_table and command in ("draft", "generate", "grade", "grade_first", "grade_manual"):
            raise InputError("Сначала подтвердите столбцы таблицы или отмените её загрузку.")
        if (command in ("grade", "grade_first", "grade_manual", "approve")
                and space.rubric and space.rubric.aggregation == "sum"
                and wants_rounded_mean(space.instructions) and "Итоговая формула:" not in space.instructions):
            return change_calculation(space, "rounded_mean")
        if command in ("grade", "grade_first", "grade_manual"):
            return self._grade(teacher, space, count, command, progress)
        if command == "results":
            if not space.rubric or not any(p.result for p in space.papers):
                raise InputError("Пока нет результатов.")
            if pending.startswith("confirm_"):
                space.pending = pending
            return table_reply(space, "Таблица с баллами и комментариями.")
        if command == "draft":
            if text:
                space.instructions = append_rule(space.instructions, text)
                space.invalidate()
            if not space.assignment and not space.tables:
                space.pending = "task"
                return Reply("Условия задания пока нет. Составление критериев не запущено.\n"
                             + (f"Сохранённые указания — {space.instructions}\n" if space.instructions else "")
                             + ASK["task"])
            space.pending = "confirm_draft"
            return Reply(draft_checklist(space))
        if command == "generate":
            if pending != "confirm_draft" or not (space.assignment or space.tables) or text:
                raise InputError("Попросите составить критерии и проверьте список материалов перед запуском.")
            self.planner.draft(space)
            return Reply("Проект критериев сохранён.\n\n" + preview(space))
        if command == "approve":
            if not space.rubric:
                raise InputError("Критериев пока нет. Сначала попросите их составить.")
            space.approved = True
            return Reply(f"Утверждена версия {space.version}. Работ — {len(space.papers)}. "
                         "Можно попросить проверить одну или несколько работ.")
        if command == "reject":
            space.approved = False
            return Reply("Проверка приостановлена. Напишите, что изменить в критериях.")
        if command in ("global", "clear_global", "local", "rules", "revise"):
            if command == "local" and space.rubric:
                space.instructions = append_rule(space.instructions, text)
                space.approved = False
                return Reply("Пожелания к комментарию сохранены для следующих работ. "
                             "Уже выставленные баллы не изменятся. Подтвердите критерии ещё раз.")
            if graded:
                raise InputError("Есть оценки по текущим правилам. Сначала попросите пересмотреть их или начать новое задание.")
            if command == "clear_global":
                space.preferences = ""
            elif command == "global":
                space.preferences = append_rule(space.preferences, text)
            else:
                if not text:
                    raise InputError(ASK["rules"])
                space.instructions = append_rule(space.instructions, text)
            if space.rubric and command in ("revise", "rules"):
                self.planner.draft(space, previous=space.rubric)
                return Reply(preview(space))
            space.invalidate()
            scope = "Общие настройки" if command in ("global", "clear_global") else "Указания к заданию"
            saved = space.preferences if command in ("global", "clear_global") else space.instructions
            return Reply(f"{scope} обновлены.\n{saved or 'Пока нет правил.'}\n\n"
                         + ("Можно составить критерии." if space.assignment or space.tables else ASK["task"]))
        raise InputError("Уточните, что хотите сделать с заданием или работами.")

    def _smart_rubric(self, space):
        aspects = {
            "S": ("Конкретность", "Ясен результат и объект изменений."),
            "M": ("Измеримость", "Есть проверяемый показатель и целевое значение."),
            "A": ("Достижимость", "Выполнимость обоснована ресурсами, сроками или ограничениями."),
            "R": ("Релевантность", "Цель напрямую связана с заявленной проблемой."),
            "T": ("Ограниченность во времени", "Срок достижения задан однозначно."),
        }
        levels = {
            0: "Признак отсутствует.",
            1: "Есть слабый намёк на признак.",
            2: "Признак обозначен, но важные детали отсутствуют.",
            3: "Признак в основном понятен, остаётся существенное уточнение.",
            4: "Признак выражен ясно, есть небольшое уточнение.",
            5: "Признак полностью выполнен.",
        }
        space.version += 1
        rubric = Rubric(
            id=space.uid, version=str(space.version),
            assignment=(space.assignment or "Оценить формулировку цели проекта по SMART."),
            reference="Оцени по формулировке цели. Используй описание проблемы и проекта только как контекст.",
            criteria=[Criterion(id=key, title=f"{key} — {title}", levels={
                score: f"{description} {target}" for score, description in levels.items()
            }) for key, (title, target) in aspects.items()],
            aggregation="mean",
        )
        space.invalidate()
        space.rubric = rubric
        return Reply(preview(space))

    def _method(self, space, text):
        if text not in space.instructions.splitlines():
            space.instructions = append_rule(space.instructions, text)
        space.invalidate()
        space.method_note, space.search_query, space.found = "", "", []
        follow = "Когда будете готовы, попросите составить критерии." if space.assignment else ASK["task"]
        try:
            method = self.planner.method(text)
        except (ModelError, APIError, ConfigError, LangChainException, ValueError) as exc:
            return Reply(f"Сохранил пожелание «{text}». Не удалось уточнить методику ({type(exc).__name__}). "
                         f"Можно попросить поискать определение.\n{follow}")
        space.method_note = method.explanation
        space.search_query = " ".join(method.query.split())
        lines = ["Сохранил пожелание для этой работы.", "Как я понял задачу\n" + space.method_note]
        lines.append(follow)
        return Reply("\n\n".join(lines))

    def _search(self, space, text):
        hits = web_search.invoke({"query": text})
        space.search_query = ""
        space.found = hits
        if not hits:
            return Reply("Ничего не найдено. Можно попробовать другую формулировку.")
        lines = [f"{provider()} · {text}\nФрагменты выдачи, пока без изменения критериев."]
        lines.extend(f"[{i}] {hit['title']}\n{hit['snippet']}\n{hit['url']}" for i, hit in enumerate(hits, 1))
        lines.append("Напишите, какой источник использовать, или выберите номер.")
        return Reply("\n\n".join(lines))

    def _add_papers(self, space, text, attachment):
        if attachment and Path(attachment[0]).suffix.lower() in TABLE_FORMATS:
            rows = read_work_rows(*attachment)
            if any(table.rows == rows for table in space.tables):
                return Reply("Эта таблица уже загружена. Повторные строки пропущены.\n" + status(space))
            return self._propose_table(space, rows, text)
        if attachment:
            papers, skipped = read_file(*attachment, works=True)
        else:
            if len(text) > 12000:
                raise InputError("Лимит — 12 000 символов на работу.")
            papers, skipped = [Paper(label=f"Работа {len(space.papers)+1}", text=text)], 0
        return self._save_papers(space, papers, skipped)

    def _propose_table(self, space, rows, correction="", previous=None):
        details = column_details(rows)
        try:
            plan = self.planner.columns(details, correction, previous)
        except (ModelError, APIError):
            plan = previous or ColumnPlan(answers=[], question="Не удалось распознать столбцы. "
                                          "Укажите их буквами, например «Проверяй C–F».")
            reply = self._save_table_plan(space, rows, plan)
            if previous:
                return Reply("Не удалось применить уточнение. Оставил прежнюю схему.\n\n" + reply.text)
            return reply
        if previous:
            plan.score_title = plan.score_title or previous.score_title
            plan.comment_title = plan.comment_title or previous.comment_title
        return self._save_table_plan(space, rows, plan)

    def _save_table_plan(self, space, rows, plan):
        details = column_details(rows)
        for field in ("score_title", "comment_title"):
            title = re.sub(r"[\x00-\x1f]", " ", getattr(plan, field) or "").strip()
            setattr(plan, field, title or None)
        if any(not 1 <= i <= len(details) for i in plan.answers):
            plan.answers = []
            plan.question = "Не удалось сопоставить номера столбцов. Укажите, какие столбцы содержат ответы."
        plan.answers = sorted(set(plan.answers))
        empty = {c["number"] for c in details if c["empty"]} - set(plan.answers)
        if plan.score not in empty:
            plan.score = None
        if plan.comment not in empty or plan.comment == plan.score:
            plan.comment = None
        space.pending_table = WorkTable(rows=rows, plan=plan)
        return Reply(self._table_preview(space.pending_table))

    def _table_preview(self, table):
        details = column_details(table.rows)
        plan = table.plan

        def name(number, title=None):
            column = details[number-1]
            return f'{column["letter"]} · {title or column["header"] or "без названия"}'

        lines = ["Проверьте схему импорта"]
        if plan.answers:
            lines.append("Проверять — " + ", ".join(map(name, plan.answers)))
            score = name(plan.score, plan.score_title) if plan.score else f'новый столбец «{plan.score_title or "Балл агента"}»'
            comment = name(plan.comment, plan.comment_title) if plan.comment else f'новый столбец «{plan.comment_title or "Комментарий агента"}»'
            lines.extend([f"Балл — {score}", f"Комментарий — {comment}"])
        else:
            lines.extend([plan.question or "Уточните, какие столбцы проверять.",
                          "Заголовки — " + ", ".join(name(c["number"]) for c in details)])
        lines.append("Напишите, какие столбцы изменить, или отмените загрузку.")
        if plan.answers:
            lines.append("Если схема подходит, подтвердите её.")
        return "\n".join(lines)

    def _save_papers(self, space, papers, skipped):
        all_papers = space.papers + papers
        if len({p.label for p in all_papers}) != len(all_papers):
            raise InputError("ID повторяются. Задайте уникальные коды работ. Загрузка отменена целиком.")
        space.papers = all_papers
        if not space.approved and not any(p.result is not None for p in all_papers) and not (
            space.rubric and space.rubric.aggregation in ("mean", "rounded_mean", "custom")
        ):
            space.invalidate()
        if not space.assignment:
            action = "Пришлите условие задания, чтобы я мог подготовить критерии."
        elif space.approved:
            action = "Можно попросить проверить принятые работы."
        else:
            action = "Когда всё готово, попросите составить критерии."
        return Reply(f"Принято {len(papers)}, пустых ответов пропущено {skipped}. "
                     f"Всего работ {len(space.papers)}. {action}")

    def _grade(self, teacher, space, limit, command, progress):
        if not space.approved or not space.rubric:
            raise InputError("Для проверки нужны утверждённые критерии. Могу показать текущие или предложить новые.")
        if not space.papers:
            raise InputError(ASK["work"])
        if command == "grade_manual":
            selected = [p for p in space.papers if (p.result or {}).get("status") == "manual_review"]
        elif command == "grade_first":
            selected = [p for p in space.papers[:limit] if p.result is None]
        else:
            selected = [p for p in space.papers if p.result is None][:limit]
        if not selected:
            return table_reply(space, "В этой выборке нет новых работ для проверки. "
                               "Для другого задания отправьте /new.")
        if progress:
            progress(0, len(selected))
        completed = 0
        try:
            for paper in selected:
                paper.result = self.planner.grade(space, paper)
                self.store.save(teacher, space)
                completed += 1
                if progress:
                    progress(completed, len(selected))
        except (ModelError, APIError, LangChainException) as error:
            if not completed:
                raise
            reason = str(error) if isinstance(error, ModelError) and str(error) else "Проверка прервалась."
            note = f"{reason} Сохранено {completed} из {len(selected)}."
            return table_reply(space, note)
        remaining = sum(p.result is None for p in space.papers)
        manual = sum((p.result or {}).get("status") == "manual_review" for p in space.papers)
        summary = (f"Обработано за этот запуск — {completed}. Всего с оценкой — "
                   f"{len(space.papers)-remaining-manual} из {len(space.papers)}. "
                   f"Вручную — {manual}. В очереди — {remaining}.")
        if completed == 1:
            summary = describe_paper(selected[0]) + "\n\n" + summary
        return table_reply(space, summary)
