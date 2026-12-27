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
BANDS = [0.5, 0.53, 0.56, 0.6, 0.65, 0.7, 0.75, 0.8, 0.9, 1.01]
FIT_ROWS = 250_000         # newest matches the weights are fitted on
HOLD_DAYS = 45             # newest stretch, kept out of the fit for check()
TOT_LINES = [x + 0.5 for x in range(60, 95)]
PTS_LINES = [x + 0.5 for x in range(0, 16)]

_lock = threading.Lock()
_S = {"at": 0.0, "P": {}, "H": {}, "L": {}, "W": None, "W0": None, "seen": set(), "last": 0, "count": 0, "check": None,
      "hold": None, "bl": None, "error": None}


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
            snap()
            if _S["hold"] is not None and time.time() - (_S.get("check_at") or 0) > 1800:
                _S["check"] = _check()
            _S["error"] = None
        except Exception as e:
            _S["error"] = f"{type(e).__name__}: {e}"[:200]
            print(f"[tt] model: {_S['error']}")
            time.sleep(60)
        time.sleep(20)


def ready():
    return _S["W"] is not None


# ------------------------------------------------------------------- predict
def _near(d, line):
    ks = list(d)
    return min(ks, key=lambda k: abs(k - line))


def predict(a, b, lg, ts=None, ml=None):
    """Everything we say about one match, or None when a player is too new."""
    if not ready():
        return None
    pa, pb = _S["P"].get(a), _S["P"].get(b)
    if not pa or not pb or min(pa[0], pb[0]) < MIN_N:
        return None
    flip = a > b
    F = np.array([_feat(pa, pb, _S["H"].get((b, a) if flip else (a, b)), _league(_S["L"], lg)[1], int(ts or time.time()), flip)], dtype=float)
    W = _S["W"]
    z = _Xw(F) @ W["win"]
    bl = _S.get("bl")
    if ml and ml[0] and ml[1] and bl:                  # the price sharpens how strong each side is
        z = np.array([_logit(_mix(bl["win"], _mk(*ml), float(_sig(z[0]))))])
    return _say(F, W, z, pa[0], pb[0])


def _say(F, W, z, na=0, nb=0):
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
            "said_vs_hit": _bins(side, hit.astype(float), BANDS)}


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
        out["line"] = _vs_line()
    except Exception as e:
        out["line"] = {"error": f"{type(e).__name__}: {e}"[:160]}
    return out


# ------------------------------------------------- the book's price, folded in
# On winners the closing price beats this model on its own; on totals each knows
# something the other doesn't. So when a match has a line, the number we show is
# both together, weighted by how each has done on past lines.
def _lined():
    """Held-out matches that have a stored closing line, oldest first."""
    from db import SessionLocal
    from models import TTMatch as M
    h = _S["hold"]
    where = {int(i): k for k, i in enumerate(h["id"])}
    rows = []
    with SessionLocal() as db:
        for m in db.query(M.id, M.ml_a, M.ml_b, M.tot, M.tot_o, M.tot_u, M.hcp, M.hcp_a, M.hcp_b).filter(
                M.ts >= int(h["ts"][0]), M.st == 3, M.sc != "", M.odds_at.isnot(None), M.ml_a.isnot(None)).yield_per(4000):
            k = where.get(m.id)
            if k is not None and m.ml_b:
                t = m.tot if m.tot and m.tot_o and m.tot_u and m.tot % 1 == 0.5 and TOT_LINES[0] <= m.tot <= TOT_LINES[-1] else None
                c = m.hcp if m.hcp in (-2.5, -1.5, 1.5, 2.5) and m.hcp_a and m.hcp_b else None
                rows.append((k, m.ml_a, m.ml_b, t or np.nan, m.tot_o or np.nan, m.tot_u or np.nan,
                             c if c is not None else np.nan, m.hcp_a or np.nan, m.hcp_b or np.nan))
    rows.sort()
    return np.array(rows, dtype=float).reshape(-1, 9)


def _mk(a, b):
    return (1 / a) / (1 / a + 1 / b)


def _bfit(cols, y):
    """Weights for [constant?, book, model]; a side that only hurts is dropped."""
    X = np.column_stack(cols)
    w = _fit(X, y, ridge=8.0)
    if w[-1] < 0:
        w = np.append(_fit(X[:, :-1], y, ridge=8.0), 0.0)
    return w


def _apply(D, W, bl, upto=None):
    """{market: (P(A / over / A covers), price for, price against, result, rows)}.
    With bl None it fits the weights instead, on the rows given."""
    h = _S["hold"]
    fit = bl is None
    bl = {} if fit else bl
    F, Y = h["F"], h["Y"]
    k = D[:, 0].astype(int)
    lm = _Xw(F[k]) @ W["win"]
    X, y = [_logit(_mk(D[:, 1], D[:, 2])), lm], Y[k, 0]
    if fit:
        bl["win"] = _bfit(X, y)
    z = np.column_stack(X) @ bl["win"]
    out = {"win": (1 / (1 + np.exp(-z)), D[:, 1], D[:, 2], y, np.arange(len(k)))}
    t = np.where(~np.isnan(D[:, 3]))[0]
    if len(t):
        P = np.column_stack([_pr(_Xt(F[k[t]], z[t]), W["tot"][L]) for L in TOT_LINES])
        pp = P[np.arange(len(t)), (D[t, 3] - TOT_LINES[0]).astype(int)]
        X, y = [np.ones(len(t)), _logit(_mk(D[t, 4], D[t, 5])), _logit(pp)], (Y[k[t], 1] > D[t, 3]).astype(float)
        if fit:
            bl["tot"] = _bfit(X, y)
        out["tot"] = (1 / (1 + np.exp(-(np.column_stack(X) @ bl["tot"]))), D[t, 4], D[t, 5], y, t)
    c = np.where(~np.isnan(D[:, 6]))[0]
    if len(c):
        A, B = _Xm(F[k[c]], z[c]), _Xm(F[k[c]], -z[c])
        q = {-1.5: _pr(A, W["sm"][1.5]), -2.5: _pr(A, W["sm"][2.5]), 1.5: 1 - _pr(B, W["sm"][1.5]), 2.5: 1 - _pr(B, W["sm"][2.5])}
        pp = np.select([D[c, 6] == v for v in q], list(q.values()))
        X, y = [_logit(_mk(D[c, 7], D[c, 8])), _logit(pp)], (Y[k[c], 3] + D[c, 6] > 0).astype(float)
        if fit:
            bl["spr"] = _bfit(X, y)
        out["spr"] = (1 / (1 + np.exp(-(np.column_stack(X) @ bl["spr"]))), D[c, 7], D[c, 8], y, c)
    return bl if fit else out


def _vs_line():
    """Fit the blend on the older 60% of lined matches, score it on the rest,
    then refit on everything for live use."""
    D = _lined()
    n = len(D)
    out = {"n": n}
    if n < 500:
        return out
    W, cut = _S["W0"], int(n * 0.6)
    bl0 = _apply(D[:cut], W, None)
    test = _apply(D[cut:], W, bl0)
    solo = _apply(D[cut:], W, {"win": np.array([0.0, 1.0]), "tot": np.array([0.0, 0.0, 1.0]), "spr": np.array([0.0, 1.0])})
    book = _apply(D[cut:], W, {"win": np.array([1.0, 0.0]), "tot": np.array([0.0, 1.0, 0.0]), "spr": np.array([1.0, 0.0])})
    for kind, (p, oa, ob, y, _) in test.items():
        P, O, R = np.concatenate([p, 1 - p]), np.concatenate([oa, ob]), np.concatenate([y, 1 - y])
        ps = solo[kind][0]
        out[kind] = {"ours": _score(p, y), "book_only": _score(book[kind][0], y)["log_loss"], "model_only": _score(ps, y)["log_loss"],
                     "roi": _roi(P, O, R), "roi_model_only": _roi(np.concatenate([ps, 1 - ps]), O, R),
                     "roi_every_pick": _roi(np.maximum(p, 1 - p), np.where(p >= 0.5, oa, ob), np.where(p >= 0.5, y, 1 - y), evs=(-1.0,))}
    bl = _apply(D, W, None)
    _S["bl"] = {k: [float(v) for v in w] for k, w in bl.items()}
    out["weights"] = {k: [round(v, 2) for v in w] for k, w in _S["bl"].items()}
    out["weights_older"] = {k: [round(float(v), 2) for v in w] for k, w in bl0.items()}
    return out


def _mix(w, *ps):
    """Blend chances with fitted weights; the first weight is a constant when
    there is one more weight than there are chances."""
    x = [0.0 if p is None else math.log(min(0.999, max(0.001, p)) / (1 - min(0.999, max(0.001, p)))) for p in ps]
    c, w = (w[0], w[1:]) if len(w) > len(ps) else (0.0, w)
    return _sig(c + sum(a * b for a, b in zip(w, x)))


# ---------------------------------------------------------------------- picks
def _over_p(say, line):
    """P(over) at a line, a push left out when the line is a whole number."""
    ov = say["over"]
    if line in ov:
        return ov[line]
    a, b = ov.get(line + 0.5), ov.get(line - 0.5)
    if a is None or b is None:
        return None
    return a / max(1e-9, a + 1 - b)


def _cover_p(say, h):
    """P(A covers a sets handicap of h)."""
    return {-1.5: say["a15"], -2.5: say["a25"], 1.5: 1 - say["b15"], 2.5: 1 - say["b25"]}.get(h)


def picks(m, say):
    """One side per market with its chance, at the book's line when there is one.
    ev is what a one-unit bet at the posted price is worth on our number."""
    bl = _S.get("bl") or {}

    def side(p, yes, no, line=None, bk=True, pa=None, pb=None):
        o = p >= 0.5
        q, pr = max(p, 1 - p), (pa if o else pb) if bk else None
        d = {"s": yes if o else no, "p": round(q, 3), "pr": pr}
        if line is not None:
            d.update(l=line, bk=bk)
        if pr and bl:
            d["ev"] = round(q * pr - 1, 3)
        return d
    out = {"win": side(say["p"], 0, 1, pa=m.ml_a, pb=m.ml_b)}
    line, bk = m.tot, True
    p = _over_p(say, line) if line else None
    if p is None:
        line, bk = 74.5, False
        p = say["over"][line]
    elif bl.get("tot") and m.tot_o and m.tot_u:
        p = _mix(bl["tot"], _mk(m.tot_o, m.tot_u), p)
    out["tot"] = side(p, "o", "u", line, bk, m.tot_o, m.tot_u)
    h, bk = m.hcp, True
    p = _cover_p(say, h) if h is not None else None
    if p is None:
        h, bk = (-1.5 if say["p"] >= 0.5 else 1.5), False
        p = _cover_p(say, h)
    elif bl.get("spr") and m.hcp_a and m.hcp_b:
        p = _mix(bl["spr"], _mk(m.hcp_a, m.hcp_b), p)
    out["spr"] = side(p, 0, 1, h, bk, m.hcp_a, m.hcp_b)
    if out["spr"]["s"] == 1:
        out["spr"]["l"] = -h
    return out


def proven(kind):
    """Has betting our edges in this market made money on lines it hadn't seen?"""
    r = ((((_S["check"] or {}).get("line") or {}).get(kind) or {}).get("roi") or {}).get("3%") or {}
    return r.get("bets", 0) >= 100 and r.get("roi", -1) > 0


def verdict(kind, k):
    """yes | thin | fair | pass, or None without a price."""
    ev = k.get("ev")
    if ev is None:
        return None
    if ev >= 0.03:
        return "yes" if proven(kind) else "thin"
    return "fair" if ev > -0.02 else "pass"


def pack(m, say):
    """The whole prediction for one match, small enough to store."""
    p, r = say["p"], lambda v: round(max(0.0, v), 3)
    a25, a15 = min(say["a25"], say["a15"]), min(say["a15"], p)
    b25, b15 = min(say["b25"], say["b15"]), min(say["b15"], 1 - p)
    return {"k": picks(m, say), "pa": round(p, 3), "tot": round(say["tot"], 1), "pm": round(say["pm"], 1), "s35": r(say["s35"]), "s45": r(say["s45"]),
            "ex": [r(a25), r(a15 - a25), r(p - a15), r(b25), r(b15 - b25), r(1 - p - b15)], "n": say["n"]}


def for_match(m):
    say = predict(m.a, m.b, m.lg, m.ts, (m.ml_a, m.ml_b))
    return (pack(m, say), say) if say else (None, None)


def band(kind, k):
    """[low, high, how often it hit, matches] for picks this sure, on matches
    the model had not seen. Priced picks are held to priced matches."""
    c, p = _S["check"], k["p"]
    if not c:
        return None
    if k.get("ev") is not None:
        rows = ((c.get("line") or {}).get(kind) or {}).get("ours", {}).get("said_vs_hit") or []
    else:
        rows = {"win": c["winner"], "tot": c["over"]["74.5"], "spr": c["minus15"]}[kind]["said_vs_hit"]
    edges = BANDS
    for lo, hi in zip(edges, edges[1:]):
        if lo <= p < hi:
            for said, hit, n in rows:
                if lo <= said < hi and n >= 250:
                    return [round(100 * lo), round(100 * min(hi, 1.0)), round(100 * hit), n]
    return None


def snap():
    """Write down what we say right up to the start, then leave it alone."""
    if not ready():
        return 0
    import json
    import tt_feed as F
    from db import SessionLocal
    from models import TTMatch as M, TTRead as R
    now, k = int(time.time()), 0
    with SessionLocal() as db:
        ms = [m for m in db.query(M).filter(M.st == 0, M.ts > now - 1200, M.ts < now + 1500).all() if m.id not in F.LIVE]
        have = {r.match_id: r for r in db.query(R).filter(R.match_id.in_([m.id for m in ms])).all()} if ms else {}
        for m in ms:
            r = have.get(m.id)
            if r is not None and r.pk and (m.ts <= now or now - r.made_at < 240):
                continue                          # started, or fresh enough
            d, say = for_match(m)
            if not d:
                continue
            if r is None:
                r = R(match_id=m.id, graded=0)
                db.add(r)
            r.ts, r.lg, r.made_at, r.n_a, r.n_b = m.ts, m.lg, now, say["n"][0], say["n"][1]
            r.p_a, r.exp_tot, r.tot, r.p_over = round(say["p"], 4), d["tot"], m.tot, None
            if m.tot:
                v = _over_p(say, m.tot)
                r.p_over = round(v, 4) if v is not None else None
            r.mkt_a = round((1 / m.ml_a) / (1 / m.ml_a + 1 / m.ml_b), 4) if m.ml_a and m.ml_b else None
            r.pk = json.dumps(d, separators=(",", ":"))
            k += 1
        db.commit()
    return k


def result(k, m):
    """1 hit, 0 missed, None push, for each market."""
    x, y = _parse(m.sc)
    mar, tot = m.sa - m.sb, x + y
    t, s = k["tot"], k["spr"]
    d = (mar if s["s"] == 0 else -mar) + s["l"]
    return {"win": int((mar > 0) == (k["win"]["s"] == 0)), "tot": None if tot == t["l"] else int((tot > t["l"]) == (t["s"] == "o")),
            "spr": None if d == 0 else int(d > 0)}


def grade(ids=None):
    import json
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
            r.win_a, r.pts = (1 if m.sa > m.sb else 0), sum(_parse(m.sc))
            if r.pk:
                pk = json.loads(r.pk)["k"]
                res = result(pk, m)
                r.gr = json.dumps({n: [pk[n]["p"], res[n], pk[n]["pr"]] for n in res}, separators=(",", ":"))
            r.graded = 1
            k += 1
        db.commit()
    if k:
        _S["rec_at"] = 0
    return k


def record():
    """Every locked prediction since launch, graded. No picking and choosing."""
    if _S.get("rec") is not None and time.time() - (_S.get("rec_at") or 0) < 300:
        return _S["rec"]
    import json
    from db import SessionLocal
    from models import TTRead as R
    out = {n: {"w": 0, "l": 0, "p": 0, "hi": [0, 0], "bets": 0, "units": 0.0} for n in ("win", "tot", "spr")}
    first = None
    # Reads graded before the Dec 27, 2026 database loss come from the record the
    # site published that morning (restore/tt_record_20261227.json); the rows
    # are counted from where it stops.
    cut = None
    try:
        import os
        a = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "restore",
                                        "tt_record_20261227.json")))
        for n, v in a["record"].items():
            o = out[n]
            o["w"], o["l"], o["p"] = v["w"], v["l"], v["p"]
            o["hi"], o["bets"], o["units"] = list(v["hi"]), v["bets"], float(v["units"])
        first, cut = a["since"], a["through_ts"]
        out["archived_through"] = cut
    except Exception:
        pass
    with SessionLocal() as db:
        for ts, gr in db.query(R.ts, R.gr).filter(R.graded == 1, R.gr.isnot(None)).order_by(R.ts):
            if cut is not None and ts is not None and ts <= cut:
                continue
            first = first or ts
            for n, (p, hit, pr) in json.loads(gr).items():
                o = out[n]
                if hit is None:
                    o["p"] += 1
                    continue
                o["w" if hit else "l"] += 1
                if p >= 0.58:
                    o["hi"][0 if hit else 1] += 1
                if pr:
                    o["bets"] += 1
                    o["units"] = round(o["units"] + (pr - 1 if hit else -1), 3)
    out["since"] = first
    _S["rec"], _S["rec_at"] = out, time.time()
    return out


def report():
    grade()
    return {"history_check": _S["check"], "matches_rated": _S["count"], "record": record()}
