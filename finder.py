"""Search for a prize by name, forgiving spelling, spacing and different names for the same thing."""
from __future__ import annotations

import difflib
import re
from collections import Counter
from functools import lru_cache
from typing import Any, Iterable

SAME = [  # (what people and sites write, the one spelling used for matching)
    (r"play ?station ?(\d)|\bps ?(\d)\b", r"ps\1\2"), (r"\bx ?box\b", "xbox"), (r"\bi ?phones?\b", "iphone"), (r"\bi ?pads?\b", "ipad"),
    (r"\bmac ?books?\b", "macbook"), (r"\bair ?pods?\b", "airpods"), (r"\be[- ]?bikes?\b|electric bikes?", "ebike"),
    (r"\bmotor[- ]?bikes?\b|motorcycles?", "motorbike"), (r"\bcampers?(?: ?vans?)?\b|motor ?homes?", "campervan"), (r"pok[eé]mon", "pokemon"),
    (r"\btvs?\b|televisions?", "tv"), (r"\bvw\b", "volkswagen"), (r"\bmerc\b", "mercedes"), (r"\blandrover\b", "land rover"), (r"\brangerover\b", "range rover"),
    (r"\blap ?tops?\b", "laptop"), (r"\bgraphics cards?\b", "gpu"), (r"\bgift ?cards?\b|\bvouchers?\b", "voucher"), (r"\bholidays?\b", "holiday"),
    (r"\bnew ?build|\bhouses?\b", "house"), (r"\bwatches\b", "watch"), (r"\bcars\b", "car"), (r"\bvan (den?|der|dijk|dash|gogh|damme|persie|halen)\b", r"\1van"), (r"\bgolf (?:clubs?|gear|equipment)\b", "golf"), (r"\bseries ?([xs])\b", r"series\1"), (r"\brtx ?(\d{4})", r"rtx \1"),
]
# Words that name a kind of prize rather than a prize, so everything in the category counts.
KINDS = {"car": "Cars", "cash": "Cash", "money": "Cash", "house": "Houses", "home": "Houses", "van": "Vans & campers",
         "motorbike": "Motorbikes & e-bikes", "ebike": "Motorbikes & e-bikes", "bike": "Motorbikes & e-bikes", "watch": "Watches", "jewellery": "Gold, silver & jewellery",
         "phone": "Phones & tablets", "tablet": "Phones & tablets", "console": "Gaming & consoles", "gaming": "Gaming & consoles", "laptop": "PCs & laptops",
         "pc": "PCs & laptops", "tv": "TV, audio & smart home", "camera": "Gadgets & cameras", "drone": "Gadgets & cameras", "pokemon": "Pokémon & TCG", "lego": "LEGO",
         "toy": "Toys & collectables", "coffee": "Kitchen & coffee", "vacuum": "Home & cleaning", "perfume": "Beauty & fragrance", "tools": "Tools & DIY",
         "tool": "Tools & DIY", "fishing": "Fishing", "golf": "Golf", "guitar": "Guitars & music", "whisky": "Whisky, wine & beer", "holiday": "Holidays & experiences",
         "concert": "Concerts, sport & events", "tickets": "Concerts, sport & events", "voucher": "Vouchers & gift cards"}
LIKE = {"caravan": "campervan"}  # the closest thing to offer when there are none of the first
SMALL = {"a", "an", "the", "of", "with", "and", "for", "win", "new", "x", "in", "to", "any", "some"}


def words_of(text: str) -> list[str]:
    text = text.lower().replace("’", "'").replace("£", " ")
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    text = re.sub(r"\b(\d+(?:\.\d+)?) ?k\b", lambda m: f"{float(m[1]) * 1000:.0f}", text)
    for pattern, spelling in SAME:
        text = re.sub(pattern, lambda m, s=spelling: re.sub(r"\\(\d)", lambda g: m[int(g[1])] or "", s), text)
    return re.findall(r"[a-z0-9]+(?:'s)?", text)


@lru_cache(maxsize=200_000)
def title_words(text: str) -> frozenset[str]:
    return frozenset(words_of(text))


def has(word: str, among: frozenset[str]) -> bool:
    """A number must match exactly, so 17 never finds 2017. A longer word may be the start of another."""
    if word in among or word.rstrip("s") in among or word + "s" in among:
        return True
    return len(word) >= 3 and not word.isdigit() and any(w.startswith(word) for w in among)


def readings(query: str, split: str = r"\s+or\s+|(?<!\d),|,(?!\d)|/") -> list[list[str]]:
    """The words of each alternative in "rolex or omega, tudor"."""
    out = []
    for part in re.split(split, query, flags=re.I):
        kept = [w for w in words_of(part) if w not in SMALL]
        if kept:
            out.append(kept)
    return out


def nearest(word: str, titles: list[frozenset[str]]) -> str:
    """The word itself if any title has it, otherwise the likeliest spelling of it: close, then common."""
    if word.isdigit() or len(word) < 4 or any(has(word, t) for t in titles):
        return word
    known = Counter(w for t in titles for w in t if len(w) >= 4 and not w.isdigit())
    close = difflib.get_close_matches(word, sorted(known), 5, 0.75)
    return max(close, key=lambda w: known[w]) if close else word


def find(query: str, draws: Iterable[dict[str, Any]], near: bool = True) -> list[tuple[dict[str, Any], str]]:
    """Competitions for a prize, as (draw, ""), or (draw, instant prize name) when it is only one of the instant prizes.
    near: offer something similar when there is no match. An alert should only be for the thing itself."""
    return look(query, draws, near)[0]


def spelling(query: str, draws: Iterable[dict[str, Any]]) -> str | None:
    """What find() looked for instead, when it had to change a word."""
    return look(query, draws)[1]


def look(query: str, draws: Iterable[dict[str, Any]], near: bool = True) -> tuple[list[tuple[dict[str, Any], str]], str | None]:
    """The competitions, and the words used in place of the ones typed if those had no match."""
    typed, pool = readings(query), list(draws)
    if not typed:
        return [], None
    seen = [(d, title_words(d["title"])) for d in pool]
    titles = [title for _, title in seen]
    swap = {w: LIKE[w] for words in typed for w in words if near and w in LIKE and not any(has(w, t) for t in titles)}

    def swapped(options: list[list[str]]) -> list[list[str]]:
        return [[swap.get(w, w) for w in words] for words in options]

    def joined(options: list[list[str]]) -> list[list[str]]:
        return options + [["".join(words)] for words in options if len(words) == 2 and words[0].isalpha()]  # "air wrap" for Airwrap

    def said(options: list[list[str]]) -> str:
        return " or ".join(" ".join(words) for words in options)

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
                    hit = next((p["n"] for p in d.get("instants") or [] if p.get("l") != 0 and all(has(w, title_words(p["n"])) for w in words)), None)
                    if hit:
                        out.append((d, hit))
                        break
        return out

    options = swapped(typed)
    found = search(joined(options))
    if not any(not inside for _, inside in found):
        # No one prize is all of it, so "caravan and golf" or "golf caravan" means either.
        either = swapped(readings(query, r"\s+(?:or|and)\s+|(?<!\d),|,(?!\d)|[/&+]"))
        if either == options:
            either = [[w] for words in options for w in words] if all(w in KINDS or w in swap.values() for words in options for w in words) else options
        if either != options and (more := search(joined(either))):
            return more, said(either) if swap else None
    if found:
        return found, said(options) if swap else None
    # Nothing at all: try the nearest spelling that appears in a title.
    fixed = [[w if w in KINDS or w in LIKE else nearest(w, titles) for w in words] for words in options]
    if fixed != options and (found := search(joined(fixed))):
        return found, said(fixed)
    if not near:
        return [], None
    # Still nothing: settle for any one of several words.
    apart = [[w] for words in fixed for w in words if len(w) > 2 and not w.isdigit()]
    return (search(apart), said(apart)) if len(apart) > 1 and any(len(words) > 1 for words in fixed) else ([], None)
