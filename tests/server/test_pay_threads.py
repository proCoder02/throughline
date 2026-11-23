"""Payment threads: one thread per payee from Pay payments and from
receipts of other UPI apps, with rhythm, due dates, usual amount and
insights. Data follows a real routine (rent monthly, electricity monthly,
water weekly, groceries every other day, canteen every working day) on a
fixed "today" so every number is checkable."""
import os, sys, uuid
from datetime import date, datetime, timedelta
sys.path.insert(0, os.getcwd())
os.environ.update(CORPORATE_JOBS="false", COSTLENS_SDK="false", PYTHONIOENCODING="utf-8")
import app  # noqa: E402
import psycopg2.extras
from pay import threads as T, schema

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
    return c, r["id"]
me, uid = person("thr"); other, oid = person("thr2")

TODAY = date(2026, 11, 23)  # a Monday
def at(d): return datetime(d.year, d.month, d.day, 12, 0, tzinfo=T.IST)
def receipt(d, amount, payee, item=None, app_="Google Pay", category=None, user=None):
    return q("INSERT INTO transactions (user_id, amount, payee, payment_method, item, category, created_at) "
             "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id", (user or uid, amount, payee, app_, item, category, at(d)))[0]["id"]
def via_pay(d, amount, vpa, name, item=None):
    tid = receipt(d, amount, name, item, "UPI")
    q("INSERT INTO pay.payments (user_id, vpa, payee_name, amount, note, app, transaction_id, created_at) "
      "VALUES (%s,%s,%s,%s,%s,'UPI',%s,%s)", (uid, vpa, name, amount, item, tid, at(d)))

LANDLORD = f"sharma{tag}@okicici"; GROCER = f"freshmart{tag}@ybl"
for m in range(6, 12):                       # rent on the 5th, Jun..Nov, through Pay
    via_pay(date(2026, m, 5), 18000, LANDLORD, "RAJESH SHARMA", "rent")
receipt(date(2026, 5, 5), 18000, "Landlord (Sharma ji)", "rent")   # older one, a receipt under the label
for m, amt in ((8, 1800), (9, 1900), (10, 1750), (11, 2400)):       # electricity receipts, names vary
    receipt(date(2026, m, 20), amt, "TS ELECTRICITY" if m % 2 else "Ts Electricity.", "power bill", category="utilities")
for m in (8, 9, 10):                         # maid, monthly on the 15th -- November not paid yet
    receipt(date(2026, m, 15), 3000, "Lakshmi", "salary")
d = date(2026, 10, 3)                        # water, every Saturday
while d <= TODAY:
    receipt(d, 40, "Water can", "water"); d += timedelta(days=7)
d = date(2026, 10, 1)                        # groceries every other day, through Pay
while d <= TODAY:
    via_pay(d, 400 if d.day % 4 else 450, GROCER, "FRESH MART", "groceries"); d += timedelta(days=2)
d = date(2026, 10, 1)                        # canteen, working days; pricier in November (16 days x 120 vs 17 x 100 = 13% more)
while d <= TODAY:
    if d.weekday() < 5:
        receipt(d, 120 if d.month == 11 else 100, "Office Canteen", "lunch", category="food")
    d += timedelta(days=1)
receipt(date(2026, 11, 10), 999, "Stranger", user=oid)

# label the landlord: the old receipt under that label joins the UPI thread
me.put("/pay/payee", json={"vpa": LANDLORD, "label": "Landlord (Sharma ji)"})

res = T.list_threads(cur, uid, today=TODAY)
by = {t["name"]: t for t in res["threads"]}
check("one thread per payee", set(by) >= {"Landlord (Sharma ji)", "Lakshmi", "Water can", "FRESH MART", "Office Canteen"}
      and len([n for n in by if "lectric" in n.lower()]) == 1, list(by))
elec = next(t for n, t in by.items() if "lectric" in n.lower())

rent = by["Landlord (Sharma ji)"]
check("rent: monthly around the 5th", rent["rhythm"]["label"] == "Monthly, around the 5th", rent["rhythm"])
check("rent: receipt under the label merged into the UPI thread", rent["count"] == 7 and rent["vpa"] == LANDLORD, rent["count"])
check("rent: next due 5 Dec, upcoming", rent["next_due"] == "2026-12-05" and rent["status"] == "upcoming", rent)
check("rent: usual amount", rent["usual_amount"] == 18000)
check("rent: year total insight", any("₹1,26,000 this year across 7 payments" in i for i in rent["insights"]), rent["insights"])

maid = by["Lakshmi"]
check("maid: overdue since 15 Nov", maid["status"] == "overdue" and maid["due_in_days"] == -8, maid)
check("maid: says so plainly", maid["insight"] == "You usually pay by 15 Nov. That was 8 days ago.", maid["insight"])
check("overdue first in the list", res["threads"][0]["name"] == "Lakshmi", [t["name"] for t in res["threads"]][:3])
check("due count", res["due_count"] >= 1, res["due_count"])

check("electricity: monthly around the 20th", elec["rhythm"]["label"] == "Monthly, around the 20th", elec["rhythm"])
check("electricity: flags the higher bill", any("₹2,400" in i and "more than your usual" in i for i in elec["insights"]), elec["insights"])
check("electricity: category kept", elec["category"] == "utilities")

water = by["Water can"]
check("water: weekly, usually Saturday", water["rhythm"]["label"] == "Weekly, usually Saturday", water["rhythm"])
check("water: next Saturday 28 Nov", water["next_due"] == "2026-11-28", water["next_due"])

groc = by["FRESH MART"]
check("groceries: every 2 days", groc["rhythm"]["label"] == "Every 2 days or so", groc["rhythm"])
check("groceries: month so far + per visit", any(i.startswith("₹") and "this month so far" in i for i in groc["insights"]), groc["insights"])
check("groceries: has UPI ID for one-tap pay", groc["vpa"] == GROCER)

can = by["Office Canteen"]
check("canteen: almost every day (weekends skipped)", can["rhythm"]["label"] == "Almost every day", can["rhythm"])
check("canteen: no due date for daily spends", can["next_due"] is None and can["status"] is None)
check("canteen: compares with last month", any("13% more than at this point last month" in i for i in can["insights"]), can["insights"])
check("canteen: month total", can["month_total"] == 120 * 16, can["month_total"])

check("other users' payments not mixed in", "Stranger" not in by)

# --- detail
t = T.get_thread(cur, uid, rent["key"], today=TODAY)
check("detail: 6 months of totals, oldest first", [m["label"] for m in t["months"]] == ["Jun", "Jul", "Aug", "Sep", "Oct", "Nov"]
      and t["months"][-1]["total"] == 18000, t["months"])
check("detail: payments newest first, marks which went through Pay",
      t["payments"][0]["at"].startswith("2026-11-05") and t["payments"][0]["via_pay"] is True and t["payments"][-1]["via_pay"] is False,
      t["payments"][:1])
check("unknown thread is None", T.get_thread(cur, uid, "name:nobody", today=TODAY) is None)

# --- endpoints
r = me.get("/pay/threads")
check("GET /pay/threads", r.status_code == 200 and r.get_json()["threads"], r.status_code)
r = me.get("/pay/thread", query_string={"key": rent["key"]})
check("GET /pay/thread", r.status_code == 200 and r.get_json()["name"] == "Landlord (Sharma ji)", r.status_code)
check("bad key refused", me.get("/pay/thread", query_string={"key": "x"}).status_code == 400)
check("another user can't open my thread", other.get("/pay/thread", query_string={"key": rent["key"]}).status_code == 404)
check("needs login", app.app.test_client().get("/pay/threads").status_code == 401)
check("empty account: no threads, no error", app.app.test_client().get("/pay/threads").status_code == 401
      and person("thr3")[0].get("/pay/threads").get_json()["threads"] == [])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
