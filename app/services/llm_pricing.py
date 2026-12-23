"""Real USD pricing + per-task output caps for the OpenAI models Pivot uses.

Why this file exists
--------------------
The old code stored ``usage["cost"]`` from the provider response, but
OpenAI never returns a ``cost`` field, so every LLMCall row logged
``cost=None`` and every job's ``llm_reported_usd`` total was 0.0.
This module computes cost locally from prompt/completion tokens.

Prices are USD per 1M tokens, Dec 2026 list prices (input / output).
They are the same rates TINA verified against OpenAI's pricing page
in Dec 2026: gpt-4.1-mini $0.40/$1.60, gpt-4o-mini $0.15/$0.60,
gpt-4o $2.50/$10.00, gpt-5-mini $0.25/$2.00, gpt-5-nano $0.05/$0.40.
Cached-input rates are deliberately NOT used: the usage object
returned on chat/completions here does not reliably split cached
tokens out, so the standard rate is the honest, slightly
conservative figure. Update this table when OpenAI changes prices.

Per-task output caps
--------------------
These are *caps*, not targets: a short answer still stops early.
The KB worked examples (D038) put a Daily 3 idea at ~3K output
tokens and a full production package at ~5K. The old shared cap was
``max_tokens=8000`` for every task. engine_idea keeps a 12000
headroom above that 5K example so a long script is never cut off
mid-JSON; if ``finish_reason=length`` ever appears, llm.py now
names it instead of failing silently. Short tasks keep small caps
so a runaway model cannot burn tokens.

No API key lives in this file.
"""

from __future__ import annotations

# model -> (input_usd_per_1m, output_usd_per_1m)
PRICES_USD_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5-nano": (0.05, 0.40),
    "gpt-5": (1.25, 10.00),
    "gpt-5.1": (1.25, 10.00),
    "gpt-5.2": (1.75, 14.00),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4": (2.50, 15.00),
    "gpt-5.5": (5.00, 30.00),
    # KB D038 proposal prices, NOT verified against a live bill — the
    # gpt-6 models were on the key's /v1/models list but no live price
    # was checked for them. Update after the first live invoice.
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6-sol": (2.00, 10.00),
    # OpenRouter free-pool models used by the old repo defaults: $0.
    "openrouter/free": (0.0, 0.0),
    "nvidia/nemotron-3.5-super-vl:free": (0.0, 0.0),
}

# Per-task output budget in completion tokens.
# The default is 8000 on purpose: it preserves the old shared cap for
# every task not listed here. Do NOT lower it — unlisted tasks
# (weekly_strategy, story_support, draft_review, ...) would silently
# lose half their output budget.
MAX_COMPLETION_TOKENS: dict[str, int] = {
    "engine_idea": 12000,
    "engine_candidates": 8000,
    "audit": 8000,
    "recommendations": 8000,
    "analysis": 8000,
    "deep_dive": 8000,
    "regenerate": 8000,
    "refine_original": 8000,
    "brand_pitch": 6000,
    "weekly_strategy": 8000,
    "pattern_discovery": 8000,
    "draft_review": 8000,
    "story_support": 8000,
    "story_boosts": 8000,
    "reignite": 8000,
    "subject_audit": 3000,
    "memory": 2000,
    "default": 8000,
}


def cost_usd(model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    """Return the USD cost for one call, or None if the model is unknown."""
    prices = PRICES_USD_PER_1M.get((model or "").strip())
    if prices is None:
        return None
    in_price, out_price = prices
    prompt = prompt_tokens or 0
    completion = completion_tokens or 0
    if prompt == 0 and completion == 0:
        return 0.0
    return round(prompt * in_price / 1_000_000 + completion * out_price / 1_000_000, 6)


def max_completion_tokens_for(task: str) -> int:
    return MAX_COMPLETION_TOKENS.get(task, MAX_COMPLETION_TOKENS["default"])
