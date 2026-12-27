"""
reports.py — performance & accuracy reporting endpoints.

Pulled out of main.py to keep that file small enough to open on mobile. These
are pure read/compute endpoints over the settled-results log (PickResult) and
the shown-pick log (PickLog); they share no mutable state with the rest of the
app beyond the database, so they live cleanly on their own router. Public URLs
are unchanged.
"""
import datetime as dt
import time as _t

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from db import SessionLocal
from calibrate import calibrate as _calibrate

router = APIRouter()

# Which tennis tours count toward headline UNITS and ROI.
# Challenger and ITF/UTR results are still shown on the site — they just
# don't move the tracked bankroll. The pricing on those tours is thin and
# the lines move hard, so including them made the tracked figure describe
# a market you can't reliably bet. Defined once and imported by every
# endpoint below: when this rule lived in three places it drifted, and the
# chart on the record page disagreed with the rows underneath it.
TENNIS_UNIT_TOURS = ("ATP", "WTA")

# Single-bet profit cap, in units. A flat 1u stake on a +2500 longshot that hits
# would otherwise book +25u on one game, which swings the tracked bankroll by
# tens of units on a single lucky result and makes the headline number lurch
# overnight. Capping the WIN side at +10u keeps the figure honest and stable;
# the loss side is always -1u. One definition, imported by every unit calc in
# this file so the headline, the charts, and the wagers board can never disagree.
# Override with env UNIT_WIN_CAP if you ever want a different ceiling.
import os as _os
_WIN_CAP = float(_os.environ.get("UNIT_WIN_CAP", "10.0"))


def _capped_profit(american, won):
    """Units won/lost on one settled, flat-1u pick. Win profit is capped at
    _WIN_CAP; a loss is always -1u. `american` must already be a valid American
    line (|odds| >= 100)."""
    if not won:
        return -1.0
    prof = (american / 100.0) if american > 0 else (100.0 / abs(american))
    return min(prof, _WIN_CAP)


def _is_push(r):
    """Delegate to the canonical implementation in main (imported lazily to
    avoid a circular import at load time)."""
    from main import _is_push as _impl
    return _impl(r)


def _to_american(o):
    """Normalize a stored odd to American. American odds always have magnitude
    >= 100; a stored value between 1 and 100 is decimal (e.g. 1.83) and gets
    converted. This repairs older rows that captured decimal lines, which would
    otherwise read as ~+0u wins and wreck units/ROI."""
    try:
        a = float(o)
    except (TypeError, ValueError):
        return None
    if a == 0:
        return None
    if abs(a) >= 100:
        return a                                   # already American
    if a > 1.0:                                    # decimal -> American
        return (a - 1.0) * 100.0 if a >= 2.0 else -100.0 / (a - 1.0)
    return None


# ---- accuracy ----
_acc_cache = {"ts": 0.0, "data": None}
_TTL_STORE = {}


def _ttl(seconds):
    """Cache a report endpoint's result per argument set for a few minutes. These
    walk every settled pick (2s+ on a busy server) and only change as games grade."""
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **kw):
            k = (fn.__name__, a, tuple(sorted(kw.items())))
            hit = _TTL_STORE.get(k)
            if hit and _t.time() - hit[0] < seconds:
                return hit[1]
            out = fn(*a, **kw)
            _TTL_STORE[k] = (_t.time(), out)
            return out
        return wrap
    return deco


_LOSS = dt.datetime(2026, 12, 27, 16, 4, 25)
_ACC_ARCH = {"d": None}


def _acc_archive():
    if _ACC_ARCH["d"] is None:
        try:
            import json as _j
            import os as _o
            _ACC_ARCH["d"] = _j.load(open(_o.path.join(_o.path.dirname(_o.path.abspath(__file__)), "restore",
                                                        "accuracy_20261227.json")))
        except Exception:
            _ACC_ARCH["d"] = {}
    return _ACC_ARCH["d"]


@router.get("/api/accuracy")
def accuracy(days: int = 30):
    """Per-sport rolling accuracy from the settled-results log (cached 2 min)."""
    import time as _t
    from models import PickResult
    if _acc_cache["data"] and _t.time() - _acc_cache["ts"] < 30 and _acc_cache["data"]["days"] == days:
        return _acc_cache["data"]
    since = dt.datetime.now() - dt.timedelta(days=days)
    _today = dt.date.today()
    by_sport = {}
    tot_p = tot_c = 0
    tot_tp = tot_tc = 0
    tot_units = 0.0
    tot_priced = 0
    alltime = {}
    at_p = at_c = 0
    with SessionLocal() as db:
        rows = db.query(PickResult).filter(PickResult.settled_date >= since).all()
        for r in rows:
            if r.sport == "golf":
                continue                       # golf is view-only: never tracked
            if _is_push(r):
                continue                       # draw/canceled = push, off the record
            s = by_sport.setdefault(r.sport, {"picks": 0, "correct": 0, "today_picks": 0,
                                              "today_correct": 0, "units": 0.0, "priced": 0})
            s["picks"] += 1
            tot_p += 1
            is_today = bool(r.settled_date) and r.settled_date.date() == _today
            if is_today:
                s["today_picks"] += 1
                tot_tp += 1
            if r.correct:
                s["correct"] += 1
                tot_c += 1
                if is_today:
                    s["today_correct"] += 1
                    tot_tc += 1
            if r.taken_odds is not None and abs(r.taken_odds) >= 100:  # valid line -> ROI
                pl = _capped_profit(r.taken_odds, r.correct)   # +10u win cap, -1u loss
                # Headline Tennis units/ROI count ONLY the three main tours
                # (ATP, WTA, Challenger). ITF/futures and untagged historical picks
                # ("EARLIER") are excluded from the money line — they still appear
                # in win/loss counts and the per-tour breakdown, just not the total.
                skip_units = (r.sport == "tennis" and
                              (r.subcat or "").upper() not in TENNIS_UNIT_TOURS)
                if not skip_units:
                    s["priced"] += 1
                    s["units"] += pl
                    tot_priced += 1
                    tot_units += pl
        # all-time record (no date filter), per sport and overall. We also carry
        # all-time UNITS/ROI here so the headline money line matches the all-time
        # W-L it sits next to. The 30-day figures above drop early-season longshot
        # wins out of the window while the record keeps them, which is exactly what
        # made the CFB units look like they collapsed overnight. Same cap, same
        # tennis-tour rule, same valid-line gate as the 30-day block.
        at_units = 0.0
        at_priced = 0
        at_clv_beat = at_clv_tot = 0

        def _imp(o):
            o = float(o)
            return (-o) / ((-o) + 100.0) if o < 0 else 100.0 / (o + 100.0)

        allrows = db.query(PickResult).all()
        arch = _acc_archive()
        for r in allrows:
            if r.sport == "golf":
                continue                       # golf is view-only: never tracked
            if arch and not (r.settled_date and r.settled_date > _LOSS):
                continue                       # in the archived all-time below
            if _is_push(r):
                continue                       # draw/canceled = push, off the record
            a = alltime.setdefault(r.sport, {"wins": 0, "losses": 0, "units": 0.0,
                                             "priced": 0, "clv_beat": 0, "clv_tot": 0})
            at_p += 1
            if r.correct:
                a["wins"] += 1
                at_c += 1
            else:
                a["losses"] += 1
            if r.taken_odds is not None and abs(r.taken_odds) >= 100:
                skip_at = (r.sport == "tennis" and
                           (r.subcat or "").upper() not in TENNIS_UNIT_TOURS)
                if not skip_at:
                    pl_at = _capped_profit(r.taken_odds, r.correct)
                    a["units"] += pl_at
                    a["priced"] += 1
                    at_units += pl_at
                    at_priced += 1
                    # CLV: did we get a better price than the close? (lower implied
                    # prob at our taken line than at the close = we beat the market)
                    # A price that never moved is no CLV evidence either way
                    # (soccer, with no line snapshots, showed "CLV 0%").
                    if (r.close_odds is not None and abs(r.close_odds) >= 100
                            and r.close_odds != r.taken_odds):
                        beat = _imp(r.taken_odds) < _imp(r.close_odds)
                        a["clv_tot"] += 1
                        at_clv_tot += 1
                        if beat:
                            a["clv_beat"] += 1
                            at_clv_beat += 1
    # All-time through the Dec 27, 2026 database loss, as the site published it
    # that morning (restore/accuracy_20261227.json); rows graded since add on.
    if arch:
        for sp, v in (arch.get("by_sport") or {}).items():
            a = alltime.setdefault(sp, {"wins": 0, "losses": 0, "units": 0.0, "priced": 0,
                                        "clv_beat": 0, "clv_tot": 0})
            n = int(v.get("priced_at") or 0)
            a["wins"] += int(v.get("alltime_wins") or 0)
            a["losses"] += int(v.get("alltime_losses") or 0)
            a["units"] += float(v.get("units_at") or 0.0)
            a["priced"] += n
            if v.get("clv_at_pct") is not None and n:
                a["clv_tot"] += n
                a["clv_beat"] += round(float(v["clv_at_pct"]) * n / 100)
        o = arch.get("overall") or {}
        aw, al = int(o.get("alltime_wins") or 0), int(o.get("alltime_losses") or 0)
        at_c += aw
        at_p += aw + al
        at_units += float(o.get("units_at") or 0.0)
        n = int(o.get("priced_at") or 0)
        at_priced += n
        if o.get("clv_at_pct") is not None and n:
            at_clv_tot += n
            at_clv_beat += round(float(o["clv_at_pct"]) * n / 100)
    for s, v in by_sport.items():
        v["accuracy"] = round(100 * v["correct"] / v["picks"]) if v["picks"] else None
        v["wins_30d"] = v["correct"]
        v["losses_30d"] = v["picks"] - v["correct"]
        v["today_wins"] = v.get("today_correct", 0)
        v["today_losses"] = v.get("today_picks", 0) - v.get("today_correct", 0)
        at = alltime.get(s, {"wins": 0, "losses": 0, "units": 0.0, "priced": 0,
                             "clv_beat": 0, "clv_tot": 0})
        v["alltime_wins"] = at["wins"]
        v["alltime_losses"] = at["losses"]
        tot = at["wins"] + at["losses"]
        v["alltime_pct"] = round(100 * at["wins"] / tot) if tot else None
        v["units_30d"] = round(v.get("units", 0.0), 2)
        v["priced_30d"] = v.get("priced", 0)
        v["roi_30d"] = round(100 * v["units"] / v["priced"], 1) if v.get("priced") else None
        # All-time (season-to-date) money line — matches the all-time W-L above it.
        v["units_at"] = round(at.get("units", 0.0), 2)
        v["priced_at"] = at.get("priced", 0)
        v["roi_at"] = round(100 * at["units"] / at["priced"], 1) if at.get("priced") else None
        v["clv_at_pct"] = (round(100 * at["clv_beat"] / at["clv_tot"], 1)
                           if at.get("clv_tot") else None)
    data = {
        "days": days,
        "overall": {"picks": tot_p, "correct": tot_c,
                    "accuracy": round(100 * tot_c / tot_p) if tot_p else None,
                    "wins_30d": tot_c, "losses_30d": tot_p - tot_c,
                    "today_wins": tot_tc, "today_losses": tot_tp - tot_tc,
                    "units_30d": round(tot_units, 2), "priced_30d": tot_priced,
                    "roi_30d": round(100 * tot_units / tot_priced, 1) if tot_priced else None,
                    "units_at": round(at_units, 2), "priced_at": at_priced,
                    "roi_at": round(100 * at_units / at_priced, 1) if at_priced else None,
                    "clv_at_pct": (round(100 * at_clv_beat / at_clv_tot, 1)
                                   if at_clv_tot else None),
                    "alltime_wins": at_c, "alltime_losses": at_p - at_c,
                    "alltime_pct": round(100 * at_c / at_p) if at_p else None},
        "by_sport": by_sport,
    }
    _acc_cache["ts"] = _t.time()
    _acc_cache["data"] = data
    return data


# ---- calibration ----
VALUE_RULES_FROM = dt.datetime(2026, 12, 5)   # Free Picks / Best Bets became value plays


@router.get("/api/results/recent")
def recent_results(days: int = 5):
    """Public: the official record, slate by slate. Every posted play, graded at
    the line, price and stake it was posted at: the same numbers as Today's
    Plays and Recent Results on the site.

    The Discord graded channel, the morning results recap, the Track Record
    charts and the weekly recap page all read this feed. It used to grade the
    early locked Free Picks set by the straight-up result, so a spread pick
    could post "Loss" in Discord while the site graded the posted spread a win.
    Reading the posted plays themselves means none of them can disagree."""
    from main import _posted_result, _posted_clv, _play_units
    from models import PostedPlay
    import datetime as _dt
    days = max(1, min(int(days or 5), 90))
    cutoff = _dt.datetime.now() - _dt.timedelta(days=days + 7)
    by_day = {}
    with SessionLocal() as db:
        for pp in db.query(PostedPlay).filter(PostedPlay.play_date >= cutoff).all():
            if pp.kind == "draw":
                continue
            res = _posted_result(db, pp)
            if res not in ("win", "loss", "push"):
                continue
            day = str(pp.play_date)[:10]
            try:
                _, beat = _posted_clv(db, pp)
            except Exception:
                beat = None
            by_day.setdefault(day, []).append({
                "key": f"{day}|{pp.sport}|{pp.ref}|{pp.kind}",
                "pick": pp.pick, "kind": pp.kind, "sport": pp.sport, "match": pp.match,
                "result": res, "won": res == "win", "push": res == "push",
                "odds": pp.price, "line": pp.line, "stake": pp.stake_u,
                "units": round(_play_units(pp, res), 2),
                "prob": round(100 * pp.prob) if pp.prob is not None else None,
                "beat_close": beat})
    out = []
    for day in sorted(by_day.keys(), reverse=True)[:days]:
        picks = sorted(by_day[day], key=lambda x: (x["result"] != "win", -(x["units"] or 0)))
        w = sum(1 for x in picks if x["result"] == "win")
        l = sum(1 for x in picks if x["result"] == "loss")
        pu = sum(1 for x in picks if x["result"] == "push")
        risked = sum(x["stake"] for x in picks if x["result"] != "push")
        day_u = round(sum(x["units"] for x in picks), 2)
        clv_rows = [x for x in picks if x["beat_close"] is not None]
        out.append({"date": day, "w": w, "l": l, "p": pu,
                    "record": f"{w}-{l}" + (f"-{pu}" if pu else ""), "picks": picks,
                    "units": day_u, "priced": len(picks),
                    "roi_pct": round(100 * day_u / risked, 1) if risked else None,
                    "clv_beat_pct": (round(100.0 * sum(1 for x in clv_rows if x["beat_close"]) / len(clv_rows), 1)
                                     if clv_rows else None),
                    "clv_n": len(clv_rows)})
    tw = sum(d["w"] for d in out)
    tl = sum(d["l"] for d in out)
    tp = sum(d["p"] for d in out)
    tu = round(sum(d["units"] for d in out), 2)
    return {"source": "posted_plays", "days": out,
            "summary": {"w": tw, "l": tl, "p": tp, "record": f"{tw}-{tl}" + (f"-{tp}" if tp else ""),
                        "units": tu}}


@router.get("/api/calibration")
def calibration(days: int = 365, sport: str | None = None):
    """Reliability of the model's probabilities: for picks we said had an X%
    chance, how often did they actually win? Built from the probability stored
    when each pick was shown (PickLog) joined to its settled outcome. Honest:
    only picks logged since this feature shipped have a stored probability, so
    the curve fills in over time."""
    from models import LockedPickSet, PickLog, PickResult
    import json
    cutoff = dt.datetime.now() - dt.timedelta(days=days)
    probs = {}
    with SessionLocal() as db:
        # Primary source: the locked daily pick sets. They've stored each pick's
        # model probability as JSON since long before the PickLog.prob column,
        # so this is where the history actually lives.
        try:
            lrows = db.query(LockedPickSet).filter(LockedPickSet.pick_date >= cutoff).all()
        except Exception:
            lrows = []
        for row in lrows:
            try:
                picks = json.loads(row.payload)
            except Exception:
                continue
            for p in picks:
                pr, pid, sp = p.get("prob"), p.get("id"), p.get("sport")
                if pr is None or pid is None or sp is None:
                    continue
                if sport and sp != sport:
                    continue
                probs[(sp, str(pid))] = pr
        # Supplement with any PickLog rows that carry a probability.
        try:
            for l in db.query(PickLog).filter(PickLog.prob.isnot(None)).all():
                if sport and l.sport != sport:
                    continue
                probs.setdefault((l.sport, str(l.ref)), l.prob)
        except Exception:
            pass
        outcomes = {(r.sport, str(r.ref)): r.correct for r in db.query(PickResult).all()}
    data = [(p, 1 if outcomes[k] else 0) for k, p in probs.items() if k in outcomes]
    edges = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.90, 1.01]
    buckets = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        pts = [(p, o) for (p, o) in data if lo <= p < hi]
        if pts:
            n = len(pts)
            buckets.append({
                "lo": round(lo * 100), "hi": round(min(hi, 1.0) * 100), "n": n,
                "predicted": round(100 * sum(p for p, _ in pts) / n, 1),
                "actual": round(100 * sum(o for _, o in pts) / n, 1)})
    total = len(data)
    brier = round(sum((p - o) ** 2 for p, o in data) / total, 4) if total else None
    return {"buckets": buckets, "n": total, "brier": brier,
            "settled_with_prob": total, "logged_with_prob": len(probs)}


@router.get("/api/ext/status")
def _ext_status():
    """Which external-API keys are configured (never returns the keys)."""
    import apifootball, balldontlie
    return {"apifootball": apifootball.available(),
            "thesportsdb": True,
            "balldontlie": balldontlie.available()}


@router.get("/api/ext/apifootball")
def _ext_apifootball(name: str, league: int = 39, season: int = 2024):
    """Test: rich soccer team season stats for an ESPN team name."""
    import apifootball
    if not apifootball.available():
        return {"error": "APIFOOTBALL_KEY not set"}
    return apifootball.team_stats(name, league, season) or {"result": None}


@router.get("/api/ext/apifootball-fixture")
def _ext_af_fixture(id: int):
    """Test raw per-fixture stats (incl xG) by api-football fixture id directly,
    bypassing team matching — isolates whether your plan returns xG at all."""
    import apifootball
    if not apifootball.available():
        return {"error": "APIFOOTBALL_KEY not set"}
    return apifootball.fixture_stats(id) or {"result": None}


@router.get("/api/ext/apifootball-xg")
def _ext_af_xg(home: str, away: str, league: int = 39, season: int = 2024, date: str | None = None):
    """Test the full chain: ESPN match (teams + date) -> api-football fixture -> xG."""
    import apifootball
    import datetime as dt
    if not apifootball.available():
        return {"error": "APIFOOTBALL_KEY not set"}
    return apifootball.match_xg(league, season, date or dt.date.today().isoformat(), home, away) or {"result": None}


@router.get("/api/ext/thesportsdb")
def _ext_thesportsdb(name: str):
    """Test: badge / stadium / jersey media for a team name."""
    import thesportsdb
    return thesportsdb.team_media(name) or {"result": None}


@router.get("/api/ext/balldontlie")
def _ext_balldontlie(sport: str = "nba", resource: str = "standings", season: int | None = None):
    """Test: raw balldontlie payload for a sport + resource."""
    import balldontlie
    if not balldontlie.available():
        return {"error": "BALLDONTLIE_KEY not set"}
    return balldontlie.get(sport, resource, {"season": season} if season else None) or {"result": None}


@router.get("/api/team-profile")
def team_profile(sport: str, team_id: str, name: str | None = None, league: str | None = None):
    """Honest team profile — power rating (where we have Elo), record, recent
    form, home/away splits, scoring for/against, current streak — computed from
    the team's real schedule. No fabricated pace/ATS/clutch numbers."""
    try:
        prof = None
        if sport in ("nba", "nfl", "ncaaf", "ncaab", "wncaab"):
            import espn_provider
            prof = espn_provider.team_profile(sport, team_id, name)
        elif sport == "nhl":
            import nhl_games
            prof = nhl_games.team_profile(team_id, name)
        elif sport == "mlb":
            import mlb_provider
            prof = mlb_provider.team_profile(team_id, name)
        elif sport == "soccer":
            import soccer_provider
            prof = soccer_provider.team_profile(team_id, name, league)
        else:
            return {"sport": sport, "team_id": team_id, "name": name, "unsupported": True}
        # Enrich with a crest/badge (best-effort; a miss just omits it).
        if isinstance(prof, dict) and prof.get("name") and not prof.get("badge"):
            try:
                import thesportsdb
                b = thesportsdb.badge(prof["name"])
                if b:
                    prof["badge"] = b
            except Exception:
                pass
        return prof
    except Exception as e:
        return {"sport": sport, "team_id": team_id, "name": name, "error": str(e)}



# ---- edges ----
def _implied(o):
    """American odds -> implied probability."""
    return (-o) / ((-o) + 100.0) if o < 0 else 100.0 / (o + 100.0)


@router.get("/api/edges/diag")
def edges_diag(sport: str = "tennis", days: int = 3650):
    """Inspect a sport's stored odds AND split performance by whether the model
    actually had an edge. 'Bet every predicted winner' vs 'bet only +EV picks'
    are very different strategies; this shows both."""
    import json
    from models import PickResult, LockedPickSet
    since = dt.datetime.now() - dt.timedelta(days=days)
    # model probability per (sport, ref) from the locked daily sets
    probs = {}
    with SessionLocal() as db:
        try:
            for row in db.query(LockedPickSet).all():
                for p in json.loads(row.payload):
                    if p.get("prob") is not None and p.get("id") is not None and p.get("sport"):
                        probs[(p["sport"], str(p["id"]))] = float(p["prob"])
        except Exception:
            pass

        def newbucket():
            return {"n": 0, "wins": 0, "units": 0.0}

        allp, edge_pos, edge_3, edge_5 = newbucket(), newbucket(), newbucket(), newbucket()
        clv_beat = clv_total = 0
        n = wins = 0
        with_prob = pr_prob_n = 0
        vals = []
        samples = []
        q = db.query(PickResult).filter(PickResult.settled_date >= since,
                                        PickResult.sport == sport)
        for r in q.all():
            if _is_push(r) or r.taken_odds is None or abs(r.taken_odds) < 100:
                continue
            o = float(r.taken_odds)
            n += 1
            vals.append(o)
            won = bool(r.correct)
            if won:
                wins += 1
                pl = 1.0 / _implied(o) - 1.0      # decimal payout - 1
            else:
                pl = -1.0
            # accumulate "all"
            for b in (allp,):
                b["n"] += 1; b["wins"] += won; b["units"] += pl
            # edge buckets (need model prob) — prefer the pick's own durable prob,
            # which the snapshot now stamps on every settled game, over the older
            # locked-set lookup.
            has_pr_prob = getattr(r, "prob", None) is not None
            if has_pr_prob:
                pr_prob_n += 1
            pr = r.prob if has_pr_prob else probs.get((sport, str(r.ref)))
            if pr is not None:
                with_prob += 1
                edge = _calibrate(sport, pr) - _implied(o)   # calibrated edge — honest
                if edge > 0:
                    edge_pos["n"] += 1; edge_pos["wins"] += won; edge_pos["units"] += pl
                if edge >= 0.03:
                    edge_3["n"] += 1; edge_3["wins"] += won; edge_3["units"] += pl
                if edge >= 0.05:
                    edge_5["n"] += 1; edge_5["wins"] += won; edge_5["units"] += pl
            # CLV: did we get a better number than the close?
            if (r.close_odds is not None and abs(r.close_odds) >= 100
                    and float(r.close_odds) != float(o)):
                clv_total += 1
                if _implied(o) < _implied(float(r.close_odds)):
                    clv_beat += 1
            if len(samples) < 12:
                samples.append({"odds": o, "won": won, "close": r.close_odds,
                                "model_prob": round(pr, 3) if pr is not None else None})
    for b in (allp, edge_pos, edge_3, edge_5):
        b["units"] = round(b["units"], 2)
        b["win_pct"] = round(100.0 * b["wins"] / b["n"], 1) if b["n"] else None
        b["roi_pct"] = round(100.0 * b["units"] / b["n"], 1) if b["n"] else None
    vals.sort()
    return {"sport": sport, "priced": n, "record": f"{wins}-{n - wins}",
            "all_picks": allp, "edge_positive": edge_pos,
            "edge_3pct_plus": edge_3, "edge_5pct_plus": edge_5,
            "clv_beat_pct": round(100.0 * clv_beat / clv_total, 1) if clv_total else None,
            "median_odds": vals[len(vals) // 2] if vals else None,
            "have_model_prob_for": with_prob,
            "pick_results_with_prob": pr_prob_n,
            "samples": samples}


@router.get("/api/edges/simulate")
def edges_simulate(days: int = 3650, sport: str | None = None):
    """Backtest: 'what would my record/ROI have been if I only bet picks at or
    above each edge threshold?' Sweeps several thresholds over graded picks that
    carry a recorded model probability. Honest — same real results, just filtered.
    The pool is limited to picks with a stored prob, so it grows over time."""
    import json
    from models import PickResult, LockedPickSet
    since = dt.datetime.now() - dt.timedelta(days=days)
    locked = {}
    with SessionLocal() as db:
        try:
            for row in db.query(LockedPickSet).all():
                for p in json.loads(row.payload):
                    if p.get("prob") is not None and p.get("id") is not None and p.get("sport"):
                        locked[(p["sport"], str(p["id"]))] = float(p["prob"])
        except Exception:
            pass
        q = db.query(PickResult).filter(PickResult.settled_date >= since)
        if sport:
            q = q.filter(PickResult.sport == sport)
        rows = q.all()

    pool = []   # (edge, won, pl, beat_close|None)
    for r in rows:
        if _is_push(r) or r.taken_odds is None or abs(r.taken_odds) < 100:
            continue
        prob = r.prob if getattr(r, "prob", None) is not None else locked.get((r.sport, str(r.ref)))
        if prob is None:
            continue
        imp = _implied(float(r.taken_odds))
        won = bool(r.correct)
        pl = min(1.0 / imp - 1.0, _WIN_CAP) if won else -1.0
        beat = None
        if (r.close_odds is not None and abs(r.close_odds) >= 100
                and float(r.close_odds) != float(r.taken_odds)):
            beat = imp < _implied(float(r.close_odds))
        pool.append((_calibrate(r.sport, prob) - imp, won, pl, beat))

    out = []
    for thr in (0.0, 0.02, 0.03, 0.05, 0.07, 0.10):
        sel = [x for x in pool if x[0] >= thr]
        n = len(sel)
        wins = sum(1 for x in sel if x[1])
        units = sum(x[2] for x in sel)
        ct = sum(1 for x in sel if x[3] is not None)
        cb = sum(1 for x in sel if x[3])
        out.append({"threshold_pct": round(thr * 100, 1), "wagers": n,
                    "wins": wins, "losses": n - wins,
                    "units": round(units, 2),
                    "roi_pct": round(100.0 * units / n, 1) if n else None,
                    "win_pct": round(100.0 * wins / n, 1) if n else None,
                    "clv_beat_pct": round(100.0 * cb / ct, 1) if ct else None})
    return {"sport": sport, "pool": len(pool), "rows": out}


@router.get("/api/tennis/tours")
@_ttl(300)
def tennis_tours():
    """Tennis Track Record split by tour. The headline Tennis total EXCLUDES
    ITF/futures (tracked as its own sub-category), so the lowest tier never drags
    the main tennis number. Untagged historical picks (before tour tagging existed)
    stay in the total under 'EARLIER' since they predate ITF ingestion."""
    from models import PickResult
    with SessionLocal() as db:
        rows = db.query(PickResult).filter(PickResult.sport == "tennis").all()

    def blank():
        return {"n": 0, "wins": 0, "priced": 0, "pwins": 0, "units": 0.0, "clv_beat": 0, "clv_total": 0}

    def add(bucket, r, won):
        bucket["n"] += 1
        bucket["wins"] += 1 if won else 0
        if r.taken_odds is not None and abs(r.taken_odds) >= 100 and not _is_push(r):
            imp = _implied(float(r.taken_odds))
            bucket["priced"] += 1
            bucket["pwins"] += 1 if won else 0
            bucket["units"] += min(1.0 / imp - 1.0, _WIN_CAP) if won else -1.0
            if (r.close_odds is not None and abs(r.close_odds) >= 100
                    and float(r.close_odds) != float(r.taken_odds)):
                bucket["clv_total"] += 1
                bucket["clv_beat"] += 1 if imp < _implied(float(r.close_odds)) else 0

    tours, total = {}, blank()
    for r in rows:
        sub = (r.subcat or "EARLIER").upper()
        won = bool(r.correct)
        add(tours.setdefault(sub, blank()), r, won)
        if sub in TENNIS_UNIT_TOURS:     # headline = main tours only (see constant)
            add(total, r, won)

    def finish(b):
        n, pr = b["n"], b["priced"]
        return {"wins": b["wins"], "losses": n - b["wins"],
                "win_pct": round(100.0 * b["wins"] / n, 1) if n else None,
                "units": round(b["units"], 2) if pr else None,
                "roi_pct": round(100.0 * b["units"] / pr, 1) if pr else None,
                "priced": pr, "priced_wins": b["pwins"], "priced_losses": pr - b["pwins"],
                "priced_win_pct": round(100.0 * b["pwins"] / pr, 1) if pr else None,
                "clv_beat_pct": round(100.0 * b["clv_beat"] / b["clv_total"], 1) if b["clv_total"] else None}

    order = ["ATP", "WTA", "CHALLENGER", "ITF", "EARLIER"]
    out = {k: finish(tours[k]) for k in order if k in tours}
    return {"total_excl_itf": finish(total), "tours": out,
            "counted_tours": list(TENNIS_UNIT_TOURS),
            "itf_included": "ITF" in tours}


# Forward-only per-sport wager thresholds (never applied to past results).
# MLB: 3-5% edges lost (-3.1% ROI) and beat the close only 29.5% of the time,
# while 5%+ edges beat it 46-78% — so from Dec 5 2026 an MLB wager needs 5%.
_WAGER_RULES_FROM = dt.datetime(2026, 12, 5, 12, 0)
_SPORT_MIN_EDGE = {"mlb": 0.05}


@router.get("/api/edges/wagers")
@_ttl(300)
def edges_wagers(days: int = 3650, min_edge: float = 0.03, min_sample: int = 25):
    """Per-sport performance on RECOMMENDED WAGERS only: picks where the model's
    probability beat the market's implied probability by >= min_edge. This is the
    honest 'if you followed the flagged plays' record — not 'bet every favorite'.
    A sport is only 'mature' (safe to showcase units) once it has min_sample
    graded wagers; until then the UI shows a building-sample state."""
    import json
    from models import PickResult, LockedPickSet
    since = dt.datetime.now() - dt.timedelta(days=days)
    locked = {}
    with SessionLocal() as db:
        try:    # prob fallback for rows settled before PickResult.prob existed
            for row in db.query(LockedPickSet).all():
                for p in json.loads(row.payload):
                    if p.get("prob") is not None and p.get("id") is not None and p.get("sport"):
                        locked[(p["sport"], str(p["id"]))] = float(p["prob"])
        except Exception:
            pass
        rows = db.query(PickResult).filter(PickResult.settled_date >= since).all()

    def blank():
        return {"n": 0, "wins": 0, "units": 0.0, "clv_beat": 0, "clv_total": 0}

    by, ov = {}, blank()
    for r in rows:
        if _is_push(r) or r.taken_odds is None or abs(r.taken_odds) < 100:
            continue
        prob = r.prob if getattr(r, "prob", None) is not None else locked.get((r.sport, str(r.ref)))
        if prob is None:
            continue
        imp = _implied(float(r.taken_odds))
        need = min_edge
        if r.settled_date and r.settled_date >= _WAGER_RULES_FROM:
            need = max(min_edge, _SPORT_MIN_EDGE.get(r.sport, 0.0))
        if _calibrate(r.sport, prob) - imp < need:
            continue
        won = bool(r.correct)
        pl = min(1.0 / imp - 1.0, _WIN_CAP) if won else -1.0
        s = by.setdefault(r.sport, blank())
        for b in (s, ov):
            b["n"] += 1; b["wins"] += won; b["units"] += pl
        if (r.close_odds is not None and abs(r.close_odds) >= 100
                and float(r.close_odds) != float(r.taken_odds)):
            beat = imp < _implied(float(r.close_odds))
            for b in (s, ov):
                b["clv_total"] += 1; b["clv_beat"] += 1 if beat else 0

    def finish(s):
        n = s["n"]
        return {"wagers": n, "wins": s["wins"], "losses": n - s["wins"],
                "units": round(s["units"], 2),
                "roi_pct": round(100.0 * s["units"] / n, 1) if n else None,
                "win_pct": round(100.0 * s["wins"] / n, 1) if n else None,
                "clv_beat_pct": round(100.0 * s["clv_beat"] / s["clv_total"], 1) if s["clv_total"] else None,
                "mature": n >= min_sample}

    return {"min_edge": min_edge, "min_sample": min_sample,
            "overall": finish(ov),
            "by_sport": {k: finish(v) for k, v in by.items()}}


@router.get("/api/edges")
def edges_report(days: int = 90, sport: str | None = None):
    """Profitability x-ray: settled priced picks sliced by odds range and by
    sport, each with hit rate, units (flat 1u), ROI, and CLV (did we beat the
    close). This is the bet-selection tool — it shows WHERE the edge actually
    is, so you can lean into the profitable buckets and skip the rest."""
    from models import PickResult

    def _dec(a):
        return 1.0 + (a / 100.0 if a > 0 else 100.0 / (-a))

    def _imp(a):
        return (100.0 / (a + 100.0)) if a > 0 else ((-a) / ((-a) + 100.0))

    def _bucket(o):
        if o <= -250: return "1 heavy_fav (<=-250)"
        if o <= -120: return "2 fav (-250..-120)"
        if o < 120:   return "3 pickem (-120..+120)"
        if o < 250:   return "4 dog (+120..+250)"
        return "5 big_dog (>=+250)"

    def _summarize(bets):
        n = len(bets)
        if not n:
            return None
        wins = sum(1 for b in bets if b["won"])
        units = sum(min(_dec(b["odds"]) - 1.0, _WIN_CAP) if b["won"] else -1.0 for b in bets)
        clv = [b for b in bets if b["close"] is not None]
        beat = sum(1 for b in clv if _imp(b["odds"]) < _imp(b["close"]))
        avg_clv = (sum(_imp(b["close"]) - _imp(b["odds"]) for b in clv) / len(clv) * 100.0) if clv else None
        return {
            "n": n, "wins": wins, "losses": n - wins,
            "hit_rate": round(100.0 * wins / n, 1),
            "units": round(units, 2), "roi_pct": round(100.0 * units / n, 1),
            "clv_beat_pct": round(100.0 * beat / len(clv), 1) if clv else None,
            "avg_clv_pts": round(avg_clv, 2) if avg_clv is not None else None,
            "priced_for_clv": len(clv),
        }

    since = dt.datetime.now() - dt.timedelta(days=days)
    by_bucket, by_sport = {}, {}
    with SessionLocal() as db:
        q = db.query(PickResult).filter(PickResult.settled_date >= since)
        if sport:
            q = q.filter(PickResult.sport == sport)
        for r in q.all():
            if _is_push(r) or r.taken_odds is None or abs(r.taken_odds) < 100:
                continue                       # abs<100 = invalid American = junk row
            bet = {"odds": r.taken_odds, "won": bool(r.correct), "close": r.close_odds}
            by_bucket.setdefault(_bucket(r.taken_odds), []).append(bet)
            by_sport.setdefault(r.sport, []).append(bet)

    out = {"days": days, "sport": sport or "all",
           "by_odds_bucket": {k: _summarize(v) for k, v in sorted(by_bucket.items())},
           "by_sport": {k: _summarize(v) for k, v in sorted(by_sport.items())},
           "note": ("CLV beat% > 50 and positive avg_clv_pts means you're systematically "
                    "getting better prices than the close \u2014 the strongest signal you're +EV. "
                    "Chase ROI/units, not hit rate.")}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


# ---- performance ----
@router.get("/api/performance")
def performance(days: int = 30, sport: str | None = None):
    """
    Units won/lost, ROI, and CLV over the last N days, from settled picks that
    have captured odds. Honest about coverage: only picks with a recorded line
    count toward units/ROI/CLV; everything else still counts toward W/L.
    """
    from models import PickResult
    from clv import summarize
    import odds_api
    since = dt.datetime.now() - dt.timedelta(days=days)
    bets = []
    wins = losses = 0
    with SessionLocal() as db:
        q = db.query(PickResult).filter(PickResult.settled_date >= since)
        if sport:
            q = q.filter(PickResult.sport == sport)
        for r in q.all():
            if _is_push(r):
                continue                       # draw/canceled = push, off the record
            if r.correct:
                wins += 1
            else:
                losses += 1
            if r.taken_odds is not None and abs(r.taken_odds) >= 100:
                bets.append({"odds": r.taken_odds, "won": bool(r.correct),
                             "close_odds": r.close_odds})
    s = summarize(bets)
    # overall record includes picks without odds; betting metrics only the priced ones
    s["record_wins"] = wins
    s["record_losses"] = losses
    s["record_total"] = wins + losses
    s["odds_enabled"] = odds_api.enabled()
    s["odds_quota"] = odds_api.quota() if odds_api.enabled() else None
    s["odds_spend_today"] = odds_api.spend_today() if odds_api.enabled() else None
    s["days"] = days
    return s


# ---- picks record (per-view W/L) ----
@router.get("/api/picks/record")
def picks_record(view: str = "free", date: str | None = None):
    """
    W/L for a specific view (free|best): today's settled picks AND a rolling
    30-day figure, counting only games that view actually surfaced.
    """
    from models import PickResult, PickLog
    target = dt.date.fromisoformat(date) if date else dt.date.today()

    def tally(since_dt, until_dt):
        wins = losses = 0
        items = []
        with SessionLocal() as db:
            logged = db.query(PickLog).filter(PickLog.view == view,
                                              PickLog.shown_date >= since_dt,
                                              PickLog.shown_date <= until_dt).all()
            keys = {}
            for l in logged:
                keys.setdefault((l.sport, l.ref), l.shown_date)
            if not keys:
                return 0, 0, []
            results = {(r.sport, r.ref): r for r in
                       db.query(PickResult).filter(PickResult.settled_date >= since_dt,
                                                   PickResult.settled_date <= until_dt + dt.timedelta(days=2)).all()}
            # Team sports are recommended against the spread from the cutover on,
            # so those picks are graded ATS (cover/no; pushes don't count).
            import main as _m
            ats_res = {}
            try:
                from models import ATSResult
                ats_res = {(r.sport, r.ref): r.result for r in
                           db.query(ATSResult).filter(ATSResult.settled_date >= since_dt,
                                                      ATSResult.settled_date <= until_dt + dt.timedelta(days=2)).all()}
            except Exception:
                ats_res = {}
            for k, shown in keys.items():
                if k[0] in _m.ATS_SPORTS and shown and shown >= _m.ATS_PICKS_CUTOVER:
                    res = ats_res.get(k)
                    if res not in ("cover", "no"):
                        continue
                    won = res == "cover"
                else:
                    r = results.get(k)
                    if not r:
                        continue
                    won = bool(r.correct)
                if won:
                    wins += 1
                else:
                    losses += 1
                items.append({"sport": k[0], "ref": k[1], "won": won})
        return wins, losses, items

    # today (the picks shown for `target`)
    d0 = dt.datetime.combine(target, dt.time.min)
    d1 = dt.datetime.combine(target, dt.time.max)
    tw, tl, items = tally(d0, d1)
    tt = tw + tl

    # rolling 30 days -- but never before the value rules (Dec 5 2026): earlier
    # Free Picks / Best Bets were the likeliest winners at no-market chalk prices,
    # and a 90%+ hit rate on those says nothing about beating a sportsbook.
    m0 = dt.datetime.combine(target - dt.timedelta(days=30), dt.time.min)
    since = None
    if m0 < VALUE_RULES_FROM:
        m0, since = VALUE_RULES_FROM, VALUE_RULES_FROM.date().isoformat()
    mw, ml, _ = tally(m0, d1)
    mt = mw + ml

    return {
        "view": view, "date": target.isoformat(),
        "today": {"wins": tw, "losses": tl, "total": tt,
                  "hit_rate": round(100 * tw / tt) if tt else None, "items": items},
        "month": {"wins": mw, "losses": ml, "total": mt, "since": since,
                  "hit_rate": round(100 * mw / mt) if mt else None},
    }


@router.get("/api/ratings/reset-volume")
def _ratings_reset_volume(confirm: str = ""):
    """Delete the stale /data/ratings.json (an old, small feed-built file) so the app
    loads your committed ratings file instead, then hot-reload the live engine from
    it — no redeploy needed. Mirrors /api/surface/reset-volume but for ratings.

    Why this exists: the startup loader reads /data/ratings.json FIRST, so an old
    2,360-player volume file was shadowing a freshly committed 23k-player file. This
    removes the shadow and loads the committed file in one shot."""
    import os, glob
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to delete /data/ratings.json "
                             "and load your committed ratings file instead"})
    path = "/data/ratings.json"
    existed = os.path.exists(path)
    try:
        if existed:
            os.remove(path)
    except Exception as e:
        return JSONResponse({"error": f"could not delete {path}: {e}"})

    result = {"deleted_volume_file": existed}
    try:
        import main
        rfile = os.environ.get("RATINGS_FILE", "ratings.json")
        # try the configured file first, then the newest committed ratings*.json,
        # skipping anything on /data (that's the volume we just cleared)
        cands = [rfile] + sorted(glob.glob("ratings*.json"),
                                 key=os.path.getmtime, reverse=True)
        loaded, src = 0, None
        for c in cands:
            if c and not str(c).startswith("/data") and os.path.exists(c):
                n = main.engine.load_ratings(c)
                if n:
                    loaded, src = n, c
                    break
        if loaded:
            main._MODEL_STATUS["ratings_loaded"] = loaded
            main._MODEL_STATUS["mode"] = "surface-elo"
        result["loaded_from"] = src
        result["ratings_loaded"] = loaded
        result["note"] = ("now on committed ratings" if loaded
                          else "no committed ratings*.json found in repo root")
    except Exception as e:
        result["reload_error"] = str(e)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/api/model/audit")
def model_audit(sport: str = "tennis", days: int = 3650, min_edge: float = 0.03):
    """Moneyline model audit for one sport, from every settled PRICED pick:
    calibration (model vs market vs reality by probability bucket), the best
    model/market blend by log-loss, and +EV wagers sliced by edge, price and
    sub-league. Read-only diagnostics for tuning."""
    import math
    from models import PickResult
    since = dt.datetime.now() - dt.timedelta(days=days)
    with SessionLocal() as db:
        rows = [r for r in db.query(PickResult).filter(PickResult.sport == sport,
                                                       PickResult.settled_date >= since).all()
                if not _is_push(r) and r.taken_odds is not None and abs(r.taken_odds) >= 100
                and getattr(r, "prob", None) is not None]
    recs = []
    for r in rows:
        imp = _implied(float(r.taken_odds))
        recs.append({"p": float(r.prob), "pc": _calibrate(r.sport, float(r.prob)),
                     "m": min(0.99, imp / 1.045), "imp": imp, "won": bool(r.correct),
                     "odds": float(r.taken_odds), "close": r.close_odds,
                     "sub": getattr(r, "subcat", None) or "-"})
    n = len(recs)
    out = {"sport": sport, "priced_picks": n}
    if not n:
        return out

    def ll(ps):
        return -sum(math.log(max(1e-6, p if x["won"] else 1 - p)) for p, x in zip(ps, recs)) / n

    out["logloss_by_market_weight"] = {
        f"{w:.1f}": round(ll([w * x["m"] + (1 - w) * x["pc"] for x in recs]), 4)
        for w in [i / 10 for i in range(11)]}
    out["brier_model_cal"] = round(sum((x["pc"] - x["won"]) ** 2 for x in recs) / n, 4)
    out["brier_market"] = round(sum((x["m"] - x["won"]) ** 2 for x in recs) / n, 4)
    cal = {}
    for x in recs:
        b = min(9, int(x["p"] * 10))
        c = cal.setdefault(f"{b/10:.1f}-{(b+1)/10:.1f}", {"n": 0, "model": 0.0, "model_cal": 0.0, "market": 0.0, "won": 0})
        c["n"] += 1; c["model"] += x["p"]; c["model_cal"] += x["pc"]; c["market"] += x["m"]; c["won"] += x["won"]
    out["calibration"] = {k: {"n": v["n"], "model": round(v["model"] / v["n"], 3),
                              "model_cal": round(v["model_cal"] / v["n"], 3),
                              "market": round(v["market"] / v["n"], 3),
                              "actual": round(v["won"] / v["n"], 3)} for k, v in sorted(cal.items())}

    def summ(bs):
        k = len(bs)
        if not k:
            return None
        w = sum(1 for b in bs if b["won"])
        u = sum(min(1 / b["imp"] - 1, _WIN_CAP) if b["won"] else -1 for b in bs)
        cl = [b for b in bs if b["close"] is not None and abs(b["close"]) >= 100]
        beat = sum(1 for b in cl if b["imp"] < _implied(float(b["close"])))
        return {"n": k, "win_pct": round(100 * w / k, 1), "units": round(u, 2),
                "roi_pct": round(100 * u / k, 1),
                "clv_beat_pct": round(100 * beat / len(cl), 1) if cl else None}

    wag = [x for x in recs if x["pc"] - x["imp"] >= min_edge]
    out["all_priced"] = summ(recs)
    out["wagers"] = summ(wag)
    eb = {}
    for x in wag:
        e = x["pc"] - x["imp"]
        key = "3-5%" if e < .05 else "5-8%" if e < .08 else "8-12%" if e < .12 else "12-20%" if e < .20 else "20%+"
        eb.setdefault(key, []).append(x)
    out["wagers_by_edge"] = {k: summ(v) for k, v in sorted(eb.items())}
    ob = {}
    for x in wag:
        o = x["odds"]
        key = ("1 <=-250" if o <= -250 else "2 -250..-120" if o <= -120 else "3 -120..+120" if o < 120
               else "4 +120..+250" if o < 250 else "5 +250+")
        ob.setdefault(key, []).append(x)
    out["wagers_by_price"] = {k: summ(v) for k, v in sorted(ob.items())}
    sb = {}
    for x in wag:
        sb.setdefault(x["sub"], []).append(x)
    out["wagers_by_sub"] = {k: summ(v) for k, v in sorted(sb.items())}
    # what if a wager also had to agree with the market's favourite / had a cap
    out["wagers_edge_capped_8"] = summ([x for x in wag if x["pc"] - x["imp"] < .08])
    out["wagers_fav_only"] = summ([x for x in wag if x["imp"] >= 0.5])
    out["wagers_dog_only"] = summ([x for x in wag if x["imp"] < 0.5])
    return out


@router.get("/api/model/leakcheck")
def model_leakcheck(sport: str = "ufc", days: int = 3650):
    """Did a settled pick's side change between the pre-game snapshot and the
    side graded? (A side recomputed AFTER the game from post-game records leaks
    the result.) Compares PickResult.predicted with OddsSnapshot.side."""
    from models import PickResult, OddsSnapshot
    since = dt.datetime.now() - dt.timedelta(days=days)
    with SessionLocal() as db:
        res = db.query(PickResult).filter(PickResult.sport == sport,
                                          PickResult.settled_date >= since).all()
        snaps = {s.ref: s for s in db.query(OddsSnapshot).filter(OddsSnapshot.sport == sport).all()}
    n = same = diff = 0
    rec_graded = [0, 0]
    rec_snap = [0, 0]
    for r in res:
        if _is_push(r):
            continue
        s = snaps.get(str(r.ref))
        if not s or not s.side:
            continue
        n += 1
        if s.side == r.predicted:
            same += 1
        else:
            diff += 1
        rec_graded[0 if r.correct else 1] += 1
        if r.actual in ("home", "away", "draw"):
            rec_snap[0 if s.side == r.actual else 1] += 1
    return {"sport": sport, "settled_with_snapshot": n, "same_side": same, "side_changed": diff,
            "record_as_graded": f"{rec_graded[0]}-{rec_graded[1]}",
            "record_using_pregame_snapshot_side": f"{rec_snap[0]}-{rec_snap[1]}",
            "settled_total": len(res)}


@router.get("/api/admin/regrade-pregame")
def regrade_pregame(sport: str = "ufc", confirm: str = "", undo: str = ""):
    """Correct settled picks whose GRADED side differs from the side the model
    held before the game (OddsSnapshot.side, last pre-game read with a price).
    Those rows were graded on a pick recomputed after the result (look-ahead).
    Backs every changed row up to /data first; ?undo=<backup file> restores.
    Without confirm=yes it only previews."""
    import json as _json
    import os as _os
    from models import PickResult, OddsSnapshot
    if undo:
        path = undo if undo.startswith("/data/") else f"/data/{undo}"
        try:
            with open(path) as f:
                bk = _json.load(f)
            with SessionLocal() as db:
                n = 0
                for b in bk["rows"]:
                    r = db.query(PickResult).filter_by(sport=b["sport"], ref=b["ref"]).first()
                    if r:
                        r.predicted, r.correct = b["predicted"], bool(b["correct"])
                        n += 1
                db.commit()
            return {"restored": n, "from": path}
        except Exception as e:
            return {"error": str(e)}
    with SessionLocal() as db:
        snaps = {s.ref: s for s in db.query(OddsSnapshot).filter(OddsSnapshot.sport == sport).all()}
        rows = db.query(PickResult).filter(PickResult.sport == sport).all()
        changes = []
        for r in rows:
            if _is_push(r):
                continue
            s = snaps.get(str(r.ref))
            if not s or not s.side or s.side == r.predicted or r.actual not in ("home", "away"):
                continue
            changes.append((r, s.side))
        before = sum(1 for r in rows if not _is_push(r) and r.correct)
        preview = {"sport": sport, "rows_to_correct": len(changes),
                   "wins_flipped_to_losses": sum(1 for r, sd in changes if r.correct and sd != r.actual),
                   "losses_flipped_to_wins": sum(1 for r, sd in changes if not r.correct and sd == r.actual)}
        if confirm != "yes":
            preview["note"] = "preview only — add &confirm=yes to apply (backed up first)"
            return preview
        ts = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%S")
        path = f"/data/regrade_{sport}_{ts}.json"
        backup = {"sport": sport, "at": ts, "rows": [
            {"sport": r.sport, "ref": str(r.ref), "predicted": r.predicted, "correct": bool(r.correct)}
            for r, _ in changes]}
        with open(path, "w") as f:
            _json.dump(backup, f)
        for r, sd in changes:
            r.predicted = sd
            r.correct = (sd == r.actual)
        db.commit()
        _acc_cache["data"] = None
        preview["applied"] = True
        preview["backup"] = path
        preview["undo"] = f"/api/admin/regrade-pregame?undo={_os.path.basename(path)}"
        return preview


@router.get("/api/props/audit")
def props_audit(sport: str = "", days: int = 3650):
    """Graded player props sliced by how far the projection is from the line,
    by OVER/UNDER, by stat and by price — where the prop model actually wins."""
    from models import PropResult
    since = dt.datetime.now() - dt.timedelta(days=days)
    with SessionLocal() as db:
        q = db.query(PropResult).filter(PropResult.settled_date >= since,
                                        PropResult.correct.isnot(None))
        if sport:
            q = q.filter(PropResult.sport == sport)
        rows = q.all()

    def pl(r):
        o = r.odds if (r.odds is not None and abs(r.odds) >= 100) else -110
        if r.correct:
            return (o / 100.0) if o > 0 else (100.0 / abs(o))
        return -1.0

    def summ(rs):
        n = len(rs)
        if not n:
            return None
        w = sum(1 for r in rs if r.correct)
        u = sum(pl(r) for r in rs)
        priced = sum(1 for r in rs if r.odds is not None and abs(r.odds) >= 100)
        return {"n": n, "hit_pct": round(100 * w / n, 1), "units": round(u, 1),
                "roi_pct": round(100 * u / n, 1), "priced": priced}

    def rel(r):
        return abs(r.projection - r.line) / max(0.5, abs(r.line))

    out = {"sport": sport or "all", "graded": len(rows), "all": summ(rows)}
    out["by_lean"] = {k: summ([r for r in rows if r.lean == k]) for k in ("OVER", "UNDER")}
    gb = {}
    for r in rows:
        e = rel(r)
        k = ("a <5%" if e < .05 else "b 5-10%" if e < .10 else "c 10-20%" if e < .20
             else "d 20-35%" if e < .35 else "e 35%+")
        gb.setdefault(k, []).append(r)
    out["by_gap"] = {k: summ(v) for k, v in sorted(gb.items())}
    out["by_gap_and_lean"] = {f"{k} {ln}": summ([r for r in v if r.lean == ln])
                              for k, v in sorted(gb.items()) for ln in ("OVER", "UNDER")}
    sb = {}
    for r in rows:
        sb.setdefault(f"{r.sport}:{r.stat}", []).append(r)
    out["by_stat"] = {k: summ(v) for k, v in sorted(sb.items(), key=lambda kv: -len(kv[1])) if len(v) >= 30}
    ob = {}
    for r in rows:
        if r.odds is None or abs(r.odds) < 100:
            k = "unpriced"
        else:
            o = r.odds
            k = ("1 <=-200" if o <= -200 else "2 -200..-130" if o <= -130 else "3 -130..+100" if o < 100
                 else "4 plus money")
        ob.setdefault(k, []).append(r)
    out["by_price"] = {k: summ(v) for k, v in sorted(ob.items())}
    # line height: stars (high lines) vs role players (low lines), per stat family
    lb = {}
    for r in rows:
        k = "pts-like line>=20" if r.line >= 20 else "line 10-20" if r.line >= 10 else "line 3-10" if r.line >= 3 else "line <3"
        lb.setdefault(k, []).append(r)
    out["by_line_size"] = {k: summ(v) for k, v in sorted(lb.items())}
    return out


@router.get("/api/props/calib")
def props_calib(priced_only: int = 1, days: int = 3650):
    """Fit prop_value's bias + model-weight on graded props: log-loss of the
    calibrated P(over) against what happened, per stat family, over a grid.
    Also reports the hit rate of the chosen side when the edge is >= 3 points
    (at -110 when the price wasn't stored)."""
    import math
    import prop_value as PV
    from models import PropResult
    since = dt.datetime.now() - dt.timedelta(days=days)
    with SessionLocal() as db:
        q = db.query(PropResult).filter(PropResult.settled_date >= since,
                                        PropResult.actual.isnot(None))
        rows = [r for r in q.all() if r.actual != r.line and r.line is not None
                and r.projection is not None]
    if priced_only:
        rows = [r for r in rows if r.odds is not None and abs(r.odds) >= 100]
    fams = {}
    for r in rows:
        fams.setdefault(PV.stat_family(r.stat), []).append(r)
    grid_b = [0.85, 0.90, 0.93, 0.96, 1.0, 1.04]
    grid_w = [0.0, 0.25, 0.5, 0.75, 1.0]

    def score(rs, b, w):
        ll = 0.0
        hits = n = 0
        for r in rs:
            m = PV.calibrated_mean(r.projection, r.line, r.stat, bias=b, weight=w)
            po = min(0.995, max(0.005, PV.p_over(m, r.line, r.stat)))
            over = r.actual > r.line
            ll += -math.log(po if over else 1 - po)
            # pick the side vs a -110 two-way market (no-vig 50/50)
            e = max(po, 1 - po) - 0.5
            if e >= 0.03:
                n += 1
                hits += 1 if ((po >= 0.5) == over) else 0
        return ll / max(1, len(rs)), n, hits

    out = {"rows": len(rows), "priced_only": bool(priced_only), "families": {}}
    for fam, rs in sorted(fams.items(), key=lambda kv: -len(kv[1])):
        if len(rs) < 60:
            continue
        best = None
        table = {}
        for b in grid_b:
            for w in grid_w:
                ll, n, h = score(rs, b, w)
                table[f"b{b}_w{w}"] = round(ll, 4)
                if best is None or ll < best[0]:
                    best = (ll, b, w, n, h)
        base_ll = score(rs, 1.0, 1.0)
        line_only = score(rs, 1.0, 0.0)
        cur = score(rs, PV.BIAS.get(fam, PV.BIAS["default"]), PV.MODEL_WEIGHT)
        out["families"][fam] = {
            "n": len(rs), "over_rate": round(sum(1 for r in rs if r.actual > r.line) / len(rs), 3),
            "mean_actual_over_proj": round(sum(r.actual for r in rs) / max(1e-9, sum(r.projection for r in rs)), 3),
            "best": {"bias": best[1], "weight": best[2], "logloss": round(best[0], 4),
                     "plays_edge3": best[3], "hit_pct": round(100 * best[4] / best[3], 1) if best[3] else None},
            "raw_model_logloss": round(base_ll[0], 4),
            "line_only_logloss": round(line_only[0], 4),
            "current_params": {"logloss": round(cur[0], 4), "plays_edge3": cur[1],
                               "hit_pct": round(100 * cur[2] / cur[1], 1) if cur[1] else None},
        }
    return out
