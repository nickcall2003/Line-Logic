"""
nfl_qb.py
---------
Who is actually starting at quarterback, and what that costs a team.

injuries.py only sees QBs on the injury report. A starter who was CUT or BENCHED
(Aaron Rodgers, Nov 2026) never shows up there, so the team kept its full rating.
This module compares today's starter (ESPN depth chart) with the men who started
the games behind the team's rating (nflverse schedule file), and prices the share
of that rating the new starter had nothing to do with.

Size of the cost: walk-forward over 1,114 games since 2012 where a team started
someone other than its main QB, a starter the rating had not seen was worth
4.6 points (+/- 0.5), stable in both halves (5.3 / 4.1). 100 Elo x 0.045 = 4.5.
In those games the error against the final margin fell from 13.7 to 13.2.

Everything here runs in a background loop; readers only touch the small dict it
produces. No data -> empty dict -> injuries.py behaves exactly as before.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import time

GAMES_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
DEPTH_URL = "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/teams/{}/depthcharts"
PATH = "/data/nfl_starters.json"

NEW_QB_ELO = float(os.environ.get("NFL_NEW_QB_ELO", "100"))
HALF_LIFE = 35.0            # days, same memory as the injury decay
MIN_GAMES = 3               # too early in the season to say who the main QB is
MAX_AGE_H = 36              # older than this and the starters aren't trusted

# ESPN team id -> nflverse abbreviation
TEAMS = {"1": "ATL", "2": "BUF", "3": "CHI", "4": "CIN", "5": "CLE", "6": "DAL", "7": "DEN",
         "8": "DET", "9": "GB", "10": "TEN", "11": "IND", "12": "KC", "13": "LV", "14": "LA",
         "15": "MIA", "16": "MIN", "17": "NE", "18": "NO", "19": "NYG", "20": "NYJ", "21": "PHI",
         "22": "ARI", "23": "PIT", "24": "LAC", "25": "SF", "26": "SEA", "27": "TB", "28": "WAS",
         "29": "CAR", "30": "JAX", "33": "BAL", "34": "HOU"}

_cache = {"t": 0.0, "d": None}
_games = {"t": 0.0, "starts": None}


def norm(s):
    """Name key that survives 'D.J.' vs 'DJ' and 'Sr.'/'III' suffixes."""
    s = re.sub(r"[^a-z0-9 ]", "", (s or "").lower().replace("-", " "))
    return "".join(w for w in s.split() if w not in ("jr", "sr", "ii", "iii", "iv", "v"))


def season_of(day):
    return day.year if day.month >= 3 else day.year - 1


def parse_starts(text, season):
    """{abbr: [(date, qb name), ...]} for finished games of one season."""
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("season") != str(season) or r.get("result") in ("", "NA", None):
            continue
        try:
            d = dt.date.fromisoformat(r["gameday"])
        except Exception:
            continue
        for side in ("home", "away"):
            if r.get(side + "_team") and r.get(side + "_qb_name"):
                out.setdefault(r[side + "_team"], []).append((d, r[side + "_qb_name"]))
    for v in out.values():
        v.sort()
    return out


def starter_from_depth(data):
    """First healthy QB on the depth chart, or None."""
    for grp in (data or {}).get("depthchart") or []:
        qb = (grp.get("positions") or {}).get("qb")
        if not qb:
            continue
        for a in qb.get("athletes") or []:
            st = " ".join(str(i.get("status") or "") for i in (a.get("injuries") or [])[:1]).lower()
            if any(k in st for k in ("out", "injured reserve", "doubtful", "suspen", "physically")):
                continue
            return a.get("displayName")
    return None


def price(starter, starts, today):
    """What the rating doesn't know about this starter, in Elo points."""
    names = [norm(n) for _, n in starts]
    me = norm(starter)
    count = {}
    for (_, raw), n in zip(starts, names):
        count.setdefault(n, [0, raw])[0] += 1
    rec = {"starter": starter, "games": len(starts), "own_starts": count.get(me, [0])[0],
           "starts": {v[1]: v[0] for v in count.values()}, "seen": 1.0, "cost": 0.0, "main": None}
    if len(starts) < MIN_GAMES or not me:
        return rec
    main = max(count, key=lambda k: count[k][0])
    rec["main"] = count[main][1]
    w = [0.5 ** ((today - d).days / HALF_LIFE) for d, _ in starts]
    rec["seen"] = round(sum(x for x, n in zip(w, names) if n == me) / sum(w), 3)
    # the season's main QB is what the rating is built on, even if he sat a while
    if count[main][0] > count.get(me, [0])[0]:
        rec["cost"] = round(NEW_QB_ELO * (1 - rec["seen"]), 1)
    return rec


def refresh(today=None):
    """Fetch everything and write PATH. Returns the number of teams priced."""
    import httpx
    from concurrent.futures import ThreadPoolExecutor
    import espn_provider as ep
    today = today or (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()
    if _games["starts"] is None or time.time() - _games["t"] > 6 * 3600:
        r = httpx.get(GAMES_URL, timeout=40, follow_redirects=True)
        r.raise_for_status()
        _games.update(t=time.time(), starts=parse_starts(r.text, season_of(today)))
    starts = _games["starts"]

    def one(tid):
        try:
            return tid, starter_from_depth(ep._get(DEPTH_URL.format(tid), {}))
        except Exception:
            return tid, None

    with ThreadPoolExecutor(4) as ex:
        now = dict(ex.map(one, TEAMS))
    old = (load() or {}).get("teams") or {}
    teams = {}
    for tid, ab in TEAMS.items():
        qb = now.get(tid)
        if qb and starts.get(ab):
            teams[tid] = dict(price(qb, starts[ab], today), abbr=ab)
        elif old.get(tid):
            teams[tid] = old[tid]          # one failed fetch keeps the last answer
    if len([t for t in now.values() if t]) < 20:
        raise RuntimeError("too few depth charts came back")
    d = {"updated": time.time(), "teams": teams}
    try:
        tmp = PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, PATH)
    except Exception as e:
        print(f"[nfl-qb] save failed: {e}")
    _cache.update(t=time.time(), d=d)
    return len(teams)


def load():
    if _cache["d"] is None or time.time() - _cache["t"] > 300:
        try:
            with open(PATH) as f:
                _cache.update(t=time.time(), d=json.load(f))
        except Exception:
            _cache["t"] = time.time()
    return _cache["d"]


def for_team(team_id):
    """{starter, cost, seen, ...} for an ESPN team id, or None if unknown/stale."""
    d = load()
    if not d or time.time() - float(d.get("updated") or 0) > MAX_AGE_H * 3600:
        return None
    return (d.get("teams") or {}).get(str(team_id))
