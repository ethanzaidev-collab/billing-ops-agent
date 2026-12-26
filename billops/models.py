"""Access to a language model through LangChain's chat model interface, and what a call costs."""

from __future__ import annotations

import importlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from billops.settings import DEFAULT_MODELS, ROOT, Settings

PRICES_FILE = ROOT / "config" / "prices.yml"
MAX_TOKENS = 4000  # the answers are short; the room is for models that think first
TIMEOUT = 45


class ModelUnavailable(Exception):
    """No answer this time: overload, rate limit, network. Worth another try."""


class ModelRefused(Exception):
    """The provider will not take this request: wrong key, unknown model, bad parameters. Trying again will not help."""


def make_model(settings: Settings, base_url: str | None = None) -> BaseChatModel:
    if settings.factory:
        module, _, name = settings.factory.partition(":")
        made = getattr(importlib.import_module(module), name)(settings)
        if not isinstance(made, BaseChatModel):
            raise SystemExit(f"BILLOPS_MODEL_FACTORY {settings.factory} did not return a chat model")
        return made
    if settings.provider == "chatgpt":
        from billops import chatgpt_plan

        return chatgpt_plan.make(settings.model)
    # No temperature: the newer Claude models answer any value but the default with an error.
    common: dict[str, Any] = {
        "model": settings.model,
        "api_key": settings.api_key,
        "timeout": TIMEOUT,
        "max_retries": 1,
    }
    if base_url:
        common["base_url"] = base_url
    if settings.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(max_tokens=MAX_TOKENS, **common)
    if settings.provider == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(max_completion_tokens=MAX_TOKENS, **common)
    from billops.offline import OfflineModel

    return OfflineModel()


async def ask(model: BaseChatModel, messages: list[BaseMessage]) -> AIMessage:
    try:
        return await model.ainvoke(messages)
    except Exception as error:
        # Both SDKs put the HTTP status on the error; without one the request never got an answer.
        status = getattr(error, "status_code", None)
        kind = type(error).__name__
        if status in (408, 409, 429) or (isinstance(status, int) and status >= 500):
            raise ModelUnavailable(f"{kind}, HTTP {status}") from error
        if isinstance(status, int):
            raise ModelRefused(f"{kind}, HTTP {status}") from error
        if "Connection" in kind or "Timeout" in kind:
            raise ModelUnavailable(kind) from error
        raise


@dataclass(frozen=True)
class Price:
    """Whole micro-dollars: dollars per million tokens are micro-dollars per token."""

    input: float = 0.0
    output: float = 0.0
    known: bool = True

    @classmethod
    def of(cls, model: str, path: Path = PRICES_FILE) -> Price:
        if model == DEFAULT_MODELS["offline"]:
            return cls()
        price = yaml.safe_load(path.read_text(encoding="utf-8")).get(model)
        return cls(price["input"], price["output"]) if price else cls(known=False)

    def cost(self, usage: dict[str, int]) -> int | None:
        """None if the model has no listed price. An unknown cost must not look like a free call."""
        if not self.known:
            return None
        return math.ceil(usage["input_tokens"] * self.input + usage["output_tokens"] * self.output - 1e-9)
