"""Which plan and limits apply to a person, in this order:
an override for them > their own active plan > Free.

Work plans (an organisation's Team/Business plan) are reported alongside;
they will apply to Work activity once Personal/Work workspaces exist.

Limits are cached per process for CACHE_SECONDS, and dropped at once when the
dashboard changes something in this process; other processes see a change
within CACHE_SECONDS."""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone

CACHE_SECONDS = 60
IST = timezone(timedelta(minutes=330))

_cache: dict = {}
_lock = threading.Lock()


def invalidate() -> None:
    with _lock:
        _cache.clear()


def enforcing() -> bool:
    """BILLING_ENFORCE=true makes plan limits the real limits. Off by default:
    until people are on the right plans, everyone stays on the flat
    LLM_DAILY_LIMIT."""
    return os.getenv("BILLING_ENFORCE", "false").strip().lower() in ("1", "true", "yes", "on")


def _num(v):
    from .catalog import _num as n
    return n(v)


def _active_sub(cur, owner_type, owner_id):
    cur.execute(
        "SELECT s.id, s.status, s.seats, s.period_start, s.period_end, s.provider, "
        "v.id AS version_id, v.version, v.price_month_paise, v.price_year_paise, v.gst_inclusive, "
        "p.id AS plan_id, p.code, p.name, p.tagline, p.per_seat "
        "FROM billing.subscriptions s JOIN billing.plan_versions v ON v.id = s.plan_version_id "
        "JOIN billing.plans p ON p.id = v.plan_id "
        "WHERE s.owner_type = %s AND s.owner_id = %s AND s.status IN ('active','grace') "
        "AND (s.period_end IS NULL OR s.period_end > now()) ORDER BY s.created_at DESC LIMIT 1",
        (owner_type, owner_id))
    return cur.fetchone()


def _free(cur):
    cur.execute(
        "SELECT NULL::int AS id, 'active' AS status, NULL::int AS seats, NULL::timestamptz AS period_start, "
        "NULL::timestamptz AS period_end, NULL AS provider, v.id AS version_id, v.version, v.price_month_paise, "
        "v.price_year_paise, v.gst_inclusive, p.id AS plan_id, p.code, p.name, p.tagline, p.per_seat "
        "FROM billing.plans p JOIN billing.plan_versions v ON v.plan_id = p.id AND v.status = 'current' "
        "WHERE p.code = 'free'")
    return cur.fetchone()


def _overrides(cur, owner_type, owner_id) -> dict:
    cur.execute("SELECT key, value, reason, expires_at FROM billing.overrides WHERE owner_type = %s AND owner_id = %s "
                "AND (expires_at IS NULL OR expires_at > now())", (owner_type, owner_id))
    return {r["key"]: r for r in cur.fetchall()}


def _plan_view(sub, limits) -> dict:
    from .catalog import _rupees
    return {
        "code": sub["code"], "name": sub["name"], "tagline": sub["tagline"], "per_seat": sub["per_seat"],
        "version": sub["version"],
        "price": {"month": _rupees(sub["price_month_paise"]), "year": _rupees(sub["price_year_paise"]),
                  "gst_inclusive": sub["gst_inclusive"]},
        "status": sub["status"], "provider": sub["provider"], "seats": sub["seats"],
        "renews_or_ends": sub["period_end"].isoformat() if sub["period_end"] else None,
        "limits": limits,
    }


def resolve(cur, user_id) -> dict:
    """{plan: {...}, limits: {...}, overridden: [keys], work: [...]}"""
    from .catalog import limits_of
    sub = _active_sub(cur, "user", user_id) or _free(cur)
    if sub is None:  # catalogue not seeded: behave as if there were no plans
        return {"plan": None, "limits": {}, "overridden": [], "work": []}
    limits = limits_of(cur, sub["plan_id"])
    ov = _overrides(cur, "user", user_id)
    for k, r in ov.items():
        limits[k] = _num(r["value"])
    return {"plan": _plan_view(sub, limits), "limits": limits, "overridden": sorted(ov), "work": _work(cur, user_id)}


def _work(cur, user_id) -> list:
    from .catalog import _has_corp, limits_of
    if not _has_corp(cur):
        return []
    cur.execute("SELECT o.id, o.name, m.role FROM corp.members m JOIN corp.orgs o ON o.id = m.org_id "
                "WHERE m.user_id = %s ORDER BY o.name", (user_id,))
    out = []
    for org in cur.fetchall():
        sub = _active_sub(cur, "org", org["id"])
        if not sub:
            continue
        limits = limits_of(cur, sub["plan_id"])
        for k, r in _overrides(cur, "org", org["id"]).items():
            limits[k] = _num(r["value"])
        view = _plan_view(sub, limits)
        if org["role"] not in ("owner", "admin"):
            view.pop("price", None)  # members see what they get, not what the company pays
        out.append({"org_id": org["id"], "org_name": org["name"], "role": org["role"], "plan": view})
    return out


def limit_for(cur, user_id, key):
    """One limit for a person, cached. None = not part of their plan; -1 = unlimited."""
    now = time.monotonic()
    ck = (user_id, key)
    with _lock:
        hit = _cache.get(ck)
        if hit and now - hit[1] < CACHE_SECONDS:
            return hit[0]
    value = resolve(cur, user_id)["limits"].get(key)
    with _lock:
        _cache[ck] = (value, now)
    return value


def month_start(now=None) -> datetime:
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def usage_this_month(cur, user_id) -> dict:
    cur.execute("SELECT kind, sum(qty) AS q FROM billing.usage_events WHERE user_id = %s AND created_at >= %s "
                "GROUP BY kind", (user_id, month_start()))
    by = {r["kind"]: float(r["q"] or 0) for r in cur.fetchall()}
    return {
        "record_hours": round(by.get("stt_seconds", 0) / 3600, 2),
        "live_hours": round(by.get("live_seconds", 0) / 3600, 2),
        "call_minutes": round(by.get("call_minutes", 0), 1),
    }


HOUR_LIMITS = {
    "record_hours_month": ("record_hours", "recording"),
    "live_hours_month": ("live_hours", "live Listen"),
}


def over(cur, user_id, key):
    """A message when this person has used up a monthly hours limit, else
    None. Only says no when BILLING_ENFORCE is on."""
    if not enforcing() or user_id is None or key not in HOUR_LIMITS:
        return None
    cap = limit_for(cur, user_id, key)
    if cap is None or cap == -1:
        return None
    used_key, what = HOUR_LIMITS[key]
    used = usage_this_month(cur, user_id)[used_key]
    if used < cap:
        return None
    if cap == 0:
        return f"Your plan doesn't include {what}. Upgrade to use it."
    hours = int(cap) if cap == int(cap) else cap
    return (f"You've used this month's {hours} hour{'' if cap == 1 else 's'} of {what}. "
            "It resets on the 1st, or upgrade for more.")
