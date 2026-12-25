"""tt_lab.py — table tennis board and Match Lab.

Serves the day's matches and, for one match, every meeting between the two
players plus each player's recent matches from that player's side. The page
(ll-tt.js) counts everything from those rows: sweeps, set-by-set rates, what
happens after each set score, total points at any line. Data: tt_feed.py.

Free: the board, live scores, the head-to-head record, the last 3 meetings and
each player's last 5. Pro: every meeting and full match lists.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Header, Request
from fastapi.responses import FileResponse, JSONResponse

import tt_feed as F

router = APIRouter()

MAX_MATCHES = 150
WINDOW_DAYS = 400
FREE_FORM = 5
FREE_H2H = 3
READY_AT = 300                      # stored finals before the page appears in the menu
_NO = {"Cache-Control": "no-store"}
_nav = {"at": 0.0, "n": 0, "since": None, "filling": True}
_brd = {"at": 0.0, "d": None}
_free = {"at": 0.0, "d": None}


@router.get("/ll-tt.js")
def _js():
    return FileResponse("ll-tt.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache, must-revalidate"})


def _count():
    if time.time() - _nav["at"] > (20 if _nav["n"] < READY_AT else 60 if _nav["filling"] else 600):
        try:
            from sqlalchemy import func
            from db import SessionLocal
            from models import TTMatch as M
            with SessionLocal() as db:
                _nav["n"] = db.query(func.count(M.id)).filter(M.st == 3, M.sc != "").scalar() or 0
            _nav["since"], _nav["filling"] = F.history_from()
        except Exception:
            pass
        _nav["at"] = time.time()
    return _nav["n"]


@router.get("/api/tt/nav")
def nav():
    """Whether the page has anything to show yet (drives the menu item)."""
    return JSONResponse({"on": bool(F.token()) and _count() >= READY_AT}, headers=_NO)


def _american(d):
    if not d or d <= 1:
        return None
    return round((d - 1) * 100) if d >= 2 else round(-100 / (d - 1))


def _line(m):
    out = {}
    if m.ml_a and m.ml_b:
        out["ml"] = [_american(m.ml_a), _american(m.ml_b)]
    if m.tot:
        out["tot"] = m.tot
    if m.hcp is not None:
        out["hcp"] = m.hcp
    return out or None


def _locked_reads(db, ids):
    """{match id: (prediction as it stood at the start, graded result)}"""
    import json
    from models import TTRead as R
    if not ids:
        return {}
    return {i: (json.loads(p), json.loads(g) if g else None)
            for i, p, g in db.query(R.match_id, R.pk, R.gr).filter(R.match_id.in_(list(ids)), R.pk.isnot(None)).all()}


def _names(db, ids):
    from models import TTPlayer as P
    ids = list(ids)
    out = {}
    for i in range(0, len(ids), 500):
        out.update(dict(db.query(P.id, P.name).filter(P.id.in_(ids[i:i + 500])).all()))
    return out


def _live_of(mid):
    with F._live_lock:
        x = F.LIVE.get(mid)
        return dict(x) if x else None


def _live_json(x):
    return {"sa": x["sa"], "sb": x["sb"], "sc": x["sc"], "cur": x["cur"]}


def _board():
    if _brd["d"] is not None and time.time() - _brd["at"] < 8:
        return _brd["d"]
    from sqlalchemy import case, func
    from db import SessionLocal
    from models import TTMatch as M
    now = int(time.time())
    with F._live_lock:
        live = {k: dict(v) for k, v in F.LIVE.items()}
    with SessionLocal() as db:
        up = db.query(M).filter(M.st == 0, M.ts > now - 1500, M.ts < now + 14 * 3600).order_by(M.ts, M.id).limit(400).all()
        up = [m for m in up if m.id not in live]
        done = db.query(M).filter(M.st == 3, M.sc != "", M.ts > now - 12 * 3600).order_by(M.ts.desc()).limit(80).all()
        lv = db.query(M).filter(M.id.in_(list(live))).all() if live else []
        pl = {p for m in up + done + lv for p in (m.a, m.b)}
        nm = _names(db, pl)
        rec = {}
        ids = list(pl)
        if ids and len(ids) <= 900:
            won = func.sum(case((M.sa > M.sb, 1), else_=0))
            for a, b, w, n in db.query(M.a, M.b, won, func.count(M.id)).filter(
                    M.st == 3, M.sc != "", M.a.in_(ids), M.b.in_(ids)).group_by(M.a, M.b).all():
                rec[(a, b)] = (int(w or 0), int(n))

        import tt_model as T
        shut = _locked_reads(db, [m.id for m in done + lv] + [m.id for m in up if m.ts <= now])

        def row(m, kind):
            w1, n1 = rec.get((m.a, m.b), (0, 0))
            w2, n2 = rec.get((m.b, m.a), (0, 0))
            aw, n = w1 + (n2 - w2), n1 + n2
            if kind == "done" and n:                      # the record going in
                n -= 1
                aw -= 1 if m.sa > m.sb else 0
            o = {"id": m.id, "ts": m.ts, "lg": m.lg, "a": nm.get(m.a, "?"), "b": nm.get(m.b, "?"), "h": [aw, n - aw]}
            ln = _line(m)
            if ln:
                o["line"] = ln
            if kind == "live":
                o["live"] = _live_json(live[m.id])
            if kind == "done":
                o["fin"] = {"sa": m.sa, "sb": m.sb, "sc": m.sc}
            pk, gr = shut.get(m.id) or (None, None)
            if pk is None and kind == "up" and m.ts > now:
                pk = T.for_match(m)[0]
            if pk:
                k = pk["k"]
                o["k"] = {"w": [k["win"]["s"], round(100 * k["win"]["p"])], "t": [k["tot"]["s"], k["tot"]["l"], round(100 * k["tot"]["p"])],
                          "s": [k["spr"]["s"], k["spr"]["l"], round(100 * k["spr"]["p"])]}
                for n, c in (("win", "w"), ("tot", "t"), ("spr", "s")):
                    if kind == "up" and T.verdict(n, k[n]) == "yes":
                        o["k"].setdefault("v", []).append(c)
                if gr:
                    o["g"] = {"w": gr["win"][1], "t": gr["tot"][1], "s": gr["spr"][1]}
            return o
        out = {"on": bool(F.token()), "now": now, "leagues": {str(k): v for k, v in F.LEAGUES.items()},
               "live": [row(m, "live") for m in sorted(lv, key=lambda m: m.ts)],
               "up": [row(m, "up") for m in up], "done": [row(m, "done") for m in done], "count": _count(),
               "since": _nav["since"], "filling": _nav["filling"], "model": T.ready()}
        try:
            out["rec"] = T.record()
        except Exception as e:
            print(f"[tt] record: {type(e).__name__}: {e}")
    _brd.update(at=time.time(), d=out)
    return out


def _board_free(d):
    """Free visitors see the predicted winner; the total and spread are Pro."""
    if _free["d"] is not None and _free["at"] == _brd["at"]:
        return _free["d"]

    def cut(r):
        if "k" not in r:
            return r
        r = {**r, "k": {"w": r["k"]["w"], "v": [c for c in r["k"].get("v", []) if c == "w"]}}
        if "g" in r:
            r["g"] = {"w": r["g"]["w"]}
        return r
    out = {**d, "locked": True, **{k: [cut(r) for r in d[k]] for k in ("live", "up", "done")}}
    _free.update(at=_brd["at"], d=out)
    return out


@router.get("/api/tt/board")
def board(request: Request, authorization: str | None = Header(None)):
    import paywall
    F.touch()
    try:
        d = _board()
        v = paywall.viewer(request, authorization)
        return JSONResponse(d if v.get("pro") and not v.get("preview") else _board_free(d), headers=_NO)
    except Exception as e:
        print(f"[tt] board: {type(e).__name__}: {e}")
        return JSONResponse({"on": False, "live": [], "up": [], "done": [], "leagues": {}}, headers=_NO)


def _flip(sc):
    return " ".join("-".join(reversed(s.split("-"))) for s in sc.split())


def _side(m, pid, nm=None):
    """One stored match as this player saw it."""
    a = m.a == pid
    o = {"d": m.ts, "lg": m.lg, "w": 1 if (m.sa > m.sb) == a else 0, "sc": m.sc if a else _flip(m.sc)}
    if nm is not None:
        o["opp"] = nm.get(m.b if a else m.a, "?")
    return o


def _say(db, m, status, now, pro):
    """The prediction block: live numbers before the start, the locked ones after."""
    import tt_model as T
    pk, gr = _locked_reads(db, [m.id]).get(m.id) or (None, None)
    full = None
    if m.st == 0 and m.ts > now and status == "up":
        fresh, full = T.for_match(m)
        pk = fresh or pk
    if not pk:
        n = [(T._S["P"].get(p) or [0])[0] for p in (m.a, m.b)]
        why = "load" if not T.ready() else ("new" if min(n) < T.MIN_N else "late")
        return {"say": None, "why": why, "seen": n}
    k = pk["k"]
    say = {"k": k if pro else {"win": k["win"]}, "locked_in": status != "up", "ex": pk["ex"] if pro else None,
           "band": {n: T.band(n, k[n]) for n in (k if pro else ("win",))},
           "v": {n: T.verdict(n, k[n]) for n in (k if pro else ("win",))}}
    if pro:
        say.update(tot=pk["tot"], pm=pk["pm"], s35=pk["s35"], s45=pk["s45"])
        if full:
            # same shift at every line, so the slider agrees with the pick
            t, lg = k["tot"], T._logit
            po, at = (t["p"] if t["s"] == "o" else 1 - t["p"]), T._over_p(full, t["l"])
            d = float(lg(po) - lg(at)) if at else 0.0
            say["ov"] = {str(L): round(100 * T._sig(float(lg(v)) + d)) for L, v in full["over"].items()}
    if gr:
        say["hit"] = {n: v[1] for n, v in gr.items() if pro or n == "win"}
    return {"say": say, "typical": {"s35": 69, "s45": 31}}


@router.get("/api/tt/lab/{mid}")
def lab(mid: int, request: Request, authorization: str | None = Header(None)):
    from sqlalchemy import and_, or_
    from db import SessionLocal
    from models import TTMatch as M
    import paywall
    F.touch()
    now = int(time.time())
    with SessionLocal() as db:
        m = db.get(M, mid)
        if not m:
            return JSONResponse({"error": "not found"}, status_code=404)
        cut = m.ts - WINDOW_DAYS * 86400
        base = (M.st == 3, M.sc != "", M.id != m.id, M.ts <= m.ts)
        meet = db.query(M).filter(*base, or_(and_(M.a == m.a, M.b == m.b), and_(M.a == m.b, M.b == m.a))) \
            .order_by(M.ts.desc()).limit(1000).all()

        def recent(p):
            # two indexed reads, merged: far quicker than one OR over both sides
            x = db.query(M).filter(*base, M.a == p, M.ts > cut).order_by(M.ts.desc()).limit(MAX_MATCHES).all()
            y = db.query(M).filter(*base, M.b == p, M.ts > cut).order_by(M.ts.desc()).limit(MAX_MATCHES).all()
            return sorted(x + y, key=lambda r: r.ts, reverse=True)[:MAX_MATCHES]
        ra, rb = recent(m.a), recent(m.b)
        nm = _names(db, {p for r in ra + rb for p in (r.a, r.b)} | {m.a, m.b})
        meets = [_side(r, m.a) for r in meet]
        fa, fb = [_side(r, m.a, nm) for r in ra], [_side(r, m.b, nm) for r in rb]
        v = paywall.viewer(request, authorization)
        pro = bool(v.get("pro")) and not v.get("preview")
        lv = _live_of(mid)
        status = "live" if lv else ("done" if m.st == 3 and m.sc else ("off" if m.st > 3 else ("up" if m.ts > now - 1500 else "wait")))
        out = {"locked": not pro, "id": m.id, "ts": m.ts, "lg": F.LEAGUES.get(m.lg, ""), "status": status,
               "a": nm.get(m.a, "?"), "b": nm.get(m.b, "?"), "line": _line(m),
               "live": _live_json(lv) if lv else None,
               "fin": {"sa": m.sa, "sb": m.sb, "sc": m.sc} if status == "done" else None,
               "h2h": {"a": sum(x["w"] for x in meets), "n": len(meets), "rows": meets if pro else meets[:FREE_H2H]},
               "ma": {"n": len(fa), "rows": fa if pro else fa[:FREE_FORM]},
               "mb": {"n": len(fb), "rows": fb if pro else fb[:FREE_FORM]}}
        out.update(_say(db, m, status, now, pro))
    return JSONResponse(out, headers=_NO)


@router.get("/api/tt/live/{mid}")
def live(mid: int):
    """Small poll for an open match page."""
    F.touch()
    x = _live_of(mid)
    if x:
        return JSONResponse({"status": "live", "live": _live_json(x)}, headers=_NO)
    from db import SessionLocal
    from models import TTMatch as M
    with SessionLocal() as db:
        m = db.get(M, mid)
        if m and m.st == 3 and m.sc:
            return JSONResponse({"status": "done", "fin": {"sa": m.sa, "sb": m.sb, "sc": m.sc}}, headers=_NO)
    return JSONResponse({"status": "wait"}, headers=_NO)


def health():
    """(level, message) for /api/ops/health."""
    if not F.token():
        return "ok", "off (no feed key)"
    n = _count()
    s = F.STATUS
    if s["error"]:
        return "warn", f"feed says {s['error']}; {n:,} matches stored"
    if s["last_live"] and time.time() - s["last_live"] > 600:
        return "warn", f"live scores quiet for {int((time.time() - s['last_live']) / 60)} min; {n:,} matches stored"
    more = f", history back to {_nav['since']}" + (", still loading" if _nav["filling"] else "") if _nav["since"] else ""
    return "ok", f"{n:,} matches stored, {len(F.LIVE)} live of {(s.get('inplay') or (0,))[0]} in the feed{more}"


@router.get("/api/tt/accuracy")
def accuracy():
    """How the predictions did on matches they had not seen. Totals only."""
    import tt_model as T
    c = T._S["check"]
    return JSONResponse({"ready": T.ready(), "matches": T._S["count"], "fitted_at": int(T._S["at"]), "took_s": T._S.get("took"),
                         "past_lines": F.STATUS.get("odds_back", 0), "error": T._S["error"], "record": T.record(), "check": c}, headers=_NO)


@router.get("/api/tt/private")
def private(request: Request, authorization: str | None = Header(None)):
    """Admin: how the model test is going."""
    import paywall
    if not paywall._admin(request, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    import tt_model
    return JSONResponse(tt_model.report(), headers=_NO)
