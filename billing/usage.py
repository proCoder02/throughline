"""Usage and cost reports for the pricing dashboard, from billing.usage_events
(written by meter.py). Costs are estimates (costs.py); revenue is what each
person's plan charges, net of GST."""
from __future__ import annotations

from . import costs
from .entitlements import month_start

GST = 0.18
UNITS = {"stt_seconds": "hours transcribed", "live_seconds": "hours of live Listen",
         "call_minutes": "call minutes", "llm_tokens": "AI tokens"}


def _qty(kind, q):
    q = float(q or 0)
    return round(q / 3600, 2) if kind in ("stt_seconds", "live_seconds") else round(q, 1)


def _rupees(paise):
    return round(float(paise or 0) / 100, 2)


def _personal_plans(cur) -> dict:
    """user_id -> (plan code, plan name, net monthly price in ₹)."""
    cur.execute(
        "SELECT DISTINCT ON (s.owner_id) s.owner_id, p.code, p.name, v.price_month_paise, v.gst_inclusive "
        "FROM billing.subscriptions s JOIN billing.plan_versions v ON v.id = s.plan_version_id "
        "JOIN billing.plans p ON p.id = v.plan_id WHERE s.owner_type = 'user' AND s.status IN ('active','grace') "
        "AND (s.period_end IS NULL OR s.period_end > now()) ORDER BY s.owner_id, s.created_at DESC")
    out = {}
    for r in cur.fetchall():
        price = r["price_month_paise"] / 100
        out[r["owner_id"]] = (r["code"], r["name"], round(price / (1 + GST), 2) if r["gst_inclusive"] else price)
    return out


def report(cur, since=None) -> dict:
    since = since or month_start()
    cur.execute(
        "SELECT kind, provider, count(*) AS n, sum(qty) AS q, sum(cost_paise) AS c FROM billing.usage_events "
        "WHERE created_at >= %s GROUP BY kind, provider ORDER BY sum(cost_paise) DESC NULLS LAST", (since,))
    by_service = [{"kind": r["kind"], "provider": r["provider"], "events": r["n"], "qty": _qty(r["kind"], r["q"]),
                   "unit": UNITS.get(r["kind"], r["kind"]), "cost": _rupees(r["c"])} for r in cur.fetchall()]

    cur.execute(
        "SELECT user_id, kind, sum(qty) AS q, sum(cost_paise) AS c FROM billing.usage_events "
        "WHERE created_at >= %s AND user_id IS NOT NULL GROUP BY user_id, kind", (since,))
    per_user: dict = {}
    for r in cur.fetchall():
        u = per_user.setdefault(r["user_id"], {"cost": 0.0, "by_kind": {}})
        u["cost"] += _rupees(r["c"])
        u["by_kind"][r["kind"]] = {"qty": _qty(r["kind"], r["q"]), "cost": _rupees(r["c"])}

    plans = _personal_plans(cur)
    cur.execute("SELECT code, name FROM billing.plans WHERE code = 'free'")
    free = cur.fetchone() or {"code": "free", "name": "Free"}

    by_plan: dict = {}
    for uid, u in per_user.items():
        code, name, net = plans.get(uid, (free["code"], free["name"], 0.0))
        b = by_plan.setdefault(code, {"plan": code, "name": name, "people": 0, "cost": 0.0, "revenue": 0.0})
        b["people"] += 1
        b["cost"] += u["cost"]
        b["revenue"] += net
    plan_rows = []
    for b in by_plan.values():
        avg_cost = b["cost"] / b["people"] if b["people"] else 0
        avg_rev = b["revenue"] / b["people"] if b["people"] else 0
        plan_rows.append({
            **b, "cost": round(b["cost"], 2), "revenue": round(b["revenue"], 2),
            "avg_cost": round(avg_cost, 2), "avg_revenue": round(avg_rev, 2),
            "margin_pct": round((avg_rev - avg_cost) / avg_rev * 100) if avg_rev else None,
        })
    plan_rows.sort(key=lambda x: -x["cost"])

    top_ids = sorted(per_user, key=lambda k: -per_user[k]["cost"])[:15]
    names = {}
    if top_ids:
        cur.execute("SELECT id, username FROM users WHERE id = ANY(%s)", (top_ids,))
        names = {r["id"]: r["username"] for r in cur.fetchall()}
    top = [{
        "user_id": uid, "username": names.get(uid), "plan": plans.get(uid, (free["code"], free["name"], 0))[1],
        "cost": round(per_user[uid]["cost"], 2), "by_kind": per_user[uid]["by_kind"],
    } for uid in top_ids]

    cur.execute(
        "SELECT org_id, sum(cost_paise) AS c FROM billing.usage_events WHERE created_at >= %s AND org_id IS NOT NULL "
        "GROUP BY org_id ORDER BY 2 DESC LIMIT 15", (since,))
    orgs = [{"org_id": r["org_id"], "cost": _rupees(r["c"])} for r in cur.fetchall()]
    if orgs:
        cur.execute("SELECT to_regclass('corp.orgs') IS NOT NULL AS ok")
        if cur.fetchone()["ok"]:
            cur.execute("SELECT id, name FROM corp.orgs WHERE id = ANY(%s)", ([o["org_id"] for o in orgs],))
            on = {r["id"]: r["name"] for r in cur.fetchall()}
            for o in orgs:
                o["name"] = on.get(o["org_id"])

    cur.execute("SELECT sum(cost_paise) AS c FROM billing.usage_events WHERE created_at >= %s "
                "AND user_id IS NULL AND org_id IS NULL", (since,))
    unattributed = _rupees(cur.fetchone()["c"])
    total = round(sum(s["cost"] for s in by_service), 2)
    return {
        "since": since.isoformat(), "total_cost": total, "unattributed_cost": unattributed,
        "people_with_usage": len(per_user), "by_service": by_service, "by_plan": plan_rows,
        "top_users": top, "orgs": orgs, "unit_prices": costs.unit_prices(),
    }
