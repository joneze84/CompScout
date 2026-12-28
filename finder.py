"""Search for a prize by name, forgiving spelling, spacing and different names for the same thing."""
from __future__ import annotations

import difflib
import re
from collections import Counter
from typing import Any, Iterable

SAME = [  # (what people and sites write, the one spelling used for matching)
    (r"play ?station ?(\d)|\bps ?(\d)\b", r"ps\1\2"), (r"\bx ?box\b", "xbox"), (r"\bi ?phones?\b", "iphone"), (r"\bi ?pads?\b", "ipad"),
    (r"\bmac ?books?\b", "macbook"), (r"\bair ?pods?\b", "airpods"), (r"\be[- ]?bikes?\b|electric bikes?", "ebike"),
    (r"\bmotor[- ]?bikes?\b|motorcycles?", "motorbike"), (r"\bcamper ?vans?\b|motor ?homes?", "campervan"), (r"pok[eé]mon", "pokemon"),
    (r"\btvs?\b|televisions?", "tv"), (r"\bvw\b", "volkswagen"), (r"\bmerc\b", "mercedes"), (r"\blandrover\b", "land rover"), (r"\brangerover\b", "range rover"),
    (r"\blap ?tops?\b", "laptop"), (r"\bgraphics cards?\b", "gpu"), (r"\bgift ?cards?\b|\bvouchers?\b", "voucher"), (r"\bholidays?\b", "holiday"),
    (r"\bnew ?build|\bhouses?\b", "house"), (r"\bwatches\b", "watch"), (r"\bcars\b", "car"), (r"\bseries ?([xs])\b", r"series\1"), (r"\brtx ?(\d{4})", r"rtx \1"),
]
# Words that name a kind of prize rather than a prize, so everything in the category counts.
KINDS = {"car": "Cars", "cash": "Cash", "money": "Cash", "house": "Houses", "home": "Houses", "campervan": "Vans & campers", "van": "Vans & campers",
         "motorbike": "Motorbikes & e-bikes", "ebike": "Motorbikes & e-bikes", "bike": "Motorbikes & e-bikes", "watch": "Watches", "jewellery": "Gold, silver & jewellery",
         "phone": "Phones & tablets", "tablet": "Phones & tablets", "console": "Gaming & consoles", "gaming": "Gaming & consoles", "laptop": "PCs & laptops",
         "pc": "PCs & laptops", "tv": "TV, audio & smart home", "camera": "Gadgets & cameras", "drone": "Gadgets & cameras", "pokemon": "Pokémon & TCG", "lego": "LEGO",
         "toy": "Toys & collectables", "coffee": "Kitchen & coffee", "vacuum": "Home & cleaning", "perfume": "Beauty & fragrance", "tools": "Tools & DIY",
         "tool": "Tools & DIY", "fishing": "Fishing", "golf": "Golf", "guitar": "Guitars & music", "whisky": "Whisky, wine & beer", "holiday": "Holidays & experiences",
         "concert": "Concerts, sport & events", "tickets": "Concerts, sport & events", "voucher": "Vouchers & gift cards"}
SMALL = {"a", "an", "the", "of", "with", "and", "for", "win", "new", "x", "in", "to", "any", "some"}


def words_of(text: str) -> list[str]:
    text = text.lower().replace("’", "'").replace("£", " ")
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    text = re.sub(r"\b(\d+(?:\.\d+)?) ?k\b", lambda m: f"{float(m[1]) * 1000:.0f}", text)
    for pattern, spelling in SAME:
        text = re.sub(pattern, lambda m, s=spelling: re.sub(r"\\(\d)", lambda g: m[int(g[1])] or "", s), text)
    return re.findall(r"[a-z0-9]+(?:'s)?", text)


def has(word: str, among: set[str]) -> bool:
    """A number must match exactly, so 17 never finds 2017. A longer word may be the start of another."""
    if word in among or word.rstrip("s") in among or word + "s" in among:
        return True
    return len(word) >= 3 and not word.isdigit() and any(w.startswith(word) for w in among)


def readings(query: str) -> list[list[str]]:
    """The words of each alternative in "rolex or omega, tudor"."""
    out = []
    for part in re.split(r"\s+or\s+|(?<!\d),|,(?!\d)|/", query, flags=re.I):
        kept = [w for w in words_of(part) if w not in SMALL]
        if kept:
            out.append(kept)
    return out


def nearest(word: str, titles: list[set[str]]) -> str:
    """The word itself if any title has it, otherwise the likeliest spelling of it: close, then common."""
    if word.isdigit() or len(word) < 4 or any(has(word, t) for t in titles):
        return word
    known = Counter(w for t in titles for w in t if len(w) >= 4 and not w.isdigit())
    close = difflib.get_close_matches(word, sorted(known), 5, 0.75)
    return max(close, key=lambda w: known[w]) if close else word


def find(query: str, draws: Iterable[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Competitions for a prize, as (draw, ""), or (draw, instant prize name) when it is only one of the instant prizes."""
    options, pool = readings(query), list(draws)
    if not options:
        return []
    options += [["".join(words)] for words in options if len(words) == 2 and words[0].isalpha()]  # "air wrap" for Airwrap
    seen = [(d, set(words_of(d["title"]))) for d in pool]

    def search(wanted: list[list[str]]) -> list[tuple[dict[str, Any], str]]:
        out = []
        for d, title in seen:
            for words in wanted:
                kind = len(words) == 1 and KINDS.get(words[0]) == d.get("category")
                if kind or all(has(w, title) for w in words):
                    out.append((d, ""))
                    break
                # A sum of money as an instant prize is everywhere, so only look for things.
                if any(not w.isdigit() for w in words) and not (len(words) == 1 and words[0] in KINDS) and "cash" not in words:
                    hit = next((p["n"] for p in d.get("instants") or [] if p.get("l") != 0 and all(has(w, set(words_of(p["n"]))) for w in words)), None)
                    if hit:
                        out.append((d, hit))
                        break
        return out

    found = search(options)
    if found:
        return found
    # Nothing at all: try the nearest spelling that appears in a title.
    titles = [title for _, title in seen]
    fixed = [[nearest(w, titles) for w in words] for words in options]
    return search(fixed) if fixed != options else []


def spelling(query: str, draws: Iterable[dict[str, Any]]) -> str | None:
    """The corrected search, when find() had to correct one."""
    titles = [set(words_of(d["title"])) for d in draws]
    wanted = [w for words in readings(query) for w in words]
    near = [w if w in KINDS else nearest(w, titles) for w in wanted]
    return " ".join(near) if near != wanted else None
