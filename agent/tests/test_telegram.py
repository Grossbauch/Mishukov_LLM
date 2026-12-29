import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import httpx
from langchain_core.messages import AIMessage
from docx import Document
from openpyxl import Workbook, load_workbook

from memory.workspace import Store
from llm.routing import settings
from run_bot import build_app
from teaching.dialogue import Dialogue
from teaching.documents import InputError, read_file
from teaching.planner import ModelError, Planner
from teaching.search import SearchError, web_search


def design(points=4):
    return {
        "reference": "Тезис подкреплён примером из текста.",
        "explanation": "Баллы даём за аргумент.",
        "course_notes": "На лекции разбирали метафору.",
        "criteria": [{"id": "example", "title": "Аргумент",
                      "levels": {"0": "Примера нет", str(points): "Пример объяснён"}}],
    }


def assessment(points=3):
    return {"grades": [{"criterion_id": "example", "points": points, "reason": "Разобран образ.",
                        "evidence": "метафора"}], "comment": "Хороший пример. Добавь цитату."}


def table():
    book = Workbook()
    sheet = book.active
    sheet.append(["ID", "Оценка", "Ответ", "Комментарий"])
    sheet.append(["S1", 9, "Моя метафора", "Не передавать модели"])
    sheet.append(["S2", 0, None, None])
    sheet.append(["S3", 8, "Другой ответ", None])
    stream = BytesIO()
    book.save(stream)
    return "answers.xlsx", stream.getvalue()


@pytest.fixture
def session(tmp_path):
    calls = []

    def client(stage):
        def invoke(messages):
            calls.append((stage, messages[0].content, json.loads(messages[1].content)))
            reply = replies.pop(0)
            if isinstance(reply, AIMessage):
                return reply
            return AIMessage(content=json.dumps(reply, ensure_ascii=False))
        return stage, SimpleNamespace(invoke=invoke)

    replies = []
    store = Store(tmp_path / "state.sqlite3")
    planner = Planner(client, tmp_path)
    return Dialogue(store, planner), replies, calls


def generate(bot):
    bot.handle(1, action="draft")
    return bot.handle(1, action="generate")


def test_empty_draft_has_no_progress_message_or_model_call(session):
    bot, replies, calls = session
    replies.append({"action": "draft"})
    app = build_app("123456:offline", {1}, bot)
    msg = SimpleNamespace(text="Предложи критерии", document=None, reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(type="private", send_action=AsyncMock()),
                             callback_query=None)
    asyncio.run(app.handlers[0][1].callback(update, SimpleNamespace(user_data={})))
    msg.reply_text.assert_awaited_once()
    assert "Условия задания пока нет" in msg.reply_text.call_args.args[0]
    assert [c[0] for c in calls] == ["intent"] and bot.store.load(1).pending == "task"


def test_draft_waits_for_confirmation_of_latest_inputs(session):
    bot, replies, calls = session
    replies.append(design())
    bot.handle(1, "Найдите метафору и объясните её", action="task")
    checklist = bot.handle(1, action="draft").text
    assert "Материалы — нет" in checklist and "Общие предпочтения — нет" in checklist
    bot.handle(1, "На занятии изучали скрытые сравнения", action="lecture")
    with pytest.raises(InputError, match="Попросите составить критерии"):
        bot.handle(1, action="generate")
    bot.handle(1, "Давай короткий комментарий", action="global")
    assert "короткий комментарий" in bot.handle(1, action="draft").text
    assert not calls
    bot.handle(1, action="generate")
    with pytest.raises(InputError, match="Попросите составить критерии"):
        bot.handle(1, action="generate")
    assert len(calls) == 1 and calls[0][0] == "draft"
    assert calls[0][2]["materials"] == ["На занятии изучали скрытые сравнения"]
    assert calls[0][2]["teacher"]["global"] == "Давай короткий комментарий"


def test_telegram_confirm_draft_once_without_optional_materials(session):
    bot, replies, calls = session
    replies.extend([{"action": "draft"}, AIMessage(content='{"reference":',
                    response_metadata={"finish_reason": "length"}), design()])
    bot.handle(1, "Проанализируйте отрывок", action="task")
    app = build_app("123456:offline", {1}, bot)
    msg = SimpleNamespace(text="Придумай критерии", document=None, reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(type="private", send_action=AsyncMock()),
                             callback_query=None)
    context = SimpleNamespace(user_data={})

    async def simulate():
        await app.handlers[0][1].callback(update, context)
        menu = msg.reply_text.call_args.kwargs["reply_markup"]
        button = next(b for row in menu.inline_keyboard for b in row if b.text == "Составить критерии")
        assert [c[0] for c in calls] == ["intent"]
        update.callback_query = SimpleNamespace(
            answer=AsyncMock(), edit_message_reply_markup=AsyncMock(), data=button.callback_data,
        )
        await app.handlers[0][0].callback(update, context)
        update.callback_query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        assert "Критерии v1" in msg.reply_text.call_args.args[0]
        replies_sent = msg.reply_text.await_count
        await app.handlers[0][0].callback(update, context)
        assert msg.reply_text.await_count == replies_sent

    asyncio.run(simulate())
    assert [c[0] for c in calls] == ["intent", "draft", "draft"]
    assert not bot.store.load(1).approved


def test_failed_draft_does_not_restore_buttons_or_repeat_click(session):
    bot, replies, calls = session
    bot.handle(1, "Проанализируйте отрывок", action="task")
    bot.handle(1, action="draft")
    space = bot.store.load(1)
    replies.extend([{}, {}])
    app = build_app("123456:offline", {1}, bot)
    msg = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            data=f"{space.menu}:generate")
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(type="private", send_action=AsyncMock()),
                             callback_query=query)
    context = SimpleNamespace(user_data={})

    async def simulate():
        await app.handlers[0][0].callback(update, context)
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        assert msg.reply_text.call_args.kwargs["reply_markup"] is None
        await app.handlers[0][0].callback(update, context)
        msg.reply_text.assert_awaited_once()

    asyncio.run(simulate())
    assert len(calls) == 2 and "Критерии не сохранены" in msg.reply_text.call_args.args[0]
    assert bot.store.load(1).pending == "confirm_draft"


def test_review_uses_latest_approved_rubric_and_context(session, tmp_path):
    bot, replies, calls = session
    replies.extend([
        {"action": "global", "guidance": "Писать коротко, с примером."}, {"action": "lecture"}, {"action": "task"},
        {"action": "rules", "guidance": "Оценивать аргумент."},
        {"answers": [3]}, {"action": "draft"}, design(), {"action": "revise", "guidance": "Ставить максимум три."}, design(3),
        {"action": "grade"}, {"action": "approve"}, {"action": "grade"}, assessment(), {"action": "results"},
    ])
    bot.handle(1, "Всегда пиши коротко, с примером")
    bot.handle(1, "Вот лекция по теме", ("materials.txt", "Метафора — перенос значения.".encode()))
    bot.handle(1, "Вот задание: объясните образ в стихотворении.")
    bot.handle(1, "Оцени аргумент")
    bot.handle(1, attachment=table())
    assert not bot.store.load(1).papers
    bot.handle(1, "Да")
    assert "Проверьте, что учесть" in bot.handle(1, "Предложи критерии").text
    assert "v1" in bot.handle(1, "Да").text
    draft = next(call[2] for call in calls if call[0] == "draft")
    assert draft["samples"] == ["Ответ — Моя метафора", "Ответ — Другой ответ"]
    assert "Не передавать" not in str(calls)
    assert "v2" in bot.handle(1, "Да, но максимум три").text
    with pytest.raises(InputError):
        bot.handle(1, "Проверь первую работу")
    bot.handle(1, "Меня устраивает эта версия")
    assert all(call[0] != "grading" for call in calls)
    reply = bot.handle(1, "Проверь первую работу")
    assert "3/3" in reply.text and "Добавь цитату" in reply.text
    stage, system, payload = calls[-1]
    assert stage == "grading" and "коротко" in system and "максимум три" in system
    assert "перенос значения" in str(payload["materials"]) and "Другой ответ" not in str(payload)
    book = load_workbook(BytesIO(bot.handle(1, "Пришли оценки в Excel").data))
    assert book.sheetnames == ["Таблица 1"]
    assert book.active["C2"].value == "Моя метафора" and book.active["E2"].value == 3
    assert book.active["E4"].value is None and book.active["F4"].value is None
    for trace in tmp_path.glob("*.json"):
        assert "Моя метафора" not in trace.read_text(encoding="utf8")


def test_workspace_survives_restart_and_preferences_are_private(session):
    bot, _, _ = session
    bot.handle(1, "Кратко", action="global")
    bot.handle(1, "Эссе", action="task")
    bot.handle(1, "Проверь даты", action="rules")
    restored = Store(bot.store.path)
    assert restored.load(1).instructions == "Проверь даты"
    assert not restored.load(2).preferences
    bot.handle(1, action="new")
    bot.handle(1, action="confirm_new")
    state = restored.load(1)
    assert state.preferences == "Кратко" and not state.instructions and not state.assignment


def test_batch_resumes_at_unfinished_paper(session):
    bot, replies, _ = session
    bot.handle(1, "Эссе", action="task")
    bot.handle(1, "Первая метафора", action="work")
    bot.handle(1, "Вторая метафора", action="work")
    replies.append(design(3))
    generate(bot)
    bot.handle(1, action="approve")
    replies.extend([{"action": "grade", "count": 2}, {"action": "grade", "count": 2}])
    bot.planner.grade = Mock(side_effect=[{"status": "manual_review", "reason": "уточнить"}, ModelError()])
    partial = bot.handle(1, "Проверь две работы")
    assert partial.data and "Сохранено 1 из 2" in partial.text
    bot.planner.grade = Mock(return_value={"status": "manual_review", "reason": "уточнить"})
    bot.handle(1, "Продолжи и проверь две работы")
    assert bot.planner.grade.call_count == 1
    assert bot.planner.grade.call_args.args[1].text == "Вторая метафора"


def test_grading_first_ten_then_all_skips_saved_rows_and_duplicate_file(session):
    bot, replies, calls = session
    file = ("works.csv", ("ID;Answer\n" + "\n".join(f"{i};Ответ {i}" for i in range(151))).encode())
    replies.extend([{"answers": [2]}, {**design(), "inferred_assignment": "Объясните ответ"}])
    bot.handle(1, attachment=file)
    bot.handle(1, "Да")
    bot.handle(1, "Да")
    bot.handle(1, "Да")
    assert "уже загружена" in bot.handle(1, attachment=file).text
    assert len(bot.store.load(1).papers) == 151
    bot.planner.grade = Mock(return_value={"status": "manual_review", "reason": "уточнить"})
    bot.handle(1, "Проверь первые 5 работ")
    progress = Mock()
    response = bot.handle(1, "проверь первые 10 работ", progress=progress)
    assert response.filename and bot.planner.grade.call_count == 10
    assert progress.call_args_list[0].args == (0, 5) and progress.call_args.args == (5, 5)
    sheet = load_workbook(BytesIO(response.data)).active
    assert sheet["B12"].value == "Ответ 10"
    assert sheet["C2"].value is None and sheet["D2"].value is None
    assert "Модель не вернула корректную оценку" in response.text
    bot.handle(1, "Проверь все оставшиеся работы")
    assert bot.planner.grade.call_count == 151
    assert [c[0] for c in calls] == ["columns", "draft"]


def test_preference_update_replaces_only_changed_rule(session):
    bot, replies, _ = session
    replies.extend([
        {"action": "rules", "guidance": "Оценивать по пятибалльной шкале."},
        {"action": "local", "guidance": "Давать краткий пример."},
        {"action": "local", "guidance": "Давать краткий пример.", "replace_rules": [2]},
        {"action": "rules", "guidance": "Максимум — 10 баллов.", "replace_rules": [1]},
    ])
    bot.handle(1, "Запомни, максимум 5 баллов")
    bot.handle(1, "В конце дай пример, ок?")
    bot.handle(1, "Повторю, давай короткий пример")
    bot.handle(1, "Поменяй максимум на десять")
    assert bot.store.load(1).instructions.splitlines() == ["Давать краткий пример.", "Максимум — 10 баллов."]


def test_telegram_batch_progress_and_excel(session):
    bot, replies, _ = session
    bot.handle(1, "Текст", action="task")
    bot.handle(1, "Первая метафора", action="work")
    bot.handle(1, "Вторая метафора", action="work")
    replies.extend([design(3), {}, {}, assessment(), assessment()])
    generate(bot)
    bot.handle(1, action="approve")
    app = build_app("123456:offline", {1}, bot)
    indicator = SimpleNamespace(edit_text=AsyncMock())
    msg = SimpleNamespace(text="проверь первые 10 работ", document=None,
                          reply_text=AsyncMock(return_value=indicator), reply_document=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(type="private", send_action=AsyncMock()),
                             callback_query=None)
    asyncio.run(app.handlers[0][1].callback(update, SimpleNamespace(user_data={})))
    assert "0 из 2" in msg.reply_text.await_args_list[0].args[0]
    assert "2 из 2" in indicator.edit_text.await_args.args[0]
    assert "с оценкой — 2" in msg.reply_text.await_args.args[0]
    assert load_workbook(BytesIO(msg.reply_document.await_args.kwargs["document"])).active["C3"].value == 3


def test_ambiguous_reply_does_not_approve(session):
    bot, replies, _ = session
    replies.extend([design(), {"action": "clarify", "reply": "Уточните критерий"}])
    bot.handle(1, "Анализ рассказа", action="task")
    generate(bot)
    bot.handle(1, "А если дать меньше?")
    assert not bot.store.load(1).approved


def test_conditional_yes_is_not_an_approval_even_if_model_misreads_it(session):
    bot, replies, _ = session
    replies.extend([design(), {"action": "approve"}])
    bot.handle(1, "Эссе", action="task")
    generate(bot)
    bot.handle(1, "Согласен, но только если вес аргумента будет 2")
    assert not bot.store.load(1).approved


def test_feedback_style_is_updated_before_grading(session):
    bot, replies, calls = session
    replies.extend([design(3), {"action": "local", "guidance": "Приводить короткие примеры."}, assessment()])
    bot.handle(1, "Анализ", action="task")
    bot.handle(1, "метафора", action="work")
    generate(bot)
    bot.handle(1, action="approve")
    bot.handle(1, "Давай примеры короче")
    assert not bot.store.load(1).approved
    bot.handle(1, action="approve")
    bot.handle(1, action="grade")
    assert "Приводить короткие примеры." in calls[-1][1]


def test_docx_is_read_as_one_answer():
    doc = Document()
    doc.add_paragraph("Мой ответ")
    buf = BytesIO()
    doc.save(buf)
    papers, _ = read_file("work.docx", buf.getvalue(), works=True)
    assert [paper.text for paper in papers] == ["Мой ответ"]


def test_wide_table_routes_columns_and_keeps_existing_grades(session):
    bot, replies, calls = session
    headers = ["Имя и фамилия", "Эксперимент", "Старый балл", "Отзыв"] + [
        f"Параметр {i}" for i in range(5, 101)
    ]
    row = ["Иван Сидоров", "Контроль и опыт", 2, ""] + [""] * 95 + ["Вывод ученика"]
    # Модель сначала предлагает занятый столбец для балла. Импорт оставляет его как есть.
    report = assessment()
    report["grades"][0]["evidence"] = "Контроль и опыт"
    replies.extend([{"answers": [2], "score": 3, "comment": 4},
                    {"answers": [2, 100], "score": 3, "comment": 4}, design(3), report])
    book = Workbook()
    book.active.append(headers)
    book.active.append(row)
    output = BytesIO()
    book.save(output)
    reply = bot.handle(1, attachment=("work.xlsx", output.getvalue()))
    assert "новый столбец" in reply.text and "D · Отзыв" in reply.text
    assert len(calls[0][2]["columns"]) == 100
    assert "Иван Сидоров" not in str(calls) and "Контроль и опыт" not in str(calls)
    assert "CV · Параметр 100" in bot.handle(1, "Проверь также CV", action="columns").text
    renamed = bot.handle(1, "назови Балл - балл, Комментарий - Комментарий, без слова агента").text
    assert "новый столбец «балл»" in renamed and "D · Комментарий" in renamed
    assert "CV · Параметр 100" in renamed
    bot.handle(1, action="use_table")
    bot.handle(1, "Проверьте эксперимент и вывод", action="task")
    generate(bot)
    bot.handle(1, action="approve")
    bot.handle(1, action="grade")
    assert "Иван Сидоров" not in str(calls)
    assert bot.store.load(1).papers[0].text == "Эксперимент — Контроль и опыт\nПараметр 100 — Вывод ученика"
    source = load_workbook(BytesIO(bot.handle(1, action="results").data))["Таблица 1"]
    assert source["CW1"].value == "балл" and source["D1"].value == "Комментарий"
    assert source["A2"].value == "Иван Сидоров"
    assert source["C2"].value == 2 and source["CW2"].value == 3
    assert source["D2"].value.endswith("Хороший пример. Добавь цитату.")
    bot.handle(1, "Назови Балл — Оценка")
    source = load_workbook(BytesIO(bot.handle(1, action="results").data))["Таблица 1"]
    assert source["CW1"].value == "Оценка" and source["CW2"].value == 3


def test_polza_effort_by_stage(monkeypatch):
    for role in ["DRAFT", "REVISION", "INTENT", "GRADING"]:
        monkeypatch.delenv("MODEL_" + role, raising=False)
    monkeypatch.setenv("MODEL_STRONG", "big@reasoning_effort=low")
    monkeypatch.setenv("MODEL_CHEAP", "small@reasoning_effort=low")
    assert settings("draft")[0] == "big@reasoning_effort=medium"
    assert settings("revision")[0] == "big@reasoning_effort=medium"
    assert settings("grading")[0] == "small@reasoning_effort=low"
    monkeypatch.setenv("MODEL_REVISION", "custom")
    assert settings("revision")[0] == "custom"


def test_private_bot_rejects_unknown_sender_before_downloading(session):
    dialogue, _, _ = session
    app = build_app("123456:offline", {1}, dialogue)
    handler = app.handlers[0][1]
    msg = SimpleNamespace(text=None, document=Mock(), reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=2),
                             effective_chat=SimpleNamespace(type="private"), callback_query=None)
    asyncio.run(handler.callback(update, SimpleNamespace(user_data={})))
    msg.document.get_file.assert_not_called()
    msg.reply_text.assert_awaited_once()


def test_telegram_start_exposes_no_workflow_commands(session):
    dialogue, _, calls = session
    app = build_app("123456:offline", {1}, dialogue)
    msg = SimpleNamespace(text="/start", document=None, reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(type="private", send_action=AsyncMock()),
                             callback_query=None)
    context = SimpleNamespace(user_data={})

    async def simulate():
        set_commands = AsyncMock()
        await app.post_init(SimpleNamespace(bot=SimpleNamespace(set_my_commands=set_commands)))
        assert [command.command for command in set_commands.call_args.args[0]] == ["start"]
        await app.handlers[0][1].callback(update, context)
        assert msg.reply_text.call_args.kwargs["reply_markup"] is None
        msg.text = "/grade"
        await app.handlers[0][1].callback(update, context)
        assert not calls and "обычным сообщением" in msg.reply_text.call_args.args[0]

    asyncio.run(simulate())


def test_draft_before_assignment_preserves_method_and_uses_selected_source(session, monkeypatch, tmp_path):
    bot, replies, calls = session
    request = "оценивай работу по методологии smart ты знаешь что это такое?"
    replies.extend([
        AIMessage(content='{"action":', response_metadata={"finish_reason": "length"}),
        {"action": "method", "guidance": "Оценивать цель по SMART."},
        {"explanation": "SMART — пять признаков цели.", "query": "SMART цели"}, design(),
    ])
    search = Mock(return_value=[
        {"title": "Цели", "url": "https://example.org/goals", "snippet": "У цели есть срок."},
        {"title": "Другое", "url": "https://example.org/other", "snippet": "Мимо темы."},
    ])
    monkeypatch.setattr(web_search, "func", lambda query: search(query))
    reply = bot.handle(1, request)
    assert "пять признаков" in reply.text
    assert "проверку формата" in calls[1][1]
    traces = [json.loads(path.read_text(encoding="utf8")) for path in tmp_path.glob("*.json")]
    routing = next(trace for trace in traces if trace["submission"] == "intent")
    assert routing["report"]["status"] == "completed"
    assert routing["steps"][0]["finish_reason"] == "length" and routing["steps"][0]["invalid_format"]
    assert "output" not in routing["steps"][0]
    assert not bot.store.load(1).assignment
    assert not bot.store.load(1).pending
    search.assert_not_called()
    bot.handle(1, "Сформулируйте цель", action="task")
    bot.handle(1, "Ответ студента", action="work")
    bot.handle(1, "Закрытые материалы", action="lecture")
    assert "https://example.org/goals" in bot.handle(1, action="search").text
    search.assert_called_once_with("SMART цели")
    bot.handle(1, "1", action="use_sources")
    generate(bot)
    payload = calls[-1][2]
    assert payload["teacher"]["current_task"] == "Оценивать цель по SMART."
    assert payload["method_note"] == "SMART — пять признаков цели."
    assert payload["web_sources"] == [{"number": 1, "title": "Цели", "snippet": "У цели есть срок."}]


def test_captioned_table_leads_to_saved_criteria_without_separate_assignment(session):
    bot, replies, calls = session
    replies.append({"action": "rules", "guidance": "По 1 баллу за критерий, максимум 5."})
    reply = bot.handle(1, "По 1 баллу за каждый критерий, максимум 5. Запомни это.")
    assert "обновлены" in reply.text
    replies.extend([
        {"answers": [3]},
        {**design(), "inferred_assignment": "Объясните образ на примере."},
        {"action": "grade"},
    ])
    reply = bot.handle(1, "Это ответы студентов", table())
    assert "Проверьте схему" in reply.text and [call[0] for call in calls] == ["intent", "columns"]
    reply = bot.handle(1, "Да")
    assert "предположу по столбцам" in reply.text
    reply = bot.handle(1, "Да")
    assert "Проект критериев сохранён" in reply.text and "Объясните образ на примере." not in reply.text
    assert "максимум 5" in calls[2][2]["teacher"]["current_task"]
    workspace = bot.store.load(1)
    assert workspace.rubric.assignment == "Объясните образ на примере." and not workspace.approved
    with pytest.raises(InputError, match="утверждённые критерии"):
        bot.handle(1, "Проверь работу")


def test_bad_column_replies_leave_table_for_manual_selection(session):
    bot, replies, calls = session
    replies.extend([{}, {}])
    reply = bot.handle(1, "Вот что надо оценить", table())
    assert "Проверяй C–F" in reply.text and bot.store.load(1).pending_table
    assert "Проверять — C · Ответ" in bot.handle(1, "Проверяй C").text
    bot.handle(1, "Согласен")
    assert len(bot.store.load(1).papers) == 2
    assert [call[0] for call in calls] == ["columns", "columns"]


def test_method_survives_invalid_model_reply(session):
    bot, replies, _ = session
    replies.extend([{}, {}])
    reply = bot.handle(1, "Проверь по SMART", action="method")
    assert "Не удалось" in reply.text
    assert "Проверь по SMART" in bot.handle(1, action="show_rules").text


def test_saved_rubric_is_compact_and_status_does_not_repeat_it(session):
    bot, replies, calls = session
    bot.handle(1, "Эссе", action="task")
    plan = design(3)
    plan["criteria"][0]["levels"] = {"0": "0 баллов: примера нет.", "3": "3 балла: пример объяснён."}
    replies.append(plan)
    generate(bot)
    count = len(calls)
    rubric = bot.handle(1, "Покажи критерии").text
    assert "3 б. — пример объяснён." in rubric and "0 б. — примера нет." in rubric
    assert plan["reference"] not in rubric and plan["explanation"] not in rubric
    status = bot.handle(1, "что с проверкой а*").text
    assert "С оценкой — 0" in status and "пример объяснён" not in status and len(calls) == count


def test_search_is_separate_from_approved_criteria(session, monkeypatch):
    bot, replies, _ = session
    replies.extend([design(), {"action": "lookup", "query": "SMART цели"}])
    bot.handle(1, "Сформулируйте цель", action="task")
    generate(bot)
    bot.handle(1, action="approve")
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "")
    def wiki(client, url, **kwargs):
        assert kwargs["params"]["srsearch"] == "SMART цели"
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "query": {"search": [{"title": "SMART", "snippet": "<span>Цели</span>", "pageid": 123}]}})
    monkeypatch.setattr(httpx.Client, "get", wiki)
    bot.handle(1, "Поищи SMART в сети")
    assert "curid=123" in bot.handle(1, action="search").text
    assert bot.store.load(1).approved
    bot.handle(1, action="use_sources")
    assert not bot.store.load(1).approved
    with pytest.raises(InputError):
        bot.handle(1, action="grade")


def test_brave_web_search_filters_links_and_handles_outage(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "offline-test")
    def brave(client, url, **kwargs):
        assert kwargs["headers"]["X-Subscription-Token"] == "offline-test"
        return httpx.Response(200, request=httpx.Request("GET", url), json={"web": {"results": [
            {"title": "Title", "url": "https://example.org/", "description": "<b>About</b> SMART"},
            {"title": "Link", "url": "file:///untrusted", "description": "Test"},
        ]}})
    monkeypatch.setattr(httpx.Client, "get", brave)
    hits = web_search.invoke({"query": "SMART objectives"})
    assert len(hits) == 1 and hits[0]["snippet"] == "About SMART"
    monkeypatch.setattr(httpx.Client, "get", Mock(side_effect=httpx.ReadTimeout("offline")))
    with pytest.raises(SearchError):
        web_search.invoke({"query": "SMART objectives"})
