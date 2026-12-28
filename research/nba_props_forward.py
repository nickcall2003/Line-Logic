"""Grade the pre-registered prop watchlist on games it has never seen.

The Dec 27, 2026 run of the guide's test found 15 situations that survived
every step, but 10% of fake fair seasons (with real clumping) produced as many,
so none is proven. They were written down (prop_watchlist_20261227.json) before
any later game was played. This scores each one only on games after the
watchlist's cutoff, with the same prices and costs, and applies the rule that
was written down with it:

  promote  - at least 100 fresh bets, ROI after costs positive, and the
             one-sided 90% lower bound (bootstrap by game night) above 0
  keep     - fresh ROI positive but the bound isn't clear yet
  drop     - fresh ROI zero or negative

    python nba_props_forward.py DATA_DIR WATCHLIST OUT_JSON
"""
import json
import sys

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import nba_props_edges as E  # noqa: E402


def lower_bound(p, nights, rng, reps=2000, q=10):
    """One-sided lower bound on mean profit, resampling whole nights (bets on the
    same night move together)."""
    if len(p) == 0:
        return None
    u, inv = np.unique(nights, return_inverse=True)
    tot = np.bincount(inv, weights=p, minlength=len(u))
    cnt = np.bincount(inv, minlength=len(u)).astype(float)
    k = len(u)
    pick = rng.integers(0, k, size=(reps, k))
    means = tot[pick].sum(1) / np.maximum(cnt[pick].sum(1), 1)
    return float(np.percentile(means, q))


def main():
    data, wl_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
    wl = json.load(open(wl_path))
    cutoff = wl["fresh_games_after"]
    df, rep = E.build(data)
    fresh = (df["date"].astype(str) > cutoff).values
    ow = df["over_won"].values
    po, pu = E.profits(df, ow)
    c0 = E.conditions(df, 0)
    nights = df["date"].astype(str).values
    rng = np.random.default_rng(3)
    rows = []
    union = {"over": np.zeros(len(df), bool), "under": np.zeros(len(df), bool)}
    for c in wl["candidates"]:
        m = np.ones(len(df), bool) if c["stat"] == "any" else (df["stat"].values == c["stat"])
        for k in c["when"]:
            m &= c0[k]
        m &= fresh
        union[c["side"]] |= m
        p = (po if c["side"] == "over" else pu)[m]
        won = (ow == 1) if c["side"] == "over" else (ow == 0)
        n = int(m.sum())
        roi = float(p.mean()) if n else None
        lb = lower_bound(p, nights[m], rng) if n else None
        if n and roi > 0 and n >= 100 and lb is not None and lb > 0:
            verdict = "promote"
        elif n and roi > 0:
            verdict = "keep"
        elif n:
            verdict = "drop"
        else:
            verdict = "no bets yet"
        rows.append({"stat": c["stat"], "side": c["side"], "when": c["when"], "fresh_bets": n,
                     "record": f"{int(won[m].sum())}-{int((~won)[m].sum())}",
                     "roi_pct": None if roi is None else round(100 * roi, 1),
                     "roi_lower90_pct": None if lb is None else round(100 * lb, 1), "verdict": verdict})
    pp = np.concatenate([po[union["over"]], pu[union["under"]]])
    pn = np.concatenate([nights[union["over"]], nights[union["under"]]])
    pooled = {"bets": int(len(pp)),
              "roi_pct": round(100 * float(pp.mean()), 2) if len(pp) else None,
              "roi_lower90_pct": round(100 * lower_bound(pp, pn, rng), 2) if len(pp) else None}
    all_fresh = {"overs_roi_pct": round(100 * float(po[fresh].mean()), 2) if fresh.any() else None,
                 "unders_roi_pct": round(100 * float(pu[fresh].mean()), 2) if fresh.any() else None,
                 "bets": int(fresh.sum())}
    out = {"fresh_games_after": cutoff, "fresh_dates": [str(df["date"][fresh].min()), str(df["date"][fresh].max())]
           if fresh.any() else None, "all_fresh_bets": all_fresh, "pooled_watchlist": pooled,
           "candidates": sorted(rows, key=lambda r: -(r["roi_pct"] or -999))}
    json.dump(out, open(out_path, "w"), indent=1)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
