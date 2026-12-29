"""Import usage metadata into the local Langfuse v3 instance supplied by the course."""

import os
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx

from observability.grading_trace import langfuse_url
from observability.usage_report import report_usage, token_counts


def history_events(record):
    trace_id = record["trace_id"]
    timestamp = datetime.fromisoformat(record["started_at"]).astimezone(timezone.utc).isoformat()

    def event(kind, key, **fields):
        uid = uuid5(NAMESPACE_URL, f"grader/{trace_id}/{key}").hex
        return {"type": kind, "id": uid, "timestamp": timestamp, "body": {"id": uid, **fields}}

    metadata = {"model": record["model"], "status": record["status"], "cost_rub": record["cost_rub"],
                "summary_only": record.get("summary_only", False)}
    yield event("trace-create", "trace", id=trace_id, name="grader-history",
                timestamp=timestamp, metadata=metadata, tags=["usage-import"])
    for index, call in enumerate(record["calls"]):
        yield event("generation-create", f"generation-{index}", traceId=trace_id, name=call["stage"],
                    model=record["model"], startTime=timestamp, usageDetails=token_counts(call),
                    level="ERROR" if call.get("error") else "DEFAULT", metadata={"cost_rub": call["cost_rub"]})
    costs = [call["cost_rub"] for call in record["calls"] if call["cost_rub"] is not None]
    cost = record["cost_rub"] if record["cost_rub"] is not None else (sum(costs) if costs else None)
    if cost is not None:
        yield event("score-create", "cost", traceId=trace_id, name="provider_cost_rub",
                    value=cost, dataType="NUMERIC")


def sync_history(directory):
    url = langfuse_url()
    parsed = urlsplit(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.scheme not in {"http", "https"}:
        print("Импорт истории доступен только для локального Langfuse v3.", file=sys.stderr)
        return 1
    public = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    if not public or not secret:
        print("Нужны LANGFUSE_PUBLIC_KEY и LANGFUSE_SECRET_KEY локального проекта.", file=sys.stderr)
        return 1
    report = report_usage(directory)
    imported = 0
    try:
        with httpx.Client(base_url=url, auth=(public, secret), timeout=10, trust_env=False) as client:
            client.get("/api/public/projects").raise_for_status()
            for record in report["runs"]:
                if record["status"] == "pending":
                    continue
                if record.get("langfuse_enabled") or record.get("langfuse_url"):
                    existing = client.get(f"/api/public/traces/{record['trace_id']}")
                    if existing.is_success:
                        continue
                    if existing.status_code != 404:
                        existing.raise_for_status()
                batch = list(history_events(record))
                response = client.post("/api/public/ingestion", json={"batch": batch})
                response.raise_for_status()
                result = response.json()
                if result.get("errors") or len(result.get("successes", [])) != len(batch):
                    print(f"Langfuse принял не все события трейса {record['trace_id']}.", file=sys.stderr)
                    return 1
                imported += 1
    except (httpx.HTTPError, ValueError) as exc:
        code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        print(f"Ошибка импорта Langfuse ({code}). Принято проверок: {imported}.", file=sys.stderr)
        return 1
    print(f"Langfuse принял данные по {imported} проверкам. Фильтр трейсов: grader-history.")
    return 0
