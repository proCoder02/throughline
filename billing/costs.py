"""What each paid service costs us, per unit, for the usage meter. List
prices in US dollars (Dec 2026); edit here when a provider changes price.
Converted to paise at BILLING_USD_INR (default 88).

These are estimates for planning, not invoices: NVIDIA's API is free while
we're on the developer tier, but is priced here at what a paid host charges
for the same model, so the margins shown hold once we pay for it."""
from __future__ import annotations

import os

# Speech to text, $ per audio hour. Groq bills at least 10 s per request.
STT_PER_HOUR = {"groq": 0.04, "deepgram": 0.258}          # Deepgram nova-2 pre-recorded
STT_MIN_SECONDS = {"groq": 10}
LIVE_PER_HOUR = {"deepgram": 0.348}                       # Deepgram nova-2 streaming
CALL_PER_PARTICIPANT_MINUTE = {"livekit": 0.0005}         # LiveKit Cloud, after included minutes

# AI models, $ per million tokens (input, output). Matched by provider, then
# by model name; the provider's "*" entry covers models not listed.
LLM_PER_MILLION = {
    "nvidia": {"*": (0.15, 0.50)},
    "groq": {"openai/gpt-oss-120b": (0.15, 0.60), "openai/gpt-oss-20b": (0.075, 0.30), "*": (0.20, 0.60)},
    "*": {"*": (0.20, 0.60)},
}


def usd_inr() -> float:
    try:
        return float(os.getenv("BILLING_USD_INR", "88"))
    except ValueError:
        return 88.0


def _paise(usd: float) -> float:
    return round(usd * usd_inr() * 100, 3)


def stt(provider: str, seconds: float) -> float:
    billed = max(seconds, STT_MIN_SECONDS.get(provider, 0))
    return _paise(billed / 3600 * STT_PER_HOUR.get(provider, STT_PER_HOUR["deepgram"]))


def live(provider: str, seconds: float) -> float:
    return _paise(seconds / 3600 * LIVE_PER_HOUR.get(provider, LIVE_PER_HOUR["deepgram"]))


def call(provider: str, participant_minutes: float) -> float:
    return _paise(participant_minutes * CALL_PER_PARTICIPANT_MINUTE.get(provider, 0.0005))


def llm(provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
    table = LLM_PER_MILLION.get(provider) or LLM_PER_MILLION["*"]
    p_in, p_out = table.get(model) or table.get("*") or LLM_PER_MILLION["*"]["*"]
    return _paise((tokens_in * p_in + tokens_out * p_out) / 1_000_000)


def unit_prices() -> dict:
    """For the dashboard: what the meter assumes, in ₹."""
    r = usd_inr()
    return {
        "usd_inr": r,
        "stt_per_hour": {k: round(v * r, 2) for k, v in STT_PER_HOUR.items()},
        "live_per_hour": {k: round(v * r, 2) for k, v in LIVE_PER_HOUR.items()},
        "call_per_participant_minute": {k: round(v * r, 4) for k, v in CALL_PER_PARTICIPANT_MINUTE.items()},
        "llm_per_million": {p: {m: [round(a * r, 2), round(b * r, 2)] for m, (a, b) in t.items()}
                            for p, t in LLM_PER_MILLION.items() if p != "*"},
    }
