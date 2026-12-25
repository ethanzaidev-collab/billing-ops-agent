"""A stand-in for the model when there is no key: a few keyword rules behind LangChain's chat model interface.

It is not an AI model. It gets the same messages a real one would get and returns the same kind of text, so everything
around it runs for real in the demo, the tests and CI.
"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from billops.language import SITUATIONS, SITUATIONS_FOR_CUSTOMERS

TWICE = re.compile(r"\b(twice|two times|double[- ]?charged?|duplicate|charged .{0,20}(again|two))\b", re.I | re.S)
MOVE = re.compile(r"\b(upgrade|downgrade|switch|move|change)\b.{0,60}\b(solo|team|business|plan)\b", re.I | re.S)
MONEY_BACK = re.compile(r"\b(refund|money back|reimburse)\b", re.I)
ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "last": 10**6}
PLAN = re.compile(r"\bto\s+(?:the\s+)?(solo|team|business)\b", re.I)


class OfflineModel(BaseChatModel):
    model_name: str = "offline-rules"

    @property
    def _llm_type(self) -> str:
        return "offline-rules"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any) -> ChatResult:
        task = messages[0].text.splitlines()[0].removeprefix("Task: ")
        request = json.loads(messages[1].text)
        if task == "read_ticket":
            text = self._read(request)
        elif task == "read_answer":
            text = self._read_answer(request)
        else:
            text = self._write(request)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(text))])

    @staticmethod
    def _read(ticket: dict[str, str]) -> str:
        text = f"{ticket['subject']}\n{ticket['body']}"
        if TWICE.search(text):
            intent = "duplicate_charge"
        elif MONEY_BACK.search(text):
            intent = "refund"
        elif MOVE.search(text):
            intent = "plan_change"
        else:
            intent = "other"
        plan = PLAN.search(text)
        facts = {
            "intent": intent,
            "invoice_ids": sorted(set(re.findall(r"\binv_\w+", text)))[:10],
            "charge_ids": sorted(set(re.findall(r"\bch_\w+", text)))[:10],
            "target_plan": plan[1].lower() if plan and intent == "plan_change" else None,
            "suspicious": False,  # left to the check in language.py
        }
        return json.dumps(facts)

    @classmethod
    def _read_answer(cls, request: dict[str, Any]) -> str:
        """What the ticket was about stays; the answer says which payment or which plan."""
        facts = json.loads(cls._read(request["ticket"]))
        last = request["exchange"][-1]
        answer, options = last["answer"], last["options"]
        charges = sorted(set(re.findall(r"\bch_\w+", answer)))
        invoices = sorted(set(re.findall(r"\binv_\w+", answer)))
        position = next((index for word, index in ORDINALS.items() if re.search(rf"\b{word}\b", answer, re.I)), None)
        if not charges and not invoices and position is not None and options:
            charges = re.findall(r"\bch_\w+", options[min(position, len(options) - 1)])[:1]
        if charges or invoices:
            facts |= {"charge_ids": charges, "invoice_ids": invoices}
        plan = re.search(r"\b(solo|team|business)\b", answer, re.I)
        if plan and facts["intent"] == "plan_change":
            facts["target_plan"] = plan[1].lower()
        return json.dumps(facts)

    @staticmethod
    def _write(request: dict[str, Any]) -> str:
        situation = next(name for name, text in SITUATIONS.items() if text == request["situation"])
        return f"Hi {{first_name}},\n\n{SITUATIONS_FOR_CUSTOMERS[situation]}\n\nQuillmere Billing"
