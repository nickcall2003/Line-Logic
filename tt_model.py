"""tt_model.py — table tennis predictions: winner, total points, sets, spread.

One pass over every stored final, in time order, keeps a handful of running
numbers per player (three ratings, how long and how close their matches run,
how today is going, how the pair has gone). Those numbers, as they stood BEFORE
each match, are what the weights are fitted on, so every accuracy figure this
file reports comes from matches the numbers had not seen.

Weights are refitted once a day; new finals update the running numbers as they
arrive. check() is the honesty test: the newest matches, scored with weights
fitted only on older ones, and against the closing line where one is stored.
"""
from __future__ import annotations

import math
import threading
import time
from array import array

import numpy as np

BASE_R = 1500.0
LN = math.log(10) / 400
MIN_N = 20                 # stored matches each player needs before we predict
MIN_HISTORY = 4000
EDGE = 0.05                # expected value the private log needs to count a lean
FIT_ROWS = 250_000         # newest matches the weights are fitted on
HOLD_DAYS = 45             # newest stretch, kept out of the fit for check()
TOT_LINES = [x + 0.5 for x in range(60, 95)]
PTS_LINES = [x + 0.5 for x in range(0, 16)]

_lock = threading.Lock()
_S = {"at": 0.0, "P": {}, "H": {}, "L": {}, "W": None, "W0": None, "seen": set(), "last": 0, "count": 0, "check": None,
      "hold": None, "building": False, "error": None}


# ------------------------------------------------------------- running numbers
def _new():
    # 0 n, 1 slow rating, 2 fast rating, 3 point rating, 4 total dev, 5 sets dev,
    # 6 points-per-set dev, 7 today's day number, 8 today's surprise, 9 matches today
    return [0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0]


def _sig(x):
    return 1 / (1 + math.exp(-x)) if x > -40 else 0.0


def _feat(pa, pb, h, lgm, ts, flip):
    """Everything known before the match, from A's side."""
    x1, x2, x3 = pa[1] - pb[1], pa[2] - pb[2], pa[3] - pb[3]
    d = ts // 86400
    ta = pa[8] / (pa[9] + 3) if pa[7] == d else 0.0
    tb = pb[8] / (pb[9] + 3) if pb[7] == d else 0.0
    if h:
        hw = h[1] / (h[0] + 8)
        hw = -hw if flip else hw
        ht = h[2] / (h[0] + 8)
    else:
        hw = ht = 0.0
    sa, sb = pa[0] / (pa[0] + 25), pb[0] / (pb[0] + 25)
    return (x1, x2, x3, hw, ta - tb, abs(x1), x1 * x1,
            pa[4] * sa + pb[4] * sb, pa[5] * sa + pb[5] * sb, pa[6] * sa + pb[6] * sb, ht, lgm)


def _step(pa, pb, H, key, flip, lg, ts, w, sa, sb, tot, share):
    """Fold one result in."""
    x1 = pa[1] - pb[1]
    p = _sig(x1)
    r = w - p
    m = {3: 1.2, 2: 1.0, 1: 0.8}.get(abs(sa - sb), 1.0)
    pa[1] += (0.20 if pa[0] < 20 else 0.085) * m * r
    pb[1] -= (0.20 if pb[0] < 20 else 0.085) * m * r
    r2 = w - _sig(pa[2] - pb[2])
    pa[2] += 0.28 * m * r2
    pb[2] -= 0.28 * m * r2
    r3 = share - _sig(pa[3] - pb[3])
    pa[3] += (0.5 if pa[0] < 20 else 0.16) * r3
    pb[3] -= (0.5 if pb[0] < 20 else 0.16) * r3
    L = lg
    n = sa + sb
    pps = tot / n
    x2 = min(4.0, x1 * x1)
    dt, ds, dp = tot - (L[1] - 2.0 * x2), n - (L[2] - 0.1 * x2), pps - L[3]
    for q in (pa, pb):
        k = max(0.02, 1 / (q[0] + 1))
        q[4] += k * (dt - q[4])
        q[5] += k * (ds - q[5])
        q[6] += k * (dp - q[6])
        q[0] += 1
    L[0] += 1
    k = max(0.0005, 1 / L[0])
    L[1] += k * (tot + 2.0 * x2 - L[1])
    L[2] += k * (n + 0.1 * x2 - L[2])
    L[3] += k * (pps - L[3])
    d = ts // 86400
    for q, s in ((pa, r), (pb, -r)):
        if q[7] != d:
            q[7], q[8], q[9] = d, 0.0, 0
        q[8] += s
        q[9] += 1
    h = H.get(key)
    if h is None:
        h = H[key] = [0, 0.0, 0.0]
    h[0] += 1
    h[1] += -r if flip else r
    h[2] += dt


def _parse(sc):
    x = y = 0
    for s in sc.split():
        i, j = s.split("-")
        x += int(i)
        y += int(j)
    return x, y


def _league(L, lg):
    v = L.get(lg)
    if v is None:
        v = L[lg] = [0, 74.0, 3.9, 18.8]
    return v


# ------------------------------------------------------------------- fitting
def _fit(X, y, ridge=2.0, it=25):
    """Logistic weights by Newton steps on scaled columns."""
    s = np.sqrt((X * X).mean(0)) + 1e-9
    Z = X / s
    w = np.zeros(Z.shape[1])
    R = np.eye(Z.shape[1]) * ridge
    for _ in range(it):
        p = 1 / (1 + np.exp(-np.clip(Z @ w, -30, 30)))
        g = Z.T @ (y - p) - R @ w
        Hs = (Z * (p * (1 - p))[:, None]).T @ Z + R
        d = np.linalg.solve(Hs, g)
        w += d
        if np.abs(d).max() < 1e-6:
            break
    return w / s


def _pr(X, w):
    return 1 / (1 + np.exp(-np.clip(X @ w, -30, 30)))


def _Xw(F):
    """Winner: only differences, so swapping the players flips the answer."""
    x1, x2, x3 = F[:, 0], F[:, 1], F[:, 2]
    return np.column_stack([x1, x2, x3, F[:, 3], F[:, 4], x1 ** 3 / 10, x3 * np.abs(x3)])


def _Xt(F, z):
    """Length: how lopsided it is, and how these two usually play."""
    a = np.abs(z)
    return np.column_stack([np.ones(len(F)), a, a * a, F[:, 7], F[:, 8], F[:, 9], F[:, 10], F[:, 11] - 74.0])


def _Xm(F, z):
    """Margin from A's side: strength first, then how long these two go."""
    a = np.abs(z)
    return np.column_stack([np.ones(len(F)), z, a, z * a, F[:, 8], F[:, 9]])


def _logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def _weights(F, Y):
    """Y columns: win, total, sets, set margin, points margin."""
    W = {"win": _fit(_Xw(F), Y[:, 0])}
    z = _Xw(F) @ W["win"]
    Xt = _Xt(F, z)
    W["tot"] = {L: _fit(Xt, (Y[:, 1] > L).astype(float)) for L in TOT_LINES}
    W["sets"] = {L: _fit(Xt, (Y[:, 2] > L).astype(float)) for L in (3.5, 4.5)}
    # both sides of every match, so A and B get the same treatment
    F2 = np.vstack([F, F])
    Xm = _Xm(F2, np.concatenate([z, -z]))
    sm, pm = np.concatenate([Y[:, 3], -Y[:, 3]]), np.concatenate([Y[:, 4], -Y[:, 4]])
    W["sm"] = {L: _fit(Xm, (sm > L).astype(float)) for L in (1.5, 2.5)}
    W["pm"] = {L: _fit(Xm, (pm > L).astype(float)) for L in PTS_LINES}
    W["avg"] = np.linalg.lstsq(Xt, Y[:, 1], rcond=None)[0]
    W["pavg"] = np.linalg.lstsq(np.column_stack([z, z * np.abs(z)]), Y[:, 4], rcond=None)[0]
    return W


# --------------------------------------------------------------------- build
def _rows(db, since=None):
    from models import TTMatch as M
    q = db.query(M.id, M.ts, M.lg, M.a, M.b, M.sa, M.sb, M.sc).filter(M.st == 3, M.sc != "")
    if since:
        q = q.filter(M.ts > since)
    return q.order_by(M.ts, M.id)


def _build():
    from db import SessionLocal
    t0 = time.time()
    P, H, L, seen = {}, {}, {}, set()
    ids, tss, Fs, Ys = array('q'), array('q'), array('f'), array('f')
    k = last = 0
    db = SessionLocal()
    try:
        for mid, ts, lg, a, b, sa, sb, sc in _rows(db).yield_per(4000):
            pa = P.get(a) or P.setdefault(a, _new())
            pb = P.get(b) or P.setdefault(b, _new())
            lv = _league(L, lg)
            flip = a > b
            key = (b, a) if flip else (a, b)
            x, y = _parse(sc)
            if pa[0] >= MIN_N and pb[0] >= MIN_N and k > 5000:
                Fs.extend(_feat(pa, pb, H.get(key), lv[1], ts, flip))
                Ys.extend((1 if sa > sb else 0, x + y, sa + sb, sa - sb, x - y))
                ids.append(mid)
                tss.append(ts)
            _step(pa, pb, H, key, flip, lv, ts, 1 if sa > sb else 0, sa, sb, x + y, x / max(1, x + y))
            k += 1
            last = ts
            if ts > time.time() - 3 * 86400:
                seen.add(mid)
            if k % 400 == 0:
                time.sleep(0.004)              # the site shares this processor
    finally:
        db.close()
    if len(ids) < 3000:
        _S.update(P=P, H=H, L=L, seen=seen, last=last, count=k, at=time.time())
        return
    F, Y = np.frombuffer(Fs, dtype=np.float32).reshape(len(ids), -1), np.frombuffer(Ys, dtype=np.float32).reshape(len(ids), -1)
    tss, ids = np.frombuffer(tss, dtype=np.int64), np.frombuffer(ids, dtype=np.int64)
    cut = tss[-1] - HOLD_DAYS * 86400
    old = tss < cut
    if old.sum() < 2000:
        old = np.arange(len(tss)) < len(tss) * 0.8
    f8 = lambda x: x.astype(np.float64)
    W0 = _weights(f8(F[old][-FIT_ROWS:]), f8(Y[old][-FIT_ROWS:]))
    W = _weights(f8(F[-FIT_ROWS:]), f8(Y[-FIT_ROWS:]))
    new = ~old
    hold = {"id": ids[new].copy(), "ts": tss[new].copy(), "F": f8(F[new]), "Y": f8(Y[new])}
    _S.update(P=P, H=H, L=L, W=W, W0=W0, seen=seen, last=last, count=k, hold=hold, at=time.time(), took=round(time.time() - t0, 1),
              fit_on=int(min(old.sum(), FIT_ROWS)))
    _S["check"] = _check()
    print(f"[tt] model fitted on {k:,} matches in {_S['took']}s")


def _catch_up():
    """Fold in finals that arrived since the last pass."""
    from db import SessionLocal
    with SessionLocal() as db:
        rows = _rows(db, _S["last"] - 86400).all()
    k = 0
    for mid, ts, lg, a, b, sa, sb, sc in rows:
        if mid in _S["seen"]:
            continue
        P, H = _S["P"], _S["H"]
        pa = P.get(a) or P.setdefault(a, _new())
        pb = P.get(b) or P.setdefault(b, _new())
        flip = a > b
        x, y = _parse(sc)
        _step(pa, pb, H, (b, a) if flip else (a, b), flip, _league(_S["L"], lg), ts, 1 if sa > sb else 0, sa, sb, x + y, x / max(1, x + y))
        _S["seen"].add(mid)
        _S["last"] = max(_S["last"], ts)
        _S["count"] += 1
        k += 1
    return k


def run_forever():
    time.sleep(40)
    import tt_feed
    v = -1
    while True:
        try:
            if not _S["at"] or time.time() - _S["at"] > 86400 or (not _S["W"] and time.time() - _S["at"] > 600):
                with _lock:
                    _build()
            elif tt_feed.finals_version() != v:
                v = tt_feed.finals_version()
                with _lock:
                    _catch_up()
            if _S["hold"] is not None and time.time() - (_S.get("check_at") or 0) > 1800:
                _S["check"] = _check()
            _S["error"] = None
        except Exception as e:
            _S["error"] = f"{type(e).__name__}: {e}"[:200]
            print(f"[tt] model: {_S['error']}")
            time.sleep(120)
        time.sleep(20)


def ready():
    return _S["W"] is not None


# ------------------------------------------------------------------- predict
def _near(d, line):
    ks = list(d)
    return min(ks, key=lambda k: abs(k - line))


def predict(a, b, lg, ts=None, W=None):
    """Everything we say about one match, or None when a player is too new."""
    if not ready():
        return None
    pa, pb = _S["P"].get(a), _S["P"].get(b)
    if not pa or not pb or min(pa[0], pb[0]) < MIN_N:
        return None
    flip = a > b
    F = np.array([_feat(pa, pb, _S["H"].get((b, a) if flip else (a, b)), _league(_S["L"], lg)[1], int(ts or time.time()), flip)], dtype=float)
    return _say(F, W or _S["W"], pa[0], pb[0])


def _say(F, W, na=0, nb=0):
    z = _Xw(F) @ W["win"]
    Xt = _Xt(F, z)
    Ma, Mb = _Xm(F, z), _Xm(F, -z)
    p5 = float(_pr(Xt, W["sets"][4.5])[0])
    p45 = float(_pr(Xt, W["sets"][3.5])[0])
    return {"p": float(1 / (1 + math.exp(-z[0]))), "tot": float((Xt @ W["avg"])[0]),
            "over": {L: float(_pr(Xt, w)[0]) for L, w in W["tot"].items()},
            "s35": p45, "s45": min(p5, p45),
            "a15": float(_pr(Ma, W["sm"][1.5])[0]), "b15": float(_pr(Mb, W["sm"][1.5])[0]),
            "a25": float(_pr(Ma, W["sm"][2.5])[0]), "b25": float(_pr(Mb, W["sm"][2.5])[0]),
            "apm": {L: float(_pr(Ma, w)[0]) for L, w in W["pm"].items()}, "bpm": {L: float(_pr(Mb, w)[0]) for L, w in W["pm"].items()},
            "pm": float((np.column_stack([z, z * np.abs(z)]) @ W["pavg"])[0]), "n": [na, nb]}


# --------------------------------------------------------------- honesty test
def _bins(p, y, edges):
    out = []
    for lo, hi in zip(edges, edges[1:]):
        k = (p >= lo) & (p < hi)
        if k.sum():
            out.append([round(float(p[k].mean()), 3), round(float(y[k].mean()), 3), int(k.sum())])
    return out


def _score(p, y):
    q = np.clip(p, 1e-6, 1 - 1e-6)
    side, hit = np.maximum(p, 1 - p), (p >= 0.5) == (y > 0.5)
    return {"n": int(len(p)), "right": round(float(hit.mean()), 4), "brier": round(float(((p - y) ** 2).mean()), 4),
            "log_loss": round(float(-(y * np.log(q) + (1 - y) * np.log(1 - q)).mean()), 4),
            "base": round(float(max(y.mean(), 1 - y.mean())), 4),
            "said_vs_hit": _bins(side, hit.astype(float), [0.5, 0.53, 0.56, 0.6, 0.65, 0.7, 0.75, 0.8, 0.9, 1.01])}


def _roi(p, price, y, evs=(0.0, 0.03, 0.05, 0.1, 0.15)):
    """Flat one-unit bets wherever the model sees at least this much value."""
    ev = p * price - 1
    out = {}
    for t in evs:
        k = ev >= t
        if k.sum():
            u = np.where(y[k] > 0.5, price[k] - 1, -1.0)
            out[f"{int(t * 100)}%"] = {"bets": int(k.sum()), "won": round(float((y[k] > 0.5).mean()), 3), "units": round(float(u.sum()), 1),
                                       "roi": round(100 * float(u.mean()), 1)}
    return out


def _check():
    """The held-out stretch, scored with weights that never saw it."""
    h, W = _S["hold"], _S["W0"]
    _S["check_at"] = time.time()
    F, Y = h["F"], h["Y"]
    z = _Xw(F) @ W["win"]
    p = 1 / (1 + np.exp(-z))
    Xt = _Xt(F, z)
    out = {"matches": int(len(p)), "days": HOLD_DAYS, "fit_on": _S.get("fit_on"), "winner": _score(p, Y[:, 0]),
           "slow_only": _score(1 / (1 + np.exp(-F[:, 0])), Y[:, 0]),
           "avg_total": round(float(Y[:, 1].mean()), 2), "avg_miss": round(float(np.abs(Xt @ W["avg"] - Y[:, 1]).mean()), 2),
           "avg_miss_flat": round(float(np.abs(Y[:, 1] - Y[:, 1].mean()).mean()), 2),
           "over": {str(L): _score(_pr(Xt, W["tot"][L]), (Y[:, 1] > L).astype(float)) for L in (70.5, 74.5, 76.5)},
           "sets35": _score(_pr(Xt, W["sets"][3.5]), (Y[:, 2] > 3.5).astype(float)),
           "sets45": _score(_pr(Xt, W["sets"][4.5]), (Y[:, 2] > 4.5).astype(float)),
           "minus15": _score(_pr(_Xm(F, z), W["sm"][1.5]), (Y[:, 3] > 1.5).astype(float)),
           "len": {str(k): round(float((Y[:, 2] == k).mean()), 3) for k in (3, 4, 5)},
           "weights": [round(float(x), 3) for x in W["win"]]}
    try:
        out["line"] = _vs_line(h, W, p, Xt)
    except Exception as e:
        out["line"] = {"error": f"{type(e).__name__}: {e}"[:160]}
    return out


def _vs_line(h, W, p, Xt):
    from db import SessionLocal
    from models import TTMatch as M
    where = {int(i): k for k, i in enumerate(h["id"])}
    ml, to, hc = [], [], []
    with SessionLocal() as db:
        for m in db.query(M.id, M.ml_a, M.ml_b, M.tot, M.tot_o, M.tot_u, M.hcp, M.hcp_a, M.hcp_b).filter(
                M.ts >= int(h["ts"][0]), M.st == 3, M.sc != "", M.odds_at.isnot(None)).yield_per(4000):
            k = where.get(m.id)
            if k is None:
                continue
            if m.ml_a and m.ml_b:
                ml.append((k, m.ml_a, m.ml_b))
            if m.tot and m.tot_o and m.tot_u and m.tot % 1 == 0.5 and TOT_LINES[0] <= m.tot <= TOT_LINES[-1]:
                to.append((k, m.tot, m.tot_o, m.tot_u))
            if m.hcp is not None and m.hcp_a and m.hcp_b:
                hc.append((k, m.hcp, m.hcp_a, m.hcp_b))
    out = {"winner": len(ml), "total": len(to), "spread": len(hc)}
    Y = h["Y"]
    if len(ml) > 50:
        A = np.array(ml)
        k, oa, ob = A[:, 0].astype(int), A[:, 1], A[:, 2]
        mk, y, pp = (1 / oa) / (1 / oa + 1 / ob), Y[k, 0], p[k]
        X = np.column_stack([_logit(mk), _logit(pp)])
        w = _fit(X, y)
        out["ml"] = {"model": _score(pp, y), "book": _score(mk, y), "blend_weights_book_model": [round(float(v), 2) for v in w],
                     "hold_pct": round(100 * float((1 / oa + 1 / ob - 1).mean()), 1),
                     "roi": _roi(np.concatenate([pp, 1 - pp]), np.concatenate([oa, ob]), np.concatenate([y, 1 - y]))}
    if len(to) > 50:
        A = np.array(to)
        k, L, oo, ou = A[:, 0].astype(int), A[:, 1], A[:, 2], A[:, 3]
        P = np.column_stack([_pr(Xt[k], W["tot"][x]) for x in TOT_LINES])
        pp = P[np.arange(len(k)), (L - TOT_LINES[0]).astype(int)]
        y, mk = (Y[k, 1] > L).astype(float), (1 / oo) / (1 / oo + 1 / ou)
        w = _fit(np.column_stack([np.ones(len(k)), _logit(mk), _logit(pp)]), y)
        out["tot"] = {"model": _score(pp, y), "book": _score(mk, y), "blend_weights_1_book_model": [round(float(v), 2) for v in w],
                      "avg_line": round(float(L.mean()), 2), "avg_actual": round(float(Y[k, 1].mean()), 2), "over_rate": round(float(y.mean()), 3),
                      "book_miss": round(float(np.abs(L - Y[k, 1]).mean()), 2), "model_miss": round(float(np.abs(Xt[k] @ W["avg"] - Y[k, 1]).mean()), 2),
                      "roi": _roi(np.concatenate([pp, 1 - pp]), np.concatenate([oo, ou]), np.concatenate([y, 1 - y]))}
    if len(hc) > 50:
        A = np.array(hc)
        k, L, oa, ob = A[:, 0].astype(int), A[:, 1], A[:, 2], A[:, 3]
        mk = (1 / oa) / (1 / oa + 1 / ob)
        vals, cnt = np.unique(L, return_counts=True)
        out["hcp"] = {"values": {str(v): int(c) for v, c in zip(vals, cnt)}, "book_a_covers": round(float(mk.mean()), 3),
                      "if_sets": round(float((Y[k, 3] + L > 0).mean()), 3), "if_points": round(float((Y[k, 4] + L > 0).mean()), 3),
                      "brier_if_sets": round(float(((mk - (Y[k, 3] + L > 0)) ** 2).mean()), 4),
                      "brier_if_points": round(float(((mk - (Y[k, 4] + L > 0)) ** 2).mean()), 4),
                      "plus15_price_book": round(float(mk[L == 1.5].mean()), 3) if (L == 1.5).any() else None,
                      "plus15_if_sets": round(float((Y[k, 3] + L > 0)[L == 1.5].mean()), 3) if (L == 1.5).any() else None,
                      "plus15_if_points": round(float((Y[k, 4] + L > 0)[L == 1.5].mean()), 3) if (L == 1.5).any() else None}
    return out


# -------------------------------------------------------------- private log
def _over(pr, line):
    if line in pr["over"]:
        return pr["over"][line]
    lo, hi = math.floor(line) - 0.5, math.floor(line) + 0.5
    a, b = pr["over"].get(lo), pr["over"].get(hi)
    return (a + b) / 2 if a is not None and b is not None else pr["over"][_near(pr["over"], line)]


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
            say = predict(m.a, m.b, m.lg, m.ts)
            if not say:
                continue
            (na, nb), pm, exp = say["n"], say["p"], say["tot"]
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
                po = _over(say, m.tot)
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
            "history_check": _S["check"], "matches_rated": _S["count"], "reads_graded": len(rows), "reads_waiting": waiting,
            "winner": {"leans": rec([r.ml_u for r in rows if r.ml_u is not None]),
                       "brier_model": brier(lambda r: r.p_a), "brier_market": brier(lambda r: r.mkt_a)},
            "total_points": {"leans": rec([r.tot_u for r in rows if r.tot_u is not None]),
                             "avg_miss_model": round(sum(abs(r.pts - r.exp_tot) for r in tots) / len(tots), 2) if tots else None,
                             "avg_miss_line": round(sum(abs(r.pts - r.tot) for r in tots) / len(tots), 2) if tots else None}}
