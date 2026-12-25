"""tt_model.py — private table tennis model test.

Ratings come from every stored final in time order; the match price, set scores
and total points all follow from one number, the chance of winning a point.
Before each match with a line it writes down what it thinks (tt_reads) and
grades it afterwards. This is a trial: nothing here is shown to visitors, posted
as a play, or counted in the site's record. Read it at /api/tt/private (admin).
"""
from __future__ import annotations

import math
import threading
import time

BASE_R = 1500.0
MIN_N = 30                 # matches each player needs before a read can lean
EDGE = 0.05                # expected value needed to count as a lean
MIN_HISTORY = 4000
WINDOW_DAYS = 400          # how much history the ratings are built from

_lock = threading.Lock()
_S = {"v": -1, "at": 0.0, "r": {}, "n": {}, "pts": {}, "lg_pts": {}, "wf": None, "count": 0}
_dist_cache: dict = {}


# ------------------------------------------------------------ point -> match
def _set_dist(p):
    """{(points, A won)} for one set at point-win chance p."""
    q = 1 - p
    out = {}
    for k in range(10):
        c = math.comb(10 + k, k)
        out[(11 + k, 1)] = c * p ** 11 * q ** k
        out[(11 + k, 0)] = c * q ** 11 * p ** k
    d = math.comb(20, 10) * (p * q) ** 10
    for j in range(1, 12):                  # 12-10, 13-11 ...
        out[(20 + 2 * j, 1)] = d * p * p
        out[(20 + 2 * j, 0)] = d * q * q
        d *= 2 * p * q
    t = sum(out.values())
    return {k: v / t for k, v in out.items()}


def _match(p):
    """(P(A wins), total-points distribution as {points: prob}) best of 5."""
    key = round(p, 4)
    if key in _dist_cache:
        return _dist_cache[key]
    sd = _set_dist(key)
    state = {(0, 0): {0: 1.0}}
    win, tot = 0.0, {}
    for _ in range(5):
        nxt = {}
        for (a, b), dist in state.items():
            for (pts, w), pr in sd.items():
                na, nb = a + w, b + 1 - w
                if na == 3 or nb == 3:
                    for t, x in dist.items():
                        tot[t + pts] = tot.get(t + pts, 0.0) + x * pr
                        if na == 3:
                            win += x * pr
                else:
                    d = nxt.setdefault((na, nb), {})
                    for t, x in dist.items():
                        d[t + pts] = d.get(t + pts, 0.0) + x * pr
        state = nxt
    if len(_dist_cache) > 4000:
        _dist_cache.clear()
    _dist_cache[key] = (win, tot)
    return _dist_cache[key]


def _win_only(p):
    s = sum(v for (_, w), v in _set_dist(p).items() if w)
    q = 1 - s
    return s ** 3 * (1 + 3 * q + 6 * q * q)


def point_p(pm):
    """Point-win chance that gives match-win chance pm."""
    pm = min(0.985, max(0.015, pm))
    lo, hi = 0.35, 0.65
    for _ in range(30):
        mid = (lo + hi) / 2
        if _win_only(mid) < pm:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# ------------------------------------------------------------------ ratings
def _exp(ra, rb):
    return 1 / (1 + 10 ** ((rb - ra) / 400))


def _build():
    from db import SessionLocal
    from models import TTMatch as M
    # The last WINDOW_DAYS only, read in chunks: three years are stored for
    # head-to-heads, and rating off all of it would cost memory for nothing.
    db = SessionLocal()
    keep = (M.st == 3, M.sc != "", M.ts > time.time() - WINDOW_DAYS * 86400)
    try:
        total = db.query(M.id).filter(*keep).count()
        _rate(total, db.query(M.a, M.b, M.lg, M.sa, M.sb, M.sc).filter(*keep).order_by(M.ts, M.id).yield_per(5000))
    finally:
        db.close()


def _rate(total, rows):
    r, n, pts, lgp = {}, {}, {}, {}
    ll = br = hit = 0.0
    k_n = 0
    start_eval, seen = int(total * 0.6), 0
    for i, (a, b, lg, sa, sb, sc) in enumerate(rows):
        seen = i + 1
        ra, rb = r.get(a, BASE_R), r.get(b, BASE_R)
        na, nb = n.get(a, 0), n.get(b, 0)
        p = _exp(ra, rb)
        w = 1 if sa > sb else 0
        if i >= start_eval and na >= MIN_N and nb >= MIN_N:
            q = min(0.99, max(0.01, p))
            ll -= math.log(q if w else 1 - q)
            br += (p - w) ** 2
            hit += 1 if (p >= 0.5) == bool(w) else 0
            k_n += 1
        m = {3: 1.25, 2: 1.0, 1: 0.8}.get(abs(sa - sb), 1.0)
        r[a] = ra + (40 if na < 20 else 20) * m * (w - p)
        r[b] = rb - (40 if nb < 20 else 20) * m * (w - p)
        n[a], n[b] = na + 1, nb + 1
        t = sum(int(x) + int(y) for x, y in (s.split("-") for s in sc.split()))
        for pl in (a, b):
            c = pts.setdefault(pl, [0, 0.0])
            c[0] = min(c[0] + 1, 60)
            c[1] += (t - c[1]) / c[0]
        c = lgp.setdefault(lg, [0, 0.0])
        c[0] += 1
        c[1] += (t - c[1]) / c[0]
    wf = {"n": k_n, "log_loss": round(ll / k_n, 4), "brier": round(br / k_n, 4),
          "favorite_won": round(hit / k_n, 4), "coin_flip_log_loss": 0.6931} if k_n else None
    _S.update(r=r, n=n, pts=pts, lg_pts=lgp, wf=wf, count=seen, at=time.time())


def ready():
    import tt_feed
    v = tt_feed.finals_version()
    if _S["at"] and (_S["v"] == v or time.time() - _S["at"] < 900):
        return _S["count"] >= MIN_HISTORY
    with _lock:
        if not _S["at"] or (_S["v"] != v and time.time() - _S["at"] >= 900):
            _build()
            _S["v"] = v
    return _S["count"] >= MIN_HISTORY


def predict(a, b, lg):
    pm = _exp(_S["r"].get(a, BASE_R), _S["r"].get(b, BASE_R))
    win, tot = _match(point_p(pm))
    base = (_S["lg_pts"].get(lg) or [0, 0.0])[1]
    sh = 0.0
    for pl in (a, b):
        c = _S["pts"].get(pl)
        if c and base:
            sh += 0.5 * (c[1] - base) * c[0] / (c[0] + 40)
    exp = sum(t * p for t, p in tot.items()) + sh
    return pm, exp, tot, sh


def _over(tot, sh, line):
    o = sum(p for t, p in tot.items() if t + sh > line)
    return min(0.99, max(0.01, o))


def log_reads(ids):
    if not ready():
        return 0
    from db import SessionLocal
    from models import TTMatch as M, TTRead as R
    k = 0
    with SessionLocal() as db:
        have = {x[0] for x in db.query(R.match_id).filter(R.match_id.in_(ids)).all()}
        for m in db.query(M).filter(M.id.in_([i for i in ids if i not in have])).all():
            if m.st != 0 or m.ts <= time.time() or not (m.ml_a or m.tot):
                continue
            na, nb = _S["n"].get(m.a, 0), _S["n"].get(m.b, 0)
            pm, exp, tot, sh = predict(m.a, m.b, m.lg)
            rd = R(match_id=m.id, ts=m.ts, lg=m.lg, made_at=int(time.time()), n_a=na, n_b=nb,
                   p_a=round(pm, 4), exp_tot=round(exp, 1), graded=0)
            enough = min(na, nb) >= MIN_N
            if m.ml_a and m.ml_b:
                ia, ib = 1 / m.ml_a, 1 / m.ml_b
                rd.mkt_a = round(ia / (ia + ib), 4)
                for side, p, pr in (("a", pm, m.ml_a), ("b", 1 - pm, m.ml_b)):
                    if enough and p * pr - 1 >= EDGE:
                        rd.ml_side, rd.ml_price = side, pr
            if m.tot and m.tot_o and m.tot_u:
                po = _over(tot, sh, m.tot)
                rd.tot, rd.p_over = m.tot, round(po, 4)
                for side, p, pr in (("over", po, m.tot_o), ("under", 1 - po, m.tot_u)):
                    if enough and p * pr - 1 >= EDGE:
                        rd.tot_side, rd.tot_price = side, pr
            db.add(rd)
            k += 1
        db.commit()
    return k


def grade(ids=None):
    from db import SessionLocal
    from models import TTMatch as M, TTRead as R
    k = 0
    with SessionLocal() as db:
        q = db.query(R, M).join(M, M.id == R.match_id).filter(R.graded == 0, M.st >= 3)
        if ids:
            q = q.filter(R.match_id.in_(list(ids)[:900]))
        for r, m in q.limit(1000).all():
            if m.st != 3 or not m.sc:
                r.graded = 2 if m.st != 3 else 0          # void: retired, walked over, called off
                continue
            r.win_a = 1 if m.sa > m.sb else 0
            r.pts = sum(int(x) + int(y) for x, y in (s.split("-") for s in m.sc.split()))
            if r.ml_side:
                r.ml_u = round(r.ml_price - 1, 3) if (r.ml_side == "a") == bool(r.win_a) else -1.0
            if r.tot_side:
                r.tot_u = 0.0 if r.pts == r.tot else (
                    round(r.tot_price - 1, 3) if (r.pts > r.tot) == (r.tot_side == "over") else -1.0)
            r.graded = 1
            k += 1
        db.commit()
    return k


def report():
    from db import SessionLocal
    from models import TTRead as R
    grade()
    ready()
    with SessionLocal() as db:
        rows = db.query(R).filter(R.graded == 1).order_by(R.ts).all()
        waiting = db.query(R).filter(R.graded == 0).count()

    def rec(us):
        w, l = sum(1 for u in us if u > 0), sum(1 for u in us if u < 0)
        return {"w": w, "l": l, "push": len(us) - w - l, "units": round(sum(us), 2),
                "roi_pct": round(100 * sum(us) / len(us), 1) if us else None}
    both = [r for r in rows if r.mkt_a is not None]

    def brier(f):
        return round(sum((f(r) - r.win_a) ** 2 for r in both) / len(both), 4) if both else None
    tots = [r for r in rows if r.tot]
    return {"note": "Private trial. Not shown to visitors and not in the site's record.",
            "history_check": _S["wf"], "matches_rated": _S["count"], "reads_graded": len(rows), "reads_waiting": waiting,
            "winner": {"leans": rec([r.ml_u for r in rows if r.ml_u is not None]),
                       "brier_model": brier(lambda r: r.p_a), "brier_market": brier(lambda r: r.mkt_a)},
            "total_points": {"leans": rec([r.tot_u for r in rows if r.tot_u is not None]),
                             "avg_miss_model": round(sum(abs(r.pts - r.exp_tot) for r in tots) / len(tots), 2) if tots else None,
                             "avg_miss_line": round(sum(abs(r.pts - r.tot) for r in tots) / len(tots), 2) if tots else None}}
