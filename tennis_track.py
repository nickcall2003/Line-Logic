"""
tennis_track.py — paper-tracks tennis game spreads and total games.

Every ATP/WTA match the books post a games handicap or total for is priced by
tennis_lines (the market's win probability + each player's serve profile). The
side the model prefers is LOCKED at the first sighting; the line keeps
refreshing until the match starts (that's the close); the match is graded from
the ESPN set scores. Retirements and walkovers are void, as most books settle
them.

This is the test that decides whether tennis spreads/totals ever become posted
plays: did the line move toward the model's side by the start, and did the
side win at the opening price? Nothing here touches the posted-play record.
"""
from __future__ import annotations

import datetime as dt

import tennis_lines as TL

SLAMS = ("australian open", "roland garros", "french open", "wimbledon", "us open")
_PROFILES = {"t": 0.0, "data": None}
LAST_READS: dict = {}        # ref -> (event, reads) from the latest log() pass, for the play poster


def _profiles():
    import time
    if _PROFILES["data"] is None or time.time() - _PROFILES["t"] > 3600:
        try:
            import tennis_analysis
            _PROFILES["data"] = tennis_analysis.load_profiles() or {}
        except Exception:
            _PROFILES["data"] = {}
        _PROFILES["t"] = time.time()
    return _PROFILES["data"]


def _key(name):
    try:
        from build_tennis_profiles import name_key
        return name_key(name)
    except Exception:
        return None


def _prof(tour, name):
    pl = ((_profiles().get("tours") or {}).get(tour) or {}).get("players") or {}
    return pl.get(_key(name) or "")


def _dec(am):
    am = float(am)
    return 1 + am / 100.0 if am > 0 else 1 + 100.0 / abs(am)


def _parse_dt(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _match_meta(e):
    title = str(e.get("title") or "")
    tour = (e.get("tour") or "ATP").lower()
    slam = any(x in title.lower() for x in SLAMS)
    when = _parse_dt(e.get("commence"))
    try:
        from espntennis import _surface_of
        surface = _surface_of(title, e.get("tour"), when) or "Hard"
    except Exception:
        surface = "Hard"
    best_of = 5 if (slam and tour == "atp") else 3
    final_tb = 10 if slam else 7
    return tour, title, surface, best_of, final_tb, when


def price_event(e):
    """{'spread': {...}, 'total': {...}} model reads for one odds-API event, or {}."""
    if e.get("ml_home") is None or e.get("ml_away") is None:
        return {}
    tour, title, surface, best_of, final_tb, when = _match_meta(e)
    pa, pb = _prof(tour, e.get("home")), _prof(tour, e.get("away"))
    r = TL.price(e["ml_home"], e["ml_away"], pa, pb, tour=tour, surface=surface, best_of=best_of,
                 final_tb_to=final_tb, spread_a=e.get("spread_home"), total=e.get("total"))
    if not r or not r.get("calibrated"):
        return {}            # never lock a read from the uncalibrated DP (it runs ~2 games long)
    out = {"_model": r}
    if r.get("spread") and e.get("spread_home_price") is not None and e.get("spread_away_price") is not None:
        s = r["spread"]
        p_a, push = s["p_a"], s["push"]
        p_b = max(0.0, 1 - p_a - push)
        da, db_ = _dec(e["spread_home_price"]), _dec(e["spread_away_price"])
        ev_a, ev_b = p_a * da + push - 1, p_b * db_ + push - 1
        nv_a = TL.no_vig(e["spread_home_price"], e["spread_away_price"])
        side = "a" if ev_a >= ev_b else "b"
        live = 1 - push if push < 1 else 1
        g_a = s["p_a_generic"]
        out["spread"] = {"side": side, "line": e["spread_home"],
                         "p1": e["spread_home_price"], "p2": e["spread_away_price"],
                         "p": round((p_a if side == "a" else p_b) / live, 4), "push": push,
                         "p_generic": round((g_a if side == "a" else 1 - g_a - push) / live, 4),
                         "mkt": round(nv_a if side == "a" else 1 - nv_a, 4),
                         "ev": round(ev_a if side == "a" else ev_b, 4)}
    if r.get("total") and e.get("over_price") is not None and e.get("under_price") is not None:
        t = r["total"]
        po, push = t["p_over"], t["push"]
        pu = max(0.0, 1 - po - push)
        do, du = _dec(e["over_price"]), _dec(e["under_price"])
        ev_o, ev_u = po * do + push - 1, pu * du + push - 1
        nv_o = TL.no_vig(e["over_price"], e["under_price"])
        side = "over" if ev_o >= ev_u else "under"
        live = 1 - push if push < 1 else 1
        g_o = t["p_over_generic"]
        out["total"] = {"side": side, "line": e["total"], "p1": e["over_price"], "p2": e["under_price"],
                        "p": round((po if side == "over" else pu) / live, 4), "push": push,
                        "p_generic": round((g_o if side == "over" else 1 - g_o - push) / live, 4),
                        "mkt": round(nv_o if side == "over" else 1 - nv_o, 4),
                        "ev": round(ev_o if side == "over" else ev_u, 4)}
    return out


def log(db, events, now=None):
    """Upsert every priced line. New rows lock the model's side; existing rows
    only refresh the close, and stop once the match has started."""
    from models import TennisLine
    now = now or dt.datetime.utcnow()
    n_new = n_upd = 0
    for e in events or []:
        when = _parse_dt(e.get("commence"))
        if when is None or when <= now:
            continue                                  # started: the close is frozen
        try:
            reads = price_event(e)
        except Exception as ex:
            print(f"[tennis-lines] price failed {e.get('home')} v {e.get('away')}: {ex}")
            continue
        if not reads:
            continue
        tour, title, surface, best_of, _, _ = _match_meta(e)
        ref = "oa:" + str(e.get("id") or f"{e.get('home')}|{e.get('away')}")
        LAST_READS[ref] = (e, reads)
        pw = (reads.get("_model") or {}).get("profile_weight")
        for mk in ("spread", "total"):
            r = reads.get(mk)
            if not r:
                continue
            row = db.query(TennisLine).filter_by(ref=ref, market=mk).first()
            if row is None:
                db.add(TennisLine(ref=ref, market=mk, tour=tour.upper(), tournament=title[:120], surface=surface,
                                  best_of=best_of, start=when, player_a=str(e.get("home"))[:80],
                                  player_b=str(e.get("away"))[:80], profile_weight=pw,
                                  open_side=r["side"], open_line=float(r["line"]),
                                  open_price_1=int(r["p1"]), open_price_2=int(r["p2"]),
                                  open_ml_a=e.get("ml_home"), open_ml_b=e.get("ml_away"),
                                  open_p=r["p"], open_push=r["push"], open_p_generic=r["p_generic"],
                                  open_mkt=r["mkt"], open_ev=r["ev"], open_at=now,
                                  last_line=float(r["line"]), last_price_1=int(r["p1"]), last_price_2=int(r["p2"]),
                                  last_ml_a=e.get("ml_home"), last_ml_b=e.get("ml_away"),
                                  last_side=r["side"], last_ev=r["ev"], last_at=now))
                n_new += 1
            elif row.result is None:
                row.last_line, row.last_price_1, row.last_price_2 = float(r["line"]), int(r["p1"]), int(r["p2"])
                row.last_ml_a, row.last_ml_b = e.get("ml_home"), e.get("ml_away")
                row.last_side, row.last_ev, row.last_at = r["side"], r["ev"], now
                row.start = when
                n_upd += 1
    if n_new or n_upd:
        db.commit()
    for k in [k for k, (ev, _) in LAST_READS.items() if (_parse_dt(ev.get("commence")) or now) <= now]:
        LAST_READS.pop(k, None)
    return n_new, n_upd


# ---------------------------------------------------------------- grading
def _sets_complete(sa, sb, best_of):
    """(sets won by A, sets won by B, completed?) from per-set games."""
    need = best_of // 2 + 1
    wa = wb = 0
    for x, y in zip(sa, sb):
        complete = (max(x, y) >= 6 and abs(x - y) >= 2) or {x, y} == {7, 6}
        if complete:
            if x > y:
                wa += 1
            elif y > x:
                wb += 1
    return wa, wb, (wa == need or wb == need)


def grade_row(row, sets_a, sets_b):
    """Fill games and result for one row given A's and B's set scores."""
    import datetime as _dt
    wa, wb, done = _sets_complete(sets_a, sets_b, row.best_of or 3)
    row.games_a, row.games_b = sum(sets_a), sum(sets_b)
    row.graded_at = _dt.datetime.utcnow()
    if not done:
        row.result = "void"                       # retirement / walkover
        return row.result
    if row.market == "spread":
        line = row.open_line if row.open_side == "a" else -row.open_line
        m = (row.games_a - row.games_b) if row.open_side == "a" else (row.games_b - row.games_a)
        d = m + line
    else:
        t = row.games_a + row.games_b
        d = (t - row.open_line) if row.open_side == "over" else (row.open_line - t)
    row.result = "win" if d > 0 else ("loss" if d < 0 else "push")
    return row.result


def grade(db, final_results_for_day, now=None):
    """Grade rows whose match started 3+ hours ago. final_results_for_day(date)
    -> {sorted surname pair: {"status", "winner_ln", "sets": {surname: [games]}}}."""
    from models import TennisLine
    from espntennis import _ln
    now = now or dt.datetime.utcnow()
    rows = (db.query(TennisLine).filter(TennisLine.result.is_(None), TennisLine.start.isnot(None),
                                        TennisLine.start <= now - dt.timedelta(hours=3)).all())
    if not rows:
        return 0
    cache, n = {}, 0
    for r in rows:
        la, lb = _ln(r.player_a), _ln(r.player_b)
        key = tuple(sorted([la, lb]))
        hit = None
        for off in (0, 1, -1):
            day = (r.start - dt.timedelta(hours=6)).date() + dt.timedelta(days=off)
            if day not in cache:
                try:
                    cache[day] = final_results_for_day(day) or {}
                except Exception:
                    cache[day] = {}
            h = cache[day].get(key)
            if h and str(h.get("status")) in ("finished", "post", "final"):
                hit = h
                break
        if not hit:
            if now - r.start > dt.timedelta(days=4):
                r.result, r.graded_at = "void", now      # never found: don't hold the sample hostage
                n += 1
            continue
        sets = hit.get("sets") or {}
        sa, sb = sets.get(la) or [], sets.get(lb) or []
        if not sa or not sb:
            r.result, r.graded_at = "void", now
        else:
            grade_row(r, sa, sb)
        n += 1
    if n:
        db.commit()
    return n


# ---------------------------------------------------------------- the record
def _moved(r):
    """+1 if the line/price moved toward the locked side by the close, -1 against, 0 flat."""
    if r.last_line is None:
        return 0
    if r.market == "spread":
        lo = r.open_line if r.open_side == "a" else -r.open_line
        lc = r.last_line if r.open_side == "a" else -r.last_line
        if lc != lo:
            return 1 if lc < lo else -1                  # our number got shorter = market came to us
        po = TL.no_vig(r.open_price_1, r.open_price_2)
        pc = TL.no_vig(r.last_price_1, r.last_price_2)
        d = (pc - po) if r.open_side == "a" else (po - pc)
    else:
        if r.last_line != r.open_line:
            up = r.last_line > r.open_line
            return 1 if up == (r.open_side == "over") else -1
        po = TL.no_vig(r.open_price_1, r.open_price_2)
        pc = TL.no_vig(r.last_price_1, r.last_price_2)
        d = (pc - po) if r.open_side == "over" else (po - pc)
    return 1 if d > 0.005 else (-1 if d < -0.005 else 0)


def record(db, days=120):
    """By market and by the model's expected value at the open: closing-line
    beat %, win %, units and ROI at the opening price."""
    from models import TennisLine
    since = dt.datetime.utcnow() - dt.timedelta(days=days)
    rows = db.query(TennisLine).filter(TennisLine.open_at >= since).all()
    bands = [(-9, 0.0, "no edge"), (0.0, 0.03, "0-3%"), (0.03, 0.06, "3-6%"), (0.06, 9, "6%+")]

    def blank():
        return {"lines": 0, "toward": 0, "against": 0, "w": 0, "l": 0, "p": 0, "void": 0, "units": 0.0}

    agg = {}
    for r in rows:
        lab = next(l for lo, hi, l in bands if lo <= r.open_ev < hi)
        for k in ((r.market, "all"), (r.market, lab), (r.market, (r.tour or "?").upper())):
            d = agg.setdefault(k, blank())
            d["lines"] += 1
            mv = _moved(r)
            if mv > 0:
                d["toward"] += 1
            elif mv < 0:
                d["against"] += 1
            if r.result in ("win", "loss", "push", "void"):
                d[{"win": "w", "loss": "l", "push": "p", "void": "void"}[r.result]] += 1
                price = r.open_price_1 if r.open_side in ("a", "over") else r.open_price_2
                if r.result == "win":
                    d["units"] += _dec(price) - 1
                elif r.result == "loss":
                    d["units"] -= 1

    def fin(d):
        mv, g = d["toward"] + d["against"], d["w"] + d["l"]
        return {**d, "units": round(d["units"], 2),
                "beat_pct": round(100 * d["toward"] / mv, 1) if mv else None,
                "win_pct": round(100 * d["w"] / g, 1) if g else None,
                "roi_pct": round(100 * d["units"] / (g + d["p"]), 1) if (g + d["p"]) else None}

    out = {"days": days, "spread": {}, "total": {}}
    for (mk, k), d in agg.items():
        out[mk][k] = fin(d)
    out["how"] = ("The model's side is locked when a line first appears. Beat % = of the lines that "
                  "moved before the match, the share that moved toward that side. Won/lost and units are "
                  "at the opening price; retirements and walkovers are void.")
    return out
