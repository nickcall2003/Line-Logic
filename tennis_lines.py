"""
tennis_lines.py — game spreads and total games, anchored to the market.

Why: on 4,000+ priced matches the market's moneyline predicted the winner better
than our rating model, and the best blend of the two was 100% market. So this
module never argues with the market about WHO wins. It takes the no-vig match
price as given and uses each player's serve/return profile only for the SHAPE
of the match: how serve-dominant it is (more holds -> more games, more
tiebreaks) and therefore how many games get played and how wide the margin is.
That is information a moneyline does not carry.

Method (exact, no simulation noise):
  * hold %  : closed-form from point-win-on-serve
  * tiebreak: DP over points with the real serve rotation
  * set     : DP over games with alternating serve, tiebreak at 6-6
  * match   : DP over sets carrying who serves first, giving the joint
              distribution of (games A, games B)
  * anchor  : keep S = ps_a + ps_b from the profiles (serve dominance) and solve
              the split so P(A wins match) equals the market's no-vig price.
Pure stdlib; every function is unit-testable without network or DB.
"""
from __future__ import annotations

import math
from functools import lru_cache

# Tour-average serve-points-won by tour and surface (Sackmann 2022-25 rollups).
TOUR_SPW = {
    "atp": {"Hard": 0.642, "Clay": 0.625, "Grass": 0.655, "default": 0.640},
    "wta": {"Hard": 0.565, "Clay": 0.552, "Grass": 0.578, "default": 0.562},
}
PROFILE_K = 40          # matches of shrinkage toward the tour average


# ---------------------------------------------------------------- building blocks
def hold_prob(p: float) -> float:
    """P(server wins a game) given p = P(server wins a point on serve)."""
    p = min(max(p, 1e-6), 1 - 1e-6)
    q = 1.0 - p
    return p**4 * (1 + 4 * q + 10 * q * q) + 20 * p**3 * q**3 * (p * p) / (p * p + q * q)


def _tb_server_is_first(k: int) -> bool:
    """Point k (0-based) of a tiebreak: the first server serves point 0, then
    the other player serves 1-2, the first 3-4, and so on."""
    return ((k + 1) // 2) % 2 == 0


def tiebreak_prob(ps_a: float, ps_b: float, a_first: bool, to: int = 7) -> float:
    """P(A wins a first-to-`to`, win-by-2 tiebreak)."""
    u, v = ps_a, 1.0 - ps_b          # A wins a point on A's serve / on B's serve
    tied = (u * v) / (u * v + (1 - u) * (1 - v))   # from any tie at to-1 or beyond

    @lru_cache(maxsize=None)
    def f(a, b):
        if a >= to and a - b >= 2:
            return 1.0
        if b >= to and b - a >= 2:
            return 0.0
        if a == b and a >= to - 1:
            return tied
        k = a + b
        first = _tb_server_is_first(k)
        a_serving = first if a_first else not first
        p = u if a_serving else v
        return p * f(a + 1, b) + (1 - p) * f(a, b + 1)
    return f(0, 0)


def set_dist(ps_a: float, ps_b: float, a_first: bool, tb_to: int = 7):
    """{(games_a, games_b): prob} for one set, A or B serving the first game.
    A tiebreak set is scored 7-6 / 6-7."""
    ha, hb = hold_prob(ps_a), hold_prob(ps_b)
    tb = tiebreak_prob(ps_a, ps_b, a_first, tb_to)
    out = {}
    cur = {(0, 0): 1.0}
    while cur:
        nxt = {}
        for (a, b), pr in cur.items():
            if (a == 6 and b <= 4) or (a == 7 and b == 5):
                out[(a, b)] = out.get((a, b), 0) + pr
                continue
            if (b == 6 and a <= 4) or (b == 7 and a == 5):
                out[(a, b)] = out.get((a, b), 0) + pr
                continue
            if a == 6 and b == 6:
                out[(7, 6)] = out.get((7, 6), 0) + pr * tb
                out[(6, 7)] = out.get((6, 7), 0) + pr * (1 - tb)
                continue
            k = a + b
            a_serving = (k % 2 == 0) == a_first
            pa = ha if a_serving else 1 - hb
            nxt[(a + 1, b)] = nxt.get((a + 1, b), 0) + pr * pa
            nxt[(a, b + 1)] = nxt.get((a, b + 1), 0) + pr * (1 - pa)
        cur = nxt
    return out


def match_dist(ps_a: float, ps_b: float, best_of: int = 3, final_tb_to: int = 7):
    """Joint distribution {(total games A, total games B, winner): prob}, with
    the first server decided by a coin toss. final_tb_to=10 for a deciding set
    settled by a 10-point tiebreak at 6-6 (Grand Slams since 2022)."""
    need = best_of // 2 + 1
    sets = {(f, last): set_dist(ps_a, ps_b, f, final_tb_to if last else 7)
            for f in (True, False) for last in (False, True)}
    out = {}
    cur = {(0, 0, True, 0, 0): 0.5, (0, 0, False, 0, 0): 0.5}
    while cur:
        nxt = {}
        for (sa, sb, f, ga, gb), pr in cur.items():
            last = (sa == need - 1 and sb == need - 1)
            for (x, y), q in sets[(f, last)].items():
                p2 = pr * q
                if p2 < 1e-12:
                    continue
                na, nb = sa + (x > y), sb + (y > x)
                ta, tb_ = ga + x, gb + y
                nf = f if (x + y) % 2 == 0 else (not f)
                if na == need or nb == need:
                    key = (ta, tb_, "a" if na == need else "b")
                    out[key] = out.get(key, 0) + p2
                else:
                    key = (na, nb, nf, ta, tb_)
                    nxt[key] = nxt.get(key, 0) + p2
        cur = nxt
    return out


def p_match(dist) -> float:
    return sum(p for (_, _, w), p in dist.items() if w == "a")


# ---------------------------------------------------------------- the anchor
def anchor(p_mkt_a: float, s_sum: float, best_of: int = 3, final_tb_to: int = 7):
    """Serve split (ps_a, ps_b) with ps_a + ps_b = s_sum whose match win
    probability for A equals the market's no-vig p_mkt_a. Bisection on the
    split; P(A wins) is monotone in it."""
    p_mkt_a = min(max(p_mkt_a, 0.02), 0.98)
    h = s_sum / 2
    lo = max(0.30 - h, h - 0.92)          # keep both serve numbers in 0.30..0.92
    hi = min(h - 0.30, 0.92 - h)
    for _ in range(40):
        mid = (lo + hi) / 2
        pa = p_match(match_dist(s_sum / 2 + mid, s_sum / 2 - mid, best_of, final_tb_to))
        if pa < p_mkt_a:
            lo = mid
        else:
            hi = mid
    d = (lo + hi) / 2
    return s_sum / 2 + d, s_sum / 2 - d


# ---------------------------------------------------------------- pricing
def cover_prob(dist, line_a: float):
    """(win, push) probabilities for player A at a games handicap line_a
    (A -3.5 -> line_a = -3.5): A covers when games_A - games_B + line_a > 0."""
    w = push = 0.0
    for (ga, gb, _), p in dist.items():
        m = ga - gb + line_a
        if abs(m) < 1e-9:
            push += p
        elif m > 0:
            w += p
    return w, push


def over_prob(dist, total: float):
    """(over, push) probabilities at a total-games line."""
    o = push = 0.0
    for (ga, gb, _), p in dist.items():
        t = ga + gb
        if abs(t - total) < 1e-9:
            push += p
        elif t > total:
            o += p
    return o, push


def summary(dist):
    eg = sum((ga + gb) * p for (ga, gb, _), p in dist.items())
    em = sum((ga - gb) * p for (ga, gb, _), p in dist.items())
    return {"exp_total": round(eg, 2), "exp_margin_a": round(em, 2),
            "p_match_a": round(p_match(dist), 4)}


# ---------------------------------------------------------------- profiles -> S
def _tour_spw(tour, surface):
    t = TOUR_SPW.get((tour or "atp").lower(), TOUR_SPW["atp"])
    return t.get(surface or "default", t["default"])


def _rate(prof, surface, key, tour_val):
    """A player's surface rate shrunk toward their overall rate, and that toward
    the tour average, by sample size (PROFILE_K matches)."""
    if not prof:
        return tour_val, 0
    ov = (prof.get("overall") or {}).get(key)
    sf = ((prof.get("surface") or {}).get(surface) or {})
    n_sf = (sf.get("w") or 0) + (sf.get("l") or 0)
    n_all = int(prof.get("matches") or 0) if isinstance(prof.get("matches"), (int, float)) else \
        sum(((prof.get("surface") or {}).get(s) or {}).get("w", 0) + ((prof.get("surface") or {}).get(s) or {}).get("l", 0)
            for s in ("Hard", "Clay", "Grass", "Carpet"))
    base = tour_val if ov is None else (n_all * ov + PROFILE_K * tour_val) / (n_all + PROFILE_K)
    v = sf.get(key)
    if v is None:
        return base, n_all
    return (n_sf * v + PROFILE_K * base) / (n_sf + PROFILE_K), n_all


def serve_sum(pa, pb, tour, surface):
    """S = expected ps_a + ps_b for this pairing (opponent-adjusted), plus how
    much of it is player-specific (0 = both unknown, generic tour average)."""
    s_t = _tour_spw(tour, surface)
    r_t = 1 - s_t
    spw_a, na = _rate(pa, surface, "spw", s_t)
    rpw_a, _ = _rate(pa, surface, "rpw", r_t)
    spw_b, nb = _rate(pb, surface, "spw", s_t)
    rpw_b, _ = _rate(pb, surface, "rpw", r_t)
    ps_a = min(0.85, max(0.45, spw_a - rpw_b + r_t))
    ps_b = min(0.85, max(0.45, spw_b - rpw_a + r_t))
    known = (min(na, 60) + min(nb, 60)) / 120.0
    return ps_a + ps_b, round(known, 2), (ps_a, ps_b)


def no_vig(am_a, am_b):
    def imp(o):
        o = float(o)
        return 100.0 / (o + 100.0) if o > 0 else -o / (-o + 100.0)
    ia, ib = imp(am_a), imp(am_b)
    return ia / (ia + ib)


def price(ml_a, ml_b, pa_prof, pb_prof, tour="atp", surface="Hard", best_of=3,
          final_tb_to=7, spread_a=None, total=None):
    """Everything for one match. ml_* are American prices (any sign). Returns
    None without a two-sided moneyline (no anchor, no price)."""
    if ml_a is None or ml_b is None:
        return None
    p_mkt = no_vig(ml_a, ml_b)
    s_sum, known, raw = serve_sum(pa_prof, pb_prof, tour, surface)
    ps_a, ps_b = anchor(p_mkt, s_sum, best_of, final_tb_to)
    dist = match_dist(ps_a, ps_b, best_of, final_tb_to)
    # the same match priced with a GENERIC serve level (tour average): what a
    # moneyline alone implies. The gap is what the profiles add.
    s_gen = 2 * _tour_spw(tour, surface)
    ga, gb = anchor(p_mkt, s_gen, best_of, final_tb_to)
    gdist = match_dist(ga, gb, best_of, final_tb_to)
    out = {"p_mkt_a": round(p_mkt, 4), "serve_sum": round(s_sum, 4), "profile_weight": known,
           "ps_a": round(ps_a, 4), "ps_b": round(ps_b, 4),
           "hold_a": round(hold_prob(ps_a), 4), "hold_b": round(hold_prob(ps_b), 4),
           **summary(dist), "generic": summary(gdist)}
    if spread_a is not None:
        w, pu = cover_prob(dist, float(spread_a))
        gw, gpu = cover_prob(gdist, float(spread_a))
        out["spread"] = {"line_a": float(spread_a), "p_a": round(w, 4), "push": round(pu, 4),
                         "p_a_generic": round(gw, 4)}
    if total is not None:
        o, pu = over_prob(dist, float(total))
        go, gpu = over_prob(gdist, float(total))
        out["total"] = {"line": float(total), "p_over": round(o, 4), "push": round(pu, 4),
                        "p_over_generic": round(go, 4)}
    # The raw DP runs ~2 games long on totals (real matches are more lopsided
    # than independent points imply). When the calibrated model is present it
    # does the pricing: the measured distribution for this win probability,
    # surface shift, and only the fitted share of what the profiles add
    # (profile DP minus generic DP). The DP numbers stay as *_dp for reference.
    try:
        import tennis_games
        _, n_a = _rate(pa_prof, surface, "spw", _tour_spw(tour, surface))
        _, n_b = _rate(pb_prof, surface, "spw", _tour_spw(tour, surface))
        cal = tennis_games.price(p_mkt, tour, best_of, surface, spread_a=spread_a, total=total,
                                 d_total=out["exp_total"] - out["generic"]["exp_total"],
                                 d_margin_a=out["exp_margin_a"] - out["generic"]["exp_margin_a"],
                                 n_a=n_a, n_b=n_b)
    except Exception:
        cal = None
    if cal:
        out["dp"] = {"exp_total": out["exp_total"], "exp_margin_a": out["exp_margin_a"]}
        out["exp_total"], out["exp_margin_a"] = cal["exp_total"], cal["exp_margin_a"]
        out["profile_shift"] = cal["profile_shift"]
        out["calibrated"] = True
        for k in ("spread", "total"):
            if k in out and k in cal:
                out[k + "_dp"] = out[k]
                out[k] = cal[k]
    else:
        out["calibrated"] = False
    return out
