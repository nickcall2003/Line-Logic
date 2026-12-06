"""
matchup.py — the pre-game stat sheet for a team game: both teams' season
numbers side by side, with national ranks where we can compute them honestly.

  * Ranked rows (points scored, points allowed, scoring margin) come from every
    final this season that trends.py already keeps on the volume, ranked across
    every team in the league with 3+ games.
  * Detail rows (shooting, rebounding, turnovers; yards, third downs, turnover
    margin; shots, save %, power play...) come from ESPN's team season
    statistics, cached 6 hours per team. These have no league rank, so the page
    just marks the better side.
"""
from __future__ import annotations

import threading
import time

PATHS = {"nba": "basketball/nba", "wnba": "basketball/wnba", "ncaab": "basketball/mens-college-basketball",
         "wncaab": "basketball/womens-college-basketball", "nfl": "football/nfl",
         "ncaaf": "football/college-football", "nhl": "hockey/nhl"}
KIND = {"nba": "hoops", "wnba": "hoops", "ncaab": "hoops", "wncaab": "hoops",
        "nfl": "football", "ncaaf": "football", "nhl": "hockey"}

# (label, key or (numerator, denominator), higher_is_better, decimals, suffix)
ROWS = {
    "hoops": [
        ("Field goal %", "offensive.fieldGoalPct", 1, 1, "%"),
        ("3-point %", "offensive.threePointFieldGoalPct", 1, 1, "%"),
        ("3-pointers made", "offensive.avgThreePointFieldGoalsMade", 1, 1, ""),
        ("Free throw %", "offensive.freeThrowPct", 1, 1, "%"),
        ("Rebounds", "general.avgRebounds", 1, 1, ""),
        ("Offensive rebounds", "offensive.avgOffensiveRebounds", 1, 1, ""),
        ("Assists", "offensive.avgAssists", 1, 1, ""),
        ("Turnovers", "offensive.avgTurnovers", -1, 1, ""),
        ("Steals", "defensive.avgSteals", 1, 1, ""),
        ("Blocks", "defensive.avgBlocks", 1, 1, ""),
    ],
    "football": [
        ("Yards per game", "passing.yardsPerGame", 1, 1, ""),
        ("Passing yards / game", "passing.passingYardsPerGame", 1, 1, ""),
        ("Rushing yards / game", "rushing.rushingYardsPerGame", 1, 1, ""),
        ("Yards per play", ("rushing.totalYards", "rushing.totalOffensivePlays"), 1, 2, ""),
        ("3rd-down conversion", "miscellaneous.thirdDownConvPct", 1, 1, "%"),
        ("Turnover margin", "miscellaneous.turnOverDifferential", 1, 0, ""),
        ("Takeaways", "miscellaneous.totalTakeaways", 1, 0, ""),
        ("Giveaways", "miscellaneous.totalGiveaways", -1, 0, ""),
        ("Sacks (defense)", "defensive.sacks", 1, 0, ""),
        ("Penalty yards / game", ("miscellaneous.totalPenaltyYards", "passing.teamGamesPlayed"), -1, 1, ""),
    ],
    "hockey": [
        ("Goals per game", ("offensive.goals", "general.games"), 1, 2, ""),
        ("Goals against / game", "defensive.avgGoalsAgainst", -1, 2, ""),
        ("Shots per game", ("offensive.shotsTotal", "general.games"), 1, 1, ""),
        ("Shots against / game", ("defensive.shotsAgainst", "general.games"), -1, 1, ""),
        ("Shooting %", "offensive.shootingPct", 1, 1, "%"),
        ("Save %", "defensive.savePct", 1, 3, ""),
        ("Power-play goals", "offensive.powerPlayGoals", 1, 0, ""),
        ("Faceoff %", "offensive.faceoffPercent", 1, 1, "%"),
    ],
}
_STATS: dict = {}
_TABLE: dict = {}
_lock = threading.Lock()


def team_stats(sport, tid):
    """{'category.name': float} from ESPN team season statistics (6h cache)."""
    k = (sport, str(tid))
    c = _STATS.get(k)
    if c and time.time() - c[0] < 6 * 3600:
        return c[1]
    from espn_provider import _get
    out = {}
    try:
        d = _get(f"https://site.api.espn.com/apis/site/v2/sports/{PATHS[sport]}/teams/{tid}/statistics")
        for cat in ((d.get("results") or {}).get("stats") or {}).get("categories") or []:
            for s in cat.get("stats") or []:
                v = s.get("value")
                if isinstance(v, (int, float)):
                    out.setdefault(f"{cat.get('name')}.{s.get('name')}", float(v))
    except Exception as e:
        print(f"[matchup] {sport} {tid} stats failed: {e}")
        if c:
            return c[1]
    _STATS[k] = (time.time(), out)
    return out


def _val(st, key):
    if isinstance(key, tuple):
        a, b = st.get(key[0]), st.get(key[1])
        return (a / b) if (a is not None and b) else None
    return st.get(key)


def league_table(sport):
    """Every team's points for/against and margin per game this season, from
    the finals trends.py keeps (30-minute cache)."""
    c = _TABLE.get(sport)
    if c and time.time() - c[0] < 1800:
        return c[1]
    import trends
    agg = {}
    if sport in trends.SPORTS:
        for d in trends._dates(sport):
            for g in trends.day(sport, d, fetch_ok=False) or []:
                for me, op in ((g["home"], g["away"]), (g["away"], g["home"])):
                    a = agg.setdefault(me["id"], {"g": 0, "pf": 0, "pa": 0})
                    a["g"] += 1
                    a["pf"] += me["score"]
                    a["pa"] += op["score"]
    tab = {}
    # college: lower-division teams show up with a few games against D1/FBS
    # opponents; once the season is underway, require 5 games to be ranked
    most = max((a["g"] for a in agg.values()), default=0)
    need = 5 if (sport in ("ncaab", "wncaab", "ncaaf") and most >= 8) else 3
    for tid, a in agg.items():
        if a["g"] >= need:
            tab[tid] = {"g": a["g"], "pf": a["pf"] / a["g"], "pa": a["pa"] / a["g"],
                        "margin": (a["pf"] - a["pa"]) / a["g"]}

    def ranks(key, rev):
        order = sorted(tab, key=lambda t: tab[t][key], reverse=rev)
        return {t: i + 1 for i, t in enumerate(order)}
    rk = {"pf": ranks("pf", True), "pa": ranks("pa", False), "margin": ranks("margin", True)}
    out = {"teams": tab, "ranks": rk, "n": len(tab)}
    _TABLE[sport] = (time.time(), out)
    return out


def matchup(sport, home_id, away_id):
    if sport not in PATHS:
        return {"error": "unsupported sport"}
    unit = "goals" if sport == "nhl" else "points"
    ranked = []
    lt = league_table(sport)
    if lt["n"]:
        for key, label, hib in (("pf", f"{unit.capitalize()} scored / game", 1),
                                ("pa", f"{unit.capitalize()} allowed / game", -1),
                                ("margin", "Scoring margin", 1)):
            row = {"label": label, "n": lt["n"], "higher_better": hib == 1}
            for side, tid in (("home", str(home_id)), ("away", str(away_id))):
                t = lt["teams"].get(tid)
                row[side] = ({"v": round(t[key], 1), "rank": lt["ranks"][key].get(tid), "g": t["g"]} if t else None)
            if row["home"] or row["away"]:
                ranked.append(row)
    sh, sa = team_stats(sport, home_id), team_stats(sport, away_id)
    rows = []
    for label, key, hib, dec, suf in ROWS[KIND[sport]]:
        hv, av = _val(sh, key), _val(sa, key)
        if hv is None and av is None:
            continue
        better = ""
        if hv is not None and av is not None and abs(hv - av) > 1e-9:
            better = "home" if (hv > av) == (hib == 1) else "away"
        fmt = lambda v: None if v is None else (f"{v:.{dec}f}{suf}" if dec else f"{v:+.0f}" if "margin" in label else f"{v:.0f}{suf}")
        rows.append({"label": label, "home": fmt(hv), "away": fmt(av), "better": better})
    return {"sport": sport, "ranked": ranked, "rows": rows,
            "source": "Ranks: every final this season, across every team with enough games to rank. Detail: ESPN team season stats."}
