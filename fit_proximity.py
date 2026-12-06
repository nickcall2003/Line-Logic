"""
fit_proximity.py — how much is a "neutral" site worth to the team that lives near it?

  python fit_proximity.py ncaab
  python fit_proximity.py ncaaf

Pulls every final of the last two seasons from ESPN's scoreboard (score, home/
away, neutral flag, venue city/state), learns each team's home city from its
real home games, and fits one joint ridge model per sport:

    margin = rating[home] - rating[away] + HFA * (not neutral) + B * P

where P is used on neutral-site games only: P = prox(miles home team traveled)
- prox(miles away team traveled), prox(d) = exp(-d / scale). Several scales
are tried. Ratings are per season. Then, for neutral games with a big
proximity gap, it pulls the closing spread (ESPN odds feed) and checks whether
the market already prices it: regress (margin + closing home spread) on P.

Writes shots/team_homes_<sport>.json (team id -> home city + lat/lon) and
shots/prox_fit_<sport>.json. Run via Actions -> Run analysis script
(packages: httpx numpy).
"""
import collections
import datetime as dt
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import numpy as np

import geo

SPORT = sys.argv[1]
PATH = {"ncaab": "basketball/mens-college-basketball", "ncaaf": "football/college-football",
        "wncaab": "basketball/womens-college-basketball", "nba": "basketball/nba", "nfl": "football/nfl"}[SPORT]
LEAGUE = {"ncaab": "basketball/leagues/mens-college-basketball", "ncaaf": "football/leagues/college-football",
          "wncaab": "basketball/leagues/womens-college-basketball", "nba": "basketball/leagues/nba",
          "nfl": "football/leagues/nfl"}[SPORT]
GROUPS = {"ncaab": "50", "wncaab": "50", "ncaaf": "80"}.get(SPORT)
SEASONS = {
    "ncaab": [("2024-11-04", "2025-04-08"), ("2025-11-03", "2026-04-07"), ("2026-11-02", "2026-12-05")],
    "wncaab": [("2024-11-04", "2025-04-07"), ("2025-11-03", "2026-04-06")],
    "ncaaf": [("2024-08-24", "2025-01-21"), ("2025-08-23", "2026-01-20"), ("2026-08-27", "2026-12-05")],
    "nba": [("2024-10-22", "2025-04-13"), ("2025-10-21", "2026-04-12")],
    "nfl": [("2024-09-05", "2025-01-05"), ("2025-09-04", "2026-01-04")],
}[SPORT]
URL = f"https://site.api.espn.com/apis/site/v2/sports/{PATH}/scoreboard"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124 Safari/537.36", "Referer": "https://www.espn.com/"}
cli = httpx.Client(timeout=25, headers=H, follow_redirects=True)
os.makedirs("shots", exist_ok=True)


def get(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = cli.get(url, params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
        except Exception:
            pass
        time.sleep(1.2 * (i + 1))
    return None


def day_games(d, season):
    params = {"dates": d.strftime("%Y%m%d")}
    if GROUPS:
        params["groups"] = GROUPS
    data = get(URL, params) or {}
    out = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        if not (((comp.get("status") or {}).get("type") or {}).get("completed")):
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
        ad = ((comp.get("venue") or {}).get("address") or {})
        out.append({"id": str(ev.get("id")), "date": d.isoformat(), "season": season,
                    "home": str((h.get("team") or {}).get("id")), "away": str((a.get("team") or {}).get("id")),
                    "home_abbr": (h.get("team") or {}).get("abbreviation"), "away_abbr": (a.get("team") or {}).get("abbreviation"),
                    "hs": hs, "as": as_, "neutral": bool(comp.get("neutralSite")),
                    "city": ad.get("city"), "state": ad.get("state"), "venue": (comp.get("venue") or {}).get("fullName")})
    return out


games = []
for si, (a, b) in enumerate(SEASONS):
    d0, d1 = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    days = [d0 + dt.timedelta(days=i) for i in range((d1 - d0).days + 1)]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(lambda d: day_games(d, si), days):
            games.extend(res)
seen = set()
games = [g for g in games if not (g["id"] in seen or seen.add(g["id"]))]
print(SPORT, "finals", len(games), "neutral", sum(g["neutral"] for g in games))

# ---- team homes: the city of each team's real (non-neutral) home games ----
cnt = collections.defaultdict(collections.Counter)
for g in games:
    if not g["neutral"] and g["city"] and g["state"]:
        cnt[g["home"]][(g["city"], g["state"])] += 1
homes = {}
for tid, c in cnt.items():
    (city, st), n = c.most_common(1)[0]
    loc = geo.locate(city, st)
    if loc and n >= 2:
        homes[tid] = {"city": city, "state": geo.norm_state(st), "lat": round(loc[0], 3), "lon": round(loc[1], 3), "n": n}
json.dump(homes, open(f"shots/team_homes_{SPORT}.json", "w"), separators=(",", ":"))
print("team homes", len(homes))

# ---- joint ridge fit ----
teams = sorted({(g["season"], g["home"]) for g in games} | {(g["season"], g["away"]) for g in games})
tix = {t: i for i, t in enumerate(teams)}
nT = len(teams)


def neutral_P(g, scale):
    """scale: miles for the distance decay, or 'state' (venue in the team's home
    state) or 'drive' (within 400 miles)."""
    v = geo.locate(g["city"], g["state"])
    th, ta = homes.get(g["home"]), homes.get(g["away"])
    if v is None or not th or not ta:
        return 0.0, None, None
    dh = geo.miles(v, (th["lat"], th["lon"]))
    da = geo.miles(v, (ta["lat"], ta["lon"]))
    if scale == "state":
        vs = geo.norm_state(g["state"])
        return float(th["state"] == vs) - float(ta["state"] == vs), dh, da
    if scale == "drive":
        return float(dh < 400) - float(da < 400), dh, da
    return geo.proximity(dh, scale) - geo.proximity(da, scale), dh, da


def fit(scale, use_prox=True, lam=2.0, rows=None):
    rows = rows if rows is not None else games
    X = np.zeros((len(rows), nT + 2))
    y = np.zeros(len(rows))
    for i, g in enumerate(rows):
        X[i, tix[(g["season"], g["home"])]] = 1
        X[i, tix[(g["season"], g["away"])]] = -1
        X[i, nT] = 0.0 if g["neutral"] else 1.0
        if use_prox and g["neutral"]:
            X[i, nT + 1] = neutral_P(g, scale)[0]
        y[i] = g["hs"] - g["as"]
    pen = np.full(nT + 2, lam)
    pen[nT:] = 1e-6
    A = X.T @ X + np.diag(pen)
    beta = np.linalg.solve(A, X.T @ y)
    resid = y - X @ beta
    s2 = float(resid @ resid) / max(1, len(rows) - nT - 2)
    cov = s2 * np.linalg.inv(A)
    neu = np.array([g["neutral"] for g in rows])
    return {"hfa": round(float(beta[nT]), 2), "B": round(float(beta[nT + 1]), 2),
            "B_se": round(math.sqrt(max(0.0, float(cov[nT + 1, nT + 1]))), 2),
            "sse_neutral": round(float((resid[neu] ** 2).sum()), 1), "n_neutral": int(neu.sum()),
            "rmse_all": round(math.sqrt(float((resid ** 2).mean())), 3)}


base = fit(250, use_prox=False)
print("no proximity:", base)
results = {"base": base, "scales": {}}
for sc in (100, 150, 250, 400, 700, "state", "drive"):
    r = fit(sc)
    r["sse_gain"] = round(base["sse_neutral"] - r["sse_neutral"], 1)
    results["scales"][sc] = r
    print(f"scale {sc}:", r)
best = max((k for k in results["scales"] if isinstance(k, int)), key=lambda k: results["scales"][k]["sse_gain"])
results["best_scale"] = best
print("best scale", best)

# split check: same fit on each season alone
for si in range(len(SEASONS)):
    rows = [g for g in games if g["season"] == si]
    if sum(g["neutral"] for g in rows) >= 60:
        print(f"season {si}:", fit(best, rows=rows))
        results[f"season_{si}"] = fit(best, rows=rows)

# how often does it matter
P = [neutral_P(g, best) for g in games if g["neutral"]]
big = [p for p in P if abs(p[0]) >= 0.3]
print("neutral games with a usable P:", sum(1 for p in P if p[1] is not None), "| |P|>=0.3:", len(big))

# ---- does the market already price it? ----
B = results["scales"][best]["B"]


def close_line(eid):
    js = get(f"https://sports.core.api.espn.com/v2/sports/{LEAGUE}/events/{eid}/competitions/{eid}/odds", tries=2)
    items = [x for x in ((js or {}).get("items") or []) if "live" not in (((x.get("provider") or {}).get("name")) or "").lower()]
    items.sort(key=lambda x: {"100": 0, "58": 1}.get(str((x.get("provider") or {}).get("id")), 9))
    for x in items:
        h = x.get("homeTeamOdds") or {}
        v = ((h.get("close") or {}).get("pointSpread") or {}).get("american")
        try:
            v = float(str(v).replace("+", "")) if v not in (None, "", "EVEN") else (0.0 if v == "EVEN" else None)
        except ValueError:
            v = None
        if v is None and x.get("spread") is not None:
            v = float(x["spread"])
        if v is not None:
            return v
    return None


sample = [g for g in games if g["neutral"] and (abs(neutral_P(g, best)[0]) >= 0.15 or neutral_P(g, "state")[0] != 0)]
with ThreadPoolExecutor(max_workers=8) as ex:
    lines = list(ex.map(lambda g: close_line(g["id"]), sample))
xs, ys = [], []
for g, ln in zip(sample, lines):
    if ln is None:
        continue
    xs.append(neutral_P(g, best)[0])
    ys.append((g["hs"] - g["as"]) + ln)          # cover margin for the home side
st_x, st_y = [], []
for g, ln in zip(sample, lines):
    if ln is None:
        continue
    ps = neutral_P(g, "state")[0]
    if ps:
        st_x.append(ps)
        st_y.append((g["hs"] - g["as"]) + ln)
if st_x:
    cov = [(y > 0) if x > 0 else (y < 0) for x, y in zip(st_x, st_y) if y != 0]
    print("market check, in-state team:", {"n": len(st_x), "avg_cover_margin_instate": round(float(np.mean([x * y for x, y in zip(st_x, st_y)])), 2),
                                           "instate_cover_pct": round(100 * sum(cov) / len(cov), 1) if cov else None})
if len(xs) >= 30:
    xs, ys = np.array(xs), np.array(ys)
    slope = float((xs * ys).sum() / (xs * xs).sum())
    se = math.sqrt(float(((ys - slope * xs) ** 2).sum()) / (len(xs) - 1) / float((xs * xs).sum()))
    # cover rate of the closer team vs the close
    near_cover = [(y > 0) if x > 0 else (y < 0) for x, y in zip(xs, ys) if y != 0]
    results["market"] = {"n": len(xs), "slope_pts_per_P": round(slope, 2), "se": round(se, 2),
                         "near_team_cover_pct": round(100 * sum(near_cover) / len(near_cover), 1) if near_cover else None}
    print("market check:", results["market"])
else:
    print("market check: too few closing lines", len(xs))

# biggest examples
ex_rows = sorted(((neutral_P(g, best), g) for g in games if g["neutral"]), key=lambda t: -abs(t[0][0]))[:12]
for (p, dh, da), g in ex_rows:
    print(f"  {g['date']} {g['away_abbr']}@{g['home_abbr']} {g['as']}-{g['hs']} at {g['city']}, {g['state']}: "
          f"home {dh and round(dh)}mi away {da and round(da)}mi P={p:+.2f} -> {B * p:+.1f} pts")
for g in games:
    if g["neutral"] and {g["home_abbr"], g["away_abbr"]} & {"TTU", "UTAH"} and g["season"] == len(SEASONS) - 1:
        for sc in (best, "state", "drive"):
            p, dh, da = neutral_P(g, sc)
            print(f"  example {g['date']} {g['away_abbr']}@{g['home_abbr']} {g['as']}-{g['hs']} at {g['city']}, {g['state']} "
                  f"[{sc}] P={p:+.2f} home {dh and round(dh)}mi away {da and round(da)}mi")
json.dump(results, open(f"shots/prox_fit_{SPORT}.json", "w"), indent=1)
