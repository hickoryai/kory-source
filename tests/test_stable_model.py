"""Provider-wire and attribution regressions for Source's default selector."""

import httpx
import pytest

from mira.config import DEFAULT_LLM_MODEL, LLMConfig
from mira.dashboard import model_catalog
from mira.exceptions import NonRetriableLLMError
from mira.llm import create_llm


@pytest.fixture(autouse=True)
def fresh_catalog():
    model_catalog._cache.clear()
    yield
    model_catalog._cache.clear()


@pytest.mark.parametrize("api_style", ["chat", "responses"])
async def test_newer_sonnet_is_used_and_recorded(monkeypatch, api_style):
    models = ["anthropic/claude-sonnet-8.9"]
    calls = []
    fetches = []

    def endpoint(request):
        if request.url.path.endswith("/models"):
            fetches.append(request.url)
            standard = ["tools", "tool_choice", "response_format", "max_tokens"]
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": model, "supported_parameters": standard}
                        for model in (*models, "anthropic/claude-sonnet-99:batch")
                    ]
                    + [{"id": "anthropic/claude-sonnet-100", "supported_parameters": ["tools"]}]
                },
            )
        import json

        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": "reply"}}],
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "reply"}],
                    }
                ],
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(endpoint), **kwargs),
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-key")
    config = LLMConfig(api_style=api_style)
    provider = create_llm(config)
    messages = [{"role": "user", "content": "hello"}]
    assert await provider.complete(messages) == "reply"
    assert calls[-1]["model"] == provider.served_model == models[0]
    assert "temperature" not in calls[-1]

    models.append("anthropic/claude-sonnet-8.10")
    model_catalog._cache.clear()  # simulate catalog refresh on the same running provider
    assert await provider.complete(messages, temperature=0.0) == "reply"
    assert calls[-1]["model"] == provider.served_model == models[1]
    assert "temperature" not in calls[-1]
    assert provider.config.model == DEFAULT_LLM_MODEL

    explicit = create_llm(config.model_copy(update={"model": models[0]}))
    assert await explicit.complete(messages) == "reply"
    assert calls[-1]["model"] == explicit.served_model == models[0]
    assert "temperature" in calls[-1]
    assert len(fetches) == 2


async def test_custom_endpoint_must_advertise_the_wire_alias(monkeypatch):
    from mira.llm.stable_model import resolve_model

    config = LLMConfig(base_url="http://localhost:11434/v1")

    async def no_alias(_):
        return [{"value": "computed-model"}]

    monkeypatch.setattr(model_catalog, "fetch_catalog", no_alias)
    with pytest.raises(NonRetriableLLMError, match="Could not resolve model"):
        await resolve_model(config, DEFAULT_LLM_MODEL)

    async def with_alias(_):
        return [{"value": "claude-sonnet"}]

    monkeypatch.setattr(model_catalog, "fetch_catalog", with_alias)
    assert (await resolve_model(config, DEFAULT_LLM_MODEL)).id == "claude-sonnet"
