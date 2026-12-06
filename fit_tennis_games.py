"""
fit_tennis_games.py — builds tennis_games_model.json from bt_tennis_dump rows.

The site prices tennis game spreads and total games as:
  baseline  = what actually happened in past matches with the same market win
              probability (same tour, best-of), kernel-smoothed: the full
              distribution of total games and of the favourite's game margin.
              This is what a moneyline alone implies, measured, not modelled.
  surface   = a measured shift for clay / grass / hard.
  profiles  = beta x (profile DP expectation - generic DP expectation): how much
              of the serve/return profiles' opinion about the match's shape the
              results bore out, fitted out of sample.

Usage: python fit_tennis_games.py rows.json [out.json]
Prints the diagnostics (generic DP bias, beta, out-of-sample log-likelihood and
a betting test against a book that posts the baseline's fair line at -110).
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

GRID = [round(0.50 + 0.01 * i, 2) for i in range(49)]       # favourite win prob 0.50..0.98
BW = 0.03                                                   # kernel bandwidth in win prob
T_LO, T_HI = 12, 66
M_LO, M_HI = -30, 30
TEST_FROM = "20240701"


def fav_view(r):
    """(p_fav, total, fav margin, profile shift in total, profile shift in fav margin)."""
    pw = r["pw"]
    fav_won = pw >= 0.5
    pf = pw if fav_won else 1 - pw
    T = r["gw"] + r["gl"]
    M = (r["gw"] - r["gl"]) if fav_won else (r["gl"] - r["gw"])
    dT = r["etp"] - r["etg"]
    dM = (r["emp"] - r["emg"]) if fav_won else -(r["emp"] - r["emg"])
    return pf, T, M, dT, dM


def pmfs(rows, key):
    """Kernel-smoothed PMF on GRID for key in ('T','M')."""
    lo, hi = (T_LO, T_HI) if key == "T" else (M_LO, M_HI)
    pts = [(fav_view(r)[0], fav_view(r)[1 if key == "T" else 2]) for r in rows]
    out = []
    for g in GRID:
        acc = [0.0] * (hi - lo + 1)
        tot = 0.0
        for pf, v in pts:
            w = math.exp(-0.5 * ((pf - g) / BW) ** 2)
            if w < 1e-4:
                continue
            v = min(max(int(v), lo), hi)
            acc[v - lo] += w
            tot += w
        out.append([round(a / tot, 6) if tot else 0.0 for a in acc])
    return {"lo": lo, "pmf": out}


def at(model_key, pf):
    """Linear interpolation of the PMF between grid points."""
    pf = min(max(pf, GRID[0]), GRID[-1])
    i = min(int((pf - GRID[0]) / 0.01), len(GRID) - 2)
    w = (pf - GRID[i]) / 0.01
    a, b = model_key["pmf"][i], model_key["pmf"][i + 1]
    return [(1 - w) * x + w * y for x, y in zip(a, b)]


def mean_of(pmf, lo):
    return sum((lo + k) * p for k, p in enumerate(pmf))


def p_gt(pmf, lo, line, shift=0.0):
    """P(X + shift > line), with a fractional shift spread over the two
    neighbouring whole-game shifts (so probabilities move smoothly)."""
    f = math.floor(shift)
    fr = shift - f
    out = 0.0
    for s, w in ((f, 1 - fr), (f + 1, fr)):
        if w <= 0:
            continue
        out += w * sum(p for k, p in enumerate(pmf) if lo + k + s > line + 1e-9)
    return out


def p_eq(pmf, lo, line, shift=0.0):
    f = math.floor(shift)
    fr = shift - f
    out = 0.0
    for s, w in ((f, 1 - fr), (f + 1, fr)):
        if w <= 0:
            continue
        out += w * sum(p for k, p in enumerate(pmf) if abs(lo + k + s - line) < 1e-9)
    return out


def ols(xs, ys):
    n = len(xs)
    if n < 30:
        return None, None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None, None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    res = [y - my - b * (x - mx) for x, y in zip(xs, ys)]
    se = math.sqrt(sum(e * e for e in res) / (n - 2) / sxx)
    return b, se


def build(rows):
    """{tour: {bo: {'T':..., 'M':...}}}, surface shifts and betas from these rows."""
    model = {"tours": {}, "surface": {}, "beta": {}}
    by = defaultdict(list)
    for r in rows:
        by[(r["t"], str(r["bo"]))].append(r)
    for (t, bo), rs in by.items():
        if len(rs) < 150:
            continue
        model["tours"].setdefault(t, {})[bo] = {"n": len(rs), "T": pmfs(rs, "T"), "M": pmfs(rs, "M")}
    # surface shifts: mean residual vs the tour/bo baseline
    res = defaultdict(lambda: [0.0, 0.0, 0])
    for r in rows:
        m = model["tours"].get(r["t"], {}).get(str(r["bo"]))
        if not m:
            continue
        pf, T, M, _, _ = fav_view(r)
        eT = mean_of(at(m["T"], pf), m["T"]["lo"])
        eM = mean_of(at(m["M"], pf), m["M"]["lo"])
        k = (r["t"], r["sf"])
        res[k][0] += T - eT
        res[k][1] += M - eM
        res[k][2] += 1
    for (t, sf), (a, b, n) in res.items():
        if n >= 100:
            model["surface"].setdefault(t, {})[sf] = {"T": round(a / n, 3), "M": round(b / n, 3), "n": n}
    # profile betas, on matches where both players have a real profile
    xs_t, ys_t, xs_m, ys_m = [], [], [], []
    for r in rows:
        m = model["tours"].get(r["t"], {}).get(str(r["bo"]))
        if not m or min(r["nw"], r["nl"]) < 15:
            continue
        pf, T, M, dT, dM = fav_view(r)
        sh = model["surface"].get(r["t"], {}).get(r["sf"], {})
        eT = mean_of(at(m["T"], pf), m["T"]["lo"]) + sh.get("T", 0)
        eM = mean_of(at(m["M"], pf), m["M"]["lo"]) + sh.get("M", 0)
        xs_t.append(dT); ys_t.append(T - eT)
        xs_m.append(dM); ys_m.append(M - eM)
    bt, set_ = ols(xs_t, ys_t)
    bm, sem = ols(xs_m, ys_m)
    model["beta"] = {"T": round(bt, 3) if bt is not None else 0.0, "T_se": round(set_, 3) if set_ else None,
                     "M": round(bm, 3) if bm is not None else 0.0, "M_se": round(sem, 3) if sem else None,
                     "n": len(xs_t)}
    return model


def shifts(model, r, use_profiles=True):
    pf, T, M, dT, dM = fav_view(r)
    sh = model["surface"].get(r["t"], {}).get(r["sf"], {})
    sT, sM = sh.get("T", 0.0), sh.get("M", 0.0)
    if use_profiles and min(r["nw"], r["nl"]) >= 15:
        sT += max(0.0, model["beta"]["T"]) * dT
        sM += max(0.0, model["beta"]["M"]) * dM
    return sT, sM


def half_line(pmf, lo, shift=0.0):
    """The .5 line closest to 50/50."""
    best, bl = 9.0, None
    for k in range(len(pmf)):
        L = lo + k + 0.5
        d = abs(p_gt(pmf, lo, L, shift) - 0.5)
        if d < best:
            best, bl = d, L
    return bl


def evaluate(model, rows):
    out = {"n": 0}
    ll = defaultdict(float)
    bets = defaultdict(lambda: [0, 0])
    n = 0
    for r in rows:
        m = model["tours"].get(r["t"], {}).get(str(r["bo"]))
        if not m:
            continue
        pf, T, M, dT, dM = fav_view(r)
        pt, pm = at(m["T"], pf), at(m["M"], pf)
        lo_t, lo_m = m["T"]["lo"], m["M"]["lo"]
        n += 1
        for lab, use in (("base", False), ("profile", True)):
            sT, sM = shifts(model, r, use)
            ll[f"T_{lab}"] += math.log(max(p_eq(pt, lo_t, T, sT), 1e-6))
            ll[f"M_{lab}"] += math.log(max(p_eq(pm, lo_m, M, sM), 1e-6))
        # book = the baseline + surface, fair line at -110 both ways
        sTb, sMb = shifts(model, r, False)
        sTp, sMp = shifts(model, r, True)
        L = half_line(pt, lo_t, sTb)
        po = p_gt(pt, lo_t, L, sTp)
        for thr in (0.55, 0.57, 0.60):
            if po >= thr:
                bets[f"total_over_{thr}"][0] += T > L; bets[f"total_over_{thr}"][1] += 1
            elif 1 - po >= thr:
                bets[f"total_under_{thr}"][0] += T < L; bets[f"total_under_{thr}"][1] += 1
        H = half_line(pm, lo_m, sMb)                 # favourite's fair margin line (gives H games)
        pc = p_gt(pm, lo_m, H, sMp)
        for thr in (0.55, 0.57, 0.60):
            if pc >= thr:
                bets[f"spread_fav_{thr}"][0] += M > H; bets[f"spread_fav_{thr}"][1] += 1
            elif 1 - pc >= thr:
                bets[f"spread_dog_{thr}"][0] += M < H; bets[f"spread_dog_{thr}"][1] += 1
    out["n"] = n
    out["loglik_per_match"] = {k: round(v / n, 4) for k, v in ll.items()} if n else {}
    out["bets_at_-110"] = {k: {"n": b[1], "win_pct": round(100 * b[0] / b[1], 1) if b[1] else None,
                               "roi_pct": round(100 * (b[0] * 100 / 110 - (b[1] - b[0])) / b[1], 1) if b[1] else None}
                           for k, b in sorted(bets.items())}
    return out


def dp_bias(rows):
    """How far the raw tennis_lines DP (generic serve level) sits from reality."""
    acc = defaultdict(lambda: [0.0, 0.0, 0])
    for r in rows:
        pf = fav_view(r)[0]
        b = f"{r['t']}|bo{r['bo']}|{int(pf * 10) / 10:.1f}"
        acc[b][0] += (r["gw"] + r["gl"]) - r["etg"]
        acc[b][1] += (r["gw"] + r["gl"])
        acc[b][2] += 1
    return {k: {"n": n, "actual_total": round(t / n, 2), "dp_minus_actual": round(-a / n, 2)}
            for k, (a, t, n) in sorted(acc.items()) if n >= 50}


def main():
    rows = json.load(open(sys.argv[1]))
    out_path = sys.argv[2] if len(sys.argv) > 2 else "tennis_games_model.json"
    rows = [r for r in rows if r.get("bo") in (3, 5) and 12 <= r["gw"] + r["gl"] <= 66]
    print("rows", len(rows))
    print("DP bias (generic serve level) by tour/best-of/fav prob:")
    for k, v in dp_bias(rows).items():
        print("  ", k, v)
    train = [r for r in rows if r["d"] < TEST_FROM]
    test = [r for r in rows if r["d"] >= TEST_FROM]
    m_train = build(train)
    print("beta (train):", m_train["beta"])
    print("surface (train):", json.dumps(m_train["surface"]))
    ev = evaluate(m_train, test)
    print("OUT OF SAMPLE (Jul 2024 on):", json.dumps(ev, indent=1))
    final = build(rows)
    final["version"] = 1
    final["grid"] = GRID
    final["oos"] = ev
    final["beta_train"] = m_train["beta"]
    with open(out_path, "w") as f:
        json.dump(final, f, separators=(",", ":"))
    print("wrote", out_path, "beta(all):", final["beta"])


if __name__ == "__main__":
    main()
