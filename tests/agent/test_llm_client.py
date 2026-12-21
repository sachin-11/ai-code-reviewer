from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

import pytest

from agent import llm_client


@pytest.fixture
def clean_llm_env(monkeypatch):
    for name in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "OLLAMA_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_anthropic_key_takes_precedence_over_ollama_and_openai(clean_llm_env):
    clean_llm_env.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    clean_llm_env.setenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    clean_llm_env.setenv("OPENAI_API_KEY", "sk-test")
    assert llm_client.provider() == "anthropic"


def test_ollama_used_without_anthropic_key(clean_llm_env):
    clean_llm_env.setenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    assert llm_client.provider() == "ollama"


def test_explicit_provider_overrides_inference(clean_llm_env):
    clean_llm_env.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    clean_llm_env.setenv("LLM_PROVIDER", "openai")
    assert llm_client.provider() == "openai"


def test_resolve_model_maps_tiers_to_claude(clean_llm_env):
    clean_llm_env.setenv("LLM_PROVIDER", "anthropic")
    assert llm_client.resolve_model("gpt-4o") == "claude-opus-5-5"
    assert llm_client.resolve_model("gpt-4o-mini") == "claude-haiku-5-5"


def test_has_llm_credentials_follows_provider(clean_llm_env):
    clean_llm_env.setenv("LLM_PROVIDER", "anthropic")
    assert not llm_client.has_llm_credentials()
    clean_llm_env.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert llm_client.has_llm_credentials()


@pytest.mark.parametrize(
    "text",
    ['{"a": 1}', '```json\n{"a": 1}\n```', 'Here you go:\n{"a": 1}\nThanks'],
)
def test_extract_json_tolerates_fences_and_prose(text):
    assert llm_client.extract_json(text) == {"a": 1}


def test_claude_request_kwargs_opus_gets_effort_and_fallback():
    kwargs = llm_client.claude_request_kwargs("claude-opus-5-5")
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["fallbacks"] == "default"
    assert kwargs["betas"] == [llm_client.FALLBACK_BETA]
    assert "temperature" not in kwargs


def test_claude_request_kwargs_haiku_has_no_fallback():
    kwargs = llm_client.claude_request_kwargs("claude-haiku-5-5")
    assert kwargs["output_config"] == {"effort": "low"}
    assert "fallbacks" not in kwargs


def _claude_response(text, model="claude-haiku-5-5", stop_reason="end_turn"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        model=model,
        stop_reason=stop_reason,
        stop_details=None,
        usage=SimpleNamespace(
            input_tokens=1000, output_tokens=200,
            cache_creation_input_tokens=0, cache_read_input_tokens=0,
        ),
    )


def test_complete_on_anthropic_returns_text_and_cost(clean_llm_env):
    clean_llm_env.setenv("LLM_PROVIDER", "anthropic")
    client = MagicMock()
    client.messages.create.return_value = _claude_response('{"intent": "question"}')
    with mock_patch("agent.llm_client.get_anthropic_client", return_value=client):
        text, cost = llm_client.complete("claude-haiku-5-5", "sys", "user", 0.2, json_mode=True)

    assert llm_client.extract_json(text) == {"intent": "question"}
    expected = 1000 / 1e6 * 0.10 + 200 / 1e6 * 0.50
    assert abs(cost - expected) < 1e-12
    call = client.messages.create.call_args.kwargs
    assert "temperature" not in call
    assert call["messages"] == [{"role": "user", "content": "user"}]
    assert "JSON" in call["system"]


def test_complete_on_anthropic_opus_uses_beta_fallback_endpoint(clean_llm_env):
    clean_llm_env.setenv("LLM_PROVIDER", "anthropic")
    client = MagicMock()
    client.beta.messages.create.return_value = _claude_response("ok", model="claude-opus-5-5")
    with mock_patch("agent.llm_client.get_anthropic_client", return_value=client):
        text, _ = llm_client.complete("claude-opus-5-5", "sys", "user")

    assert text == "ok"
    assert client.beta.messages.create.call_args.kwargs["fallbacks"] == "default"
    client.messages.create.assert_not_called()


def test_complete_on_anthropic_raises_on_refusal(clean_llm_env):
    clean_llm_env.setenv("LLM_PROVIDER", "anthropic")
    client = MagicMock()
    client.messages.create.return_value = _claude_response("", stop_reason="refusal")
    with mock_patch("agent.llm_client.get_anthropic_client", return_value=client), pytest.raises(RuntimeError):
        llm_client.complete("claude-haiku-5-5", "sys", "user")
