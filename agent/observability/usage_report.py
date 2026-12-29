"""Offline usage reports for grading runs, including historical traces."""

import json
import re
import sys
from collections import defaultdict
from decimal import Decimal
from uuid import uuid4

from defusedxml.ElementTree import parse
from xml.etree.ElementTree import ParseError

from llm.config import ROOT

DEFAULT_TRACE_DIR = ROOT / ".grader-runs"


def token_counts(usage):
    result = {}
    for field, aliases in {
        "input": ("input_tokens", "prompt_tokens", "input"),
        "output": ("output_tokens", "completion_tokens", "output"),
        "total": ("total_tokens", "total"),
    }.items():
        for key in aliases:
            value = usage.get(key)
            if type(value) is int and value >= 0:
                result[field] = value
                break
    if "input" in result and "output" in result:
        result.setdefault("total", result["input"] + result["output"])
    return result


def usage_record(trace):
    calls = []
    for step in trace["steps"]:
        if step["type"] == "generation":
            calls.append({"stage": step["name"], **token_counts(step.get("usage") or {}),
                          "cost_rub": step.get("cost_rub"), "error": step.get("error")})
    return {
        "trace_id": trace["trace_id"], "started_at": trace["started_at"], "model": trace["model"],
        "mode": trace.get("mode"), "status": (trace.get("report") or {}).get("status", "pending"),
        "langfuse_url": trace.get("langfuse_url"), "calls": calls,
        "langfuse_enabled": trace.get("langfuse_enabled", bool(trace.get("langfuse_url"))),
        "cost_rub": trace.get("cost_rub"),
    }


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_usage(directory, trace):
    save_json(directory / "usage" / (trace["trace_id"] + ".json"), usage_record(trace))


def totals(records):
    calls = [call for record in records for call in record["calls"]]
    known = Decimal(0)
    missing = 0
    for record in records:
        if record["cost_rub"] is not None:
            known += Decimal(str(record["cost_rub"]))
        else:
            for call in record["calls"]:
                if call["cost_rub"] is None:
                    missing += 1
                else:
                    known += Decimal(str(call["cost_rub"]))
    return {
        "runs": len(records), "recorded_calls": len(calls),
        "summary_only_runs": sum(r.get("summary_only", False) for r in records),
        "summary_without_cost": sum(r.get("summary_only", False) and r["cost_rub"] is None for r in records),
        "calls_without_tokens": sum("total" not in c for c in calls),
        "calls_without_cost": missing,
        "input_tokens": sum(c.get("input", 0) for c in calls),
        "output_tokens": sum(c.get("output", 0) for c in calls),
        "total_tokens": sum(c.get("total", 0) for c in calls),
        "known_cost_rub": float(known),
    }


def collect(directory, archive=None):
    records = {}
    skipped = []
    folders = [directory]
    if archive:
        folders.append(archive)
    for folder in folders:
        for path in folder.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if "steps" in data:
                    item = usage_record(data)
                    records[item["trace_id"]] = item
                    continue
                for case in data.get("cases", []):
                    records.setdefault(case["trace_id"], {
                        "trace_id": case["trace_id"], "started_at": data["date"], "model": data["model"],
                        "summary_only": True, "calls": [], "status": case["status"],
                        "cost_rub": case.get("cost_rub"), "langfuse_url": case.get("langfuse_url"),
                    })
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                skipped.append(path.name)
    ledger = directory / "usage"
    for path in ledger.glob("*.json"):
        if not re.fullmatch("[0-9a-f]{32}", path.stem):
            continue
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if item["trace_id"] not in records or records[item["trace_id"]].get("summary_only"):
                records[item["trace_id"]] = item
        except (OSError, ValueError, TypeError, KeyError):
            skipped.append(path.name)
    if archive:
        xml = ROOT.parent / "defense" / "results_eval.xml"
        if xml.is_file():
            try:
                for suite in parse(xml).findall(".//testsuite"):
                    model = {p.get("name"): p.get("value") for p in suite.findall("properties/property")}
                    if model.get("mode") != "live" or not model.get("model"):
                        continue
                    for case in suite.findall("testcase"):
                        data = {p.get("name"): p.get("value") for p in case.findall("properties/property")}
                        trace_id = data.get("trace_id", "")
                        if not re.fullmatch("[0-9a-f]{32}", trace_id) or trace_id in records:
                            continue
                        cost = float(data["cost_rub"]) if data.get("cost_rub") not in {None, "None", "unknown"} else None
                        calls = []
                        if data.get("calls") == "1":
                            call = {"stage": "archived-eval", "cost_rub": cost}
                            if str(data.get("tokens")).isdigit():
                                call["total"] = int(data["tokens"])
                            calls.append(call)
                        records[trace_id] = {
                            "trace_id": trace_id, "started_at": suite.get("timestamp"), "model": model["model"],
                            "summary_only": True, "status": data.get("status", "unknown"),
                            "cost_rub": cost, "calls": calls, "langfuse_url": None,
                        }
            except (OSError, ParseError, ValueError, TypeError) as exc:
                skipped.append(f"{xml.name} ({type(exc).__name__})")
    by_model = defaultdict(list)
    for item in records.values():
        by_model[item["model"]].append(item)
    return {"totals": totals(list(records.values())),
            "models": {model: totals(items) for model, items in by_model.items()},
            "skipped_files": skipped, "runs": list(records.values())}


def describe(stats):
    text = (f"Проверок: {stats['runs']}. Вызовов по трейсам: {stats['recorded_calls']}. "
            f"Токенов: {stats['total_tokens']} (вход {stats['input_tokens']}, выход {stats['output_tokens']}). "
            f"Известные расходы: {stats['known_cost_rub']:.8f} ₽.")
    if stats["summary_only_runs"] or stats["calls_without_tokens"] or stats["calls_without_cost"]:
        text += (f" Только сводка: {stats['summary_only_runs']}. Вызовов без данных о токенах: "
                 f"{stats['calls_without_tokens']}, без цены: {stats['calls_without_cost']}. "
                 f"Сводок без цены: {stats['summary_without_cost']}.")
    return text


def report_usage(directory):
    archive = ROOT / "reports" if directory.resolve() == DEFAULT_TRACE_DIR.resolve() else None
    report = collect(directory, archive)
    output = directory / "usage" / "report.json"
    for record in report["runs"]:
        trace_id = record["trace_id"]
        if re.fullmatch("[0-9a-f]{32}", trace_id):
            path = output.parent / (trace_id + ".json")
            if not path.exists():
                save_json(path, record)
    save_json(output, report)
    print(describe(report["totals"]))
    if len(report["models"]) > 1:
        for model, stats in report["models"].items():
            print(f"{model} — {describe(stats)}")
    if report["skipped_files"]:
        print("Пропущены файлы:", ", ".join(report["skipped_files"]), file=sys.stderr)
    print(f"Отчёт: {output.resolve()}")
    return report
