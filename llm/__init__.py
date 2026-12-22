"""Throughline's AI providers -- self-contained, same convention as ops/:
nothing here imports app.py. Every model call in the app goes through here
(app.py's call_llm / call_llm_with_tools / call_groq_vision, the chat
resolver and thread summary, Corporate, the EI scripts), so switching a
provider or model is one change in config.py or one .env line.

    import llm
    msg = llm.chat(messages, tools=None)          # -> {"role": "assistant", "content": ..., "tool_calls": [...]}
    llm.text(messages, job="fast", timeout=2.5)   # -> reply text; jobs: chat, fast, vision
    llm.status()                                  # per job: providers, models, cooldowns
    llm.last_provider()                           # who answered this thread's last call

Modules:
  config.py     THE place: providers, models per job, order per job, cooldowns
  backends.py   one OpenAI-compatible call (every provider uses it)
  failover.py   try a job's providers in order, skip ones that recently failed"""
from .config import providers
from .failover import chat, last_provider, status, text

__all__ = ["chat", "last_provider", "providers", "status", "text"]
