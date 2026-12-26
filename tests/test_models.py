"""The adapters for real models, against a local server that answers in the documented format. No provider was called."""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from billops import language
from billops.models import ModelRefused, ModelUnavailable, Price, make_model
from billops.offline import OfflineModel
from billops.settings import DEFAULT_MODELS, Settings

FACTS = '{"intent": "refund", "invoice_ids": ["inv_1003"]}'


def anthropic_answer(text: str) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "thinking", "thinking": "Hm.", "signature": "s"}, {"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 400, "output_tokens": 30},
    }


def openai_answer(text: str) -> dict:
    message = {"role": "assistant", "content": text, "refusal": None}
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-6-luna",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop", "logprobs": None}],
        "usage": {"prompt_tokens": 400, "completion_tokens": 30, "total_tokens": 430},
    }


class Provider:
    """Answers every request with `status` and `text`, and remembers what it was sent."""

    def __init__(self) -> None:
        self.status, self.text, self.requests = 200, FACTS, []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                provider.requests.append((self.path, dict(self.headers), body))
                answer = anthropic_answer if "messages" in self.path else openai_answer
                failed = {"type": "error", "error": {"type": "test", "message": "no"}}
                content = json.dumps(answer(provider.text) if provider.status == 200 else failed).encode()
                self.send_response(provider.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_: object) -> None:
                pass

        for port in range(8266, 8270):
            try:
                self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
                break
            except OSError:
                continue
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def provider():
    provider = Provider()
    yield provider
    provider.server.shutdown()
    provider.server.server_close()


def connect(provider: Provider, name: str):
    settings = Settings(provider=name, model=DEFAULT_MODELS[name], api_key="test-key")
    return make_model(settings, provider.url if name == "anthropic" else f"{provider.url}/v1")


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_reading_a_ticket(provider, tickets, name):
    ticket = tickets["T-1002"].model_dump()
    facts, usage = asyncio.run(language.read_ticket(connect(provider, name), ticket))
    assert (facts.intent, facts.invoice_ids) == ("refund", ["inv_1003"])
    assert usage == {"input_tokens": 400, "output_tokens": 30}
    [(path, headers, body)] = provider.requests
    assert {key.lower(): value for key, value in headers.items()}["authorization"] == "Bearer test-key"
    assert body["model"] == DEFAULT_MODELS[name]
    assert not {"temperature", "top_p", "top_k"} & set(body)
    sent = json.dumps(body)
    assert ticket["body"] in sent
    assert ticket["sender"] not in sent  # the address is not needed to read a ticket, so it stays here


@pytest.mark.parametrize("name", ["anthropic", "openai"])
@pytest.mark.parametrize(
    ("status", "expected"),
    [(400, ModelRefused), (401, ModelRefused), (404, ModelRefused), (429, ModelUnavailable), (503, ModelUnavailable)],
)
def test_errors(provider, tickets, name, status, expected):
    provider.status = status
    with pytest.raises(expected, match=str(status)):
        asyncio.run(language.read_ticket(connect(provider, name), tickets["T-1002"].model_dump()))


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_nobody_there(tickets, name):
    settings = Settings(provider=name, model=DEFAULT_MODELS[name], api_key="test-key")
    model = make_model(settings, "http://127.0.0.1:8269/v1")
    with pytest.raises(ModelUnavailable):
        asyncio.run(language.read_ticket(model, tickets["T-1002"].model_dump()))


def test_wrong_key_ends_on_the_list_of_failed(provider, bench, tickets):
    provider.status = 401
    bench.model = connect(provider, "anthropic")
    bench.submit(tickets["T-1001"])
    row = bench.run(lambda runner: runner.store.ticket("T-1001"))
    assert (row["queue"], row["failures"]) == ("failed", 1)
    assert "test-key" not in row["last_error"]


def test_model_gone_after_the_refund_does_not_keep_the_customer_waiting(provider, bench, tickets):
    provider.text = '{"intent": "duplicate_charge"}'
    model = connect(provider, "anthropic")

    class GoneAfterFirst(OfflineModel):
        async def ainvoke(self, messages, *args, **kwargs):
            answer = await model.ainvoke(messages)
            provider.status = 503
            return answer

    bench.model = GoneAfterFirst()
    assert bench.submit(tickets["T-1001"]) == "done"
    [mail] = bench.ledger()["mail"]
    assert "$49.00" in mail["body"]


# Settings and prices -------------------------------------------------------------------------------------------------


@pytest.fixture
def clean(monkeypatch, tmp_path):
    for name in ("LLM_PROVIDER", "LLM_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BILLOPS_DB"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / ".env"


def test_without_a_key_it_is_offline(clean):
    assert Settings.load(clean).provider == "offline"


def test_a_key_in_the_file_is_enough_and_never_shows(clean):
    clean.write_text('# note\nOPENAI_API_KEY="sk-secret"\nBILLOPS_DB=x.db\n')
    settings = Settings.load(clean)
    assert (settings.provider, settings.model, settings.database) == ("openai", "gpt-6-luna", "x.db")
    assert "sk-secret" not in repr(settings)


def test_the_environment_beats_the_file(clean, monkeypatch):
    clean.write_text("ANTHROPIC_API_KEY=k\n")
    monkeypatch.setenv("LLM_PROVIDER", "offline")
    assert Settings.load(clean).provider == "offline"


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
def test_a_provider_without_a_key_or_unknown_is_an_error(clean, monkeypatch, provider):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    with pytest.raises(SystemExit):
        Settings.load(clean)


def test_prices():
    usage = {"input_tokens": 1000, "output_tokens": 100}
    assert Price.of("claude-opus-5-6").cost(usage) == 6000  # 1,000 x $4 + 100 x $20 per million = $0.006
    assert Price.of("offline-rules").cost(usage) == 0
    assert Price.of("some-new-model").cost(usage) is None
    # On a ChatGPT plan the account's own list decides the model, and nothing is billed by the token.
    assert all(Price.of(model).known for provider, model in DEFAULT_MODELS.items() if provider != "chatgpt")
    assert Price.of("gpt-6.2-sol on a ChatGPT plan").cost(usage) is None


def test_nothing_is_traced_to_langsmith():
    from langsmith.utils import tracing_is_enabled

    assert os.environ["LANGSMITH_TRACING"] == "false"
    assert not tracing_is_enabled()


def own_model(settings):
    from billops.offline import OfflineModel

    assert settings.provider == "custom"
    return OfflineModel()


def not_a_model(settings):
    return "a string"


def test_a_model_of_ones_own(monkeypatch, tmp_path):
    from billops.offline import OfflineModel
    from billops.settings import Settings

    for name in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BILLOPS_MODEL_FACTORY", "tests.test_models:own_model")
    monkeypatch.setenv("LLM_MODEL", "house-model")
    settings = Settings.load(tmp_path / "no.env")
    assert (settings.provider, settings.model, settings.api_key) == ("custom", "house-model", "")
    assert isinstance(make_model(settings), OfflineModel)
    assert Price.of(settings.model).known is False if hasattr(Price.of(settings.model), "known") else True

    monkeypatch.setenv("BILLOPS_MODEL_FACTORY", "tests.test_models:not_a_model")
    with pytest.raises(SystemExit, match="did not return a chat model"):
        make_model(Settings.load(tmp_path / "no.env"))
