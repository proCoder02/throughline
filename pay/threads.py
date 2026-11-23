"""Payment threads: one thread per person or shop the user pays, built from
every payment Throughline knows about -- the ones made through Pay (keyed
by UPI ID) and the ones saved from receipts of other UPI apps (keyed by
the payee's name, merged into the UPI thread when the names match).

Each thread works out its rhythm (daily, weekly, monthly...), when the next
payment is due, the usual amount, and a few plain insights. All arithmetic
-- no AI -- so it's instant, free and the same every time."""
from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))  # India has no DST
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
LOOKBACK_DAYS = 400


def _norm(name: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split())


def inr(v: float) -> str:
    from .requests import inr as _inr
    return _inr(v)


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _day(d: date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def _add_month(d: date, day_of_month: int) -> date:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    for dd in (day_of_month, 30, 29, 28):
        try:
            return date(y, m, dd)
        except ValueError:
            continue
    return date(y, m, 28)


# --- loading and grouping

def _load(cur, user_id):
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    cur.execute(
        "SELECT id, amount, payee, category, payment_method, item, created_at FROM transactions "
        "WHERE user_id = %s AND created_at >= %s ORDER BY created_at",
        (user_id, since),
    )
    txns = cur.fetchall()
    cur.execute("SELECT transaction_id, vpa, payee_name FROM pay.payments WHERE user_id = %s AND transaction_id IS NOT NULL",
                (user_id,))
    by_txn = {r["transaction_id"]: r for r in cur.fetchall()}
    cur.execute("SELECT lower(vpa) AS vpa, label FROM pay.payees WHERE user_id = %s", (user_id,))
    labels = {r["vpa"]: r["label"] for r in cur.fetchall() if r["label"]}
    return txns, by_txn, labels


def _group(txns, by_txn, labels):
    """{key: {"vpa", "names": Counter, "rows": [...]}} -- key is "vpa:<id>"
    for UPI-known payees, "name:<normalised name>" otherwise."""
    threads: dict = {}
    name_to_vpa: dict = {}
    # First pass: payments made through Pay know their UPI ID.
    for t in txns:
        p = by_txn.get(t["id"])
        if not p:
            continue
        vpa = p["vpa"].lower()
        th = threads.setdefault(f"vpa:{vpa}", {"vpa": vpa, "names": Counter(), "rows": []})
        for n in (t["payee"], p["payee_name"], labels.get(vpa)):
            if _norm(n):
                name_to_vpa.setdefault(_norm(n), vpa)
                if n != labels.get(vpa):
                    th["names"][n] += 1
        th["rows"].append((t, True))
    for vpa, label in labels.items():
        name_to_vpa.setdefault(_norm(label), vpa)
    # Second pass: receipts and manual entries, by name.
    for t in txns:
        if t["id"] in by_txn:
            continue
        n = _norm(t["payee"])
        if not n:
            continue
        vpa = name_to_vpa.get(n)
        key = f"vpa:{vpa}" if vpa else f"name:{n}"
        th = threads.setdefault(key, {"vpa": vpa, "names": Counter(), "rows": []})
        th["names"][t["payee"]] += 1
        th["rows"].append((t, False))
    for key, th in threads.items():
        th["label"] = labels.get(th["vpa"]) if th["vpa"] else None
        th["rows"].sort(key=lambda r: r[0]["created_at"])
    return threads


# --- analysis

def _rhythm(days: list[date]):
    """(kind, interval_days, detail) or (None, None, None) when there's no
    steady pattern. `days` are distinct payment dates, oldest first."""
    if len(days) < 3:
        return None, None, None
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    recent = gaps[-8:]
    med = statistics.median(recent)
    steady = sum(1 for g in recent if abs(g - med) <= max(1, 0.4 * med)) / len(recent)
    if steady < 0.6:
        return None, None, None
    if med <= 1.5:
        return "daily", 1, None
    if med <= 3.5:
        return "few_days", round(med), None
    if 5.5 <= med <= 8.5:
        wd = Counter(d.weekday() for d in days[-6:]).most_common(1)[0]
        return "weekly", 7, (wd[0] if wd[1] >= max(2, 0.6 * min(6, len(days))) else None)
    if 12 <= med <= 16:
        return "fortnightly", 14, None
    if 25 <= med <= 35:
        return "monthly", 30, round(statistics.median(d.day for d in days[-6:]))
    return None, None, None


def _rhythm_label(kind, interval, detail) -> str | None:
    if kind == "daily":
        return "Almost every day"
    if kind == "few_days":
        return f"Every {interval} days or so"
    if kind == "weekly":
        return f"Weekly, usually {WEEKDAYS[detail]}" if detail is not None else "About once a week"
    if kind == "fortnightly":
        return "Every two weeks"
    if kind == "monthly":
        return f"Monthly, around the {_ordinal(detail)}"
    return None


def _usual(amounts: list[float]) -> float | None:
    last = amounts[-6:]
    if not last:
        return None
    top, n = Counter(last).most_common(1)[0]
    return top if n >= 2 else round(statistics.median(last), 2)


def _analyse(key, th, today: date) -> dict:
    rows = th["rows"]
    pays = [(t["created_at"].astimezone(IST), float(t["amount"]), t, via) for t, via in rows]
    days = sorted({p[0].date() for p in pays})
    amounts = [p[1] for p in pays]
    kind, interval, detail = _rhythm(days)
    last_at, last_amount, last_t, _ = pays[-1]
    usual = _usual(amounts)

    next_due = None
    if kind in ("weekly", "fortnightly"):
        next_due = days[-1] + timedelta(days=interval)
        if kind == "weekly" and detail is not None:  # land on their usual weekday
            while next_due.weekday() != detail:
                next_due += timedelta(days=1)
    elif kind == "monthly":
        next_due = _add_month(days[-1], detail)
    due_in = (next_due - today).days if next_due else None
    status = None
    if due_in is not None:
        status = "overdue" if due_in < -1 else "due" if due_in <= 3 else "upcoming"

    month_start = today.replace(day=1)
    prev_start = (month_start - timedelta(days=1)).replace(day=1)
    try:
        prev_same_point = prev_start.replace(day=today.day)
    except ValueError:
        prev_same_point = month_start - timedelta(days=1)
    this_month = sum(a for at, a, *_ in pays if at.date() >= month_start)
    last_month_to_point = sum(a for at, a, *_ in pays if prev_start <= at.date() <= prev_same_point)
    year_start = today.replace(month=1, day=1)
    this_year = sum(a for at, a, *_ in pays if at.date() >= year_start)
    n_year = sum(1 for at, *_ in pays if at.date() >= year_start)
    n_month = sum(1 for at, *_ in pays if at.date() >= month_start)

    names = th["names"]
    name = th["label"] or (names.most_common(1)[0][0] if names else None) or th["vpa"] or "Unknown"
    cats = Counter(t["category"] for t, _ in rows if t.get("category"))

    insights = []
    if status == "overdue":
        insights.append(f"You usually pay by {_day(next_due)}. That was {-due_in} days ago.")
    elif status == "due":
        when = "today" if due_in == 0 else "tomorrow" if due_in == 1 else f"in {due_in} days" if due_in > 0 else "yesterday"
        insights.append(f"Due around {_day(next_due)}, {when}.")
    elif status == "upcoming":
        insights.append(f"Next one around {_day(next_due)}.")
    if kind in ("daily", "few_days"):
        if n_month:
            insights.append(f"{inr(this_month)} this month so far, about {inr(this_month / n_month)} each time.")
        if last_month_to_point > 0 and this_month > 0:
            change = (this_month - last_month_to_point) / last_month_to_point * 100
            if abs(change) >= 10:
                insights.append(f"{abs(round(change))}% {'more' if change > 0 else 'less'} than at this point last month.")
    elif n_year >= 2:
        insights.append(f"{inr(this_year)} this year across {n_year} payments.")
    if usual and len(amounts) >= 3 and abs(last_amount - usual) / usual >= 0.15:
        more = last_amount > usual
        insights.append(f"The last payment, {inr(last_amount)}, was {abs(round((last_amount - usual) / usual * 100))}% "
                        f"{'more' if more else 'less'} than your usual {inr(usual)}.")

    return {
        "key": key,
        "vpa": th["vpa"],
        "name": name,
        "label": th["label"],
        "category": cats.most_common(1)[0][0] if cats else None,
        "count": len(pays),
        "last": {"amount": last_amount, "at": last_at.isoformat(), "note": last_t.get("item"),
                 "app": last_t.get("payment_method")},
        "usual_amount": usual,
        "rhythm": {"kind": kind, "label": _rhythm_label(kind, interval, detail)} if kind else None,
        "next_due": next_due.isoformat() if next_due else None,
        "due_in_days": due_in,
        "status": status,
        "month_total": round(this_month, 2),
        "year_total": round(this_year, 2),
        "insights": insights,
        "_pays": pays,
    }


def _priority(t) -> tuple:
    order = {"overdue": 0, "due": 1}.get(t["status"], 2)
    return (order, t["due_in_days"] if order < 2 else 0, -datetime.fromisoformat(t["last"]["at"]).timestamp())


def list_threads(cur, user_id, today: date | None = None, limit: int = 40) -> dict:
    today = today or datetime.now(IST).date()
    txns, by_txn, labels = _load(cur, user_id)
    threads = [_analyse(k, th, today) for k, th in _group(txns, by_txn, labels).items()]
    threads.sort(key=_priority)
    month_start = today.replace(day=1)
    month_total = sum(float(t["amount"]) for t in txns if t["created_at"].astimezone(IST).date() >= month_start)
    out = []
    for t in threads[:limit]:
        t = dict(t)
        t.pop("_pays")
        t["insight"] = t["insights"][0] if t["insights"] else None
        out.append(t)
    return {"threads": out, "month_total": round(month_total, 2),
            "due_count": sum(1 for t in threads if t["status"] in ("overdue", "due"))}


def get_thread(cur, user_id, key: str, today: date | None = None) -> dict | None:
    today = today or datetime.now(IST).date()
    txns, by_txn, labels = _load(cur, user_id)
    th = _group(txns, by_txn, labels).get(key)
    if not th:
        return None
    t = _analyse(key, th, today)
    pays = t.pop("_pays")
    months = defaultdict(float)
    for at, a, *_ in pays:
        months[(at.year, at.month)] += a
    series = []
    y, m = today.year, today.month
    for _ in range(6):
        series.append({"month": f"{y}-{m:02d}", "label": date(y, m, 1).strftime("%b"), "total": round(months.get((y, m), 0), 2)})
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    t["months"] = list(reversed(series))
    t["payments"] = [
        {"amount": a, "at": at.isoformat(), "note": row.get("item"), "app": row.get("payment_method"),
         "via_pay": via}
        for at, a, row, via in reversed(pays[-60:])
    ]
    return t
