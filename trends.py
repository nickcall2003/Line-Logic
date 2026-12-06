"""
trends.py — results & trends for a team: every final this season with the line
it closed at, against-the-spread and over/under records (overall, home/away, as
favorite/underdog, last 10) and the average cover margin.

Lines are the closing spread and total from ESPN's odds feed (DraftKings, else
ESPN BET). Each past date's finals and lines are fetched once and kept on the
volume, so a team page never waits on the network for history; a background
warmer fills missing dates, newest first.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time

SPORTS = ("nba", "ncaab", "wncaab", "nfl", "ncaaf")
SEASON_START = {"nba": "2026-10-20", "ncaab": "2026-11-02", "wncaab": "2026-11-02",
                "nfl": "2026-09-09", "ncaaf": "2026-08-27"}
_DIR = os.path.join("/data", "trend_lines") if os.path.isdir("/data") else None
_DAY: dict = {}            # (sport, iso date) -> [game]
_TODAY_TTL = 600
_today_ts: dict = {}
_lock = threading.Lock()


def _ct_today():
    return (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()


def _path(sport, d):
    return os.path.join(_DIR, f"{sport}_{d}.json") if _DIR else None


def _parse_line(comp, home, away):
    """(home-relative spread, total) from ESPN's odds block, or (None, None)."""
    o = (comp.get("odds") or [None])[0] or {}
    total = o.get("overUnder")
    try:
        total = float(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    sp = None
    det = (o.get("details") or "").strip()
    if det.upper() in ("EVEN", "PK", "PICK"):
        sp = 0.0
    else:
        m = re.match(r"^(\S+)\s+([+\-]?\d+(?:\.\d+)?)$", det)
        if m:
            ab, n = m.group(1).upper(), abs(float(m.group(2)))
            if ab == (home.get("abbr") or "").upper():
                sp = -n
            elif ab == (away.get("abbr") or "").upper():
                sp = n
    if sp is None and o.get("spread") is not None:
        try:
            n = abs(float(o["spread"]))
            hf = (o.get("homeTeamOdds") or {}).get("favorite")
            af = (o.get("awayTeamOdds") or {}).get("favorite")
            sp = -n if hf else (n if af else None)
        except (TypeError, ValueError):
            sp = None
    return sp, total


def _fetch_day(sport, d):
    from espn_provider import SCOREBOARD, _SB_EXTRA, _get
    params = dict(_SB_EXTRA.get(sport, {}))
    params["dates"] = d.replace("-", "")
    data = _get(SCOREBOARD[sport], params)
    out = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        if not (((comp.get("status") or {}).get("type") or {}).get("completed")):
            continue
        cs = comp.get("competitors") or []
        side = {}
        for c in cs:
            t = c.get("team") or {}
            try:
                sc = int(float(c.get("score")))
            except (TypeError, ValueError):
                sc = None
            side[c.get("homeAway")] = {"id": str(t.get("id") or ""), "abbr": t.get("abbreviation") or "",
                                       "name": t.get("shortDisplayName") or t.get("displayName") or "",
                                       "score": sc}
        h, a = side.get("home"), side.get("away")
        if not h or not a or h["score"] is None or a["score"] is None:
            continue
        sp, tot = _parse_line(comp, h, a)
        out.append({"id": str(ev.get("id")), "date": d, "home": h, "away": a,
                    "neutral": bool(comp.get("neutralSite")), "spread_home": sp, "total": tot})
    return out


def _save(sport, d, games):
    fn = _path(sport, d)
    if not fn or d >= _ct_today().isoformat():
        return
    try:
        os.makedirs(_DIR, exist_ok=True)
        tmp = f"{fn}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as f:
            json.dump(games, f)
        os.replace(tmp, fn)
    except Exception:
        pass


def day(sport, d, fetch_ok=True):
    """Finals for one date. Past dates come from memory/disk; fetched at most once."""
    k = (sport, d)
    today = _ct_today().isoformat()
    if k in _DAY and (d < today or time.time() - _today_ts.get(k, 0) < _TODAY_TTL):
        return _DAY[k]
    fn = _path(sport, d)
    if d < today and fn and os.path.exists(fn):
        try:
            with open(fn) as f:
                _DAY[k] = json.load(f)
            return _DAY[k]
        except Exception:
            pass
    if not fetch_ok:
        return _DAY.get(k)
    try:
        games = _fetch_day(sport, d)
    except Exception as e:
        print(f"[trends] {sport} {d} fetch failed: {e}")
        return _DAY.get(k)
    prev = {g["id"]: g for g in (_DAY.get(k) or [])}      # keep lines already looked up today
    for g in games:
        p = prev.get(g["id"])
        if p and p.get("lk"):
            g.update({"spread_home": p.get("spread_home"), "total": p.get("total"), "book": p.get("book"), "lk": True})
    _DAY[k] = games
    _today_ts[k] = time.time()
    _save(sport, d, games)
    return games


CORE_LG = {"nba": "basketball/leagues/nba", "ncaab": "basketball/leagues/mens-college-basketball",
           "wncaab": "basketball/leagues/womens-college-basketball", "nfl": "football/leagues/nfl",
           "ncaaf": "football/leagues/college-football"}
_PREF = {"100": 0, "58": 1}          # DraftKings, then ESPN BET


def _num(v):
    try:
        if v in (None, ""):
            return None
        if str(v).upper() in ("EVEN", "PK"):
            return 0.0
        return float(str(v).replace("+", ""))
    except ValueError:
        return None


def _core_line(sport, eid):
    """(home spread at close, total at close, book) from ESPN's odds feed."""
    import httpx
    from espn_provider import _HDRS
    url = f"https://sports.core.api.espn.com/v2/sports/{CORE_LG[sport]}/events/{eid}/competitions/{eid}/odds"
    r = httpx.get(url, headers=_HDRS, timeout=12, follow_redirects=True)
    if r.status_code == 404:
        return None, None, None
    if r.status_code != 200:
        raise RuntimeError(f"http {r.status_code}")
    items = [x for x in (r.json() or {}).get("items") or []
             if "live" not in (((x.get("provider") or {}).get("name")) or "").lower()]
    items.sort(key=lambda x: _PREF.get(str((x.get("provider") or {}).get("id")), 9))
    for x in items:
        h = x.get("homeTeamOdds") or {}
        sp = _num(((h.get("close") or {}).get("pointSpread") or {}).get("american"))
        if sp is None:
            sp = _num(x.get("spread"))
        tot = _num(x.get("overUnder"))
        if sp is not None or tot is not None:
            return sp, tot, (x.get("provider") or {}).get("name")
    return None, None, None


def fill_lines(sport, d):
    """Attach the closing spread/total to each final of a date that hasn't been
    looked up yet. Returns how many games were looked up."""
    games = day(sport, d, fetch_ok=False)
    todo = [g for g in (games or []) if not g.get("lk")]
    if not todo:
        return 0
    from concurrent.futures import ThreadPoolExecutor

    def one(g):
        try:
            sp, tot, bk = _core_line(sport, g["id"])
        except Exception:
            return False
        if sp is not None or g.get("spread_home") is None:
            g["spread_home"] = sp
        if tot is not None or g.get("total") is None:
            g["total"] = tot
        g["book"] = bk
        g["lk"] = True
        return True
    with ThreadPoolExecutor(max_workers=6) as ex:
        n = sum(1 for ok in ex.map(one, todo) if ok)
    _save(sport, d, games)
    return n


def _dates(sport):
    start = dt.date.fromisoformat(SEASON_START[sport])
    end = _ct_today()
    d = max(start, end - dt.timedelta(days=200))
    while d <= end:
        yield d.isoformat()
        d += dt.timedelta(days=1)


def warm(budget=12):
    """Newest dates first: fetch each date's finals once, then the closing line
    of every final. `budget` caps scoreboard fetches + line-filled dates per call."""
    used = 0
    for sp in SPORTS:
        if dt.date.fromisoformat(SEASON_START[sp]) > _ct_today():
            continue
        for d in reversed(list(_dates(sp))):
            if used >= budget:
                return used
            if day(sp, d, fetch_ok=False) is None or d == _ct_today().isoformat():
                if day(sp, d) is None:
                    continue
                used += 1
            if fill_lines(sp, d):
                used += 1
    return used


def _rec(rows, key, good, bad):
    w = sum(1 for r in rows if r.get(key) == good)
    l = sum(1 for r in rows if r.get(key) == bad)
    p = sum(1 for r in rows if r.get(key) == "P")
    return [w, l, p]


def team(sport, team_id, fetch_ok=False):
    """A team's finals this season with lines + the summary records."""
    team_id = str(team_id)
    rows, missing = [], 0
    for d in _dates(sport):
        g = day(sport, d, fetch_ok=fetch_ok and d >= (_ct_today() - dt.timedelta(days=2)).isoformat())
        if g is None:
            missing += 1
            continue
        for x in g:
            if team_id not in (x["home"]["id"], x["away"]["id"]):
                continue
            home = x["home"]["id"] == team_id
            me, op = (x["home"], x["away"]) if home else (x["away"], x["home"])
            sp = x.get("spread_home")
            tsp = None if sp is None else (sp if home else -sp)
            margin = me["score"] - op["score"]
            ats = None
            if tsp is not None:
                c = margin + tsp
                ats = "W" if c > 0 else ("L" if c < 0 else "P")
            ou = None
            if x.get("total") is not None:
                t = me["score"] + op["score"]
                ou = "O" if t > x["total"] else ("U" if t < x["total"] else "P")
            rows.append({"date": x["date"], "id": x["id"], "home": home, "neutral": x.get("neutral", False),
                         "opp": op["abbr"] or op["name"], "opp_id": op["id"], "ms": me["score"], "os": op["score"],
                         "won": margin > 0, "spread": tsp, "fav": (None if tsp is None or tsp == 0 else tsp < 0),
                         "ats": ats, "cover_by": (None if tsp is None else round(margin + tsp, 1)),
                         "total": x.get("total"), "ou": ou})
    rows.sort(key=lambda r: r["date"])
    lined = [r for r in rows if r["ats"]]
    split = lambda f: [r for r in rows if f(r)]
    l10 = rows[-10:]
    cb = [r["cover_by"] for r in lined]
    out = {
        "team_id": team_id, "games": list(reversed(rows[-20:])), "played": len(rows), "lined": len(lined),
        "su": {"all": _rec(rows, "won", True, False)[:2], "home": _rec(split(lambda r: r["home"]), "won", True, False)[:2],
               "away": _rec(split(lambda r: not r["home"]), "won", True, False)[:2]},
        "ats": {"all": _rec(rows, "ats", "W", "L"), "home": _rec(split(lambda r: r["home"]), "ats", "W", "L"),
                "away": _rec(split(lambda r: not r["home"]), "ats", "W", "L"),
                "fav": _rec(split(lambda r: r["fav"] is True), "ats", "W", "L"),
                "dog": _rec(split(lambda r: r["fav"] is False), "ats", "W", "L"),
                "l10": _rec(l10, "ats", "W", "L")},
        "ou": {"all": _rec(rows, "ou", "O", "U"), "home": _rec(split(lambda r: r["home"]), "ou", "O", "U"),
               "away": _rec(split(lambda r: not r["home"]), "ou", "O", "U"), "l10": _rec(l10, "ou", "O", "U")},
        "avg_cover": round(sum(cb) / len(cb), 1) if cb else None,
        "avg_margin": round(sum(r["ms"] - r["os"] for r in rows) / len(rows), 1) if rows else None,
        "complete": missing == 0,
    }
    return out
