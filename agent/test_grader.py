import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_core.messages import AIMessage

from grading_trace import GradingTrace
from run_grader import DEFAULT_RUBRIC, EXAMPLES, grade_file


class ModelStub:
    def __init__(self, *answers):
        self.answers = iter(answers)

    def invoke(self, _messages):
        return AIMessage(content=next(self.answers))


class GraderTest(unittest.TestCase):
    def test_invalid_evidence_triggers_retry_and_verification(self):
        correct = {"grades": [
            {"criterion_id": "expand", "points": 0, "reason": "Пропущено", "evidence": None},
            {"criterion_id": "isolate", "points": 0, "reason": "Пропущено", "evidence": None},
            {"criterion_id": "answer", "points": 3, "reason": "Верно", "evidence": "x = 11"},
            {"criterion_id": "check", "points": 0, "reason": "Пропущено", "evidence": None},
        ]}
        valid = json.dumps(correct)
        correct["grades"][2]["evidence"] = "x = 12"
        model = ModelStub(json.dumps(correct), valid)

        with TemporaryDirectory() as tmp:
            trace = GradingTrace(Path(tmp), "stub")
            report = grade_file(EXAMPLES / "answer-only.txt", DEFAULT_RUBRIC, model, trace)
            saved = json.loads(trace.path.read_text(encoding="utf-8"))

        self.assertEqual(saved["trace_id"], trace.id)
        self.assertEqual(saved["report"], report)
        self.assertEqual(report["total"], 3)
        self.assertEqual(
            [step["name"] for step in saved["steps"]],
            ["load_rubric", "propose_grades", "verify_grades", "propose_grades", "verify_grades"],
        )
        self.assertFalse(saved["steps"][2]["output"]["accepted"])
        self.assertTrue(saved["steps"][4]["output"]["accepted"])

    def test_two_invalid_replies_require_manual_review(self):
        model = ModelStub('{"grades":[]}', '{"grades":[]}')
        with TemporaryDirectory() as tmp:
            trace = GradingTrace(Path(tmp), "stub")
            report = grade_file(EXAMPLES / "answer-only.txt", DEFAULT_RUBRIC, model, trace)

        self.assertEqual(report["status"], "manual_review")
        self.assertNotIn("total", report)
        self.assertEqual(len(trace.data["steps"]), 5)


if __name__ == "__main__":
    unittest.main()
