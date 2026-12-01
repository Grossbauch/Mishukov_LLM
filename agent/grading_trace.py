import json
import os
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage


def generate(model, trace, name, system, payload, trace_input=None):
    with trace.step(name, "generation", trace_input or payload) as event:
        answer = model.invoke([SystemMessage(system), HumanMessage(json.dumps(payload, ensure_ascii=False))])
        text = answer.text.strip()
        if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
            text = text.split("\n", 1)[1].rsplit("\n", 1)[0]
        event["output"] = {"response": text, "finish_reason": answer.response_metadata.get("finish_reason")}
        event["usage"] = {k: v for k, v in (answer.usage_metadata or {}).items() if type(v) is int}
        cost = (answer.response_metadata.get("token_usage") or {}).get("cost_rub")
        if type(cost) in (int, float) and isfinite(cost) and cost >= 0:
            event["cost_rub"] = cost
        return text


def open_langfuse():
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    if not public_key and not secret_key:
        return None
    if not public_key or not secret_key:
        raise ValueError("Для Langfuse нужны LANGFUSE_PUBLIC_KEY и LANGFUSE_SECRET_KEY.")

    from langfuse import Langfuse

    base_url = os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or None
    return Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url, timeout=5)


class GradingTrace:
    def __init__(self, directory: Path, model_name: str, langfuse=None):
        self.id = uuid4().hex
        self.path = directory / f"{self.id}.json"
        self.model_name = model_name
        self.langfuse = langfuse
        self.langfuse_url = None
        self._root = None
        self.data = {
            "trace_id": self.id,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": model_name,
            "steps": [],
        }

    @contextmanager
    def run(self, submission_name: str):
        self.data["submission"] = submission_name
        remote = nullcontext()
        if self.langfuse:
            remote = self.langfuse.start_as_current_observation(
                name="grade_submission",
                as_type="agent",
                input={"submission": submission_name},
            )

        started = perf_counter()
        try:
            with remote as root:
                self._root = root
                if root:
                    self.id = root.trace_id
                    self.path = self.path.with_name(f"{self.id}.json")
                    self.data["trace_id"] = self.id
                yield self.data
                if root:
                    metadata = {"cost_rub": self.cost_rub}
                    if "teacher_review" in self.data:
                        metadata["teacher_review"] = self.data["teacher_review"]
                    root.update(output=self.data.get("report"), metadata=metadata)
                    self._find_langfuse_url()
        finally:
            self._root = None
            self.data["duration_ms"] = round((perf_counter() - started) * 1000)
            self.data["langfuse_url"] = self.langfuse_url
            self.data["cost_rub"] = self.cost_rub
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _find_langfuse_url(self):
        from httpx import HTTPError
        from langfuse.api.core.api_error import ApiError
        from pydantic import ValidationError

        try:
            self.langfuse_url = self.langfuse.get_trace_url(trace_id=self.id)
        except (ApiError, HTTPError, ValidationError) as error:
            self.data["langfuse_url_error"] = type(error).__name__

    @property
    def cost_rub(self) -> float | None:
        costs = [event.get("cost_rub") for event in self.data["steps"] if event["type"] == "generation"]
        if costs and all(cost is not None for cost in costs):
            return sum(costs)
        return None

    @contextmanager
    def step(self, name: str, kind: str, input_data: dict):
        event = {"name": name, "type": kind, "input": input_data}
        self.data["steps"].append(event)
        started = perf_counter()
        observation = None
        if self._root:
            fields = {"model": self.model_name} if kind == "generation" else {}
            observation = self._root.start_observation(
                name=name, as_type=kind, input=input_data, **fields
            )
        try:
            yield event
            if observation:
                fields = {"usage_details": event.get("usage")} if kind == "generation" else {}
                if "cost_rub" in event:
                    fields["metadata"] = {"cost_rub": event["cost_rub"]}
                observation.update(output=event.get("output"), **fields)
        except Exception as error:
            event["error"] = type(error).__name__
            if observation:
                observation.update(level="ERROR", status_message=event["error"])
            raise
        finally:
            event["duration_ms"] = round((perf_counter() - started) * 1000)
            if observation:
                observation.end()
