"""
fetch_history.py — game results + ESPN's posted spread for model backtests.

  python fetch_history.py nba 2023-10-20 2026-12-05
  python fetch_history.py ncaab 2024-11-01 2026-12-05 [torvik]

Writes shots/<sport>_history.csv (one row per final game). With "torvik" (ncaab),
also saves Bart Torvik's daily time-machine ratings for every game day to
shots/torvik/<YYYYMMDD>.json, so the live NCAAB formula can be replayed exactly.
Run via Actions -> Run analysis script (packages: httpx).
"""
import csv
import datetime as dt
import gzip
import json
import os
import sys
import time

import httpx

SPORT = sys.argv[1]
START = dt.date.fromisoformat(sys.argv[2])
END = dt.date.fromisoformat(sys.argv[3])
TORVIK = len(sys.argv) > 4 and sys.argv[4] == "torvik"
PATH = {"nba": "basketball/nba", "ncaab": "basketball/mens-college-basketball",
        "nfl": "football/nfl", "ncaaf": "football/college-football", "nhl": "hockey/nhl"}[SPORT]
URL = f"https://site.api.espn.com/apis/site/v2/sports/{PATH}/scoreboard"
os.makedirs("shots/torvik", exist_ok=True)
cli = httpx.Client(timeout=25, headers={"User-Agent": "Mozilla/5.0"})


def get(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = cli.get(url, params=params)
            if r.status_code == 200:
                return r
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


rows, days_with_games = [], []
d = START
while d <= END:
    params = {"dates": d.strftime("%Y%m%d"), "limit": 500}
    if SPORT == "ncaab":
        params["groups"] = 50
    r = get(URL, params)
    evs = (r.json().get("events") if r else None) or []
    n = 0
    for ev in evs:
        comp = (ev.get("competitions") or [{}])[0]
        st = ((comp.get("status") or {}).get("type") or {})
        if not st.get("completed"):
            continue
        cs = comp.get("competitors") or []
        h = next((c for c in cs if c.get("homeAway") == "home"), None)
        a = next((c for c in cs if c.get("homeAway") == "away"), None)
        if not h or not a:
            continue
        try:
            hs, as_ = int(float(h.get("score"))), int(float(a.get("score")))
        except (TypeError, ValueError):
            continue
        o = (comp.get("odds") or [{}])[0] if comp.get("odds") else {}
        ht, at = h.get("team") or {}, a.get("team") or {}
        rows.append({
            "date": d.isoformat(), "id": ev.get("id"), "season_type": ((ev.get("season") or {}).get("type")),
            "home_id": ht.get("id"), "home": ht.get("displayName"), "home_loc": ht.get("location"),
            "home_abbr": ht.get("abbreviation"), "away_id": at.get("id"), "away": at.get("displayName"),
            "away_loc": at.get("location"), "away_abbr": at.get("abbreviation"),
            "home_score": hs, "away_score": as_, "neutral": int(bool(comp.get("neutralSite"))),
            "spread": o.get("spread"), "details": o.get("details"), "over_under": o.get("overUnder"),
            "home_fav": int(bool((o.get("homeTeamOdds") or {}).get("favorite"))),
            "away_fav": int(bool((o.get("awayTeamOdds") or {}).get("favorite"))),
            "provider": (o.get("provider") or {}).get("name"),
        })
        n += 1
    if n:
        days_with_games.append(d)
    d += dt.timedelta(days=1)
    time.sleep(0.15)

with open(f"shots/{SPORT}_history.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
    w.writeheader()
    w.writerows(rows)
print(SPORT, "games", len(rows), "with spread", sum(1 for r in rows if r["spread"] not in (None, "")),
      "days", len(days_with_games))

if TORVIK:
    got = 0
    for gd in days_with_games:
        key = gd.strftime("%Y%m%d")
        # ratings as they stood the morning of the game day (the snapshot is built overnight)
        for url in (f"https://barttorvik.com/timemachine/team_results/{key}_team_results.json.gz",):
            r = get(url, tries=2)
            if not r:
                continue
            try:
                raw = gzip.decompress(r.content)
            except Exception:
                raw = r.content
            try:
                data = json.loads(raw)
            except Exception:
                continue
            with open(f"shots/torvik/{key}.json", "w") as f:
                json.dump(data, f)
            got += 1
            break
        time.sleep(0.25)
    print("torvik snapshots", got, "of", len(days_with_games))
