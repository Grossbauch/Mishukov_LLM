import json
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage

from grading.grader import Rubric, validate_proposal
from grading.service import grade_submission
from llm.config import EXAMPLES
from observability.grading_trace import GradingTrace
from memory.playbook import Playbook, teacher_review
from grading.scoring import calculate


@pytest.fixture
def rubric():
    return Rubric.model_validate_json((EXAMPLES / "probability-rubric.json").read_bytes())


@pytest.fixture
def proposal():
    return {"grades": [
        {"criterion_id": "solution", "points": 1.25, "reason": "Верный ответ без расчёта.", "evidence": "3/10"},
        {"criterion_id": "proof", "points": 0, "reason": "Нет объяснения.", "evidence": None},
    ]}


def test_reject_invented_evidence(rubric, proposal):
    proposal["grades"][0]["evidence"] = "3/5 · 2/4"
    with pytest.raises(ValueError, match="цитата"):
        validate_proposal(json.dumps(proposal), rubric, "Мой ответ 3/10.")


def test_reject_points_between_rubric_levels(rubric, proposal):
    proposal["grades"][0]["points"] = 1.5
    with pytest.raises(ValueError, match="допустимые баллы"):
        validate_proposal(json.dumps(proposal), rubric, "Мой ответ 3/10.")


def test_repeated_invalid_reply_requires_teacher(rubric, tmp_path):
    model = Mock()
    model.invoke.return_value = AIMessage(content='{"grades":[]}')
    report = grade_submission("3/10", "работа", rubric, model, GradingTrace(tmp_path, "stub"))
    assert report["status"] == "manual_review"


def test_divide_only_proof_points_among_solvers():
    grades = [
        {"criterion_id": "solution", "maximum": 2},
        {"criterion_id": "proof", "maximum": 1, "divide_by_solvers": True},
    ]
    result = calculate(grades, {"solution": 1.25, "proof": 1}, solvers=3)
    assert result["exact_total"] == "19/12"


def test_declined_rule_is_not_applied_to_next_student(rubric, proposal, tmp_path, monkeypatch):
    book = Playbook(tmp_path / "rules.sqlite3")
    inputs = iter(["solution", "2", "Разовое поощрение за участие.", "нет"])
    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    model = Mock()
    model.invoke.side_effect = [
        AIMessage(content="Преподаватель увеличил оценку."),
        AIMessage(content='{"rule":"Всегда давать полный балл за краткий ответ."}'),
    ]
    report = {**proposal, "total": 1.25, "maximum": 3}
    decision = teacher_review(model, GradingTrace(tmp_path, "stub"), rubric, "3/10", report, book)
    assert decision["playbook_update"] == "declined"
    assert book.rules_for(rubric) == []
