"""
splits.py — public betting splits: % of bets and % of money (handle) on each
side of the spread, total and moneyline, from DraftKings Sportsbook's own
published splits page (DK Network). Cached 10 minutes, also saved to the volume
so a restart doesn't refetch every league at once.

Sharp signal (per market): the side taking a clearly bigger share of the MONEY
than of the BETS — fewer, larger wagers — is where the bigger bettors are.
Flagged when handle% - bets% >= 12 points and that side has 50%+ of the handle.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import threading
import time

URL = "https://dknetwork.draftkings.com/draftkings-sportsbook-betting-splits/"
LEAGUES = {"nfl": 88808, "nba": 42648, "nhl": 42133, "mlb": 84240, "wnba": 94682, "ufc": 9034,
           "ncaaf": 87637, "ncaab": 92483, "wncaab": 36647, "ncaabb": 41151}
TTL = 600
MAX_PAGES = 12
_DIR = "/data" if os.path.isdir("/data") else None
_cache: dict[str, tuple[float, list]] = {}
_lock = threading.Lock()
SHARP_GAP = 12.0


def _txt(s):
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _num(s):
    m = re.search(r"[+\-−]?\d+(?:\.\d+)?", (s or "").replace("−", "-"))
    return float(m.group(0).replace("−", "-")) if m else None


def parse(page: str) -> list:
    """Events on one splits page."""
    out = []
    blocks = page.split('<div class="tb-se ')[1:]
    for b in blocks:
        tm = (re.search(r'class="tb-se-title-new[^"]*"[^>]*>(.*?)</h5>', b, re.S)
              or re.search(r'<h5[^>]*>(.*?)</h5>', b, re.S))      # leagues without team logos
        if not tm:
            continue
        title = _txt(tm.group(1))
        if " @ " not in title:
            continue
        away, home = [x.strip() for x in title.split(" @ ", 1)]
        ev = re.search(r"sportsbook\.draftkings\.com/event/(\d+)", b)
        when = re.search(r'<span class="shrink-0[^"]*"[^>]*>(.*?)</span>', b, re.S)
        markets = {}
        for mm in re.finditer(r'text-brand-orange">\s*(Moneyline|Spread|Total)\s*</div>(.*?)(?=text-brand-orange">|$)', b, re.S):
            kind, body = mm.group(1).lower(), mm.group(2)
            rows = []
            for rm in re.finditer(r'tb-slipline[^"]*">(.*?)</div>(.*?)(?=tb-slipline|$)', body, re.S):
                sel = _txt(rm.group(1))
                rest = rm.group(2)
                odds = re.search(r'tb-odd-s[^>]*>(.*?)</a>', rest, re.S)
                pcts = re.findall(r'<div>\s*(\d{1,3})%', rest)
                if len(pcts) < 2:
                    continue
                rows.append({"sel": sel, "odds": _num(_txt(odds.group(1))) if odds else None,
                             "handle": int(pcts[0]), "bets": int(pcts[1])})
            if rows:
                markets[kind] = rows
        if markets:
            out.append({"event_id": ev.group(1) if ev else None, "away": away, "home": home,
                        "when": _txt(when.group(1)) if when else None, "markets": markets})
    return out


def _disk(sport):
    return os.path.join(_DIR, f"splits_{sport}.json") if _DIR else None


def fetch(sport: str, force=False) -> list:
    eg = LEAGUES.get(sport)
    if not eg:
        return []
    c = _cache.get(sport)
    if c and not force and time.time() - c[0] < TTL:
        return c[1]
    if c is None and not force:
        fn = _disk(sport)
        try:
            if fn and time.time() - os.path.getmtime(fn) < TTL:
                with open(fn) as f:
                    data = json.load(f)
                _cache[sport] = (os.path.getmtime(fn), data)
                return data
        except Exception:
            pass
    with _lock:
        c = _cache.get(sport)
        if c and not force and time.time() - c[0] < TTL:
            return c[1]
        import httpx
        events, seen = [], set()
        try:
            with httpx.Client(timeout=15, headers={"User-Agent": "Mozilla/5.0 (LineLogic splits)"},
                              follow_redirects=True) as cli:
                for page in range(1, MAX_PAGES + 1):
                    r = cli.get(URL, params={"tb_eg": eg, "tb_edate": "n7days", "tb_emt": "0", "tb_page": page})
                    if r.status_code != 200:
                        break
                    evs = parse(r.text)
                    new = [e for e in evs if (e["event_id"], e["away"], e["home"]) not in seen]
                    if not new:
                        break
                    for e in new:
                        seen.add((e["event_id"], e["away"], e["home"]))
                    events.extend(new)
        except Exception as e:
            print(f"[splits] {sport} fetch failed: {e}")
            if c:
                return c[1]
        _cache[sport] = (time.time(), events)
        fn = _disk(sport)
        if fn and events:
            try:
                with open(fn + ".tmp", "w") as f:
                    json.dump(events, f)
                os.replace(fn + ".tmp", fn)
            except Exception:
                pass
        return events


def _norm(s):
    t = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower().replace("&", " and ").replace("'", "")).split()
    if t and t[0] == "st":                       # St. John's -> saint johns
        t[0] = "saint"
    if len(t) > 1 and t[-1] == "st":             # Michigan St -> michigan state
        t[-1] = "state"
    return t


def _score(dk_name, team):
    """How well a DK selection name fits our team. Pro leagues read 'DET Lions'
    (abbreviation + nickname); college reads the school ('Boise State'), which
    must equal our school name exactly — 'Texas State' never fits Texas."""
    toks = _norm(dk_name)
    if not toks:
        return 0
    name = _norm(team.get("name"))
    loc = _norm(team.get("location"))
    if (loc and toks == loc) or toks == name:
        return 4
    abbr = (team.get("abbr") or "").lower()
    nick = toks[1:] if len(toks) > 1 else toks
    sc = 0
    if nick and name[-len(nick):] == nick:
        sc += 2
    if toks[0] == abbr:
        sc += 2
    elif toks[0] in name and sc:
        sc += 1
    return sc


def cached(sport):
    c = _cache.get(sport)
    if c:
        return c[1]
    fn = _disk(sport)
    try:
        if fn and os.path.exists(fn) and time.time() - os.path.getmtime(fn) < 6 * 3600:
            with open(fn) as f:
                data = json.load(f)
            _cache[sport] = (os.path.getmtime(fn), data)
            return data
    except Exception:
        pass
    return []


def match(sport: str, g: dict, fetch_ok=True) -> dict | None:
    """The DK event for one of our games (needs both teams to fit)."""
    best, bs = None, 0
    for e in (fetch(sport) if fetch_ok else cached(sport)):
        s = _score(e["home"], g.get("home") or {}) + _score(e["away"], g.get("away") or {})
        s2 = _score(e["home"], g.get("away") or {}) + _score(e["away"], g.get("home") or {})
        flip = s2 > s
        sc = max(s, s2)
        if sc > bs and min(_score(e["home" if not flip else "away"], g.get("home") or {}),
                           _score(e["away" if not flip else "home"], g.get("away") or {})) >= 2:
            best, bs = (e, flip), sc
    if not best:
        return None
    return summarize(best[0], g, best[1])


def summarize(e, g, flip=False):
    """{market: {side: {bets, handle, odds, sel}}, sharp: [...]} in OUR home/away
    terms (spread/moneyline) and over/under (total)."""
    out = {"source": "DraftKings Sportsbook", "event_id": e.get("event_id"), "markets": {}, "sharp": []}
    for kind, rows in (e.get("markets") or {}).items():
        sides = {}
        if kind == "total":
            for r in rows:
                k = "over" if r["sel"].lower().startswith("over") else ("under" if r["sel"].lower().startswith("under") else None)
                if k:
                    sides[k] = dict(r, line=_num(r["sel"]))
        else:
            for r in rows:
                who = re.sub(r"\s*(?:[+\-\u2212]?\d+(?:\.\d+)?|PK|EVEN)\s*$", "", r["sel"], flags=re.I)
                hs = _score(who, g.get("home") or {})
                as_ = _score(who, g.get("away") or {})
                if r["sel"].lower().startswith("draw") or r["sel"].lower() == "tie":
                    sides["draw"] = r
                    continue
                side = "home" if hs > as_ else ("away" if as_ > hs else None)
                if side:
                    if kind == "spread":
                        r = dict(r, line=_num(r["sel"].split()[-1]))
                    sides[side] = r
        if sides:
            out["markets"][kind] = sides
            # 100/0 splits mean only a handful of bets so far: shown, never flagged
            thin = any(r["bets"] in (0, 100) or r["handle"] in (0, 100) for r in sides.values())
            if thin:
                out.setdefault("thin", []).append(kind)
                continue
            for side, r in sides.items():
                if r["handle"] - r["bets"] >= SHARP_GAP and r["handle"] >= 50:
                    out["sharp"].append({"market": kind, "side": side, "handle": r["handle"], "bets": r["bets"],
                                         "gap": r["handle"] - r["bets"]})
    return out if out["markets"] else None
