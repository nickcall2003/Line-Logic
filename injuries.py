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

import math
import re
import time

import espn_provider as _ep

# --- per-position value, in Elo points, if the player is fully OUT -----------
_POS = {
    "nfl": {"QB": 190, "RB": 38, "WR": 42, "TE": 26, "LT": 28, "RT": 22, "OT": 24,
            "G": 16, "OG": 16, "C": 20, "OL": 18, "DE": 34, "EDGE": 34, "DT": 26,
            "NT": 20, "LB": 22, "ILB": 22, "OLB": 24, "CB": 34, "S": 24, "FS": 24,
            "SS": 24, "DB": 24, "K": 8, "P": 5, "LS": 3, "FB": 10, "_": 18},
    "nba": {"PG": 55, "SG": 50, "SF": 50, "PF": 48, "C": 50, "G": 52, "F": 49, "_": 45},
    "nhl": {"G": 110, "C": 32, "LW": 28, "RW": 28, "D": 26, "F": 28, "_": 26},
    "ncaaf": {"QB": 150, "RB": 28, "WR": 30, "TE": 18, "DE": 24, "EDGE": 24,
              "CB": 24, "S": 18, "LB": 16, "OL": 14, "K": 6, "_": 14},
    "ncaab": {"G": 45, "F": 42, "C": 44, "_": 40},
    "wncaab": {"G": 45, "F": 42, "C": 44, "_": 40},
    # baseball: pitching dominates and the starter is handled elsewhere, so keep
    # these light -- this only nudges for notable position players / pen arms out.
    "mlb": {"SP": 22, "P": 12, "RP": 10, "C": 16, "1B": 14, "2B": 14, "3B": 14,
            "SS": 16, "LF": 14, "CF": 16, "RF": 14, "DH": 14, "OF": 14, "IF": 13, "_": 12},
}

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

_MAX_TEAM = {"mlb": 80.0, "nba": 170.0, "wnba": 170.0}   # everything else below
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
_TTL = 3600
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


def _status_factor(s):
    s = (s or "").strip().lower()
    if s in _STATUS:
        return _STATUS[s]
    for k, v in _STATUS.items():
        if k in s:
            return v
    return 0.3


def _player_value(sport, pos, status, name=None):
    table = _POS.get(sport, {})
    base = table.get((pos or "").upper(), table.get("_", 25))
    mult = 1.0
    um = _USAGE.get(sport)
    if um is None:                      # lazy-load once per process
        load_usage(sport)
        um = _USAGE.get(sport)
    if um and name:
        mult = um.get(_norm(name), _USAGE_MISSING if len(um) >= 150 else 1.0)
    return base * _status_factor(status) * mult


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


def _age_weight(sport, name, upd, today=None):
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
    seen[key] = {"first": start.isoformat(), "last": today.isoformat()}
    days = max(0, (today - start).days - _AGE_GRACE)
    hl = _HALF_LIFE_DAYS.get(sport, 28)
    return max(_AGE_FLOOR, 0.5 ** (days / hl)), (today - start).days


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
        return {"by_id": {}, "by_name": {}, "by_abbr": {}}
    cap = _MAX_TEAM.get(sport, _MAX_DEFAULT)
    by_id, by_name, by_abbr = {}, {}, {}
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
        notable = []
        for it in items:
            ath = it.get("athlete") or {}
            pos = ((ath.get("position") or {}).get("abbreviation")
                   or (ath.get("position") or {}).get("name") or "")
            status = (it.get("status") or (it.get("type") or {}).get("description")
                      or (it.get("details") or {}).get("type") or "")
            val = _player_value(sport, pos, status, ath.get("displayName"))
            if val <= 0:
                continue
            aw, days_out = _age_weight(sport, ath.get("displayName") or "", it.get("date"))
            val *= aw
            pen += val
            if val >= 12:
                notable.append({"name": ath.get("displayName", "?"), "pos": pos,
                                "status": status, "impact": round(val),
                                "days": days_out, "priced_in": round(1 - aw, 2)})
        if pen <= 0:
            continue
        notable.sort(key=lambda x: -x["impact"])
        entry = {"penalty": round(min(pen, cap), 1), "players": notable[:6], "team": tname}
        if tid:
            by_id[tid] = entry
        if tname:
            by_name[_norm(tname)] = entry
        if tabbr:
            by_abbr[tabbr.upper()] = entry
    _prune_seen()
    _save_seen()
    return {"by_id": by_id, "by_name": by_name, "by_abbr": by_abbr}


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
