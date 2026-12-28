"""Polite, self-healing scraper for public prize-competition listings.

Usage
    python scraper.py --all                 scan every enabled site
    python scraper.py --sites revcomps,ukcc scan selected sites
    python scraper.py --draws KEY,KEY       refresh individual draws (sniper mode)

How it stays welcome: one request at a time per site with random pauses,
robots.txt obeyed, images/video/trackers not downloaded, and an automatic
cool-down whenever a site answers 403/429 or shows a bot check. It presents
ordinary UK browser headers but never tries to defeat a block.

Extraction runs in layers, each filling gaps left by the one before:
    1. data embedded in the page (Next.js, Nuxt, JSON-LD, JSON responses)
    2. the visible competition cards, read with text patterns
    3. the competition's own page, for totals, caps, bundles and instant wins
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
import unicodedata
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any, Iterator
from urllib.parse import parse_qsl, unquote, urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import database as db
import instants
from categories import VEHICLE, categorise

UK = ZoneInfo("Europe/London")
KEEP_PARAMS = ["id", "c", "slug", "p"]
BLOCK_TYPES = {"image", "media", "font"}
BLOCK_HOSTS = re.compile(
    r"google-analytics|googletagmanager|doubleclick|facebook\.(?:com|net)|tiktok|hotjar|clarity\.ms|"
    r"klaviyo|sentry|intercom|posthog|bloomreach|snapchat|pinterest|bing\.com|trustpilot", re.I)
# Shared file stores that security software warns about. Nothing the app reads is kept there, so its browser can't reach them.
FLAGGED_STORES = ("tigrisfiles.io",)
FLAGGED = re.compile("|".join(re.escape(h) for h in FLAGGED_STORES), re.I)
ROBOT_TEXT = re.compile(r"not a robot|are you (?:a )?(?:human|robot)|verify(?:ing)? (?:that )?you", re.I)
BLOCKED_TEXT = re.compile(
    r"access (?:blocked|denied)|just a moment|verify(?:ing)? you are human|attention required|"
    r"unusual traffic|enable javascript and cookies to continue|proof of work|^verifying\b|checking your browser|"
    r"security check|are you (?:a )?(?:human|robot)", re.I)
HIJACK_TEXT = re.compile(r"\b(?:online casino|slot sites?|sports ?betting|domain (?:is )?for sale|maybe for sale)\b", re.I)


# ======================================================================
# robots.txt (the standard-library parser ignores * and $ wildcards)
# ======================================================================
class Robots:
    def __init__(self, text: str = "") -> None:
        self.rules: list[tuple[int, bool, re.Pattern[str]]] = []
        self.delay = 0.0
        groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        body: list[tuple[str, str]] = []
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (p.strip() for p in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if body:
                    groups.append((agents, body))
                    agents, body = [], []
                agents.append(value.lower())
            elif key in ("allow", "disallow", "crawl-delay"):
                body.append((key, value))
        if agents:
            groups.append((agents, body))
        for names, rules in groups:
            if "*" not in names:
                continue
            for key, value in rules:
                if key == "crawl-delay":
                    try:
                        self.delay = min(120.0, float(value))
                    except ValueError:
                        pass
                elif value:
                    pattern = re.escape(value).replace(r"\*", ".*")
                    if pattern.endswith(r"\$"):
                        pattern = pattern[:-2] + "$"
                    self.rules.append((len(value), key == "allow", re.compile(pattern)))

    def pages(self, wanted: int, seconds: int = 150) -> int:
        """How many extra pages to open in one visit. Sites that ask for long gaps get fewer, spread over later checks."""
        return wanted if self.delay <= 5 else max(1, min(wanted, int(seconds // self.delay)))

    def allowed(self, url: str) -> bool:
        u = urlparse(url)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        hits = [(n, ok) for n, ok, rx in self.rules if rx.match(path)]
        return max(hits)[1] if hits else True


def fetch_robots(url: str, user_agent: str) -> Robots:
    base = "{0.scheme}://{0.netloc}".format(urlparse(url))
    try:
        r = requests.get(base + "/robots.txt", headers={"User-Agent": user_agent}, timeout=12)
        if r.status_code == 200 and "<html" not in r.text[:400].lower():
            return Robots(r.text)
    except requests.RequestException:
        pass
    return Robots()


# ======================================================================
# Text parsing
# ======================================================================
NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
MONEY = r"£\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?:\s?(k|m(?!\s?&\s?s\b)|mil|million)(?!\w))?(?!\w)"
MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
MONTH_RX = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TIME_RX = r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)|(\d{1,2}):(\d{2})(?!\s*[:\d])"


def to_int(text: str) -> int:
    return int(text.replace(",", ""))


def to_money(amount: str, unit: str | None = None) -> float:
    value = float(amount.replace(",", ""))
    unit = (unit or "").lower()
    return value * (1_000 if unit == "k" else 1_000_000 if unit.startswith("m") else 1)


def clean_text(text: str) -> str:
    text = unescape(text or "").replace("\u00a0", " ").replace("\u200b", "").replace("\u2060", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def clean_title(text: str) -> str:
    text = re.sub(r"\s+", " ", clean_text(text))
    text = re.sub(r"[\U0001D400-\U0001D7FF]", lambda m: unicodedata.normalize("NFKC", m[0]), text)  # fancy lettering, so searches can find it
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B50\u23F0-\u23FA]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—|•·:")
    text = re.sub(r"^(?:\d?clone\s*-?\s*)+", "", text, flags=re.I)
    text = re.sub(r"^closing (?:today|tomorrow|(?:on )?\w+day) \d{1,2}(?:[:.]\d\d)?\s?[ap]m\s+", "", text, flags=re.I)
    text = re.sub(r"\s*\bodds: ?1 in [\d.,]+\b.*$", "", text, flags=re.I)
    text = re.sub(r"^only [\d,]+ (?:tickets|entries)\W+(?=\w{3})", "", text, flags=re.I)
    return text[:180]


def line_before(text: str, pos: int) -> str:
    """The rest of the line before pos; if there is none, a short label line above it."""
    same = text[text.rfind("\n", 0, pos) + 1:pos].lower()
    if same.strip():
        return same
    above = text[:pos].rstrip().rsplit("\n", 1)[-1].lower().strip()
    return above if len(above) <= 18 and not re.search(r"\d", above) else ""


def parse_price(text: str) -> tuple[float | None, bool]:
    """Return (ticket price, True if the page labelled it as the ticket price)."""
    m = re.search(r"current price is:?\s*" + MONEY, text, re.I)
    if m:
        return to_money(m[1]), True
    m = re.search(r"£\s?(\d+(?:\.\d{1,2})?)\s*(?:£\s?(\d+(?:\.\d{1,2})?)\s*)?(?:per|/|an?)\s*(?:ticket|entry)\b", text, re.I)
    if m:
        return min(float(x) for x in m.groups() if x), True
    m = re.search(r"(?<![\d.])(\d{1,2})p\s*(?:per|/|an?)\s*(?:ticket|entry)\b", text, re.I)
    if m:
        return int(m[1]) / 100, True
    for m in re.finditer(r"(?:enter|tickets?|entries)\s*(?:from|just|only|for)?\s*£\s?(\d+\.\d{2})", text, re.I):
        if not re.search(r"(?<![\d,.])(?!1\s*$)\d[\d,]*\+?\s*$", text[max(0, m.start() - 12):m.start()]):  # not "10 tickets £5.00"
            return float(m[1]), True
    found = []
    for m in re.finditer(r"£\s?(\d{1,3}\.\d{2})(?!\d)", text):
        before = line_before(text, m.start())
        if re.search(r"save|saving|total|cash|worth|value|was|won|credit|basket", before[-22:]):
            continue
        if float(m[1]) > 0:
            found.append(float(m[1]))
    if found:  # basket totals and prize values are always dearer than one ticket
        return min(found), False
    m = re.search(r"(?:^|\n|just |only |from )(\d{1,2})p\b", text, re.I)
    if m:
        return int(m[1]) / 100, False
    if re.search(r"(?:^|\n)\s*(?:free|free entry|£0(?:\.00)?)\s*(?:\n|$)|^free\b|\bfree:", text, re.I):
        return 0.0, False
    return None, False


LABELS = {
    "total": re.compile(r"^(?:total (?:tickets|entries)|max(?:\.|imum)? (?:tickets|entries))$", re.I),
    "sold": re.compile(r"^(?:tickets? sold|entries sold|sold)$", re.I),
    "left": re.compile(r"^(?:tickets? remaining|entries remaining|remaining|tickets? left|entries left)$", re.I),
    "user": re.compile(r"^(?:max(?:\.|imum)? )?(?:tickets |entries )?per (?:person|user|customer)$", re.I),
}


def stacked_labels(text: str) -> dict[str, int]:
    """Read number/label pairs that sit on separate lines, in either order.

    '5,000 / REMAINING / 4,926' is ambiguous line by line, so the direction is
    taken from whichever kind of line starts the alternating run.
    """
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    is_num = [bool(re.fullmatch(NUM, ln)) for ln in lines]
    is_lab = [not n and len(ln) <= 26 and not re.search(r"[\d£%]", ln) for n, ln in zip(is_num, lines)]
    out: dict[str, int] = {}
    for i, line in enumerate(lines):
        for name, rx in LABELS.items():
            if name in out or not rx.match(line):
                continue
            j = i
            while j > 0 and ((is_num[j - 1] and is_lab[j]) or (is_lab[j - 1] and is_num[j])):
                j -= 1
            prev = to_int(lines[i - 1]) if i > 0 and is_num[i - 1] else None
            nxt = to_int(lines[i + 1]) if i + 1 < len(lines) and is_num[i + 1] else None
            order = (nxt, prev) if is_lab[j] else (prev, nxt)
            value = order[0] if order[0] is not None else order[1]
            if value is not None:
                out[name] = value
    return out


def parse_pct(text: str) -> tuple[float, str] | None:
    """Return (percentage, 'sold' | 'left') for the first genuine sales figure."""
    for m in re.finditer(r"(\d{1,3}(?:\.\d+)?)\s*%", text):
        value = float(m[1])
        if value > 100:
            continue
        after = text[m.end():m.end() + 16].lower()
        before = text[max(0, m.start() - 28):m.start()].lower()
        if re.match(r"\s*(?:\+|off|discount|cash ?back|more|extra|free|bonus|chance|win|apr|tax)", after):
            continue
        if re.search(r"(?:save|extra|get|up to|over|than|less|under|bonus|discount)\s*$", before.strip()):
            continue
        if re.match(r"\s*(?:sold|claimed|full|gone|taken)", after) or (
                re.search(r"sold\s*:\s*$", before) and re.match(r"\s*\n\s*(?:left|remaining)\s*:?\s*\d", after)):  # "Sold: 6%", then "Left: 75060"
            return value, "sold"
        if re.match(r"\s*(?:tickets? )?(?:remaining|left|available)", after):
            return value, "left"
        near = before.replace("\n", " ")
        if re.search(r"remaining\s*:?\s*$|left\s*:?\s*$", near):
            return value, "left"
        if re.search(r"sold\s*:?\s*$", near):
            return value, "sold"
        start = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.end())
        line = text[start:end if end >= 0 else len(text)]
        if not re.search(r"[A-Za-z]", line):
            return value, "sold"
    return None


def parse_counts(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    text = re.sub(r"(\d\s*/\s*)(\d+(?:\.\d+)?)k\b", lambda m: f"{m[1]}{round(float(m[2]) * 1000)}", text, flags=re.I)  # "71,807 / 190k"
    stacked = stacked_labels(text)
    total = sold = left = None
    pct = parse_pct(text)

    if left is None:
        for rx in (r"(?:(?:tickets?|entries)\s*(?:remaining|left)|\bremaining:)[ :–-]+" + NUM + r"(?![\d,]*\s*%|\s*/|\s*of)",
                   r"(?<![£\d/,.])" + NUM + r"[ ]*(?:tickets?|entries)?(?:\(s\))?[ ]*(?:left|remaining)\b"):
            for m in re.finditer(rx, text, re.I):
                context = text[max(0, m.start() - 45):m.start()].lower()
                if "instant" in context or re.search(r"prizes?\s*$|/\s*$|of\s*$", context):
                    continue
                left = to_int(m[1])
                break
            if left is not None:
                break
    if total is None:
        for rx in (NUM + r"\s*(?:tkts|tickets available|tickets in total|max(?:imum)? entries)\b",
                   r"(?:total (?:tickets|entries)|max(?:\.|imum)? (?:entries|tickets))[ :]+" + NUM,
                   r"\blimited to " + NUM + r"\s+(?:tickets|entries)\b", r"(?m)^\s*" + NUM + r"\s+total\s*$",
                   r"\b(?:only|just)\s+" + NUM + r"\s+(?:tickets|entries)\b(?!\s*(?:left|remain))"):
            m = re.search(rx, text, re.I)
            if m:
                total = to_int(m[1])
                break
    if sold is None:
        for rx in (r"tickets? sold[ :]+" + NUM + r"(?![\d,.]*\s*%)",
                   r"(?<![£\d/,.])" + NUM + r"\s+(?:tickets?|entries)\s+(?:sold|claimed)\b",
                   r"\bsold:[ ]*" + NUM + r"(?![\d,.]*\s*%)", r"(?m)^\s*" + NUM + r"\s+sold\s*$"):
            # In "66,988 / 72,000 tickets sold" the number beside the words is the total, so skip it.
            m = next((m for m in re.finditer(rx, text, re.I) if not re.search(r"(?:/|\bof)\s*$", text[max(0, m.start() - 8):m.start()])), None)
            if m:
                sold = to_int(m[1])
                break

    slider = re.search(r"(?m)^\s*\d{1,3}(?:\.\d+)?\s*%\s*\n\s*1\s*\n\s*(\d[\d,]+)\s*\n\s*quick select", text, re.I)
    if total is None and slider:
        total = to_int(slider[1])  # a bar from ticket 1 to the last one, under the percentage sold
    total = total if total is not None else stacked.get("total")
    sold = sold if sold is not None else stacked.get("sold")
    left = left if left is not None else stacked.get("left")

    best: tuple[int, int, str, int] | None = None
    rows: list[tuple[int, int]] = []
    heading = re.search(r"(?im)^\s*instant wins?\s*$", text)
    settled = sold is not None and left is not None and sold + left >= 10
    for m in re.finditer(r"(?<![£\d/,.])" + NUM + r"\s*(?:/|of|out of)\s*" + NUM + r"(?![\d,.]*[/%]|\d)", text, re.I):
        a, b = to_int(m[1]), to_int(m[2])
        if b < 20 or a > b or (settled and b != sold + left) or (slider and b != total):
            continue
        after = text[m.end():m.end() + 26].lower()
        before = text[max(0, m.start() - 48):m.start()].lower()
        above = line_before(text, m.start())
        if best and heading and m.start() > heading.start() and re.match(r"\s*(?:left|remain)", after):
            continue  # listed under "Instant wins", so it counts prizes and not tickets
        if "instant" in above or "instant" in after.split("\n")[0]:
            continue
        if re.match(r"\s*(?:instant )?prizes?\b[^\n]{0,30}\b(?:won|claimed|left|remaining|found)", text[m.end():m.end() + 60], re.I):
            continue  # "352/11902 prizes have already been won"
        prize = text[:m.start()].rstrip(" ").removesuffix("\n").rsplit("\n", 1)[-1].strip()
        if re.match(r"\s*(?:left|remain)", after) and re.search(r"^\W*\d* ?(?:x )?(?:free|bonus|extra) (?:tickets?|entr(?:y|ies))\b|\bcredited\b", prize, re.I):
            continue  # free tickets given away as an instant prize, not the competition's own tickets
        if (re.match(r"\s*(?:left|remain)", after) and not re.search(r"per |ticket|entry|each", prize, re.I)
                and (re.search(r"£[\d,.]+k?\b.*(?:cash|credit|voucher|card)|site credit", prize, re.I)
                     or re.fullmatch(r"£(?:[5-9]|\d[\d,]+)(?:\.\d\d)?k?", prize))):
            rows.append((a, b))
            continue  # usually an instant prize and how many of it are left, on two lines
        if re.match(r"\s*available\s*\n\s*[\d,]+ won\b", after):
            continue  # "59/60 Available, 1 won" is an instant prize
        if re.match(r"\s*(?:chance|odds)\b", after) or re.search(r"\bodds(?: of winning)?\s*:?\s*$", before):
            continue  # "1 / 180 odds of winning"
        if re.fullmatch(r"\s*£[\d,.]+k?[^\n]{0,24}", above) and not re.match(r"\s*(?:tickets?|entries)", after):
            continue  # a row in a list of instant prizes: "£250 / 7/8 left"
        labelled = re.search(r"ticket|sold|entr|left|remaining|claimed|%", before + after)
        if not labelled and b < 50:
            continue
        # Rank by how clearly the page says what the pair means.
        if re.search(r"(?:tickets?|entries) sold\s*:?\s*$", before) or re.match(r"\s*(?:tickets?|entries)\s+(?:sold|claimed)", after):
            found = (4, "sold")
        elif re.search(r"(?:tickets?|entries) (?:left|remaining)\s*:?\s*$", before) or re.match(r"\s*(?:tickets?|entries)\s+(?:left|remaining)(?!\s*[-–:]?\s*\d)", after):
            found = (4, "left")
        elif re.match(r"\s*(?:tickets? |entries )?(?:sold|claimed|entered)", after) or re.search(r"\bsold\s*:\s*$", before):
            found = (3, "sold")
        elif re.match(r"\s*(?:tickets? |entries )?(?:left|remaining|available)(?!\s*[-–:]?\s*\d)", after):
            found = (3, "left")
        elif left is not None and b - a == left:
            found = (3, "sold")
        elif left is not None and a == left:
            found = (3, "left")
        elif pct and abs(100 * a / b - pct[0]) <= 1.6:
            found = (2, pct[1])
        elif re.search(r"remaining|left", before) and "sold" not in before:
            found = (1, "left")
        else:
            found = (1 if not pct else 0, "sold")
        if best is None or found[0] > best[3]:
            best = (a, b, found[1], found[0])
    unsold = left
    if best is None and len(rows) == 1 and total is None and not pct:
        best = (*rows[0], "left", 1)  # the only count shown, so it is the competition's own
    if best:
        total = best[1]
        if best[2] == "sold":
            sold, left = best[0], None
        else:
            left, sold = best[0], None

    if sold is not None and left is not None and (total is None or settled):
        total = sold + left
    if total is not None and sold is None and left is not None and left <= total:
        sold = total - left
    if unsold is not None and total is not None and unsold > total:
        total, sold, left = None, None, unsold  # more left than the "total": that figure belonged to something else
    guessed = False
    share = None if not pct else pct[0] / 100 if pct[1] == "sold" else 1 - pct[0] / 100
    if total is None and share is not None:
        # One count plus a percentage gives the total to within a percent or two.
        if left is not None and left >= 100 and share <= 0.9:
            total = round(left / (1 - share))
            sold, guessed = total - left, True
        elif sold is not None and sold >= 100 and share >= 0.1:
            total, guessed = round(sold / share), True
    if left is not None:
        out["left"] = left
    if pct:
        out["pct_sold"] = pct[0] if pct[1] == "sold" else round(100 - pct[0], 2)
    if total is not None and total >= 10:
        out["total"] = total
    if sold is not None and (total is None or sold <= total):
        out["sold"] = sold
        out["sold_is_estimate"] = int(guessed)
    elif out.get("pct_sold") is not None and out.get("total"):
        out["sold"] = round(out["pct_sold"] / 100 * out["total"])
        out["sold_is_estimate"] = 1
    if stacked.get("user"):
        out["max_per_user"] = stacked["user"]
    return out


# Even a site that guarantees its dated draws can run a few that only happen once every ticket is sold.
UNTIL_SOLD_OUT = re.compile(
    r"(?<!or )(?:\bdrawn?|\bdraw(?:s| (?:takes place|happens|date))?)[ :\-–]*(?:only )?(?:when|once|after)\s+"
    r"(?:it(?:'s|’s| is)\s+|all\s+(?:the\s+)?)?(?:tickets?\s+(?:are\s+|have\s+)?)?(?:been\s+)?(?:sold(?:[\s-]?out)?|sells?[\s-]?out)\b", re.I)


def _clock(m: re.Match[str] | None) -> tuple[int, int] | None:
    if not m:
        return None
    if m[3]:
        hour = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0)
        return (hour, int(m[2] or 0)) if int(m[1]) <= 12 else None
    hour, minute = int(m[4]), int(m[5])
    return (hour, minute) if hour < 24 and minute < 60 else None


def _clock_before(text: str, start: int) -> tuple[int, int] | None:
    """The time in wording such as "Ends at 8pm Wed 30th Dec" or "8pm tomorrow"."""
    line = text[max(text.rfind("\n", 0, start) + 1, start - 30):start]
    return _clock(re.search("(?:" + TIME_RX + r")[ ,]*(?:on |this )?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*[ ,.]*)?(?:the )?$", line, re.I))


def parse_end(text: str, now: datetime) -> tuple[datetime, str] | None:
    """Find the draw/closing time. Returns (UTC time, 'exact' | 'day').

    'day' means only a date was shown. Those count as open until midnight, so a
    draw that can still be entered is never dropped early.
    """
    local = now.astimezone(UK)

    def build(y: int, mo: int, d: int, clock: tuple[int, int] | None) -> tuple[datetime, str] | None:
        try:
            dt = datetime(y, mo, d, *(clock or (23, 59)), tzinfo=UK)
        except ValueError:
            return None
        return dt.astimezone(timezone.utc), "exact" if clock else "day"

    def infer_year(mo: int, d: int) -> int:
        for y in (local.year, local.year + 1):
            try:  # a date that would be ten months away has just gone by, on a list that still shows finished competitions
                if local - timedelta(days=2) <= datetime(y, mo, d, 23, 59, tzinfo=UK) <= local + timedelta(days=300):
                    return y
            except ValueError:
                continue
        return local.year

    # Dates such as 28/12/2026, 21:00
    m = re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](20\d{2})\b", text)
    if m:
        tail = text[m.end():m.end() + 16]
        head = text[max(0, m.start() - 14):m.start()]
        got = build(int(m[3]), int(m[2]), int(m[1]),
                    _clock(re.search(TIME_RX, tail, re.I)) or _clock(re.search(TIME_RX, head, re.I)))
        if got and got[0] > now - timedelta(days=2):
            return got

    # A live countdown (days/hours/minutes, on one line or stacked)
    unit = r"\s*[:\-,]?\s*"
    rx = (r"(?:(\d{1,3})\s*(?:d|days?)\b" + unit + r")?(\d{1,2})\s*(?:h|hrs?|hours?)\b" + unit
          + r"(\d{1,2})\s*(?:m|mins?|minutes?)\b(?:" + unit + r"(\d{1,2})\s*(?:s|secs?|seconds?)\b)?")
    for m in re.finditer(rx, text, re.I):
        before = text[max(0, m.start() - 40):m.start()].lower()
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()].lower()
        if re.search(r"discount|sale|offer|flash|next live draw", before) or re.search(r"boost|bonus|double|x\d\b|\bfree\b", line):
            continue  # the end of a promotion, not of the competition
        d, h, mi, s = (int(g or 0) for g in m.groups())
        if d + h + mi + s == 0 or h > 23 or mi > 59:
            continue
        end = now + timedelta(days=d, hours=h, minutes=mi, seconds=s)
        rounded = (end + timedelta(seconds=90)).replace(second=0, microsecond=0)
        rounded -= timedelta(minutes=rounded.minute % 5)
        return (rounded if abs(rounded - end) <= timedelta(minutes=2.6) else end), "exact"

    # "Ends in 00: 23: 33" is hours, minutes and seconds; with a fourth number, days come first
    m = re.search(r"\b(?:ends?|ending|clos(?:es?|ing)|draw(?:s|n)?)\s+in\s*:?\s*(?:(\d{1,3})\s*:\s*)?(\d{1,2})\s*:\s*(\d{1,2})\s*:\s*(\d{1,2})\b", text, re.I)
    if m and int(m[2]) < 24 and int(m[3]) < 60 and int(m[4]) < 60 and any(int(g or 0) for g in m.groups()):
        end = now + timedelta(days=int(m[1] or 0), hours=int(m[2]), minutes=int(m[3]), seconds=int(m[4]))
        return (end + timedelta(seconds=30)).replace(second=0, microsecond=0), "exact"

    m = re.search(r"(?:^|\n)(\d{1,3}) (\d{1,2}) (\d{1,2}) (\d{1,2})(?:\n|$)", text)
    if m and int(m[2]) < 24 and int(m[3]) < 60 and int(m[4]) < 60 and any(int(g) for g in m.groups()):
        end = now + timedelta(days=int(m[1]), hours=int(m[2]), minutes=int(m[3]), seconds=int(m[4]))
        return (end + timedelta(seconds=30)).replace(second=0, microsecond=0), "exact"

    # 4th Jan [2027] @ 8:00pm / January 8, 2027 8:00 pm
    for rx, order in ((r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + MONTH_RX + r"\s*,?\s*(20\d{2})?", (1, 2, 3)),
                      (r"\b" + MONTH_RX + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b,?\s*(20\d{2})?", (2, 1, 3))):
        for m in re.finditer(rx, text, re.I):
            day, month, year = int(m[order[0]]), MONTHS[m[order[1]].lower()[:3]], m[order[2]]
            clock = _clock(re.search(r"^\D{0,8}?(?:" + TIME_RX + ")", text[m.end():m.end() + 20], re.I)) or _clock_before(text, m.start())
            got = build(int(year) if year else infer_year(month, day), month, day, clock)
            if got and now - timedelta(days=1) < got[0] < now + timedelta(days=400):
                return got

    m = re.search(r"(?:win|draw|drawn|ends?|closes?)\s*(?:on|:|-|–)?\s*(\d{1,2})/(\d{1,2})(?![\d/])", text, re.I)
    if m and 1 <= int(m[2]) <= 12:
        got = build(infer_year(int(m[2]), int(m[1])), int(m[2]), int(m[1]), None)
        if got:
            # An unlabelled countdown stacked over four lines, trusted only when it lands on that date
            for c in re.finditer(r"(?=(?:^|\n)(\d{1,3})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})(?:\n|$))", text):
                d, h, mi, sec = (int(g) for g in c.groups())
                if h < 24 and mi < 60 and sec < 60:
                    end = now + timedelta(days=d, hours=h, minutes=mi, seconds=sec)
                    if end.astimezone(UK).date() == got[0].astimezone(UK).date():
                        return (end + timedelta(seconds=30)).replace(second=0, microsecond=0), "exact"
            return got

    # Tonight / tomorrow / Tuesday 8:30pm
    named = list(re.finditer(r"\b(today|tonight|tomorrow|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|"
                  r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b[^\n\d]{0,10}(?:" + TIME_RX + ")?", text, re.I))
    named = [m for m in named if re.search(r"draw|end|clos|live|win", text[max(0, m.start() - 40):m.end()], re.I)]
    clocks = {m.start(): _clock(re.search(TIME_RX, m[0], re.I)) or _clock_before(text, m.start()) for m in named}
    named.sort(key=lambda m: clocks[m.start()] is None)
    if named:
        m = named[0]
        word = m[1].lower()
        clock = clocks[m.start()]
        if word in ("today", "tonight"):
            add = 0
        elif word == "tomorrow":
            add = 1
        else:
            add = (DAYS.index(word[:3]) - local.weekday()) % 7
        day = (local + timedelta(days=add)).date()
        got = build(day.year, day.month, day.day, clock)
        if got and add == 0 and got[0] < now and word not in ("today", "tonight"):
            got = (got[0] + timedelta(days=7), got[1])
        if got and got[1] == "day" and add == 0:
            return got
        return got
    return None


def parse_cash_alt(text: str, title: str = "") -> float | None:
    for rx in (r"cash\s*alt(?:ernat(?:iv)?e)?s?\s*(?:prize\s*)?(?:of|is|:|-)?\s*(?:a\s*)?" + MONEY,
               MONEY + r"\s*(?:tax[- ]?free\s*)?cash\s*alt",
               r"\bor\s+(?:take|choose|opt for)\s+(?:the\s+|a\s+)?" + MONEY + r"\s*(?:tax[- ]?free\s*)?(?:in\s+)?cash"):
        m = re.search(rx, text, re.I)
        if m and to_money(m[1], m[2]) >= 5:
            return to_money(m[1], m[2])
    m = re.search(r"\bor\s*\(?\s*" + MONEY, title, re.I)
    if m and to_money(m[1], m[2]) >= 20:
        return to_money(m[1], m[2])
    return None


READER = 4  # raise this when pages should all be read again
INSTANT_LIKE = re.compile(
    r"instant|\bspin|wheel|scratch|fortune|pong|pinball|pirate|plinko|\bdrop\b|\bslots?\b|\bgame\b|odds: ?1 in|"
    r"clear-?out|every ticket wins|jackpot|mystery box|treasure|\biw\d+", re.I)


def parse_value(title: str, text: str, instant: bool = False) -> tuple[float | None, str | None]:
    """Estimate the main prize's value and say where the figure came from.

    On instant-win games any headline figure is the whole prize pool, not what
    one winner receives, so only an explicit end prize counts for those.
    """
    m = (re.search(MONEY + r"(?:[ ]+\w+)?[ ]+(?:end|final|main)[- ]prize", title, re.I)
         or re.search(MONEY + r"(?:[ ]+\w+)?[ ]+(?:end|final)[- ]prize", title + "\n" + text, re.I)
         or re.search(r"(?:end|final)[- ]prize\s*(?:of|:|-|–)?\s*" + MONEY, title + "\n" + text, re.I)
         or re.search(MONEY + r"(?:\s+\w+)?\s+end[- ]prize", title + "\n" + text, re.I))
    if m and to_money(m[1], m[2]) >= 20:  # anything smaller is the ticket price printed under the words "end prize"
        around = (title + "\n" + text)[m.start():m.end() + 14].lower()
        return to_money(m[1], m[2]), "site credit" if "credit" in around else "cash prize"
    if db.CASH_POT.search(title):
        return None, None  # shared out among all the instant prizes, so nobody wins that much
    if instant and not re.search(MONEY + r"\s*(?:tax[- ]?free\s*)?cash\b", title, re.I):
        return None, None
    m = re.search(MONEY + r"\s*(?:\w+\s+){0,2}(?:site |store )?credit\b", title, re.I)
    if m and m.start() < 30:
        return to_money(m[1], m[2]), "site credit"
    if not VEHICLE.search(title):
        m = re.search(MONEY + r"\s*(?:[\w'’]+[\s-]+){0,3}(?:cash|tax[- ]?free)", title, re.I)
        if m and (m.start() < 30 or re.search(r"\bday \d+\s*[-–:]\s*$", title[:m.start()], re.I)):
            return to_money(m[1], m[2]), "cash prize"
        m = re.match(r"win\s+" + MONEY + r"(?!\s*(?:of|worth|\w+ (?:voucher|bundle|set|kit)))", title, re.I)
        if m:
            return to_money(m[1], m[2]), "cash prize"
    m = re.search(MONEY + r"\s+(?:[\w'’&]+\s+){0,5}(?:voucher|gift ?card)", title, re.I)
    if m:
        return to_money(m[1], m[2]), "voucher"
    if instant:
        return None, None
    m = re.match(r"(?:win\s+)?(?:an?\s+|this\s+)?" + MONEY + r"\s+(?!of\b|in\b).*\b(?:bundle|package|collection|kit|set|haul)\b", title, re.I)
    if m:
        return to_money(m[1], m[2]), "stated value"
    for rx in (r"prize value\s*:?\s*" + MONEY, MONEY + r"\s*prize value",
               r"(?:worth|valued at|rrp|rsp|retail (?:price|value)|value)\s*(?:of|over|:|is|around|approx\.?)?\s*" + MONEY):
        m = re.search(rx, title + "\n" + text, re.I)
        if m and to_money(m[1], m[2]) >= 5:
            context = (title + "\n" + text)[max(0, m.start() - 60):m.end() + 40].lower()
            if re.search(r"instant|given away|total prize|prizes? (?:won|given)|over £\d+\s?m", context):
                continue
            return to_money(m[1], m[2]), "stated value"
    return None, None


def parse_instant(title: str, text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    both = title + "\n" + text
    if not re.search(r"instant", both, re.I):
        return out
    m = (re.search(MONEY + r"\+?\s*(?:worth\s+)?(?:of|in|with)?\s*(?:[\w']+\s+){0,3}instant[- ]?(?:wins?|prizes?)", both, re.I)
         or re.search(r"instant[- ]?wins?\s*(?:prize )?(?:pool|worth|value|total)\s*:?\s*(?:of\s*)?" + MONEY, both, re.I))
    if m and to_money(m[1], m[2]) >= 20:
        out["instant_pool"] = to_money(m[1], m[2])
    else:
        m = re.search(r"(\d+)\s*x\s*" + MONEY + r"\s*instant", both, re.I)
        if m:
            out["instant_pool"] = int(m[1]) * to_money(m[2], m[3])
        elif INSTANT_LIKE.search(title) and not re.search(r"\bmystery (?:box|bundle|bag)\b", title, re.I):  # that is one prize, whatever is in it
            m = re.match(r"(?:win\s+)?(?:the\s+|up to\s+)?" + MONEY, title, re.I)
            if m and to_money(m[1], m[2]) >= 1000:
                out["instant_pool"] = to_money(m[1], m[2])
    m = re.search(NUM + r"\s*instant wins?\s*(?:left|remaining)", text, re.I)
    if m:
        out["instant_left"] = to_int(m[1])
    pairs = re.findall(r"(?<![\d/])" + NUM + r"\s*(?:/|of)\s*" + NUM + r"\s*(?:left|remaining|available)\b", text, re.I)
    pairs = [(to_int(a), to_int(b)) for a, b in pairs if to_int(a) <= to_int(b)]
    stated = {to_int(n) for n in re.findall(r"(?<![£\d,.])" + NUM + r"\s*x?\s*instant[- ]?(?:wins?|prizes?)\b", both, re.I)}
    if sum(b for _, b in pairs) not in stated:  # the page's own count does not confirm the big rows, which may be ticket counters
        pairs = [(a, b) for a, b in pairs if b < 5000]
    if len(pairs) >= 3:
        out["instant_left"] = out.get("instant_left") or sum(a for a, _ in pairs)
        total = sum(b for _, b in pairs)
        if total >= out["instant_left"]:
            out["instant_total"] = total
    m = re.search(r"(?<![£\d,.])" + NUM + r"\s*x?\s*instant[- ]?(?:win )?(?:wins|prizes?)\b(?!\s*(?:left|remaining))", both, re.I)
    if m and re.search(r"\bin $", both[:m.start()], re.I) and 2024 <= to_int(m[1]) <= 2040:
        m = None  # "Win £2,027 in 2027 instant wins" names a year
    if m and "instant_total" not in out and to_int(m[1]) >= max(2, out.get("instant_left") or 0):
        out["instant_total"] = to_int(m[1])
    return out


def parse_bundles(text: str, price: float | None) -> list[dict[str, float]]:
    """Multi-buy tiers as [{'qty': 50, 'unit': 0.114}], cheapest unit price per tier."""
    if not price:
        return []
    tiers: dict[int, float] = {}

    def add(qty: int, unit: float) -> None:
        if 2 <= qty <= 100_000 and 0.35 * price <= unit <= 0.996 * price:
            tiers[qty] = min(unit, tiers.get(qty, unit))

    for m in re.finditer(NUM + r"\+?\s*(?:tickets?|entries)?\s*\n?\s*(?:save|-)\s*(\d{1,2})\s*%", text, re.I):
        add(to_int(m[1]), price * (1 - int(m[2]) / 100))
    for m in re.finditer(r"(?:^|\n|buy\s)\s*" + NUM + r"\s*(?:tickets?|entries)?(?:\(s\))?\s*(?:for|·|\n|\()\s*£\s?(\d+(?:,\d{3})*\.\d{2})", text, re.I):
        qty, cost = to_int(m[1]), to_money(m[2])
        if qty:
            free = re.match(r"\s*\)?\s*\+\s*(\d+)\s*free", text[m.end():m.end() + 24], re.I)
            add(qty + (int(free[1]) if free else 0), cost / (qty + (int(free[1]) if free else 0)))
    out, best = [], price
    for qty in sorted(tiers):
        if tiers[qty] < best - 1e-6:
            best = tiers[qty]
            out.append({"qty": qty, "unit": round(best, 5)})
    return out[:12]


WHO = r"(?:person|people|user|player|customer|household|entrant|participant|account|member)\b"
THINGS = r"(?:paid\s+|online\s+)?(?:tickets?|entries|entry)"
LIMITS = [re.compile(rx, re.I | re.M) for rx in (
    r"max(?:imum)?(?:\s+of)?\s*:?\s*" + NUM + r"\s*(?:\([\d.]+\s?%\))?\s*(?:" + THINGS + r")?\s*(?:(?:may|can) be \w+|(?:are )?allowed)?\s*(?:per|/|for each)\s*" + WHO,
    r"max(?:imum)?\s*" + THINGS + r"\s*:?\s*" + NUM + r"\s*(?:per|/)\s*" + WHO,
    NUM + r"[ ]*max(?:imum)?\s*" + THINGS + r"\s*(?:per|/)\s*" + WHO + r"(?!\s*:?\s*\d)",
    r"limit(?:ed)?(?:\s+(?:to|of|is))?\s*:?\s*" + NUM + r"\s*(?:" + THINGS + r")?\s*(?:per|/|for each)\s*" + WHO,
    r"(?:user|person|player|customer|entrant)\s+(?:ticket|entry)\s+limit\s*:?\s*" + NUM,
    r"(?<![£\d.,])\b" + NUM + r"\s*" + THINGS + r"\s*(?:per|/|for each)\s*" + WHO,
    r"(?:tickets?|entries|max(?:imum)?)\s*per\s*" + WHO + r"\s*(?:is|:|-)?\s*" + NUM,
    r"^[^\w£$]*" + NUM + r"\s*per\s*" + WHO + r"\W*$",
)]


def parse_max_user(text: str) -> int | None:
    """The most tickets one person may hold. Limits on postal entries are a different thing, so they are passed over."""
    for rx in LIMITS:
        for m in rx.finditer(text):
            near = text[max(0, m.start() - 70):m.end() + 40]
            if to_int(m[1]) and not re.search(r"post(?:al|card|age)|envelope|per day|per order", near, re.I):
                return to_int(m[1])
    return None


def parse_fields(title: str, text: str, now: datetime, attrs: list[str] | None = None,
                 slug: str = "") -> dict[str, Any]:
    """Everything the visible text of one competition can tell us."""
    text = clean_text(text)
    instant = bool(INSTANT_LIKE.search(f"{title} {slug}") or re.search(r"odds: ?1 in", text, re.I))
    out: dict[str, Any] = {}
    out["price"], out["price_sure"] = parse_price(text)
    out.update(parse_counts(text))
    if out["price"] and not 0 < out["price"] <= 1000:
        out["price"] = None
    end = parse_end(text, now)
    timers = [dt for dt in map(as_datetime, attrs or []) if dt and now - timedelta(hours=6) < dt < now + timedelta(days=400)]
    if timers:
        # A card can also carry a timer for a promotion, so take the one that agrees with the date in words.
        end = (min(timers, key=lambda dt: abs(dt - end[0])) if end else timers[0]), "exact"
    if end:
        out["end_at"], out["end_precision"] = db.iso(end[0]), end[1]
    out["cash_alt"] = parse_cash_alt(text, title)
    out["prize_value"], out["value_source"] = parse_value(title, text, instant)
    if re.search(r"\d[\d,]* (?:free )?(?:tickets?|entries)\s+(?:(?:in)?to|for (?:the|our|a|an))\b", title, re.I):
        out["prize_value"] = out["value_source"] = out["cash_alt"] = None  # the prize is tickets, and the pounds belong to another draw
    out["instant_like"] = instant
    out.update(parse_instant(title, text))
    if out.get("instant_pool") and out["instant_pool"] == out["prize_value"]:
        del out["instant_pool"]  # the same figure read twice
    out["max_per_user"] = out.get("max_per_user") or parse_max_user(text)
    out["bundles"] = parse_bundles(text, out["price"])
    out["postal"] = int(bool(re.search(r"postal entr|free entry route|enter (?:for free )?by post|free postal", text, re.I)))
    if re.search(r"no (?:end prize|main (?:prize )?draw)|instant wins? only|no need to wait for an? (?:end|final|main) draw", text, re.I):
        out["draw_type"] = "instant_only"
    elif out["price"] == 0 and (re.search(r"\brewards\b", title, re.I)
                                or re.search(r"(?:as an?|your) (?:free )?reward for|rewards? for (?:entering|buying|purchas)", text, re.I)):
        out["draw_type"] = "reward"  # £0.00, but only given to people who buy other tickets
    m = re.search(r"\b(\d{1,3})\s*(?:main |lucky )?winners\b", title, re.I)
    out["winners"] = int(m[1]) if m and 1 < int(m[1]) <= 500 else 1
    return out


# ======================================================================
# Embedded data (Next.js, Nuxt, JSON-LD, JSON responses)
# ======================================================================
KEYS: dict[str, tuple[str, ...]] = {
    "title": ("title", "name"),
    "slug": ("slug", "slugurl", "urlstub", "handle", "url", "id"),
    "price": ("ticketpence", "ticketprice", "priceperticket", "entryprice", "regularprice", "ticketamount", "price"),
    "total": ("maxtickets", "totaltickets", "numtickets", "maxentries", "ticketlimit", "maximumtickets", "ticketstotal", "ticketscount"),
    "sold": ("ticketssold", "soldtickets", "numticketssold", "entriessold", "soldticketscount", "soldcount", "sold"),
    "left": ("numticketsavailable", "ticketsavailable", "ticketsremaining", "remainingtickets", "availabletickets",
             "ticketsleft", "available", "remaining"),
    "end": ("closets", "enddate", "endsat", "endat", "closingdate", "closesat", "closedate", "drawdate", "drawts", "drawat", "drawtime"),
    "start": ("publishts", "startdate", "startsat", "opensat", "startat"),
    "max_per_user": ("maxusertickets", "maxticketsperuser", "maxperperson", "maxticketspercustomer", "maxperuser"),
    "cash_alt": ("cashaltpence", "cashalternativepence", "cashalternative", "cashalt"),
    "prize_value": ("prizevaluepence", "mainprizevalue", "mainprizeprice", "endprizevalue", "prizevalue", "retailvalue"),
}


def as_number(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.fullmatch(r"\s*£?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*", v)
        return float(m[1].replace(",", "")) if m else None
    return None


def as_datetime(v: Any) -> datetime | None:
    n = as_number(v)
    if n is not None:
        if n > 1e12:
            n /= 1000
        return datetime.fromtimestamp(n, timezone.utc) if 1.6e9 < n < 2.2e9 else None
    if isinstance(v, str) and re.match(r"20\d\d-\d\d-\d\d", v):
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=UK)).astimezone(timezone.utc)
    return None


PICTURE = re.compile(r"^(?:https?:)?//[^\s\"']+?(?:\.(?:jpe?g|png|webp|avif)|/image|/media)[^\s\"']*$", re.I)


def picture_in(o: Any, depth: int = 0) -> str | None:
    """First picture address inside a data object, preferring fields named like one."""
    if isinstance(o, str):
        return ("https:" + o if o.startswith("//") else o) if PICTURE.match(o) and not re.search(r"logo|icon|placeholder|\.svg|storage\.cloud\.google\.com", o, re.I) else None
    if depth > 4 or not isinstance(o, (dict, list)):
        return None
    if isinstance(o, dict):
        keys = sorted(o, key=lambda k: 0 if re.search(r"image|thumb|photo|picture|media|gallery", str(k), re.I) else 1)
        values = [o[k] for k in keys if not re.search(r"video|winner|user|author|instant|related", str(k), re.I)]
    else:
        values = o[:4]
    for v in values[:60]:
        found = picture_in(v, depth + 1)
        if found:
            return found
    return None


def normalise_object(o: dict[str, Any]) -> dict[str, Any] | None:
    flat = {re.sub(r"[_\-]", "", str(k)).lower(): v for k, v in o.items()}
    pick: dict[str, Any] = {}
    names: dict[str, str] = {}
    for field, options in KEYS.items():
        for key in options:
            if flat.get(key) not in (None, "", []):
                pick[field], names[field] = flat[key], key
                break
    share = as_number(flat.get("soldticketspercentage"))  # some draws show only this and hide the total
    if not isinstance(pick.get("title"), str) or not (share is not None or any(k in pick for k in ("total", "sold", "left"))):
        return None
    out: dict[str, Any] = {"title": pick["title"], "slugs": [str(flat[k]) for k in KEYS["slug"] if isinstance(flat.get(k), (str, int))]}
    for f in ("total", "sold", "left", "max_per_user"):
        n = as_number(pick.get(f))
        if n is not None and n >= 0:
            out[f] = int(n)
    totals = {int(n) for n in (as_number(flat.get(k)) for k in KEYS["total"]) if n is not None and n >= 10}
    if len(totals) > 1:  # "max tickets" beside "total tickets" is the limit per person
        out["total"] = next((t for t in totals if t == out.get("sold", -1) + out.get("left", -1)), max(totals))
        out.setdefault("max_per_user", min(totals))
    for f in ("price", "cash_alt", "prize_value"):
        n = as_number(pick.get(f))
        if n is not None:
            out[f] = n / 100 if "pence" in names[f] else n
            out[f + "_sure"] = "pence" in names[f] or (isinstance(pick[f], str) and "." in pick[f]) or n != int(n)
    out["main_value"] = names.get("prize_value") in ("mainprizevalue", "mainprizeprice", "endprizevalue")
    out["kind"], out["state"], out["free"] = flat.get("type"), flat.get("status"), flat.get("isfree") is True or None
    out["image"] = picture_in(o)
    for f in ("end", "start"):
        out[f] = as_datetime(pick.get(f))
    if "sold" not in out and "total" in out and "left" in out and out["left"] <= out["total"]:
        out["sold"] = out["total"] - out["left"]
    return out


def walk(obj: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
    if depth > 14:
        return
    if isinstance(obj, dict):
        n = normalise_object(obj)
        if n:
            yield n
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from walk(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                yield from walk(v, depth + 1)


def _nuxt(payload: list[Any]) -> Iterator[Any]:
    """Nuxt stores objects as {key: index-into-array}; resolve the useful ones."""
    wanted = {k for f in ("total", "sold", "left") for k in KEYS[f]}

    def get(i: Any) -> Any:
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(payload):
            return None
        v = payload[i]
        return v if not isinstance(v, (dict, list)) else None

    for item in payload:
        if isinstance(item, dict) and any(re.sub(r"[_\-]", "", k).lower() in wanted for k in item):
            yield {k: get(i) for k, i in item.items()}


def embedded_objects(html: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    blobs: list[Any] = []
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.S | re.I):
        attrs, body = m[1], m[2].strip()
        if not body:
            continue
        if "__NUXT_DATA__" in attrs or "application/json" in attrs or "ld+json" in attrs or "__NEXT_DATA__" in attrs:
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                continue
            if "__NUXT_DATA__" in attrs and isinstance(data, list):
                blobs.extend(_nuxt(data))
            else:
                blobs.append(data)
        else:
            s = re.match(r"(?:window\.)?__(?:INITIAL_STATE|PRELOADED_STATE|APOLLO_STATE|remixContext)__?\s*=\s*", body)
            if s:
                try:
                    blobs.append(json.JSONDecoder().raw_decode(body[s.end():])[0])
                except json.JSONDecodeError:
                    pass
    flight = "".join(
        json.loads(s) for s in re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html))
    if flight:
        for line in flight.split("\n"):
            _, _, body = line.partition(":")
            start = min((i for i in (body.find("["), body.find("{")) if i >= 0), default=-1)
            if 0 <= start <= 2:
                try:
                    blobs.append(json.JSONDecoder().raw_decode(body[start:])[0])
                except json.JSONDecodeError:
                    continue
    m = re.search(r'data-page="([^"]{200,})"', html)
    if m:
        try:
            blobs.append(json.loads(unescape(m[1])))
        except json.JSONDecodeError:
            pass
    for b in blobs:
        found.extend(walk(b))
    return found


def match_embedded(url: str, objects: list[dict[str, Any]]) -> dict[str, Any] | None:
    u = urlparse(url)
    tail = u.path.rstrip("/").rsplit("/", 1)[-1]
    idents = {tail.lower(), *(v.lower() for _, v in parse_qsl(u.query))}
    hits = [o for o in objects if any(s.rstrip("/").rsplit("/", 1)[-1].lower() in idents for s in o["slugs"] if len(s) >= 3)]
    squash = re.sub(r"[^a-z0-9]", "", tail.lower())
    if not hits and len(squash) > 12:
        # Sites run several draws under one name, so a name only counts when a single draw uses it.
        hits = [o for o in objects if re.sub(r"[^a-z0-9]", "", o["title"].lower()) == squash]
        if len({(o.get("end"), o.get("total"), tuple(o["slugs"])) for o in hits}) > 1:
            return None
    return max(hits, key=lambda o: sum(v is not None for v in o.values())) if hits else None


def merge_embedded(d: dict[str, Any], o: dict[str, Any]) -> None:
    """Fill gaps in a parsed card from structured data, checking units and sense."""
    pence = bool(d.get("price") and o.get("price") and abs(o["price"] / 100 - d["price"]) < 0.0051)
    if o.get("free") and d.get("price") is None:
        d["price"], d["price_sure"] = 0.0, True
    if o.get("price") and o.get("price_sure") and not d.get("price_sure"):
        d["price"], d["price_sure"] = o["price"], True
    agreed = (d.get("total") and d.get("sold") is not None and not d.get("sold_is_estimate") and d.get("pct_sold") is not None
              and abs(100 * d["sold"] / d["total"] - d["pct_sold"]) <= 1.6)
    if agreed and o.get("total") and abs(o["total"] - d["total"]) > 0.05 * d["total"]:
        pass  # the page shows a count and a matching percentage, so this other number is something else, often the limit per person
    elif o.get("total") and o["total"] >= 10:
        d["total"] = o["total"]
        if o.get("sold") is not None and o["sold"] <= o["total"]:
            seen = d.get("pct_sold")
            if seen is None or abs(100 * o["sold"] / o["total"] - seen) <= 3:
                d["sold"], d["sold_is_estimate"] = o["sold"], 0
        elif d.get("pct_sold") is not None and d.get("sold") is None:
            d["sold"], d["sold_is_estimate"] = round(d["pct_sold"] / 100 * o["total"]), 1
    if d.get("instant_like") and d.get("prize_value") and o.get("prize_value"):
        extra = o["prize_value"] - d["prize_value"]  # published total minus the end prize
        d["instant_pool"] = d.get("instant_pool") or (extra if extra > 0 else None)
    if o.get("end"):
        shown = db.parse_iso(d.get("end_at")) if d.get("end_precision") == "exact" else None
        same_day = shown and abs(shown - o["end"]) < timedelta(hours=14)
        d["end_at"], d["end_precision"] = db.iso(min(shown, o["end"]) if same_day else o["end"]), "exact"
    if o.get("start"):
        d["started_at"] = db.iso(o["start"])
    if o.get("max_per_user"):
        d["max_per_user"] = o["max_per_user"]
    if o.get("main_value") and o.get("prize_value") and re.search(r"\d,?\d* tickets,? worth", o["title"], re.I):
        d["prize_value"] = None  # the pounds in this name belong to another draw, so use the stated value instead
    for f in ("cash_alt", "prize_value"):
        if o.get(f) and (d.get(f) is None):
            v = o[f] / 100 if pence and not o.get(f + "_sure") else o[f]
            if v < 5:
                continue
            named = d.get("category") in ("Cars", "Houses", "Watches", "Tech & PCs", "Pokémon & TCG", "LEGO & Toys")
            if f == "prize_value" and not o.get("main_value") and (
                    d.get("instant_like") or (not d.get("cash_alt") and not named and v > 2000)):
                d["instant_pool"] = d.get("instant_pool") or v
            else:
                d[f] = v
                if f == "prize_value":
                    d["value_source"] = "stated value"


# ======================================================================
# Browser work
# ======================================================================
CARDS_JS = r"""
([source, keep]) => {
  const rx = new RegExp(source);
  const norm = (h) => {
    try {
      const u = new URL(h, location.href); u.hash = '';
      const q = new URLSearchParams();
      for (const [k, v] of u.searchParams) if (keep.includes(k)) q.append(k, v);
      u.search = q.toString() ? '?' + q.toString() : '';
      if (u.pathname.length > 1) u.pathname = u.pathname.replace(/\/+$/, '');
      return u.href.replace(/%[0-9a-f]{2}/gi, x => x.toUpperCase());  // "%f0" and "%F0" are the same address
    } catch (e) { return null; }
  };
  const read = (el) => {
    const t = el.innerText || '';
    if (t.includes('\n') || el.querySelectorAll('*').length < 4) return t;
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), parts = [];
    while (w.nextNode()) {
      const tag = w.currentNode.parentElement ? w.currentNode.parentElement.tagName : '';
      const v = w.currentNode.nodeValue.trim();
      if (v && tag !== 'SCRIPT' && tag !== 'STYLE') parts.push(v);
    }
    return parts.join('\n');
  };
  const groups = new Map();
  for (const a of document.querySelectorAll('a[href]')) {
    const k = norm(a.getAttribute('href'));
    if (!k || !rx.test(k)) continue;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(a);
  }
  const picture = (el) => {
    const skip = /logo|icon|badge|sprite|placeholder|avatar|flag|payment|trustpilot|spinner|loading|blank|\.svg(\?|$)|^data:|^blob:/i;
    const fromSet = (s) => {
      const list = (s || '').split(/,\s+/).map(x => x.trim().split(/\s+/)).filter(x => x[0]);
      const sized = list.map(([u, w]) => [u, parseInt(w) || 0]).sort((a, b) => a[1] - b[1]);
      const pick = sized.find(x => x[1] >= 480) || sized[sized.length - 1];
      return pick ? pick[0] : '';
    };
    const found = [];
    for (const i of el.querySelectorAll('img, picture source')) {
      const options = [fromSet(i.getAttribute('data-srcset') || i.getAttribute('data-lazy-srcset') || i.getAttribute('srcset')),
        i.getAttribute('data-src'), i.getAttribute('data-lazy-src'), i.getAttribute('data-original'), i.getAttribute('src')];
      const src = options.find(x => x && !skip.test(x));
      if (src && !skip.test(i.className || '')) found.push([src, i.getBoundingClientRect().width]);
    }
    for (const e of [el, ...el.querySelectorAll('[style*="url("], [data-bg], [data-background-image]')]) {
      const m = /url\(["']?([^"')]+)/.exec(e.getAttribute('style') || '');
      const src = (m && m[1]) || e.getAttribute('data-bg') || e.getAttribute('data-background-image');
      if (src && !skip.test(src)) found.push([src, 1]);
    }
    if (!found.length) return null;
    const best = found.find(x => x[1] >= 120) || found[0];
    try { const u = new URL(best[0], location.href); return /^https?:$/.test(u.protocol) ? u.href : null; } catch (e) { return null; }
  };
  const out = [];
  for (const [url, every] of groups) {
    // Feeds of recent winners ("Sam B - Ticket #123 - Big Win") link to the competition too, but are not its card.
    const proper = every.filter(a => !/\bticket\s*(?:#|no\.?)\s*\d/i.test(a.textContent || ''));
    const anchors = proper.length ? proper : every;
    let best = null;
    for (const a of anchors.slice(0, 8)) {
      let el = a;
      while (el.parentElement && el.parentElement !== document.body) {
        const p = el.parentElement;
        let foreign = false;
        for (const l of p.querySelectorAll('a[href]')) {
          const k = norm(l.getAttribute('href'));
          if (k && k !== url && rx.test(k)) { foreign = true; break; }
        }
        if (foreign || (p.innerText || '').length > 2200) break;
        el = p;
      }
      const text = read(el);
      const score = (/£|\d+p\b/i.test(text) ? 2 : 0) + (/sold|left|remain|%|\d\s*\/\s*\d/i.test(text) ? 2 : 0)
        + (/draw|end|clos/i.test(text) ? 1 : 0) + Math.min(text.length, 500) / 1000;
      if (!best || score > best.score) best = { el, text, score };
    }
    const heads = [...best.el.querySelectorAll('h1,h2,h3,h4,h5,h6,[class*="title" i],[class*="name" i]')]
      .flatMap(e => { const t = (e.innerText || '').trim(); return t.includes('\n') ? t.split('\n') : [(e.textContent || '').trim()]; })
      .map(t => t.trim()).filter(t => t.length > 5 && t.length < 220);
    const alts = [...best.el.querySelectorAll('img[alt]')].map(e => e.alt.trim()).filter(t => t.length > 8);
    const links = anchors.map(a => (a.textContent || '').trim()).filter(t => t.length > 8 && t.length < 200);
    const attrs = [];
    for (const e of [best.el, ...best.el.querySelectorAll('*')].slice(0, 400)) {
      for (const at of e.attributes) {
        if (/end|clos|draw|date|time|expire|count/i.test(at.name) && /^\s*(20\d\d-\d\d-\d\d|\d{10}(\d{3})?\s*$)/.test(at.value)) attrs.push(at.value.trim());
      }
    }
    const raw = anchors.map(a => a.href.split('#')[0]).find(h => /\/$/.test(h) && !h.includes('?')) || url;
    out.push({ url: raw, text: best.text, heads, alts, links, attrs: attrs.slice(0, 6), image: picture(best.el), html: best.el.outerHTML.slice(0, 6000) });
  }
  return out;
}
"""
DETAIL_JS = r"""
(source) => {
  // Hide panels that advertise other competitions, so their prizes and dates are not read as this one's.
  const rx = new RegExp(source), here = location.pathname.replace(/\/+$/, '') + location.search;
  const other = (a) => {
    try {
      const u = new URL(a.getAttribute('href'), location.href); u.hash = '';
      return rx.test(u.href.replace(/\/+$/, '')) && u.pathname.replace(/\/+$/, '') + u.search !== here ? u.pathname + u.search : null;
    } catch (e) { return null; }
  };
  const panels = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    const id = other(a);
    if (!id) continue;
    let el = a;
    while (el.parentElement && el.parentElement !== document.body) {
      const p = el.parentElement;
      if ((p.innerText || '').length > 900 || p.querySelector('h1, input[type=range], form')) break;
      if ([...p.querySelectorAll('a[href]')].some(l => { const k = other(l); return k && k !== id; })) break;
      el = p;
    }
    if (/£|\d\s*%|sold/i.test(el.innerText || '') && !el.querySelector('h1')) panels.add(el);
  }
  for (const el of panels) el.style.setProperty('display', 'none', 'important');
  const h = [...document.querySelectorAll('h1,h2')].map(e => (e.textContent || '').trim()).filter(t => t.length > 5);
  const root = document.querySelector('main') || document.body;
  const attrs = [];
  const inside = (e) => { for (const p of panels) if (p.contains(e)) return true; return false; };
  for (const e of [...root.querySelectorAll('*')].slice(0, 2500)) {
    if (panels.size && inside(e)) continue;
    for (const at of e.attributes) {
      if (/end|clos|draw|expire|countdown/i.test(at.name) && /^\s*(20\d\d-\d\d-\d\d|\d{10}(\d{3})?\s*$)/.test(at.value)) attrs.push(at.value.trim());
    }
  }
  const og = document.querySelector('meta[property="og:image"], meta[name="twitter:image"]');
  let image = null;
  try { image = og && og.content ? new URL(og.content, location.href).href : null; } catch (e) { image = null; }
  if (image && /logo|favicon|default|placeholder/i.test(image)) image = null;
  return { image, heads: h, text: root.innerText || document.body.innerText || '', attrs: attrs.slice(0, 6) };
}
"""
CUT_DETAIL = re.compile(
    r"\n(?:related (?:competitions|products)|you may also like|more competitions|other (?:live )?competitions|"
    r"upcoming competitions|latest winners|recent winners|previous winners|ticket number\s+date|entry list)\b", re.I)


class Blocked(Exception):
    def __init__(self, message: str, hours: float) -> None:
        super().__init__(message)
        self.hours = hours


FINISHED = re.compile(
    r"(?i:\bended:|winning ticket|winner drawn|\bwon by\b|\bwon this\b|entries closed|opens soon|coming soon|^\s*(?:(?:competition|draw) )?closed\s*$|★ drawn)"
    r"|^\s*(?:Winner|WINNER):? (?!(?i:picks|takes|chooses|gets|selects|'s))[A-Z][A-Za-z]+", re.M)
TITLE_NOISE = re.compile(
    r"^closing (?:today|tomorrow|on )|^(?:\d+\s*[dhms]\b\s*)+$|\d\s*%|\btkts\b|per (?:ticket|entry)|add to (?:basket|cart)|closes? today|ends? in\b|^(?:enter now|enter (?:this )?competition|view|buy|get tickets|"
    r"sold|ends?\b|draws?\b|drawn|live|quick|cash alternative|share|toggle|from|only|just|tickets?|free entry|ending|hot\b|"
    r"unbeatable odds|low odds|win (?:live|today|instantly)|auto ?draw|save|original price|current price)|^[\d\s:/%£.,]+$", re.I)


CLOSED_NOW = re.compile(
    r"(?m)^\W*(?i:this (?:competition|draw|raffle|comp|giveaway) (?:has|is) (?:now )?(?:been )?(?:closed|ended|finished|over)\b"
    r"|(?:please be patient\W+)?we(?:'re|’re| are) picking (?:the |a |our )?winners?\b)")
MAYBE_CLOSED = re.compile(r"(?im)^\W*(?:competition|draw) (?:is )?(?:now )?closed\W*$")  # can be a banner about another draw


def pick_title(slug: str, card: dict[str, Any], thin: bool, site_name: str = "") -> str:
    """Choose the heading, link or line that best matches the page address."""
    words = {w for w in re.split(r"[^a-z0-9]+", slug.lower()) if len(w) > 1}
    fallback = clean_title(re.sub(r"[-_]+", " ", slug)).title()
    itself = re.sub(r"[^a-z0-9]", "", site_name.lower())
    pools = ((card["heads"], 0.5), (card["links"], 0.2), (card["alts"], 0.2), (card["text"].split("\n"), 0.1))
    best = (0.0, fallback)
    for options, bonus in pools:
        for i, raw in enumerate(options[:40]):
            t = clean_title(raw)
            if not 6 <= len(t) <= 175 or re.search(r"\bticket\s*(?:#|no\.?)\s*\d|^won\s|\bminutes? ago$|^play for \d+p$", t, re.I):
                continue  # the second test skips a recent winner's name and ticket
            if itself and re.sub(r"[^a-z0-9]|logo$", "", t.lower()) == itself:
                continue  # the site's own name
            have = {w for w in re.split(r"[^a-z0-9]+", t.lower().replace(",", "")) if len(w) > 1}
            overlap = len(words & have) / max(1, min(len(words), 8))
            if thin and overlap < 0.5 and any(re.search(r"[a-z]", w) for w in words):
                continue
            score = 3 * min(1.0, overlap) + bonus + min(len(t), 60) / 120 - 0.03 * i - (2.0 if TITLE_NOISE.search(t) else 0)
            if score > best[0]:
                best = (score, t)
    label = best[1]
    if len(label) <= 16 and not re.search(r"[£\d]", label) and len(words) >= 3 and not words & set(re.split(r"[^a-z0-9]+", label.lower())):
        return fallback  # a short label such as "Standard", not the prize
    return label


class SiteScanner:
    """Scans one site in its own browser context, one page at a time."""

    def __init__(self, browser: Any, site: dict[str, Any], settings: dict[str, Any], user_agent: str) -> None:
        self.browser, self.site, self.settings, self.ua = browser, site, settings, user_agent
        self.robots = Robots()
        self.json_objects: list[dict[str, Any]] = []
        self.page: Any = None
        self.last_html = ""
        self.last_text = ""
        self.sample_cards: list[str] = []
        self.requests = 0
        self.flagged = False  # has this site asked for a file from a flagged store?

    async def __aenter__(self) -> "SiteScanner":
        self.robots = await asyncio.to_thread(fetch_robots, self.site["url"], self.ua)
        self.context = await self.browser.new_context(
            user_agent=self.ua, locale="en-GB", timezone_id="Europe/London",
            viewport={"width": random.choice([1366, 1440, 1536]), "height": random.choice([820, 864, 900])},
            extra_http_headers={"Accept-Language": "en-GB,en;q=0.9"})
        await self.context.route("**/*", self._route)
        self.page = await self.context.new_page()
        self.page.on("response", lambda r: asyncio.create_task(self._sniff(r)))
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.context.close()

    async def _route(self, route: Any) -> None:
        req = route.request
        try:
            if FLAGGED.search(req.url):
                if not self.flagged:
                    self.flagged = True
                    print(f"{self.site['name']}: left out a file from {urlparse(req.url).netloc}, a shared store that security software warns about", flush=True)
                await route.abort()
            elif req.resource_type in BLOCK_TYPES or BLOCK_HOSTS.search(req.url):
                await route.abort()
            else:
                await route.continue_()
        except Exception:  # the page may close while requests are in flight
            pass

    async def _sniff(self, resp: Any) -> None:
        """Keep JSON the page loads for itself, when robots.txt permits that address."""
        try:
            if resp.request.resource_type not in ("xhr", "fetch") or "json" not in (resp.headers.get("content-type") or ""):
                return
            host = urlparse(self.site["url"]).netloc.removeprefix("www.")
            if not urlparse(resp.url).netloc.endswith(host) or not self.robots.allowed(resp.url):
                return
            body = await resp.text()
            if len(body) < 3_000_000:
                self.json_objects.extend(walk(json.loads(body)))
        except Exception:  # a late or malformed response must never break a scan
            return

    async def open(self, url: str, settle: float = 1.2) -> int:
        if not self.robots.allowed(url):
            raise Blocked("robots.txt asks automated visitors not to read this page", 24)
        if self.requests:
            await asyncio.sleep(max(self.robots.delay, random.uniform(1.1, 2.6)))
        self.requests += 1
        resp = await self.page.goto(url, wait_until="domcontentloaded", timeout=35_000)
        status = resp.status if resp else 0
        await self.page.wait_for_timeout(int(settle * 1000))
        if status in (401, 403, 429, 503):
            retry = resp.headers.get("retry-after", "") if resp else ""
            hours = float(retry) / 3600 if retry.isdigit() else {429: 2, 503: 0.5}.get(status, 12)
            raise Blocked(f"Site answered {status}; pausing visits", max(0.25, hours))
        title = await self.page.title()
        if BLOCKED_TEXT.search(title):
            raise Blocked("Site is showing a bot check; pausing visits", 12)
        return status

    async def collect_cards(self, url: str, expected: int = 0) -> list[dict[str, Any]]:
        await self.open(url)
        previous, steady = -1, 0
        for step in range(24):
            count = await self.page.evaluate(
                "s => new Set([...document.querySelectorAll('a[href]')].map(a => a.href).filter(h => new RegExp(s).test(h.split('#')[0].replace(/[?&](from|utm_[a-z]+|ref)=[^&]*/g, '')))).size",
                self.site["link_pattern"])
            steady = steady + 1 if count == previous and count > 0 else 0
            previous = count
            if steady >= 4 and step >= 8 and (count >= 0.6 * expected or step >= 20):
                break  # nothing new is appearing, and about as many as last time are here
            if count == 0 and step >= 6:
                await self.page.wait_for_timeout(900)  # slow site: give its list time to arrive
            await self.page.mouse.wheel(0, 2200)
            await self.page.wait_for_timeout(420)
        cards = await self.page.evaluate(CARDS_JS, [self.site["link_pattern"], KEEP_PARAMS])
        self.last_html = await self.page.content()
        self.last_text = await self.page.evaluate("document.body.innerText")
        home = urlparse(self.site["url"]).netloc.removeprefix("www.")
        cards = [c for c in cards if urlparse(c["url"]).netloc.removeprefix("www.") == home]  # not a link in a cookie notice
        self.sample_cards = [c["html"] for c in cards[:2]]
        if not cards and (BLOCKED_TEXT.search(await self.page.title()) or (len(self.last_text) < 400 and ROBOT_TEXT.search(self.last_text))):
            raise Blocked("Site is showing a bot check; pausing visits", 12)
        self.json_objects.extend(embedded_objects(self.last_html))
        return cards

    def card_to_draw(self, card: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        if FINISHED.search(card["text"]) or UNTIL_SOLD_OUT.search(card["text"]):
            return None
        card["url"] = re.sub(r"%[0-9a-fA-F]{2}", lambda m: m[0].upper(), card["url"])
        if re.search(r"\bticket\s*#\s*\d+\s*[-–]", card["text"], re.I):
            card = {**card, "text": "", "heads": []}  # a feed of recent winners; the competition's own page has the facts
        u = urlparse(card["url"])
        slug = unquote(u.path.rstrip("/").rsplit("/", 1)[-1])
        if re.fullmatch(r"(?:ended|completed|finished|closed|past|previous|live|current|upcoming|all|featured|drawn|results|winners)(?:-(?:competitions?|draws?|raffles?))?", slug):
            return None  # an index page, not a competition
        if u.query:
            slug = " ".join(v for _, v in parse_qsl(u.query)) or slug
        thin = not re.search(r"£|\d\s*%|\d\s*/\s*\d|\b\d{1,2}p\b|\bfree\b", card["text"], re.I)
        title = pick_title(slug, card, thin, self.site["name"])
        extra = match_embedded(card["url"], self.json_objects)
        if extra and len(clean_title(extra["title"])) >= 8:
            title = clean_title(extra["title"])
        if re.fullmatch(r"(?:enter|view|buy|play|see|more|read)(?: (?:draw|now|here|competition|comp|details?|tickets?|info|more|prize))*", title.strip(" !.:"), re.I):
            return None  # only a button was readable, so there is nothing to say what the prize is
        d = parse_fields(title, card["text"], now, card["attrs"], slug)
        d["category"] = categorise(title, self.site.get("default_category", "Other"))
        stated = re.search(r"\bodds: ?1 in ([\d.]+)", card["text"], re.I)
        if stated and self.site.get("default_category") == "Instant-win games":
            d["instant_odds"] = max(1.0, float(stated[1].rstrip(".") or 1))
        if d.get("instant_left") is not None:
            d["instant_sold"], d["instants_at"] = d.get("sold"), db.iso(now)
        if self.site.get("counts_on_page"):  # its list counts up from zero as an animation, so only the competition's own page is right
            d["total"] = d["sold"] = d["pct_sold"] = d["instant_sold"] = None
        d["listed_exact"] = d.get("sold") is not None and not d.get("sold_is_estimate")
        if extra:
            merge_embedded(d, extra)
            d["listed_exact"] = d["listed_exact"] or bool(extra.get("total") and d.get("sold") is not None and not d.get("sold_is_estimate"))
            card["image"] = card.get("image") or extra.get("image")
        path = u.path.rstrip("/") + (f"?{u.query}" if u.query else "")
        d.update(draw_key=f"{self.site['id']}|{path}", site_id=self.site["id"], url=card["url"], title=title,
                 image=card.get("image"))
        return d

    async def add_detail(self, d: dict[str, Any], now: datetime) -> None:
        """Visit one competition page and fill in whatever the listing lacked."""
        self.json_objects = []
        await self.open(d["url"], settle=1.8)
        info = await self.page.evaluate(DETAIL_JS, self.site["link_pattern"])
        html = await self.page.content()
        self.last_html, self.last_text = html, info["text"]
        text = clean_text(info["text"])
        cut = CUT_DETAIL.search(text, 400)
        text = text[:cut.start()] if cut else text
        d["image"] = d.get("image") or info.get("image")
        title = d["title"]
        heading = next((clean_title(h) for h in info["heads"] if len(clean_title(h)) > 8), "")
        if not heading and re.fullmatch(r"[\d\s-]+", title):  # no heading either, so the line that names the prize
            lines = [clean_title(x) for x in text.split("\n")]
            heading = next((x for x in lines if 12 <= len(x) <= 140 and re.search(r"\bwin (?:an? |the |this |£)", x, re.I) and lines.count(x) == 1), "")
        if heading and (re.fullmatch(r"[\d\s-]+", title) or (re.search(re.escape(title[:14]), heading, re.I) and len(heading) > len(title))):
            title = heading
        at = text.lower().find(title[:18].lower())
        body = text[max(0, at - 700):][:9000] if at > 700 else text[:9000]
        slug = urlparse(d["url"]).path
        f = parse_fields(title, body, db.utcnow(), info["attrs"], slug)
        wins = parse_instant(title, body[:2600] + "\n" + text[at if at > 0 else 0:][:60000])
        if not re.search(r"instant", title, re.I) and not f["instant_like"]:
            wins.pop("instant_pool", None)  # usually a banner for a different competition
        f.pop("instant_pool", None)
        f.update(wins)
        f["category"] = d.get("category")
        extra = match_embedded(d["url"], self.json_objects + embedded_objects(html))
        if extra:
            merge_embedded(f, extra)
        d["title"], d["reader"] = title, READER
        exact_listing = bool(d.pop("listed_exact", False) and d.get("total"))
        if exact_listing:
            if f.get("total") == d["total"] and (f.get("sold") or 0) > d["sold"] and not f.get("sold_is_estimate"):
                d["sold"] = f["sold"]  # some lists lag a few minutes behind the competition's own page
            f["total"] = f["sold"] = None
        elif d.get("pct_sold") is not None and f.get("total") and f.get("sold") is not None:
            if abs(100 * f["sold"] / f["total"] - d["pct_sold"]) > 4:
                f["sold"] = None
        for key in ("total", "max_per_user", "cash_alt", "instant_pool", "started_at"):
            if f.get(key) is not None and (d.get(key) is None or key == "total"):
                d[key] = f[key]
        if d.get("prize_value") is None or f.get("value_source") == "cash prize":
            if f.get("prize_value") is not None:
                d["prize_value"], d["value_source"] = f["prize_value"], f["value_source"]
        if d.get("price") is None:
            d["price"] = f.get("price")
        if f.get("sold") is not None and not (f.get("sold_is_estimate") and d.get("sold") is not None):
            d["sold"], d["sold_is_estimate"] = f["sold"], f.get("sold_is_estimate", 0)
        elif d.get("sold") is None and d.get("pct_sold") is not None and d.get("total"):
            d["sold"], d["sold_is_estimate"] = round(d["pct_sold"] / 100 * d["total"]), 1
        if f.get("end_at") and (d.get("end_at") is None or d.get("end_precision") != "exact" or (extra and extra.get("end"))):
            d["end_at"], d["end_precision"] = f["end_at"], f["end_precision"]
        d["bundles"] = parse_bundles(body, d.get("price")) or d.get("bundles") or []
        d["postal"] = max(int(d.get("postal") or 0), f["postal"])
        d["draw_type"] = f.get("draw_type", "main")
        add_instants(d, self.site["name"], info["text"], html)
        d["category"] = categorise(title, self.site.get("default_category", "Other"), bool(d.get("instants_at")))
        d["detail_at"], d["from_detail"] = db.iso(db.utcnow()), True
        later = db.parse_iso(d.get("end_at"))
        # Some sites leave a competition on their list after its entries have closed.
        d["shut"] = bool(CLOSED_NOW.search(body[:4000]) or (MAYBE_CLOSED.search(body[:4000]) and not (later and later > db.utcnow())))


def hidden_words(html: str) -> str:
    """A page's words including closed tabs, where some sites keep their instant-win list."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()
    for tag in soup(["td", "th"]):
        tag.append("\t")
    for tag in soup(["p", "li", "div", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "summary", "button", "section"]):
        tag.append("\n")
    return soup.get_text(" ")


def add_instants(d: dict[str, Any], site_name: str, raw: str, html: str = "") -> bool:
    """Record the instant prizes a competition's page lists. True if it has any."""
    figures = d.get("total"), d.get("sold")
    found = instants.read(d["title"], raw, site_name, "", *figures)
    if not found.get("prizes") and html and (found or INSTANT_LIKE.search(d["title"]) or re.search(r"instant[- ]?(?:win|prize)", raw, re.I)):
        found = instants.read(d["title"], raw, site_name, hidden_words(html), *figures)
    if not found:
        return False
    prizes = found.get("prizes") or []
    d["instants"] = json.dumps([{k: p[k] for k in ("n", "v", "k", "t", "l")} for p in prizes[:150]], ensure_ascii=False)
    d["instant_total"], d["instant_left"] = found.get("total"), found.get("left")
    if not d["instant_total"] and d["instant_left"]:
        d["instant_total"] = 0  # says "not known" where an empty value would keep an older guess
    if found.get("pool"):
        d["instant_pool"] = found["pool"]
    d["instant_sold"], d["instants_at"] = d.get("sold"), db.iso(db.utcnow())
    return True


def read_pasted(title: str, site_name: str, text: str) -> dict[str, Any]:
    """Facts from a competition page that the person copied and pasted in themselves."""
    f = parse_fields(title, text, db.utcnow())
    out = {k: f.get(k) for k in ("price", "total", "sold", "max_per_user", "end_at", "end_precision", "cash_alt")}
    if f.get("sold_is_estimate"):
        out["sold"] = None
    if not out["total"]:
        plain = clean_text(text)
        for rx in (r"(?:max(?:imum)?|total|number of|limited to|only)\W{0,3}(?:number of |of )?(?:entries|tickets)(?: available)?\W{0,4}\n?\s*(?:is |of )?" + NUM,
                   NUM + r"\s*\n?\s*(?:max(?:imum)?|total)\s*(?:number of )?(?:entries|tickets)",
                   r"(?:limited to|maximum of|max of|total of|only)\s*" + NUM + r"\s*(?:entries|tickets)"):
            for m in re.finditer(rx, plain, re.I):
                if to_int(m[1]) >= 50 and not re.match(r"\s*\n?\s*(?:per|each|a) (?:person|user|household|entrant)", plain[m.end():m.end() + 40], re.I):
                    out["total"] = to_int(m[1])
                    break
            if out["total"]:
                break
    d = {"title": title, "total": out["total"], "sold": out["sold"]}
    if add_instants(d, site_name, text):
        out.update({k: d.get(k) for k in ("instant_total", "instant_left", "instant_pool", "instants_at")}, instants=json.loads(d["instants"]))
    return out


def is_complete(d: dict[str, Any]) -> bool:
    return d.get("price") is not None and bool(d.get("total")) and d.get("sold") is not None and bool(d.get("end_at"))


def write_diagnostic(scanner: SiteScanner, problem: str, draws: list[dict[str, Any]]) -> str:
    """Save a compact, paste-able report plus the page's cleaned HTML."""
    db.ERROR_DIR.mkdir(exist_ok=True)
    sid = scanner.site["id"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    soup = BeautifulSoup(scanner.last_html or "", "lxml")
    for tag in soup(["script", "style", "svg", "noscript", "iframe", "link", "meta"]):
        tag.decompose()
    (db.ERROR_DIR / f"{sid}-{stamp}.html").write_text(str(soup)[:900_000], encoding="utf-8")

    def tidy(fragment: str) -> str:
        s = BeautifulSoup(fragment, "lxml")
        for tag in s(["script", "style", "svg", "noscript"]):
            tag.decompose()
        return re.sub(r"\s+", " ", s.body.decode_contents() if s.body else "")[:2200]

    sample = [{k: d.get(k) for k in ("title", "price", "total", "sold", "pct_sold", "end_at", "cash_alt")} for d in draws[:5]]
    links = list(dict.fromkeys(a["href"] for a in soup("a", href=True)))[:60]
    report = "\n".join([
        "=== COMPSCOUT DIAGNOSTIC SNAPSHOT ===",
        f"site: {sid} ({scanner.site['name']})", f"time: {stamp}", f"page: {scanner.page.url}",
        f"problem: {problem}", f"link_pattern: {scanner.site['link_pattern']}", "",
        "--- what was extracted ---", json.dumps(sample, indent=1, ensure_ascii=False), "",
        "--- sample card HTML ---", *(tidy(c) for c in scanner.sample_cards), "",
        "--- links on page ---", *links, "",
        "--- visible text ---", clean_text(scanner.last_text)[:6000], "=== END ==="])
    path = db.ERROR_DIR / f"{sid}-{stamp}.txt"
    path.write_text(report, encoding="utf-8")
    for ext in ("txt", "html"):
        for old in sorted(db.ERROR_DIR.glob(f"{sid}-*.{ext}"))[:-3]:
            old.unlink(missing_ok=True)
    return path.name


def store(site: dict[str, Any], draws: list[dict[str, Any]]) -> None:
    mine = db.watch_keys() | {e["draw_key"] for e in db.ledger() if e["outcome"] == "pending"}
    for d in draws:
        res = db.upsert_draw(d)
        if res["moved"] and d["draw_key"] in mine:  # the rest are listed under Manage sites, without an alert
            old, new = (db.parse_iso(x).astimezone(UK).strftime("%a %d %b %H:%M") for x in res["moved"])
            db.add_alert("extension", f"{site['name']} moved a draw date later: {d['title']} ({old} → {new})",
                         d["draw_key"], f"ext:{d['draw_key']}:{res['moved'][1]}")


def page_data_cards(site: dict[str, Any], objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cards for draws that a site's own list page describes in full but links to only as a group."""
    cards = {}
    for o in objects:
        page = (site.get("page_data") or {}).get(o.get("kind"))
        if page and str(o.get("state")).lower() == "active":
            slug = o["slugs"][0]
            cards[slug] = {"url": urljoin(site["url"], f"/competitions/{slug}"), "open": page, "text": o["title"], "heads": [o["title"]],
                           "links": [], "alts": [], "attrs": [], "image": o.get("image"), "html": ""}
    return list(cards.values())


def doubtful(d: dict[str, Any], known: dict[str, Any]) -> bool:
    """Whether the counts from one competition's page need checking against the site's list.

    A page can show other counts, such as prizes left. Totals rarely change and sold tickets stay sold,
    so a different total or a big drop is usually a misreading.
    """
    if d["sold"] is None or known["sold"] is None:
        return d["sold"] is None
    if known["total"] and d.get("total") != known["total"]:
        return True
    slack = 0.011 * (known["total"] or 0) + 1 if known["sold_is_estimate"] else max(5, 0.1 * known["sold"])
    return known["sold"] - d["sold"] > slack or bool(known["total"] and d["sold"] - known["sold"] > 0.25 * known["total"])


async def sales_from_list(sc: SiteScanner, site: dict[str, Any], wanted: dict[str, dict[str, Any]]) -> None:
    """Fill in how many have sold from the site's list, for competitions whose own page didn't say or didn't add up."""
    for listing in site["listing_urls"]:
        for card in await sc.collect_cards(listing) + page_data_cards(site, sc.json_objects):
            seen = sc.card_to_draw(card, db.utcnow())
            d = wanted.get(seen["draw_key"]) if seen else None
            if d and (seen.get("sold") is not None or seen.get("pct_sold") is not None):
                sold, total = d.pop("page_said")
                if seen.get("sold") is not None and not seen.get("sold_is_estimate"):
                    d["sold"], d["total"] = seen["sold"], seen.get("total") or d["total"]
                elif sold is not None and total and seen.get("pct_sold") is not None and abs(100 * sold / total - seen["pct_sold"]) <= 4:
                    d["sold"], d["total"] = sold, total  # the list agrees with the page after all
                else:
                    d["sold"], d["pct_sold"], d["sold_is_estimate"] = seen.get("sold"), seen.get("pct_sold"), 1
                    d["total"] = seen.get("total") or d["total"]
                del wanted[seen["draw_key"]]
        if not wanted:
            return


async def scan_site(browser: Any, site: dict[str, Any], settings: dict[str, Any], ua: str,
                    only: list[dict[str, Any]] | None = None) -> str:
    """Scan a site (or just some of its draws) and record the outcome."""
    started = time.monotonic()
    state = db.health().get(site["id"], {})
    cooldown = db.parse_iso(state.get("cooldown_until"))
    if cooldown and cooldown > db.utcnow():
        return f"{site['name']}: resting until {cooldown.astimezone(UK):%H:%M}"
    draws: list[dict[str, Any]] = []
    list_only = bool(site.get("list_only"))  # its competition pages turn automated visitors away, so only its public list is read
    if list_only:
        only = None
    try:
        async with SiteScanner(browser, site, settings, ua) as sc:
            if only is not None:
                unsure: dict[str, dict[str, Any]] = {}
                for row in only[: sc.robots.pages(len(only), 240)]:
                    d = {**row, "bundles": json.loads(row["bundles"] or "[]"), "instants_at": None}
                    d["sold"], d["pct_sold"] = None, None
                    await sc.add_detail(d, db.utcnow())
                    if doubtful(d, row):
                        d["page_said"] = d["sold"], d.get("total")
                        d["sold"], d["pct_sold"], d["sold_is_estimate"] = None, None, 0  # storing it keeps the count already known
                        d["total"] = row["total"] or d.get("total")
                        if d.get("instants_at"):
                            d["instant_sold"] = row["sold"]
                        if not d["shut"]:
                            unsure[d["draw_key"]] = d
                    draws.append(d)
                if unsure and not site.get("counts_on_page"):
                    await sales_from_list(sc, site, unsure)
                store(site, draws)
                return f"{site['name']}: refreshed {len(draws)} watched draw(s)"

            now = db.utcnow()
            seen: set[str] = set()
            expected = db.rows("SELECT COUNT(*) AS n FROM draws WHERE site_id=? AND status='active' AND missed_scans=0"
                               " AND (end_at IS NULL OR end_at > ?)", (site["id"], db.iso(now)))[0]["n"]
            for listing in site["listing_urls"]:
                cards = await sc.collect_cards(listing, expected // len(site["listing_urls"]))
                for card in cards + page_data_cards(site, sc.json_objects):
                    d = sc.card_to_draw(card, db.utcnow())
                    if not d or d["draw_key"] in seen:
                        continue
                    d["url"] = card.get("open") or d["url"]
                    end = db.parse_iso(d.get("end_at"))
                    if end and end < now - timedelta(minutes=5):
                        continue
                    seen.add(d["draw_key"])
                    draws.append(d)
            found = len(draws)
            title = await sc.page.title()
            if HIJACK_TEXT.search(title):
                raise RuntimeError(f"The site now looks like something else: “{title[:80]}”")
            store(site, draws)

            known = {r["draw_key"]: r for r in db.rows("SELECT * FROM draws WHERE site_id=?", (site["id"],))}
            horizon = db.iso(now + timedelta(days=400)) or ""

            def need(d: dict[str, Any]) -> tuple[int, str]:
                k = known.get(d["draw_key"], {})
                merged = {f: d.get(f) if d.get(f) is not None else k.get(f) for f in ("price", "total", "sold", "end_at")}
                if d.get("pct_sold") is not None and merged["total"]:
                    merged["sold"] = merged["sold"] if merged["sold"] is not None else 0
                visited = db.parse_iso(k.get("detail_at"))
                soon = merged["end_at"] and merged["end_at"] < (db.iso(now + timedelta(hours=24)) or "")
                counted = db.parse_iso(k.get("instants_at"))
                if counted and now - counted > timedelta(hours=3 if soon else 10):
                    return 1, merged["end_at"] or horizon  # instant prizes go as tickets sell, so count them again
                if site.get("counts_on_page") and visited and now - visited > timedelta(minutes=90):
                    return 1, merged["end_at"] or horizon
                old_reader = visited and (k.get("reader") or 0) < READER
                if visited and now - visited < timedelta(hours=6) and not old_reader:
                    return 9, ""
                part = d["pct_sold"] / 100 if d.get("pct_sold") is not None else (merged["sold"] or 0) / (merged["total"] or 1)
                if soon and not visited and is_complete(merged) and part < 0.3:
                    return 0, ""  # looks like a bargain: confirm its date and sales first
                if not is_complete(merged):
                    return (0 if not old_reader else 1), merged["end_at"] or horizon
                if not visited or old_reader:
                    return (1 if INSTANT_LIKE.search(d["title"]) else 2 if not visited else 3), merged["end_at"] or horizon
                return 9, ""

            queue = [d for d in draws if need(d)[0] < 9]
            queue.sort(key=need)
            queue = [d for d in queue if need(d)[0] < 3] + [d for d in queue if need(d)[0] == 3][:2]  # pages read before, a few at a time
            # Read a little further while basic facts such as the closing date are still missing.
            gaps = sum(need(d)[0] == 0 for d in queue)
            batch = 0 if list_only else sc.robots.pages(int(settings["detail_pages_per_site"]), 270 if gaps > 2 else 150)
            for d in queue[:batch]:
                try:
                    await sc.add_detail(d, db.utcnow())
                except Blocked:
                    raise
                except Exception as exc:  # one bad page must not lose the rest of the site
                    print(f"  {site['id']}: skipped {d['url']} ({type(exc).__name__})", file=sys.stderr)
                    continue
                end = db.parse_iso(d.get("end_at"))
                if end and end < db.utcnow() - timedelta(minutes=5):
                    continue
                store(site, [d])

            stored = db.rows("SELECT * FROM draws WHERE site_id=? AND status='active'", (site["id"],))
            complete = sum(is_complete(r) for r in stored if r["draw_key"] in seen)
            status, message, snap = "ok", f"{found} draws, {complete} with full odds data", None
            if found == 0:
                await sc.page.goto(site["listing_urls"][0], wait_until="domcontentloaded", timeout=30_000)
                await sc.page.wait_for_timeout(1500)
                sc.last_html, sc.last_text = await sc.page.content(), await sc.page.evaluate("document.body.innerText")
                status, message = "broken", "The page opened but no competitions appeared. The site may be slow, or its layout may have changed"
            elif list_only:
                message = f"{found} draws, {complete} with full odds data. The site's list hides the ticket total for the rest"
            elif complete < 0.4 * found and len(queue) <= batch:
                status, message = "partial", f"Only {complete} of {found} draws have full odds data"
            half_loaded = expected >= 8 and 0 < found < 0.5 * expected
            if half_loaded:
                status, message = "partial", f"Only {found} of about {expected} competitions loaded, so the earlier list is kept"
            if status != "ok":
                snap = write_diagnostic(sc, message, draws)
            if found and not half_loaded:
                db.close_missing(site["id"], seen)
            db.set_health(site["id"], status=status, found=found, complete=complete, message=message, snapshot_file=snap,
                          seconds=round(time.monotonic() - started, 1), cooldown_until=None,
                          fail_streak=0 if status == "ok" else (state.get("fail_streak") or 0) + 1)
            return f"{site['name']}: {message}"
    except Blocked as exc:
        until = db.utcnow() + timedelta(hours=exc.hours)
        db.set_health(site["id"], status="resting", message=str(exc), cooldown_until=db.iso(until),
                      seconds=round(time.monotonic() - started, 1), fail_streak=(state.get("fail_streak") or 0) + 1)
        return f"{site['name']}: {exc}"
    except Exception as exc:  # recorded per site so the other sites still get scanned
        message = f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}" if str(exc) else type(exc).__name__
        db.set_health(site["id"], status="error", message=message, seconds=round(time.monotonic() - started, 1),
                      fail_streak=(state.get("fail_streak") or 0) + 1)
        return f"{site['name']}: {message}"


async def open_browser(pw: Any) -> Any:
    """The hidden browser that reads the sites."""
    rules = " , ".join(f"MAP *.{h} ~NOTFOUND" for h in FLAGGED_STORES)
    return await pw.chromium.launch(headless=True, args=[f"--host-resolver-rules={rules}"])


def browser_user_agent(version: str) -> str:
    system = {"win32": "Windows NT 10.0; Win64; x64", "darwin": "Macintosh; Intel Mac OS X 10_15_7"}.get(
        sys.platform, "X11; Linux x86_64")
    return (f"Mozilla/5.0 ({system}) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{version.split('.')[0]}.0.0.0 Safari/537.36")


async def run(site_ids: list[str] | None = None, draw_keys: list[str] | None = None) -> int:
    from playwright.async_api import async_playwright

    import optimizer

    settings = db.get_settings()
    sites = {s["id"]: s for s in db.load_sites() if s["enabled"]}
    work: list[tuple[dict[str, Any], list[dict[str, Any]] | None]] = []
    if draw_keys:
        kind = "sniper"
        wanted = db.rows(f"SELECT * FROM draws WHERE draw_key IN ({','.join('?' * len(draw_keys))})", draw_keys)
        for sid in dict.fromkeys(r["site_id"] for r in wanted):
            if sid in sites:
                work.append((sites[sid], [r for r in wanted if r["site_id"] == sid]))
    else:
        kind = "site" if site_ids else "scan"  # refreshing one site must not wait for a full scan
        chosen = [s for sid, s in sites.items() if not site_ids or sid in site_ids]
        random.shuffle(chosen)
        seen = db.health()  # sites that ask for long pauses go first, so the rest fit in around them
        chosen.sort(key=lambda s: (seen.get(s["id"], {}).get("seconds") or 0) < 90)
        work = [(s, None) for s in chosen]
    if not work:
        print("Nothing to scan: no enabled sites matched.")
        return 0
    job = db.start_job(kind, len(work))
    if job is None:
        print("A scan is already running.")
        return 0
    done = 0
    try:
        async with async_playwright() as pw:
            browser = await open_browser(pw)
            ua = browser_user_agent(browser.version)
            gate = asyncio.Semaphore(max(1, int(settings["concurrency"])))

            async def one(site: dict[str, Any], only: list[dict[str, Any]] | None) -> None:
                nonlocal done
                async with gate:
                    try:
                        line = await asyncio.wait_for(scan_site(browser, site, settings, ua, only), timeout=420)
                    except asyncio.TimeoutError:
                        line = f"{site['name']}: took too long, will retry next scan"
                        db.set_health(site["id"], status="error", message="Timed out after 7 minutes")
                    done += 1
                    db.update_job(job, done=done, message=line)
                    print(line, flush=True)

            await asyncio.gather(*(one(s, o) for s, o in work))
            await browser.close()
        db.close_expired()
        new_alerts = optimizer.raise_alerts(settings)
        db.finish_job(job, f"Scanned {len(work)} site(s), {new_alerts} new alert(s)")
        if kind == "scan":
            db.prune_history()
    except Exception as exc:
        db.finish_job(job, f"Failed: {type(exc).__name__}: {str(exc)[:200]}")
        raise
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Scan UK competition sites")
    ap.add_argument("--all", action="store_true", help="scan every enabled site (the default)")
    ap.add_argument("--sites", help="comma-separated site ids")
    ap.add_argument("--draws", help="comma-separated draw keys to refresh")
    args = ap.parse_args()
    return asyncio.run(run(
        [s.strip() for s in args.sites.split(",")] if args.sites else None,
        [s.strip() for s in args.draws.split(",")] if args.draws else None))


if __name__ == "__main__":
    raise SystemExit(main())
