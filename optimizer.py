"""Odds, value and bankroll maths for CompScout.

Terms used throughout
    sold      tickets sold so far            total   the ticket cap
    others    tickets expected to be held by OTHER people when the draw happens
    value     what the prize is realistically worth to you, in pounds
    ev_ratio  expected return per £1 spent (1.00 = break even, 0.60 = lose 40p)

In a guaranteed draw the winner is picked from tickets actually sold, so an
undersold draw genuinely improves every ticket's chance. The odds that matter
are those at the moment of the draw, not when you buy, which is why each draw
gets a projected final figure as well as a live one.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import database as db
import finder
import instants

UK = ZoneInfo("Europe/London")
# Starting assumptions, not measurements of finished draws. They are read off one snapshot of 440 live draws
# on 27 December 2026, where the middle draw was 64% sold with under 3 hours left, 30% with 3 to 12 hours left
# and 27% with 12 to 30 hours left. From that: draws finish about 75% full, and half of the sales arrive in the
# last 12 hours. Each site's own history replaces both once enough of its draws have been watched to the end.
TYPICAL_FILL = 0.75
HALF_HOURS = 12.0


# ======================================================================
# Core odds
# ======================================================================
def true_live_odds(sold: int, price: float) -> float | None:
    """Win chance bought per £1 if the draw closed now: 1 / ((sold + 1) * price)."""
    return 1.0 / ((sold + 1) * price) if price and price > 0 else None


def win_prob(tickets: int, others: float, total: int | None, winners: int = 1) -> float:
    """Chance that at least one of your tickets wins a main prize."""
    if tickets <= 0:
        return 0.0
    pool = others + tickets
    if total:
        pool = min(pool, max(total, tickets))
    miss = 1.0
    for k in range(min(max(winners, 1), 200)):
        left = pool - k
        if left <= tickets:
            return 1.0
        miss *= 1 - tickets / left
    return 1 - miss


def entry_odds(bought: list[tuple[str, int]], d: dict[str, Any], snaps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The chance someone's own tickets have of a main prize: on sales so far, by the close, and when they last bought.

    `bought` holds the time and number of tickets of each purchase. A count read since then already includes them.
    """
    n, sold, total = sum(k for _, k in bought), d.get("sold"), d.get("total")
    if not n or not sold or not total or sold > total:
        return None
    winners, read = d.get("winners") or 1, d.get("sold_at") or d.get("detail_at") or ""
    counted = sum(k for t, k in bought if t <= read)
    if sold < counted:
        return None  # the site's count is behind, or rounded too far to use
    others, last = sold - counted, max(t for t, _ in bought)
    before = [s["sold"] for s in snaps if s["sold"] is not None and s["ts"] <= last]
    then = win_prob(n, max(0, before[-1] - sum(k for t, k in bought if t < last)), total, winners) if before and before[-1] else None
    close = win_prob(n, max(others, d["projected"] - n), total, winners) if d.get("projected") else None
    return {"tickets": n, "now": win_prob(n, others, total, winners), "then": then, "close": close}


def percent(prob: float) -> str:
    """A chance as a percentage, to two figures however small it is: 12%, 1.3%, 0.0072%."""
    x = 100 * prob
    text = f"{x:.0f}" if x >= 10 else f"{x:.{max(1, 1 - math.floor(math.log10(x)))}f}".rstrip("0").rstrip(".")
    return f"{text}%"


def one_in(prob: float | None) -> str:
    """A chance both ways round, so neither flatters it: 1 in 697 (0.14%)."""
    if not prob or prob <= 0:
        return "n/a"
    n = 1 / prob
    return (f"1 in {n:,.0f}" if n >= 10 or abs(n - round(n)) < 0.05 else f"1 in {n:.1f}") + f" ({percent(min(1.0, prob))})"


# ======================================================================
# Sales velocity and projection
# ======================================================================
def velocity(snaps: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Tickets per hour overall and recently, from stored snapshots."""
    pts = [(db.parse_iso(s["ts"]), s["sold"]) for s in snaps if s["sold"] is not None]
    pts = [(t, v) for t, v in pts if t]
    if len(pts) < 2:
        return {"rate": None, "recent": None, "span": 0.0, "points": len(pts)}

    def slope(sub: list[tuple[datetime, int]]) -> float | None:
        hours = (sub[-1][0] - sub[0][0]).total_seconds() / 3600
        return max(0.0, (sub[-1][1] - sub[0][1]) / hours) if hours > 0.05 else None

    span = (pts[-1][0] - pts[0][0]).total_seconds() / 3600
    window = now - timedelta(hours=max(1.0, min(6.0, span / 4)))
    older = [p for p in pts if p[0] <= window]
    recent_pts = ([older[-1]] if older else []) + [p for p in pts if p[0] > window]
    if pts[-1][0] < now:
        recent_pts.append((now, pts[-1][1])) if now - pts[-1][0] < timedelta(minutes=30) else None
    return {"rate": slope(pts), "recent": slope(recent_pts) if len(recent_pts) >= 2 else None,
            "span": span, "points": len(pts)}


def stall_state(v: dict[str, Any], draw: dict[str, Any]) -> str:
    """'stalling' = sales have slowed sharply, 'surging' = the opposite."""
    if v["span"] < 3 or v["points"] < 4 or v["rate"] is None or v["recent"] is None:
        return ""
    if (draw.get("pct_sold") or 0) >= 92 or v["rate"] <= 0:
        return ""
    # Percentage-only sites move in steps of 1% of the cap; ignore smaller changes.
    step = 0.01 * (draw.get("total") or 0) if draw.get("sold_is_estimate") else 0
    if v["rate"] * v["span"] <= 2 * step:
        return ""
    ratio = v["recent"] / v["rate"]
    return "stalling" if ratio <= 0.35 else "surging" if ratio >= 2.5 else ""


# How much sales grow in each of the last hours: the middle of 10 sites whose draws were watched right up to the
# close on 27 and 28 December 2026. Sites differ a lot, from nothing to 60%, so each one's own draws soon take over.
LATE_PER_HOUR = 0.07


def sold_share(hours: float, half: float = HALF_HOURS) -> float:
    """Share of a draw's final sales normally made by the time `hours` remain."""
    return 1 / (1 + max(0.0, hours) / half)


def late_rush(closed: list[dict[str, Any]] | None = None,
              snaps: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, dict[str, float]]:
    """Learn, per site, how much sales grow per hour at the very end: {site: {seen, rate, n}}.

    `seen` is the middle of the site's own draws. `rate` is the one to predict with: it starts from what
    most sites do and moves to the site's own figure as more of its draws are watched to the close.
    """
    closed = db.closed_draws_with_history() if closed is None else closed
    snaps = db.snapshots_for([d["draw_key"] for d in closed]) if snaps is None else snaps
    found: dict[str, list[float]] = {}
    for d in closed:
        end, near = db.parse_iso(d["end_at"]), []
        for s in snaps[d["draw_key"]]:
            hours = (end - (db.parse_iso(s["ts"]) or end)).total_seconds() / 3600 if end else 0
            if 0.4 <= hours <= 2 and s["sold"] and s["sold"] < 0.98 * d["total"]:  # a sold-out draw has no more to sell
                near.append((abs(hours - 1), max(0.0, d["sold"] / s["sold"] - 1) / hours))
        if near:
            found.setdefault(d["site_id"], []).append(min(near)[1])
    return {site: {"seen": statistics.median(v), "n": len(v),
                   "rate": (len(v) * statistics.median(v) + 2 * LATE_PER_HOUR) / (len(v) + 2)} for site, v in found.items()}


def closing_pace(closed: list[dict[str, Any]] | None = None,
                 snaps: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, float]:
    """Learn, per site, how many hours before the close half the sales were made."""
    closed = db.closed_draws_with_history() if closed is None else closed
    snaps = db.snapshots_for([d["draw_key"] for d in closed]) if snaps is None else snaps
    found: dict[str, list[float]] = {}
    for d in closed:
        end = db.parse_iso(d["end_at"])
        if not end or not d["sold"] or d["sold"] >= 0.98 * d["total"]:
            continue
        for s in snaps[d["draw_key"]]:
            hours = (end - (db.parse_iso(s["ts"]) or end)).total_seconds() / 3600
            share = (s["sold"] or 0) / d["sold"]
            if 2 <= hours <= 240 and 0.02 <= share <= 0.98:
                found.setdefault(d["site_id"], []).append(hours * share / (1 - share))
                break  # one reading per draw, so long-watched draws do not dominate
    return {site: min(96.0, max(1.0, statistics.median(v))) for site, v in found.items() if len(v) >= 5}


def project_final(d: dict[str, Any], v: dict[str, Any], now: datetime, fill: dict[str, float] | None = None,
                  half: float = HALF_HOURS, rush: float = LATE_PER_HOUR) -> tuple[float, str]:
    """Expected tickets sold at the draw, with a confidence label.

    Far from the draw, today's sales say little, so the estimate leans on how
    full the site's draws usually get. In the last two hours it goes by this
    draw's own speed and the site's usual late rush, with a gradual change
    over before that. Early figures are never read as "nobody will enter".
    """
    sold, total = d["sold"], d["total"]
    end = db.parse_iso(d["end_at"])
    hours = max(0.0, (end - now).total_seconds() / 3600) if end else 120.0
    learned = bool(fill and fill["n"] >= 5)
    usual = max(sold, (fill["median"] if learned else TYPICAL_FILL) * total)
    share = sold_share(hours, half)
    # Percentage-only sites round down, so allow for up to half a step more.
    seen = sold + (0.005 * total if d.get("sold_is_estimate") else 0)
    own = seen / share
    rate = v["recent"] if v["recent"] is not None else v["rate"]
    if rate is not None and v["span"] >= 1 and hours <= 12:
        own = (own + sold + rate * hours * 1.5) / 2
    final = share * min(own, total) + (1 - share) * usual
    if hours < 4:
        late = min(float(total), seen * (1 + rush * hours))
        if v["recent"] is not None and v["span"] >= 0.5:
            late = (late + min(float(total), seen + v["recent"] * hours)) / 2
        near = min(1.0, (4 - hours) / 2)
        final = near * late + (1 - near) * final
    if hours <= 1.5:
        confidence = "high"
    elif hours <= 30 or (hours <= 72 and learned):
        confidence = "medium"
    else:
        confidence = "low"
    return min(float(total), max(float(sold), final)), confidence


# ======================================================================
# Value
# ======================================================================
def realistic_value(d: dict[str, Any], s: dict[str, Any]) -> tuple[float | None, str]:
    """The prize's worth in cash terms. Your own figure wins, then a cash alternative."""
    if d.get("user_value"):
        return float(d["user_value"]), "your estimate"
    if d.get("category") == "Site credit & tickets" and d.get("value_source") != "site credit":
        return None, "prize is entry tickets"
    value, source = d.get("prize_value"), d.get("value_source")
    if d.get("cash_alt") and not (value and d["cash_alt"] > 1.5 * value):
        return float(d["cash_alt"]), "cash alternative"  # one far above the stated value was misread
    if not value:
        return None, "value not stated"
    if source == "cash prize":
        return float(value), "cash prize"
    if source == "site credit":
        return value * s["credit_factor"], f"site credit at {s['credit_factor']:.0%}"
    return value * s["resale_factor"], f"{source} at {s['resale_factor']:.0%}"


def listed_worth(d: dict[str, Any]) -> float:
    """The face value of every instant prize a page lists."""
    return sum((p.get("v") or 0) * (p["t"] if p.get("t") is not None else p.get("l") or 0) for p in d.get("instants") or [] if p["k"] != "tickets")


def instant_ev(d: dict[str, Any], s: dict[str, Any]) -> tuple[float, str]:
    """Average instant-win value per ticket, adjusted for prizes already claimed.

    A fresh pool is worth pool / total per ticket. If prizes are going slower
    than tickets, the ones left are packed into fewer tickets and each unsold
    ticket is worth more; if they went early, it is worth less.
    """
    pool, total = d.get("instant_pool"), d.get("total")
    if not pool or not total:
        return 0.0, ""
    base = pool * s["credit_factor"] / total
    left, count = d.get("instant_left"), d.get("instant_total")
    unsold = total - (d.get("sold") or 0)
    if left is None or not count or left > count or unsold <= 0:
        return base, "assumed"
    boost = (left / count) / (unsold / total)
    return base * min(4.0, boost), "rich" if boost >= 1.15 else "depleted" if boost <= 0.85 else "fair"


REAL = ("cash", "item")  # what can be spent or sold anywhere, unlike site credit and free tickets


def prize_worth(p: dict[str, Any], s: dict[str, Any]) -> float | None:
    """An instant prize in cash terms, or None if its page gives no value."""
    if p.get("v") is None or p["k"] == "tickets":
        return None
    return p["v"] * {"cash": 1.0, "credit": s["credit_factor"], "item": s["resale_factor"]}[p["k"]]


def instant_stats(d: dict[str, Any], s: dict[str, Any]) -> dict[str, Any] | None:
    """The chance that one ticket wins an instant prize, split by what the prize is.

    Prizes still unclaimed must be sitting on tickets still unsold, so once a
    page says how many are left the chance per ticket is left / unsold. Without
    that figure it is total / all tickets, which is the average over the sale.
    """
    total = d.get("total")
    left, count, prizes = d.get("instant_left"), d.get("instant_total") or None, d.get("instants") or []
    if left is not None and count and left > count:
        count = None  # the page's total and its list disagree, so only the list is used
    if d.get("instant_odds") and left is None:
        pool = total or 1_000_000_000  # with no ticket total to hand, every ticket simply has the stated chance
        basis, amount, field = "stated", pool / d["instant_odds"], "t"
    elif not total or left is None and not count:
        return None
    else:
        sold = d.get("instant_sold") if d.get("instant_sold") is not None else d.get("sold")
        unsold = total - (sold or 0)
        if left is not None and sold is not None and unsold > 0:
            basis, amount, field, pool = "left", left, "l", unsold
        elif count:
            basis, amount, field, pool = "total", count, "t", total
        else:
            return None
    rate = min(1.0, amount / pool)
    listed = [(p, p.get(field) if p.get(field) is not None else p.get("l") if field == "l" else None) for p in prizes]
    known = [(p, n) for p, n in listed if n is not None]
    covered = sum(n for _, n in known)
    # The split by type is only given when the page lists nearly every prize.
    split = bool(known) and covered >= 0.9 * amount
    shares = {k: min(1.0, sum(n for p, n in known if p["k"] == k) / pool) for k in ("cash", "item", "credit", "tickets")}
    value = sum((prize_worth(p, s) or 0) * n for p, n in known) / pool
    first = sum((p["v"] or 0) * p["t"] for p in prizes if p.get("t") is not None and p["k"] != "tickets")
    unpriced = [(p, n) for p, n in known if p["k"] == "item" and p.get("v") is None]
    spare = (d.get("instant_pool") or 0) - first
    if unpriced and spare > 0 and all(p.get("t") for p, _ in unpriced):  # the page's prize pot, less every prize with a price
        value += s["resale_factor"] * spare * sum(n for _, n in unpriced) / sum(p["t"] for p, _ in unpriced) / pool
    if not known:
        value = None
    if value and d.get("price") and value > 3 * d["price"]:
        value = None  # no site gives away three times the ticket price, so something was misread
    heat = (left / count) / (unsold / total) if left is not None and count and unsold > 0 and count >= 5 else None
    return {"rate": rate, "basis": basis, "left": left, "total": count, "pool": pool, "split": split,
            "real": min(1.0, shares["cash"] + shares["item"]) if split else None,
            "play": min(1.0, shares["credit"] + shares["tickets"]) if split else None, "shares": shares if split else None,
            "value": value, "heat": heat, "known": [{**p, "n_left": n} for p, n in known], "at": d.get("instants_at"),
            "every": rate > 0.995}


def any_of(tickets: int, good: float, pool: float) -> float:
    """Chance that at least one of your tickets is among `good` winning ones in a pool of unsold tickets."""
    if tickets <= 0 or good <= 0 or pool <= 0:
        return 0.0
    if good >= pool or tickets >= pool:
        return 1.0
    if good < 200 and tickets < 5000 and pool - good > tickets:  # exact, without replacement
        return 1 - math.exp(math.lgamma(pool - good + 1) + math.lgamma(pool - tickets + 1)
                            - math.lgamma(pool - good - tickets + 1) - math.lgamma(pool + 1))
    return 1 - (1 - good / pool) ** tickets


def ticket_plan(d: dict[str, Any], tickets: int, s: dict[str, Any]) -> dict[str, Any]:
    """Everything that buying this many tickets does: cost, chances and average return."""
    total, winners = d.get("total"), d.get("winners") or 1
    n = max(1, min(tickets, max(1, total - (d.get("sold") or 0)))) if total else max(1, tickets)
    cost = cost_of(d, n)
    out: dict[str, Any] = {"tickets": n, "cost": cost, "main_now": None, "main": None, "main_full": None, "any": None, "real": None, "play": None, "expected": None}
    if d["scorable"]:
        others = min(d["projected"], max(0, total - n))
        out |= {"main_now": win_prob(n, d["sold"], total, winners), "main": win_prob(n, others, total, winners)}
    if total and d.get("draw_type") not in ("instant_only", "reward"):
        out["main_full"] = win_prob(n, total - n, total, winners)
    inst, main = d.get("inst"), out["main"] or 0.0
    ahead = 1.0 if d["value"] is None or d["value"] >= cost else 0.0
    miss_ahead = 1 - main * ahead
    back = main * (d["value"] or 0) / (winners if winners > 1 else 1)
    if inst:
        pool = inst["pool"]
        out["any"] = any_of(n, inst["rate"] * pool, pool)
        if inst["split"]:
            out["real"], out["play"] = any_of(n, inst["real"] * pool, pool), any_of(n, inst["play"] * pool, pool)
            good = sum(p["n_left"] for p in inst["known"] if (prize_worth(p, s) or 0) >= cost)
            miss_ahead *= 1 - any_of(n, good, pool)
        back += n * (inst["value"] if inst["value"] is not None else d["instant_ev"])
    out["something"] = 1 - (1 - main) * (1 - (out["any"] or 0))
    out["ahead"] = 1 - miss_ahead if d["value"] is not None or (inst and inst["split"]) else None
    out["expected"] = back if d["value"] is not None or (inst and inst["value"]) else None
    return out


def tickets_for(d: dict[str, Any], pounds: float) -> int:
    """How many tickets a spend buys, using bundle prices. Zero if one ticket costs more."""
    price = d.get("price")
    if not price:
        return 0
    cap = max(0, d["total"] - (d.get("sold") or 0)) if d.get("total") else 100_000
    cap = min(cap, d.get("max_per_user") or cap)
    n = min(cap, int(pounds / price + 1e-9))
    for tier in d.get("bundles") or []:
        fits = int(pounds / tier["unit"] + 1e-9)
        if tier["qty"] <= min(cap, fits):
            n = max(n, min(cap, fits))
    while n > 0 and cost_of(d, n) > pounds + 1e-9:
        n -= 1
    return n


def spend_on(d: dict[str, Any], pounds: float = 10.0) -> dict[str, Any] | None:
    """What a small spend buys here: the chance on tickets sold so far, and the one likely by the close. One ticket if a ticket costs more."""
    if not d.get("price") or not d.get("total") or d.get("sold") is None or not d.get("final_prob"):
        return None
    n = tickets_for(d, pounds) or 1
    most = d.get("max_per_user")
    return {"tickets": n, "cost": cost_of(d, n), "now": win_prob(n, d["sold"], d["total"], d.get("winners") or 1),
            "close": win_prob(n, min(d["projected"], max(0, d["total"] - n)), d["total"], d.get("winners") or 1),
            "capped": bool(most and n >= most and cost_of(d, n) + d["price"] <= pounds)}


def percent_cost(d: dict[str, Any]) -> float | None:
    """What a 1% chance of the main prize is likely to cost by the close. Used to put draws in order, whatever their size and price."""
    return d["price"] * 0.01 / d["final_prob"] if d.get("price") and d.get("final_prob") else None


LOTTO_JACKPOT = 1 / 45_057_474  # UK Lotto, one line, all six numbers


def year_of(lines: list[dict[str, Any]], times: int, seed: int = 7, people: int = 20_000) -> dict[str, float]:
    """Imagine many people following the same plan over and over, and count how they end up."""
    import numpy as np

    rng = np.random.default_rng(seed)
    back = np.zeros(people)
    wins = np.zeros(people, dtype=int)
    spend = times * sum(r["cost"] for r in lines)
    for r in lines:
        won = rng.binomial(times, min(1.0, r.get("main", r["prob"])), people)
        wins += won
        back += won * (r["draw"]["value"] or 0)
        back += times * r["tickets"] * (r["draw"]["instant_ev"] or 0)  # instant prizes are small and many, so their average will do
    net = back - spend
    return {"spend": spend, "none": float((wins == 0).mean()), "ahead": float((net > 0).mean()), "median": float(np.median(net)),
            "top": float(np.quantile(net, 0.9)), "mean": float(net.mean())}


def luck(entries: list[dict[str, Any]]) -> dict[str, float] | None:
    """How a record of finished draws compares with other people holding the same tickets."""
    settled = [e for e in entries if e["outcome"] in ("won", "lost") and e["win_prob"]]
    if len(settled) < 5:
        return None
    spread = [1.0]  # chance of 0, 1, 2... wins, built up one draw at a time
    for e in settled:
        p = min(1.0, e["win_prob"])
        spread = [(spread[i] if i < len(spread) else 0) * (1 - p) + (spread[i - 1] * p if i else 0) for i in range(len(spread) + 1)]
    wins = sum(e["outcome"] == "won" for e in settled)
    return {"wins": wins, "draws": len(settled), "fewer": sum(spread[:wins]), "same": spread[wins], "more": sum(spread[wins + 1:])}


def unit_price(d: dict[str, Any], qty: int) -> float:
    unit = d["price"]
    for tier in d.get("bundles") or []:
        if qty >= tier["qty"]:
            unit = min(unit, tier["unit"])
    return unit


def cost_of(d: dict[str, Any], qty: int) -> float:
    return round(qty * unit_price(d, qty) + 1e-9, 2)


def kelly_stake(prob: float, value: float | None, price: float, bankroll: float, fraction: float) -> dict[str, float]:
    """Fractional-Kelly stake for one draw. Zero whenever the bet loses on average."""
    if not value or not price or value <= price:
        return {"full": 0.0, "stake": 0.0}
    net = value / price - 1
    full = max(0.0, (prob * (net + 1) - 1) / net)
    return {"full": full, "stake": round(bankroll * full * fraction, 2)}


def postal_compare(d: dict[str, Any], s: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Is posting a free entry cheaper than buying one ticket, and will it arrive?"""
    now = now or db.utcnow()
    end = db.parse_iso(d.get("end_at"))
    days = (end - now).total_seconds() / 86400 if end else 0
    first, second = s["stamp_first"] + s["stationery"], s["stamp_second"] + s["stationery"]
    if days >= 5:
        cost, how = second, "2nd class"
    elif days >= 2.5:
        cost, how = first, "1st class"
    else:
        return {"ok": False, "cost": first, "how": "too late to post", "saving": 0.0}
    saving = (d.get("price") or 0) - cost
    return {"ok": saving > 0, "cost": cost, "how": how, "saving": round(saving, 2)}


# ======================================================================
# Putting it together
# ======================================================================
def evaluate(draws: list[dict[str, Any]], settings: dict[str, Any], now: datetime | None = None,
             snaps: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """Add odds, projections and value to every draw that has enough data."""
    now = now or db.utcnow()
    snaps = snaps if snaps is not None else db.snapshots_for([d["draw_key"] for d in draws])
    closed = db.closed_draws_with_history()
    seen = db.snapshots_for([d["draw_key"] for d in closed])
    pace, rush = closing_pace(closed, seen), late_rush(closed, seen)
    fills = db.final_fill()
    out = []
    for raw in draws:
        d = dict(raw)
        end = db.parse_iso(d.get("end_at"))
        d["hours_left"] = max(0.0, (end - now).total_seconds() / 3600) if end else None
        d["scorable"] = bool(d.get("price") is not None and d.get("total") and d.get("sold") is not None
                             and d.get("draw_type") not in ("instant_only", "reward"))
        d["suspect"] = d["too_good"] = False
        pot, main = d.get("instant_pool"), d.get("prize_value")
        if pot and main and abs(pot - main) <= 0.02 * pot:  # one figure read as both the main prize and the instant prizes' total
            if any(abs((instants.worth(m[0]) or 0) - main) < 1 for m in instants.MONEY.finditer(d["title"])):
                if abs(listed_worth(d) - pot) > 1:
                    d["instant_pool"] = None
            else:
                d["prize_value"] = d["value_source"] = None
        d["scorable"] = d["scorable"] and d["sold"] <= d["total"]
        d["value"], d["value_basis"] = realistic_value(d, settings)
        d["instant_ev"], d["instant_state"] = instant_ev(d, settings)
        d["inst"] = instant_stats(d, settings)
        if d["inst"] and d["inst"]["value"] is not None:
            d["instant_ev"] = d["inst"]["value"]
        if d["inst"] and d["inst"]["heat"]:
            d["instant_state"] = "rich" if d["inst"]["heat"] >= 1.15 else "depleted" if d["inst"]["heat"] <= 0.85 else "fair"
        if d["scorable"] and d["price"] and (d["value"] or 0) + (d.get("instant_pool") or 0) > 5 * d["price"] * d["total"]:
            # Even a sell-out would raise under a fifth of the prize: the ticket total was probably misread.
            d["scorable"], d["suspect"] = False, True
        if d["scorable"] and d["price"] and (d["value"] or 0) + max(d.get("instant_pool") or 0, listed_worth(d)) > 1.05 * d["price"] * d["total"]:
            d["too_good"] = True  # the site would lose money even with every ticket sold
        if d["scorable"] and ((d.get("max_per_user") or 0) > d["total"] or (d.get("instant_total") or 0) > d["total"]):
            d["scorable"], d["suspect"] = False, True  # nobody may buy more tickets than exist, so one figure was misread
        v = velocity(snaps.get(d["draw_key"], []), now)
        d["rate"], d["trend"] = v["recent"] if v["recent"] is not None else v["rate"], stall_state(v, d)
        for key in ("live_prob", "final_prob", "projected", "odds_per_pound", "ev_ratio", "live_ev_ratio", "overlay"):
            d[key] = None
        d["confidence"] = ""
        if d["scorable"]:
            winners = d.get("winners") or 1
            d["projected"], d["confidence"] = project_final(d, v, now, fills.get(d["site_id"]),
                                                             pace.get(d["site_id"], HALF_HOURS),
                                                             rush.get(d["site_id"], {}).get("rate", LATE_PER_HOUR))
            d["rush_from"] = int(rush.get(d["site_id"], {}).get("n", 0))
            past = fills.get(d["site_id"])
            d["usual_known"] = bool(past and past["n"] >= 5)
            d["usual_final"] = (past["median"] if d["usual_known"] else TYPICAL_FILL) * d["total"]
            others = min(d["projected"], max(0, d["total"] - 1))
            d["live_prob"] = win_prob(1, d["sold"], d["total"], winners)
            d["final_prob"] = win_prob(1, others, d["total"], winners)
            price = d["price"]
            if price > 0:
                d["odds_per_pound"] = true_live_odds(d["sold"], price)
                if not d["value"] and d["instant_ev"]:
                    d["ev_ratio"] = d["live_ev_ratio"] = d["instant_ev"] / price
                elif d["value"]:
                    # Several winners share the stated value unless told otherwise,
                    # so the prize is counted once: the cautious reading.
                    single_live, single_final = win_prob(1, d["sold"], d["total"]), win_prob(1, others, d["total"])
                    d["live_ev_ratio"] = (single_live * d["value"] + d["instant_ev"]) / price
                    d["ev_ratio"] = (single_final * d["value"] + d["instant_ev"]) / price
                    d["overlay"] = d["value"] + d["instant_ev"] * d["projected"] - d["projected"] * price
        out.append(d)
    mark_quiet(out, fills)
    return out


def mark_quiet(draws: list[dict[str, Any]], fills: dict[str, dict[str, float]]) -> None:
    """Flag draws about to close that are far emptier than their site's usual.

    That can be a real bargain, but it is also what a misread closing time looks
    like, so it has to be confirmed on the competition's own page first.
    """
    share = {d["draw_key"]: d["sold"] / d["total"] for d in draws if d["scorable"]}
    soon: dict[str, list[float]] = {}
    for d in draws:
        if d["scorable"] and d["hours_left"] is not None and d["hours_left"] <= 24:
            soon.setdefault(d["site_id"], []).append(share[d["draw_key"]])
    for d in draws:
        d["quiet"] = False
        if not d["scorable"] or d["hours_left"] is None or d["hours_left"] > 12 or d.get("detail_at"):
            continue
        past, peers = fills.get(d["site_id"]), sorted(soon.get(d["site_id"], []))
        usual = past["median"] if past and past["n"] >= 4 else peers[len(peers) // 2] if len(peers) >= 4 else TYPICAL_FILL
        d["quiet"] = share[d["draw_key"]] < 0.35 * usual


def is_gem(d: dict[str, Any], s: dict[str, Any]) -> bool:
    if not d["scorable"] or not d.get("ev_ratio") or not d["price"] or not d["value"] or not d["hours_left"] or d.get("quiet") or d.get("too_good"):
        return False
    if d["price"] > s["gem_max_price"] or d["value"] < s["gem_min_prize"] or d["total"] - d["sold"] < 1:
        return False
    if d["ev_ratio"] >= s["gem_min_ev"]:
        return True
    return 1 / d["final_prob"] <= s["gem_max_odds"] and d["ev_ratio"] >= 0.6


def gem_score(d: dict[str, Any]) -> float:
    """Rank gems: value first, then how sure we are, then how soon it draws."""
    trust = {"high": 1.0, "medium": 0.85, "low": 0.65}.get(d["confidence"], 0.5)
    soon = 1.0 if (d["hours_left"] or 999) <= 24 else 0.9 if d["hours_left"] <= 72 else 0.8
    chance = min(1.0, 0.35 + 0.65 * (d["final_prob"] * 250) ** 0.25)
    return min(d["ev_ratio"], 5.0) * trust * soon * chance


def gems(evaluated: Iterable[dict[str, Any]], s: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted((d for d in evaluated if is_gem(d, s)), key=gem_score, reverse=True)


def money(v: float | None) -> str:
    if v is None:
        return "n/a"
    if v < 1:
        return f"{v * 100:.0f}p"
    return f"£{v:,.0f}" if v >= 100 or v == int(v) else f"£{v:,.2f}"


def when_text(end_at: str | None, precision: str | None = "exact", now: datetime | None = None) -> str:
    end = db.parse_iso(end_at)
    if not end:
        return "Draw date not shown"
    local, today = end.astimezone(UK), (now or db.utcnow()).astimezone(UK).date()
    clock = f"{local.hour % 12 or 12}{f':{local.minute:02d}' if local.minute else ''} {'PM' if local.hour >= 12 else 'AM'}"
    clock = f" at {clock}" if precision == "exact" else ""
    days = (local.date() - today).days
    if days == 0:
        return ("Draws tonight" if local.hour >= 17 and clock else "Draws today") + clock
    if days == 1:
        return "Draws tomorrow" + clock
    return f"Draws {local:%A}{clock}" if days < 7 else f"Draws {local.day} {local:%B}{clock}"


def callout(d: dict[str, Any], now: datetime | None = None) -> str:
    """One plain-English sentence or two explaining why a draw stands out."""
    parts = [when_text(d["end_at"], d.get("end_precision"), now)]
    pct = d.get("pct_sold") or 0
    parts.append(f"only {pct:.0f}% sold" if pct < 60 else f"{pct:.0f}% sold")
    if d.get("cash_alt") and d.get("value_basis") == "cash alternative":
        parts.append(f"includes {money(d['cash_alt'])} Cash Alternative")
    elif d.get("value_source") == "cash prize":
        parts.append(f"{money(d['prize_value'])} cash prize")
    first = "Look at these odds: " + ", ".join(parts) + "."
    second = f" A {money(d['price'])} ticket is {one_in(d['live_prob'])} right now"
    if d["projected"] and d["projected"] > d["sold"] * 1.03 + 1:
        second += f", probably {one_in(d['final_prob'])} by the draw"
    third = f". Estimated return: {money(d['ev_ratio'])} per £1 spent."
    if d["trend"] == "stalling":
        third += " Sales have stalled."
    inst = d.get("inst")
    if inst and inst["basis"] != "total" and inst["rate"] >= 0.002:
        real = f", {one_in(inst['real'])} for cash or a real prize" if inst["split"] and inst["real"] and inst["play"] else ""
        third += f" Each ticket also has a {one_in(inst['rate'])} chance of an instant win{real}."
    return first + second + third


def verdict(d: dict[str, Any], s: dict[str, Any], allowance: float) -> dict[str, Any]:
    """Is this draw worth entering, and with how many tickets?

    Every ticket in one draw has the same chance, so no ticket count is
    "luckier". The suggestion is simply how many tickets your own limit per
    competition buys when the numbers are good, one for fun when they are close,
    and none when most of the money would be lost on average.
    """
    out: dict[str, Any] = {"tone": "unknown", "label": "Not enough data", "why": "", "tickets": 0, "cost": 0.0, "prob": None}
    if d.get("draw_type") == "instant_only":
        inst = d.get("inst")
        return {**out, "label": "Instant wins only", "why": "There is no main prize draw." + (
            f" Each ticket has a {one_in(inst['rate'])} chance of an instant prize." if inst else " Its instant prizes haven't been counted yet.")}
    if d.get("draw_type") == "reward":
        return {**out, "label": "Comes with other tickets", "why": "You only get into this one by buying tickets in the site's other competitions."}
    if (d["sold"] >= d["total"] and not d.get("sold_is_estimate")) if d.get("total") and d.get("sold") is not None else (d.get("pct_sold") or 0) >= 100:
        return {**out, "tone": "bad", "label": "Sold out", "why": "No tickets are left."}
    if d.get("suspect"):
        return {**out, "label": "Check the site", "why": "The ticket total looks too small, so it may have been misread."}
    if not d["scorable"]:
        gaps = [name for name, missing in (("ticket price", d.get("price") is None), ("ticket total", not d.get("total")),
                                           ("tickets sold", d.get("sold") is None)) if missing]
        worst = ""
        if gaps == ["tickets sold"] and d["total"] > 1:
            worst = f" At worst, if all {d['total']:,} sell, a ticket is {one_in((d.get('winners') or 1) / d['total'])}."
        return {**out, "why": f"The site has not shown the {' or '.join(gaps)} yet.{worst}"}
    left = d["total"] - d["sold"]
    if left <= 0:
        return {**out, "tone": "bad", "label": "Sold out", "why": "No tickets are left."}
    cap = min(left, d.get("max_per_user") or left)
    price = d["price"]
    others = min(d["projected"], max(0, d["total"] - 1))

    def with_tickets(n: int, **kw: Any) -> dict[str, Any]:
        n = max(0, min(n, cap))
        prob = win_prob(n, min(others, d["total"] - n), d["total"], d.get("winners") or 1) if n else None
        return {**out, "tickets": n, "cost": cost_of(d, n) if n else 0.0, "prob": prob, **kw}

    if price == 0:
        return with_tickets(d.get("max_per_user") or 1, tone="good", label="Free to enter",
                            why="Entry costs nothing." + (f" The limit is {d['max_per_user']:,} per person." if d.get("max_per_user") else ""))
    chance = d["final_prob"]
    if not d["value"] and not d["instant_ev"]:
        return {**out, "label": "Prize value unknown",
                "why": f"Fair value only if the prize is worth {money(price / chance)} or more to you. Set your own value to get a verdict."}
    ratio = d["ev_ratio"]
    back = f"Returns about {money(ratio)} per £1 on average"
    spend = min(s["per_comp"], max(0.0, allowance))
    affordable = int(spend / price + 1e-9)
    for tier in d.get("bundles") or []:
        if tier["qty"] <= cap and cost_of(d, tier["qty"]) <= spend + 1e-9:
            affordable = max(affordable, int(spend / tier["unit"] + 1e-9), tier["qty"])
    if ratio >= s["gem_min_ev"] and d.get("too_good"):
        return {**out, "label": "Check its page first",
                "why": "Its prizes add up to more than every ticket would bring in, so one of the figures may have been misread. If they're right, it's very good value."}
    if ratio >= s["gem_min_ev"] and d.get("quiet"):
        return {**out, "tone": "early", "label": "Check the closing time",
                "why": "Far emptier than usual for this site so close to the draw. Make sure the date is right on its page before buying."}
    if ratio >= s["gem_min_ev"]:
        # More than three hours out, "worth entering" must also hold if sales reach the site's usual level.
        net = price - (d["instant_ev"] or 0)
        fair = int(d["value"] / net) if d["value"] and net > 0 else d["total"]
        early = d["confidence"] == "low" or (d["hours_left"] is None or d["hours_left"] > 3) and fair < min(d["usual_final"], d["total"])
        n = max(1, affordable // 2) if early and affordable else affordable
        limit = f"only while fewer than {fair:,} tickets sell" if fair < d["total"] else "but sales could still pick up"
        why = back + (f", {limit}. Check again nearer the draw." if early else
                      f" if about {others:,.0f} tickets sell.")
        if not affordable:
            why += " It is outside your spending limits." if allowance >= price else " You have reached this month's limit."
        return with_tickets(n, tone="early" if early else "good", label="Promising, early days" if early else "Good value on the figures", why=why)
    if ratio >= 0.6:
        return with_tickets(min(1, affordable), tone="fun", label="Below fair value", why=back + ".")
    fair = int((d["value"] or 0) / price)
    tail = f" It would be fair with fewer than {fair:,} tickets sold." if fair > d["sold"] else ""
    return {**out, "tone": "bad", "label": "Poor value", "why": back + "." + tail}


# ======================================================================
# Budget splitter
# ======================================================================
def ticket_limit(d: dict[str, Any], budget: float, share: float) -> int:
    limit = d["total"] - d["sold"]
    if d.get("max_per_user"):
        limit = min(limit, d["max_per_user"])
    cheapest = min([d["price"], *(t["unit"] for t in d.get("bundles") or [])])
    limit = min(limit, int(budget * share / cheapest + 1e-9))
    while limit > 0 and cost_of(d, limit) > budget * share + 1e-9:
        limit -= max(1, limit // 200)
    return max(0, limit)


def split_budget(evaluated: list[dict[str, Any]], budget: float, objective: str = "any",
                 min_prize: float = 50.0, max_share: float = 1.0, s: dict[str, Any] | None = None) -> dict[str, Any]:
    """Spread a budget across draws by repeatedly buying the best next tickets.

    objective 'any'   maximise the chance of winning at least one prize worth min_prize
    objective 'value' maximise expected prize money

    The chance of missing everything is the product of the individual misses,
    so its logarithm adds up draw by draw. Each step buys whichever extra
    tickets cut that log-miss most per pound, honouring bundle discounts,
    per-person caps and tickets left. Given the settings s, instant prizes of
    cash or goods worth min_prize count as a win too.
    """
    pool: list[dict[str, Any]] = []
    counts: dict[str, tuple[bool, float, float]] = {}  # does the main prize count, instant prizes that count, tickets they are among
    for d in evaluated:
        if not d["scorable"] or d.get("quiet") or d.get("too_good") or not d["price"] or not d["hours_left"] or d["price"] > budget:
            continue
        inst = d.get("inst") if s else None
        good = sum(p["n_left"] for p in inst["known"] if p["k"] in REAL and (prize_worth(p, s) or 0) >= min_prize) if inst else 0
        main = bool(d["value"] and d["value"] >= min_prize)
        if main or (good and objective == "any"):
            pool.append(d)
            counts[d["draw_key"]] = main, good, inst["pool"] if inst else 0
    limits = {d["draw_key"]: ticket_limit(d, budget, max_share) for d in pool}
    pool = [d for d in pool if limits[d["draw_key"]] > 0]

    def chances(d: dict[str, Any], n: int) -> tuple[float, float]:
        """The main prize, and any prize that counts."""
        main, good, among = counts[d["draw_key"]]
        p = win_prob(n, min(d["projected"], d["total"]), d["total"], d.get("winners") or 1) if main else 0.0
        return p, 1 - (1 - p) * (1 - any_of(n, good, among))

    def utility(d: dict[str, Any], n: int) -> float:
        if n <= 0:
            return 0.0
        if objective == "value":
            return win_prob(n, min(d["projected"], d["total"]), d["total"]) * d["value"] + n * d["instant_ev"]
        return -math.log(max(1e-12, 1 - chances(d, n)[1]))

    def steps(d: dict[str, Any], n: int) -> list[tuple[float, int, float]]:
        """The next purchases to consider, best first: gain per pound, tickets held after it, extra cost."""
        base = max(1, int(budget * 0.01 / d["price"]))
        targets = {n + 1, n + base, n + 5 * base, *(t["qty"] for t in d.get("bundles") or [] if t["qty"] > n)}
        had, paid, out = utility(d, n), cost_of(d, n), []
        for target in targets:
            if n < target <= limits[d["draw_key"]]:
                gain, extra = utility(d, target) - had, cost_of(d, target) - paid
                if gain > 0:
                    out.append((gain / max(extra, 0.001), target, extra))
        return sorted(out, reverse=True)

    by_key = {d["draw_key"]: d for d in pool}

    def fill(keys: Iterable[str]) -> dict[str, int]:
        held: dict[str, int] = {}
        ahead, spent = {k: steps(by_key[k], 0) for k in keys}, 0.0
        for _ in range(4000):
            best = None
            for key, options in ahead.items():
                fits = next((x for x in options if spent + x[2] <= budget + 1e-9), None)
                if fits and (best is None or fits[0] > best[0]):
                    best = (*fits, key)
            if best is None:
                break
            held[best[3]] = best[1]
            spent += best[2]
            ahead[best[3]] = steps(by_key[best[3]], best[1])
        return held

    def clutter(key: str, n: int) -> bool:
        return chances(by_key[key], n)[1] < 0.0005 and cost_of(by_key[key], n) < 0.02 * budget

    # Spare pennies on hopeless chances only clutter a plan, so they are dropped and that money is placed again.
    keys = set(by_key)
    held = fill(keys)
    for _ in range(4):
        spare = {k for k, n in held.items() if clutter(k, n)}
        if not spare or len(spare) == len(held):
            break
        keys -= spare
        held = fill(keys)

    # Greedy can be beaten by one big purchase when tickets are pricey; check.
    reached = sum(utility(by_key[k], n) for k, n in held.items())
    for key, d in by_key.items():
        if utility(d, limits[key]) > reached + 1e-12:
            held, reached = {key: limits[key]}, utility(d, limits[key])
    lines, miss, expected, spent = [], 1.0, 0.0, 0.0
    for key, n in held.items():
        d = by_key[key]
        (main, p), cost = chances(d, n), cost_of(d, n)
        if clutter(key, n) and len(held) > 1:
            continue
        others = min(d["projected"], d["total"])
        back = win_prob(n, others, d["total"]) * (d["value"] or 0) + n * d["instant_ev"]
        miss *= 1 - p
        expected += back
        spent += cost
        lines.append({"draw": d, "tickets": n, "cost": cost, "prob": p, "main": win_prob(n, others, d["total"], d.get("winners") or 1) if d["value"] else 0.0,
                      "instants": counts[key][1], "expected": back, "discounted": unit_price(d, n) < d["price"] - 1e-9})
    lines.sort(key=lambda r: r["prob"], reverse=True)
    alone = max(((chances(d, ticket_limit(d, budget, 1.0))[1], k) for k, d in by_key.items()), default=(0.0, None))
    return {"lines": lines, "spent": round(spent, 2), "left": round(budget - spent, 2), "prob": 1 - miss,
            "expected": expected, "considered": len(pool), "alone": alone[0], "alone_draw": by_key.get(alone[1])}


def max_out(d: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any] | None:
    """What buying every ticket you are allowed would cost and achieve."""
    if not d["scorable"] or not d["price"]:
        return None
    n = min(d["total"] - d["sold"], d.get("max_per_user") or 10**9)
    if n <= 0:
        return None
    others = min(d["projected"], d["total"] - n) if d["projected"] + n > d["total"] else d["projected"]
    p = win_prob(n, max(others, d["sold"]), d["total"], d.get("winners") or 1)
    cost = cost_of(d, n)
    back = p * (d["value"] or 0) + n * d["instant_ev"]
    return {"tickets": n, "cost": cost, "prob": p, "expected": back, "profit": back - cost}


# ======================================================================
# Learning from finished draws
# ======================================================================
def undersell_table(now: datetime | None = None) -> list[dict[str, Any]]:
    """Which sites tend to draw with tickets unsold? Best hunting grounds first."""
    now = now or db.utcnow()
    names = {s["id"]: s["name"] for s in db.load_sites()}
    groups: dict[str, dict[str, list[float]]] = {}
    for d in db.closed_draws_with_history():
        groups.setdefault(d["site_id"], {"final": [], "closing": []})["final"].append(100 * d["sold"] / d["total"])
    for d in db.active_draws():
        end = db.parse_iso(d["end_at"])
        if end and d["pct_sold"] is not None and now <= end <= now + timedelta(hours=24):
            groups.setdefault(d["site_id"], {"final": [], "closing": []})["closing"].append(d["pct_sold"])
    out = []
    for site, g in groups.items():
        values = g["final"] or g["closing"]
        out.append({"site": names.get(site, site), "avg_sold": statistics.mean(values), "draws": len(values),
                    "basis": "finished draws" if g["final"] else "draws closing within 24h"})
    return sorted(out, key=lambda r: r["avg_sold"])


def ledger_summary(entries: list[dict[str, Any]]) -> dict[str, float]:
    settled = [e for e in entries if e["outcome"] in ("won", "lost")]
    spend = sum(e["spend"] for e in entries)
    settled_spend = sum(e["spend"] for e in settled)
    winnings = sum(e["winnings"] or 0 for e in entries)  # instant wins can land before the draw
    expected_wins = sum(e["win_prob"] or 0 for e in settled)
    return {
        "spend": spend, "settled_spend": settled_spend, "winnings": winnings, "profit": winnings - spend,
        "roi": (winnings - spend) / spend if spend else 0.0,
        "wins": sum(e["outcome"] == "won" for e in settled), "expected_wins": expected_wins,
        "expected_return": sum((e["win_prob"] or 0) * (e["prize_value"] or 0) for e in settled),
        "pending": sum(e["outcome"] == "pending" for e in entries), "settled": len(settled),
        "luck": 1 - math.prod(1 - min(0.999999, e["win_prob"] or 0) for e in settled) if settled else 0.0,
    }


# ======================================================================
# Alerts (called at the end of every scan)
# ======================================================================
def raise_alerts(settings: dict[str, Any]) -> int:
    now = db.utcnow()
    enabled = {s["id"] for s in db.load_sites() if s["enabled"]}
    evaluated = evaluate(db.active_draws(enabled), settings, now)
    watched = db.watch_keys()
    count = 0
    for d in gems(evaluated, settings)[:5]:
        count += db.add_alert("gem", f"{d['title']} — {callout(d, now)}", d["draw_key"], f"gem:{d['draw_key']}")
    for search in db.searches():
        for d, how in finder.find(search["words"], evaluated, near=False):
            if how or not d["price"] and settings["hide_free"] or search["max_price"] and (d["price"] or 0) > search["max_price"]:
                continue
            if db.add_search_hit(search["id"], d["draw_key"]) and search["alert"]:
                odds = f", {one_in(d['live_prob'])} per ticket now" if d["live_prob"] else ""
                count += db.add_alert("search", f"New for “{search['words']}”: {d['title']}, {money(d['price'])} a ticket{odds}.", d["draw_key"],
                                      f"search:{search['id']}:{d['draw_key']}")
    for d in evaluated:
        if d["draw_key"] not in watched or d["hours_left"] is None:
            continue
        minutes = d["hours_left"] * 60
        for mark in (15, int(settings["sniper_window_minutes"])):
            if 0 < minutes <= mark:
                odds = f" Now {one_in(d['live_prob'])} per ticket." if d["live_prob"] else ""
                count += db.add_alert("sniper", f"{d['title']} closes in {minutes:.0f} minutes, {d.get('pct_sold') or 0:.0f}% sold.{odds}",
                                      d["draw_key"], f"sniper:{d['draw_key']}:{mark}")
                break
        if d["trend"] == "stalling":
            count += db.add_alert("stall", f"Sales have stalled on {d['title']} at {d.get('pct_sold') or 0:.0f}% sold.",
                                  d["draw_key"], f"stall:{d['draw_key']}:{now:%Y%m%d}")
    return count
