
import os
import re
import io
import math
import json
import base64
import hashlib
import html
import secrets
import tempfile
import threading
import jwt as pyjwt
import time
import smtplib
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from email.utils import formataddr, formatdate, make_msgid
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import Flask, jsonify, render_template, request, g, session, send_from_directory, redirect
from flask_cors import CORS
from flask_sock import Sock
import requests
import websocket as ws_client  # websocket-client package
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
import psycopg2
import psycopg2.extras
import psycopg2.pool
import redis
from rq import Queue
import livekit.api as livekit_api
import firebase_admin
from firebase_admin import credentials as firebase_credentials, messaging as firebase_messaging

# Admin ops dashboard, job tracking, stale-job alerting -- a fully separate
# package (ops/) with its own DB pool, templates, and auth, specifically so
# future ops changes never require touching this file. See ops/__init__.py.
from ops import db as ops_db
from ops import job_control as ops_job_control
from ops.actions import register_nudge_runner
from ops.alerts import ops_alert_worker
import chat_followup
import chat_summary
import mail_sent_box
import legal
import llm
from billing import meter as _billing_meter  # usage meter: transcription, Listen, calls (billing/meter.py)
import storage as storage_module
from ops.dashboard import admin_bp
from ops.scheduler import custom_job_scheduler
from ops.tracking import record_fcm_send, record_heartbeat, record_completed_run as _ops_record_completed_run
from ops.actions import register_runner as _ops_register_runner
from ops import checks as ops_checks
from ops import tasks as ops_tasks
from ops import notify as ops_notify
from ops import remediations as ops_remediations
from ops.probe import ops_probe_worker

load_dotenv()

# CostLens usage tracking (costlens_agent/, optional/additive). Previously
# activated via sitecustomize.py at interpreter startup -- that relied on
# our sitecustomize.py winning an import race against the OS's own
# /usr/lib/python3.X/sitecustomize.py (shipped by Ubuntu for apport crash
# reporting), which sits earlier on sys.path and silently wins every time,
# so tracking never actually activated in production despite everything
# else being configured correctly. Forcing our copy to win (via PYTHONPATH)
# was tried and reverted: it made costlens_agent's `import httpx` (-> ssl)
# run before gunicorn's gevent worker calls monkey.patch_all(), which left
# gevent's SSL monkey-patching incomplete and caused real RecursionErrors
# in production. Calling install() here instead is safe: app.py is only
# ever imported *after* the gevent worker has already monkey-patched, so
# there's no ordering conflict, and this must run before db_pool below is
# created (its own psycopg2.connect calls need to already be patched).
try:
    from costlens_agent import install as _install_costlens_tracking
    _install_costlens_tracking()
except Exception:
    pass  # never affects app startup, tracking is best-effort

# Set by worker.py (before importing this module) so the RQ worker process
# doesn't also start the email-reminder thread or the notify pub/sub
# listener -- both are meant to run exactly once per deployment, in the
# actual web process, not duplicated in every process that happens to
# import app.py. Defaults to "web" so the existing Flask-serving paths
# (gunicorn import, or `python app.py` directly) are unaffected.
IS_WEB_ROLE = os.getenv("SPEECH2TEXT_ROLE", "web") == "web"


def _spawn_background(fn, *args, **kwargs):
    """Fire-and-forget background work (EI extraction, reminder extraction,
    FCM push, etc.) -- uses gevent's own spawn under gunicorn's gevent
    worker instead of threading.Thread(daemon=True).start(). Confirmed live:
    a plain daemon thread started that way was not reliably completing in
    production (an EI extraction call that worked perfectly when invoked
    directly produced nothing when fired this way from a real /chat/global
    request) -- gevent.spawn is the documented, correct way to schedule
    background work under a gevent worker, rather than relying on
    monkey-patched threading's less-well-defined scheduling guarantees for a
    daemon thread specifically. Only takes that path when threading is
    actually monkey-patched (i.e. really running under gunicorn's gevent
    worker) -- otherwise (local `python app.py`/the Flask dev server) falls
    back to a plain daemon thread, since a spawned-but-never-driven greenlet
    would silently never run at all without an active gevent hub looping.
    Accepts kwargs too (send_fcm_to_user's callers mostly pass title=/body=/
    data= by keyword)."""
    try:
        import gevent.monkey
        if gevent.monkey.is_module_patched("threading"):
            import gevent
            gevent.spawn(fn, *args, **kwargs)
            return
    except ImportError:
        pass
    threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True).start()


app = Flask(__name__)
sock = Sock(app)
# Set a real, stable secret in your .env for anything beyond local POC use:
# FLASK_SECRET_KEY=<a long random string>
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
app.register_blueprint(admin_bp)

# Only needed for the Vite dev server (a different origin/port than Flask);
# the production build is served by Flask itself below, so it's same-origin
# there and CORS never comes into play.
CORS(app, supports_credentials=True, origins=os.getenv("CORS_ORIGINS", "http://localhost:5173").split(","))


# The one touch point CostLens' per-endpoint attribution needs in this file
# -- everything else (which feature a call belongs to, propagating this into
# background threads) lives inside costlens_agent itself. Route PATTERN
# (e.g. "/friends/<int:friend_id>/messages"), not the resolved path with
# real IDs, to keep cardinality bounded. A no-op when COSTLENS_SDK isn't
# enabled (set_current_route just writes a contextvar nothing reads).
@app.before_request
def _costlens_set_route():
    try:
        from costlens_agent import set_current_route
        set_current_route(request.url_rule.rule if request.url_rule else request.path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Database helpers (Postgres via psycopg2)
#
# Schema itself lives in schema.sql / setup_postgres.py -- run that once
# before starting the app. This file only ever reads/writes; it doesn't
# create tables at runtime the way the old SQLite version did.
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Add it to .env, e.g.:\n"
        "  DATABASE_URL=postgresql://postgres:yourpassword@localhost:5432/speech2text\n"
        "Then run: python setup_postgres.py"
    )

# A pool, not one connection per request -- concurrent users, the email
# worker, and every open live-listening session all want a connection at
# the same time. minconn kept warm, maxconn caps how many Postgres will
# ever be asked to hand out at once.
db_pool = psycopg2.pool.ThreadedConnectionPool(minconn=2, maxconn=100, dsn=DATABASE_URL)


def get_raw_connection():
    """A connection from the pool for use outside a Flask request context
    (background threads: the email worker, live-listening sessions,
    background analysis). Caller is responsible for returning it via
    release_raw_connection() when done -- these are pooled, not opened
    fresh each time like the old sqlite3.connect(DB_PATH) calls were."""
    return db_pool.getconn()


def release_raw_connection(conn):
    db_pool.putconn(conn)


def get_db():
    if "db" not in g:
        g.db = db_pool.getconn()
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        if exception is not None:
            db.rollback()
        db_pool.putconn(db)


# ---------------------------------------------------------------------------
# Redis (cache-aside reads + /ws/notify durability/pub-sub)
#
# Unlike Postgres, Redis is never load-bearing -- Postgres stays the source
# of truth for everything, Redis only ever makes reads faster and
# notifications more durable. Every call below swallows connection errors
# and falls back to "as if there were no cache" (hit Postgres directly, or
# for /ws/notify, behave like the old in-process-only delivery), so a dead
# Redis degrades performance, not correctness.
# ---------------------------------------------------------------------------

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
# protocol=2 (RESP2) rather than the client default -- keeps this working
# against older Redis builds (e.g. the Windows ports, based on Redis 5.x)
# that predate RESP3's HELLO handshake, while still working fine against
# any modern Redis server too.
redis_client = redis.from_url(
    REDIS_URL, decode_responses=True, protocol=2, socket_connect_timeout=1, socket_timeout=1
)
# Separate client for the pub/sub listener below -- it holds one connection
# blocked in .listen() waiting for the next message, which can legitimately
# take longer than 1s of idle time. Reusing redis_client's short
# socket_timeout there made every quiet second look like a dropped
# connection (logged as a TimeoutError, retried every 5s forever) instead
# of actually indicating Redis was unreachable.
redis_pubsub_client = redis.from_url(
    REDIS_URL, decode_responses=True, protocol=2, socket_connect_timeout=1, socket_timeout=None
)
# Separate client for RQ (queue + worker) -- RQ makes many more round-trips
# per operation than a single cache GET/SET (worker registration, job
# bookkeeping, heartbeats), and redis_client's 1s timeout -- tuned for
# "fail fast and fall back to Postgres" cache reads -- was too tight for
# that over a slightly-higher-latency connection (e.g. Redis running under
# WSL rather than natively on the same host), causing spurious
# TimeoutErrors. RQ has no equivalent graceful-degradation path, so this
# client gets a more forgiving timeout instead.
rq_redis_client = redis.from_url(
    # decode_responses must stay off: RQ stores each job as pickled bytes, and a
    # decoding client makes the worker fail on the first job it reads.
    REDIS_URL, decode_responses=False, protocol=2, socket_connect_timeout=5, socket_timeout=10
)

# Call-recording processing queue (Deepgram transcription + conversation
# creation + titling/analysis) -- see process_own_call_recording_job below.
# A separate `python worker.py` process (SimpleWorker, no fork -- Windows
# doesn't have os.fork) consumes this; if Redis is unreachable, callers fall
# back to running the job function inline instead of failing outright.
call_queue = Queue("calls", connection=rq_redis_client)


def cache_get_json(key):
    try:
        val = redis_client.get(key)
    except redis.RedisError as e:
        print(f"[redis] GET {key} failed: {e!r}")
        return None
    if val is None:
        return None
    try:
        return json.loads(val)
    except ValueError:
        return None


def cache_set_json(key, value, ttl=None):
    try:
        redis_client.set(key, json.dumps(value), ex=ttl)
    except redis.RedisError as e:
        print(f"[redis] SET {key} failed: {e!r}")


def cache_delete(*keys):
    if not keys:
        return
    try:
        redis_client.delete(*keys)
    except redis.RedisError as e:
        print(f"[redis] DELETE {keys} failed: {e!r}")


EI_RECENT_STATEMENTS_TTL = 86400  # 24 hours -- covers the gap until the
# twice-daily/once-daily scheduled batch has definitely had a chance to run
# and write the permanent fact, not just the much-faster real-time trigger.


def remember_ei_recent_statement(user_id, text):
    """A cheap, LLM-free bridge for the EI feedback loop: the background
    fact-extraction thread (ei_adapter.trigger_chat_feedback_extraction)
    can take several seconds and only ever updates the ONE conversation
    thread it ran for; a correction typed in /chat wouldn't be visible to
    a follow-up asked in /chat/global (a different message history) until
    that background write lands. This caches the user's own raw statement,
    keyed by user_id (not conversation_id), so ANY chat surface for that
    user can see it immediately -- no extraction LLM call needed for that,
    since ei_adapter.py just hands the raw text to the reasoning call and
    lets it read the statement directly, same as it already does with the
    current turn's own message. Purely additive: Redis being unreachable
    just means this cache is empty, never an error."""
    if not (text or "").strip():
        return
    try:
        from emotional_intelligence.ei_adapter import is_closing_acknowledgment
        if is_closing_acknowledgment(text):
            return  # "ok"/"cool"/"thanks" etc. -- nothing worth remembering
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
    key = f"ei_recent_statements:{user_id}"
    existing = cache_get_json(key) or []
    existing.append(text.strip())
    cache_set_json(key, existing[-10:], ttl=EI_RECENT_STATEMENTS_TTL)


def get_ei_recent_statements(user_id):
    return cache_get_json(f"ei_recent_statements:{user_id}") or []


def dict_cursor(conn):
    """RealDictCursor gives dict-style row access (row['email']), the
    equivalent of sqlite3.Row from the old version."""
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def verify_db_connection():
    """Fails fast and clearly at startup if Postgres isn't reachable or the
    schema hasn't been applied yet, rather than surfacing a confusing error
    on the first request."""
    try:
        conn = db_pool.getconn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
            tables = {row[0] for row in cur.fetchall()}
            cur.close()
            required = {"users", "conversations", "tasks", "personality_notes", "mood_logs", "friendships", "chat_messages", "speaker_profiles"}
            missing = required - tables
            if missing:
                raise RuntimeError(
                    f"Connected to Postgres, but missing tables: {missing}. "
                    "Run: python setup_postgres.py"
                )
            print(f"[db] Connected to Postgres. Tables present: {sorted(tables)}")
        finally:
            db_pool.putconn(conn)
    except psycopg2.OperationalError as e:
        raise RuntimeError(
            f"Could not connect to Postgres using DATABASE_URL: {e}\n"
            "Check that Postgres is running and DATABASE_URL in .env is correct."
        )


def serialize_row(row):
    """psycopg2 returns native datetime objects for TIMESTAMPTZ columns --
    convert them to ISO strings before jsonify, since the frontend expects
    strings it can pass straight to `new Date(...)` (same as when these
    were stored as ISO text under SQLite)."""
    result = dict(row)
    for key, value in result.items():
        if isinstance(value, datetime):
            result[key] = value.isoformat()
    return result


# ---------------------------------------------------------------------------
# Personalisation modes
#
# One mode per user, stored on users.personalization. It steers both the
# background/analyze LLM prompt (build_analysis_prompt) and the chat system
# prompt (build_chat_system_prompt) toward the kind of tasks/observations
# that mode cares about, without touching the underlying extraction pipeline.
# ---------------------------------------------------------------------------

DEFAULT_PERSONALIZATION = "personal"
PERSONALIZATION_MODES = {"personal", "office", "study"}

PERSONALIZATION_GUIDANCE = {
    "personal": (
        "Personal-use mode: treat tasks as personal to-dos or promises made to "
        "friends/family, and speaker notes as relationship and communication-style "
        "observations."
    ),
    "office": (
        "Office-use mode: treat tasks as work action items -- favor clear owners "
        "and deadlines -- and speaker notes as workplace collaboration behavior "
        "(e.g. decisiveness, follow-through, meeting conduct)."
    ),
    "study": (
        "Study-use mode: treat tasks as study to-dos (topics to review, "
        "assignments, exam prep with deadlines), and speaker notes as learning "
        "behavior (concepts struggled with, questions asked, study habits "
        "mentioned)."
    ),
}


def normalize_personalization(value):
    return value if value in PERSONALIZATION_MODES else DEFAULT_PERSONALIZATION


def get_user_personalization(cur, user_id):
    """Returns the user's current mode as stored -- a built-in one OR a
    custom category -- NOT run through normalize_personalization(), so a
    custom category correctly flows through to new conversations' category
    tagging (e.g. /ws/listen) instead of being coerced back to 'personal'.
    Callers that need LLM guidance text still get a safe fallback: both
    build_chat_system_prompt and build_analysis_prompt call
    normalize_personalization() themselves before indexing
    PERSONALIZATION_GUIDANCE, so a custom category there just falls back to
    the 'personal' guidance copy rather than erroring."""
    cur.execute("SELECT personalization FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    value = row["personalization"] if row else None
    return value or DEFAULT_PERSONALIZATION


def is_valid_category_for_user(cur, user_id, value):
    """A category is either one of the 3 built-in personalization modes, or
    one this specific user created (user_categories) -- lets custom
    categories slot into the exact same personalization/category field
    everywhere without touching how it's stored or how LLM guidance for it
    is picked (normalize_personalization already falls back to 'personal'
    guidance for anything outside the built-in 3, custom categories included
    -- that fallback was already there, nothing new needed for it)."""
    if value in PERSONALIZATION_MODES:
        return True
    cur.execute(
        "SELECT 1 FROM user_categories WHERE user_id = %s AND name = %s",
        (user_id, value),
    )
    return cur.fetchone() is not None


# ---------------------------------------------------------------------------
# Persona onboarding -- captured once right after registration, injected as
# a compact one-line summary into the chat/analysis system prompts so the
# LLM can tailor tone/relevance to the person, not just the personalization
# mode. Option lists are validated app-side, same convention as
# PERSONALIZATION_MODES/category.
# ---------------------------------------------------------------------------

GENDER_OPTIONS = ["Male", "Female", "Non-binary", "Prefer not to say"]
LANGUAGE_OPTIONS = ["English", "Hindi"]
HOBBY_OPTIONS = ["Reading", "Sports & Fitness", "Music", "Gaming", "Travel", "Cooking", "Art & Design"]
INTEREST_OPTIONS = [
    "Technology", "Finance & Business", "Health & Wellness", "Arts & Culture",
    "Sports", "Politics & Current Affairs", "Science",
]


def get_user_persona(cur, user_id):
    cur.execute("SELECT * FROM user_personas WHERE user_id = %s", (user_id,))
    return cur.fetchone()


def build_persona_context(persona):
    """One compact line, not a paragraph -- this gets appended to every
    chat/analysis system prompt, so cost scales with how much we put here."""
    if not persona:
        return ""
    bits = []
    if persona.get("age"):
        bits.append(f"age {persona['age']}")
    if persona.get("gender"):
        bits.append(persona["gender"])
    if persona.get("occupation"):
        bits.append(persona["occupation"])
    if persona.get("language_preference"):
        bits.append(f"prefers {persona['language_preference']}")
    if persona.get("hobbies"):
        bits.append("hobbies: " + ", ".join(persona["hobbies"]))
    if persona.get("interests"):
        bits.append("interests: " + ", ".join(persona["interests"]))
    if persona.get("primary_goal"):
        bits.append(f"goal: {persona['primary_goal']}")
    if not bits:
        return ""
    return "User persona (tailor tone/relevance only, never invent facts from it): " + "; ".join(bits) + "."


# ---------------------------------------------------------------------------
# Friends (mood monitoring)
#
# Each user has a short numeric friend_code; entering someone else's code
# adds both directions of the friendship immediately (no pending/accept
# step, matching how a code is typically shared -- if you have it, you were
# meant to have it). Friendship is required before a user's mood_logs can
# be read by anyone else.
# ---------------------------------------------------------------------------

FRIEND_CODE_LENGTH = 6

# A friend's mood is shown as a single compiled emoji, not a raw log list --
# "compiled every 2 hours" means the displayed value is the dominant mood
# across whichever 2-hour clock-aligned window (00-02, 02-04, ... 22-24) has
# the most recent data, recomputed on read rather than via a scheduled job
# (there's no cron/scheduler in this app, and a read-time aggregate over an
# already-indexed range is cheap enough not to need one).
MOOD_EMOJI = {
    "happy": "ðŸ˜Š", "stressed": "ðŸ˜°", "calm": "ðŸ˜Œ", "frustrated": "ðŸ˜¤",
    "excited": "ðŸ¤©", "neutral": "ðŸ˜", "sad": "ðŸ˜¢", "anxious": "ðŸ˜Ÿ",
}
DEFAULT_MOOD_EMOJI = "ðŸ™‚"
MOOD_BUCKET_HOURS = 2


def mood_bucket_bounds(at=None):
    now_local = (at or datetime.now()).astimezone()
    start = now_local.replace(minute=0, second=0, microsecond=0)
    start = start.replace(hour=(start.hour // MOOD_BUCKET_HOURS) * MOOD_BUCKET_HOURS)
    return start, start + timedelta(hours=MOOD_BUCKET_HOURS)


def compute_compiled_mood(cur, user_id, bucket_start, bucket_end):
    """Dominant mood_label in [bucket_start, bucket_end) for user_id, by
    total confidence-weighted score (falls back to count on a tie/NULL
    scores). None if nothing was logged in that window."""
    cur.execute(
        "SELECT mood_label, COALESCE(SUM(mood_score), 0) AS weight, COUNT(*) AS n FROM mood_logs "
        "WHERE user_id = %s AND created_at >= %s AND created_at < %s "
        "GROUP BY mood_label ORDER BY weight DESC, n DESC LIMIT 1",
        (user_id, bucket_start, bucket_end),
    )
    row = cur.fetchone()
    if not row:
        return None
    label = row["mood_label"]
    return {"mood_label": label, "emoji": MOOD_EMOJI.get((label or "").lower(), DEFAULT_MOOD_EMOJI)}


def _normalize_category(category):
    """'food', 'Food', 'FOOD' all collapse to one bucket -- otherwise
    compute_monthly_spending_summary's GROUP BY treats them as distinct
    categories and silently fragments the spending totals. The LLM still
    decides what the category IS (no fixed taxonomy); this only makes
    repeated mentions of the same word aggregate together. Capitalize()
    rather than title() so a multi-word category ('food delivery') reads
    naturally ('Food delivery') instead of ('Food Delivery')."""
    if not category:
        return None
    return category.strip().capitalize() or None


# A small known set for UPI apps specifically -- there are only so many of
# them, and their real names don't follow simple capitalize() rules
# ("GPay", not "Gpay"; "PhonePe", not "Phonepe"). Keyed on a lowercased,
# space-stripped form so "Google Pay", "GPay", and "google pay" all land on
# the one canonical label. Also covers the generic (bank-less) rail names
# for non-UPI payments -- "credit card"/"creditcard" both land on "Credit
# Card" the same way. Unlike category, the fallback for anything NOT in
# this map is the model's OWN capitalization, not .title() -- a credit
# card receipt's payment_method is typically "<Bank> Credit Card" (e.g.
# "HDFC Credit Card"), and .title() would mangle the bank's own acronym
# (HDFC -> Hdfc), undoing a reading the model already got right.
_PAYMENT_METHOD_CANONICAL = {
    "googlepay": "Google Pay", "gpay": "Google Pay",
    "phonepe": "PhonePe",
    "paytm": "Paytm",
    "amazonpay": "Amazon Pay",
    "bhim": "BHIM",
    "cred": "CRED",
    "whatsapppay": "WhatsApp Pay",
    "mobikwik": "MobiKwik",
    "creditcard": "Credit Card",
    "debitcard": "Debit Card",
    "netbanking": "Net Banking",
    "banktransfer": "Bank Transfer",
    "upi": "UPI",
}


def _normalize_payment_method(payment_method):
    if not payment_method:
        return None
    stripped = payment_method.strip()
    if not stripped:
        return None
    key = re.sub(r"[^a-z0-9]", "", stripped.lower())
    return _PAYMENT_METHOD_CANONICAL.get(key, stripped)


def compute_monthly_spending_summary(cur, user_id, start, end):
    """Category-level spending totals for user_id in [start, end), computed
    on read same as compute_compiled_mood above (no cron needed for a
    GROUP BY this cheap). Returns a list of {category, total, count} rows,
    highest-spend first; empty list if nothing logged in that window."""
    cur.execute(
        "SELECT COALESCE(category, 'Uncategorized') AS category, SUM(amount) AS total, COUNT(*) AS n "
        "FROM transactions WHERE user_id = %s AND created_at >= %s AND created_at < %s "
        "GROUP BY COALESCE(category, 'Uncategorized') ORDER BY total DESC",
        (user_id, start, end),
    )
    return [{"category": r["category"], "total": float(r["total"]), "count": r["n"]} for r in cur.fetchall()]


def compute_monthly_payment_method_summary(cur, user_id, start, end):
    """Same shape as compute_monthly_spending_summary, grouped by
    payment_method instead -- a separate dimension (which UPI app a payment
    went through) from category (what it was for), see transactions table's
    own comment in schema.sql."""
    cur.execute(
        "SELECT COALESCE(payment_method, 'Unknown') AS payment_method, SUM(amount) AS total, COUNT(*) AS n "
        "FROM transactions WHERE user_id = %s AND created_at >= %s AND created_at < %s "
        "GROUP BY COALESCE(payment_method, 'Unknown') ORDER BY total DESC",
        (user_id, start, end),
    )
    return [{"payment_method": r["payment_method"], "total": float(r["total"]), "count": r["n"]} for r in cur.fetchall()]


def _payment_method_names(name):
    """Every spelling a payment app is stored under: what was asked
    ("GPay") plus the canonical label receipts are saved with ("Google
    Pay", see _normalize_payment_method)."""
    names = {name.strip().lower()}
    canonical = _normalize_payment_method(name)
    if canonical:
        names.add(canonical.lower())
    return sorted(n for n in names if n)


def query_transactions(cur, user_id, start, end, keywords=None, category=None, limit=50, payment_method=None):
    """Logged expenses in [start, end), optionally narrowed to ones whose
    item/payee/category/payment app matches ANY keyword (case-insensitive
    substring), an exact category, and/or a payment app ("GPay" also finds
    "Google Pay"). Returns (rows newest-first capped at limit, total,
    count, by_category) -- totals cover every match, not just the rows
    returned."""
    where, params = ["user_id = %s", "created_at >= %s", "created_at < %s"], [user_id, start, end]
    words = [w.strip() for w in (keywords or []) if isinstance(w, str) and w.strip()][:15]
    if words:
        # Payment app too: confirmed live that "how much through GPay?" was
        # answered Rs 0 -- the model searched keywords=['GPay'], which only
        # ever looked at item/payee/category.
        # A multi-word keyword ("Gopal Pan Shop") matches when every word
        # appears somewhere in item/payee/category, not only as that exact
        # phrase -- so "GOPAL PAN SHOP UPI" or payee "Gopal" + item "pan" count.
        text = "(COALESCE(item,'') || ' ' || COALESCE(payee,'') || ' ' || COALESCE(category,''))"
        clauses = []
        for w in words:
            parts = w.split()
            clauses.append("(" + " AND ".join([f"{text} ILIKE %s"] * len(parts))
                           + " OR lower(COALESCE(payment_method,'')) = ANY(%s))")
            params += [f"%{p}%" for p in parts] + [_payment_method_names(w)]
        where.append("(" + " OR ".join(clauses) + ")")
    if category:
        where.append("lower(category) = lower(%s)")
        params.append(category.strip())
    if isinstance(payment_method, str) and payment_method.strip():
        where.append("lower(COALESCE(payment_method,'')) = ANY(%s)")
        params.append(_payment_method_names(payment_method))
    clause = " AND ".join(where)
    cur.execute(f"SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS n FROM transactions WHERE {clause}", params)
    agg = cur.fetchone()
    cur.execute(
        f"SELECT COALESCE(category, 'Uncategorized') AS category, SUM(amount) AS total, COUNT(*) AS n "
        f"FROM transactions WHERE {clause} GROUP BY 1 ORDER BY total DESC LIMIT 12", params)
    by_category = [{"category": r["category"], "total": float(r["total"]), "count": r["n"]} for r in cur.fetchall()]
    cur.execute(
        f"SELECT item, payee, category, payment_method, amount, created_at FROM transactions WHERE {clause} "
        f"ORDER BY created_at DESC LIMIT %s", params + [limit])
    return [dict(r) for r in cur.fetchall()], float(agg["total"]), agg["n"], by_category


def compute_recent_transactions(cur, user_id, start, end, limit=25):
    """Individual transactions (not aggregated), newest first -- the
    category/payment-method summaries above answer "where am I spending
    the most", but have nothing to offer a request like "send today's
    purchases to a friend", which needs to name WHAT was actually bought.
    Confirmed missing live: composing that message from the category
    summary alone produced "Blinkit purchase: Rs 1,317" instead of naming
    the item, since a SUM-by-category row has no item field at all."""
    cur.execute(
        "SELECT item, payee, category, payment_method, amount, created_at FROM transactions "
        "WHERE user_id = %s AND created_at >= %s AND created_at < %s "
        "ORDER BY created_at DESC LIMIT %s",
        (user_id, start, end, limit),
    )
    return [dict(r) for r in cur.fetchall()]


# Adaptive home-screen motion (see ADAPTIVE_HOME_ANIMATION_PLAN.md) --
# collapses the 8 raw mood_label values into the 4 coarse buckets the
# Flutter client's MotionProfile table actually branches on. A label this
# map doesn't recognize (future new label, typo) intentionally falls
# through to None rather than guessing -- the home screen's default motion
# is always a safe fallback, never a wrong guess dressed up as a real one.
_MOOD_BUCKET_MAP = {
    "happy": "positive", "excited": "positive", "calm": "positive",
    "neutral": "neutral",
    "sad": "low",
    "stressed": "stressed", "anxious": "stressed", "frustrated": "stressed",
}


def mood_label_to_bucket(label):
    return _MOOD_BUCKET_MAP.get((label or "").lower())


def notify_friends_of_mood_update(user_id, mood_label, friend_ids):
    """Pushed once per 2-hour compiled window per friend (see the
    is-first-in-bucket check at each call site), not on every single
    conversation, so friends get one check-in ping per window instead of
    being spammed as someone's mood log fills up."""
    if not friend_ids or not mood_label:
        return
    emoji = MOOD_EMOJI.get(mood_label.lower(), DEFAULT_MOOD_EMOJI)
    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        name = row[0] if row else "A friend"
    finally:
        release_raw_connection(conn)
    event = {
        "type": "friend_mood_update", "friend_id": user_id, "friend_name": name,
        "mood_label": mood_label, "emoji": emoji,
    }
    for fid in friend_ids:
        push_notification(fid, event)
        _spawn_background(send_fcm_to_user, fid, title=f"{name} seems {mood_label} {emoji}", body="Tap to check in", data=event)


def generate_unique_friend_code(cur):
    for _ in range(20):
        code = f"{secrets.randbelow(10 ** FRIEND_CODE_LENGTH):0{FRIEND_CODE_LENGTH}d}"
        cur.execute("SELECT 1 FROM users WHERE friend_code = %s", (code,))
        if not cur.fetchone():
            return code
    raise RuntimeError("Could not generate a unique friend code")


def get_or_create_friend_code(db, cur, user_id):
    cur.execute("SELECT friend_code FROM users WHERE id = %s", (user_id,))
    code = cur.fetchone()["friend_code"]
    if code:
        return code
    code = generate_unique_friend_code(cur)
    cur.execute("UPDATE users SET friend_code = %s WHERE id = %s", (code, user_id))
    db.commit()
    return code


# ---------------------------------------------------------------------------
# Music vs. speech classification (YAMNet)
#
# YAMNet is a pretrained audio-event classifier (521 AudioSet classes) run
# via TensorFlow Hub. All heavy imports (tensorflow, tensorflow_hub, av) are
# deferred into the functions that use them -- if the dependency isn't
# installed or the model fails to load, this feature silently no-ops
# instead of crashing the listening session.
# ---------------------------------------------------------------------------

_yamnet_model = None
_yamnet_class_names = None
_yamnet_lock = threading.Lock()

# YAMNet's 521 classes are fine-grained ("Ukulele", "Child speech", etc.) --
# grouping them into these two coarse buckets by keyword avoids depending on
# one exact class firing.
MUSIC_CLASS_KEYWORDS = (
    "music", "singing", "musical instrument", "guitar", "piano", "drum",
    "song", "orchestra", "band", "violin", "flute", "trumpet",
)
SPEECH_CLASS_KEYWORDS = (
    "speech", "conversation", "narration", "monologue",
    "child speech", "male speech", "female speech",
)

AUDIO_CLASSIFY_INTERVAL_SECONDS = float(os.getenv("AUDIO_CLASSIFY_INTERVAL_SECONDS", "5"))
AUDIO_CLASSIFY_TAIL_SECONDS = float(os.getenv("AUDIO_CLASSIFY_TAIL_SECONDS", "3"))


def get_yamnet_model():
    """Lazily loads YAMNet once per process. First call downloads the model
    from TensorFlow Hub and caches it locally (TFHUB_CACHE_DIR) for next time."""
    global _yamnet_model, _yamnet_class_names
    if _yamnet_model is None:
        with _yamnet_lock:
            if _yamnet_model is None:
                import csv
                import tensorflow_hub as hub
                print("[audio-classify] Loading YAMNet (first run downloads it, cached after)...")
                _yamnet_model = hub.load("https://tfhub.dev/google/yamnet/1")
                class_map_path = _yamnet_model.class_map_path().numpy().decode("utf-8")
                with open(class_map_path) as f:
                    _yamnet_class_names = [row["display_name"] for row in csv.DictReader(f)]
                print("[audio-classify] YAMNet loaded.")
    return _yamnet_model, _yamnet_class_names


def decode_webm_to_waveform(raw_bytes, target_sr=16000):
    """Decodes accumulated webm/opus bytes (what the browser's MediaRecorder
    produces) into a mono float32 waveform at the sample rate YAMNet expects.
    Uses PyAV, which bundles its own ffmpeg libs -- no separate ffmpeg
    install needed on the host machine."""
    import io
    import av
    import numpy as np

    container = av.open(io.BytesIO(raw_bytes))
    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=target_sr)
    chunks = []
    for frame in container.decode(audio=0):
        frame.pts = None
        for resampled in resampler.resample(frame):
            chunks.append(resampled.to_ndarray())
    container.close()
    if not chunks:
        return None
    audio = np.concatenate(chunks, axis=1).flatten().astype(np.float32) / 32768.0
    return audio, target_sr


def classify_audio(raw_audio_bytes, tail_seconds=AUDIO_CLASSIFY_TAIL_SECONDS):
    """Classifies the trailing N seconds of session audio as 'music',
    'speech', or 'unclear'. Returns None on any failure (missing deps,
    decode error, not enough audio yet) rather than raising."""
    try:
        decoded = decode_webm_to_waveform(raw_audio_bytes)
        if decoded is None:
            return None
        audio, sr = decoded
        tail_samples = int(tail_seconds * sr)
        if len(audio) > tail_samples:
            audio = audio[-tail_samples:]
        if len(audio) < sr * 1.0:  # need at least ~1s for a stable read
            return None

        model, class_names = get_yamnet_model()
        scores, _embeddings, _spectrogram = model(audio)
        mean_scores = scores.numpy().mean(axis=0)
        top_indices = mean_scores.argsort()[-5:][::-1]
        top_labels = [(class_names[i], float(mean_scores[i])) for i in top_indices]

        music_score = sum(s for label, s in top_labels if any(k in label.lower() for k in MUSIC_CLASS_KEYWORDS))
        speech_score = sum(s for label, s in top_labels if any(k in label.lower() for k in SPEECH_CLASS_KEYWORDS))

        if music_score > speech_score and music_score > 0.15:
            return "music"
        if speech_score >= music_score and speech_score > 0.1:
            return "speech"
        return "unclear"
    except Exception as e:
        print(f"[audio-classify] Failed (skipping this check): {e!r}")
        return None


def normalize_reminder_at(raw):
    """The LLM resolves relative dates ("Friday") against the server's local
    time but returns a naive string with no timezone. Attach the server's
    local offset and convert to UTC here, once, so every downstream
    consumer -- browser notification comparisons, calendar links, the email
    scheduler -- works off an unambiguous UTC timestamp instead of each
    guessing the timezone independently. Returns a real datetime object --
    psycopg2 adapts that directly into the TIMESTAMPTZ column."""
    if not raw:
        return None
    try:
        naive = datetime.fromisoformat(raw)
    except ValueError:
        return None
    local_tz = datetime.now().astimezone().tzinfo
    aware_local = naive.replace(tzinfo=local_tz)
    return aware_local.astimezone(timezone.utc)


def build_ics(summary, description, start_utc, duration_minutes=30):
    """Minimal RFC 5545 VEVENT. Attaching this to the reminder email lets
    Gmail, Outlook, and Apple Mail all offer to add it directly to whichever
    calendar the person actually uses -- no Google/Microsoft API needed."""
    end_utc = start_utc + timedelta(minutes=duration_minutes)
    fmt = lambda dt: dt.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Throughline//Task Reminder//EN",
        "BEGIN:VEVENT",
        f"UID:{uuid.uuid4()}@throughline",
        f"DTSTAMP:{fmt(datetime.now(timezone.utc))}",
        f"DTSTART:{fmt(start_utc)}",
        f"DTEND:{fmt(end_utc)}",
        f"SUMMARY:{summary}",
        f"DESCRIPTION:{description}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines)


def _smtp_send(to_email, subject, text_body, ics_content=None, from_name=None, reply_to=None, attachments=None):
    """Shared send for send_reminder_email/send_plain_email below, over a
    real hosted mailbox (throughline@zoomxcom.com, Hostinger) rather than a
    personal Gmail account -- Gmail SMTP hit a real account-level Google
    security lock under this app's automated sending pattern (confirmed
    live: wrong both after a browser re-login AND after rotating the App
    Password, so it wasn't fixable from this end). A domain-hosted mailbox
    meant for exactly this doesn't carry that risk. The old Gmail
    credentials stay in .env as GMAIL_SMTP_* in case they're needed again;
    a brief Resend-API-based attempt also came and went (see git history) --
    dropped once a real mailbox was available, since it avoided both
    Gmail's abuse detection AND Resend's sandbox-only-to-self restriction
    without needing separate domain DNS verification.

    Port 465 is implicit TLS (SMTP_SSL) -- 587 would be STARTTLS instead;
    picked automatically so SMTP_PORT alone decides which.

    from_name/reply_to: every email actually goes out from the shared
    mailbox address, so without these the recipient sees no trace of which
    throughline user sent it. from_name sets the From header's display
    name (e.g. "Amit via Throughline <throughline@zoomxcom.com>" -- still
    the same authenticated address, just a recognizable label) and
    reply_to points replies at the sending user's own registered email
    instead of the shared mailbox, so a reply reaches them directly.

    attachments: optional list of {"filename", "content_type", "data"}
    dicts (e.g. a vehicle insurance claim's supporting photos/FIR -- see
    confirm_email_draft) -- attached the same way the .ics branch below
    already does, just generalized from one hardcoded file to a list.

    Returns True/False for the reminder callers; _smtp_send_detailed below
    is the full version (Message-ID, refused recipients, Sent-folder check)."""
    return _smtp_send_detailed(
        to_email, subject, text_body, ics_content=ics_content, from_name=from_name,
        reply_to=reply_to, attachments=attachments,
    )["sent"]


def _smtp_send_detailed(to_email, subject, text_body, ics_content=None, from_name=None, reply_to=None,
                        attachments=None, bcc=None, save_to_sent=False):
    """Sends one email and reports exactly what happened:
    {"sent", "message_id", "error", "sent_box"}.

    sent is True only when the SMTP server accepted the message FOR to_email
    (sendmail's refused-recipients dict is checked, not just "no exception").
    bcc: extra envelope recipients, never shown in any header -- used to give
    the sending user their own copy. save_to_sent: file the message in the
    shared mailbox's Sent folder and confirm it there by Message-ID (see
    mail_sent_box) -- SMTP on its own never keeps a copy anywhere."""
    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))
    smtp_username = os.getenv("SMTP_USERNAME")
    smtp_password = os.getenv("SMTP_PASSWORD")
    result = {"sent": False, "message_id": None, "error": None, "sent_box": None}
    if not all([smtp_host, smtp_username, smtp_password]):
        print("[email] SMTP not configured (SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD) -- skipping")
        result["error"] = "Email sending is not configured on the server"
        return result

    msg = MIMEMultipart()
    msg["From"] = formataddr((f"{from_name} via Throughline", smtp_username)) if from_name else smtp_username
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=smtp_username.partition("@")[2] or None)
    result["message_id"] = msg["Message-ID"]
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.attach(MIMEText(text_body, "plain"))

    if ics_content:
        ics_part = MIMEBase("text", "calendar", method="REQUEST", name="reminder.ics")
        ics_part.set_payload(ics_content)
        encoders.encode_base64(ics_part)
        ics_part.add_header("Content-Disposition", "attachment", filename="reminder.ics")
        msg.attach(ics_part)

    for attachment in (attachments or []):
        main_type, _, sub_type = (attachment.get("content_type") or "application/octet-stream").partition("/")
        part = MIMEBase(main_type or "application", sub_type or "octet-stream")
        part.set_payload(attachment["data"])
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=attachment["filename"])
        msg.attach(part)

    envelope = [to_email] + [b for b in (bcc or []) if b and b.lower() != to_email.lower()]
    raw = msg.as_string()
    try:
        smtp_class = smtplib.SMTP_SSL if smtp_port == 465 else smtplib.SMTP
        with smtp_class(smtp_host, smtp_port, timeout=15) as server:
            if smtp_port != 465:
                server.starttls()
            server.login(smtp_username, smtp_password)
            refused = server.sendmail(smtp_username, envelope, raw) or {}
    except Exception as e:
        print(f"[email] SMTP send to {to_email} failed: {e!r}")
        result["error"] = f"The mail server did not accept the email: {e}"[:300]
        return result
    if to_email in refused:
        result["error"] = f"The mail server refused the recipient {to_email}: {refused[to_email]}"[:300]
        return result
    result["sent"] = True
    if save_to_sent:
        result["sent_box"] = mail_sent_box.save_and_verify(raw.encode("utf-8"), result["message_id"])
    return result


def send_reminder_email(to_email, description, owner, due_date, reminder_at):
    """Sends the reminder with an .ics attachment. POC note: To is the
    user's own registered email, per how this is being tested."""
    # reminder_at comes straight from Postgres as a native datetime object
    # (TIMESTAMPTZ column) -- but tolerate a string too, in case this is
    # ever called from somewhere that hasn't made that switch.
    if isinstance(reminder_at, str):
        try:
            start_utc = datetime.fromisoformat(reminder_at)
        except ValueError:
            return False
    else:
        start_utc = reminder_at

    ics_content = build_ics(
        description,
        f"Owner: {owner or 'unspecified'} | Due: {due_date or 'not specified'}",
        start_utc,
    )
    body = (
        f"This is a reminder for a task extracted from your conversation:\n\n"
        f"{description}\n\nOwner: {owner or 'unspecified'}\nDue: {due_date or 'not specified'}\n\n"
        f"An .ics file is attached -- open it to add this to Google Calendar, Outlook, or Apple Calendar."
    )
    return _smtp_send(to_email, f"Reminder: {description}", body, ics_content=ics_content)


def _ops_is_on_ice(job_name: str) -> bool:
    """Checked at the top of each continuous-loop worker's own tick --
    the dashboard's ice/unice actions set this; a failure here defaults to
    "not iced" so a DB hiccup never silently pauses real work."""
    try:
        conn = ops_db.get_conn()
        try:
            cur = ops_db.dict_cursor(conn)
            return ops_job_control.is_on_ice(cur, conn, job_name)
        finally:
            ops_db.release_conn(conn)
    except Exception as e:
        print(f"[ops] on-ice check for {job_name} failed (proceeding as not iced): {e!r}")
        return False


def email_reminder_worker():
    """Runs continuously in a background thread, independent of any browser
    tab -- this is what makes email reminders work even if the app isn't
    open anywhere, unlike the browser-notification poll."""
    while True:
        if _ops_is_on_ice("email_reminder_worker"):
            time.sleep(60)
            continue
        conn = None
        try:
            conn = get_raw_connection()
            cur = dict_cursor(conn)
            now = datetime.now(timezone.utc)
            _BASE_REMINDER_QUERY = (
                "SELECT tasks.id, tasks.user_id, tasks.description, tasks.owner, tasks.due_date, "
                "tasks.reminder_at, users.email FROM tasks "
                "JOIN users ON tasks.user_id = users.id {extra} "
                "WHERE tasks.reminder_at IS NOT NULL AND tasks.email_sent = FALSE "
                "AND tasks.reminder_at <= %s AND users.email IS NOT NULL AND users.email != '' {filter}"
            )
            try:
                # COALESCE(..., TRUE) treats a user with no nudges.user_settings
                # row (or the setting never touched) as still enabled -- see
                # nudge_engine.get_user_settings's identical default.
                cur.execute(
                    _BASE_REMINDER_QUERY.format(
                        extra="LEFT JOIN nudges.user_settings s ON s.user_id = tasks.user_id",
                        filter="AND COALESCE(s.task_reminder_notifications_enabled, TRUE) = TRUE",
                    ),
                    (now,),
                )
            except Exception:
                # nudges.user_settings may not exist yet (schema not applied on
                # this deployment) -- task reminder emails are core, pre-existing
                # functionality and must never break just because that optional
                # table is missing.
                conn.rollback()
                cur.execute(_BASE_REMINDER_QUERY.format(extra="", filter=""), (now,))
            rows = cur.fetchall()
            for row in rows:
                sent = send_reminder_email(
                    row["email"], row["description"], row["owner"], row["due_date"], row["reminder_at"]
                )
                if sent:
                    cur.execute("UPDATE tasks SET email_sent = TRUE WHERE id = %s", (row["id"],))
                    conn.commit()
                    push_notification(row["user_id"], {
                        "type": "reminder_email_sent", "task_id": row["id"], "description": row["description"],
                    })
                    _spawn_background(send_fcm_to_user,
                        row["user_id"], title="Reminder sent", body=row["description"],
                        data={"type": "reminder_email_sent", "task_id": row["id"]},
                    )
            record_heartbeat(cur, conn, "email_reminder_worker", {"reminders_sent_this_tick": len(rows)})
            cur.close()
        except Exception as e:
            print(f"[email_reminder_worker] error: {e!r}")
            if conn:
                conn.rollback()
        finally:
            if conn:
                release_raw_connection(conn)
        time.sleep(60)


CALL_RING_TIMEOUT_SECONDS = 45


def call_ring_timeout_worker():
    """Runs continuously in a background thread, same pattern as
    email_reminder_worker -- WhatsApp-style: a call nobody answers doesn't
    ring forever. Without this, a call whose invitee never taps
    decline/accept (and whose caller never hangs up either) would stay
    'ringing' in the DB permanently, its incoming-call notification would
    never be told to dismiss, and it would never show up as a clean
    "missed call" in history. After CALL_RING_TIMEOUT_SECONDS: ends the
    call, tells the caller (their "Calling..." screen closes via the same
    call_ended signal leave_call sends), and tells whoever never answered
    both to dismiss their ringing notification (call_ended) and, separately,
    that they missed a call (a visible push, unlike call_ended's silent
    data-only one)."""
    while True:
        if _ops_is_on_ice("call_ring_timeout_worker"):
            time.sleep(10)
            continue
        conn = None
        to_notify = []  # (call_id, initiator_id, caller_name, missed_user_ids)
        try:
            conn = get_raw_connection()
            cur = dict_cursor(conn)
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=CALL_RING_TIMEOUT_SECONDS)
            cur.execute(
                "SELECT id, initiator_user_id FROM calls WHERE status = 'ringing' AND created_at < %s",
                (cutoff,),
            )
            timed_out = cur.fetchall()
            for call in timed_out:
                call_id = call["id"]
                cur.execute(
                    "UPDATE calls SET status = 'ended', ended_at = now() WHERE id = %s AND status = 'ringing'",
                    (call_id,),
                )
                if cur.rowcount == 0:
                    continue  # raced with a decline/join/leave that already ended it -- nothing to do
                cur.execute(
                    "SELECT user_id FROM call_participants WHERE call_id = %s AND status = 'invited'",
                    (call_id,),
                )
                missed_user_ids = [r["user_id"] for r in cur.fetchall()]
                cur.execute("SELECT username FROM users WHERE id = %s", (call["initiator_user_id"],))
                caller_row = cur.fetchone()
                caller_name = caller_row["username"] if caller_row else "Someone"
                to_notify.append((call_id, call["initiator_user_id"], caller_name, missed_user_ids))
            conn.commit()
            record_heartbeat(cur, conn, "call_ring_timeout_worker", {"calls_timed_out_this_tick": len(timed_out)})
            cur.close()
        except Exception as e:
            print(f"[call_ring_timeout_worker] error: {e!r}")
            if conn:
                conn.rollback()
            to_notify = []
        finally:
            if conn:
                release_raw_connection(conn)

        for call_id, initiator_id, caller_name, missed_user_ids in to_notify:
            push_notification(initiator_id, {"type": "call_ended", "call_id": call_id})
            _spawn_background(send_fcm_to_user, 
                initiator_id, title="Call ended", body="",
                data={"type": "call_ended", "call_id": call_id},
                include_notification=False,
            )
            for uid in missed_user_ids:
                push_notification(uid, {"type": "call_ended", "call_id": call_id})
                _spawn_background(send_fcm_to_user, 
                    uid, title="Call ended", body="",
                    data={"type": "call_ended", "call_id": call_id},
                    include_notification=False,
                )
                _spawn_background(send_fcm_to_user, 
                    uid, title="Missed call", body=f"{caller_name} called you",
                    data={
                        "type": "missed_call", "call_id": call_id,
                        "caller_id": initiator_id, "caller_name": caller_name,
                    },
                    include_notification=True,
                )
        time.sleep(10)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Token auth (JWT)
#
# Session cookies work fine for the web app served from this same origin,
# but a Capacitor-wrapped mobile build runs the page from a different
# origin (capacitor://localhost) than the API it calls -- browsers won't
# carry that cross-origin cookie, so cookie-only auth silently breaks
# there. A bearer token sidesteps that entirely and works identically for
# both; the web app keeps using the session cookie it already has, and
# never needs to touch localStorage/tokens itself.
# ---------------------------------------------------------------------------

JWT_ALGORITHM = "HS256"
JWT_EXP_DAYS = 30


def generate_token(user_id, username):
    payload = {
        "user_id": user_id,
        "username": username,
        "exp": datetime.now(timezone.utc) + timedelta(days=JWT_EXP_DAYS),
    }
    return pyjwt.encode(payload, app.secret_key, algorithm=JWT_ALGORITHM)


def decode_token(token):
    try:
        return pyjwt.decode(token, app.secret_key, algorithms=[JWT_ALGORITHM])
    except pyjwt.PyJWTError:
        return None


def authenticated_user_id():
    """Session cookie first (the existing web app), then a bearer token
    (mobile). Returns None if neither is present/valid."""
    if session.get("user_id"):
        return session.get("user_id")
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        payload = decode_token(auth_header[7:])
        if payload:
            return payload.get("user_id")
    return None


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not authenticated_user_id():
            return jsonify({"error": "Not authenticated"}), 401
        return view_func(*args, **kwargs)
    return wrapped


def current_user_id():
    return authenticated_user_id()


# Per-person daily AI limit (llm/quota.py): one check before every AI request
# made on someone's behalf; LLM_DAILY_LIMIT in .env (0 = off).
from llm import quota as _llm_quota  # noqa: E402
_llm_quota.register(app, redis_client, authenticated_user_id)


@app.route("/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    personalization = normalize_personalization(data.get("personalization"))

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"error": "A valid email is required (used for reminder emails)"}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT id FROM users WHERE username = %s", (username,))
    if cur.fetchone():
        return jsonify({"error": "Username is already taken"}), 409

    password_hash = generate_password_hash(password)
    friend_code = generate_unique_friend_code(cur)
    cur.execute(
        "INSERT INTO users (username, email, password_hash, personalization, friend_code) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (username, email, password_hash, personalization, friend_code),
    )
    user_id = cur.fetchone()["id"]
    db.commit()
    # Ticked "I agree to the Terms and Privacy Policy" on the sign-up form.
    # Optional so older app versions without the box can still register.
    if data.get("accepted_terms") is True:
        legal.record_consent(cur, db, user_id, "terms")

    session["user_id"] = user_id
    session["username"] = username
    return jsonify({
        "id": user_id,
        "username": username,
        "email": email,
        "personalization": personalization,
        "friend_code": friend_code,
        "token": generate_token(user_id, username),
    })


@app.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, username, password_hash, profile_picture_url FROM users WHERE username = %s",
        (username,),
    )
    row = cur.fetchone()

    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Invalid username or password"}), 401

    session["user_id"] = row["id"]
    session["username"] = row["username"]
    return jsonify({
        "id": row["id"],
        "username": row["username"],
        "profile_picture_url": row["profile_picture_url"],
        "token": generate_token(row["id"], row["username"]),
    })


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


CHAT_TONE_MAX_AGE = timedelta(hours=3)


@app.route("/me/home-signals", methods=["GET"])
@login_required
def get_home_signals():
    """Adaptive home-screen motion (see ADAPTIVE_HOME_ANIMATION_PLAN.md) --
    the only two server-derived signals the Flutter client's MotionProfile
    table branches on. Deliberately just two plain strings (or null), never
    an animation spec -- the client decides what "positive" or "resolved"
    actually looks like on screen."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)

    bucket_start, bucket_end = mood_bucket_bounds()
    compiled = compute_compiled_mood(cur, user_id, bucket_start, bucket_end)
    mood_bucket = mood_label_to_bucket(compiled["mood_label"]) if compiled else None

    cur.execute("SELECT last_chat_tone, last_chat_tone_at FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    chat_tone = None
    if row and row["last_chat_tone"] and row["last_chat_tone_at"]:
        if datetime.now(timezone.utc) - row["last_chat_tone_at"] <= CHAT_TONE_MAX_AGE:
            chat_tone = row["last_chat_tone"]

    return jsonify({"mood_bucket": mood_bucket, "chat_tone": chat_tone})


@app.route("/me", methods=["GET"])
def me():
    user_id = authenticated_user_id()
    if not user_id:
        return jsonify({"error": "Not authenticated"}), 401
    username = session.get("username")
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT username, profile_picture_url FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not username:
        username = row["username"] if row else None
    return jsonify({"id": user_id, "username": username, "profile_picture_url": row["profile_picture_url"] if row else None})


@app.route("/settings", methods=["GET"])
@login_required
def get_settings():
    db = get_db()
    cur = dict_cursor(db)
    user_id = current_user_id()
    cur.execute("SELECT personalization, profile_picture_url FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    personalization = normalize_personalization(row["personalization"])
    friend_code = get_or_create_friend_code(db, cur, user_id)
    return jsonify({
        "personalization": personalization,
        "friend_code": friend_code,
        "profile_picture_url": row["profile_picture_url"],
    })


@app.route("/settings", methods=["POST"])
@login_required
def update_settings():
    data = request.get_json(silent=True) or {}
    if "personalization" not in data:
        return jsonify({"error": "personalization is required"}), 400
    personalization = data.get("personalization")
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    if not is_valid_category_for_user(cur, user_id, personalization):
        return jsonify({"error": "personalization must be a built-in mode or one of your own categories"}), 400

    cur.execute(
        "UPDATE users SET personalization = %s WHERE id = %s",
        (personalization, user_id),
    )
    db.commit()
    return jsonify({"ok": True, "personalization": personalization})


@app.route("/settings/nudges", methods=["GET"])
@login_required
def get_nudge_settings():
    """Delegates entirely to nudges/nudge_engine.py -- this endpoint owns no
    logic of its own, matching how every other nudges/emotional_intelligence
    touchpoint in this file works. Not wrapped in a swallow-errors try/except
    like the optional-context injections elsewhere: this endpoint's only job
    IS the nudges module, so a failure here should surface, not be hidden."""
    from nudges.nudge_engine import get_user_settings
    return jsonify(get_user_settings(current_user_id()))


def _notify_setting_toggled(user_id, feature_label, enabled):
    """Confirms a settings toggle via the same push_notification (WS) +
    send_fcm_to_user (real device notification) pair every other
    significant event in this file uses -- e.g. task_created,
    reminder_email_sent. The WS side is a no-op today (notify_provider.dart's
    _handle switch has no case for 'setting_toggled', and has no default
    case either, so an unrecognized type is silently ignored, not an
    error) -- sent anyway for consistency with that pattern; the FCM side
    is what the user actually sees, and needs no client-side handling
    since it's a plain notification with no action buttons or deep link."""
    state = "on" if enabled else "off"
    event = {"type": "setting_toggled", "feature": feature_label, "enabled": enabled}
    push_notification(user_id, event)
    _spawn_background(send_fcm_to_user, 
        user_id, title="Setting updated", body=f"You've turned {state} {feature_label}.",
        data={"type": "setting_toggled", "feature": feature_label, "enabled": str(enabled)},
    )


_INDIVIDUAL_SMART_FEATURE_FIELDS = (
    "nudges_enabled",
    "cognitive_intelligence_enabled",
    "task_reminder_notifications_enabled",
    "tags_questions_enabled",
)


@app.route("/settings/nudges", methods=["POST"])
@login_required
def update_nudge_settings():
    """Explicit product decision: only the combined "Smart features" master
    toggle (smart_features_enabled) is notification-worthy. The four
    underlying settings it controls (nudges, cognitive intelligence, task
    reminder notifications, tags/questions) never send their own individual
    notification, even if changed directly via this same endpoint -- so a
    granular per-field update stays silent on purpose.

    Standard parent/child toggle semantics: children are only individually
    changeable while the parent is on. The Flutter client already disables
    those switches in the UI when smart_features_enabled is false, but that
    alone is just a UI affordance -- this 400 is what actually enforces it
    (e.g. against a stale client, or a direct API call)."""
    from nudges.nudge_engine import get_user_settings, set_user_settings
    data = request.get_json(silent=True) or {}
    user_id = current_user_id()

    smart_features_enabled = data.get("smart_features_enabled")
    if smart_features_enabled is not None:
        # Cascade DOWN only: the master switch sets all four underlying
        # features to match itself. It deliberately does NOT get recomputed
        # from them the other way -- toggling an individual feature off
        # later (via the branch below) leaves smart_features_enabled exactly
        # as it is here, so it keeps reading as on until explicitly turned
        # off again, regardless of what the individual features are doing.
        result = set_user_settings(
            user_id,
            smart_features_enabled=smart_features_enabled,
            nudges_enabled=smart_features_enabled,
            cognitive_intelligence_enabled=smart_features_enabled,
            task_reminder_notifications_enabled=smart_features_enabled,
            tags_questions_enabled=smart_features_enabled,
        )
        _notify_setting_toggled(user_id, "Smart features", smart_features_enabled)
        return jsonify(result)

    wants_individual_change = any(data.get(f) is not None for f in _INDIVIDUAL_SMART_FEATURE_FIELDS)
    if wants_individual_change and not get_user_settings(user_id)["smart_features_enabled"]:
        return jsonify({"error": "Turn on Smart features before changing an individual feature"}), 400

    result = set_user_settings(
        user_id,
        nudges_enabled=data.get("nudges_enabled"),
        cognitive_intelligence_enabled=data.get("cognitive_intelligence_enabled"),
        task_reminder_notifications_enabled=data.get("task_reminder_notifications_enabled"),
        tags_questions_enabled=data.get("tags_questions_enabled"),
    )
    return jsonify(result)


# ---------------------------------------------------------------------------
# Custom categories -- personal/office/study always exist (built into app
# code); this lets a user add their own on top, usable anywhere a category
# is (conversations.category, users.personalization).
# ---------------------------------------------------------------------------

@app.route("/categories", methods=["GET"])
@login_required
def list_categories():
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT name FROM user_categories WHERE user_id = %s ORDER BY name",
        (current_user_id(),),
    )
    custom = [r["name"] for r in cur.fetchall()]
    return jsonify({"builtin": sorted(PERSONALIZATION_MODES), "custom": custom})


@app.route("/categories", methods=["POST"])
@login_required
def create_category():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if len(name) > 40:
        return jsonify({"error": "name is too long (max 40 characters)"}), 400
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    if name.lower() in {m.lower() for m in PERSONALIZATION_MODES}:
        return jsonify({"error": "That's already a built-in category"}), 409
    cur.execute(
        "SELECT 1 FROM user_categories WHERE user_id = %s AND lower(name) = lower(%s)",
        (user_id, name),
    )
    if cur.fetchone():
        return jsonify({"error": "You already have a category with that name"}), 409
    cur.execute(
        "INSERT INTO user_categories (user_id, name) VALUES (%s, %s)",
        (user_id, name),
    )
    db.commit()
    return jsonify({"ok": True, "name": name})


@app.route("/categories/<name>", methods=["DELETE"])
@login_required
def delete_category(name):
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "DELETE FROM user_categories WHERE user_id = %s AND name = %s RETURNING id",
        (current_user_id(), name),
    )
    deleted = cur.fetchone()
    db.commit()
    if not deleted:
        return jsonify({"error": "Category not found"}), 404
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Persona onboarding
# ---------------------------------------------------------------------------

@app.route("/persona", methods=["GET"])
@login_required
def get_persona_route():
    db = get_db()
    cur = dict_cursor(db)
    persona = get_user_persona(cur, current_user_id())
    return jsonify({
        "completed": persona is not None,
        "persona": serialize_row(persona) if persona else None,
        "options": {
            "gender": GENDER_OPTIONS,
            "language_preference": LANGUAGE_OPTIONS,
            "hobbies": HOBBY_OPTIONS,
            "interests": INTEREST_OPTIONS,
        },
    })


@app.route("/persona", methods=["POST"])
@login_required
def save_persona_route():
    data = request.get_json(silent=True) or {}
    age = data.get("age")
    gender = (data.get("gender") or "").strip()
    language_preference = (data.get("language_preference") or "").strip()
    hobbies = [h for h in (data.get("hobbies") or []) if h in HOBBY_OPTIONS]
    interests = [i for i in (data.get("interests") or []) if i in INTEREST_OPTIONS]
    occupation = (data.get("occupation") or "").strip()
    primary_goal = (data.get("primary_goal") or "").strip() or None

    # age, gender, language_preference, hobbies, interests, occupation are
    # mandatory; primary_goal is the one optional field (7 total).
    try:
        age = int(age)
    except (TypeError, ValueError):
        return jsonify({"error": "age is required and must be a number"}), 400
    if age < 13 or age > 120:
        return jsonify({"error": "age must be between 13 and 120"}), 400
    if gender not in GENDER_OPTIONS:
        return jsonify({"error": f"gender must be one of {GENDER_OPTIONS}"}), 400
    if language_preference not in LANGUAGE_OPTIONS:
        return jsonify({"error": f"language_preference must be one of {LANGUAGE_OPTIONS}"}), 400
    if not hobbies:
        return jsonify({"error": "Pick at least one hobby"}), 400
    if not interests:
        return jsonify({"error": "Pick at least one interest"}), 400
    if not occupation:
        return jsonify({"error": "occupation is required"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "INSERT INTO user_personas (user_id, age, gender, language_preference, hobbies, interests, occupation, primary_goal) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (user_id) DO UPDATE SET age = EXCLUDED.age, gender = EXCLUDED.gender, "
        "language_preference = EXCLUDED.language_preference, hobbies = EXCLUDED.hobbies, "
        "interests = EXCLUDED.interests, occupation = EXCLUDED.occupation, primary_goal = EXCLUDED.primary_goal",
        (current_user_id(), age, gender, language_preference, hobbies, interests, occupation, primary_goal),
    )
    db.commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Speaker parsing
# ---------------------------------------------------------------------------

SPEAKER_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 _'-]{0,30}):\s+(.*)$")


def remember_speaker_profile(cur, user_id, name):
    """Record `name` as a known speaker for this user, so future "new
    speaker detected" prompts (in this session or a later one) can offer it
    as an existing option instead of relying on the name being retyped
    identically. Safe to call on every rename -- ON CONFLICT DO NOTHING
    means re-using an existing name is a no-op, not a duplicate/error.

    The conflict target is the case-insensitive expression index
    (idx_speaker_profiles_user_name_ci in schema.sql), not the plain
    exact-match UNIQUE(user_id, name) -- naming the exact-match one here
    would only catch identical-case collisions; a name that only matches an
    existing profile case-insensitively (e.g. typing "amit" when "Amit"
    already exists) would still violate the other index during the actual
    insert attempt, and since that index isn't the declared arbiter,
    Postgres raises a hard UniqueViolation instead of silently no-op'ing --
    exactly the bug that let picking/typing an existing speaker's name
    sometimes fail to map back onto their one real profile."""
    cur.execute(
        "INSERT INTO speaker_profiles (user_id, name) VALUES (%s, %s) "
        "ON CONFLICT (user_id, lower(name)) DO NOTHING",
        (user_id, name),
    )


def _first_value(row):
    """Pull the sole column out of a fetchone() result, regardless of
    whether the cursor in use returns plain tuples or RealDictRow dicts."""
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def get_or_create_profile_id(cur, user_id, name):
    """Resolve `name` to its canonical speaker_profiles.id, matching
    case-insensitively so 'Kunal' and 'kunal' collapse into one profile
    instead of forking into two. This is what links a personality_notes row
    to a real, durable person rather than a free-text label.

    See remember_speaker_profile for why the ON CONFLICT target below must
    be the case-insensitive expression index, not the plain exact-match
    one -- otherwise a case-varying name collision raises instead of
    resolving to the existing profile."""
    cur.execute(
        "SELECT id FROM speaker_profiles WHERE user_id = %s AND lower(name) = lower(%s)",
        (user_id, name),
    )
    row = cur.fetchone()
    if row:
        return _first_value(row)
    cur.execute(
        "INSERT INTO speaker_profiles (user_id, name) VALUES (%s, %s) "
        "ON CONFLICT (user_id, lower(name)) DO NOTHING RETURNING id",
        (user_id, name),
    )
    row = cur.fetchone()
    if row:
        return _first_value(row)
    # Exact-name race: another request inserted this same spelling between
    # our SELECT and INSERT -- look it up again instead of erroring.
    cur.execute(
        "SELECT id FROM speaker_profiles WHERE user_id = %s AND lower(name) = lower(%s)",
        (user_id, name),
    )
    return _first_value(cur.fetchone())


def record_profile_category(cur, profile_id, category):
    """Upsert the (profile, category) many-to-many mapping -- stored
    explicitly rather than only derivable by joining personality_notes ->
    conversations.category, so a person's category history survives even
    after the source conversation is deleted (conversation_id there is ON
    DELETE SET NULL)."""
    if not profile_id or not category:
        return
    cur.execute(
        "INSERT INTO profile_categories (profile_id, category, first_seen_at, last_seen_at) "
        "VALUES (%s, %s, now(), now()) "
        "ON CONFLICT (profile_id, category) DO UPDATE SET last_seen_at = now()",
        (profile_id, category),
    )


def record_profile_conversation(cur, profile_id, conversation_id):
    """Records that this profile appeared in this conversation -- the
    reliable cross-session index /chat/global's retrieval uses, recorded
    unconditionally (not just when the LLM happened to produce a
    behavioral observation that pass, unlike personality_notes)."""
    if not profile_id or not conversation_id:
        return
    cur.execute(
        "INSERT INTO profile_conversations (profile_id, conversation_id) VALUES (%s, %s) "
        "ON CONFLICT (profile_id, conversation_id) DO NOTHING",
        (profile_id, conversation_id),
    )


def parse_speakers(raw_text):
    """Split transcript into (speaker_label, line) pairs.

    Convention: lines prefixed with "Name: ..." are attributed to that
    speaker. Lines with no recognizable prefix are attributed to 'Unknown'.
    """
    segments = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = SPEAKER_LINE_RE.match(line)
        if match:
            speaker, text = match.group(1).strip(), match.group(2).strip()
            segments.append((speaker, text))
        else:
            segments.append(("Unknown", line))
    return segments


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------

def call_llm(messages):
    """Reply text for a list of chat messages. Which provider and model answer
    is decided in one place, llm/config.py (job "chat"): NVIDIA first, Groq as
    backup, skipping any that recently failed. _looks_degenerate is the
    backstop against a model looping on dense tables."""
    return llm.text(messages)


def call_llm_with_tools(messages, tools):
    """Tool-calling counterpart to call_llm: returns the full assistant
    message (content + tool_calls, OpenAI shape) and passes the OpenAI-style
    `tools` array through. Same providers as call_llm (llm/config.py)."""
    return llm.chat(messages, tools=tools)


# ---------------------------------------------------------------------------
# Global chat agent tools -- create_task/message_friend/make_call reuse the
# exact DB + push logic already proven out by the manual reminder-extraction
# path, POST /friends/<id>/messages, and POST /calls respectively; this is
# just a second entry point into the same effects, reachable via tool-calling
# instead of a dedicated route. send_email is the one genuinely new piece,
# generalizing send_reminder_email's SMTP call below past the reminder/.ics
# use case.
# ---------------------------------------------------------------------------

AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": "Create a task/to-do for the user, optionally with a reminder. Use whenever the user asks to be reminded of something or to add/track a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "description": "What the task is."},
                    "due_date": {"type": "string", "description": "Due date if mentioned, else omit."},
                    "reminder_at": {
                        "type": "string",
                        "description": "ISO 8601 'YYYY-MM-DDTHH:MM:SS' if a specific reminder time was stated or clearly implied, else omit. Assume 09:00:00 if only a day is given.",
                    },
                    "source_email_id": {
                        "type": "string",
                        "description": (
                            "Only when the task comes from an email you looked up with a mail tool this turn "
                            "(e.g. 'remind me to pay this bill'): that email's id, exactly as the tool returned it. "
                            "The task then links back to the email. Omit otherwise."
                        ),
                    },
                },
                "required": ["description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "message_friend",
            "description": "Send a direct message to one of the user's friends inside the app. Use when the user asks to tell/message/let someone know something. Sends immediately -- tell them it's been sent.",
            "parameters": {
                "type": "object",
                "properties": {
                    "friend_name": {"type": "string", "description": "The friend's name or nickname, as the user referred to them."},
                    "content": {"type": "string", "description": "The message to send."},
                },
                "required": ["friend_name", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "log_expense",
            "description": (
                "Record a payment/purchase the user just stated in conversation (e.g. 'I spent 270 on "
                "chai today', 'paid 2000 for groceries'), or one from an email the user asked you to log "
                "(an order confirmation, invoice, payment receipt -- read it first and pass source_email_id). "
                "NOT when they share a receipt photo (that's extracted separately). Never invent amounts or "
                "details not actually said or written in the email. This always comes back as a pending card "
                "the user must still tap Save on -- tell them it's ready to review/save, don't say it's been "
                "logged/saved yet."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "amount": {"type": "number", "description": "The amount spent, as stated."},
                    "payee": {"type": "string", "description": "Who/what it was paid to, if mentioned."},
                    "category": {
                        "type": "string",
                        "description": "One or two words, e.g. Food, Travel, Shopping, Bills -- infer from context if not stated.",
                    },
                    "payment_method": {
                        "type": "string",
                        "description": "How it was paid, only if the user actually said (e.g. 'UPI', 'credit card', 'cash') -- omit if not mentioned, never guess.",
                    },
                    "item": {"type": "string", "description": "What was bought, if mentioned, e.g. 'chai', 'groceries'."},
                    "source_email_id": {
                        "type": "string",
                        "description": "When logging from an email you looked up this turn: its id, exactly as the mail tool returned it. Omit otherwise.",
                    },
                },
                "required": ["amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_spending",
            "description": (
                "Look up the user's LOGGED expenses for any period, optionally narrowed to an item/merchant/"
                "category. Use for every spending question beyond 'this month so far' -- e.g. 'how much did I "
                "spend on flight tickets last year' (start_date/end_date for last year, keywords like flight, "
                "airline names, travel sites). Work out exact dates from today's date. If the user names NO period "
                "('how much have I paid to Gopal Pan Shop?'), leave start_date and end_date out: that searches "
                "everything they've logged -- never assume 'this month' for them. Only covers what the user "
                "logged in the app (receipts, stated expenses), dated by when it was logged. Call it fresh for every "
                "spending question -- never reuse a total from earlier in the conversation, since new expenses or "
                "receipt emails may have arrived since."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "description": "First day, YYYY-MM-DD. Omit (with end_date) for all time."},
                    "end_date": {"type": "string", "description": "Last day (inclusive), YYYY-MM-DD. Omit for up to today."},
                    "keywords": {
                        "type": "array", "items": {"type": "string"},
                        "description": (
                            "Optional: match ANY of these in the item, payee or category (case-insensitive), e.g. "
                            "['flight', 'airline', 'indigo', 'air india', 'makemytrip']. Cast a wide net."
                        ),
                    },
                    "category": {"type": "string", "description": "Optional exact category, e.g. 'Travel'."},
                    "payment_method": {
                        "type": "string",
                        "description": "Optional: only payments made through this app/rail, e.g. 'GPay', 'PhonePe', 'Paytm', 'Credit Card'.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_call",
            "description": "Start an in-app call with one of the user's friends. Use when the user explicitly asks to call someone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "friend_name": {"type": "string", "description": "The friend's name or nickname to call."},
                },
                "required": ["friend_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": "Send an email. Use friend_name when emailing one of the user's friends (their registered email is looked up automatically), or to_email for any other address the user stated explicitly. If the user wants it emailed to themself (e.g. 'email me a reminder') and names no one else, omit both friend_name and to_email -- it goes to their own registered address. A friend_name email or a self-email sends right away. A to_email address instead comes back as a pending draft the user still has to approve -- tell them it's drafted and ask if they want it sent, don't say it's been sent. When it does send, the result's 'verdict' says whether it reached the Sent folder -- repeat that, never a stronger claim. Never call this again to 'resend' an existing draft; use send_email_draft for that.",
            "parameters": {
                "type": "object",
                "properties": {
                    "friend_name": {"type": "string", "description": "A friend's name/nickname, if emailing a friend."},
                    "to_email": {"type": "string", "description": "A literal email address, if the user stated one."},
                    "subject": {
                        "type": "string",
                        "description": "Match the register to the recipient: plain and direct for a professor/boss/official contact ('Absence from Tuesday's lecture'), casual is fine for a friend ('missing class tomorrow').",
                    },
                    "body": {
                        "type": "string",
                        "description": (
                            "Write this the way the user actually would for this recipient -- infer "
                            "formality from who it's going to and the context, don't default to the "
                            "casual register of this chat. A professor, teacher, employer, or anyone "
                            "addressed by title/last name gets a formal register: a greeting (e.g. "
                            "'Dear Professor Shah,'), full sentences, no slang or emoji, a proper "
                            "closing with the user's name. A friend gets whatever casual tone the user "
                            "used when asking. If the user dictates exact wording, use it verbatim "
                            "instead of rewriting it."
                        ),
                    },
                },
                "required": ["subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_vehicle_insurance_claim",
            "description": (
                "File an insurance claim for a vehicle (bike/car) accident, theft, or damage the user "
                "describes. Only two things actually gate this: WHEN it happened and WHAT happened -- "
                "if either is missing or vague (e.g. 'my bike broke'), ask the user for the specific "
                "date and a real description BEFORE calling this, don't call it with guessed or "
                "placeholder details. Location, third-party details, FIR number, and estimated amount "
                "are all optional extras -- call this as soon as you have the date and description even "
                "if the user never mentioned them; don't hold up drafting the claim to ask for them, the "
                "insurer's own claim form will ask again anyway. Drafts an email to the insurer; nothing "
                "is sent until the user reviews and confirms it -- tell them it's drafted and ready to "
                "review, don't say the claim has been filed. If the user has more than one vehicle on "
                "file and vehicle_hint doesn't clearly pick one, this will come back with a question "
                "listing the vehicles on file -- relay it to the user rather than guessing which vehicle "
                "they meant."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "vehicle_hint": {
                        "type": "string",
                        "description": "Which vehicle/policy, as the user referred to it (e.g. 'bike', 'Activa', a registration number, or the insurer name).",
                    },
                    "incident_date": {
                        "type": "string",
                        "description": "ISO 8601 date the incident happened. Required -- never guess if not stated.",
                    },
                    "description": {
                        "type": "string",
                        "description": "What actually happened, in the user's own words. Required -- never invent specifics.",
                    },
                    "claim_type": {
                        "type": "string",
                        "enum": ["own_damage", "third_party"],
                        "description": (
                            "Only matters when the vehicle has BOTH an own-damage and a third-party policy "
                            "(common in India -- they're often different insurers). Infer it from the "
                            "description when you can: the user's OWN vehicle got damaged/stolen/caught "
                            "fire etc. -> 'own_damage'; the user damaged someone ELSE's vehicle/property or "
                            "injured someone -> 'third_party'. Omit if you can't tell -- if it turns out to "
                            "matter (the vehicle really does have both), this will come back asking you to "
                            "clarify with the user and call again. Never ask the user about this up front "
                            "if their description already makes it obvious, and never ask at all for a "
                            "vehicle that only has one policy to begin with."
                        ),
                    },
                    "location": {"type": "string", "description": "Where it happened. Optional -- omit if not mentioned, never ask just for this."},
                    "third_party_involved": {
                        "type": "string",
                        "description": "Details of any other person/vehicle involved. Optional -- omit if not mentioned, never ask just for this.",
                    },
                    "fir_number": {"type": "string", "description": "Police FIR number. Optional -- omit if not mentioned, never ask just for this."},
                    "estimated_amount": {
                        "type": "number",
                        "description": "Estimated repair/loss amount. Optional -- omit if not mentioned, never ask just for this.",
                    },
                },
                "required": ["vehicle_hint", "incident_date", "description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_latest_draft",
            "description": (
                "Look up the exact, real text of the user's most recent pending email draft (from "
                "send_email or file_vehicle_insurance_claim). Call this whenever the user asks to see, "
                "confirm, re-read, or check the exact content of something you just drafted -- never "
                "reconstruct or guess the content from your own earlier summary of it. You do not "
                "actually remember the literal text of a draft after describing it, and guessing will "
                "get real details wrong (recipient, policy numbers, dates) -- always call this instead."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email_draft",
            "description": (
                "Send an email draft that is already waiting for approval (from send_email or "
                "file_vehicle_insurance_claim). Call this ONLY when the user's current message clearly "
                "tells you to send it ('send it', 'yes send', 'go ahead and send the email'). Omit "
                "draft_id to send the most recent pending draft. The result is the ground truth: "
                "ok=false means NOTHING was sent -- say so and give the error. ok=true comes with a "
                "'verdict' saying whether the email was confirmed in the Sent folder; repeat that verdict, "
                "never claim more than it says."
            ),
            "parameters": {
                "type": "object",
                "properties": {"draft_id": {"type": "integer", "description": "A specific draft to send. Omit for the latest pending draft."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_email_status",
            "description": (
                "Check whether an email the assistant drafted or sent actually went out, by looking at the "
                "record AND the mailbox's Sent folder (and the inbox for bounce reports). Call this "
                "whenever the user asks if an email was sent or delivered, and before you ever say an "
                "earlier email 'was sent' or 'already sent'. You do NOT know this from memory -- answer "
                "only from this tool's 'verdict'. Omit both arguments for the most recent email."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {"type": "integer", "description": "The email's id, if known."},
                    "to_email": {"type": "string", "description": "Part of the recipient's address, e.g. 'oracle.com'."},
                },
            },
        },
    },
]


def _resolve_friend_by_name(cur, user_id, name):
    """Case-insensitive match against each friend's nickname (if set) or
    username -- same identity space /chat/global's matched_friend lookup
    already uses, just name-to-id instead of text-scan-for-a-known-name."""
    if not name:
        return None
    cur.execute(
        "SELECT u.id, u.email, COALESCE(f.nickname, u.username) AS name FROM friendships f "
        "JOIN users u ON u.id = f.friend_id WHERE f.user_id = %s",
        (user_id,),
    )
    name_lower = name.strip().lower()
    for row in cur.fetchall():
        if row["name"].lower() == name_lower:
            return row
    return None


def send_plain_email(to_email, subject, body, from_name=None, reply_to=None, attachments=None):
    """General-purpose counterpart to send_reminder_email, above -- no .ics
    attachment, arbitrary recipient instead of always the authenticated
    user's own address. attachments: see _smtp_send's own doc comment."""
    return _smtp_send(to_email, subject, body, from_name=from_name, reply_to=reply_to, attachments=attachments)


# ---- Email records: one email_drafts row per email the assistant sends ----
# A draft (status pending) waits for the user; a friend/self email is a row
# that goes straight to sending. Either way, send_email_record() below is the
# ONLY place an assistant email goes out, so the card's Send button, the
# chat's "send it", and a direct send all get the same guarantees:
#   * sent at most once (the row is claimed atomically: pending -> sending);
#   * "sent" only when the mail server accepted it for the recipient;
#   * a copy filed in the Sent folder and found again there by Message-ID;
#   * the sender gets a copy (hidden BCC to their registered address).
_email_columns_ready = False
_email_columns_lock = threading.Lock()


def _ensure_email_draft_columns(cur, db):
    """Lazy, idempotent: the sent-record columns on email_drafts (same
    pattern as _ensure_dm_client_id_column). Also in schema.sql."""
    global _email_columns_ready
    if _email_columns_ready:
        return
    with _email_columns_lock:
        if _email_columns_ready:
            return
        for ddl in (
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'draft'",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS message_id TEXT",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS sent_box_verified BOOLEAN",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS sent_box_folder TEXT",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS send_error TEXT",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS copy_to TEXT",
        ):
            cur.execute(ddl)
        db.commit()
        _email_columns_ready = True


def _bcc_sender_enabled():
    return os.getenv("EMAIL_BCC_SENDER", "true").strip().lower() != "false"


_EMAIL_STATUS_TEXT = {
    "pending": "Not sent. It is still a draft waiting for the user to approve it.",
    "sending": "Being sent right now.",
    "dismissed": "Not sent. The user cancelled this draft.",
}


def _email_record_payload(row, sent_box_error=None):
    """What the clients and the model are told about one email row. The
    'verdict' is the single source of truth the chat must repeat."""
    status = row["status"]
    payload = {
        "draft_id": row["id"], "status": status, "to_email": row["to_email"], "subject": row["subject"],
        "sent_at": row["sent_at"].isoformat() if row.get("sent_at") else None,
        "sent_box_verified": row.get("sent_box_verified"), "sent_box_folder": row.get("sent_box_folder"),
        "copy_to": row.get("copy_to"), "send_error": row.get("send_error"),
    }
    copy_note = (f" A copy was sent to the user's own inbox ({row['copy_to']}); it will not appear in the "
                 "user's own Sent folder, because it is sent from Throughline's mailbox."
                 if row.get("copy_to") else "")
    if status == "sent":
        if row.get("sent_box_verified"):
            payload["verdict"] = (f"Sent to {row['to_email']}. The mail server accepted it, and it is confirmed in "
                                  f"the Sent folder of Throughline's sending mailbox." + copy_note)
        elif row.get("message_id"):
            payload["verdict"] = (f"Sent to {row['to_email']} (the mail server accepted it), but it could not be "
                                  f"confirmed in the Sent folder of Throughline's sending mailbox"
                                  + (f": {sent_box_error}." if sent_box_error else ".") + copy_note)
        else:
            payload["verdict"] = (f"Marked sent to {row['to_email']} before Sent-folder tracking existed, so it "
                                  "cannot be checked in the Sent folder.")
    else:
        payload["verdict"] = _EMAIL_STATUS_TEXT.get(status, f"Status: {status}.")
    return payload


_EMAIL_ROW_COLUMNS = ("id, user_id, to_email, subject, body, from_name, reply_to, status, kind, message_id, "
                      "sent_at, sent_box_verified, sent_box_folder, send_error, copy_to")


def send_email_record(cur, db, user_id, draft_id):
    """Send one pending email_drafts row. Returns (http_status, payload);
    payload["ok"] is True only when the email really went out."""
    _ensure_email_draft_columns(cur, db)
    # Claim first and commit, so a double tap, a retry, or the chat and the
    # card racing each other can never send the same email twice.
    cur.execute(
        f"UPDATE email_drafts SET status = 'sending', send_error = NULL "
        f"WHERE id = %s AND user_id = %s AND status = 'pending' RETURNING {_EMAIL_ROW_COLUMNS}",
        (draft_id, user_id),
    )
    row = cur.fetchone()
    db.commit()
    if not row:
        cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE id = %s AND user_id = %s",
                    (draft_id, user_id))
        current = cur.fetchone()
        if not current:
            return 404, {"ok": False, "error": "No email with that id"}
        payload = _email_record_payload(current)
        payload.update(ok=False, error=f"This email is not waiting to be sent. {payload['verdict']}")
        return 409, payload

    def back_to_pending(error):
        cur.execute("UPDATE email_drafts SET status = 'pending', send_error = %s WHERE id = %s", (error, draft_id))
        db.commit()
        cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE id = %s", (draft_id,))
        payload = _email_record_payload(cur.fetchone())
        payload.update(ok=False, error=error)
        return payload

    import storage
    cur.execute("SELECT object_key, filename, content_type FROM email_draft_attachments WHERE draft_id = %s",
                (draft_id,))
    attachments = []
    for att in cur.fetchall():
        data = storage.download_object(att["object_key"])
        if data is None:
            # Sending without a file the user attached would be a silent lie
            # about what went out -- stop, keep the draft, and say which one.
            return 502, back_to_pending(f"The attachment '{att['filename']}' could not be loaded, so nothing was "
                                        "sent. Remove it and attach it again, then send.")
        attachments.append({"filename": att["filename"], "content_type": att["content_type"], "data": data})

    copy_to = row["reply_to"] if _bcc_sender_enabled() and row["reply_to"] else None
    try:
        res = _smtp_send_detailed(
            row["to_email"], row["subject"], row["body"], from_name=row["from_name"], reply_to=row["reply_to"],
            attachments=attachments, bcc=[copy_to] if copy_to else None, save_to_sent=True,
        )
    except Exception as e:  # never leave a row stuck in 'sending'
        res = {"sent": False, "error": f"Sending failed: {e!r}"[:300], "message_id": None, "sent_box": None}
    if not res["sent"]:
        return 502, back_to_pending(res["error"] or "The email could not be sent.")

    box = res["sent_box"] or {}
    cur.execute(
        f"UPDATE email_drafts SET status = 'sent', resolved_at = now(), sent_at = now(), message_id = %s, "
        f"sent_box_verified = %s, sent_box_folder = %s, send_error = NULL, copy_to = %s "
        f"WHERE id = %s RETURNING {_EMAIL_ROW_COLUMNS}",
        (res["message_id"], bool(box.get("verified")), box.get("folder"), copy_to, draft_id),
    )
    sent_row = cur.fetchone()
    # No-op unless this draft came from file_vehicle_insurance_claim.
    cur.execute("UPDATE vehicle_insurance_claims SET status = 'filed', resolved_at = now() WHERE email_draft_id = %s",
                (draft_id,))
    db.commit()
    payload = _email_record_payload(sent_row, sent_box_error=box.get("error"))
    payload["ok"] = True
    return 200, payload


def check_email_record(cur, db, user_id, row):
    """Live re-check of one email row against the mailbox: Sent folder by
    Message-ID, plus any delivery-failure report in the inbox."""
    if row["status"] != "sent" or not row.get("message_id"):
        return _email_record_payload(row)
    live = mail_sent_box.verify(row["message_id"])
    if live["folder"]:  # the Sent folder was actually searched: found or not, that's the answer
        # (unreachable mailbox = no folder: keep the last known result instead)
        cur.execute("UPDATE email_drafts SET sent_box_verified = %s, sent_box_folder = COALESCE(%s, sent_box_folder) "
                    "WHERE id = %s", (live["verified"], live["folder"], row["id"]))
        db.commit()
        row = {**row, "sent_box_verified": live["verified"], "sent_box_folder": live["folder"] or row.get("sent_box_folder")}
    payload = _email_record_payload(row, sent_box_error=live["error"])
    bounced = mail_sent_box.find_bounce(row["message_id"])
    payload["bounced"] = bounced
    if bounced:
        payload["verdict"] = (f"The mail server accepted it, but a delivery-failure report came back for "
                              f"{row['to_email']}, so it most likely did NOT reach them.")
    return payload


def _tool_send_email_draft(cur, db, user_id, args):
    """The chat's "send it": sends a pending draft through the same path as
    the card's Send button. Defaults to the most recent pending draft."""
    _ensure_email_draft_columns(cur, db)
    draft_id = args.get("draft_id")
    if not draft_id:
        cur.execute("SELECT id FROM email_drafts WHERE user_id = %s AND status = 'pending' "
                    "ORDER BY created_at DESC LIMIT 1", (user_id,))
        found = cur.fetchone()
        if not found:
            return {"ok": False, "error": "There is no email draft waiting to be sent."}
        draft_id = found["id"]
    try:
        draft_id = int(draft_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "draft_id must be a number"}
    _, payload = send_email_record(cur, db, user_id, draft_id)
    if payload.get("ok"):
        payload["_action_card"] = _email_status_card(cur, payload)
    return payload

def _email_status_card(cur, payload):
    """Re-shows the email as a resolved card, so the chat displays the real
    outcome next to the reply instead of only the model's words for it."""
    cur.execute("SELECT body FROM email_drafts WHERE id = %s", (payload["draft_id"],))
    body_row = cur.fetchone()
    return {
        "type": "email_draft", "draft_id": payload["draft_id"], "to_email": payload["to_email"],
        "subject": payload["subject"], "body": body_row["body"] if body_row else "",
        "status": payload["status"], "sent_box_verified": payload.get("sent_box_verified"),
        "copy_to": payload.get("copy_to"),
    }


def _tool_check_email_status(cur, db, user_id, args):
    """Ground truth for "was it sent?" -- the record plus a live look at the
    mailbox. The model must answer from this, never from memory."""
    _ensure_email_draft_columns(cur, db)
    clauses, params = ["user_id = %s"], [user_id]
    if args.get("draft_id"):
        try:
            clauses.append("id = %s")
            params.append(int(args["draft_id"]))
        except (TypeError, ValueError):
            return {"ok": False, "error": "draft_id must be a number"}
    elif (args.get("to_email") or "").strip():
        clauses.append("to_email ILIKE %s")
        params.append(f"%{args['to_email'].strip()}%")
    cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE {' AND '.join(clauses)} "
                f"ORDER BY created_at DESC LIMIT 3", params)
    rows = cur.fetchall()
    if not rows:
        return {"ok": True, "found": False, "verdict": "No email matching that was drafted or sent by the assistant."}
    latest = check_email_record(cur, db, user_id, rows[0])
    result = {"ok": True, "found": True, **latest}
    if len(rows) > 1:
        result["earlier"] = [_email_record_payload(r) for r in rows[1:]]
    return result


def _tool_create_task(cur, db, user_id, args):
    description = (args.get("description") or "").strip()
    if not description:
        return {"error": "description is required"}
    # _source_email is filled in by run_agent_tool_loop (never by the model)
    # from a mail result it already saw -- see _attach_source_email.
    source = args.get("_source_email")
    if source:
        cur.execute(
            "INSERT INTO tasks (user_id, conversation_id, description, owner, due_date, reminder_at, status, source_email) "
            "VALUES (%s, NULL, %s, NULL, %s, %s, 'open', %s) RETURNING id",
            (user_id, description, args.get("due_date"), normalize_reminder_at(args.get("reminder_at")),
             psycopg2.extras.Json(source)),
        )
    else:
        cur.execute(
            "INSERT INTO tasks (user_id, conversation_id, description, owner, due_date, reminder_at, status) "
            "VALUES (%s, NULL, %s, NULL, %s, %s, 'open') RETURNING id",
            (user_id, description, args.get("due_date"), normalize_reminder_at(args.get("reminder_at"))),
        )
    task_id = cur.fetchone()["id"]
    db.commit()
    result = {"ok": True, "task_id": task_id, "description": description}
    if source:
        result["linked_email"] = source.get("subject")
    return result


def _attach_source_email(args, mail_sources):
    """create_task/log_expense may name the email they came from by the id a
    mail tool returned this turn. Swap that id for the email's display
    details from what the loop already collected -- never trusting the model
    to copy a link -- and drop it silently if it doesn't match anything."""
    wanted = args.pop("source_email_id", None)
    args.pop("_source_email", None)  # only ever set here
    if not wanted:
        return args
    match = next((s for s in reversed(mail_sources) if s.get("id") == wanted), None)
    if match:
        args["_source_email"] = {k: match.get(k) for k in ("provider", "account", "id", "from", "subject", "received", "web_link")}
    return args


def _tool_message_friend(cur, db, user_id, args):
    """Sends immediately -- unlike send_email's arbitrary-address case,
    there's no misjudgment-of-recipient risk here (friend_name always
    resolves to someone already in the user's trust graph), so a draft
    step only added friction without catching anything real. The
    log_expense tool above is what actually prevents a stale/wrong detail
    from going out, by making sure the data it's reporting is accurate in
    the first place."""
    friend = _resolve_friend_by_name(cur, user_id, args.get("friend_name"))
    content = (args.get("content") or "").strip()
    if not friend:
        return {"error": f"No friend named '{args.get('friend_name')}' found"}
    if not content:
        return {"error": "content is required"}

    cur.execute(
        "INSERT INTO direct_messages (sender_id, recipient_id, content) VALUES (%s, %s, %s) RETURNING id",
        (user_id, friend["id"], content),
    )
    message_id = cur.fetchone()["id"]
    db.commit()

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    sender_name = cur.fetchone()["username"]
    push_notification(friend["id"], {
        "type": "direct_message",
        "message": {"id": message_id, "sender_id": user_id, "recipient_id": friend["id"], "content": content},
        "sender_username": sender_name,
    })
    _spawn_background(send_fcm_to_user,
        friend["id"], title=sender_name, body=content,
        data={"type": "direct_message", "sender_id": str(user_id), "message_id": str(message_id)},
    )
    return {"ok": True, "friend_name": friend["name"], "message_id": message_id}


def _tool_log_expense(cur, db, user_id, args):
    """No DB write here -- the proposed expense lives entirely in the
    action_card JSON until confirmed, and 'confirm' is just a normal call
    to the already-existing POST /transactions (which already dedupes by
    amount+payee within 10 minutes). Mirrors chat_global_image's own
    normalization so a voice-logged expense and a photographed receipt
    end up with identically-shaped categories/payment methods."""
    amount = args.get("amount")
    if amount is None:
        return {"error": "amount is required"}
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"error": "amount must be a number"}

    card = {
        "type": "expense_confirm",
        "amount": amount,
        "payee": (args.get("payee") or "").strip() or None,
        "category": _normalize_category(args.get("category")),
        "payment_method": _normalize_payment_method(args.get("payment_method")),
        "item": (args.get("item") or "").strip() or None,
    }
    if args.get("_source_email"):  # set by the tool loop -- see _attach_source_email
        card["source_email"] = args["_source_email"]
    return {"ok": True, "pending": True, "_action_card": card}


def _tool_query_spending(cur, db, user_id, args):
    local_tz = datetime.now().astimezone().tzinfo  # dates mean the user's local days, not UTC
    start_arg = (args.get("start_date") or "").strip()
    end_arg = (args.get("end_date") or "").strip()
    today = datetime.now(local_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    if not start_arg and not end_arg:
        # No period named ("how much have I paid to Gopal Pan Shop?") means
        # everything logged -- confirmed live that the model otherwise picked
        # "this month" on its own and reported 1 payment out of many.
        cur.execute("SELECT min(created_at) AS first FROM transactions WHERE user_id = %s", (user_id,))
        first = cur.fetchone()["first"]
        start = first.astimezone(local_tz).replace(hour=0, minute=0, second=0, microsecond=0) if first else today
        last = today
    else:
        try:
            start = datetime.strptime(start_arg, "%Y-%m-%d").replace(tzinfo=local_tz) if start_arg else None
            last = datetime.strptime(end_arg, "%Y-%m-%d").replace(tzinfo=local_tz) if end_arg else today
        except ValueError:
            return {"error": "start_date and end_date must be YYYY-MM-DD"}
        if start is None:
            cur.execute("SELECT min(created_at) AS first FROM transactions WHERE user_id = %s", (user_id,))
            first = cur.fetchone()["first"]
            start = first.astimezone(local_tz).replace(hour=0, minute=0, second=0, microsecond=0) if first else last
    if last < start:
        start, last = last, start
    end = last + timedelta(days=1)  # end_date is inclusive
    keywords = args.get("keywords")
    if isinstance(keywords, str):
        keywords = [keywords]
    rows, total, count, by_category = query_transactions(cur, user_id, start, end, keywords, args.get("category"),
                                                         payment_method=args.get("payment_method"))
    period = f"{start:%Y-%m-%d} to {last:%Y-%m-%d}"
    label = (f"Checked your logged expenses ({period}) · "
             f"{count} {'match' if count == 1 else 'matches'}{' · Rs ' + format(total, ',.0f') if count else ''}")

    # How much of the period the logged data can even speak for: a user who
    # started logging last week has no logged history for last year at all
    # -- confirmed live, where "0 matches" for 2025 was then presented as if
    # it were the answer instead of a gap.
    cur.execute("SELECT min(created_at) AS first FROM transactions WHERE user_id = %s", (user_id,))
    first_logged = cur.fetchone()["first"]
    covered_from = max(start, first_logged) if first_logged else None
    uncovered = first_logged is None or first_logged > start
    try:
        import mail_common
        mail_linked = mail_common.any_enabled() and bool(mail_common.agent_tools(cur, user_id))
    except Exception:
        mail_linked = False

    narrowed = bool(keywords or args.get("category"))
    # Email only when it can add something: part of the period predates
    # logging, or the question is about a specific item. (A plain "today"
    # with nothing logged, inside the logged range, is just Rs 0 -- confirmed
    # live that sending those to email only made the answer slow.) A specific
    # item searches email over the WHOLE period: logging only has what the
    # user typed in, and a flight booked after logging began but never logged
    # was missed (confirmed live). find_purchases flags the email purchases
    # that are already logged, so nothing is counted twice.
    if mail_linked and (uncovered or narrowed):
        gap = (f"The user only started logging expenses on {first_logged:%Y-%m-%d}, so " if first_logged and uncovered
               else "")
        gap_last = (min(end, first_logged) if first_logged and uncovered and count and not narrowed else end) - timedelta(days=1)
        overlaps = bool(first_logged) and gap_last + timedelta(days=1) > first_logged
        words = [w for w in (keywords if isinstance(keywords, list) else []) if isinstance(w, str) and w.strip()][:8]
        topic = " OR ".join(f'"{w.strip()}"' if " " in w.strip() else w.strip() for w in words)
        call = (f"start_date={start:%Y-%m-%d}, end_date={gap_last:%Y-%m-%d}" + (f", query={topic!r}" if topic else ""))
        note = (
            f"{gap}logged expenses can't fully answer this{' for part of the period' if count else ''}. A mailbox IS "
            "connected: do NOT ask the user for permission (it's read-only) -- in this same turn call "
            f"gmail_find_purchases and/or outlook_find_purchases ({call}); they open the emails and return the amounts. "
            "In the answer, list each purchase with its amount and source, say the total comes from emails (bookings "
            "made elsewhere may be missing), "
            + ("" if not count else
               "logged matches come from keyword matching, so first drop any that aren't this item (e.g. a cab or "
               "airport cafe for a flight question) and count only the ones that are; then "
               "combine them with the email results -- add only the email results' `not_logged_total` (purchases "
               "marked already_logged are in the logged amount already), " if overlaps else
               "combine it with the logged amount above (only logged entries that are this item), ")
            + "and offer to log them as expenses."
        )
    elif count == 0:
        note = ("Nothing logged matches this period. Say so plainly (Rs 0); if they paid without logging it, suggest "
                "logging it" + ("." if mail_linked else ", or connecting Gmail/Outlook in Settings so receipts can be checked."))
    else:
        note = "These are only expenses the user logged in the app. Say so if they may have spent more without logging it."

    return {
        "ok": True, "period": period, "total": round(total, 2), "count": count,
        "logging_started": f"{first_logged:%Y-%m-%d}" if first_logged else None,
        "logged_data_covers_from": f"{covered_from:%Y-%m-%d}" if covered_from else None,
        "by_category": by_category,
        "transactions": [{
            "date": r["created_at"].strftime("%Y-%m-%d") if isinstance(r["created_at"], datetime) else str(r["created_at"]),
            "amount": float(r["amount"]), "item": r["item"], "payee": r["payee"],
            "category": r["category"], "payment_method": r["payment_method"],
        } for r in rows],
        "note": note,
        "_activity": {"tool": "query_spending", "icon": "spending", "label": label},
    }


def _tool_make_call(cur, db, user_id, args):
    if not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
        return {"error": "Calling is not configured"}
    friend = _resolve_friend_by_name(cur, user_id, args.get("friend_name"))
    if not friend:
        return {"error": f"No friend named '{args.get('friend_name')}' found"}

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    username = cur.fetchone()["username"]
    category = get_user_personalization(cur, user_id)
    room_name = f"call-{uuid.uuid4().hex[:16]}"

    cur.execute(
        "INSERT INTO calls (initiator_user_id, room_name, category) VALUES (%s, %s, %s) RETURNING id",
        (user_id, room_name, category),
    )
    call_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO call_participants (call_id, user_id, status, joined_at) VALUES (%s, %s, 'joined', now())",
        (call_id, user_id),
    )
    cur.execute(
        "INSERT INTO call_participants (call_id, user_id, status) VALUES (%s, %s, 'invited')",
        (call_id, friend["id"]),
    )
    db.commit()

    token = generate_livekit_token(user_id, username, room_name)
    call_event = {
        "type": "incoming_call", "call_id": call_id, "room_name": room_name,
        "caller_id": user_id, "caller_name": username,
    }
    push_notification(friend["id"], call_event)
    _spawn_background(send_fcm_to_user, 
        friend["id"], title="Incoming call", body=f"{username} is calling...",
        data=call_event, include_notification=False,
    )
    return {
        "ok": True, "friend_name": friend["name"], "call_id": call_id, "room_name": room_name,
        "_action_card": {
            "type": "call", "call_id": call_id, "room_name": room_name,
            "token": token, "livekit_url": os.getenv("LIVEKIT_URL"),
            "friend_name": friend["name"],
        },
    }


def _tool_send_email(cur, db, user_id, args):
    """Known friend, or the user themself -> sends immediately. Arbitrary
    address (a professor, a boss, anyone outside the trust graph) ->
    drafted instead of sent, since that's the case where a wrong guess
    (misread name, wrong tone) actually costs something and can't be
    unsent. Mirrors the Swiggy commerce_actions recommend-then-confirm
    shape -- see /email-drafts/<id>/confirm and /dismiss below."""
    cur.execute("SELECT username, email FROM users WHERE id = %s", (user_id,))
    sender = cur.fetchone()
    from_name = sender["username"] if sender else None
    reply_to = sender["email"] if sender and sender.get("email") else None

    to_email = (args.get("to_email") or "").strip()
    friend_name = args.get("friend_name")
    sends_immediately = False
    if friend_name:
        friend = _resolve_friend_by_name(cur, user_id, friend_name)
        if not friend:
            return {"error": f"No friend named '{friend_name}' found"}
        if not friend.get("email"):
            return {"error": f"{friend['name']} has no registered email"}
        to_email = friend["email"]
        sends_immediately = True
    elif not to_email:
        # Neither given -- the user meant themself ("email me a reminder"),
        # the one other case with no misjudgment risk, same as the friend
        # path above.
        if not reply_to:
            return {"error": "to_email or a known friend_name is required (and this user has no registered email to fall back to)"}
        to_email = reply_to
        sends_immediately = True
    subject = args.get("subject") or "(no subject)"
    body = args.get("body") or ""

    if sends_immediately:
        # Recorded like a draft and sent through the same path, so it has a
        # Message-ID, a Sent-folder copy, and can be checked later.
        _ensure_email_draft_columns(cur, db)
        cur.execute(
            "INSERT INTO email_drafts (user_id, to_email, subject, body, from_name, reply_to, kind) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'direct') RETURNING id",
            (user_id, to_email, subject, body, from_name, reply_to),
        )
        record_id = cur.fetchone()["id"]
        db.commit()
        _, payload = send_email_record(cur, db, user_id, record_id)
        if payload.get("ok"):
            payload["_action_card"] = _email_status_card(cur, payload)
        else:
            # Nothing went out; don't leave a draft card-less row waiting.
            cur.execute("UPDATE email_drafts SET status = 'dismissed', resolved_at = now() WHERE id = %s AND status = 'pending'",
                        (record_id,))
            db.commit()
        return payload

    cur.execute(
        "INSERT INTO email_drafts (user_id, to_email, subject, body, from_name, reply_to) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (user_id, to_email, subject, body, from_name, reply_to),
    )
    draft_id = cur.fetchone()["id"]
    db.commit()
    return {
        "ok": True, "pending": True, "to_email": to_email, "draft_id": draft_id,
        "_action_card": {
            "type": "email_draft", "draft_id": draft_id,
            "to_email": to_email, "subject": subject, "body": body,
        },
    }


def _vehicle_group_key(row):
    """Identity for grouping policy rows into one vehicle -- vehicle_registration
    when present (the real-world identity of a vehicle), falling back to
    label for a policy saved without one."""
    return row["vehicle_registration"] or row["label"] or f"policy #{row['id']}"


def _vehicle_group_label(rows):
    """Human-readable name for a vehicle group, for disambiguation
    messages -- e.g. 'Bike (KA53JF2057)'."""
    sample = rows[0]
    label, reg = sample["label"], sample["vehicle_registration"]
    if label and reg:
        return f"{label} ({reg})"
    return label or reg or f"policy #{sample['id']}"


def _tool_file_vehicle_insurance_claim(cur, db, user_id, args):
    """Drafts a claim email the same way send_email's arbitrary-address
    branch does -- an insurer's claims address is exactly that case (an
    untrusted recipient, where a wrong detail can't be unsent), so this
    reuses email_drafts/EmailDraftCard as-is rather than a new mechanism.
    The only new state is vehicle_insurance_claims, which exists purely so
    the user can later ask about a claim's status; confirm_email_draft/
    dismiss_email_draft (below) flip its status in lockstep with the
    underlying email draft.

    Three-tier resolution, each tier using the same "return an error, let
    the model relay it as a natural follow-up" mechanism as the hard-
    required-fields check below:
    1. Resolve a VEHICLE from vehicle_hint. A hint matching rows across
       more than one vehicle, or matching none while the user has other
       policies on file, returns a disambiguation listing grouped by
       vehicle (so a split own_damage+third_party pair shows as ONE
       vehicle, not two confusing entries) instead of a flat not-found.
    2. Resolve COVERAGE within that vehicle. One policy row -> just use
       it, claim_type is irrelevant and never asked about. Two rows (a
       real own_damage/third_party split, e.g. two different insurers) ->
       use claim_type if given and it matches one of the rows; otherwise
       prefer a 'comprehensive' row if one exists (it covers either case);
       otherwise ask the one clarifying question needed."""
    vehicle_hint = (args.get("vehicle_hint") or "").strip()
    incident_date = (args.get("incident_date") or "").strip()
    description = (args.get("description") or "").strip()
    if not vehicle_hint:
        return {"error": "vehicle_hint is required -- which vehicle/policy is this for?"}
    if not incident_date:
        return {"error": "incident_date is required -- ask the user exactly when this happened"}
    if not description:
        return {"error": "description is required -- ask the user what actually happened"}
    try:
        datetime.fromisoformat(incident_date)
    except ValueError:
        return {"error": f"'{incident_date}' isn't a valid date -- ask the user for the actual date"}

    cur.execute(
        "SELECT * FROM vehicle_insurance_policies WHERE user_id = %s AND "
        "(label ILIKE %s OR insurer_name ILIKE %s OR vehicle_registration ILIKE %s)",
        (user_id, f"%{vehicle_hint}%", f"%{vehicle_hint}%", f"%{vehicle_hint}%"),
    )
    hint_matches = cur.fetchall()

    if not hint_matches:
        cur.execute("SELECT * FROM vehicle_insurance_policies WHERE user_id = %s", (user_id,))
        all_policies = cur.fetchall()
        if not all_policies:
            return {"error": f"No vehicle insurance policy found matching '{vehicle_hint}' -- share a photo of the policy first."}
        groups = {}
        for row in all_policies:
            groups.setdefault(_vehicle_group_key(row), []).append(row)
        labels = ", ".join(_vehicle_group_label(rows) for rows in groups.values())
        return {"error": f"'{vehicle_hint}' doesn't match any vehicle on file -- which one did you mean: {labels}?"}

    groups = {}
    for row in hint_matches:
        groups.setdefault(_vehicle_group_key(row), []).append(row)
    if len(groups) > 1:
        labels = ", ".join(_vehicle_group_label(rows) for rows in groups.values())
        return {"error": f"Found more than one matching vehicle -- which one did you mean: {labels}?"}

    # Pull every policy row for the resolved vehicle, not just whichever
    # ones the hint happened to textually match -- a hint like an insurer
    # name might only match the own_damage leg of a split policy, but the
    # coverage decision below needs to see the third_party leg too.
    vehicle_key = next(iter(groups))
    cur.execute(
        "SELECT * FROM vehicle_insurance_policies WHERE user_id = %s AND "
        "(vehicle_registration = %s OR (vehicle_registration IS NULL AND label = %s))",
        (user_id, vehicle_key, vehicle_key),
    )
    vehicle_policies = cur.fetchall() or groups[vehicle_key]

    if len(vehicle_policies) == 1:
        policy = vehicle_policies[0]
    else:
        comprehensive = next((p for p in vehicle_policies if p["coverage_type"] == "comprehensive"), None)
        claim_type = (args.get("claim_type") or "").strip().lower()
        policy = None
        if claim_type in ("own_damage", "third_party"):
            policy = next((p for p in vehicle_policies if p["coverage_type"] == claim_type), None)
        if not policy:
            policy = comprehensive
        if not policy:
            return {
                "error": (
                    "This vehicle has separate own-damage and third-party policies -- ask the user: was "
                    "your own vehicle damaged, or did this involve someone else's vehicle/property? Then "
                    "call this again with claim_type set to 'own_damage' or 'third_party'."
                )
            }

    location = (args.get("location") or "").strip() or None
    third_party = (args.get("third_party_involved") or "").strip() or None
    fir_number = (args.get("fir_number") or "").strip() or None
    estimated_amount = args.get("estimated_amount")
    estimated_amount = float(estimated_amount) if isinstance(estimated_amount, (int, float)) else None

    cur.execute("SELECT username, email FROM users WHERE id = %s", (user_id,))
    sender = cur.fetchone()

    body_lines = [
        f"Dear {policy['insurer_name']},",
        "",
        f"I would like to file a claim under policy number {policy['policy_number']}"
        + (f" (vehicle {policy['vehicle_registration']})" if policy["vehicle_registration"] else "") + ".",
        "",
        f"Date of incident: {incident_date}",
        f"Description: {description}",
    ]
    if location:
        body_lines.append(f"Location: {location}")
    if third_party:
        body_lines.append(f"Third party involved: {third_party}")
    if fir_number:
        body_lines.append(f"Police FIR number: {fir_number}")
    if estimated_amount is not None:
        body_lines.append(f"Estimated loss/repair amount: {estimated_amount}")
    body_lines += ["", "Please let me know the next steps and any documents required.", "", "Regards,", sender["username"] if sender else ""]
    body = "\n".join(body_lines)
    subject = f"Insurance Claim - Policy {policy['policy_number']}"

    cur.execute(
        "INSERT INTO email_drafts (user_id, to_email, subject, body, from_name, reply_to) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (user_id, policy["claims_email"], subject, body, sender["username"] if sender else None,
         sender["email"] if sender and sender.get("email") else None),
    )
    draft_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO vehicle_insurance_claims "
        "(user_id, policy_id, email_draft_id, incident_date, description, location, "
        "third_party_involved, fir_number, estimated_amount) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (user_id, policy["id"], draft_id, incident_date, description, location,
         third_party, fir_number, estimated_amount),
    )
    db.commit()
    return {
        "ok": True, "pending": True, "draft_id": draft_id,
        "_action_card": {
            "type": "email_draft", "draft_id": draft_id,
            "to_email": policy["claims_email"], "subject": subject, "body": body,
        },
    }


def _tool_get_latest_draft(cur, db, user_id, args):
    """Read-only lookup for the user's most recent still-pending email
    draft (from send_email's arbitrary-address branch or
    file_vehicle_insurance_claim) -- gives the model real text to quote
    verbatim when asked to show/confirm exact drafted content, instead of
    reconstructing it from memory. Confirmed live that a prompt-only
    instruction NOT to fabricate wasn't enough on its own -- the model
    kept inventing a plausible-but-wrong email, complete with placeholder
    text like "[insert policy number]", even when told explicitly not to.
    Giving it an actual tool that returns ground truth is the real fix."""
    cur.execute(
        "SELECT to_email, subject, body, created_at FROM email_drafts "
        "WHERE user_id = %s AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
        (user_id,),
    )
    draft = cur.fetchone()
    if not draft:
        return {"ok": True, "found": False, "message": "No pending draft right now."}
    return {
        "ok": True, "found": True,
        "to_email": draft["to_email"], "subject": draft["subject"], "body": draft["body"],
    }


AGENT_TOOL_DISPATCH = {
    "create_task": lambda cur, db, user_id, args: _tool_create_task(cur, db, user_id, args),
    "message_friend": lambda cur, db, user_id, args: _tool_message_friend(cur, db, user_id, args),
    "log_expense": lambda cur, db, user_id, args: _tool_log_expense(cur, db, user_id, args),
    "query_spending": lambda cur, db, user_id, args: _tool_query_spending(cur, db, user_id, args),
    "make_call": lambda cur, db, user_id, args: _tool_make_call(cur, db, user_id, args),
    "send_email": lambda cur, db, user_id, args: _tool_send_email(cur, db, user_id, args),
    "file_vehicle_insurance_claim": lambda cur, db, user_id, args: _tool_file_vehicle_insurance_claim(cur, db, user_id, args),
    "get_latest_draft": lambda cur, db, user_id, args: _tool_get_latest_draft(cur, db, user_id, args),
    "send_email_draft": lambda cur, db, user_id, args: _tool_send_email_draft(cur, db, user_id, args),
    "check_email_status": lambda cur, db, user_id, args: _tool_check_email_status(cur, db, user_id, args),
}

# 6: a spending question answered from email needs query_spending -> mail
# search(es) -> read receipts -> answer, sometimes across two providers.
# Only chains that long ever use the extra rounds; past the cap the loop
# asks for a final answer explicitly (see run_agent_tool_loop).
AGENT_LOOP_MAX_TURNS = 6


def run_agent_tool_loop(cur, db, user_id, messages):
    """Drives up to AGENT_LOOP_MAX_TURNS rounds of tool-calling on top of
    call_llm_with_tools: dispatches every tool_call the model returns,
    feeds each result back as a `tool` message, and stops as soon as a
    turn comes back with no tool_calls (that message's content is the
    final reply). Returns (reply_text, action_cards, created_task).

    action_cards is a list, not a single card -- one request can
    legitimately trigger several staged actions at once (e.g. "log this
    expense AND message Kunal about it AND email the same update"), each
    with its own card. Collecting only the last one silently dropped every
    earlier action's card, so there was nothing on screen to confirm/send
    for anything but the final tool call.

    created_task is surfaced so the caller can skip the separate
    trigger_reminder_extraction background pass for this same message --
    without it, a single "remind me to..." could create two tasks: one
    from this loop's create_task call, one from that older regex-triggered
    extraction path.

    reply_meta (4th value) is None unless an optional integration's tool
    ran -- then it's what the client shows alongside the reply (which tools
    ran, which emails it drew on; see outlook.adapter.build_reply_meta)."""
    action_cards = []
    created_task = False
    tool_activity, mail_sources = [], []
    messages = list(messages)

    # Mailbox tools (Outlook/Gmail, via mail_common) ride along only for the
    # mailboxes this user has actually linked -- with every MAIL flag off,
    # or nothing linked, this is exactly AGENT_TOOLS, unchanged.
    tools, extra_handler = AGENT_TOOLS, (lambda name: None)
    try:
        import mail_common
        mail_tools = mail_common.agent_tools(cur, user_id) if mail_common.any_enabled() else []
        if mail_tools:
            tools, extra_handler = AGENT_TOOLS + mail_tools, mail_common.get_tool_handler
    except Exception as e:
        print(f"[mail] tool setup failed, continuing without mail tools: {e!r}")

    for _ in range(AGENT_LOOP_MAX_TURNS):
        message = call_llm_with_tools(messages, tools)
        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            if (message.get("content") or "").strip():
                return message.get("content"), action_cards, created_task, _build_reply_meta(tool_activity, mail_sources)
            break  # an empty answer: ask for one explicitly below, never return a blank reply

        messages.append(message)
        for call in tool_calls:
            fn = (call.get("function") or {})
            name = fn.get("name")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args else {}
                except ValueError:
                    args = {}
            else:
                args = raw_args or {}

            args = _attach_source_email(_strip_nul(args), mail_sources)
            handler = AGENT_TOOL_DISPATCH.get(name) or extra_handler(name)
            if not handler:
                result = {"error": f"Unknown tool '{name}'"}
            else:
                try:
                    result = handler(cur, db, user_id, args)
                except Exception as e:
                    db.rollback()
                    result = {"error": str(e)}

            if name == "create_task" and result.get("ok"):
                created_task = True
            if name in ("send_email", "send_email_draft", "check_email_status"):
                # Read by _email_claim_backstop after the reply is written.
                outcomes = g.setdefault("email_outcomes", [])
                outcomes.append({"tool": name, "ok": bool(result.get("ok")), "status": result.get("status")})
            card = result.pop("_action_card", None)
            if card:
                action_cards.append(card)
            activity = result.pop("_activity", None)
            if isinstance(activity, list):  # one line per mailbox (multi-account mail tools)
                tool_activity.extend(a for a in activity if a)
            elif activity:
                tool_activity.append(activity)
            mail_sources.extend(result.pop("_mail_sources", None) or [])

            # tool_call_id: OpenAI-style providers (NVIDIA, Groq) match each result to its call.
            messages.append({"role": "tool", "content": json.dumps(result),
                             **({"tool_call_id": call["id"]} if call.get("id") else {})})

    # Ran out of turns (or got an empty answer). A bare call_llm on a transcript ending in tool
    # results came back EMPTY (confirmed live: flight-spend questions that
    # read several receipts showed the user a blank reply), so tell the
    # model explicitly to answer now, and never hand back nothing.
    messages.append({"role": "user", "content": (
        "You've used all your tool calls. Answer my original question now, using only the tool results above. "
        "Say what you found and what you couldn't check. Do not call any tools."
    )})
    final = ""
    try:
        final = (call_llm(messages) or "").strip()
    except Exception as e:
        print(f"[agent] final answer call failed: {e!r}")
    if not final:
        final = ("I looked through what I could, but couldn't put together a complete answer this time. "
                 "Try asking about a narrower period or a specific merchant.")
    return final, action_cards, created_task, _build_reply_meta(tool_activity, mail_sources)


def _build_reply_meta(tool_activity, mail_sources):
    if not tool_activity and not mail_sources:
        return None
    try:
        from mail_common import build_reply_meta
        return build_reply_meta(tool_activity, mail_sources)
    except Exception:
        return None  # display-only extra, never worth failing a reply over


# Strips a leading <think>...</think> reasoning block some models (e.g. Groq's
# qwen/qwen3.8-27b, used by call_groq_vision below) prepend to their own
# answer -- confirmed via a live test call that the chain-of-thought lands
# inline in the same content string, not a separate field. Without this, that
# reasoning monologue would end up stored as part of raw_transcript/the chat
# reply instead of just the actual answer.
_THINK_BLOCK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)


def _strip_think_block(text):
    return _THINK_BLOCK_RE.sub("", text or "").strip()


def call_groq_vision(image_bytes, mimetype, instruction):
    """Reads an image (receipt, policy card, note) with a vision model.
    Provider and model come from llm/config.py, job "vision" (Groq first,
    NVIDIA as backup); the name is kept for existing callers."""
    b64 = base64.b64encode(image_bytes).decode("ascii")
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": instruction},
            {"type": "image_url", "image_url": {"url": f"data:{mimetype};base64,{b64}"}},
        ],
    }]
    # Confirmed live: a dense table (a real insurance policy's premium
    # breakdown) sent the model into a degenerate loop, repeating one line
    # dozens of times and never reaching the SUMMARY/TRANSACTION/POLICY
    # sections at all. frequency_penalty discourages exactly this. max_tokens
    # was briefly 3000 as a hard backstop, but that truncated legitimate long
    # multi-page documents mid-section (confirmed live) -- _looks_degenerate
    # is the real backstop against a runaway loop regardless of the cap.
    content = llm.text(messages, job="vision", temperature=0.2, frequency_penalty=0.4, max_tokens=6000)
    return _strip_think_block(content)


IMAGE_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
IMAGE_MAX_DIMENSION = 1600


def _prepare_image_for_vision(file_storage):
    """Validates and normalizes an uploaded image before it's sent to Groq.
    Raises ValueError with a user-facing message on anything invalid.

    Saves to a temp file first (same tempfile.mkstemp()+.save() pattern
    already used for audio uploads, e.g. upload_own_call_recording above)
    rather than reading straight into memory, so Pillow can stream from disk.
    The temp file is always removed in `finally` -- raw image bytes are never
    persisted anywhere, matching how audio uploads are consumed then
    discarded rather than stored long-term.

    Client-supplied mimetype can't be trusted alone (a renamed file can claim
    any Content-Type) -- Image.open(...).verify() is what actually rejects
    non-image bytes. verify() invalidates the file object afterward, so the
    image is reopened before any further use."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    fd, tmp_path = tempfile.mkstemp(prefix="img_vision_", suffix=".upload")
    with os.fdopen(fd, "wb") as f:
        file_storage.save(f)
    try:
        try:
            with Image.open(tmp_path) as verify_img:
                verify_img.verify()
        except (UnidentifiedImageError, OSError):
            raise ValueError("Could not read that as an image")

        with Image.open(tmp_path) as img:
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGB")
            img.thumbnail((IMAGE_MAX_DIMENSION, IMAGE_MAX_DIMENSION))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            return buffer.getvalue(), "image/jpeg"
    finally:
        os.remove(tmp_path)


def extract_json(text):
    """Best-effort extraction of a JSON object from an LLM text response."""
    text = text.strip()
    text = re.sub(r"^```json\s*|^```\s*|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except ValueError:
            return None
    return None


# Cost knobs: larger batch = fewer LLM calls (less repeated system-prompt
# overhead); higher word floor = skip calls on trivially short/filler batches.
BACKGROUND_ANALYSIS_BATCH_SIZE = int(os.getenv("BACKGROUND_ANALYSIS_BATCH_SIZE", "12"))
MIN_WORDS_FOR_ANALYSIS = int(os.getenv("MIN_WORDS_FOR_ANALYSIS", "8"))

def build_analysis_prompt(personalization=DEFAULT_PERSONALIZATION, persona_context=""):
    # Injecting the real current time lets the model resolve relative phrases
    # ("Friday", "tomorrow", "in an hour") into an actual timestamp we can
    # schedule a browser reminder against -- without this, "due_date" is just
    # a display string with nothing a scheduler could act on.
    now_local = datetime.now().astimezone()
    mode_guidance = PERSONALIZATION_GUIDANCE[normalize_personalization(personalization)]
    persona_line = f"\n{persona_context}\n" if persona_context else ""
    return f"""Today is {now_local.strftime('%A, %Y-%m-%d')}, current time {now_local.strftime('%H:%M %Z')}.

{mode_guidance}
{persona_line}
Extract from this conversation transcript:
1. "tasks": action items/commitments. Each:
   - description (<20 words, your own words)
   - owner (if stated/implied, else null)
   - due_date: short human phrase as said/implied (e.g. "Friday", "tonight"), else null
   - reminder_at: ONLY if a specific date and/or time is stated or clearly implied, resolve it \
against today's date above and return exact ISO 8601 "YYYY-MM-DDTHH:MM:SS" (assume 09:00:00 if a \
day is given with no time). Else null. Do not guess if nothing time-related was said.
2. "speakers": per speaker label, up to 3 short behavioral observations grounded only in what \
they said/how they said it (e.g. "proposed the deadline", "hedged twice"). No diagnoses or \
clinical/mental-health terms, no motive speculation.
3. "mood": one object describing the overall emotional tone of THIS transcript for the person \
recording it -- "label" (a single plain word, e.g. "happy", "stressed", "calm", "frustrated", \
"excited", "neutral", "sad", "anxious") and "score" (0.0-1.0 intensity/confidence). Base this \
only on tone and word choice actually present, no diagnoses.
4. "topics": at most 5 short (1-4 word) topic keywords covering what THIS transcript was actually \
about (e.g. "budget approval", "kitchen sink", "weekend plans") -- always extracted independently \
of "questions" below, not a fallback for when there's no question. Empty list if nothing distinct \
came up.
5. "questions": at most 5 short, tappable follow-up questions worth asking the assistant next, \
matching the mode above -- a clear, directly-answerable question actually raised or clearly \
implied in THIS transcript, phrased as that question (e.g. "What's the budget cap?"). Empty list \
if none are clearly raised/implied -- do not invent generic questions just to fill this.

Reply with ONLY this JSON, no preamble/fences:
{{"tasks": [{{"description": "", "owner": null, "due_date": null, "reminder_at": null}}], \
"speakers": [{{"label": "", "observations": [""]}}], \
"mood": {{"label": "neutral", "score": 0.5}}, "topics": [""], "questions": [""]}}
Empty lists if none found. "mood" is always required."""


# Cap how much transcript gets sent for titling -- a topic is normally clear
# from the opening portion, and this keeps the call cheap even for a very
# long session.
TITLE_MAX_CHARS = 6000


def generate_conversation_title(raw_transcript):
    """Asks the LLM for a short (3-4 word) title. Returns None on any
    failure (missing key, empty transcript, unparseable reply) so the
    caller can simply leave the existing title (typically null/"Untitled
    conversation" in the UI) untouched rather than erroring."""
    text = (raw_transcript or "").strip()
    if not text:
        return None
    try:
        content = call_llm([
            {"role": "system", "content": (
                "Reply with ONLY a short title for this conversation transcript -- "
                "3 to 4 words maximum, no quotes, no trailing punctuation, no preamble. "
                "Capture its main topic or purpose."
            )},
            {"role": "user", "content": text[:TITLE_MAX_CHARS]},
        ])
    except Exception:
        return None
    title = (content or "").strip().strip('"').strip("'")
    title = title.splitlines()[0].strip() if title else ""
    return title[:80] or None


@ops_tasks.tracked("conversation_titling")
def run_conversation_titling(user_id, conversation_id, raw_transcript):
    """Runs in its own thread with its own pooled connection, same pattern
    as run_background_analysis -- generating the title is an LLM call and
    shouldn't hold up the websocket teardown it's triggered from."""
    title = generate_conversation_title(raw_transcript)
    if not title:
        ops_tasks.fail("no title generated")
        return
    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        # title IS NULL guards against overwriting a title this ran on
        # before (or one a user renames, if that's ever added later).
        cur.execute(
            "UPDATE conversations SET title = %s WHERE id = %s AND title IS NULL",
            (title, conversation_id),
        )
        updated = cur.rowcount > 0
        conn.commit()
        cur.close()
        if updated:
            cache_delete(f"user:{user_id}:conversation:{conversation_id}", f"user:{user_id}:conversations")
    except Exception as e:
        print(f"[run_conversation_titling] DB error: {e!r}")
        ops_tasks.fail(f"DB error: {e!r}")
        conn.rollback()
    finally:
        release_raw_connection(conn)


def assign_shared_call_title(call_id, user_id, conversation_id, raw_transcript):
    """Call-flow equivalent of run_conversation_titling, but every
    participant in a call shares one title instead of each independently
    asking the LLM (and getting different wording for what's the same
    conversation). Whichever participant's own scope=own recording finishes
    processing first generates the title and claims it on calls.shared_title
    (the `WHERE shared_title IS NULL` guard means only one caller's UPDATE
    can ever actually claim it, even if two arrive at nearly the same time);
    everyone after just reuses whatever's already claimed there."""
    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT shared_title FROM calls WHERE id = %s", (call_id,))
        row = cur.fetchone()
        title = row[0] if row else None

        if not title:
            title = generate_conversation_title(raw_transcript)
            if not title:
                return
            cur.execute(
                "UPDATE calls SET shared_title = %s WHERE id = %s AND shared_title IS NULL RETURNING id",
                (title, call_id),
            )
            if cur.fetchone() is None:
                # Someone else claimed it between our SELECT and UPDATE --
                # use theirs instead of forking into two different titles.
                cur.execute("SELECT shared_title FROM calls WHERE id = %s", (call_id,))
                title = cur.fetchone()[0]

        cur.execute(
            "UPDATE conversations SET title = %s WHERE id = %s AND title IS NULL",
            (title, conversation_id),
        )
        updated = cur.rowcount > 0
        conn.commit()
        if updated:
            cache_delete(f"user:{user_id}:conversation:{conversation_id}", f"user:{user_id}:conversations")
    except Exception as e:
        print(f"[assign_shared_call_title] DB error: {e!r}")
        conn.rollback()
    finally:
        release_raw_connection(conn)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    # Serves the built React app (frontend/, built via `npm run build` into
    # static/app/). Built JS/CSS live under /static/app/assets and are
    # already served by Flask's default static handling -- only
    # index.html itself needs this dedicated route.
    react_index = os.path.join(app.static_folder, "app", "index.html")
    if os.path.exists(react_index):
        return send_from_directory(os.path.join(app.static_folder, "app"), "index.html")
    return render_template("index.html")


@app.route("/sw.js")
def service_worker():
    # Served from root (not /static/sw.js) so its default scope covers the
    # whole app -- a service worker's scope is capped at its own URL path.
    return send_from_directory(
        app.static_folder, "sw.js", mimetype="application/javascript"
    )


def _transcribe_with_deepgram(audio_bytes, content_type):
    """Original transcription path -- unchanged from before USE_GROQ_STT
    existed. Diarized, so returns "Speaker N: text" lines plus per-line
    segments with timing."""
    api_key = os.getenv("DEEPGRAM_API_KEY")
    if not api_key:
        raise RuntimeError("Missing DEEPGRAM_API_KEY")
    resp = requests.post(
        "https://api.deepgram.com/v1/listen",
        params={"diarize": "true", "punctuate": "true", "utterances": "true", "model": "nova-2"},
        headers={"Authorization": f"Token {api_key}", "Content-Type": content_type or "audio/webm"},
        data=audio_bytes,
        timeout=120,
    )
    resp.raise_for_status()
    body = resp.json()
    _meter_stt("deepgram", (body.get("metadata") or {}).get("duration"), audio_bytes)
    utterances = (body.get("results") or {}).get("utterances") or []
    lines, segments = [], []
    for utt in utterances:
        text = (utt.get("transcript") or "").strip()
        if not text:
            continue
        speaker_label = f"Speaker {utt.get('speaker', 0)}"
        lines.append(f"{speaker_label}: {text}")
        segments.append({"speaker": speaker_label, "text": text, "start": utt.get("start"), "end": utt.get("end")})
    return "\n".join(lines), segments


def _sniff_audio_ext(audio_bytes):
    """File extension from the audio's magic bytes, or None if unrecognised."""
    head = audio_bytes[:12]
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    # MPEG audio frame sync; layer bits 00 is ADTS AAC, not MP3 -- left as
    # None so the mimetype decides (and Deepgram is the fallback).
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06)):
        return "mp3"
    return None


_GROQ_EXT_BY_MIMETYPE = {
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
}


def _transcribe_with_groq(audio_bytes, content_type):
    """Groq's Whisper endpoint has no speaker diarization. The mobile call-
    recording path this matters most for (process_own_call_recording_job)
    already uploads one file per participant -- each file is single-speaker
    to begin with, so diarization was never actually needed there. Every
    result is attributed to a single "Speaker 0" label so downstream code
    (which expects the "Speaker N: text" convention everywhere) keeps
    working unchanged; the legacy multi-speaker mixed-stream web path
    (upload_call_recording) does lose real speaker separation when this
    flag is on, since Groq has no way to tell speakers apart in one file."""
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GROQ_API_KEY")
    # Groq (like the OpenAI Whisper API it mirrors) infers the audio format
    # from the uploaded filename's extension -- a bare filename with no
    # extension gets rejected outright with a 400, so this can't just be a
    # fixed placeholder like the other providers tolerate.
    mimetype = (content_type or "audio/webm").split(";")[0].strip().lower()
    # The bytes decide the extension when they're recognisable: clients don't
    # always label uploads (Dio on iOS sends application/octet-stream for the
    # chat mic's .m4a, which the mimetype map alone would have named .webm).
    ext = _sniff_audio_ext(audio_bytes) or _GROQ_EXT_BY_MIMETYPE.get(mimetype, "webm")
    resp = requests.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {api_key}"},
        files={"file": (f"audio.{ext}", io.BytesIO(audio_bytes), mimetype)},
        # verbose_json: same text, plus the audio's duration for the usage meter.
        data={"model": "whisper-large-v3-turbo", "response_format": "verbose_json"},
        timeout=120,
    )
    if resp.status_code >= 400:
        print(f"[stt] Groq {resp.status_code} for {len(audio_bytes)} bytes as .{ext} ({mimetype}): {resp.text[:300]}")
    resp.raise_for_status()
    body = resp.json()
    _meter_stt("groq", body.get("duration"), audio_bytes)
    text = (body.get("text") or "").strip()
    if not text:
        return "", []
    return f"Speaker 0: {text}", [{"speaker": "Speaker 0", "text": text, "start": None, "end": None}]


def _meter_stt(provider, duration, audio_bytes):
    """Usage meter (billing/meter.py): seconds transcribed. When the provider
    doesn't say, estimated from the file size (~64 kbit/s) and marked so."""
    try:
        seconds = float(duration) if duration else len(audio_bytes) / 8000
        _billing_meter.stt(provider, seconds, estimated=not duration)
    except Exception as e:  # noqa: BLE001 -- metering never fails a transcription
        print(f"[billing.meter] stt not recorded ({e!r})")


def transcribe_audio_bytes(audio_bytes, content_type):
    """Central transcription entrypoint -- every audio-to-text call site in
    this app routes through here. USE_GROQ_STT=true in .env sends audio to
    Groq's Whisper API (multilingual/Hinglish/code-switch friendly, no
    diarization); false or unset reverts to the original Deepgram nova-2
    path with no other code changes needed. Returns (raw_transcript,
    segments); raises RuntimeError for a missing API key or lets
    requests.RequestException/HTTPError propagate for the caller to handle."""
    if os.getenv("USE_GROQ_STT", "false").strip().lower() == "true":
        try:
            return _transcribe_with_groq(audio_bytes, content_type)
        except requests.HTTPError as e:
            # Groq refusing a file it can't decode (4xx) shouldn't cost the
            # user their recording when Deepgram, which accepts more
            # container variants, is configured too.
            status = e.response.status_code if e.response is not None else None
            if not (status and 400 <= status < 500 and status not in (401, 429) and os.getenv("DEEPGRAM_API_KEY")):
                raise
            print(f"[stt] Groq refused the audio ({status}); retrying with Deepgram")
            return _transcribe_with_deepgram(audio_bytes, content_type)
    return _transcribe_with_deepgram(audio_bytes, content_type)


def _hours_limit_response(user_id, key):
    """402 when the person's plan hours for this month are used up
    (billing/; only when BILLING_ENFORCE=true), else None."""
    import billing
    msg = billing.over_limit(user_id, key)
    if not msg:
        return None
    return jsonify({"error": msg, "kind": key, "upgrade": "/pricing"}), 402


@app.route("/transcribe", methods=["POST"])
@login_required
def transcribe_audio():
    """Send a recorded audio clip for transcription (Groq or Deepgram, see
    transcribe_audio_bytes/USE_GROQ_STT) and return a speaker-labeled
    transcript in the "Name: text" convention used elsewhere in this app."""
    if "audio" not in request.files:
        return jsonify({"error": "No audio file uploaded"}), 400

    audio_file = request.files["audio"]
    audio_bytes = audio_file.read()
    content_type = audio_file.mimetype or "audio/webm"
    # Plan hours apply to recordings, not short voice notes (~2 min at 64 kbit/s).
    if len(audio_bytes) > 1_000_000:
        blocked = _hours_limit_response(current_user_id(), "record_hours_month")
        if blocked:
            return blocked

    try:
        transcript_text, segments = transcribe_audio_bytes(audio_bytes, content_type)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"Transcription error: {e}"}), status
    except requests.RequestException as e:
        return jsonify({"error": f"Could not reach transcription service: {e}"}), 502

    return jsonify({"transcript": transcript_text, "segments": segments})


@app.route("/save", methods=["POST"])
@login_required
def save_conversation():
    data = request.get_json(silent=True) or {}
    raw_transcript = (data.get("transcript") or "").strip()
    title = (data.get("title") or "").strip() or None

    if not raw_transcript:
        return jsonify({"error": "Transcript is required"}), 400

    db = get_db()
    cur = dict_cursor(db)
    user_id = current_user_id()
    cur.execute(
        "INSERT INTO conversations (user_id, title, raw_transcript) "
        "VALUES (%s, %s, %s) RETURNING id",
        (user_id, title, raw_transcript),
    )
    conversation_id = cur.fetchone()["id"]
    db.commit()
    cache_delete(f"user:{user_id}:conversations")
    return jsonify({"conversation_id": conversation_id})


def _apply_tags_questions_setting(user_id, topics, questions):
    """Blanks topics/questions if this user has turned off "tags/questions
    in conversations" -- suppresses what's SHOWN, not the extraction itself
    (topics/questions come from the same shared LLM call as tasks/speakers/
    mood in both call sites below, so there's no separate call to skip).
    Defaults to showing them if the nudges module/table isn't available for
    any reason -- this is a pre-existing, user-visible feature, so its
    absence must never look like a bug caused by an unrelated optional
    module. Shared by run_background_analysis and /analyze -- both surface
    topics/questions to the user, so both respect this setting."""
    try:
        from nudges.nudge_engine import get_user_settings
        if not get_user_settings(user_id)["tags_questions_enabled"]:
            return [], []
    except Exception:
        pass
    return topics, questions


@ops_tasks.tracked("transcript_analysis")
def run_background_analysis(user_id, conversation_id, delta_text, push):
    """Runs in its own thread with its own pooled connection -- Flask's
    request-scoped `g` connection can't be shared across threads. Extracts
    tasks + behavioral observations from just the new lines since the last
    pass (not the whole conversation), then pushes a summary back over the
    websocket so the UI can show it without the user clicking Analyze."""
    if not delta_text.strip():
        ops_tasks.ignore()
        return

    conn = get_raw_connection()
    try:
        pcur = dict_cursor(conn)
        mode = get_user_personalization(pcur, user_id)
        persona_context = build_persona_context(get_user_persona(pcur, user_id))
    finally:
        release_raw_connection(conn)

    try:
        content = call_llm([
            {"role": "system", "content": build_analysis_prompt(mode, persona_context)},
            {"role": "user", "content": delta_text},
        ])
    except Exception as e:
        ops_tasks.fail(f"LLM call failed: {e!r}")
        return

    parsed = extract_json(content)
    if not parsed:
        ops_tasks.fail("LLM reply was not valid JSON")
        return

    tasks = parsed.get("tasks") or []
    speakers = parsed.get("speakers") or []
    mood = parsed.get("mood") or {}
    topics = [t for t in (parsed.get("topics") or []) if isinstance(t, str) and t.strip()][:5]
    questions = [q for q in (parsed.get("questions") or []) if isinstance(q, str) and q.strip()][:5]
    topics, questions = _apply_tags_questions_setting(user_id, topics, questions)

    # TEMPORARY diagnostic -- why aren't topics/questions showing up even
    # when tasks are, for the live background_update path. Remove once
    # resolved.
    try:
        with open("topics_debug.log", "a", encoding="utf-8") as f:
            f.write(
                f"\n--- {datetime.now().isoformat()} user={user_id} conv={conversation_id} ---\n"
                f"delta_text={delta_text!r}\n"
                f"raw_llm_content={content!r}\n"
                f"parsed_topics={parsed.get('topics')!r} parsed_questions={parsed.get('questions')!r}\n"
                f"final_topics={topics!r} final_questions={questions!r}\n"
            )
    except Exception as e:
        print(f"[topics_debug] failed to write log: {e!r}")

    mood_label = (mood.get("label") or "").strip()

    conn = get_raw_connection()
    created_tasks = []
    notify_mood_friend_ids = []
    try:
        cur = conn.cursor()
        cur.execute("SELECT category FROM conversations WHERE id = %s", (conversation_id,))
        category_row = cur.fetchone()
        category = _first_value(category_row) or "personal"
        for task in tasks:
            description = (task.get("description") or "").strip()
            if not description:
                continue
            cur.execute(
                "INSERT INTO tasks (user_id, conversation_id, description, owner, due_date, reminder_at, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open') RETURNING id",
                (user_id, conversation_id, description, task.get("owner"), task.get("due_date"),
                 normalize_reminder_at(task.get("reminder_at"))),
            )
            created_tasks.append((cur.fetchone()[0], description))
        for speaker in speakers:
            label = (speaker.get("label") or "").strip()
            if not label:
                continue
            profile_id = get_or_create_profile_id(cur, user_id, label)
            record_profile_category(cur, profile_id, category)
            record_profile_conversation(cur, profile_id, conversation_id)
            for obs in speaker.get("observations") or []:
                obs = (obs or "").strip()
                if not obs:
                    continue
                cur.execute(
                    "INSERT INTO personality_notes (user_id, conversation_id, speaker_label, profile_id, observation) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (user_id, conversation_id, label, profile_id, obs),
                )
        if mood_label:
            bucket_start, bucket_end = mood_bucket_bounds()
            cur.execute(
                "SELECT 1 FROM mood_logs WHERE user_id = %s AND created_at >= %s AND created_at < %s LIMIT 1",
                (user_id, bucket_start, bucket_end),
            )
            is_first_in_bucket = cur.fetchone() is None
            cur.execute(
                "INSERT INTO mood_logs (user_id, conversation_id, mood_label, mood_score) "
                "VALUES (%s, %s, %s, %s)",
                (user_id, conversation_id, mood_label, mood.get("score")),
            )
            if is_first_in_bucket:
                cur.execute("SELECT friend_id FROM friendships WHERE user_id = %s", (user_id,))
                notify_mood_friend_ids = [r[0] for r in cur.fetchall()]
        conn.commit()
        cur.close()
    except Exception as e:
        print(f"[run_background_analysis] DB error: {e!r}")
        ops_tasks.fail(f"DB error: {e!r}")
        conn.rollback()
        created_tasks = []
        notify_mood_friend_ids = []
    finally:
        release_raw_connection(conn)

    for task_id, description in created_tasks:
        push_notification(user_id, {
            "type": "task_created", "task_id": task_id, "description": description,
            "conversation_id": conversation_id,
        })
        _spawn_background(send_fcm_to_user, 
            user_id, title="New task", body=description,
            data={"type": "task_created", "task_id": task_id, "conversation_id": conversation_id},
        )

    if notify_mood_friend_ids:
        notify_friends_of_mood_update(user_id, mood_label, notify_mood_friend_ids)

    push({
        "type": "background_update", "tasks_found": len(tasks), "speakers_found": len(speakers),
        "topics": topics, "questions": questions,
    })


# Cheap pre-filter before spending an LLM call on reminder detection below --
# most chat messages aren't a reminder request at all, so this must be cheap
# and skip the vast majority of traffic (same role as ei_adapter.py's
# is_closing_acknowledgment/is_probably_just_a_question).
_REMINDER_INTENT_RE = re.compile(
    r"\bremind(?:er|ers)?\b|\bdon'?t let me forget\b", re.IGNORECASE
)

# Guards /chat/global's own no-context short-circuit (below) from skipping
# the agent tool loop entirely -- without this, a brand-new user with zero
# saved conversations asking "remind me to call mom" or "message Priya..."
# would just get the canned "I don't have any past conversations" reply and
# no task/message/call would ever happen. Deliberately broad (a false
# positive just costs one extra tool-loop call; a false negative silently
# breaks the feature), unlike _REMINDER_INTENT_RE above which only gates an
# optional background extraction pass.
_AGENT_ACTION_INTENT_RE = re.compile(
    r"\bremind(?:er|ers)?\b|\btask\b|\bto-?do\b|\bcall\b|\bmessage\b|\btell\b|\be-?mail\b|\bschedule\b",
    re.IGNORECASE,
)

# See the deterministic-backstop comment at its one call site in
# chat_global below -- catches the literal tell of fabricated drafted
# content (template placeholder brackets), regardless of why it happened.
_FABRICATED_PLACEHOLDER_RE = re.compile(r"\[(insert|your)\b", re.IGNORECASE)

# Model-internal citation markers -- lenticular brackets (never used in
# normal prose), optionally preceded by spaces.
_TOOL_CITATION_RE = re.compile(r"[ \t]*【[^】\n]{0,400}】")

# The assistant saying an email went out ("already sent", "I've sent it",
# "has been sent", "email sent"). Deliberately narrow: "Oracle sent you a
# reminder" or "was sent on 3 Oct" (reading someone's mail) must not match.
_EMAIL_SENT_CLAIM_RE = re.compile(
    r"\b(?:already\s+(?:been\s+)?sent"
    r"|I(?:'ve|\s+have)?\s+(?:already\s+|just\s+|now\s+|successfully\s+)?sent"
    r"|(?:has|have)\s+(?:already\s+|now\s+|just\s+|successfully\s+)?been\s+(?:successfully\s+)?(?:sent|delivered)"
    r"|e-?mail\s+(?:was\s+|is\s+)?(?:successfully\s+)?sent)\b",
    re.IGNORECASE,
)
_EMAIL_WORD_RE = re.compile(r"\be-?mail|\bmail\b", re.IGNORECASE)
_NEGATION_RE = re.compile(r"\b(?:not|never|yet\s+to)\b|n't\b", re.IGNORECASE)


def _claims_email_sent(reply):
    if not reply or not _EMAIL_WORD_RE.search(reply):
        return False
    for m in _EMAIL_SENT_CLAIM_RE.finditer(reply):
        if not _NEGATION_RE.search(reply[max(0, m.start() - 30):m.end()]):
            return True
    return False


def _email_claim_backstop(cur, db, user_id, reply, outcomes):
    """Deterministic check, not just a prompt rule -- confirmed live: asked
    to "send it", the model answered "already sent" while the Oracle draft
    sat unsent, because nothing in chat could send a draft. If the reply
    says an email went out but no tool sent (or confirmed) one this turn,
    replace it with what the record and mailbox actually say."""
    if not _claims_email_sent(reply):
        return reply
    if any(o["ok"] and o.get("status") == "sent" for o in outcomes):
        return reply
    _ensure_email_draft_columns(cur, db)
    cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE user_id = %s "
                f"ORDER BY created_at DESC LIMIT 1", (user_id,))
    latest = cur.fetchone()
    if latest and latest["status"] == "pending":
        return (f"Correction: the email to {latest['to_email']} (“{latest['subject']}”) has NOT been sent "
                "yet. It is still a draft. Tap Send on the card, or tell me “send it” and I’ll send it "
                "and check that it reached the Sent folder.")
    if latest and latest["status"] == "sent":
        return "I checked the mailbox: " + check_email_record(cur, db, user_id, latest)["verdict"]
    return ("I can’t confirm that any email was sent: there is no sent email on record. "
            "Tell me what to send and I’ll draft it for you to approve.")

REMINDER_EXTRACTION_PROMPT_TEMPLATE = """Today is {today}, current time {now}.

The user just said this in chat. Determine whether they're asking to be reminded of one or more things (tasks, events, commitments, deadlines) -- not just using the word "remind" in passing. There can be MORE than one -- e.g. a list of exams/classes/bills where they asked for a reminder for each -- extract one entry per distinct thing to remind about, never one combined summary covering several of them.

For each one, extract:
- description: short (<20 words) description of what to be reminded about, in your own words
- due_date: short human phrase as said/implied (e.g. "Saturday", "tonight"), else null
- reminder_at: resolve any date/time phrase against today's date above into exact ISO 8601 "YYYY-MM-DDTHH:MM:SS" (assume 09:00:00 if only a day is given, no time). Else null. Do not guess if nothing time-related was said.

If this is not a genuine reminder request, or you can't identify any specific things to remind about, reply with {{"reminders": []}}.

The user's message:
{message}

Reply with ONLY this JSON, no preamble/fences:
{{"reminders": [{{"description": "", "due_date": null, "reminder_at": null}}]}}"""


@ops_tasks.tracked("reminder_extraction")
def trigger_reminder_extraction(user_id, message_content) -> None:
    """Fire-and-forget, mirrors trigger_chat_feedback_extraction exactly --
    call from a background thread right after /chat or /chat/global has
    already sent its reply, so "remind me to X on Saturday" typed in chat
    becomes a real task with a resolved reminder_at, without adding latency
    to the user-facing response. Once inserted, _check_overdue_tasks
    (nudges/nudge_engine.py) and email_reminder_worker (above) already pick
    it up automatically off reminder_at/status -- nothing else needed.

    Extracts a LIST of reminders, not just one -- e.g. a photo of a class/exam
    schedule with "remind me about each of these" needs one task per item, not
    one task summarizing all of them. Ordinary single-reminder chat messages
    just produce a one-item list, so this is a strict generalization, not a
    behavior change for existing callers.

    Never raises and never blocks -- same reasoning as
    trigger_chat_feedback_extraction: this always runs after the chat
    response is already on its way, so a failure here must never surface to
    the user."""
    message_content = (message_content or "").strip()
    if not user_id or not message_content or not _REMINDER_INTENT_RE.search(message_content):
        ops_tasks.ignore()  # most chat messages: not a reminder request, no LLM call
        return

    try:
        now_local = datetime.now().astimezone()
        prompt = REMINDER_EXTRACTION_PROMPT_TEMPLATE.format(
            today=now_local.strftime("%A, %Y-%m-%d"),
            now=now_local.strftime("%H:%M %Z"),
            message=message_content,
        )
        content = call_llm([{"role": "user", "content": prompt}])
        parsed = extract_json(content)
        reminders = (parsed or {}).get("reminders") or []
        if not reminders:
            return

        conn = get_raw_connection()
        created = []
        try:
            cur = conn.cursor()
            for item in reminders:
                description = (item.get("description") or "").strip()
                if not description:
                    continue
                cur.execute(
                    "INSERT INTO tasks (user_id, conversation_id, description, owner, due_date, reminder_at, status) "
                    "VALUES (%s, NULL, %s, NULL, %s, %s, 'open') RETURNING id",
                    (user_id, description, item.get("due_date"), normalize_reminder_at(item.get("reminder_at"))),
                )
                created.append((cur.fetchone()[0], description))
            conn.commit()
        except Exception as e:
            print(f"[trigger_reminder_extraction] DB error: {e!r}")
            ops_tasks.fail(f"DB error: {e!r}")
            conn.rollback()
            return
        finally:
            release_raw_connection(conn)

        # Identical event shape to run_background_analysis's task_created
        # push above -- existing client handling (notify_provider.dart's
        # case 'task_created', and the React equivalent) picks this up with
        # no changes needed. One push per task, same as if each had been
        # typed as a separate reminder request.
        for task_id, description in created:
            push_notification(user_id, {
                "type": "task_created", "task_id": task_id, "description": description,
                "conversation_id": None,
            })
            _spawn_background(send_fcm_to_user, 
                user_id, title="New task", body=description,
                data={"type": "task_created", "task_id": task_id, "conversation_id": ""},
            )
    except Exception as e:
        print(f"[trigger_reminder_extraction] failed: {e!r}")
        ops_tasks.fail(repr(e))


# ---------------------------------------------------------------------------
# Location-aware "nearby" suggestions (/chat/global)
#
# The LLM has no live knowledge of actual nearby businesses/trails -- this
# fetches real data from OpenStreetMap's free Overpass API (no key, no
# billing account, chosen deliberately over Google Places for that reason)
# and feeds it into the prompt as grounding context, same "real data in,
# synthesized reply out" shape chat_global_image already uses for vision
# extraction. Never lets the LLM invent a place name on its own.
# ---------------------------------------------------------------------------

_NEARBY_INTENT_RE = re.compile(
    r"\bnear(?:by)?\s+me\b|\bnear\s+here\b|\baround\s+(?:here|me)\b|\bclose\s+to\s+me\b|\bnearest\b|\bin\s+my\s+area\b",
    re.IGNORECASE,
)

# Spending-habit questions ("where am I spending the most", "show my
# purchasing habits") -- see compute_monthly_spending_summary below and its
# splice into chat_global's context. Same hand-picked-regex approach as
# _NEARBY_INTENT_RE above rather than a full intent classifier.
_FINANCE_INTENT_RE = re.compile(
    r"\bspending\b|\bspent\b|\bexpenses?\b|\bpurchas(?:e|ing|es)\b|\bwhere.*money.*go\b|"
    r"\bhow\s+much.*(?:spend|spent)\b|\btransactions?\b|"
    # "what did I spend today?" -- bare "spend" only as a money question, not
    # "how should I spend my weekend".
    r"\b(?:did|do|have|will)\s+i\s+spend\b|\bspend\s+(?:on|today|yesterday|this|last)\b",
    re.IGNORECASE,
)

# keyword -> Overpass tag filter. Deliberately a small, hand-picked lookup
# rather than a full NLP category classifier -- covers the two categories
# named in the original request (trek/shop) plus a handful of obviously
# useful others, matched by simple substring search against the prompt.
# Falls back to a broad "any named point of interest" filter (see
# _DEFAULT_NEARBY_TAG_FILTER) when nothing here matches but nearby-intent
# is still present, e.g. "what's around me?" with no specific category.
# Each value is (tag_filter, element_types) -- element_types matters, not
# just cosmetic: OSM tags a hiking trail's route=hiking on the RELATION (the
# multi-way path as a whole), essentially never on individual nodes/ways.
# Searching node/way for that tag anyway isn't just useless, it's expensive
# enough to time out Overpass outright (confirmed live near Yosemite: 504
# Gateway Timeout on the way-search, 0 results even when it didn't time
# out) -- so hiking is relation-only, and everything else (shops,
# restaurants, etc., which really are tagged on nodes/ways) stays node+way.
_NEARBY_CATEGORY_TAGS = {
    "trek": ('["route"="hiking"]', ("relation",)),
    "hike": ('["route"="hiking"]', ("relation",)),
    "hiking": ('["route"="hiking"]', ("relation",)),
    "trail": ('["route"="hiking"]', ("relation",)),
    "shop": ('["shop"]', ("node", "way")),
    "shopping": ('["shop"]', ("node", "way")),
    "store": ('["shop"]', ("node", "way")),
    "mall": ('["shop"="mall"]', ("node", "way")),
    "restaurant": ('["amenity"="restaurant"]', ("node", "way")),
    # "food"/"eat" deliberately excluded -- both are too generic (any
    # sentence mentioning food at all would false-positive) and, since
    # Cognitive Commerce shipped, directly collide with its own "order
    # food" trigger phrase: that message doesn't need GPS lat/lon at all
    # (Swiggy resolves the user's own saved account address), so the two
    # features were firing simultaneously with contradictory instructions
    # -- confirmed live: real Swiggy menu items came back correctly, but
    # this block ALSO told the LLM "no location provided, ask for it",
    # and the reply blended both into a confused non-answer. "restaurant"
    # above still covers the deliberate OSM-lookup case.
    "cafe": ('["amenity"="cafe"]', ("node", "way")),
    "coffee": ('["amenity"="cafe"]', ("node", "way")),
    "park": ('["leisure"="park"]', ("node", "way")),
    "pharmacy": ('["amenity"="pharmacy"]', ("node", "way")),
    "hospital": ('["amenity"="hospital"]', ("node", "way")),
    "atm": ('["amenity"="atm"]', ("node",)),
    "gym": ('["leisure"="fitness_centre"]', ("node", "way")),
    "hotel": ('["tourism"="hotel"]', ("node", "way")),
}
_DEFAULT_NEARBY_FILTER = ('["name"]["shop"]', ("node", "way"))
_NEARBY_SEARCH_RADIUS_METERS = 3000  # uniform radius across all categories, per explicit request
_NEARBY_RESULT_LIMIT = 8


def _detect_nearby_category(prompt_lower: str) -> tuple[str, tuple[str, ...]] | None:
    """First matching category keyword's (tag_filter, element_types), or
    None if the message doesn't look like a nearby-places request at all
    (checked by the caller via _NEARBY_INTENT_RE OR a category keyword
    alone -- "good trek spots?" has no "near me" but is still clearly
    asking for one)."""
    for keyword, spec in _NEARBY_CATEGORY_TAGS.items():
        if re.search(r"\b" + keyword + r"\b", prompt_lower):
            return spec
    return None


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _query_nearby_places(lat: float, lon: float, tag_filter: str, element_types: tuple[str, ...]) -> list[dict]:
    """Real nearby results from OpenStreetMap via the free Overpass API --
    never raises, returns [] on any failure (timeout, malformed response,
    Overpass rate-limiting) so a flaky external API degrades to "nothing
    found" rather than a broken chat response. Each result carries the
    haversine distance in km, sorted nearest-first. element_types is
    per-category (see _NEARBY_CATEGORY_TAGS) rather than always querying
    node+way+relation -- searching an element type a tag is never actually
    stored on isn't just wasted, it can time Overpass out outright."""
    body = "".join(
        f"{el}{tag_filter}(around:{_NEARBY_SEARCH_RADIUS_METERS},{lat},{lon});"
        for el in element_types
    )
    # Relation queries (hiking routes) are inherently slower -- a
    # long-distance trail relation (the John Muir/Pacific Crest Trail
    # passing through Yosemite, confirmed live) can have thousands of
    # member ways, making the "around" geometry computation genuinely
    # expensive rather than stuck/broken. Giving that case more time
    # outright, once, beats retrying a slow-but-legitimate query on the
    # same short budget -- a second attempt wouldn't make a huge relation
    # smaller. Node/way categories (shops, restaurants) stay fast with the
    # short-timeout+retry shape, since a failure there is far more likely
    # transient server load than genuine query complexity.
    is_relation_query = "relation" in element_types
    overpass_timeout = 25 if is_relation_query else 10
    request_timeout = 28 if is_relation_query else 12
    max_attempts = 1 if is_relation_query else 2
    query = (
        f"[out:json][timeout:{overpass_timeout}];"
        f"({body});"  # the union group must be its own terminated statement --
        f"out center {_NEARBY_RESULT_LIMIT * 3};"  # missing this ';' is what caused a live 400 earlier
    )
    # The public Overpass instance is a shared, free community resource --
    # confirmed via live testing to occasionally return a transient 400/504
    # under load even for a well-formed query, distinct from the (also
    # confirmed live) 406 it always returns without a real User-Agent. One
    # retry after a short pause is enough to ride out the transient case
    # without making a genuinely-empty result wait noticeably longer.
    elements = None
    for attempt in range(max_attempts):
        try:
            response = requests.post(
                "https://overpass-api.de/api/interpreter",
                data={"data": query},
                headers={"User-Agent": "throughline-app/1.0"},
                timeout=request_timeout,
            )
            response.raise_for_status()
            elements = response.json().get("elements", [])
            break
        except Exception as e:
            print(f"[nearby_places] Overpass query failed (attempt {attempt + 1}/{max_attempts}): {e!r}")
            if attempt < max_attempts - 1:
                time.sleep(1.5)
    if elements is None:
        return []

    results = []
    for el in elements:
        tags = el.get("tags") or {}
        name = tags.get("name")
        if not name:
            continue  # unnamed OSM elements (most ways/relations) aren't useful to suggest
        el_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        el_lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if el_lat is None or el_lon is None:
            continue
        addr_parts = []
        housenumber, street = tags.get("addr:housenumber"), tags.get("addr:street")
        addr_parts.append(f"{housenumber} {street}" if housenumber and street else street)
        addr_parts.append(tags.get("addr:city"))
        address = ", ".join(p for p in addr_parts if p)

        results.append({
            "name": name,
            "category": tags.get("shop") or tags.get("amenity") or tags.get("leisure")
            or tags.get("tourism") or tags.get("route") or "",
            "distance_km": round(_haversine_km(lat, lon, el_lat, el_lon), 1),
            "address": address,
            "lat": el_lat,
            "lon": el_lon,
        })

    results.sort(key=lambda r: r["distance_km"])
    return results[:_NEARBY_RESULT_LIMIT]


# ---------------------------------------------------------------------------
# Live notifications (WebSocket + Redis-backed pending queue + pub/sub)
#
# Mirrors WhatsApp's shape: a per-user queue, drained into any live
# connection immediately, or held until the user's next connection if none
# is open right now. The queue itself lives in Redis (pending_events:{id})
# so it survives a server restart instead of being lost, and every push is
# also published on a Redis channel so a second worker process (this app
# runs single-process today, but isn't guaranteed to forever) would still
# deliver live to a connection it holds, rather than silently missing it.
#
# If Redis is unreachable, this falls back to exactly the old in-process-only
# behavior (the _pending_events dict below), so a dead cache never breaks
# notification delivery within this one process -- it only loses the
# "survives a restart" and "other worker processes" guarantees.
# ---------------------------------------------------------------------------

_notify_lock = threading.Lock()
_notify_connections = {}  # user_id -> list[ws]
_pending_events = {}      # user_id -> list[event dict]; Redis-down fallback only
_NOTIFY_CHANNEL = "notify_events"
_PROCESS_ID = uuid.uuid4().hex


def _deliver_to_local_connections(user_id, event):
    with _notify_lock:
        conns = list(_notify_connections.get(user_id, []))
    delivered = False
    for ws in conns:
        try:
            ws.send(json.dumps(event))
            delivered = True
        except Exception:
            pass
    return delivered


def _queue_pending_event(user_id, event):
    key = f"pending_events:{user_id}"
    try:
        redis_client.rpush(key, json.dumps(event))
        redis_client.ltrim(key, -50, -1)  # cap so a long-offline user's queue can't grow unbounded
        return
    except redis.RedisError:
        pass
    with _notify_lock:
        queue = _pending_events.setdefault(user_id, [])
        queue.append(event)
        del queue[:-50]


def push_notification(user_id, event):
    delivered = _deliver_to_local_connections(user_id, event)
    try:
        redis_client.publish(
            _NOTIFY_CHANNEL,
            json.dumps({"user_id": user_id, "event": event, "origin": _PROCESS_ID}),
        )
    except redis.RedisError:
        pass
    if not delivered:
        _queue_pending_event(user_id, event)


def relay_ephemeral(user_id, event):
    """Same live-delivery path as push_notification (local connection first,
    ALWAYS followed by cross-process pub/sub too -- covers a user with a
    second connection held by a different worker process, same reasoning
    push_notification's own unconditional publish already has), but
    deliberately skips the durable pending queue -- used for typing
    indicators, which are meaningless once stale (unlike a task/message
    notification, "was typing 10 minutes ago" isn't worth surfacing the
    next time the recipient reconnects)."""
    _deliver_to_local_connections(user_id, event)
    try:
        redis_client.publish(
            _NOTIFY_CHANNEL,
            json.dumps({"user_id": user_id, "event": event, "origin": _PROCESS_ID}),
        )
    except redis.RedisError:
        pass


_notify_listener_state = ops_checks.ListenerState()
_live_listen_sessions = ops_checks.LiveCounter()  # /ws/listen Deepgram sessions open right now


def _notify_pubsub_listener():
    """Cross-process delivery: if some other worker process holds the live
    connection for a user an event was just published for, this delivers it
    there. In today's single-process deployment this never fires for a
    connection this same process already handled synchronously above (the
    `origin` check skips those) -- it only matters once/if this ever runs
    with more than one worker.

    Polls with a timeout instead of blocking in pubsub.listen() forever, so
    every pass (message or not) ticks _notify_listener_state -- that's what
    ops/checks.py's probe reads to tell a live listener from a stuck one."""
    while True:
        try:
            pubsub = redis_pubsub_client.pubsub()
            pubsub.subscribe(_NOTIFY_CHANNEL)
            while True:
                message = pubsub.get_message(timeout=30)
                _notify_listener_state.tick(connected=True)
                if not message or message.get("type") != "message":
                    continue
                try:
                    payload = json.loads(message["data"])
                except ValueError:
                    continue
                if payload.get("origin") == _PROCESS_ID:
                    continue
                user_id = payload.get("user_id")
                event = payload.get("event")
                with _notify_lock:
                    conns = list(_notify_connections.get(user_id, []))
                if not conns:
                    continue
                for ws in conns:
                    try:
                        ws.send(json.dumps(event))
                    except Exception:
                        pass
                _notify_listener_state.delivered_one()
                try:
                    redis_client.lrem(f"pending_events:{user_id}", 1, json.dumps(event))
                except redis.RedisError:
                    pass
        except redis.RedisError as e:
            print(f"[redis] notify pubsub listener error: {e!r}; retrying in 5s")
            _notify_listener_state.failed(e)
            time.sleep(5)
        except Exception as e:
            print(f"[redis] notify pubsub listener crashed: {e!r}; retrying in 5s")
            _notify_listener_state.failed(e)
            time.sleep(5)


if IS_WEB_ROLE:
    threading.Thread(target=_notify_pubsub_listener, daemon=True).start()


def _filter_stale_call_events(events):
    """A queued incoming_call event replayed after a gap (client reconnects,
    or opens the app much later) is actively misleading if that call isn't
    actually ringing anymore -- it could have since been answered elsewhere,
    declined, cancelled, or timed out. Without this, a phone that was
    offline while a call came and went would show a phantom "incoming call"
    for something that's long over the moment it reconnects. Drop any
    incoming_call whose call has already moved past 'ringing'; every other
    event type is left alone (a stale chat_message/task_created is still
    valid to review, just late)."""
    call_ids = [e["call_id"] for e in events if e.get("type") == "incoming_call" and e.get("call_id")]
    if not call_ids:
        return events
    still_ringing = set()
    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM calls WHERE id = ANY(%s) AND status = 'ringing'", (call_ids,))
        still_ringing = {r[0] for r in cur.fetchall()}
    except Exception as e:
        print(f"[_filter_stale_call_events] DB error: {e!r}")
        return events  # fail open -- a rare stale replay beats losing a legit queued event to a bug here
    finally:
        release_raw_connection(conn)
    return [e for e in events if e.get("type") != "incoming_call" or e.get("call_id") in still_ringing]


def _drain_pending_events(user_id):
    key = f"pending_events:{user_id}"
    events = []
    try:
        pipe = redis_client.pipeline()
        pipe.lrange(key, 0, -1)
        pipe.delete(key)
        raw_events, _ = pipe.execute()
        for raw in raw_events:
            try:
                events.append(json.loads(raw))
            except ValueError:
                pass
    except redis.RedisError as e:
        print(f"[redis] drain pending_events failed for user {user_id}: {e!r}")
    with _notify_lock:
        events.extend(_pending_events.pop(user_id, []))
    return _filter_stale_call_events(events)


# ---------------------------------------------------------------------------
# Mobile push (Firebase Cloud Messaging)
#
# push_notification() above only reaches a client with an open /ws/notify
# socket -- fine for a browser tab, useless for a native app that's
# backgrounded or killed. send_fcm_to_user() is the mobile equivalent: it
# reaches every device the user has registered via POST /devices/register,
# regardless of whether the app is open. Both are called side by side at
# each notification site rather than one replacing the other.
#
# Silently no-ops (never raises) if FIREBASE_CREDENTIALS_PATH isn't
# configured -- same "not set up yet" pattern as SMTP_HOST for email, so the
# app works before/without a Firebase project existing.
# ---------------------------------------------------------------------------

_firebase_app = None
_firebase_init_attempted = False


def get_firebase_app():
    global _firebase_app, _firebase_init_attempted
    if _firebase_app is not None:
        return _firebase_app
    if _firebase_init_attempted:
        return None
    _firebase_init_attempted = True
    cred_path = os.getenv("FIREBASE_CREDENTIALS_PATH")
    if not cred_path or not os.path.exists(cred_path):
        print("[fcm] FIREBASE_CREDENTIALS_PATH not set/found -- push notifications disabled")
        return None
    try:
        _firebase_app = firebase_admin.initialize_app(firebase_credentials.Certificate(cred_path))
        print(f"[fcm] Firebase Admin initialized (project: {_firebase_app.project_id})")
    except ValueError:
        # Already initialized in this process (e.g. a second gunicorn worker
        # re-imported this module) -- reuse the existing default app.
        _firebase_app = firebase_admin.get_app()
    except Exception as e:
        # A bad/misconfigured credential must disable push, not take down
        # every endpoint that happens to call send_fcm_to_user with it.
        print(f"[fcm] Firebase Admin init failed, push notifications disabled: {e!r}")
        _firebase_app = None
    return _firebase_app


def send_fcm_to_user(user_id, title, body, data=None, include_notification=True):
    """Best-effort push to every device this user has registered. Never
    raises -- called from background threads (mood/task extraction) and
    after the DB work it's reporting on is already committed, so a
    delivery failure here must never affect anything else.

    include_notification=False sends a data-only message (no `notification`
    block, so the OS/Firebase SDK doesn't auto-post anything) -- used for
    incoming_call, where the Flutter client shows its own full-screen-intent
    notification instead. Every other caller keeps the default (unchanged)
    behavior."""
    app_ = get_firebase_app()
    if not app_:
        return
    notif_type = (data or {}).get("type")
    conn = get_raw_connection()
    try:
        cur = conn.cursor()

        def _record(status):
            # Best-effort tracking for the admin dashboard's FCM Push card
            # (ops/stats.py's fcm_stats) -- a failure here must never block
            # the actual push, which record_fcm_send already guarantees.
            record_fcm_send(cur, conn, user_id, status, notif_type)

        cur.execute("SELECT token FROM push_tokens WHERE user_id = %s", (user_id,))
        tokens = [r[0] for r in cur.fetchall()]
        if not tokens:
            print(f"[fcm] user {user_id} has no registered device tokens -- skipping push")
            _record("no_token")
            return

        data_str = {k: str(v) for k, v in (data or {}).items()}
        stale_tokens = []
        for token in tokens:
            message = firebase_messaging.Message(
                token=token,
                notification=firebase_messaging.Notification(title=title, body=body) if include_notification else None,
                data=data_str,
                android=firebase_messaging.AndroidConfig(priority="high"),
                apns=firebase_messaging.APNSConfig(headers={"apns-priority": "10"}),
            )
            try:
                firebase_messaging.send(message, app=app_)
                print(f"[fcm] sent '{data_str.get('type')}' to user {user_id} ({token[:12]}...)")
                _record("sent")
            except firebase_messaging.UnregisteredError:
                stale_tokens.append(token)
                print(f"[fcm] token for user {user_id} is stale/unregistered, removing ({token[:12]}...)")
                _record("stale")
            except Exception as e:
                print(f"[fcm] send failed for user {user_id}: {e!r}")
                _record("error")

        if stale_tokens:
            cur.execute("DELETE FROM push_tokens WHERE token = ANY(%s)", (stale_tokens,))
            conn.commit()
    finally:
        release_raw_connection(conn)


@app.route("/devices/register", methods=["POST"])
@login_required
def register_device():
    """Flutter calls this once it has an FCM token (on launch, and again
    whenever the token refreshes -- the ON CONFLICT keeps this idempotent
    either way, and reassigns a token to a new user if the same device logs
    into a different account)."""
    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    platform = (data.get("platform") or "").strip().lower()
    if not token:
        return jsonify({"error": "token is required"}), 400
    if platform not in ("android", "ios"):
        return jsonify({"error": "platform must be 'android' or 'ios'"}), 400
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "INSERT INTO push_tokens (user_id, token, platform) VALUES (%s, %s, %s) "
        "ON CONFLICT (token) DO UPDATE SET user_id = EXCLUDED.user_id, platform = EXCLUDED.platform, updated_at = now()",
        (current_user_id(), token, platform),
    )
    db.commit()
    return jsonify({"ok": True})


@app.route("/devices/unregister", methods=["POST"])
@login_required
def unregister_device():
    """Called on logout so a signed-out device stops receiving pushes for
    the account it just left."""
    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"error": "token is required"}), 400
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("DELETE FROM push_tokens WHERE token = %s AND user_id = %s", (token, current_user_id()))
    db.commit()
    return jsonify({"ok": True})


def _handle_notify_client_message(user_id, msg):
    """Direct-message delivery/read receipts, WhatsApp-style: they ride this
    same persistent connection as an inbound message on it, rather than a
    separate REST call per ack -- no per-tick HTTP connection setup, and it
    reuses the exact channel that's already open for everything else. Each
    ack batches every currently-pending message from that friend in one
    UPDATE (an implicit watermark -- "everything not yet delivered/read, as
    of now" -- rather than needing the client to track/send individual
    message ids), the same batching a real client does by sending one
    "read up to X" marker instead of N separate acks.

    Also handles 'typing' -- a pure relay (see relay_ephemeral), never
    written to the database at all. Not batched/watermarked like the acks
    above since there's nothing to batch: each keystroke-driven client send
    is already its own complete, disposable signal."""
    msg_type = msg.get("type")
    if msg_type not in ("ack_delivered", "ack_read", "typing"):
        return
    friend_id = msg.get("friend_id")
    if not isinstance(friend_id, int):
        return

    if msg_type == "typing":
        relay_ephemeral(friend_id, {"type": "friend_typing", "friend_id": user_id})
        return

    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        if msg_type == "ack_delivered":
            cur.execute(
                "UPDATE direct_messages SET delivered_at = now() "
                "WHERE sender_id = %s AND recipient_id = %s AND delivered_at IS NULL "
                "RETURNING id",
                (friend_id, user_id),
            )
            event_type = "direct_messages_delivered"
        else:
            cur.execute(
                "UPDATE direct_messages SET read_at = now(), delivered_at = COALESCE(delivered_at, now()) "
                "WHERE sender_id = %s AND recipient_id = %s AND read_at IS NULL "
                "RETURNING id",
                (friend_id, user_id),
            )
            event_type = "direct_messages_read"
        ids = [row[0] for row in cur.fetchall()]
        conn.commit()
    except Exception as e:
        print(f"[ws_notify] ack handling error: {e!r}")
        conn.rollback()
        ids = []
    finally:
        release_raw_connection(conn)

    if ids:
        push_notification(friend_id, {"type": event_type, "friend_id": user_id, "message_ids": ids})


@sock.route("/ws/notify")
def ws_notify(ws):
    user_id = session.get("user_id")
    if not user_id:
        payload = decode_token(request.args.get("token", ""))
        user_id = payload.get("user_id") if payload else None
    if not user_id:
        ws.close()
        return

    with _notify_lock:
        _notify_connections.setdefault(user_id, []).append(ws)
    for event in _drain_pending_events(user_id):
        try:
            ws.send(json.dumps(event))
        except Exception:
            pass

    try:
        while True:
            raw = ws.receive()
            if raw is None:
                break
            # Only direct-message delivery/read acks are expected inbound on
            # this channel (see _handle_notify_client_message) -- anything
            # else (malformed JSON, an unrecognized type) is just ignored,
            # never lets a bad client message kill the connection.
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            try:
                _handle_notify_client_message(user_id, msg)
            except Exception as e:
                print(f"[ws_notify] client message handling failed: {e!r}")
    finally:
        with _notify_lock:
            conns = _notify_connections.get(user_id, [])
            if ws in conns:
                conns.remove(ws)
            if not conns:
                _notify_connections.pop(user_id, None)


@sock.route("/ws/listen")
def ws_listen(ws):
    """Live listening session: browser streams mic audio in over this
    websocket, we relay it to Deepgram's streaming API, and stream
    diarized transcript lines + new-speaker notices back to the browser.
    Task/profile extraction runs automatically in the background -- no
    separate Analyze click needed. A second background thread periodically
    classifies the recent audio as music or speech via YAMNet and pushes a
    notice to the frontend whenever that classification changes."""
    # The browser WebSocket API can't send an Authorization header, so a
    # mobile (token-auth) client passes it as ?token=... instead; the web
    # app keeps relying on the session cookie and never needs this.
    user_id = session.get("user_id")
    if not user_id:
        payload = decode_token(request.args.get("token", ""))
        user_id = payload.get("user_id") if payload else None
    if not user_id:
        ws.close()
        return

    api_key = os.getenv("DEEPGRAM_API_KEY")
    if not api_key:
        ws.send(json.dumps({"type": "error", "message": "Missing DEEPGRAM_API_KEY"}))
        return
    import billing
    over = billing.over_limit(user_id, "live_hours_month")  # only when BILLING_ENFORCE=true
    if over:
        ws.send(json.dumps({"type": "error", "kind": "live_hours_month", "message": over, "upgrade": "/pricing"}))
        return

    db = get_db()
    cur = dict_cursor(db)
    # ?conversation_id=... lets the user resume a conversation that ended
    # mid-way instead of always starting a new one -- new transcript lines
    # get appended to the existing raw_transcript rather than overwriting it.
    resume_id = request.args.get("conversation_id", type=int)
    existing_transcript = ""
    if resume_id:
        cur.execute(
            "SELECT raw_transcript FROM conversations WHERE id = %s AND user_id = %s",
            (resume_id, user_id),
        )
        row = cur.fetchone()
        if row:
            conversation_id = resume_id
            existing_transcript = row["raw_transcript"] or ""
        else:
            resume_id = None  # not found / not owned -- fall through to creating a new one
    if not resume_id:
        # New conversations are tagged with whatever personalization mode
        # is active right now, so the Chats list can later be filtered down
        # to just Personal/Office/Study instead of always showing everything.
        category = get_user_personalization(cur, user_id)
        cur.execute(
            "INSERT INTO conversations (user_id, title, raw_transcript, category) VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, None, "", category),
        )
        conversation_id = cur.fetchone()["id"]
    db.commit()

    # Tell the frontend which conversation this session writes to, so chat
    # messages sent during this session get tied to (and permanently stored
    # under) the right conversation_id instead of going nowhere.
    ws.send(json.dumps({"type": "session_started", "conversation_id": conversation_id}))

    dg_url = (
        "wss://api.deepgram.com/v1/listen"
        "?diarize=true&punctuate=true&interim_results=false&model=nova-2"
    )
    # Optional, mobile-client-only: the browser always sends WebM/Opus
    # (Deepgram auto-detects that container), but a native recorder is
    # simplest streaming raw linear16 PCM, which Deepgram can't
    # auto-detect -- it must be told explicitly via these params. Absent
    # (the web client never sends them) -> identical to previous behavior.
    encoding = request.args.get("encoding")
    if encoding:
        dg_url += f"&encoding={encoding}"
        sample_rate = request.args.get("sample_rate", type=int)
        if sample_rate:
            dg_url += f"&sample_rate={sample_rate}"
    try:
        dg_ws = ws_client.create_connection(dg_url, header=[f"Authorization: Token {api_key}"])
    except Exception as e:
        print(f"[ws_listen] Failed to connect to Deepgram: {e!r}")
        ws.send(json.dumps({"type": "error", "message": f"Could not connect to Deepgram: {e}"}))
        return

    lock = threading.Lock()
    state = {
        "known_speakers": {},   # speaker index -> chosen name, or None if unnamed
        "transcript_lines": [], # (speaker_index, "Label: text") for every final line
        "pending_lines": [],    # lines not yet sent for background analysis
        "audio_buffer": bytearray(),  # raw session audio, for music/speech classification
        "last_audio_class": None,     # last pushed classification, to only notify on change
        "stop": False,
    }

    def push(payload):
        try:
            ws.send(json.dumps(payload))
        except Exception:
            pass

    def label_for(speaker_idx):
        name = state["known_speakers"].get(speaker_idx)
        return name if name else f"Speaker {speaker_idx}"

    def receive_from_deepgram():
        while not state["stop"]:
            try:
                message = dg_ws.recv()
            except Exception as e:
                print(f"[ws_listen] Deepgram recv stopped: {e!r}")
                break
            if not message:
                continue
            try:
                data = json.loads(message)
            except ValueError:
                continue

            if not data.get("is_final"):
                continue
            alt = ((data.get("channel") or {}).get("alternatives") or [None])[0]
            if not alt:
                continue
            text = (alt.get("transcript") or "").strip()
            if not text:
                continue
            words = alt.get("words") or []
            speaker_idx = words[0].get("speaker", 0) if words else 0

            with lock:
                is_new_speaker = speaker_idx not in state["known_speakers"]
                if is_new_speaker:
                    state["known_speakers"][speaker_idx] = None
                line = f"{label_for(speaker_idx)}: {text}"
                state["transcript_lines"].append((speaker_idx, line))
                state["pending_lines"].append(line)
                # Batching more lines per call means fewer LLM calls overall,
                # and since the system prompt is billed on every call, fewer
                # calls = less repeated overhead for the same coverage.
                should_analyze = len(state["pending_lines"]) >= BACKGROUND_ANALYSIS_BATCH_SIZE
                delta_text = None
                if should_analyze:
                    candidate = "\n".join(state["pending_lines"])
                    # Skip calling the LLM on batches that are almost
                    # certainly just filler ("yeah", "okay", "mm-hmm") --
                    # not worth a full call.
                    if len(candidate.split()) >= MIN_WORDS_FOR_ANALYSIS:
                        delta_text = candidate
                    state["pending_lines"] = []

            push({
                "type": "transcript",
                "speaker_index": speaker_idx,
                "line": line,
            })
            if is_new_speaker:
                push({"type": "new_speaker", "speaker_index": speaker_idx})
            if delta_text:
                threading.Thread(
                    target=run_background_analysis,
                    args=(user_id, conversation_id, delta_text, push),
                    daemon=True,
                ).start()

    def audio_classifier_worker():
        """Periodically checks whether the recent audio sounds like music or
        speech, and pushes a notice to the frontend only when that changes
        -- so this doesn't spam a popup every few seconds during a normal
        conversation, only when something actually shifts."""
        while not state["stop"]:
            time.sleep(AUDIO_CLASSIFY_INTERVAL_SECONDS)
            if state["stop"]:
                break
            with lock:
                snapshot = bytes(state["audio_buffer"])
            if not snapshot:
                continue
            label = classify_audio(snapshot)
            if label and label != state.get("last_audio_class"):
                state["last_audio_class"] = label
                push({"type": "audio_classification", "label": label})

    threading.Thread(target=receive_from_deepgram, daemon=True).start()
    threading.Thread(target=audio_classifier_worker, daemon=True).start()

    _live_listen_sessions.opened()
    listen_started = time.monotonic()
    try:
        while True:
            chunk = ws.receive()
            if chunk is None:
                break
            if isinstance(chunk, str):
                try:
                    msg = json.loads(chunk)
                except ValueError:
                    continue
                if msg.get("type") == "rename_speaker":
                    idx = msg.get("speaker_index")
                    name = (msg.get("name") or "").strip()
                    if name:
                        with lock:
                            state["known_speakers"][idx] = name
                        try:
                            remember_speaker_profile(dict_cursor(db), user_id, name)
                            db.commit()
                        except Exception as e:
                            print(f"[ws_listen] Could not save speaker profile: {e!r}")
                            db.rollback()
                        push({"type": "speaker_renamed", "speaker_index": idx, "name": name})
                continue
            try:
                dg_ws.send_binary(chunk)
                with lock:
                    state["audio_buffer"].extend(chunk)
                    # Cap buffer growth on long sessions -- keep roughly the
                    # last couple minutes, plenty for trailing-window
                    # classification without memory growing unbounded.
                    max_bytes = 2_000_000
                    if len(state["audio_buffer"]) > max_bytes:
                        del state["audio_buffer"][: len(state["audio_buffer"]) - max_bytes]
            except Exception:
                break
    finally:
        _live_listen_sessions.closed()
        # Usage meter: Deepgram streaming bills for the time the stream is open.
        _billing_meter.live("deepgram", time.monotonic() - listen_started, user_id=user_id)
        state["stop"] = True
        try:
            dg_ws.close()
        except Exception:
            pass

        with lock:
            # Re-label every stored line with whatever name each speaker
            # ended up with, even ones spoken before they were named.
            final_lines = [
                f"{label_for(idx)}: {line.split(': ', 1)[1]}"
                for idx, line in state["transcript_lines"]
            ]
            leftover = "\n".join(state["pending_lines"])

        if final_lines:
            new_transcript = "\n".join(final_lines)
            full_transcript = f"{existing_transcript}\n{new_transcript}" if existing_transcript else new_transcript
            conn = get_raw_connection()
            try:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE conversations SET raw_transcript = %s WHERE id = %s",
                    (full_transcript, conversation_id),
                )
                conn.commit()
                cur.close()
                cache_delete(f"user:{user_id}:conversation:{conversation_id}", f"user:{user_id}:conversations")
            finally:
                release_raw_connection(conn)

            if not resume_id:
                # Only for a genuinely new conversation (not one resumed via
                # ?conversation_id=...) -- this is the one live-listen path
                # worth a push for: by the time this fires the user has
                # already stopped/backgrounded the session, so unlike the
                # synchronous /save and /analyze endpoints (where the caller
                # gets the result directly in the response and a push would
                # just be redundant noise), this is genuinely async from
                # their perspective. Sent before titling below rather than
                # waiting on it, matching call_conversation_ready's existing
                # pattern of a generic body rather than coordinating with a
                # second async LLM call.
                push_notification(user_id, {"type": "conversation_created", "conversation_id": conversation_id})
                _spawn_background(send_fcm_to_user, 
                    user_id, title="Conversation saved",
                    body="Your conversation has been saved and transcribed.",
                    data={"type": "conversation_created", "conversation_id": conversation_id},
                )

            # The conversation just ended -- generate its title now rather
            # than leaving it null (shown as "Untitled conversation" in the
            # Conversations tab) forever.
            threading.Thread(
                target=run_conversation_titling,
                args=(user_id, conversation_id, full_transcript),
                daemon=True,
            ).start()
            if leftover.strip():
                threading.Thread(
                    target=run_background_analysis,
                    args=(user_id, conversation_id, leftover, push),
                    daemon=True,
                ).start()


@app.route("/analyze", methods=["POST"])
@login_required
def analyze_conversation():
    data = request.get_json(silent=True) or {}
    conversation_id = data.get("conversation_id")
    raw_transcript = (data.get("transcript") or "").strip()
    user_id = current_user_id()

    db = get_db()
    cur = dict_cursor(db)

    if conversation_id:
        cur.execute(
            "SELECT * FROM conversations WHERE id = %s AND user_id = %s",
            (conversation_id, user_id),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Conversation not found"}), 404
        raw_transcript = row["raw_transcript"]
    elif raw_transcript:
        cur.execute(
            "INSERT INTO conversations (user_id, title, raw_transcript) "
            "VALUES (%s, %s, %s) RETURNING id",
            (user_id, None, raw_transcript),
        )
        conversation_id = cur.fetchone()["id"]
        db.commit()
    else:
        return jsonify({"error": "transcript or conversation_id is required"}), 400

    mode = get_user_personalization(cur, user_id)
    persona_context = build_persona_context(get_user_persona(cur, user_id))
    analysis_system_prompt = build_analysis_prompt(mode, persona_context)
    try:
        from emotional_intelligence.ei_adapter import get_relevant_knowledge_cards, get_user_cognitive_context
        ei_context = get_user_cognitive_context(user_id)
        knowledge_context = get_relevant_knowledge_cards(user_id)
        if knowledge_context:
            ei_context = f"{ei_context}\n\n{knowledge_context}" if ei_context else knowledge_context
        if ei_context:
            analysis_system_prompt = f"{analysis_system_prompt}\n\n{ei_context}"
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
    try:
        content = call_llm(
            [
                {"role": "system", "content": analysis_system_prompt},
                {"role": "user", "content": raw_transcript},
            ]
        )
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status == 429:
            return jsonify({
                "error": "The AI service is busy right now. Please try again in a minute."
            }), 429
        return jsonify({"error": str(e)}), status
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    parsed = extract_json(content)
    if parsed is None:
        return jsonify({"error": "Could not parse analysis result", "raw": content}), 502

    tasks = parsed.get("tasks") or []
    speakers = parsed.get("speakers") or []
    mood = parsed.get("mood") or {}
    topics = [t for t in (parsed.get("topics") or []) if isinstance(t, str) and t.strip()][:5]
    questions = [q for q in (parsed.get("questions") or []) if isinstance(q, str) and q.strip()][:5]
    topics, questions = _apply_tags_questions_setting(user_id, topics, questions)

    created_tasks = []
    for task in tasks:
        description = (task.get("description") or "").strip()
        if not description:
            continue
        cur.execute(
            "INSERT INTO tasks (user_id, conversation_id, description, owner, due_date, reminder_at, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'open') RETURNING id",
            (user_id, conversation_id, description, task.get("owner"), task.get("due_date"),
             normalize_reminder_at(task.get("reminder_at"))),
        )
        created_tasks.append((cur.fetchone()["id"], description))

    cur.execute("SELECT category FROM conversations WHERE id = %s", (conversation_id,))
    category_row = cur.fetchone()
    category = _first_value(category_row) or "personal"

    for speaker in speakers:
        label = (speaker.get("label") or "").strip()
        if not label:
            continue
        profile_id = get_or_create_profile_id(cur, user_id, label)
        record_profile_category(cur, profile_id, category)
        record_profile_conversation(cur, profile_id, conversation_id)
        for obs in speaker.get("observations") or []:
            obs = (obs or "").strip()
            if not obs:
                continue
            cur.execute(
                "INSERT INTO personality_notes (user_id, conversation_id, speaker_label, profile_id, observation) "
                "VALUES (%s, %s, %s, %s, %s)",
                (user_id, conversation_id, label, profile_id, obs),
            )

    mood_label = (mood.get("label") or "").strip()
    notify_mood_friend_ids = []
    if mood_label:
        bucket_start, bucket_end = mood_bucket_bounds()
        cur.execute(
            "SELECT 1 FROM mood_logs WHERE user_id = %s AND created_at >= %s AND created_at < %s LIMIT 1",
            (user_id, bucket_start, bucket_end),
        )
        is_first_in_bucket = cur.fetchone() is None
        cur.execute(
            "INSERT INTO mood_logs (user_id, conversation_id, mood_label, mood_score) "
            "VALUES (%s, %s, %s, %s)",
            (user_id, conversation_id, mood_label, mood.get("score")),
        )
        if is_first_in_bucket:
            cur.execute("SELECT friend_id FROM friendships WHERE user_id = %s", (user_id,))
            notify_mood_friend_ids = [r["friend_id"] for r in cur.fetchall()]

    db.commit()

    for task_id, description in created_tasks:
        push_notification(user_id, {
            "type": "task_created", "task_id": task_id, "description": description,
            "conversation_id": conversation_id,
        })
        _spawn_background(send_fcm_to_user, 
            user_id, title="New task", body=description,
            data={"type": "task_created", "task_id": task_id, "conversation_id": conversation_id},
        )

    notify_friends_of_mood_update(user_id, mood_label, notify_mood_friend_ids)

    return jsonify(
        {
            "conversation_id": conversation_id,
            "tasks": tasks,
            "speakers": speakers,
            "mood": mood,
            "topics": topics,
            "questions": questions,
        }
    )


@app.route("/tasks", methods=["GET"])
@login_required
def list_tasks():
    status = request.args.get("status", "open")
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    # category comes from the source conversation, not the task row itself --
    # tasks are always extracted from a conversation, so this mirrors the
    # same personal/office/study tagging the Chats list filters on.
    if status == "all":
        cur.execute(
            "SELECT t.*, COALESCE(c.category, 'personal') AS category "
            "FROM tasks t LEFT JOIN conversations c ON c.id = t.conversation_id "
            "WHERE t.user_id = %s ORDER BY t.created_at DESC",
            (user_id,),
        )
    else:
        cur.execute(
            "SELECT t.*, COALESCE(c.category, 'personal') AS category "
            "FROM tasks t LEFT JOIN conversations c ON c.id = t.conversation_id "
            "WHERE t.user_id = %s AND t.status = %s ORDER BY t.created_at DESC",
            (user_id, status),
        )
    rows = cur.fetchall()
    return jsonify([serialize_row(r) for r in rows])


@app.route("/tasks/<int:task_id>/complete", methods=["POST"])
@login_required
def complete_task(task_id):
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id FROM tasks WHERE id = %s AND user_id = %s", (task_id, current_user_id())
    )
    if not cur.fetchone():
        return jsonify({"error": "Task not found"}), 404
    cur.execute("UPDATE tasks SET status = 'done' WHERE id = %s", (task_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/tasks/<int:task_id>/reopen", methods=["POST"])
@login_required
def reopen_task(task_id):
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id FROM tasks WHERE id = %s AND user_id = %s", (task_id, current_user_id())
    )
    if not cur.fetchone():
        return jsonify({"error": "Task not found"}), 404
    cur.execute("UPDATE tasks SET status = 'open' WHERE id = %s", (task_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/health/heart-rate", methods=["POST"])
@login_required
def sync_heart_rate_session():
    """Wear OS companion app syncs one completed heart-rate session.
    Upserts on (user_id, watch_session_id) so a retried sync after a
    dropped connection never double-inserts."""
    data = request.get_json(silent=True) or {}
    watch_session_id = (data.get("session_id") or "").strip()
    started_at = data.get("started_at")
    samples = data.get("samples")
    if not watch_session_id or not started_at or not isinstance(samples, list):
        return jsonify({"error": "session_id, started_at, and samples are required"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "INSERT INTO heart_rate_sessions (user_id, watch_session_id, source, started_at, ended_at, samples) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (user_id, watch_session_id) DO UPDATE SET "
        "ended_at = EXCLUDED.ended_at, samples = EXCLUDED.samples "
        "RETURNING id",
        (current_user_id(), watch_session_id, data.get("source") or "wear_health_services",
         started_at, data.get("ended_at"), json.dumps(samples)),
    )
    session_row_id = cur.fetchone()["id"]
    db.commit()
    return jsonify({"ok": True, "id": session_row_id})


@app.route("/health/heart-rate", methods=["GET"])
@login_required
def list_heart_rate_sessions():
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, watch_session_id, source, started_at, ended_at, samples "
        "FROM heart_rate_sessions WHERE user_id = %s ORDER BY started_at DESC LIMIT 50",
        (current_user_id(),),
    )
    return jsonify([serialize_row(r) for r in cur.fetchall()])


@app.route("/health/heart-rate/correlate", methods=["GET"])
@login_required
def correlate_heart_rate():
    """Correlates this user's recent conversations/tasks/mood_logs with
    heart-rate samples recorded within +/- window_minutes of each one.
    These source tables only store a single created_at point (no
    start/end range), so "overlap" here means "close in time", not a
    literal interval intersection."""
    user_id = current_user_id()
    try:
        window_minutes = int(request.args.get("window_minutes", 15))
    except ValueError:
        return jsonify({"error": "window_minutes must be an integer"}), 400
    window = timedelta(minutes=max(1, min(window_minutes, 180)))

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT (sample->>'measured_at')::timestamptz AS measured_at, (sample->>'bpm')::float AS bpm "
        "FROM heart_rate_sessions, jsonb_array_elements(samples) AS sample "
        "WHERE user_id = %s",
        (user_id,),
    )
    hr_rows = cur.fetchall()

    def stats_near(ts):
        if ts is None:
            return None
        nearby = [r["bpm"] for r in hr_rows if ts - window <= r["measured_at"] <= ts + window]
        if not nearby:
            return None
        return {
            "avg_bpm": round(sum(nearby) / len(nearby), 1),
            "min_bpm": round(min(nearby), 1),
            "max_bpm": round(max(nearby), 1),
            "sample_count": len(nearby),
        }

    results = []

    cur.execute(
        "SELECT id, title, created_at FROM conversations WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        hr = stats_near(row["created_at"])
        if hr:
            results.append({"type": "conversation", "id": row["id"],
                             "label": row["title"] or "Listen session",
                             "at": row["created_at"].isoformat(), **hr})

    cur.execute(
        "SELECT id, description, created_at FROM tasks WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        hr = stats_near(row["created_at"])
        if hr:
            results.append({"type": "task", "id": row["id"], "label": row["description"],
                             "at": row["created_at"].isoformat(), **hr})

    cur.execute(
        "SELECT id, mood_label, created_at FROM mood_logs WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        hr = stats_near(row["created_at"])
        if hr:
            results.append({"type": "mood", "id": row["id"], "label": row["mood_label"],
                             "at": row["created_at"].isoformat(), **hr})

    results.sort(key=lambda r: r["at"], reverse=True)
    return jsonify(results)


@app.route("/tv/activity", methods=["POST"])
@login_required
def sync_tv_activity_session():
    """Smart TV companion app syncs one TV-on-to-TV-off watch session.
    Upserts on (user_id, device_session_id) so a retried sync after a
    dropped connection never double-inserts."""
    data = request.get_json(silent=True) or {}
    device_session_id = (data.get("session_id") or "").strip()
    started_at = data.get("started_at")
    events = data.get("events")
    if not device_session_id or not started_at or not isinstance(events, list):
        return jsonify({"error": "session_id, started_at, and events are required"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "INSERT INTO tv_activity_sessions (user_id, device_session_id, started_at, ended_at, events) "
        "VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (user_id, device_session_id) DO UPDATE SET "
        "ended_at = EXCLUDED.ended_at, events = EXCLUDED.events "
        "RETURNING id",
        (current_user_id(), device_session_id, started_at, data.get("ended_at"), json.dumps(events)),
    )
    session_row_id = cur.fetchone()["id"]
    db.commit()
    return jsonify({"ok": True, "id": session_row_id})


@app.route("/tv/activity", methods=["GET"])
@login_required
def list_tv_activity_sessions():
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, device_session_id, started_at, ended_at, events "
        "FROM tv_activity_sessions WHERE user_id = %s ORDER BY started_at DESC LIMIT 50",
        (current_user_id(),),
    )
    return jsonify([serialize_row(r) for r in cur.fetchall()])


@app.route("/tv/activity/correlate", methods=["GET"])
@login_required
def correlate_tv_activity():
    """Correlates this user's recent conversations/tasks/mood_logs with
    TV media-session events recorded within +/- window_minutes of each one.
    Same "close in time, not literal interval overlap" semantics as
    correlate_heart_rate above, for the same reason (source tables only
    store a single created_at point)."""
    user_id = current_user_id()
    try:
        window_minutes = int(request.args.get("window_minutes", 15))
    except ValueError:
        return jsonify({"error": "window_minutes must be an integer"}), 400
    window = timedelta(minutes=max(1, min(window_minutes, 180)))

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT (event->>'at')::timestamptz AS at, event->>'media_title' AS media_title, "
        "event->>'app_package' AS app_package "
        "FROM tv_activity_sessions, jsonb_array_elements(events) AS event "
        "WHERE user_id = %s AND event->>'type' = 'media_session'",
        (user_id,),
    )
    tv_rows = cur.fetchall()

    def watching_near(ts):
        if ts is None:
            return None
        nearby = [r for r in tv_rows if ts - window <= r["at"] <= ts + window]
        if not nearby:
            return None
        titles = sorted({r["media_title"] for r in nearby if r["media_title"]})
        return {"watching": titles, "event_count": len(nearby)}

    results = []

    cur.execute(
        "SELECT id, title, created_at FROM conversations WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        tv = watching_near(row["created_at"])
        if tv:
            results.append({"type": "conversation", "id": row["id"],
                             "label": row["title"] or "Listen session",
                             "at": row["created_at"].isoformat(), **tv})

    cur.execute(
        "SELECT id, description, created_at FROM tasks WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        tv = watching_near(row["created_at"])
        if tv:
            results.append({"type": "task", "id": row["id"], "label": row["description"],
                             "at": row["created_at"].isoformat(), **tv})

    cur.execute(
        "SELECT id, mood_label, created_at FROM mood_logs WHERE user_id = %s "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    for row in cur.fetchall():
        tv = watching_near(row["created_at"])
        if tv:
            results.append({"type": "mood", "id": row["id"], "label": row["mood_label"],
                             "at": row["created_at"].isoformat(), **tv})

    results.sort(key=lambda r: r["at"], reverse=True)
    return jsonify(results)


@app.route("/email-drafts/<int:draft_id>/confirm", methods=["POST"])
@login_required
def confirm_email_draft(draft_id):
    """User tapped Send on an EmailDraftCard (see _tool_send_email) -- the
    one point where a drafted email actually goes out. Ownership + pending
    check in the same query via the WHERE clause, same shape as
    delete_task below, rather than a separate SELECT-then-check."""
    db = get_db()
    status, payload = send_email_record(dict_cursor(db), db, current_user_id(), draft_id)
    return jsonify(payload), status


@app.route("/email-drafts/<int:draft_id>", methods=["GET"])
@login_required
def get_email_draft(draft_id):
    """Current state of one email, so a card shows the truth after a
    reload, a scroll, or a send from the chat or another device.
    ?verify=1 also re-checks the mailbox's Sent folder and inbox bounces."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    _ensure_email_draft_columns(cur, db)
    cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE id = %s AND user_id = %s", (draft_id, user_id))
    row = cur.fetchone()
    if not row:
        return jsonify({"ok": False, "error": "No email with that id"}), 404
    payload = check_email_record(cur, db, user_id, row) if request.args.get("verify") == "1" else _email_record_payload(row)
    payload["ok"] = True
    payload["attachments"] = _email_draft_attachments_list(cur, draft_id)
    return jsonify(payload)


@app.route("/email-drafts/<int:draft_id>/dismiss", methods=["POST"])
@login_required
def dismiss_email_draft(draft_id):
    """User tapped Cancel -- nothing is ever sent for a dismissed draft.
    Only a still-pending draft can be cancelled; anything else answers 409
    with its real status, so the card never shows "cancelled" for an email
    that already went out."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    _ensure_email_draft_columns(cur, db)
    cur.execute(
        f"UPDATE email_drafts SET status = 'dismissed', resolved_at = now() "
        f"WHERE id = %s AND user_id = %s AND status = 'pending' RETURNING {_EMAIL_ROW_COLUMNS}",
        (draft_id, user_id),
    )
    updated = cur.fetchone()
    if updated:
        # No-op unless this draft came from file_vehicle_insurance_claim.
        cur.execute(
            "UPDATE vehicle_insurance_claims SET status = 'dismissed', resolved_at = now() WHERE email_draft_id = %s",
            (draft_id,),
        )
    db.commit()
    if updated:
        return jsonify({**_email_record_payload(updated), "ok": True})
    cur.execute(f"SELECT {_EMAIL_ROW_COLUMNS} FROM email_drafts WHERE id = %s AND user_id = %s", (draft_id, user_id))
    current = cur.fetchone()
    if not current:
        return jsonify({"ok": False, "error": "No email with that id"}), 404
    payload = _email_record_payload(current)
    payload.update(ok=False, error=f"This draft can no longer be cancelled. {payload['verdict']}")
    return jsonify(payload), 409


def _email_draft_attachments_list(cur, draft_id):
    cur.execute(
        "SELECT id, filename, content_type, created_at FROM email_draft_attachments "
        "WHERE draft_id = %s ORDER BY created_at",
        (draft_id,),
    )
    return [
        {"id": r["id"], "filename": r["filename"], "content_type": r["content_type"]}
        for r in cur.fetchall()
    ]


@app.route("/email-drafts/<int:draft_id>/attachments", methods=["POST"])
@login_required
def attach_email_draft_file(draft_id):
    """User tapped Attach on a still-pending EmailDraftCard -- object_key
    already exists in R2 (the client already did presign+PUT+confirm via
    the same /uploads/* flow chat/DM attachments use, see upload_service.dart),
    this just records which draft it belongs to. confirm_email_draft
    downloads the real bytes from R2 at send time; nothing is fetched or
    duplicated here. Returns the draft's full attachment list so the
    client can update its card from this response alone."""
    import storage
    blocked = storage.storage_feature_check()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    object_key = (data.get("object_key") or "").strip()
    filename = (data.get("filename") or "").strip()
    content_type = (data.get("content_type") or "").strip() or None
    if not object_key or not filename:
        return jsonify({"error": "object_key and filename are required"}), 400

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    # FOR UPDATE: a send that starts at the same moment waits for this
    # insert, so a file is never "attached" to an email that already left.
    cur.execute("SELECT status FROM email_drafts WHERE id = %s AND user_id = %s FOR UPDATE", (draft_id, user_id))
    row = cur.fetchone()
    if not row:
        db.rollback()
        return jsonify({"ok": False, "error": "No email with that id"}), 404
    if row["status"] != "pending":
        db.rollback()
        return jsonify({"ok": False, "status": row["status"],
                        "error": "This email is no longer a draft, so files can't be added to it."}), 409

    size = storage.object_size(object_key)
    if size is None:
        db.rollback()
        return jsonify({"ok": False, "error": "The file didn't finish uploading. Please attach it again."}), 400
    if size > storage.DOWNLOAD_MAX_BYTES:
        db.rollback()
        storage.delete_object(object_key)
        limit_mb = storage.DOWNLOAD_MAX_BYTES // (1024 * 1024)
        return jsonify({"ok": False, "error": f"That file is too large to email (the limit is {limit_mb} MB)."}), 400

    cur.execute(
        "INSERT INTO email_draft_attachments (draft_id, object_key, filename, content_type) "
        "VALUES (%s, %s, %s, %s)",
        (draft_id, object_key, filename, content_type),
    )
    db.commit()
    return jsonify({"ok": True, "attachments": _email_draft_attachments_list(cur, draft_id)})


@app.route("/email-drafts/<int:draft_id>/attachments/<int:attachment_id>", methods=["DELETE"])
@login_required
def remove_email_draft_attachment(draft_id, attachment_id):
    """User tapped the '×' on an attachment chip before sending -- same
    reversibility every other draft/card action already has."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT a.object_key FROM email_draft_attachments a JOIN email_drafts d ON d.id = a.draft_id "
        "WHERE a.id = %s AND a.draft_id = %s AND d.user_id = %s AND d.status = 'pending'",
        (attachment_id, draft_id, user_id),
    )
    row = cur.fetchone()
    if not row:
        return jsonify({"error": "No matching attachment on a pending draft with that id"}), 404

    cur.execute("DELETE FROM email_draft_attachments WHERE id = %s", (attachment_id,))
    db.commit()
    import storage
    storage.delete_object(row["object_key"])
    return jsonify({"ok": True, "attachments": _email_draft_attachments_list(cur, draft_id)})


@app.route("/message-drafts/<int:draft_id>/confirm", methods=["POST"])
@login_required
def confirm_message_draft(draft_id):
    """User tapped Send on a MessageDraftCard (see _tool_message_friend) --
    the one point where a drafted direct message actually goes out. Does
    the INSERT INTO direct_messages + push/FCM that _tool_message_friend
    used to do immediately, same shape as confirm_email_draft above."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT friend_id, content FROM message_drafts "
        "WHERE id = %s AND user_id = %s AND status = 'pending'",
        (draft_id, user_id),
    )
    draft = cur.fetchone()
    if not draft:
        return jsonify({"error": "No pending draft with that id"}), 404

    cur.execute(
        "INSERT INTO direct_messages (sender_id, recipient_id, content) VALUES (%s, %s, %s) RETURNING id",
        (user_id, draft["friend_id"], draft["content"]),
    )
    message_id = cur.fetchone()["id"]
    cur.execute(
        "UPDATE message_drafts SET status = 'sent', resolved_at = now() WHERE id = %s",
        (draft_id,),
    )
    db.commit()

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    sender_name = cur.fetchone()["username"]
    push_notification(draft["friend_id"], {
        "type": "direct_message",
        "message": {"id": message_id, "sender_id": user_id, "recipient_id": draft["friend_id"], "content": draft["content"]},
        "sender_username": sender_name,
    })
    _spawn_background(send_fcm_to_user,
        draft["friend_id"], title=sender_name, body=draft["content"],
        data={"type": "direct_message", "sender_id": str(user_id), "message_id": str(message_id)},
    )
    return jsonify({"ok": True, "status": "sent"})


@app.route("/message-drafts/<int:draft_id>/dismiss", methods=["POST"])
@login_required
def dismiss_message_draft(draft_id):
    """User tapped Cancel -- nothing is ever sent for a dismissed draft."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "UPDATE message_drafts SET status = 'dismissed', resolved_at = now() "
        "WHERE id = %s AND user_id = %s AND status = 'pending' RETURNING id",
        (draft_id, user_id),
    )
    updated = cur.fetchone()
    db.commit()
    if not updated:
        return jsonify({"error": "No pending draft with that id"}), 404
    return jsonify({"ok": True, "status": "dismissed"})


@app.route("/tasks/<int:task_id>", methods=["DELETE"])
@login_required
def delete_task(task_id):
    """Permanently removes a task -- unlike completing/reopening, this is
    not reversible from the UI. Matches delete_conversation's shape (DELETE
    verb, id + ownership check, RETURNING id to detect a no-op)."""
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "DELETE FROM tasks WHERE id = %s AND user_id = %s RETURNING id",
        (task_id, current_user_id()),
    )
    deleted = cur.fetchone()
    db.commit()
    if not deleted:
        return jsonify({"error": "Task not found"}), 404
    return jsonify({"ok": True})


@app.route("/tasks/<int:task_id>/edit", methods=["POST"])
@login_required
def edit_task(task_id):
    """Corrects a task's description/due_date after extraction -- the LLM
    sometimes mishears/misparses. Update in place (not delete+recreate) so
    reminder_at/email_sent/status history isn't lost."""
    data = request.get_json(silent=True) or {}
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id FROM tasks WHERE id = %s AND user_id = %s", (task_id, current_user_id())
    )
    if not cur.fetchone():
        return jsonify({"error": "Task not found"}), 404

    fields, params = [], []
    if "description" in data:
        description = (data.get("description") or "").strip()
        if not description:
            return jsonify({"error": "description cannot be empty"}), 400
        fields.append("description = %s")
        params.append(description)
    if "due_date" in data:
        fields.append("due_date = %s")
        params.append((data.get("due_date") or "").strip() or None)
    if not fields:
        return jsonify({"error": "Nothing to update -- provide description and/or due_date"}), 400

    fields.append("updated_at = now()")
    params.append(task_id)
    cur.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = %s", params)
    db.commit()
    return jsonify({"ok": True})


@app.route("/tasks/<int:task_id>/mark_reminded", methods=["POST"])
@login_required
def mark_reminded(task_id):
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id FROM tasks WHERE id = %s AND user_id = %s", (task_id, current_user_id())
    )
    if not cur.fetchone():
        return jsonify({"error": "Task not found"}), 404
    cur.execute("UPDATE tasks SET reminder_sent = TRUE WHERE id = %s", (task_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/profiles", methods=["GET"])
@login_required
def list_profiles():
    """Groups observations by canonical profile (not raw speaker_label text
    -- 'Kunal' and 'kunal' notes land under the same person), and reports
    every category each profile has ever been seen under via the stored
    profile_categories mapping rather than re-deriving it from conversations
    on every request."""
    db = get_db()
    cur = dict_cursor(db)
    user_id = current_user_id()

    cur.execute(
        "SELECT n.profile_id, COALESCE(sp.name, n.speaker_label) AS display_name, "
        "n.observation, n.created_at, n.conversation_id, "
        "COALESCE(c.category, 'personal') AS category "
        "FROM personality_notes n "
        "LEFT JOIN conversations c ON c.id = n.conversation_id "
        "LEFT JOIN speaker_profiles sp ON sp.id = n.profile_id "
        "WHERE n.user_id = %s ORDER BY display_name, n.created_at DESC",
        (user_id,),
    )
    rows = cur.fetchall()

    cur.execute(
        "SELECT pc.profile_id, pc.category, pc.last_seen_at "
        "FROM profile_categories pc "
        "JOIN speaker_profiles sp ON sp.id = pc.profile_id "
        "WHERE sp.user_id = %s",
        (user_id,),
    )
    categories_by_profile = {}
    for r in cur.fetchall():
        categories_by_profile.setdefault(r["profile_id"], []).append(
            (r["category"], r["last_seen_at"])
        )

    profiles = {}
    for r in rows:
        label = r["display_name"]
        entry = profiles.setdefault(label, {"profile_id": r["profile_id"], "notes": []})
        entry["notes"].append(
            {
                "observation": r["observation"],
                "created_at": r["created_at"].isoformat() if isinstance(r["created_at"], datetime) else r["created_at"],
                "conversation_id": r["conversation_id"],
                "category": r["category"],
            }
        )

    for label, entry in profiles.items():
        pid = entry["profile_id"]
        cats = categories_by_profile.get(pid)
        if cats:
            cats_sorted = sorted(cats, key=lambda c: c[1], reverse=True)
            entry["categories"] = [c[0] for c in cats_sorted]
            entry["last_seen"] = cats_sorted[0][1].isoformat()
        else:
            # Legacy rows from before profile_id/profile_categories existed
            # (or a profile whose notes predate the migration) -- fall back
            # to deriving straight from this profile's own notes.
            seen = []
            for n in entry["notes"]:
                if n["category"] not in seen:
                    seen.append(n["category"])
            entry["categories"] = seen
            entry["last_seen"] = entry["notes"][0]["created_at"] if entry["notes"] else None

    return jsonify(profiles)


@app.route("/profiles/<int:profile_id>", methods=["DELETE"])
@login_required
def delete_profile(profile_id):
    """Deletes a person's profile entirely -- their identity row plus every
    observation and category association tied to it (both FKs are ON DELETE
    CASCADE), not just a rename/unlink. Deleting only the identity and
    leaving notes behind would let the free-text speaker_label resurface
    the same person right back into the list via list_profiles()'s legacy
    fallback grouping."""
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "DELETE FROM speaker_profiles WHERE id = %s AND user_id = %s RETURNING id",
        (profile_id, current_user_id()),
    )
    deleted = cur.fetchone()
    db.commit()
    if not deleted:
        return jsonify({"error": "Profile not found"}), 404
    return jsonify({"ok": True})


@app.route("/profiles/<int:profile_id>/rename", methods=["POST"])
@login_required
def rename_profile(profile_id):
    """Fixes a misheard/misspelled name. Rejects (409) instead of silently
    merging if the new name collides with a different existing profile --
    a rename shouldn't surprise-merge two people's histories together."""
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip()
    if not new_name:
        return jsonify({"error": "name is required"}), 400

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id FROM speaker_profiles WHERE id = %s AND user_id = %s", (profile_id, user_id)
    )
    if not cur.fetchone():
        return jsonify({"error": "Profile not found"}), 404

    cur.execute(
        "SELECT id FROM speaker_profiles WHERE user_id = %s AND lower(name) = lower(%s) AND id != %s",
        (user_id, new_name, profile_id),
    )
    if cur.fetchone():
        return jsonify({"error": "A profile with that name already exists"}), 409

    cur.execute("UPDATE speaker_profiles SET name = %s WHERE id = %s", (new_name, profile_id))
    db.commit()
    return jsonify({"ok": True, "name": new_name})


@app.route("/speakers", methods=["GET"])
@login_required
def list_speakers():
    """Every person this user has ever named a speaker as, across all their
    conversations -- the pick-list the "new speaker detected" prompt (and
    mid-session remapping) draws from, so diarization mistakenly splitting
    one real person into a second session-local index doesn't require
    retyping their name from scratch."""
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, name FROM speaker_profiles WHERE user_id = %s ORDER BY name",
        (current_user_id(),),
    )
    return jsonify([dict(r) for r in cur.fetchall()])


# ---------------------------------------------------------------------------
# Friends
# ---------------------------------------------------------------------------

@app.route("/friends", methods=["GET"])
@login_required
def list_friends():
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT users.id, users.username, users.profile_picture_url, friendships.nickname, friendships.created_at AS friends_since FROM friendships "
        "JOIN users ON users.id = friendships.friend_id "
        "WHERE friendships.user_id = %s ORDER BY COALESCE(friendships.nickname, users.username)",
        (user_id,),
    )
    friends = [dict(r) for r in cur.fetchall()]
    friend_ids = [f["id"] for f in friends]

    # Last-call summary per friend, for the WhatsApp/Telegram-style call-log
    # subtitle in the friends list -- a group call counts toward EVERY
    # friend who was also a participant (the cp_friend join naturally
    # produces one row per other participant, not just one overall).
    last_calls = {}
    call_counts = {}
    if friend_ids:
        cur.execute(
            "SELECT DISTINCT ON (cp_friend.user_id) "
            "cp_friend.user_id AS friend_id, calls.created_at AS last_call_at, "
            "(calls.initiator_user_id = %(me)s) AS outgoing "
            "FROM calls "
            "JOIN call_participants cp_me ON cp_me.call_id = calls.id AND cp_me.user_id = %(me)s "
            "JOIN call_participants cp_friend ON cp_friend.call_id = calls.id AND cp_friend.user_id != %(me)s "
            "WHERE cp_friend.user_id = ANY(%(friend_ids)s) "
            "ORDER BY cp_friend.user_id, calls.created_at DESC",
            {"me": user_id, "friend_ids": friend_ids},
        )
        last_calls = {r["friend_id"]: r for r in cur.fetchall()}

        cur.execute(
            "SELECT cp_friend.user_id AS friend_id, COUNT(*) AS call_count "
            "FROM calls "
            "JOIN call_participants cp_me ON cp_me.call_id = calls.id AND cp_me.user_id = %(me)s "
            "JOIN call_participants cp_friend ON cp_friend.call_id = calls.id AND cp_friend.user_id != %(me)s "
            "WHERE cp_friend.user_id = ANY(%(friend_ids)s) "
            "GROUP BY cp_friend.user_id",
            {"me": user_id, "friend_ids": friend_ids},
        )
        call_counts = {r["friend_id"]: r["call_count"] for r in cur.fetchall()}

    for f in friends:
        last = last_calls.get(f["id"])
        f["last_call_at"] = last["last_call_at"].isoformat() if last else None
        f["last_call_outgoing"] = last["outgoing"] if last else None
        f["call_count"] = call_counts.get(f["id"], 0)
        if f.get("friends_since"):
            f["friends_since"] = f["friends_since"].isoformat()

    return jsonify(friends)


@app.route("/friends/search", methods=["GET"])
@login_required
def search_extended_network():
    """Friends-of-friends matching `q` by username -- the discovery half of
    the Friends screen's search box (the direct-friends half is a client-
    side filter over the already-loaded GET /friends list, no backend call
    needed for that part). Two-hop join over the same bidirectional
    friendships table GET /friends already uses: for each of the caller's
    own friends, find THEIR friends who aren't the caller and aren't
    already a direct friend of the caller. mutual_via names which of the
    caller's own friends connects them (their nickname if the caller has
    set one, matching Friend.displayName's own fallback) -- can be more
    than one name if several of the caller's friends all know this person.

    Matched on username only, never nickname -- a nickname is the caller's
    own private label for a DIRECT friend (see Friend.displayName's doc
    comment); the caller has no such label for someone two hops away."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT u.id, u.username, u.profile_picture_url, "
        "array_agg(DISTINCT COALESCE(mf.nickname, mu.username)) AS mutual_via "
        "FROM friendships f1 "
        "JOIN friendships f2 ON f2.user_id = f1.friend_id "
        "JOIN users u ON u.id = f2.friend_id "
        "JOIN friendships mf ON mf.user_id = %(me)s AND mf.friend_id = f1.friend_id "
        "JOIN users mu ON mu.id = f1.friend_id "
        "WHERE f1.user_id = %(me)s "
        "AND f2.friend_id != %(me)s "
        "AND f2.friend_id NOT IN (SELECT friend_id FROM friendships WHERE user_id = %(me)s) "
        "AND u.username ILIKE %(pattern)s "
        "GROUP BY u.id, u.username, u.profile_picture_url "
        "ORDER BY u.username LIMIT 20",
        {"me": user_id, "pattern": f"%{q}%"},
    )
    return jsonify([serialize_row(r) for r in cur.fetchall()])


@app.route("/friends/<int:friend_id>/calls", methods=["GET"])
@login_required
def friend_call_history(friend_id):
    """Full call log with one friend, newest first -- what the (i)/detail
    view drills into from the summary shown in GET /friends."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s",
        (user_id, friend_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    cur.execute(
        "SELECT calls.id AS call_id, calls.created_at, calls.ended_at, calls.status, "
        "(calls.initiator_user_id = %(me)s) AS outgoing, "
        "cp_me.status AS my_status "
        "FROM calls "
        "JOIN call_participants cp_me ON cp_me.call_id = calls.id AND cp_me.user_id = %(me)s "
        "JOIN call_participants cp_friend ON cp_friend.call_id = calls.id AND cp_friend.user_id = %(friend_id)s "
        "ORDER BY calls.created_at DESC",
        {"me": user_id, "friend_id": friend_id},
    )
    return jsonify([serialize_row(r) for r in cur.fetchall()])


@app.route("/friends/add", methods=["POST"])
@login_required
def add_friend():
    data = request.get_json(silent=True) or {}
    friend_code = (data.get("friend_code") or "").strip()
    if not friend_code:
        return jsonify({"error": "friend_code is required"}), 400

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT id, username FROM users WHERE friend_code = %s", (friend_code,))
    target = cur.fetchone()
    if not target:
        return jsonify({"error": "No user found with that friend code"}), 404
    if target["id"] == user_id:
        return jsonify({"error": "You can't add yourself as a friend"}), 400

    cur.execute(
        "SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s",
        (user_id, target["id"]),
    )
    if cur.fetchone():
        return jsonify({"error": "Already friends"}), 409

    # Both directions, in one transaction -- either both rows land or neither does.
    cur.execute(
        "INSERT INTO friendships (user_id, friend_id) VALUES (%s, %s), (%s, %s)",
        (user_id, target["id"], target["id"], user_id),
    )
    db.commit()
    return jsonify({"ok": True, "friend": {"id": target["id"], "username": target["username"]}})


@app.route("/friends/<int:friend_id>", methods=["DELETE"])
@login_required
def remove_friend(friend_id):
    """Unfriend -- removes both directions of the relationship, same
    transaction, mirroring how add_friend() creates both at once."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "DELETE FROM friendships WHERE (user_id = %s AND friend_id = %s) "
        "OR (user_id = %s AND friend_id = %s) RETURNING id",
        (user_id, friend_id, friend_id, user_id),
    )
    deleted = cur.fetchall()
    db.commit()
    if not deleted:
        return jsonify({"error": "Not friends with that user"}), 404
    return jsonify({"ok": True})


@app.route("/friends/<int:friend_id>/nickname", methods=["POST"])
@login_required
def set_friend_nickname(friend_id):
    """Sets *my* local name for this friend -- can't rename their actual
    account, so this lives on my direction of the friendship row only (each
    direction is already its own row, see add_friend)."""
    data = request.get_json(silent=True) or {}
    nickname = (data.get("nickname") or "").strip() or None  # empty clears it
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "UPDATE friendships SET nickname = %s WHERE user_id = %s AND friend_id = %s RETURNING id",
        (nickname, user_id, friend_id),
    )
    updated = cur.fetchone()
    db.commit()
    if not updated:
        return jsonify({"error": "Not friends with that user"}), 404
    return jsonify({"ok": True, "nickname": nickname})


_COGNITIVE_SHARING_LEVELS = ("off", "limited", "collaborative")
_COGNITIVE_SHARING_RANK = {level: i for i, level in enumerate(_COGNITIVE_SHARING_LEVELS)}


@app.route("/friends/<int:friend_id>/cognitive-sharing", methods=["GET"])
@login_required
def get_cognitive_sharing(friend_id):
    """My own sharing level for this friend, plus whether BOTH directions
    are currently >= 'limited' (the bilateral gate the on-demand suggestion
    feature is gated on -- see emotional_intelligence/
    COGNITIVE_SHARING_INTERVENTION_PLAN.md). Deliberately never returns the
    other side's actual level -- that itself would leak their privacy
    posture; the UI only ever learns whether the feature is available."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s",
        (user_id, friend_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    cur.execute(
        "SELECT user_id, level FROM cognitive_sharing_settings "
        "WHERE (user_id = %s AND friend_id = %s) OR (user_id = %s AND friend_id = %s)",
        (user_id, friend_id, friend_id, user_id),
    )
    levels_by_user = {row["user_id"]: row["level"] for row in cur.fetchall()}
    my_level = levels_by_user.get(user_id, "off")
    their_level = levels_by_user.get(friend_id, "off")
    both_enabled = (
        _COGNITIVE_SHARING_RANK[my_level] >= _COGNITIVE_SHARING_RANK["limited"]
        and _COGNITIVE_SHARING_RANK[their_level] >= _COGNITIVE_SHARING_RANK["limited"]
    )
    return jsonify({"my_level": my_level, "both_enabled": both_enabled})


@app.route("/friends/<int:friend_id>/cognitive-sharing", methods=["POST"])
@login_required
def set_cognitive_sharing(friend_id):
    data = request.get_json(silent=True) or {}
    level = (data.get("level") or "").strip().lower()
    if level not in _COGNITIVE_SHARING_LEVELS:
        return jsonify({"error": f"level must be one of {_COGNITIVE_SHARING_LEVELS}"}), 400

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s",
        (user_id, friend_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    cur.execute(
        "INSERT INTO cognitive_sharing_settings (user_id, friend_id, level) "
        "VALUES (%s, %s, %s) "
        "ON CONFLICT (user_id, friend_id) DO UPDATE SET level = EXCLUDED.level, updated_at = now()",
        (user_id, friend_id, level),
    )
    db.commit()
    return jsonify({"ok": True, "my_level": level})


COGNITIVE_SUGGESTION_DM_LIMIT = 30


def _cognitive_sharing_levels(cur, user_id, friend_id):
    """Both directions' levels for a pair -- shared by the on-demand
    suggestion endpoint below and get_cognitive_sharing above (kept as a
    separate small helper rather than refactoring get_cognitive_sharing
    itself, so that already-shipped/verified endpoint's behavior can't
    regress from a change made for this new one)."""
    cur.execute(
        "SELECT user_id, level FROM cognitive_sharing_settings "
        "WHERE (user_id = %s AND friend_id = %s) OR (user_id = %s AND friend_id = %s)",
        (user_id, friend_id, friend_id, user_id),
    )
    levels_by_user = {row["user_id"]: row["level"] for row in cur.fetchall()}
    return levels_by_user.get(user_id, "off"), levels_by_user.get(friend_id, "off")


def _serialize_cognitive_suggestion(row, viewer_id):
    """Never includes user_a/user_b's raw memory -- only the already-
    synthesized suggestion_text -- and reports dismissed/shown from the
    viewer's own side only, mirroring get_cognitive_sharing's own
    never-leak-the-other-side's-state discipline."""
    is_a = row["user_a"] == viewer_id
    return {
        "id": row["id"],
        "suggestion_text": row["suggestion_text"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "dismissed": row["dismissed_by_a"] if is_a else row["dismissed_by_b"],
    }


@app.route("/friends/<int:friend_id>/cognitive-suggestion", methods=["POST"])
@login_required
def request_cognitive_suggestion(friend_id):
    """On-demand 'find common ground' trigger -- v1 per
    COGNITIVE_SHARING_INTERVENTION_PLAN.md is deliberately on-demand only,
    not automatic background triggering, to avoid unwanted LLM spend/spam
    until there's real usage data. Bilateral gate is checked here, before
    any subject resolution or LLM call touches either person's data -- not
    an afterthought filter on the output."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s", (user_id, friend_id))
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    my_level, their_level = _cognitive_sharing_levels(cur, user_id, friend_id)
    if _COGNITIVE_SHARING_RANK[my_level] < _COGNITIVE_SHARING_RANK["limited"]:
        return jsonify({"error": "Turn on Cognitive Sharing for this friend first."}), 403
    if _COGNITIVE_SHARING_RANK[their_level] < _COGNITIVE_SHARING_RANK["limited"]:
        return jsonify({"error": "Ask them to turn on Cognitive Sharing too -- both sides need it on."}), 403

    cur.execute(
        "SELECT id, sender_id, content FROM direct_messages "
        "WHERE (sender_id = %(me)s AND recipient_id = %(friend)s) "
        "OR (sender_id = %(friend)s AND recipient_id = %(me)s) "
        "ORDER BY id DESC LIMIT %(limit)s",
        {"me": user_id, "friend": friend_id, "limit": COGNITIVE_SUGGESTION_DM_LIMIT},
    )
    dm_rows = list(reversed(cur.fetchall()))
    last_message_id = dm_rows[-1]["id"] if dm_rows else None
    recent_dm_context = "\n".join(
        f"- {'Them' if r['sender_id'] == friend_id else 'Me'}: {r['content']}" for r in dm_rows
    )

    try:
        from emotional_intelligence.cognitive_sharing import generate_common_ground_suggestion
        suggestion_text = generate_common_ground_suggestion(cur, user_id, friend_id, recent_dm_context)
    except Exception as exc:
        print(f"[cognitive_sharing] request_cognitive_suggestion failed: {exc!r}")
        suggestion_text = None

    if not suggestion_text:
        return jsonify({"suggestion": None, "message": "Nothing to suggest right now."})

    user_a, user_b = (user_id, friend_id) if user_id < friend_id else (friend_id, user_id)
    shown_column = "shown_to_a_at" if user_id == user_a else "shown_to_b_at"
    cur.execute(
        f"INSERT INTO cognitive_suggestions (user_a, user_b, suggestion_text, source_message_id, {shown_column}) "
        f"VALUES (%s, %s, %s, %s, now()) "
        f"RETURNING id, user_a, user_b, suggestion_text, created_at, dismissed_by_a, dismissed_by_b",
        (user_a, user_b, suggestion_text, last_message_id),
    )
    row = cur.fetchone()
    db.commit()

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    requester_name = cur.fetchone()["username"]
    push_notification(friend_id, {
        "type": "cognitive_suggestion", "suggestion_id": row["id"], "friend_id": user_id,
    })
    _spawn_background(send_fcm_to_user, 
        friend_id, title="Cognitive Sharing", body=f"A suggestion for you and {requester_name}",
        data={"type": "cognitive_suggestion", "suggestion_id": str(row["id"]), "friend_id": str(user_id)},
    )

    return jsonify({"suggestion": _serialize_cognitive_suggestion(row, user_id)})


@app.route("/friends/<int:friend_id>/cognitive-suggestion", methods=["GET"])
@login_required
def get_latest_cognitive_suggestion(friend_id):
    """Latest suggestion for this pair not yet dismissed by me -- used for
    initial screen load and by whichever side didn't request it, after
    they've been notified via push_notification/FCM (the notification
    payload only carries an id; this is what actually loads the text).
    Marks shown_to_<me>_at on first fetch."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s", (user_id, friend_id))
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    user_a, user_b = (user_id, friend_id) if user_id < friend_id else (friend_id, user_id)
    dismissed_column = "dismissed_by_a" if user_id == user_a else "dismissed_by_b"
    shown_column = "shown_to_a_at" if user_id == user_a else "shown_to_b_at"
    cur.execute(
        f"SELECT id, user_a, user_b, suggestion_text, created_at, dismissed_by_a, dismissed_by_b "
        f"FROM cognitive_suggestions WHERE user_a = %s AND user_b = %s AND {dismissed_column} = false "
        f"ORDER BY id DESC LIMIT 1",
        (user_a, user_b),
    )
    row = cur.fetchone()
    if not row:
        return jsonify({"suggestion": None})

    cur.execute(f"UPDATE cognitive_suggestions SET {shown_column} = COALESCE({shown_column}, now()) WHERE id = %s", (row["id"],))
    db.commit()
    return jsonify({"suggestion": _serialize_cognitive_suggestion(row, user_id)})


@app.route("/friends/<int:friend_id>/cognitive-suggestion/<int:suggestion_id>/dismiss", methods=["POST"])
@login_required
def dismiss_cognitive_suggestion(friend_id, suggestion_id):
    """Each side dismisses independently -- dismissing on my device must
    never affect what the other participant still sees (guardrail #3 in
    COGNITIVE_SHARING_INTERVENTION_PLAN.md)."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    user_a, user_b = (user_id, friend_id) if user_id < friend_id else (friend_id, user_id)
    dismissed_column = "dismissed_by_a" if user_id == user_a else "dismissed_by_b"
    cur.execute(
        f"UPDATE cognitive_suggestions SET {dismissed_column} = true "
        f"WHERE id = %s AND user_a = %s AND user_b = %s RETURNING id",
        (suggestion_id, user_a, user_b),
    )
    updated = cur.fetchone()
    db.commit()
    if not updated:
        return jsonify({"error": "Suggestion not found"}), 404
    return jsonify({"ok": True})


@app.route("/friends/<int:friend_id>/mood", methods=["GET"])
@login_required
def friend_mood(friend_id):
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s",
        (user_id, friend_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    # A single compiled emoji for the current 2-hour window, not a raw
    # timeline -- see compute_compiled_mood/mood_bucket_bounds. Falls back
    # to the most recent earlier window today if nothing's logged yet in
    # the current one.
    bucket_start, bucket_end = mood_bucket_bounds()
    compiled = compute_compiled_mood(cur, friend_id, bucket_start, bucket_end)

    if not compiled:
        since_local_midnight = datetime.now().astimezone().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        cur.execute(
            "SELECT created_at FROM mood_logs WHERE user_id = %s AND created_at >= %s "
            "ORDER BY created_at DESC LIMIT 1",
            (friend_id, since_local_midnight),
        )
        last = cur.fetchone()
        if last:
            bucket_start, bucket_end = mood_bucket_bounds(last["created_at"])
            compiled = compute_compiled_mood(cur, friend_id, bucket_start, bucket_end)

    response = {
        "friend_id": friend_id,
        "window_start": bucket_start.isoformat(),
        "window_end": bucket_end.isoformat(),
        "mood_label": compiled["mood_label"] if compiled else None,
        "emoji": compiled["emoji"] if compiled else None,
    }
    try:
        from emotional_intelligence.ei_adapter import get_friend_relationship_insight
        insight = get_friend_relationship_insight(user_id, friend_id)
        if insight:
            response["ei_relationship_insight"] = insight
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior

    return jsonify(response)


@app.route("/insights/digest", methods=["GET"])
@login_required
def latest_digest():
    """Returns the current user's most recent weekly digest (a JSON array
    of insight cards -- see emotional_intelligence/weekly_digest.py and
    nudges/nudge_engine.py's _check_weekly_digest, which writes these).
    Marks it viewed on first fetch. Empty response (not an error) if none
    exists yet -- a brand-new account, or one with no EI data yet, simply
    hasn't had a digest generated."""
    user_id = current_user_id()
    digest = None
    try:
        from emotional_intelligence.ei_adapter import get_and_mark_weekly_digest_viewed
        digest = get_and_mark_weekly_digest_viewed(user_id)
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
    return jsonify({"digest": digest})


ATTACHMENT_SUMMARY_MAX_CHARS = 6000
ATTACHMENT_SUMMARY_MAX_WORDS = 30
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _extract_document_text(file_bytes, attachment_type):
    """Best-effort text extraction for the Cognitive Sharing attachment-
    summary feature below -- supports the document types worth summarizing
    (PDF, Word, plain text); anything else (old binary .doc, zip, images,
    unknown) returns None rather than raising, since a missing summary is a
    fine degraded outcome but a broken message send is not."""
    try:
        if attachment_type == "application/pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(file_bytes))
            return "\n".join((page.extract_text() or "") for page in reader.pages[:20])
        if attachment_type == _DOCX_MIME:
            import docx
            document = docx.Document(io.BytesIO(file_bytes))
            return "\n".join(p.text for p in document.paragraphs)
        if attachment_type.startswith("text/"):
            return file_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return None
    return None


def _generate_attachment_summary(attachment_url, attachment_type):
    """Cognitive Sharing add-on (see
    emotional_intelligence/COGNITIVE_SHARING_INTERVENTION_PLAN.md): when
    both people in a DM pair have sharing turned on, a shared document gets
    a short 20-30 word summary so the recipient knows what it is without
    opening it. The caller (send_direct_message) already checked the
    bilateral gate and already committed the message row -- this is
    deliberately best-effort end to end (download failure, unsupported
    file type, or LLM error all just mean no summary, never a failed send)."""
    import storage
    key = storage.key_from_public_url(attachment_url)
    if not key:
        return None
    file_bytes = storage.download_object(key)
    if not file_bytes:
        return None
    text = _extract_document_text(file_bytes, attachment_type or "")
    if not text or not text.strip():
        return None

    try:
        reply = call_llm([
            {"role": "system", "content": (
                "Reply with ONLY a short summary of the document text below -- "
                "20 to 30 words maximum, a single snippet of plain prose, no "
                "quotes, no markdown, no preamble like 'This document is about'."
            )},
            {"role": "user", "content": text[:ATTACHMENT_SUMMARY_MAX_CHARS]},
        ])
    except Exception:
        return None

    summary = (reply or "").strip().strip('"').strip("'")
    if not summary:
        return None
    words = summary.split()
    if len(words) > ATTACHMENT_SUMMARY_MAX_WORDS:
        summary = " ".join(words[:ATTACHMENT_SUMMARY_MAX_WORDS]).rstrip(",.;:") + "â€¦"
    return summary


@app.route("/friends/<int:friend_id>/messages", methods=["GET"])
@login_required
def list_direct_messages(friend_id):
    """Message history with one friend, oldest-first (matching every other
    message list in this app), paginated via ?before_id= for loading older
    messages on scroll-up -- the client's LocalCache keeps the most recent
    page on-device, so this is only hit for a thread's first load or when
    scrolling past what's cached."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s", (user_id, friend_id))
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    limit = min(request.args.get("limit", type=int) or 50, 100)
    before_id = request.args.get("before_id", type=int)
    params = {"me": user_id, "friend": friend_id, "limit": limit}
    extra = ""
    if before_id:
        extra = "AND direct_messages.id < %(before_id)s"
        params["before_id"] = before_id
    cur.execute(
        f"SELECT id, sender_id, recipient_id, content, created_at, delivered_at, read_at, "
        f"attachment_url, attachment_type, thumbnail_data_url, attachment_summary FROM direct_messages "
        f"WHERE ((sender_id = %(me)s AND recipient_id = %(friend)s) "
        f"OR (sender_id = %(friend)s AND recipient_id = %(me)s)) {extra} "
        f"ORDER BY id DESC LIMIT %(limit)s",
        params,
    )
    messages = [serialize_row(r) for r in cur.fetchall()]
    messages.reverse()
    return jsonify(messages)


_dm_client_id_ready = False
_dm_client_id_lock = threading.Lock()


def _ensure_dm_client_id_column(cur, db):
    """Lazy, idempotent: direct_messages.client_id + its per-sender unique
    index (see send_direct_message). Same pattern as meet/schema.py."""
    global _dm_client_id_ready
    if _dm_client_id_ready:
        return
    with _dm_client_id_lock:
        if _dm_client_id_ready:
            return
        cur.execute("ALTER TABLE direct_messages ADD COLUMN IF NOT EXISTS client_id TEXT")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_direct_messages_sender_client "
                    "ON direct_messages (sender_id, client_id) WHERE client_id IS NOT NULL")
        db.commit()
        _dm_client_id_ready = True


@app.route("/friends/<int:friend_id>/messages", methods=["POST"])
@login_required
def send_direct_message(friend_id):
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    # Object storage (Cloudflare R2) attachment fields -- all optional and
    # independent of R2_STORAGE_ENABLED itself (a plain text message must
    # keep working even on a deployment that's never configured R2; this
    # route just stores whatever URL it's handed, it never talks to R2
    # directly -- see /uploads/confirm for where that actually happens).
    # An attachment lets `content` be empty (an image/file with no
    # caption), matching WhatsApp/Telegram -- but a message needs at least
    # one of the two.
    attachment_url = (data.get("attachment_url") or "").strip() or None
    attachment_type = (data.get("attachment_type") or "").strip() or None
    thumbnail_data_url = data.get("thumbnail_data_url") or None
    if not content and not attachment_url:
        return jsonify({"error": "content is required"}), 400
    if thumbnail_data_url and len(thumbnail_data_url) > 60_000:
        return jsonify({"error": "thumbnail_data_url is too large"}), 400

    # Idempotency key from the client (the web outbox's localId): a retry of
    # a send that actually reached the server returns the original row
    # instead of storing -- and pushing -- the message a second time.
    # Confirmed live: messages arrived twice at the recipient.
    client_id = (data.get("client_id") or "").strip()[:64] or None

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT 1 FROM friendships WHERE user_id = %s AND friend_id = %s", (user_id, friend_id))
    if not cur.fetchone():
        return jsonify({"error": "Not friends with that user"}), 403

    columns = ("id, sender_id, recipient_id, content, created_at, delivered_at, read_at, "
               "attachment_url, attachment_type, thumbnail_data_url")
    if client_id:
        _ensure_dm_client_id_column(cur, db)
        cur.execute(
            "INSERT INTO direct_messages (sender_id, recipient_id, content, attachment_url, attachment_type, "
            "thumbnail_data_url, client_id) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (sender_id, client_id) WHERE client_id IS NOT NULL DO NOTHING "
            f"RETURNING {columns}",
            (user_id, friend_id, content, attachment_url, attachment_type, thumbnail_data_url, client_id),
        )
        row = cur.fetchone()
        if row is None:  # already stored by an earlier attempt -- hand that back, no second push
            db.commit()
            cur.execute(f"SELECT {columns} FROM direct_messages WHERE sender_id = %s AND client_id = %s",
                        (user_id, client_id))
            return jsonify(serialize_row(cur.fetchone()))
    else:
        cur.execute(
            "INSERT INTO direct_messages (sender_id, recipient_id, content, attachment_url, attachment_type, thumbnail_data_url) "
            f"VALUES (%s, %s, %s, %s, %s, %s) RETURNING {columns}",
            (user_id, friend_id, content, attachment_url, attachment_type, thumbnail_data_url),
        )
        row = cur.fetchone()
    message = serialize_row(row)
    db.commit()

    # Cognitive Sharing attachment summary -- only for a real document (not
    # a photo/video, which already render inline) and only when both sides
    # of this DM pair have sharing turned on (>= 'limited'). Runs after the
    # message is already committed so a slow/failed summary never delays or
    # breaks the send itself.
    if attachment_url and attachment_type and not attachment_type.startswith(("image/", "video/")):
        my_level, their_level = _cognitive_sharing_levels(cur, user_id, friend_id)
        if (_COGNITIVE_SHARING_RANK[my_level] >= _COGNITIVE_SHARING_RANK["limited"]
                and _COGNITIVE_SHARING_RANK[their_level] >= _COGNITIVE_SHARING_RANK["limited"]):
            try:
                summary = _generate_attachment_summary(attachment_url, attachment_type)
            except Exception:
                summary = None
            if summary:
                cur.execute(
                    "UPDATE direct_messages SET attachment_summary = %s WHERE id = %s",
                    (summary, message["id"]),
                )
                db.commit()
                message["attachment_summary"] = summary

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    sender_name = cur.fetchone()["username"]

    # Same real-time transport every other push-worthy event in this app
    # already uses (task_created, call_conversation_ready, ...) -- no new
    # WS route or delivery mechanism needed. sender_username rides along so
    # the client can show a real name in a foreground local notification
    # without a separate lookup (mirrors the FCM title below).
    push_notification(friend_id, {"type": "direct_message", "message": message, "sender_username": sender_name})
    fcm_body = content or {"image": "ðŸ“· Photo", "video": "ðŸŽ¥ Video"}.get(attachment_type, "ðŸ“Ž Attachment")
    _spawn_background(send_fcm_to_user, 
        friend_id, title=sender_name, body=fcm_body,
        data={"type": "direct_message", "sender_id": str(user_id), "message_id": str(message["id"])},
    )

    if content:
        # An attachment sent with no caption has nothing for the extraction
        # LLM to work with -- skip the call entirely rather than spend one
        # on an empty prompt, same reasoning /chat/global/image already
        # applies to its own description field.
        try:
            # Feeds the same cognitive-intelligence pipeline /chat and
            # /chat/global already trigger after every message -- a correction
            # or new fact stated to a friend ("actually I start the new job
            # Monday, not next week") is exactly the kind of thing that pipeline
            # already looks for, regardless of which surface it was said on.
            from emotional_intelligence.ei_adapter import trigger_chat_feedback_extraction
            _spawn_background(trigger_chat_feedback_extraction, user_id, content)
        except Exception:
            pass  # EI engine is optional and additive -- never affects this endpoint's own behavior

    return jsonify(message)


@app.route("/friends/unread_message_counts", methods=["GET"])
@login_required
def unread_message_counts():
    """Per-friend unread count for the Friends-list badge -- same shape as
    the task/chat badge counts NotifyProvider already tracks."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT sender_id AS friend_id, count(*) AS unread FROM direct_messages "
        "WHERE recipient_id = %s AND read_at IS NULL GROUP BY sender_id",
        (user_id,),
    )
    return jsonify({str(r["friend_id"]): r["unread"] for r in cur.fetchall()})


@app.route("/mood/history", methods=["GET"])
@login_required
def mood_history():
    """Per-day dominant mood for the caller's own last `days` days (default
    30, capped at 90) -- feeds the mood-trend calendar heatmap. Dominant
    mood per day picked the same way compute_compiled_mood picks it per
    2-hour bucket: highest confidence-weighted score, falling back to count
    on a tie. Grouped by LOCAL calendar date (matching mood_bucket_bounds'
    existing local-time convention elsewhere in this file), not UTC date."""
    user_id = current_user_id()
    days = max(1, min(request.args.get("days", 30, type=int) or 30, 90))
    since = datetime.now().astimezone() - timedelta(days=days)
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT created_at, mood_label, mood_score FROM mood_logs "
        "WHERE user_id = %s AND created_at >= %s ORDER BY created_at",
        (user_id, since),
    )
    by_day = {}
    for row in cur.fetchall():
        day = row["created_at"].astimezone().date().isoformat()
        bucket = by_day.setdefault(day, {})
        label = row["mood_label"]
        agg = bucket.get(label, {"weight": 0.0, "n": 0})
        agg["weight"] += float(row["mood_score"] or 0)
        agg["n"] += 1
        bucket[label] = agg

    days_out = []
    for day, labels in sorted(by_day.items()):
        dominant = max(labels.items(), key=lambda kv: (kv[1]["weight"], kv[1]["n"]))[0]
        days_out.append({
            "date": day, "mood_label": dominant,
            "emoji": MOOD_EMOJI.get((dominant or "").lower(), DEFAULT_MOOD_EMOJI),
        })

    # Consecutive days up to and including today with at least one mood log
    # -- a simple, honest "N-day streak" count, not stored separately since
    # it's fully derivable from the same data every time.
    today = datetime.now().astimezone().date()
    logged_days = {d["date"] for d in days_out}
    streak = 0
    cursor_day = today
    while cursor_day.isoformat() in logged_days:
        streak += 1
        cursor_day -= timedelta(days=1)

    return jsonify({"days": days_out, "streak": streak})


# ---------------------------------------------------------------------------
# Voice calling (1:1 + group), via LiveKit Cloud
#
# Calling is friends-only (same trust boundary as mood-sharing above). One
# call_participants row shape covers both 1:1 (2 rows) and group (N rows) --
# no special-casing. LiveKit's own SFU/room hosting means the app never
# touches raw media -- this server only ever signs short-lived join tokens
# and tracks call/participant state; the actual audio never passes through
# Flask. Recording deliberately does NOT use LiveKit's server-side Egress
# (that requires S3/GCS/Azure storage + IAM credentials on top of LiveKit
# Cloud itself) -- instead the call initiator's browser mixes local + remote
# audio client-side and uploads the result to /calls/<id>/recording, which
# reuses the exact same Deepgram diarization call as /transcribe.
# ---------------------------------------------------------------------------

CALL_MAX_PARTICIPANTS = 8  # including the initiator


def generate_livekit_token(user_id, username, room_name):
    api_key = os.getenv("LIVEKIT_API_KEY")
    api_secret = os.getenv("LIVEKIT_API_SECRET")
    if not api_key or not api_secret:
        raise RuntimeError("Missing LIVEKIT_API_KEY/LIVEKIT_API_SECRET")
    grants = livekit_api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=True)
    token = (
        livekit_api.AccessToken(api_key, api_secret)
        .with_identity(str(user_id))
        .with_name(username)
        .with_grants(grants)
        .with_ttl(timedelta(hours=4))
    )
    return token.to_jwt()


@app.route("/calls", methods=["POST"])
@login_required
def create_call():
    if not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
        return jsonify({"error": "Calling is not configured (missing LIVEKIT_API_KEY/LIVEKIT_API_SECRET)"}), 500

    data = request.get_json(silent=True) or {}
    try:
        friend_ids = list({int(f) for f in (data.get("friend_ids") or [])})
    except (TypeError, ValueError):
        return jsonify({"error": "friend_ids must be a list of user ids"}), 400
    if not friend_ids:
        return jsonify({"error": "friend_ids is required"}), 400

    user_id = current_user_id()
    if user_id in friend_ids:
        return jsonify({"error": "You can't call yourself"}), 400
    if len(friend_ids) + 1 > CALL_MAX_PARTICIPANTS:
        return jsonify({"error": f"Group calls are capped at {CALL_MAX_PARTICIPANTS} participants"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT friend_id FROM friendships WHERE user_id = %s AND friend_id = ANY(%s)",
        (user_id, friend_ids),
    )
    valid_friend_ids = {r["friend_id"] for r in cur.fetchall()}
    if set(friend_ids) - valid_friend_ids:
        return jsonify({"error": "You can only call your friends"}), 400

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    username = cur.fetchone()["username"]
    category = get_user_personalization(cur, user_id)
    room_name = f"call-{uuid.uuid4().hex[:16]}"

    cur.execute(
        "INSERT INTO calls (initiator_user_id, room_name, category) VALUES (%s, %s, %s) RETURNING id",
        (user_id, room_name, category),
    )
    call_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO call_participants (call_id, user_id, status, joined_at) VALUES (%s, %s, 'joined', now())",
        (call_id, user_id),
    )
    for fid in friend_ids:
        cur.execute(
            "INSERT INTO call_participants (call_id, user_id, status) VALUES (%s, %s, 'invited')",
            (call_id, fid),
        )
    db.commit()

    token = generate_livekit_token(user_id, username, room_name)
    for fid in friend_ids:
        call_event = {
            "type": "incoming_call", "call_id": call_id, "room_name": room_name,
            "caller_id": user_id, "caller_name": username,
        }
        push_notification(fid, call_event)
        _spawn_background(send_fcm_to_user, 
            fid, title="Incoming call", body=f"{username} is calling...",
            data=call_event, include_notification=False,
        )

    return jsonify({
        "call_id": call_id, "room_name": room_name, "token": token,
        "livekit_url": os.getenv("LIVEKIT_URL"),
    })


@app.route("/calls/<int:call_id>/join", methods=["POST"])
@login_required
def join_call(call_id):
    if not os.getenv("LIVEKIT_API_KEY") or not os.getenv("LIVEKIT_API_SECRET"):
        return jsonify({"error": "Calling is not configured (missing LIVEKIT_API_KEY/LIVEKIT_API_SECRET)"}), 500

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT status FROM calls WHERE id = %s", (call_id,))
    call = cur.fetchone()
    if not call:
        return jsonify({"error": "Call not found"}), 404
    if call["status"] == "ended":
        return jsonify({"error": "This call has already ended"}), 400
    cur.execute(
        "UPDATE call_participants SET status = 'joined', joined_at = now() "
        "WHERE call_id = %s AND user_id = %s RETURNING id",
        (call_id, user_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Call not found"}), 404
    cur.execute("UPDATE calls SET status = 'active' WHERE id = %s AND status = 'ringing'", (call_id,))
    cur.execute("SELECT room_name FROM calls WHERE id = %s", (call_id,))
    room_name = cur.fetchone()["room_name"]
    db.commit()

    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    username = cur.fetchone()["username"]
    token = generate_livekit_token(user_id, username, room_name)
    return jsonify({
        "call_id": call_id, "room_name": room_name, "token": token,
        "livekit_url": os.getenv("LIVEKIT_URL"),
    })


@app.route("/calls/<int:call_id>/decline", methods=["POST"])
@login_required
def decline_call(call_id):
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "UPDATE call_participants SET status = 'declined' WHERE call_id = %s AND user_id = %s RETURNING id",
        (call_id, current_user_id()),
    )
    updated = cur.fetchone()
    if not updated:
        db.commit()
        return jsonify({"error": "Call not found"}), 404

    # If every other invitee has now declined/left and nobody has joined
    # yet, the call can never proceed -- tell the initiator so their client
    # can hang up instead of sitting in "Call in progress" forever (LiveKit
    # never fires a disconnect event for someone who never connected).
    cur.execute("SELECT initiator_user_id, status FROM calls WHERE id = %s", (call_id,))
    call = cur.fetchone()
    if call["status"] == "ringing":
        cur.execute(
            "SELECT count(*) AS n FROM call_participants "
            "WHERE call_id = %s AND user_id != %s AND status IN ('invited', 'joined')",
            (call_id, call["initiator_user_id"]),
        )
        if cur.fetchone()["n"] == 0:
            cur.execute("UPDATE calls SET status = 'ended', ended_at = now() WHERE id = %s", (call_id,))
            push_notification(call["initiator_user_id"], {"type": "call_declined", "call_id": call_id})
    db.commit()
    return jsonify({"ok": True})


@app.route("/calls/<int:call_id>/leave", methods=["POST"])
@login_required
def leave_call(call_id):
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "UPDATE call_participants SET status = 'left', left_at = now() "
        "WHERE call_id = %s AND user_id = %s "
        "RETURNING id, EXTRACT(EPOCH FROM (left_at - joined_at)) AS seconds",
        (call_id, user_id),
    )
    left = cur.fetchone()
    if not left:
        return jsonify({"error": "Call not found"}), 404
    if left["seconds"]:  # usage meter: LiveKit bills each participant's minutes
        _billing_meter.call("livekit", float(left["seconds"]) / 60, user_id=user_id)

    cur.execute(
        "SELECT count(*) AS n FROM call_participants WHERE call_id = %s AND status = 'joined'",
        (call_id,),
    )
    call_ended = cur.fetchone()["n"] == 0
    other_ids = []
    if call_ended:
        cur.execute(
            "UPDATE calls SET status = 'ended', ended_at = now() WHERE id = %s AND status != 'ended'",
            (call_id,),
        )
        # Anyone else still 'invited' (never joined -- i.e. still ringing)
        # needs to hear this explicitly: their incoming-call notification is
        # an `ongoing: true` Android notification that never auto-expires,
        # and they have no live LiveKit connection of their own to notice
        # the call ended any other way. (Nobody can still be 'joined' here --
        # call_ended already means the joined count just hit zero -- so an
        # already-connected other party always learns of this via LiveKit's
        # own real-time disconnect event instead, same as WhatsApp/Telegram
        # ending the call screen on both sides the instant either hangs up.)
        cur.execute(
            "SELECT user_id FROM call_participants WHERE call_id = %s AND user_id != %s AND status = 'invited'",
            (call_id, user_id),
        )
        other_ids = [r["user_id"] for r in cur.fetchall()]
    db.commit()

    for pid in other_ids:
        push_notification(pid, {"type": "call_ended", "call_id": call_id})
        _spawn_background(send_fcm_to_user, 
            pid, title="Call ended", body="",
            data={"type": "call_ended", "call_id": call_id},
            include_notification=False,
        )

    return jsonify({"ok": True, "call_ended": call_ended})


@app.route("/calls/<int:call_id>/recording", methods=["POST"])
@login_required
def upload_call_recording(call_id):
    """Receives the initiator's client-side mixed-audio recording once the
    call ends. Same Deepgram diarized-transcription call as /transcribe,
    then reuses the existing conversation-creation + analysis pipeline --
    the resulting conversation is indistinguishable from a solo dictation
    one, just tagged via calls.conversation_id. If Deepgram detected no
    speech at all, nothing is created -- see the no_speech_detected check
    below."""
    if "audio" not in request.files:
        return jsonify({"error": "No audio file uploaded"}), 400

    # `scope=own` (mobile clients only): each participant uploads just their
    # own local mic recording, independently of everyone else, instead of
    # the web client's single mixed-stream upload from the initiator. Kept
    # as a fully separate branch/idempotency key (call_participants row, not
    # calls.conversation_id) so the legacy web upload path below is
    # completely untouched.
    if request.form.get("scope") == "own":
        return _upload_own_call_recording(call_id)

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT c.category, c.conversation_id FROM calls c "
        "JOIN call_participants cp ON cp.call_id = c.id "
        "WHERE c.id = %s AND cp.user_id = %s",
        (call_id, user_id),
    )
    call = cur.fetchone()
    if not call:
        return jsonify({"error": "Call not found"}), 404
    if call["conversation_id"]:
        return jsonify({"conversation_id": call["conversation_id"], "already_processed": True})
    blocked = _hours_limit_response(user_id, "record_hours_month")
    if blocked:
        return blocked

    audio_file = request.files["audio"]
    audio_bytes = audio_file.read()
    content_type = audio_file.mimetype or "audio/webm"

    try:
        raw_transcript, _segments = transcribe_audio_bytes(audio_bytes, content_type)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"Transcription error: {e}"}), status
    except requests.RequestException as e:
        return jsonify({"error": f"Could not reach transcription service: {e}"}), 502

    if not raw_transcript.strip():
        # No speech detected (silence, a call that ended before anyone said
        # anything, etc.) -- don't create a conversation at all. One would
        # otherwise sit in everyone's Chats list as permanent, useless
        # clutter, and opening an empty one to ask a question would burn a
        # real LLM call against nothing. calls.conversation_id stays NULL;
        # a later recording upload for this same call (if it ever happened)
        # would still be processed rather than silently no-op'd forever.
        return jsonify({"conversation_id": None, "skipped": "no_speech_detected"})

    # Only participants who actually joined -- someone merely invited (never
    # answered) or who declined was never actually part of this audio, and
    # giving them a full conversation created from other people's transcript
    # plus a "conversation ready" push was a real privacy leak whenever a
    # group call included someone who didn't pick up.
    cur.execute(
        "SELECT user_id FROM call_participants WHERE call_id = %s AND status IN ('joined', 'left')",
        (call_id,),
    )
    participant_ids = [r["user_id"] for r in cur.fetchall()]

    # One conversation row per participant, not just the uploader --
    # conversations.user_id is a single owner (same as every solo-dictation
    # conversation; there's no shared-ownership concept elsewhere in the
    # app), so without this only the uploader's own GET /conversations
    # would ever return it. Same transcript copied to each (one shared
    # mixed-stream recording); each person's title/task/profile/mood
    # extraction still runs independently via the existing per-user
    # pipeline. Category is NOT copied from calls.category (that's just
    # whoever initiated the call's mode at that moment) -- each participant
    # gets tagged with their OWN current category, same as every other
    # conversation-creation path in the app, so this doesn't leak one
    # person's (possibly custom, possibly meaningless to others) category
    # onto everyone else's Chats list.
    conversation_ids = {}
    for pid in participant_ids:
        pid_category = get_user_personalization(cur, pid)
        cur.execute(
            "INSERT INTO conversations (user_id, title, raw_transcript, category) VALUES (%s, %s, %s, %s) RETURNING id",
            (pid, None, raw_transcript, pid_category),
        )
        conversation_ids[pid] = cur.fetchone()["id"]

    primary_conversation_id = conversation_ids[user_id]
    cur.execute("UPDATE calls SET conversation_id = %s WHERE id = %s", (primary_conversation_id, call_id))
    db.commit()
    cache_delete(*(f"user:{pid}:conversations" for pid in conversation_ids))

    # raw_transcript is guaranteed non-empty here (checked above), and
    # identical for every participant (one mixed-stream upload) -- so unlike
    # the per-participant scope=own path, one shared LLM call for the title
    # is enough; no claim/race handling needed since this all happens
    # synchronously in one request rather than N independent uploads.
    threading.Thread(target=_title_all_call_conversations, args=(dict(conversation_ids), raw_transcript), daemon=True).start()
    for pid, conv_id in conversation_ids.items():
        # No live websocket to push background_update to here (this is a
        # REST upload, not a /ws/listen session) -- a no-op push is a
        # valid, unmodified use of the existing function.
        threading.Thread(
            target=run_background_analysis,
            args=(pid, conv_id, raw_transcript, lambda *a, **k: None),
            daemon=True,
        ).start()

    for pid, conv_id in conversation_ids.items():
        push_notification(pid, {
            "type": "call_conversation_ready", "call_id": call_id, "conversation_id": conv_id,
        })
        _spawn_background(send_fcm_to_user, 
            pid, title="Conversation ready",
            body="Your call has been transcribed into a new conversation.",
            data={"type": "call_conversation_ready", "call_id": call_id, "conversation_id": conv_id},
        )

    return jsonify({"conversation_id": primary_conversation_id})


@ops_tasks.tracked("call_titling")
def _title_all_call_conversations(conversation_ids_by_user, raw_transcript):
    """Legacy web mixed-stream call path: every participant's conversation
    holds the exact same raw_transcript already, so generate its title once
    and apply it to all of them, instead of each participant's
    run_conversation_titling asking the LLM separately and getting
    different wording for what's the same conversation."""
    title = generate_conversation_title(raw_transcript)
    if not title:
        ops_tasks.fail("no title generated")
        return
    conn = get_raw_connection()
    try:
        cur = conn.cursor()
        for conv_id in conversation_ids_by_user.values():
            cur.execute("UPDATE conversations SET title = %s WHERE id = %s AND title IS NULL", (title, conv_id))
        conn.commit()
    except Exception as e:
        print(f"[_title_all_call_conversations] DB error: {e!r}")
        ops_tasks.fail(f"DB error: {e!r}")
        conn.rollback()
        return
    finally:
        release_raw_connection(conn)
    for pid, conv_id in conversation_ids_by_user.items():
        cache_delete(f"user:{pid}:conversation:{conv_id}", f"user:{pid}:conversations")


# Callables (call_id, user_id, conversation_id, transcript, category) run after a
# call recording has become a conversation. Features register themselves at startup.
_call_ready_hooks = []


def process_own_call_recording_job(call_id, user_id, audio_path, content_type, category):
    """RQ job (queued from _upload_own_call_recording below, or called
    inline as a fallback if Redis/RQ is unreachable): transcribes via
    Deepgram, creates the conversation, runs titling + analysis directly
    (no threading.Thread -- this already runs off the Flask request thread,
    in the worker process), then pushes call_conversation_ready. Runs in a
    separate process/thread from any Flask request, so it uses the pooled
    get_raw_connection()/release_raw_connection() rather than Flask's
    request-scoped get_db()."""
    try:
        with open(audio_path, "rb") as f:
            audio_bytes = f.read()
    finally:
        try:
            os.remove(audio_path)
        except OSError:
            pass

    try:
        with _billing_meter.acting_as(user_id):  # background job: no request user to charge
            raw_transcript, _segments = transcribe_audio_bytes(audio_bytes, content_type)
    except RuntimeError as e:
        return {"error": str(e)}
    except requests.RequestException as e:
        return {"error": f"Transcription request failed: {e}"}

    conn = get_raw_connection()
    try:
        cur = dict_cursor(conn)
        if not raw_transcript.strip():
            cur.execute(
                "UPDATE call_participants SET recording_uploaded_at = now() WHERE call_id = %s AND user_id = %s",
                (call_id, user_id),
            )
            conn.commit()
            return {"conversation_id": None, "skipped": "no_speech_detected"}

        cur.execute(
            "INSERT INTO conversations (user_id, title, raw_transcript, category) VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, None, raw_transcript, category),
        )
        conversation_id = cur.fetchone()["id"]
        cur.execute(
            "UPDATE call_participants SET recording_uploaded_at = now(), conversation_id = %s "
            "WHERE call_id = %s AND user_id = %s",
            (conversation_id, call_id, user_id),
        )
        conn.commit()
    finally:
        release_raw_connection(conn)

    cache_delete(f"user:{user_id}:conversations")
    assign_shared_call_title(call_id, user_id, conversation_id, raw_transcript)
    run_background_analysis(user_id, conversation_id, raw_transcript, lambda *a, **k: None)
    for hook in _call_ready_hooks:  # features that build on calls (Corporate: work call -> meeting)
        try:
            hook(call_id, user_id, conversation_id, raw_transcript, category)
        except Exception as e:
            print(f"[calls] call-ready hook failed: {e!r}")
    push_notification(user_id, {
        "type": "call_conversation_ready", "call_id": call_id, "conversation_id": conversation_id,
    })
    _spawn_background(send_fcm_to_user, 
        user_id, title="Conversation ready",
        body="Your call has been transcribed into a new conversation.",
        data={"type": "call_conversation_ready", "call_id": call_id, "conversation_id": conversation_id},
    )

    return {"conversation_id": conversation_id}


def _upload_own_call_recording(call_id):
    """scope=own branch of upload_call_recording: queues transcription +
    conversation-creation for just the uploading participant, independent
    of every other participant's own upload. Idempotent per (call_id,
    user_id) via call_participants.recording_uploaded_at, not
    calls.conversation_id (that column is reserved for the legacy
    mixed-upload flow above). The actual work happens in
    process_own_call_recording_job, run on the `calls` RQ queue (worker.py)
    so this request doesn't block on Deepgram."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT cp.recording_uploaded_at, cp.conversation_id FROM calls c "
        "JOIN call_participants cp ON cp.call_id = c.id "
        "WHERE c.id = %s AND cp.user_id = %s",
        (call_id, user_id),
    )
    row = cur.fetchone()
    if not row:
        return jsonify({"error": "Call not found"}), 404
    if row["recording_uploaded_at"]:
        return jsonify({"conversation_id": row["conversation_id"], "already_processed": True})
    blocked = _hours_limit_response(user_id, "record_hours_month")
    if blocked:
        return blocked

    required_key = "GROQ_API_KEY" if os.getenv("USE_GROQ_STT", "false").strip().lower() == "true" else "DEEPGRAM_API_KEY"
    if not os.getenv(required_key):
        return jsonify({"error": f"Missing {required_key}"}), 500
    # This participant's OWN active category, not the call's shared
    # `calls.category` column (set once from whoever initiated the call) --
    # otherwise every other participant's resulting conversation gets
    # tagged with a category that's meaningless (or, if custom, doesn't
    # even exist) to them. Matches how every other conversation-creation
    # path (e.g. /ws/listen) already tags by the current user's own mode.
    category = get_user_personalization(cur, user_id)
    audio_file = request.files["audio"]
    content_type = audio_file.mimetype or "audio/webm"
    fd, tmp_path = tempfile.mkstemp(prefix=f"call_{call_id}_{user_id}_", suffix=".audio")
    with os.fdopen(fd, "wb") as f:
        audio_file.save(f)

    try:
        job = call_queue.enqueue(
            process_own_call_recording_job, call_id, user_id, tmp_path, content_type, category,
            job_timeout=240,
        )
        return jsonify({"status": "queued", "job_id": job.id})
    except Exception as e:
        # Falls back to processing inline -- covers Redis/RQ being
        # unreachable (redis.RedisError) *and* RQ's own hard refusal to
        # enqueue a function defined in the __main__ module (a plain
        # ValueError, not a RedisError, raised whenever this file is run
        # directly via `python app.py` rather than imported by a separate
        # runner) -- either way a queueing failure must never mean a lost
        # recording, exactly like this endpoint always worked before the
        # queue existed.
        print(f"[_upload_own_call_recording] enqueue failed ({e!r}), falling back to inline processing")
        result = process_own_call_recording_job(call_id, user_id, tmp_path, content_type, category)
        status = 500 if "error" in result else 200
        return jsonify(result), status


CHAT_FORMATTING_GUIDANCE = (
    "If a specific line in the transcript directly answers or is clearly relevant to the "
    "question, quote it verbatim in your reply, attributed to who said it, like: "
    'Rahul said: "the exact line". Only quote when it genuinely supports the answer -- never '
    "invent or paraphrase a quote. Format the reply in markdown: **bold** key terms, names, or "
    "numbers, and use \"- \" bullet points when listing more than one item; keep a short direct "
    "answer as plain prose instead of forcing it into a list."
)

CHAT_CLOSING_GUIDANCE = (
    "If the user's message is just a brief closing acknowledgment (\"ok\", \"cool\", \"thanks\", "
    "\"got it\", \"sounds good\", and similar) rather than a question or new statement, don't treat "
    "it as an opening to keep going -- no follow-up questions, no extra elaboration, no summarizing "
    "what was just discussed. Give a short, warm acknowledgment (a few words) and let the "
    "conversation rest there."
)

# This reply and the actual reminder-scheduling (trigger_reminder_extraction,
# a separate background LLM call fired after this reply is already sent) are
# fully decoupled -- without this guidance the model has no idea reminders
# are a real, supported capability and defaults to denying it ("I can't set
# reminders, but a calendar alarm would work"), directly contradicting the
# task that silently gets created moments later. This just keeps the visible
# reply honest/consistent; it has no effect on whether a task actually gets
# created, which _REMINDER_INTENT_RE + the LLM extraction below decide
# independently of what this reply says.
CHAT_REMINDER_GUIDANCE = (
    "If the user asks to be reminded about something (e.g. \"remind me to X on Saturday\"), "
    "acknowledge it naturally and confirm you'll remind them -- reminders ARE a real, supported "
    "feature here and get scheduled automatically from this conversation. Never say you can't set "
    "reminders, and never suggest a calendar app or phone alarm instead."
)


def build_chat_system_prompt(personalization=DEFAULT_PERSONALIZATION, persona_context=""):
    base = (
        "You are a concise assistant answering questions about a live or saved "
        "conversation transcript. Be direct: answer what was asked, no restating "
        "the question, no unnecessary preamble or filler, no padding a short "
        "answer to sound thorough. Ground every answer in the transcript/context "
        "provided; if something isn't in it, say so briefly rather than "
        "guessing. Use the prior exchanges in this chat to resolve follow-up "
        "references ('he', 'that', 'earlier') instead of asking for "
        "clarification when it's inferable from context. "
        + PERSONALIZATION_GUIDANCE[normalize_personalization(personalization)]
        + " " + CHAT_FORMATTING_GUIDANCE
        + " " + CHAT_CLOSING_GUIDANCE
        + " " + CHAT_REMINDER_GUIDANCE
    )
    return base + (f" {persona_context}" if persona_context else "")


def build_global_chat_system_prompt(persona_context="", speaker_name=None):
    """For /chat/global -- answering from EXCERPTS OF SEVERAL past
    conversations (not one), each labeled with its own date, so the model
    needs to reason across sessions instead of treating everything as one
    contiguous transcript."""
    now_local = datetime.now().astimezone()
    base = (
        f"Today is {now_local.strftime('%A, %Y-%m-%d')}. You are answering a question using "
        "excerpts from several of the user's own past recorded conversations, each labeled with "
        "its own date/title/category. Use those dates to resolve relative time references "
        "('last week', 'a few days ago'). Treat each excerpt as its own session, not one "
        "continuous conversation. For questions about the user's own life (what was said, by whom, "
        "plans, promises, people, spending), ground your answer only in these excerpts; if it isn't "
        "there, say so briefly rather than guessing. For general questions that don't depend on their "
        "data (advice, recommendations such as books, explanations, how-to), answer helpfully from "
        "general knowledge, and bring in anything relevant from the excerpts if there is some. "
        "Be concise, no preamble. "
        + CHAT_FORMATTING_GUIDANCE + " " + CHAT_CLOSING_GUIDANCE + " " + CHAT_REMINDER_GUIDANCE
    )
    if speaker_name:
        base += f" These excerpts were chosen because they involve {speaker_name} -- focus on that person."
    base += _commerce_safety_guardrail()
    base += _agent_continuation_guardrail()
    return base + (f" {persona_context}" if persona_context else "")


def _agent_continuation_guardrail() -> str:
    """Always-on, same reasoning as _commerce_safety_guardrail above: a
    real production conversation showed this failing twice in one
    exchange. (1) The assistant asked "what date did the accident
    happen?", the user replied with just a bare date, and the model
    treated that terse reply as a brand-new standalone question -- the
    retrieval block above (unfiltered, just "most recent N conversations")
    happened to include other same-dated material (a receipt, a policy
    upload) and the model answered a "what happened on this date" question
    nobody asked, derailing an in-progress claim instead of continuing it.
    (2) Asked afterward to show the exact drafted claim email, the model
    had no access to the literal stored text (only its own prior summary
    of it) and fabricated a plausible-looking one from scratch, complete
    with placeholder text like "[insert policy number]" in place of the
    real one it had actually used when drafting. Both are the same root
    failure as the commerce hallucination above -- answering from a
    plausible guess instead of admitting a gap -- just not commerce-
    specific, so this must apply to every turn, not just one gated by an
    intent regex.

    For (2), telling the model to just decline wasn't enough on its own in
    testing -- it kept fabricating anyway. get_latest_draft (a real tool,
    see AGENT_TOOLS) gives it actual ground truth to call instead, which
    is what this now points it at."""
    return (
        " If your own immediately preceding reply asked the user a specific question (a date, a "
        "name, a missing detail for something you were drafting or filing), and their current "
        "message looks like a short, direct answer to it, treat it as continuing that exact "
        "flow and act on it accordingly -- do not treat it as a new standalone question, even if "
        "the excerpts above happen to contain other material that is loosely related to the words "
        "in their reply. You have no way to read back the literal, exact text of an email, "
        "message, or claim you already drafted from memory -- only your own prior summary of it. "
        "If asked to show, repeat, or confirm the exact content of something already drafted, call "
        "the get_latest_draft tool and quote its real result -- never reconstruct or guess the "
        "content yourself, and never use placeholder/bracket text like \"[insert policy number]\" in "
        "anything you say, ever. You also cannot know from memory whether an email was sent. When "
        "the user tells you to send a drafted email, call send_email_draft; when they ask whether "
        "an email was sent, call check_email_status. Only ever say an email was sent if one of those "
        "tools (or send_email) returned it in THIS turn, and repeat its 'verdict' -- otherwise say "
        "it is still a draft waiting for them."
    )


def _commerce_safety_guardrail() -> str:
    """Always-on instruction, not conditional on whether THIS message
    matched the food-order intent regex -- confirmed live that leaving this
    guidance only inside the per-message commerce_context block (which is
    absent on any follow-up turn, e.g. "yes place it") let the model
    hallucinate a full fake "Order placed!" confirmation, complete with an
    invented item/price/ETA, with no real /commerce/swiggy/confirm call
    ever happening. This must survive every turn of the conversation, not
    just the one where real Swiggy results were fetched."""
    try:
        from commerce.swiggy_adapter import is_enabled
        if not is_enabled():
            return ""
    except Exception:
        return ""
    return (
        " You have NO ability to place, confirm, cancel, or check the status of any real "
        "order, reservation, or payment yourself -- that only ever happens through the app's "
        "own action-card buttons, which the user taps directly. NEVER say or imply that an "
        "order was placed, confirmed, paid for, or is being delivered/tracked -- not even if "
        "the user asks you to \"place it\", says \"yes\", or seems to expect confirmation. If "
        "asked to order something, respond only by describing real options already given to "
        "you (if any) and telling the user to use the action card's button, or that you can "
        "look up options if they specify what they want -- never fabricate an order number, "
        "price, ETA, or delivery/confirmation message of any kind."
    )


# Chat history lives permanently in the chat_messages table -- nothing here
# ever deletes a row. CHAT_HISTORY_MAX_TURNS only bounds how many of the
# most recent messages get re-sent to the LLM as context on each new turn
# (cost control), completely separate from what GET /conversations/<id>/chat
# can read back, which is always the full, untrimmed history.
CHAT_HISTORY_MAX_TURNS = int(os.getenv("CHAT_HISTORY_MAX_TURNS", "6"))


def _messages_cache_key(user_id, conversation_id):
    if conversation_id:
        return f"user:{user_id}:conversation:{conversation_id}:messages"
    return f"user:{user_id}:global_chat"


def load_chat_context(cur, user_id, conversation_id):
    # Same data GET /conversations/<id>/chat serves, just the tail of it --
    # reuse that cache instead of re-querying Postgres on every /chat turn.
    cached = cache_get_json(_messages_cache_key(user_id, conversation_id))
    if cached is not None:
        tail = cached[-(CHAT_HISTORY_MAX_TURNS * 2):]
        return [{"role": m["role"], "content": m["content"]} for m in tail]
    cur.execute(
        "SELECT role, content FROM chat_messages "
        "WHERE user_id = %s AND conversation_id = %s "
        "ORDER BY created_at DESC LIMIT %s",
        (user_id, conversation_id, CHAT_HISTORY_MAX_TURNS * 2),
    )
    rows = cur.fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def _strip_nul(value):
    """Postgres TEXT/JSONB can't hold NUL (0x00) -- confirmed live that the
    model occasionally emits one, and the INSERT then failed the whole
    request ("A string literal cannot contain NUL"). Drops it from strings,
    recursively through lists/dicts."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_strip_nul(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_nul(v) for k, v in value.items()}
    return value


def append_chat_messages(cur, user_id, conversation_id, prompt, reply, reply_meta=None):
    prompt, reply, reply_meta = _strip_nul(prompt), _strip_nul(reply), _strip_nul(reply_meta)
    if reply_meta:
        # Only this branch touches the reply_meta column -- every ordinary
        # reply keeps using the exact INSERT below.
        cur.execute(
            "INSERT INTO chat_messages (user_id, conversation_id, role, content, reply_meta) "
            "VALUES (%s, %s, 'user', %s, NULL), (%s, %s, 'assistant', %s, %s)",
            (user_id, conversation_id, prompt, user_id, conversation_id, reply,
             psycopg2.extras.Json(reply_meta)),
        )
    else:
        cur.execute(
            "INSERT INTO chat_messages (user_id, conversation_id, role, content) "
            "VALUES (%s, %s, 'user', %s), (%s, %s, 'assistant', %s)",
            (user_id, conversation_id, prompt, user_id, conversation_id, reply),
        )
    # Keep the message-list cache (if any is warm) up to date in place rather
    # than invalidating it -- this is the highest-frequency write path, and
    # re-fetching the full history from Postgres on every single chat turn
    # would defeat the point of caching it.
    cache_key = _messages_cache_key(user_id, conversation_id)
    cached = cache_get_json(cache_key)
    if cached is not None:
        ts = datetime.now(timezone.utc).isoformat()
        assistant_row = {"role": "assistant", "content": reply, "created_at": ts}
        if reply_meta:
            assistant_row["reply_meta"] = reply_meta
        cached = cached + [{"role": "user", "content": prompt, "created_at": ts}, assistant_row]
        cache_set_json(cache_key, cached, ttl=3600)


def load_global_chat_context(cur, user_id):
    """Same idea as load_chat_context, but for /chat/global's thread --
    conversation_id IS NULL there, and plain `= NULL` never matches in SQL
    (three-valued logic), so this needs its own query rather than reusing
    load_chat_context with conversation_id=None."""
    cached = cache_get_json(_messages_cache_key(user_id, None))
    if cached is not None:
        tail = cached[-(CHAT_HISTORY_MAX_TURNS * 2):]
        return [{"role": m["role"], "content": m["content"]} for m in tail]
    cur.execute(
        "SELECT role, content FROM chat_messages "
        "WHERE user_id = %s AND conversation_id IS NULL "
        "ORDER BY created_at DESC LIMIT %s",
        (user_id, CHAT_HISTORY_MAX_TURNS * 2),
    )
    rows = cur.fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


@app.route("/conversations", methods=["GET"])
@login_required
def list_conversations():
    """Past sessions/chats, newest first -- lets the frontend offer a
    ChatGPT-style history list instead of losing access to a chat the moment
    a new live-listening session starts (each session is its own
    conversation row; none of them are ever deleted here)."""
    user_id = current_user_id()
    cache_key = f"user:{user_id}:conversations"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return jsonify(cached)
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, created_at, title, category FROM conversations WHERE user_id = %s ORDER BY created_at DESC",
        (user_id,),
    )
    result = [serialize_row(r) for r in cur.fetchall()]
    cache_set_json(cache_key, result, ttl=600)
    return jsonify(result)


@app.route("/conversations/<int:conversation_id>", methods=["GET"])
@login_required
def get_conversation(conversation_id):
    user_id = current_user_id()
    cache_key = f"user:{user_id}:conversation:{conversation_id}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return jsonify(cached)
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT id, created_at, title, raw_transcript, category FROM conversations WHERE id = %s AND user_id = %s",
        (conversation_id, user_id),
    )
    row = cur.fetchone()
    if not row:
        return jsonify({"error": "Conversation not found"}), 404
    result = serialize_row(row)
    cache_set_json(cache_key, result, ttl=3600)
    return jsonify(result)


@app.route("/conversations/<int:conversation_id>/chat", methods=["GET"])
@login_required
def get_conversation_chat(conversation_id):
    """Full, untrimmed chat history for one conversation -- separate from
    the LLM-context slice /chat uses, so old messages remain readable here
    no matter how long the chat has run."""
    user_id = current_user_id()
    cache_key = _messages_cache_key(user_id, conversation_id)
    cached = cache_get_json(cache_key)
    if cached is not None:
        return jsonify(cached)
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT 1 FROM conversations WHERE id = %s AND user_id = %s",
        (conversation_id, user_id),
    )
    if not cur.fetchone():
        return jsonify({"error": "Conversation not found"}), 404
    cur.execute(
        "SELECT role, content, created_at FROM chat_messages "
        "WHERE user_id = %s AND conversation_id = %s ORDER BY created_at ASC",
        (user_id, conversation_id),
    )
    result = [serialize_row(r) for r in cur.fetchall()]
    cache_set_json(cache_key, result, ttl=3600)
    return jsonify(result)


SEARCH_MAX_RESULTS = 20


@app.route("/search", methods=["GET"])
@login_required
def search_conversations():
    """Full-text search across a user's own conversation titles/transcripts
    and chat messages -- lets 'what did I say about the Q3 budget' find the
    actual conversation instead of only matching a title substring the way
    the Chats screen's client-side filter does. search_tsv/content_tsv are
    precomputed (GENERATED ... STORED, see schema.sql) so this is a plain
    GIN index lookup, not a live re-tokenize of every transcript."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])

    user_id = current_user_id()
    cache_key = f"user:{user_id}:search:{hashlib.md5(q.encode('utf-8')).hexdigest()}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        return jsonify(cached)

    db = get_db()
    cur = dict_cursor(db)

    # Two separate matches per conversation are possible (its own
    # title/transcript, and/or one of its chat messages) -- keep whichever
    # ranks higher rather than returning the same conversation twice.
    matches = {}

    cur.execute(
        "SELECT c.id, c.created_at, c.title, c.category, "
        "ts_rank(c.search_tsv, query) AS rank, "
        "ts_headline('english', coalesce(c.raw_transcript, ''), query, "
        "'MaxWords=20, MinWords=5, MaxFragments=1') AS snippet "
        "FROM conversations c, websearch_to_tsquery('english', %s) query "
        "WHERE c.user_id = %s AND c.search_tsv @@ query "
        "ORDER BY rank DESC LIMIT %s",
        (q, user_id, SEARCH_MAX_RESULTS),
    )
    for r in cur.fetchall():
        matches[r["id"]] = r

    cur.execute(
        "SELECT DISTINCT ON (m.conversation_id) m.conversation_id AS id, "
        "c.created_at, c.title, c.category, "
        "ts_rank(m.content_tsv, query) AS rank, "
        "ts_headline('english', m.content, query, "
        "'MaxWords=20, MinWords=5, MaxFragments=1') AS snippet "
        "FROM chat_messages m "
        "JOIN conversations c ON c.id = m.conversation_id "
        "CROSS JOIN websearch_to_tsquery('english', %s) query "
        "WHERE m.user_id = %s AND m.conversation_id IS NOT NULL AND m.content_tsv @@ query "
        "ORDER BY m.conversation_id, rank DESC LIMIT %s",
        (q, user_id, SEARCH_MAX_RESULTS),
    )
    for r in cur.fetchall():
        existing = matches.get(r["id"])
        if existing is None or r["rank"] > existing["rank"]:
            matches[r["id"]] = r

    ranked = sorted(matches.values(), key=lambda r: r["rank"], reverse=True)[:SEARCH_MAX_RESULTS]
    result = [
        {
            "id": r["id"],
            "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else r["created_at"],
            "title": r["title"],
            "category": r["category"],
            "snippet": r["snippet"],
        }
        for r in ranked
    ]
    cache_set_json(cache_key, result, ttl=90)
    return jsonify(result)


@app.route("/conversations/<int:conversation_id>", methods=["DELETE"])
@login_required
def delete_conversation(conversation_id):
    """Permanently deletes a conversation and everything scoped to it.
    chat_messages cascade automatically (FK ON DELETE CASCADE); tasks,
    personality_notes, and mood_logs keep existing (their conversation_id
    just goes NULL via ON DELETE SET NULL) since those are meant to
    outlive any one conversation -- only the conversation/transcript/chat
    itself goes away."""
    db = get_db()
    cur = dict_cursor(db)
    user_id = current_user_id()
    cur.execute(
        "DELETE FROM conversations WHERE id = %s AND user_id = %s RETURNING id",
        (conversation_id, user_id),
    )
    deleted = cur.fetchone()
    db.commit()
    if not deleted:
        return jsonify({"error": "Conversation not found"}), 404
    cache_delete(
        f"user:{user_id}:conversation:{conversation_id}",
        f"user:{user_id}:conversation:{conversation_id}:messages",
        f"user:{user_id}:conversations",
    )
    return jsonify({"ok": True})


@app.route("/chat", methods=["POST"])
@login_required
def chat():
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    transcript = (data.get("transcript") or "").strip()
    conversation_id = data.get("conversation_id")
    user_id = current_user_id()

    if not prompt:
        return jsonify({"error": "Prompt is required"}), 400

    # Keep chat context bounded to the most recent portion of the
    # conversation rather than sending the whole (potentially long-running)
    # transcript on every single chat message -- otherwise cost per chat
    # message grows the longer the conversation runs.
    MAX_CONTEXT_CHARS = 4000
    def recent(text):
        return text[-MAX_CONTEXT_CHARS:] if len(text) > MAX_CONTEXT_CHARS else text

    db = get_db()
    cur = dict_cursor(db)
    mode = get_user_personalization(cur, user_id)

    context_parts = []
    if conversation_id:
        cur.execute(
            "SELECT raw_transcript FROM conversations WHERE id = %s AND user_id = %s",
            (conversation_id, user_id),
        )
        row = cur.fetchone()
        if row:
            context_parts.append(f"Saved conversation transcript (most recent portion):\n{recent(row['raw_transcript'])}")

    if transcript:
        context_parts.append(f"Live transcript from speech (most recent portion):\n{recent(transcript)}")
    context_parts.append(f"User question:\n{prompt}")
    current_turn_content = "\n\n".join(context_parts)

    # Prior exchanges for this conversation, read back from the DB -- this is
    # what lets the model resolve "what did he mean by that" style follow-ups
    # instead of treating every message as a fresh, isolated call.
    history = load_chat_context(cur, user_id, conversation_id) if conversation_id else []

    persona_context = build_persona_context(get_user_persona(cur, user_id))
    chat_system_prompt = build_chat_system_prompt(mode, persona_context)
    try:
        from emotional_intelligence.ei_adapter import get_relevant_knowledge_cards, get_user_cognitive_context
        ei_context = get_user_cognitive_context(
            user_id, question=prompt, recent_statements=get_ei_recent_statements(user_id)
        )
        knowledge_context = get_relevant_knowledge_cards(user_id, question=prompt)
        if knowledge_context:
            ei_context = f"{ei_context}\n\n{knowledge_context}" if ei_context else knowledge_context
        if ei_context:
            chat_system_prompt = f"{chat_system_prompt}\n\n{ei_context}"
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
    messages = [{"role": "system", "content": chat_system_prompt}]
    messages.extend(history)
    messages.append({"role": "user", "content": current_turn_content})

    remember_ei_recent_statement(user_id, prompt)

    try:
        reply = call_llm(messages)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status == 429:
            return jsonify({
                "reply": "The AI service is busy right now. Please try again in a minute."
            })
        try:
            error_json = e.response.json()
        except Exception:
            error_json = {"error": str(e)}
        return jsonify({"error": error_json}), status
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    if not reply:
        return jsonify({"reply": ""})

    if conversation_id:
        # Store the clean question, not the transcript-laden context blob --
        # the transcript gets freshly re-attached to every call already, so
        # saving it into history too would just duplicate it on every turn.
        # This insert is permanent; nothing ever prunes chat_messages.
        append_chat_messages(cur, user_id, conversation_id, prompt, reply)
        db.commit()
        push_notification(user_id, {"type": "chat_message", "conversation_id": conversation_id})

    try:
        from emotional_intelligence.ei_adapter import trigger_chat_feedback_extraction
        _spawn_background(trigger_chat_feedback_extraction, user_id, prompt)
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior, and this
              # runs in the background after the reply below is already on its way -- never blocks the user.
    threading.Thread(target=trigger_reminder_extraction, args=(user_id, prompt), daemon=True).start()

    return jsonify({"reply": reply})


# How many past conversations to pull into one /chat/global answer, and how
# much of each to send -- keeps a multi-session answer's cost in the same
# ballpark as a single-conversation /chat call instead of scaling with the
# user's entire history.
GLOBAL_CHAT_MAX_CONVERSATIONS = 6
GLOBAL_CHAT_CHARS_PER_CONVERSATION = 1200


@app.route("/chat/global", methods=["GET"])
@login_required
def get_global_chat_history():
    """The whole thread, oldest first -- or, with ?limit=N, one page of it:
    {"messages": the N before index `before` (default: the newest N),
    "start": index of the first one}. Paged so the web chat doesn't download
    and render ~1,000 messages just to open (confirmed live: 542 KB); the
    full-list form stays as-is for clients that don't page (Flutter)."""
    rows = _global_chat_rows(current_user_id())
    limit = request.args.get("limit", type=int)
    if not limit or limit < 1:
        return jsonify(rows)
    before = request.args.get("before", type=int)
    end = len(rows) if before is None else max(0, min(before, len(rows)))
    start = max(0, end - min(limit, 200))
    return jsonify({"messages": rows[start:end], "start": start})


def _global_chat_rows(user_id):
    cache_key = _messages_cache_key(user_id, None)
    cached = cache_get_json(cache_key)
    if cached is not None:
        return cached
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT role, content, created_at, reply_meta FROM chat_messages "
        "WHERE user_id = %s AND conversation_id IS NULL ORDER BY created_at ASC",
        (user_id,),
    )
    result = []
    for r in cur.fetchall():
        row = serialize_row(r)
        if row.get("reply_meta") is None:
            row.pop("reply_meta", None)  # same row shape as before for every ordinary message
        result.append(row)
    cache_set_json(cache_key, result, ttl=3600)
    return result


@app.route("/chat/global", methods=["POST"])
@login_required
def chat_global():
    """Cross-session Q&A -- e.g. "What was the topic of discussion with
    Rahul last week?" Not tied to one conversation_id: if the question
    names a known person, retrieval is scoped to every conversation they've
    ever appeared in (via profile_conversations); otherwise it falls back
    to the user's most recent conversations overall. Persisted permanently
    (conversation_id NULL, same table as per-conversation chat) so this
    thread survives closing the panel, reloading, or logging out -- same
    durability /chat already has, just not scoped to one conversation."""
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "Prompt is required"}), 400
    lat = data.get("lat")
    lon = data.get("lon")

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    persona_context = build_persona_context(get_user_persona(cur, user_id))

    # Cheap local keyword match against this user's known people -- no extra
    # LLM call just to figure out who the question is about. Two separate
    # identity spaces, checked independently: speaker_profiles only covers
    # people labeled in a Listen transcript (a friend you've only ever
    # messaged/called, never dictated a conversation naming, would never
    # appear there) -- matched_friend below covers real friendships instead,
    # which is what unlocks the direct-message content further down.
    cur.execute("SELECT id, name FROM speaker_profiles WHERE user_id = %s", (user_id,))
    speaker_rows = cur.fetchall()
    matched = None
    prompt_lower = prompt.lower()
    for p in speaker_rows:
        if re.search(r"\b" + re.escape(p["name"].lower()) + r"\b", prompt_lower):
            matched = p
            break

    cur.execute(
        "SELECT u.id, COALESCE(f.nickname, u.username) AS name FROM friendships f "
        "JOIN users u ON u.id = f.friend_id WHERE f.user_id = %s",
        (user_id,),
    )
    friend_rows = cur.fetchall()
    matched_friend = None
    for f in friend_rows:
        if re.search(r"\b" + re.escape(f["name"].lower()) + r"\b", prompt_lower):
            matched_friend = f
            break

    # Prior exchanges in this thread, read back from the DB -- same
    # follow-up-resolution role load_chat_context plays for /chat. Read here
    # (not just before the final call) because the resolver below needs it.
    history = load_global_chat_context(cur, user_id)
    # Everything older than that window, kept as a running summary
    # (chat_summary.py) -- '' when off or nothing has scrolled out yet.
    thread_summary = chat_summary.load(cur, db, user_id) if chat_summary.enabled() else ""

    # Resolver (chat_followup.py): for a follow-up, a small model rewrites the
    # message into a standalone question; names and the spending topic are
    # then also looked for in that rewrite. Fetch decisions only -- the user's
    # own words are still what gets saved and answered.
    resolved = None
    if chat_followup.resolver_enabled() and chat_followup.needs_resolution(prompt, history):
        known_people = [r["name"] for r in speaker_rows] + [r["name"] for r in friend_rows]
        resolved = ops_tasks.run("chat_resolver", chat_followup.resolve_with_llm,
                                 history, prompt, known_people, thread_summary=thread_summary)
    if resolved:
        resolved_lower = resolved["standalone"].lower()
        hinted = {n.lower() for n in resolved["people"]}

        def _named(rows):
            return next((r for r in rows if r["name"].lower() in hinted
                         or re.search(r"\b" + re.escape(r["name"].lower()) + r"\b", resolved_lower)), None)

        matched = matched or _named(speaker_rows)
        matched_friend = matched_friend or _named(friend_rows)

    # Follow-ups that don't name anyone ("and what did he say?") pick up the
    # person/spending topic the previous turn was about -- see
    # chat_followup.py. Carried ids are only used if they're still among this
    # user's own rows above.
    followup_on = chat_followup.enabled()
    followup_state = cache_get_json(chat_followup.state_key(user_id)) if followup_on else None
    carried = {}
    if followup_state:
        try:
            from mail_common import mentions_mail as _mentions_mail_fu
            mail_fresh = _mentions_mail_fu(prompt_lower)
        except Exception:
            mail_fresh = False
        carried = chat_followup.resolve(
            prompt, followup_state,
            named_person_found=bool(matched or matched_friend),
            fresh_topic_found=bool(_FINANCE_INTENT_RE.search(prompt_lower) or _NEARBY_INTENT_RE.search(prompt_lower)
                                   or _detect_nearby_category(prompt_lower) or mail_fresh),
        )
        if carried.get("speaker"):
            matched = next((p for p in speaker_rows if p["id"] == carried["speaker"]["id"]), None)
        if carried.get("friend"):
            matched_friend = next((f for f in friend_rows if f["id"] == carried["friend"]["id"]), None)

    remember_ei_recent_statement(user_id, prompt)

    ei_context = ""
    try:
        from emotional_intelligence.ei_adapter import (
            get_friend_relationship_insight,
            get_relevant_knowledge_cards,
            get_user_cognitive_context,
        )
        ei_context = get_user_cognitive_context(
            user_id, question=prompt, recent_statements=get_ei_recent_statements(user_id)
        )
        knowledge_context = get_relevant_knowledge_cards(user_id, question=prompt)
        if knowledge_context:
            ei_context = f"{ei_context}\n\n{knowledge_context}" if ei_context else knowledge_context
        if matched_friend:
            insight = get_friend_relationship_insight(user_id, matched_friend["id"])
            if insight:
                insight_text = (
                    f"Relationship insight with {matched_friend['name']}: trust={insight['trust_score']}, "
                    f"conflict={insight['conflict_score']}, emotional_support={insight['emotional_support']}. "
                    f"{insight['relationship_summary'] or ''}"
                )
                ei_context = f"{ei_context}\n\n{insight_text}" if ei_context else insight_text
    except Exception:
        ei_context = ""  # EI engine is optional and additive -- never affects this endpoint's own behavior

    # Recent direct-message history with a matched friend -- the gap this
    # was added to close: /chat/global previously had no path to this table
    # at all, so "what did Kunal and I talk about" could never be answered
    # even though the messages exist, because retrieval below only ever
    # looked at Listen-derived conversations.
    GLOBAL_CHAT_DM_LIMIT = 30
    direct_messages_context = ""
    if matched_friend:
        cur.execute(
            "SELECT sender_id, content, created_at FROM direct_messages "
            "WHERE (sender_id = %(me)s AND recipient_id = %(friend)s) "
            "OR (sender_id = %(friend)s AND recipient_id = %(me)s) "
            "ORDER BY id DESC LIMIT %(limit)s",
            {"me": user_id, "friend": matched_friend["id"], "limit": GLOBAL_CHAT_DM_LIMIT},
        )
        dm_rows = list(reversed(cur.fetchall()))
        if dm_rows:
            dm_lines = [f"Your direct-message chat with {matched_friend['name']} (most recent {len(dm_rows)} messages):"]
            for r in dm_rows:
                who = "You" if r["sender_id"] == user_id else matched_friend["name"]
                dm_lines.append(f"- {who}: {r['content']}")
            direct_messages_context = "\n".join(dm_lines)

    # Your own past observations about this person (from personality_notes,
    # written by /analyze whenever they showed up as a speaker in one of
    # YOUR conversations) -- this is your own recorded data, not anything
    # pulled from the other person's own account, so it's safe to surface
    # freely and doesn't depend on the emotional_intelligence flag at all.
    personal_notes_context = ""
    if matched:
        cur.execute(
            "SELECT observation FROM personality_notes WHERE profile_id = %s ORDER BY created_at DESC LIMIT 20",
            (matched["id"],),
        )
        observations = [r["observation"] for r in cur.fetchall() if r["observation"]]
        if observations:
            personal_notes_context = (
                f"What you've personally noted about {matched['name']} across your own past conversations:\n"
                + "\n".join(f"- {o}" for o in observations)
            )

    # Cognitive Commerce takes priority over the OSM nearby-places lookup
    # whenever both could plausibly apply to the same message (e.g. "order
    # food from a good restaurant" matches both this section's "restaurant"
    # category AND commerce's own food-order intent) -- confirmed live that
    # firing both at once produces genuinely contradictory LLM guidance
    # (Swiggy found real menu items using the account's saved address,
    # while this block ALSO said "no GPS location provided, ask for one",
    # and the reply blended both into a confused non-answer). Swiggy never
    # needs lat/lon at all, so there is nothing for this section to usefully
    # add on top of a message commerce is already handling.
    commerce_intent_present = False
    try:
        from commerce.swiggy_adapter import detect_intent as _detect_commerce_intent, is_enabled as _swiggy_enabled
        commerce_intent_present = _swiggy_enabled() and _detect_commerce_intent(prompt_lower) is not None
    except Exception:
        commerce_intent_present = False

    # Location-aware "nearby" suggestions -- only fires an external API call
    # when the message actually looks like it's asking for one (intent
    # regex OR a recognized category keyword alone, e.g. "good trek spots?"
    # with no explicit "near me"), keeping this free for every other
    # message. Still works without lat/lon (the LLM is told to ask for
    # location instead of guessing), so a client that hasn't wired up
    # geolocation yet degrades gracefully rather than erroring.
    nearby_context = ""
    category_filter = _detect_nearby_category(prompt_lower)
    if not commerce_intent_present and (category_filter or _NEARBY_INTENT_RE.search(prompt_lower)):
        if lat is None or lon is None:
            nearby_context = (
                "The user asked about nearby places, but no location was provided with this "
                "message -- ask them to share their location (or name a specific place/area) "
                "before suggesting anything, rather than guessing."
            )
        else:
            tag_filter, element_types = category_filter or _DEFAULT_NEARBY_FILTER
            places = _query_nearby_places(float(lat), float(lon), tag_filter, element_types)
            if places:
                lines = [
                    "Real nearby places found (OpenStreetMap data, sorted nearest first). "
                    "Each includes its address (when known) and a Google Maps link -- pass these "
                    "along if the user asks where something is or how to get there:"
                ]
                for p in places:
                    label = f" ({p['category']})" if p["category"] else ""
                    where = p["address"] or f"{p['lat']:.5f}, {p['lon']:.5f}"
                    maps_link = f"https://www.google.com/maps?q={p['lat']},{p['lon']}"
                    lines.append(f"- {p['name']}{label} -- {p['distance_km']} km away, at {where} ({maps_link})")
                nearby_context = "\n".join(lines)
            else:
                nearby_context = (
                    "The user asked about nearby places, but no matching results were found "
                    "nearby -- say so plainly rather than inventing a place name."
                )

    # Cognitive Commerce: Swiggy MCP (commerce/swiggy_adapter.py). Entirely
    # gated behind SWIGGY_MCP_ENABLED in .env -- is_enabled() short-circuits
    # everything below to zero cost (not even the intent regex runs) when
    # the flag is off, same shape as every other optional subsystem this
    # endpoint already touches (ei_context, nearby_context).
    commerce_context = ""
    action_card = None
    try:
        from commerce.swiggy_adapter import (
            build_commerce_context, build_tracking_context, detect_intent,
            is_enabled as swiggy_enabled, is_track_order_intent,
        )
        if swiggy_enabled():
            if is_track_order_intent(prompt_lower):
                commerce_context, action_card = build_tracking_context(cur, db, user_id)
            else:
                commerce_server = detect_intent(prompt_lower)
                if commerce_server:
                    commerce_context, action_card = build_commerce_context(
                        cur, db, user_id, prompt, commerce_server, ei_context
                    )
    except Exception:
        commerce_context, action_card = "", None  # optional and additive, never affects this endpoint otherwise

    # Spending-habit questions -- "where am I spending the most", "show my
    # purchasing habits this month". Cheap (one indexed GROUP BY), so just
    # gated on the intent regex, no flag needed.
    finance_context = ""
    if (_FINANCE_INTENT_RE.search(prompt_lower) or carried.get("finance")
            or (resolved and ("spending" in resolved["topics"] or _FINANCE_INTENT_RE.search(resolved_lower)))):
        # Local time (the server runs in the users' timezone), not UTC --
        # "this month"/"today" must flip at local midnight.
        now_local = datetime.now().astimezone()
        month_start = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_end = now_local
        spending_rows = compute_monthly_spending_summary(cur, user_id, month_start, month_end)
        if spending_rows:
            # Today's total computed here, not left to the model to pick out
            # of the transaction list -- confirmed live that it otherwise
            # reused yesterday's "today" answer from earlier in the chat.
            day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            _, today_total, today_count, _ = query_transactions(cur, user_id, day_start, now_local + timedelta(seconds=1))
            lines = [
                f"Real spending data for {month_start.strftime('%B %Y')} so far, by category (highest first). "
                f"This snapshot covers THIS MONTH ONLY -- for any other period, or a specific item/merchant "
                f"(e.g. flights last year), call the query_spending tool instead of answering from this. "
                f"These figures are fresh as of now: never reuse a total from earlier in this chat instead.",
                f"Today ({now_local:%Y-%m-%d}) so far: Rs {today_total:.2f} across {today_count} "
                f"transaction{'s' if today_count != 1 else ''}.",
            ]
            for r in spending_rows:
                lines.append(f"- {r['category']}: Rs {r['total']:.2f} across {r['count']} transaction{'s' if r['count'] != 1 else ''}")
            # Second breakdown, same data but grouped by which UPI app was
            # used -- a different question ("which app do I pay through
            # most") than category, so both are handed to the LLM rather
            # than guessing which one the user meant from the wording alone.
            method_rows = compute_monthly_payment_method_summary(cur, user_id, month_start, month_end)
            if method_rows:
                lines.append("\nSame period, by payment app instead:")
                for r in method_rows:
                    lines.append(f"- {r['payment_method']}: Rs {r['total']:.2f} across {r['count']} transaction{'s' if r['count'] != 1 else ''}")
            # Individual transactions too, not just the aggregates above --
            # needed any time the user wants specifics named (e.g. "send
            # today's purchases to Kunal"), which a SUM-by-category row
            # can't answer since it has no item field. Capped list, newest
            # first; "today" is judged by the LLM from each timestamp.
            recent_rows = compute_recent_transactions(cur, user_id, month_start, month_end)
            if recent_rows:
                lines.append("\nIndividual transactions this period, newest first (use these to name what was actually bought, not just totals):")
                for r in recent_rows:
                    what = r["item"] or r["payee"] or r["category"] or "Unspecified"
                    when = r["created_at"].strftime("%Y-%m-%d %H:%M") if isinstance(r["created_at"], datetime) else str(r["created_at"])
                    via = f" via {r['payee']}" if r["item"] and r["payee"] else ""
                    lines.append(f"- {when}: {what}{via} -- Rs {float(r['amount']):.2f} ({r['category'] or 'Uncategorized'}, {r['payment_method'] or 'unknown app'})")
            finance_context = "\n".join(lines)
        else:
            finance_context = (
                "The user asked about their spending. Nothing has been logged THIS MONTH -- but if they're asking "
                "about any other period or a specific item/merchant (e.g. flights last year), call the "
                "query_spending tool first. Only if that also finds nothing, say so plainly rather than "
                "inventing numbers."
            )

    if matched:
        cur.execute(
            "SELECT DISTINCT c.id, c.title, c.created_at, c.category, c.raw_transcript "
            "FROM profile_conversations pc JOIN conversations c ON c.id = pc.conversation_id "
            "WHERE pc.profile_id = %s ORDER BY c.created_at DESC LIMIT %s",
            (matched["id"], GLOBAL_CHAT_MAX_CONVERSATIONS),
        )
    else:
        cur.execute(
            "SELECT id, title, created_at, category, raw_transcript FROM conversations "
            "WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
            (user_id, GLOBAL_CHAT_MAX_CONVERSATIONS),
        )
    conversations = cur.fetchall()

    try:
        from mail_common import mentions_mail as _mentions_mail
        mail_intent = _mentions_mail(prompt_lower)
    except Exception:
        mail_intent = False

    if (not conversations and not ei_context and not personal_notes_context and not direct_messages_context
            and not nearby_context and not commerce_context and not finance_context
            and not _AGENT_ACTION_INTENT_RE.search(prompt_lower) and not mail_intent):
        reply = "I don't have any past conversations to draw from yet."
        append_chat_messages(cur, user_id, None, prompt, reply)
        db.commit()
        try:
            from emotional_intelligence.ei_adapter import trigger_chat_feedback_extraction
            _spawn_background(trigger_chat_feedback_extraction, user_id, prompt)
        except Exception:
            pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
        return jsonify({"reply": reply, "matched_speaker": None, "conversations_used": 0})

    blocks = []
    for c in conversations:
        excerpt = (c["raw_transcript"] or "")[:GLOBAL_CHAT_CHARS_PER_CONVERSATION]
        when = c["created_at"].strftime("%A, %Y-%m-%d %H:%M") if isinstance(c["created_at"], datetime) else str(c["created_at"])
        blocks.append(f"[{when} - {c['title'] or 'Untitled'} ({c['category']})]\n{excerpt}")

    # Built up rather than defaulting to the "(No saved conversation
    # transcripts available.)" placeholder up front -- that literal string,
    # sitting right next to real data from personal_notes/direct_messages/
    # nearby_context, was confusing the model into treating it as the
    # authoritative "nothing here" signal and ignoring the real content
    # above it (caught via a live test: real Overpass results came back,
    # but the reply still claimed nothing was found). The placeholder now
    # only appears if truly nothing at all is available.
    transcripts_section = "\n\n---\n\n".join(blocks) if blocks else ""

    def _prepend(section: str, block: str) -> str:
        return f"{block}\n\n---\n\n{section}" if section else block

    if personal_notes_context:
        transcripts_section = _prepend(transcripts_section, personal_notes_context)
    if direct_messages_context:
        transcripts_section = _prepend(transcripts_section, direct_messages_context)
    if nearby_context:
        transcripts_section = _prepend(transcripts_section, nearby_context)
    if commerce_context:
        transcripts_section = _prepend(transcripts_section, commerce_context)
    if finance_context:
        transcripts_section = _prepend(transcripts_section, finance_context)
    if not transcripts_section:
        transcripts_section = "(No saved conversation transcripts available.)"
    user_content = f"{transcripts_section}\n\n---\n\nUser question:\n{prompt}"
    if resolved and resolved["standalone"].strip().lower() != prompt.strip().lower():
        user_content += f"\n\n(In the context of this chat, this most likely means: {resolved['standalone']})"
    if finance_context:
        # Confirmed live: with the same question already answered earlier in
        # the thread, the model repeated that old total without any tool
        # call -- even with "never reuse" in the system prompt. The latest
        # user turn is what it weighs most, so the reminder goes here (only
        # in what the model sees; chat history stores the user's own words).
        user_content += ("\n\n(Work this out fresh with the tools -- don't reuse an answer or total from earlier "
                         "in this chat; new expenses or receipts may have arrived since.)")
    matched_name =matched["name"] if matched else (matched_friend["name"] if matched_friend else None)
    global_chat_system_prompt = build_global_chat_system_prompt(persona_context, matched_name)
    # Which mailboxes (Outlook/Gmail) this user has linked -- the base prompt
    # says to answer only from conversation excerpts, so without this the
    # model refuses mail questions instead of calling the mail tools.
    try:
        from mail_common import system_prompt_note as _mail_prompt_note
        global_chat_system_prompt += _mail_prompt_note(cur, user_id)
    except Exception:
        pass  # optional and additive
    if followup_on:
        global_chat_system_prompt += chat_followup.PROMPT_NOTE
    global_chat_system_prompt += chat_summary.prompt_block(thread_summary)
    if ei_context:
        global_chat_system_prompt = f"{global_chat_system_prompt}\n\n{ei_context}"
    messages = [{"role": "system", "content": global_chat_system_prompt}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_content})

    try:
        reply, tool_action_cards, created_task_this_turn, reply_meta = run_agent_tool_loop(cur, db, user_id, messages)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status == 429:
            return jsonify({
                "reply": "The AI service is busy right now. Please try again in a minute."
            })
        try:
            error_json = e.response.json()
        except Exception:
            error_json = {"error": str(e)}
        return jsonify({"error": error_json}), status
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        return jsonify({
            "reply": "The assistant is taking too long to respond right now. Please try again in a moment."
        })

    # A single request can trigger several staged actions at once (e.g.
    # "log this expense AND message Kunal AND email the same update") --
    # every one of them needs its own card, not just whichever ran last.
    action_cards = ([action_card] if action_card else []) + tool_action_cards

    # How the resolver read a follow-up, shown as a small "Understood as"
    # line under the reply (both clients) so a wrong reading is easy to
    # spot. Saved in reply_meta, so it survives a reload of the thread.
    if resolved and resolved["standalone"].strip().lower() != prompt.strip().lower():
        reply_meta = {**(reply_meta or {}), "understood_as": resolved["standalone"]}

    # Deterministic backstop, not just a prompt instruction -- confirmed
    # live that telling the model not to fabricate drafted content (and
    # even giving it get_latest_draft, a real tool to fetch the ground
    # truth) was NOT reliably enough; it kept composing a fake email from
    # scratch anyway, with placeholder text standing in for details it
    # didn't actually have. Every observed failure (skipping the real
    # tool call and inventing one outright, or being asked to re-show
    # already-drafted content and inventing a different version) shares
    # one unmistakable tell: literal template placeholder brackets like
    # "[insert policy number]". This can't fix the model's choice not to
    # call a tool, but it reliably stops the fabricated text from ever
    # reaching the user, regardless of why it happened.
    if reply and _FABRICATED_PLACEHOLDER_RE.search(reply):
        reply = (
            "I don't have a reliable way to show exact drafted content here -- please review it "
            "directly on the card, or tell me what you'd like changed and I'll redo it properly."
        )
    # gpt-oss sometimes leaves its own tool-citation markers in the answer
    # ("【...read_email result showing ...】" -- confirmed live). They mean
    # nothing to the user; the source chips already show where data came from.
    if reply:
        reply = _TOOL_CITATION_RE.sub("", reply).strip()
    if reply:
        try:
            reply = _email_claim_backstop(cur, db, user_id, reply, g.get("email_outcomes", []))
        except Exception as e:
            db.rollback()
            print(f"[email] sent-claim backstop failed: {e!r}")

    if reply:
        # Store the clean question/reply, not the retrieval blob -- that
        # gets freshly rebuilt from profile_conversations/conversations on
        # every turn already, so saving it too would duplicate it forever.
        append_chat_messages(cur, user_id, None, prompt, reply, reply_meta=reply_meta)
        db.commit()
        if followup_on:
            cache_set_json(
                chat_followup.state_key(user_id),
                chat_followup.next_state(followup_state, matched, matched_friend, bool(finance_context)),
                ttl=chat_followup.STATE_TTL_SECONDS,
            )
        if chat_summary.enabled():
            # Background: folds whatever just scrolled out of the history
            # window into the running summary; the reply never waits on it.
            _spawn_background(ops_tasks.wrap("chat_summary", chat_summary.update), get_raw_connection, release_raw_connection,
                              user_id, CHAT_HISTORY_MAX_TURNS * 2)

    try:
        from emotional_intelligence.ei_adapter import trigger_chat_feedback_extraction
        _spawn_background(trigger_chat_feedback_extraction, user_id, prompt)
    except Exception:
        pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
    if not created_task_this_turn:
        # Skip the older regex-triggered extraction pass when the agent loop
        # already created a task for this same message -- otherwise "remind
        # me to..." creates two tasks, one from each path.
        threading.Thread(target=trigger_reminder_extraction, args=(user_id, prompt), daemon=True).start()

    return jsonify({
        "reply": reply,
        "matched_speaker": matched["name"] if matched else None,
        "conversations_used": len(conversations),
        "action_cards": action_cards,
        # Only present when a mail tool ran -- {tool_activity, mail_sources}.
        **({"reply_meta": reply_meta} if reply_meta else {}),
    })


CHAT_TONE_VALUES = ("resolved", "celebratory", "heavy", "routine")
CHAT_TONE_WRAPUP_MESSAGES = 8


@app.route("/chat/global/wrap-up", methods=["POST"])
@login_required
def chat_global_wrap_up():
    """Adaptive home-screen motion's `chat_tone` signal (see
    ADAPTIVE_HOME_ANIMATION_PLAN.md) -- the client calls this once, best-
    effort, when the global assistant chat screen closes after an exchange
    actually happened this visit. Classifies the tail of the thread into
    exactly one of CHAT_TONE_VALUES; anything else the model produces
    (malformed JSON, an invented value, empty) is discarded rather than
    stored, same discipline as every other LLM-output validation in this
    file -- a missing classification is a fine degraded outcome, a garbled
    one stored and later shown on the home screen would not be."""
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    cur.execute(
        "SELECT role, content FROM chat_messages "
        "WHERE user_id = %s AND conversation_id IS NULL "
        "ORDER BY created_at DESC LIMIT %s",
        (user_id, CHAT_TONE_WRAPUP_MESSAGES),
    )
    rows = list(reversed(cur.fetchall()))
    # Fewer than 2 rows means at most a single unanswered message -- nothing
    # resembling a finished exchange to classify yet.
    if len(rows) < 2:
        return jsonify({"ok": True, "tone": None})

    transcript = "\n".join(f"{'You' if r['role'] == 'user' else 'Assistant'}: {r['content']}" for r in rows)
    tone = None
    try:
        reply = call_llm([
            {"role": "system", "content": (
                "Classify the overall tone of the just-finished chat exchange below. "
                "Reply with ONLY one of these four words, nothing else, no punctuation: "
                "resolved, celebratory, heavy, routine."
            )},
            {"role": "user", "content": transcript},
        ])
        candidate = (reply or "").strip().lower().strip(".")
        if candidate in CHAT_TONE_VALUES:
            tone = candidate
    except Exception:
        tone = None

    if not tone:
        return jsonify({"ok": True, "tone": None})

    cur.execute(
        "UPDATE users SET last_chat_tone = %s, last_chat_tone_at = now() WHERE id = %s",
        (tone, user_id),
    )
    db.commit()
    return jsonify({"ok": True, "tone": tone})


# ---------------------------------------------------------------------------
# Cognitive Commerce: Swiggy MCP integration routes. Thin Flask wrappers
# (auth, request parsing, jsonify) over commerce/swiggy_adapter.py, which
# holds all the actual OAuth/MCP logic -- same shape as every other route in
# this file. Gated behind SWIGGY_MCP_ENABLED in .env: when the flag is off,
# every route below 404s via _swiggy_feature_check() rather than pretending
# to work, and /status (the one route with no gate of its own) just reports
# enabled=false so both clients know to hide the feature entirely.
# ---------------------------------------------------------------------------

def _swiggy_feature_check():
    from commerce.swiggy_adapter import is_enabled
    if not is_enabled():
        return jsonify({"error": "Swiggy integration is not enabled."}), 404
    return None


@app.route("/integrations/swiggy/status")
@login_required
def swiggy_status():
    from commerce.swiggy_adapter import get_status
    db = get_db()
    cur = dict_cursor(db)
    return jsonify(get_status(cur, current_user_id()))


@app.route("/integrations/swiggy/connect")
@login_required
def swiggy_connect():
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    server = request.args.get("server", "food")
    from commerce.swiggy_adapter import CommerceError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        url = get_authorize_url(cur, db, current_user_id(), server)
    except CommerceError as e:
        return jsonify({"error": str(e)}), 400
    return redirect(url)


@app.route("/integrations/swiggy/connect_url")
@login_required
def swiggy_connect_url():
    # JSON variant of /connect, for Flutter: that client authenticates via a
    # Bearer header (see ApiClient), which a system browser opened via
    # url_launcher has no way to carry -- so Flutter calls this over an
    # authenticated Dio request first, then opens the *returned* Swiggy URL
    # (mcp.swiggy.com's own domain) directly, never navigating to our own
    # /connect route at all. React's <a href="/integrations/swiggy/connect">
    # doesn't need this: a same-origin browser navigation already carries
    # the session cookie, so the plain redirect route above works for it.
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    server = request.args.get("server", "food")
    from commerce.swiggy_adapter import CommerceError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        url = get_authorize_url(cur, db, current_user_id(), server)
    except CommerceError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"url": url})


def _render_swiggy_callback_page(success: bool, error: str | None = None):
    # Plain static HTML, not JSON -- this is loaded in a real browser
    # tab/webview at the end of an OAuth redirect, not called via fetch/dio.
    message = "Your Swiggy account is connected. You can close this window." if success \
        else f"Couldn't connect your Swiggy account: {error}"
    return f"<html><body style='font-family:sans-serif;padding:32px;text-align:center;'>{message}</body></html>"


@app.route("/integrations/swiggy/callback")
def swiggy_callback():
    # No @login_required -- Swiggy's redirect back here carries no session
    # cookie context of its own; the user_id is recovered from the
    # server-side pending-state row created in swiggy_connect (see
    # handle_callback), keyed by the opaque `state` value round-tripped
    # through Swiggy's own auth screen.
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    code, state, error = request.args.get("code"), request.args.get("state"), request.args.get("error")
    from commerce.swiggy_adapter import CommerceError, handle_callback
    if error or not code or not state:
        return _render_swiggy_callback_page(False, error or "Missing authorization code.")
    db = get_db()
    cur = dict_cursor(db)
    try:
        handle_callback(cur, db, code, state)
    except CommerceError as e:
        return _render_swiggy_callback_page(False, str(e))
    except Exception:
        return _render_swiggy_callback_page(False, "Something went wrong linking your Swiggy account.")
    return _render_swiggy_callback_page(True)


@app.route("/integrations/swiggy/disconnect", methods=["POST"])
@login_required
def swiggy_disconnect():
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    server = (request.get_json(silent=True) or {}).get("server", "food")
    from commerce.swiggy_adapter import disconnect
    db = get_db()
    cur = dict_cursor(db)
    disconnect(cur, db, current_user_id(), server)
    return jsonify({"ok": True})


@app.route("/commerce/swiggy/confirm", methods=["POST"])
@login_required
def swiggy_confirm():
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    action_id = body.get("action_id")
    if not action_id:
        return jsonify({"error": "action_id is required"}), 400
    from commerce.swiggy_adapter import CommerceError, confirm_action
    db = get_db()
    cur = dict_cursor(db)
    try:
        result = confirm_action(cur, db, current_user_id(), int(action_id), body.get("menu_item_id"))
    except CommerceError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


@app.route("/commerce/swiggy/dismiss", methods=["POST"])
@login_required
def swiggy_dismiss():
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    action_id = (request.get_json(silent=True) or {}).get("action_id")
    if not action_id:
        return jsonify({"error": "action_id is required"}), 400
    from commerce.swiggy_adapter import dismiss_action
    db = get_db()
    cur = dict_cursor(db)
    dismiss_action(cur, db, current_user_id(), int(action_id))
    return jsonify({"ok": True})


@app.route("/commerce/swiggy/payment-status")
@login_required
def swiggy_payment_status():
    # Polled by the client every ~10s+ while a UPI QR/payment-link is
    # shown (Cash is confirmed unavailable on this account -- see
    # commerce/swiggy_adapter.py's _place_food_order). Finalizes the real
    # order via confirm_order the moment Swiggy reports the payment
    # succeeded.
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    payment_action_id = request.args.get("payment_action_id")
    if not payment_action_id:
        return jsonify({"error": "payment_action_id is required"}), 400
    from commerce.swiggy_adapter import CommerceError, check_payment_status
    db = get_db()
    cur = dict_cursor(db)
    try:
        result = check_payment_status(cur, db, current_user_id(), int(payment_action_id))
    except CommerceError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


@app.route("/commerce/swiggy/track-order")
@login_required
def swiggy_track_order():
    # Live delivery status for an already-placed order -- polled by the
    # client at whatever pollingDuration Swiggy's own response suggests.
    blocked = _swiggy_feature_check()
    if blocked:
        return blocked
    action_id = request.args.get("action_id")
    if not action_id:
        return jsonify({"error": "action_id is required"}), 400
    from commerce.swiggy_adapter import CommerceError, track_order
    db = get_db()
    cur = dict_cursor(db)
    try:
        result = track_order(cur, db, current_user_id(), int(action_id))
    except CommerceError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


IMAGE_UPLOAD_PLACEHOLDER = "[Image uploaded]"
PDF_UPLOAD_PLACEHOLDER = "[PDF document uploaded]"


_VALID_COVERAGE_TYPES = {"own_damage", "third_party", "comprehensive"}


def _build_vehicle_policy_dict(parsed):
    """Shared shape for a POLICY extraction result -- used by both
    chat_global_image's POLICY section (photo path) and
    extract_vehicle_policy_pdf (PDF path) below, so the two sources
    produce identical fields for PolicyConfirmSheet. coverage_type falls
    back to 'comprehensive' when missing or not one of the three
    recognized values, rather than failing the whole extraction over it."""
    coverage_type = (parsed.get("coverage_type") or "").strip().lower()
    if coverage_type not in _VALID_COVERAGE_TYPES:
        coverage_type = "comprehensive"
    return {
        "insurer_name": str(parsed["insurer_name"]).strip(),
        "policy_number": str(parsed["policy_number"]).strip(),
        "vehicle_registration": (parsed.get("vehicle_registration") or "").strip() or None,
        "insured_name": (parsed.get("insured_name") or "").strip() or None,
        "issue_date": parsed.get("issue_date") or None,
        "expiry_date": parsed.get("expiry_date") or None,
        "sum_insured": float(parsed["sum_insured"]) if isinstance(parsed.get("sum_insured"), (int, float)) else None,
        "coverage_type": coverage_type,
        "claims_email": (parsed.get("claims_email") or "").strip() or None,
    }


_COVERAGE_TYPE_LABELS = {
    "own_damage": "an Own Damage",
    "third_party": "a Third Party",
    "comprehensive": "a Comprehensive",
}


def _format_policy_summary(policy):
    """Deterministic, server-built overview of an extracted vehicle
    policy -- NOT left to the model's own prose. Confirmed live that
    asking the model to conditionally write a rich summary only for
    policy documents (vs. a generic one-liner for everything else, in
    chat_global_image's shared vision prompt) wasn't reliable -- the
    photo and PDF paths ended up sounding noticeably different from each
    other, since each prompted for it independently and the photo path's
    conditional branch didn't always get picked. One shared formatter
    used by BOTH upload paths guarantees identical wording regardless of
    source, and the closing line can never accidentally turn into a
    yes/no question since it isn't generated at all."""
    coverage_label = _COVERAGE_TYPE_LABELS.get(policy["coverage_type"], "a Comprehensive")
    lines = [f"This is {coverage_label} motor insurance policy" + (
        f" for vehicle {policy['vehicle_registration']}." if policy.get("vehicle_registration") else "."
    )]
    lines.append(f"Underwritten by {policy['insurer_name']} (policy number {policy['policy_number']}).")
    if policy.get("issue_date") and policy.get("expiry_date"):
        lines.append(f"Coverage runs {policy['issue_date']} to {policy['expiry_date']}.")
    elif policy.get("expiry_date"):
        lines.append(f"Coverage valid until {policy['expiry_date']}.")
    if policy.get("sum_insured"):
        lines.append(f"Sum insured (IDV): Rs {policy['sum_insured']:,.0f}.")
    lines.append("You can ask me to file a claim for this anytime.")
    return " ".join(lines)


def _build_transaction_dict(parsed):
    """Shared shape for a TRANSACTION extraction result -- used by both
    chat_global_image (photo path) and the PDF upload path below,
    mirroring _build_vehicle_policy_dict's role for POLICY."""
    return {
        "amount": float(parsed["amount"]),
        "payee": (parsed.get("payee") or "").strip() or None,
        "category": _normalize_category(parsed.get("category")),
        "payment_method": _normalize_payment_method(parsed.get("payment_method")),
        "item": (parsed.get("item") or "").strip() or None,
    }


def _build_content_extraction_instruction(subject, description):
    """Shared EXTRACTED/SUMMARY/TRANSACTION/POLICY instruction -- used by
    both chat_global_image (a photo, sent to a vision model) and the PDF
    upload path below (already-extracted text, appended after this
    instruction, sent to a plain text model) -- so a receipt, a vehicle
    insurance policy, or neither is recognized and described identically
    regardless of which form the user shared it in. The model decides
    from the actual content every time; nothing upstream hardcodes which
    of the three a given upload is. `subject` slots into the opening
    sentence ('This image', 'This document'); `description` is the
    user's own caption, or '' for an upload flow with no caption step
    (e.g. the PDF path, which has none)."""
    return (
        f"{subject} was shared in a personal chat assistant. Extract ALL text and structured "
        "information visible in it, thoroughly and literally (amounts, dates, merchant/sender names, "
        "line items if it's a bill/receipt; the full text if it's a handwritten note) -- this will be "
        "stored as searchable text, not shown directly to the user, so be exhaustive rather than "
        "concise. EXCEPTION: for a table with many similar or repeated rows (e.g. a premium/fee "
        "breakdown where most line items are zero or blank), describe the structure once and list "
        "only the non-zero/meaningfully different rows -- never transcribe the same or a near-"
        "identical line over and over. The user's own description: "
        f"{description or '(none given)'}\n\n"
        "Reply with exactly four labeled sections, nothing else, IN THIS ORDER -- SUMMARY/TRANSACTION/"
        "POLICY first because they're short and functionally critical, EXTRACTED last because it's the "
        "longest section: if you run low on room, it's fine for EXTRACTED to be cut short or incomplete, "
        "but never skip or shorten SUMMARY/TRANSACTION/POLICY to make room for it.\n"
        "SUMMARY: <a brief, natural 1-2 sentence acknowledgment of what this is, for a chat reply -- "
        "don't repeat the extraction verbatim. If this turns out to be a vehicle insurance policy "
        "document (see POLICY below), this text is replaced automatically with a proper overview, so "
        "just keep this one brief either way.>\n"
        "TRANSACTION: <if this is a payment receipt or confirmation of ANY kind -- a UPI app (GPay, PhonePe, "
        "Paytm, or similar), a credit/debit card transaction alert, a net-banking or bank-transfer "
        "confirmation, or similar -- a single-line JSON object {\"amount\": <number>, \"payee\": "
        "\"<merchant or person paid>\", \"category\": \"<one or two words, e.g. Food, Travel, Shopping, "
        "Bills, Entertainment>\", \"payment_method\": \"<the actual payment rail used, read literally from "
        "the receipt, never guessed -- for UPI, the app name (Google Pay, PhonePe, Paytm, Amazon Pay, BHIM, "
        "CRED); otherwise the rail plus issuer if shown, e.g. 'HDFC Credit Card', 'ICICI Debit Card', 'SBI "
        "Net Banking', 'Axis Bank Transfer' -- preserve the bank's own capitalization (HDFC, ICICI, SBI are "
        "acronyms, not words) rather than rewriting it. In India small everyday payments are usually UPI "
        "while larger ones (insurance, big-ticket purchases, bills) are often credit card or net banking -- "
        "read what's actually on the receipt rather than assuming either>\", \"item\": \"<a short 2-5 word "
        "description of what was actually bought, e.g. 'Power bank', 'Grocery items' -- most payment "
        "confirmations show no line items at all, so this is very often NOT on the receipt itself: use the "
        "user's own description above when it names what they bought (e.g. they wrote 'bought a power bank "
        "from blinkit' -> item is 'Power bank'), falling back to the receipt's line items if it has any, "
        "and null only if neither source says what it was for>\"} -- amount and payee must be literally "
        "visible on the receipt; if category isn't explicitly printed, infer the single best-fitting one "
        "from the merchant name, any line items, and the item above. If this is NOT a payment "
        "receipt/confirmation, or no amount is readable, reply with exactly: NONE>\n"
        "POLICY: <if this is a vehicle (two-wheeler or four-wheeler) insurance policy document or "
        "insurance card -- a single-line JSON object {\"insurer_name\": \"<the insurance company that "
        "actually underwrites the policy, e.g. 'Tata AIG', 'ICICI Lombard' -- not a broker's name if a "
        "broker is also shown>\", \"policy_number\": \"<exactly as printed>\", "
        "\"vehicle_registration\": \"<the vehicle's registration number, e.g. 'KA01AB1234', or null if not "
        "shown>\", \"insured_name\": \"<the policyholder's name, or null>\", \"issue_date\": \"<YYYY-MM-DD, "
        "or null>\", \"expiry_date\": \"<YYYY-MM-DD, or null -- the actual coverage/validity period's end "
        "date, not an administrative 'issued on' timestamp if the two differ>\", \"sum_insured\": <the "
        "insured declared value/sum insured/IDV as a number, or null>, \"coverage_type\": \"<one of "
        "'own_damage', 'third_party', or 'comprehensive' -- 'own_damage' if the document explicitly says "
        "Own Damage/Standalone OD/OD only, 'third_party' if it explicitly says Third Party/Liability "
        "Only/Act Policy, otherwise (a bundled/package policy, or unclear) 'comprehensive'>\", "
        "\"claims_email\": \"<the INSURER's own literal support/claims email if printed -- prefer the "
        "underwriting insurer's address over a broker's if both appear, or null if none is printed>\"} -- "
        "insurer_name and policy_number must be literally visible; dates read exactly as printed, not "
        "guessed. If this is NOT a vehicle insurance policy/card (e.g. it's a receipt, handled above, "
        "or anything else), reply with exactly: NONE>\n"
        "EXTRACTED: <the thorough, literal extraction described above>"
    )


_DEGENERATE_MIN_LINE_REPEATS = 8


def _looks_degenerate(text):
    """Detects a classic LLM repetition-loop failure -- confirmed live on
    a real policy photo with a dense premium table: the vision model
    repeated a single line dozens of times and never reached the later
    SUMMARY/TRANSACTION/POLICY sections at all, so the raw EXTRACTED-
    prefixed blob leaked straight into the user-facing reply. A cheap
    line-frequency check catches this reliably; call_groq_vision's
    frequency_penalty/max_tokens reduce how often it happens in the first
    place, but aren't a guarantee, so this is the actual backstop."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return False
    counts = {}
    for ln in lines:
        counts[ln] = counts.get(ln, 0) + 1
    return max(counts.values()) >= _DEGENERATE_MIN_LINE_REPEATS


def _parse_content_extraction_reply(raw_text):
    """Splits a raw EXTRACTED/SUMMARY/TRANSACTION/POLICY reply (produced
    from _build_content_extraction_instruction, via vision for a photo or
    a plain text call for PDF-extracted text) into (extracted_text,
    reply, transaction, policy) -- shared by chat_global_image and the
    PDF upload path so a receipt/policy/neither is recognized the same
    way regardless of upload form. `reply` is overridden to a
    deterministic summary when a policy is found (see
    _format_policy_summary)."""
    if _looks_degenerate(raw_text):
        return (
            "(extraction failed -- the model got stuck repeating itself on a dense table)",
            "I had trouble reading that clearly -- it looked like a dense table and I got stuck on "
            "part of it. Could you try again, maybe with a clearer photo, better lighting, or just "
            "the page with the key details cropped in?",
            None, None,
        )

    summary_match = re.search(r"SUMMARY:\s*(.*?)(?=\nTRANSACTION:|\Z)", raw_text, re.DOTALL)
    transaction_match = re.search(r"TRANSACTION:\s*(.*?)(?=\nPOLICY:|\Z)", raw_text, re.DOTALL)
    policy_match = re.search(r"POLICY:\s*(.*?)(?=\nEXTRACTED:|\Z)", raw_text, re.DOTALL)
    extracted_match = re.search(r"EXTRACTED:\s*(.*)", raw_text, re.DOTALL)
    extracted_text = (extracted_match.group(1) if extracted_match else raw_text).strip()
    reply = (summary_match.group(1) if summary_match else raw_text).strip()

    transaction = None
    if transaction_match:
        transaction_raw = transaction_match.group(1).strip()
        if transaction_raw and transaction_raw.upper() != "NONE":
            parsed = extract_json(transaction_raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("amount"), (int, float)):
                transaction = _build_transaction_dict(parsed)

    policy = None
    if policy_match:
        policy_raw = policy_match.group(1).strip()
        if policy_raw and policy_raw.upper() != "NONE":
            parsed = extract_json(policy_raw)
            if isinstance(parsed, dict) and parsed.get("insurer_name") and parsed.get("policy_number"):
                policy = _build_vehicle_policy_dict(parsed)
                reply = _format_policy_summary(policy)

    return extracted_text, reply, transaction, policy


@app.route("/chat/global/image", methods=["POST"])
@login_required
def chat_global_image():
    """Companion to chat_global above, for sending an image (e.g. a photo of
    a bill or a handwritten note) into the global chat. Reuses the existing
    machinery rather than building a parallel image-memory system: the
    vision-extracted text is inserted as a normal `conversations` row, so
    chat_global's own retrieval query (above) picks it up on the very next
    question with zero new retrieval code, and real_user_extraction.py's
    nightly batch turns it into structured facts for free, same as any other
    conversation. `description` (the user-supplied caption, mandatory in
    both frontends' UI, defensively optional here) is what
    trigger_reminder_extraction/trigger_chat_feedback_extraction actually
    run against below -- so "remind me to pay this by Friday" as the
    description is what makes a real reminder get created, exactly like
    typing the same words into a normal chat message already does."""
    if "image" not in request.files:
        return jsonify({"error": "No image file uploaded"}), 400

    image_file = request.files["image"]
    content_length = request.content_length or 0
    if content_length > IMAGE_MAX_UPLOAD_BYTES:
        return jsonify({"error": "Image is too large (max 10MB)"}), 400

    description = (request.form.get("description") or "").strip()
    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)

    try:
        image_bytes, mimetype = _prepare_image_for_vision(image_file)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    instruction = _build_content_extraction_instruction("This image", description)
    try:
        vision_reply = call_groq_vision(image_bytes, mimetype, instruction)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        try:
            error_json = e.response.json()
        except Exception:
            error_json = {"error": str(e)}
        return jsonify({"error": error_json}), status
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    extracted_text, reply, transaction, policy = _parse_content_extraction_reply(vision_reply)
    if not extracted_text:
        return jsonify({"error": "Could not extract any text from that image"}), 422

    category = get_user_personalization(cur, user_id)
    title = generate_conversation_title(extracted_text)
    cur.execute(
        "INSERT INTO conversations (user_id, title, raw_transcript, category) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, title, extracted_text, category),
    )
    conversation_id = cur.fetchone()["id"]

    user_message_content = description or IMAGE_UPLOAD_PLACEHOLDER
    append_chat_messages(cur, user_id, None, user_message_content, reply)
    db.commit()

    if description:
        try:
            from emotional_intelligence.ei_adapter import trigger_chat_feedback_extraction
            # description only, not extracted_text -- real_user_extraction.py's
            # nightly batch already turns the conversations row inserted above
            # into facts for free, so there's no gap here to fix.
            _spawn_background(trigger_chat_feedback_extraction, user_id, description)
        except Exception:
            pass  # EI engine is optional and additive -- never affects this endpoint's own behavior
        # Unlike trigger_chat_feedback_extraction above, this one has no
        # nightly-batch fallback -- reminders need to exist right away, so it
        # needs the actual image content, not just the instruction. Passing
        # description alone (the original version of this code) meant "create
        # a reminder for each exam and class" had no exams/classes to work
        # from -- it could only ever produce one vague catch-all task.
        reminder_content = f"{description}\n\nContent extracted from the image:\n{extracted_text}"
        threading.Thread(target=trigger_reminder_extraction, args=(user_id, reminder_content), daemon=True).start()

    return jsonify({
        "reply": reply,
        "conversation_id": conversation_id,
        "title": title,
        "category": category,
        "transaction": transaction,
        "policy": policy,
    })


@app.route("/transactions", methods=["POST"])
@login_required
def save_transaction():
    """Confirm-card save step for a transaction extracted by chat_global_image
    above -- the user may have edited amount/payee/category before this is
    called, so this never re-derives them from the image itself, only
    persists whatever the client sends. conversation_id links back to the
    chat message the receipt was shared as, but is optional (ON DELETE SET
    NULL in schema.sql) since a transaction should outlive its source
    conversation being deleted.

    Dedupes against the same (user, amount, payee) saved in the last 10
    minutes -- catches the real accidental-duplicate case (the same receipt
    shared twice, or a double-tapped Save) without blocking a genuine
    second purchase from the same payee later the same day. Returns the
    EXISTING row with duplicate:true rather than erroring, so the client's
    confirm-card flow doesn't need special-case handling -- it already
    treats a 200 as "saved"."""
    data = request.get_json(silent=True) or {}
    amount = data.get("amount")
    if not isinstance(amount, (int, float)):
        return jsonify({"error": "amount is required and must be a number"}), 400

    conversation_id = data.get("conversation_id")
    payee = (data.get("payee") or "").strip() or None
    category = _normalize_category(data.get("category"))
    payment_method = _normalize_payment_method(data.get("payment_method"))
    item = (data.get("item") or "").strip() or None

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)

    cur.execute(
        "SELECT id, amount, payee, category, payment_method, item, created_at FROM transactions "
        "WHERE user_id = %s AND amount = %s AND payee IS NOT DISTINCT FROM %s "
        "AND created_at >= now() - INTERVAL '10 minutes' ORDER BY created_at DESC LIMIT 1",
        (user_id, float(amount), payee),
    )
    existing = cur.fetchone()
    if existing:
        return jsonify({
            "id": existing["id"],
            "amount": float(existing["amount"]),
            "payee": existing["payee"],
            "category": existing["category"],
            "payment_method": existing["payment_method"],
            "item": existing["item"],
            "created_at": existing["created_at"].isoformat(),
            "duplicate": True,
        })

    cur.execute(
        "INSERT INTO transactions (user_id, conversation_id, amount, payee, category, payment_method, item) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at",
        (user_id, conversation_id, float(amount), payee, category, payment_method, item),
    )
    row = cur.fetchone()
    db.commit()
    return jsonify({
        "id": row["id"],
        "amount": float(amount),
        "payee": payee,
        "category": category,
        "payment_method": payment_method,
        "item": item,
        "created_at": row["created_at"].isoformat(),
        "duplicate": False,
    })


@app.route("/vehicle-policies", methods=["POST"])
@login_required
def save_vehicle_policy():
    """Confirm-card save step for a policy extracted by chat_global_image's
    POLICY section (or extract_vehicle_policy_pdf below) -- same shape as
    save_transaction, but the "duplicate" question here is really "is this
    a renewal of a policy already on file", not "was this exact receipt
    shared twice". A renewed policy keeps the same vehicle but gets a NEW
    policy number, so without this, re-uploading a renewal would leave two
    rows for one vehicle and make file_vehicle_insurance_claim's lookup
    ambiguous ("found more than one matching policy") for a vehicle that
    only ever has one *active* policy of that coverage type. Matches on
    (vehicle_registration, coverage_type) first (the renewal case -- a
    vehicle can legitimately have two active rows at once, an own_damage
    and a third_party policy, often from different insurers, so the match
    key includes coverage_type to avoid one renewal clobbering the other),
    falling back to an exact policy_number match (re-uploading the same
    document) -- either way, REPLACES the existing row in place rather
    than inserting a second one. claims_email is always required server-
    side: the PolicyConfirmSheet pre-fills it when the extraction found one
    printed on the document, but always leaves it editable and never saves
    a blank one, since a missing claims_email means
    file_vehicle_insurance_claim has nowhere to send a claim."""
    data = request.get_json(silent=True) or {}
    insurer_name = (data.get("insurer_name") or "").strip()
    policy_number = (data.get("policy_number") or "").strip()
    claims_email = (data.get("claims_email") or "").strip()
    if not insurer_name or not policy_number:
        return jsonify({"error": "insurer_name and policy_number are required"}), 400
    if not claims_email:
        return jsonify({"error": "claims_email is required"}), 400

    label = (data.get("label") or "").strip() or None
    vehicle_registration = (data.get("vehicle_registration") or "").strip() or None
    insured_name = (data.get("insured_name") or "").strip() or None
    issue_date = data.get("issue_date") or None
    expiry_date = data.get("expiry_date") or None
    sum_insured = data.get("sum_insured") if isinstance(data.get("sum_insured"), (int, float)) else None
    coverage_type = (data.get("coverage_type") or "").strip().lower()
    if coverage_type not in _VALID_COVERAGE_TYPES:
        coverage_type = "comprehensive"

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)

    # Matched on (vehicle_registration, coverage_type), not vehicle_registration
    # alone -- a vehicle can legitimately carry two active rows at once (a
    # split own_damage + third_party policy, often from different insurers),
    # so renewing just the OD leg must not touch the TP row and vice versa.
    existing = None
    if vehicle_registration:
        cur.execute(
            "SELECT id FROM vehicle_insurance_policies WHERE user_id = %s AND "
            "vehicle_registration = %s AND coverage_type = %s",
            (user_id, vehicle_registration, coverage_type),
        )
        existing = cur.fetchone()
    if not existing:
        cur.execute(
            "SELECT id FROM vehicle_insurance_policies WHERE user_id = %s AND policy_number = %s",
            (user_id, policy_number),
        )
        existing = cur.fetchone()

    if existing:
        cur.execute(
            "UPDATE vehicle_insurance_policies SET label = %s, insurer_name = %s, policy_number = %s, "
            "vehicle_registration = %s, insured_name = %s, issue_date = %s, expiry_date = %s, "
            "sum_insured = %s, claims_email = %s, coverage_type = %s WHERE id = %s RETURNING id, created_at",
            (label, insurer_name, policy_number, vehicle_registration, insured_name,
             issue_date, expiry_date, sum_insured, claims_email, coverage_type, existing["id"]),
        )
        row = cur.fetchone()
        db.commit()
        return jsonify({"id": row["id"], "created_at": row["created_at"].isoformat(), "replaced": True})

    cur.execute(
        "INSERT INTO vehicle_insurance_policies "
        "(user_id, label, insurer_name, policy_number, vehicle_registration, insured_name, "
        "issue_date, expiry_date, sum_insured, claims_email, coverage_type) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at",
        (user_id, label, insurer_name, policy_number, vehicle_registration, insured_name,
         issue_date, expiry_date, sum_insured, claims_email, coverage_type),
    )
    row = cur.fetchone()
    db.commit()
    return jsonify({"id": row["id"], "created_at": row["created_at"].isoformat(), "replaced": False})


@app.route("/vehicle-policies/extract-pdf", methods=["POST"])
@login_required
def extract_vehicle_policy_pdf():
    """PDF counterpart to chat_global_image -- an insurer-issued policy
    document is almost always a text-based PDF (unlike a photo of a
    physical card, which genuinely needs vision OCR), so this extracts
    text via _extract_document_text (the same helper the Cognitive
    Sharing attachment-summary feature already uses for PDF attachments)
    and runs one plain-text LLM call through the exact same
    _build_content_extraction_instruction/_parse_content_extraction_reply
    chat_global_image uses for photos. Despite the route's name (kept
    as-is -- the Flutter client already calls it, and renaming the URL
    buys nothing), this is NOT policy-only: the model decides from the
    extracted text whether it's a receipt, a vehicle insurance policy, or
    neither, same as a photo. A PDF that's neither still succeeds (stored
    as a normal searchable conversation, same as a photo of a random
    note) -- it just carries neither a transaction nor a policy."""
    if "document" not in request.files:
        return jsonify({"error": "No PDF file uploaded"}), 400
    doc_file = request.files["document"]
    content_length = request.content_length or 0
    if content_length > IMAGE_MAX_UPLOAD_BYTES:
        return jsonify({"error": "File is too large (max 10MB)"}), 400

    file_bytes = doc_file.read()
    text = _extract_document_text(file_bytes, "application/pdf")
    if not text or not text.strip():
        return jsonify({"error": "Could not extract any text from that PDF"}), 422

    instruction = (
        _build_content_extraction_instruction("This document, extracted from a PDF a user shared,", "")
        + f"\n\n---\n{text[:20000]}\n---"
    )
    raw_reply = call_llm([{"role": "user", "content": instruction}])
    extracted_text, reply, transaction, policy = _parse_content_extraction_reply(raw_reply)
    if not extracted_text:
        return jsonify({"error": "Could not extract any text from that PDF"}), 422

    user_id = current_user_id()
    db = get_db()
    cur = dict_cursor(db)
    category = get_user_personalization(cur, user_id)
    title = generate_conversation_title(extracted_text)
    cur.execute(
        "INSERT INTO conversations (user_id, title, raw_transcript, category) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, title, extracted_text, category),
    )
    conversation_id = cur.fetchone()["id"]
    append_chat_messages(cur, user_id, None, PDF_UPLOAD_PLACEHOLDER, reply)
    db.commit()

    return jsonify({
        "reply": reply, "conversation_id": conversation_id, "title": title, "category": category,
        "transaction": transaction, "policy": policy,
    })


# ---------------------------------------------------------------------------
# Outlook mail (outlook/adapter.py) -- per-user Microsoft OAuth link; the
# actual mail access happens through the outlook_* agent tools in
# run_agent_tool_loop. Same gating as the Swiggy routes: OUTLOOK_ENABLED off
# -> every route 404s except /status, which reports enabled=false.
# ---------------------------------------------------------------------------

def _outlook_feature_check():
    from outlook.adapter import is_enabled
    if not is_enabled():
        return jsonify({"error": "Outlook integration is not enabled."}), 404
    return None


@app.route("/integrations/outlook/status")
@login_required
def outlook_status():
    from outlook.adapter import get_status
    db = get_db()
    cur = dict_cursor(db)
    return jsonify(get_status(cur, current_user_id()))


@app.route("/integrations/outlook/connect")
@login_required
def outlook_connect():
    blocked = _outlook_feature_check()
    if blocked:
        return blocked
    from outlook.adapter import OutlookError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        # login_hint: reconnecting one already-linked mailbox
        url = get_authorize_url(cur, db, current_user_id(), login_hint=request.args.get("login_hint"))
    except OutlookError as e:
        return jsonify({"error": str(e)}), 400
    return redirect(url)


@app.route("/integrations/outlook/connect_url")
@login_required
def outlook_connect_url():
    # JSON variant of /connect for Flutter -- see swiggy_connect_url.
    blocked = _outlook_feature_check()
    if blocked:
        return blocked
    from outlook.adapter import OutlookError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        url = get_authorize_url(cur, db, current_user_id(), client="app", login_hint=request.args.get("login_hint"))
    except OutlookError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"url": url})


def _mail_callback_response(provider: str, label: str, client: str, success: bool,
                            email: str | None = None, error: str | None = None):
    """End of a mailbox OAuth round trip (Outlook or Gmail). Web: land back
    inside the SPA as /app?<provider>=connected|error, which App.jsx toasts
    and strips -- never a dead-end page (/app's DefaultRedirect keeps the
    query string while picking the phone/desktop route). Flutter, which
    signed in through the system browser: a static page saying to go back."""
    if client == "web":
        from urllib.parse import urlencode
        params = ({provider: "connected", f"{provider}_email": email or ""} if success
                  else {provider: "error", f"{provider}_error": error or ""})
        return redirect("/app?" + urlencode(params))
    message = (f"Your {label} account is connected. You can close this window and go back to the app." if success
               else f"Couldn't connect your {label} account: {html.escape(error or '')}")
    return f"<html><body style='font-family:sans-serif;padding:32px;text-align:center;'>{message}</body></html>"


def _outlook_callback_response(client: str, success: bool, email: str | None = None, error: str | None = None):
    return _mail_callback_response("outlook", "Outlook", client, success, email, error)


@app.route("/integrations/outlook/callback")
def outlook_callback():
    # No @login_required -- the user is recovered from the single-use
    # pending-state row, same as swiggy_callback.
    blocked = _outlook_feature_check()
    if blocked:
        return blocked
    code, state = request.args.get("code"), request.args.get("state")
    from outlook.adapter import OutlookError, friendly_callback_error, handle_callback, pending_client
    db = get_db()
    cur = dict_cursor(db)
    client = pending_client(cur, state)
    if request.args.get("error") or not code or not state:
        message = friendly_callback_error(request.args.get("error"), request.args.get("error_description"))
        return _outlook_callback_response(client, False, error=message)
    try:
        linked = handle_callback(cur, db, code, state)
    except OutlookError as e:
        return _outlook_callback_response(client, False, error=str(e))
    except Exception as e:
        db.rollback()
        print(f"[outlook] callback failed: {e!r}")
        return _outlook_callback_response(client, False, error="Something went wrong linking your Outlook account.")
    return _outlook_callback_response(client, True, email=linked.get("email"))


@app.route("/integrations/outlook/disconnect", methods=["POST"])
@login_required
def outlook_disconnect():
    blocked = _outlook_feature_check()
    if blocked:
        return blocked
    from outlook.adapter import disconnect
    db = get_db()
    cur = dict_cursor(db)
    # account_id: one mailbox; omitted (older clients): all of them
    disconnect(cur, db, current_user_id(), _mail_account_id_arg())
    return jsonify({"ok": True})


def _mail_account_id_arg():
    raw = (request.get_json(silent=True) or {}).get("account_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Gmail (gmail/adapter.py) -- per-user Google OAuth link, same shape as the
# Outlook routes above; the mail access itself is the gmail_* agent tools
# (offered through mail_common). GMAIL_ENABLED off -> every route 404s
# except /status, which reports enabled=false.
# ---------------------------------------------------------------------------

def _gmail_feature_check():
    from gmail.adapter import is_enabled
    if not is_enabled():
        return jsonify({"error": "Gmail integration is not enabled."}), 404
    return None


@app.route("/integrations/gmail/status")
@login_required
def gmail_status():
    from gmail.adapter import get_status
    db = get_db()
    cur = dict_cursor(db)
    return jsonify(get_status(cur, current_user_id()))


@app.route("/integrations/gmail/connect")
@login_required
def gmail_connect():
    blocked = _gmail_feature_check()
    if blocked:
        return blocked
    from gmail.adapter import GmailError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        # login_hint: reconnecting one already-linked mailbox
        url = get_authorize_url(cur, db, current_user_id(), login_hint=request.args.get("login_hint"))
    except GmailError as e:
        return jsonify({"error": str(e)}), 400
    return redirect(url)


@app.route("/integrations/gmail/connect_url")
@login_required
def gmail_connect_url():
    # JSON variant of /connect for Flutter -- see swiggy_connect_url.
    blocked = _gmail_feature_check()
    if blocked:
        return blocked
    from gmail.adapter import GmailError, get_authorize_url
    db = get_db()
    cur = dict_cursor(db)
    try:
        url = get_authorize_url(cur, db, current_user_id(), client="app", login_hint=request.args.get("login_hint"))
    except GmailError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"url": url})


@app.route("/integrations/gmail/callback")
def gmail_callback():
    # No @login_required -- the user is recovered from the single-use
    # pending-state row, same as outlook_callback.
    blocked = _gmail_feature_check()
    if blocked:
        return blocked
    code, state = request.args.get("code"), request.args.get("state")
    from gmail.adapter import GmailError, friendly_callback_error, handle_callback, pending_client
    db = get_db()
    cur = dict_cursor(db)
    client = pending_client(cur, state)
    if request.args.get("error") or not code or not state:
        message = friendly_callback_error(request.args.get("error"), request.args.get("error_description"))
        return _mail_callback_response("gmail", "Gmail", client, False, error=message)
    try:
        linked = handle_callback(cur, db, code, state)
    except GmailError as e:
        return _mail_callback_response("gmail", "Gmail", client, False, error=str(e))
    except Exception as e:
        db.rollback()
        print(f"[gmail] callback failed: {e!r}")
        return _mail_callback_response("gmail", "Gmail", client, False, error="Something went wrong linking your Gmail account.")
    return _mail_callback_response("gmail", "Gmail", client, True, email=linked.get("email"))


@app.route("/integrations/gmail/disconnect", methods=["POST"])
@login_required
def gmail_disconnect():
    blocked = _gmail_feature_check()
    if blocked:
        return blocked
    from gmail.adapter import disconnect
    db = get_db()
    cur = dict_cursor(db)
    # account_id: one mailbox; omitted (older clients): all of them
    disconnect(cur, db, current_user_id(), _mail_account_id_arg())
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Object storage (Cloudflare R2) -- profile pictures + chat/DM attachments.
# See MEDIA_STORAGE_PLAN.md and storage.py. Gated behind R2_STORAGE_ENABLED,
# same convention as the Swiggy section above: when the flag is off (the
# default), every route below 404s via storage.storage_feature_check(), and
# /uploads/status (no gate of its own) just reports enabled=false so both
# clients know to hide upload affordances entirely rather than offering a
# button that 404s.
# ---------------------------------------------------------------------------

@app.route("/uploads/status")
@login_required
def uploads_status():
    import storage
    return jsonify({"enabled": storage.is_enabled()})


@app.route("/uploads/presign", methods=["POST"])
@login_required
def uploads_presign():
    import storage
    blocked = storage.storage_feature_check()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    purpose = data.get("purpose")
    content_type = data.get("content_type")
    if not purpose or not content_type:
        return jsonify({"error": "purpose and content_type are required"}), 400
    try:
        object_key, upload_url = storage.presign_upload(purpose, content_type, current_user_id())
    except storage.StorageError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"upload_url": upload_url, "object_key": object_key})


@app.route("/uploads/confirm", methods=["POST"])
@login_required
def uploads_confirm():
    import storage
    blocked = storage.storage_feature_check()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    object_key = data.get("object_key")
    purpose = data.get("purpose")
    if not object_key or not purpose:
        return jsonify({"error": "object_key and purpose are required"}), 400
    # An object_key not under this user's own prefix (profile-pictures/<id>/
    # or chat-media/*/<id>/) can't be confirmed -- prevents confirming (and
    # thus exposing the public URL of) an object presigned for someone else.
    if f"/{current_user_id()}/" not in object_key:
        return jsonify({"error": "object_key does not belong to this user"}), 403
    try:
        url = storage.confirm_upload(object_key, purpose)
    except storage.StorageError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Could not confirm upload: {e}"}), 400
    return jsonify({"ok": True, "public_url": url})


@app.route("/profile/picture", methods=["POST"])
@login_required
def update_profile_picture():
    import storage
    blocked = storage.storage_feature_check()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    object_key = data.get("object_key")
    if not object_key:
        return jsonify({"error": "object_key is required"}), 400
    user_id = current_user_id()
    if f"/{user_id}/" not in object_key:
        return jsonify({"error": "object_key does not belong to this user"}), 403
    try:
        url = storage.confirm_upload(object_key, "profile_picture")
    except storage.StorageError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Could not confirm upload: {e}"}), 400

    db = get_db()
    cur = dict_cursor(db)
    cur.execute("SELECT profile_picture_url FROM users WHERE id = %s", (user_id,))
    old_url = cur.fetchone()["profile_picture_url"]
    cur.execute("UPDATE users SET profile_picture_url = %s WHERE id = %s", (url, user_id))
    db.commit()
    old_key = storage.key_from_public_url(old_url)
    if old_key and old_key != object_key:
        storage.delete_object(old_key)
    return jsonify({"ok": True, "profile_picture_url": url})


@app.route("/<path:_any>")
def spa_fallback(_any):
    """React Router client-side paths (e.g. /insights, /calls, once those
    routes exist) have no Flask route of their own -- without this, a deep
    link, bookmark, or hard refresh on one of those 404s instead of loading
    the SPA shell and letting React Router resolve the path client-side.

    Registered last, after every real route in this file, so it never
    shadows one -- Werkzeug's own rule matching also naturally prefers a
    more specific route (a literal path segment, or Flask's built-in
    /static/<path:filename> handler) over this single root-level wildcard
    regardless of registration order, but placement is kept correct anyway
    rather than relying on that alone. Mirrors index() above exactly --
    same file, same fallback to render_template if the built bundle isn't
    present."""
    react_index = os.path.join(app.static_folder, "app", "index.html")
    if os.path.exists(react_index):
        return send_from_directory(os.path.join(app.static_folder, "app"), "index.html")
    return render_template("index.html")


verify_db_connection()

def _start_nudge_worker_safely():
    """The nudges/ module is optional and additive, same convention as
    emotional_intelligence -- an import failure here (missing dependency,
    schema not yet applied, etc.) must never prevent the main app from
    starting."""
    try:
        from nudges.nudge_engine import run_nudge_cycle, start_nudge_worker
        start_nudge_worker(push_notification, send_fcm_to_user)
        # Lets the dashboard's "start now" action on nudge_cycle trigger one
        # extra cycle immediately (force=True bypasses NUDGE_FEATURE_ENABLED
        # and the on-ice gate, same as a manual on-call trigger should).
        register_nudge_runner(lambda: run_nudge_cycle(push_notification, send_fcm_to_user, force=True))
    except Exception as e:
        print(f"[nudges] worker not started: {e!r}")


# Throughline Meet (meet/) -- swap personality cards by holding two phones
# together. Self-contained package, off unless MEET_ENABLED=true; a failure
# here must never stop the rest of the app from starting.
def _meet_suggest_personality(user_id):
    """Drafts the personality part of a Meet card -- up to 4 traits and a
    one-line "how I communicate" -- from what Throughline has learned about
    the user. Only ever shown in the card editor, for the user to keep, edit
    or discard; it's a stranger-facing card, so the prompt rules out
    anything private."""
    from meet.cards import TRAIT_OPTIONS
    cur = dict_cursor(get_db())
    persona = build_persona_context(get_user_persona(cur, user_id))
    try:
        from emotional_intelligence.ei_adapter import get_user_cognitive_context
        ei = get_user_cognitive_context(user_id, question="my personality, how I communicate, how I work with people")
    except Exception:
        ei = ""
    if not (persona or ei):
        return {}
    prompt = (
        "Draft the personality section of this person's introduction card -- shown to someone they have just met.\n"
        f"Pick up to 4 traits, preferably from: {', '.join(TRAIT_OPTIONS)}.\n"
        "Write 'style': one short first-person sentence on how they communicate or work with people "
        "(e.g. \"I think out loud and like getting straight to the point.\").\n"
        "Only use what the notes below support; if they don't support a trait, leave it out. NEVER mention health, "
        "relationships, family, money, religion, politics, named people or anything private.\n"
        'Reply with JSON only: {"traits": [...], "style": "..."}\n\n'
        f"{persona}\n\n{ei}"
    )
    text = call_llm([{"role": "user", "content": prompt}])
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    return json.loads(match.group(0)) if match else {}


def _public_base_url():
    """Where links in emails should point. PUBLIC_BASE_URL when set;
    otherwise this request's host, over https unless it's local."""
    base = os.getenv("PUBLIC_BASE_URL", "").strip() or request.host_url
    if base.startswith("http://") and not re.match(r"http://(localhost|127\.0\.0\.1|192\.168\.)", base):
        base = "https://" + base[len("http://"):]
    return base


# Features add (cur, user_id) callables here to run just before an account is deleted.
_account_delete_hooks = []

app.register_blueprint(legal.create_legal_blueprint(
    get_db=get_db, dict_cursor=dict_cursor, login_required=login_required, current_user_id=current_user_id,
    check_password_hash=check_password_hash, redis_client=redis_client, storage=storage_module,
    send_plain_email=send_plain_email, before_delete=_account_delete_hooks,
))

from password_reset import create_password_reset_blueprint
app.register_blueprint(create_password_reset_blueprint(
    secret_key=app.secret_key, get_db=get_db, dict_cursor=dict_cursor,
    generate_password_hash=generate_password_hash, send_plain_email=send_plain_email,
    public_base_url=_public_base_url,
))


try:
    from meet import create_meet_blueprint, is_enabled as _meet_enabled
    if _meet_enabled():
        app.register_blueprint(create_meet_blueprint(
            get_db=get_db, dict_cursor=dict_cursor, login_required=login_required,
            current_user_id=current_user_id, redis_client=redis_client,
            suggest_personality=_meet_suggest_personality,
        ))
        print("[meet] enabled")
except Exception as e:
    print(f"[meet] not registered: {e!r}")


# Pay memory (pay/) -- "You owe" from conversations and payee memory for the
# Pay screen. Self-contained; its tables live in their own pay schema.
try:
    from pay import create_pay_blueprint
    app.register_blueprint(create_pay_blueprint(
        get_db=get_db, dict_cursor=dict_cursor, login_required=login_required, current_user_id=current_user_id,
        call_llm=call_llm, normalize_payment_method=_normalize_payment_method, public_base_url=_public_base_url,
    ))
    print("[pay] enabled")
except Exception as e:
    print(f"[pay] not registered: {e!r}")


# Plans and pricing (billing/) -- /billing/plans, /billing/me, /pricing; edited from
# the ops dashboard (/admin/pricing). Limits enforced only with BILLING_ENFORCE=true.
try:
    from billing import create_billing_blueprint
    app.register_blueprint(create_billing_blueprint(
        get_db=get_db, dict_cursor=dict_cursor, login_required=login_required, current_user_id=current_user_id,
        redis_client=redis_client, legal_info=legal.legal_info,
        get_raw_connection=get_raw_connection, release_raw_connection=release_raw_connection,
    ))
    print("[billing] enabled")
except Exception as e:
    print(f"[billing] not registered: {e!r}")

# Throughline Corporate (corporate/) -- organisations, departments, teams,
# invitations. Self-contained, off unless CORPORATE_ENABLED=true.
try:
    from corporate import create_corporate_blueprint, is_enabled as _corporate_enabled
    from corporate import llm as _corp_llm
    import mail_common  # work email for Corporate (mail_linked / mail_handler below)
    if _corporate_enabled():
        app.register_blueprint(create_corporate_blueprint(
            get_db=get_db, dict_cursor=dict_cursor, login_required=login_required,
            current_user_id=current_user_id, send_plain_email=send_plain_email,
            public_base_url=_public_base_url, call_llm=_corp_llm.with_groq_fallback(call_llm), transcribe=transcribe_audio_bytes,
            push=send_fcm_to_user, spawn=_spawn_background, get_raw_connection=get_raw_connection,
            release_raw_connection=release_raw_connection, live=push_notification,
            mail_linked=lambda cur, uid: [p.PROVIDER for p, _ in mail_common._linked(cur, uid)],
        ))
        from corporate.orgs import hand_over as _corp_hand_over
        _account_delete_hooks.append(_corp_hand_over)
        from corporate.calls import make_hook as _corp_call_hook
        _call_ready_hooks.append(_corp_call_hook(get_raw_connection, release_raw_connection, dict_cursor,
                                                 _corp_llm.with_groq_fallback(call_llm)))
        # Background jobs run in the web process only -- not again in worker.py.
        if IS_WEB_ROLE and os.getenv("CORPORATE_JOBS", "true").strip().lower() != "false":
            from corporate import jobs as _corp_jobs
            _corp_jobs.start(get_raw_connection, release_raw_connection, dict_cursor, _corp_llm.background(call_llm),
                             push=send_fcm_to_user, spawn=_spawn_background,
                             # ops dashboard: each step is a job (pause / run now / history).
                             report=_ops_record_completed_run, paused=_ops_is_on_ice,
                             register_runner=_ops_register_runner, mail_handler=mail_common.get_tool_handler)
        print("[corporate] enabled")
except Exception as e:
    print(f"[corporate] not registered: {e!r}")


# Under a WSGI server (gunicorn etc.) this module is imported, not run as
# __main__ -- the dev-server startup block below never executes there, so
# the reminder-email worker needs its own start path here instead. Only
# safe with a single worker process; running multiple gunicorn workers
# would start one thread per worker and send duplicate reminder emails.
def _start_ops_monitoring():
    """Hands ops/ the objects this file owns; every check itself lives in
    ops/checks.py, and ops/probe.py's worker runs them."""
    def _costlens_stats():
        try:
            from costlens_agent import get_stats
            return get_stats()
        except Exception:
            return None

    ops_checks.install(
        redis_client=redis_client,
        notify_listener=_notify_listener_state,
        rq_queues=[call_queue],
        costlens_stats=_costlens_stats,
        gauges={"live_transcription_sessions": _live_listen_sessions.snapshot},
    )
    ops_remediations.install(rq_queues=[call_queue],
                             email=(send_email_record, get_raw_connection, release_raw_connection, dict_cursor))
    ops_notify.register_push(send_fcm_to_user)
    threading.Thread(target=ops_probe_worker, daemon=True).start()


if __name__ != "__main__" and IS_WEB_ROLE:
    threading.Thread(target=email_reminder_worker, daemon=True).start()
    threading.Thread(target=call_ring_timeout_worker, daemon=True).start()
    threading.Thread(target=ops_alert_worker, daemon=True).start()
    threading.Thread(target=custom_job_scheduler, daemon=True).start()
    _start_ops_monitoring()
    _start_nudge_worker_safely()

if __name__ == "__main__":
    # Mic access (getUserMedia) only works over "secure contexts" -- https,
    # or localhost. Testing from other devices on your LAN needs https even
    # with a self-signed cert; set USE_HTTPS=true in .env to turn it on.
    # Each device will need to click through one browser warning the first
    # time (the cert isn't from a trusted authority, but that's fine for
    # local testing -- the browser still treats it as a secure context).
    use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
    ssl_context = "adhoc" if use_https else None
    port = int(os.getenv("PORT", "5000"))

    # debug=True runs Flask's reloader, which re-executes this module in a
    # child process -- WERKZEUG_RUN_MAIN is only set in that actual running
    # child, so checking it avoids starting two copies of the email worker.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" and IS_WEB_ROLE:
        threading.Thread(target=email_reminder_worker, daemon=True).start()
        threading.Thread(target=call_ring_timeout_worker, daemon=True).start()
        threading.Thread(target=ops_alert_worker, daemon=True).start()
        threading.Thread(target=custom_job_scheduler, daemon=True).start()
        _start_ops_monitoring()
        _start_nudge_worker_safely()

    app.run(host="0.0.0.0", port=port, debug=True, threaded=True, ssl_context=ssl_context)
