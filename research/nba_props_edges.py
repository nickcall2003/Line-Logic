"""
The edge search from "How to Identify Sports Betting Edges With AI", run on
this season's NBA player props: Kalshi prices at tip-off (both sides, real
asks plus Kalshi's taker fee), ESPN box scores for what was known before
each game.

  1. join odds and stats on game + ESPN player ID; report what didn't match
  2. features use only games before this one; spread/total are the closing
     numbers ESPN lists, known at tip
  3. split by date: search the first two thirds, hide the last third
  4. every situation (rest, spread, total, home/away, form, minutes, line vs
     average, price, market depth/spread) alone and in pairs, per stat, over
     and under, at the real price
  5. keep ideas with ROI >= 5% on 150+ bets; count everything tried
  6. open the hidden third once; drop anything that lost
  7. nudge every threshold; drop anything that breaks
  8. take out the best player, then the best night; drop anything that breaks
  9. 100 fake seasons where every price is fair; run 3-8 on each
 10. report the survivors

Usage: python nba_props_edges.py DATA_DIR OUT_JSON
"""
from __future__ import annotations

import itertools
import json
import re
import sys
import unicodedata

import numpy as np
import pandas as pd

MIN_BETS = 150
MIN_ROI = 0.05
FEE = 0.07              # Kalshi taker fee: 0.07 x P x (1 - P) per contract
RNG = np.random.default_rng(7)


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]", "", s.replace("-", " ").replace(".", ""))
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b", "", s)
    return " ".join(s.split())


ABBR = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}


def load(data):
    odds = pd.read_csv(f"{data}/odds.csv")
    stats = pd.read_csv(f"{data}/stats.csv")
    games = pd.read_csv(f"{data}/espn_games.csv")
    stats["team"] = stats["team"].map(lambda x: ABBR.get(x, x))
    stats["start"] = pd.to_datetime(stats["start_utc"], utc=True)
    stats["pra"] = stats[["pts", "reb", "ast"]].sum(axis=1, min_count=3)
    stats = stats.sort_values(["athlete_id", "start"])
    return odds, stats, games


def player_features(stats):
    """Per player-game, what was known before tip: rolling means of earlier games."""
    out = []
    for aid, g in stats.groupby("athlete_id", sort=False):
        g = g.sort_values("start").copy()
        played = g["min"].fillna(0) > 0
        g = g[played]
        for col in ("pts", "reb", "ast", "3pm", "pra", "min"):
            s = g[col].astype(float)
            g[f"{col}_avg"] = s.shift(1).expanding().mean()
            g[f"{col}_l5"] = s.shift(1).rolling(5, min_periods=3).mean()
        g["gp_before"] = np.arange(len(g))
        g["rest_days"] = g["start"].diff().dt.total_seconds() / 86400.0
        g["start_rate"] = g["starter"].shift(1).expanding().mean()
        out.append(g)
    return pd.concat(out)


def build(data):
    odds, stats, games = load(data)
    feats = player_features(stats)
    rep = {"odds_rows": int(len(odds)), "stats_rows": int(len(stats))}
    odds = odds[odds["result"].isin(["yes", "no"])].copy()
    odds["team_k"] = odds["team_k"].map(lambda x: ABBR.get(x, x))
    odds["nname"] = odds["player"].map(norm)
    feats["nname"] = feats["name"].map(norm)
    feats["game_id"] = feats["game_id"].astype(str)
    odds["game_id"] = odds["game_id"].astype(str)
    key = feats.set_index(["game_id", "nname"])
    # by exact normalized name within the game; then by last name + first initial within the game
    feats["ln_fi"] = feats["nname"].map(lambda s: (s.split()[-1] + "_" + s[0]) if s else "")
    odds["ln_fi"] = odds["nname"].map(lambda s: (s.split()[-1] + "_" + s[0]) if s else "")
    m1 = odds.merge(feats, on=["game_id", "nname"], how="left", suffixes=("", "_s"))
    miss = m1["athlete_id"].isna()
    if miss.any():
        alt = odds[miss.values].merge(feats.drop(columns=["nname"]), on=["game_id", "ln_fi"], how="left",
                                      suffixes=("", "_s"))
        m1 = pd.concat([m1[~miss], alt], ignore_index=True)
    rep["matched"] = int(m1["athlete_id"].notna().sum())
    rep["unmatched"] = int(m1["athlete_id"].isna().sum())
    rep["unmatched_examples"] = sorted(m1.loc[m1["athlete_id"].isna(), "player"].dropna().unique().tolist())[:25]
    df = m1[m1["athlete_id"].notna()].copy()
    # DNP: Kalshi settles to a fair price, not a bet; the stats row exists only if he played
    df = df[df["min"].fillna(0) > 0]
    g = games.copy()
    g["game_id"] = g["game_id"].astype(str)
    g["home"] = g["home"].map(lambda x: ABBR.get(x, x))
    df = df.merge(g[["game_id", "home_spread", "total"]].rename(columns={"home": "home_team"}), on="game_id",
                  how="left")
    df["team_spread"] = np.where(df["home"] == 1, df["home_spread"], -df["home_spread"])
    df["date"] = pd.to_datetime(df["start_utc"], utc=True).dt.tz_convert("US/Eastern").dt.date
    # prices: buy Over at the yes ask, Under at the no ask (1 - yes bid); plus the fee
    df = df[(df["yes_ask"] > 0.01) & (df["yes_ask"] < 0.99) & (df["yes_bid"] > 0.01) & (df["yes_bid"] < 0.99)]
    df["mid"] = (df["yes_bid"] + df["yes_ask"]) / 2
    df["qspread"] = df["yes_ask"] - df["yes_bid"]
    df["avg"] = df.apply(lambda r: r.get(f"{r['stat']}_avg"), axis=1)
    df["l5"] = df.apply(lambda r: r.get(f"{r['stat']}_l5"), axis=1)
    df = df[df["gp_before"] >= 3]
    # one line per player-stat-game: the main line (price nearest 50/50)
    df["dist"] = (df["mid"] - 0.5).abs()
    df["depth"] = df.groupby(["game_id", "athlete_id", "stat"])["ticker"].transform("count")
    df = df.sort_values("dist").drop_duplicates(["game_id", "athlete_id", "stat"]).copy()
    df = df[(df["mid"] >= 0.2) & (df["mid"] <= 0.8)]
    df["over_won"] = (df["result"] == "yes").astype(int)
    rep["bets_after_filters"] = int(len(df))
    return df.reset_index(drop=True), rep


def cost(p):
    return p + FEE * p * (1 - p)


def profits(df, over_won):
    """Per-bet profit per $1 staked, both sides, at the real price."""
    co, cu = cost(df["yes_ask"].values), cost(1 - df["yes_bid"].values)
    po = np.where(over_won == 1, 1.0 - co, -co) / co
    pu = np.where(over_won == 0, 1.0 - cu, -cu) / cu
    return po, pu


def conditions(df, nudge=0):
    """Named boolean masks. nudge = -1 / 0 / +1 moves every threshold a step."""
    n = nudge
    ts, tot = df["team_spread"], df["total"]
    ratio = df["line"] / df["avg"].replace(0, np.nan)
    form = df["l5"] / df["avg"].replace(0, np.nan)
    mtr = df["min_l5"] / df["min_avg"].replace(0, np.nan)
    tq = tot.quantile([1 / 3, 2 / 3]).values
    c = {
        "home": df["home"] == 1, "away": df["home"] == 0,
        f"fav_big{7 + n}+": ts <= -(7 + n), f"fav_mid{3 + n}-{7 + n}": (ts < -(3 + n)) & (ts > -(7 + n)),
        f"dog_mid{3 + n}+": ts >= (3 + n), f"dog_big{7 + n}+": ts >= (7 + n), "pickem": ts.abs() <= 3,
        "total_hi": tot >= tq[1] + n, "total_lo": tot <= tq[0] + n,
        "b2b": df["rest_days"] <= 1.5, "rest2+": df["rest_days"] >= 2.5 + 0.5 * n,
        f"line>{115 + 5 * n}%avg": ratio >= 1.15 + 0.05 * n, f"line<{85 + 5 * n}%avg": ratio <= 0.85 + 0.05 * n,
        "line~avg": (ratio > 0.92 + 0.02 * n) & (ratio < 1.08 + 0.02 * n),
        f"cold_l5<{85 + 5 * n}%": form <= 0.85 + 0.05 * n, f"hot_l5>{115 + 5 * n}%": form >= 1.15 + 0.05 * n,
        "min_up": mtr >= 1.08 + 0.02 * n, "min_down": mtr <= 0.92 + 0.02 * n,
        "starter": df["start_rate"] >= 0.8, "bench": df["start_rate"] <= 0.2,
        f"over_px<{40 + 5 * n}": df["yes_ask"] < 0.40 + 0.05 * n, f"over_px>{60 + 5 * n}": df["yes_ask"] > 0.60 + 0.05 * n,
        f"tight_mkt<={2 + n}c": df["qspread"] <= 0.02 + 0.01 * n, f"wide_mkt>={5 + n}c": df["qspread"] >= 0.05 + 0.01 * n,
        f"deep_ladder>={5 + n}": df["depth"] >= 5 + n, f"thin_ladder<={2 + n}": df["depth"] <= 2 + n,
    }
    return {k: v.fillna(False).values.astype(bool) for k, v in c.items()}


def base_names(cond_names):
    """Map a nudged name to its family so nudges line up (fav7+ ~ fav6+ ~ fav8+)."""
    return [re.sub(r"[\d.]+", "#", k) for k in cond_names]


def ideas(df, conds):
    """Every idea: stat (5 + any) x side (2) x (one condition or a pair)."""
    stats = ["pts", "reb", "ast", "3pm", "pra", "any"]
    names = list(conds)
    singles = [(a,) for a in names]
    pairs = [p for p in itertools.combinations(names, 2)]
    out = []
    smask = {s: (df["stat"].values == s) if s != "any" else np.ones(len(df), bool) for s in stats}
    for s in stats:
        for side in ("over", "under"):
            for combo in singles + pairs:
                m = smask[s].copy()
                for k in combo:
                    m &= conds[k]
                out.append(((s, side, combo), m))
    return out


def evaluate(idea_list, po, pu, rows=None):
    """n, ROI per idea (optionally on a row subset)."""
    res = []
    for (s, side, combo), m in idea_list:
        mm = m if rows is None else (m & rows)
        n = int(mm.sum())
        if n == 0:
            res.append((0, 0.0)); continue
        p = (po if side == "over" else pu)[mm]
        res.append((n, float(p.mean())))
    return res


def family(key):
    s, side, combo = key
    return (s, side, tuple(sorted(base_names(combo))))


def prepare(df):
    """Everything that doesn't depend on outcomes: idea masks, the date split,
    the nudged condition sets."""
    c0 = conditions(df, 0)
    base = ideas(df, c0)
    dates = np.array(sorted(df["date"].unique()))
    cut = dates[int(len(dates) * 2 / 3)]
    search = df["date"].values < cut
    nudged = {}
    for nd in (-1, 1):
        cn = conditions(df, nd)
        nudged[nd] = (cn, {re.sub(r"[\d.]+", "#", k): k for k in cn})
    smask = {s: (df["stat"].values == s) for s in df["stat"].unique()}
    return {"c0": c0, "base": base, "search": search, "hold": ~search, "cut": str(cut), "nudged": nudged,
            "smask": smask}


def run_pipeline(df, over_won, P, report=False):
    """Steps 3-8 on one season (real or fake). Returns stage counts (and survivors)."""
    po, pu = profits(df, over_won)
    base, search, hold = P["base"], P["search"], P["hold"]
    ev = evaluate(base, po, pu, search)
    found, seen = [], set()
    for i, (n, r) in enumerate(ev):
        if n >= MIN_BETS and r >= MIN_ROI:
            key = (base[i][0][1], hash(base[i][1].tobytes()))
            if key in seen:
                continue                 # the same bets as an idea already kept (e.g. 'any' = one stat)
            seen.add(key)
            found.append(i)
    stage = {"tried": len(base), "looked_like_edge": len(found)}
    evh = {i: evaluate([base[i]], po, pu, hold)[0] for i in found}
    held = [i for i in found if evh[i][0] > 0 and evh[i][1] > 0]
    stage["won_on_new_games"] = len(held)
    survive = []
    for i in held:
        (s, side, combo), _ = base[i]
        ok = True
        for nd, (cn, fam_map) in P["nudged"].items():
            m = np.ones(len(df), bool) if s == "any" else P["smask"][s].copy()
            for k in combo:
                fk = re.sub(r"[\d.]+", "#", k)
                m &= cn[fam_map[fk]] if fk in fam_map else P["c0"][k]
            p = (po if side == "over" else pu)[m]
            if len(p) < MIN_BETS // 2 or p.mean() <= 0:
                ok = False
                break
        if ok:
            survive.append(i)
    stage["survived_nudge"] = len(survive)
    final = []
    for i in survive:
        (s, side, combo), m = base[i]
        p = (po if side == "over" else pu)
        sub = df[m]
        pp = p[m]
        by_player = pd.Series(pp).groupby(sub["athlete_id"].values).sum()
        by_night = pd.Series(pp).groupby(sub["date"].values).sum()
        drop_p = sub["athlete_id"].values != by_player.idxmax()
        if pp[drop_p].mean() <= 0:
            continue
        drop_n = sub["date"].values != by_night.idxmax()
        if pp[drop_p & drop_n].mean() <= 0:
            continue
        final.append(i)
    stage["survived_losing_best"] = len(final)
    if not report:
        return stage
    out = []
    for i in final:
        (s, side, combo), m = base[i]
        p = (po if side == "over" else pu)
        won = (over_won == 1) if side == "over" else (over_won == 0)
        ns, rs = evaluate([base[i]], po, pu, search)[0]
        nh, rh = evh[i]
        out.append({"stat": s, "side": side, "when": list(combo),
                    "search": {"bets": ns, "roi_pct": round(100 * rs, 1),
                               "record": f"{int(won[m & search].sum())}-{int((~won)[m & search].sum())}"},
                    "hidden": {"bets": nh, "roi_pct": round(100 * rh, 1),
                               "record": f"{int(won[m & hold].sum())}-{int((~won)[m & hold].sum())}"}})
    out.sort(key=lambda x: -x["hidden"]["roi_pct"])
    return stage, out


def main():
    data, out_path = sys.argv[1], sys.argv[2]
    df, rep = build(data)
    over_won = df["over_won"].values
    po, pu = profits(df, over_won)
    rep["all_overs_roi_pct"] = round(100 * float(po.mean()), 2)
    rep["all_unders_roi_pct"] = round(100 * float(pu.mean()), 2)
    by_stat = {}
    for s in sorted(df["stat"].unique()):
        m = df["stat"].values == s
        by_stat[s] = {"bets": int(m.sum()), "overs_roi": round(100 * float(po[m].mean()), 2),
                      "unders_roi": round(100 * float(pu[m].mean()), 2),
                      "over_hit_pct": round(100 * float(over_won[m].mean()), 1),
                      "avg_over_price": round(float(df["yes_ask"].values[m].mean()), 3)}
    rep["by_stat"] = by_stat
    rep["date_range"] = [str(df["date"].min()), str(df["date"].max())]
    P = prepare(df)
    rep["split_date"] = P["cut"]
    stage, survivors = run_pipeline(df, over_won, P, report=True)
    rep["real"] = stage
    rep["survivors"] = survivors
    # 9. fake seasons: every price fair (outcome drawn at the no-vig mid), same search
    fake = []
    mid = df["mid"].values
    for k in range(int(sys.argv[3]) if len(sys.argv) > 3 else 100):
        ow = (RNG.random(len(df)) < mid).astype(int)
        fake.append(run_pipeline(df, ow, P))
        if k % 10 == 9:
            print("fake", k + 1, flush=True)
    rep["fake_avg"] = {k: round(float(np.mean([f[k] for f in fake])), 1) for k in fake[0]}
    rep["fake_seasons"] = len(fake)
    json.dump(rep, open(out_path, "w"), indent=1, default=str)
    print(json.dumps({k: v for k, v in rep.items() if k != "survivors"}, indent=1, default=str))
    print("survivors:", len(survivors))
    for s in survivors[:20]:
        print(s)


if __name__ == "__main__":
    main()
