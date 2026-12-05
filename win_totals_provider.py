"""
win_totals_provider.py — assemble a team's season win-total projection from the
ESPN schedule + our Elo ratings, then hand it to win_totals.project().

WHY A DEDICATED SCHEDULE FETCH
espn_provider._team_schedule already exists but returns only COMPLETED games
(it's built for head-to-head history) and drops opponent name/venue. Win totals
need the FULL schedule — played and upcoming — with home/away and each
opponent's id so we can attach a win probability. So this pulls the same ESPN
schedule endpoint but keeps every event.

WIN PROBABILITY PER GAME
Standard Elo logistic on the rating gap, with home-court added the same way the
live model does it, so a projected game and a live-board game use identical
math. If either team's rating is missing, that game falls back to a coin flip
(0.5) rather than guessing — and win_totals.project() surfaces how many games
that affected via games without ratings, so a projection built on thin data is
visibly thin.

SEASON-AVAILABILITY GUARD
A projection is only published when it's real: the schedule must have enough
games (so we don't project a handful of preseason exhibitions as the season),
and an unstarted season with no ratings at all is suppressed (otherwise every
team lands on the identical coin-flip number — e.g. every NHL team at 42.0).
Suppressed sports show the frontend's honest "fills in once the season starts"
empty state instead.
"""
from __future__ import annotations

import os

import win_totals

# Home edge in Elo points, per sport. These mirror the live model's values;
# tune per sport if the live board uses different ones.
_HOME_ELO = {
    "nfl": 55, "ncaaf": 65, "nba": 70, "ncaab": 75, "nhl": 50, "mlb": 40,
}

# Minimum games before we trust a season projection. Below this we assume the
# regular-season schedule isn't posted yet (only preseason) and publish nothing.
_MIN_SCHED = {"nfl": 12, "ncaaf": 8, "nba": 40, "ncaab": 15, "nhl": 40, "mlb": 30}

# ESPN scoreboard bases, borrowed from espn_provider's registry when available.
_BASE = {
    "nfl":   "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl",
    "ncaaf": "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football",
    "nba":   "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba",
    "ncaab": "https://site.web.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball",
    "nhl":   "https://site.web.api.espn.com/apis/site/v2/sports/hockey/nhl",
    "mlb":   "https://site.web.api.espn.com/apis/site/v2/sports/baseball/mlb",
}


def _prob_to_elo(p):
    """Invert the logistic: a win probability -> its Elo-difference equivalent.
    Same conversion the live model uses so adjustments compose identically."""
    import math
    p = min(0.999, max(0.001, p))
    return -400.0 * math.log10(1.0 / p - 1.0)


# Which sports have a file-backed efficiency model that beats raw Elo. Each maps
# to the provider module and how it wants teams identified (name vs ESPN abbr).
_EFFICIENCY = {
    "ncaab": ("ncaab_provider", "name"),   # Torvik adjusted efficiency
    "ncaaf": ("ncaaf_provider", "name"),   # SP+
    "nfl":   ("nfl_provider", "abbr"),     # EPA/play
}


# Home edge (points) each efficiency model bakes into its first argument, and the
# margin SD it converts with — used to take the edge back out at neutral sites.
def _eff_hfa(sport):
    try:
        if sport == "ncaab":
            import ncaab_provider as m
            return float(m.HOME_COURT), float(m.MARGIN_SD)
        if sport == "ncaaf":
            import ncaaf_provider as m
            return float(m.HOME_FIELD), float(getattr(m, "MARGIN_SD", 16.0))
        if sport == "nfl":
            import nfl_provider as m
            return float(getattr(m, "HOME_FIELD", 1.5)), float(getattr(m, "MARGIN_SD", 13.0))
    except Exception:
        pass
    return 0.0, 12.0


def _neutral_prob(sport, p_home):
    hfa, sd = _eff_hfa(sport)
    if not hfa:
        return p_home
    from statistics import NormalDist
    p = min(0.999, max(0.001, p_home))
    return NormalDist().cdf(NormalDist().inv_cdf(p) - hfa / sd)


# NBA: the board's power ratings (points). Win chance from a projected margin
# uses a slightly wider spread than one game's (12.5 vs 11.5): a full-season
# projection also carries the uncertainty in the ratings themselves.
_POWER_SD = {"nba": 12.5}


def _power_prob(sport, my_id, opp_id, home, neutral):
    if sport not in _POWER_SD:
        return None
    try:
        import espn_elo
        pm = espn_elo.power_margin(sport, my_id, opp_id)       # my_id treated as home
    except Exception:
        return None
    if pm is None:
        return None
    m, hfa = pm
    m -= hfa                                                   # neutral-court margin
    if not neutral:
        m += hfa if home else -hfa
    from statistics import NormalDist
    return NormalDist().cdf(m / _POWER_SD[sport])


def _injury_window(date_iso, days=7):
    """Current injury reports only speak to the next week of games."""
    try:
        import datetime as _dt
        d = _dt.datetime.fromisoformat(str(date_iso).replace("Z", "+00:00")).date()
        return (d - _dt.date.today()).days <= days
    except Exception:
        return False


def _efficiency_prob(sport, home_name, away_name, home_abbr, away_abbr):
    """Win probability for the HOME side from the sport's efficiency model, or
    None if that model isn't available/can't match the teams. This is the same
    predict() the live board uses, so a projected game and a live game agree.

    predict() bakes in home-field for its FIRST argument, so the caller must
    pass the actual home team first — otherwise home-field lands on the wrong
    side and an away underdog reads as a favourite."""
    spec = _EFFICIENCY.get(sport)
    if not spec:
        return None
    mod_name, id_kind = spec
    try:
        mod = __import__(mod_name)
    except Exception:
        return None
    h = home_abbr if id_kind == "abbr" else home_name
    a = away_abbr if id_kind == "abbr" else away_name
    if not h or not a:
        return None
    try:
        pred = mod.predict(h, a)
    except Exception:
        return None
    if not pred or pred.get("prob_home") is None:
        return None
    return float(pred["prob_home"])


def _win_prob(sport, team_rating, opp_rating, home, inj_pts=0.0, neutral=False):
    """Elo logistic, home edge folded in, plus an optional injury adjustment in
    Elo points (positive = favours this team). Falls back to 0.5 when a rating
    is missing so a thin projection is honest rather than invented.

    inj_pts is applied in Elo space exactly like espn_provider does on the live
    board, so a projected game and a live game use identical math."""
    if team_rating is None or opp_rating is None:
        # even with no ratings, an injury signal is better than a blind coin flip
        if inj_pts:
            base = _prob_to_elo(0.5)
            return 1.0 / (1.0 + 10 ** (-((base + inj_pts) / 400.0))), True
        return 0.5, True
    edge = 0.0 if neutral else _HOME_ELO.get(sport, 55)
    diff = (team_rating - opp_rating) + (edge if home else -edge) + inj_pts
    return 1.0 / (1.0 + 10 ** (-diff / 400.0)), False


def _injury_pts(sport, team_id, opp_id):
    """Net injury swing in Elo points for THIS team vs its opponent, using the
    same injuries module the live board uses. Only meaningfully affects unplayed
    games near game time (ESPN reports current injuries), so it sharpens the
    remaining schedule without rewriting history."""
    try:
        import injuries as _inj
        if not _inj.enabled(sport):
            return 0.0, None
        me = _inj.for_team(sport, team_id) or {}
        opp = _inj.for_team(sport, opp_id) or {}
        # positive favours this team: our opponent's penalty minus our own
        net = (opp.get("penalty", 0.0) - me.get("penalty", 0.0))
        players = me.get("players", [])
        return net, (players or None)
    except Exception:
        return 0.0, None


def _season_year(sport, today=None):
    """The ESPN season year to request for a sport's REGULAR season. NFL/CFB/MLB
    are keyed by their starting (calendar) year; NBA/NHL/CBB span two years and
    ESPN keys them by the ending year."""
    import datetime as _dt
    today = today or _dt.date.today()
    y, m = today.year, today.month
    if sport in ("nba", "nhl", "ncaab"):
        return y + 1 if m >= 7 else y
    if sport == "mlb":
        return y
    # nfl / ncaaf: fall-to-winter season, named by the starting (fall) year
    return y - 1 if m <= 2 else y


def _full_schedule(sport, team_id, season=None):
    """Every event on a team's REGULAR-season ESPN schedule — played and upcoming —
    with opponent id/name, home/away, and result if final.

    We request seasontype=2 (regular season) explicitly. Without it, ESPN returns
    whatever phase is current, which in August is PRESEASON — that's why NFL showed
    only 3 games and NBA 5. If the regular season isn't posted for the computed
    year (or the year convention is off), we fall back to the default fetch so we
    never regress below the old behavior."""
    import espn_provider as EP
    base = _BASE.get(sport)
    if not base:
        return []
    url = f"{base}/teams/{team_id}/schedule"

    def _fetch(params):
        try:
            return EP._get(url, params) or {}
        except Exception:
            return {}

    yr = season or _season_year(sport)
    data = _fetch({"season": yr, "seasontype": 2})
    events = data.get("events") or []
    if len(events) < 4:
        alt = _fetch({} if season is None else {"season": season})
        alt_events = alt.get("events") or []
        if len(alt_events) > len(events):
            events = alt_events

    out = []
    for ev in events:
        comp = (ev.get("competitions") or [{}])[0]
        cs = comp.get("competitors", [])
        me = next((c for c in cs if str((c.get("team") or {}).get("id")) == str(team_id)), None)
        opp = next((c for c in cs if str((c.get("team") or {}).get("id")) != str(team_id)), None)
        if not me or not opp:
            continue
        status = ((comp.get("status") or {}).get("type") or {})
        completed = bool(status.get("completed"))
        out.append({
            "me_abbr": (me.get("team") or {}).get("abbreviation") or "",
            "me_name": (me.get("team") or {}).get("displayName") or "",
            "me_loc": (me.get("team") or {}).get("location") or "",
            "opp_loc": (opp.get("team") or {}).get("location") or "",
            "opp_id": str((opp.get("team") or {}).get("id")),
            "opp_name": (opp.get("team") or {}).get("displayName")
                        or (opp.get("team") or {}).get("abbreviation") or "Opponent",
            "opp_abbr": (opp.get("team") or {}).get("abbreviation") or "",
            "home": (me.get("homeAway") == "home"),
            "neutral": bool(comp.get("neutralSite")),
            "date": ev.get("date"),
            "completed": completed,
            "won": (me.get("winner") is True) if completed else None,
        })
    return out


def league_teams(sport):
    """All teams in a league: [{team_id, name, abbr, logo}]. One cached fetch per
    sport. For college, ESPN's /teams endpoint spans EVERY division (FBS, FCS,
    D-II, D-III), so we pass the top-division group id (ncaaf FBS=80, ncaab D-I=50)
    and page within it — otherwise D-II/D-III schools leak into the list."""
    import espn_provider as EP
    base = _BASE.get(sport)
    if not base:
        return []
    key = f"_wt_teams_{sport}"
    cached = globals().get(key)
    if cached is not None:
        return cached
    _GROUP = {"ncaaf": "80", "ncaab": "50"}   # ESPN group ids for top division
    _LIMIT = 100
    out, seen = [], set()
    try:
        page = 1
        while page <= 12:                       # hard cap
            params = {"limit": _LIMIT, "page": page}
            if sport in _GROUP:
                params["groups"] = _GROUP[sport]
            data = EP._get(f"{base}/teams", params) or {}
            league = ((data.get("sports") or [{}])[0].get("leagues") or [{}])[0]
            groups = league.get("teams") or []
            if not groups:
                break
            added = 0
            for wrap in groups:
                t = wrap.get("team") or {}
                tid = str(t.get("id") or "")
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                added += 1
                logos = t.get("logos") or []
                out.append({
                    "team_id": tid,
                    "name": t.get("displayName") or t.get("name") or "Team",
                    "abbr": t.get("abbreviation") or "",
                    "logo": (logos[0].get("href") if logos else None),
                })
            # Don't trust ESPN's pageCount (college hoops misreports it as 1).
            # Keep paging while pages stay full; stop on a short page or when a
            # page adds nothing new (ESPN ignoring the page param -> all dupes).
            if added == 0 or len(groups) < _LIMIT:
                break
            page += 1
    except Exception:
        pass
    globals()[key] = out
    return out


def project_team(sport, team_id, team_name, line=None, season=None):
    """Full win-total projection for one team, with injury and strength-of-
    schedule context layered on top of the base rating model. Returns None when
    the projection isn't credible enough to publish (see the season guard)."""
    import espn_elo
    sched = _full_schedule(sport, team_id, season)
    if not sched:
        return None
    my_rating = espn_elo.lookup(sport, team_id)
    games = []
    opp_ratings = []
    missing_ratings = 0
    injuries_applied = 0
    eff_games = 0                    # games priced by the efficiency model
    # The efficiency models key on the SCHOOL ("Mississippi Valley State"), not
    # ESPN's display name with the mascot. Passing display names once made every
    # "Mississippi ..." school match Ole Miss and win ~97% against opponents
    # that then failed to match (read as non-D1).
    my_name = (sched[0].get("me_loc") if sched else "") or team_name
    my_abbr = sched[0].get("me_abbr") if sched else ""
    for g in sched:
        opp_rating = espn_elo.lookup(sport, g["opp_id"])
        if opp_rating is not None:
            opp_ratings.append(opp_rating)
        # injuries only matter for games not yet played — don't rewrite results
        inj_pts, inj_players = (0.0, None)
        if not g["completed"] and _injury_window(g.get("date")):
            inj_pts, inj_players = _injury_pts(sport, team_id, g["opp_id"])
            if inj_pts:
                injuries_applied += 1
        # Prefer the sport's efficiency model (Pythagorean/SP+/EPA) — it's the
        # same one the live board uses and it's sharper than raw Elo. Fall back
        # to Elo only when the efficiency model can't price the game.
        home = g["home"]
        # predict() bakes home-field into its FIRST arg, so pass the real home
        # team first: if we're home it's (us, opp); if away it's (opp, us).
        opp_key = g.get("opp_loc") or g["opp_name"]
        if home:
            eff_home_p = _efficiency_prob(sport, my_name, opp_key, my_abbr, g["opp_abbr"])
        else:
            eff_home_p = _efficiency_prob(sport, opp_key, my_name, g["opp_abbr"], my_abbr)
        eff_p = None
        if eff_home_p is not None:
            if g.get("neutral"):
                eff_home_p = _neutral_prob(sport, eff_home_p)
            # eff_home_p is P(home wins). Our team's prob depends on our side.
            eff_p = eff_home_p if home else (1.0 - eff_home_p)
        if eff_p is None:
            eff_p = _power_prob(sport, team_id, g["opp_id"], home, g.get("neutral"))
        if eff_p is not None:
            p = eff_p
            # injuries still layer on, in probability space via Elo points
            if inj_pts:
                base = _prob_to_elo(p)
                p = 1.0 / (1.0 + 10 ** (-((base + inj_pts) / 400.0)))
            missing = False
            eff_games += 1
        else:
            p, missing = _win_prob(sport, my_rating, opp_rating, home, inj_pts,
                                   neutral=bool(g.get("neutral")))
        if missing:
            missing_ratings += 1
        games.append(win_totals.Game(
            opponent=g["opp_name"], win_prob=p, home=g["home"],
            played=g["completed"], won=g["won"], date=g["date"]))

    # --- season-availability / credibility guard -------------------------
    # Don't publish a projection that isn't real. Two cases we suppress (return
    # None -> the league endpoint drops the team; if ALL teams drop, the frontend
    # shows its honest "fills in once the season starts" empty state):
    #   1. Too few games -> the regular-season schedule isn't posted yet and
    #      we're only seeing preseason (NFL "3-0", NBA "5-0").
    #   2. Season hasn't started AND we can't rate a single game -> every team is
    #      an identical coin flip, e.g. every NHL team at 42.0. (In-season sports
    #      keep going even if unrated, because their PLAYED results are real.)
    n_games = len(games)
    n_played = sum(1 for g in games if g.played)
    if n_games < _MIN_SCHED.get(sport, 8):
        return None
    if n_played == 0 and missing_ratings >= n_games:
        return None

    proj = win_totals.project(team_name, games, line=line)
    out = win_totals.to_dict(proj)
    out["eff_games"] = eff_games
    out["model_source"] = ("efficiency" if eff_games >= max(1, len(games) // 2)
                           else "elo" if eff_games == 0 else "mixed")
    if sport in _POWER_SD and out["model_source"] == "efficiency":
        out["model_source"] = "power"

    # strength of schedule: average opponent rating vs the league baseline (1500).
    # Positive = tougher-than-average slate, which contextualises the projection.
    if opp_ratings:
        avg_opp = sum(opp_ratings) / len(opp_ratings)
        out["sos"] = round(avg_opp - 1500.0, 1)
        out["sos_rank_hint"] = ("hard" if avg_opp - 1500 >= 40 else
                                "soft" if avg_opp - 1500 <= -40 else "average")
    else:
        out["sos"] = None
        out["sos_rank_hint"] = None
    # honesty flags: how much of this projection rests on real data
    out["rating"] = round(my_rating, 1) if my_rating is not None else None
    out["games_no_rating"] = missing_ratings
    out["injuries_applied"] = injuries_applied
    out["model"] = "elo+injury+sos"
    return out


def _project_ncaaf_cfbd(lines=None):
    """CFB win totals built entirely from CollegeFootballData: the authoritative
    FBS team list and full regular-season schedules, rated by SP+ — all keyed on the
    same school names, so there's no cross-source ID matching to get wrong, and the
    team list is exactly FBS (no D-II/FCS leakage, no missing teams). Returns None if
    CFBD isn't available, so the ESPN path can take over."""
    try:
        import ncaaf_stats as CF
        import ncaaf_provider as NP
    except Exception:
        return None
    try:
        if not CF.has_key():
            return None
    except Exception:
        return None
    teams = CF.fbs_teams()
    sched = CF.team_schedules()
    if not teams or not sched:
        return None
    fbs = {t["name"] for t in teams}
    lines = lines or {}
    out = []
    for t in teams:
        name = t["name"]
        rows = sched.get(name) or []
        if len(rows) < _MIN_SCHED.get("ncaaf", 8):
            continue
        games, rated = [], 0
        for r in rows:
            opp, home = r["opponent"], r["home"]
            try:
                pred = NP.predict(name, opp) if home else NP.predict(opp, name)
            except Exception:
                pred = None
            if pred and pred.get("prob_home") is not None:
                ph = float(pred["prob_home"])
                p = ph if home else (1.0 - ph)
                rated += 1
            elif opp not in fbs:
                p = 0.92 if home else 0.88      # FBS vs a non-FBS opponent
                rated += 1
            else:
                p = 0.5                          # two FBS teams, neither SP+-rated
            games.append(win_totals.Game(opponent=opp, win_prob=p, home=home,
                                         played=r["completed"], won=r["won"], date=r["date"]))
        n_played = sum(1 for g in games if g.played)
        if n_played == 0 and rated == 0:
            continue                             # unstarted + wholly unrated
        proj = win_totals.project(name, games, line=lines.get(name))
        d = win_totals.to_dict(proj)
        d["model_source"] = "efficiency"
        d["model"] = "cfbd+sp+"
        d["games_no_rating"] = len(games) - rated
        d["sos"] = None
        d["sos_rank_hint"] = None
        d["rating"] = None
        out.append(d)
    if not out:
        return None
    out.sort(key=lambda p: p["expected_wins"], reverse=True)
    return {"sport": "ncaaf", "count": len(out), "teams": out, "has_lines": False}


def project_league(sport, teams=None, lines=None):
    """teams: list of {team_id, name}. If omitted, projects the whole league.
    lines: optional {team_id: win_total}. Returns projections sorted by biggest
    over/under edge first — the teams where the model most disagrees with the
    book (or, with no lines, the strongest/weakest projected records)."""
    # CFB: enumerate + schedule from CFBD (authoritative FBS), not ESPN's
    # division-mixed /teams endpoint. Falls back to ESPN if CFBD is unavailable.
    if sport == "ncaaf" and teams is None:
        cfb = _project_ncaaf_cfbd(lines)
        if cfb is not None:
            return cfb
    lines = lines or {}
    if teams is None:
        teams = league_teams(sport)
    # No explicit lines -> pull season win-total market lines (sportsbettingdime)
    # and match each team by name. Fails soft: no lines == pure projection.
    if not lines:
        try:
            import win_total_lines as WTL
            if WTL.lines(sport):
                for t in teams:
                    m = WTL.line_for(sport, t.get("name") or "", t.get("abbr"))
                    if m and m.get("line") is not None:
                        lines[str(t.get("team_id"))] = m["line"]
        except Exception as e:
            print(f"[wintotals] lines {sport} failed: {e}")
    out = []
    for t in teams:
        tid = str(t.get("team_id"))
        pr = project_team(sport, tid, t.get("name") or tid,
                          line=lines.get(tid), season=t.get("season"))
        if pr:
            out.append(pr)
    # Always rank by projected wins, highest first (the book lean still shows
    # per team, but the board reads as a straight win-total ranking).
    out.sort(key=lambda p: p["expected_wins"], reverse=True)
    return {"sport": sport, "count": len(out), "teams": out,
            "has_lines": any(p.get("line") is not None for p in out)}
