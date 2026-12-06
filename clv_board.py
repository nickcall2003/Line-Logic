"""
clv_board.py — every model opinion measured against the closing line.

Win-loss on 27 posted plays can't tell skill from luck for months. The closing
line can: if the market keeps moving toward the side the model took, the model
knew something the opening price didn't. This scores EVERY graded game the
model had an opinion on, not just the plays we posted:

  Spreads   (ATSResult + OddsSnapshot): the model's side against the opening
            spread; did the spread then move toward that side by the close?
  Moneyline (PickResult): the price at first sighting vs the last pre-game
            price for the model's side, in implied-probability points.

Cut by sport, by how big the model's edge was at the open, and for posted
plays vs everything. `license()` turns it into the rule that decides which
sport+market may post official plays (see main._is_value_play).
"""
from __future__ import annotations

import datetime as dt
import time

_CACHE = {"t": 0.0, "data": None}
TTL = 600
# A market keeps posting while it's unproven (sample below MIN_N) or proven
# (leans beat the close at least BEAT_MIN of the time). Proven-bad markets stop.
MIN_N = 120
BEAT_MIN = 0.50
SPREAD_BANDS = [(0, 2, "under 2 pts"), (2, 4, "2–4 pts"), (4, 7, "4–7 pts"), (7, 99, "7+ pts")]
ML_BANDS = [(-99, 0, "no edge"), (0, 3, "0–3 pts"), (3, 6, "3–6 pts"), (6, 99, "6+ pts")]


def _imp(o):
    try:
        o = float(o)
    except (TypeError, ValueError):
        return None
    if -100 < o < 100:
        return None
    return 100.0 / (o + 100.0) if o > 0 else -o / (-o + 100.0)


def _blank():
    return {"n": 0, "toward": 0, "against": 0, "flat": 0, "move": 0.0, "won": 0, "graded": 0}


def _add(d, move, won):
    d["n"] += 1
    if move > 1e-9:
        d["toward"] += 1
    elif move < -1e-9:
        d["against"] += 1
    else:
        d["flat"] += 1
    d["move"] += move
    if won is not None:
        d["graded"] += 1
        d["won"] += 1 if won else 0


def _fin(d, unit):
    moved = d["toward"] + d["against"]
    return {"n": d["n"], "moved": moved, "toward": d["toward"], "against": d["against"], "flat": d["flat"],
            "beat_pct": round(100.0 * d["toward"] / moved, 1) if moved else None,
            "avg_move": round(d["move"] / d["n"], 2) if d["n"] else None, "unit": unit,
            "win_pct": round(100.0 * d["won"] / d["graded"], 1) if d["graded"] else None}


def build(db, days=None):
    from models import ATSResult, OddsSnapshot, PickResult, PostedPlay
    since = (dt.datetime.utcnow() - dt.timedelta(days=days)) if days else None
    snaps = {}
    for s in db.query(OddsSnapshot).all():
        snaps[(s.sport, str(s.ref))] = s
    posted = {(p.sport, str(p.ref), p.kind) for p in db.query(PostedPlay.sport, PostedPlay.ref, PostedPlay.kind).all()}
    out = {"spread": {}, "moneyline": {}, "posted": {}}

    # --- spreads: model side vs the opener, did the close move our way? ---
    q = db.query(ATSResult)
    if since:
        q = q.filter(ATSResult.settled_date >= since)
    for r in q.all():
        s = snaps.get((r.sport, str(r.ref)))
        if s is None or s.last_spread is None or r.open_spread is None:
            continue
        op, cl = float(r.open_spread), float(s.last_spread)
        move = (op - cl) if r.pick_side == "home" else (cl - op)      # points the line moved toward our side
        gap = abs(float(r.model_margin) + op)
        won = None if r.result == "push" else bool(r.covered)
        sp = out["spread"].setdefault(r.sport, {"all": _blank(), "bands": {b[2]: _blank() for b in SPREAD_BANDS}})
        _add(sp["all"], move, won)
        for lo, hi, lab in SPREAD_BANDS:
            if lo <= gap < hi:
                _add(sp["bands"][lab], move, won)
        if (r.sport, str(r.ref), "spread") in posted:
            _add(out["posted"].setdefault(f"{r.sport}|spread", _blank()), move, won)

    # --- moneyline: price at first sighting vs the last pre-game price ---
    q = db.query(PickResult)
    if since:
        q = q.filter(PickResult.settled_date >= since)
    for r in q.all():
        if r.taken_odds is None or r.close_odds is None:
            continue
        a, b = _imp(r.taken_odds), _imp(r.close_odds)
        if a is None or b is None:
            continue
        move = 100.0 * (b - a)                                  # pts of implied prob gained
        edge = (100.0 * (float(r.prob) - a)) if r.prob is not None else None
        ml = out["moneyline"].setdefault(r.sport, {"all": _blank(), "bands": {b_[2]: _blank() for b_ in ML_BANDS}})
        _add(ml["all"], move, bool(r.correct))
        if edge is not None:
            for lo, hi, lab in ML_BANDS:
                if lo <= edge < hi:
                    _add(ml["bands"][lab], move, bool(r.correct))
        if (r.sport, str(r.ref), "moneyline") in posted:
            _add(out["posted"].setdefault(f"{r.sport}|moneyline", _blank()), move, bool(r.correct))

    res = {"generated": dt.datetime.utcnow().isoformat() + "Z", "min_n": MIN_N, "beat_min": round(100 * BEAT_MIN),
           "spread": [], "moneyline": [], "posted": []}
    for mk, unit in (("spread", "pts"), ("moneyline", "prob pts")):
        for sport, d in sorted(out[mk].items(), key=lambda kv: -kv[1]["all"]["n"]):
            row = dict(_fin(d["all"], unit), sport=sport)
            row["bands"] = [dict(_fin(d["bands"][lab], unit), band=lab) for *_, lab in (SPREAD_BANDS if mk == "spread" else ML_BANDS)]
            row["status"] = _status(row)
            res[mk].append(row)
    for key, d in out["posted"].items():
        sp, mk = key.split("|")
        res["posted"].append(dict(_fin(d, "pts" if mk == "spread" else "prob pts"), sport=sp, market=mk))
    return res


def _status(row):
    if row["moved"] < MIN_N:
        return "probation"
    return "proven" if (row["beat_pct"] or 0) >= 100 * BEAT_MIN else "failing"


def board(db_factory, days=None):
    if days is None and _CACHE["data"] and time.time() - _CACHE["t"] < TTL:
        return _CACHE["data"]
    with db_factory() as db:
        data = build(db, days=days)
    if days is None:
        _CACHE.update(t=time.time(), data=data)
    return data


def license(db_factory, sport, market):
    """('ok'|'probation'|'failing', row) for a sport+market's leans vs the close."""
    try:
        data = board(db_factory)
    except Exception:
        return "probation", None
    mk = "spread" if market == "spread" else "moneyline"
    row = next((r for r in data.get(mk, []) if r["sport"] == sport), None)
    if row is None:
        return "probation", None
    return ("ok" if row["status"] == "proven" else row["status"]), row
