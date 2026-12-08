"""bt_nba_fetch.py — every completed NBA game (regular season + playoffs) for
2025-26 and 2026-27 to date from ESPN: date, event id, home/away team ids,
scores, neutral site, season type. Writes shots/nba_games.json for a local
walk-forward of the power ratings against the live ATS log."""
import datetime as dt, json, os
from concurrent.futures import ThreadPoolExecutor
from espn_provider import SCOREBOARD, _get

def day(d):
    try:
        data = _get(SCOREBOARD["nba"], {"dates": d.strftime("%Y%m%d")})
    except Exception as e:
        return []
    out = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        if not (((comp.get("status") or {}).get("type") or {}).get("completed")):
            continue
        st = ((ev.get("season") or {}).get("type"))
        side = {}
        for c in comp.get("competitors") or []:
            t = c.get("team") or {}
            try:
                sc = int(float(c.get("score")))
            except Exception:
                sc = None
            side[c.get("homeAway")] = (str(t.get("id")), t.get("displayName"), sc)
        if "home" not in side or "away" not in side or side["home"][2] is None:
            continue
        v = (comp.get("venue") or {}).get("address") or {}
        out.append({"d": d.isoformat(), "id": str(ev.get("id")), "st": st, "neu": bool(comp.get("neutralSite")),
                    "h": side["home"][0], "hn": side["home"][1], "a": side["away"][0], "an": side["away"][1],
                    "hs": side["home"][2], "as": side["away"][2], "city": v.get("city"), "state": v.get("state")})
    return out

days = []
for a, b in (("2025-10-01", "2026-06-30"), ("2026-10-01", dt.date.today().isoformat())):
    d0, d1 = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    while d0 <= d1:
        days.append(d0); d0 += dt.timedelta(days=1)
with ThreadPoolExecutor(8) as ex:
    games = [g for gs in ex.map(day, days) for g in gs]
os.makedirs("shots", exist_ok=True)
json.dump(games, open("shots/nba_games.json", "w"))
print("games", len(games), "by season type", {t: sum(1 for g in games if g["st"] == t) for t in (1, 2, 3, 5)})
