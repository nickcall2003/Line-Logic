"""
injuries.py
-----------
Per-player injury impact, summed per team, applied as a rating adjustment on top
of whatever model produced a game's prediction. Pulls ESPN's public injuries
feed, weights each OUT/limited player by their individual value (position-based,
sport-specific) scaled by how likely they are to miss the game, sums per team,
caps it, and converts the home-vs-away difference into a probability nudge.

Lookups work by ESPN team id, normalized team name, OR abbreviation, so this
serves every provider regardless of which id space it uses (espn_provider keys
by id; nhl_games by ESPN id; mlb_provider by team name).

Value is position-based: genuinely accurate where position maps to value (NFL
quarterback, NHL goalie); for the NBA it's a sensible floor we can later refine
with usage/stat data. Baseball is pitching-dominated and the day's starter is
handled separately, so MLB injury weights are deliberately light.
"""

from __future__ import annotations

import os

import math
import re
import time

import espn_provider as _ep

# --- per-position value, in Elo points, if the player is fully OUT -----------
_POS = {
    # Football: the QB is the one position that moves a line by a touchdown-ish
    # amount, and only if he is the STARTER (see _QB_SHARE). Everyone else is worth
    # roughly half a point to a point and a half, and their total is capped
    # (_OTHER_CAP) so a long injury list can't swing a game by 10 points.
    "nfl": {"QB": 130, "RB": 14, "WR": 18, "TE": 10, "LT": 14, "RT": 10, "OT": 12,
            "G": 6, "OG": 6, "C": 8, "OL": 7, "DE": 14, "EDGE": 14, "DT": 10,
            "NT": 8, "LB": 8, "ILB": 8, "OLB": 10, "CB": 14, "S": 9, "FS": 9,
            "SS": 9, "DB": 9, "K": 4, "P": 2, "LS": 1, "FB": 3, "_": 7},
    "nba": {"PG": 55, "SG": 50, "SF": 50, "PF": 48, "C": 50, "G": 52, "F": 49, "_": 45},
    # Hockey: the starting goalie is already in the NHL model (probable starter's
    # save %), so an injured goalie here is mostly a backup. Skaters are small:
    # even a star is a few percent of win probability.
    "nhl": {"G": 8, "C": 10, "LW": 9, "RW": 9, "D": 9, "F": 9, "_": 8},
    "ncaaf": {"QB": 110, "RB": 10, "WR": 12, "TE": 7, "DE": 10, "EDGE": 10,
              "CB": 10, "S": 7, "LB": 6, "OL": 6, "K": 3, "_": 6},
    "ncaab": {"G": 45, "F": 42, "C": 44, "_": 40},
    "wncaab": {"G": 45, "F": 42, "C": 44, "_": 40},
    # baseball: pitching dominates and the starter is handled elsewhere, so keep
    # these light -- this only nudges for notable position players / pen arms out.
    "mlb": {"SP": 22, "P": 12, "RP": 10, "C": 16, "1B": 14, "2B": 14, "3B": 14,
            "SS": 16, "LF": 14, "CF": 16, "RF": 14, "DH": 14, "OF": 14, "IF": 13, "_": 12},
}
# Cap on everything except the QB, per team (Elo pts).
_OTHER_CAP = {"nfl": 70.0, "ncaaf": 60.0}
_QB_SPORTS = ("nfl", "ncaaf")
_QB_SHARE = {}                  # sport -> {normalized QB name: share of team pass attempts vs its top QB}
_QB_UNKNOWN = 0.1               # QB with no passes this season = a backup

# ESPN injuries endpoints for sports NOT in espn_provider.SCOREBOARD
_EXTRA_URL = {
    "nhl": "https://site.web.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries",
    "mlb": "https://site.web.api.espn.com/apis/site/v2/sports/baseball/mlb/injuries",
}

# --- how likely the player is to actually miss, by ESPN status ----------------
_STATUS = {
    "out": 1.0, "injured reserve": 1.0, "ir": 1.0, "suspension": 1.0,
    "60-day-il": 1.0, "15-day-il": 1.0, "10-day-il": 1.0, "day-to-day": 0.25,
    "doubtful": 0.7, "questionable": 0.4, "game-time decision": 0.5, "probable": 0.1,
    "active": 0.0,
}

_MAX_TEAM = {"mlb": 80.0, "nba": 170.0, "wnba": 170.0, "nhl": 70.0}   # everything else below
_MAX_DEFAULT = 230.0

# --- how long an absence has already been "priced in" by the team rating -------
# Team ratings (Elo, efficiency, EPA) learn from games played without the injured
# player, so a man who has been out a month is mostly already in the number.
# Counting him at full value again double-counts. Each absence decays from the
# day we first saw it (or the feed's last-update date, whichever is earlier) with
# a sport-specific half-life, floored so long absences still nudge a little.
_HALF_LIFE_DAYS = {"nfl": 35, "ncaaf": 35, "nba": 24, "wnba": 24, "ncaab": 28,
                   "wncaab": 28, "nhl": 28, "mlb": 30}
_AGE_FLOOR = 0.25
_AGE_GRACE = 3                   # days at full weight before decay starts
_SEEN_PATH = "/data/injury_seen.json"
_seen = None                     # {"sport:name": {"first": iso, "last": iso}}
# A player missing from a loaded usage map (top-350 scorers) is a deep-bench
# player or has not played all season -- either way not a full-value loss.
_USAGE_MISSING = 0.35
_TTL = 900                       # 15 min: a status change should move the number fast
_cache = {}
_USAGE = {}                      # sport -> {normalized player name: value multiplier}


def load_usage(sport):
    """Load a per-player value multiplier map (e.g. NBA scoring usage) so injured
    stars cost more than bench players. Absent -> everyone scales by 1.0."""
    import json
    try:
        with open(f"/data/{sport}_usage.json") as f:
            d = json.load(f)
        _USAGE[sport] = {k: float(v) for k, v in (d.get("usage") or {}).items()}
        _load_gp(sport, d)
    except Exception:
        _USAGE[sport] = {}
    return len(_USAGE.get(sport) or {})


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower().replace("&", "and"))


def _inj_url(sport):
    base = _ep.SCOREBOARD.get(sport)
    if base:
        return base.replace("/scoreboard", "/injuries")
    return _EXTRA_URL.get(sport)


# NFL "questionable" players suit up roughly three times in four; "doubtful"
# almost never does.
_STATUS_SPORT = {"nfl": {"questionable": 0.25, "doubtful": 0.8},
                 "ncaaf": {"questionable": 0.3, "doubtful": 0.8}}


def _status_factor(s, sport=None):
    s = (s or "").strip().lower()
    ov = _STATUS_SPORT.get(sport) or {}
    if s in ov:
        return ov[s]
    if s in _STATUS:
        return _STATUS[s]
    for k, v in _STATUS.items():
        if k in s:
            return v
    return 0.3


_GP = {}                         # sport -> (gp by name, team by name, team games by team)
_DAYS_PER_GAME = {"nfl": 7.0, "ncaaf": 7.0, "nba": 2.1, "wnba": 2.5, "nhl": 2.2}


def _load_gp(sport, d):
    """Pick up games-played info saved alongside a usage/QB map."""
    try:
        gp = {k: float(v) for k, v in (d.get("gp") or {}).items()}
        tm = dict(d.get("team_of") or {})
        tg = {k: float(v) for k, v in (d.get("team_gp") or {}).items()}
        if gp and tm and tg:
            old = _GP.get(sport) or ({}, {}, {})
            _GP[sport] = ({**old[0], **gp}, {**old[1], **tm}, {**old[2], **tg})
    except Exception:
        pass


def _missed_games(sport, name):
    """Games the player's team has played without him this season (0 if unknown)."""
    g = _GP.get(sport)
    if not g or not name:
        return 0.0
    k = _norm(name)
    if k not in g[0] or k not in g[1]:
        return 0.0
    return max(0.0, g[2].get(g[1][k], 0.0) - g[0][k])


def load_qb(sport):
    import json
    try:
        with open(f"/data/{sport}_qb.json") as f:
            d = json.load(f)
        _QB_SHARE[sport] = {k: float(v) for k, v in (d.get("qb") or {}).items()}
        _load_gp(sport, d)
    except Exception:
        _QB_SHARE[sport] = {}
    return len(_QB_SHARE.get(sport) or {})


def build_qb(sport="nfl", season=None):
    """Who actually starts at QB: each QB's season pass attempts as a share of his
    team's busiest QB. Writes /data/{sport}_qb.json. Returns (n, season)."""
    import datetime as _dt, json
    lg = {"nfl": "nfl", "ncaaf": "college-football"}.get(sport)
    if not lg:
        return 0, None
    t = _dt.date.today()
    yr = season or (t.year if t.month >= 8 else t.year - 1)
    url = f"https://site.web.api.espn.com/apis/common/v3/sports/football/{lg}/statistics/byathlete"
    rows = []
    for page in range(1, 5):
        d = _ep._get(url, {"region": "us", "lang": "en", "isqualified": "false", "page": page,
                           "limit": 100, "category": "offense:passing",
                           "sort": "passing.passingYards:desc", "season": yr, "seasontype": 2})
        aths = d.get("athletes") or []
        for r in aths:
            a = r.get("athlete") or {}
            att, gp = None, None
            for c in (r.get("categories") or []):
                v = c.get("values") or []
                if c.get("name") == "passing":
                    att = v[1] if len(v) > 1 else None
                elif c.get("name") == "general" and v:
                    gp = v[0]
            team = a.get("teamShortName") or ((a.get("teams") or [{}])[0].get("abbreviation"))
            if a.get("displayName") and att is not None and team:
                rows.append((_norm(a["displayName"]), str(team).upper(), float(att or 0),
                             float(gp) if gp is not None else None))
        pg = d.get("pagination") or {}
        if not aths or page >= int(pg.get("pages") or 1):
            break
    top, tgp = {}, {}
    for n, tm, att, gp in rows:
        top[tm] = max(top.get(tm, 0.0), att)
    qb = {n: round(max(_QB_UNKNOWN, min(1.0, att / top[tm])) if top.get(tm) else _QB_UNKNOWN, 3)
          for n, tm, att, gp in rows}
    gpm = {n: gp for n, tm, att, gp in rows if gp is not None}
    team_of = {n: tm for n, tm, att, gp in rows}
    for n, tm, att, gp in rows:
        if gp is not None:
            tgp[tm] = max(tgp.get(tm, 0.0), gp)
    if len(qb) >= 20:
        d = {"sport": sport, "season": yr, "qb": qb, "gp": gpm, "team_of": team_of, "team_gp": tgp}
        with open(f"/data/{sport}_qb.json", "w") as f:
            json.dump(d, f)
        _QB_SHARE[sport] = qb
        _load_gp(sport, d)
    return len(qb), yr


def _player_value(sport, pos, status, name=None):
    table = _POS.get(sport, {})
    base = table.get((pos or "").upper(), table.get("_", 25))
    if sport in _QB_SPORTS and (pos or "").upper() == "QB":
        qm = _QB_SHARE.get(sport)
        if qm is None:
            load_qb(sport)
            qm = _QB_SHARE.get(sport)
        # Without the starter map, assume a listed QB is a backup unless he's the
        # only thing we know -- a half-weight hedge.
        share = (qm.get(_norm(name), _QB_UNKNOWN) if qm else 0.5)
        return base * _status_factor(status, sport) * share
    mult = 1.0
    um = _USAGE.get(sport)
    if um is None:                      # lazy-load once per process
        load_usage(sport)
        um = _USAGE.get(sport)
    if um and name:
        mult = um.get(_norm(name), _USAGE_MISSING if len(um) >= 150 else 1.0)
    return base * _status_factor(status, sport) * mult


def _load_seen():
    global _seen
    if _seen is None:
        import json
        try:
            with open(_SEEN_PATH) as f:
                _seen = json.load(f) or {}
        except Exception:
            _seen = {}
    return _seen


def _save_seen():
    import json, os
    try:
        tmp = _SEEN_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_seen or {}, f)
        os.replace(tmp, _SEEN_PATH)
    except Exception:
        pass


def _age_weight(sport, name, upd, today=None, min_days=0.0):
    """Weight in [floor, 1] for how much of this absence is NOT yet in the team
    rating. `upd` = the feed's last-update date string (absence began on or
    before it). Records first-seen so the decay survives restarts."""
    import datetime as _dt
    today = today or _dt.date.today()
    seen = _load_seen()
    key = f"{sport}:{_norm(name)}"
    cand = today
    try:
        if upd:
            cand = min(today, _dt.date.fromisoformat(str(upd)[:10]))
    except Exception:
        pass
    rec = seen.get(key) or {}
    first = None
    try:
        first = _dt.date.fromisoformat(rec.get("first", "")[:10]) if rec.get("first") else None
        last = _dt.date.fromisoformat(rec.get("last", "")[:10]) if rec.get("last") else None
        if last and (today - last).days > 6:      # dropped off the report -> new absence
            first = None
    except Exception:
        first = None
    start = min(first, cand) if first else cand
    if min_days and min_days > 0:
        start = min(start, today - _dt.timedelta(days=int(min_days)))
    seen[key] = {"first": start.isoformat(), "last": today.isoformat()}
    days = max(0, (today - start).days - _AGE_GRACE)
    hl = _HALF_LIFE_DAYS.get(sport, 28)
    return max(_AGE_FLOOR, 0.5 ** (days / hl)), (today - start).days


def _nfl_starter(sport, team_id):
    """Today's starting QB and his cost from nfl_qb.py, or None (then QBs are
    priced off the injury report alone, as before)."""
    if sport != "nfl" or not team_id:
        return None
    try:
        import nfl_qb
        return nfl_qb.for_team(team_id)
    except Exception:
        return None


def _same_qb(name, rec):
    import nfl_qb
    return nfl_qb.norm(name) == nfl_qb.norm(rec.get("starter"))


def _prune_seen(today=None):
    import datetime as _dt
    today = today or _dt.date.today()
    seen = _load_seen()
    for k in [k for k, v in seen.items()
              if (today - _dt.date.fromisoformat((v.get("last") or "1970-01-01")[:10])).days > 60]:
        seen.pop(k, None)


def _build(sport):
    url = _inj_url(sport)
    if not url:
        return {"by_id": {}, "by_name": {}, "by_abbr": {}}
    try:
        data = _ep._get(url, {})
    except Exception:
        if sport != "ncaaf":
            return {"by_id": {}, "by_name": {}, "by_abbr": {}}
        data = {}                       # bowl absences still apply without ESPN's feed
    cap = _MAX_TEAM.get(sport, _MAX_DEFAULT)
    by_id, by_name, by_abbr = {}, {}, {}
    keys = {}
    for blk in (data.get("injuries") or []):
        # ESPN moved the team fields up onto the block itself ({id, displayName,
        # injuries:[...]}); older payloads nested them under "team".  Read both,
        # and borrow the abbreviation from an athlete's team when the block lacks it.
        team = blk.get("team") or {}
        items = blk.get("injuries") or blk.get("items") or []
        ath_team = {}
        for it in items:
            ath_team = ((it.get("athlete") or {}).get("team") or {})
            if ath_team:
                break
        tid = str(team.get("id") or blk.get("id") or ath_team.get("id") or "")
        tname = (team.get("displayName") or team.get("name") or blk.get("displayName")
                 or ath_team.get("displayName") or "")
        tabbr = (team.get("abbreviation") or blk.get("abbreviation")
                 or ath_team.get("abbreviation") or "")
        pen = 0.0
        other = 0.0
        notable = []
        uncertain = []
        outs = []                           # every player ruled out/doubtful (NBA box values)
        nqb = _nfl_starter(sport, tid)      # who really starts, from the depth chart
        for it in items:
            ath = it.get("athlete") or {}
            pos = ((ath.get("position") or {}).get("abbreviation")
                   or (ath.get("position") or {}).get("name") or "")
            status = (it.get("status") or (it.get("type") or {}).get("description")
                      or (it.get("details") or {}).get("type") or "")
            val = _player_value(sport, pos, status, ath.get("displayName"))
            if sport == "nba" and ath.get("displayName") and _status_factor(status, sport) >= 0.7:
                outs.append([ath["displayName"], round(_status_factor(status, sport), 2)])
            full = _player_value(sport, pos, "out", ath.get("displayName"))
            if full >= _KEY.get(sport, 999) and ath.get("displayName"):
                keys[ath["displayName"]] = {"status": status, "team": tabbr, "tid": tid, "pos": pos}
            if val <= 0:
                continue
            if _uncertain(status):
                if full >= _KEY.get(sport, 999):
                    uncertain.append({"name": ath.get("displayName", "?"), "pos": pos, "status": status,
                                      "full": round(full)})
            md = 0.0
            if _status_factor(status, sport) >= 0.7:
                # Season games the team has already played without him: the
                # rating has seen those, whatever the feed's last-update date says.
                md = _missed_games(sport, ath.get("displayName")) * _DAYS_PER_GAME.get(sport, 3.0)
            aw, days_out = _age_weight(sport, ath.get("displayName") or "", it.get("date"),
                                       min_days=md)
            if nqb and pos.upper() == "QB" and not _same_qb(ath.get("displayName"), nqb):
                # The new starter's cost (added below) already covers every QB
                # who isn't playing; the name stays on the list at no charge.
                if _status_factor(status, sport) >= 0.7 and full >= _KEY["nfl"]:
                    notable.append({"name": ath.get("displayName", "?"), "pos": pos, "status": status,
                                    "impact": 0, "days": days_out, "priced_in": 1.0})
                continue
            val *= aw
            if sport in _OTHER_CAP and pos.upper() != "QB":
                room = max(0.0, _OTHER_CAP[sport] - other)
                val = min(val, room)
                other += val
            pen += val
            if val >= {"nhl": 5, "nfl": 8, "ncaaf": 8}.get(sport, 12):
                notable.append({"name": ath.get("displayName", "?"), "pos": pos,
                                "status": status, "impact": round(val),
                                "days": days_out, "priced_in": round(1 - aw, 2)})
        if nqb and nqb.get("cost"):
            pen += nqb["cost"]
            dup = next((x for x in notable if x["pos"] == "QB" and _same_qb(x["name"], nqb)), None)
            if dup:                          # new starter who is also questionable: one line
                dup["impact"] = round(dup["impact"] + nqb["cost"])
            else:
                notable.append({"name": nqb["starter"], "pos": "QB",
                                "status": "1st start" if not nqb.get("own_starts") else "New starter",
                                "impact": round(nqb["cost"]), "days": 0,
                                "priced_in": nqb.get("seen") or 0.0, "replaces": nqb.get("main")})
        if pen <= 0 and not uncertain and not outs:
            continue
        notable.sort(key=lambda x: -x["impact"])
        entry = {"penalty": round(min(pen, cap), 1), "players": notable[:6], "team": tname,
                 "uncertain": sorted(uncertain, key=lambda x: -x["full"])[:3]}
        if outs:
            entry["outs"] = outs
        if tid:
            by_id[tid] = entry
        if tname:
            by_name[_norm(tname)] = entry
        if tabbr:
            by_abbr[tabbr.upper()] = entry
    if sport == "ncaaf":
        _merge_optouts(by_id, by_name, by_abbr, cap)
    _prune_seen()
    _save_seen()
    return {"by_id": by_id, "by_name": by_name, "by_abbr": by_abbr, "keys": keys}


def _merge_optouts(by_id, by_name, by_abbr, cap):
    """College football bowl season: add confirmed opt-outs / portal departures /
    absences (ncaaf_optouts.py). No priced-in decay: the season's ratings never
    saw these players missing. Keyed by ESPN team id (and name/abbr if given)."""
    try:
        import ncaaf_optouts as _oo
        table = _oo.team_penalties()
    except Exception as e:
        print(f"[injuries] ncaaf opt-outs skipped: {e}")
        return
    for t in table.values():
        tid = str(t.get("team_id") or "")
        entry = by_id.get(tid) if tid else None
        if entry is None and t.get("team"):
            entry = by_name.get(_norm(t["team"]))
        if entry is None:
            entry = {"penalty": 0.0, "players": [], "team": t.get("team") or "", "uncertain": []}
        entry["penalty"] = round(min(float(entry.get("penalty") or 0) + t["penalty"], cap), 1)
        entry["players"] = sorted(list(entry.get("players") or []) + t["players"],
                                  key=lambda x: -float(x.get("impact") or 0))[:12]
        entry["optouts"] = len(t["players"])
        if tid:
            by_id[tid] = entry
        if t.get("team"):
            by_name[_norm(t["team"])] = entry


_LAST_KEYS = {}


def _bucket(status):
    s = (status or "").strip().lower()
    if not s or s in ("active", "probable") or "probable" in s:
        return "playing"
    if _uncertain(s):
        return "uncertain"
    return "out"


def key_changes(sport):
    """Status changes for key players since the last call: [{name, team, tid,
    before, after}] with before/after in playing|uncertain|out. The first call
    only primes the comparison."""
    if not enabled(sport):
        return []
    cur = (_table(sport).get("keys") or {})
    prev = _LAST_KEYS.get(sport)
    _LAST_KEYS[sport] = {k: dict(v) for k, v in cur.items()}
    if prev is None:
        return []
    out = []
    for name in set(cur) | set(prev):
        a = _bucket((prev.get(name) or {}).get("status")) if name in prev else "playing"
        b = _bucket((cur.get(name) or {}).get("status")) if name in cur else "playing"
        if a != b:
            info = cur.get(name) or prev.get(name) or {}
            out.append({"name": name, "team": info.get("team"), "tid": info.get("tid"), "pos": info.get("pos"),
                        "before": a, "after": b, "status": (cur.get(name) or {}).get("status") or "off the report"})
    return out


# A key player whose status is still open (questionable, doubtful, day-to-day,
# game-time decision) moves the number by more than most edges are worth either
# way, so a play on that game waits until the status is known.
_KEY = {"nba": 60, "wnba": 60, "ncaab": 44, "wncaab": 44, "nfl": 60, "ncaaf": 50}   # stars, starting QBs, lead guards/bigs


def _uncertain(status):
    s = (status or "").strip().lower()
    return any(k in s for k in ("questionable", "doubtful", "day-to-day", "game-time", "gtd"))


def _table(sport):
    now = time.time()
    hit = _cache.get(sport)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    tbl = _build(sport)
    _cache[sport] = (now, tbl)
    return tbl


def enabled(sport):
    return sport in _POS and _inj_url(sport) is not None


def for_team(sport, team_id=None, name=None, abbr=None):
    """Injury entry for one team by id, normalized name, or abbreviation."""
    empty = {"penalty": 0.0, "players": []}
    if not enabled(sport):
        return empty
    t = _table(sport)
    if team_id and str(team_id) in t["by_id"]:
        return t["by_id"][str(team_id)]
    if name and _norm(name) in t["by_name"]:
        return t["by_name"][_norm(name)]
    if abbr and abbr.upper() in t["by_abbr"]:
        return t["by_abbr"][abbr.upper()]
    return empty


def penalty(sport, team_id=None, name=None, abbr=None):
    return float(for_team(sport, team_id, name, abbr).get("penalty") or 0.0)


def adjust_prob(prob_home, net_elo):
    """Shift a home win probability by a net Elo edge (+ favors home)."""
    if not net_elo or prob_home is None:
        return prob_home
    p = min(0.999, max(0.001, prob_home))
    e = -400.0 * math.log10(1.0 / p - 1.0)
    return round(1.0 / (1.0 + 10 ** (-((e + net_elo) / 400.0))), 4)


# Convert a net injury Elo edge into a point swing on the projected margin, so a
# ruled-out star moves BOTH the win% and the "favored by X" number (and they stay
# consistent). Roughly one score per QB-out in football.
_MARGIN_PER_ELO = {
    "nfl": 0.045, "ncaaf": 0.045, "nba": 0.035, "ncaab": 0.035,
    "wncaab": 0.035, "wnba": 0.035, "nhl": 0.013, "mlb": 0.012,
}


INJ_SCALE = {"nba": 0.25}


# --- NBA: what a player who sits is worth, from this season's box scores -----
# nba_player_values.json (build_nba_player_values.py, daily): replacement-
# adjusted production per game. Walk-forward on every graded game since the
# Dec 5 rebuild (bt_nba_box.py, who actually sat): adding 0.4 x (away value
# out - home value out), each side capped smoothly at 12, on top of the rating
# move below, cut the margin error from 11.53 to 11.44 (opener 11.60) and took
# the model's side vs the opener from 71-63 to 77-57.
NBA_BOX_BETA = float(os.environ.get("NBA_BOX_BETA", "0.4"))
NBA_BOX_CAP = 12.0
NBA_BOX_DECAY_GAMES = 4.0
_pv = {"path": None, "mtime": 0.0, "by_name": {}}


def _pv_index():
    try:
        import freshest
        path = freshest.pick("nba_player_values.json")
    except Exception:
        path = "nba_player_values.json"
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _pv["path"] != path or _pv["mtime"] != mt:
        try:
            import json as _json
            with open(path) as f:
                data = _json.load(f)
            by = {}
            for pid, p in (data.get("players") or {}).items():
                by.setdefault(_norm(p.get("name") or ""), []).append(p)
            _pv.update(path=path, mtime=mt, by_name=by)
        except Exception:
            return {}
    return _pv["by_name"]


def nba_box_value(outs, team_id=None):
    """(points, [(name, value)]) for a team's ruled-out players."""
    import math
    idx = _pv_index()
    if not idx or not outs:
        return 0.0, []
    tot, det = 0.0, []
    for name, sf in outs:
        cands = idx.get(_norm(name)) or []
        if team_id and len(cands) > 1:
            cands = [c for c in cands if str(c.get("team_id")) == str(team_id)] or cands
        if not cands:
            continue
        p = cands[0]
        v = float(p.get("value") or 0) * float(sf) * math.exp(-float(p.get("miss_streak") or 0) / NBA_BOX_DECAY_GAMES)
        if v > 0.05:
            tot += v
            det.append((name, round(v, 1)))
    return NBA_BOX_CAP * math.tanh(tot / NBA_BOX_CAP), det


def apply_pred(sport, pred, home, away):
    """Shift pred['prob_home'] AND pred['exp_margin'] by the net injury Elo, and
    attach pred['injuries'] (with the net point swing). Matches teams by id, then
    name, then abbreviation. In place. No-op when unsupported or nobody's hurt.

    This is the single source of truth for injury line moves — both the ESPN team
    builder and game_adjust() below call it."""
    if not enabled(sport) or not isinstance(pred, dict):
        return pred
    h = home or {}
    a = away or {}
    ih = for_team(sport, h.get("team_id"), h.get("name"), h.get("abbr"))
    ia = for_team(sport, a.get("team_id"), a.get("name"), a.get("abbr"))
    net = (ia.get("penalty", 0.0) - ih.get("penalty", 0.0))   # + favors home
    # NBA: a walk-forward check on the 272 graded 2026-27 games found the full
    # injury move made margins WORSE (error 15.8 pts vs 14.6 for the ratings
    # alone; the line itself is 14.1) and created the 7+ point gaps that went
    # 32-40 ATS. The ratings already carry most absences, so only a quarter of
    # the move is applied. INJ_SCALE_<SPORT> overrides.
    net *= float(os.environ.get(f"INJ_SCALE_{sport.upper()}", INJ_SCALE.get(sport, 1.0)))
    unc = [dict(x, team="home") for x in (ih.get("uncertain") or [])] + \
          [dict(x, team="away") for x in (ia.get("uncertain") or [])]
    if unc:
        pred["injury_hold"] = unc
    if net and pred.get("prob_home") is not None:
        pred["prob_home"] = adjust_prob(pred["prob_home"], net)
        mpe = _MARGIN_PER_ELO.get(sport)
        if mpe and pred.get("exp_margin") is not None:
            pred["exp_margin"] = round(pred["exp_margin"] + net * mpe, 1)
        pred["injuries"] = {
            "home": ih.get("players", []), "away": ia.get("players", []),
            "home_pts": ih.get("penalty", 0.0), "away_pts": ia.get("penalty", 0.0),
            "net_pts": round(net, 1),
        }
    if sport == "nba" and NBA_BOX_BETA and pred.get("exp_margin") is not None:
        try:
            bh, dh = nba_box_value(ih.get("outs"), h.get("team_id"))
            ba, da = nba_box_value(ia.get("outs"), a.get("team_id"))
            mv = NBA_BOX_BETA * (ba - bh)
            if abs(mv) >= 0.05:
                from statistics import NormalDist
                pred["exp_margin"] = round(pred["exp_margin"] + mv, 1)
                if pred.get("prob_home") is not None:
                    p0 = min(0.999, max(0.001, float(pred["prob_home"])))
                    pred["prob_home"] = round(min(0.98, max(0.02, NormalDist().cdf(NormalDist().inv_cdf(p0) + mv / 11.5))), 4)
                inj = pred.setdefault("injuries", {
                    "home": ih.get("players", []), "away": ia.get("players", []),
                    "home_pts": ih.get("penalty", 0.0), "away_pts": ia.get("penalty", 0.0),
                    "net_pts": round(net, 1)})
                inj["box"] = {"home": round(bh, 1), "away": round(ba, 1), "move": round(mv, 1),
                              "home_players": dh[:5], "away_players": da[:5]}
        except Exception:
            pass
    return pred


def game_adjust(sport, game):
    """Adjust a built game dict in place (home/away nested, prob_home/exp_margin at
    the top). Safe no-op when unsupported or nobody's hurt."""
    if not isinstance(game, dict):
        return game
    return apply_pred(sport, game, game.get("home") or {}, game.get("away") or {})


def reload(sport=None):
    if sport:
        _cache.pop(sport, None)
    else:
        _cache.clear()
    return True
