"""The usage meter: one row in billing.usage_events each time a paid service
is used (speech to text, live Listen, AI models, calls), with what it cost.

Never slows down or breaks the thing being measured: record() only appends
to an in-memory buffer; a background thread writes the buffer every
FLUSH_SECONDS. If the database is unreachable the rows are kept (up to
MAX_BUFFER) and written later; past that the oldest are dropped.

Who it's for, in order: the user_id passed in > acting_as() around a
background job > the signed-in user of the current request > nobody
(recorded with no user, still counted in the totals).

    from billing import meter
    meter.stt("groq", seconds=93.4)
    with meter.acting_as(user_id):      # in a background job
        transcribe(...)
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import threading
import time

from . import costs

FLUSH_SECONDS = 10
MAX_BUFFER = 5000

_actor = contextvars.ContextVar("billing_actor", default=None)
_buffer: list = []
_lock = threading.Lock()
_flusher = None
_get_conn = None
_release_conn = None
_request_user = None
dropped = 0


def configure(*, get_conn, release_conn, request_user=None) -> None:
    """get_conn/release_conn: a pooled connection outside any request.
    request_user: returns the signed-in user id, or None (must not raise
    outside a request)."""
    global _get_conn, _release_conn, _request_user
    _get_conn, _release_conn, _request_user = get_conn, release_conn, request_user


@contextlib.contextmanager
def acting_as(user_id, org_id=None):
    token = _actor.set((user_id, org_id))
    try:
        yield
    finally:
        _actor.reset(token)


def _who(user_id, org_id):
    if user_id is not None:
        return user_id, org_id
    ctx = _actor.get()
    if ctx is not None:
        return ctx[0], org_id if org_id is not None else ctx[1]
    if _request_user is not None:
        try:
            return _request_user(), org_id
        except Exception:  # noqa: BLE001 -- outside a request
            pass
    return None, org_id


def record(kind, qty, *, provider=None, cost_paise=None, user_id=None, org_id=None, detail=None) -> None:
    global dropped
    if qty is None or qty <= 0:
        return
    uid, oid = _who(user_id, org_id)
    row = (uid, oid, kind, float(qty), provider, cost_paise, json.dumps(detail) if detail else None, time.time())
    with _lock:
        _buffer.append(row)
        if len(_buffer) > MAX_BUFFER:
            n = len(_buffer) - MAX_BUFFER
            del _buffer[:n]
            dropped += n
    _ensure_flusher()


# ---- what the app calls -----------------------------------------------------

def stt(provider, seconds, *, estimated=False, user_id=None, org_id=None) -> None:
    record("stt_seconds", round(seconds, 2), provider=provider, cost_paise=costs.stt(provider, seconds),
           user_id=user_id, org_id=org_id, detail={"estimated": True} if estimated else None)


def live(provider, seconds, *, user_id=None) -> None:
    record("live_seconds", round(seconds, 2), provider=provider, cost_paise=costs.live(provider, seconds), user_id=user_id)


def call(provider, minutes, *, user_id=None) -> None:
    record("call_minutes", round(minutes, 2), provider=provider, cost_paise=costs.call(provider, minutes), user_id=user_id)


def llm(provider, job, model, usage) -> None:
    """usage: the OpenAI-style "usage" block of a model response."""
    usage = usage or {}
    t_in = int(usage.get("prompt_tokens") or 0)
    t_out = int(usage.get("completion_tokens") or 0)
    if not (t_in or t_out):
        return
    record("llm_tokens", t_in + t_out, provider=provider, cost_paise=costs.llm(provider, model, t_in, t_out),
           detail={"job": job, "model": model, "in": t_in, "out": t_out})


# ---- writing ------------------------------------------------------------------

def flush() -> int:
    """Writes what's buffered. Returns rows written (0 if the DB is down;
    the rows stay buffered for the next try)."""
    if _get_conn is None:
        return 0
    with _lock:
        rows = list(_buffer)
        _buffer.clear()
    if not rows:
        return 0
    conn = None
    try:
        conn = _get_conn()
        cur = conn.cursor()
        from psycopg2.extras import execute_values
        execute_values(
            cur,
            "INSERT INTO billing.usage_events (user_id, org_id, kind, qty, provider, cost_paise, detail, created_at) VALUES %s",
            rows, template="(%s,%s,%s,%s,%s,%s,%s::jsonb,to_timestamp(%s))")
        conn.commit()
        return len(rows)
    except Exception as e:  # noqa: BLE001
        print(f"[billing.meter] write failed, will retry ({e!r})")
        try:
            if conn is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        with _lock:
            _buffer[:0] = rows
        return 0
    finally:
        if conn is not None:
            try:
                _release_conn(conn)
            except Exception:  # noqa: BLE001
                pass


def _loop():
    while True:
        time.sleep(FLUSH_SECONDS)
        flush()


def _ensure_flusher() -> None:
    global _flusher
    if _flusher is not None or _get_conn is None:
        return
    with _lock:
        if _flusher is None:
            _flusher = threading.Thread(target=_loop, name="billing-meter", daemon=True)
            _flusher.start()


atexit.register(flush)  # a normal shutdown writes what's left


def pending() -> int:
    with _lock:
        return len(_buffer)
