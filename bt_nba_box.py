"""bt_nba_box.py — every completed NBA game of 2025-26 and 2026-27 to date
(scores, teams, neutral site) plus, for 2026-27, each team's box score: who
played, minutes, starter flag, did-not-play reason and the counting stats.
Writes shots/nba_box.json for a local walk-forward of how absences should move
the NBA margin (who actually sat is the ground truth; injury reports aren't
stored historically). Offline analysis only; never on the request path."""
import datetime as dt
import json
import os
from concurrent.futures import ThreadPoolExecutor

from espn_provider import SCOREBOARD, _get

SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"


def day(d):
    try:
        data = _get(SCOREBOARD["nba"], {"dates": d.strftime("%Y%m%d")})
    except Exception:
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
        out.append({"d": d.isoformat(), "id": str(ev.get("id")), "st": st,
                    "neu": bool(comp.get("neutralSite")),
                    "h": side["home"][0], "hn": side["home"][1], "a": side["away"][0],
                    "an": side["away"][1], "hs": side["home"][2], "as": side["away"][2]})
    return out


def _num(v):
    try:
        return float(str(v).split("-")[0]) if v not in (None, "", "--") else None
    except Exception:
        return None


def box(gid):
    try:
        data = _get(SUMMARY, {"event": gid})
    except Exception as e:
        return gid, {"err": str(e)[:120]}
    teams = {}
    for tb in ((data.get("boxscore") or {}).get("players") or []):
        tid = str(((tb.get("team") or {}).get("id")) or "")
        rows = []
        for blk in tb.get("statistics") or []:
            labels = [str(x).upper() for x in (blk.get("labels") or blk.get("names") or [])]
            for a in blk.get("athletes") or []:
                ath = a.get("athlete") or {}
                stats = a.get("stats") or []
                s = {labels[i]: stats[i] for i in range(min(len(labels), len(stats)))}
                pm = s.get("+/-")
                try:
                    pm = float(str(pm).replace("+", "")) if pm not in (None, "", "--") else None
                except Exception:
                    pm = None
                rows.append({
                    "pid": str(ath.get("id") or ""), "n": ath.get("displayName"),
                    "pos": ((ath.get("position") or {}).get("abbreviation")),
                    "st": bool(a.get("starter")), "dnp": bool(a.get("didNotPlay")),
                    "why": a.get("reason") or "",
                    "min": _num(s.get("MIN")), "pts": _num(s.get("PTS")), "reb": _num(s.get("REB")),
                    "ast": _num(s.get("AST")), "stl": _num(s.get("STL")), "blk": _num(s.get("BLK")),
                    "to": _num(s.get("TO")), "pm": pm,
                    "fga": _num((s.get("FG") or "0-0").split("-")[1] if "-" in str(s.get("FG") or "") else None),
                    "fta": _num((s.get("FT") or "0-0").split("-")[1] if "-" in str(s.get("FT") or "") else None),
                })
        teams[tid] = rows
    return gid, teams


def main():
    days = []
    for a, b in (("2025-10-01", "2026-06-30"), ("2026-10-01", dt.date.today().isoformat())):
        d0, d1 = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
        while d0 <= d1:
            days.append(d0)
            d0 += dt.timedelta(days=1)
    with ThreadPoolExecutor(8) as ex:
        games = [g for gs in ex.map(day, days) for g in gs]
    cur = [g["id"] for g in games if g["d"] >= "2026-10-01"]
    with ThreadPoolExecutor(8) as ex:
        boxes = dict(ex.map(box, cur))
    bad = [k for k, v in boxes.items() if not v or "err" in v]
    os.makedirs("shots", exist_ok=True)
    json.dump({"games": games, "box": boxes}, open("shots/nba_box.json", "w"))
    print("games", len(games), "2026-27", len(cur), "boxes", len(boxes) - len(bad), "missing", len(bad))
    k = next((k for k, v in boxes.items() if v and "err" not in v), None)
    if k:
        t = next(iter(boxes[k]))
        print("sample", k, t, boxes[k][t][:2])


if __name__ == "__main__":
    main()
