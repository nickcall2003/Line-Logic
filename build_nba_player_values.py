"""build_nba_player_values.py — what each NBA player is worth when he sits,
from this season's ESPN box scores. Writes nba_player_values.json, which
injuries.py reads to move the NBA margin for players listed OUT.

Value, per player, from his team's last 15 games:
    production per game  = PTS + 0.7 AST + 0.35 REB + STL + 0.7 BLK - TO
                           - 0.4 FGA - 0.2 FTA       (a Game Score-style proxy)
    value (points)       = avg minutes x max(0, production/min - 0.40)
0.40 a minute is roughly what the bench man who takes the minutes produces, so
a role player is worth little and a star a lot. miss_streak = how many of the
team's most recent games he has already missed; the ratings have absorbed part
of a long absence, so injuries.py decays the value by exp(-streak/4).

Walk-forward check (Dec 27 2026, bt_nba_box.py, every graded game since the
Dec 5 rebuild): adding 0.4 x (away value out - home value out), each side
capped smoothly at 12, cut the margin error from 11.53 to 11.44 points (the
opening line: 11.60) and took the model's side against the opener from 71-63
to 77-57.

Offline (GitHub Actions); the live server only reads the file.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import statistics as S
import sys
from concurrent.futures import ThreadPoolExecutor

from espn_provider import SCOREBOARD, _get

SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
LOOKBACK_DAYS = int(os.environ.get("NBA_PV_DAYS", "40"))
TEAM_GAMES = 15
REPL_PER_MIN = 0.40
MIN_MIN = 15.0


def _num(v):
    try:
        return float(str(v).split("-")[0]) if v not in (None, "", "--") else None
    except Exception:
        return None


def _att(v):
    try:
        return float(str(v).split("-")[1])
    except Exception:
        return 0.0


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
        if ((ev.get("season") or {}).get("type")) not in (2, 3, 5):
            continue
        teams = [str(((c.get("team") or {}).get("id")) or "") for c in comp.get("competitors") or []]
        out.append({"d": d.isoformat(), "id": str(ev.get("id")), "teams": teams})
    return out


def box(gid):
    try:
        data = _get(SUMMARY, {"event": gid})
    except Exception:
        return gid, None
    teams = {}
    for tb in ((data.get("boxscore") or {}).get("players") or []):
        tm = tb.get("team") or {}
        tid = str(tm.get("id") or "")
        rows = []
        for blk in tb.get("statistics") or []:
            labels = [str(x).upper() for x in (blk.get("labels") or blk.get("names") or [])]
            for a in blk.get("athletes") or []:
                ath = a.get("athlete") or {}
                st = a.get("stats") or []
                s = {labels[i]: st[i] for i in range(min(len(labels), len(st)))}
                mins = _num(s.get("MIN"))
                if a.get("didNotPlay") or not mins:
                    continue
                prod = ((_num(s.get("PTS")) or 0) + 0.7 * (_num(s.get("AST")) or 0)
                        + 0.35 * (_num(s.get("REB")) or 0) + (_num(s.get("STL")) or 0)
                        + 0.7 * (_num(s.get("BLK")) or 0) - (_num(s.get("TO")) or 0)
                        - 0.4 * _att(s.get("FG")) - 0.2 * _att(s.get("FT")))
                rows.append({"pid": str(ath.get("id") or ""), "n": ath.get("displayName") or "",
                             "min": mins, "prod": prod})
        teams[tid] = {"abbr": tm.get("abbreviation"), "name": tm.get("displayName"), "rows": rows}
    return gid, teams


def build(out_path="nba_player_values.json"):
    today = dt.date.today()
    days = [today - dt.timedelta(days=i) for i in range(LOOKBACK_DAYS, 0, -1)]
    with ThreadPoolExecutor(8) as ex:
        games = sorted((g for gs in ex.map(day, days) for g in gs), key=lambda g: (g["d"], g["id"]))
    with ThreadPoolExecutor(8) as ex:
        boxes = dict(ex.map(box, [g["id"] for g in games]))
    ok = {k: v for k, v in boxes.items() if v}
    if len(ok) < 0.8 * max(1, len(games)):
        sys.exit(f"[pv] only {len(ok)} of {len(games)} box scores: refusing to write")
    team_games, tinfo = {}, {}
    for g in games:
        b = ok.get(g["id"])
        if not b:
            continue
        for tid, t in b.items():
            team_games.setdefault(tid, []).append((g["d"], {r["pid"]: r for r in t["rows"]}))
            tinfo[tid] = (t["abbr"], t["name"])
    # where each player played last (trades): his current team is the last one
    last_team = {}
    for tid, gl in team_games.items():
        for d, rows in gl:
            for pid, r in rows.items():
                if pid not in last_team or d >= last_team[pid][0]:
                    last_team[pid] = (d, tid, r["n"])
    players = {}
    for tid, gl in team_games.items():
        recent = gl[-TEAM_GAMES:]
        seen = {}
        for d, rows in recent:
            for pid, r in rows.items():
                seen.setdefault(pid, []).append(r)
        for pid, rs in seen.items():
            if last_team.get(pid, (None, tid))[1] != tid or len(rs) < 3:
                continue
            am = S.mean(r["min"] for r in rs)
            if am < MIN_MIN:
                continue
            prod = S.mean(r["prod"] for r in rs)
            val = am * max(0.0, prod / am - REPL_PER_MIN)
            streak = 0
            for d, rows in reversed(recent):
                if pid in rows:
                    break
                streak += 1
            players[pid] = {"name": rs[-1]["n"], "team_id": tid, "team": tinfo[tid][0],
                            "games": len(rs), "min": round(am, 1), "prod": round(prod, 1),
                            "value": round(val, 2), "miss_streak": streak}
    out = {"updated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
           "through": games[-1]["d"] if games else None, "games": len(ok),
           "repl_per_min": REPL_PER_MIN, "team_games": TEAM_GAMES, "players": players}
    with open(out_path, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    top = sorted(players.values(), key=lambda p: -p["value"])[:8]
    print(f"[pv] {len(players)} players from {len(ok)} games through {out['through']}; top: "
          + ", ".join(f"{p['name']} {p['value']}" for p in top))
    return out


if __name__ == "__main__":
    build(os.environ.get("NBA_PV_PATH", "nba_player_values.json"))
