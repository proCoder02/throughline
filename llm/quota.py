"""Per-person daily AI limit, so one heavy user can't run up the model bill.

One check before every request that asks the AI something on a person's
behalf (Ask, chat, catch-up, client updates, ticket briefs, image and PDF
reading). Each counts as one use; background jobs and recording processing
are not counted. Counted per person per day in Redis; if Redis is unreachable
the request goes through (a limit must never take the product down).

    from llm import quota
    quota.register(app, redis_client, authenticated_user_id)

Env: LLM_DAILY_LIMIT (default 200 a day; 0 turns the limit off),
     LLM_QUOTA_UTC_OFFSET_MINUTES (when the day resets; default 330 = midnight IST).

When billing enforces plan limits it hands over a per-person limit with
set_limit_resolver(); the person's plan then decides, and LLM_DAILY_LIMIT is
only the fallback when the plan can't be read."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

# POST routes that ask the AI for a person (method + path pattern).
LIMITED = [re.compile(p) for p in (
    r"^/chat$",
    r"^/chat/global$",
    r"^/chat/global/image$",
    r"^/vehicle-policies/extract-pdf$",
    r"^/friends/\d+/cognitive-suggestion$",
    r"^/corp/orgs/\d+/ask$",
    r"^/corp/orgs/\d+/catch-up$",
    r"^/corp/orgs/\d+/projects/\d+/client-update$",
    r"^/corp/orgs/\d+/(threads|meetings)/\d+/common-ground$",
    r"^/corp/orgs/\d+/tickets/\d+/brief$",
)]


_resolver = None


def set_limit_resolver(fn) -> None:
    """fn(user_id) -> asks a day from the person's plan: -1 unlimited, None
    unknown (falls back to LLM_DAILY_LIMIT). None as fn removes it."""
    global _resolver
    _resolver = fn


def limit() -> int:
    try:
        return max(0, int(os.getenv("LLM_DAILY_LIMIT", "200")))
    except ValueError:
        return 200


def cap_for(user_id):
    """Asks a day for this person; None = no limit."""
    if _resolver is not None and user_id is not None:
        try:
            v = _resolver(user_id)
        except Exception as e:  # noqa: BLE001 -- plan unreadable: use the flat limit
            print(f"[llm.quota] plan limit not read ({e!r})")
            v = None
        if v is not None:
            return None if v < 0 else int(v)
    return limit() or None


def _day(now=None) -> str:
    offset = int(os.getenv("LLM_QUOTA_UTC_OFFSET_MINUTES", "330") or 0)
    now = (now or datetime.now(timezone.utc)) + timedelta(minutes=offset)
    return now.strftime("%Y-%m-%d")


def _key(user_id) -> str:
    return f"llm:quota:{user_id}:{_day()}"


def limited_path(method: str, path: str) -> bool:
    return method == "POST" and any(p.match(path) for p in LIMITED)


def take(redis_client, user_id) -> tuple[bool, int]:
    """Counts one use. Returns (allowed, remaining today). Fails open."""
    if user_id is None:
        return True, -1
    cap = cap_for(user_id)
    try:
        key = _key(user_id)
        n = redis_client.incr(key)  # counted even with no limit, so usage can be shown
        if n == 1:
            redis_client.expire(key, 2 * 24 * 3600)
        if cap is None:
            return True, -1
        return n <= cap, max(0, cap - n)
    except Exception as e:  # noqa: BLE001 -- Redis down: don't block anyone
        print(f"[llm.quota] not counted ({e!r})")
        return True, -1


def used_today(redis_client, user_id) -> int:
    try:
        return int(redis_client.get(_key(user_id)) or 0)
    except Exception:  # noqa: BLE001
        return 0


def register(app, redis_client, user_id_for_request) -> None:
    from flask import jsonify, request

    @app.before_request
    def _llm_daily_limit():
        if not limited_path(request.method, request.path):
            return None
        uid = user_id_for_request()
        allowed, remaining = take(redis_client, uid)
        if allowed:
            return None
        cap = cap_for(uid) or 0
        return jsonify({"error": f"You've used today's {cap} AI requests. The limit resets at midnight.",
                        "limit": cap, "remaining": 0, "kind": "asks", "upgrade": "/pricing"}), 429
