import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from langchain_core.messages import AIMessage
from openai import InternalServerError

from compare_ace import compare, read_cases
from grader import Rubric
from grading_trace import GradingTrace
from playbook import Playbook
from run_grader import EXAMPLES, grade_submission, run_chat


class ScriptedModel:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.messages = []

    def invoke(self, messages):
        self.messages.append(messages)
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return AIMessage(content=answer)


class AceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.book = Playbook(self.dir / "rules.sqlite3")
        self.path = EXAMPLES / "count-rubric.json"
        self.rubric = Rubric.model_validate_json(self.path.read_text(encoding="utf-8"))
        self.rule = "При одном верном результате для списка с нулём начислять 1 балл."
        self.case = "Для [0, 2] старая версия вернёт 1."
        self.raw = json.dumps({"grades": [{"criterion_id": c.id, "points": 0, "reason": "Пропущено",
                                          "evidence": None} for c in self.rubric.criteria]})
        corrected = json.loads(self.raw)
        corrected["grades"][2].update(points=1, evidence=self.case, reason="Указан старый результат.")
        self.corrected = json.dumps(corrected)

    def review(self, inputs, *role_answers):
        trace = GradingTrace(self.dir, "test")
        model = ScriptedModel(self.raw, *role_answers)
        with patch("builtins.input", side_effect=inputs), redirect_stdout(io.StringIO()):
            grade_submission(self.case, "учебный пример", self.path, model, trace, self.book.rules_for, self.book)
        return json.loads(trace.path.read_text(encoding="utf-8"))

    def test_terminal_review_persists_after_restart_and_links_to_trace(self):
        answers = ScriptedModel(self.raw, "Указан только старый результат.", json.dumps({"rule": self.rule}))
        inputs = [self.case, "/проверить", "example", "1", "Указан только старый результат.", "да", "/выход"]
        with patch("builtins.input", side_effect=inputs), redirect_stdout(io.StringIO()):
            self.assertEqual(run_chat(self.path, answers, "test", self.dir, None, self.book), 0)
        first = json.loads(next(self.dir.glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(first["report"]["total"], 0)
        self.assertEqual(first["teacher_review"]["total"], 1)
        self.assertEqual(first["teacher_review"]["playbook_update"], "saved")
        self.assertEqual([s["name"] for s in first["steps"]][-3:], ["reflect", "curate", "confirm_rule"])
        reopened = Playbook(self.book.path)
        rules = reopened.rules_for(self.rubric)
        self.assertEqual(rules[0]["source_trace_id"], first["trace_id"])
        next_model = ScriptedModel(self.raw)
        grade_submission("Другая работа", "вторая", self.path, next_model,
                         GradingTrace(self.dir, "test"), reopened.rules_for)
        self.assertIn(self.rule, next_model.messages[0][0].content)
        for change in [{"version": "2"}, {"id": "other"}]:
            self.assertEqual(reopened.rules_for(self.rubric.model_copy(update=change)), [])
        self.assertFalse(reopened.save(self.rubric, "example", self.rule.upper(), "дубль"))
        self.assertEqual(rules, reopened.rules_for(self.rubric))

    def test_decline_bad_curator_and_eof_preserve_only_local_correction(self):
        for candidate, decision, expected in [
            (json.dumps({"rule": self.rule}), "нет", "declined"),
            (json.dumps({"rule": self.rule}), EOFError(), "skipped"),
            ('{"rule":null}', None, "no_rule"),
            ('{"rule":1}', None, "error"),
        ]:
            with self.subTest(expected=expected):
                inputs = ["example", "1", "Приведён один верный результат."]
                if decision is not None:
                    inputs.append(decision)
                trace = self.review(inputs, "Один результат.", candidate)
                self.assertEqual(trace["teacher_review"]["playbook_update"], expected)
                self.assertEqual(trace["teacher_review"]["total"], 1)
                self.assertFalse(self.book.path.exists())

    def test_agreement_and_invalid_feedback_skip_model_roles(self):
        for inputs, status in [([""], "accepted"), (["unknown"], "skipped"),
                               (["example", "4"], "skipped"), (["example", "1", ""], "skipped")]:
            trace = self.review(inputs)
            self.assertEqual(trace["teacher_review"]["status"], status)
            self.assertFalse(self.book.path.exists())

    def test_pairing_keeps_labels_out_of_requests_and_records_regressions(self):
        case = {"id": "old-only", "submission": self.case, "expected": [0, 0, 1, 0]}
        model = ScriptedModel(self.raw, self.corrected, self.raw, self.corrected)
        rules = [{"criterion_id": "example", "rule": self.rule}]
        with redirect_stdout(io.StringIO()):
            result = compare(model, "test", self.rubric, [case], rules, 2, self.dir)
        self.assertEqual(result["delta_pp"], 0)
        self.assertEqual(result["improved"], [["old-only", 1]])
        self.assertEqual(result["worsened"], [["old-only", 2]])
        self.assertEqual([self.rule in m[0].content for m in model.messages], [False, True, True, False])
        for _, user in model.messages:
            self.assertEqual(json.loads(user.content), {"submission": self.case})

    def test_503_saves_partial_pair_without_estimating_effect(self):
        cases = read_cases(EXAMPLES / "ace-holdout.json", self.rubric)
        self.assertEqual(len(cases), 10)
        response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"))
        model = ScriptedModel(self.raw, InternalServerError("unavailable", response=response, body=None))
        with redirect_stdout(io.StringIO()):
            result = compare(model, "test", self.rubric, cases, [{"criterion_id": "example", "rule": self.rule}],
                             3, self.dir)
        self.assertFalse(result["completed"])
        self.assertEqual(result["planned_pairs"], 30)
        self.assertEqual(result["errors"]["ace"], 1)
        self.assertIsNone(result["delta_pp"])
        self.assertEqual(len(list(self.dir.glob("*.json"))), 2)
