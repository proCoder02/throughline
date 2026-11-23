"""Tables for Pay memory, in their own schema (like corp.*) so the shared
transactions/tasks tables are never altered. Created on first use."""
from __future__ import annotations

import threading

DDL = """
CREATE SCHEMA IF NOT EXISTS pay;

-- One row per payment made from the Pay screen: the UPI ID is what lets
-- Throughline remember a payee (transactions only keeps a display name).
CREATE TABLE IF NOT EXISTS pay.payments (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    vpa TEXT NOT NULL,
    payee_name TEXT,
    amount NUMERIC(12,2) NOT NULL,
    note TEXT,
    app TEXT,
    transaction_id INTEGER,
    task_id INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payments_user_vpa ON pay.payments (user_id, lower(vpa), created_at DESC);

-- The user's own name for a payee ("Ramesh (milk)").
CREATE TABLE IF NOT EXISTS pay.payees (
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    vpa TEXT NOT NULL,
    label TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, vpa)
);

-- Whether an open task is money the user has to pay, decided once per task
-- (by the AI) and kept, so "You owe" never re-asks about the same task.
CREATE TABLE IF NOT EXISTS pay.task_money (
    task_id INTEGER PRIMARY KEY REFERENCES tasks (id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    is_payment BOOLEAN NOT NULL,
    amount NUMERIC(12,2),
    person TEXT,
    reason TEXT,
    dismissed BOOLEAN NOT NULL DEFAULT FALSE,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The user's own UPI ID and the name shown on their pay-me links.
CREATE TABLE IF NOT EXISTS pay.profile (
    user_id INTEGER PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    vpa TEXT NOT NULL,
    name TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Pay-me links: "Amit asked you for 500 for the tickets" at /p/<token>.
-- The page only opens the payer's UPI app; money never passes through here.
CREATE TABLE IF NOT EXISTS pay.requests (
    id SERIAL PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    vpa TEXT NOT NULL,
    name TEXT NOT NULL,
    amount NUMERIC(12,2) NOT NULL,
    note TEXT,
    to_name TEXT,
    status TEXT NOT NULL DEFAULT 'open',   -- open | received | cancelled
    opens INTEGER NOT NULL DEFAULT 0,
    first_opened_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + INTERVAL '30 days'
);
CREATE INDEX IF NOT EXISTS requests_user ON pay.requests (user_id, created_at DESC);
"""

_lock = threading.Lock()
_ensured = False


def ensure(cur, conn) -> None:
    global _ensured
    if _ensured:
        return
    with _lock:
        if _ensured:
            return
        cur.execute(DDL)
        conn.commit()
        _ensured = True
