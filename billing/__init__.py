"""Plans and pricing. One place for prices and limits: the billing.* tables,
edited from the ops dashboard (/admin/pricing, ops/pricing.py). The website,
the app and the limit checks all read them through this package.

  GET /billing/plans   public: active plans, current prices and limits
  GET /billing/me      your plan, its limits, and what you've used
  GET /pricing         public pricing page, built from the same tables

Usage (billing/meter.py) is always measured: seconds transcribed, live
Listen time, call minutes and AI tokens, each with its estimated cost.

Plan limits are only enforced when BILLING_ENFORCE=true: AI asks a day (via
llm/quota.py) and monthly recording / live Listen hours (over_limit(), checked
by app.py before a recording is transcribed or a Listen session starts). Until
then the flat LLM_DAILY_LIMIT applies and the plan is shown, not enforced.

Wiring (app.py): app.register_blueprint(create_billing_blueprint(...)).
Tables: billing/schema.py, created and seeded on first use."""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template

from . import catalog, entitlements, meter, schema

_over_limit = None


def over_limit(user_id, key):
    """None, or a message saying this person has used up a monthly hours
    limit (key: record_hours_month / live_hours_month). Never raises; always
    None unless BILLING_ENFORCE is on."""
    if _over_limit is None:
        return None
    try:
        return _over_limit(user_id, key)
    except Exception as e:  # noqa: BLE001 -- a limit check must never block on its own failure
        print(f"[billing] limit not checked ({e!r})")
        return None


def create_billing_blueprint(*, get_db, dict_cursor, login_required, current_user_id, redis_client=None,
                             legal_info=None, get_raw_connection=None, release_raw_connection=None):
    """get_raw_connection/release_raw_connection: pooled connections for the
    usage meter's background writer (no request there)."""
    global _over_limit
    bp = Blueprint("billing", __name__, template_folder="templates")

    if get_raw_connection is not None:
        meter.configure(get_conn=get_raw_connection, release_conn=release_raw_connection,
                        request_user=current_user_id)
        from llm import backends as _llm_backends
        if meter.llm not in _llm_backends.usage_hooks:
            _llm_backends.usage_hooks.append(meter.llm)

    def _cur():
        db = get_db()
        cur = dict_cursor(db)
        schema.ensure(cur, db)
        return db, cur

    def _asks_today(uid) -> int:
        if redis_client is None:
            return 0
        from llm import quota
        return quota.used_today(redis_client, uid)

    if entitlements.enforcing():
        from llm import quota

        def _asks_limit(uid):
            _, cur = _cur()
            return entitlements.limit_for(cur, uid, "asks_per_day")

        quota.set_limit_resolver(_asks_limit)

    def _check(uid, key):
        _, cur = _cur()
        return entitlements.over(cur, uid, key)

    _over_limit = _check

    @bp.route("/billing/plans", methods=["GET"])
    def billing_plans():
        _, cur = _cur()
        return jsonify({"plans": catalog.plans(cur), "limit_labels": catalog.limit_labels()})

    @bp.route("/billing/me", methods=["GET"])
    @login_required
    def billing_me():
        uid = current_user_id()
        meter.flush()  # include what was used in the last few seconds
        _, cur = _cur()
        r = entitlements.resolve(cur, uid)
        usage = entitlements.usage_this_month(cur, uid)
        usage["asks_today"] = _asks_today(uid)
        return jsonify({
            "plan": r["plan"], "limits": r["limits"], "overridden": r["overridden"], "work": r["work"],
            "usage": usage, "enforced": entitlements.enforcing(),
            "plans": catalog.plans(cur), "limit_labels": catalog.limit_labels(),
            "upgrade_url": "/pricing",
        })

    @bp.route("/pricing", methods=["GET"])
    def pricing_page():
        _, cur = _cur()
        all_plans = catalog.plans(cur)
        return render_template(
            "billing/pricing.html",
            b2c=[p for p in all_plans if p["audience"] == "b2c"],
            b2b=[p for p in all_plans if p["audience"] == "b2b"],
            labels={lab["key"]: lab for lab in catalog.limit_labels()},
            info=legal_info() if legal_info else {}, active="pricing",
        )

    return bp
