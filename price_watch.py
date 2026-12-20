"""Price Watch (Line Logic Pro).

A member names the number they want on a game (Hornets -3, Over 221.5,
Wizards +140) and Line Logic pings them when any tracked book gets there.
Spread and total watch the number; moneyline watches the price. A watch lives
until it hits or the game starts.

The checker reads the same board the site serves (main registers the fetcher),
so it never spends an odds call of its own: the odds feeds are cached per
league for ~10 minutes and the checker runs every 5.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from db import SessionLocal

router = APIRouter()

SPORTS = ("nba", "nfl", "ncaab", "ncaaf", "nhl", "wnba")
MARKETS = ("spread", "total", "ml")
MAX_ACTIVE = 25
CHECK_EVERY = 300          # seconds
KEEP_DAYS = 3              # finished watches stay listed this long

_FETCH = None              # fetch(sport, day_iso) -> [game dicts]; set by main
_lock = threading.Lock()
_started = False


def set_fetcher(fn):
    global _FETCH
    _FETCH = fn


# ------------------------------------------------------------------ helpers
def _now():
    return dt.datetime.utcnow()


def _ct_today():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Chicago")).date()
    except Exception:
        return (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()


def _parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _nm(t):
    t = t or {}
    return t.get("short") or t.get("name") or t.get("abbr") or "?"


def _ab(t):
    t = t or {}
    return t.get("abbr") or t.get("short") or t.get("name") or "?"


def _dec(am):
    am = float(am)
    return 1 + (am / 100.0 if am > 0 else 100.0 / -am)


def fmt_num(market, side, v):
    if v is None:
        return "?"
    if market == "total":
        return _g(v)                     # the side name already says Over / Under
    if market == "ml":
        return ("+" if v > 0 else "") + str(int(round(v)))
    if abs(v) < 0.01:
        return "PK"
    return ("+" if v > 0 else "") + _g(v)


def _g(v):
    v = round(float(v), 1)
    return str(int(v)) if v == int(v) else str(v)


def side_name(g, market, side):
    if market == "total":
        return "Over" if side == "over" else "Under"
    return _nm(g.get(side))


def side_line(g, market, side):
    """The best number the board has for this side right now, and its book."""
    o = g.get("odds") or {}
    if market == "spread":
        v = o.get("spread_home" if side == "home" else "spread_away")
        if v is None and side == "away" and o.get("spread_home") is not None:
            v = -float(o["spread_home"])
        return (None if v is None else float(v)), o.get("spread_home_book" if side == "home" else "spread_away_book")
    if market == "total":
        v = o.get("total")
        bk = o.get("total_over_book" if side == "over" else "total_under_book") or o.get("total_book")
        return (None if v is None else float(v)), bk
    if market == "ml":
        v = o.get("ml_home" if side == "home" else "ml_away")
        return (None if v is None else float(v)), o.get("ml_home_book" if side == "home" else "ml_away_book")
    return None, None


def reached(market, side, cur, target):
    """True when the current number is the member's number or better for them."""
    if cur is None or target is None:
        return False
    if market == "spread":
        return cur >= target - 1e-9
    if market == "total":
        return cur <= target + 1e-9 if side == "over" else cur >= target - 1e-9
    if market == "ml":
        try:
            return _dec(cur) >= _dec(target) - 1e-9
        except Exception:
            return False
    return False


def _valid_target(market, v):
    if market == "spread":
        return -60 <= v <= 60 and abs(v * 2 - round(v * 2)) < 1e-9
    if market == "total":
        return 0 < v <= 400 and abs(v * 2 - round(v * 2)) < 1e-9
    if market == "ml":
        return abs(v) >= 100 and abs(v) <= 5000
    return False


def _scheduled(g, now=None):
    now = now or _now()
    st = str(g.get("status") or "").lower()
    if st and st not in ("scheduled", "pre", "upcoming"):
        return False
    t = _parse_ts(g.get("start_ts"))
    return not (t and t <= now)


def _games(sport, day):
    if _FETCH is None:
        return []
    try:
        gs = _FETCH(sport, day) or []
        if hasattr(gs, "body"):                    # a JSONResponse (the NHL handler)
            import json
            gs = json.loads(gs.body or b"[]")
        return gs if isinstance(gs, list) else (gs.get("games") or [])
    except Exception as e:
        print(f"[watch] fetch {sport} {day}: {e}")
        return []


def _find_game(sport, gid, day=None):
    days = [day] if day else []
    t = _ct_today()
    for d in (t, t + dt.timedelta(days=1), t - dt.timedelta(days=1)):
        if d.isoformat() not in days:
            days.append(d.isoformat())
    for d in days:
        for g in _games(sport, d):
            if str(g.get("id")) == str(gid):
                return g, d
    return None, None


def _row(w):
    return {"id": w.id, "sport": w.sport, "game_id": w.game_id, "day": w.day, "market": w.market,
            "side": w.side, "target": w.target, "target_txt": fmt_num(w.market, w.side, w.target),
            "label": w.label, "matchup": w.matchup,
            "start_ts": (w.start_ts.isoformat() + "Z") if w.start_ts else None,
            "start_line": w.start_line, "status": w.status,
            "created_at": w.created_at.isoformat() + "Z",
            "cur": w.cur_line, "cur_txt": fmt_num(w.market, w.side, w.cur_line) if w.cur_line is not None else None,
            "cur_book": w.cur_book,
            "checked_at": (w.checked_at.isoformat() + "Z") if w.checked_at else None,
            "hit_at": (w.hit_at.isoformat() + "Z") if w.hit_at else None,
            "hit_txt": fmt_num(w.market, w.side, w.hit_line) if w.hit_line is not None else None,
            "hit_book": w.hit_book, "play_id": w.play_id}


def _who(request, authorization):
    import paywall
    info = paywall.user_info(paywall._token(request, authorization))
    v = paywall.viewer(request, authorization)
    return info, bool(v.get("pro")) and not v.get("preview")


def _alerts_on(db, uid):
    try:
        from models import PushSub
        return db.query(PushSub).filter(PushSub.user_id == uid).count() > 0
    except Exception:
        return False


# ------------------------------------------------------------------ routes
@router.get("/api/watch")
def list_watches(request: Request, authorization: str | None = Header(None)):
    info, pro = _who(request, authorization)
    base = {"pro": pro, "signed_in": bool(info), "limit": MAX_ACTIVE, "sports": list(SPORTS),
            "every_min": CHECK_EVERY // 60}
    if not info:
        return dict(base, watches=[], alerts_on=False)
    from models import LineWatch
    cut = _now() - dt.timedelta(days=KEEP_DAYS)
    with SessionLocal() as db:
        rows = (db.query(LineWatch).filter(LineWatch.user_id == info["id"])
                .order_by(LineWatch.created_at.desc()).limit(120).all())
        out = [_row(w) for w in rows if w.status == "watching" or (w.hit_at or w.created_at) >= cut]
        return dict(base, watches=out, alerts_on=_alerts_on(db, info["id"]),
                    active=sum(1 for w in rows if w.status == "watching"))


@router.post("/api/watch")
async def add_watch(request: Request, authorization: str | None = Header(None)):
    info, pro = _who(request, authorization)
    if not info:
        return JSONResponse({"error": "Sign in to use Price Watch."}, status_code=401)
    if not pro:
        return JSONResponse({"error": "Price Watch is part of Line Logic Pro.", "pro_only": True}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    sport = str(body.get("sport") or "").lower()
    gid = str(body.get("game_id") or "").strip()
    market = str(body.get("market") or "").lower()
    market = {"moneyline": "ml"}.get(market, market)
    side = str(body.get("side") or "").lower()
    day = str(body.get("day") or "")[:10] or None
    try:
        target = float(body.get("target"))
    except Exception:
        return JSONResponse({"error": "Pick a number to watch for."}, status_code=400)
    if sport not in SPORTS:
        return JSONResponse({"error": "Price Watch covers NBA, NFL, college basketball and football, NHL and WNBA."},
                            status_code=400)
    if market not in MARKETS or side not in (("over", "under") if market == "total" else ("home", "away")):
        return JSONResponse({"error": "Pick a market and a side."}, status_code=400)
    if not _valid_target(market, target):
        return JSONResponse({"error": "That number doesn\u2019t look right for this market."}, status_code=400)
    if not gid:
        return JSONResponse({"error": "Missing game."}, status_code=400)

    import asyncio
    g, gday = await asyncio.to_thread(_find_game, sport, gid, day)
    if not g:
        return JSONResponse({"error": "Couldn\u2019t find that game on the board."}, status_code=404)
    if not _scheduled(g):
        return JSONResponse({"error": "This game has started. Price Watch is for pregame numbers."}, status_code=409)
    cur, book = side_line(g, market, side)
    if cur is None:
        return JSONResponse({"error": "No market number for that side yet. Try again once books post it."},
                            status_code=409)
    label = f"{side_name(g, market, side)} {fmt_num(market, side, target)}"
    if reached(market, side, cur, target):
        return JSONResponse({"error": f"It\u2019s there now: {side_name(g, market, side)} "
                                      f"{fmt_num(market, side, cur)}" + (f" at {book}" if book else "") + ".",
                             "already": True, "cur_txt": fmt_num(market, side, cur), "book": book},
                            status_code=409)
    from models import LineWatch
    with SessionLocal() as db:
        active = (db.query(LineWatch).filter(LineWatch.user_id == info["id"], LineWatch.status == "watching")
                  .all())
        if len(active) >= MAX_ACTIVE:
            return JSONResponse({"error": f"You have {MAX_ACTIVE} watches running. Remove one to add another."},
                                status_code=409)
        for w in active:
            if w.sport == sport and w.game_id == gid and w.market == market and w.side == side:
                w.target = target
                w.label = label
                w.cur_line, w.cur_book, w.checked_at = cur, book, _now()
                db.commit()
                return {"ok": True, "updated": True, "watch": _row(w)}
        w = LineWatch(user_id=info["id"], sport=sport, game_id=gid, day=gday, market=market, side=side,
                      target=target, label=label[:80],
                      matchup=f"{_ab(g.get('away'))} @ {_ab(g.get('home'))}"[:80],
                      start_ts=_parse_ts(g.get("start_ts")), start_line=cur, status="watching",
                      created_at=_now(), cur_line=cur, cur_book=(book or None), checked_at=_now(), notified=0,
                      play_id=(int(body["play_id"]) if str(body.get("play_id") or "").isdigit() else None))
        db.add(w)
        db.commit()
        db.refresh(w)
        return {"ok": True, "watch": _row(w)}


@router.delete("/api/watch/{wid}")
def delete_watch(wid: int, request: Request, authorization: str | None = Header(None)):
    info, _ = _who(request, authorization)
    if not info:
        return JSONResponse({"error": "Sign in first."}, status_code=401)
    from models import LineWatch
    with SessionLocal() as db:
        w = db.get(LineWatch, wid)
        if not w or w.user_id != info["id"]:
            return JSONResponse({"error": "Not found."}, status_code=404)
        db.delete(w)
        db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ checker
def _push(uid, payload):
    sent = 0
    try:
        import push
        from models import PushSub
        if not push.enabled():
            return 0
        with SessionLocal() as db:
            for s in db.query(PushSub).filter(PushSub.user_id == uid).all():
                r = push.send_one(s, payload)
                if r == "ok":
                    sent += 1
                    s.fails = 0
                    s.last_sent = _now()
                elif r == "gone":
                    db.delete(s)
            db.commit()
    except Exception as e:
        print(f"[watch] push failed: {e}")
    return sent


def _payload(w):
    bk = f" at {w.hit_book}" if w.hit_book else ""
    now_txt = fmt_num(w.market, w.side, w.hit_line)
    side = w.label.rsplit(" ", 1)[0] if w.label else ""
    return {"title": f"Price Watch: {side} {now_txt}{bk}",
            "body": f"{w.matchup}. You asked for {w.label}; the market is there now. Lines move, so check your book.",
            "url": "/#watch", "tag": f"watch-{w.id}"}


def check_once():
    """One pass over every live watch. Returns a small summary."""
    from models import LineWatch
    now = _now()
    hits, expired, seen = [], 0, 0
    with _lock:
        with SessionLocal() as db:
            rows = db.query(LineWatch).filter(LineWatch.status == "watching").all()
            groups = {}
            for w in rows:
                if w.start_ts and w.start_ts <= now:
                    w.status = "expired"
                    expired += 1
                    continue
                groups.setdefault((w.sport, w.day), []).append(w)
            for (sport, day), ws in groups.items():
                idx = {str(g.get("id")): g for g in _games(sport, day)}
                for w in ws:
                    g = idx.get(str(w.game_id))
                    if g is None:
                        continue
                    if not _scheduled(g, now):
                        w.status = "expired"
                        expired += 1
                        continue
                    cur, book = side_line(g, w.market, w.side)
                    if cur is None:
                        continue
                    seen += 1
                    w.cur_line, w.cur_book, w.checked_at = cur, (book or None), now
                    if reached(w.market, w.side, cur, w.target):
                        w.status, w.hit_at, w.hit_line, w.hit_book = "hit", now, cur, (book or None)
                        hits.append(w.id)
            db.commit()
        # Alerts go out after the write, and wait out the overnight quiet hours.
        try:
            import push
            quiet = push.quiet_now()
        except Exception:
            quiet = False
        sent = 0
        if not quiet:
            with SessionLocal() as db:
                todo = (db.query(LineWatch).filter(LineWatch.status == "hit", LineWatch.notified == 0).all())
                for w in todo:
                    if w.start_ts and w.start_ts <= now:
                        w.notified = 2                    # game started before we could say
                        continue
                    sent += _push(w.user_id, _payload(w))
                    w.notified = 1
                db.commit()
    return {"checked": seen, "hits": len(hits), "expired": expired, "pushed": sent}


def _loop():
    time.sleep(90)
    while True:
        try:
            from models import LineWatch
            with SessionLocal() as db:
                n = (db.query(LineWatch).filter(LineWatch.status == "watching").count()
                     + db.query(LineWatch).filter(LineWatch.status == "hit", LineWatch.notified == 0).count())
            if n:
                r = check_once()
                if r["hits"] or r["pushed"]:
                    print(f"[watch] {r}")
        except Exception as e:
            print(f"[watch] check failed: {e}")
        time.sleep(CHECK_EVERY)


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True).start()
    print("[watch] price watch checker started")
