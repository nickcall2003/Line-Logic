"""
perf_center.py
--------------
Row-level data behind the Performance Command Center on Track Record.

Every graded result the site reports, one compact row each, tagged with the
population it belongs to so the page can filter and re-total them in the
browser without mixing groups:

  P  posted plays      the official betting record (PostedPlay), graded at the
                       posted price and stake
  S  model spreads     the official spread record (ats._official_rows), flat 1u
                       at -110 vs the opening line, as on the homepage
  M  model moneylines  every +EV moneyline read the homepage counts (same rule as
                       /api/edges/wagers + the tennis main-tour total), flat 1u
  X  player props      priced, graded prop projections (research only, never part
                       of any record)

Row: [pop, sport, market, date, odds, stake, result, units, beat, clv, edge, prob]
  market  sp | ml | pr
  result  W | L | P
  beat    1 / 0 / None   did the number beat the close
  clv     spreads + props: points the line moved toward the pick (>0 = beat it)
          moneylines: no-vig CLV %, i.e. what the price was worth at the closing
          fair odds (closing no-vig probability x decimal odds - 1), when both
          sides' closing prices were captured
  edge    posted: model edge %; spreads: model-vs-opener gap in points;
          moneylines: calibrated edge %; props: projection minus line
  prob    the win/cover probability the pick was made at (calibrated), for the
          reliability chart; None where it wasn't stored
"""
from __future__ import annotations

import datetime as dt
import json
import time

_CACHE = {"t": 0.0, "data": None}
TTL = 600
ATS_SPORTS = ("nba", "nfl", "ncaab", "ncaaf", "wnba")
ATS_WIN = 0.909          # same rounding the homepage uses for -110 covers


def _imp(o):
    try:
        o = float(o)
    except Exception:
        return None
    if abs(o) < 100:
        return None
    return (-o) / ((-o) + 100.0) if o < 0 else 100.0 / (o + 100.0)


def _dec(o):
    o = float(o)
    return 1.0 + (o / 100.0 if o > 0 else 100.0 / abs(o))


def _nv_close(snap, side):
    """Closing no-vig probability for 'home'/'away', or None."""
    if snap is None or side not in ("home", "away"):
        return None
    h, a = _imp(getattr(snap, "ml_home_last", None)), _imp(getattr(snap, "ml_away_last", None))
    if h is None or a is None or h + a <= 0:
        return None
    return (h if side == "home" else a) / (h + a)


def _d(x):
    return x.strftime("%Y-%m-%d") if x else None


# Every row graded before the Dec 27, 2026 database loss comes from the
# Performance Center as the site served it that morning
# (restore/perf_rows_20261227.json); the database adds what was graded after.
_LOSS = dt.datetime(2026, 12, 27, 16, 4, 25)
_ARCH = {"rows": None}


def _archive():
    if _ARCH["rows"] is None:
        try:
            import json as _j
            import os as _o
            p = _o.path.join(_o.path.dirname(_o.path.abspath(__file__)), "restore", "perf_rows_20261227.json")
            _ARCH["rows"] = _j.load(open(p))["rows"]
        except Exception:
            _ARCH["rows"] = []
    return _ARCH["rows"]


def _after_loss(t):
    return t is not None and t > _LOSS


def build(db, posted_result, posted_clv, play_units, is_push):
    from models import ATSResult, OddsSnapshot, PickResult, PostedPlay, PropResult, LockedPickSet
    import ats as _ats
    from calibrate import calibrate as _cal
    from reports import _WIN_CAP, TENNIS_UNIT_TOURS, _WAGER_RULES_FROM, _SPORT_MIN_EDGE

    snaps = {(s.sport, str(s.ref)): s for s in db.query(OddsSnapshot).all()}
    rows = []

    arch = _archive()
    a_pdays = {r[3] for r in arch if r[0] == "P"}
    # ---- P: posted plays -------------------------------------------------
    for pp in db.query(PostedPlay).all():
        if pp.kind == "draw":
            continue
        if arch and _d(pp.play_date) in a_pdays:
            continue                       # that slate is in the archive
        res = posted_result(db, pp)
        if res not in ("win", "loss", "push"):
            continue
        u = play_units(pp, res)
        cl_txt, beat = posted_clv(db, pp)
        clv = None
        if pp.kind == "spread":
            try:
                cn = float(str(cl_txt).replace("PK", "0")) if cl_txt is not None else None
            except Exception:
                cn = None
            if cn is not None and pp.line is not None:
                clv = round(float(pp.line) - cn, 1)
        elif pp.kind != "prop":
            pc = _nv_close(snaps.get((pp.sport, str(pp.ref))), pp.side)
            if pc is not None:
                clv = round(100.0 * (pc * _dec(pp.price) - 1.0), 1)
        rows.append(["P", pp.sport, "sp" if pp.kind == "spread" else ("pr" if pp.kind == "prop" else "ml"), _d(pp.play_date),
                     int(pp.price), float(pp.stake_u), {"win": "W", "loss": "L"}.get(res, "P"),
                     round(u, 2), (None if beat is None else int(bool(beat))), clv,
                     round(float(pp.edge_pct), 1) if pp.edge_pct is not None else None,
                     round(float(pp.prob), 3) if pp.prob is not None else None])

    # ---- S: model spreads (official spread record) -----------------------
    try:
        import main as _m
        import math as _math
        from models import ATSPlay
        _cp_logged = {(p.sport, str(p.ref)): float(p.cover_prob) for p in db.query(ATSPlay).all()
                      if p.cover_prob is not None}

        def _cover_p(r, side, op):
            k = (r.sport, str(r.ref))
            if k in _cp_logged:
                return _cp_logged[k]
            sig = _m._ATS_SIGMA.get(r.sport, 12.0)
            ph = 0.5 * (1 + _math.erf(((float(r.model_margin) + float(op)) / sig) / _math.sqrt(2)))
            raw = ph if side == "home" else 1 - ph
            return _m._ats_fav_damp(r.sport, side, op, _m._ats_cal(raw, r.sport))
    except Exception:
        def _cover_p(r, side, op):
            return None
    for r, res, side, op in _ats._official_rows(db):
        if arch and not _after_loss(r.settled_date):
            continue
        s = snaps.get((r.sport, str(r.ref)))
        clv = beat = None
        if s is not None and s.last_spread is not None and op is not None:
            mv = (float(op) - float(s.last_spread)) if side == "home" else (float(s.last_spread) - float(op))
            clv = round(mv, 1)
            beat = None if abs(mv) < 1e-9 else int(mv > 0)
        gap = None
        try:
            gap = round(abs(float(r.model_margin) + float(op)), 1)
        except Exception:
            pass
        rr = {"cover": "W", "no": "L"}.get(res, "P")
        try:
            cp = _cover_p(r, side, op)
            cp = round(float(cp), 3) if cp is not None else None
        except Exception:
            cp = None
        rows.append(["S", r.sport, "sp", _d(r.settled_date), -110, 1.0, rr,
                     ATS_WIN if rr == "W" else (-1.0 if rr == "L" else 0.0), beat, clv, gap, cp])

    # ---- M: model moneylines (the homepage's +EV moneyline record) --------
    locked = {}
    try:
        for row in db.query(LockedPickSet).all():
            for p in json.loads(row.payload):
                if p.get("prob") is not None and p.get("id") is not None and p.get("sport"):
                    locked[(p["sport"], str(p["id"]))] = float(p["prob"])
    except Exception:
        pass
    ml = []
    for r in db.query(PickResult).all():
        if r.sport in ATS_SPORTS or r.sport == "golf":
            continue
        if arch and not _after_loss(r.settled_date):
            continue
        if is_push(r) or r.taken_odds is None or abs(r.taken_odds) < 100:
            continue
        imp = _imp(r.taken_odds)
        prob = r.prob if r.prob is not None else locked.get((r.sport, str(r.ref)))
        if r.sport == "tennis":
            # the homepage's tennis figure: every priced main-tour read
            if (r.subcat or "EARLIER").upper() not in TENNIS_UNIT_TOURS:
                continue
            edge = (_cal(r.sport, prob) - imp) if prob is not None else None
        else:
            if prob is None:
                continue
            edge = _cal(r.sport, prob) - imp
            need = 0.03
            if r.settled_date and r.settled_date >= _WAGER_RULES_FROM:
                need = max(need, _SPORT_MIN_EDGE.get(r.sport, 0.0))
            if edge < need:
                continue
        won = bool(r.correct)
        u = min(1.0 / imp - 1.0, _WIN_CAP) if won else -1.0
        beat = clv = None
        side = str(r.predicted or "").lower()
        pc = _nv_close(snaps.get((r.sport, str(r.ref))), side)
        if pc is not None:
            clv = round(100.0 * (pc * _dec(r.taken_odds) - 1.0), 1)
        if (r.close_odds is not None and abs(r.close_odds) >= 100
                and float(r.close_odds) != float(r.taken_odds)):
            beat = int(imp < _imp(r.close_odds))
        cprob = None
        try:
            cprob = round(float(_cal(r.sport, prob)), 3) if prob is not None else None
        except Exception:
            pass
        ml.append(["M", r.sport, "ml", _d(r.settled_date), int(r.taken_odds), 1.0,
                   "W" if won else "L", round(u, 3), beat, clv,
                   round(100 * edge, 1) if edge is not None else None, cprob])
    # a sport joins the moneyline record once it has 25 graded reads (as on the homepage)
    cnt = {}
    for x in ml + [r for r in arch if r[0] == "M"]:
        cnt[x[1]] = cnt.get(x[1], 0) + 1
    rows += [x for x in ml if cnt.get(x[1], 0) >= 25]

    # ---- X: player props (research) --------------------------------------
    try:
        from prop_tracking import _SKEW_STATS, _stat_key
    except Exception:
        _SKEW_STATS, _stat_key = set(), (lambda s: s)
    for r in db.query(PropResult).filter(PropResult.odds.isnot(None), PropResult.actual.isnot(None)).all():
        if _stat_key(r.stat) in _SKEW_STATS or abs(r.odds or 0) < 100:
            continue
        if arch and not _after_loss(r.settled_date):
            continue
        res = "P" if r.correct is None else ("W" if r.correct else "L")
        u = 0.0 if res == "P" else ((_dec(r.odds) - 1.0) if res == "W" else -1.0)
        clv = beat = None
        if r.open_line is not None and r.line is not None:
            mv = (float(r.line) - float(r.open_line)) if str(r.lean).upper() == "OVER" else (float(r.open_line) - float(r.line))
            clv = round(mv, 1)
            beat = None if abs(mv) < 1e-9 else int(mv > 0)
        edge = None
        try:
            edge = round(float(r.projection) - float(r.line), 1)
        except Exception:
            pass
        rows.append(["X", r.sport, "pr", _d(r.settled_date), int(r.odds), 1.0, res,
                     round(u, 3), beat, clv, edge, None])

    rows += [list(r) for r in arch]
    rows.sort(key=lambda x: x[3] or "")
    return rows


def payload(db_factory, posted_result, posted_clv, play_units, is_push):
    now = time.time()
    if _CACHE["data"] is not None and now - _CACHE["t"] < TTL:
        return _CACHE["data"]
    with db_factory() as db:
        rows = build(db, posted_result, posted_clv, play_units, is_push)
    data = {
        "generated": dt.datetime.utcnow().isoformat() + "Z",
        "cols": ["pop", "sport", "market", "date", "odds", "stake", "result", "units", "beat", "clv", "edge", "prob"],
        "pops": {"P": "Posted plays", "S": "Model spreads", "M": "Model moneylines", "X": "Player props (research)"},
        "rows": rows,
    }
    _CACHE.update(t=now, data=data)
    return data


# ---- daily model health -------------------------------------------------
# Rolling 14-day closing-line check per group, sport and market. CLV settles
# within hours, so it is the earliest warning that a sport's pricing has
# slipped (a new data issue, a stale input), long before win-loss can tell.
HEALTH_DAYS = 14
HEALTH_MIN_N = 25
HEALTH_BEAT_MIN = 45.0          # % of closes beaten
HEALTH_ML_CLV_MIN = -0.5        # avg no-vig CLV, %
HEALTH_SP_CLV_MIN = -0.25       # avg points moved toward the pick


def health(data, days=HEALTH_DAYS):
    cut = (dt.datetime.utcnow() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    groups = {}
    for r in (data or {}).get("rows", []):
        if (r[3] or "") < cut or r[0] == "X":
            continue
        g = groups.setdefault((r[0], r[1], r[2]), {"n": 0, "w": 0, "l": 0, "u": 0.0, "bn": 0, "bi": 0, "cn": 0, "cs": 0.0})
        g["n"] += 1
        g["w"] += r[6] == "W"
        g["l"] += r[6] == "L"
        g["u"] += r[7]
        if r[8] is not None:
            g["bn"] += 1
            g["bi"] += r[8]
        if r[9] is not None:
            g["cn"] += 1
            g["cs"] += r[9]
    pops = (data or {}).get("pops", {})
    out = []
    for (pop, sp, mk), g in sorted(groups.items()):
        beat = round(100.0 * g["bi"] / g["bn"], 1) if g["bn"] else None
        clv = round(g["cs"] / g["cn"], 2) if g["cn"] else None
        flags = []
        if g["bn"] >= HEALTH_MIN_N and beat is not None and beat < HEALTH_BEAT_MIN:
            flags.append(f"beat the close only {beat}% of {g['bn']}")
        if g["cn"] >= HEALTH_MIN_N and clv is not None:
            if mk == "ml" and clv < HEALTH_ML_CLV_MIN:
                flags.append(f"average no-vig CLV {clv}% on {g['cn']}")
            if mk != "ml" and clv < HEALTH_SP_CLV_MIN:
                flags.append(f"lines moved {clv} pts against on average ({g['cn']})")
        out.append({"group": pops.get(pop, pop), "sport": sp, "market": {"sp": "spread", "ml": "moneyline", "pr": "player prop"}.get(mk, mk),
                    "n": g["n"], "record": f"{g['w']}-{g['l']}", "units": round(g["u"], 2),
                    "beat_close_pct": beat, "beat_n": g["bn"],
                    "avg_clv": clv, "clv_unit": "%" if mk == "ml" else "pts", "clv_n": g["cn"],
                    "ok": not flags, "flags": flags})
    return {"days": days, "generated": dt.datetime.utcnow().isoformat() + "Z",
            "thresholds": {"min_n": HEALTH_MIN_N, "beat_min_pct": HEALTH_BEAT_MIN,
                           "ml_clv_min_pct": HEALTH_ML_CLV_MIN, "spread_clv_min_pts": HEALTH_SP_CLV_MIN},
            "flagged": [x for x in out if not x["ok"]], "groups": out}
