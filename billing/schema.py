"""Tables for plans and pricing, in their own billing schema (like pay.* and
corp.*). Created on first use; the plan catalogue is seeded once from the
pricing strategy doc and edited from the ops dashboard afterwards.

Prices are versioned (plan_versions): publishing a new price makes it the one
new subscribers get, and existing subscriptions keep pointing at the version
they bought. Limits (plan_limits) belong to the plan, not a version, so an
edit applies to everyone on that plan straight away."""
from __future__ import annotations

import threading

DDL = """
CREATE SCHEMA IF NOT EXISTS billing;

CREATE TABLE IF NOT EXISTS billing.plans (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    audience TEXT NOT NULL CHECK (audience IN ('b2c', 'b2b')),
    tagline TEXT NOT NULL DEFAULT '',
    per_seat BOOLEAN NOT NULL DEFAULT false,
    custom_quote BOOLEAN NOT NULL DEFAULT false,
    sort INTEGER NOT NULL DEFAULT 0,
    active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Prices in paise. One 'current' version per plan (what new subscribers get);
-- 'old' versions stay for the subscriptions bought on them.
CREATE TABLE IF NOT EXISTS billing.plan_versions (
    id SERIAL PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES billing.plans (id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    price_month_paise INTEGER NOT NULL CHECK (price_month_paise >= 0),
    price_year_paise INTEGER CHECK (price_year_paise >= 0),
    gst_inclusive BOOLEAN NOT NULL DEFAULT true,
    status TEXT NOT NULL DEFAULT 'current' CHECK (status IN ('current', 'old')),
    note TEXT NOT NULL DEFAULT '',
    provider_refs JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (plan_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS plan_versions_one_current
    ON billing.plan_versions (plan_id) WHERE status = 'current';

-- value: -1 = unlimited; a missing row = not part of this plan.
CREATE TABLE IF NOT EXISTS billing.plan_limits (
    plan_id INTEGER NOT NULL REFERENCES billing.plans (id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value NUMERIC(12,2) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (plan_id, key)
);

-- Who is on a paid plan. No active row = Free. provider 'manual' = granted
-- from the dashboard (pilots, founding users, invoiced customers).
CREATE TABLE IF NOT EXISTS billing.subscriptions (
    id SERIAL PRIMARY KEY,
    owner_type TEXT NOT NULL CHECK (owner_type IN ('user', 'org')),
    owner_id INTEGER NOT NULL,
    plan_version_id INTEGER NOT NULL REFERENCES billing.plan_versions (id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'grace', 'cancelled')),
    seats INTEGER,
    period_start TIMESTAMPTZ NOT NULL DEFAULT now(),
    period_end TIMESTAMPTZ,
    provider TEXT NOT NULL DEFAULT 'manual',
    provider_ref TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS subscriptions_owner ON billing.subscriptions (owner_type, owner_id, status);

-- One limit changed for one person or org, e.g. extra hours for a pilot.
CREATE TABLE IF NOT EXISTS billing.overrides (
    id SERIAL PRIMARY KEY,
    owner_type TEXT NOT NULL CHECK (owner_type IN ('user', 'org')),
    owner_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value NUMERIC(12,2) NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    expires_at TIMESTAMPTZ,
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS overrides_owner ON billing.overrides (owner_type, owner_id);

-- Measured usage and its cost (billing/meter.py). kind: stt_seconds,
-- live_seconds, call_minutes, llm_tokens. cost_paise: estimate, billing/costs.py.
CREATE TABLE IF NOT EXISTS billing.usage_events (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER,
    org_id INTEGER,
    kind TEXT NOT NULL,
    qty NUMERIC(14,3) NOT NULL,
    provider TEXT,
    cost_paise NUMERIC(12,3),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS usage_events_user ON billing.usage_events (user_id, kind, created_at);
ALTER TABLE billing.usage_events ADD COLUMN IF NOT EXISTS detail JSONB;
CREATE INDEX IF NOT EXISTS usage_events_time ON billing.usage_events (created_at);

-- Moving existing subscribers to a new price, with notice. Not used yet.
CREATE TABLE IF NOT EXISTS billing.price_migrations (
    id SERIAL PRIMARY KEY,
    from_version_id INTEGER NOT NULL REFERENCES billing.plan_versions (id),
    to_version_id INTEGER NOT NULL REFERENCES billing.plan_versions (id),
    notice_sent_at TIMESTAMPTZ,
    switch_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'planned',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS billing.audit_log (
    id BIGSERIAL PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    before JSONB,
    after JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# What a limit means, in the order screens show them.
LIMIT_KEYS = [
    ("asks_per_day", "AI asks a day", "asks"),
    ("record_hours_month", "Recording hours a month", "hours"),
    ("live_hours_month", "Live Listen hours a month", "hours"),
    ("call_minutes_month", "Call minutes a month", "minutes"),
    ("pooled_hours_per_seat", "Pooled recording hours per seat", "hours"),
    ("min_seats", "Minimum seats", "seats"),
]
LIMIT_KEY_NAMES = {k for k, _, _ in LIMIT_KEYS}

# From "Throughline pricing strategy" (Dec 2026). Prices in rupees.
# (code, name, audience, tagline, per_seat, custom_quote, month, year, gst_inclusive, limits)
SEED = [
    ("free", "Free", "b2c", "Try it, and pay with Throughline free forever", False, False, 0, 0, True,
     {"asks_per_day": 3, "record_hours_month": 1, "live_hours_month": 0, "call_minutes_month": 60}),
    ("plus", "Plus", "b2c", "For everyday personal use", False, False, 249, 1999, True,
     {"asks_per_day": 30, "record_hours_month": 15, "live_hours_month": 2, "call_minutes_month": -1}),
    ("pro", "Pro", "b2c", "For heavy recorders and power users", False, False, 499, 4499, True,
     {"asks_per_day": 100, "record_hours_month": 40, "live_hours_month": 5, "call_minutes_month": -1}),
    ("team", "Team", "b2b", "For teams of 5 or more", True, False, 499, 4788, False,
     {"asks_per_day": 100, "pooled_hours_per_seat": 20, "live_hours_month": 2, "call_minutes_month": -1, "min_seats": 5}),
    ("business", "Business", "b2b", "For whole departments", True, False, 949, 9588, False,
     {"asks_per_day": 200, "pooled_hours_per_seat": 50, "live_hours_month": 5, "call_minutes_month": -1, "min_seats": 5}),
    ("enterprise", "Enterprise", "b2b", "Custom terms, from ₹1,500 a seat", True, True, 1500, None, False,
     {"asks_per_day": -1, "pooled_hours_per_seat": -1, "live_hours_month": -1, "call_minutes_month": -1, "min_seats": 50}),
]

_ready = False
_lock = threading.Lock()


def _seed(cur) -> None:
    cur.execute("SELECT count(*) AS n FROM billing.plans")
    row = cur.fetchone()
    n = row["n"] if isinstance(row, dict) else row[0]
    if n:
        return
    for sort, (code, name, aud, tag, seat, quote, month, year, gst, limits) in enumerate(SEED):
        cur.execute(
            "INSERT INTO billing.plans (code, name, audience, tagline, per_seat, custom_quote, sort) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id", (code, name, aud, tag, seat, quote, sort))
        r = cur.fetchone()
        pid = r["id"] if isinstance(r, dict) else r[0]
        cur.execute(
            "INSERT INTO billing.plan_versions (plan_id, version, price_month_paise, price_year_paise, gst_inclusive, "
            "status, note, created_by) VALUES (%s,1,%s,%s,%s,'current','Launch price','seed')",
            (pid, month * 100, None if year is None else year * 100, gst))
        for key, value in limits.items():
            cur.execute("INSERT INTO billing.plan_limits (plan_id, key, value) VALUES (%s,%s,%s)", (pid, key, value))
    cur.execute("INSERT INTO billing.audit_log (actor, action, target) VALUES ('seed', 'seed', 'catalogue')")


def ensure(cur, conn) -> None:
    global _ready
    if _ready:
        return
    with _lock:
        if _ready:
            return
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('billing.schema'))")
        cur.execute(DDL)
        _seed(cur)
        conn.commit()
        _ready = True
