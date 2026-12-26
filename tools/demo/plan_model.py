"""Only for recording the demo on the author's machine: the model is reached through his own ChatGPT plan.

It borrows the sign-in of the sibling project (github.com/ethanzaidev-collab/ask-your-database), whose folder has to
lie next to this one and where `python -m askdb.chatgpt_plan login` has been run by the person whose plan it is. That
module keeps the credentials; nothing here reads, copies or prints them. OpenAI's Sign in with ChatGPT Terms apply: a
sign-in serves the person who signed in, on their own machine. This is not part of the product and not for evaluation
runs. With an API key, none of it is needed.

    LLM_MODEL="GPT-6.2 Sol, ChatGPT plan" BILLOPS_MODEL_FACTORY=tools.demo.plan_model:make python -m billops playground
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

SIBLING = Path(os.environ.get("ASKDB_DIR") or Path(__file__).resolve().parents[3] / "ask-your-database")
CALLS = Path(__file__).resolve().parents[2] / "var" / "plan_calls.log"  # one line for each request, to count them


class PlanFailure(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code  # billops.models.ask goes by this: 5xx is tried again, 4xx is not


class PlanChat(BaseChatModel):
    plan: Any
    model_name: str = "ChatGPT plan"

    @property
    def _llm_type(self) -> str:
        return "chatgpt-plan"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any) -> ChatResult:
        system, *rest = messages
        # The plan route takes instructions and one input. A second attempt carries the first reply along as text.
        user = rest[0].text if len(rest) == 1 else "\n\n".join(f"[{message.type}]\n{message.text}" for message in rest)
        try:
            text = self.plan.complete(system.text, user)
        except Exception as error:
            status = getattr(error, "status", None)
            code = status if isinstance(status, int) and status in (400, 401, 403, 404) else 503
            if getattr(error, "code", "") in ("usage_limit_reached", "insufficient_quota"):
                code = 403  # a used-up plan is not helped by trying again
            raise PlanFailure(str(error), code) from None
        finally:
            CALLS.parent.mkdir(exist_ok=True)
            with CALLS.open("a", encoding="utf-8") as log:
                log.write(f"{messages[0].text.splitlines()[0]}\n")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(text))])


def make(settings: Any) -> BaseChatModel:
    sys.dont_write_bytecode = True  # nothing is written into the sibling's folder
    sys.path.insert(0, str(SIBLING))
    from askdb import chatgpt_plan  # type: ignore[import-not-found]

    plan = chatgpt_plan.ChatGPTPlanLLM()
    return PlanChat(plan=plan, model_name=plan.model())
