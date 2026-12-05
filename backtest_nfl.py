"""
backtest_nfl.py — walk-forward test of the NFL EPA model.

For every 2025 and 2026 NFL game, rebuild team EPA from ONLY the plays before
that week (blended with the prior season), project the margin, and grade it
against (a) the closing spread in nflverse's games file and (b) the opening
spread Line Logic graded live (joined on the ESPN game id). Prints a table per
variant. Run on GitHub Actions: Run analysis script -> backtest_nfl.py
"""
import io
import json
import math
import httpx
import pandas as pd
import refresh_nfl_stats as R

GAMES = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
ROWS = "https://www.thelinelogic.com/api/ats/rows?sport=nfl"


def grade(pred, line_home_margin, actual):
    """line_home_margin: market's expected home margin. Side = home if model
    expects more. Returns 'cover'/'no'/'push'/None."""
    e = pred - line_home_margin
    if e == 0:
        return None
    d = actual - line_home_margin
    if d == 0:
        return "push"
    return "cover" if (d > 0) == (e > 0) else "no"


def summarize(name, recs):
    cov = sum(1 for r in recs if r["res"] == "cover")
    no = sum(1 for r in recs if r["res"] == "no")
    n = len(recs)
    if not n:
        print(f"{name:34s} n=0")
        return
    mae = sum(abs(r["act"] - r["pred"]) for r in recs) / n
    maem = sum(abs(r["act"] - r["mkt"]) for r in recs) / n
    xs = [r["pred"] - r["mkt"] for r in recs]
    ys = [r["act"] - r["mkt"] for r in recs]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs) or 1
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    big = [r for r in recs if abs(r["pred"] - r["mkt"]) >= 3]
    bc = sum(1 for r in big if r["res"] == "cover")
    bn = sum(1 for r in big if r["res"] == "no")
    print(f"{name:34s} n={n:4d} ATS {cov}-{no} {100*cov/max(1,cov+no):5.1f}% "
          f"u={cov*0.909-no:+7.2f} MAE {mae:5.2f} (mkt {maem:5.2f}) slope {slope:+.2f} "
          f"| gap>=3: {bc}-{bn} {100*bc/max(1,bc+bn):.1f}%")


def main():
    games = pd.read_csv(io.BytesIO(httpx.get(GAMES, follow_redirects=True, timeout=120).content))
    games = games[games["season"].isin([2025, 2026]) & games["home_score"].notna()]
    import time
    rows = {}
    for _ in range(12):
        try:
            rows = httpx.get(ROWS, timeout=60).json()
            if "rows" in rows:
                break
        except Exception:
            pass
        time.sleep(20)
    live = {str(r[1]): dict(zip(rows["cols"], r)) for r in rows["rows"]}
    print(f"games with results: {len(games)}, live graded rows: {len(live)}")
    pbp = {y: R.load_pbp(y) for y in (2024, 2025, 2026)}
    for y in pbp:
        if "season_type" in pbp[y].columns:
            pbp[y] = pbp[y][pbp[y]["season_type"].isin(["REG", "POST"])]

    variants = [("prior400_hfa2.0", 400, 2.0, 63), ("prior0_hfa2.0", 0, 2.0, 63),
                ("prior800_hfa2.0", 800, 2.0, 63), ("prior400_hfa1.5", 400, 1.5, 63),
                ("prior400_hfa1.5_plays55", 400, 1.5, 55)]
    out = {v[0]: {"close": [], "open": []} for v in variants}
    for season in (2025, 2026):
        prior = R.team_epa(pbp[season - 1])
        P = pbp[season]
        gs = games[games["season"] == season]
        for wk in sorted(gs["week"].unique()):
            train = P[P["week"] < wk]
            if len(train) == 0:
                cur = {}
            else:
                cur = R.team_epa(train)
            lg = float(train["epa"].mean()) if len(train) else float(pbp[season - 1]["epa"].mean())
            for name, pp, hfa, plays in variants:
                # teams with no plays yet: start from prior only
                c2 = dict(cur)
                for t in prior:
                    c2.setdefault(t, (lg, lg, 0, 0))
                T = R.blend(c2, prior, lg, lg, prior_plays=pp)
                for _, g in gs[gs["week"] == wk].iterrows():
                    h, a = T.get(R._norm(g["home_team"])), T.get(R._norm(g["away_team"]))
                    if not h or not a:
                        continue
                    neutral = str(g.get("location", "")).lower() == "neutral"
                    pred = (h["net_epa"] - a["net_epa"]) * plays + (0 if neutral else hfa)
                    act = float(g["home_score"]) - float(g["away_score"])
                    if not pd.isna(g.get("spread_line")):
                        mkt = float(g["spread_line"])          # nfldata: + = home favored
                        out[name]["close"].append({"pred": pred, "mkt": mkt, "act": act,
                                                   "res": grade(pred, mkt, act)})
                    lr = live.get(str(int(g["espn"]))) if not pd.isna(g.get("espn")) else None
                    if lr and lr.get("open") is not None:
                        mkt = -float(lr["open"])
                        out[name]["open"].append({"pred": pred, "mkt": mkt, "act": float(lr["actual"]),
                                                  "res": grade(pred, mkt, float(lr["actual"]))})
    # the live model on the same rows
    lv = [{"pred": r["model"], "mkt": -r["open"], "act": r["actual"],
           "res": grade(r["model"], -r["open"], r["actual"])} for r in live.values()]
    print("\n=== vs Line Logic's graded openers (2026) ===")
    summarize("LIVE model (as graded)", lv)
    for name in out:
        summarize(name, out[name]["open"])
    print("\n=== vs nflverse closing spread (2025 + 2026) ===")
    for name in out:
        summarize(name, out[name]["close"])
    for name in out:
        recs26 = [r for r in out[name]["close"]][-200:]
    print("done")


if __name__ == "__main__":
    main()
