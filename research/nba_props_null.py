"""Stricter step 9: fake fair seasons that keep how real outcomes move together.

The guide's fake seasons draw every bet on its own. Real props don't behave
that way: a player's points, threes and PRA go over together, and when a game
turns into a blowout (or doesn't) every player on the team moves with it.
Independent fakes understate how many "edges" pure luck produces, so they make
a real result look better than it is.

Here each fake season draws a shared shock per team-game and per player-game
(Gaussian copula), sized so the fake outcomes clump exactly as much as the real
ones do, then runs the same search. Prints both nulls and where the real count
falls in each.

    python nba_props_null.py DATA_DIR OUT_JSON [N_FAKE]
"""
import json
import sys

import numpy as np
from scipy.stats import norm as N

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import nba_props_edges as E  # noqa: E402


def pair_corr(resid, groups):
    """Average correlation of residuals between different rows of the same group."""
    s = {}
    for g, r in zip(groups, resid):
        a = s.setdefault(g, [0.0, 0.0, 0])
        a[0] += r
        a[1] += r * r
        a[2] += 1
    num = den = 0.0
    for t, q, n in s.values():
        if n < 2:
            continue
        num += t * t - q          # sum over ordered pairs i != j of r_i r_j
        den += n * (n - 1)
    var = float(np.mean(resid ** 2))
    return (num / den) / var if den else 0.0


def draw(mid, tg, pg, a, b, rng):
    """Outcomes at fair price with shared team-game (a) and player-game (b) shocks."""
    ut, it = np.unique(tg, return_inverse=True)
    up, ip = np.unique(pg, return_inverse=True)
    z = (np.sqrt(a) * rng.standard_normal(len(ut))[it] + np.sqrt(b) * rng.standard_normal(len(up))[ip]
         + np.sqrt(max(1 - a - b, 1e-9)) * rng.standard_normal(len(mid)))
    return (z < N.ppf(mid)).astype(int)


def main():
    data, out_path = sys.argv[1], sys.argv[2]
    n_fake = int(sys.argv[3]) if len(sys.argv) > 3 else 200
    df, _ = E.build(data)
    ow = df["over_won"].values
    mid = df["mid"].values
    team = np.where(df["home"].values == 1, "H", "A")
    tg = (df["game_id"].astype(str) + team).values
    pg = (df["game_id"].astype(str) + "|" + df["athlete_id"].astype(str)).values
    resid = ow - mid
    # team-game correlation measured across different players only
    real_t = pair_corr(resid, tg)
    real_p = pair_corr(resid, pg)
    rng = np.random.default_rng(11)
    best, err = (0.0, 0.0), 9.0
    for a in np.arange(0.0, 0.31, 0.02):
        for b in np.arange(0.0, 0.81, 0.05):
            if a + b >= 0.95:
                continue
            f = draw(mid, tg, pg, a, b, rng) - mid
            e = (pair_corr(f, tg) - real_t) ** 2 + (pair_corr(f, pg) - real_p) ** 2
            if e < err:
                best, err = (float(a), float(b)), e
    a, b = best
    chk = draw(mid, tg, pg, a, b, rng) - mid
    P = E.prepare(df)
    real = E.run_pipeline(df, ow, P)
    out = {"real": real, "real_corr": {"team_game": round(real_t, 3), "player_game": round(real_p, 3)},
           "fit": {"team_shock": round(a, 2), "player_shock": round(b, 2),
                   "fake_corr": {"team_game": round(pair_corr(chk, tg), 3),
                                 "player_game": round(pair_corr(chk, pg), 3)}}}
    for name in ("independent", "clustered"):
        counts = []
        for k in range(n_fake):
            o = (rng.random(len(df)) < mid).astype(int) if name == "independent" else draw(mid, tg, pg, a, b, rng)
            counts.append(E.run_pipeline(df, o, P))
        fin = np.array([c["survived_losing_best"] for c in counts])
        out[name] = {
            "avg": {k: round(float(np.mean([c[k] for c in counts])), 1) for k in counts[0]},
            "survivor_pctiles": {p: float(np.percentile(fin, p)) for p in (50, 90, 95, 99)},
            "share_at_or_above_real": round(float((fin >= real["survived_losing_best"]).mean()), 3),
            "n": n_fake,
        }
        print(name, json.dumps(out[name]), flush=True)
    json.dump(out, open(out_path, "w"), indent=1)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
