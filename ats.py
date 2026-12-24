"""
ats.py
------
Against-the-spread (ATS) tracking vs the OPENING line.

The metric, precisely: for each game we freeze the first spread we ever record
(the "opening line" — a true market open is a paid endpoint, so first-seen is our
opener, same convention the CLV code already uses). The model's PROJECTED MARGIN
picks a side relative to that opener; after the game we compare the ACTUAL MARGIN
to the same opener and record cover / no-cover / push.

All spreads and margins are HOME-RELATIVE: a spread of -6.5 means the home team is
favored by 6.5; a margin of +10 means the home team won by 10.

Deliberately its own table (ats_results) and its own metric — separate from the
straight-up accuracy record (PickResult), just like props are separate.

Everything is best-effort and must never raise into a request.
"""
from __future__ import annotations

import datetime as dt


def pick_side(model_margin, open_spread):
    """Which side the model takes ATS.

    The spread is home-relative points the home team is 'giving' (negative =
    home favored). The home team COVERS if actual_margin + open_spread > 0, i.e.
    if home wins by more than the spread. The model takes the home side when its
    projected margin beats the number the same way: model_margin + open_spread > 0.

    Returns 'home' or 'away'. On an exact tie (model projects exactly the number)
    we return None — no lean, so it isn't graded.
    """
    if model_margin is None or open_spread is None:
        return None
    edge = model_margin + open_spread          # >0: home covers per model; <0: away
    if edge > 0:
        return "home"
    if edge < 0:
        return "away"
    return None


def grade(open_spread, actual_margin, side):
    """Grade a finished game. Returns ('cover'|'no'|'push', covered_bool).

    home covers  when actual_margin + open_spread > 0
    away covers  when actual_margin + open_spread < 0
    push         when actual_margin + open_spread == 0 (landed on the number)
    """
    if open_spread is None or actual_margin is None or side not in ("home", "away"):
        return None, False
    diff = actual_margin + open_spread
    if diff == 0:
        return "push", False
    home_covered = diff > 0
    if side == "home":
        return ("cover", True) if home_covered else ("no", False)
    else:
        return ("cover", True) if not home_covered else ("no", False)


def close_grade(model_margin, close_spread, actual_margin):
    """(side, result) at the closing number, or (None, None)."""
    if close_spread is None or model_margin is None or actual_margin is None:
        return None, None
    side = pick_side(model_margin, close_spread)
    if side is None:
        return None, None
    result, _ = grade(close_spread, actual_margin, side)
    return side, result


def record_ats(db, sport, ref, open_spread, model_margin, actual_margin,
               subcat=None, when=None, home_name=None, away_name=None, close_spread=None):
    """Grade and persist one ATS result (idempotent per sport+ref). Returns the
    outcome dict, or None if it couldn't be graded (missing opener/margin/lean).
    Never raises. home_name/away_name are stored for the public results log."""
    from models import ATSResult
    side = pick_side(model_margin, open_spread)
    if side is None:
        return None
    result, covered = grade(open_spread, actual_margin, side)
    if result is None:
        return None
    when = when or dt.datetime.utcnow()
    c_side, c_result = close_grade(model_margin, close_spread, actual_margin)
    try:
        existing = db.query(ATSResult).filter_by(sport=sport, ref=str(ref)).first()
        if existing:
            if c_result and not getattr(existing, "close_result", None):
                existing.close_spread, existing.close_side, existing.close_result = (
                    float(close_spread), c_side, c_result)
                db.commit()
            # backfill names onto a row graded before we captured them
            if home_name and not getattr(existing, "home_name", None):
                existing.home_name = home_name[:80]
                existing.away_name = (away_name or "")[:80]
                db.commit()
            return {"sport": sport, "ref": str(ref), "result": existing.result,
                    "covered": existing.covered, "already": True}
        row = ATSResult(
            sport=sport, ref=str(ref), settled_date=when, subcat=subcat,
            open_spread=float(open_spread), model_margin=float(model_margin),
            actual_margin=float(actual_margin), pick_side=side,
            result=result, covered=bool(covered),
            home_name=(home_name or None), away_name=(away_name or None),
            close_spread=(float(close_spread) if c_result else None),
            close_side=c_side, close_result=c_result)
        db.add(row)
        db.commit()
        return {"sport": sport, "ref": str(ref), "result": result,
                "covered": covered, "side": side}
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"[ats] record failed {sport}/{ref}: {e}")
        return None


def _fmt_line(x):
    """Signed spread string from the picked team's perspective: +6.5, -3, PK."""
    if x == 0:
        return "PK"
    return (f"+{x:g}" if x > 0 else f"{x:g}")


def log(db, sport=None, days=None, limit=200, result=None):
    """Game-by-game ATS history, newest first — the public proof-of-work feed.
    Each row carries the matchup, the side the model took, that side's number,
    the final margin and the outcome. Names may be absent on rows graded before
    name capture; those show the teams as blank and are still counted."""
    from models import ATSResult
    q = db.query(ATSResult)
    if sport:
        q = q.filter(ATSResult.sport == sport)
    if result:
        q = q.filter(ATSResult.result == result)
    if days:
        cutoff = dt.datetime.utcnow() - dt.timedelta(days=days)
        q = q.filter(ATSResult.settled_date >= cutoff)
    try:
        lim = max(1, min(int(limit or 200), 500))
    except Exception:
        lim = 200
    rows = q.order_by(ATSResult.settled_date.desc()).limit(lim).all()
    out = []
    for r in rows:
        side = r.pick_side
        home = getattr(r, "home_name", None)
        away = getattr(r, "away_name", None)
        picked = (home if side == "home" else away)
        # the picked team's own line: home line is the spread; away is its negation
        line = r.open_spread if side == "home" else -r.open_spread
        # final margin from the picked team's perspective (positive = covered room)
        pov_margin = r.actual_margin if side == "home" else -r.actual_margin
        out.append({
            "date": r.settled_date.strftime("%Y-%m-%d") if r.settled_date else None,
            "sport": r.sport,
            "home": home, "away": away,
            "matchup": (f"{away} @ {home}" if (home and away) else None),
            "pick_side": side,
            "pick_team": picked,
            "line": round(line, 1),
            "pick": (f"{picked} {_fmt_line(round(line,1))}" if picked else None),
            "result": r.result,              # cover / no / push
            "covered": bool(r.covered),
            "final_margin": round(pov_margin, 1),   # picked team's margin
        })
    return out


def record(db, sport=None, days=None, subcat=None):
    """ATS record: {sport: {...}, overall: {...}}. Pushes are excluded from the
    win %, counted separately. Optionally filter to one sport / a recent window."""
    from models import ATSResult
    q = db.query(ATSResult)
    if sport:
        q = q.filter(ATSResult.sport == sport)
    if subcat:
        q = q.filter(ATSResult.subcat == subcat)
    if days:
        cutoff = dt.datetime.utcnow() - dt.timedelta(days=days)
        q = q.filter(ATSResult.settled_date >= cutoff)
    rows = q.all()

    def _summ(rs):
        cov = sum(1 for r in rs if r.result == "cover")
        no = sum(1 for r in rs if r.result == "no")
        push = sum(1 for r in rs if r.result == "push")
        graded = cov + no                      # pushes excluded from win%
        return {
            "covers": cov, "no_covers": no, "pushes": push,
            "graded": graded,
            "ats_pct": round(100 * cov / graded, 1) if graded else None,
            "record": f"{cov}-{no}" + (f"-{push}" if push else ""),
        }

    by = {}
    for r in rows:
        by.setdefault(r.sport, []).append(r)
    out = {"by_sport": {sp: _summ(rs) for sp, rs in by.items()},
           "overall": _summ(rows)}
    out["overall"]["note"] = ("ATS vs the opening line (first spread recorded). "
                              "Pushes excluded from win %. Its own metric, "
                              "separate from straight-up accuracy.")
    return out


# ---- official record: every game through the cutover, recommended plays after
# Through Dec 4 2026 the published method graded the model's side on EVERY game.
# From Dec 5 it grades only plays posted in advance (ats_plays). The official
# record is exactly what was published at the time — nothing re-graded.
OFFICIAL_CUTOVER = dt.datetime(2026, 12, 5, 12, 0)   # 6am CT Dec 5
# Sports whose spread is a real ~-110 market. NHL is excluded: its "spread" is
# the +/-1.5 puck line, usually priced near -200, so grading it at -110 would
# flatter the record. Hockey is tracked on the moneyline instead.
OFFICIAL_SPORTS = ("nba", "nfl", "ncaab", "ncaaf", "wnba")
PLAY_MIN_EDGE = 2.0                                   # cover % over 52.4%


def _official_rows(db, sport=None, days=None):
    """[(ATSResult, result_for_posted_side, side, open)] under the official rule."""
    from models import ATSResult, ATSPlay
    q = db.query(ATSResult).filter(ATSResult.sport.in_(OFFICIAL_SPORTS))
    if sport:
        q = q.filter(ATSResult.sport == sport)
    if days:
        q = q.filter(ATSResult.settled_date >= dt.datetime.utcnow() - dt.timedelta(days=days))
    rows = q.all()
    pq = db.query(ATSPlay)
    if sport:
        pq = pq.filter(ATSPlay.sport == sport)
    plays = {(p.sport, p.ref): p for p in pq.all()}
    out = []
    for r in rows:
        if r.settled_date and r.settled_date < OFFICIAL_CUTOVER:
            out.append((r, r.result, r.pick_side, r.open_spread))
            continue
        p = plays.get((r.sport, r.ref))
        if not p:
            continue
        res, _ = grade(p.open_spread, r.actual_margin, p.side)
        if res:
            r._posted_at = p.logged_at         # transient: when the play was posted
            out.append((r, res, p.side, p.open_spread))
    return out


def record_official(db, sport=None, days=None):
    rows = _official_rows(db, sport, days)

    def _summ(rs):
        cov = sum(1 for x in rs if x[1] == "cover")
        no = sum(1 for x in rs if x[1] == "no")
        push = sum(1 for x in rs if x[1] == "push")
        graded = cov + no
        post = [x for x in rs if x[0].settled_date and x[0].settled_date >= OFFICIAL_CUTOVER]
        pc = sum(1 for x in post if x[1] == "cover")
        pn = sum(1 for x in post if x[1] == "no")
        return {"covers": cov, "no_covers": no, "pushes": push, "graded": graded,
                "ats_pct": round(100 * cov / graded, 1) if graded else None,
                "record": f"{cov}-{no}" + (f"-{push}" if push else ""),
                "plays_since_cutover": {"covers": pc, "no_covers": pn, "graded": pc + pn,
                                        "record": f"{pc}-{pn}"}}

    by = {}
    for x in rows:
        by.setdefault(x[0].sport, []).append(x)
    out = {"by_sport": {sp: _summ(rs) for sp, rs in by.items()}, "overall": _summ(rows),
           "cutover": OFFICIAL_CUTOVER.isoformat() + "Z", "min_edge": PLAY_MIN_EDGE,
           "official": True}
    out["overall"]["note"] = ("Official spread record: every game graded through Dec 4 2026; "
                              "from Dec 5 only plays posted before the game (LEAN or better).")
    return out


def log_official(db, sport=None, days=None, limit=200, result=None):
    """Official game-by-game log (same shape as log())."""
    rows = _official_rows(db, sport, days)
    rows.sort(key=lambda x: x[0].settled_date or dt.datetime.min, reverse=True)
    out = []
    for r, res, side, op in rows:
        if result and res != result:
            continue
        home, away = getattr(r, "home_name", None), getattr(r, "away_name", None)
        picked = home if side == "home" else away
        line = op if side == "home" else -op
        pov = r.actual_margin if side == "home" else -r.actual_margin
        out.append({"date": r.settled_date.strftime("%Y-%m-%d") if r.settled_date else None,
                    "sport": r.sport, "home": home, "away": away,
                    "matchup": (f"{away} @ {home}" if (home and away) else None),
                    "pick_side": side, "pick_team": picked, "line": round(line, 1),
                    "pick": (f"{picked} {_fmt_line(round(line, 1))}" if picked else None),
                    "result": res, "covered": res == "cover",
                    "final_margin": round(pov, 1),
                    "posted_play": bool(r.settled_date and r.settled_date >= OFFICIAL_CUTOVER),
                    "posted_at": (r._posted_at.isoformat() + "Z") if getattr(r, "_posted_at", None) else None})
        if len(out) >= max(1, min(int(limit or 200), 500)):
            break
    return out
