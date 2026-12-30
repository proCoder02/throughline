"""The plan catalogue: reading it (website, app, dashboard) and changing it
(dashboard only). Every change is one transaction with an audit_log row, and
clears the cached limits so it reaches users within a minute."""
from __future__ import annotations

import json
from decimal import Decimal

from . import entitlements
from .schema import LIMIT_KEY_NAMES, LIMIT_KEYS

OWNER_TYPES = ("user", "org")


class CatalogError(ValueError):
    """A change the dashboard asked for that can't be made (shown to the admin)."""


def _num(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def _rupees(paise):
    if paise is None:
        return None
    return paise // 100 if paise % 100 == 0 else paise / 100


def _audit(cur, actor, action, target, before=None, after=None):
    cur.execute(
        "INSERT INTO billing.audit_log (actor, action, target, before, after) VALUES (%s,%s,%s,%s,%s)",
        (actor, action, target, None if before is None else json.dumps(before, default=str),
         None if after is None else json.dumps(after, default=str)))


def _plan(cur, code):
    cur.execute("SELECT * FROM billing.plans WHERE code = %s", (code,))
    p = cur.fetchone()
    if not p:
        raise CatalogError(f"No plan called {code!r}")
    return p


def _current_version(cur, plan_id):
    cur.execute("SELECT * FROM billing.plan_versions WHERE plan_id = %s AND status = 'current'", (plan_id,))
    return cur.fetchone()


def version_view(v):
    if not v:
        return None
    return {
        "id": v["id"], "version": v["version"],
        "month": _rupees(v["price_month_paise"]), "year": _rupees(v["price_year_paise"]),
        "gst_inclusive": v["gst_inclusive"], "status": v["status"], "note": v["note"],
        "created_by": v.get("created_by"), "created_at": v["created_at"].isoformat() if v.get("created_at") else None,
    }


def limits_of(cur, plan_id) -> dict:
    cur.execute("SELECT key, value FROM billing.plan_limits WHERE plan_id = %s", (plan_id,))
    return {r["key"]: _num(r["value"]) for r in cur.fetchall()}


def plans(cur, *, include_inactive=False, with_versions=False) -> list:
    cur.execute("SELECT * FROM billing.plans " + ("" if include_inactive else "WHERE active ") + "ORDER BY sort, id")
    out = []
    for p in cur.fetchall():
        item = {
            "code": p["code"], "name": p["name"], "audience": p["audience"], "tagline": p["tagline"],
            "per_seat": p["per_seat"], "custom_quote": p["custom_quote"], "active": p["active"],
            "price": version_view(_current_version(cur, p["id"])),
            "limits": limits_of(cur, p["id"]),
        }
        if with_versions:
            cur.execute("SELECT * FROM billing.plan_versions WHERE plan_id = %s ORDER BY version DESC", (p["id"],))
            item["versions"] = [version_view(v) for v in cur.fetchall()]
        out.append(item)
    return out


def limit_labels() -> list:
    return [{"key": k, "label": label, "unit": unit} for k, label, unit in LIMIT_KEYS]


# ---- dashboard reads -------------------------------------------------------

def subscriber_counts(cur) -> dict:
    """Active subscriptions per plan; Free = people with no active personal plan."""
    cur.execute(
        "SELECT p.code, s.owner_type, count(*) AS n, coalesce(sum(s.seats), 0) AS seats "
        "FROM billing.subscriptions s JOIN billing.plan_versions v ON v.id = s.plan_version_id "
        "JOIN billing.plans p ON p.id = v.plan_id "
        "WHERE s.status IN ('active','grace') AND (s.period_end IS NULL OR s.period_end > now()) "
        "GROUP BY p.code, s.owner_type")
    counts: dict = {}
    personal = 0
    for r in cur.fetchall():
        c = counts.setdefault(r["code"], {"users": 0, "orgs": 0, "seats": 0})
        if r["owner_type"] == "user":
            c["users"] += r["n"]
            personal += r["n"]
        else:
            c["orgs"] += r["n"]
            c["seats"] += int(r["seats"])
    cur.execute("SELECT count(*) AS n FROM users")
    total = cur.fetchone()["n"]
    free = counts.setdefault("free", {"users": 0, "orgs": 0, "seats": 0})
    free["users"] += max(0, total - personal)
    return counts


def subscribers(cur, limit=200) -> list:
    cur.execute(
        "SELECT s.*, p.code, p.name AS plan_name, v.version, v.price_month_paise, "
        "CASE WHEN s.owner_type = 'user' THEN u.username END AS owner_name "
        "FROM billing.subscriptions s JOIN billing.plan_versions v ON v.id = s.plan_version_id "
        "JOIN billing.plans p ON p.id = v.plan_id "
        "LEFT JOIN users u ON s.owner_type = 'user' AND u.id = s.owner_id "
        "WHERE s.status IN ('active','grace') ORDER BY s.created_at DESC LIMIT %s", (limit,))
    rows = cur.fetchall()
    now = _now(cur)
    org_names = _org_names(cur, [r["owner_id"] for r in rows if r["owner_type"] == "org"])
    return [{
        "id": r["id"], "owner_type": r["owner_type"], "owner_id": r["owner_id"],
        "owner_name": r["owner_name"] if r["owner_type"] == "user" else org_names.get(r["owner_id"]),
        "plan": r["code"], "plan_name": r["plan_name"], "version": r["version"],
        "month": _rupees(r["price_month_paise"]), "status": r["status"], "seats": r["seats"],
        "provider": r["provider"], "note": r["note"],
        "period_end": r["period_end"].isoformat() if r["period_end"] else None,
        "expired": bool(r["period_end"]) and r["period_end"] <= now,
    } for r in rows]


def overrides(cur) -> list:
    cur.execute(
        "SELECT o.*, CASE WHEN o.owner_type = 'user' THEN u.username END AS owner_name FROM billing.overrides o "
        "LEFT JOIN users u ON o.owner_type = 'user' AND u.id = o.owner_id "
        "WHERE o.expires_at IS NULL OR o.expires_at > now() ORDER BY o.created_at DESC")
    rows = cur.fetchall()
    org_names = _org_names(cur, [r["owner_id"] for r in rows if r["owner_type"] == "org"])
    return [{
        "id": r["id"], "owner_type": r["owner_type"], "owner_id": r["owner_id"],
        "owner_name": r["owner_name"] if r["owner_type"] == "user" else org_names.get(r["owner_id"]),
        "key": r["key"], "value": _num(r["value"]), "reason": r["reason"],
        "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
    } for r in rows]


def audit(cur, limit=50) -> list:
    cur.execute("SELECT * FROM billing.audit_log ORDER BY id DESC LIMIT %s", (limit,))
    return [{
        "actor": r["actor"], "action": r["action"], "target": r["target"],
        "before": r["before"], "after": r["after"], "at": r["created_at"].isoformat(),
    } for r in cur.fetchall()]


def find_owners(cur, q: str) -> list:
    q = (q or "").strip()
    if len(q) < 2:
        return []
    like = f"%{q}%"
    cur.execute("SELECT id, username, email FROM users WHERE username ILIKE %s OR email ILIKE %s "
                "ORDER BY username LIMIT 10", (like, like))
    out = [{"owner_type": "user", "owner_id": r["id"], "name": r["username"], "detail": r["email"]}
           for r in cur.fetchall()]
    if _has_corp(cur):
        cur.execute("SELECT id, name FROM corp.orgs WHERE name ILIKE %s ORDER BY name LIMIT 10", (like,))
        out += [{"owner_type": "org", "owner_id": r["id"], "name": r["name"], "detail": "organisation"}
                for r in cur.fetchall()]
    return out


def _has_corp(cur) -> bool:
    cur.execute("SELECT to_regclass('corp.orgs') IS NOT NULL AS ok")
    return cur.fetchone()["ok"]


def _org_names(cur, ids) -> dict:
    if not ids or not _has_corp(cur):
        return {}
    cur.execute("SELECT id, name FROM corp.orgs WHERE id = ANY(%s)", (list(set(ids)),))
    return {r["id"]: r["name"] for r in cur.fetchall()}


def _now(cur):
    cur.execute("SELECT now() AS n")
    return cur.fetchone()["n"]


def _owner_exists(cur, owner_type, owner_id) -> bool:
    if owner_type == "user":
        cur.execute("SELECT 1 FROM users WHERE id = %s", (owner_id,))
    else:
        if not _has_corp(cur):
            return False
        cur.execute("SELECT 1 FROM corp.orgs WHERE id = %s", (owner_id,))
    return cur.fetchone() is not None


# ---- dashboard changes -----------------------------------------------------

def set_limit(cur, conn, actor, code, key, value) -> dict:
    """value None removes the limit from the plan; -1 = unlimited."""
    if key not in LIMIT_KEY_NAMES:
        raise CatalogError(f"Unknown limit {key!r}")
    if value is not None:
        value = float(value)
        if value < 0 and value != -1:
            raise CatalogError("A limit is 0 or more, or -1 for unlimited")
    p = _plan(cur, code)
    before = limits_of(cur, p["id"]).get(key)
    if value is None:
        cur.execute("DELETE FROM billing.plan_limits WHERE plan_id = %s AND key = %s", (p["id"], key))
    else:
        cur.execute(
            "INSERT INTO billing.plan_limits (plan_id, key, value) VALUES (%s,%s,%s) "
            "ON CONFLICT (plan_id, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (p["id"], key, value))
    _audit(cur, actor, "limit", f"{code}.{key}", {"value": before}, {"value": _num(value)})
    conn.commit()
    entitlements.invalidate()
    return {"plan": code, "key": key, "value": _num(value), "was": before}


def publish_price(cur, conn, actor, code, month, year=None, gst_inclusive=True, note="") -> dict:
    """New subscribers get this price from now on; existing subscriptions keep
    the version they bought until they're moved deliberately."""
    try:
        month_p = round(float(month) * 100)
        year_p = None if year in (None, "") else round(float(year) * 100)
    except (TypeError, ValueError):
        raise CatalogError("Prices must be numbers")
    if month_p < 0 or (year_p is not None and year_p < 0):
        raise CatalogError("Prices can't be negative")
    p = _plan(cur, code)
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('billing.price.' || %s))", (code,))
    old = _current_version(cur, p["id"])
    if old and old["price_month_paise"] == month_p and old["price_year_paise"] == year_p \
            and old["gst_inclusive"] == bool(gst_inclusive):
        raise CatalogError("That's already the current price")
    cur.execute("SELECT coalesce(max(version), 0) + 1 AS n FROM billing.plan_versions WHERE plan_id = %s", (p["id"],))
    n = cur.fetchone()["n"]
    cur.execute("UPDATE billing.plan_versions SET status = 'old' WHERE plan_id = %s AND status = 'current'", (p["id"],))
    cur.execute(
        "INSERT INTO billing.plan_versions (plan_id, version, price_month_paise, price_year_paise, gst_inclusive, "
        "status, note, created_by) VALUES (%s,%s,%s,%s,%s,'current',%s,%s) RETURNING *",
        (p["id"], n, month_p, year_p, bool(gst_inclusive), (note or "").strip()[:200], actor))
    new = cur.fetchone()
    _audit(cur, actor, "price", code, version_view(old), version_view(new))
    conn.commit()
    entitlements.invalidate()
    return version_view(new)


def update_plan(cur, conn, actor, code, *, name=None, tagline=None, active=None) -> dict:
    p = _plan(cur, code)
    if code == "free" and active is False:
        raise CatalogError("Free can't be switched off: it's what everyone without a plan is on")
    changes = {}
    if name is not None and name.strip() and name.strip() != p["name"]:
        changes["name"] = name.strip()[:40]
    if tagline is not None and tagline.strip() != p["tagline"]:
        changes["tagline"] = tagline.strip()[:120]
    if active is not None and bool(active) != p["active"]:
        changes["active"] = bool(active)
    if not changes:
        return {"plan": code, "changed": {}}
    sets = ", ".join(f"{k} = %s" for k in changes)
    cur.execute(f"UPDATE billing.plans SET {sets} WHERE id = %s", (*changes.values(), p["id"]))
    _audit(cur, actor, "plan", code, {k: p[k] for k in changes}, changes)
    conn.commit()
    entitlements.invalidate()
    return {"plan": code, "changed": changes}


def grant(cur, conn, actor, owner_type, owner_id, code, *, days=None, seats=None, note="") -> dict:
    """Put a person or org on a plan by hand (current price version). Replaces
    their active plan; days None = until cancelled."""
    if owner_type not in OWNER_TYPES:
        raise CatalogError("owner_type is user or org")
    owner_id = int(owner_id)
    if not _owner_exists(cur, owner_type, owner_id):
        raise CatalogError(f"No {owner_type} with id {owner_id}")
    p = _plan(cur, code)
    if code == "free":
        raise CatalogError("To move someone to Free, cancel their plan")
    if owner_type == "user" and p["audience"] == "b2b":
        raise CatalogError(f"{p['name']} is a team plan: grant it to an organisation")
    v = _current_version(cur, p["id"])
    if days not in (None, ""):
        days = int(days)
        if days <= 0:
            raise CatalogError("Days must be more than 0")
    else:
        days = None
    seats = int(seats) if seats not in (None, "") else None
    cur.execute(
        "UPDATE billing.subscriptions SET status = 'cancelled' "
        "WHERE owner_type = %s AND owner_id = %s AND status IN ('active','grace') RETURNING id",
        (owner_type, owner_id))
    replaced = [r["id"] for r in cur.fetchall()]
    cur.execute(
        "INSERT INTO billing.subscriptions (owner_type, owner_id, plan_version_id, seats, period_end, provider, "
        "note, created_by) VALUES (%s,%s,%s,%s, CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(days => %s::int) END, "
        "'manual', %s, %s) RETURNING id, period_end",
        (owner_type, owner_id, v["id"], seats, days, days, (note or "").strip()[:200], actor))
    s = cur.fetchone()
    _audit(cur, actor, "grant", f"{owner_type}:{owner_id}", {"replaced": replaced},
           {"plan": code, "version": v["version"], "days": days, "seats": seats, "note": note})
    conn.commit()
    entitlements.invalidate()
    return {"id": s["id"], "plan": code, "period_end": s["period_end"].isoformat() if s["period_end"] else None}


def cancel(cur, conn, actor, subscription_id) -> dict:
    cur.execute("UPDATE billing.subscriptions SET status = 'cancelled' WHERE id = %s AND status <> 'cancelled' "
                "RETURNING owner_type, owner_id", (int(subscription_id),))
    r = cur.fetchone()
    if not r:
        raise CatalogError("No active plan with that id")
    _audit(cur, actor, "cancel", f"{r['owner_type']}:{r['owner_id']}", {"subscription": int(subscription_id)}, None)
    conn.commit()
    entitlements.invalidate()
    return {"cancelled": int(subscription_id)}


def add_override(cur, conn, actor, owner_type, owner_id, key, value, *, days=None, reason="") -> dict:
    if owner_type not in OWNER_TYPES:
        raise CatalogError("owner_type is user or org")
    if key not in LIMIT_KEY_NAMES:
        raise CatalogError(f"Unknown limit {key!r}")
    value = float(value)
    if value < 0 and value != -1:
        raise CatalogError("A limit is 0 or more, or -1 for unlimited")
    owner_id = int(owner_id)
    if not _owner_exists(cur, owner_type, owner_id):
        raise CatalogError(f"No {owner_type} with id {owner_id}")
    days = int(days) if days not in (None, "") else None
    cur.execute("DELETE FROM billing.overrides WHERE owner_type = %s AND owner_id = %s AND key = %s",
                (owner_type, owner_id, key))
    cur.execute(
        "INSERT INTO billing.overrides (owner_type, owner_id, key, value, reason, expires_at, created_by) "
        "VALUES (%s,%s,%s,%s,%s, CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(days => %s::int) END, %s) "
        "RETURNING id", (owner_type, owner_id, key, value, (reason or "").strip()[:200], days, days, actor))
    oid = cur.fetchone()["id"]
    _audit(cur, actor, "override", f"{owner_type}:{owner_id}.{key}", None, {"value": _num(value), "days": days, "reason": reason})
    conn.commit()
    entitlements.invalidate()
    return {"id": oid}


def remove_override(cur, conn, actor, override_id) -> dict:
    cur.execute("DELETE FROM billing.overrides WHERE id = %s RETURNING owner_type, owner_id, key, value",
                (int(override_id),))
    r = cur.fetchone()
    if not r:
        raise CatalogError("No override with that id")
    _audit(cur, actor, "override_removed", f"{r['owner_type']}:{r['owner_id']}.{r['key']}", {"value": _num(r["value"])}, None)
    conn.commit()
    entitlements.invalidate()
    return {"removed": int(override_id)}
