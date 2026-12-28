"""Learn from finished draws: how full they were, and what winners held.

Usage: python entry_lists.py [--max 10] [--sites bullpen,paragon]

Some sites publish the full entry list of every finished draw. This reads them
to answer two questions:
  * How many tickets really sell by the close? (improves the projected odds)
  * How many tickets did winners hold, compared with everyone else?

Privacy: entry lists contain people's names. Names are only used in memory, to
count how many tickets belong to the same person. Only totals are stored.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import random
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

import database as db
import scraper

BUCKETS = [("1 ticket", 1, 1), ("2–5", 2, 5), ("6–20", 6, 20), ("21–50", 21, 50), ("Over 50", 51, 10**9)]
MAX_LIST = 5000  # beyond this, shortened names such as "David C." merge different people


# ---------------------------------------------------------------- the maths
def holder_stats(tickets: list[tuple[int, str]], winners: list[int]) -> dict[str, Any]:
    """Summarise a list of (ticket number, name). Returns totals only, no names."""
    owner = {no: re.sub(r"\s*\(.*?\)|[^a-z ]", "", name.lower()).strip() for no, name in tickets}
    held = Counter(owner.values())
    sold = len(owner)
    out: dict[str, Any] = {"sold": sold, "entrants": len(held), "largest": max(held.values(), default=0)}
    out["buckets"] = [{"label": label, "tickets": sum(n for n in held.values() if low <= n <= high),
                       "entrants": sum(low <= n <= high for n in held.values()), "wins": 0} for label, low, high in BUCKETS]
    won = [held[owner[w]] for w in winners if w in owner]
    if won and sold:
        out["winner_tickets"] = sum(won) / len(won)
        mean = sum(n * n for n in held.values()) / sold  # a random ticket's owner holds this many on average
        out["expected_tickets"] = mean
        out["variance"] = (sum(n**3 for n in held.values()) / sold - mean * mean) / len(won)
        for n in won:
            for b, (_, low, high) in zip(out["buckets"], BUCKETS):
                b["wins"] += low <= n <= high
    return out


def summary(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Combine many draws: do winners hold more tickets than chance predicts?"""
    used = [r for r in records if r.get("winner_tickets") and r.get("expected_tickets")]
    if not used:
        return None
    observed = sum(r["winner_tickets"] for r in used) / len(used)
    expected = sum(r["expected_tickets"] for r in used) / len(used)
    spread = (sum(max(0.0, r["variance"] or 0) for r in used) ** 0.5) / len(used)
    z = (observed - expected) / spread if spread else 0.0
    held = sorted(r["winner_tickets"] for r in used)
    table = []
    for i, (label, _, _) in enumerate(BUCKETS):
        part = [r["buckets"][i] for r in used if r.get("buckets")]
        wins, share = sum(b["wins"] for b in part), 0.0
        for r in used:
            if r.get("buckets"):
                share += r["buckets"][i]["tickets"] / r["sold"] * max(1, sum(b["wins"] for b in r["buckets"]))
        table.append({"label": label, "wins": wins, "expected": share, "entrants": sum(b["entrants"] for b in part)})
    return {"draws": len(used), "observed": observed, "expected": expected, "z": z, "median": held[len(held) // 2],
            "average_holding": sum(r["sold"] for r in used) / sum(r["entrants"] for r in used), "table": table}


# --------------------------------------------------------------- reading sites
def number(text: str) -> int:
    return int(re.sub(r"\D", "", text) or 0)


def key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def when(text: str) -> str | None:
    """A past date such as '26/12/2026, 21:15' or 'Dec 26, 2026 8:00 pm'."""
    m = re.search(r"(\d{1,2})/(\d{1,2})/(20\d\d)(?:,?\s+(\d{1,2}):(\d{2}))?", text)
    if m:
        day, month, year, hour, minute = int(m[1]), int(m[2]), int(m[3]), int(m[4] or 20), int(m[5] or 0)
    else:
        m = re.search(scraper.MONTH_RX + r"\s+(\d{1,2}),?\s+(20\d\d)(?:\s+(\d{1,2}):(\d{2})\s*(am|pm))?", text, re.I)
        if not m:
            return None
        month, day, year = scraper.MONTHS[m[1].lower()[:3]], int(m[2]), int(m[3])
        hour = (int(m[4]) % 12 + (12 if m[6].lower() == "pm" else 0)) if m[4] else 20
        minute = int(m[5] or 0)
    try:
        return db.iso(datetime(year, month, day, hour, minute, tzinfo=scraper.UK).astimezone(timezone.utc))
    except ValueError:
        return None


async def soup_of(sc: scraper.SiteScanner, url: str, settle: float = 1.5) -> BeautifulSoup:
    await sc.open(url, settle=settle)
    return BeautifulSoup(await sc.page.content(), "lxml")


async def bullpen(sc: scraper.SiteScanner, known: set[str], limit: int) -> list[dict[str, Any]]:
    page = await soup_of(sc, "https://bullpencompetitions.com/results")
    todo: dict[str, tuple[int, str]] = {}
    for a in page.select('a[href*="entries?id="]'):
        ref, card = urljoin("https://bullpencompetitions.com/", a["href"]), a.parent
        text = card.get_text(" ", strip=True) if card else ""
        m = re.search(r"([\d,]+)\s*entries", text, re.I)
        if ref not in known and m and 10 <= number(m[1]) <= MAX_LIST:
            todo.setdefault(ref, (number(m[1]), re.split(r"\s+drawn\s+\d", text, flags=re.I)[0]))
    # Half the newest, half the biggest, so both small and large draws are represented
    newest = list(todo)[: limit - limit // 2]
    biggest = sorted((r for r in todo if r not in newest), key=lambda r: -todo[r][0])[: limit // 2]
    out = []
    for ref in newest + biggest:
        s = await soup_of(sc, ref, 0.8)
        tickets, winners = [], []
        for row in s.select("tr"):
            cells = [c.get_text(" ", strip=True) for c in row.select("td")]
            if len(cells) == 2 and cells[0].isdigit():
                no, name = int(cells[0]), cells[1]
                if re.search(r"—\s*winner", name, re.I):
                    winners.append(no)
                tickets.append((no, re.sub(r"\s*—\s*winner.*", "", name, flags=re.I)))
        text = s.get_text(" ", strip=True)
        total = re.search(r"Total:\s*([\d,]+)", text, re.I)
        if tickets and (not total or abs(number(total[1]) - len(tickets)) <= 1):
            out.append({"ref": ref, "title": todo[ref][1][:160], "drawn_at": when(text), **holder_stats(tickets, winners)})
    return out


async def paragon(sc: scraper.SiteScanner, known: set[str], limit: int) -> list[dict[str, Any]]:
    from pypdf import PdfReader

    base = "https://www.paragoncompetitions.co.uk"
    results = (await soup_of(sc, base + "/draw-results/")).get_text("\n", strip=True)
    flat = re.sub(r"\s*\n\s*", " ", results)
    winning: dict[str, list[int]] = {}
    for m in re.finditer(r"(?:Verified Result|20\d\d|Draw Video)\s+((?:(?!Verified Result|Ticket #).){6,170}?):\s+[^:#]{3,50}?\s*-\s*Ticket #\s*(\d+)", flat):
        winning.setdefault(key(m[1])[:60], []).append(int(m[2]))
    out: list[dict[str, Any]] = []
    for page_no in range(1, 6):
        if len(out) >= limit:
            break
        page = await soup_of(sc, base + ("/entry-lists/" if page_no == 1 else f"/entry-lists/page/{page_no}/"))
        for a in page.select('a[href$=".pdf"]'):
            ref, box = a["href"], a.find_parent("div", class_="card-body")
            head = box.find(["h3", "h4", "h5"]) if box else None
            title = head.get_text(" ", strip=True) if head else ""
            wins = winning.get(key(title)[:60])
            if ref in known or not title or not wins or len(out) >= limit or not sc.robots.allowed(ref):
                continue
            await asyncio.sleep(max(sc.robots.delay, random.uniform(1.2, 2.4)))
            try:
                r = await asyncio.to_thread(requests.get, ref, headers={"User-Agent": sc.ua}, timeout=30)
                if r.status_code != 200 or len(r.content) > 6_000_000:
                    continue
                text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r.content)).pages)
            except Exception as exc:  # one damaged PDF must not stop the rest
                print(f"  skipped {ref} ({type(exc).__name__})", file=sys.stderr)
                continue
            tickets = [(int(m[1]), m[2]) for m in re.finditer(r"^\s*(\d{1,6})\s+([^\d\n]{2,60}?)\s*$", text, re.M)]
            total = re.search(r"Total:\s*([\d,]+)", text)
            if tickets and total and abs(number(total[1]) - len(tickets)) <= max(1, 0.01 * len(tickets)) and len(tickets) <= MAX_LIST:
                out.append({"ref": ref, "title": title[:160], "drawn_at": when(text), **holder_stats(tickets, wins[:1])})
    return out


async def revcomps(sc: scraper.SiteScanner, known: set[str], limit: int) -> list[dict[str, Any]]:
    """Published ticket totals for finished draws. The lists themselves are split over many pages, so are not read."""
    out, now = {}, db.utcnow()
    for url in ("https://www.revcomps.com/past-entry-lists", "https://www.revcomps.com/ticket-numbers"):
        await sc.open(url, settle=2)
        for tab in ("Live draw", "Auto draw"):
            button = sc.page.get_by_role("button", name=re.compile(f"^{tab}", re.I)).first
            if await button.count():
                await button.click(timeout=3000)
                await sc.page.wait_for_timeout(1500)
            for obj in sc.json_objects + scraper.embedded_objects(await sc.page.content()):
                if obj.get("total") and obj.get("sold") is not None and obj.get("end") and obj["end"] < now and obj["slugs"]:
                    ref = f"https://www.revcomps.com/ticket-numbers/{obj['slugs'][0]}"
                    if ref not in known:
                        out[ref] = {"ref": ref, "title": obj["title"][:160], "drawn_at": db.iso(obj["end"]),
                                    "total": obj["total"], "sold": obj["sold"]}
    return list(out.values())


async def hobbycomps(sc: scraper.SiteScanner, known: set[str], limit: int) -> list[dict[str, Any]]:
    page = await soup_of(sc, "https://www.hobbycomps.co.uk/results/")
    refs = dict.fromkeys(urljoin("https://www.hobbycomps.co.uk/results/", a["href"]) for a in page.select('a[href*="entry-lists/?"]'))
    out = []
    for ref in [r for r in refs if r not in known][:limit]:
        s = await soup_of(sc, ref, 0.8)
        text = s.get_text(" ", strip=True)
        cap = re.search(r"M\w* Tickets? Count:?\s*([\d,]+)", text)
        sold = re.search(r"P\w+ Tickets? Count:?\s*([\d,]+)", text)
        end = re.search(r"End Date:?\s*(.{10,30})", text, re.I)
        name = s.select_one("h1, h2")
        if cap and sold:
            out.append({"ref": ref, "title": name.get_text(" ", strip=True)[:160] if name else "", "total": number(cap[1]),
                        "sold": number(sold[1]), "drawn_at": when(end[1]) if end else None})
    return out


async def chasethehits(sc: scraper.SiteScanner, known: set[str], limit: int) -> list[dict[str, Any]]:
    page = await soup_of(sc, "https://chasethehits.com/winners")
    refs = dict.fromkeys(urljoin("https://chasethehits.com/", a["href"]) for a in page.select('a[href*="entry-list?c="]'))
    out = []
    for ref in [r for r in refs if r not in known][:limit]:
        s = await soup_of(sc, ref, 0.8)
        m = re.search(r"([\d,]+) of ([\d,]+) tickets? issued", s.get_text(" ", strip=True), re.I)
        head = s.select_one("h1")
        if m and re.search(r"winning ticket", s.get_text(" "), re.I):
            out.append({"ref": ref, "title": head.get_text(" ", strip=True)[:160] if head else "", "sold": number(m[1]), "total": number(m[2])})
    return out


READERS = {"bullpen": bullpen, "paragon": paragon, "revcomps": revcomps, "hobbycomps": hobbycomps, "chasethehits": chasethehits}


async def update(limit: int = 10, only: list[str] | None = None) -> int:
    from playwright.async_api import async_playwright

    db.init_db()
    sites = {s["id"]: s for s in db.load_sites() if s["enabled"] and s["id"] in READERS and (not only or s["id"] in only)}
    job = db.start_job("lists", len(sites))
    if job is None:
        print("Past results are already being read.")
        return 0
    added = done = 0
    known = {r["ref"] for r in db.rows("SELECT ref FROM past_draws")}
    settings = db.get_settings()
    try:
        async with async_playwright() as pw:
            browser = await scraper.open_browser(pw)
            ua = scraper.browser_user_agent(browser.version)

            async def one(site_id: str) -> None:
                nonlocal added, done
                try:
                    async with scraper.SiteScanner(browser, sites[site_id], settings, ua) as sc:
                        found = await READERS[site_id](sc, known, limit)
                    for rec in found:
                        db.save_past_draw({**rec, "site_id": site_id})
                    added += len(found)
                    note = f"{sites[site_id]['name']}: {len(found)} past draws added"
                except Exception as exc:  # one site failing must not lose the others
                    note = f"{sites[site_id]['name']}: {type(exc).__name__}: {(str(exc) or 'no detail').splitlines()[0][:140]}"
                done += 1
                print(note, flush=True)
                db.update_job(job, done=done, message=note)

            await asyncio.gather(*(one(s) for s in sites))
            await browser.close()
        db.finish_job(job, f"Added {added} past draws")
    except Exception as exc:
        db.finish_job(job, f"Failed: {type(exc).__name__}: {str(exc)[:160]}")
        raise
    return added


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Read published results and entry lists")
    ap.add_argument("--max", type=int, default=10, help="lists to read per site")
    ap.add_argument("--sites")
    args = ap.parse_args()
    asyncio.run(update(args.max, args.sites.split(",") if args.sites else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
