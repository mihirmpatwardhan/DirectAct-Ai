"""Claude (Anthropic API) provider: request shape, provider order and failover. No network, no real key."""
import asyncio
from types import SimpleNamespace

import pytest

import importlib

ls = importlib.import_module("app.services.llm_service")


class _FakeStream:
    def __init__(self, calls, text="", stop_reason="end_turn", error=None):
        self.calls, self.text, self.stop_reason, self.error = calls, text, stop_reason, error

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def gen():
            for part in (self.text[: len(self.text) // 2], self.text[len(self.text) // 2:]):
                yield part
        return gen()

    async def get_final_message(self):
        return SimpleNamespace(stop_reason=self.stop_reason,
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=self.text)])


def _provider(monkeypatch, stream, model="claude-opus-5-5", effort="medium"):
    monkeypatch.setattr(ls.settings, "anthropic_model", model, raising=False)
    monkeypatch.setattr(ls.settings, "anthropic_effort", effort, raising=False)
    p = ls.AnthropicProvider("test-key-not-real")
    p._client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    return p


def test_complete_json_request_shape(monkeypatch):
    calls = []
    p = _provider(monkeypatch, _FakeStream(calls, text='{"action": "click", "ref": "e3"}'))
    out = asyncio.run(p.complete_json("plan the next step"))
    assert out == {"action": "click", "ref": "e3"}
    req = calls[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["output_config"] == {"effort": "medium"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["system"] == ls.REASONING_SYSTEM_PROMPT
    assert req["max_tokens"] >= 16000
    # Current Claude models reject sampling parameters and thinking budgets.
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(req)


def test_short_calls_keep_room_for_thinking(monkeypatch):
    calls = []
    p = _provider(monkeypatch, _FakeStream(calls, text='{"task_type": "web"}'))
    asyncio.run(p.complete("classify", max_tokens=256, temperature=0.1))
    assert calls[0]["max_tokens"] >= 4096


def test_models_without_server_fallback_omit_it(monkeypatch):
    calls = []
    p = _provider(monkeypatch, _FakeStream(calls, text="{}"), model="claude-haiku-5-5", effort="bogus")
    asyncio.run(p.complete("x"))
    assert "fallbacks" not in calls[0] and "betas" not in calls[0]
    assert calls[0]["output_config"] == {"effort": "medium"}


def test_stream_chat_history(monkeypatch):
    calls = []
    p = _provider(monkeypatch, _FakeStream(calls, text="Hello there"))
    history = [{"role": "assistant", "content": "greeting"}, {"role": "user", "content": "hi"},
               {"role": "assistant", "content": "hello"}, {"role": "system", "content": "x"}]

    async def run():
        return "".join([c async for c in p.stream(history, "open youtube")])

    assert asyncio.run(run()) == "Hello there"
    msgs = calls[0]["messages"]
    assert msgs[0]["role"] == "user" and msgs[-1] == {"role": "user", "content": "open youtube"}
    assert all(m["role"] in ("user", "assistant") for m in msgs)
    assert calls[0]["system"] == ls.SYSTEM_PROMPT


def test_refusal_raises(monkeypatch):
    p = _provider(monkeypatch, _FakeStream([], text="", stop_reason="refusal"))
    with pytest.raises(RuntimeError, match="refusal"):
        asyncio.run(p.complete("x"))


def test_rate_limit_counts_as_quota():
    assert ls._is_quota_error(Exception("Error code: 429 - {'type': 'rate_limit_error'}"))
    assert ls._is_quota_error(Exception("Your credit balance is too low to access the Anthropic API"))


@pytest.mark.parametrize("pref,first", [("anthropic", "anthropic"), ("claude", "anthropic"),
                                         ("gemini", "gemini"), ("openai", "openai"), ("", "gemini")])
def test_provider_order(monkeypatch, pref, first):
    monkeypatch.setattr(ls.settings, "llm_provider", pref)
    order = ls._provider_order()
    assert order[0] == first and sorted(order) == ["anthropic", "gemini", "openai"]


def test_placeholder_key_is_ignored(monkeypatch):
    monkeypatch.setattr(ls.settings, "anthropic_api_key", "your_anthropic_api_key_here", raising=False)
    assert "your_anthropic_api_key_here" not in ls._load_anthropic_keys()


def test_gemini_quota_fails_over_to_claude(monkeypatch):
    """When the preferred provider's quota runs out, the planner call is answered by Claude."""
    calls = []
    claude = _provider(monkeypatch, _FakeStream(calls, text='{"action": "done"}'))

    class QuotaGemini:
        provider_name = "gemini/test"
        is_available = True

        async def complete_json(self, prompt):
            raise RuntimeError("429 You exceeded your current quota (per_day)")

    svc = ls.LLMService.__new__(ls.LLMService)
    svc._rotation_manager = ls.KeyRotationManager()
    svc._stub = ls.StubProvider()
    svc._rotation_manager.register(QuotaGemini(), "g")
    svc._rotation_manager.register(claude, "a")
    assert asyncio.run(svc.complete_json("plan")) == {"action": "done"}
    assert len(calls) == 1
    # The tripped Gemini key is skipped next time; Claude answers directly.
    assert svc.active_provider == "anthropic/claude-opus-5-5"


def test_gemini_key_pool_is_loaded_and_deduplicated(monkeypatch):
    monkeypatch.setattr(ls.settings, "gemini_api_key", "k1")
    monkeypatch.setattr(ls.settings, "gemini_api_keys", "k1, k2 ,,k3", raising=False)
    gemini, _ = ls._load_keys_from_env()
    assert gemini[:3] == ["k1", "k2", "k3"]


def test_each_gemini_key_gets_its_own_client():
    """genai.configure() is global; without a per-key client every provider would call with the last key."""
    a, b = ls.GeminiProvider("fake-key-a"), ls.GeminiProvider("fake-key-b")
    assert a._client._client is not None and a._client._client is not b._client._client
    assert a._json_client._client is a._client._client
