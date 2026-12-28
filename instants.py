"""Reads the instant-win prizes listed on a competition page.

Every site lays its list out differently. The layouts understood here are:
    counters   a prize name with "8 of 10 remaining", "2/5 won" or "Tickets left: 3" under it, or with the count above it
    numbers    one row per winning ticket: ticket number, prize, and a winner or "Win now"
    text       a plain list such as "10 x £250 Cash"
    headline   only a grand total, such as "20,073 total prizes, 15,023 available"

Winners' names on those pages are used to tell a won prize from an open one and
are never stored.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
MONEY = re.compile(r"£\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?:\s?(k|m(?!\s?&\s?s\b))(?!\w))?(?!\w)", re.I)  # "£25 M&S voucher" is not 25 million
BARE_MONEY = re.compile(r"^£\s?[\d,]+(?:\.\d{1,2})?$")
PENCE = re.compile(r"(?<![\d.£])(\d{1,2})p\b", re.I)

LEFT_OF = re.compile(rf"^{NUM}\s*(?:/|of)\s*{NUM}\s*(?:prizes?\s*|tickets?\s*)?(?:left|remain(?:ing|s)?|available|to be won)\b", re.I)
LEFT_OUT_OF = re.compile(rf"^{NUM}\s*(?:left|remaining|available)\s*(?:out )?of\s*{NUM}$", re.I)
WON_OF = re.compile(rf"^{NUM}\s*(?:/|of)\s*{NUM}\s*(?:prizes?\s*)?(?:won|found|claimed|gone|taken)\b", re.I)
LEFT_ONLY = re.compile(rf"^(?:tickets?|prizes?|wins?)?\s*(?:left|remaining)\s*:\s*{NUM}$", re.I)
LEFT_PAIR = re.compile(rf"^(?:tickets?|prizes?|wins?)?\s*(?:left|remaining)\s*:\s*{NUM}\s*(?:/|(?:out )?of)\s*{NUM}$", re.I)
TOTAL_LINE = re.compile(rf"^total\s*:\s*{NUM}$", re.I)
FEW_LEFT = re.compile(rf"^(?:over |about )?{NUM}\s*left$", re.I)
INTRO = re.compile(r"^win the second you buy|·\s*updated \d", re.I)  # a line over a list where each count is printed above its prize
ONE = re.compile(r"^(to be|already) won!?$", re.I)
INLINE = re.compile(rf"^(?P<name>.*[^\W\d_].*?)\s*[-–:(|]?\s*(?P<count>{NUM}\s*(?:/|of)\s*{NUM}\s*(?:left|remaining|available|won|found|claimed))\)?$", re.I)

HEADING = re.compile(r"^(?:all |the |view |our |list of )*instant[- ]?(?:wins?|win prizes?|prizes?|win list)\W*$", re.I)
SKIP = re.compile(
    r"^(?:physical prize|digital prize|cash prize|site credit prize|check ticket numbers?|view (?:tickets?|numbers?|winners?)|show (?:more|all)|"
    r"\d[\d,]*\s*(?:won|left|remaining|found|claimed)|total (?:prizes|winners)\s*:.*|total\s*:\s*[\d,]+|or £[\d,.]+ (?:cash|credit).*|winning tickets?.*|image|\W+)$", re.I)
OPEN = re.compile(r"^(?:win now!?|prize available!?|available!?|unclaimed|not (?:yet )?(?:won|claimed|found)|still to be won|up for grabs|unwon|to be won|yet to be won|tbc|-)$", re.I)
FURNITURE = re.compile(  # words around a list that are not prizes
    r"^(?:number of winners|instant[- ]win|max\b|maximum\b|total prizes|total value|winners?$|won$|sold$|ends? in|tickets?$|per person|prize$|winner:|"
    r"tickets? (?:sold|remaining|available)|about the|how it works|draws? on|days?$|hrs?$|hours?$|mins?$|minutes?$|secs?$|seconds?$)|"
    r"\bquantity$|\d\s*% ?sold|^\d[\d,]*\s*/\s*\d[\d,]*$|tickets? per (?:person|user)|win instantly when|prizes revealed|^(?:an account|password|username.*|remember me)$", re.I)
TICKET = re.compile(r"^#?\s?(\d[\d,]{0,8})$")
STOP = re.compile(
    r"^(?:check out (?:these|our) other|you might also like|you may also like|related (?:competitions|products)|other competitions|more competitions|"
    r"latest competitions|all entries|entry list|company address|quick links|follow us)\b", re.I)


def number(text: str) -> int:
    return int(text.replace(",", ""))


def worth(name: str) -> float | None:
    """The pounds written in a prize's name."""
    m = MONEY.search(name)
    if m:
        return float(m[1].replace(",", "")) * {"k": 1_000, "m": 1_000_000}.get((m[2] or "").lower(), 1)
    m = PENCE.search(name)
    return int(m[1]) / 100 if m else None


def kind_of(name: str, site_words: Iterable[str] = ()) -> str:
    """cash, credit, tickets or item: what a prize really is.

    Several sites pay in their own money ("Vortex Cash", "10p Cosmetic Cash"),
    which can only be spent on more tickets, so that counts as credit.
    """
    low = name.lower()
    if re.search(r"\bcredits?\b|\bwallet\b|play again|\bpoints\b|\bsite cash\b|bonus cash|\bcoins\b(?<!silver coins)(?<!gold coins)", low):
        return "credit"
    if any(re.search(rf"\b{re.escape(w)}\s+(?:cash|bucks|money)\b", low) for w in site_words):
        return "credit"
    if re.search(r"\btickets?\b|free (?:entry|entries|goes?|play|spins?)\b|\bentries\b|\b(?:spin|try|go|roll|scratch|drop|play) again\b|"
                 r"\b(?:extra|another|bonus) (?:spin|go|play|roll|turn|scratch|drop)s?\b|\bre-?spins?\b", low):
        return "tickets"
    if re.search(r"[a-z]{3,} (?:of (?:your )?choice )?or (?:your choice or )?(?:£[\d,.]+k? )?(?:tax[- ]?free )?cash\b", low):
        return "item"
    if re.search(r"\bcash\b|tax[- ]?free|bank transfer|paypal", low) or BARE_MONEY.match(name.strip()) or re.search(r"[-–] ?£[\d,.]+$", low):
        return "cash"
    return "item"


def to_lines(text: str) -> list[str]:
    text = text.replace("\r", "").replace("\xa0", " ")
    out = []
    for line in text.split("\n"):
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            out.append(line)
    return out


def tidy_name(name: str) -> str:
    name = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B50]+", " ", name)
    return re.sub(r"\s+", " ", name).strip(" -–:|*•·")[:90]


def readable(name: str) -> bool:
    return bool(re.search(r"[A-Za-z0-9£]", name)) and len(name) <= 140 and not FURNITURE.search(name)


def from_counters(lines: list[str], tickets: set[int]) -> tuple[list[dict[str, Any]], tuple[int, int] | None]:
    """Prizes with their own "N of M remaining" line, and a grand total if the page shows one the same way."""
    hits: list[tuple[int, int, int | None]] = []
    single = sum(bool(ONE.match(x)) for x in lines) >= 3  # "To be won" or "Already won" under each prize
    ready: list[dict[str, Any]] = []
    for i, line in enumerate(lines):
        m = LEFT_OF.match(line) or LEFT_OUT_OF.match(line) or LEFT_PAIR.match(line)
        if m:
            left, total = number(m[1]), number(m[2])
        elif m := WON_OF.match(line):
            left, total = number(m[2]) - number(m[1]), number(m[2])
        elif m := LEFT_ONLY.match(line):
            left = number(m[1])  # some pages put "Total: 4" on a line just before it
            total = next((number(t[1]) for x in reversed(lines[max(0, i - 3):i]) if (t := TOTAL_LINE.match(x))), None)
        elif single and (m := ONE.match(line)):
            left, total = int(m[1].lower() == "to be"), 1
        else:
            m = INLINE.match(line) if len(line) < 150 else None
            if m:
                c = m["count"]
                inner = LEFT_OF.match(c) or WON_OF.match(c)
                if inner:
                    a, b = number(inner[1]), number(inner[2])
                    if a <= b and b not in tickets:
                        ready.append({"n": tidy_name(m["name"]), "t": b, "l": a if LEFT_OF.match(c) else b - a, "v": None})
            continue
        if (total is None or 0 <= left <= total) and (total if total is not None else left) not in tickets:
            hits.append((i, left, total))
    title_line = next((i for i, x in enumerate(lines) if HEADING.match(x) and sum(h[0] > i for h in hits) >= max(1, 0.5 * len(hits))), -1)
    hits = [h for h in hits if h[0] > title_line]
    under = bool(hits) and len(hits) > 1 and bool(INTRO.search(lines[max(0, hits[0][0] - 1)]))
    if under:  # prizes with no total of their own say only "467 left"
        hits = sorted(hits + [(i, number(m[1]), None) for i, x in enumerate(lines) if i > hits[0][0] and (m := FEW_LEFT.match(x))])
    loose = [i for i, _, total in hits if total is None]
    if len(loose) == 1 and re.match(r"tickets?\b", lines[loose[0]], re.I):
        hits = [h for h in hits if h[0] != loose[0]]  # a lone "Tickets remaining: 928,990" counts tickets, not prizes
    if not hits:
        return ready, None

    def above(i: int) -> str:
        for j in range(i - 1, max(-1, i - 5), -1):
            if not SKIP.match(lines[j]):
                return lines[j]
        return ""

    def below(i: int) -> str:
        for j in range(i + 1, min(len(lines), i + 4)):
            if not SKIP.match(lines[j]):
                return lines[j]
        return ""

    # Some sites print the price above the counter and the name below it.
    flipped = sum(bool(BARE_MONEY.match(above(i))) and not BARE_MONEY.match(below(i)) for i, _, _ in hits) > 0.6 * len(hits) and len(hits) > 1
    grand, prizes = None, ready
    for i, left, total in hits:
        name, value = below(i) if under else above(i), None
        if flipped and not under:
            value, name = worth(name), below(i)
        heading = HEADING.match(name) or len(name) > 140 or re.search(r"if your (?:ticket )?numbers? match|instant wins? available", name, re.I)
        if heading and total and len(hits) > 1:
            grand = grand or (left, total)
            continue
        if re.match(r"check your ticket", name, re.I):
            name = "Mystery prize"
        if LEFT_OF.match(name) or WON_OF.match(name) or not name:
            continue
        if FURNITURE.search(name):
            continue
        prizes.append({"n": tidy_name(name) if readable(name) else "Unnamed prize", "t": total, "l": left, "v": value})
    summed = next((p for p in prizes if len(prizes) > 2 and p["t"] and re.search(r"\bprizes$", p["n"], re.I)
                   and p["t"] >= sum(q["t"] or 0 for q in prizes if q is not p)), None)
    if summed:  # "LEEDS UNITED PRIZES 595/745 to be won" counts the whole list under it
        prizes.remove(summed)
        grand = grand or (summed["l"], summed["t"])
    return prizes, grand


def from_numbers(raw: str, lines: list[str]) -> list[dict[str, Any]]:
    """Prizes listed one row per winning ticket number."""
    out: list[dict[str, Any]] = []

    def add(name: str, open_now: bool) -> None:
        if readable(name) and not TICKET.match(name):
            out.append({"n": tidy_name(name), "t": 1, "l": int(open_now), "v": None})

    if sum(bool(re.search(r"^(?:\d+|an?) (?:second|minute|min|hour|day)s? ago$", x, re.I)) for x in lines) >= 2:
        return []  # a list of who entered and when, not of prizes

    # A real table keeps its columns apart with tabs: ticket, (picture), prize, winner.
    head = re.search(r"(?im)^[^\n]*\bticket\b[^\n]*\bprize\b[^\n]*\b(?:winner|status)\b[^\n]*$", raw)
    if head:
        for row in raw[head.end():].split("\n"):
            cells = [c.strip() for c in row.split("\t")]
            if len(cells) >= 3 and TICKET.match(cells[0]):
                filled = [c for c in cells[1:] if c]
                if filled:
                    winner = cells[-1]
                    add(filled[0], not winner or bool(OPEN.match(winner)) or winner == filled[0])
        if len(out) >= 2:
            return out
        out.clear()

    columns = next((i for i, x in enumerate(lines) if re.search(r"^ticket (?:no|number)s?\b", x, re.I)
                    and re.search(r"prize[\s\S]{0,30}winner", "\n".join(lines[i:i + 3]), re.I)), None)
    start = columns if columns is not None else next((i if HEADING.match(x) else max(0, i - 2) for i, x in enumerate(lines) if HEADING.match(x) or OPEN.match(x)), None)
    if start is None:
        return []
    end = next((i for i in range(start + 1, len(lines)) if STOP.match(lines[i])), len(lines))
    part = lines[start:end]
    rows = [i for i, x in enumerate(part) if TICKET.match(x)]
    gaps = [b - a for a, b in zip(rows, rows[1:])]
    if len(rows) < 2:
        return []
    if columns is not None:
        for k, i in enumerate(rows):  # ticket, prize, then a name only if it has been won
            nxt = rows[k + 1] if k + 1 < len(rows) else i + 2
            if i + 1 < len(part) and not TICKET.match(part[i + 1]) and nxt - i <= 4:
                add(part[i + 1], nxt - i == 2)
        return out if len(out) >= 2 else []
    # Three lines a row, over and over. Loose numbers elsewhere on a page do not repeat like that.
    if sum(g == 3 for g in gaps) < max(1, 0.6 * len(gaps)):
        return []
    marks = [i for i, x in enumerate(part) if OPEN.match(x)]
    if sum(i + 2 in rows for i in marks) >= sum(i - 2 in rows for i in marks):  # state, prize, ticket
        for i in rows:
            if i >= 2 and not TICKET.match(part[i - 1]) and not TICKET.match(part[i - 2]):
                add(part[i - 1], bool(OPEN.match(part[i - 2])))
    else:  # ticket, prize, state
        for i in rows:
            if i + 2 < len(part) and not TICKET.match(part[i + 1]):
                add(part[i + 1], bool(OPEN.match(part[i + 2])))
    return out if len(out) >= 2 and marks else []


def from_text(lines: list[str], sure: bool = True) -> list[dict[str, Any]]:
    """Prizes typed into the description, such as "10 x £250 Cash". Nobody updates these, so what is left is unknown."""
    out, first = [], None
    for i, line in enumerate(lines):
        m = re.match(rf"^[^\w£]*{NUM}\s*[x×]\s*(£?.{{2,80}})$", line, re.I) or re.match(rf"^[^\w£]*(?:\W*){NUM}\s*[x×]\s*(£?.{{2,80}})$", line, re.I)
        if not m or re.search(r"\bend\b|main|runner|tickets?:? ?£|^\d+$", m[2], re.I):
            continue
        if number(m[1]) and (worth(m[2]) is not None or number(m[1]) > 1):
            out.append({"n": tidy_name(m[2]), "t": number(m[1]), "l": None, "v": None})
            first = i if first is None else first
    if out and not sure and not any(re.search(r"instant|scratch", x, re.I) for x in lines[max(0, first - 15):first + 1]):
        return []  # what comes in the box, such as "2 x batteries"
    return out if len(out) >= 3 else []


def headline(text: str, tickets: set[int]) -> dict[str, Any]:
    """Grand totals printed away from any list."""
    out: dict[str, Any] = {}
    m = re.search(rf"{NUM}\s*\n?\s*total (?:instant )?prizes\s*\n\s*{NUM}\s*\n?\s*(?:available|left|remaining)", text, re.I)
    if m:
        return {"total": number(m[1]), "left": number(m[2])}
    m = re.search(rf"available prize\(?s?\)?\s*:\s*{NUM}\s*\n?\s*won prize\(?s?\)?\s*:\s*{NUM}", text, re.I)
    if m:
        return {"left": number(m[1]), "total": number(m[1]) + number(m[2])}
    m = re.search(rf"total (?:instants?|instant (?:wins|prizes))\s*:?\s*\n?\s*{NUM}(?!\s*%)", text, re.I)
    if m:
        out["total"] = number(m[1])
        found = re.search(r"% ?instants? found\s*:?\s*\n?\s*(\d{1,3})\s*%", text, re.I)
        if found:
            out["left"] = round(number(m[1]) * (1 - int(found[1]) / 100))
        return out
    if re.search(r"instant|scratch", text, re.I):
        m = re.search(rf"total prizes\s*:?\s*\n?\s*{NUM}(?!\s*%)", text, re.I)
        if m and number(m[1]) >= 10:
            out["total"] = number(m[1])
            pool = re.search(r"total value\s*:?\s*\n?\s*£\s?([\d,]+(?:\.\d+)?)", text, re.I)
            if pool:
                out["pool"] = float(pool[1].replace(",", ""))
            return out
    m = re.search(rf"{NUM}\s*instant wins?\s*(?:left|remaining)", text, re.I)
    if m:
        out["left"] = number(m[1])
    m = re.search(rf"(?:^|\n|[^\w£,.]){NUM}\s*\+?\s*(?:x\s*)?\n?\s*instant[- ]?(?:win )?(?:prizes?|wins)\b(?!\s*(?:left|remaining|competition|prize pool))", text, re.I)
    if m and re.search(r"\bin[ \n]?$", text[:m.start(1)], re.I) and 2024 <= number(m[1]) <= 2040:
        m = None  # "Win £2,027 in 2027 instant wins" names a year
    if m and number(m[1]) >= 2 and number(m[1]) not in tickets:
        out["total"] = number(m[1])
    return out


def read(title: str, raw: str, site: str = "", hidden: str = "", total: int | None = None, sold: int | None = None) -> dict[str, Any]:
    """All that a page says about its instant wins: {prizes, total, left, pool, source}.

    total and sold are the competition's own ticket figures, so its ticket
    counter is never read as a prize.
    """
    tickets = {n for n in (total, total - sold if total and sold is not None else None) if n and n >= 50}
    site_words = [w for w in re.split(r"[^a-z0-9]+", site.lower()) if len(w) > 2 and w not in ("the", "competitions", "prize", "prizes", "win", "tax", "free")]
    if not re.search(r"instant|scratch|win now|prizes? remaining|every ticket|prize\(s\)", title + "\n" + raw, re.I):
        return {}
    grand = None
    for text in (raw, hidden):
        if not text:
            continue
        lines = to_lines(text)
        cut = next((i for i, x in enumerate(lines) if i > 25 and STOP.match(x) and len(x) < 60), len(lines))
        before = lines[:cut]
        prizes, found = from_counters(before, tickets)
        grand = grand or found
        source = "counters"
        if not prizes:
            prizes, source = from_numbers(text, before), "numbers"
        if not prizes:
            at = next((i for i, x in enumerate(before) if re.search(r"instant", x, re.I)), 0)
            prizes, source = from_text(before[at:], bool(re.search(r"instant|scratch", title, re.I))), "text"
        if prizes:
            break
    else:
        prizes, source = [], "headline"

    merged: dict[tuple[str, float | None], dict[str, Any]] = {}
    for p in prizes:
        if re.search(r"\b(?:end|main|final|auto) ?(?:prize|draw)\b", p["n"], re.I) and not re.search(r"instant", p["n"], re.I):
            continue  # some sites list the final draw's prize along with the instant ones
        p["v"] = p["v"] if p["v"] is not None else worth(p["n"])
        p["k"] = kind_of(p["n"], site_words)
        old = merged.get((p["n"].lower(), p["v"]))
        if old:
            for f in ("t", "l"):
                old[f] = None if old[f] is None or p[f] is None else old[f] + p[f]
        else:
            merged[(p["n"].lower(), p["v"])] = dict(p)
    rows = sorted(merged.values(), key=lambda p: -(p["v"] if p["v"] is not None else 0))

    out: dict[str, Any] = {"source": source}
    totals, lefts = [p["t"] for p in rows], [p["l"] for p in rows]
    if rows and None not in totals:
        out["total"] = sum(totals)
    if rows and None not in lefts:
        out["left"] = sum(lefts)
    top = headline(title + "\n" + "\n".join(to_lines(raw)), tickets)
    if grand:
        top["left"], top["total"] = grand
    # A page may list only its first few hundred prizes, so a bigger grand total wins.
    if top.get("total", 0) > out.get("total", 0):
        if top["total"] >= out.get("left", 0):
            if "left" in top:
                out["left"] = min(top["left"], top["total"])
            elif out.get("total", 0) >= 0.5 * top["total"] and "left" in out:
                out["left"] = round(top["total"] * out["left"] / out["total"])
            elif "total" in out:
                out.pop("left", None)  # too little of the list is shown to say how many are left
            out["total"] = top["total"]
    elif "left" in top and "left" not in out:
        out["left"] = top["left"]
    if out.get("total") is not None and out.get("left", 0) > out["total"]:
        out["left"] = out["total"]
    if top.get("pool"):
        out["pool"] = top["pool"]
    elif rows and all((p["v"] is not None or p["k"] == "tickets") and p["t"] is not None for p in rows) and out.get("total") == sum(totals):
        # "Free entry to our £5,000 draw" is worth a ticket, not £5,000.
        out["pool"] = round(sum(p["v"] * p["t"] for p in rows if p["k"] != "tickets"), 2)
    if rows:
        out["prizes"] = rows
    return out if out.get("total") or out.get("left") or rows else {}
