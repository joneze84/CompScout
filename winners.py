"""Results for the competitions in My entries: who won, with which ticket, and how many tickets they held.

Usage: python winners.py            check every entry whose draw has passed
       python winners.py --draw "bullpen|/comp?id=comp_1"

The winner is looked for on the competition's own page first, then on the site's results page. Their
tickets are counted from the published entry list, when there is one.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import date, timedelta
from typing import Any

import database as db
import entrants
import scraper

NAME = r"(?P<name>[^\W\d_](?:[^\W\d_]|[ .'’\-…*]){1,44}?|@?[^\W_][\w.\-*]{2,28}\*{0,4}(?: \([\w.]+\))?)"  # a person's name, or a username
TICKET = r"(?:(?:(?:with|winning)\s+)*ticket\s*(?:number|no\.?|num)?\s*[:#]*\s*|#\s*)(?P<no>\d[\d,]*)(?!\d)"
JOIN = r"[^\w£$€#@]*"  # spaces, dashes, brackets and emoji
LEAD = r"(?:view entry list|main prize|main winner|draw winner|end prize|winners?(?:\s+\d{1,2}\b)?|won by|congrat\w*|drawn\s[^\n]{4,30}\n|to|name)"
TOWN = r"(?:(?:\s+from\s+|,\s*|\s+[-–]\s+)[^\n\d£#:·•]{2,40}?)?"
END = r"(?=\s*(?:\n|$|[,·•|]|with\b))"
AFTER = re.compile(r"^" + JOIN + r"(?:" + LEAD + JOIN + r")*" + NAME + TOWN + JOIN + TICKET, re.I)
TICKET_FIRST = re.compile(r"^" + JOIN + TICKET + JOIN + NAME + END, re.I)
SAYS_WINNER = re.compile(r"\b(?:won by|winner)\b(?:\s*:\s*|[ ]*\n\s*|\s+)" + NAME + END, re.I)
DRAWN = re.compile(r"^[^\n]*\n\s*" + NAME + TOWN + r"\s*[·•]\s*drawn\b", re.I)
BEFORE = re.compile(r"(?:^|[\n.!?#\d])" + JOIN + NAME + r"(?:\s+from\s+[^\n\d£]{2,40}?)?\s+(?:won(?: the| a| an)?|draw winner|main winner|main prize winner|wins)" + JOIN + r"$", re.I)
NAME_TICKET = re.compile(r"(?:^|\n)" + JOIN + NAME + TOWN + JOIN + TICKET + JOIN + r"(?:prize" + JOIN + r")?$", re.I)
NAME_LINE = re.compile(r"\n[ ]*" + NAME + TOWN + r"[ ]*\n\s*" + JOIN + r"$", re.I)
ON_PAGE = [re.compile(rx, re.I) for rx in (
    r"\bwinner" + JOIN + NAME + JOIN + TICKET,
    r"\bwinner name\s+ticket number\s+(?:draw date\s+)?" + NAME + r"\s+(?P<no>\d[\d,]*)\b",
    r"\bmain winner" + JOIN + NAME + r"(?=\n|$|" + JOIN + TICKET + r")",
    r"\bcongrat\w*" + JOIN + NAME + JOIN + r"(?P<no>\d[\d,]*)\b(?=" + JOIN + r"winner)",
    r"\bwon by" + JOIN + NAME + r"\s*\n\s*draw date\s*\n[^\n]*\n\s*ticket number\s*\n\s*(?P<no>\d[\d,]*)",
    r"\bwon by" + JOIN + NAME + r"(?=\n|$|" + JOIN + TICKET + r")",
    r"^" + JOIN + r"winner\s*[:\-–]\s*" + NAME + r"\s*$",
)]
NOT_A_NAME = re.compile(r"\b(?:tickets?|draw|drawn|prizes?|winners?|entry|entries|competitions?|results?|announced|picked|picking|chosen|instant|main|will|your|our|the|is|to be|name|number|"
                        r"date|contact|account|log ?in|how|faqs?|home|view|live|cash|for|of|and|more|details|video|soon|pending|sold|out|previous|recent|all|not yet|winning|hash(?:es)?|certified|copy)\b", re.I)


def squash(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, with where each one came from, so titles match whatever their punctuation."""
    out, at = [], []
    for i, c in enumerate(text):
        if c.isalnum():
            out.append(c.lower()[:1])
            at.append(i)
    return "".join(out), at


def ok_name(name: str | None) -> str | None:
    name = re.sub(r"\s+", " ", name or "").strip(" -–:,.'’") if name else ""
    if re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)|(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?|yesterday|today|verify|copy|auto\w*", name, re.I):
        return None
    return name if 2 <= len(name) <= 45 and not NOT_A_NAME.search(name) and re.search(r"[^\W\d_]{2}|^[A-Z] [A-Z]$", name) else None


def number(text: str | None) -> int | None:
    return int(text.replace(",", "")) if text else None


def add(found: list[tuple[str, int | None]], name: str | None, no: str | None) -> None:
    good = ok_name(name)
    if good and not any(good.lower() == n.lower() and (number(no) == t or number(no) is None) for n, t in found):
        found.append((good, number(no)))


def on_own_page(text: str) -> list[tuple[str, int | None]]:
    """The winner as shown on the competition's own page. Instant winners are listed separately, so are left out."""
    text = re.sub(r"[ \t\u200b\ufe0f]+", " ", text)
    cuts = re.finditer(r"\n\W*(?:instant (?:wins?|prizes?|winners?)|(?:previous|past|recent) winners|related|other competitions|more competitions|check out these)\b", text, re.I)
    top = text[: next((m.start() for m in cuts if m.start() > 400), 9000)]  # earlier ones are the page's menu
    found: list[tuple[str, int | None]] = []
    for rx in ON_PAGE:
        for m in rx.finditer(top):
            add(found, m["name"], m.groupdict().get("no"))
        if found:
            break
    return found[:20]


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DATE = re.compile(r"\b(?P<d1>\d{1,2})(?:st|nd|rd|th)?(?: of)? (?P<m1>" + "|".join(MONTHS) + r")[a-z]*\.?,?(?: (?P<y1>20\d\d))?\b"
                  r"|\b(?P<m2>" + "|".join(MONTHS) + r")[a-z]*\.? (?P<d2>\d{1,2})(?:st|nd|rd|th)?\b,?(?: (?P<y2>20\d\d))?"
                  r"|\b(?P<d3>\d{1,2})[/.-](?P<m3>\d{1,2})[/.-](?P<y3>(?:20)?\d\d)\b"
                  r"|\b(?:(?P<ago>\d{1,2}|a|an) (?P<unit>minute|min|hour|hr|day|week|month)s? ago|(?P<word>yesterday|today))\b", re.I)


def day_of(m: re.Match[str], today: date) -> date | None:
    """The day a date on a results page stands for. A date with no year is the most recent one."""
    if m["word"]:
        return today - timedelta(days=m["word"].lower() == "yesterday")
    if m["ago"]:
        n = int(m["ago"]) if m["ago"].isdigit() else 1
        return today - timedelta(days=n * {"day": 1, "week": 7, "month": 30}.get(m["unit"].lower(), 0))
    latest, day = today + timedelta(days=2), int(m["d1"] or m["d2"] or m["d3"])
    month = int(m["m3"]) if m["m3"] else MONTHS.index((m["m1"] or m["m2"]).lower()) + 1
    year = m["y1"] or m["y2"] or m["y3"]
    try:
        if year:
            day_given = date(int(year) + (2000 if len(year) == 2 else 0), month, day)
            return day_given if day_given <= latest else None  # results aren't in the future, so this is part of a title
        guess = date(today.year, month, day)
        return guess if guess <= latest else date(today.year - 1, month, day)
    except ValueError:
        return None


def right_day(text: str, first: int, last: int, days: tuple[date, date], today: date) -> bool:
    """Whether a result was drawn when this competition was. The same title is often drawn again and again."""
    above = next((d for d in (day_of(m, today) for m in reversed(list(DATE.finditer(text, max(0, first - 6000), first)))) if d), None)
    below = next((d for d in (day_of(m, today) for m in DATE.finditer(text, last, last + 170)) if d), None)
    seen = [d for d in (above, below) if d]
    return not seen or any(days[0] <= d <= days[1] for d in seen)


TOWN_LINE = re.compile(TICKET + r"\s*\n[^\n]{0,40}\n\s*" + NAME + r"\s+[-–]\s+[^\n\d£#:]{2,40}\n\s*" + JOIN + r"$", re.I)


def beside(before: str, after: str) -> tuple[str, str | None] | None:
    """The name and ticket next to one title. Sites put them after it, before it, or either side."""
    no = lambda text: (lambda t: t["no"] if t else None)(re.search(TICKET, text, re.I))
    line = re.search(r"[\n:]", after[:120])  # the list's title can run on a little longer than ours
    rest = after[line.end():] if line and not no(after[:line.end()]) else ""
    for text in filter(None, (after, rest)):
        for rx in (AFTER, TICKET_FIRST):
            m = rx.match(text)
            if m and ok_name(m["name"]):
                return m["name"], m["no"]
    m = BEFORE.search(before)
    if m and ok_name(m["name"]):
        return m["name"], no(after[:110])
    for m in SAYS_WINNER.finditer(after[:170]):
        if ok_name(m["name"]):
            return m["name"], no(after[:200])
    m = DRAWN.match(after)
    if m and ok_name(m["name"]):
        return m["name"], no(before[-60:])
    own = re.match(r"[^\n]*(?:\n[^\n]{2,45})?\n?\s*" + TICKET, after, re.I)  # its ticket follows, so one before belongs to another title
    m = NAME_TICKET.search(before) if not own else None
    if m and ok_name(m["name"]):
        return m["name"], m["no"]
    m = TOWN_LINE.search(before) if not own else None
    if m and ok_name(m["name"]):
        return m["name"], m["no"]
    m = NAME_LINE.search(before) if re.match(JOIN + TICKET, after, re.I) else None
    return (m["name"], no(after[:40])) if m and ok_name(m["name"]) else None


def on_results_page(title: str, text: str, days: tuple[date, date] | None = None, today: date | None = None) -> list[tuple[str, int | None]]:
    """The winner as shown beside this competition's title in a list of results, drawn between two days if they're given."""
    text = re.sub(r"[ \t\u200b\ufe0f]+", " ", text)
    flat, at = squash(text)
    want, _ = squash(title)
    if len(want) < 6:
        return []
    found: list[tuple[str, int | None]] = []
    start = flat.find(want)
    if start < 0 and len(want) > 30:  # some lists shorten long titles, and some add to them
        want = want[:30]
        start = flat.find(want)
    while start >= 0 and len(found) < 20:
        end = start + len(want) * (2 if flat.startswith(want, start + len(want)) else 1)  # some print the title twice
        first, last = at[start], at[end - 1] + 1
        got = beside(text[max(0, first - 110):first].rstrip("£$€#@"), text[last:last + 220])
        if got and (not days or right_day(text, first, last, days, today or date.today())):
            add(found, *got)
        start = flat.find(want, start + len(want))
    return found


def about(entry: dict[str, Any], found: list[tuple[str, int | None]], names: list[str]) -> list[dict[str, Any]]:
    """Mark a winner who looks like the person using the app: the same ticket number, or the same name."""
    mine = set(entrants.ticket_numbers(entry["notes"]))
    return [{"name": n, "ticket": t, "me": "ticket" if t and t in mine else "name" if any(entrants.same_name(n, x) for x in names) else ""} for n, t in found]


def drawn_between(entry: dict[str, Any]) -> tuple[date, date] | None:
    """The days this draw's result could carry: from the draw on, or from when it was entered if it sold out and could be drawn early."""
    drawn, entered = db.parse_iso(entry["draw_at"]), db.parse_iso(entry.get("entered_at"))
    if not drawn:
        return None
    early = entered if entered and entry.get("total") and (entry.get("sold") or 0) >= entry["total"] else None
    return min(early or drawn, drawn).astimezone(scraper.UK).date(), drawn.astimezone(scraper.UK).date() + timedelta(days=6)


async def look(sc: scraper.SiteScanner, entry: dict[str, Any], results: dict[str, str]) -> tuple[list[tuple[str, int | None]], str | None]:
    """Find the winner of one competition. `results` keeps a results page that was already opened this time."""
    try:
        await sc.open(entry["url"], settle=1.8)
        found = on_own_page(await sc.page.evaluate("document.body.innerText"))
        if found:
            return found, entry["url"]
    except scraper.Blocked:
        raise
    except Exception as exc:  # finished competitions are often taken down
        print(f"  {type(exc).__name__} opening {entry['url']}", file=sys.stderr)
    page = sc.site.get("results_url")
    if not page:
        return [], None
    if page not in results:
        await sc.open(page, settle=2.2)
        results[page] = await sc.page.evaluate("document.body.innerText")
    return on_results_page(entry["title"], results[page], drawn_between(entry)), page


def held_by(saved: dict[str, Any] | None, found: entrants.ListFound | None, name: str, ticket: int | None) -> tuple[int | None, int | None]:
    """How many tickets the winner had, and out of how many. Goes by ticket number when it can, then by name."""
    if found and (found.tickets or found.held):
        held = found.holders()
        key = found.tickets.get(ticket or -1) or next((k for k in held if entrants.same_name(found.names[k], name) or entrants.same_name(name, found.names[k])), None)
        return (held[key] if key else None), sum(held.values())
    if saved and saved["people"]:
        code = entrants.code(name)
        hit = next((p for p in saved["people"] if p[2] == code or (p[0] and (entrants.same_name(p[0], name) or entrants.same_name(name, p[0])))), None)
        return (hit[1] if hit else None), saved["tickets"]
    return None, None


async def check(only: str | None = None, every: bool = False) -> int:
    from playwright.async_api import async_playwright

    due = [e for e in db.results_due(every=every or bool(only)) if not only or e["draw_key"] == only]
    sites = {s["id"]: s for s in db.load_sites()}
    due = [e for e in due if e["site_id"] in sites]
    if not due:
        print("No results to check.")
        return 0
    job = db.start_job("results", len(due))
    if job is None:
        print("Results are already being checked.")
        return 0
    got = done = 0
    try:
        async with async_playwright() as pw:
            browser = await scraper.open_browser(pw)
            ua = scraper.browser_user_agent(browser.version)

            async def one(site_id: str) -> None:
                nonlocal got, done
                site, pages = sites[site_id], {}
                try:
                    async with scraper.SiteScanner(browser, site, db.get_settings(), ua) as sc:
                        for e in [x for x in due if x["site_id"] == site_id]:
                            found, place = ([], None) if site.get("list_only") else await look(sc, e, pages)
                            whole = None
                            if found and site.get("entry_list"):
                                try:
                                    whole, _, state = await asyncio.wait_for(entrants.read_list(sc, e), 170)
                                    whole = whole if state == "all" else None
                                except Exception as exc:  # the winner is still worth telling
                                    print(f"  no list: {type(exc).__name__}", file=sys.stderr)
                            winners = about(e, found, db.my_names(site_id))
                            for w in winners:
                                w["held"], w["of"] = held_by(db.entrants(e["draw_key"]), whole, w["name"], w["ticket"])
                            db.save_result(e["draw_key"], winners, place)
                            got += bool(winners)
                            if winners:
                                tell(e, winners)
                            done += 1
                            db.update_job(job, done=done, message=f"{site['name']}: {'found' if winners else 'not shown yet'}")
                except Exception as exc:
                    print(f"{site['name']}: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
                    for e in [x for x in due if x["site_id"] == site_id]:
                        db.save_result(e["draw_key"], None, None)

            await asyncio.gather(*(one(s) for s in dict.fromkeys(e["site_id"] for e in due)))
            await browser.close()
        db.finish_job(job, f"Found {got} of {len(due)} results")
    except Exception as exc:
        db.finish_job(job, f"Failed: {type(exc).__name__}: {str(exc)[:160]}")
        raise
    print(f"Found {got} of {len(due)} results")
    return got


def sentence(w: dict[str, Any]) -> str:
    """Won by Sarah T, ticket 1,204, who appears to have had 40 of the 2,000 tickets."""
    text = f"Won by {w['name']}" + (f" with ticket {w['ticket']:,}" if w["ticket"] else "")
    if w.get("held"):
        text += f", who appears to have had {w['held']:,} ticket{'s' * (w['held'] != 1)}" + (f" of {w['of']:,}" if w.get("of") else "")
    return text + "."


def tell(entry: dict[str, Any], winners: list[dict[str, Any]]) -> None:
    me = next((w for w in winners if w["me"]), None)
    if me:
        how = "Your ticket number was drawn" if me["me"] == "ticket" else "The winner has your name"
        db.add_alert("won", f"You may have won {entry['title']}. {how}. Check the site, then record it in My entries.", entry["draw_key"], f"result:{entry['draw_key']}")
    else:
        more = f" and {len(winners) - 1} other{'s' * (len(winners) > 2)}" if len(winners) > 1 else ""
        text = sentence(winners[0]) if not more else f"Won by {winners[0]['name']}{more}."
        db.add_alert("result", f"{entry['title']}: {text}", entry["draw_key"], f"result:{entry['draw_key']}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Check results for the competitions you entered")
    ap.add_argument("--draw", help="just this one")
    ap.add_argument("--now", action="store_true", help="every result still missing, even ones looked for a moment ago")
    args = ap.parse_args()
    db.init_db()
    asyncio.run(check(args.draw, args.now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
