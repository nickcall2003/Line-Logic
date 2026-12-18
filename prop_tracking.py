"""
prop_tracking.py — persist player props and grade them once the game is final.

Purpose: see whether the PROJECTION MODEL is actually any good. Every prop the
model shows is logged with its projection, the book line, and the lean; after the
game we fill in what the player actually did and mark the lean right or wrong.

IMPORTANT: this is a MODEL-QUALITY scoreboard only. Prop results deliberately do
NOT feed the site's win/loss record, units, ROI, or CLV — those track the game
picks. Keeping them separate means a hot or cold prop stretch can't distort the
betting record (and vice versa).

Nothing here is allowed to break a page: every function is best-effort.
"""
import datetime as dt
import re

from sqlalchemy import select

from models import PropResult

# Stats whose hit rate is structurally skewed by "take the under on almost
# everyone" (rare, low-event props) — excluded from the model-accuracy record so
# they can't flatter the headline. Matched on a normalized stat key.
_SKEW_STATS = {"homeruns", "hr", "stolenbases", "stolenbase", "sb"}


def _stat_key(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# Canonical display label per normalized stat key, so "Points"/"points"/"PTS"
# collapse into ONE category instead of showing up as duplicate rows.
_STAT_CANON = {
    "points": "Points", "pts": "Points", "playerpoints": "Points",
    "rebounds": "Rebounds", "reb": "Rebounds", "rebs": "Rebounds",
    "totalrebounds": "Rebounds", "playerrebounds": "Rebounds",
    "assists": "Assists", "ast": "Assists", "playerassists": "Assists",
    "threepointersmade": "3-Pointers", "threepointmade": "3-Pointers",
    "threept": "3-Pointers", "3pm": "3-Pointers", "madethrees": "3-Pointers",
    "threepm": "3-Pointers", "fg3m": "3-Pointers",
    "steals": "Steals", "stl": "Steals", "blocks": "Blocks", "blk": "Blocks",
    "turnovers": "Turnovers", "to": "Turnovers", "tov": "Turnovers",
    "pointsreboundsassists": "Pts+Reb+Ast", "pra": "Pts+Reb+Ast",
    "pointsrebounds": "Pts+Reb", "pr": "Pts+Reb",
    "pointsassists": "Pts+Ast", "pa": "Pts+Ast",
    "reboundsassists": "Reb+Ast", "ra": "Reb+Ast",
    "passingyards": "Passing Yards", "passyards": "Passing Yards",
    "rushingyards": "Rushing Yards", "rushyards": "Rushing Yards",
    "receivingyards": "Receiving Yards", "recyards": "Receiving Yards",
    "recyds": "Receiving Yards", "rushyds": "Rushing Yards", "passyds": "Passing Yards",
    "receptions": "Receptions", "rec": "Receptions",
    "passingtouchdowns": "Passing TDs", "passtd": "Passing TDs",
    "strikeouts": "Strikeouts", "ks": "Strikeouts", "hits": "Hits",
    "totalbases": "Total Bases", "rbis": "RBIs", "rbi": "RBIs", "runs": "Runs",
    "shotsongoal": "Shots on Goal", "sog": "Shots on Goal", "shots": "Shots on Goal",
    "goals": "Goals", "saves": "Saves",
}


def _stat_label(s):
    k = _stat_key(s)
    return _STAT_CANON.get(k) or (s or "").strip().title() or "Other"


# ---------- record (when props are shown) ----------
def log_props(db, sport, game_ref, props, when=None, pregame=True):
    """Upsert the props we showed for a game (projection/line/lean), ungraded.
    Pre-game only: once the game is live the stored numbers freeze (they are
    the close) and no new props are logged, since a live line against a
    pre-game projection is not a fair test."""
    if not props or not pregame:
        return 0
    when = when or dt.datetime.now()
    n = upd = 0
    for p in props:
        try:
            player = (p.get("player") or "").strip()
            stat = (p.get("stat") or p.get("label") or "").strip()
            line, proj = p.get("line"), p.get("projection")
            if not player or not stat or line is None or proj is None:
                continue
            lean = "OVER" if float(proj) > float(line) else "UNDER"
            # Dec 2026: with both prices posted, grade the CALIBRATED best side
            # (raw mean projections leaned OVER far too often; see prop_value).
            if p.get("over_odds") is not None and p.get("under_odds") is not None:
                try:
                    import prop_value as _PV
                    _ev = _PV.evaluate(proj, line, stat, p.get("over_odds"), p.get("under_odds"),
                                       p.get("over_best_odds"), p.get("under_best_odds"))
                    if _ev:
                        lean = _ev["side"]
                except Exception:
                    pass
            odds = p.get("over_odds") if lean == "OVER" else p.get("under_odds")
            other = p.get("under_odds") if lean == "OVER" else p.get("over_odds")
            existing = db.execute(
                select(PropResult).where(
                    PropResult.sport == sport, PropResult.game_ref == str(game_ref),
                    PropResult.player == player, PropResult.stat == stat)
            ).scalar_one_or_none()
            ov, un = p.get("over_odds"), p.get("under_odds")
            if existing:
                if existing.actual is None:      # not graded yet -> refresh the numbers
                    upd += 1
                    existing.line = float(line)
                    existing.projection = float(proj)
                    existing.lean = lean
                    existing.odds = odds
                    try:
                        existing.other_odds = other
                        existing.close_at = dt.datetime.now()
                        if existing.open_line is None and (ov is not None or un is not None):
                            # first PRICED sighting: a model-only placeholder line isn't a market number
                            existing.open_line, existing.open_proj, existing.open_lean = float(line), float(proj), lean
                            existing.open_over, existing.open_under = ov, un
                            existing.open_at = dt.datetime.now()
                        elif existing.open_over is None and ov is not None and un is not None \
                                and float(line) == existing.open_line:
                            existing.open_over, existing.open_under = ov, un   # prices arrived later, same number
                    except Exception:
                        pass
                continue
            now = dt.datetime.now()
            priced = ov is not None or un is not None
            db.add(PropResult(
                sport=sport, game_ref=str(game_ref), settled_date=when,
                player=player, stat=stat, line=float(line), projection=float(proj),
                lean=lean, odds=odds, other_odds=other, actual=None, correct=None,
                open_line=float(line) if priced else None, open_over=ov, open_under=un,
                open_proj=float(proj) if priced else None,
                open_lean=lean if priced else None, open_at=now if priced else None, close_at=now))
            n += 1
        except Exception:
            continue
    if n or upd:
        # refreshes of existing rows must be committed too (they used to be
        # dropped unless a new prop was inserted in the same call)
        db.commit()
    return n


# ---------- projection-movement snapshots ----------
_SNAP_LAST = {}   # per-process throttle: sport|game_ref -> epoch seconds


def snapshot_cards_bg(sport, game_ref, cards):
    """Fire-and-forget: snapshot the venom cards' projections in a background
    thread so the venom endpoint takes no extra latency. Throttled per game."""
    try:
        import threading
        threading.Thread(target=_snapshot_cards_worker,
                         args=(sport, str(game_ref), cards), daemon=True).start()
    except Exception:
        pass


def _snapshot_cards_worker(sport, game_ref, cards, throttle_s=900):
    import time
    key = sport + "|" + game_ref
    now = time.time()
    last = _SNAP_LAST.get(key)
    if last and (now - last) < throttle_s:   # at most one snapshot per game / 15 min
        return
    _SNAP_LAST[key] = now
    try:
        from db import SessionLocal
        from models import PropSnapshot
        when = dt.datetime.now()
        with SessionLocal() as db:
            n = 0
            for c in (cards or []):
                player = (c.get("player") or "").strip()
                projs = c.get("projections")
                if not player or not isinstance(projs, dict):
                    continue
                for skey, val in projs.items():
                    if val is None:
                        continue
                    try:
                        proj = float(val)
                    except (TypeError, ValueError):
                        continue
                    last_row = db.execute(
                        select(PropSnapshot).where(
                            PropSnapshot.sport == sport, PropSnapshot.game_ref == game_ref,
                            PropSnapshot.player == player, PropSnapshot.stat == skey)
                        .order_by(PropSnapshot.captured_at.desc()).limit(1)
                    ).scalar_one_or_none()
                    if last_row is not None and last_row.projection is not None \
                            and abs(last_row.projection - proj) < 0.05:
                        continue
                    db.add(PropSnapshot(sport=sport, game_ref=game_ref, player=player,
                                        stat=skey, projection=proj, line=None, captured_at=when))
                    n += 1
            if n:
                db.commit()
    except Exception:
        pass


def game_movement(db, sport, game_ref, max_points=24):
    """Per-prop projection history for a game, for the movement UI:
    {player||statkey: [{t, proj}]}. Only props with >= 2 points are returned."""
    from models import PropSnapshot
    rows = db.execute(
        select(PropSnapshot).where(
            PropSnapshot.sport == sport, PropSnapshot.game_ref == str(game_ref))
        .order_by(PropSnapshot.captured_at.asc())
    ).scalars().all()
    out = {}
    for r in rows:
        k = r.player + "||" + _stat_key(r.stat)
        out.setdefault(k, []).append({
            "t": r.captured_at.isoformat() if r.captured_at else None,
            "proj": round(r.projection, 2) if r.projection is not None else None})
    for k in list(out.keys()):
        if len(out[k]) < 2:
            del out[k]
        elif len(out[k]) > max_points:
            out[k] = out[k][-max_points:]
    return out


# ---------- grade (after the game) ----------
def grade_props(db, sport, game_ref, actuals, when=None):
    """actuals: {(player_lower, stat_lower): value}. Fills in actual + correct.
    A result exactly ON the line is a push (correct = None)."""
    if not actuals:
        return 0
    rows = db.execute(
        select(PropResult).where(
            PropResult.sport == sport, PropResult.game_ref == str(game_ref),
            PropResult.actual.is_(None))
    ).scalars().all()
    n = 0
    try:
        from espn_provider import pname
    except Exception:
        pname = lambda x: str(x or "").lower()
    for r in rows:
        lab = _stat_label(r.stat).lower()
        val = None
        for key in ((r.player.lower(), r.stat.lower()), (r.player.lower(), lab), (pname(r.player), lab)):
            val = actuals.get(key)
            if val is not None:
                break
        if val is None:
            continue
        try:
            val = float(val)
        except (TypeError, ValueError):
            continue
        r.actual = val
        if val == r.line:
            r.correct = None                       # push
        else:
            went_over = val > r.line
            r.correct = (went_over and r.lean == "OVER") or ((not went_over) and r.lean == "UNDER")
        if when:
            r.settled_date = when
        n += 1
    if n:
        db.commit()
    return n


def regrade_game(db, sport, game_ref, actuals, skip_ids=()):
    """Re-check every GRADED prop of a finished game against the final box
    score and correct any that were graded from a live stat line. Returns
    (checked, changed, flips) where flips counts {"win->loss": n, ...}."""
    if not actuals:
        return 0, 0, {}
    rows = db.execute(
        select(PropResult).where(PropResult.sport == sport, PropResult.game_ref == str(game_ref),
                                 PropResult.actual.isnot(None))
    ).scalars().all()
    try:
        from espn_provider import pname
    except Exception:
        pname = lambda x: str(x or "").lower()
    checked = changed = 0
    flips = {}
    for r in rows:
        if r.id in skip_ids:
            continue
        lab = _stat_label(r.stat).lower()
        val = None
        for key in ((r.player.lower(), r.stat.lower()), (r.player.lower(), lab), (pname(r.player), lab)):
            val = actuals.get(key)
            if val is not None:
                break
        if val is None:
            continue
        try:
            val = float(val)
        except (TypeError, ValueError):
            continue
        checked += 1
        if r.actual is not None and float(r.actual) == val:
            continue
        old = "push" if r.correct is None else ("win" if r.correct else "loss")
        r.actual = val
        if val == r.line:
            r.correct = None
        else:
            went_over = val > r.line
            r.correct = (went_over and r.lean == "OVER") or ((not went_over) and r.lean == "UNDER")
        new = "push" if r.correct is None else ("win" if r.correct else "loss")
        k = f"{old}->{new}"
        flips[k] = flips.get(k, 0) + 1
        changed += 1
    if changed:
        db.commit()
    return checked, changed, flips


# ---------- read (the scoreboard) ----------
def prop_record(db, sport=None, days=30, priced=False):
    """How the projection model is doing: hit rate by stat, and overall.
    priced=True keeps only props that had a book price (a real market line),
    not model-only placeholder lines."""
    since = dt.datetime.now() - dt.timedelta(days=days)
    q = select(PropResult).where(PropResult.settled_date >= since,
                                 PropResult.actual.isnot(None))
    if priced:
        q = q.where(PropResult.odds.isnot(None))
    if sport:
        q = q.where(PropResult.sport == sport)
    rows = db.execute(q).scalars().all()
    graded = [r for r in rows if r.correct is not None
              and _stat_key(r.stat) not in _SKEW_STATS]
    by_stat = {}
    for r in graded:
        lab = _stat_label(r.stat)          # merge Points/points/PTS into one row
        b = by_stat.setdefault(lab, {"w": 0, "l": 0, "label": lab})
        b["w" if r.correct else "l"] += 1
    for b in by_stat.values():
        t = b["w"] + b["l"]
        b["hit_pct"] = round(100 * b["w"] / t, 1) if t else None
        b["n"] = t
    w = sum(1 for r in graded if r.correct)
    total = len(graded)
    # average absolute projection error — the honest "how close is the model"
    errs = [abs(r.actual - r.projection) for r in graded if r.actual is not None]
    return {
        "sport": sport or "all", "days": days,
        "graded": total, "wins": w, "losses": total - w,
        "hit_pct": round(100 * w / total, 1) if total else None,
        "avg_abs_error": round(sum(errs) / len(errs), 2) if errs else None,
        "pushes": sum(1 for r in rows if r.correct is None and r.actual is not None),
        "by_stat": by_stat,
        "note": ("Model-quality tracking only \u2014 prop results do NOT count toward the "
                 "site's win/loss record, units, or ROI."),
    }


def recent_props(db, sport=None, limit=60):
    """Recently graded props (for a results view)."""
    q = select(PropResult).where(PropResult.actual.isnot(None))
    if sport:
        q = q.where(PropResult.sport == sport)
    rows = db.execute(q.order_by(PropResult.settled_date.desc()).limit(limit)).scalars().all()
    return [{
        "sport": r.sport, "player": r.player, "stat": r.stat,
        "line": r.line, "projection": r.projection, "lean": r.lean,
        "actual": r.actual,
        "result": ("push" if r.correct is None else ("win" if r.correct else "loss")),
        "date": r.settled_date.date().isoformat() if r.settled_date else None,
    } for r in rows]


def stored_props(db, sport, game_ref):
    """The props we logged for a game, in the shape the props UI expects.
    Used once a game ends and the books pull their lines, so a finished game keeps
    showing its props with the graded actuals."""
    rows = db.execute(
        select(PropResult).where(PropResult.sport == sport,
                                 PropResult.game_ref == str(game_ref))
    ).scalars().all()
    out = []
    for r in rows:
        p = {
            "player": r.player, "stat": r.stat, "label": r.stat,
            "line": r.line, "projection": r.projection,
            "actual": r.actual, "lean": r.lean,
            "edge": round(abs((r.projection or 0) - (r.line or 0)), 2),
        }
        if r.odds is not None:
            if r.lean == "OVER":
                p["over_odds"] = r.odds
            else:
                p["under_odds"] = r.odds
        if r.correct is not None:
            p["result"] = "win" if r.correct else "loss"
        elif r.actual is not None:
            p["result"] = "push"
        out.append(p)
    out.sort(key=lambda p: -(p.get("edge") or 0))
    return out


def value_test(db, days=60, sport=None):
    """Would props have made money as posted plays? Re-prices every graded prop
    that has BOTH prices (stored from Dec 5, 2026) with prop_value.evaluate - the
    same edge the Prop Logic Score uses - and grades the best side at its price.
    The gate for turning props into posted plays: a positive, stable ROI in the
    edge band we'd post, on a few hundred props at least."""
    import prop_value as PV
    since = dt.datetime.now() - dt.timedelta(days=days)
    q = select(PropResult).where(PropResult.settled_date >= since, PropResult.actual.isnot(None),
                                 PropResult.odds.isnot(None), PropResult.other_odds.isnot(None))
    if sport:
        q = q.where(PropResult.sport == sport)
    rows = db.execute(q).scalars().all()

    def dec(o):
        return 1 + o / 100 if o > 0 else 1 + 100 / abs(o)
    bands = [(-99, 0), (0, 2), (2, 4), (4, 6), (6, 10), (10, 15)]
    acc = {f"{lo}-{hi}": {"n": 0, "w": 0, "units": 0.0} for lo, hi in bands}
    for r in rows:
        ov, un = (r.odds, r.other_odds) if r.lean == "OVER" else (r.other_odds, r.odds)
        ev = PV.evaluate(r.projection, r.line, r.stat, ov, un)
        if not ev or r.actual == r.line:
            continue
        win = (r.actual > r.line) if ev["side"] == "OVER" else (r.actual < r.line)
        price = ov if ev["side"] == "OVER" else un
        for lo, hi in bands:
            if lo <= ev["edge_pp"] < hi:
                b = acc[f"{lo}-{hi}"]
                b["n"] += 1
                b["w"] += 1 if win else 0
                b["units"] += (dec(price) - 1) if win else -1.0
    for b in acc.values():
        b["win_pct"] = round(100 * b["w"] / b["n"], 1) if b["n"] else None
        b["roi_pct"] = round(100 * b["units"] / b["n"], 1) if b["n"] else None
        b["units"] = round(b["units"], 1)
    return {"days": days, "sport": sport or "all", "graded_with_both_prices": len(rows),
            "by_edge": acc,
            "note": "Edge = calibrated probability minus the price's implied probability, in points."}


def segments(db, days=60, sport=None):
    """Props as POSTED plays, by sport+stat and edge band: the side
    prop_value.evaluate picks at the FIRST priced sighting (open number and
    open prices, no look-ahead), graded at that number and price. This is the
    evidence that decides which prop markets may join Today's Plays."""
    import prop_value as PV
    since = dt.datetime.now() - dt.timedelta(days=days)
    q = select(PropResult).where(PropResult.settled_date >= since, PropResult.actual.isnot(None),
                                 PropResult.open_line.isnot(None), PropResult.open_over.isnot(None),
                                 PropResult.open_under.isnot(None), PropResult.open_proj.isnot(None))
    if sport:
        q = q.where(PropResult.sport == sport)
    rows = db.execute(q).scalars().all()

    def dec(o):
        return 1 + o / 100 if o > 0 else 1 + 100 / abs(o)
    bands = [(-99, 0, "no edge"), (0, 3, "0-3"), (3, 6, "3-6"), (6, 10, "6-10"), (10, 99, "10+")]
    acc = {}
    for r in rows:
        ev = PV.evaluate(r.open_proj, r.open_line, r.stat, r.open_over, r.open_under)
        if not ev or float(r.actual) == float(r.open_line):
            continue
        side = ev["side"]
        price = r.open_over if side == "OVER" else r.open_under
        win = (float(r.actual) > float(r.open_line)) == (side == "OVER")
        lab = next((l for lo, hi, l in bands if lo <= ev["edge_pp"] < hi), "10+")
        key = f"{r.sport}|{_stat_label(r.stat)}"
        for k in (key, f"{r.sport}|all", "all|all"):
            for b in (lab, "all"):
                d = acc.setdefault(k, {}).setdefault(b, {"n": 0, "w": 0, "units": 0.0})
                d["n"] += 1
                d["w"] += 1 if win else 0
                d["units"] += (dec(price) - 1) if win else -1.0
    out = {}
    for k, bs in acc.items():
        out[k] = {b: {"n": d["n"], "win_pct": round(100 * d["w"] / d["n"], 1),
                      "units": round(d["units"], 1), "roi_pct": round(100 * d["units"] / d["n"], 1)}
                  for b, d in bs.items()}
    return {"days": days, "segments": out,
            "how": "Side = prop_value.evaluate at the first priced sighting; graded at that number and price."}


# ---------- props against the closing line ----------
PROP_CLV_MIN_N = 120     # props whose number moved, before a verdict


def clv(db, days=60, sport=None):
    """Did the market move toward the model's side after we first showed a prop?

    The model's side is frozen at the first sighting with a book price
    (open_lean / open_line / open prices; model-only placeholder lines don't
    count), so there is no look-ahead: whatever moved the prop afterwards
    (news, sharp money) happened after the model's read. The close is the last
    pre-game refresh (rows freeze at tip).
      * line moved -> toward the model if an OVER lean's line went up or an
        UNDER lean's went down;
      * same line  -> compare the no-vig probability of the model's side at the
        open and at the close (both prices needed; under half a point = flat).
    Also grades the opening lean at the opening number and price."""
    import prop_value as PV
    since = dt.datetime.now() - dt.timedelta(days=days)
    q = select(PropResult).where(PropResult.settled_date >= since, PropResult.open_line.isnot(None),
                                 PropResult.open_lean.isnot(None),
                                 (PropResult.open_over.isnot(None)) | (PropResult.open_under.isnot(None)))
    if sport:
        q = q.where(PropResult.sport == sport)
    rows = db.execute(q).scalars().all()

    def dec(o):
        return 1 + o / 100 if o > 0 else 1 + 100 / abs(o)

    def blank():
        return {"n": 0, "toward": 0, "away": 0, "flat": 0, "line_moves": 0,
                "w": 0, "l": 0, "units": 0.0, "priced": 0}
    tot, by_sport, by_stat, by_edge = blank(), {}, {}, {}
    bands = [(-99, 0, "no edge"), (0, 3, "0-3 pts"), (3, 6, "3-6 pts"), (6, 99, "6+ pts")]
    for r in rows:
        side = r.open_lean
        cl_over = r.odds if r.lean == "OVER" else r.other_odds
        cl_under = r.other_odds if r.lean == "OVER" else r.odds
        move = "flat"
        if r.line is not None and float(r.line) != float(r.open_line):
            up = float(r.line) > float(r.open_line)
            move = "toward" if (up == (side == "OVER")) else "away"
        elif None not in (r.open_over, r.open_under, cl_over, cl_under):
            po, _ = PV.no_vig(r.open_over, r.open_under)
            pc, _ = PV.no_vig(cl_over, cl_under)
            d = (pc - po) if side == "OVER" else (po - pc)
            move = "toward" if d > 0.005 else ("away" if d < -0.005 else "flat")
        ev = None
        if r.open_over is not None and r.open_under is not None:
            ev = PV.evaluate(r.open_proj, r.open_line, r.stat, r.open_over, r.open_under)
        eb = "no price"
        if ev:
            e = ev["edge_pp"] if ev["side"] == side else -abs(ev["edge_pp"])
            eb = next((lab for lo, hi, lab in bands if lo <= e < hi), "6+ pts")
        res, price = None, (r.open_over if side == "OVER" else r.open_under)
        if r.actual is not None and float(r.actual) != float(r.open_line):
            res = (float(r.actual) > float(r.open_line)) == (side == "OVER")
        for d in (tot, by_sport.setdefault(r.sport, blank()),
                  by_stat.setdefault(f"{r.sport}|{r.stat}", blank()), by_edge.setdefault(eb, blank())):
            d["n"] += 1
            d[move] += 1
            if move != "flat" and r.line is not None and float(r.line) != float(r.open_line):
                d["line_moves"] += 1
            if res is not None:
                d["w" if res else "l"] += 1
                if price is not None:
                    d["priced"] += 1
                    d["units"] += (dec(price) - 1) if res else -1.0

    def fin(d):
        mv = d["toward"] + d["away"]
        g = d["w"] + d["l"]
        out = {"props": d["n"], "moved": mv, "toward": d["toward"], "away": d["away"],
               "beat_pct": round(100 * d["toward"] / mv, 1) if mv else None,
               "line_moves": d["line_moves"],
               "graded": g, "hit_pct": round(100 * d["w"] / g, 1) if g else None,
               "roi_pct": round(100 * d["units"] / d["priced"], 1) if d["priced"] else None,
               "priced": d["priced"]}
        if mv < PROP_CLV_MIN_N:
            out["status"] = "measuring"
        else:
            out["status"] = "beating" if d["toward"] / mv > 0.5 else "failing"
        return out
    stats = sorted(((k, fin(v)) for k, v in by_stat.items()), key=lambda kv: -kv[1]["moved"])
    return {"days": days, "all": fin(tot),
            "by_sport": {k: fin(v) for k, v in sorted(by_sport.items())},
            "by_stat": [dict(sport=k.split("|")[0], stat=k.split("|")[1], **v) for k, v in stats[:20]],
            "by_edge": {lab: fin(by_edge[lab]) for _, _, lab in bands + [(0, 0, "no price")] if lab in by_edge},
            "min_n": PROP_CLV_MIN_N,
            "how": ("The model's side is locked when a prop is first shown. Beat % = of the props "
                    "whose number moved before the game, the share that moved toward the model's side.")}
