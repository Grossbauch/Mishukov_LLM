"""Model routing for the teacher workflow."""

import os
import re
from functools import lru_cache

from llm.config import chat_model, model_id


STAGES = {
    "draft": ("strong", "medium", 8000),
    "revision": ("strong", "medium", 5000),
    "intent": ("cheap", "low", 2400),
    "columns": ("cheap", "low", 2500),
    "grading": ("cheap", "low", 5000),
}


def settings(stage):
    size, effort, limit = STAGES[stage]
    override = os.getenv("MODEL_" + stage.upper(), "").strip()
    name = override or model_id(size)
    options = {"max_tokens": limit, "max_retries": 0, "timeout": 100}
    if override:
        options["reasoning_effort"] = None
    elif "@reasoning_effort=" in name or "polza" in os.getenv("LLM_BASE_URL", "").lower():
        name = re.sub(r"@reasoning_effort=[^@]+", "", name) + "@reasoning_effort=" + effort
        options["reasoning_effort"] = None
    elif os.getenv("LLM_PROVIDER") != "google_genai":
        options["reasoning_effort"] = effort
    return name, options


@lru_cache(maxsize=len(STAGES))
def client_for(stage):
    name, options = settings(stage)
    return name, chat_model(model_name=name, **options)
