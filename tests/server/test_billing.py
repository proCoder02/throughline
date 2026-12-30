"""Plans and pricing: the seeded catalogue, what a person sees (/billing/me),
the public /pricing page, and every dashboard change (limits apply to
everyone at once, new prices only to new subscribers, grants, overrides,
audit log, admin-only). Uses its own throwaway plan, removed at the end."""
import os, sys, uuid
sys.path.insert(0, os.getcwd())
os.environ.update(CORPORATE_ENABLED="true", CORPORATE_JOBS="false", COSTLENS_SDK="false", PYTHONIOENCODING="utf-8",
                  ADMIN_USERNAME="opsadmin", ADMIN_PASSWORD="ops-secret-1", BILLING_ENFORCE="false")
import app  # noqa: E402
import psycopg2.extras
from billing import catalog, entitlements, schema
from llm import quota

results = []
def check(n, c, x=""):
    results.append(bool(c)); print(("PASS " if c else "FAIL ") + n + (f"  -- {x}" if x != "" and not c else ""))

tag = uuid.uuid4().hex[:6]
conn = app.get_raw_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
schema.ensure(cur, conn)
def q(sql, a=()):
    cur.execute(sql, a); out = cur.fetchall() if cur.description else None; conn.commit(); return out
def person(n):
    c = app.app.test_client(); u = f"{n}{tag}"
    r = c.post("/register", json={"username": u, "email": f"{u}@example.test", "password": "secret123", "accepted_terms": True}).get_json()
    c.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {r['token']}"
    return c, r["id"], u
me, uid, uname = person("bill"); other, oid, _ = person("bill2")

admin = app.app.test_client()
H = {"X-Ops-Request": "1"}
check("dashboard needs the admin login", admin.get("/admin/api/pricing").status_code in (302, 401))
admin.post("/admin/login", data={"username": "opsadmin", "password": "ops-secret-1"})
check("changes need the request header (CSRF)", admin.post("/admin/api/pricing/plans/plus/limits", json={"key": "asks_per_day", "value": 1}).status_code == 403)

# ---- seeded catalogue
codes = [r["code"] for r in q("SELECT code FROM billing.plans ORDER BY sort")]
check("seeded plans", all(c in codes for c in ("free", "plus", "pro", "team", "business", "enterprise")), codes)
plans = {p["code"]: p for p in catalog.plans(cur)}
check("Plus ₹249 / ₹1,999 GST included", plans["plus"]["price"]["month"] == 249 and plans["plus"]["price"]["year"] == 1999
      and plans["plus"]["price"]["gst_inclusive"], plans["plus"]["price"])
check("Free: 3 asks a day, 1 recording hour", plans["free"]["limits"].get("asks_per_day") == 3 and plans["free"]["limits"].get("record_hours_month") == 1)
check("Team is per seat, + GST", plans["team"]["per_seat"] and not plans["team"]["price"]["gst_inclusive"])
check("seeding runs once", q("SELECT count(*) AS n FROM billing.plans WHERE code = 'plus'")[0]["n"] == 1)

# ---- a throwaway plan for the change tests
T = f"t{tag}"
pid = q("INSERT INTO billing.plans (code, name, audience, sort) VALUES (%s,'Test','b2c',99) RETURNING id", (T,))[0]["id"]
q("INSERT INTO billing.plan_versions (plan_id, version, price_month_paise, price_year_paise) VALUES (%s,1,10000,100000)", (pid,))
q("INSERT INTO billing.plan_limits (plan_id, key, value) VALUES (%s,'asks_per_day',10)", (pid,))

# ---- what a person sees
r = me.get("/billing/me"); d = r.get_json()
check("/billing/me needs login", app.app.test_client().get("/billing/me").status_code == 401)
check("new person is on Free", r.status_code == 200 and d["plan"]["code"] == "free" and d["limits"]["asks_per_day"] == 3, d.get("plan"))
check("not enforced by default, and says so", d["enforced"] is False)
check("lists plans to upgrade to", any(p["code"] == "plus" for p in d["plans"]) and d["upgrade_url"] == "/pricing")
check("usage block present", {"asks_today", "record_hours", "live_hours"} <= set(d["usage"]), d["usage"])
pub = app.app.test_client().get("/billing/plans")
check("/billing/plans is public", pub.status_code == 200 and pub.get_json()["plans"])
page = app.app.test_client().get("/pricing").get_data(as_text=True)
check("/pricing page shows plans and prices", "Plus" in page and "₹249" in page and "₹1,999" in page and "Teams and companies" in page)
check("/pricing: Free has no live Listen, Enterprise is a quote", "No live Listen" in page and "Talk to us" in page)

# ---- grant a plan by hand
g = admin.post("/admin/api/pricing/grant", headers=H, json={"owner_type": "user", "owner_id": uid, "plan": T, "days": 30, "note": "pilot"})
check("grant a plan", g.status_code == 200 and g.get_json()["ok"], g.get_json())
entitlements.invalidate()
d = me.get("/billing/me").get_json()
check("person now on it, with its limits", d["plan"]["code"] == T and d["limits"]["asks_per_day"] == 10, d["plan"])
check("ends in 30 days", d["plan"]["renews_or_ends"] is not None)
check("other people untouched", other.get("/billing/me").get_json()["plan"]["code"] == "free")
check("team plan can't go to a person", admin.post("/admin/api/pricing/grant", headers=H,
      json={"owner_type": "user", "owner_id": uid, "plan": "team"}).status_code == 400)
check("unknown person refused", admin.post("/admin/api/pricing/grant", headers=H,
      json={"owner_type": "user", "owner_id": 999999999, "plan": T}).status_code == 400)

# ---- limits change for everyone on the plan
s = admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "asks_per_day", "value": 25})
check("change a limit", s.status_code == 200 and s.get_json()["result"]["was"] == 10, s.get_json())
check("applies at once (this process)", me.get("/billing/me").get_json()["limits"]["asks_per_day"] == 25)
admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "live_hours_month", "value": -1})
check("-1 = unlimited", me.get("/billing/me").get_json()["limits"]["live_hours_month"] == -1)
check("bad limit refused", admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "asks_per_day", "value": -5}).status_code == 400)
check("unknown limit refused", admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "nope", "value": 1}).status_code == 400)
check("not-a-number refused", admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "asks_per_day", "value": "lots"}).status_code == 400)
admin.post(f"/admin/api/pricing/plans/{T}/limits", headers=H, json={"key": "live_hours_month", "value": None})
check("empty removes the limit", "live_hours_month" not in me.get("/billing/me").get_json()["limits"])

# ---- new price: new subscribers only
p = admin.post(f"/admin/api/pricing/plans/{T}/price", headers=H, json={"month": 150, "year": 1500, "gst_inclusive": True, "note": "test rise"})
check("publish a new price", p.status_code == 200 and p.get_json()["result"]["version"] == 2, p.get_json())
check("existing subscriber keeps v1 price", me.get("/billing/me").get_json()["plan"]["price"]["month"] == 100)
vs = q("SELECT version, status FROM billing.plan_versions WHERE plan_id = %s ORDER BY version", (pid,))
check("exactly one current version", [v["status"] for v in vs] == ["old", "current"], vs)
admin.post("/admin/api/pricing/grant", headers=H, json={"owner_type": "user", "owner_id": oid, "plan": T})
entitlements.invalidate()
check("new subscriber gets v2 price", other.get("/billing/me").get_json()["plan"]["price"]["month"] == 150)
check("same price twice refused", admin.post(f"/admin/api/pricing/plans/{T}/price", headers=H, json={"month": 150, "year": 1500, "gst_inclusive": True}).status_code == 400)
state = admin.get("/admin/api/pricing").get_json()
tp = next(x for x in state["plans"] if x["code"] == T)
check("dashboard: price history", [v["version"] for v in tp["versions"]] == [2, 1])
check("dashboard: counts subscribers", state["counts"][T]["users"] == 2, state["counts"].get(T))
check("dashboard: lists them", {s_["owner_id"] for s_ in state["subscribers"] if s_["plan"] == T} == {uid, oid})

# ---- overrides win over the plan
o = admin.post("/admin/api/pricing/overrides", headers=H, json={"owner_type": "user", "owner_id": uid, "key": "asks_per_day", "value": 500, "reason": "demo"})
check("add override", o.status_code == 200)
d = me.get("/billing/me").get_json()
check("override wins", d["limits"]["asks_per_day"] == 500 and d["overridden"] == ["asks_per_day"], d["limits"])
check("other subscriber not affected", other.get("/billing/me").get_json()["limits"]["asks_per_day"] == 25)
ovid = o.get_json()["result"]["id"]
admin.delete(f"/admin/api/pricing/overrides/{ovid}", headers=H)
check("remove override", me.get("/billing/me").get_json()["limits"]["asks_per_day"] == 25)

# ---- plan details, hide
check("Free can't be hidden", admin.post("/admin/api/pricing/plans/free", headers=H, json={"active": False}).status_code == 400)
admin.post(f"/admin/api/pricing/plans/{T}", headers=H, json={"active": False, "tagline": "hidden test"})
check("hidden plan not offered publicly", all(x["code"] != T for x in app.app.test_client().get("/billing/plans").get_json()["plans"]))
check("hidden plan still shown in dashboard", any(x["code"] == T for x in admin.get("/admin/api/pricing").get_json()["plans"]))

# ---- move to Free
sub_id = next(s_["id"] for s_ in state["subscribers"] if s_["owner_id"] == uid)
admin.post(f"/admin/api/pricing/subscriptions/{sub_id}/cancel", headers=H)
check("cancel moves to Free", me.get("/billing/me").get_json()["plan"]["code"] == "free")

# ---- audit log
acts = [a["action"] for a in admin.get("/admin/api/pricing").get_json()["audit"] if T in a["target"] or str(uid) in a["target"]]
check("every change audited", {"grant", "limit", "price", "override", "override_removed", "plan", "cancel"} <= set(acts), acts)
check("audit records who", all(a["actor"] == "opsadmin" for a in admin.get("/admin/api/pricing").get_json()["audit"][:5]))

# ---- main ops dashboard: Pricing & usage card
sm = admin.get("/admin/api/pricing/summary")
smd = sm.get_json() or {}
check("ops dashboard pricing summary", sm.status_code == 200 and {"paid_people", "free_people", "month_cost", "by_plan", "enforced"} <= set(smd), smd)
check("summary needs admin", app.app.test_client().get("/admin/api/pricing/summary").status_code in (302, 401))
dash = admin.get("/admin").get_data(as_text=True)
check("ops dashboard has the Pricing & usage section", 'id="pricing"' in dash and "/admin/api/pricing/summary" in dash)

# ---- owner search
f = admin.get(f"/admin/api/pricing/owners?q={uname}").get_json()["owners"]
check("find a person to grant to", any(x["owner_id"] == uid for x in f), f)

# ---- enforcement: plan limit drives the daily AI limit
quota.set_limit_resolver(lambda u: entitlements.limit_for(cur, u, "asks_per_day"))
entitlements.invalidate()
check("Free person capped at 3 when enforced", quota.cap_for(uid) == 3, quota.cap_for(uid))
check("plan subscriber gets plan limit", quota.cap_for(oid) == 25, quota.cap_for(oid))
q("INSERT INTO billing.overrides (owner_type, owner_id, key, value) VALUES ('user', %s, 'asks_per_day', -1)", (oid,))
entitlements.invalidate()
check("unlimited = no cap", quota.cap_for(oid) is None)
quota.set_limit_resolver(lambda u: (_ for _ in ()).throw(RuntimeError("db down")))
check("plan unreadable: falls back to flat limit", quota.cap_for(uid) == quota.limit())
quota.set_limit_resolver(None)
check("resolver off: flat limit", quota.cap_for(uid) == quota.limit())

# ---- clean up the throwaway plan
q("DELETE FROM billing.overrides WHERE owner_type = 'user' AND owner_id IN (%s,%s)", (uid, oid))
q("DELETE FROM billing.subscriptions WHERE plan_version_id IN (SELECT id FROM billing.plan_versions WHERE plan_id = %s)", (pid,))
q("DELETE FROM billing.plans WHERE id = %s", (pid,))
q("DELETE FROM billing.audit_log WHERE target LIKE %s OR target LIKE %s", (f"%{T}%", f"user:{uid}%"))
q("DELETE FROM billing.audit_log WHERE target LIKE %s", (f"user:{oid}%",))
for u in (uid, oid):
    q("DELETE FROM users WHERE id = %s", (u,))
app.release_raw_connection(conn)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
