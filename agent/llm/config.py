import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PROVIDERS = ("openai_compat", "google_genai")


def load_config():
    load_dotenv(ROOT.parent / ".env")


class ConfigError(RuntimeError):
    """Something in .env is missing or contradictory. The message says what."""


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is empty. Set it in .env.")
    return value


def provider() -> str:
    value = os.getenv("LLM_PROVIDER", "openai_compat").strip()
    if value not in PROVIDERS:
        raise ConfigError(
            f"LLM_PROVIDER is {value!r}, expected one of {' | '.join(PROVIDERS)}."
        )
    return value


def model_id(size: str = "cheap") -> str:
    if size not in ("cheap", "strong"):
        raise ConfigError(f"size is {size!r}, expected 'cheap' or 'strong'.")
    return _require(f"MODEL_{size.upper()}")


def chat_model(size: str = "cheap", *, model_name: str | None = None, **kwargs):
    """A LangChain chat model for the configured provider.

    Gemini needs its own client class rather than an OpenAI-compatible URL. Over
    the compatible endpoint it returns tool calls on the first turn and then
    fails on the second, because the reasoning signatures that ride along with
    an assistant message are not carried across.

    No temperature is set anywhere in this course. Current Gemini models are
    documented to loop or degrade when it is moved off the default, and a loop
    inside an agent burns a day of quota in one run.
    """
    from langchain.chat_models import init_chat_model

    name = model_name if model_name is not None else model_id(size)
    secret = _require("LLM_API_KEY")
    effort = os.getenv("LLM_REASONING_EFFORT", "").strip()
    if effort and "@reasoning_effort=" not in name:
        kwargs.setdefault("reasoning_effort", effort)
    if kwargs.get("reasoning_effort") is None:
        kwargs.pop("reasoning_effort", None)
    # a stalled provider must fail with a name, not hang for the SDK's ten minutes
    kwargs.setdefault("timeout", 60)
    kwargs.setdefault("max_retries", 1)
    if provider() == "google_genai":
        return init_chat_model(f"google_genai:{name}", api_key=secret, **kwargs)
    return init_chat_model(
        f"openai:{name}", api_key=secret, base_url=_require("LLM_BASE_URL"), **kwargs
    )


def create_model(model_name: str | None = None):
    return chat_model("cheap", model_name=model_name, max_tokens=1200, max_retries=2)
