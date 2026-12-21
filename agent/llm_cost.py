# USD per 1M tokens: (input, output). Update when provider pricing changes.
PRICING_PER_MILLION_TOKENS = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    # Haiku 5.5's rate for prompts up to 100K tokens; every prompt here is
    # capped well below that (diffs and files are truncated before sending).
    "claude-haiku-5-5": (0.10, 0.50),
}

# Anthropic bills prompt-cache writes at 1.25x and reads at 0.1x the input rate.
CACHE_WRITE_MULTIPLIER = 1.25
CACHE_READ_MULTIPLIER = 0.10


def compute_cost(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    input_price, output_price = PRICING_PER_MILLION_TOKENS.get(model, (0.0, 0.0))
    input_cost = (
        prompt_tokens
        + cache_write_tokens * CACHE_WRITE_MULTIPLIER
        + cache_read_tokens * CACHE_READ_MULTIPLIER
    ) / 1_000_000 * input_price
    return input_cost + (completion_tokens / 1_000_000) * output_price


def cost_from_response(model: str, response) -> float:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0.0

    # Anthropic: input_tokens / output_tokens (+ cache token counts).
    if isinstance(getattr(usage, "input_tokens", None), int):
        return compute_cost(
            model,
            getattr(usage, "input_tokens", 0) or 0,
            getattr(usage, "output_tokens", 0) or 0,
            getattr(usage, "cache_creation_input_tokens", 0) or 0,
            getattr(usage, "cache_read_input_tokens", 0) or 0,
        )

    # OpenAI-compatible: prompt_tokens / completion_tokens.
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    return compute_cost(model, prompt_tokens, completion_tokens)
