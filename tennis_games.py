"""
tennis_games.py — calibrated tennis game spreads and total games.

Built by fit_tennis_games.py from every completed ATP/WTA main-tour match since
2021 with its closing market price. For a given market win probability it holds
the real distribution of total games and of the favourite's game margin (per
tour and best-of), a measured surface shift, and how much of the serve/return
profiles' opinion (tennis_lines DP: profile vs generic) to trust (beta, fitted
out of sample). The raw DP alone runs about two games long on totals; this is
what the site prices from. Pure stdlib.
"""
from __future__ import annotations

import json
import math
import os

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tennis_games_model.json")
_MODEL = {"m": None, "mtime": None}
MIN_PROFILE_MATCHES = 15


def model():
    try:
        mt = os.path.getmtime(_PATH)
    except OSError:
        return None
    if _MODEL["m"] is None or _MODEL["mtime"] != mt:
        try:
            with open(_PATH) as f:
                _MODEL["m"] = json.load(f)
            _MODEL["mtime"] = mt
        except Exception:
            return None
    return _MODEL["m"]


def _at(block, grid, pf):
    pf = min(max(pf, grid[0]), grid[-1])
    step = grid[1] - grid[0]
    i = min(int((pf - grid[0]) / step + 1e-9), len(grid) - 2)
    w = (pf - grid[i]) / step
    a, b = block["pmf"][i], block["pmf"][i + 1]
    return [(1 - w) * x + w * y for x, y in zip(a, b)], block["lo"]


def _mix(shift):
    f = math.floor(shift)
    fr = shift - f
    return [(f, 1 - fr), (f + 1, fr)]


def _gt(pmf, lo, line, shift):
    return sum(w * sum(p for k, p in enumerate(pmf) if lo + k + s > line + 1e-9)
               for s, w in _mix(shift) if w > 0)


def _eq(pmf, lo, line, shift):
    return sum(w * sum(p for k, p in enumerate(pmf) if abs(lo + k + s - line) < 1e-9)
               for s, w in _mix(shift) if w > 0)


def _mean(pmf, lo, shift):
    return sum((lo + k) * p for k, p in enumerate(pmf)) + shift


def price(p_mkt_a, tour, best_of, surface, spread_a=None, total=None,
          d_total=0.0, d_margin_a=0.0, n_a=0, n_b=0):
    """Calibrated probabilities. d_total / d_margin_a are the DP's profile-minus-
    generic expectations (games); they count only when both players have a
    real profile. Returns None when no model is loaded for this tour/best-of."""
    m = model()
    if not m:
        return None
    blk = (m.get("tours") or {}).get((tour or "atp").lower(), {}).get(str(int(best_of or 3)))
    if not blk:
        return None
    grid = m["grid"]
    a_fav = p_mkt_a >= 0.5
    pf = p_mkt_a if a_fav else 1 - p_mkt_a
    pt, lo_t = _at(blk["T"], grid, pf)
    pm, lo_m = _at(blk["M"], grid, pf)
    sh = ((m.get("surface") or {}).get((tour or "atp").lower(), {}) or {}).get(surface or "Hard", {}) or {}
    beta = m.get("beta") or {}
    prof = min(n_a or 0, n_b or 0) >= MIN_PROFILE_MATCHES
    bT, bM = max(0.0, beta.get("T") or 0.0), max(0.0, beta.get("M") or 0.0)
    d_fav = d_margin_a if a_fav else -d_margin_a
    sT0, sM0 = sh.get("T", 0.0), sh.get("M", 0.0)
    sT = sT0 + (bT * d_total if prof else 0.0)
    sM = sM0 + (bM * d_fav if prof else 0.0)
    out = {"exp_total": round(_mean(pt, lo_t, sT), 2),
           "exp_margin_a": round(_mean(pm, lo_m, sM) * (1 if a_fav else -1), 2),
           "profile_shift": {"total": round(sT - sT0, 2), "margin_fav": round(sM - sM0, 2), "used": prof}}

    def cover(shift):
        if spread_a is None:
            return None, None
        L = float(spread_a)
        if a_fav:          # A covers when M + L > 0  <=>  M > -L
            w, pu = _gt(pm, lo_m, -L, shift), _eq(pm, lo_m, -L, shift)
        else:              # A's margin is -M: covers when M < L
            pu = _eq(pm, lo_m, L, shift)
            w = 1 - _gt(pm, lo_m, L, shift) - pu
        return w, pu

    if spread_a is not None:
        w, pu = cover(sM)
        g, _ = cover(sM0)
        out["spread"] = {"line_a": float(spread_a), "p_a": round(w, 4), "push": round(pu, 4),
                         "p_a_generic": round(g, 4)}
    if total is not None:
        L = float(total)
        o, pu = _gt(pt, lo_t, L, sT), _eq(pt, lo_t, L, sT)
        out["total"] = {"line": L, "p_over": round(o, 4), "push": round(pu, 4),
                        "p_over_generic": round(_gt(pt, lo_t, L, sT0), 4)}
    return out
