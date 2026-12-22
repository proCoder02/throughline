"""Which AI answers what. Every function takes and returns a plain
call_llm(messages) -> str, so the rest of Corporate never knows which
provider is behind it.

  with_groq_fallback(call_llm)  people-facing work: as is (providers are chosen in llm/config.py)
  background(call_llm)          background jobs: the self-hosted model (LOCAL_LLM_URL)
                                first, then the people-facing chain

Env: LOCAL_LLM_URL (e.g. http://10.0.0.12:11434), LOCAL_LLM_MODEL (default throughline-3b),
     LOCAL_LLM_TIMEOUT (seconds, default 120). Hosted providers: llm/config.py."""
from __future__ import annotations

import os

import requests


def local_chat(messages) -> str:
    base = os.getenv("LOCAL_LLM_URL", "").rstrip("/")
    r = requests.post(f"{base}/api/chat", timeout=float(os.getenv("LOCAL_LLM_TIMEOUT", "120")),
                      json={"model": os.getenv("LOCAL_LLM_MODEL", "throughline-3b"), "messages": messages,
                            "stream": False, "options": {"temperature": 0.1}})
    r.raise_for_status()
    return r.json().get("message", {}).get("content", "")


def _chain(*fns):
    def call(messages):
        last = None
        for fn in fns:
            try:
                out = fn(messages)
                if out and out.strip():
                    return out
            except Exception as e:  # noqa: BLE001 -- try the next provider
                last = e
        if last:
            raise last
        return ""
    return call


def with_groq_fallback(call_llm):
    """Kept for callers: provider failover lives in the llm/ package (llm/config.py),
    which app.py's call_llm already uses -- no second chain here."""
    return call_llm


def background(call_llm):
    chain = with_groq_fallback(call_llm)
    return _chain(local_chat, chain) if os.getenv("LOCAL_LLM_URL") else chain
