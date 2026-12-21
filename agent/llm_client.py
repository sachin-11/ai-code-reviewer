import json
import logging
import os
import re

from langsmith.wrappers import wrap_anthropic, wrap_openai
from openai import AsyncOpenAI, OpenAI

from agent.llm_cost import cost_from_response

logger = logging.getLogger(__name__)

# Which LLM backend every node talks to. LLM_PROVIDER (anthropic | openai |
# ollama) pins it explicitly; otherwise it's inferred from which credentials
# are configured, Anthropic first.
#
# Ollama: set OLLAMA_BASE_URL to its OpenAI-compatible endpoint (e.g.
# http://localhost:11434/v1) to route every node through a local model at zero
# API cost -- useful for testing the pipeline itself.
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b")

# The nodes name OpenAI models (their original backend); on Anthropic each
# tier maps to its Claude counterpart: the main reasoning/patching model and
# the cheaper one used for short classification/summary calls.
CLAUDE_MODELS = {
    "gpt-4o": os.environ.get("CLAUDE_MODEL", "claude-opus-5-5"),
    "gpt-4o-mini": os.environ.get("CLAUDE_FAST_MODEL", "claude-haiku-5-5"),
}

# Effort per tier (Claude's thinking-depth / token-spend control). Claude
# Opus 5.5 and Haiku 5.5 don't accept temperature or disabling thinking, so
# effort is the knob that replaces both.
CLAUDE_EFFORT = {
    "claude-opus-5-5": "medium",
    "claude-haiku-5-5": "low",
}

# Server-side refusal fallback: a security reviewer reads exploit-shaped code
# all day, so a safety classifier may occasionally decline a request; with
# this the API re-runs it on a fallback model inside the same call instead of
# the review silently losing that step. Not offered on Haiku.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-opus-5-5"}

MAX_TOKENS = 16000


def provider() -> str:
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if explicit in {"anthropic", "openai", "ollama"}:
        return explicit
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OLLAMA_BASE_URL"):
        return "ollama"
    return "openai"


def using_anthropic() -> bool:
    return provider() == "anthropic"


def using_ollama() -> bool:
    return provider() == "ollama"


def has_llm_credentials() -> bool:
    p = provider()
    if p == "anthropic":
        return bool(os.environ.get("ANTHROPIC_API_KEY"))
    if p == "ollama":
        return bool(os.environ.get("OLLAMA_BASE_URL"))
    return bool(os.environ.get("OPENAI_API_KEY"))


def resolve_model(openai_model: str) -> str:
    p = provider()
    if p == "anthropic":
        return CLAUDE_MODELS.get(openai_model, openai_model)
    if p == "ollama":
        return OLLAMA_MODEL
    return openai_model


def tracing_enabled() -> bool:
    return (
        os.environ.get("LANGCHAIN_TRACING_V2", "").lower() == "true"
        and bool(os.environ.get("LANGCHAIN_API_KEY"))
    )


def _client_kwargs() -> dict:
    if using_ollama():
        # Ollama ignores the key but the OpenAI SDK requires a non-empty string.
        return {
            "base_url": os.environ["OLLAMA_BASE_URL"],
            "api_key": os.environ.get("OPENAI_API_KEY") or "ollama",
        }
    return {"api_key": os.environ["OPENAI_API_KEY"]}


def get_openai_client() -> OpenAI:
    client = OpenAI(**_client_kwargs())
    return wrap_openai(client) if tracing_enabled() else client


def get_async_openai_client() -> AsyncOpenAI:
    client = AsyncOpenAI(**_client_kwargs())
    return wrap_openai(client) if tracing_enabled() else client


def get_anthropic_client():
    import anthropic

    # Reads ANTHROPIC_API_KEY from the environment. A key that isn't scoped to
    # one workspace must name the workspace on every request.
    workspace_id = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    headers = {"anthropic-workspace-id": workspace_id} if workspace_id else None
    client = anthropic.Anthropic(default_headers=headers)
    if not tracing_enabled():
        return client
    try:
        return wrap_anthropic(client)
    except AttributeError as exc:
        # Older langsmith wrappers patch client.completions, which anthropic
        # SDK 2.x no longer has. Tracing is observability, not a reason to
        # fail the review: run untraced (graph nodes are still traced).
        logger.warning("LangSmith wrap_anthropic unavailable (%s); Claude calls run untraced", exc)
        return client


def claude_request_kwargs(model: str) -> dict:
    """Model-specific request settings shared by every Claude call."""
    kwargs: dict = {"model": model, "max_tokens": MAX_TOKENS}
    effort = CLAUDE_EFFORT.get(model)
    if effort:
        kwargs["output_config"] = {"effort": effort}
    if model in FALLBACK_MODELS:
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
    return kwargs


def claude_text(response) -> str:
    return "".join(block.text for block in response.content if block.type == "text")


_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def extract_json(text: str):
    """Parse a JSON object from a model reply, tolerating a ```json fence or
    prose around it (OpenAI's json_object mode guaranteed bare JSON; Claude
    without structured outputs usually, but not always, complies)."""
    text = (text or "").strip()
    match = _FENCE.match(text)
    if match:
        text = match.group(1)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def complete(
    model: str,
    system: str,
    user: str,
    temperature: float = 0.0,
    json_mode: bool = False,
) -> tuple[str, float]:
    """One system+user turn on the configured provider; returns (text, cost_usd).

    temperature only applies to OpenAI/Ollama (current Claude models reject it).
    """
    if using_anthropic():
        client = get_anthropic_client()
        if json_mode:
            system += "\n\nRespond with only the JSON object: no markdown fences, no prose."
        kwargs = claude_request_kwargs(model)
        create = client.beta.messages.create if "betas" in kwargs else client.messages.create
        response = create(
            system=system,
            messages=[{"role": "user", "content": user}],
            **kwargs,
        )
        if response.stop_reason == "refusal":
            raise RuntimeError(f"Claude declined the request ({response.stop_details})")
        return claude_text(response), cost_from_response(response.model, response)

    client = get_openai_client()
    extra = {"response_format": {"type": "json_object"}} if json_mode else {}
    response = client.chat.completions.create(
        model=model,
        temperature=temperature,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        **extra,
    )
    return response.choices[0].message.content or "", cost_from_response(model, response)
