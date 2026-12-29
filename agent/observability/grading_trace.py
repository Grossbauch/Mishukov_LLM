import json
import os
import sys
import httpx
import socket
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from time import perf_counter, sleep
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from openai import APIConnectionError

from memory.history import save_trace
from observability.usage_report import save_usage, token_counts


def generate(model, trace, name, system, payload, trace_input=None):
    with trace.step(name, "generation", trace_input or payload) as event:
        trace.record_usage()
        messages = [SystemMessage(system), HumanMessage(json.dumps(payload, ensure_ascii=False))]
        try:
            answer = model.invoke(messages)
        except APIConnectionError as exc:
            cause = exc
            while cause is not None and not isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, socket.gaierror)):
                cause = cause.__cause__
            if cause is None or not trace.private:
                raise
            event["connection_retry"] = type(cause).__name__
            sleep(1)
            answer = model.invoke(messages)
        raw_usage = answer.response_metadata.get("token_usage") or {}
        event["usage"] = {k: v for k, v in (answer.usage_metadata or raw_usage).items() if type(v) is int}
        cost = raw_usage.get("cost_rub")
        if type(cost) in (int, float) and isfinite(cost) and cost >= 0:
            event["cost_rub"] = cost
        trace.record_usage()
        text = answer.text.strip()
        if text.startswith(("```json", "```\n")) and text.endswith("```") and "\n" in text:
            text = text.split("\n", 1)[1][:-3].strip()
        finish_reason = answer.response_metadata.get("finish_reason")
        if finish_reason in ("stop", "length", "tool_calls", "content_filter", "STOP", "MAX_TOKENS"):
            event["finish_reason"] = finish_reason
        event["output"] = {"response": text, "finish_reason": finish_reason}
        return text


def langfuse_url():
    return os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or "http://127.0.0.1:3000"


def open_langfuse():
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    if not public_key and not secret_key:
        return None
    if not public_key or not secret_key:
        raise ValueError("Для Langfuse нужны LANGFUSE_PUBLIC_KEY и LANGFUSE_SECRET_KEY.")

    from langfuse import Langfuse

    return Langfuse(public_key=public_key, secret_key=secret_key, base_url=langfuse_url(), timeout=5)


def check_langfuse():
    from langfuse.api.core.api_error import ApiError

    try:
        client = open_langfuse()
        if client is None:
            print("Укажи LANGFUSE_PUBLIC_KEY и LANGFUSE_SECRET_KEY проекта Langfuse.", file=sys.stderr)
            return 1
        if not client.auth_check():
            print("Langfuse отклонил ключи проекта.", file=sys.stderr)
            return 1
        with client.start_as_current_observation(name="grader-connection-check", as_type="span") as span:
            span.update(output={"status": "ok", "model_calls": 0})
            trace_id = span.trace_id
        client.flush()
        for attempt in range(10):
            try:
                saved = client.api.trace.get(trace_id)
                if saved.id == trace_id:
                    print("Тестовый трейс получен из Langfuse:", client.get_trace_url(trace_id=trace_id) or trace_id)
                    return 0
            except ApiError as error:
                if error.status_code != 404:
                    raise
            if attempt < 9:
                sleep(1)
        print(f"Сервер пока не подтвердил запись трейса {trace_id}.", file=sys.stderr)
    except Exception as error:
        print(f"Не удалось проверить Langfuse ({type(error).__name__}). Проверь адрес и ключи проекта.",
              file=sys.stderr)
    return 1


class GradingTrace:
    def __init__(self, directory: Path, model_name: str, langfuse=None, *, mode="single", private=False):
        self.private = private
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
            "mode": mode,
            "langfuse_enabled": langfuse is not None,
            "steps": [],
        }

    def record_usage(self):
        save_usage(self.path.parent, self.data)

    def score_match(self, success):
        if self.langfuse and self.data["report"]["status"] != "error":
            self.langfuse.create_score(trace_id=self.id, name="exact_match", value=int(success),
                                       data_type="BOOLEAN")

    @contextmanager
    def run(self, submission_name: str):
        self.data["submission"] = submission_name
        remote = nullcontext()
        if self.langfuse:
            remote = self.langfuse.start_as_current_observation(
                name=self.data["mode"] if self.private else "grade_submission",
                as_type="agent",
                input={"submission": submission_name},
                metadata={"mode": self.data["mode"], "model": self.model_name},
            )

        started = perf_counter()
        try:
            with remote as root:
                self._root = root
                if root:
                    self.id = root.trace_id
                    self.path = self.path.with_name(f"{self.id}.json")
                    self.data["trace_id"] = self.id
                try:
                    yield self.data
                finally:
                    if self.private and "report" in self.data:
                        self.data["report"] = {k: v for k, v in self.data["report"].items()
                                               if k in ("status", "total", "maximum", "http_status")}
                if root:
                    metadata = {"cost_rub": self.cost_rub, "mode": self.data["mode"]}
                    if "teacher_review" in self.data:
                        metadata["teacher_review"] = self.data["teacher_review"]
                    root.update(output=self.data.get("report"), metadata=metadata)
                    costs = [event["cost_rub"] for event in self.data["steps"] if "cost_rub" in event]
                    if costs:
                        root.score_trace(name="provider_cost_rub", value=sum(costs))
                    report = self.data.get("report", {})
                    if report.get("status") == "proposed":
                        root.score_trace(name="proposed_points", value=report["total"])
                    self._find_langfuse_url()
        finally:
            self._root = None
            self.data["duration_ms"] = round((perf_counter() - started) * 1000)
            self.data["langfuse_url"] = self.langfuse_url
            self.data["cost_rub"] = self.cost_rub
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            self.record_usage()
            if not self.private:
                save_trace(self.path.parent, self.data)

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
        if self.private:
            input_data = {}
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
                fields = {"usage_details": token_counts(event.get("usage", {}))} if kind == "generation" else {}
                if "cost_rub" in event:
                    fields["metadata"] = {"cost_rub": event["cost_rub"]}
                observation.update(output=None if self.private else event.get("output"), **fields)
        except Exception as error:
            event["error"] = type(error).__name__
            if observation:
                observation.update(level="ERROR", status_message=event["error"])
            raise
        finally:
            if self.private:
                event.pop("output", None)
            event["duration_ms"] = round((perf_counter() - started) * 1000)
            if observation:
                observation.end()
