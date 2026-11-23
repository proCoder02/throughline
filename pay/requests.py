"""Pay-me links: the user asks someone for money with a link that opens the
payer's own UPI app with the amount filled in.

Throughline only shows a page with a standard upi://pay link (the same
thing a printed UPI QR holds). The payer's UPI app and bank move the money;
nothing passes through Throughline, and the payer needs no account."""
from __future__ import annotations

import re
import secrets
from urllib.parse import quote

MAX_PER_DAY = 30  # links one user can create in 24 hours (spam guard)
EXPIRES_DAYS = 30

# Link previews (WhatsApp, Telegram, ...) fetch the page too; they aren't
# the payer opening it.
BOT_UA = re.compile(r"bot|crawler|spider|preview|WhatsApp|facebookexternalhit|TelegramBot|Slackbot|Twitterbot|Discordbot|curl",
                    re.I)

APPS = (  # same schemes as the phone app's upi_apps.dart
    ("Google Pay", "tez://upi/pay"),
    ("PhonePe", "phonepe://pay"),
    ("Paytm", "paytmmp://pay"),
)


def _enc(v: str) -> str:
    return quote(str(v), safe="@")


def upi_query(vpa: str, name: str, amount, note: str | None) -> str:
    q = [f"pa={_enc(vpa)}", f"pn={_enc(name)}", f"am={float(amount):.2f}", "cu=INR"]
    if note:
        q.append(f"tn={_enc(note[:50])}")
    return "&".join(q)


def inr(amount) -> str:
    """1250 -> ₹1,250; 150000 -> ₹1,50,000 (Indian grouping); 99.5 -> ₹99.50."""
    paise = round(float(amount) * 100)
    whole, frac = divmod(paise, 100)
    s = str(whole)
    if len(s) > 3:
        s = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", s[:-3]) + "," + s[-3:]
    return "₹" + s + (f".{frac:02d}" if frac else "")


# --- the user's own UPI ID

def get_profile(cur, user_id):
    cur.execute("SELECT vpa, name FROM pay.profile WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    if row:
        return {"vpa": row["vpa"], "name": row["name"]}
    cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    u = cur.fetchone()
    return {"vpa": None, "name": u["username"] if u else None}


def set_profile(cur, user_id, vpa: str, name: str):
    cur.execute(
        "INSERT INTO pay.profile (user_id, vpa, name) VALUES (%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET vpa = EXCLUDED.vpa, name = EXCLUDED.name, updated_at = now()",
        (user_id, vpa.lower(), name),
    )


# --- requests

def _status(row) -> str:
    if row["status"] == "open" and row.get("expired"):
        return "expired"
    return row["status"]


def _public(row, base_url: str) -> dict:
    url = f"{base_url.rstrip('/')}/p/{row['token']}"
    hello = f"Hi {row['to_name']}, " if row.get("to_name") else ""
    what = f" for {row['note']}" if row.get("note") else ""
    return {
        "id": row["id"],
        "amount": float(row["amount"]),
        "note": row["note"],
        "to_name": row["to_name"],
        "status": _status(row),
        "opens": row["opens"],
        "first_opened_at": row["first_opened_at"].isoformat() if row.get("first_opened_at") else None,
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "closed_at": row["closed_at"].isoformat() if row.get("closed_at") else None,
        "url": url,
        "share_text": f"{hello}please pay {inr(row['amount'])}{what}. Tap to pay with your UPI app: {url}",
    }


_COLS = ("id, token, vpa, name, amount, note, to_name, status, opens, first_opened_at, created_at, closed_at, "
         "(expires_at < now()) AS expired")


def created_today(cur, user_id) -> int:
    cur.execute("SELECT count(*) AS n FROM pay.requests WHERE user_id = %s AND created_at > now() - INTERVAL '1 day'",
                (user_id,))
    return cur.fetchone()["n"]


def create(cur, user_id, profile, amount, note, to_name, base_url):
    token = secrets.token_urlsafe(9)  # 12 characters, unguessable
    cur.execute(
        f"INSERT INTO pay.requests (token, user_id, vpa, name, amount, note, to_name, expires_at) "
        f"VALUES (%s,%s,%s,%s,%s,%s,%s, now() + INTERVAL '{EXPIRES_DAYS} days') RETURNING {_COLS}",
        (token, user_id, profile["vpa"], profile["name"], float(amount), note, to_name),
    )
    return _public(cur.fetchone(), base_url)


def list_for(cur, user_id, base_url, limit=30):
    cur.execute(f"SELECT {_COLS} FROM pay.requests WHERE user_id = %s ORDER BY (status = 'open') DESC, created_at DESC "
                f"LIMIT %s", (user_id, limit))
    return [_public(r, base_url) for r in cur.fetchall()]


def close(cur, user_id, req_id, status) -> bool:
    cur.execute("UPDATE pay.requests SET status = %s, closed_at = now() WHERE id = %s AND user_id = %s AND status = 'open'",
                (status, req_id, user_id))
    if cur.rowcount:
        return True
    cur.execute("SELECT 1 FROM pay.requests WHERE id = %s AND user_id = %s", (req_id, user_id))
    return cur.fetchone() is not None  # already closed: fine, nothing to do


def for_page(cur, token: str, viewer_id, user_agent: str):
    """The public page's data, counting the open when it's the payer (not
    the requester themself, not a link-preview bot)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,32}", token or ""):
        return None
    cur.execute(f"SELECT user_id, {_COLS} FROM pay.requests WHERE token = %s", (token,))
    row = cur.fetchone()
    if not row:
        return None
    mine = viewer_id is not None and viewer_id == row["user_id"]
    status = _status(row)
    if status == "open" and not mine and not BOT_UA.search(user_agent or ""):
        cur.execute("UPDATE pay.requests SET opens = opens + 1, first_opened_at = COALESCE(first_opened_at, now()) "
                    "WHERE id = %s", (row["id"],))
    query = upi_query(row["vpa"], row["name"], row["amount"], row["note"])
    return {
        "mine": mine,
        "status": status,
        "name": row["name"],
        "vpa": row["vpa"],
        "amount": float(row["amount"]),
        "amount_text": inr(row["amount"]),
        "note": row["note"],
        "to_name": row["to_name"],
        "upi_link": f"upi://pay?{query}",
        "apps": [{"name": n, "href": f"{s}?{query}"} for n, s in APPS],
    }
