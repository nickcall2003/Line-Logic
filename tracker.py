"""
tracker.py — automatic bet tracker.

Tap a side on any game (spread, total or moneyline) and the bet is saved with
the line, price and book filled in from the board. When the game goes final it
grades itself from the score, and the closing number is attached so the tracker
can show closing-line value (did you beat the close?) — the number that says
whether a bettor's edge is real, long before win-loss does.

Bets belong to the signed-in account, or to this device ('sync code') when not
signed in, so nothing requires an account. /api/track/claim moves a device's
bets onto an account after sign-in.
"""
from __future__ import annotations

import datetime as dt
import re

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from db import SessionLocal

router = APIRouter()
MARKETS = {"spread": ("home", "away"), "moneyline": ("home", "away", "draw"), "total": ("over", "under")}
_DEV = re.compile(r"^[A-Za-z0-9\-]{12,64}$")


def _owner(db, authorization, device):
    try:
        from accounts import _bearer, _user_from_token
        u = _user_from_token(db, _bearer(authorization))
        if u:
            return f"u:{u.id}"
    except Exception:
        pass
    if device and _DEV.match(device):
        return f"d:{device}"
    return None


def _dec(odds):
    o = float(odds)
    return 1 + o / 100 if o > 0 else 1 + 100 / abs(o)


def to_win(stake, odds):
    return round(stake * (_dec(odds) - 1), 2)


def units(b):
    if b.status == "win":
        return to_win(b.stake_u, b.odds)
    if b.status == "loss":
        return -round(b.stake_u, 2)
    return 0.0


def clv(b):
    """(points or cents gained vs the close, beat: bool|None). Spread/total in
    points from the bettor's side; moneyline in implied-probability points."""
    if b.market in ("spread", "total") and b.close_line is not None and b.line is not None:
        if b.market == "spread":
            d = b.line - b.close_line                      # +3.5 taken, close +2.5 -> +1
        else:
            d = (b.close_line - b.line) if b.side == "over" else (b.line - b.close_line)
        return round(d, 1), (d > 0 if d != 0 else None)
    if b.market == "moneyline" and b.close_odds is not None:
        def imp(o):
            o = float(o)
            return 100 / (o + 100) if o > 0 else -o / (-o + 100)
        d = round(100 * (imp(b.close_odds) - imp(b.odds)), 1)
        return d, (d > 0 if d != 0 else None)
    return None, None


def bet_json(b):
    c, beat = clv(b)
    return {"id": b.id, "sport": b.sport, "ref": b.ref, "market": b.market, "side": b.side,
            "line": b.line, "odds": b.odds, "book": b.book, "stake_u": b.stake_u,
            "to_win_u": to_win(b.stake_u, b.odds), "label": b.label, "match": b.match,
            "start_iso": b.start_iso, "game_date": b.game_date, "status": b.status, "final": b.final,
            "units": units(b), "close_line": b.close_line, "close_odds": b.close_odds,
            "clv": c, "beat_close": beat,
            "created_at": b.created_at.isoformat() + "Z" if b.created_at else None}


def stats(rows):
    g = [b for b in rows if b.status in ("win", "loss", "push")]
    w = sum(1 for b in g if b.status == "win")
    l = sum(1 for b in g if b.status == "loss")
    p = sum(1 for b in g if b.status == "push")
    u = round(sum(units(b) for b in g), 2)
    risked = sum(b.stake_u for b in g if b.status != "push")
    cl = [clv(b)[1] for b in g if clv(b)[1] is not None]

    def grp(key):
        out = {}
        for b in g:
            k = key(b)
            d = out.setdefault(k, {"w": 0, "l": 0, "p": 0, "units": 0.0})
            d["w" if b.status == "win" else "l" if b.status == "loss" else "p"] += 1
            d["units"] = round(d["units"] + units(b), 2)
        return out
    curve, cum = [], 0.0
    for d in sorted({(b.game_date or "") for b in g}):
        cum = round(cum + sum(units(b) for b in g if (b.game_date or "") == d), 2)
        curve.append({"date": d, "cum_units": cum})
    return {"w": w, "l": l, "p": p, "units": u, "risked": round(risked, 2),
            "roi_pct": round(100 * u / risked, 1) if risked else None,
            "pending": sum(1 for b in rows if b.status == "pending"),
            "beat_close": sum(1 for c in cl if c), "clv_n": len(cl),
            "by_sport": grp(lambda b: b.sport), "by_market": grp(lambda b: b.market), "curve": curve}


@router.get("/api/track")
def track_list(authorization: str | None = Header(None), x_ll_device: str | None = Header(None)):
    from models import TrackedBet
    with SessionLocal() as db:
        own = _owner(db, authorization, x_ll_device)
        if not own:
            return {"bets": [], "stats": stats([]), "owner": None}
        rows = (db.query(TrackedBet).filter(TrackedBet.owner == own)
                .order_by(TrackedBet.created_at.desc()).limit(2000).all())
        out = [bet_json(b) for b in rows]
        # Line Logic's own posted play on the same game and market, if there is
        # one: the bettor sees their number against ours and against the close.
        try:
            from models import PostedPlay
            refs = {(b.sport, str(b.ref)) for b in rows if b.market in ("spread", "moneyline")}
            if refs:
                pps = db.query(PostedPlay).filter(PostedPlay.ref.in_([r for _, r in refs])).all()
                by = {(p.sport, str(p.ref), "spread" if p.kind == "spread" else "moneyline"): p for p in pps}
                for x in out:
                    pp = by.get((x["sport"], str(x["ref"]), x["market"]))
                    if pp is None:
                        continue
                    same = pp.side == x["side"]
                    x["ll"] = {"pick": pp.pick, "price": pp.price, "line": pp.line, "same_side": same,
                               "stake_u": pp.stake_u}
                    if same:
                        if x["market"] == "spread" and pp.line is not None and x["line"] is not None:
                            x["ll"]["vs_pts"] = round(float(x["line"]) - float(pp.line), 1)
                        elif x["market"] == "moneyline":
                            def imp(o):
                                o = float(o)
                                return 100 / (o + 100) if o > 0 else -o / (-o + 100)
                            x["ll"]["vs_pct"] = round(100 * (imp(pp.price) - imp(x["odds"])), 1)
        except Exception as e:
            print(f"[track] posted overlay: {e}")
        return {"bets": out, "stats": stats(rows),
                "owner": "account" if own.startswith("u:") else "device"}


@router.post("/api/track")
def track_add(payload: dict, authorization: str | None = Header(None), x_ll_device: str | None = Header(None)):
    from models import TrackedBet
    try:
        sport = str(payload.get("sport") or "")[:10]
        ref = str(payload.get("ref") or "")[:40]
        market = str(payload.get("market") or "")
        side = str(payload.get("side") or "")
        if market not in MARKETS or side not in MARKETS[market] or not sport or not ref:
            return JSONResponse({"error": "Pick a market and side."}, status_code=400)
        odds = int(round(float(payload.get("odds"))))
        if not (odds <= -100 or odds >= 100) or abs(odds) > 100000:
            return JSONResponse({"error": "Odds look wrong (use American odds like -110 or +150)."}, status_code=400)
        stake = float(payload.get("stake_u") or 1)
        if not (0 < stake <= 100):
            return JSONResponse({"error": "Stake must be between 0 and 100 units."}, status_code=400)
        line = payload.get("line")
        line = None if line in (None, "") else float(line)
        if market in ("spread", "total") and line is None:
            return JSONResponse({"error": "This market needs a line."}, status_code=400)
    except (TypeError, ValueError):
        return JSONResponse({"error": "Check the odds, line and stake."}, status_code=400)
    with SessionLocal() as db:
        own = _owner(db, authorization, x_ll_device)
        if not own:
            return JSONResponse({"error": "No device id."}, status_code=400)
        b = TrackedBet(owner=own, sport=sport, ref=ref, market=market, side=side, line=line, odds=odds,
                       book=(str(payload.get("book") or "")[:40] or None), stake_u=round(stake, 2),
                       label=str(payload.get("label") or "")[:120] or f"{side} {market}",
                       match=str(payload.get("match") or "")[:160] or None,
                       start_iso=str(payload.get("start_iso") or "")[:32] or None,
                       game_date=str(payload.get("game_date") or "")[:10] or None,
                       status="pending", created_at=dt.datetime.utcnow())
        db.add(b)
        db.commit()
        return {"ok": True, "bet": bet_json(b)}


@router.patch("/api/track/{bet_id}")
def track_edit(bet_id: int, payload: dict, authorization: str | None = Header(None),
               x_ll_device: str | None = Header(None)):
    from models import TrackedBet
    with SessionLocal() as db:
        own = _owner(db, authorization, x_ll_device)
        b = db.query(TrackedBet).filter_by(id=bet_id, owner=own).first() if own else None
        if not b:
            return JSONResponse({"error": "Not found."}, status_code=404)
        try:
            if "stake_u" in payload:
                s = float(payload["stake_u"])
                if 0 < s <= 100:
                    b.stake_u = round(s, 2)
            if "odds" in payload:
                o = int(round(float(payload["odds"])))
                if o <= -100 or o >= 100:
                    b.odds = o
            if "line" in payload and b.market != "moneyline" and payload["line"] not in (None, ""):
                b.line = float(payload["line"])
            if "book" in payload:
                b.book = str(payload["book"] or "")[:40] or None
            if payload.get("status") in ("void",) and b.status == "pending":
                b.status = "void"
        except (TypeError, ValueError):
            return JSONResponse({"error": "Check the numbers."}, status_code=400)
        db.commit()
        return {"ok": True, "bet": bet_json(b)}


@router.delete("/api/track/{bet_id}")
def track_delete(bet_id: int, authorization: str | None = Header(None), x_ll_device: str | None = Header(None)):
    from models import TrackedBet
    with SessionLocal() as db:
        own = _owner(db, authorization, x_ll_device)
        n = db.query(TrackedBet).filter_by(id=bet_id, owner=own).delete() if own else 0
        db.commit()
        return {"ok": bool(n)}


@router.post("/api/track/claim")
def track_claim(authorization: str | None = Header(None), x_ll_device: str | None = Header(None)):
    """After sign-in: move this device's tracked bets onto the account."""
    from models import TrackedBet
    with SessionLocal() as db:
        own = _owner(db, authorization, None)
        if not own or not own.startswith("u:") or not (x_ll_device and _DEV.match(x_ll_device)):
            return {"moved": 0}
        n = (db.query(TrackedBet).filter(TrackedBet.owner == f"d:{x_ll_device}")
             .update({TrackedBet.owner: own}))
        db.commit()
        return {"moved": n}


@router.get("/api/track/community/{sport}/{ref}")
def track_community(sport: str, ref: str):
    """How Line Logic users tracked this game: count per market and side."""
    from sqlalchemy import func

    from models import TrackedBet
    with SessionLocal() as db:
        rows = (db.query(TrackedBet.market, TrackedBet.side, func.count(TrackedBet.id),
                         func.count(func.distinct(TrackedBet.owner)))
                .filter(TrackedBet.sport == sport, TrackedBet.ref == str(ref), TrackedBet.status != "void")
                .group_by(TrackedBet.market, TrackedBet.side).all())
        out = {}
        total = 0
        for m, s, n, _u in rows:
            out.setdefault(m, {})[s] = n
            total += n
        return {"sport": sport, "ref": ref, "bets": total, "markets": out}


def grade(final_fn, close_fn=None, limit=400):
    """Grade pending bets whose games are final. final_fn(sport, ref, game_date)
    -> {'home': int, 'away': int, 'winner': 'home'|'away'|'draw'|None} or None.
    close_fn(sport, ref) -> {'spread_home', 'total', 'ml_home', 'ml_away'} last pre-game."""
    from models import TrackedBet
    done = 0
    with SessionLocal() as db:
        rows = (db.query(TrackedBet).filter(TrackedBet.status == "pending")
                .order_by(TrackedBet.created_at.asc()).limit(limit).all())
        cache = {}
        for b in rows:
            key = (b.sport, b.ref)
            if key not in cache:
                try:
                    cache[key] = final_fn(b.sport, b.ref, b.game_date)
                except Exception as e:
                    print(f"[track] final {key} failed: {e}")
                    cache[key] = None
            f = cache[key]
            if not f:
                continue
            hs, as_ = f.get("home"), f.get("away")
            res = None
            if b.market == "moneyline":
                win = f.get("winner") or (("home" if hs > as_ else "away" if as_ > hs else "draw")
                                          if hs is not None and as_ is not None else None)
                if win:
                    res = "win" if win == b.side else ("push" if (win == "draw" and b.side != "draw"
                                                                   and b.sport not in ("soccer",)) else "loss")
            elif hs is not None and as_ is not None:
                if b.market == "spread":
                    m = (hs - as_) if b.side == "home" else (as_ - hs)
                    d = m + float(b.line)
                elif b.market == "total":
                    t = hs + as_
                    d = (t - float(b.line)) if b.side == "over" else (float(b.line) - t)
                res = "win" if d > 0 else ("loss" if d < 0 else "push")
            if not res:
                continue
            b.status = res
            b.final = f"{as_}-{hs}" if hs is not None else (f.get("note") or None)
            b.graded_at = dt.datetime.utcnow()
            if close_fn is not None:
                try:
                    c = close_fn(b.sport, b.ref) or {}
                    if b.market == "spread" and c.get("spread_home") is not None:
                        b.close_line = float(c["spread_home"]) if b.side == "home" else -float(c["spread_home"])
                    elif b.market == "total" and c.get("total") is not None:
                        b.close_line = float(c["total"])
                    elif b.market == "moneyline":
                        o = c.get("ml_home") if b.side == "home" else c.get("ml_away") if b.side == "away" else None
                        if o is not None:
                            b.close_odds = int(o)
                except Exception:
                    pass
            done += 1
        if done:
            db.commit()
    return done
