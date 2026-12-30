"""Pricing tab of the ops dashboard (/admin/pricing): plans, price versions,
limits, who is on which plan, per-person overrides, and the audit log.

The screens and admin API live here; the rules (what a price version or an
override means) live in billing/catalog.py, so the website, the app and this
dashboard read and change the same thing. Routes are added to the dashboard's
own blueprint, behind the same admin login."""
from __future__ import annotations

from flask import jsonify, render_template, request

from billing import catalog, entitlements, meter, schema as billing_schema, usage

from . import db as ops_db
from . import events as ops_events
from .dashboard import _actor, admin_bp, admin_required


def _with_cursor(fn):
    conn = ops_db.get_conn()
    try:
        cur = ops_db.dict_cursor(conn)
        billing_schema.ensure(cur, conn)
        return fn(cur, conn)
    except (ValueError, TypeError) as e:  # CatalogError, or a number that isn't one
        conn.rollback()
        msg = str(e) if isinstance(e, catalog.CatalogError) else "Check the values: numbers only"
        return jsonify({"ok": False, "error": msg}), 400
    except Exception:
        conn.rollback()
        raise
    finally:
        ops_db.release_conn(conn)


def _change(what: str, fn):
    """Runs one dashboard change and records it in the ops activity feed too."""
    def run(cur, conn):
        result = fn(cur, conn)
        ops_events.record("action", "pricing", what, actor=_actor(), detail={"ok": True})
        return jsonify({"ok": True, "result": result})
    return _with_cursor(run)


def _body() -> dict:
    return request.get_json(silent=True) or {}


@admin_bp.route("/admin/pricing")
@admin_required
def admin_pricing_page():
    return render_template("admin_pricing.html")


@admin_bp.route("/admin/api/pricing")
@admin_required
def admin_pricing_state():
    def read(cur, conn):
        return jsonify({
            "plans": catalog.plans(cur, include_inactive=True, with_versions=True),
            "counts": catalog.subscriber_counts(cur),
            "subscribers": catalog.subscribers(cur),
            "overrides": catalog.overrides(cur),
            "audit": catalog.audit(cur),
            "limit_labels": catalog.limit_labels(),
            "enforced": entitlements.enforcing(),
            "cache_seconds": entitlements.CACHE_SECONDS,
        })
    return _with_cursor(read)


@admin_bp.route("/admin/api/pricing/usage")
@admin_required
def admin_pricing_usage():
    meter.flush()  # include the last few seconds
    def read(cur, conn):
        r = usage.report(cur)
        r["meter_pending"] = meter.pending()
        r["meter_dropped"] = meter.dropped
        return jsonify(r)
    return _with_cursor(read)


@admin_bp.route("/admin/api/pricing/summary")
@admin_required
def admin_pricing_summary():
    """The Pricing card on the main ops dashboard: who pays, what usage cost
    this month, margin per plan. The full view is /admin/pricing."""
    meter.flush()
    def read(cur, conn):
        counts = catalog.subscriber_counts(cur)
        r = usage.report(cur)
        paid_people = sum(c["users"] for code, c in counts.items() if code != "free")
        paid_orgs = sum(c["orgs"] for c in counts.values())
        return jsonify({
            "enforced": entitlements.enforcing(),
            "free_people": counts.get("free", {}).get("users", 0),
            "paid_people": paid_people, "paid_orgs": paid_orgs,
            "month_cost": r["total_cost"], "people_with_usage": r["people_with_usage"],
            "avg_cost": round((r["total_cost"] - r["unattributed_cost"]) / r["people_with_usage"], 2) if r["people_with_usage"] else None,
            "by_plan": r["by_plan"], "top_service": r["by_service"][0] if r["by_service"] else None,
            "meter_dropped": meter.dropped,
        })
    return _with_cursor(read)


@admin_bp.route("/admin/api/pricing/owners")
@admin_required
def admin_pricing_owners():
    return _with_cursor(lambda cur, conn: jsonify({"owners": catalog.find_owners(cur, request.args.get("q", ""))}))


@admin_bp.route("/admin/api/pricing/plans/<code>/limits", methods=["POST"])
@admin_required
def admin_pricing_set_limit(code):
    b = _body()
    value = b.get("value")
    return _change(f"{code}: {b.get('key')} -> {'removed' if value in (None, '') else value}",
                   lambda cur, conn: catalog.set_limit(cur, conn, _actor(), code, b.get("key"),
                                                       None if value in (None, "") else value))


@admin_bp.route("/admin/api/pricing/plans/<code>/price", methods=["POST"])
@admin_required
def admin_pricing_publish(code):
    b = _body()
    return _change(f"{code}: new price ₹{b.get('month')}/month",
                   lambda cur, conn: catalog.publish_price(cur, conn, _actor(), code, b.get("month"), b.get("year"),
                                                           b.get("gst_inclusive", True), b.get("note", "")))


@admin_bp.route("/admin/api/pricing/plans/<code>", methods=["POST"])
@admin_required
def admin_pricing_update_plan(code):
    b = _body()
    return _change(f"{code}: plan details",
                   lambda cur, conn: catalog.update_plan(cur, conn, _actor(), code, name=b.get("name"),
                                                         tagline=b.get("tagline"), active=b.get("active")))


@admin_bp.route("/admin/api/pricing/grant", methods=["POST"])
@admin_required
def admin_pricing_grant():
    b = _body()
    return _change(f"{b.get('owner_type')}:{b.get('owner_id')} -> {b.get('plan')}",
                   lambda cur, conn: catalog.grant(cur, conn, _actor(), b.get("owner_type"), b.get("owner_id"),
                                                   b.get("plan"), days=b.get("days"), seats=b.get("seats"),
                                                   note=b.get("note", "")))


@admin_bp.route("/admin/api/pricing/subscriptions/<int:sub_id>/cancel", methods=["POST"])
@admin_required
def admin_pricing_cancel(sub_id):
    return _change(f"cancel plan #{sub_id}", lambda cur, conn: catalog.cancel(cur, conn, _actor(), sub_id))


@admin_bp.route("/admin/api/pricing/overrides", methods=["POST"])
@admin_required
def admin_pricing_add_override():
    b = _body()
    return _change(f"{b.get('owner_type')}:{b.get('owner_id')} {b.get('key')} -> {b.get('value')}",
                   lambda cur, conn: catalog.add_override(cur, conn, _actor(), b.get("owner_type"), b.get("owner_id"),
                                                          b.get("key"), b.get("value"), days=b.get("days"),
                                                          reason=b.get("reason", "")))


@admin_bp.route("/admin/api/pricing/overrides/<int:override_id>", methods=["DELETE"])
@admin_required
def admin_pricing_remove_override(override_id):
    return _change(f"remove override #{override_id}",
                   lambda cur, conn: catalog.remove_override(cur, conn, _actor(), override_id))
