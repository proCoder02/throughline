"""Try a job's providers in order; a provider that fails is skipped for that
job for its cooldown (config.COOLDOWN), so a dead one doesn't add its delay to
every request. If every provider is cooling down, all are tried anyway rather
than failing. State is per process (web app, worker and EI cron each keep
their own)."""
from __future__ import annotations

import threading
import time

from . import config
from . import backends

_lock = threading.Lock()
_down_until: dict = {}   # (provider, job) -> unix time it may be tried again
_last_error: dict = {}   # (provider, job) -> short reason
_local = threading.local()


def classify(e: Exception) -> str:
    code = getattr(getattr(e, "response", None), "status_code", None)
    text = str(e)
    if code in (401, 402, 403) or "402" in text or "Payment Required" in text or "User not found" in text:
        return "auth"
    if code == 429 or "429" in text:
        return "rate"
    if code == 413:
        return "size"
    return "down"


def _mark_down(name: str, job: str, e: Exception) -> None:
    kind = classify(e)
    with _lock:
        _down_until[(name, job)] = time.time() + config.COOLDOWN[kind]
        _last_error[(name, job)] = f"{kind}: {str(e)[:160]}"


def _available(order: list, job: str) -> list:
    now = time.time()
    return [p for p in order if _down_until.get((p, job), 0) <= now] or order


def chat(messages, *, job="chat", tools=None, max_tokens=6000, timeout=None, post=None, **params) -> dict:
    """Ask the job's providers in order until one answers. Returns an assistant
    message {"role", "content", "tool_calls"?}; raises the last error if none do.

    timeout: total seconds for the whole call (all providers together), for
             callers with a budget such as the chat resolver; default: each
             attempt gets config.TIMEOUT.
    params:  extra request fields (temperature, frequency_penalty, response_format)."""
    order = config.providers(job)
    if not order:
        keys = ", ".join(config.PROVIDERS[p]["key"] for p in config.PROVIDERS)
        raise RuntimeError(f"No AI provider configured for {job!r}: set one of {keys}")
    deadline = time.time() + timeout if timeout else None
    last = None
    for name in _available(order, job):
        attempt_timeout = None
        if deadline is not None:
            attempt_timeout = deadline - time.time()
            if attempt_timeout < 0.3:  # no time left for another provider
                break
        try:
            msg = backends.call(name, job, messages, tools=tools, max_tokens=max_tokens,
                                timeout=attempt_timeout, post=post, **params)
            with _lock:
                _down_until.pop((name, job), None)
            _local.provider = name
            return msg
        except Exception as e:  # noqa: BLE001 -- hop to the next provider
            _mark_down(name, job, e)
            print(f"[llm] {job}: {name} failed, trying the next provider: {str(e)[:160]}")
            last = e
    raise last or TimeoutError(f"AI {job!r}: no time left to try a provider")


def text(messages, *, job="chat", **kw) -> str:
    """chat(), but just the reply text."""
    return chat(messages, job=job, **kw).get("content") or ""


def last_provider() -> str | None:
    return getattr(_local, "provider", None)


def status() -> dict:
    """Per job: each provider in order, its model, and whether it's cooling down."""
    now = time.time()
    out = {}
    for job in config.JOBS:
        out[job] = [{"provider": p, "model": config.model(p, job),
                     "cooling_down_for_s": max(0, int(_down_until.get((p, job), 0) - now)),
                     "last_error": _last_error.get((p, job))} for p in config.providers(job)]
    return out
