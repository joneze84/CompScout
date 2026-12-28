"""Who else is in a draw: reads one competition's published entry list, only when asked.

Usage: python entrants.py --list "bullpen|/comp?id=comp_1"

Many sites show who holds which ticket while the draw is still open. This opens that list for a
single competition, counts the tickets each person holds and keeps the totals.

Politeness: one list at a time, a pause between pages, a limit on pages, and nothing robots.txt rules out.
Privacy: only the biggest holders' names are kept, on this computer, and they are deleted when the draw closes.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import random
import re
import sys
import time
import zlib
from collections import Counter
from typing import Any
from urllib.parse import urljoin, urlparse

import database as db
import scraper

MOST_PAGES = 80     # longer lists are left alone
MOST_SECONDS = 150
NAMED = 20          # how many names are kept

# ---------------------------------------------------------------- reading what is on the page
ROWS_JS = r"""loose => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const shown = e => clean(e.innerText || e.textContent);
  const num = s => { const m = clean(s).replace(/[^\d#, ]/g, ' ').trim().match(/^#?\s*(\d[\d,]*)$/); return m ? m[1].replace(/,/g, '') : null; };
  const word = s => /\p{L}/u.test(s) && s.length <= 70;
  let best = {rows: [], counts: false};
  const offer = (rows, counts) => { if (rows.length > best.rows.length) best = {rows, counts: !!counts}; };
  for (const table of document.querySelectorAll('table')) {
    const all = [...table.rows]; if (!all.length) continue;
    const top = all.find(r => r.querySelector('th')) || all[0];
    const heads = [...top.cells].map(c => clean(c.textContent).toLowerCase());
    if (heads.some(h => /prize|reward|instant|status.*won/.test(h))) continue;
    const find = rx => heads.findIndex(h => rx.test(h));
    const user = find(/^user ?name$|^user$/), name = find(/name|entrant|customer|holder|player|^user/);
    const ticket = find(/ticket|^no\.?$|^#$|number/), entries = find(/^entries$|^tickets$/);
    const out = []; let counts = false;
    if (name >= 0 && (ticket >= 0 || entries >= 0)) {
      counts = entries >= 0 && !heads.some(h => /ticket (number|no|#)|^ticket$/.test(h)) && /^entries$/.test(heads[entries]);
      const at = counts ? entries : ticket >= 0 ? ticket : entries;
      for (const r of all) {
        if (r === top || r.cells.length <= Math.max(at, name)) continue;
        const box = r.cells[name], label = box.querySelector('span') && box.querySelector('[class*=letter]') ? box.querySelector('span') : box;
        const n = num(r.cells[at].childElementCount ? (r.cells[at].querySelector('label') || r.cells[at]).firstChild.textContent || shown(r.cells[at]) : r.cells[at].textContent);
        const who = clean(label.textContent);
        if (n && word(who)) out.push([n, who, box.dataset.userid ? 'id ' + box.dataset.userid : user >= 0 && user !== name && r.cells[user] ? clean(r.cells[user].textContent) : '']);
      }
    }
    offer(out, counts);
  }
  const grid = [...document.querySelectorAll('#entryGrid > span')].map(s => { const b = s.querySelector('b'); return b && [num(b.textContent), clean(s.textContent.slice(b.textContent.length)), '']; }).filter(r => r && r[0] && word(r[1]));
  offer(grid);
  if (loose && !best.rows.length) {  // a list page without a table: a ticket number with a name beside it, over and over
    const groups = new Map();
    for (const e of document.querySelectorAll('span, div, p, b, strong')) {
      if (e.childElementCount || !num(e.textContent)) continue;
      const row = e.parentElement, home = row && row.parentElement; if (!home || row.children.length > 6) continue;
      const rest = [...row.children].find(x => x !== e); if (!rest) continue;
      const first = rest.querySelector('b, strong') || rest, who = clean(first.textContent);
      if (!word(who) || /^(?:days?|hours?|hrs?|mins?|minutes?|secs?|seconds?|per page)$/i.test(who)) continue;
      const tag = row.tagName + '|' + row.className + '|' + home.tagName + '|' + home.className;
      if (!groups.has(tag)) groups.set(tag, []);
      groups.get(tag).push([num(e.textContent), who, '']);
    }
    for (const rows of groups.values()) if (rows.length >= 3) offer(rows);
  }
  const text = document.body.innerText, n = s => +s.replace(/,/g, '');
  const stated = [/([\d,]+) total entries/i, /showing\s+[\d,]+\s*(?:to|-|–)\s*[\d,]+\s+of\s+([\d,]+)/i, /([\d,]+) tickets?\s*·\s*page/i, /total tickets\s*:?\s*([\d,]+)/i, /^total:\s*([\d,]+)/im]
    .map(rx => text.match(rx)).find(Boolean);
  return {...best, stated: stated ? n(stated[1]) : null};
}"""

NEXT_JS = r"""() => {  // the control that shows the next part of the list
  const shown = e => e.offsetParent !== null && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && !/(^|\s)(is-)?disabled(\s|$)/.test(e.getAttribute('class') || '');
  document.querySelectorAll('[data-scout]').forEach(e => e.removeAttribute('data-scout'));
  const mark = e => { e.setAttribute('data-scout', '1'); return true; };
  const parts = [...document.querySelectorAll('.entry-tabs span[data-start]')];
  if (parts.length) { const i = parts.findIndex(p => p.classList.contains('active')); return parts[i + 1] ? mark(parts[i + 1]) : false; }
  const rws = document.querySelector('.rws-entry-list');
  if (rws) { const on = rws.querySelector('[data-rws-entry-page].is-active'), n = on && on.nextElementSibling; return n && /^\d+$/.test(n.textContent.trim()) && shown(n) ? mark(n) : false; }
  if (document.querySelector('.entry-list-parent-div')) return false;  // everything it offers is on the page already
  const far = [...document.querySelectorAll('a[rel=next], button[rel=next], [aria-label*="next" i], [wire\\:click*="nextPage"]')].filter(e => /^(A|BUTTON|SPAN)$/.test(e.tagName));
  const said = [...document.querySelectorAll('a, button')].filter(e => /^\W*next\W*$/i.test((e.innerText || '').trim()));
  const list = [...said, ...far].filter(shown).filter(e => !e.closest('[class*=carousel i], [class*=slider i], [class*=swiper i], [class*=slick i], [class*=gallery i]'));
  return list.length ? mark(list[list.length - 1]) : false;
}"""

SCROLL_JS = r"""() => {  // some lists only draw the rows in view
  const row = document.querySelector('[data-index]'); if (!row) return false;
  let box = row.parentElement; while (box && !(box.scrollHeight > box.clientHeight + 20 && /auto|scroll/.test(getComputedStyle(box).overflowY))) box = box.parentElement;
  box = box || document.scrollingElement; const was = box.scrollTop; box.scrollTop += Math.max(200, box.clientHeight * 0.7); return box.scrollTop > was + 5;
}"""

OPENERS = re.compile(r"^\W*(?:view |live |see |show )*(?:entry ?lists?|entries|ticket list|entrants|all entries)\b.{0,60}$", re.I | re.S)


def person(name: str, ident: str = "") -> str:
    """One key per person, as far as the list lets us tell people apart."""
    return ident.lower() or re.sub(r"\s*\((?:free|postal|online)[^)]*\)|[^\w@ ]", "", name.lower()).strip() or name.strip()


class ListFound:
    """The tickets read so far."""

    def __init__(self) -> None:
        self.tickets: dict[int, str] = {}   # ticket number -> person
        self.held: Counter[str] = Counter()  # for lists that give totals instead of numbers
        self.names: dict[str, str] = {}
        self.stated: int | None = None
        self.winners: list[int] = []

    def add(self, found: dict[str, Any]) -> int:
        before = len(self.tickets) + sum(self.held.values())
        for no, name, ident in found["rows"]:
            won = re.search(r"\s*[—–-]?\s*(?:winner|🏆).*$", name, re.I)
            name = name[: won.start()].strip() if won and won.start() > 1 else name
            name = re.sub(r"^[^\w@]+|[^\w@.)…']+$", "", name) or name  # icons for free entries and the like
            key = person(name, ident)
            self.names.setdefault(key, name[:60])
            if found["counts"]:
                self.held[key] = int(no)
            else:
                self.tickets[int(no)] = key
                if won:
                    self.winners.append(int(no))
        self.stated = found.get("stated") or self.stated
        return len(self.tickets) + sum(self.held.values()) - before

    def holders(self) -> Counter[str]:
        return self.held if self.held else Counter(self.tickets.values())


class Guard:
    """After the page has opened, anything asked for on the app's behalf must be allowed by robots.txt."""

    def __init__(self, sc: scraper.SiteScanner) -> None:
        self.sc, self.on, self.refused = sc, False, False

    async def start(self) -> None:
        await self.sc.context.route("**/*", self._check)
        self.on = True

    async def _check(self, route: Any) -> None:
        req = route.request
        host = urlparse(self.sc.site["url"]).netloc.removeprefix("www.")
        ours = urlparse(req.url).netloc.endswith(host)
        try:
            if self.on and ours and req.resource_type in ("xhr", "fetch", "document") and not self.sc.robots.allowed(req.url):
                self.refused = True
                await route.abort()
            else:
                await route.fallback()
        except Exception:  # the page may close while requests are in flight
            pass


def list_page(site: dict[str, Any], url: str, post: str) -> str | None:
    """The address of a site's separate list page for this competition, when its pattern is known."""
    rule = site.get("entry_list")
    if not isinstance(rule, dict):
        return None
    m = re.search(rule["from"], url)
    if not m or ("{post}" in rule["to"] and not post):
        return None
    return urljoin(site["url"], m.expand(rule["to"].replace("{post}", post)))


async def gather(page: Any, out: ListFound, loose: bool) -> int:
    """Add every row this page of the list has to show."""
    new = out.add(await page.evaluate(ROWS_JS, loose))
    if loose and new:
        for _ in range(12):
            if not await page.evaluate(SCROLL_JS):
                break
            await page.wait_for_timeout(150)
            new += out.add(await page.evaluate(ROWS_JS, loose))
    return new


async def open_list(sc: scraper.SiteScanner, d: dict[str, Any], guard: Guard, out: ListFound) -> str:
    """Bring the list into view. Returns the address it was found at."""
    page = sc.page
    await sc.open(d["url"], settle=1.8)
    found = await page.evaluate(ROWS_JS, False)
    post = await page.evaluate(r"(document.body.className.match(/\bpostid-(\d+)/) || [])[1] || ''")
    links = await page.evaluate("[...document.querySelectorAll('a[href]')].map(a => [(a.innerText || '').trim().slice(0, 60), a.href])")
    slug = urlparse(d["url"]).path.rstrip("/").rsplit("/", 1)[-1].lower()
    away = list_page(sc.site, d["url"], post)
    files = [h for t, h in links if re.search(r"/entries\.csv$", h, re.I)]
    if not away:
        away = next((h for t, h in links if slug in h.lower() and h.split("#")[0].rstrip("/") != d["url"].split("#")[0].rstrip("/")
                     and re.search(r"/(?:entries|entry-list|tickets)/?$", urlparse(h).path, re.I)), None)
    if files:
        if not sc.robots.allowed(files[0]):
            raise scraper.Blocked("robots.txt asks automated visitors not to read this list", 0)
        await asyncio.sleep(max(sc.robots.delay, 1.2))
        r = await sc.context.request.get(files[0], timeout=30_000)
        text = await r.text() if r.ok else ""
        rows = list(csv.reader(io.StringIO(text[:12_000_000])))
        heads = [h.strip().lower() for h in rows[0]] if rows else []
        no = next((i for i, h in enumerate(heads) if re.search(r"ticket|number", h)), -1)
        who = next((i for i, h in enumerate(heads) if re.search(r"name|entrant|holder", h)), -1)
        if no >= 0 and who >= 0:
            out.add({"rows": [[re.sub(r"\D", "", r[no]), r[who], ""] for r in rows[1:] if len(r) > max(no, who) and re.sub(r"\D", "", r[no])], "counts": False})
            out.stated = len(out.tickets)
        return files[0]
    if away:
        await guard.start()
        await sc.open(away, settle=2.2)
        return away
    await guard.start()
    if not found["rows"]:
        tab = page.locator("a, button, [role=tab], li, summary, h2, h3, h4, label, p").filter(has_text=OPENERS)
        for i in range(min(await tab.count(), 8)):
            t = tab.nth(i)
            try:
                href = await t.evaluate("e => (e.closest('a') || {}).href || ''", timeout=1500)
                if (href and "#" not in href and not href.startswith("javascript")) or not await t.is_visible():
                    continue
                await t.scroll_into_view_if_needed(timeout=1500)
                await t.click(timeout=1500)
                await page.wait_for_timeout(1300)
            except Exception:  # something sits on top of it, so try the next one
                continue
            if (await page.evaluate(ROWS_JS, False))["rows"]:
                break
            more = page.locator(".rws-entry-list__load").first
            if await more.count() and await more.is_visible():
                await more.click(timeout=2000)
                await page.wait_for_timeout(1800)
                break
    return d["url"]


async def read_list(sc: scraper.SiteScanner, d: dict[str, Any], progress: Any = None) -> tuple[ListFound, str, str]:
    """Read one competition's whole list. Returns what was found, where, and 'all', 'part', 'long', 'refused' or 'none'."""
    out, guard, started = ListFound(), Guard(sc), time.monotonic()
    where = await open_list(sc, d, guard, out)
    if out.tickets:
        return out, where, "all"
    page, loose = sc.page, where != d["url"]
    await gather(page, out, loose)
    size = page.locator("select").filter(has=page.locator("option", has_text=re.compile(r"^\s*(?:100|200)(?: per page)?\s*$")))
    if out.tickets and await size.count() and (out.stated or 0) > len(out.tickets):  # fewer, longer pages are easier on the site
        options = [o.strip() for o in await size.first.locator("option").all_inner_texts()]
        await size.first.select_option(label=max(options, key=lambda o: scraper.to_int(re.sub(r"\D", "", o)) or 0))
        await page.wait_for_timeout(2500)
        await gather(page, out, loose)
    first = len(out.tickets)
    if not first and not out.held:
        return out, where, "refused" if guard.refused else "none"
    sold = 0 if d.get("sold_is_estimate") else d.get("sold") or 0
    # The list's own count is newer than ours, but some pages also show counts of other things.
    whole = out.stated if out.stated and (not sold or 0.9 * sold <= out.stated <= 1.5 * sold + 20) else sold
    pages = sc.robots.pages(MOST_PAGES, MOST_SECONDS)
    more = await page.evaluate(NEXT_JS)
    ranged = await page.locator(".entry-tabs span[data-start]").count()  # each of these shows thousands
    if more and not ranged and whole > first * pages:
        return out, where, "long"
    turned = 1
    while more and not guard.refused and turned < pages and time.monotonic() - started < MOST_SECONDS and len(out.tickets) < (whole if whole == out.stated else 10**9):
        await asyncio.sleep(max(sc.robots.delay, random.uniform(0.7, 1.3)))
        await page.locator("[data-scout]").first.click(timeout=4000)
        new = 0
        for _ in range(24):
            await page.wait_for_timeout(400)
            try:
                new = await gather(page, out, loose)
            except Exception:  # the next page is still arriving
                continue
            if new or guard.refused:
                break
        turned += 1
        if progress:
            progress(len(out.tickets), whole)
        if not new:
            break
        more = await page.evaluate(NEXT_JS)
    have = len(out.tickets) or sum(out.held.values())
    if have >= (0.9 if out.held else 0.98) * whole and (whole or not more):
        return out, where, "all"
    if have >= 0.25 * whole:
        return out, where, "part"
    return out, where, "long" if have >= 20 else "refused" if guard.refused else "none"


def code(name: str) -> int:
    """Stands in for a name that is not kept, so that the same name can still be recognised."""
    return zlib.crc32(person(name).encode())


def tally(found: ListFound, names: list[str], numbers: list[int]) -> dict[str, Any]:
    """The totals to keep. `names` are the ones the person goes by, `numbers` the tickets they said are theirs."""
    held = found.holders()
    mine = Counter(found.tickets[n] for n in numbers if n in found.tickets)
    me = mine.most_common(1)[0][0] if mine else next((k for k in held if any(same_name(found.names[k], n) for n in names)), None)
    order = sorted(held.items(), key=lambda x: (-x[1], found.names[x[0]].lower()))
    people = [[found.names[k] if i < NAMED or k == me else "", n, code(found.names[k])] for i, (k, n) in enumerate(order)]
    return {"people": people, "tickets": sum(held.values()), "stated": found.stated,
            "me": next((i for i, (k, _) in enumerate(order) if k == me), None) if me else None}


def same_name(shown: str, mine: str) -> bool:
    """Is this the name on the list, allowing for a surname cut to its first letter?"""
    a, b = (re.sub(r"[^\w ]", "", x.lower()).split() for x in (shown, mine))
    if not a or not b:
        return False
    if a == b:
        return True
    return len(a) >= 2 and len(b) >= 2 and a[0] == b[0] and len(a[-1]) == 1 and b[-1].startswith(a[-1])


def find(people: list[list[Any]], names: list[str]) -> int | None:
    """Where one of these names comes in a saved list."""
    codes = {code(n) for n in names}
    return next((i for i, p in enumerate(people) if p[2] in codes or (p[0] and any(same_name(p[0], n) for n in names))), None)


def ticket_numbers(note: str | None) -> list[int]:
    return [int(x.replace(",", "")) for x in re.findall(r"\b\d{1,3}(?:,\d{3})+\b|\b\d{1,7}\b", note or "")]


async def fetch(draw_key: str) -> str:
    """Read the list for one competition and save its totals. Returns a sentence for the log."""
    from playwright.async_api import async_playwright

    row = (db.rows("SELECT * FROM draws WHERE draw_key=?", (draw_key,)) or [None])[0]
    site = next((s for s in db.load_sites() if row and s["id"] == row["site_id"]), None)
    if not row or not site:
        return "That competition is no longer listed."
    job = db.start_job("entrants", 1)
    if job is None:
        return "Another entry list is already being read."
    result: dict[str, Any] = {"state": "none"}
    try:
        async with async_playwright() as pw:
            browser = await scraper.open_browser(pw)
            try:
                async with scraper.SiteScanner(browser, site, db.get_settings(), scraper.browser_user_agent(browser.version)) as sc:
                    found, where, state = await read_list(sc, row, lambda n, of: db.update_job(job, done=min(n, of or n), total=of or n))
                result = {"state": state, "where": where}
                if state in ("all", "part"):
                    entries = [e for e in db.ledger() if e["draw_key"] == draw_key]
                    result |= tally(found, db.my_names(site["id"]), [n for e in entries for n in ticket_numbers(e["notes"])])
                elif state == "long":
                    result |= {"stated": max(found.stated or 0, row["sold"] or 0), "tickets": len(found.tickets)}
            except scraper.Blocked:
                result = {"state": "refused"}
            except Exception as exc:
                print(f"{type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
                result = {"state": "failed"}
            await browser.close()
        db.save_entrants(draw_key, result)
    finally:
        note = {"all": f"{result.get('tickets', 0):,} tickets read", "part": f"{result.get('tickets', 0):,} tickets read, not the whole list",
                "long": "The list is too long to read", "refused": "The site asks automated visitors not to read its list"}.get(result["state"], "No list found")
        db.finish_job(job, f"{site['name']}: {note}")
    return note


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Read one competition's entry list")
    ap.add_argument("--list", required=True, help="the competition to read")
    args = ap.parse_args()
    db.init_db()
    print(asyncio.run(fetch(args.list)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
