"""How a provider is called. Every provider in config.PROVIDERS speaks the
OpenAI chat-completions format, so one function covers them all and adding a
provider needs no code here."""
from __future__ import annotations

import requests

from . import config


def call(name, job, messages, *, tools=None, max_tokens=None, timeout=None, post=None, **params):
    """One request to one provider. Returns an assistant message:
    {"role": "assistant", "content": str, "tool_calls"?: [...]} (OpenAI shape:
    each tool call has an id and function.arguments as a JSON string).
    params: optional request fields such as temperature, frequency_penalty,
    response_format; None values are left out."""
    spec = config.PROVIDERS[name]
    body = {"model": config.model(name, job), "messages": messages, **spec.get("extra", {}).get(job, {})}
    body.update({k: v for k, v in params.items() if v is not None})
    if max_tokens:
        body["max_tokens"] = max_tokens
    if tools:
        body["tools"] = tools
    r = (post or requests.post)(
        spec["url"], json=body, timeout=timeout or config.TIMEOUT,
        headers={"Authorization": "Bearer " + config.key(name), "Content-Type": "application/json"},
    )
    r.raise_for_status()
    data = r.json()
    if data.get("error"):  # some gateways answer 200 with an error body
        raise RuntimeError(str(data["error"])[:300])
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    out = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return out
