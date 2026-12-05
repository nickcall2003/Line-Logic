"""
backtest_soccer.py — can the soccer model call draws, and does a real goals
model add anything over the market?

Data: football-data.co.uk season CSVs (results + 1X2 odds, incl. Pinnacle
closing). Leagues: EPL, La Liga, Bundesliga, Serie A, Ligue 1, Eredivisie,
Championship. Seasons 2022-23 .. 2025-26 (current, partial).

1. Market draw calibration: actual draw rate vs the de-vigged closing draw
   probability, by how even the match is.
2. Pick rules for a 3-way "who wins (or draw)" call: argmax vs "call the draw
   when the match is close" — accuracy, chosen on 2022-24, tested on 2024-26.
3. A walk-forward Dixon-Coles goals model (attack/defence + home edge, time-
   decayed, refit weekly on prior matches only): log-loss vs the market, draw
   calibration, and value bets at the best pre-match price vs the close.
Run: Actions -> Run analysis script -> backtest_soccer.py (packages: httpx pandas)
"""
import io
import math
import datetime as dt
import httpx
import pandas as pd

LEAGUES = {"E0": "EPL", "SP1": "La Liga", "D1": "Bundesliga", "I1": "Serie A",
           "F1": "Ligue 1", "N1": "Eredivisie", "E1": "Championship"}
SEASONS = ["2223", "2324", "2425", "2526"]
URL = "https://www.football-data.co.uk/mmz4281/{s}/{l}.csv"
XI = 0.0019          # time-decay per day (Dixon-Coles' value)
RHO = -0.10          # low-score dependence


def load():
    frames = []
    for s in SEASONS:
        for l in LEAGUES:
            try:
                r = httpx.get(URL.format(s=s, l=l), timeout=60, follow_redirects=True)
                df = pd.read_csv(io.StringIO(r.content.decode("latin-1")), on_bad_lines="skip")
                df["League"], df["Season"] = l, s
                frames.append(df)
            except Exception as e:
                print("skip", s, l, e)
    df = pd.concat(frames, ignore_index=True)
    df = df[df["FTHG"].notna() & df["FTAG"].notna()].copy()
    df["Date"] = pd.to_datetime(df["Date"], dayfirst=True, errors="coerce")
    df = df[df["Date"].notna()].sort_values("Date").reset_index(drop=True)

    def col(*names):
        for n in names:
            if n in df.columns:
                return df[n]
        return pd.Series([float("nan")] * len(df))
    # closing (Pinnacle close, else avg close, else B365)
    ch, cd, ca = col("PSCH", "AvgCH", "B365CH"), col("PSCD", "AvgCD", "B365CD"), col("PSCA", "AvgCA", "B365CA")
    oh, od, oa = col("B365H", "AvgH"), col("B365D", "AvgD"), col("B365A", "AvgA")
    bh, bd, ba = col("MaxH", "BbMxH", "B365H"), col("MaxD", "BbMxD", "B365D"), col("MaxA", "BbMxA", "B365A")
    df["cH"], df["cD"], df["cA"] = ch, cd, ca
    df["oH"], df["oD"], df["oA"] = oh, od, oa
    df["bH"], df["bD"], df["bA"] = bh, bd, ba
    df = df[df[["cH", "cD", "cA"]].notna().all(axis=1)]
    inv = 1 / df[["cH", "cD", "cA"]]
    s = inv.sum(axis=1)
    df["mH"], df["mD"], df["mA"] = inv["cH"] / s, inv["cD"] / s, inv["cA"] / s
    df["res"] = ["H" if h > a else "A" if a > h else "D" for h, a in zip(df.FTHG, df.FTAG)]
    print(f"matches with closing odds: {len(df)}  draw rate {100*(df.res=='D').mean():.1f}%")
    return df


def draw_calibration(df):
    print("\n== 1. Market draw calibration (de-vigged close) ==")
    df = df.copy()
    df["gap"] = (df.mH - df.mA).abs()
    bins = [0, .05, .10, .20, .35, .6, 1.0]
    df["gb"] = pd.cut(df.gap, bins)
    g = df.groupby("gb", observed=True).agg(n=("res", "size"), mkt_draw=("mD", "mean"),
                                            act_draw=("res", lambda r: (r == "D").mean()))
    for k, r in g.iterrows():
        print(f"  |pH-pA| {str(k):12s} n={int(r.n):5d}  market draw {100*r.mkt_draw:5.1f}%  actual {100*r.act_draw:5.1f}%")
    for lg in LEAGUES:
        sub = df[df.League == lg]
        if len(sub):
            print(f"  {LEAGUES[lg]:12s} n={len(sub):5d} market draw {100*sub.mD.mean():5.1f}%  actual {100*(sub.res=='D').mean():5.1f}%")


def pick_rules(df):
    print("\n== 2. 3-way pick rules (accuracy) ==")
    train = df[df.Season.isin(["2223", "2324"])]
    test = df[df.Season.isin(["2425", "2526"])]

    def acc(d, gap_max=None, dmin=None):
        ok = 0
        nd = 0
        for h, dr, a, res in zip(d.mH, d.mD, d.mA, d.res):
            pick = max((h, "H"), (dr, "D"), (a, "A"))[1]
            if gap_max is not None and abs(h - a) <= gap_max and dr >= dmin:
                pick = "D"
            nd += pick == "D"
            ok += pick == res
        return ok / len(d), nd / len(d)
    base_tr, _ = acc(train)
    base_te, _ = acc(test)
    print(f"  argmax (draws only when likeliest): train {100*base_tr:.2f}%  test {100*base_te:.2f}%")
    best = None
    for gm in (0.02, 0.04, 0.06, 0.08, 0.10):
        for dm in (0.26, 0.28, 0.30, 0.32):
            a_tr, f_tr = acc(train, gm, dm)
            if best is None or a_tr > best[0]:
                best = (a_tr, gm, dm, f_tr)
    a_te, f_te = acc(test, best[1], best[2])
    print(f"  best close-match draw rule on train: |pH-pA|<={best[1]} & pD>={best[2]} -> train {100*best[0]:.2f}% "
          f"(draw calls {100*best[3]:.1f}%) | TEST {100*a_te:.2f}% (draw calls {100*f_te:.1f}%)")


def fit_dc(hist, ref_date):
    """Maher/Dixon-Coles attack-defence fit by iterative scaling, time-decayed."""
    teams = pd.unique(pd.concat([hist.HomeTeam, hist.AwayTeam]))
    a = {t: 1.0 for t in teams}
    d = {t: 1.0 for t in teams}
    w = [math.exp(-XI * (ref_date - x).days) for x in hist.Date]
    H, A, HG, AG = list(hist.HomeTeam), list(hist.AwayTeam), list(hist.FTHG), list(hist.FTAG)
    gamma = 1.3
    for _ in range(25):
        num_a = {t: 0.0 for t in teams}; den_a = {t: 0.0 for t in teams}
        num_d = {t: 0.0 for t in teams}; den_d = {t: 0.0 for t in teams}
        for wi, h, aw, hg, ag in zip(w, H, A, HG, AG):
            num_a[h] += wi * hg; den_a[h] += wi * d[aw] * gamma
            num_a[aw] += wi * ag; den_a[aw] += wi * d[h]
            num_d[aw] += wi * hg; den_d[aw] += wi * a[h] * gamma
            num_d[h] += wi * ag; den_d[h] += wi * a[aw]
        for t in teams:
            if den_a[t] > 0:
                a[t] = (num_a[t] + 0.5) / (den_a[t] + 0.5)     # light shrink to 1
            if den_d[t] > 0:
                d[t] = (num_d[t] + 0.5) / (den_d[t] + 0.5)
        m = sum(a.values()) / len(a)
        for t in teams:
            a[t] /= m
            d[t] *= m
        hn = sum(wi * hg for wi, hg in zip(w, HG))
        hd = sum(wi * a[h] * d[aw] for wi, h, aw in zip(w, H, A))
        gamma = hn / hd if hd else gamma
    return a, d, gamma


def dc_probs(lh, la, rho=RHO, maxg=10):
    ph = pd_ = pa = 0.0
    for i in range(maxg):
        pi = math.exp(-lh) * lh ** i / math.factorial(i)
        for j in range(maxg):
            p = pi * math.exp(-la) * la ** j / math.factorial(j)
            if i == 0 and j == 0:
                p *= 1 - lh * la * rho
            elif i == 0 and j == 1:
                p *= 1 + lh * rho
            elif i == 1 and j == 0:
                p *= 1 + la * rho
            elif i == 1 and j == 1:
                p *= 1 - rho
            if i > j:
                ph += p
            elif i == j:
                pd_ += p
            else:
                pa += p
    s = ph + pd_ + pa
    return ph / s, pd_ / s, pa / s


def dc_walkforward(df):
    print("\n== 3. Walk-forward Dixon-Coles vs the market (2024-25 + 2025-26) ==")
    out = []
    test = df[df.Season.isin(["2425", "2526"])]
    for lg in LEAGUES:
        L = df[df.League == lg]
        T = test[test.League == lg]
        if T.empty:
            continue
        weeks = pd.date_range(T.Date.min().normalize(), T.Date.max().normalize() + pd.Timedelta(days=7), freq="7D")
        for ws in weeks:
            we = ws + pd.Timedelta(days=7)
            games = T[(T.Date >= ws) & (T.Date < we)]
            if games.empty:
                continue
            hist = L[(L.Date < ws) & (L.Date >= ws - pd.Timedelta(days=730))]
            if len(hist) < 150:
                continue
            a, d, gamma = fit_dc(hist, ws)
            for _, g in games.iterrows():
                if g.HomeTeam not in a or g.AwayTeam not in a:
                    continue
                # a/d are relative (mean attack = 1); scale by league base rates
                base_h = hist.FTHG.mean() / gamma
                base_a = hist.FTAG.mean()
                lh = a[g.HomeTeam] * d[g.AwayTeam] * gamma * base_h
                la = a[g.AwayTeam] * d[g.HomeTeam] * base_a
                ph, pdr, pa = dc_probs(lh, la)
                out.append(dict(league=lg, res=g.res, ph=ph, pd=pdr, pa=pa, mH=g.mH, mD=g.mD, mA=g.mA,
                                oH=g.oH, oD=g.oD, oA=g.oA, bH=g.bH, bD=g.bD, bA=g.bA,
                                cH=g.cH, cD=g.cD, cA=g.cA))
    R = pd.DataFrame(out)
    print(f"  predicted matches: {len(R)}")

    def ll(pH, pD, pA):
        s = 0.0
        for h, dr, a_, r in zip(pH, pD, pA, R.res):
            p = h if r == "H" else dr if r == "D" else a_
            s += -math.log(max(1e-9, p))
        return s / len(R)
    print(f"  log-loss  market {ll(R.mH, R.mD, R.mA):.4f}   DC model {ll(R.ph, R.pd, R.pa):.4f}")
    for w in (0.1, 0.2, 0.3, 0.5):
        bh = w * R.ph + (1 - w) * R.mH; bd = w * R.pd + (1 - w) * R.mD; ba = w * R.pa + (1 - w) * R.mA
        print(f"  blend {int(w*100)}% model: log-loss {ll(bh, bd, ba):.4f}")
    print(f"  mean draw prob: model {100*R.pd.mean():.1f}%  market {100*R.mD.mean():.1f}%  actual {100*(R.res=='D').mean():.1f}%")
    # value bets: model edge vs the best pre-match price; settle at that price
    for side, pcol, bcol, ccol in (("H", "ph", "bH", "cH"), ("D", "pd", "bD", "cD"), ("A", "pa", "bA", "cA")):
        for e in (0.03, 0.06):
            n = won = 0; units = 0.0; clv = 0
            for _, r in R.iterrows():
                price = r[bcol]
                if not price or price != price or price <= 1:
                    continue
                if r[pcol] - 1 / price >= e:
                    n += 1
                    if r.res == side:
                        won += 1; units += price - 1
                    else:
                        units -= 1
                    clv += price > r[ccol]
            if n:
                print(f"  value {side} edge>={int(e*100)}%: n={n:4d} win {100*won/n:5.1f}%  ROI {100*units/n:+6.1f}%  beat close {100*clv/n:5.1f}%")
    # draw calls from the model on close matches
    close = R[(R.ph - R.pa).abs() <= 0.06]
    print(f"  close matches (|pH-pA|<=6pt by model): n={len(close)} draw rate {100*(close.res=='D').mean():.1f}%  model draw {100*close.pd.mean():.1f}%")


if __name__ == "__main__":
    D = load()
    draw_calibration(D)
    pick_rules(D)
    dc_walkforward(D)
