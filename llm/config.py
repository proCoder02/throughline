"""The one place that says which AI provider and model does which job.

Jobs (every model call in the app names one):
  chat    replies, tool calls, extraction, EI, Corporate   (app.call_llm, llm.chat)
  fast    small quick rewrites: chat resolver, thread summary
  vision  reading photos (receipts, policies)

To change things, edit this file -- or, without a code change, .env:
  which providers, in order   LLM_CHAT_PROVIDERS / LLM_FAST_PROVIDERS / LLM_VISION_PROVIDERS
                              e.g. LLM_FAST_PROVIDERS=nvidia,groq   (LLM_PROVIDERS also sets chat)
  which model                 LLM_MODEL_<PROVIDER>_<JOB>, e.g. LLM_MODEL_NVIDIA_CHAT=...
  add a provider              one entry in PROVIDERS (any OpenAI-compatible API) + its key in .env
Only providers whose key is set are used."""
from __future__ import annotations

import os

PROVIDERS = {
    "nvidia": {
        "url": "https://integrate.api.nvidia.com/v1/chat/completions",
        "key": "NVIDIA_API_KEY",
        # gpt-oss-120b was retired on NVIDIA on 2026-09-03; Nemotron Super also reads images.
        "models": {
            "chat": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "fast": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "vision": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        },
        "extra": {},
    },
    "groq": {
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": "GROQ_API_KEY",
        "models": {
            "chat": "openai/gpt-oss-120b",
            "fast": "openai/gpt-oss-20b",
            "vision": "qwen/qwen3.8-27b",
        },
        # Groq-only request fields, per job.
        "extra": {"fast": {"reasoning_effort": "low", "include_reasoning": False}},
    },
}

# Default provider order per job. Groq stays first for "fast" (answers in ~0.5 s;
# the resolver has a 2.5 s budget) and "vision" (proven on receipts and policies).
JOBS = {
    "chat": "nvidia,groq",
    "fast": "groq,nvidia",
    "vision": "groq,nvidia",
}

# Older .env names still honoured, so existing deployments keep their settings.
LEGACY_MODEL_ENV = {
    ("nvidia", "chat"): "NVIDIA_MODEL",
    ("groq", "chat"): "GROQ_CHAT_MODEL",
    ("groq", "fast"): "CHAT_RESOLVER_MODEL",
    ("groq", "vision"): "GROQ_VISION_MODEL",
}

TIMEOUT = 90  # seconds per attempt, unless the caller gives its own budget

# How long a failing provider is skipped for that job (seconds), by kind of failure.
COOLDOWN = {
    "auth": 3600,   # out of credit / bad or deleted key (401, 402, 403)
    "rate": 120,    # rate limited (429)
    "down": 300,    # timeout, connection error, 5xx
    "size": 0,      # this one request was too big (413): smaller ones still fit
}


def key(name: str) -> str:
    return os.getenv(PROVIDERS[name]["key"], "").strip()


def has_key(name: str) -> bool:
    return name in PROVIDERS and bool(key(name))


def model(name: str, job: str) -> str:
    env = os.getenv(f"LLM_MODEL_{name.upper()}_{job.upper()}", "").strip()
    legacy = LEGACY_MODEL_ENV.get((name, job))
    if not env and legacy:
        env = os.getenv(legacy, "").strip()
    return env or PROVIDERS[name]["models"][job]


def providers(job: str = "chat") -> list:
    """This job's order, keeping only known providers that have a key."""
    if job not in JOBS:
        raise ValueError(f"unknown AI job {job!r}; known: {', '.join(JOBS)}")
    raw = os.getenv(f"LLM_{job.upper()}_PROVIDERS", "").strip()
    if not raw and job == "chat":
        raw = os.getenv("LLM_PROVIDERS", "").strip()
    raw = raw or JOBS[job]
    return [p for p in (x.strip().lower() for x in raw.split(",")) if has_key(p)]
