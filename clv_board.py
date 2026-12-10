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

    # --- the STRICT test: the model's read at the open (recorded at first
    # sighting, never updated) against the close, with the juice removed on
    # moneylines. Grows from Dec 6, 2026; replaces the read below as it fills.
    strict = {"spread": {}, "moneyline": {}}
    ats_by = {(r.sport, str(r.ref)): r for r in db.query(ATSResult).all()}
    pr_by = {(r.sport, str(r.ref)): r for r in db.query(PickResult).all()}
    import ats as _ats
    for k, s in snaps.items():
        if s.open_margin is not None and s.open_spread is not None and s.last_spread is not None and k in ats_by:
            side = _ats.pick_side(float(s.open_margin), float(s.open_spread))
            if side:
                op, cl = float(s.open_spread), float(s.last_spread)
                move = (op - cl) if side == "home" else (cl - op)
                am = float(ats_by[k].actual_margin)
                c = (am + op) if side == "home" else (-am - op)
                _add(strict["spread"].setdefault(k[0], _blank()), move, None if c == 0 else c > 0)
        if (s.open_prob_home is not None and None not in (s.ml_home_open, s.ml_away_open, s.ml_home_last, s.ml_away_last)
                and k in pr_by):
            side = "home" if s.open_prob_home >= 0.5 else "away"
            ho, ao, hl, al = (_imp(s.ml_home_open), _imp(s.ml_away_open), _imp(s.ml_home_last), _imp(s.ml_away_last))
            if None in (ho, ao, hl, al):
                continue
            nv_o = (ho if side == "home" else ao) / (ho + ao)
            nv_c = (hl if side == "home" else al) / (hl + al)
            act = str(pr_by[k].actual or "").lower()
            won = (act == side) if act in ("home", "away") else None
            _add(strict["moneyline"].setdefault(k[0], _blank()), 100.0 * (nv_c - nv_o), won)

    # --- timing of posted spread plays: points gained/lost between the open and
    # the moment we posted, and between posting and the close ---
    tim = {"n": 0, "open_to_post": 0.0, "post_to_close": 0.0}
    for p in db.query(PostedPlay).filter(PostedPlay.kind == "spread").all():
        s = snaps.get((p.sport, str(p.ref)))
        if s is None or s.open_spread is None or s.last_spread is None or p.line is None or p.side not in ("home", "away"):
            continue
        op = float(s.open_spread) if p.side == "home" else -float(s.open_spread)
        cl = float(s.last_spread) if p.side == "home" else -float(s.last_spread)
        tim["n"] += 1
        tim["open_to_post"] += float(p.line) - op         # + = we got a better number than the opener
        tim["post_to_close"] += float(p.line) - cl        # + = we beat the close

    res = {"generated": dt.datetime.utcnow().isoformat() + "Z", "min_n": MIN_N, "beat_min": round(100 * BEAT_MIN),
           "spread": [], "moneyline": [], "posted": [],
           "strict": {mk: [dict(_fin(d, "pts" if mk == "spread" else "no-vig pts"), sport=sp)
                           for sp, d in sorted(v.items(), key=lambda kv: -kv[1]["n"])] for mk, v in strict.items()},
           "timing": {"n": tim["n"],
                      "avg_open_to_post": round(tim["open_to_post"] / tim["n"], 2) if tim["n"] else None,
                      "avg_post_to_close": round(tim["post_to_close"] / tim["n"], 2) if tim["n"] else None}}
    for mk, unit in (("spread", "pts"), ("moneyline", "prob pts")):
        for sport, d in sorted(out[mk].items(), key=lambda kv: -kv[1]["all"]["n"]):
            row = dict(_fin(d["all"], unit), sport=sport)
            row["bands"] = [dict(_fin(d["bands"][lab], unit), band=lab) for *_, lab in (SPREAD_BANDS if mk == "spread" else ML_BANDS)]
            # Moneylines: the raw read compares prices WITH the juice in them, and
            # books' margins shrink toward game time (and some feeds were a best-
            # of-N price that drifts longer as books join), so every side's
            # implied % tends to fall -> it reads "against" no matter what the
            # model picked. Only the strict test (juice removed) can judge them.
            row["status"] = _status(row) if mk == "spread" else "probation"
            res[mk].append(row)
    for mk in ("spread", "moneyline"):
        for row in res[mk]:
            srow = next((r for r in res["strict"][mk] if r["sport"] == row["sport"]), None)
            st = _strict_status(srow)
            if st:
                row["status"] = st                          # the strict test, once it has the sample, decides
            row["strict"] = srow
    for key, d in out["posted"].items():
        sp, mk = key.split("|")
        res["posted"].append(dict(_fin(d, "pts" if mk == "spread" else "prob pts"), sport=sp, market=mk))
    return res


def _status(row):
    """The after-the-fact read (final pre-game opinion vs the opener) flatters
    the model: it already knows the news that moved the line. So it can only
    FAIL a market (bad even when flattered), never prove one."""
    if row["moved"] < MIN_N:
        return "probation"
    return "probation" if (row["beat_pct"] or 0) >= 100 * BEAT_MIN else "failing"


def _strict_status(row):
    if row is None or row["moved"] < MIN_N:
        return None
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
    return {"proven": "ok", "failing": "failing"}.get(row["status"], "probation"), row


def trust_fit(db):
    """How much of the model's disagreement with the CLOSING spread shows up in
    the result, per sport: regress the home cover margin at the close
    (actual margin + closing spread) on the model's gap to the close (pre-game
    margin + closing spread). Slope 1 = trust the model fully, 0 = the close
    already knew everything. Also cover rate at the close by gap size."""
    import math
    from models import ATSResult, OddsSnapshot
    snaps = {(s.sport, str(s.ref)): s for s in db.query(OddsSnapshot).filter(OddsSnapshot.last_spread.isnot(None)).all()}
    by = {}
    for r in db.query(ATSResult).all():
        s = snaps.get((r.sport, str(r.ref)))
        if s is None or r.model_margin is None:
            continue
        cl = float(s.last_spread)
        gap = float(r.model_margin) + cl            # + = model likes home vs the close
        cov = float(r.actual_margin) + cl           # + = home covered the close
        by.setdefault(r.sport, []).append((gap, cov))
    out = {}
    for sp, pts in by.items():
        n = len(pts)
        if n < 30:
            continue
        sxx = sum(g * g for g, _ in pts)
        sxy = sum(g * c for g, c in pts)
        beta = sxy / sxx if sxx else 0.0
        res = [c - beta * g for g, c in pts]
        s2 = sum(e * e for e in res) / max(1, n - 1)
        se = math.sqrt(s2 / sxx) if sxx else None
        bands = {}
        for lo, hi, lab in ((0, 1, "<1"), (1, 2, "1-2"), (2, 4, "2-4"), (4, 7, "4-7"), (7, 99, "7+")):
            sel = [(g, c) for g, c in pts if lo <= abs(g) < hi]
            w = sum(1 for g, c in sel if c != 0 and (c > 0) == (g > 0))
            l = sum(1 for g, c in sel if c != 0 and (c > 0) != (g > 0))
            bands[lab] = {"n": w + l, "cover_pct": round(100 * w / (w + l), 1) if (w + l) else None}
        out[sp] = {"n": n, "slope": round(beta, 3), "se": round(se, 3) if se else None, "bands": bands}
    return out


# ---------- automatic trust guard (spreads) ----------
# The fit above answers: when the model disagrees with the CLOSING spread, does
# the result side with the model? Nothing changes on noise. A guard switches on
# only when the data is clear:
#   * a sport's slope is clearly NEGATIVE (slope + 2 SE < 0 on 150+ games):
#     its disagreements with the close are wrong more than right -> hold all of
#     that sport's spread plays;
#   * a gap band (e.g. "7+") covers the close clearly under 50% (upper end of
#     the 95% interval below 50%, 60+ games) -> hold plays of that gap size.
TRUST_MIN_N = 150
TRUST_BAND_MIN_N = 60
_TRUST = {"t": 0.0, "data": None}
_GAP_BANDS = ((0, 1, "<1"), (1, 2, "1-2"), (2, 4, "2-4"), (4, 7, "4-7"), (7, 99, "7+"))


def _wilson_hi(w, n, z=1.96):
    import math
    if not n:
        return 1.0
    p = w / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c + m) / d


def trust(db_factory):
    """trust_fit(), cached 10 minutes, with the guard verdict per sport."""
    if _TRUST["data"] is not None and time.time() - _TRUST["t"] < TTL:
        return _TRUST["data"]
    with db_factory() as db:
        fit = trust_fit(db)
    for sp, r in fit.items():
        se = r.get("se") or 0.0
        r["clear_negative"] = bool(r["n"] >= TRUST_MIN_N and r["slope"] + 2 * se < 0)
        r["clear_positive"] = bool(r["n"] >= TRUST_MIN_N and r["slope"] - 2 * se > 0)
        held = []
        for lab, b in (r.get("bands") or {}).items():
            n, pct = b.get("n") or 0, b.get("cover_pct")
            if n >= TRUST_BAND_MIN_N and pct is not None:
                hi = _wilson_hi(round(n * pct / 100), n)
                b["upper95"] = round(100 * hi, 1)
                if hi < 0.5:
                    held.append(lab)
        r["held_bands"] = held
    _TRUST.update(t=time.time(), data=fit)
    return fit


def trust_hold(db_factory, sport, gap_pts):
    """(True, reason) when the trust guard says not to post this spread play."""
    try:
        r = trust(db_factory).get(sport)
    except Exception:
        return False, None
    if not r:
        return False, None
    if r.get("clear_negative"):
        return True, f"{sport} spread disagreements with the close have lost ({r['n']} games)"
    if gap_pts is not None:
        g = abs(float(gap_pts))
        for lo, hi, lab in _GAP_BANDS:
            if lo <= g < hi and lab in (r.get("held_bands") or []):
                return True, f"{sport} {lab}-point gaps cover the close under 50%"
    return False, None



# ---------- caution (replaces the old hard block) ----------
# A market is never switched off. A play whose kind of read has clearly lost to
# the closing line still posts, at HALF stake, with a visible caution note.
# "Its kind of read" = same sport, market and edge band as the play itself, so
# no-edge leans that would never post can't drag a real edge band down.
# Clearly = the top of the 95% interval on the beat rate is under 50%, with
# CAUTION_MIN_N reads whose line moved. The strict whole-market test, once it
# has MIN_N, can also trigger it. The spread trust guard (trust_hold) feeds in
# the same way.
CAUTION_MIN_N = 100
CAUTION_STAKE = 0.5


def _band_for(market, edge):
    bands = SPREAD_BANDS if market == "spread" else ML_BANDS
    for lo, hi, lab in bands:
        if lo <= edge < hi:
            return lab
    return bands[-1][2]


def caution(db_factory, sport, market, edge, gap_pts=None):
    """None, or a one-line reason this play should go out at reduced stake.
    market: 'spread' | 'moneyline'. edge: the play's edge in the board's units
    (spread: model-vs-line gap in points; moneyline: edge in prob points)."""
    mk = "spread" if market == "spread" else "moneyline"
    try:
        data = board(db_factory)
    except Exception:
        return None
    row = next((r for r in data.get(mk, []) if r["sport"] == sport), None)
    name = sport.upper()
    if row is not None and edge is not None and mk == "spread":     # see build(): raw ML moves are biased
        lab = _band_for(mk, float(edge))
        b = next((x for x in row.get("bands") or [] if x.get("band") == lab), None)
        if b and (b.get("moved") or 0) >= CAUTION_MIN_N:
            hi = _wilson_hi(b["toward"], b["moved"])
            if hi < 0.5:
                what = "spread" if mk == "spread" else "moneyline"
                return (f"{name} {what} reads with a {lab.replace(' pts', ' pt')} edge have moved against the model by game time "
                        f"({b['toward']} of {b['moved']} moved our way)")
    s = (row or {}).get("strict")
    if s and (s.get("moved") or 0) >= MIN_N and _wilson_hi(s["toward"], s["moved"]) < 0.5:
        return (f"{name} {'spread' if mk == 'spread' else 'moneyline'} reads have lost to the closing line "
                f"on the strict test ({s['toward']} of {s['moved']})")
    if mk == "spread":
        held, why = trust_hold(db_factory, sport, gap_pts)
        if held:
            return why
        return None
    # Moneylines (Dec 2026 closing-line review): the raw read is biased AGAINST
    # the model (books' margins shrink toward game time), so it can't prove a
    # market, and the strict no-vig test is new. Until a sport's moneyline reads
    # have MIN_N strict reads, they post at half stake, unless even the biased
    # raw read beats the close comfortably (55%+ on 100+ reads that moved).
    sm = (s or {}).get("moved") or 0
    if sm < MIN_N:
        raw_ok = bool(row) and (row.get("moved") or 0) >= 100 and (row.get("beat_pct") or 0) >= 55
        if not raw_ok:
            return (f"{name} moneyline reads haven't yet been tested against the closing price with the juice "
                    f"removed ({sm} of {MIN_N} so far)")
    return None


# ---------- edge reliability ----------
# Does a stated edge show up in results? For every graded moneyline read with a
# model probability and the price it was read at: group by the edge the model
# claimed (probability points over the price's implied probability) and compare
# with what happened (win rate minus that implied probability), with a 95%
# interval and the share of the stated edge that was realised. Spreads: the
# model's gap to the opening line against the cover rate at -110.
REL_ML_BANDS = ((0, 2, "0-2"), (2, 4, "2-4"), (4, 6, "4-6"), (6, 8, "6-8"), (8, 100, "8+"))
REL_SP_BANDS = ((0, 1, "0-1"), (1, 2, "1-2"), (2, 4, "2-4"), (4, 7, "4-7"), (7, 99, "7+"))
_REL = {"t": 0.0, "data": None}


def reliability(db_factory):
    import math
    if _REL["data"] is not None and time.time() - _REL["t"] < TTL:
        return _REL["data"]
    from models import ATSResult, PickResult
    out = {"moneyline": {}, "spread": {}}
    roles = {}
    with db_factory() as db:
        for r in db.query(PickResult).filter(PickResult.prob.isnot(None), PickResult.taken_odds.isnot(None)).all():
            imp = _imp(r.taken_odds)
            if imp is None or r.actual in (None, "", "push", "void", "canceled"):
                continue
            edge = 100.0 * (float(r.prob) - imp)
            if edge < 0:
                continue
            lab = next(l for lo, hi, l in REL_ML_BANDS if lo <= edge < hi) if edge < 100 else "8+"
            dec = (1 + r.taken_odds / 100) if r.taken_odds > 0 else (1 + 100 / abs(r.taken_odds))
            for key in ("all", r.sport):
                b = out["moneyline"].setdefault(key, {}).setdefault(lab, [0, 0, 0.0, 0.0, 0.0])
                b[0] += 1
                b[1] += bool(r.correct)
                b[2] += edge
                b[3] += imp
                b[4] += (dec - 1) if r.correct else -1.0
        # calibration: every graded straight-up pick with a model probability
        cal = {}
        for r in db.query(PickResult).filter(PickResult.prob.isnot(None)).all():
            if r.actual in (None, "", "push", "void", "canceled"):
                continue
            pr = float(r.prob)
            if not (0.5 <= pr <= 1.0):
                continue
            y = 1.0 if r.correct else 0.0
            imp = _imp(r.taken_odds) if r.taken_odds is not None else None
            mk = (imp / 1.045) if imp is not None else None      # vig removed at a standard 4.5% margin
            bk = min(int((pr - 0.5) / 0.05), 7)
            for key in ("all", r.sport):
                c = cal.setdefault(key, {"n": 0, "bm": 0.0, "nm": 0, "bk": 0.0, "bb": 0.0, "b": {}})
                c["n"] += 1
                c["bm"] += (pr - y) ** 2
                if mk is not None:
                    c["nm"] += 1
                    c["bk"] += (mk - y) ** 2
                    c["bb"] += (pr - y) ** 2
                bb = c["b"].setdefault(bk, [0, 0.0, 0])
                bb[0] += 1
                bb[1] += pr
                bb[2] += y
        out["calibration"] = cal
        for r in db.query(ATSResult).all():
            if r.result == "push" or r.model_margin is None or r.open_spread is None:
                continue
            line_side = float(r.open_spread) if r.pick_side == "home" else -float(r.open_spread)
            role = "fav" if line_side < 0 else ("dog 15+" if line_side >= 15 else ("dog 7-15" if line_side >= 7 else "dog <7"))
            for key in ("all", r.sport):
                rb = roles.setdefault(key, {}).setdefault(role, [0, 0])
                rb[0] += 1
                rb[1] += bool(r.covered)
            gap = abs(float(r.model_margin) + float(r.open_spread))
            lab = next((l for lo, hi, l in REL_SP_BANDS if lo <= gap < hi), "7+")
            for key in ("all", r.sport):
                b = out["spread"].setdefault(key, {}).setdefault(lab, [0, 0])
                b[0] += 1
                b[1] += bool(r.covered)

    def fin_ml(b):
        n, w, se, si, u = b
        p, imp, st = w / n, si / n, se / n
        half = 196 * math.sqrt(max(p * (1 - p), 1e-9) / n)
        real = 100 * p - 100 * imp
        return {"n": n, "stated": round(st, 2), "win_pct": round(100 * p, 1), "implied_pct": round(100 * imp, 1),
                "realised": round(real, 2), "lo": round(real - half, 2), "hi": round(real + half, 2),
                "ratio": round(real / st, 2) if st > 0.25 else None, "roi_pct": round(100 * u / n, 1)}

    def fin_sp(b):
        n, w = b
        p = w / n
        half = 196 * math.sqrt(max(p * (1 - p), 1e-9) / n)
        return {"n": n, "cover_pct": round(100 * p, 1), "lo": round(100 * p - half, 1), "hi": round(100 * p + half, 1),
                "roi_pct": round(100 * (w * (100 / 110) - (n - w)) / n, 1)}
    res = {"moneyline": {k: {lab: fin_ml(v[lab]) for _, _, lab in REL_ML_BANDS if lab in v and v[lab][0] >= 10}
                         for k, v in out["moneyline"].items()},
           "spread": {k: {lab: fin_sp(v[lab]) for _, _, lab in REL_SP_BANDS if lab in v and v[lab][0] >= 10}
                      for k, v in out["spread"].items()},
           "how": ("Moneyline: every graded read with a model probability and the price it was read at. Stated edge = "
                   "model probability minus the price's implied probability (percentage points); realised edge = win rate "
                   "minus that implied probability, with a 95% interval. Spread: the model's gap to the opening line "
                   "against how often it covered (52.4% breaks even at -110).")}
    calib = {}
    for k, c in out.get("calibration", {}).items():
        if c["n"] < 50:
            continue
        rows = []
        for bk in sorted(c["b"]):
            n, sp, sy = c["b"][bk]
            if n < 10:
                continue
            p = sy / n
            half = 196 * math.sqrt(max(p * (1 - p), 1e-9) / n)
            lo_b = 50 + 5 * bk
            rows.append({"bucket": f"{lo_b}-{lo_b + 5}%" if bk < 7 else "85%+", "n": n,
                         "predicted": round(100 * sp / n, 1), "actual": round(100 * p, 1),
                         "lo": round(100 * p - half, 1), "hi": round(100 * p + half, 1)})
        calib[k] = {"n": c["n"], "brier": round(c["bm"] / c["n"], 4), "rows": rows,
                    "priced_n": c["nm"],
                    "brier_model_priced": round(c["bb"] / c["nm"], 4) if c["nm"] else None,
                    "brier_market_priced": round(c["bk"] / c["nm"], 4) if c["nm"] else None}
    res["calibration"] = calib
    res["spread_roles"] = {k: {role: {"n": n, "cover_pct": round(100 * w / n, 1)} for role, (n, w) in v.items() if n >= 20}
                           for k, v in roles.items()}
    res["calibration_how"] = ("Every graded straight-up pick with a model win probability, grouped by that probability. "
                              "A well-calibrated model's 60% picks win about 60% of the time. Brier score = average "
                              "squared miss (lower is better; always saying 50% scores 0.25). Market = the price's "
                              "implied probability with the vig removed at a standard 4.5% margin, on the same games.")
    _REL.update(t=time.time(), data=res)
    return res
