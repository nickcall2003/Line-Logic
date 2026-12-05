"""
refresh_nfl_stats.py
--------------------
Computes team offensive / defensive EPA-per-play from nflverse play-by-play and
writes nfl_stats.json for the NFL model.

EPA/play is the single most predictive public team-strength signal in the NFL.
We aggregate scrimmage plays (pass + run): a team's offense EPA/play, and the
EPA/play its defense ALLOWS. net = off - def_allowed.

Data: the nflverse release files are downloaded directly (parquet, CSV
fallback). The old nfl_data_py path broke for the 2026 season with
"NameError: name 'Error' is not defined", which left the live NFL model on an
85-day-old, 11-team file all season.

Early-season stability: until a team has ~6 games, its numbers are blended with
last season's (regressed halfway to the mean), weighted by plays.

Run OFFLINE (GitHub Actions) and commit the JSON.
Setup:  pip install pandas pyarrow httpx
Run:    python refresh_nfl_stats.py
"""
from __future__ import annotations
import io
import os
import json
import datetime as dt
import unicodedata

PBP_URLS = [
    "https://github.com/nflverse/nflverse-data/releases/download/pbp/play_by_play_{y}.parquet",
    "https://github.com/nflverse/nflverse-data/releases/download/pbp/play_by_play_{y}.csv.gz",
]
PRIOR_PLAYS = float(os.environ.get("NFL_PRIOR_PLAYS", "400"))   # ~6 games of plays
PRIOR_REGRESS = 0.5


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(c for c in s.lower() if c.isalnum())


def _season() -> int:
    today = dt.date.today()
    return today.year if today.month >= 8 else today.year - 1


def load_pbp(year: int):
    """Scrimmage plays for a season: posteam, defteam, epa, week, game_id."""
    import httpx
    import pandas as pd
    cols = ["game_id", "week", "posteam", "defteam", "epa", "play_type",
            "home_team", "away_team", "game_date", "season_type"]
    last = None
    for tmpl in PBP_URLS:
        url = tmpl.format(y=year)
        try:
            r = httpx.get(url, follow_redirects=True, timeout=180.0)
            r.raise_for_status()
            if url.endswith(".parquet"):
                df = pd.read_parquet(io.BytesIO(r.content))
            else:
                df = pd.read_csv(io.BytesIO(r.content), compression="gzip", low_memory=False)
            df = df[[c for c in cols if c in df.columns]]
            df = df[df["epa"].notna() & df["play_type"].isin(["pass", "run"])]
            print(f"[nfl] {year}: {len(df)} scrimmage plays from {url.rsplit('/', 1)[-1]}")
            return df
        except Exception as e:
            last = e
            print(f"[nfl] {url} failed: {e}")
    raise RuntimeError(f"no play-by-play for {year}: {last}")


def team_epa(pbp):
    """{team: (off_epa, def_epa_allowed, off_plays, def_plays)}"""
    off = pbp.groupby("posteam")["epa"].agg(["mean", "count"])
    deff = pbp.groupby("defteam")["epa"].agg(["mean", "count"])
    out = {}
    for t in off.index:
        if not t or str(t) == "nan":
            continue
        d = deff.loc[t] if t in deff.index else None
        out[str(t)] = (float(off.loc[t, "mean"]), float(d["mean"]) if d is not None else None,
                       int(off.loc[t, "count"]), int(d["count"]) if d is not None else 0)
    return out


def blend(cur, prior, lg_off, lg_def, prior_plays=None):
    """Blend current-season EPA with last season's (regressed to the mean),
    weighted by plays, so a team 2 games in isn't judged on 120 snaps."""
    pp = PRIOR_PLAYS if prior_plays is None else prior_plays
    teams = {}
    for t, (o, d, no, nd) in cur.items():
        if d is None:
            d, nd = lg_def, 0
        po, pd_ = lg_off, lg_def
        if prior and t in prior and prior[t][1] is not None:
            po = lg_off + (prior[t][0] - lg_off) * (1 - PRIOR_REGRESS)
            pd_ = lg_def + (prior[t][1] - lg_def) * (1 - PRIOR_REGRESS)
        wo = no / (no + pp) if (no + pp) else 1.0
        wd = nd / (nd + pp) if (nd + pp) else 1.0
        bo = wo * o + (1 - wo) * po
        bd = wd * d + (1 - wd) * pd_
        teams[_norm(t)] = {"name": t, "off_epa": round(bo, 4), "def_epa": round(bd, 4),
                           "net_epa": round(bo - bd, 4), "plays": no,
                           "raw_off_epa": round(o, 4), "raw_def_epa": round(d, 4)}
    return teams


def build(year=None) -> dict:
    year = int(year or os.environ.get("NFL_SEASON") or _season())
    pbp = load_pbp(year)
    if "season_type" in pbp.columns:
        pbp = pbp[pbp["season_type"].isin(["REG", "POST"])]
    cur = team_epa(pbp)
    prior = None
    try:
        prior = team_epa(load_pbp(year - 1))
    except Exception as e:
        print(f"[nfl] prior season unavailable: {e}")
    lg_off = float(pbp["epa"].mean())
    lg_def = lg_off
    teams = blend(cur, prior, lg_off, lg_def)
    data = {"season": year, "updated": dt.datetime.utcnow().isoformat() + "Z",
            "source": "nflverse pbp", "prior_plays": PRIOR_PLAYS,
            "lg_off": round(lg_off, 4), "lg_def": round(lg_def, 4), "teams": teams}
    with open(os.environ.get("NFL_STATS_PATH", "nfl_stats.json"), "w") as f:
        json.dump(data, f, indent=2)
    print(f"[nfl] wrote {len(teams)} teams for {year} (lg epa={lg_off:.3f})")
    for t in sorted(teams.values(), key=lambda x: x["net_epa"], reverse=True)[:5]:
        print(f"   {t['name']:5} off={t['off_epa']:+.3f} def={t['def_epa']:+.3f} net={t['net_epa']:+.3f}")
    return data


if __name__ == "__main__":
    build()
