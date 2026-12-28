"""Autonomous discovery and vetting of UK competition sites.

Usage
    python discovery.py --find [--limit 15]   look for new sites and vet them
    python discovery.py --check example.co.uk vet one site
    python discovery.py --recheck             re-read the terms of enabled sites

Vetting reads a site's own terms, FAQ and home page, then sorts it into:
    contract  the T&Cs promise the draw will not be extended for low sales
    policy    the site or FAQ promises it, and the T&Cs do not contradict it
    weak      a "guaranteed" slogan, or nothing about unsold tickets
    rejected  the T&Cs allow extensions or reduced prizes for low sales, or
              forbid automated visits, or the domain is no longer a competition site

The trust score adds up checkable signals. It is a guide for deciding what to
look at, not proof that an operator is honest.
"""
from __future__ import annotations

import argparse
import asyncio
import random
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import database as db
import scraper

GOV_CODE_URL = ("https://www.gov.uk/api/content/government/publications/"
                "voluntary-code-of-good-practice-for-prize-draw-operators/"
                "voluntary-code-of-good-practice-for-prize-draw-operators")
DIRECTORIES = [
    ("PrizeInn directory", "https://prizeinn.co.uk/companies"),
    ("PrizeDrawsDaily ranking", "https://prizedrawsdaily.co.uk/best-uk-raffle-sites"),
]
SEARCH_URL = "https://html.duckduckgo.com/html/?q="
SEARCHES = [
    "uk prize competitions guaranteed draw no extensions cars cash",
    "uk pokemon tcg competitions guaranteed draw tickets",
    "uk gaming pc tech competitions guaranteed draw no extensions",
    "uk watch competitions win a rolex guaranteed draw",
    "uk win a house competition guaranteed draw date",
]
NOT_OPERATORS = re.compile(
    r"facebook|instagram|twitter|tiktok|youtube|google|apple\.com|trustpilot|loquax|moneysaving|reddit|gov\.uk|wikipedia|"
    r"which\.co|prizeinn|prizedrawsdaily|duckduckgo|amazon|ebay|bbc|gamstop|begambleaware|gamcare|theprizefinder|"
    r"competitionhunter|competitionshunter|linkedin|pinterest|companieshouse|bing\.|yahoo|feefo|weserv|cloudflare", re.I)

# ----------------------------------------------------------------- clauses
SALES = r"(?:tickets?|entries|entrants|sales|sell|sold|sell[- ]?out)"
PROMISE = [re.compile(p, re.I) for p in (
    r"(?:will not|won.t|never|do not|does not|shall not|not be)\b[^.\n]{0,70}\bextend\w*\b[^.\n]{0,170}",
    r"\bno (?:\w+ ){0,2}extensions?\b[^.\n]{0,120}",
    r"(?:drawn?|draws?|winners?|prizes?|awarded|guaranteed)\b[^.\n]{0,110}\b(?:regardless of|irrespective of|no matter|even if)\b[^.\n]{0,60}"
    + SALES + r"[^.\n]{0,60}",
    r"(?:regardless of|irrespective of|even if)\b[^.\n]{0,60}" + SALES + r"[^.\n]{0,80}(?:drawn?|draws?|take place|go(?:es)? ahead|awarded)",
    r"(?:no|not) (?:a )?minimum number of (?:entries|tickets)[^.\n]{0,150}",
    r"(?:without|not) selling out[^.\n]{0,40}(?:draw|winner)[^.\n]{0,60}",
    r"(?:we )?draw (?:them|it) any ?way[^.\n]{0,40}",
    r"(?:not|n.t|never|before) (?:\w+ ){0,3}(?:sold|sell|selling) out\b[^.\n]{0,90}(?:still|always|will)\b[^.\n]{0,40}(?:go(?:es)? ahead|take place|be drawn|draw|happen)[^.\n]{0,60}",
    r"(?:still|always) (?:go(?:es)? ahead|take place|be drawn|draw)\b[^.\n]{0,60}(?:not|n.t|regardless|even)\b[^.\n]{0,40}" + SALES + r"[^.\n]{0,40}",
    r"(?:do|will|does) not\b[^.\n]{0,90}\b(?:cancel|extend)\b[^.\n]{0,90}(?:insufficient|not enough|low|number of|lack of)[^.\n]{0,40}" + SALES + r"[^.\n]{0,40}",
)]
UNLINKED_PROMISE = re.compile(r"^(?:will not|won.t|never|do not|does not|shall not|not be)\b.*\bextend", re.I)
BREACH = [re.compile(p, re.I) for p in (
    r"[^.\n]{0,160}(?:may|right|discretion|can|could|will) (?:be |to )?(?:\w+ ){0,5}extend\w*[^.\n]{0,170}",
    r"[^.\n]{0,160}extended? (?:up to |a maximum of |no more than )?(?:\w+ )?(?:times|\d+ days)[^.\n]{0,100}",
    r"[^.\n]{0,160}(?:cancel|void|withdraw)\w*[^.\n]{0,60}minimum (?:number|amount|level)[^.\n]{0,120}",
    r"[^.\n]{0,160}\d{1,3} ?% of (?:the )?(?:\w+ ){0,3}(?:ticket|sales|revenue|proceeds|entry fees|entries)[^.\n]{0,120}",
)]
LOW_SALES = re.compile(
    r"minimum|(?:not|n.t|fail\w*|fewer|insufficient|low|lack|unless|before)\b[^.\n]{0,60}" + SALES + r"|required level|"
    r"no more than \w+ times|maximum of \d+ times|up to \w+ times|% of", re.I)
NEGATED = re.compile(r"\b(?:not|never|no|won.t|cannot|without)\b[^.\n]{0,45}\b(?:extend|cancel|void|withdraw|minimum)", re.I)
NO_BOTS = re.compile(
    r"[^.\n]{0,120}(?:(?:automated|automatic)\s+(?:means|tools?|systems?|software|scripts?|devices?|process\w*)[^.\n]{0,60}"
    r"(?:scrape|extract|harvest|collect|copy|access)|(?:not|never)[^.\n]{0,80}\bscrap(?:e|ing)\b|"
    r"use bots or other automated tools|data mining or extraction)[^.\n]{0,120}", re.I)
SLOGAN = re.compile(r"guaranteed (?:draws?|winners?)|draws? guaranteed", re.I)


def tidy(text: str, limit: int = 260) -> str:
    text = re.sub(r"\s+", " ", text).strip(" ,;:-–")
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def find_promise(text: str) -> tuple[str, bool]:
    """Return (evidence, linked to ticket sales?) for the clearest promise."""
    loose = ""
    for rx in PROMISE:
        for m in rx.finditer(text):
            snippet = m[0]
            if re.search(r"claim period|liabilit|warrant|time limit|response time", snippet, re.I):
                continue
            linked = bool(re.search(SALES + r"|lack of|minimum number", snippet, re.I))
            if linked:
                return tidy(snippet), True
            if UNLINKED_PROMISE.match(snippet) and re.search(r"clos|draw|date|competition", snippet + text[max(0, m.start() - 80):m.start()], re.I):
                return tidy(text[max(0, m.start() - 80):m.end()]), True
            loose = loose or tidy(snippet)
    return loose, False


def find_breach(text: str) -> str:
    """Find a clause letting the promoter extend, cancel or shrink for low sales."""
    for rx in BREACH:
        for m in rx.finditer(text):
            snippet = m[0]
            if NEGATED.search(snippet) or re.search(r"liab", snippet, re.I):
                continue
            if re.search(r"claim|deliver|warranty|consent|affiliate|discount|vat\b|donat|charit|odds|chance|refund", snippet, re.I) \
                    and not re.search(r"clos|draw date|promotion period", snippet, re.I):
                continue
            if LOW_SALES.search(snippet) and re.search(r"draw|clos|competition|promotion|prize", snippet, re.I):
                return tidy(snippet)
    return ""


def classify(terms: str, public: str) -> dict[str, str]:
    """Decide the guarantee level from terms text and FAQ/home-page text."""
    breach = find_breach(terms)
    if breach:
        return {"level": "rejected", "evidence": breach, "reason": "Terms allow extensions, cancellation or a reduced prize on low sales"}
    bots = NO_BOTS.search(terms)
    if bots:
        return {"level": "rejected", "evidence": tidy(bots[0]), "reason": "Terms prohibit automated visits, so it can only be browsed by hand"}
    promise, linked = find_promise(terms)
    if promise and linked:
        return {"level": "contract", "evidence": promise, "reason": "Promise written into the terms"}
    said, linked = find_promise(public)
    if said and linked:
        return {"level": "policy", "evidence": said, "reason": "Promised on the site or FAQ, not contradicted by the terms"}
    if promise or said:
        return {"level": "policy", "evidence": promise or said, "reason": "States it does not extend, without mentioning unsold tickets"}
    slogan = SLOGAN.search(public) or SLOGAN.search(terms)
    return {"level": "weak", "evidence": tidy(slogan[0]) if slogan else "",
            "reason": "Uses a guaranteed-draw slogan but never explains it" if slogan else "Says nothing about unsold tickets"}


# ----------------------------------------------------------------- signals
def company_number(text: str) -> str:
    m = re.search(r"(?:company|registration|registered|reg\.?)\s*(?:registration\s*)?(?:number|no\.?|num|#)?\s*(?:is\s*)?[:.]?\s*((?:NI|SC|OC)?\s?\d{6,8})\b",
                  text, re.I)
    if not m:
        return ""
    raw = m[1].replace(" ", "").upper()
    return raw if re.match(r"[A-Z]{2}", raw) else raw.zfill(8) if len(raw) >= 7 else ""


def gov_signatories() -> set[str]:
    """Names on GOV.UK's voluntary code for prize draw operators, squashed for matching."""
    try:
        r = requests.get(GOV_CODE_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(r.json()["details"]["body"], "lxml")
    except (requests.RequestException, KeyError, ValueError):
        return set()
    names: set[str] = set()
    head = next((h for h in soup(["h2", "h3"]) if "operator signator" in h.get_text().lower()), None)
    node = head.find_next_sibling() if head else None
    while node is not None and node.name not in ("h2", "h3"):
        for line in node.get_text("\n").split("\n"):
            for part in re.split(r"\bt/?a\b|\btrading as\b|[()]", line, flags=re.I):
                s = squash(part)
                if len(s) >= 5:
                    names.add(s)
        node = node.find_next_sibling()
    return names


def squash(name: str) -> str:
    name = re.sub(r"\b(?:ltd|limited|uk|co|com|plc|llp|the)\b", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", name)


def site_name(title: str, host: str) -> str:
    """The part of the page title that matches the web address, or a readable form of the address itself."""
    stem = re.sub(r"^(www|the)", "", host.split(".")[0]).replace("-", "")
    for part in re.split(r"\s[|–—•\-]\s|: |\|", title):
        words = re.sub(r"^(welcome to|home of|the)\s+", "", part.strip(), flags=re.I)
        plain = re.sub(r"[^a-z0-9]", "", words.lower())
        if len(plain) > 3 and (plain in stem or stem in plain) and len(plain) < len(stem) + 16:
            return tidy(words, 60)
    spaced = re.sub(r"(?<=[a-z0-9])(competitions?|comps|giveaways?|prizes?|raffles?|draws?|company|together)", r" \1", stem)
    return spaced.strip().title()


def is_signatory(names: set[str], domain: str, title: str) -> bool:
    stem = squash(re.sub(r"\.(?:co\.uk|com|uk|org|net|gg|watch|co)$", "", domain))
    options = {stem, squash(re.split(r"[|–\-:]", title)[0])}
    return any(o and len(o) >= 5 and o in names for o in options)


# --------------------------------------------------------------- one site
async def read_page(sc: scraper.SiteScanner, url: str) -> tuple[str, str]:
    await sc.open(url, settle=1.5)
    html = await sc.page.content()
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    for tag in soup(["p", "li", "div", "h1", "h2", "h3", "h4", "br", "tr", "td", "summary", "button"]):
        tag.append("\n")
    text = re.sub(r"\s*\n\s*", "\n", re.sub(r"[ \t\xa0]+", " ", soup.get_text(" ")))
    return html, re.sub(r"\n(?=[a-z])", " ", text)  # a line starting in lower case continues the last one


def guess_pattern(links: list[str], host: str) -> tuple[str, int]:
    """Work out what this site's competition addresses look like."""
    counts: dict[str, set[str]] = {}
    for link in links:
        u = urlparse(link)
        if u.netloc.removeprefix("www.") != host:
            continue
        m = re.match(r"/((?:en/)?(?:competitions?|products?|prizes?|raffles?|draws?|giveaways?|comps?|win))/([^/?#]{5,})/?$", u.path, re.I)
        if m and not re.search(r"^(?:results|winners|past|ending|instant-wins?|category|all|cars|cash|tech)$", m[2], re.I):
            counts.setdefault(m[1], set()).add(m[2])
    if not counts:
        return "", 0
    base = max(counts, key=lambda k: len(counts[k]))
    return rf"/{re.escape(base)}/[A-Za-z0-9%_.-]{{5,}}/?$", len(counts[base])


async def assess(browser: Any, ua: str, domain: str, found_via: str, signatories: set[str]) -> dict[str, Any]:
    """Read one site's public pages and return a scored candidate record."""
    domain = re.sub(r"^https?://", "", domain.strip().lower()).split("/")[0]
    url = f"https://{domain}/"
    host = domain.removeprefix("www.")
    out: dict[str, Any] = {"domain": host, "name": host, "url": url, "found_via": found_via, "level": "unchecked", "score": 0,
                           "evidence": "", "evidence_url": "", "signals": [], "listing_url": "", "checked_at": db.iso(db.utcnow())}
    signals: list[str] = out["signals"]
    site = {"id": "candidate", "name": host, "url": url, "listing_urls": [url], "link_pattern": "x"}
    try:
        async with scraper.SiteScanner(browser, site, db.get_settings(), ua) as sc:
            _, home = await read_page(sc, url)
            out["url"] = sc.page.url
            title = await sc.page.title()
            out["name"] = site_name(title, host)
            landed = urlparse(sc.page.url).netloc.removeprefix("www.")
            if scraper.HIJACK_TEXT.search(title + " " + home[:3000]) or len(home) < 250:
                out.update(level="rejected", evidence=tidy(title), score=0)
                signals.append("Not a working competition site (parked, empty or taken over)")
                return out
            await sc.page.mouse.wheel(0, 20_000)  # some footers only load once scrolled to
            await sc.page.wait_for_timeout(900)
            links = await sc.page.eval_on_selector_all("a[href]", "els => els.map(a => [a.href, (a.innerText || '').trim().slice(0, 70)])")
            if landed != host:
                signals.append(f"Redirects to {landed}")
            hrefs = [h for h, _ in links]
            pattern, count = guess_pattern(hrefs, landed)
            listing = out["url"]
            own = [(h.split("#")[0], t) for h, t in links if urlparse(h).netloc.removeprefix("www.") == landed]
            legal = [h for h, t in own if re.search(r"terms|conditions|t-?and-?c|/legal|\btnc\b|t&c", h + " " + t, re.I)]
            legal = sorted(dict.fromkeys(legal), key=lambda h: (0 if re.search(r"compet|condition", h, re.I) else 1, len(h)))[:3]
            faqs = list(dict.fromkeys(h for h, t in own if re.search(r"faq|how-it-works|how-to-play|help|code-of-practice|fair-?(?:play|draw|ness)", h + " " + t, re.I)))
            faqs = sorted(faqs, key=lambda h: 0 if re.search("faq", h, re.I) else 1 if re.search("code-of-practice|fair", h, re.I) else 2)[:3]
            pages = [(h, "terms") for h in legal or [urljoin(out["url"], "/terms-and-conditions")]] + [(h, "faq") for h in faqs]
            if count < 3:
                more = next((h for h, t in own if re.search(r"/(?:competitions|all-competitions|prizes|raffles|current-competitions|shop)/?$", h, re.I)), None)
                if more:
                    pages.append((more, "listing"))
            terms, public, sources = "", home, {}
            guesses = [] if legal else [("terms", urljoin(out["url"], p)) for p in (
                "/legal/competition-terms-conditions", "/terms-conditions", "/competition-terms", "/terms")]
            pages += [(u, k) for k, u in guesses]
            slow = sc.robots.delay > 5
            deadline = time.monotonic() + (360 if slow else 90)
            for page_url, kind in pages[:4] if slow else pages:
                if time.monotonic() > deadline:
                    signals.append("Too slow to read every page")
                    break
                if kind == "terms" and page_url in {u for _, u in guesses} and len(terms) > 3000:
                    continue
                try:
                    _, text = await read_page(sc, page_url)
                except scraper.Blocked:
                    signals.append(f"{kind.title()} page blocks automated visitors")
                    continue
                except Exception:
                    continue
                if kind == "terms":
                    if not re.search(r"clos\w+ date|promoter|entrant", text, re.I):
                        continue  # a "page not found" or an unrelated policy
                    terms += "\n" + text
                elif kind == "faq":
                    public += "\n" + text
                else:
                    hrefs = await sc.page.eval_on_selector_all("a[href]", "els => els.map(a => a.href)")
                    p2, c2 = guess_pattern(hrefs, landed)
                    if c2 > count:
                        pattern, count, listing = p2, c2, page_url
                sources[page_url] = text
    except scraper.Blocked as exc:
        out.update(level="rejected", evidence=str(exc))
        signals.append("Blocks automated visitors, so it can only be browsed by hand")
        return out
    except Exception as exc:
        out.update(level="unchecked", evidence=f"Could not be reached ({type(exc).__name__})")
        return out

    # Menus and banners repeat on every page. Only words unique to the terms page count as terms.
    shared = set(home.split("\n"))
    verdict = classify("\n".join(line for line in terms.split("\n") if line not in shared), public)
    if len(terms) < 1500 and verdict["level"] == "weak":
        verdict = {"level": "unchecked", "evidence": "", "reason": "The terms page could not be read, so check it by hand"}
    out.update(level=verdict["level"], evidence=verdict["evidence"], listing_url=listing)
    signals.append(verdict["reason"])
    probe = verdict["evidence"].rstrip("…")[:50]
    out["evidence_url"] = next((u for u, t in sources.items() if probe and probe in re.sub(r"\s+", " ", t)), legal[0] if legal else out["url"])
    if len(terms) < 1500:
        signals.append("Terms could not be read in full")
    everything = terms + "\n" + public
    score = {"contract": 40, "policy": 28, "weak": 8}.get(verdict["level"], 0)
    number = company_number(everything)
    checks = [
        (bool(number), 12, f"UK company number {number}", "No UK company number found"),
        (bool(re.search(r"post(?:al|card)|free entry (?:route|method)|by (?:first|second) class", everything, re.I)), 12,
         "Free postal entry route", "No free postal route found"),
        (is_signatory(signatories, host, out["name"]), 14, "Signed the government's prize draw code", ""),
        (bool(re.search(r"\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b", everything)), 6, "UK address shown", ""),
        (bool(re.search(r"/(?:winners|results|draw-results|entry-lists?)", " ".join(hrefs), re.I)), 6, "Publishes winners or results", ""),
        (count >= 3, 6, f"{count} live competitions found", "Few competitions found on the listing page"),
        (bool(re.search(r"\d\s*%\s*sold|\d\s*/\s*\d{2,}|tickets? (?:left|remaining|sold)", home, re.I)), 4, "Shows ticket sales", ""),
    ]
    for good, points, yes, no in checks:
        if good:
            score += points
            signals.append(yes)
        elif no:
            signals.append(no)
    out["score"] = 0 if verdict["level"] == "rejected" else min(100, score)
    out["link_pattern"] = pattern
    if pattern:
        signals.append(f"pattern:{pattern}")
    return out


# ------------------------------------------------------------- finding new
def known_domains() -> set[str]:
    return {urlparse(s["url"]).netloc.removeprefix("www.") for s in db.load_sites()}


def slug_to_domain(slug: str) -> str | None:
    """'prizeparadise-co-uk' → 'prizeparadise.co.uk'"""
    slug = re.sub(r"^https?-+(?:www-)?|^www-", "", slug)
    for ending in ("-co-uk", "-org-uk", "-com", "-uk", "-net", "-gg"):
        if slug.endswith(ending) and len(slug) > len(ending) + 3:
            return slug[: -len(ending)] + ending.replace("-", ".")
    return None


def gather() -> list[tuple[str, str]]:
    """Collect unseen domains from public directories and a search engine."""
    ua = scraper.browser_user_agent("140.0")
    headers = {"User-Agent": ua, "Accept-Language": "en-GB,en;q=0.9"}
    found: dict[str, str] = {}

    def add(domain: str | None, via: str) -> None:
        if domain:
            domain = domain.lower().removeprefix("www.").strip("/")
            if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", domain) and not NOT_OPERATORS.search(domain):
                found.setdefault(domain, via)

    for name, url in DIRECTORIES:
        try:
            if not scraper.fetch_robots(url, ua).allowed(url):
                continue
            html = requests.get(url, headers=headers, timeout=20).text
        except requests.RequestException as exc:
            print(f"{name}: unavailable ({type(exc).__name__})")
            continue
        before = len(found)
        for slug in re.findall(r'href="/companies/([a-z0-9-]+)"', html):
            add(slug_to_domain(slug), name)
        for domain in re.findall(r"trustpilot\.com/review/([a-z0-9.-]+)", html):
            add(domain, name)
        print(f"{name}: {len(found) - before} sites")
    try:
        search_ok = scraper.fetch_robots(SEARCH_URL, ua).allowed(SEARCH_URL)
    except Exception:
        search_ok = False
    for query in SEARCHES if search_ok else []:
        try:
            r = requests.get(SEARCH_URL + requests.utils.quote(query), headers=headers, timeout=15)
        except requests.RequestException:
            break
        if r.status_code != 200:
            print("Web search declined automated queries; using directories only")
            break
        before = len(found)
        for a in BeautifulSoup(r.text, "lxml").select("a.result__a"):
            href = a.get("href", "")
            target = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            add(urlparse(target).netloc, "Web search")
        print(f"Search “{query}”: {len(found) - before} new")
        import time
        time.sleep(random.uniform(2, 4))
    return list(found.items())


async def vet(domains: list[tuple[str, str]], kind: str = "discovery") -> list[dict[str, Any]]:
    from playwright.async_api import async_playwright

    job = db.start_job(kind, len(domains))
    if job is None:
        print("Discovery is already running.")
        return []
    results: list[dict[str, Any]] = []
    signatories = await asyncio.to_thread(gov_signatories)
    try:
        async with async_playwright() as pw:
            browser = await scraper.open_browser(pw)
            ua = scraper.browser_user_agent(browser.version)
            gate = asyncio.Semaphore(5)

            async def one(domain: str, via: str) -> None:
                async with gate:
                    try:
                        c = await asyncio.wait_for(assess(browser, ua, domain, via, signatories), timeout=480)
                    except asyncio.TimeoutError:
                        c = {"domain": domain, "name": domain, "url": f"https://{domain}/", "found_via": via, "level": "unchecked",
                             "score": 0, "evidence": "Took too long to respond", "signals": [], "checked_at": db.iso(db.utcnow())}
                    results.append(c)
                    if kind != "recheck":
                        db.save_candidate(c)
                    db.update_job(job, done=len(results), message=f"{domain}: {c['level']}")
                    print(f"{domain:38} {c['level']:9} {c['score']:3}  {tidy(c['evidence'], 110)}", flush=True)

            await asyncio.gather(*(one(d, v) for d, v in domains))
            await browser.close()
        good = sum(c["level"] in ("contract", "policy") for c in results)
        db.finish_job(job, f"Checked {len(results)} site(s), {good} with a guaranteed-draw promise")
    except Exception as exc:
        db.finish_job(job, f"Failed: {type(exc).__name__}: {str(exc)[:160]}")
        raise
    return results


def add_site(candidate: dict[str, Any], enabled: bool = True) -> str:
    """Turn a vetted candidate into a scanned site. Refuses sites that failed vetting."""
    if candidate["level"] not in ("contract", "policy"):
        raise ValueError("Only sites with a guaranteed-draw promise can be added")
    sites = db.load_sites()
    host = candidate["domain"]
    if host in known_domains():
        return next(s["id"] for s in sites if urlparse(s["url"]).netloc.removeprefix("www.") == host)
    site_id = re.sub(r"[^a-z0-9]", "", host.split(".")[0])[:24]
    while any(s["id"] == site_id for s in sites):
        site_id += "x"
    pattern = next((s.split(":", 1)[1] for s in candidate["signals"] if s.startswith("pattern:")), "")
    sites.append({
        "id": site_id, "name": candidate["name"] or host, "url": candidate["url"],
        "listing_urls": [candidate["listing_url"] or candidate["url"]],
        "link_pattern": pattern or r"/(?:competitions?|products?|prizes?|raffles?|draws?)/[A-Za-z0-9%_.-]{5,}/?$",
        "categories": ["Other"], "default_category": "Other", "enabled": enabled, "guarantee": candidate["level"],
        "evidence": tidy(candidate["evidence"], 220), "terms_url": candidate["evidence_url"] or candidate["url"],
        "verified": db.utcnow().strftime("%Y-%m-%d"), "added_by": "discovery"})
    db.save_sites(sites)
    db.set_candidate_status(host, "added")
    return site_id


def recheck_enabled() -> int:
    """Re-read the terms of every enabled site and warn if a promise has gone."""
    sites = {urlparse(s["url"]).netloc.removeprefix("www."): s for s in db.load_sites()
             if s["enabled"] and not s.get("list_only")}
    results = asyncio.run(vet([(h, "recheck") for h in sites], "recheck"))
    changed = 0
    for c in results:
        site = sites[c["domain"]]
        if c["level"] == "rejected":
            changed += 1
            db.add_alert("terms", f"{site['name']}: terms need another look. {c['signals'][0] if c['signals'] else ''} “{tidy(c['evidence'], 160)}”",
                         None, f"terms:{site['id']}:{db.utcnow():%Y%m%d}")
    return changed


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Find and vet UK competition sites")
    ap.add_argument("--find", action="store_true")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--check", help="comma-separated domains to vet")
    ap.add_argument("--recheck", action="store_true")
    args = ap.parse_args()
    db.init_db()
    if args.check:
        asyncio.run(vet([(d, "Added by you") for d in args.check.split(",") if d.strip()]))
    elif args.recheck:
        print(f"{recheck_enabled()} site(s) need attention")
    else:
        done = known_domains() | {c["domain"] for c in db.candidates() if c["level"] != "unchecked"}
        fresh = [(d, v) for d, v in gather() if d not in done]
        random.shuffle(fresh)
        fresh.sort(key=lambda x: x[1] != "Web search")
        print(f"{len(fresh)} unvetted sites known; checking {min(args.limit, len(fresh))} now")
        if fresh:
            asyncio.run(vet(fresh[: args.limit]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
