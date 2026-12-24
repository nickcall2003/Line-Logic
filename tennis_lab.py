"""
tennis_lab.py — the Match Lab: head-to-head and both players' recent matches.

Reads tennis_matches.json (tennis_history.py: Sackmann archive + ESPN results
since June 2026) and serves, for one board match, every meeting between the two
players and each player's matches over the last 18 months, each seen from that
player's side. The page does the arithmetic (sets, first-set conversion,
tiebreaks, total-games and game-spread hit rates at any line, form, trend), so
the sliders and filters are instant and the numbers are counted from the same
rows the reader can scroll through.

Free: the head-to-head record, the last 3 meetings and each player's last 5.
Pro: every meeting and each player's full match list (what the Sets, Games and
Trend labs are counted from).
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import time

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

import tennis_history as H

router = APIRouter()

_LOCK = threading.Lock()
_S = {"path": None, "mtime": 0.0, "data": None, "by": {}, "init": {}, "sur": {}, "loaded_at": 0.0}
WINDOW_DAYS = 540
MAX_MATCHES = 90
FREE_FORM = 5
FREE_H2H = 3


def _date(d):
    return dt.date(d // 10000, (d // 100) % 100, d % 100)


def _ensure():
    """Load (or reload when the file changed) and index by player."""
    try:
        import freshest
        path = freshest.pick("tennis_matches.json")
    except Exception:
        path = "tennis_matches.json"
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    if _S["data"] is not None and _S["path"] == path and _S["mtime"] == mt:
        return _S
    with _LOCK:
        if _S["data"] is not None and _S["path"] == path and _S["mtime"] == mt:
            return _S
        data = H.load(path)
        names = data.get("players") or []
        rows = data.get("rows") or []
        by, init, sur = {}, {}, {}
        for i, r in enumerate(rows):
            for pi in (r[7], r[8]):
                by.setdefault(pi, []).append(i)
        for pi, nm in enumerate(names):
            k = H.norm(nm)
            parts = k.split()
            if len(parts) >= 2:
                init.setdefault(parts[0][0] + " " + " ".join(parts[1:]), []).append(pi)
                sur.setdefault(parts[-1], []).append(pi)
        for v in by.values():
            v.sort(key=lambda i: rows[i][0], reverse=True)
        counts = {0: {}, 1: {}, None: {}}
        for r in rows:
            for pi in (r[7], r[8]):
                nm = names[pi]
                for key in (r[1], None):
                    counts[key][nm] = counts[key].get(nm, 0) + 1
        nidx = {k: H.build_name_index(v) for k, v in counts.items()}
        _S.update(path=path, mtime=mt, data=data, by=by, init=init, sur=sur, nidx=nidx,
                  norm={H.norm(n): i for i, n in enumerate(names)}, loaded_at=time.time())
    return _S


def resolve(name, tour=None):
    """Board name -> player index in the history (or None). Exact name first,
    then first initial + surname, then a surname that only one player with a
    match in the last two years carries."""
    S = _ensure()
    if not S or not name:
        return None
    k = H.norm(name)
    # the same spelling rules the history build used to merge ESPN names into
    # the archive's ('Wang Xinyu' -> 'Xin Yu Wang')
    c = H.name_candidates(S["nidx"].get(tour if tour in (0, 1) else None) or S["nidx"][None], name)
    if c:
        i = S["norm"].get(H.norm(c[0]))
        if i is not None:
            return i
    i = S["norm"].get(k)
    if i is not None:
        return i
    parts = k.split()
    if len(parts) >= 2:
        c = S["init"].get(parts[0][0] + " " + " ".join(parts[1:])) or []
        if len(c) == 1:
            return c[0]
    rows = S["data"]["rows"]
    cutoff = int((dt.date.today() - dt.timedelta(days=730)).strftime("%Y%m%d"))
    for key in ([parts[-1]] if parts else []):
        c = [pi for pi in S["sur"].get(key, [])
             if S["by"].get(pi) and rows[S["by"][pi][0]][0] >= cutoff
             and (tour is None or rows[S["by"][pi][0]][1] == tour)]
        if len(c) == 1:
            return c[0]
    return None


def _from_side(score, won):
    """Winner-first score -> the given player's side ('6-4 3-6 7-6(5)')."""
    if won:
        return score
    out = []
    for tok in (score or "").split():
        if "-" in tok and tok[0].isdigit():
            a, _, rest = tok.partition("-")
            b, paren = rest, ""
            if "(" in rest:
                b, paren = rest.split("(", 1)
                paren = "(" + paren
            out.append(f"{b}-{a}{paren}")
        else:
            out.append(tok)
    return " ".join(out)


def _row_for(S, i, pi):
    r = S["data"]["rows"][i]
    names, tourneys = S["data"]["players"], S["data"]["tourneys"]
    won = r[7] == pi
    opp = r[8] if won else r[7]
    _, status = H.parse_score(r[9])
    return {"d": r[0], "srf": r[3], "lvl": r[2], "bo": r[6], "w": 1 if won else 0,
            "sc": _from_side(r[9], won), "opp": names[opp], "or": (r[12] if won else r[11]) or None,
            "t": tourneys[r[4]], "rnd": r[5], "st": status, "min": r[10] or None, "src": r[13]}


def player_matches(pi, limit=MAX_MATCHES, days=WINDOW_DAYS):
    S = _ensure()
    if not S or pi is None:
        return []
    cutoff = int((dt.date.today() - dt.timedelta(days=days)).strftime("%Y%m%d"))
    out = []
    for i in S["by"].get(pi, []):
        r = S["data"]["rows"][i]
        if r[0] < cutoff:
            break
        if H.parse_score(r[9])[1] in ("wo", "bad"):
            continue
        out.append(_row_for(S, i, pi))
        if len(out) >= limit:
            break
    return out


def h2h(pa, pb):
    """Every meeting, newest first, from A's side."""
    S = _ensure()
    if not S or pa is None or pb is None:
        return []
    mine = set(S["by"].get(pb, []))
    out = []
    for i in S["by"].get(pa, []):
        if i in mine:
            r = S["data"]["rows"][i]
            if H.parse_score(r[9])[1] in ("wo", "bad"):
                continue
            x = _row_for(S, i, pa)
            x.pop("opp", None)
            x.pop("or", None)
            out.append(x)
    return out


def meta():
    S = _ensure()
    if not S:
        return {"available": False}
    d = S["data"]
    return {"available": True, "through": d.get("espn_through") or d.get("sackmann_through"),
            "sackmann_through": d.get("sackmann_through"), "matches": len(d.get("rows") or []),
            "players": len(d.get("players") or []), "generated": d.get("generated")}


def summary(name_a, name_b, tour=None):
    """(h2h_str, form_a, form_b, recent_a, recent_b) in the shape the match
    detail page and the write-up already use, for feeds with no H2H of their own."""
    pa, pb = resolve(name_a, tour), resolve(name_b, tour)
    meet = h2h(pa, pb)
    h2h_str = None
    if meet:
        aw = sum(x["w"] for x in meet)
        bw = len(meet) - aw
        if aw > bw:
            h2h_str = f"{name_a} leads {aw}-{bw}"
        elif bw > aw:
            h2h_str = f"{name_b} leads {bw}-{aw}"
        else:
            h2h_str = f"tied {aw}-{bw}"

    def form(pi):
        ms = player_matches(pi, limit=10)
        if not ms:
            return None, []
        w = sum(m["w"] for m in ms)
        rec = [("W" if m["w"] else "L") + " vs " + (m["opp"].split()[-1] if m["opp"] else "?") for m in ms]
        return f"Won {w} of last {len(ms)}", rec
    fa, ra = form(pa)
    fb, rb = form(pb)
    return h2h_str, fa, fb, ra, rb


def _surface_code(s):
    return {"hard": "H", "clay": "C", "grass": "G", "carpet": "P"}.get(str(s or "").strip().lower(), "")


@router.get("/api/tennis/lab/{match_id}")
def lab(match_id: int, request: Request, authorization: str | None = Header(None)):
    from db import SessionLocal
    from models import Match
    import paywall
    with SessionLocal() as db:
        m = db.get(Match, match_id)
        if not m:
            return JSONResponse({"error": "not found"}, status_code=404)
        name_a, name_b, tier = m.player_a, m.player_b, (m.tier or "").upper()
        surface, best_of = m.surface, m.best_of or 3
    tour = 1 if tier == "WTA" else (0 if tier == "ATP" else None)
    md = meta()
    if not md.get("available"):
        return JSONResponse({"available": False, "note": "Match history is loading."},
                            headers={"Cache-Control": "no-store"})
    pa, pb = resolve(name_a, tour), resolve(name_b, tour)
    meet = h2h(pa, pb)
    ma, mb = player_matches(pa), player_matches(pb)
    v = paywall.viewer(request, authorization)
    pro = bool(v.get("pro")) and not v.get("preview")
    aw = sum(x["w"] for x in meet)
    out = {
        "available": True, "locked": not pro, "meta": md,
        "match": {"a": name_a, "b": name_b, "surface": _surface_code(surface), "bo": best_of},
        "found": {"a": pa is not None, "b": pb is not None},
        "h2h": {"a": aw, "b": len(meet) - aw, "n": len(meet),
                "on_surface": {"a": sum(x["w"] for x in meet if x["srf"] == _surface_code(surface)),
                               "n": sum(1 for x in meet if x["srf"] == _surface_code(surface))},
                "meetings": meet if pro else meet[:FREE_H2H]},
        "a": {"matches": ma if pro else ma[:FREE_FORM], "n": len(ma)},
        "b": {"matches": mb if pro else mb[:FREE_FORM], "n": len(mb)},
    }
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/api/tennis/lab-status")
def lab_status():
    return meta()
