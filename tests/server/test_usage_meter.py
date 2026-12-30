"""Usage meter: transcription seconds (Groq and the Deepgram fallback), AI
tokens, call minutes, who each row is charged to, the cost estimates, the
buffer surviving a database outage, the plan hours check (only when
BILLING_ENFORCE is on) and the dashboard's usage report. Model and speech
providers are mocked; needs the local database."""
import os, sys, uuid
sys.path.insert(0, os.getcwd())
os.environ.update(CORPORATE_JOBS="false", COSTLENS_SDK="false", PYTHONIOENCODING="utf-8",
                  ADMIN_USERNAME="opsadmin", ADMIN_PASSWORD="ops-secret-1", BILLING_ENFORCE="false")
import requests
import app  # noqa: E402
import psycopg2.extras
import llm
from billing import costs, entitlements, meter, schema, usage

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
me, uid = person("use"); other, oid = person("use2")
def rows(user, kind=None):
    meter.flush()
    return q("SELECT * FROM billing.usage_events WHERE user_id = %s" + (" AND kind = %s" if kind else "") + " ORDER BY id",
             (user, kind) if kind else (user,))

# ---- cost estimates
os.environ["BILLING_USD_INR"] = "88"
check("Groq: 1 hour = $0.04 = ₹3.52", costs.stt("groq", 3600) == 352.0, costs.stt("groq", 3600))
check("Groq bills at least 10 s", costs.stt("groq", 2) == costs.stt("groq", 10))
check("Deepgram live: 1 hour ≈ ₹30.6", abs(costs.live("deepgram", 3600) - 3062.4) < 0.01, costs.live("deepgram", 3600))
check("NVIDIA: 1M in + 1M out = $0.65", costs.llm("nvidia", "x", 1_000_000, 1_000_000) == 5720.0)
check("unknown model priced by the fallback", costs.llm("other", "m", 1_000_000, 0) == 1760.0)

# ---- speech to text, through the app's real code path
class Resp:
    def __init__(self, status, body): self.status_code, self._b, self.text = status, body, str(body)
    def json(self): return self._b
    def raise_for_status(self):
        if self.status_code >= 400: raise requests.HTTPError(f"{self.status_code}", response=self)
sent = {}
def fake_post(groq_status=200, groq_duration=93.5, dg_duration=61.0):
    def post(url, **kw):
        if "groq.com" in url:
            sent["groq_format"] = kw["data"]["response_format"]
            body = {"text": "hello"}
            if groq_duration: body["duration"] = groq_duration
            return Resp(groq_status, body if groq_status == 200 else {"error": "bad file"})
        return Resp(200, {"metadata": {"duration": dg_duration}, "results": {"utterances": [{"speaker": 0, "transcript": "hi", "start": 0, "end": 1}]}})
    return post
os.environ.update(USE_GROQ_STT="true", GROQ_API_KEY="g", DEEPGRAM_API_KEY="d")
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 80_000
real_post = requests.post
try:
    requests.post = fake_post()
    with meter.acting_as(uid):
        app.transcribe_audio_bytes(M4A, "audio/mp4")
    r = rows(uid, "stt_seconds")
    check("Groq asked for the duration", sent.get("groq_format") == "verbose_json")
    check("transcription recorded: seconds, provider, cost", len(r) == 1 and float(r[0]["qty"]) == 93.5 and r[0]["provider"] == "groq"
          and abs(float(r[0]["cost_paise"]) - costs.stt("groq", 93.5)) < 0.001, r)
    requests.post = fake_post(groq_status=400)
    with meter.acting_as(uid):
        app.transcribe_audio_bytes(M4A, "audio/mp4")
    r = rows(uid, "stt_seconds")
    check("Groq refused -> Deepgram charged, not Groq", len(r) == 2 and r[1]["provider"] == "deepgram" and float(r[1]["qty"]) == 61.0, r)
    requests.post = fake_post(groq_duration=None)
    with meter.acting_as(uid):
        app.transcribe_audio_bytes(M4A, "audio/mp4")
    r = rows(uid, "stt_seconds")
    check("no duration: estimated from size and marked", len(r) == 3 and r[2]["detail"] == {"estimated": True}
          and abs(float(r[2]["qty"]) - len(M4A) / 8000) < 0.01, r[-1])
    # through a request: charged to the signed-in person, no acting_as needed
    requests.post = fake_post(groq_duration=12.0)
    resp = other.post("/transcribe", data={"audio": (__import__("io").BytesIO(M4A), "a.m4a", "audio/mp4")}, content_type="multipart/form-data")
    check("request upload charged to the signed-in person", resp.status_code == 200 and len(rows(oid, "stt_seconds")) == 1, resp.status_code)
finally:
    requests.post = real_post

# ---- AI tokens, via the llm package's hook
def fake_llm(url, **kw):
    return Resp(200, {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 14000, "completion_tokens": 300}})
os.environ.setdefault("NVIDIA_API_KEY", "n")
with meter.acting_as(uid):
    llm.text([{"role": "user", "content": "hi"}], post=fake_llm)
r = rows(uid, "llm_tokens")
prov = llm.last_provider()
check("AI call recorded with tokens in/out and job", len(r) == 1 and int(float(r[0]["qty"])) == 14300
      and r[0]["detail"]["in"] == 14000 and r[0]["detail"]["out"] == 300 and r[0]["detail"]["job"] == "chat", r)
check("AI cost from the provider's price", abs(float(r[0]["cost_paise"]) - costs.llm(prov, r[0]["detail"]["model"], 14000, 300)) < 0.001)
def fake_llm_nousage(url, **kw):
    return Resp(200, {"choices": [{"message": {"content": "ok"}}]})
with meter.acting_as(uid):
    llm.text([{"role": "user", "content": "hi"}], post=fake_llm_nousage)
check("a response without token counts records nothing", len(rows(uid, "llm_tokens")) == 1)
before = q("SELECT count(*) AS n FROM billing.usage_events WHERE user_id IS NULL AND kind = 'llm_tokens'")[0]["n"]
llm.text([{"role": "user", "content": "hi"}], post=fake_llm)  # no person: a background job
meter.flush()
after = q("SELECT count(*) AS n FROM billing.usage_events WHERE user_id IS NULL AND kind = 'llm_tokens'")[0]["n"]
check("background AI use recorded without a person", after == before + 1)
q("DELETE FROM billing.usage_events WHERE id = (SELECT max(id) FROM billing.usage_events WHERE user_id IS NULL AND kind = 'llm_tokens')")

# ---- calls: minutes on hang-up
cid = q("INSERT INTO calls (initiator_user_id, room_name, status) VALUES (%s,%s,'active') RETURNING id", (uid, f"room{tag}"))[0]["id"]
q("INSERT INTO call_participants (call_id, user_id, status, joined_at) VALUES (%s,%s,'joined', now() - interval '5 minutes')", (cid, uid))
q("INSERT INTO call_participants (call_id, user_id, status) VALUES (%s,%s,'invited')", (cid, oid))
check("leave the call", me.post(f"/calls/{cid}/leave").status_code == 200)
r = rows(uid, "call_minutes")
check("call minutes recorded (5)", len(r) == 1 and abs(float(r[0]["qty"]) - 5) < 0.1 and r[0]["provider"] == "livekit", r)
check("never-joined person: nothing recorded", other.post(f"/calls/{cid}/leave").status_code == 200 and not rows(oid, "call_minutes"))

# ---- live Listen (meter call as ws_listen makes it)
meter.live("deepgram", 1800, user_id=uid)
check("live Listen recorded", float(rows(uid, "live_seconds")[0]["qty"]) == 1800)

# ---- the person sees it
d = me.get("/billing/me").get_json()
exp_h = round((93.5 + 61 + len(M4A) / 8000) / 3600, 2)
check("app shows recording hours used", abs(d["usage"]["record_hours"] - exp_h) < 0.011, (d["usage"], exp_h))
check("app shows live Listen hours", d["usage"]["live_hours"] == 0.5)
check("app shows call minutes", abs(d["usage"]["call_minutes"] - 5) < 0.2, d["usage"])

# ---- database down: rows kept, written later
real_get = meter._get_conn
meter._get_conn = lambda: (_ for _ in ()).throw(ConnectionError("db down"))
meter.stt("groq", 30, user_id=oid)
check("write fails: row kept", meter.flush() == 0 and meter.pending() >= 1)
meter._get_conn = real_get
check("written on the next flush", meter.flush() >= 1 and len(rows(oid, "stt_seconds")) == 2)
check("zero and negative amounts ignored", (meter.stt("groq", 0, user_id=oid), meter.pending())[1] == 0)

# ---- plan hours: only when enforced
import billing
def over(u, key):  # as app.py calls it: inside a request
    with app.app.test_request_context():
        return billing.over_limit(u, key)
q("INSERT INTO billing.usage_events (user_id, kind, qty, provider) VALUES (%s,'stt_seconds',4000,'groq')", (oid,))
check("not enforced: never blocks", over(oid, "record_hours_month") is None)
os.environ["BILLING_ENFORCE"] = "true"
entitlements.invalidate()
msg = over(oid, "record_hours_month")
check("enforced: Free's 1 hour used up -> blocked", msg and "1 hour of recording" in msg, msg)
check("enforced: Free has no live Listen", "doesn't include live Listen" in (over(oid, "live_hours_month") or ""))
BIG = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 1_100_000
resp = other.post("/transcribe", data={"audio": (__import__("io").BytesIO(BIG), "a.m4a", "audio/mp4")}, content_type="multipart/form-data")
check("long upload over the limit: 402 with upgrade link", resp.status_code == 402 and resp.get_json()["upgrade"] == "/pricing", resp.status_code)
try:
    requests.post = fake_post(groq_duration=5.0)
    small = other.post("/transcribe", data={"audio": (__import__("io").BytesIO(M4A), "a.m4a", "audio/mp4")}, content_type="multipart/form-data")
finally:
    requests.post = real_post
check("short voice note still allowed", small.status_code == 200, small.status_code)
check("under the limit: allowed", over(uid, "record_hours_month") is None)
os.environ["BILLING_ENFORCE"] = "false"
entitlements.invalidate()

# ---- dashboard report
admin = app.app.test_client()
admin.post("/admin/login", data={"username": "opsadmin", "password": "ops-secret-1"})
U = admin.get("/admin/api/pricing/usage").get_json()
top = {t["user_id"]: t for t in U["top_users"]}
check("dashboard: usage report loads", "by_service" in U and U["total_cost"] > 0, U.get("total_cost"))
check("dashboard: heaviest users include ours with breakdown", uid in top and {"stt_seconds", "llm_tokens", "call_minutes", "live_seconds"} <= set(top[uid]["by_kind"]), top.get(uid))
check("dashboard: cost per plan", any(p["plan"] == "free" and p["people"] >= 2 for p in U["by_plan"]), U["by_plan"])
check("dashboard: unit prices shown", U["unit_prices"]["stt_per_hour"]["groq"] == 3.52)
rep = usage.report(cur)
check("margin: free plan has no revenue", next(p for p in rep["by_plan"] if p["plan"] == "free")["margin_pct"] is None)

# ---- clean up
for u in (uid, oid):
    q("DELETE FROM billing.usage_events WHERE user_id = %s", (u,))
q("DELETE FROM calls WHERE id = %s", (cid,))
for u in (uid, oid):
    q("DELETE FROM users WHERE id = %s", (u,))
app.release_raw_connection(conn)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
