"""Projection history: how the model's number and the market's number moved
through the day, so a member can see whether a gap is growing or closing.

Every time a board is built (site traffic, Price Watch, and a 20-minute
sampler) each pregame game is compared with its last stored snapshot; a new
row is written only when something meaningful moved. Model fields are Pro.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from fastapi import APIRouter, Header, Request

from db import SessionLocal

router = APIRouter()

SPORTS = ("nba", "nfl", "ncaab", "ncaaf", "nhl", "wnba")
KEEP_DAYS = 150
SAMPLE_EVERY = 20 * 60
MIN_GAP_S = 240                     # never two rows for one game inside 4 minutes
# what counts as a move worth a row
STEP = {"m_line": 0.25, "m_total": 0.5, "p_home": 0.01,
        "k_spread": 0.25, "k_total": 0.25, "ml_home": 5, "ml_away": 5}

_last = {}                          # (sport, gid) -> (values dict, epoch)
_lock = threading.Lock()
_FETCH = None
_started = False


def set_fetcher(fn):
    global _FETCH
    _FETCH = fn


def _f(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def extract(g):
    """The numbers worth tracking for one game, from a full (Pro) game dict.
    m_line is the model's own spread for the HOME side (negative = home favored)."""
    margin = _f(g.get("exp_margin"))
    total = _f(g.get("avg_total"))
    eh, ea = _f(g.get("exp_goals_home")), _f(g.get("exp_goals_away"))
    if eh is not None and ea is not None:
        margin = margin if margin is not None else eh - ea
        total = total if total is not None else eh + ea
    e = g.get("espn_odds") or {}
    o = g.get("odds") or {}

    def mk(k):
        v = _f(e.get(k))
        return v if v is not None else _f(o.get(k))
    return {"m_line": None if margin is None else round(-margin, 2),
            "m_total": None if total is None else round(total, 2),
            "p_home": None if _f(g.get("prob_home")) is None else round(_f(g.get("prob_home")), 4),
            "k_spread": mk("spread_home"), "k_total": mk("total"),
            "ml_home": mk("ml_home"), "ml_away": mk("ml_away")}


def _moved(a, b):
    for k, step in STEP.items():
        x, y = a.get(k), b.get(k)
        if (x is None) != (y is None):
            if y is not None:            # a number appeared
                return True
            continue                     # a number dropped out: not a move
        if x is not None and abs(x - y) >= step - 1e-9:
            return True
    return False


def _load_last(db, sport, gid):
    from models import ProjSnap
    r = (db.query(ProjSnap).filter(ProjSnap.sport == sport, ProjSnap.game_id == gid)
         .order_by(ProjSnap.ts.desc()).first())
    if not r:
        return None
    return ({k: getattr(r, k) for k in STEP}, (r.ts - dt.datetime(1970, 1, 1)).total_seconds())


def record(sport, day, games):
    """Write a snapshot for each pregame game whose numbers moved. Best effort."""
    if sport not in SPORTS or not games:
        return 0
    now = dt.datetime.utcnow()
    ep = time.time()
    day = day.isoformat() if hasattr(day, "isoformat") else str(day or "")[:10]
    n = 0
    try:
        from models import ProjSnap
        with _lock, SessionLocal() as db:
            for g in games:
                gid = str(g.get("id") or "")
                if not gid or str(g.get("status") or "scheduled") != "scheduled":
                    continue
                st = _parse_ts(g.get("start_ts"))
                if st and st <= now:
                    continue
                vals = extract(g)
                if all(vals[k] is None for k in ("m_line", "m_total", "p_home")):
                    continue
                key = (sport, gid)
                last = _last.get(key)
                if last is None:
                    last = _load_last(db, sport, gid)
                    if last:
                        _last[key] = last
                if last and (ep - last[1] < MIN_GAP_S or not _moved(last[0], vals)):
                    continue
                db.add(ProjSnap(sport=sport, game_id=gid, day=day, ts=now, **vals))
                _last[key] = (vals, ep)
                n += 1
            if n:
                db.commit()
    except Exception as e:
        print(f"[history] record {sport} {day} skipped: {e}")
    return n


def history(sport, gid):
    from models import ProjSnap
    with SessionLocal() as db:
        rows = (db.query(ProjSnap).filter(ProjSnap.sport == sport, ProjSnap.game_id == str(gid))
                .order_by(ProjSnap.ts.asc()).limit(400).all())
        return [dict({"t": r.ts.isoformat() + "Z"}, **{k: getattr(r, k) for k in STEP}) for r in rows]


@router.get("/api/history/{sport}/{gid}")
def game_history(sport: str, gid: str, request: Request, authorization: str | None = Header(None)):
    """How the model and the market moved on one game. The market half is public;
    the model half is Pro (or the game is one of today's free looks)."""
    import paywall
    sport = str(sport).lower()
    if sport not in SPORTS:
        return {"points": [], "locked": False}
    pts = history(sport, gid)
    v = paywall.viewer(request, authorization)
    pro = bool(v.get("pro")) and not v.get("preview")
    if pro:
        return {"points": pts, "locked": False}
    try:
        if paywall.is_free_look(sport, gid):
            return {"points": pts, "locked": False, "free_look": True}
    except Exception:
        pass
    mk = ("k_spread", "k_total", "ml_home", "ml_away")
    model_moves, out, prev_m, prev_k = 0, [], None, None
    for p in pts:
        m = (p.get("m_line"), p.get("m_total"), p.get("p_home"))
        k = tuple(p.get(x) for x in mk)
        if prev_m is not None and m != prev_m:
            model_moves += 1
        prev_m = m
        if k != prev_k:
            out.append(dict({"t": p["t"]}, **{x: p.get(x) for x in mk}))
            prev_k = k
    return {"points": out, "locked": True, "model_moves": model_moves, "snapshots": len(pts)}


def prune():
    from models import ProjSnap
    cut = dt.datetime.utcnow() - dt.timedelta(days=KEEP_DAYS)
    with SessionLocal() as db:
        n = db.query(ProjSnap).filter(ProjSnap.ts < cut).delete()
        db.commit()
    if len(_last) > 20000:
        _last.clear()
    return n


def _ct_today():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Chicago")).date()
    except Exception:
        return (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()


def sample_once():
    """Build today's and tomorrow's boards so every game gets sampled even when
    nobody is looking (the board builders call record() themselves)."""
    if _FETCH is None:
        return
    t = _ct_today()
    for sport in SPORTS:
        for d in (t, t + dt.timedelta(days=1)):
            try:
                _FETCH(sport, d.isoformat())
            except Exception as e:
                print(f"[history] sample {sport} {d}: {e}")
            time.sleep(2)


def _loop():
    time.sleep(150)
    last_prune = 0.0
    while True:
        try:
            sample_once()
            if time.time() - last_prune > 86400:
                prune()
                last_prune = time.time()
        except Exception as e:
            print(f"[history] sampler failed: {e}")
        time.sleep(SAMPLE_EVERY)


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True).start()
    print("[history] projection sampler started")
