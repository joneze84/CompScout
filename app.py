"""CompScout dashboard. Start it with start_app.bat (Windows) or start_app.command (Mac)."""
from __future__ import annotations

import hashlib
import html
import io
import json
import math
import os
import random
import re
import statistics
import struct
import subprocess
import sys
import textwrap
import threading
import time
import wave
import zlib
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlparse

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import database as db
import discovery
import entrants
import entry_lists
import finder
import launch
import optimizer as opt
import scraper
import winners
from categories import CATEGORIES, ICONS
from scraper import UK

st.set_page_config(page_title="CompScout", page_icon=str(db.APP_DIR / "compscout.png"), layout="wide")
db.init_db()

TONES = {  # tone: (icon, light colour, dark colour)
    "good": ("✓", "#0b7a1b", "#4cc95c"), "early": ("◔", "#1f66b8", "#74b2f5"), "fun": ("○", "#8a6100", "#e5b04a"),
    "bad": ("✕", "#7a7a7a", "#9c9c9c"), "unknown": ("?", "#7a7a7a", "#9c9c9c")}
GLOW = ("good", "early")  # the tones that are lit up
PAGE_SIZE = 12
CLOSE_AFTER = 180  # seconds with no window open before the app shuts itself down
KIND = {"cash": "Cash", "item": "Prize", "credit": "Site credit", "tickets": "Free tickets"}


# ======================================================================
# Background monitor: one thread per running app, shared by every browser tab
# ======================================================================
class Monitor:
    """Starts scans when they are due. Scans run as separate programs."""

    def __init__(self) -> None:
        self.running: dict[str, subprocess.Popen[bytes]] = {}
        self.launched_first = False
        self.empty_since: float | None = None
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True, name="compscout-monitor").start()

    def busy(self, kind: str) -> bool:
        p = self.running.get(kind)
        return bool(p and p.poll() is None) or db.current_job(kind) is not None

    def launch(self, kind: str, *args: str) -> bool:
        with self.lock:
            if self.busy(kind):
                return False
            log = open(db.DATA_DIR / f"{kind}.log", "wb")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self.running[kind] = subprocess.Popen([sys.executable, *args], cwd=db.APP_DIR, stdout=log,
                                                  stderr=subprocess.STDOUT, creationflags=flags)
            log.close()
            return True

    def window_open(self) -> bool:
        """Is anyone looking? A window that is reloading or was asleep gets a few minutes to come back."""
        from streamlit.runtime import exists, get_instance
        from streamlit.runtime.runtime import RuntimeState

        if not exists() or get_instance().state != RuntimeState.NO_SESSIONS_CONNECTED:
            self.empty_since = None
            return True
        self.empty_since = self.empty_since or time.monotonic()
        return time.monotonic() - self.empty_since < CLOSE_AFTER

    def shut_down(self) -> None:
        """Stop the app and any check it has running."""
        for p in self.running.values():
            if p.poll() is None:
                p.terminate()
        os._exit(0)

    @staticmethod
    def next_scan(settings: dict[str, Any]) -> datetime:
        last = db.last_job("scan")
        started = db.parse_iso(last["started"]) if last else None
        finished = db.parse_iso(last["finished"]) if last else None
        if not started or not finished or (last["message"] or "").startswith("Stopped"):
            # Never checked, or the app was closed part-way through: due already, so a time safely in the past.
            return db.utcnow() - timedelta(minutes=1)
        return max(started + timedelta(minutes=settings["scan_minutes"]), finished + timedelta(minutes=2))

    def _loop(self) -> None:
        while True:
            try:
                self._tick()
            except Exception as exc:  # the monitor must outlive a locked file or a brief database error
                print(f"Monitor: {type(exc).__name__}: {exc}", file=sys.stderr)
            time.sleep(4)

    def _tick(self) -> None:
        s, now = db.get_settings(), db.utcnow()
        if launch.HIDDEN and not self.window_open():
            if not s["keep_running"]:
                if not any(p.poll() is None for p in self.running.values()):
                    self.shut_down()
                return  # let the check that is under way finish first, and start nothing new
            if s["popups"]:
                launch.pop_up(db.unseen_alerts())
        due = now >= self.next_scan(s)
        if self.busy("scan"):
            self.launched_first = True
            return
        if due and (s["live_mode"] or not self.launched_first):
            self.launched_first = True
            self.launch("scan", "scraper.py", "--all")
            return
        self.launched_first = True
        if s["live_mode"]:
            closing = db.sniper_draws(int(s["sniper_window_minutes"]))
            last = db.last_job("sniper")
            seen = db.parse_iso(last["finished"]) if last else None
            if closing and (not seen or now - seen >= timedelta(minutes=s["sniper_minutes"])):
                self.launch("sniper", "scraper.py", "--draws", ",".join(d["draw_key"] for d in closing[:12]))
        if db.results_due() and not self.busy("results"):
            self.launch("results", "winners.py")
        soon = [d for d in db.lists_due() if any(x["id"] == d["site_id"] and x.get("entry_list") for x in db.load_sites())]
        if soon and not self.busy("entrants"):
            self.launch("entrants", "entrants.py", "--list", soon[0]["draw_key"])
        if db.last_job("scan"):
            self._daily("lists", timedelta(hours=20), "entry_lists.py", "--max", "10")
            checked = min((x["verified"] for x in db.load_sites() if x["enabled"]), default="")
            if db.last_job("recheck") or (now - timedelta(days=7)).strftime("%Y-%m-%d") > checked:
                self._daily("recheck", timedelta(days=7), "discovery.py", "--recheck")
            db.daily_backup()

    def _daily(self, kind: str, gap: timedelta, *args: str) -> None:
        last = db.last_job(kind)
        when = db.parse_iso(last["started"]) if last else None
        if (when is None or db.utcnow() - when >= gap) and not self.busy(kind):
            self.launch(kind, *args)


@st.cache_resource
def monitor() -> Monitor:
    return Monitor()


@st.cache_data
def chime() -> bytes:
    """A short two-note bell, made here so no sound file is needed."""
    rate, frames = 22050, bytearray()
    for i in range(int(rate * 0.75)):
        t = i / rate
        v = 0.0
        for start, freq in ((0.0, 880.0), (0.16, 1318.5)):
            if t >= start:
                v += math.sin(2 * math.pi * freq * (t - start)) * math.exp(-6 * (t - start)) * 0.35
        frames += struct.pack("<h", int(max(-1, min(1, v)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


# ======================================================================
# Shared data
# ======================================================================
def signature() -> str:
    r = db.rows("SELECT COALESCE(MAX(id), 0) AS n, COUNT(finished) AS f FROM jobs "
                "WHERE kind IN ('scan', 'site', 'sniper') AND finished IS NOT NULL")[0]
    # Slow sites finish last, so show everyone else's results once most of a check is done.
    job = db.current_job("scan")
    nearly = int(bool(job and job["total"] and (job["done"] or 0) >= 0.75 * job["total"]))
    return f"{r['n']}-{r['f']}-{nearly}"


@st.cache_data(ttl=90, show_spinner="Working out the odds…")
def load_draws(sig: str, settings_json: str, edits: int) -> list[dict[str, Any]]:
    settings = json.loads(settings_json)
    names = {s["id"]: s for s in db.load_sites()}
    enabled = {i for i, s in names.items() if s["enabled"]}
    out = opt.evaluate(db.active_draws(enabled), settings)
    for d in out:
        d["site"] = names[d["site_id"]]["name"]
        d["has_list"] = names[d["site_id"]].get("entry_list") is not False and not names[d["site_id"]].get("list_only")
    return out


def draws() -> list[dict[str, Any]]:
    """Live draws only. Anything past its closing time drops out here, even between scans."""
    now = db.utcnow()
    live = [d for d in load_draws(signature(), json.dumps({k: v for k, v in S.items() if not k.startswith("coffee")}, sort_keys=True), st.session_state.get("edits", 0))
            if not d["end_at"] or db.parse_iso(d["end_at"]) > now]
    allowance = max(0.0, S["monthly_cap"] - db.spent_this_month())
    entered: dict[str, int] = {}
    for e in db.ledger():
        if e["draw_key"]:
            entered[e["draw_key"]] = entered.get(e["draw_key"], 0) + e["tickets"]
    watched = db.watch_keys()
    listed = {s["id"] for s in db.load_sites() if s.get("list_only")}
    for d in live:
        d["verdict"] = opt.verdict(d, S, allowance)
        if d["site_id"] in listed and not d["total"] and d["pct_sold"] is not None and d["pct_sold"] < 100:
            d["verdict"]["why"] = "The site's list hides the ticket total. If you find it on the competition's page, type it under More detail to get the odds."
        d["entered"], d["watched"] = entered.get(d["draw_key"], 0), d["draw_key"] in watched
    ends = [d["end_at"] for d in live if d["end_at"]]
    st.session_state.next_expiry = min(ends) if ends else None
    return live


def save(**values: Any) -> None:
    db.save_settings(values)
    S.update(values)


def remember(key: str, widget: str) -> None:
    save(**{key: st.session_state[widget]})


def touch() -> None:
    st.session_state.edits = st.session_state.get("edits", 0) + 1


def window_shut() -> None:
    """New results wait while a window is open, so that they can't close it. This lets them in again."""
    st.session_state.window = False


def saves() -> int:
    """Changes after each save, which closes the form that was open."""
    return st.session_state.get("saves", 0)


def saved(message: str) -> None:
    st.session_state.toast = message
    st.session_state.saves = saves() + 1
    st.rerun()


def esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def plain(text: str) -> str:
    """Stop site text being read as formatting inside messages."""
    return re.sub(r"([\\`*_{}\[\]()#+!|$~<>:])", r"\\\1", text)


def ago(ts: str | None) -> str:
    t = db.parse_iso(ts)
    if not t:
        return "never"
    mins = (db.utcnow() - t).total_seconds() / 60
    return "just now" if mins < 1.5 else f"{mins:.0f} min ago" if mins < 90 else f"{mins / 60:.0f} hours ago" if mins < 2880 else f"{mins / 1440:.0f} days ago"


def local(ts: str | None, fmt: str = "%a %d %b, %H:%M") -> str:
    t = db.parse_iso(ts)
    return t.astimezone(UK).strftime(fmt) if t else "unknown"


def draw_words(end_at: str | None, precision: str | None = "exact") -> str:
    """When a draw is, with the date as well as the day: tonight at 8 PM, Saturday 2 January at 8 PM."""
    end = db.parse_iso(end_at)
    if not end:
        return "Draw date not shown"
    at, today = end.astimezone(UK), db.utcnow().astimezone(UK).date()
    exact, days = precision == "exact", (at.date() - today).days
    clock = f" at {at.hour % 12 or 12}{f':{at.minute:02d}' if at.minute else ''}\u00a0{'PM' if at.hour >= 12 else 'AM'}" if exact else ""
    day = {0: "tonight" if at.hour >= 17 and exact else "today", 1: "tomorrow", -1: "yesterday"}.get(days)
    past = end <= db.utcnow() if exact else days < 0
    return ("Drawn " if past else "Draws ") + (day or (f"{at:%A} {at.day} {at:%B}" if abs(days) < 300 else f"{at.day} {at:%B %Y}")) + clock


def when_html(end_at: str | None, precision: str | None = "exact") -> str:
    """The draw time on a line of its own, in the same place on every card. Amber once it is close."""
    end, exact = db.parse_iso(end_at), precision == "exact"
    left = (end - db.utcnow()).total_seconds() / 3600 if end else None
    today = bool(end and end.astimezone(UK).date() == db.utcnow().astimezone(UK).date())
    over = left is not None and (left <= 0 if exact else not today and left < 0)
    tone = "none" if left is None else "past" if over else "now" if exact and left <= 1 else "soon" if today or left <= 24 else "later"
    rest = "" if left is None or over else time_left({"end_at": end_at, "end_precision": precision}) if exact else "no time given"
    return f'<div class="cs-when when-{tone}"><b>🗓️ {esc(draw_words(end_at, precision))}</b>' + (f"<span>{esc(rest)}</span>" if rest else "") + "</div>"


def next_mine() -> dict[str, Any] | None:
    """The next draw you have a ticket in."""
    now = db.utcnow()
    mine = db.rows("SELECT l.title, l.draw_key, COALESCE(d.end_at, l.draw_at) AS end_at, CASE WHEN d.end_at IS NULL THEN 'day' ELSE d.end_precision END AS end_precision, SUM(l.tickets) AS tickets "
                   "FROM ledger l LEFT JOIN draws d ON d.draw_key = l.draw_key WHERE l.outcome='pending' GROUP BY COALESCE(l.draw_key, l.id)")
    ahead = [e for e in mine if db.parse_iso(e["end_at"]) and db.parse_iso(e["end_at"]) > now]
    return min(ahead, key=lambda e: e["end_at"], default=None)


def time_left(d: dict[str, Any]) -> str:
    end = db.parse_iso(d["end_at"])
    if not end:
        return ""
    if d["end_precision"] != "exact":
        return "time not shown"
    m = max(0, int((end - db.utcnow()).total_seconds() // 60))
    return f"{m} min left" if m < 60 else f"{m // 60}h {m % 60}m left" if m < 1440 else f"{m // 1440} days left" if m >= 2880 else "1 day left"


# ======================================================================
# Look and feel
# ======================================================================
def dark() -> bool:
    return st.context.theme.type == "dark"


DARK = {"bg": "#191919", "text": "#efefef", "soft": "#a3a3a3", "line": "#383838", "panel": "#222222", "blue": "#338ced",
        "orange": "#e76624", "green": "#00a888", "gray": "#6d6d6d"}
LIGHT = {"bg": "#ffffff", "text": "#191919", "soft": "#666666", "line": "#e3e3e3", "panel": "#f5f6f7", "blue": "#257de0",
         "orange": "#f47230", "green": "#00b894", "gray": "#b0b0b0"}


def ink() -> dict[str, str]:
    """Colours for charts, which are drawn here rather than by the browser."""
    return DARK if dark() else LIGHT


def style() -> None:
    # light-dark() lets the browser swap colours itself the moment the theme changes.
    c = {k: f"light-dark({LIGHT[k]},{DARK[k]})" for k in LIGHT}
    word = {k: f"light-dark({v[1]},{v[2]})" for k, v in TONES.items()}
    tones = "".join(f".tone-{k}{{color:{v}}}" for k, v in word.items())

    def good(alpha: float) -> str:
        return f"light-dark(rgba(16,160,52,{alpha}),rgba(76,214,96,{alpha}))"

    def early(alpha: float) -> str:
        return f"light-dark(rgba(37,125,224,{alpha}),rgba(96,168,250,{alpha}))"

    def amber(alpha: float) -> str:
        return f"light-dark(rgba(235,140,0,{alpha}),rgba(255,176,58,{alpha}))"
    st.html(f"""<style>
    [data-testid="stStatusWidget"] {{display:none}}
    [data-testid="stDialog"], [role="dialog"], [data-testid="stPopoverBody"] {{color-scheme:{"dark" if dark() else "light"}}}
    [class*="st-key-card-"] [data-testid="stColumn"]:last-child [data-testid="stVerticalBlock"] {{gap:.55rem}}
    @media (min-width:641px) {{
        [class*="st-key-card-"] [data-testid="stColumn"]:last-child {{min-width:186px}}
        [class*="st-key-card-"] [data-testid="stColumn"]:first-child {{min-width:84px}}
    }}
    @media (min-width:1100px) {{
        [class*="-plan-"] [data-testid="stHorizontalBlock"] {{flex-wrap:nowrap}}
        [class*="-plan-"] [data-testid="stColumn"] {{min-width:0}}
    }}
    .block-container {{padding-top:4.2rem; max-width:1240px}}
    .st-key-chime {{position:absolute; width:1px; height:1px; overflow:hidden; opacity:0}}
    .cs-pic {{position:relative; width:100%; aspect-ratio:4/3; border-radius:8px; overflow:hidden; background:{c['panel']};
              display:flex; align-items:center; justify-content:center; font-size:2.4rem}}
    .cs-pic span {{position:absolute; inset:0; background-size:cover; background-position:center}}
    .cs-site {{display:flex; align-items:center; gap:.5rem; font-size:1.02rem; line-height:1.2; margin-bottom:.45rem}}
    .cs-site i {{flex:none; width:1.75rem; height:1.75rem; border-radius:7px; color:#fff; font-style:normal; font-weight:700; font-size:.78rem; display:flex; align-items:center; justify-content:center}}
    .cs-site b {{font-weight:700; overflow-wrap:anywhere}}
    .cs-site-s {{font-size:.9rem}} .cs-site-s i {{width:1.5rem; height:1.5rem; font-size:.7rem}}
    .cs-two {{display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; min-height:2.6em}}
    .cs-big {{font-size:1.5rem; font-weight:680; line-height:1.25; margin-top:.35rem; font-variant-numeric:tabular-nums}}
    .cs-say {{font-size:1.18rem; line-height:1.5; border-radius:10px; background:{c['panel']}; padding:.9rem 1.1rem}}
    .cs-say b {{font-weight:700}}
    .cs-people {{display:flex; flex-wrap:wrap; gap:1rem 2.2rem; align-items:center; margin:.3rem 0 .6rem}}
    .cs-dots {{display:grid; grid-template-columns:repeat(20,.72rem); gap:.32rem}}
    .cs-people i {{display:inline-block; width:.72rem; height:.72rem; border-radius:50%}}
    .cs-people p {{margin:.2rem 0}} .cs-people p i {{margin-right:.55rem}} .cs-people p b {{display:inline-block; min-width:1.9rem}}
    .d-up {{background:{c['green']}}} .d-some {{background:{c['blue']}}} .d-none {{background:{c['gray']}}}
    @media (max-width:640px) {{.st-key-cats {{max-height:15rem; overflow-y:auto}} .cs-dots {{grid-template-columns:repeat(10,.72rem)}}}}
    .cs-title {{font-weight:650; font-size:1.06rem; line-height:1.3; margin:.1rem 0 .15rem; overflow-wrap:anywhere}}
    .cs-meta {{color:{c['soft']}; font-size:.86rem}}
    .cs-when {{display:flex; flex-wrap:wrap; align-items:baseline; gap:.1rem .7rem; width:fit-content; max-width:100%; box-sizing:border-box; margin:.35rem 0 .4rem; padding:.3rem .65rem;
               border-radius:8px; background:{c['panel']}; color:{c['text']}; font-size:.95rem; line-height:1.35; font-variant-numeric:tabular-nums}}
    .cs-when b {{font-weight:680}} .cs-when span {{font-size:.88rem}}
    .when-later span, .when-none, .when-past {{color:{c['soft']}}}
    .when-soon, .when-now {{background:{amber(.13)}; color:light-dark(#8a4b00,#ffc870)}}
    .when-now {{background:{amber(.26)}; box-shadow:inset 0 0 0 1px {amber(.75)}}}
    .cs-verdict {{font-weight:650; font-size:.95rem}}
    .cs-why {{font-size:.9rem; margin:.1rem 0 .5rem}}
    .cs-bar {{height:8px; border-radius:4px; background:{c['line']}; overflow:hidden; margin:.45rem 0 .2rem}}
    .cs-bar i {{display:block; height:100%; background:{c['blue']}; border-radius:4px}}
    .cs-nums {{display:grid; grid-template-columns:repeat(auto-fit,minmax(88px,1fr)); gap:.35rem .9rem; margin-top:.55rem}}
    @media (min-width:1200px) {{.cs-nums {{grid-template-columns:repeat(5,minmax(min-content,1fr))}} .cs-nums b {{white-space:nowrap}}}}
    .cs-nums div {{font-size:.8rem; color:{c['soft']}}}
    .cs-nums small, .cs-big small {{font-weight:450; font-size:.78em; color:{c['soft']}; white-space:nowrap}}
    .cs-nums b {{display:block; font-size:1rem; font-weight:620; color:{c['text']}; font-variant-numeric:tabular-nums}}
    .cs-crowd {{margin:.2rem 0 .3rem}}
    .cs-who {{display:grid; grid-template-columns:2.6rem minmax(7rem,1.1fr) 2fr 4rem 8.6rem; gap:.7rem; align-items:center; padding:.32rem .5rem; border-radius:7px; font-size:.92rem; font-variant-numeric:tabular-nums}}
    .cs-who b {{font-weight:560; overflow:hidden; text-overflow:ellipsis; white-space:nowrap}}
    .cs-who span {{color:{c['soft']}}} .cs-who span:nth-child(4), .cs-who span:nth-child(5) {{text-align:right; color:{c['text']}}}
    .cs-who i {{height:8px; border-radius:4px; background:linear-gradient({c['gray']},{c['gray']}) left/var(--w) 100% no-repeat}}
    .cs-head {{font-size:.78rem}} .cs-head b, .cs-who.cs-head span {{color:{c['soft']}; font-weight:400}} .cs-head i {{background:none}}
    .cs-me {{background:{c['panel']}}} .cs-me b {{font-weight:700}} .cs-me i {{background:linear-gradient({c['blue']},{c['blue']}) left/var(--w) 100% no-repeat}}
    .cs-result {{font-size:.95rem; margin-top:.4rem}}
    .cs-mine {{font-size:1.2rem; font-weight:680; line-height:1.3; margin-top:.4rem; font-variant-numeric:tabular-nums}}
    .cs-mine small {{font-weight:450; font-size:.8em; color:{c['soft']}}} .cs-mine span {{font-weight:450; font-size:.92rem}}
    .cs-news {{font-size:.92rem; font-weight:560; margin-top:.35rem}}
    @media (max-width:640px) {{.cs-who {{grid-template-columns:2.2rem 1fr 3rem 7.6rem}} .cs-who i {{display:none}}}}
    .cs-pick {{border-radius:8px; background:{c['panel']}; padding:.6rem .75rem; font-size:.86rem; color:{c['soft']}}}
    .cs-pick b {{display:block; font-size:1.15rem; color:{c['text']}}}
    .cs-badge {{display:inline-block; font-weight:650; font-size:.8rem; line-height:1.2; padding:.28rem .6rem; border-radius:99px; margin-bottom:.35rem}}
    .badge-good {{background:{good(.16)}; color:{word['good']}; box-shadow:0 0 12px {good(.35)}}}
    .badge-early {{background:{early(.14)}; color:{word['early']}}}
    .pick-good {{box-shadow:inset 0 0 0 1px {good(.45)}}}
    .pick-good b {{color:{word['good']}}}
    .cs-key {{display:flex; flex-wrap:wrap; gap:.4rem 1.4rem; font-size:.88rem; color:{c['soft']}; margin:-.2rem 0 .6rem}}
    .cs-key i {{display:inline-block; width:.65rem; height:.65rem; border-radius:50%; margin-right:.45rem}}
    .cs-key .k-good {{background:{good(1)}; box-shadow:0 0 9px 2px {good(.6)}}}
    .cs-key .k-early {{background:{early(1)}; box-shadow:0 0 7px 1px {early(.4)}}}
    @keyframes cs-glow {{
        0%,100% {{box-shadow:0 0 0 1px {good(.55)}, 0 0 14px 0 {good(.28)}}}
        50% {{box-shadow:0 0 0 1px {good(.95)}, 0 0 30px 4px {good(.5)}}}
    }}
    [class*="st-key-card-good-"], [class*="st-key-hot-good-"], [class*="st-key-spot-good-"], [class*="st-key-tile-good-"] {{
        border-color:{good(1)} !important; box-shadow:0 0 0 1px {good(.8)}, 0 0 22px 2px {good(.4)}; animation:cs-glow 3.4s ease-in-out infinite}}
    [class*="st-key-card-early-"], [class*="st-key-hot-early-"], [class*="st-key-spot-early-"], [class*="st-key-tile-early-"] {{
        border-color:{early(.75)} !important; box-shadow:0 0 16px 0 {early(.26)}}}
    @media (prefers-reduced-motion:reduce) {{[class*="-good-"] {{animation:none !important}}}}
    .cs-kpis {{display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:.8rem; margin:.2rem 0 1rem}}
    @media (min-width:900px) {{.cs-kpis.cs-four {{grid-template-columns:repeat(4,1fr)}}}}
    .cs-kpis div {{border-top:2px solid {c['line']}; padding-top:.45rem; font-size:.86rem; color:{c['soft']}}}
    .cs-kpis b {{display:block; font-size:1.55rem; line-height:1.25; font-weight:650; color:{c['text']}}}
    {tones}
    </style>""")


def kpis(items: list[tuple[str, str]]) -> None:
    # Rows of four, so that no tile is left on a line of its own.
    st.html(f'<div class="cs-kpis{" cs-four" if len(items) in (4, 7, 8) else ""}">' + "".join(f"<div><b>{esc(v)}</b>{esc(k)}</div>" for k, v in items) + "</div>")


def picture(d: dict[str, Any]) -> str:
    """Pictures are linked, never copied. An icon sits behind for sites that don't allow theirs to be shown elsewhere."""
    src = re.sub(r"[\s\"'()\\\\<>]", lambda m: f"%{ord(m[0]):02X}", d.get("image") or "")
    img = f'<span style="background-image:url(&quot;{esc(src)}&quot;)"></span>' if src.startswith(("https://", "http://")) else ""
    return f'<div class="cs-pic" aria-hidden="true">{ICONS.get(d.get("category") or "", "🎁")}{img}</div>'


def base_layout(fig: go.Figure, height: int = 380, **kw: Any) -> go.Figure:
    c = ink()
    fig.update_layout(height=height, paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", margin=dict(l=8, r=8, t=30, b=8),
                      font=dict(color=c["text"], size=14, family='"Source Sans", "Source Sans Pro", sans-serif'), hoverlabel=dict(bgcolor=c["panel"], font_color=c["text"], bordercolor=c["line"]),
                      legend=dict(orientation="h", y=1.09, x=0, font_color=c["text"]), bargap=0.45, **kw)
    fig.update_xaxes(gridcolor=c["line"], zeroline=False, linecolor=c["line"], tickfont_color=c["soft"], title_font_color=c["soft"], title_standoff=14, automargin=True)
    fig.update_yaxes(gridcolor=c["line"], zeroline=False, linecolor=c["line"], tickfont_color=c["soft"], title_font_color=c["soft"], title_standoff=14, automargin=True)
    return fig


def chart(fig: go.Figure, key: str) -> None:
    st.plotly_chart(fig, width="stretch", key=key, theme=None, config={"displayModeBar": False})


# ======================================================================
# One competition
# ======================================================================
@st.cache_data(ttl=300)
def hues() -> dict[str, int]:
    """A colour for each site, stepping round the wheel so that neighbours look different."""
    return {s["name"]: round(i * 137.5) % 360 for i, s in enumerate(db.load_sites())}


def site_html(name: str, small: bool = False) -> str:
    """The site's name beside a coloured tile, so it is obvious at a glance whose competition this is."""
    parts = re.findall(r"[A-Za-z0-9]+", name)
    letters = (parts[0][0] + parts[1][0] if len(parts) > 1 else name[:2]).upper()
    hue = hues().get(name, 220)
    return (f'<div class="cs-site{" cs-site-s" if small else ""}"><i style="background:oklch(.48 .13 {hue})" aria-hidden="true">{esc(letters)}</i>'
            f"<b>{esc(name)}</b></div>")


def instant_line(d: dict[str, Any]) -> str:
    """How many instant prizes are left and the best of them, in a sentence."""
    inst = d.get("inst")
    if not inst:
        return "Has instant wins. Its page hasn't been read for them yet." if instants_likely(d) else ""
    if inst["basis"] == "stated":
        return "Instant wins on most tickets, by the site's own odds." if inst["rate"] > 0.5 else "Instant wins, at odds the site states itself."
    if inst["left"] == 0:
        return "All of its instant prizes have been won."
    text = f"{inst['left']:,} of {inst['total']:,} instant prizes left" if inst["left"] is not None and inst["total"] else (
        f"{inst['left']:,} instant prizes left" if inst["left"] is not None else f"{inst['total']:,} instant prizes, with no count of how many are left")
    best = max((p for p in inst["known"] if p["v"] and p["n_left"] and p["k"] in opt.REAL), key=lambda p: p["v"], default=None)
    if best:
        text += f", the biggest worth {opt.money(best['v'])}"
    return text + "."


def instants_likely(d: dict[str, Any]) -> bool:
    return bool(d["category"] == "Instant-win games" or scraper.INSTANT_LIKE.search(d["title"]))


def info_html(d: dict[str, Any]) -> str:
    v, inst = d["verdict"], d.get("inst")
    icon = TONES[v["tone"]][0]
    seen = db.parse_iso(d["last_seen"])
    stale = f"figures from {ago(d['last_seen'])}" if seen and db.utcnow() - seen > timedelta(minutes=max(30, 2 * S["scan_minutes"])) else ""
    bits = [f"{ICONS.get(d['category'] or '', '✨')} {d['category'] or 'Other'}", stale]
    glow = v["tone"] in GLOW
    out = [site_html(d["site"])]
    if glow:
        out.append(f'<div class="cs-badge badge-{v["tone"]}">{icon} {esc(v["label"])}</div>')
    out.append(f'<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<div class="cs-meta">{esc(" · ".join(b for b in bits if b))}</div>')
    if d["pct_sold"] is not None or d["sold"] is not None:
        pct = min(100.0, d["pct_sold"] or 0)
        text = f"{pct:.0f}% sold"
        if d["sold"] is not None and d["total"]:
            text += f", {'about ' if d['sold_is_estimate'] else ''}{d['sold']:,} of {d['total']:,} tickets"
        if d["trend"] == "stalling":
            text += ". Sales have stalled"
        elif d["trend"] == "surging":
            text += ". Selling fast"
        out.append(f'<div class="cs-bar"><i style="width:{pct:.1f}%"></i></div><div class="cs-meta">{esc(text)}</div>')
    nums = [("Ticket", "Free" if d["price"] == 0 else opt.money(d["price"]))]
    if limit(d):
        nums.append(("Most per person", f"{limit(d):,}"))
    if d["live_prob"]:
        nums += [("Main prize per ticket now", opt.one_in(d["live_prob"])), ("Main prize at the close, estimated", opt.one_in(d["final_prob"]))]
    if inst:
        nums.append(("Any instant win per ticket", odds(inst["rate"])))
        if inst["real"] and inst["play"]:
            nums.append(("Instant cash or real prize", odds(inst["real"])))
    if d["value"]:
        nums.append((f"Prize, {d['value_basis']}", opt.money(d["value"])))
    if d["cash_alt"] and d["value_basis"] != "cash alternative":
        nums.append(("Cash alternative", opt.money(d["cash_alt"])))
    if d["ev_ratio"]:
        nums.append(("Return per £1, estimated", opt.money(d["ev_ratio"])))
    out.append('<div class="cs-nums">' + "".join(f"<div><b>{both(x)}</b>{esc(k)}</div>" for k, x in nums) + "</div>")
    line = instant_line(d)
    if line:
        out.append(f'<div class="cs-meta" style="margin-top:.5rem">🎰 {esc(line)}</div>')
    gap = "margin-top:.6rem"
    if not glow:
        out.append(f'<div style="{gap}" class="cs-verdict tone-{v["tone"]}">{icon} {esc(v["label"])}</div>')
        gap = ""
    out.append(f'<div class="cs-why" style="{gap}">{esc(v["why"])}</div>')
    return "".join(out)


def limit(d: dict[str, Any]) -> int | None:
    """The most tickets one person may buy, when that is fewer than there are."""
    n = d.get("max_per_user")
    return n if n and (not d["total"] or n < d["total"]) else None


def odds(p: float | None) -> str:
    """A chance the way people say it, with the percentage beside it: 1 in 1,240 (0.081%)."""
    if not p:
        return "none"
    return "nearly certain" if p > 0.995 else f"{p:.0%}" if p > 0.9 else opt.one_in(p)


def both(text: str) -> str:
    """Text for the page, with the percentage after a chance in quieter type."""
    return re.sub(r" \(([\d.]+%)\)", r" <small>\1</small>", esc(text))


def pot() -> tuple[float, str]:
    """What there is to spend on one competition, and the words for it."""
    left = max(0.0, S["monthly_cap"] - db.spent_this_month())
    return (left, f"With the {opt.money(left)} left this month") if left < S["per_comp"] else (S["per_comp"], f"Spending up to {opt.money(S['per_comp'])} here")


def pick_html(d: dict[str, Any], cap: bool = False) -> str:
    v = d["verdict"]
    if d["entered"]:
        return f'<div class="cs-pick">You have entered with<b>{d["entered"]:,} ticket{"s" * (d["entered"] != 1)}</b></div>'
    if v["label"] == "Sold out":
        return '<div class="cs-pick">Tickets<b>Sold out</b></div>'
    if v["label"] == "Prize value unknown":
        return '<div class="cs-pick">Prize value<b>Not known</b>Set yours under More detail</div>'
    if not v["tickets"]:
        if d["price"] and d["live_prob"]:
            return f'<div class="cs-pick">One ticket<b>{opt.money(d["price"])}</b>{esc(odds(d["live_prob"]))} for the main prize now</div>'
        if d["price"] and d.get("inst"):
            return f'<div class="cs-pick">One ticket<b>{opt.money(d["price"])}</b>{esc(odds(d["inst"]["rate"]))} for an instant win</div>'
        return '<div class="cs-pick">Odds<b>Not known yet</b></div>'
    count = f"{v['tickets']:,} ticket{'s' * (v['tickets'] != 1)}"
    if not d["price"]:
        head, count = "Free tickets allowed", f"{count}, free"
    else:
        head = "One ticket to try it" if v["tone"] == "fun" else pot()[1]
        if v["tone"] == "early":  # keep some back until the sales are clearer
            head = f"Half of your {opt.money(pot()[0])} for now"
        count += f" for {opt.money(v['cost'])}"
    return f'<div class="cs-pick pick-{v["tone"]}">{esc(head)}<b>{esc(count)}</b>{esc(odds(v["prob"]))} for the main prize{f". Max {limit(d):,} per person" if cap and limit(d) else ""}</div>'


@st.fragment
def draw_card(d: dict[str, Any], where: str) -> None:
    key = f"{where}-{d['draw_key']}"
    with st.container(border=True, key=f"card-{d['verdict']['tone']}-{key}"):
        pic, info, act = st.columns([1.05, 3, 1.25], gap="medium")
        pic.html(picture(d))
        info.html(info_html(d))
        with act:
            st.html(pick_html(d))
            if st.button("What are my chances?", key=f"c-{key}", width="stretch", type="primary" if d["verdict"]["tone"] in GLOW else "secondary", icon=":material/calculate:"):
                calculator(d)
            if d["has_list"] and st.button("Who else is in?", key=f"wh-{key}", width="stretch", icon=":material/groups:",
                                           help="Reads this competition's own entry list to show who has the most tickets and where you stand."):
                who_else(d)
            st.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")
            with st.popover("Add more tickets" if d["entered"] else "I've entered", width="stretch", icon=":material/check:",
                            key=f"p-{key}-{saves()}", help="Mark it as entered and CompScout looks up the result for you after the draw."):
                log_form(d, key)
            on = st.toggle("Watch closely", value=d["watched"], key=f"w-{key}",
                           help="Checks this draw every few minutes in its last hour and sounds an alert before it closes.")
            if on != d["watched"]:
                db.set_watch(d["draw_key"], on)
                d["watched"] = on
            with st.popover("More detail", width="stretch", icon=":material/tune:", key=f"m-{key}-{saves()}"):
                more_detail(d, key)


def headline(d: dict[str, Any], now: float | None = None, close: float | None = None) -> tuple[str, str]:
    """The chance on today's sales, and the note that goes under it. Before anything has sold, the likely one says more."""
    now, close = now or d["live_prob"], close or d["final_prob"]
    if not d["sold"]:
        return odds(close), "That's likely by the close. No tickets have sold yet."
    pct = d["pct_sold"] or 0
    return odds(now), f"Based on {'under 1%' if pct < 1 else f'{pct:.0f}%'} of tickets sold so far. Likely nearer {odds(close)} by the close."


def for_ten(d: dict[str, Any]) -> tuple[str, str, str]:
    """What £10 gets you: the chance now, what it costs in words, and what it rests on."""
    t = opt.spend_on(d)
    if not t:
        return "", "", ""
    cost = opt.money(t["cost"]) + (" (one ticket)" if t["tickets"] == 1 else f" ({t['tickets']:,} tickets)")
    chance, rests = headline(d, t["now"], t["close"])
    return chance, cost + (", the most one person can buy" if t["capped"] else ""), rests


def ten_text(d: dict[str, Any]) -> str:
    """The chance about £10 buys, saying what it costs when one ticket is dearer than that."""
    t = opt.spend_on(d)
    return for_ten(d)[0] + (f" for {opt.money(t['cost'])}" if t["cost"] > 10.5 else "") if t else ""


def tile(d: dict[str, Any], where: str, big: str, small: str) -> None:
    """A small card that leads with the one figure its shelf is about."""
    tone = d["verdict"]["tone"]
    most = f" Max {limit(d):,} ticket{'s' * (limit(d) != 1)} each." if limit(d) else ""
    with st.container(border=True, height="stretch", key=f"tile-{tone}-{where}-{d['draw_key']}"):
        st.html(f'{picture(d)}<div style="margin-top:.6rem">{site_html(d["site"], True)}</div><div class="cs-title cs-two">{esc(d["title"])}</div>'
                f'{when_html(d["end_at"], d["end_precision"])}<div class="cs-big">{both(big)}</div><div class="cs-meta">{esc(small.rstrip("."))}.{most}</div>')
        if st.button("What are my chances?", key=f"tc-{where}-{d['draw_key']}", width="stretch", icon=":material/calculate:"):
            calculator(d)
        st.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")


# ======================================================================
# The ticket calculator
# ======================================================================
@st.dialog("What are my chances?", width="large", icon=":material/calculate:", on_dismiss=window_shut)
def calculator(d: dict[str, Any]) -> None:
    """Pick a number of tickets and see what they do for the main prize and the instant wins."""
    st.session_state.window = True
    d = next((x for x in draws() if x["draw_key"] == d["draw_key"]), d)  # the newest figures, if they changed while this was open
    key, inst, price = d["draw_key"], d.get("inst"), d["price"]
    pic, info = st.columns([1, 4], gap="medium", vertical_alignment="center")
    pic.html(picture(d))
    bits = [f"{d['pct_sold']:.0f}% sold" if d["pct_sold"] is not None else "", f"max {limit(d):,} per person" if limit(d) else ""]
    info.html(f'{site_html(d["site"])}<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<div class="cs-meta">{esc(" · ".join(b for b in bits if b))}</div>')
    if price is None or not (d["scorable"] or inst or d["total"]):
        st.info("There aren't enough figures yet to work out odds. " + d["verdict"]["why"], icon=":material/help:")
        refresh_one(d)
        facts_form(d, f"calc-{key}")
        return

    cap = min(max(1, (d["total"] or 1_000_000) - (d["sold"] or 0)), d["max_per_user"] or 1_000_000)
    box = f"calc-n-{key}"
    if box not in st.session_state:
        st.session_state[box] = max(1, min(cap, d["verdict"]["tickets"] or opt.tickets_for(d, S["per_comp"]) or 1))
    offered = [x for x in (1, 5, 10, 25, 50, 100, 250, 500, 1000) if x <= cap and (x == 1 or opt.cost_of(d, x) <= S["monthly_cap"])] if price else [1]
    quick = {f"{x:,} ticket{'s' * (x != 1)}": x for x in offered[-7:]}
    if price:
        for pounds in (5, 10, 20):
            n = opt.tickets_for(d, pounds)
            if n:
                quick[f"£{pounds} worth"] = n

    def choose() -> None:
        picked = st.session_state.get(f"calc-q-{key}")
        if picked:
            st.session_state[box] = quick[picked]
            st.session_state[f"calc-q-{key}"] = None

    left, right = st.columns([1, 2.6], vertical_alignment="bottom")
    n = int(left.number_input("How many tickets?", 1, cap, key=box))
    right.pills("Quick choices", list(quick), key=f"calc-q-{key}", on_change=choose, label_visibility="collapsed")
    plan = opt.ticket_plan(d, n, S)
    cost, many = plan["cost"], "s" * (n != 1)
    each = "free" if not price else f"for {opt.money(cost)}" if n == 1 else f"at {opt.money(cost / n)} each, {opt.money(cost)} in total"
    chances = []
    if plan["any"] is not None:
        chances.append(f"your chance of winning an instant win is <b>{esc(odds(plan['any']))}</b>")
    if plan["main"]:
        chances.append(f"{'the' if chances else 'your chance of winning the'} main prize is <b>{esc(odds(plan['main']))}</b>")
    elif plan["main_full"]:
        chances.append(f"{'the' if chances else 'your chance of winning the'} main prize is <b>{esc(odds(plan['main_full']))}</b> at worst, if every ticket sells")
    if chances:
        st.html(f'<div class="cs-say">If you buy <b>{n:,} ticket{many}</b> {esc(each)}, {" and ".join(chances)}.</div>')

    facts = []
    if plan["main"]:
        facts += [(odds(plan["main_now"]), "main prize, if it was drawn now"), (odds(plan["main"]), "main prize, with the sales expected by the close")]
    if plan["main_full"]:
        facts.append((odds(plan["main_full"]), "main prize, if every ticket sells"))
    if inst and inst["split"]:
        facts += [(odds(plan["real"]), "an instant win of cash or a real prize"), (odds(plan["play"]), "an instant win of site credit or free tickets")]
    if plan["any"] is not None and plan["main"]:
        facts.append((f"{1 - plan['something']:.0%}" if plan["something"] < 0.995 else "under 1%", "chance of winning nothing at all"))
    if plan["ahead"] is not None and cost and inst:
        facts.append((odds(plan["ahead"]), "a single win worth more than you spent"))
    if plan["expected"] is not None and cost:
        facts.append((opt.money(plan["expected"]), f"comes back on average for {opt.money(cost)} spent"))
    if facts:
        kpis([(label, value) for value, label in facts])

    notes = []
    if inst:
        notes.append(basis_text(d))
        if inst["split"] and inst["play"] and inst["play"] > 0.6 * inst["rate"]:
            notes.append(f"**{inst['play'] / (inst['play'] + inst['real']):.0%} of the instant prizes are site credit or free tickets**, "
                         "which you can't take out as cash.")
        if inst["heat"] and inst["heat"] >= 1.15:
            notes.append(f"The instant prizes are lasting longer than the tickets, so each ticket is {inst['heat']:.1f} times as likely to win one as when sales opened.")
        elif inst["heat"] and inst["heat"] <= 0.85:
            notes.append("The instant prizes are going faster than the tickets, so each ticket is less likely to win one than when sales opened.")
    elif instants_likely(d):
        notes.append("This one has instant wins, but they haven't been counted yet. Press Get the latest numbers to read its page.")
    if plan["main"]:
        notes.append(f"For scale, the main prize is {plan['main'] / opt.LOTTO_JACKPOT:,.0f} times as likely as one Lotto line winning the jackpot.")
    st.markdown("\n\n".join(notes))

    steps = sorted({*offered, n})
    if len(steps) > 1:
        st.markdown("**How the chances change with more tickets**")
        if price:
            st.caption(f"Up to your {opt.money(S['monthly_cap'])} monthly limit.")
        rows = []
        for x in steps:
            p = opt.ticket_plan(d, x, S)
            row = {"Tickets": f"{x:,}", "Cost": opt.money(p["cost"]) if price else "Free", "Main prize": odds(p["main"] or p["main_full"])}
            if inst:
                row["Any instant win"] = odds(p["any"])
                if inst["split"]:
                    row["Cash or real prize"] = odds(p["real"])
            if p["expected"] is not None and price:
                row["Back on average"] = opt.money(p["expected"])
            rows.append(row)
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if inst and inst["known"]:
        listed = sorted((p for p in inst["known"]), key=lambda p: (-(p["v"] or 0), p["n"]))
        counted = inst["basis"] == "left"
        st.markdown(f"**Instant prizes {'still to be won' if counted else 'in this competition'}**")
        st.dataframe(pd.DataFrame([{
            "Prize": p["n"], "Type": KIND[p["k"]], "Worth": p["v"], "Left" if counted else "Number": p["n_left"], **({"Out of": p["t"]} if counted else {}),
            f"Your chance with {n:,} ticket{many}": odds(opt.any_of(n, p["n_left"], inst["pool"])) if p["n_left"] else "All gone"} for p in listed]),
            hide_index=True, width="stretch", height=min(430, 38 + 35 * len(listed)),
            column_config={"Worth": st.column_config.NumberColumn(format="£%.0f" if all((p["v"] or 0) % 1 == 0 for p in listed) else "£%.2f"), "Prize": st.column_config.TextColumn(width="medium")})
    if d["has_list"]:
        st.markdown("**Who else is in?**")
        crowd(d, n)
    a, b = st.columns(2)
    a.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")
    if d["end_at"]:
        b.download_button("Add the draw to my calendar", calendar([d]), "draw.ics", "text/calendar", width="stretch", icon=":material/event:", key=f"ics-{key}")
    refresh_one(d)


# ======================================================================
# Who else is in the draw
# ======================================================================
@st.dialog("Who else is in?", width="large", icon=":material/groups:", on_dismiss=window_shut)
def who_else(d: dict[str, Any]) -> None:
    st.session_state.window = True
    most = f"max {limit(d):,} per person" if limit(d) else ""
    st.html(f'{site_html(d["site"])}<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<div class="cs-meta">{esc(most)}</div>')
    crowd(d)


def place(n: int) -> str:
    return f"{n:,}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def standing(d: dict[str, Any], got: dict[str, Any], me: int | None, extra: int = 0) -> str:
    """Where the person using the app comes among everyone in the draw, in a sentence or two."""
    people = got["people"]
    mine = max(people[me][1] if me is not None else 0, d["entered"] or 0)
    others = [p for i, p in enumerate(people) if i != me]
    top = others[0] if others else None
    if not top:
        return "Nobody else is on the list yet."
    whole, who, most = got["state"] == "all", top[0] or "Someone", top[1]
    seen = "" if whole else f" among the {got['tickets']:,} tickets CompScout could see"
    tickets = lambda k: f"<b>{k:,} ticket{'s' * (k != 1)}</b>"
    out = []
    have = mine or extra
    if have:
        begin = "You have" if mine else "You would have"
        above, level = sum(p[1] > have for p in others), sum(p[1] == have for p in others)
        if not above and not level:
            out.append(f"{begin} the most tickets in this draw{seen}: {tickets(have)}. Next is <b>{esc(who)}</b> with {most:,}.")
        elif not above:
            out.append(f"{begin} {tickets(have)}, level with {level:,} other{'s' * (level != 1)} on the most in this draw{seen}.")
        else:
            out.append(f"{begin} {tickets(have)}, the {place(above + 1)} most of {len(others) + 1:,} people{seen}. <b>{esc(who)}</b> has the most, with {most:,}.")
    else:
        level = sum(p[1] == most for p in people)
        out.append(f"<b>{len(people):,} {'person has' if len(people) == 1 else 'people have'}</b> entered so far{seen}. "
                   + (f"<b>{esc(who)}</b> has the most, with {tickets(most)}." if level == 1 else f"{level:,} of them share the most, with {tickets(most)} each."))
    cap = d["max_per_user"]
    if most >= have:
        if cap and most >= cap:
            full = sum(p[1] >= cap for p in others)
            out.append(f"The limit is {cap:,} each, and {full:,} {'person already has' if full == 1 else 'people already have'} that many, so nobody can have more.")
        elif whole and d["price"] is not None and (d["total"] is None or most + 1 - mine <= d["total"] - (d["sold"] or 0)):
            need = most + 1 - mine
            cost = opt.cost_of(d, need) if d["price"] else 0.0
            left = max(0.0, S["monthly_cap"] - db.spent_this_month())
            out.append(f"Having the most would take {need:,}{' more' if mine else ''} ticket{'s' * (need != 1)}{f', for {opt.money(cost)}' if cost else ''}"
                       f"{', which is more than you have left this month' if cost > left else ''}.")
    return " ".join(out)


def crowd(d: dict[str, Any], n: int = 0) -> None:
    """The people in one draw, from the entry list its own site publishes. Read only when asked."""
    key, site_id = d["draw_key"], d["site_id"]
    got = db.entrants(key)
    if got and got["state"] in ("all", "part") and got["people"]:
        names = db.my_names(site_id)
        me = got["me"] if got["me"] is not None else entrants.find(got["people"], names)
        st.html(f'<div class="cs-say">{standing(d, got, me, n)}</div>')
        total, people = got["tickets"], got["people"]
        held = sorted(p[1] for p in people)
        kpis([("people in the draw" if got["state"] == "all" else "people seen", f"{len(people):,}"), ("tickets each, on average", f"{total / len(people):.1f}"),
              ("is the typical number of tickets", f"{held[len(held) // 2]:,}"), ("of all tickets are held by the top 10", f"{sum(held[-10:]) / total:.0%}")])
        show = [(i, *p) for i, p in enumerate(people[:10])]
        if me is not None and me >= 10:
            show.append((me, *people[me]))
        lines = []
        for i, name, k, _ in show:
            own = i == me
            lines.append(f'<div class="cs-who{" cs-me" if own else ""}"><span>{place(1 + sum(p[1] > k for p in people))}</span><b>{esc(f"You ({name})" if own else name or "Name not kept")}</b>'
                         f'<i style="--w:{100 * k / people[0][1]:.1f}%"></i><span>{k:,}</span><span>{esc(odds(k / total))}</span></div>')
        st.html('<div class="cs-crowd"><div class="cs-who cs-head"><span></span><b>Name</b><i></i><span>Tickets</span><span>If drawn now</span></div>' + "".join(lines) + "</div>")
        if got["state"] == "part":
            st.caption(f"The site only shows part of its list, so {got['tickets']:,} of about {max(got['stated'] or 0, d['sold'] or 0, got['tickets']):,} tickets are counted here. Anyone could have more than this shows.")
        st.caption(f"Read {ago(got['read_at'])} from [the site's own list]({got['place'] or d['url']}). Some sites shorten names, so one line can be more than one person. "
                   "Names are kept on this computer only, and deleted once the draw is over.")
        if me is None:
            called = st.text_input("Your name on this site's list (optional)", names[0] if names else "", key=f"nm-{key}", placeholder="As the site shows it, such as Sam T or sam_t91",
                                   help="Lets CompScout pick you out of the list, and spot it if you win.")
            if called.strip() and called.strip() not in names:
                call_me(site_id, called)
                st.rerun(scope="fragment")
            if names:
                st.caption(f"“{esc(names[0])}” isn't on the list. Check how the site shows your name, or read the list again if you've only just entered.")
    elif got:
        total = max(got["stated"] or 0, d["sold"] or 0)
        st.info({"long": f"This list is too long to read: {total:,} tickets, and the site shows a few at a time.",
                 "part": "The list was empty.", "refused": "This site asks programs like CompScout not to read its list, so it's left alone. You can still look at it on the site.",
                 "failed": "The list couldn't be read just now. It may work in a few minutes."}.get(got["state"], "No entry list was found on this competition's page. The site may only publish it after the draw."),
                icon=":material/info:")
    else:
        st.write("See who has the most tickets, how many people are in, and where you stand. CompScout reads this one competition's entry list from the site, which takes from a few seconds to two minutes.")
    seen = db.parse_iso(got["read_at"]) if got else None
    fresh = bool(seen and db.utcnow() - seen < timedelta(minutes=3) and got["state"] != "failed")
    if st.button("Up to date" if fresh else "Read the list again" if got else "Show who has entered", key=f"cw-{key}", icon=":material/groups:", disabled=fresh, width="stretch",
                 type="secondary" if got else "primary"):
        bar, until = st.progress(0.0, "Opening the entry list…"), time.time() + 220
        while monitor().busy("entrants") and time.time() < until:
            time.sleep(0.5)
        monitor().launch("entrants", "entrants.py", "--list", key)
        while monitor().busy("entrants") and time.time() < until:
            job = db.current_job("entrants") or {}
            if (job.get("done") or 0) > 1:
                bar.progress(min(1.0, job["done"] / max(1, job["total"])), f"{job['done']:,} of {job['total']:,} tickets read")
            time.sleep(0.6)
        st.rerun(scope="fragment")


def call_me(site_id: str, name: str) -> None:
    """Remember what the person is called on a site. The first one given becomes their usual one."""
    names = dict(S["my_names"])
    names[site_id] = name.strip()[:60]
    names.setdefault("", names[site_id])
    save(my_names={k: v for k, v in names.items() if v})


def basis_text(d: dict[str, Any]) -> str:
    inst = d["inst"]
    when = f", counted {ago(inst['at'])}" if inst["at"] else ""
    if inst["basis"] == "left":
        return f"**{inst['left']:,} instant prizes are left among {inst['pool']:,.0f} unsold tickets**{when}. The unclaimed prizes must be on tickets nobody has bought yet."
    if inst["basis"] == "stated":
        return "The instant-win chance is the odds stated by the site itself."
    return f"This page lists {inst['total']:,} instant prizes but not how many are left, so the chance is the average across all {inst['pool']:,.0f} tickets."


def refresh_one(d: dict[str, Any]) -> None:
    """Read one competition's page again, on request."""
    site = next((s for s in db.load_sites() if s["id"] == d["site_id"]), {})
    if site.get("list_only"):
        return
    seen = db.parse_iso(d["detail_at"])
    fresh = bool(seen and db.utcnow() - seen < timedelta(minutes=3))
    if st.button("Up to date" if fresh else "Get the latest numbers", key=f"calc-r-{d['draw_key']}", icon=":material/refresh:", disabled=fresh, width="stretch",
                 help="Opens this one competition's page and reads it again. It takes about 15 seconds."):
        with st.spinner("Reading the competition's page…"):
            until = time.time() + 100
            while monitor().busy("sniper") and time.time() < until:
                time.sleep(0.5)
            monitor().launch("sniper", "scraper.py", "--draws", d["draw_key"])
            while monitor().busy("sniper") and time.time() < until:
                time.sleep(0.5)
        touch()
        st.rerun(scope="fragment")


def facts_form(d: dict[str, Any], key: str) -> None:
    """For sites that keep the ticket total on a page this app does not open: the person reads it out once."""
    if d["total"] and not d["sold_is_estimate"]:
        return
    st.markdown(f"**Add what its page says.** [Open the competition]({d['url']}), then type its maximum entries, or select everything on the page (Ctrl+A), "
                "copy it (Ctrl+C) and paste it below. The odds then follow the percentage sold by themselves.")
    total = st.number_input("Maximum entries", 0, 1_000_000_000, int(d["total"] or 0), step=1000, key=f"ft-{key}")
    text = st.text_area("Or paste the page", key=f"fp-{key}", height=90, placeholder="Everything copied from the competition's page")
    if st.button("Save", key=f"fb-{key}", type="primary", disabled=not (total or text.strip())):
        found = scraper.read_pasted(d["title"], d["site"], text) if text.strip() else {}
        if total:
            found["total"] = int(total)
        if not found.get("total") and not found.get("instants"):
            st.error("No maximum entries could be found in that text. Type the number instead.")
            return
        db.save_page_facts(d["draw_key"], found)
        touch()
        parts = [f"{found['total']:,} entries"] if found.get("total") else []
        parts += [f"{len(found['instants'])} kinds of instant prize"] if found.get("instants") else []
        saved(f"Saved: {' and '.join(parts)}.")


def calendar(items: list[dict[str, Any]]) -> str:
    """Draw times as a calendar file, with a reminder half an hour before each one."""
    def safe(text: str) -> str:
        return re.sub(r"([\\,;])", r"\\\1", text).replace("\n", " ")

    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//CompScout//EN"]
    for d in items:
        at = db.parse_iso(d.get("end_at") or d.get("draw_at"))
        if at:
            out += ["BEGIN:VEVENT", f"UID:{zlib.crc32((d.get('draw_key') or d['title']).encode())}-{at:%Y%m%d}@compscout", f"DTSTAMP:{db.utcnow():%Y%m%dT%H%M%SZ}",
                    f"DTSTART:{at:%Y%m%dT%H%M%SZ}", f"DTEND:{at + timedelta(minutes=15):%Y%m%dT%H%M%SZ}", f"SUMMARY:Draw: {safe(d['title'])}",
                    f"DESCRIPTION:{safe(d.get('url') or '')}", "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Draw soon", "TRIGGER:-PT30M", "END:VALARM", "END:VEVENT"]
    return "\r\n".join([*out, "END:VCALENDAR", ""])


def enter(d: dict[str, Any], tickets: int, spend: float, prob: float | None, method: str = "paid", note: str = "") -> int:
    """Add a competition to My entries."""
    return db.log_purchase({**{k: d.get(k) for k in ("draw_key", "site_id", "title", "url", "category")}, "draw_at": d["end_at"],
                     "method": method, "tickets": tickets, "spend": spend, "win_prob": prob, "prize_value": d["value"], "notes": note})


def chance_with(d: dict[str, Any], n: int) -> float | None:
    """The chance of the main prize with n tickets at the expected sales, when there are figures to work it out."""
    return opt.win_prob(n, min(d["projected"], max(0, d["total"] - n)), d["total"], d.get("winners") or 1) if d["scorable"] else None


def free_queue(live: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Free online entries still to do, soonest close first."""
    return sorted((d for d in live if d["price"] == 0 and d["draw_type"] != "reward" and not d["entered"] and d["verdict"]["label"] != "Sold out"),
                  key=lambda d: d["hours_left"] if d["hours_left"] is not None else 9e9)


@st.dialog("Enter the free ones", width="medium", icon=":material/bolt:", on_dismiss=window_shut)
def free_run() -> None:
    """One free competition at a time: open it, enter it on the site, mark it and move on."""
    st.session_state.window = True
    state = st.session_state.free_run

    def mark(d: dict[str, Any], n: int) -> None:
        state["done"].append((d["draw_key"], enter(d, n, 0.0, chance_with(d, n), "free")))

    def back() -> None:
        _, entry = state["done"].pop()
        if entry:
            db.delete_ledger(entry)

    seen = {k for k, _ in state["done"]}
    todo = [d for d in free_queue(draws()) if d["draw_key"] not in seen]
    entered = sum(bool(e) for _, e in state["done"])
    st.progress(len(seen) / max(1, len(seen) + len(todo)), f"{entered} entered, {len(todo)} to go")
    if todo:
        d = todo[0]
        pic, info = st.columns([1, 2.2], gap="medium")
        pic.html(picture(d))
        bits = [f"{opt.money(d['value'])} prize" if d["value"] else "",
                f"about {odds(d['final_prob'])} per entry" if d["final_prob"] else ""]
        info.html(f'{site_html(d["site"])}<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<div class="cs-meta">{esc(" · ".join(b for b in bits if b))}</div>')
        if CONDITION.search(d["title"]):
            info.caption("The title mentions a condition, so check you qualify.")
        most = d["max_per_user"] or 100
        n = int(st.number_input(f"Entries{f' (up to {most} each)' if d['max_per_user'] else ''}", 1, max(1, int(most)), 1, key=f"fn-{d['draw_key']}")) if most > 1 else 1
        st.link_button("1. Open it in a new tab", d["url"], width="stretch", type="primary", icon=":material/open_in_new:")
        a, b = st.columns(2)
        a.button("2. Entered, next one", key=f"fe-{d['draw_key']}", width="stretch", icon=":material/check:", on_click=mark, args=(d, n))
        b.button("Skip this one", key=f"fs-{d['draw_key']}", width="stretch", icon=":material/skip_next:", on_click=lambda: state["done"].append((d["draw_key"], 0)))
        st.caption("Stay logged in to the sites in this browser and each one takes a few clicks.")
    else:
        st.success(f"That's all of them. {entered} added to My entries." if entered else "No free entries left to do.", icon=":material/check_circle:")
    if state["done"]:
        st.button("Go back one", key=f"fb-{len(state['done'])}", icon=":material/undo:", on_click=back, type="tertiary")


def log_form(d: dict[str, Any], key: str) -> None:
    st.caption("Mark it here and CompScout looks up the result after the draw: who won, how many tickets they seem to have had, and whether it looks like you.")
    how = st.radio("How did you enter?", ["Paid online", "Free entry"], horizontal=True, key=f"how-{key}")
    n = int(st.number_input("How many tickets?", 1, 1_000_000, max(1, d["verdict"]["tickets"]), key=f"n-{key}"))
    price = opt.cost_of(d, n) if d["price"] else 0.0
    spend = 0.0
    if how == "Paid online":
        spend = st.number_input("Total paid (£)", 0.0, 100_000.0, float(price), step=0.5, key=f"s-{key}-{n}",
                                help="Worked out from the ticket price. Change it if you used a discount.")
    names = db.my_names(d["site_id"])
    called = st.text_input(f"Your name or username on {d['site']} (optional)", names[0] if names else "", key=f"me-{key}",
                           help="As the site shows it on its lists. Kept on this computer and used only to spot you among the winners.")
    note = st.text_input("Your ticket numbers (optional)", key=f"nt-{key}", placeholder="e.g. 104, 377, 1208", help="The surest way to tell whether you've won.")
    if st.button("Save entry", type="primary", key=f"go-{key}", width="stretch"):
        if called.strip() and called.strip() not in names:
            call_me(d["site_id"], called)
        enter(d, n, spend, chance_with(d, n), "paid" if how == "Paid online" else "free", note.strip())
        saved(f"Saved: {n} ticket{'s' * (n != 1)}. The result will show in My entries after the draw.")


def more_detail(d: dict[str, Any], key: str) -> None:
    lines = []
    if d["scorable"] and d["price"]:
        chance, cost, rests = for_ten(d)
        if chance:
            lines.append(f"**What {cost} gets you:** {chance} for the main prize. {rests}")
        lines.append(f"**Best odds per £1:** {opt.one_in(d['odds_per_pound'])} for each pound spent, at current sales.")
        if d["overlay"] is not None:
            side = "more than" if d["overlay"] >= 0 else "less than"
            lines.append(f"**Prize against ticket money:** the prize is worth {opt.money(abs(d['overlay']))} {side} the tickets likely to be sold.")
        k = opt.kelly_stake(d["final_prob"], d["value"], d["price"], S["bankroll"], S["kelly_fraction"])
        lines.append(f"**Strict bankroll maths (Kelly):** {opt.money(k['stake'])} from a {opt.money(S['bankroll'])} pot.")
        m = opt.max_out(d, S)
        if m:
            lines.append(f"**Buying every ticket you're allowed:** {m['tickets']:,} tickets for {opt.money(m['cost'])}, "
                         f"{odds(m['prob'])}, {'gains' if m['profit'] >= 0 else 'loses'} {opt.money(abs(m['profit']))} on average.")
        lines.append({"high": "**Confidence:** high, the draw is close.", "medium": "**Confidence:** medium.",
                      "low": "**Confidence:** low. It is early, and many tickets tend to sell late."}[d["confidence"]])
        if d["hours_left"] is not None and d["hours_left"] <= 2:
            n = d["rush_from"]
            lines.append("**Sales forecast:** goes by how fast this comp is selling and the last-hour rush "
                         + (f"in {n} of this site's finished draws." if n > 1 else "in this site's one finished draw so far, and at other sites."
                            if n else "at other sites. It learns this site's own from each draw it sees selling right up to the close."))
        elif not d["usual_known"]:
            lines.append("**Sales forecast:** a starting guess that draws finish about 75% full. It switches to this site's own results after five finished draws.")
    if d["bundles"]:
        lines.append("**Bundles:** " + ", ".join(f"{t['qty']:,} for {opt.money(t['qty'] * t['unit'])}" for t in d["bundles"][:4]))
    if d["max_per_user"]:
        lines.append(f"**Limit per person:** {d['max_per_user']:,}")
    if d["postal"]:
        p = opt.postal_compare(d, S)
        if p["how"] == "too late to post":
            lines.append("**Free postal entry:** probably too late to post.")
        else:
            lines.append(f"**Free postal entry:** {opt.money(p['cost'])} by {p['how']} post" + (
                f", {opt.money(p['saving'])} cheaper than a ticket." if p["ok"] else ". A ticket is cheaper."))
    st.markdown("\n\n".join(lines) or "No extra figures are available yet.")
    if not d["total"]:
        facts_form(d, key)
    value = st.number_input("What is the prize worth to you? (£)", 0.0, 10_000_000.0, float(d["user_value"] or 0), step=50.0, key=f"v-{key}",
                            help="Your figure replaces the site's in every calculation for this draw. Set 0 to clear it.")
    if st.button("Use this value", key=f"vb-{key}"):
        db.set_user_value(d["draw_key"], value)
        touch()
        saved("Prize value updated.")


def by_post(d: dict[str, Any]) -> dict[str, Any] | None:
    """The free postal entry, when there is one, time to use it, and it beats buying a ticket."""
    if not d["postal"] or not d["price"]:
        return None
    p = opt.postal_compare(d, S)
    return p if p["ok"] else None


SORTS = {
    "Best value": lambda d: (-{"good": 4, "early": 3, "fun": 2, "unknown": 1, "bad": 0}[d["verdict"]["tone"]], -(d["ev_ratio"] or 0)),
    "Best chance per ticket": lambda d: -(d["final_prob"] or 0),
    "Most chance for your money": lambda d: opt.percent_cost(d) or 1e12,
    "Best instant-win chance": lambda d: -(d["inst"]["rate"] if d.get("inst") else 0),
    "Best instant cash or real prize": lambda d: -((d["inst"]["real"] or 0) if d.get("inst") else 0),
    "Closing soonest": lambda d: d["end_at"] or "9999",
    "Biggest prize": lambda d: -(d["value"] or 0),
    "Least sold": lambda d: d["pct_sold"] if d["pct_sold"] is not None else 101,
    "Newest": lambda d: tuple(-ord(c) for c in d["first_seen"]),
    "Site name": lambda d: d["site"].lower(),
}


def draw_list(items: list[dict[str, Any]], where: str, first: str | None = None) -> None:
    left, right = st.columns([3, 1.2], vertical_alignment="bottom")
    left.caption(f"{len(items):,} competition{'s' * (len(items) != 1)}")
    order = right.selectbox("Sort by", list(SORTS), index=list(SORTS).index(first) if first else 0, key=f"sort-{where}")
    items = sorted(items, key=SORTS[order])
    shown = st.session_state.get(f"more-{where}", PAGE_SIZE)
    for d in items[:shown]:
        draw_card(d, where)
    if len(items) > shown and st.button(f"Show {min(PAGE_SIZE, len(items) - shown)} more", key=f"mb-{where}"):
        st.session_state[f"more-{where}"] = shown + PAGE_SIZE
        st.rerun()


def empty_state() -> bool:
    """First run: explain what is happening instead of showing blanks."""
    if db.rows("SELECT 1 FROM draws LIMIT 1"):
        return False
    st.info("The first scan is running. Competitions appear here as each site finishes, usually within a minute or two.", icon=":material/hourglass_top:")
    return True


def is_free(d: dict[str, Any]) -> bool:
    return d["price"] == 0 or d["draw_type"] == "reward"


def hidden_totals(live: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Draws on list-only sites whose list gives the percentage sold but not the ticket total."""
    listed = {s["id"] for s in db.load_sites() if s.get("list_only")}
    return [d for d in live if d["site_id"] in listed and not d["total"] and d["pct_sold"] is not None and d["pct_sold"] < 100]


# ======================================================================
# Page: Deals
# ======================================================================
CONDITION = re.compile(r"must have|spen[dt]\b|automatic entry|exclusive|existing customer|members? only", re.I)
VIEWS = ["Worth a look", "Everything", "Instant wins", "Cheaper by post", "Watching", "Free entries"]


def every_category() -> None:
    st.session_state[box("fc")] = []
    save(f_categories=[])


WISHES = {  # the choices in Help me choose, and the categories each stands for
    "💷 Cash": ["Cash"], "🚗 Cars, vans & bikes": ["Cars", "Vans & campers", "Motorbikes & e-bikes"],
    "📱 Phones & tech": ["Phones & tablets", "PCs & laptops", "TV, audio & smart home", "Gadgets & cameras"], "🎮 Gaming": ["Gaming & consoles"],
    "✈️ Holidays & days out": ["Holidays & experiences", "Concerts, sport & events"], "⌚ Watches & jewellery": ["Watches", "Gold, silver & jewellery"],
    "🏠 For the home": ["Houses", "Kitchen & coffee", "Home & cleaning", "Garden & outdoors"], "🛠️ Tools & farm": ["Tools & DIY", "Farm & fuel"],
    "🧸 Pokémon, LEGO & toys": ["Pokémon & TCG", "Sports cards", "LEGO", "Toys & collectables"], "🎣 Fishing, golf & sport": ["Fishing", "Golf", "Sport & memorabilia"],
    "👜 Fashion & beauty": ["Designer & fashion", "Beauty & fragrance"], "🎸 Music": ["Guitars & music"], "🥃 Whisky, wine & beer": ["Whisky, wine & beer"],
    "🎁 Vouchers": ["Vouchers & gift cards"],
}
SOON = {"In 24 hours": 24, "In 3 days": 72, "In a week": 168, "Any time": 2000}
MATTERS = ["Best chance of winning", "Best value for money", "Biggest prize"]
FILTERS = ["per_comp", "f_categories", "f_sites", "f_max_price", "f_max_odds", "f_max_hours", "f_min_prize", "f_cash_only", "f_instant"]  # the ones it sets


def matches(live: list[dict[str, Any]], kinds: list[str], words: str, spend: float, hours: int, floor: float, aim: str) -> list[dict[str, Any]]:
    """The competitions that fit the answers, best first, with what the money buys in each. A spend of 0 means free ones."""
    named = {d["draw_key"] for d, inside in finder.find(words, live) if not inside} if words.strip() else None
    out = []
    for d in live:
        if (d["entered"] or not d["scorable"] or not d["final_prob"] or d["draw_type"] in ("instant_only", "reward") or d["verdict"]["label"] == "Sold out"
                or d.get("suspect") or d.get("quiet") or d.get("too_good") or d["hours_left"] is None or d["hours_left"] > hours or (d["value"] or 0) < floor):
            continue
        if (named is not None and d["draw_key"] not in named) or (kinds and d["category"] not in kinds) or (not kinds and named is None and d["category"] == "Site credit & tickets"):
            continue
        if bool(spend) != bool(d["price"]):
            continue
        n = opt.tickets_for(d, spend) if spend else max(1, d["verdict"]["tickets"])
        if n:
            out.append({"draw": d, "tickets": n, "cost": opt.cost_of(d, n) if spend else 0.0, "prob": chance_with(d, n) or 0.0})
    order = {MATTERS[0]: lambda r: r["prob"], MATTERS[1]: lambda r: (r["draw"]["ev_ratio"] or 0) if spend else r["prob"] * (r["draw"]["value"] or 0),
             MATTERS[2]: lambda r: (r["draw"]["value"] or 0, r["prob"])}[aim]
    return sorted(out, key=order, reverse=True)


def box(name: str) -> str:
    """The key of a filter on the Deals page. It changes when the filters are set in one go, so each box starts again from the saved value."""
    again = st.session_state.get("helps", 0)
    return f"{name}-{again}" if again else name


def set_filters(values: dict[str, Any], words: str, view: str) -> None:
    save(**values)
    st.session_state.helps = st.session_state.get("helps", 0) + 1
    st.session_state[box("fw")], st.session_state[box("view")] = words, view
    st.session_state.help_words = words if S["helped"] else None


def show_matches(kinds: list[str], words: str, spend: float, hours: int, floor: float) -> None:
    before = S["helped"] or {k: S[k] for k in FILTERS}
    set_filters({"per_comp": spend or S["per_comp"], "f_categories": kinds, "f_sites": [], "f_max_price": spend or S["f_max_price"], "f_max_odds": 10_000_000, "f_max_hours": hours,
                 "f_min_prize": floor, "f_cash_only": False, "f_instant": False, "helped": before}, words, "Everything" if spend else "Free entries")


def clear_matches() -> None:
    set_filters({**S["helped"], "helped": {}}, "", "Worth a look")


def plan_matches(kinds: list[str], spend: float, hours: int, floor: float) -> None:
    save(budget=max(1.0, spend))
    st.session_state.update(bb=max(1.0, spend), bf=max(5.0, floor), bh=min(720, hours), bk=kinds)


@st.dialog("Help me choose", width="large", icon=":material/explore:", on_dismiss=window_shut)
def helper() -> None:
    """A few questions, then the competitions that fit best."""
    st.session_state.window = True
    wanted = st.pills("1. What would you like to win? Pick as many as you like, or none for anything.", list(WISHES), selection_mode="multi", key="h-kinds")
    words = st.text_input("Or type a prize", placeholder="PS5, Rolex, caravan…", key="h-words")
    a, b = st.columns(2)
    spend = a.number_input("2. How much would you spend on one competition? (£)", 0.0, 1000.0, float(S["per_comp"]), step=1.0, key="h-spend", help="Put 0 to see only the free ones.")
    floor = b.number_input("Prize worth at least (£)", 0.0, 1_000_000.0, 50.0, step=50.0, key="h-floor")
    hours = SOON[st.segmented_control("3. How soon should it draw?", list(SOON), default="In 3 days", key="h-soon") or "Any time"]
    aim = st.segmented_control("4. What matters most?", MATTERS, default=MATTERS[0], key="h-aim") or MATTERS[0]
    kinds = [c for w in wanted for c in WISHES[w]]
    found = matches(draws(), kinds, words, spend, hours, floor, aim)
    st.divider()
    fixed = finder.spelling(words, draws()) if words.strip() else None
    if fixed:
        st.caption(f"No exact match for “{plain(words.strip())}”, so this looks for “{plain(fixed)}”.")
    if not found:
        small = f"None are listed as worth {opt.money(floor)} or more, so these are smaller or the site gives no value."
        for note, h, f, k in (("None draw that soon, so these are further off.", 2000, floor, kinds), (small, hours, 0.0, kinds),
                              ("None fit that time and prize, so these are the closest.", 2000, 0.0, kinds), ("None of that type have that name, so these match the name.", 2000, 0.0, [])):
            if (h, f, k) != (hours, floor, kinds) and (found := matches(draws(), k, words, spend, h, f, aim)):
                hours, floor, kinds = h, f, k
                st.info(note, icon=":material/info:")
                break
    if not found:
        st.info("Nothing fits, even with a longer time and smaller prizes. " + ("Try a higher spend, or a different type or name." if spend else "Try a different type or name, or a spend above 0."),
                icon=":material/search_off:")
        return
    best: list[dict[str, Any]] = []
    for r in found:  # no more than two from one site, so there is a spread
        if sum(x["draw"]["site_id"] == r["draw"]["site_id"] for x in best) < 2 and len(best) < 5:
            best.append(r)
    fit = "1 competition fits" if len(found) == 1 else f"{len(found):,} competitions fit"
    shown = "" if len(found) == 1 else f" Here are the best {len(best)}" + (f", with what {opt.money(spend)} buys in each." if spend else ".")
    st.markdown(f"**{fit}.**{shown}")
    for r in best:
        d, n = r["draw"], r["tickets"]
        about_it = f"{opt.money(d['value'])} prize" if d["value"] else ""
        count = f"{n:,} ticket{'s' * (n != 1)}" + (f" for {opt.money(r['cost'])}" if spend else "")
        with st.container(border=True, key=f"card-{d['verdict']['tone']}-help-{d['draw_key']}"):
            pic, info, act = st.columns([.9, 2.6, 1.7], gap="medium", vertical_alignment="center")
            pic.html(picture(d))
            info.html(f'{site_html(d["site"])}<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<div class="cs-meta">{esc(about_it)}</div>')
            act.html(f'<div class="cs-pick">{"What it buys" if spend else "Free entries allowed"}<b>{esc(count)}</b>{esc(odds(r["prob"]))} for the main prize</div>')
            act.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")
    x, y = st.columns(2)
    if x.button("See every match on Deals", key="h-all", type="primary", width="stretch", icon=":material/list:", on_click=show_matches, args=(kinds, words, spend, hours, floor)):
        st.rerun()
    if spend and y.button("Spread that money over several", key="h-plan", width="stretch", icon=":material/payments:", on_click=plan_matches, args=(kinds, spend, hours, floor),
                          help="Opens the Budget page, which builds a mix and works out your overall chance."):
        st.switch_page(PAGES["budget"])


def page_deals() -> None:
    title, ask = st.columns([3, 1.2], vertical_alignment="bottom")
    title.title("Best draws right now")
    if empty_state():
        return
    if ask.button("Help me choose", key="help-me", width="stretch", icon=":material/explore:", help="Asks what you'd like to win and spend, then shows the best matches."):
        helper()
    live = draws()
    good = [d for d in live if d["verdict"]["tone"] in ("good", "early") and d["price"]]
    today = [d for d in live if d["hours_left"] is not None and d["hours_left"] <= 24]
    spent = db.spent_this_month()
    kpis([("live competitions", f"{len(live):,}"), ("stand out on the figures", str(len(good))), ("closing within 24 hours", str(len(today))),
          (f"spent of your {opt.money(S['monthly_cap'])} monthly limit", opt.money(spent) if spent else "£0")])
    if spent >= S["monthly_cap"]:
        st.warning("You have reached your monthly limit, so ticket counts for paid draws show nothing until next month.", icon=":material/block:")
    if S["helped"]:
        note, undo = st.columns([4, 1.3], vertical_alignment="center")
        note.info("Your filters are set to your answers from Help me choose.", icon=":material/explore:")
        undo.button("Back to all deals", key="help-undo", width="stretch", icon=":material/undo:", on_click=clear_matches)
    else:
        hot_deals(live, good)
    all_deals(live)


def hot_deals(live: list[dict[str, Any]], good: list[dict[str, Any]]) -> None:
    head, limit = st.columns([3, 1.2], vertical_alignment="bottom")
    head.subheader("Hot deals")
    limit.number_input("Spend on each competition, up to (£)", 0.0, 1000.0, float(S["per_comp"]), step=1.0, key=box("pc"), on_change=remember, args=("per_comp", box("pc")),
                       help=f"Every card shows how many tickets this buys. It is separate from your monthly limit of {opt.money(S['monthly_cap'])}, which covers everything together.")
    if good:
        st.html('<div class="cs-key"><span><i class="k-good"></i>Green glow: good value on the figures now, or free to enter</span>'
                '<span><i class="k-early"></i>Blue glow: good so far, but sales may climb before the close</span></div>')
    hot = opt.gems([d for d in live if not d["entered"] and d["verdict"]["tone"] in GLOW], S)[:3]
    if hot:
        for n, (col, d) in enumerate(zip(st.columns(3), hot)):
            v = d["verdict"]
            with col.container(border=True, height="stretch", key=f"hot-{v['tone']}-{n}"):
                about = opt.callout(d).replace(opt.when_text(d["end_at"], d["end_precision"]) + ", ", "", 1)  # it has its own line here
                st.html(f'{picture(d)}<div style="margin-top:.7rem">{site_html(d["site"])}</div><div class="cs-badge badge-{v["tone"]}">{TONES[v["tone"]][0]} {esc(v["label"])}</div>'
                        f'<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}<p style="font-size:.95rem;margin:.5rem 0">{esc(about)}</p>{pick_html(d, cap=True)}')
                if st.button("What are my chances?", key=f"hc-{n}", width="stretch", type="primary", icon=":material/calculate:"):
                    calculator(d)
                st.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")
    else:
        st.caption("Nothing stands out on the figures at the moment. This fills in as sales change.")
    missing = hidden_totals(live)
    if missing:
        names = {d["site_id"]: d["site"] for d in missing}
        note, go = st.columns([4, 1.3], vertical_alignment="center")
        note.info(f"{len(missing)} big draws on {plain(' and '.join(names.values()))} have no odds yet, because the site's list hides the maximum entries. "
                  "Add each number once and the odds stay up to date.", icon=":material/edit:")
        if go.button("Add the numbers", width="stretch"):
            st.session_state.open_site = next(iter(names))
            st.switch_page(PAGES["sites"])


def filters(live: list[dict[str, Any]]) -> str:
    """The category buttons, the other filters and which list to show."""
    count: dict[str, int] = {}
    for d in live:
        if not (S["hide_free"] and is_free(d)):
            count[d["category"]] = count.get(d["category"], 0) + 1
    shown = [c for c in CATEGORIES if count.get(c) or c in S["f_categories"]]
    with st.container(key="cats"):
        st.pills("Category", shown, selection_mode="multi", default=[c for c in S["f_categories"] if c in shown], key=box("fc"),
                 format_func=lambda c: f"{ICONS[c]} {c} {count.get(c, 0)}", on_change=remember, args=("f_categories", box("fc")))
        if S["f_categories"]:
            left, right = st.columns([3, 1.2], vertical_alignment="center")
            left.caption(f"Showing only the {len(S['f_categories'])} categor{'ies' if len(S['f_categories']) != 1 else 'y'} you picked.")
            right.button("Show every category", key="fc-all", width="stretch", icon=":material/select_all:", on_click=every_category)
    with st.expander("More filters"):
        a, b, c = st.columns(3)
        a.number_input("Most per ticket (£)", 0.0, 1000.0, float(S["f_max_price"]), step=0.5, key=box("fp"), on_change=remember, args=("f_max_price", box("fp")))
        b.number_input("Chance per ticket, at least 1 in…", 1, 10_000_000, int(S["f_max_odds"]), key=box("fo"), on_change=remember, args=("f_max_odds", box("fo")))
        c.number_input("Closing within (hours)", 1, 2000, int(S["f_max_hours"]), key=box("fh"), on_change=remember, args=("f_max_hours", box("fh")))
        a.number_input("Prize worth at least (£)", 0.0, 1_000_000.0, float(S["f_min_prize"]), step=50.0, key=box("fm"), on_change=remember, args=("f_min_prize", box("fm")))
        b.toggle("Cash alternative only", bool(S["f_cash_only"]), key=box("fx"), on_change=remember, args=("f_cash_only", box("fx")))
        b.toggle("Must have instant wins as well", bool(S["f_instant"]), key=box("fi"), on_change=remember, args=("f_instant", box("fi")))
        c.toggle("Hide draws I've entered", key="f_hide")
    return st.segmented_control("Show", VIEWS, default="Worth a look", key=box("view")) or "Everything"


def all_deals(live: list[dict[str, Any]]) -> None:
    left, right = st.columns([3, 1.2], vertical_alignment="bottom")
    heading = left.empty()
    waiting = free_queue(live)
    if waiting and right.button(f"Enter the {len(waiting)} free ones" if len(waiting) > 1 else "Enter the free one", key="free-go", width="stretch", icon=":material/bolt:",
                                                        help="Takes you through the free online entries one at a time."):
        st.session_state.free_run = {"done": []}
        free_run()
    names = {s["id"]: s["name"] for s in sorted(db.load_sites(), key=lambda s: s["name"].lower()) if s["enabled"]}
    find, site, free = st.columns([1.5, 1.7, 1], vertical_alignment="bottom")
    words = find.text_input("Search", key=box("fw"), placeholder="Prize or site name", icon=":material/search:")
    site.multiselect("Sites", list(names), default=[i for i in S["f_sites"] if i in names], format_func=names.get, placeholder="All sites", key=box("fs"),
                     on_change=remember, args=("f_sites", box("fs")))
    free.toggle("Hide free entries", bool(S["hide_free"]), key="hf", on_change=remember, args=("hide_free", "hf"))
    searching, matched = bool(words.strip()), None
    if searching:
        named = {d["draw_key"] for d in live if words.lower().strip() in d["site"].lower()}
        hits, fixed = finder.look(words, live)
        if named and fixed:  # it is a site's name, so nothing needed correcting
            hits, fixed = [], None
        matched = named | {d["draw_key"] for d, _ in hits}
        note, keep_to = st.columns([3.2, 1], vertical_alignment="center")
        answers = bool(S["helped"]) and words == st.session_state.get("help_words")  # still the search Help me choose made
        within = keep_to.toggle("Use my filters too", answers, key=box(f"fk-{answers}"))
        note.caption((f"No exact match, so these are the results for “{plain(fixed)}”. " if fixed else "")
                     + ("Searching inside your filters." if within else "Searching every live competition, so your filters are off."))
        searching = not within  # a search looks through everything unless asked not to
    heading.subheader("Search results" if searching else "Your matches" if S["helped"] else "All competitions")
    view = "Everything" if searching else filters(live)

    def keep(d: dict[str, Any]) -> bool:
        if searching:
            return d["draw_key"] in matched
        if S["f_categories"] and d["category"] not in S["f_categories"] or S["f_sites"] and d["site_id"] not in S["f_sites"]:
            return False
        if matched is not None and d["draw_key"] not in matched:
            return False
        if view == "Watching":
            return d["watched"]
        if view == "Free entries":
            return is_free(d)
        if S["hide_free"] and is_free(d):
            return False
        if d["price"] is not None and d["price"] > S["f_max_price"] and view != "Cheaper by post":
            return False
        if d["final_prob"] and 1 / d["final_prob"] > S["f_max_odds"]:
            return False
        if d["hours_left"] is not None and d["hours_left"] > S["f_max_hours"]:
            return False
        if S["f_cash_only"] and not (d["cash_alt"] or d["value_source"] == "cash prize"):
            return False
        if S["f_min_prize"] and (d["value"] or 0) < S["f_min_prize"]:
            return False
        if st.session_state.get("f_hide") and d["entered"]:
            return False
        if view == "Cheaper by post":
            return by_post(d) is not None and d["verdict"]["label"] != "Sold out"
        if (view == "Instant wins" or S["f_instant"]) and not (d.get("inst") or instants_likely(d)):
            return False
        return view in ("Everything", "Instant wins") or d["verdict"]["tone"] in ("good", "early", "fun")

    items = [d for d in live if keep(d)]
    if view == "Cheaper by post":
        st.info("A free postal entry has the same chance as a paid ticket, so on dear tickets it costs a stamp instead. Every site has its own postal rules: read them "
                "first, hand-write it if they say so, and post in time to arrive before the close.", icon=":material/mail:")
    if items:
        draw_list(items, f"deals-{VIEWS.index(view)}", {"Instant wins": "Best instant cash or real prize"}.get(view))
    elif searching:
        st.info("No live competition matches that at the moment. Save it on the Find a prize page to get an alert when one appears.", icon=":material/search_off:")
    else:
        st.info("Nothing matches. Try “Everything”, or loosen the filters.", icon=":material/filter_alt_off:")


# ======================================================================
# Page: Top picks
# ======================================================================
def shelves(live: list[dict[str, Any]]) -> list[tuple[str, str, list[tuple[dict[str, Any], str, str]]]]:
    """Short lists that each answer one question, best first: (heading, what it means, [(draw, headline, small print)])."""
    ready = [d for d in live if not d["entered"] and not (S["hide_free"] and is_free(d)) and d["verdict"]["label"] != "Sold out"]
    priced = [d for d in ready if d["scorable"] and d["price"] and d["final_prob"] and not d.get("quiet") and not d.get("too_good") and d["hours_left"]]
    most = S["gem_max_price"]
    cheap = [d for d in priced if d["price"] <= most]
    started: dict[str, str] = {}
    for d in live:
        started[d["site_id"]] = min(started.get(d["site_id"], "9999"), d["first_seen"])
    day_ago = db.iso(db.utcnow() - timedelta(hours=24)) or ""

    def main(d: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        chance, rests = headline(d)
        return d, chance, f"with one {opt.money(d['price'])} ticket, prize {opt.money(d['value'])}. {rests}"

    def tenner(d: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        chance, cost, rests = for_ten(d)
        return d, chance, f"chance of {opt.money(d['value'])} cash for {cost}. {rests}"

    out = [
        ("Best odds", f"Prizes worth {opt.money(S['gem_min_prize'])} or more, tickets up to {opt.money(most)}. In order of the odds likely by the close.",
         [main(d) for d in sorted((d for d in cheap if (d["value"] or 0) >= S["gem_min_prize"]), key=lambda d: -d["final_prob"])]),
        ("Best shot at real cash", "Cash prizes of £250 or more, and what about £10 gets you on each. In order of the best odds and prize for the money by the close.",
         [tenner(d) for d in sorted(
             (d for d in priced if d["value_source"] == "cash prize" and (d["value"] or 0) >= 250), key=lambda d: opt.percent_cost(d) / d["value"])]),
        ("Life-changers", "Prizes worth £10,000 or more with the smallest crowds.",
         [main(d) for d in sorted((d for d in cheap if (d["value"] or 0) >= 10_000), key=lambda d: -d["final_prob"])]),
        ("Last minute and half empty", "Closing within 3 hours with under half the tickets sold.",
         [(d, headline(d)[0], f"with one ticket, prize {opt.money(d['value'])}. {headline(d)[1]}") for d in sorted(
             (d for d in cheap if d["hours_left"] <= 3 and (d["pct_sold"] or 100) < 50 and d["value"]), key=lambda d: -(d["ev_ratio"] or 0))]),
        ("Best instant wins", "Chance per ticket of instant cash or a real prize, leaving out site credit, by what that chance costs.",
         [(d, odds(d["inst"]["real"]), f"{opt.money(d['price'])} a ticket. {instant_line(d)}") for d in sorted(
             (d for d in ready if d["price"] and d.get("inst") and d["inst"]["basis"] == "left" and d["inst"]["real"] and d["hours_left"]),
             key=lambda d: -(d["inst"]["value"] or 0) / d["price"])]),
        ("Cheaper by post", "A free postal entry has the same chance as a ticket. These save the most. Check the site's postal rules first.",
         [(d, f"{opt.money(p['cost'])} by post", f"instead of {opt.money(d['price'])}, {headline(d)[0]}, prize {opt.money(d['value'])}. {headline(d)[1]}")
          for d, p in sorted(((d, by_post(d)) for d in priced if d["value"]), key=lambda x: -(x[1] or {"saving": 0})["saving"]) if p]),
        ("New today", "First seen in the last 24 hours, best value first.",
         [main(d) for d in sorted((d for d in cheap if d["first_seen"] >= day_ago and started[d["site_id"]] < day_ago and d["value"]), key=lambda d: -(d["ev_ratio"] or 0))]),
    ]
    was = db.price_changes()
    out.append(("Price dropped", "Tickets that cost less than they did earlier this week.",
                [(d, opt.money(d["price"]), f"was {opt.money(was[d['draw_key']])}, {headline(d)[0]}. {headline(d)[1]}") for d in sorted(
                    (d for d in priced if d["draw_key"] in was), key=lambda d: d["price"] / was[d["draw_key"]])]))
    return [(title, note, picks) for title, note, picks in out if picks]


def page_picks() -> None:
    st.title("Top picks")
    st.write("The same live figures, sorted by the questions worth asking.")
    if empty_state():
        return
    live = draws()
    pool = [d for d in live if d["verdict"]["tone"] in ("good", "early", "fun") and d["price"] and d["price"] <= S["per_comp"] and not d["entered"]]
    if pool and st.button("Surprise me", icon=":material/casino:", help="Picks one at random from everything that is at least close to fair value and within your spend."):
        calculator(random.choice(pool))
    for i, (title, note, picks) in enumerate(shelves(live)):
        st.subheader(title)
        st.caption(note)
        taken: dict[str, int] = {}
        best = []
        for pick in picks:  # no more than two from one site, so each list shows a spread
            if taken.get(pick[0]["site_id"], 0) < 2:
                taken[pick[0]["site_id"]] = taken.get(pick[0]["site_id"], 0) + 1
                best.append(pick)
        for col, (d, big, small) in zip(st.columns(4), best[:4]):
            with col:
                tile(d, f"s{i}", big, small)


# ======================================================================
# Page: Prize finder
# ======================================================================
POPULAR = ("PS5", "Xbox", "Nintendo Switch", "iPhone", "Samsung", "MacBook", "Gaming PC", "£1000 cash", "Rolex", "Omega", "Pokémon", "LEGO", "Gold", "Dyson", "Ninja", "Milwaukee",
           "Makita", "Van", "BMW", "Audi", "Golf", "Holiday", "House", "Whisky", "Guitar")


def page_finder() -> None:
    st.title("Find a prize")
    st.write("Type what you'd like to win and compare every live chance of it. Spelling doesn't have to be exact, and “rolex or omega” looks for either.")
    if empty_state():
        return
    if "pending_find" in st.session_state:
        st.session_state.find = st.session_state.pop("pending_find")
    live = draws()
    box, most = st.columns([3, 1], vertical_alignment="bottom")
    words = box.text_input("What would you like to win?", key="find", placeholder="PS5, Rolex, iPhone 17, £1000 cash…", icon=":material/search:").strip()
    top = most.number_input("Most per ticket (£)", 0.0, 1000.0, 0.0, step=0.5, key="find-max", help="Leave at 0 for any price.")
    saved_searches = db.searches()
    if saved_searches:
        st.markdown("**Your saved searches**")
        for s in saved_searches:
            with st.container(border=True, key=f"search-{s['id']}"):
                a, b, c, e = st.columns([3, 1.1, 1.2, 0.8], vertical_alignment="center")
                limit = f", up to {opt.money(s['max_price'])} a ticket" if s["max_price"] else ""
                a.markdown(f"**{plain(s['words'])}**{limit}" + (f" :green-badge[{s['fresh']} new]" if s["fresh"] else ""))
                if b.button("Show", key=f"so-{s['id']}", width="stretch", icon=":material/search:"):
                    st.session_state.pending_find = s["words"]
                    st.session_state.fresh_finds = db.search_seen(s["id"])
                    st.rerun()
                on = c.toggle("Alert me", bool(s["alert"]), key=f"sa-{s['id']}")
                if on != bool(s["alert"]):
                    db.set_search_alert(s["id"], on)
                if e.button("Remove", key=f"sd-{s['id']}", width="stretch"):
                    db.delete_search(s["id"])
                    st.rerun()
    if not words:
        ready = [d for d in live if not (S["hide_free"] and is_free(d))]
        ideas = {f"{w} ({n})": w for w in POPULAR if (n := sum(not how for _, how in finder.find(w, ready)))}

        def go() -> None:
            if st.session_state.get("ideas"):
                st.session_state.find = ideas[st.session_state.ideas]

        if ideas:
            st.pills("Or start with one of these", list(ideas), key="ideas", on_change=go)
        st.caption(f"Searching {len(live):,} live competitions on {len({d['site_id'] for d in live})} sites.")
        return
    found = [(d, how) for d, how in finder.find(words, live) if not (top and (d["price"] or 0) > top) and not (S["hide_free"] and is_free(d))]
    fixed = finder.spelling(words, live)
    if fixed:
        st.caption(f"No exact match, so these are the results for “{plain(fixed)}”.")
    main = [d for d, how in found if not how and d["verdict"]["label"] != "Sold out"]
    bonus = [(d, how) for d, how in found if how]
    known = any(s["words"].lower() == words.lower() for s in saved_searches)
    head, keep = st.columns([3, 1.3], vertical_alignment="center")
    head.subheader(f"{len(main)} live now" if main else "Nothing live right now")
    if keep.button("Saved" if known else "Save and alert me", icon=":material/notifications:", disabled=known, width="stretch", type="secondary" if main else "primary",
                   help="You'll get an alert here when a new one appears."):
        db.save_search(words, top or None, [d["draw_key"] for d in main])
        st.session_state.toast = f"Saved. New competitions for “{words}” will raise an alert."
        st.rerun()
    fresh = st.session_state.pop("fresh_finds", set())
    scored = [d for d in main if d["scorable"] and d["price"] and d["final_prob"]]
    if scored:
        picks = [("Best odds per ticket", max(scored, key=lambda d: d["final_prob"]), lambda d: headline(d)[0]),
                 ("Most chance for about £10", min(scored, key=lambda d: opt.percent_cost(d)), ten_text)]
        soon = [d for d in scored if d["end_at"]]
        if soon:
            picks.append(("Closing first", min(soon, key=lambda d: d["end_at"]), time_left))
        best: dict[str, list[Any]] = {}  # one competition can be the best in more than one way
        for label, d, figure in picks:
            best.setdefault(d["draw_key"], [d, []])[1].append((label, figure(d)))
        for i, (col, (d, why)) in enumerate(zip(st.columns(3), best.values())):
            with col:
                extra = "".join(f". {label}: {text}" for label, text in why[1:])
                tile(d, f"f{i}", why[0][1], f"{why[0][0]}{extra}. {opt.money(d['price'])} a ticket" + (f", prize {opt.money(d['value'])}" if d["value"] else "")
                     + (f". {for_ten(d)[2] if '£10' in why[0][0] else headline(d)[1]}" if why[0][0] != "Closing first" else ""))
        st.markdown("**Side by side**")
        st.caption("Chances are based on the tickets sold so far, shown under Sold, and change at every check. The best for your money by the close comes first, because a new competition looks better today than it will at the end.")
        st.dataframe(pd.DataFrame([{
            "Picture": d["image"], "Competition": d["title"], "Site": d["site"], "Draw": db.parse_iso(d["end_at"]).astimezone(UK) if d["end_at"] else None, "Ticket": d["price"], "One ticket": headline(d)[0],
            "About £10 of tickets": ten_text(d), "The same by the close": odds((opt.spend_on(d) or {}).get("close")), "Prize": d["value"], "Sold": d["pct_sold"] or 0,
            "Link": d["url"]} for d in sorted(scored, key=lambda d: opt.percent_cost(d))]), hide_index=True, width="stretch", row_height=48, column_config={
                "Picture": st.column_config.ImageColumn(width="small"), "Competition": st.column_config.TextColumn(width="medium"),
                "Ticket": st.column_config.NumberColumn(format="£%.2f"),
                "Prize": st.column_config.NumberColumn(format="£%.0f"), "Sold": st.column_config.ProgressColumn(format="%.0f%%", min_value=0, max_value=100),
                "Draw": st.column_config.DatetimeColumn(format="ddd D MMM, HH:mm"), "Link": st.column_config.LinkColumn(display_text="Open")})
    if main:
        if fresh:
            st.caption(f"{sum(d['draw_key'] in fresh for d in main)} of these are new since you last looked.")
        draw_list(main, "find", "Newest" if fresh else "Most chance for your money")
    if bonus:
        st.subheader("As an instant win in another competition")
        for d, how in sorted(bonus, key=lambda x: -(x[0]["inst"]["rate"] if x[0].get("inst") else 0))[:8]:
            with st.container(border=True):
                a, b = st.columns([4, 1.4], vertical_alignment="center")
                a.html(f'{site_html(d["site"], True)}<div class="cs-title">{esc(how)}</div><div class="cs-meta">{esc("in " + d["title"])}, {esc(opt.money(d["price"]))} a ticket</div>')
                if b.button("What are my chances?", key=f"bi-{d['draw_key']}", width="stretch", icon=":material/calculate:"):
                    calculator(d)
    earlier = before(words)
    if earlier:
        st.subheader("Finished ones")
        st.caption("How often it comes up, and how those draws ended.")
        st.dataframe(pd.DataFrame(earlier), hide_index=True, width="stretch", column_config={
            "Closed": st.column_config.DateColumn(format="D MMM YYYY"), "Ticket": st.column_config.NumberColumn(format="£%.2f")})


def before(words: str) -> list[dict[str, Any]]:
    """Finished draws for the same prize, so the odds on offer now can be judged against the usual ones."""
    names = {s["id"]: s["name"] for s in db.load_sites()}
    old = db.rows("SELECT draw_key, site_id, title, category, price, total, sold, end_at, winners FROM draws WHERE status='closed' AND total > 0 AND sold > 0 AND end_at IS NOT NULL "
                  "ORDER BY end_at DESC LIMIT 5000")
    hits = [d for d, how in finder.find(words, old) if not how][:40] if finder.readings(words) and not finder.spelling(words, old) else []
    return [{"Competition": d["title"], "Site": names.get(d["site_id"], d["site_id"]), "Ticket": d["price"], "Ended at": opt.one_in(min(1.0, (d["winners"] or 1) / d["sold"])),
             "Sold": f"{d['sold'] / d['total']:.0%}", "Closed": db.parse_iso(d["end_at"])} for d in hits]


# ======================================================================
# Page: Budget
# ======================================================================
def leave_out(key: str) -> None:
    st.session_state.skip = [*st.session_state.get("skip", []), key]


def plan_row(r: dict[str, Any]) -> None:
    """One competition in the plan: what to buy, what it does, and where."""
    d, n = r["draw"], r["tickets"]
    with st.container(border=True, key=f"card-{d['verdict']['tone']}-plan-{d['draw_key']}"):
        pic, info, buy, act = st.columns([.85, 3, 1.7, 1.45], gap="medium", vertical_alignment="center")
        pic.html(picture(d))
        prize = f"{opt.money(d['value'])} prize" if d["value"] else ""
        wins = f"{r['instants']:,.0f} instant prize{'s' * (r['instants'] != 1)} count too" if r["instants"] else ""
        info.html(f'{site_html(d["site"])}<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}'
                  f'<div class="cs-meta">{esc(" · ".join(x for x in (prize, wins) if x))}</div>')
        buy.html(f'<div class="cs-pick">Buy<b>{n:,} ticket{"s" * (n != 1)} for {esc(opt.money(r["cost"]))}</b>{esc(odds(r["prob"]))} on this one</div>')
        act.link_button("Open competition", d["url"], width="stretch", icon=":material/open_in_new:")
        act.button("Swap it", key=f"swap-{d['draw_key']}", width="stretch", icon=":material/swap_horiz:", on_click=leave_out, args=(d["draw_key"],),
                   help="Leaves this one out and picks the next best instead.")


def page_budget() -> None:
    st.title("Spread a budget")
    st.write("Say what you want to spend, and CompScout picks the competitions and how many tickets to buy in each. "
             "Swap any you don't fancy.")
    if empty_state():
        return
    a, b, c, e = st.columns(4)
    budget = a.number_input("Spend (£)", 1.0, 5000.0, float(S["budget"]), step=5.0, key="bb", on_change=remember, args=("budget", "bb"))
    aim = b.selectbox("Aim for", ["Winning something", "Most prize money"])
    floor = c.number_input("Prize worth at least (£)", 5.0, 100_000.0, 50.0, step=25.0, key="bf",
                           help="Instant wins count too, if they are cash or a real prize worth this much. Lower it to bring in more of them.")
    hours = e.number_input("Closing within (hours)", 1, 720, 72, key="bh")
    left, right = st.columns(2)
    spread = left.slider("Spread over at least this many competitions", 1, 15, 3, help="A higher number puts less into each one.")
    live = [d for d in draws() if d["hours_left"] is not None and d["hours_left"] <= hours]
    have = {d["category"] or "Other" for d in live}
    if "bk" in st.session_state:  # a type with nothing closing in time isn't offered
        st.session_state.bk = [x for x in st.session_state.bk if x in have]
    kinds = right.multiselect("Only these prizes", [x for x in CATEGORIES if x in have], placeholder="Anything except site credit", key="bk")
    skipped = st.session_state.get("skip", [])
    room = max(0.0, S["monthly_cap"] - db.spent_this_month())
    if budget > room:
        st.warning(f"This is more than the {opt.money(room)} left in your monthly limit.", icon=":material/warning:")
    pool = [d for d in live if d["draw_key"] not in skipped and ((d["category"] or "Other") in kinds if kinds else d["category"] != "Site credit & tickets")]
    plan = opt.split_budget(pool, budget, "any" if aim == "Winning something" else "value", floor, 1 / spread, S)
    lines = plan["lines"]
    if skipped:
        st.button(f"Bring back the {len(skipped)} you swapped" if len(skipped) > 1 else "Bring back the one you swapped", key="unskip", icon=":material/undo:",
                  on_click=lambda: st.session_state.pop("skip", None))
    if not lines:
        st.info("No draws fit those limits. Try fewer competitions, a longer time or a lower prize.", icon=":material/search_off:")
        return
    many = f"the {len(lines)} competitions below" if len(lines) > 1 else "the competition below"
    st.html(f'<div class="cs-say">If you spend <b>{esc(opt.money(plan["spent"]))}</b> on {many}, your chance of winning something worth '
            f'{esc(opt.money(floor))} or more is <b>{esc(odds(plan["prob"]))}</b>.</div>')
    facts = [("chance of winning something", odds(plan["prob"])), ("with the same money on just one", odds(plan["alone"])),
             ("prize money on average", opt.money(plan["expected"])), ("competitions compared", f"{plan['considered']:,}")]
    kpis(facts if len(lines) > 1 else facts[:1] + facts[2:])
    for r in lines[:12]:
        plan_row(r)
    if len(lines) > 12:
        with st.expander(f"And {len(lines) - 12} more"):
            for r in lines[12:]:
                plan_row(r)
    x, y = st.columns(2)
    with x.popover("I've bought these", icon=":material/check:", width="stretch"):
        st.write(f"Adds {'all ' + str(len(lines)) if len(lines) > 1 else 'it'} to My entries at the tickets and prices shown. You can change them there.")
        if st.button("Add to My entries", type="primary", key="all-in", width="stretch"):
            for r in lines:
                enter(r["draw"], r["tickets"], r["cost"], r["main"] or None)
            saved(f"Saved {len(lines)} entr{'ies' if len(lines) != 1 else 'y'}. You can record the results in My entries.")
    y.download_button("Add the draws to my calendar", calendar([r["draw"] for r in lines]), "compscout-draws.ics", "text/calendar", icon=":material/calendar_add_on:", width="stretch")
    if COFFEE_PAGE and not S["coffee_off"]:
        st.caption(f"CompScout compared {plan['considered']:,} competitions to build this. If it helps, you could [buy me a coffee]({COFFEE_PAGE}).")
    a_year(lines)


def a_year(lines: list[dict[str, Any]]) -> None:
    """What following this plan over and over tends to lead to, shown as 100 people."""
    st.subheader("If 100 people did this all year")
    often = st.segmented_control("How often?", ["Every week", "Every month"], default="Every month", key="often") or "Every month"
    y = opt.year_of(lines, 52 if often == "Every week" else 12)
    ahead, none = round(100 * y["ahead"]), round(100 * y["none"])
    none = min(none, 100 - ahead)
    some = 100 - ahead - none
    dots = "".join(f'<i class="{c}"></i>' * n for c, n in (("d-up", ahead), ("d-some", some), ("d-none", none)))
    st.html(f'<div class="cs-people"><div class="cs-dots" aria-hidden="true">{dots}</div><div>'
            f'<p><i class="d-up"></i><b>{ahead}</b> finish the year ahead</p><p><i class="d-some"></i><b>{some}</b> win something but are still down</p>'
            f'<p><i class="d-none"></i><b>{none}</b> never win a main prize</p></div></div>')
    down = y["median"] < 0
    st.write(f"Each spends {opt.money(y['spend'])} over the year. The person in the middle ends up **{opt.money(abs(y['median']))} {'down' if down else 'up'}**, "
             f"and the luckiest ten are at least **{opt.money(abs(y['top']))} {'down' if y['top'] < 0 else 'up'}**.")
    st.caption("A simulation of 20,000 people entering draws with these same odds, with prizes at the values used in this app and instant prizes at their average.")


# ======================================================================
# Page: Sites
# ======================================================================
def page_sites() -> None:
    sites = {s["id"]: s for s in db.load_sites() if s["enabled"]}
    if "open_site" in st.session_state:
        st.query_params["site"] = st.session_state.pop("open_site")
    chosen = st.query_params.get("site")
    if chosen in sites:
        site_detail(sites[chosen])
        return
    st.title("Sites")
    st.write("These sites state that their draws go ahead on the date shown, however few tickets sell. Pick one to see all its competitions. "
             "A glow means at least one of them stands out on the figures.")
    if empty_state():
        return
    find, by = st.columns([2, 1], vertical_alignment="bottom")
    words = find.text_input("Find a site", placeholder="Name or address").lower().split()
    ranking = by.selectbox("Sort by", ["Most that stand out", "Most competitions", "Closing soonest", "Name"], key="site-sort")
    live, health = draws(), db.health()
    by_site: dict[str, list[dict[str, Any]]] = {}
    for d in live:
        by_site.setdefault(d["site_id"], []).append(d)
    count = {k: (sum(d["verdict"]["tone"] in GLOW for d in v), len(v), min((d["end_at"] for d in v if d["end_at"]), default="9999")) for k, v in by_site.items()}
    none = (0, 0, "9999")
    keys = {"Most that stand out": lambda s: (-count.get(s["id"], none)[0], -count.get(s["id"], none)[1]), "Most competitions": lambda s: -count.get(s["id"], none)[1],
            "Closing soonest": lambda s: count.get(s["id"], none)[2], "Name": lambda s: s["name"].lower()}
    order = sorted((s for s in sites.values() if all(w in f"{s['name']} {s['url']}".lower() for w in words)), key=keys[ranking])
    st.caption(f"{len(order)} of {len(sites)} sites")
    for i in range(0, len(order), 3):
        for col, s in zip(st.columns(3), order[i:i + 3]):
            items, h = by_site.get(s["id"], []), health.get(s["id"], {})
            worth = count.get(s["id"], none)[0]
            tone = "good" if any(d["verdict"]["tone"] == "good" for d in items) else "early" if worth else "none"
            soon = min((d["end_at"] for d in items if d["end_at"]), default=None)
            with col.container(border=True, height="stretch", key=f"spot-{tone}-{s['id']}"):
                st.html(f'{site_html(s["name"])}<div class="cs-meta">{esc(urlparse(s["url"]).netloc.removeprefix("www."))}</div>'
                        f'<div class="cs-nums" style="grid-template-columns:repeat(3,auto)"><div><b>{len(items)}</b>live now</div><div><b>{worth}</b>stand out</div>'
                        f'<div><b>{esc(local(soon, "%a %H:%M") if soon else "none")}</b>next close</div></div>'
                        f'<div class="cs-meta" style="margin-top:.5rem">{esc("Checked " + ago(h.get("last_scan")) if h.get("status") in ("ok", "partial") else HEALTH.get(h.get("status"), ("", "Not checked yet"))[1])}</div>')
                if st.button("See competitions", key=f"open-{s['id']}", width="stretch"):
                    st.query_params["site"] = s["id"]
                    st.rerun()


def site_detail(s: dict[str, Any]) -> None:
    if st.button("All sites", icon=":material/arrow_back:", type="tertiary"):
        st.query_params.clear()
        st.rerun()
    head, action = st.columns([4, 1.3], vertical_alignment="bottom")
    head.title(s["name"])
    busy = monitor().busy("site") or monitor().busy("scan")
    if action.button("Refreshing…" if busy else "Refresh this site", icon=":material/refresh:", disabled=busy, width="stretch"):
        monitor().launch("site", "scraper.py", "--sites", s["id"])
        st.rerun()
    h = db.health().get(s["id"], {})
    items = [d for d in draws() if d["site_id"] == s["id"]]
    fill = db.final_fill().get(s["id"])
    won = entry_lists.summary(db.past_draws(s["id"]))
    facts = [("live competitions", str(len(items))), ("stand out on the figures", str(sum(d["verdict"]["tone"] in ("good", "early") for d in items)))]
    if fill:
        facts.append((f"of tickets usually sold by the close, from {fill['n']} finished draw{'s' * (fill['n'] != 1)}", f"{fill['median']:.0%}"))
    rush = opt.late_rush().get(s["id"])
    if rush:
        facts.append((f"more tickets sold in the last hour, from {rush['n']} finished draw{'s' * (rush['n'] != 1)}", f"{rush['seen']:.0%}"))
    if won:
        facts.append((f"tickets held by a typical winner, from {won['draws']} draws", f"{won['median']:,.0f}"))
    kpis(facts)
    if s.get("list_only"):
        st.info("CompScout reads only this site's public list, because its competition pages and terms turn automated visitors away. "
                "Check the closing time on the site before you buy.", icon=":material/info:")
    kind = {"contract": "Draw guarantee, taken from its terms", "policy": "Draw guarantee, taken from its website",
            "person": "Draw guarantee, confirmed by hand"}.get(s["guarantee"], "Draw guarantee")
    with st.expander(kind):
        st.html(f'<blockquote style="margin:0">{esc(s["evidence"])}</blockquote>')
        st.markdown(f"[Read the source]({s['terms_url']}), last checked {s['verified']}")
    st.caption(f"Last checked {ago(h.get('last_scan'))}. {plain(h.get('message') or '')}")
    if h.get("status") in ("resting", "broken", "error"):
        st.warning(HEALTH[h["status"]][1] + ". The competitions below are from the last good check.", icon=":material/info:")
    totals_wanted(hidden_totals(items))
    if items:
        draw_list(items, f"site-{s['id']}")
    else:
        st.info("No live competitions were found on this site.", icon=":material/inbox:")


def totals_wanted(missing: list[dict[str, Any]]) -> None:
    """One place to type the maximum entries for every draw whose list hides it."""
    if not missing:
        return
    with st.container(border=True, key="totals"):
        st.subheader("Add the maximum entries")
        st.write(f"The site's public list gives the percentage sold but hides the ticket total for these {len(missing)} draws, and its competition pages only let real visitors in. "
                 "Open each one, find its maximum entries and type it here. You only do it once: after that the odds follow the percentage sold.")
        typed: dict[str, int] = {}
        for d in sorted(missing, key=lambda d: d["end_at"] or "9"):
            name, link, box, paste = st.columns([3, 1, 1.5, 1.3], vertical_alignment="center")
            name.html(f'<div class="cs-title">{esc(d["title"])}</div>{when_html(d["end_at"], d["end_precision"])}'
                      f'<div class="cs-meta">{d["pct_sold"]:.0f}% sold · {esc(opt.money(d["price"]))} a ticket</div>')
            link.link_button("Open", d["url"], width="stretch", icon=":material/open_in_new:")
            typed[d["draw_key"]] = int(box.number_input("Maximum entries", 0, 1_000_000_000, 0, step=1000, key=f"tw-{d['draw_key']}", label_visibility="collapsed"))
            with paste.popover("Paste page", width="stretch", icon=":material/content_paste:", key=f"twp-{d['draw_key']}-{saves()}",
                               help="Copying the whole page also brings in its instant prizes."):
                facts_form(d, f"tw-{d['draw_key']}")
        ready = {k: n for k, n in typed.items() if n}
        if st.button(f"Save {len(ready)} number{'s' * (len(ready) != 1)}" if ready else "Save", type="primary", disabled=not ready, icon=":material/save:"):
            for k, n in ready.items():
                db.set_total(k, n)
            touch()
            saved("Saved. The odds for those draws are now worked out below.")


# ======================================================================
# Page: My entries
# ======================================================================
def page_entries() -> None:
    st.title("My entries")
    entries, outcomes = db.ledger(), db.results()
    newest = {d["draw_key"]: d["end_at"] for d in db.rows("SELECT draw_key, end_at FROM draws WHERE end_at IS NOT NULL AND draw_key IN (SELECT draw_key FROM ledger WHERE outcome='pending')")}
    for e in entries:  # a site can move a draw after you've entered, so go by its newest date
        if e["outcome"] == "pending":
            e["draw_at"] = newest.get(e["draw_key"]) or e["draw_at"]
    if not entries:
        st.info("Nothing here yet. Press “I've entered” on any competition you enter. CompScout then checks its result after the draw and tells you who won, how many tickets they seem to have had, "
                "and whether it looks like you.", icon=":material/edit_note:")
    else:
        t = opt.ledger_summary(entries)
        kpis([("spent in total", opt.money(t["spend"]) if t["spend"] else "£0"), ("won back", opt.money(t["winnings"]) if t["winnings"] else "£0"),
              ("overall", ("+" if t["profit"] >= 0 else "−") + opt.money(abs(t["profit"])) if t["profit"] else "£0"),
              ("wins from finished draws", f"{t['wins']} of {t['settled']}"), ("wins chance predicts", f"{t['expected_wins']:.2f}")])
        lucky = opt.luck(entries)
        if lucky:
            if lucky["wins"] > 0 or lucky["fewer"]:
                luck_text = f"luckier than {lucky['fewer']:.0%} of people and unluckier than {lucky['more']:.0%}"
            else:
                luck_text = f"level with {lucky['same']:.0%} of people, and unluckier than {lucky['more']:.0%}"
            st.write(f"**Luck so far:** with these same tickets over {lucky['draws']} finished draws, you have been {luck_text}.")
        now = db.iso(db.utcnow()) or ""
        due = [e for e in entries if e["outcome"] == "pending" and e["draw_at"] and e["draw_at"] <= now]
        waiting = sorted((e for e in entries if e["outcome"] == "pending" and e not in due), key=lambda e: e["draw_at"] or "9")
        done = [e for e in entries if e["outcome"] != "pending"]
        st.caption("Press Check my odds to read a competition again right now. After its draw, CompScout looks up the result. Add your name on each site, or your ticket numbers, and it can tell you if the winner looks like you.")
        looking = [e for e in due if e["draw_key"] and not (outcomes.get(e["draw_key"]) or {}).get("winners")]
        if looking:
            if monitor().busy("results"):
                st.fragment(run_every=2)(progress_of)("results", "Checking results")
            elif st.button("Check these results now", icon=":material/emoji_events:"):
                monitor().launch("results", "winners.py", "--now")
                st.rerun()
        if waiting:
            mine = {e["draw_key"] for e in waiting}
            open_now = [d for d in draws() if d["draw_key"] in mine]
            stale = [d for d in open_now if not just_read(d)]
            with st.container(horizontal=True):
                everything = len(open_now) > 1 and st.button(f"Check my odds on all {len(open_now)}" if stale else "All up to date", type="primary", icon=":material/refresh:", disabled=not stale,
                                                             help="Reads just the competitions you're waiting on. It usually takes under a minute.")
                st.download_button("Add these draws to my calendar", calendar(waiting), "competition-draws.ics", "text/calendar", icon=":material/event:")
            if everything:
                check_odds(stale)
                st.rerun()
        only = len({e["draw_key"] for e in waiting}) == 1  # one competition, so its own button is the main one
        for title, group in (("Drawn: how did it go?", due), ("Waiting for the draw", waiting), ("Finished", done)):
            if group:
                st.subheader(title)
                for e in group[:40]:
                    entry_row(e, outcomes.get(e["draw_key"] or ""), only)
        if len(done) + len(due) >= 2:
            ledger_charts(entries)
        frame = pd.DataFrame(entries).drop(columns=["draw_key", "site_id"])
        st.download_button("Download as a spreadsheet file", frame.to_csv(index=False).encode("utf-8-sig"), "my-entries.csv", "text/csv", icon=":material/download:")
    with st.expander("Add an entry by hand"), st.form("manual", clear_on_submit=True, border=False):
        a, b = st.columns([2, 1])
        title = a.text_input("Competition")
        cat = b.selectbox("Category", CATEGORIES, format_func=lambda c: f"{ICONS[c]} {c}")
        c1, c2, c3, c4 = st.columns(4)
        n = c1.number_input("Tickets", 1, 1_000_000, 1)
        spend = c2.number_input("Total paid (£)", 0.0, 100_000.0, 0.0, step=0.5)
        prize = c3.number_input("Prize value (£)", 0.0, 10_000_000.0, 0.0, step=50.0)
        one = c4.number_input("Chance per ticket: 1 in", 0, 100_000_000, 0, help="Leave at 0 if you don't know.")
        when = st.date_input("Draw date", db.utcnow().astimezone(UK).date())
        if st.form_submit_button("Add entry", type="primary"):
            if title.strip():
                at = datetime(when.year, when.month, when.day, 23, 59, tzinfo=UK)
                db.log_purchase({"title": title.strip(), "category": cat, "method": "paid" if spend else "free", "tickets": int(n), "spend": spend,
                                 "prize_value": prize or None, "win_prob": min(1.0, n / one) if one else None, "draw_at": db.iso(at)})
                st.rerun()
            else:
                st.error("Give the competition a name first.")


def odds_on(d: dict[str, Any]) -> dict[str, Any] | None:
    """The chance that everything the person has bought in this draw gives them."""
    bought = [(e["ts"], e["tickets"]) for e in db.ledger() if e["draw_key"] == d["draw_key"]]
    return opt.entry_odds(bought, d, db.snapshots_for([d["draw_key"]])[d["draw_key"]])


def just_read(d: dict[str, Any]) -> bool:
    """Read in the last three minutes, or tried in the last two."""
    seen, tried = db.parse_iso(d["sold_at"]), db.parse_iso(st.session_state.get("asked", {}).get(d["draw_key"], {}).get("at"))
    now = db.utcnow()
    return bool(seen and now - seen < timedelta(minutes=3) or tried and now - tried < timedelta(minutes=2))


def check_odds(items: list[dict[str, Any]]) -> None:
    """Read just these competitions again, keeping the old figures so the change can be shown."""
    asked = st.session_state.setdefault("asked", {})
    for d in items:
        asked[d["draw_key"]] = {"at": db.iso(db.utcnow()), "sold": d["sold"], "now": (odds_on(d) or {}).get("now")}
    listed = {s["id"] for s in db.load_sites() if s.get("list_only")}
    pages, lists = [d["draw_key"] for d in items if d["site_id"] not in listed], sorted({d["site_id"] for d in items} & listed)
    bar, until = st.progress(0.0, "Reading the latest ticket sales…"), time.time() + 100 + 15 * len(items)
    for kind, flag, what in (("sniper", "--draws", pages), ("site", "--sites", lists)):
        if not what:
            continue
        while not monitor().launch(kind, "scraper.py", flag, ",".join(what)) and time.time() < until:
            time.sleep(0.5)  # another check of this kind is just finishing
        while monitor().busy(kind) and time.time() < until:
            job = db.current_job(kind) or {}
            if (job.get("total") or 0) > 1:
                bar.progress(min(1.0, (job["done"] or 0) / job["total"]), f"Reading the latest ticket sales: {job['done'] or 0} of {job['total']} sites done")
            time.sleep(0.5)
    touch()


def my_odds_html(d: dict[str, Any]) -> str:
    """Where the person's own tickets stand in a draw that is still open, and what the last check changed."""
    if d["draw_type"] in ("instant_only", "reward"):
        return ""
    if d["suspect"]:
        return '<div class="cs-meta">The ticket figures on this one don\'t add up, so check its page for the odds.</div>'
    o, about = odds_on(d), "About " if d["sold_is_estimate"] else ""
    out = []
    if o:
        whose = f"with all {o['tickets']:,} of your tickets, " if o["tickets"] > 1 and sum(e["draw_key"] == d["draw_key"] for e in db.ledger()) > 1 else ""
        out.append(f'<div class="cs-mine">{both(odds(o["now"]))} <span>{whose}{"for the main prize " if d["inst"] else ""}if it was drawn now</span></div>')
        then, close = odds(o["then"]) if o["then"] else "", odds(o["close"]) if o["close"] else ""
        lines = ["The same as when you entered." if then == odds(o["now"]) else f"It was {then} when you entered." if then else "",
                 f"Likely nearer {close} by the close." if close and close != odds(o["now"]) else ""]
        out.append(f'<div class="cs-meta">{esc(" ".join(x for x in lines if x))}</div>')
    if d["sold"] is not None and d["total"]:
        out.append(f'<div class="cs-meta">{about}{d["sold"]:,} of {d["total"]:,} tickets sold, read {esc(ago(d["sold_at"] or d["detail_at"] or d["last_seen"]))}.</div>')
    if not o:
        out.insert(0, '<div class="cs-meta">' + ("The site hasn't counted your tickets yet, so your odds aren't known." if d["sold"] is not None and d["total"] else "This site doesn't show how many tickets have sold, so your odds can't be worked out.") + "</div>")
    asked = st.session_state.get("asked", {}).get(d["draw_key"])
    if asked and db.utcnow() - db.parse_iso(asked["at"]) < timedelta(minutes=10):
        when = f"Checked {ago(d['sold_at'])}: "
        rest = db.parse_iso(db.health().get(d["site_id"], {}).get("cooldown_until"))
        if (d["sold_at"] or "") < asked["at"]:
            news = f"This site has asked for a break until {rest.astimezone(UK):%H:%M}, so these are the figures from before." if rest and rest > db.utcnow() else \
                "The site didn't give a new count just now, so these are the figures from before."
        elif asked["sold"] is None or not o or not asked["now"]:
            news = when + "these are the latest figures."
        elif d["sold"] < asked["sold"]:
            news = when + f"the site now gives an exact count, which puts your odds at {odds(o['now'])}."
        elif d["sold"] == asked["sold"]:
            news = when + "nothing more has sold, so your odds are the same."
        else:
            more = d["sold"] - asked["sold"]
            begin = when + f"{more:,} more ticket{'s have' if more != 1 else ' has'} sold"
            news = begin + (f", but your odds are still {odds(o['now'])}." if odds(asked["now"]) == odds(o["now"]) else f", so your odds went from {odds(asked['now'])} to {odds(o['now'])}.")
        out.append(f'<div class="cs-news">{esc(news)}</div>')
    return "".join(out)


def last_odds(e: dict[str, Any], source: dict[str, Any] | None) -> str:
    """The chance to show beside an entry that can no longer change: the final sales if they're known, or what was expected."""
    o = odds_on(source) if source else None
    if o:
        return f"{odds(o['now'])} at the last check"
    return (f"expected {odds(e['win_prob'])}" if e["draw_key"] else f"{odds(e['win_prob'])} chance") if e["win_prob"] else ""


def outcome_html(e: dict[str, Any], found: dict[str, Any] | None, site: dict[str, Any] | None) -> str:
    """Who won this one, or how the search for its result is going."""
    if found and found["winners"]:
        lines = [f'<div class="cs-result">🏆 {esc(winners.sentence(w))}</div>' for w in found["winners"][:3]]
        if len(found["winners"]) > 3:
            lines.append(f'<div class="cs-meta">and {len(found["winners"]) - 3:,} more winners</div>')
        me = next((w for w in found["winners"] if w["me"]), None)
        if me and e["outcome"] == "pending":
            why = f"ticket {me['ticket']:,} is one of yours" if me["me"] == "ticket" else "the winner has your name"
            lines.insert(0, f'<div class="cs-badge badge-good">🎉 This looks like you: {esc(why)}. Check with the site, then record it.</div>')
        return "".join(lines)
    drawn = db.parse_iso(e["draw_at"])
    if e["outcome"] != "pending" or not e["draw_key"] or not drawn or drawn > db.utcnow():
        return ""
    if db.utcnow() - drawn > timedelta(days=14):
        return '<div class="cs-meta">No result could be found. Check the site.</div>'
    looked = f"last looked {ago(found['checked_at'])}" if found else "CompScout looks for it soon after the draw"
    hint = "" if site and site.get("results_url") or not found or found["tries"] < 4 else " This site may not list its winners."
    return f'<div class="cs-meta">🏁 Result not published yet, {esc(looked)}.{hint}</div>'


@st.fragment
def entry_row(e: dict[str, Any], found: dict[str, Any] | None = None, only: bool = False) -> None:
    source = db.rows("SELECT * FROM draws WHERE draw_key=?", (e["draw_key"],)) if e["draw_key"] else []
    site = next((s for s in db.load_sites() if s["id"] == e["site_id"]), None)
    live = next((d for d in draws() if d["draw_key"] == e["draw_key"]), None) if e["outcome"] == "pending" and e["draw_key"] else None
    with st.container(border=True):
        pic, info, act = st.columns([0.6, 3.4, 1.3], gap="medium", vertical_alignment="center")
        pic.html(picture(source[0] if source else {"category": e["category"]}))
        paid = "free entry" if e["method"] != "paid" else f"{opt.money(e['spend'])} spent" if e["spend"] else "nothing spent"
        chance = "" if live else last_odds(e, source[0] if source else None)
        chance = f" · {chance}" if chance else ""
        ends = db.parse_iso(e["draw_at"])
        shut = bool(source and source[0]["status"] == "closed" and e["outcome"] == "pending" and ends and ends > db.utcnow())
        result = {"won": f"Won {opt.money(e['winnings'])}", "lost": "No win"}.get(e["outcome"], "")
        if e["winnings"] and e["outcome"] != "won":
            result = f"Instant win of {opt.money(e['winnings'])}" + (", no main prize" if e["outcome"] == "lost" else "")
        tone = "good" if e["winnings"] else "bad"
        dated = source[0] if source and source[0]["end_at"] else {"end_at": e["draw_at"], "end_precision": "exact" if e["draw_key"] else "day"}
        info.html(f'<div class="cs-title">{esc(e["title"])}</div>{when_html(dated["end_at"], dated["end_precision"])}<div class="cs-meta">{esc((site["name"] + " · ") if site else "")}'
                  f'{e["tickets"]:,} ticket{"s" * (e["tickets"] != 1)} · {esc(paid)}{esc(chance)}</div>'
                  + (f'<div class="cs-meta">🎫 {esc(e["notes"])}</div>' if e["notes"] else "")
                  + (f'<div class="cs-verdict tone-{tone}">{esc(result)}</div>' if result else "") + (my_odds_html(live) if live else '<div class="cs-meta">Tickets are no longer on sale, so your odds won\'t change now.</div>' if shut else "") + outcome_html(e, found, site))
        with act:
            if live and live["draw_type"] not in ("instant_only", "reward"):
                fresh = just_read(live)
                if st.button("Up to date" if fresh else "Check my odds", key=f"od-{e['id']}", width="stretch", type="primary" if only and not fresh else "secondary", icon=":material/refresh:", disabled=fresh,
                             help="Reads this one competition again, usually in about ten seconds, and shows whether your odds have moved."):
                    check_odds([live])
                    st.rerun(scope="fragment")
            if live and live["has_list"] and st.button("Who else is in?", key=f"we-{e['id']}", width="stretch", icon=":material/groups:"):
                who_else(live)
            if e["outcome"] == "pending" and found and found["winners"] and not any(w["me"] for w in found["winners"]):
                if st.button("It wasn't me", key=f"no-{e['id']}", width="stretch", icon=":material/close:", help="Records this one as no win."):
                    for x in db.ledger():
                        if x["draw_key"] == e["draw_key"] and x["outcome"] == "pending":
                            db.update_ledger(x["id"], outcome="lost")
                    saved("Recorded as no win.")
            if site and site.get("results_url") and e["outcome"] == "pending":
                st.link_button("Check results", site["results_url"], width="stretch", icon=":material/open_in_new:")
            with st.popover("Record result" if e["outcome"] == "pending" else "Change", width="stretch", key=f"res-{e['id']}-{saves()}"):
                k = e["id"]
                pick = st.radio("What happened?", ["I won", "No win", "Instant win, main draw still to come", "Not drawn yet"], key=f"r-{k}",
                                index={"won": 0, "lost": 1}.get(e["outcome"], 0))
                worth = 0.0
                if pick != "Not drawn yet":
                    worth = st.number_input("Prize value won (£)" if pick == "I won" else "Instant wins, if any (£)", 0.0, 10_000_000.0,
                                            float(e["winnings"] or (e["prize_value"] or 0 if pick == "I won" else 0)), step=5.0, key=f"rv-{k}-{pick}")
                note = st.text_input("Your ticket numbers", e["notes"] or "", key=f"rn-{k}")
                a, b = st.columns(2)
                if a.button("Save", type="primary", key=f"rs-{k}", width="stretch"):
                    db.update_ledger(k, outcome={"I won": "won", "No win": "lost"}.get(pick, "pending"), winnings=worth, notes=note.strip())
                    if worth and worth > (e["winnings"] or 0) and pick != "Not drawn yet" and not S["coffee_off"]:
                        st.session_state.coffee = "win"
                        save(coffee_day=datetime.now().strftime("%Y-%m-%d"), coffee_next="")  # this one takes the place of the later reminder
                    saved("Result saved.")
                if b.button("Remove", key=f"rd-{k}", width="stretch", help="Deletes this entry from your history."):
                    db.delete_ledger(k)
                    saved("Entry removed.")


def ledger_charts(entries: list[dict[str, Any]]) -> None:
    c = ink()
    done = sorted((e for e in entries if e["outcome"] in ("won", "lost") and e["draw_at"]), key=lambda e: e["draw_at"])
    if len(done) >= 2:
        st.subheader("Wins against what chance predicts")
        x = [db.parse_iso(e["draw_at"]).astimezone(UK) for e in done]
        actual = pd.Series([e["outcome"] == "won" for e in done]).cumsum()
        chance = pd.Series([e["win_prob"] or 0 for e in done]).cumsum()
        fig = go.Figure([go.Scatter(x=x, y=actual, name="Actual wins", line=dict(color=c["blue"], width=2, shape="hv"), mode="lines"),
                         go.Scatter(x=x, y=chance, name="Predicted by chance", line=dict(color=c["orange"], width=2), mode="lines")])
        fig.update_yaxes(title="Total wins", rangemode="tozero")
        chart(base_layout(fig, 300, hovermode="x unified"), "wins")
    money_rows = sorted(entries, key=lambda e: e["ts"])
    st.subheader("Running total")
    net = pd.Series([(e["winnings"] or 0) - e["spend"] for e in money_rows]).cumsum()
    fig = go.Figure(go.Scatter(x=[db.parse_iso(e["ts"]).astimezone(UK) for e in money_rows], y=net, mode="lines+markers", marker=dict(size=8),
                               line=dict(color=c["blue"], width=2), hovertemplate="%{x|%d %b %Y}<br>£%{y:,.2f}<extra></extra>"))
    fig.add_hline(y=0, line=dict(color=c["soft"], width=1.5, dash="dash"), annotation_text="Break even £0", annotation_font_color=c["soft"])
    fig.update_yaxes(title="Won minus spent", tickprefix="£")
    first, last = (db.parse_iso(e["ts"]).astimezone(UK) for e in (money_rows[0], money_rows[-1]))
    if last - first < timedelta(days=3):  # keep whole days on the axis while the history is short
        fig.update_xaxes(range=[first - timedelta(days=1), last + timedelta(days=1)], dtick=86_400_000, tickformat="%d %b")
    chart(base_layout(fig, 280), "net")


# ======================================================================
# Page: Analytics
# ======================================================================
def dot_clicked(widget: str) -> None:
    """Remembers the competition behind the dot, then clears the chart so that the same dot can be clicked again."""
    points = st.session_state[widget].selection.points
    if points:
        st.session_state.dot = points[0]["customdata"][5]
        st.session_state.dots = st.session_state.get("dots", 0) + 1


def page_analytics() -> None:
    st.title("Analytics")
    if empty_state():
        return
    live, c = draws(), ink()
    priced = [d for d in live if d["scorable"] and d["price"] and d["final_prob"]]

    st.subheader("Ticket price against chance of winning")
    st.caption("Higher is better odds, further left is cheaper. Both scales are compressed so small and large draws fit together. Click a dot to see its chances and open the competition.")
    groups = [("Other draws", c["gray"], [d for d in priced if d["verdict"]["tone"] not in ("good", "early") and not d["watched"]], 8),
              ("Stands out", c["blue"], [d for d in priced if d["verdict"]["tone"] in ("good", "early") and not d["watched"]], 11),
              ("On your watchlist", c["orange"], [d for d in priced if d["watched"]], 11)]
    fig = go.Figure()
    for name, colour, group, size in groups:
        if group:
            fig.add_scatter(x=[d["price"] for d in group], y=[1 / d["final_prob"] for d in group], mode="markers", name=name,
                            marker=dict(color=colour, size=size, line=dict(color=c["bg"], width=2)),
                            customdata=[[esc(d["title"][:60]), esc(d["site"]), opt.money(d["price"]), opt.one_in(d["final_prob"]), opt.money(d["value"]), d["draw_key"]] for d in group],
                            hovertemplate="<b>%{customdata[0]}</b><br>%{customdata[1]}<br>%{customdata[2]} a ticket<br>%{customdata[3]} at the close<br>Prize %{customdata[4]}<br><i>Click to open</i><extra></extra>")
    prices = [p for p in (0.01, 0.05, 0.2, 1, 5, 20) if any(d["price"] >= p / 3 for d in priced)]
    odds = [10, 100, 1000, 10_000, 100_000, 1_000_000]
    fig.update_xaxes(type="log", title="Ticket price", tickvals=prices, ticktext=[opt.money(p) for p in prices])
    fig.update_yaxes(type="log", autorange="reversed", title="Chance per ticket at the close", tickvals=odds, ticktext=[f"1 in {o:,}" for o in odds])
    widget = f"scatter-{st.session_state.get('dots', 0)}"
    st.plotly_chart(base_layout(fig, 460, dragmode=False), width="stretch", key=widget, theme=None, config={"displayModeBar": False}, on_select=partial(dot_clicked, widget), selection_mode="points")
    clicked = st.session_state.pop("dot", None)
    found = next((d for d in live if d["draw_key"] == clicked), None) if clicked else None
    if found:
        calculator(found)
    with st.expander("See this as a table"):
        st.dataframe(pd.DataFrame([{"Competition": d["title"], "Site": d["site"], "Ticket": d["price"], "1 in": round(1 / d["final_prob"]), "Prize": d["value"],
                                    "Return per £1": d["ev_ratio"], "Link": d["url"]} for d in sorted(priced, key=lambda d: -(d["ev_ratio"] or 0))]), hide_index=True, width="stretch",
                     column_config={"Ticket": st.column_config.NumberColumn(format="£%.2f"), "Prize": st.column_config.NumberColumn(format="£%.0f"),
                                    "Return per £1": st.column_config.NumberColumn(format="£%.2f"), "Link": st.column_config.LinkColumn(display_text="Open")})

    st.subheader("Where the value is")
    st.caption("Typical (median) return per £1 in each category, counting only draws with a known prize value. The best 15 are shown.")
    cats = {k: [d["ev_ratio"] for d in priced if d["category"] == k and d["value"]] for k in CATEGORIES}
    ranked = sorted(((k, statistics.median(v), len(v)) for k, v in cats.items() if len(v) >= 3), key=lambda r: r[1])[-15:]
    if ranked:
        fig = go.Figure(go.Bar(y=[f"{r[0]} ({r[2]} draws)" for r in ranked], x=[r[1] for r in ranked], orientation="h", width=0.5, marker=dict(color=c["blue"], cornerradius=4),
                               text=[opt.money(r[1]) for r in ranked], textposition="outside", textfont_color=c["text"], cliponaxis=False,
                               hovertemplate="%{y}: %{text}<extra></extra>"))
        fig.add_vline(x=1, line=dict(color=c["soft"], width=1.5, dash="dash"), annotation_text="Fair value £1.00", annotation_font_color=c["soft"])
        fig.update_xaxes(range=[0, max(1.25, ranked[-1][1] * 1.35)], tickprefix="£", tickformat=".2f")
        chart(base_layout(fig, 90 + 42 * len(ranked)).update_yaxes(showgrid=False), "cats")

    st.subheader("How fast draws are selling")
    snaps = db.snapshots_for([d["draw_key"] for d in priced])
    ready = [d for d in priced if len(snaps[d["draw_key"]]) >= 3]
    if ready:
        ready.sort(key=lambda d: (not d["watched"], not d["entered"], d["end_at"] or "9"))
        labels = {f"{d['title'][:70]} ({d['site']})": d for d in ready}
        picked = st.multiselect("Draws to compare", list(labels), default=list(labels)[:3], max_selections=4)
        fig = go.Figure()
        for i, name in enumerate(picked):
            d, colour = labels[name], (["#338ced", "#e76624", "#00a888", "#d28e05"] if dark() else ["#257de0", "#f47230", "#00b894", "#f2a600"])[i]
            pts = [p for p in snaps[d["draw_key"]] if p["total"]]
            fig.add_scatter(x=[db.parse_iso(p["ts"]).astimezone(UK) for p in pts], y=[100 * p["sold"] / p["total"] for p in pts], name=esc(d["title"][:38]),
                            mode="lines+markers", line=dict(color=colour, width=2), marker=dict(size=8, line=dict(color=c["bg"], width=2)),
                            hovertemplate="%{y:.1f}% sold<extra>%{fullData.name}</extra>")
        fig.update_yaxes(title="Tickets sold", ticksuffix="%", rangemode="tozero")
        chart(base_layout(fig, 360, hovermode="x unified"), "curves")
    else:
        st.info("Sales curves need three checks of the same draw. Leave Live Monitor on and they will build up.", icon=":material/show_chart:")

    st.subheader("Which sites leave tickets unsold")
    st.caption("How full each site's finished draws were. Emptier draws mean better odds for everyone who entered.")
    names, fills = {s["id"]: s["name"] for s in db.load_sites()}, db.final_fill()
    ranked2 = sorted(((names.get(k, k), v) for k, v in fills.items() if v["n"] >= 3), key=lambda r: -r[1]["median"])
    if ranked2:
        fig = go.Figure(go.Bar(y=[f"{r[0]} ({r[1]['n']} draws)" for r in ranked2], x=[100 * r[1]["median"] for r in ranked2], orientation="h", width=0.5,
                               marker=dict(color=c["blue"], cornerradius=4), text=[f"{r[1]['median']:.0%}" for r in ranked2],
                               textposition="outside", textfont_color=c["text"], cliponaxis=False, hovertemplate="%{y}: %{text}<extra></extra>"))
        fig.update_xaxes(title="Tickets sold by the close", range=[0, 110], tickvals=[0, 25, 50, 75, 100], ticksuffix="%")
        chart(base_layout(fig, 100 + 42 * len(ranked2)).update_yaxes(showgrid=False), "fill")
    else:
        st.info("This fills in once a few draws have finished.", icon=":material/hourglass_top:")

    st.subheader("What past winners held")
    past = db.past_draws()
    won = entry_lists.summary(past)
    left, right = st.columns([3, 1.2], vertical_alignment="center")
    if right.button("Read more past draws", disabled=monitor().busy("lists"), icon=":material/history:", width="stretch"):
        monitor().launch("lists", "entry_lists.py", "--max", "15")
        st.rerun()
    if monitor().busy("lists"):
        progress_of("lists", "Reading past draws")
    if not won:
        left.info("Past entry lists are read once a day. The first batch follows the first full scan.", icon=":material/history:")
        return
    left.write(f"From {won['draws']} finished draws with a published entry list, the typical winner held **{won['median']:,.0f} tickets**. "
               f"The average entrant held {won['average_holding']:.1f}.")
    rows = [r for r in won["table"] if r["expected"] > 0.05 or r["wins"]]
    fig = go.Figure([go.Bar(x=[r["label"] for r in rows], y=[r["wins"] for r in rows], name="Actual winners", marker=dict(color=c["blue"], cornerradius=4)),
                     go.Bar(x=[r["label"] for r in rows], y=[r["expected"] for r in rows], name="Expected if every ticket is equal", marker=dict(color=c["orange"], cornerradius=4))])
    fig.update_traces(hovertemplate="%{y:.1f}<extra>%{fullData.name}</extra>")
    fig.update_xaxes(title="Tickets held by the winner")
    fig.update_yaxes(title="Draws")
    chart(base_layout(fig, 340, barmode="group", bargroupgap=0.08), "winners")
    if abs(won["z"]) < 2:
        st.write("The two match closely, so there is no lucky number of tickets. Someone with ten tickets wins ten times as often as someone with one, "
                 "and pays ten times as much. What improves your odds is picking draws with fewer tickets sold.")
    else:
        st.write(f"Winners held {'more' if won['z'] > 0 else 'fewer'} tickets than chance predicts. That can happen with few draws, so check again as more are read.")
    st.caption("Names on entry lists are used only to count tickets per person and are never saved. Some sites shorten names, so different people can be counted as one.")
    with st.expander("See the finished draws"):
        st.dataframe(pd.DataFrame([{"Competition": p["title"], "Site": names.get(p["site_id"], p["site_id"]), "Drawn": db.parse_iso(p["drawn_at"]), "Sold": p["sold"],
                                    "Available": p["total"], "Entrants": p["entrants"], "Winner held": p["winner_tickets"], "Most held": p["largest"], "Source": p["ref"]}
                                   for p in past]), hide_index=True, width="stretch",
                     column_config={"Drawn": st.column_config.DateColumn(format="D MMM YYYY"), "Source": st.column_config.LinkColumn(display_text="Open")})


# ======================================================================
# Page: Manage sites
# ======================================================================
HEALTH = {"ok": ("🟢", "Working"), "partial": ("🟡", "Some draws are missing details"), "broken": ("🔴", "No competitions could be read"),
          "resting": ("⏸️", "Resting, because the site asked automated visitors to wait"), "error": ("🔴", "The last check failed"), None: ("⚪", "Not checked yet")}
LEVELS = {"contract": "Guaranteed in its terms", "policy": "Guaranteed on its website",
          "person": "Guaranteed, confirmed by hand", "weak": "No clear guarantee", "rejected": "Excluded", "unchecked": "Not checked"}


def page_manage() -> None:
    st.title("Manage sites")
    sites, health = db.load_sites(), db.health()

    st.subheader("Find new sites")
    st.write("Searches public directories and the web for UK competition sites, then reads each one's terms for a promise that draws are never extended.")
    a, b = st.columns([1, 2], vertical_alignment="bottom")
    busy = monitor().busy("discovery")
    if a.button("Searching…" if busy else "Search for new sites", type="primary", disabled=busy, icon=":material/travel_explore:", width="stretch"):
        monitor().launch("discovery", "discovery.py", "--find", "--limit", "15")
        st.rerun()
    with b.form("check", border=False):
        x, y = st.columns([2.4, 1], vertical_alignment="bottom")
        address = x.text_input("Or check a site you know", placeholder="example.co.uk")
        if y.form_submit_button("Check it", width="stretch", disabled=busy):
            domain = re.sub(r"^https?://", "", address.strip().lower()).split("/")[0]
            if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain):
                monitor().launch("discovery", "discovery.py", "--check", domain)
                st.rerun()
            else:
                st.error("Enter a web address such as example.co.uk.")
    if busy:
        progress_of("discovery", "Reading site terms")
    found = [c for c in db.candidates() if c["status"] not in ("added", "hidden")]
    good = [c for c in found if c["level"] in ("contract", "policy")]
    for c in good:
        with st.container(border=True):
            x, y = st.columns([4, 1.2], vertical_alignment="center")
            x.html(f'<div class="cs-title">{esc(c["name"])}</div><div class="cs-meta">{esc(c["domain"])} · {esc(LEVELS[c["level"]])} · trust score {c["score"]} of 100</div>'
                   f'<blockquote style="margin:.4rem 0">{esc(c["evidence"])}</blockquote>'
                   f'<div class="cs-meta">{esc(". ".join(s for s in c["signals"] if not s.startswith("pattern:")))}</div>')
            with y:
                if st.button("Add this site", key=f"add-{c['domain']}", type="primary", width="stretch"):
                    site_id = discovery.add_site(c)
                    monitor().launch("site", "scraper.py", "--sites", site_id)
                    st.session_state.toast = "Site added. Its first check has started."
                    st.rerun()
                if st.button("Hide", key=f"hide-{c['domain']}", width="stretch"):
                    db.set_candidate_status(c["domain"], "hidden")
                    st.rerun()
                if c["evidence_url"]:
                    st.link_button("See terms", c["evidence_url"], width="stretch")
    if good:
        st.caption("The trust score counts public signals such as a company number, a free entry route and published winners. It doesn't prove a site is honest, "
                   "so look it up before paying.")
    rest = [c for c in found if c not in good]
    if rest:
        with st.expander(f"{len(rest)} checked but not suitable"):
            st.dataframe(pd.DataFrame([{"Site": c["domain"], "Result": LEVELS.get(c["level"], c["level"]), "Why": (c["signals"] or [""])[0], "What it says": c["evidence"]} for c in rest]),
                         hide_index=True, width="stretch")

    st.subheader("Your sites")
    st.caption("Only sites with a stated draw guarantee can be switched on.")
    for s in sorted(sites, key=lambda s: (not s["enabled"], s["name"].lower())):
        h, allowed = health.get(s["id"], {}), s["guarantee"] in ("contract", "policy", "person")
        icon, text = HEALTH.get(h.get("status"), HEALTH[None]) if s["enabled"] else ("", LEVELS[s["guarantee"]] if not allowed else "Switched off")
        with st.container(border=True):
            x, y, z = st.columns([2.2, 3.6, 1.3], vertical_alignment="center")
            x.markdown(f"**{plain(s['name'])}**")
            detail = f"{icon} {text}." + (f" {plain(h.get('message') or '')}. Checked {ago(h.get('last_scan'))}." if s["enabled"] and h else f" It says: “{plain(s['evidence'])}”")
            y.caption(detail)
            on = z.toggle("Scan", s["enabled"], key=f"t-{s['id']}", disabled=not allowed)
            if on != s["enabled"]:
                db.set_site_enabled(s["id"], on)
                touch()
                st.rerun()
            if s["enabled"] and h.get("snapshot_file") and h.get("status") != "ok":
                diagnostic(s, h)

    moved = db.date_changes()
    st.subheader("Extension watchdog")
    if moved:
        st.write("These draws moved to a later date after first being listed. Each was seen on three checks in a row, so a misread date doesn't count. A site that does this often may not be keeping its promise.")
        st.dataframe(pd.DataFrame([{"Noticed": local(m["ts"]), "Site": next((s["name"] for s in sites if s["id"] == m["site_id"]), m["site_id"]), "Competition": m["title"],
                                    "First date": local(m["old_end"]), "New date": local(m["new_end"])} for m in moved]), hide_index=True, width="stretch")
    else:
        st.write("No draw has moved its date since you started.")


def diagnostic(s: dict[str, Any], h: dict[str, Any]) -> None:
    path = db.ERROR_DIR / os.path.basename(h["snapshot_file"])
    with st.expander("Diagnostic snapshot"):
        if not path.exists():
            st.write("The saved snapshot has been cleaned up. A new one is made if the problem happens again.")
            return
        st.write("Press the copy button at the top right of the box, then paste it into a chat with an assistant to get the scraper repaired.")
        st.code(path.read_text(encoding="utf-8", errors="replace")[:24_000], language=None, height=260)


# ======================================================================
# Page: Settings
# ======================================================================
def page_settings() -> None:
    st.title("Settings")
    with st.form("settings"):
        st.subheader("Spending")
        a, b, c = st.columns(3)
        new = {
            "monthly_cap": a.number_input("Monthly limit (£)", 0.0, 10_000.0, float(S["monthly_cap"]), step=5.0, help="Suggestions stop when you reach this."),
            "per_comp": b.number_input("Most to spend on one competition (£)", 0.0, 1000.0, float(S["per_comp"]), step=1.0, help="Sets the ticket count shown beside each competition that stands out."),
            "bankroll": c.number_input("Total pot for competitions (£)", 1.0, 100_000.0, float(S["bankroll"]), step=10.0, help="Used only for the strict bankroll figure under More detail."),
        }
        st.subheader("What counts as a hot deal")
        a, b, c = st.columns(3)
        new |= {
            "gem_max_price": a.number_input("Most per ticket (£)", 0.01, 500.0, float(S["gem_max_price"]), step=0.5),
            "gem_max_odds": b.number_input("Chance per ticket, at least 1 in…", 2, 1_000_000, int(S["gem_max_odds"])),
            "gem_min_prize": c.number_input("Prize worth at least (£)", 0.0, 1_000_000.0, float(S["gem_min_prize"]), step=10.0),
        }
        st.subheader("How prizes are valued")
        a, b = st.columns(2)
        new["resale_factor"] = a.slider("Items with no cash alternative, % of stated value", 10, 100, int(100 * S["resale_factor"]), 5) / 100
        new["credit_factor"] = b.slider("Site credit, % of face value", 0, 100, int(100 * S["credit_factor"]), 5) / 100
        st.subheader("Checking")
        a, b, c = st.columns(3)
        new |= {
            "scan_minutes": a.number_input("Full check every (minutes)", 10, 240, int(S["scan_minutes"]), help="Checking too often can get you blocked by sites."),
            "sniper_minutes": b.number_input("Draws you're in or watching, in their last hour, every (minutes)", 2, 30, int(S["sniper_minutes"])),
            "detail_pages_per_site": c.number_input("Competition pages opened per site, per check", 0, 25, int(S["detail_pages_per_site"])),
        }
        st.subheader("Postage")
        a, b, c = st.columns(3)
        new |= {
            "stamp_first": a.number_input("1st class stamp (£)", 0.0, 10.0, float(S["stamp_first"]), step=0.05),
            "stamp_second": b.number_input("2nd class stamp (£)", 0.0, 10.0, float(S["stamp_second"]), step=0.05),
            "stationery": c.number_input("Card or envelope (£)", 0.0, 5.0, float(S["stationery"]), step=0.01),
        }
        st.subheader("Your name on the sites")
        st.caption("Used only on this computer, to find you on entry lists and spot it if you win. Give it as the sites show it, such as Sam T.")
        known = {s["id"]: s["name"] for s in db.load_sites()}
        named = [("", "Your usual name")] + [(k, known[k]) for k in S["my_names"] if k in known]
        cells = st.columns(3)
        called = {k: cells[i % 3].text_input(label, S["my_names"].get(k, ""), key=f"mn-{k}").strip() for i, (k, label) in enumerate(named)}
        if st.form_submit_button("Save settings", type="primary"):
            new["my_names"] = {k: v for k, v in called.items() if v}
            save(**new)
            st.session_state.toast = "Settings saved."
            st.rerun()
    if st.button("Play the alert sound", icon=":material/volume_up:"):
        st.audio(chime(), format="audio/wav", autoplay=True)
    opening()
    data_folder()
    about()


def page_help() -> None:
    """The guide that comes with the app, which is also the one shown on GitHub."""
    try:
        first, *parts = (db.APP_DIR / "GUIDE.md").read_text(encoding="utf-8").split("\n## ")
    except OSError:
        st.title("How to use CompScout")
        st.link_button("Read the guide on GitHub", f"{HOME_PAGE}/blob/main/GUIDE.md", icon=":material/open_in_new:")
        return
    title, _, intro = first.partition("\n")
    st.title(title.lstrip("# "))
    st.markdown(intro)
    for i, part in enumerate(parts):
        heading, _, text = part.partition("\n")
        with st.expander(heading.strip(), expanded=i == 0):
            st.markdown(text.replace("$", "\\$"))
    st.link_button("Report a bug or suggest an idea", f"{HOME_PAGE}/issues/new", icon=":material/feedback:", help="Opens GitHub, where you need a free account. What you write there is public.")


def about() -> None:
    st.subheader("About CompScout")
    st.write("CompScout is free and fully independent. It isn't advertising, no competition site pays for it or has any say in it, "
             "and none of its links earn anything. Sites are included only because they say their draws go ahead however many tickets sell.")
    with st.container(horizontal=True):
        st.link_button("CompScout on GitHub", HOME_PAGE, icon=":material/open_in_new:")
        st.link_button("Report a bug or suggest an idea", f"{HOME_PAGE}/issues/new", icon=":material/feedback:",
                       help="Opens GitHub, where you need a free account. What you write there is public.")
        coffee()
    if S["coffee_off"]:
        st.caption("Thank you for the coffee! The reminders are off.")
    elif COFFEE_PAGE:
        thanks_code("about")


def thanks_code(where: str) -> bool:
    """The box for the code supporters are given. True once it has been accepted."""
    with st.form(f"thanks-{where}", border=False):
        a, b = st.columns([3, 1], vertical_alignment="bottom")
        typed = a.text_input("Bought me a coffee? Type your thank-you code to stop the reminders", placeholder="COFFEE-XXXX-XXXX", key=f"code-{where}")
        sent = b.form_submit_button("Use code", width="stretch")
    if not sent:
        return False
    plain_code = re.sub(r"[^A-Z0-9]", "", typed.upper())
    if hashlib.sha256(f"CompScout:{plain_code}".encode()).hexdigest() not in THANKS:
        st.error("That code isn't right. Check it against the message you were sent.")
        return False
    save(coffee_off=True)
    st.session_state.pop("coffee", None)
    st.session_state.toast = "Thank you for the coffee! The reminders are off."
    return True


def coffee_later() -> None:
    window_shut()
    st.session_state.pop("coffee", None)


@st.dialog("CompScout runs on coffee", width="small", icon=":material/local_cafe:", on_dismiss=coffee_later)
def coffee_note() -> None:
    st.session_state.window = True
    why, hour = st.session_state.coffee, datetime.now().hour
    if why == "win":
        st.write("**Congratulations on your win!** If CompScout helped you find it, you could buy me a coffee to celebrate.")
    elif why == "welcome":
        st.write("**Welcome to CompScout!** I make it in my spare time and give it away free, with nothing locked. "
                 "The first check of every site takes around ten minutes, and competitions appear as each one is read. The Help page shows you how to use it.")
        st.write("If you find it useful, you could buy me a coffee.")
    elif why == "later":
        st.write("**I hope CompScout has been useful today.** If it's saved you some time or helped you find a good comp, you could buy me a coffee.")
    else:
        live = draws()
        best = sum(d["verdict"]["tone"] in GLOW and bool(d["price"]) for d in live)  # as counted on the Deals page
        st.write(f"**Good {'morning' if 4 <= hour < 12 else 'afternoon' if 12 <= hour < 18 else 'evening'}!** "
                 + (f"There are {len(live):,} live competitions to look through" + (f", and {best} stand{'s' if best == 1 else ''} out on the figures." if best else ".") if live else "Good luck today."))
        st.write("I make CompScout in my spare time and give it away free. If it helps you, you could buy me a coffee.")
    st.write("Every one goes towards putting CompScout online, so it works on your phone with nothing to install.")
    a, b = st.columns(2)
    a.link_button("Buy me a coffee", COFFEE_PAGE, type="primary", icon=":material/local_cafe:", width="stretch")
    if b.button("Not now", width="stretch") or thanks_code("note"):
        coffee_later()
        st.rerun()


def coffee_reminder() -> None:
    """The first time the app opens each day, once more later that day, and after a win is recorded. It stays up until it is answered."""
    if S["coffee_off"] or not COFFEE_PAGE:
        return
    now, today = db.utcnow(), datetime.now().strftime("%Y-%m-%d")
    moved = st.session_state.get("coffee_page") != page.title  # as the app opens or a page is changed, so it never lands on top of something else
    st.session_state.coffee_page = page.title
    if moved and "coffee" not in st.session_state:
        if S["coffee_day"] != today:
            st.session_state.coffee = "day" if S["coffee_day"] or S["coffee_next"] else "welcome"
            save(coffee_day=today, coffee_next=db.iso(now + timedelta(hours=COFFEE_GAP)))
        elif S["coffee_next"] and S["coffee_next"] <= (db.iso(now) or ""):
            st.session_state.coffee = "later"
            save(coffee_next="")
    if "coffee" in st.session_state:
        coffee_note()


def coffee() -> None:
    if COFFEE_PAGE:
        st.link_button("Buy me a coffee", COFFEE_PAGE, icon=":material/local_cafe:", help="Optional. Everything in CompScout is free either way.")


def opening() -> None:
    """How the app starts and stops."""
    st.subheader("Opening and closing")
    st.write("Open CompScout from its desktop icon. No black window is needed, and it stops by itself a few minutes after you close it." if launch.HIDDEN else
             "This time CompScout was started from a console window, which has to stay open. The desktop icon opens it without one.")
    st.toggle("Open in its own window", bool(S["app_window"]), key="aw", on_change=remember, args=("app_window", "aw"),
             help="Uses Chrome, Edge or Brave without tabs or an address bar, if one of them is your usual browser. Off opens a normal browser tab.")
    st.toggle("Keep checking after I close it", bool(S["keep_running"]), key="kr", on_change=remember, args=("keep_running", "kr"),
             help="Off: nothing runs once the window is closed. On: it carries on in the background until you press Close CompScout or turn off the computer.")
    st.toggle("Windows notifications", bool(S["popups"]), key="pu", on_change=remember, args=("popups", "pu"), disabled=os.name != "nt" or not S["keep_running"],
             help="Shows alerts on your desktop while the window is closed. Needs “Keep checking after I close it”.")
    if os.name == "nt" and st.button("Put the icon on my desktop again", icon=":material/add_to_home_screen:"):
        problem = launch.make_shortcut()
        st.session_state.toast = problem or "The CompScout icon is on your desktop."
        st.rerun()


def data_folder() -> None:
    """Show where everything is kept, and let the person move it to another drive."""
    st.subheader("Data folder")
    st.write("Your entries, results, the app's own packages and its background browser are kept here. They use about 1.6 GB.")
    st.code(str(db.DATA_DIR), language=None)
    waiting, old = db.pending_folder(), db.old_folder()
    if os.environ.get("COMPSCOUT_FIXED"):
        st.caption("This folder is set by the COMPSCOUT_HOME variable on this computer, so it can't be changed here.")
    elif waiting:
        st.info(f"CompScout will use **{plain(str(waiting))}** next time it starts. Press Close CompScout in the side panel, then open it again. "
                "Your data moves then, and setup takes a few minutes.", icon=":material/drive_file_move:")
        if st.button("Stay with the current folder"):
            db.cancel_folder()
            st.rerun()
    else:
        with st.form("folder", border=False):
            left, right = st.columns([3, 1], vertical_alignment="bottom")
            text = left.text_input("Move to a new folder", placeholder="D:\\CompScout" if os.name == "nt" else "/Volumes/Drive/CompScout")
            if right.form_submit_button("Move here", width="stretch"):
                problem = db.folder_problem(text)
                if problem:
                    st.error(problem)
                else:
                    db.choose_folder(text)
                    st.rerun()
    if old:
        st.caption(f"Your previous folder, {plain(str(old))}, is no longer used. Once you've checked your entries are here, you can delete it.")
    st.caption(f"A backup of your data is also saved daily in {plain(str(db.BACKUP_DIR))}.")


# ======================================================================
# Sidebar and alerts
# ======================================================================
@st.fragment(run_every=2)
def live_status() -> None:
    m, s = monitor(), db.get_settings()
    job = db.current_job("scan") or db.current_job("site")
    if job:
        done, total = job["done"] or 0, max(1, job["total"] or 1)
        st.progress(min(1.0, done / total), text=f"Checking sites: {done} of {total} done")
    elif m.busy("scan") or m.busy("site"):
        st.progress(0.0, text="Starting a check…")
    elif s["live_mode"]:
        gap = max(0, int((m.next_scan(s) - db.utcnow()).total_seconds()))
        st.write(f"Next check in **{gap // 60}:{gap % 60:02d}**")
        sniping = db.sniper_draws(int(s["sniper_window_minutes"]))
        if sniping:
            st.caption(f"Checking {len(sniping)} draw{'s' * (len(sniping) != 1)} you're in or watching every {s['sniper_minutes']} minutes")
    else:
        st.write("Automatic checks are off.")
    mine = next_mine()
    if mine:
        st.html(f'<div class="cs-meta" style="margin-top:.4rem">Your next draw</div><div class="cs-title cs-two" style="font-size:.95rem;min-height:0">{esc(mine["title"])}</div>{when_html(mine["end_at"], mine["end_precision"])}')
    last = db.last_job("scan", complete=True)
    if last:
        st.caption(f"Last full check: {ago(last['finished'])}")
    # Reload the page when new results land, or when a listed draw closes.
    first_run = f"-{job['done']}" if job and not db.last_job("scan") else ""
    now_sig = signature() + first_run
    expiry = st.session_state.get("next_expiry")
    expired = bool(expiry and expiry <= (db.iso(db.utcnow()) or ""))
    if st.session_state.get("seen_sig") is None:
        st.session_state.seen_sig = now_sig
    elif (st.session_state.seen_sig != now_sig or expired) and not st.session_state.get("window"):  # it would close the window being read
        st.session_state.seen_sig = now_sig
        st.session_state.next_expiry = None
        if first_run:
            touch()
        st.rerun(scope="app")


@st.fragment(run_every=2)
def progress_of(kind: str, text: str) -> None:
    """Follow a background job, then reload the page to show what it found."""
    if not monitor().busy(kind) and not st.session_state.get("window"):
        st.rerun(scope="app")
    job = db.current_job(kind)
    total = (job or {}).get("total") or 0
    done = (job or {}).get("done") or 0
    st.progress(min(1.0, done / total) if total else 0.0, text=f"{text}: {done} of {total} done" if total else f"{text}…")


def show_alerts() -> None:
    message = st.session_state.pop("toast", None)
    if message:
        st.toast(message, icon=":material/check_circle:")
    fresh = db.unseen_alerts()
    if not fresh:
        return
    db.mark_alerts_seen(a["id"] for a in fresh)
    icons = {"won": "🏆", "result": "🏁", "gem": "💎", "search": "🔎", "sniper": "⏰", "stall": "📉", "extension": "⚠️", "terms": "⚠️"}
    for a in fresh[:4]:
        st.toast(plain(a["message"][:260]), icon=icons.get(a["kind"], "🔔"), duration="long")
    if S["audio_alerts"]:
        with st.container(key="chime"):
            st.audio(chime(), format="audio/wav", autoplay=True)


@st.dialog("CompScout has closed", dismissible=False, icon=":material/power_settings_new:")
def closing() -> None:
    st.write("Nothing is running now. You can close this window, and open CompScout again from its desktop icon.")
    threading.Timer(1.5, monitor().shut_down).start()


def sidebar() -> None:
    with st.sidebar:
        st.toggle("Live Monitor", bool(S["live_mode"]), key="live", on_change=remember, args=("live_mode", "live"),
                  help=f"Checks every site every {S['scan_minutes']} minutes, and draws you're in or watching every {S['sniper_minutes']} minutes near the end.")
        live_status()
        busy = monitor().busy("scan")
        if st.button("Refresh now", icon=":material/refresh:", width="stretch", disabled=busy):
            monitor().launch("scan", "scraper.py", "--all")
            st.rerun()
        st.toggle("Alert sound", bool(S["audio_alerts"]), key="snd", on_change=remember, args=("audio_alerts", "snd"),
                  help="Browsers only play sound after you have clicked somewhere on the page.")
        if launch.HIDDEN and st.button("Close CompScout", icon=":material/power_settings_new:", width="stretch", help="Stops the app and any check it is running."):
            closing()
        recent = db.rows("SELECT * FROM alerts ORDER BY id DESC LIMIT 8")
        if recent:
            with st.expander("Recent alerts"):
                for a in recent:
                    st.caption(f"{ago(a['ts'])}: {plain(a['message'])}")
        st.divider()
        coffee()
        st.caption("Most tickets lose money on average. Only spend what you're happy to lose. "
                   "Free, confidential help: [GambleAware](https://www.gambleaware.org) or 0808 8020 133.")


HOME_PAGE = "https://github.com/joneze84/CompScout"
COFFEE_PAGE = "https://buymeacoffee.com/compscout"
COFFEE_GAP = 4  # hours between the day's first reminder and its second
THANKS = {"6fb0003377f6b334f0896e82b0dfc0b7f352ce6724e22ce8e4869ea43cc58d25"}  # fingerprints of the thank-you codes; add another here to give out a new one
S: dict[str, Any] = db.get_settings()
# A fresh page has the newest results, so nothing is waiting to reload it: a reload now would lose the click that started this run.
st.session_state.update(window=False, seen_sig=None, next_expiry=None)
monitor()
style()
PAGES = {
    "deals": st.Page(page_deals, title="Deals", icon=":material/local_offer:", url_path="deals", default=True),
    "picks": st.Page(page_picks, title="Top picks", icon=":material/star:", url_path="picks"),
    "find": st.Page(page_finder, title="Find a prize", icon=":material/search:", url_path="find"),
    "sites": st.Page(page_sites, title="Sites", icon=":material/storefront:", url_path="sites"),
    "budget": st.Page(page_budget, title="Budget", icon=":material/payments:", url_path="budget"),
    "entries": st.Page(page_entries, title="My entries", icon=":material/receipt_long:", url_path="entries"),
    "analytics": st.Page(page_analytics, title="Analytics", icon=":material/insights:", url_path="analytics"),
    "manage": st.Page(page_manage, title="Manage sites", icon=":material/travel_explore:", url_path="manage"),
    "settings": st.Page(page_settings, title="Settings", icon=":material/settings:", url_path="settings"),
    "help": st.Page(page_help, title="Help", icon=":material/help:", url_path="help"),
}
page = st.navigation(list(PAGES.values()), position="top")
sidebar()
show_alerts()
page.run()
coffee_reminder()
