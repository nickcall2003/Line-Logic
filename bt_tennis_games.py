"""
bt_tennis_games.py — does a player's serve profile add anything to game spreads
and total games once the market has priced the winner?

Walk-forward on ATP + WTA main-tour matches (tennis-data.co.uk results with
Pinnacle closing moneylines). For every completed match:
  * market win prob  = Pinnacle closing price, juice removed
  * profile model    = tennis_lines with each player's surface serve/return
                       numbers built ONLY from matches before that week
  * generic model    = the same anchor with a tour-average serve level: what
                       the moneyline alone implies (a stand-in for a book that
                       prices games off the match price)
Scored on the actual games: log-likelihood of the total and of the margin, and
a betting test where the "book" posts the generic model's fair line and we
take the side the profile model prefers when it disagrees by enough.

Run: Actions -> Run analysis script -> bt_tennis_games.py (packages: pandas openpyxl)
Args: optional years, e.g. "2023 2024 2025".
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sys
import unicodedata
import urllib.request
from collections import defaultdict

import tennis_lines as TL

YEARS = [int(y) for y in sys.argv[1:]] or [2023, 2024, 2025]
PROFILE_FROM = min(YEARS) - 4
UA = {"User-Agent": "Mozilla/5.0 (LineLogic backtest)"}


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def strip(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def key_full(name):
    """'Alex De Minaur' -> 'minaur|a'"""
    n = re.sub(r"\s+", " ", strip(name).lower().replace("-", " ")).strip()
    p = n.split()
    return f"{p[-1]}|{p[0][0]}" if len(p) >= 2 else None


def key_td(name):
    """tennis-data 'De Minaur A.' / 'Auger-Aliassime F.' -> 'minaur|a'"""
    n = re.sub(r"\s+", " ", strip(name).lower().replace("-", " ")).strip()
    toks = n.split()
    for i, t in enumerate(toks):
        if t.endswith(".") and i > 0:
            return f"{toks[i - 1]}|{t[0]}"
    return f"{toks[-2]}|{toks[-1][0]}" if len(toks) >= 2 else None


# ---------------------------------------------------------------- Sackmann serve stats
# This account's runners can't reach raw.githubusercontent / jsDelivr, but plain
# git clones work (see refresh-tennis-profiles.yaml), so clone the live mirror.
import subprocess

_ARC = "/tmp/sackarc"


def _clone(url, dest, sparse=None):
    if os.path.isdir(dest):
        return True
    try:
        if sparse:
            subprocess.run(["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", url, dest],
                           check=True, capture_output=True, timeout=600)
            subprocess.run(["git", "-C", dest, "sparse-checkout", "set"] + sparse,
                           check=True, capture_output=True, timeout=600)
        else:
            subprocess.run(["git", "clone", "--depth", "1", url, dest], check=True, capture_output=True, timeout=600)
        return True
    except Exception as e:
        print(f"[clone] {url} failed: {getattr(e, 'stderr', e)}")
        return False


def sackmann(tour, yr):
    _clone("https://github.com/Aneeshers/tennis-sackmann-archive", _ARC)
    p = os.path.join(_ARC, tour, f"{tour}_matches_{yr}.csv")
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def build_events(tour):
    """[(yyyymmdd, key, surface, sv_pts, sv_won, rt_pts, rt_won)] one per player-match."""
    ev = []
    for yr in range(PROFILE_FROM, max(YEARS) + 1):
        rows = sackmann(tour, yr)
        print(f"[sackmann] {tour} {yr}: {len(rows)} rows", flush=True)
        for r in rows:
            d = r.get("tourney_date")
            sf = r.get("surface") or ""
            w, l = key_full(r.get("winner_name")), key_full(r.get("loser_name"))
            wsv, wf, ws = fnum(r.get("w_svpt")), fnum(r.get("w_1stWon")), fnum(r.get("w_2ndWon"))
            lsv, lf, ls = fnum(r.get("l_svpt")), fnum(r.get("l_1stWon")), fnum(r.get("l_2ndWon"))
            if not (d and w and l and wsv and lsv) or None in (wf, ws, lf, ls):
                continue
            wwon, lwon = wf + ws, lf + ls
            ev.append((d, w, sf, wsv, wwon, lsv, lsv - lwon))
            ev.append((d, l, sf, lsv, lwon, wsv, wsv - wwon))
    ev.sort(key=lambda e: e[0])
    return ev


class Profiles:
    """Rolling per-player serve/return totals by surface, advanced in date order."""
    def __init__(self, events):
        self.ev, self.i = events, 0
        self.tot = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0]))

    def advance(self, before):
        while self.i < len(self.ev) and self.ev[self.i][0] < before:
            d, k, sf, svp, svw, rtp, rtw = self.ev[self.i]
            for s in (sf, "_all"):
                t = self.tot[k][s]
                t[0] += svp; t[1] += svw; t[2] += rtp; t[3] += rtw; t[4] += 1
            self.i += 1

    def prof(self, k):
        """Shape tennis_lines._rate expects: overall + surface dicts with w/l counts."""
        if k not in self.tot:
            return None
        def rates(t):
            return {"spw": t[1] / t[0] if t[0] else None, "rpw": t[3] / t[2] if t[2] else None,
                    "w": t[4], "l": 0}
        allr = rates(self.tot[k]["_all"])
        return {"overall": {"spw": allr["spw"], "rpw": allr["rpw"]},
                "matches": self.tot[k]["_all"][4],
                "surface": {s: rates(t) for s, t in self.tot[k].items() if s != "_all"}}


# ---------------------------------------------------------------- tennis-data results + odds
_MIRRORS = None


def _mirror_rows():
    """tennis-data.co.uk blocks the runners (403), so fall back to public git
    mirrors of its files: every CSV with the tennis-data columns, deduped."""
    global _MIRRORS
    if _MIRRORS is not None:
        return _MIRRORS
    import pandas as pd
    rows, seen = [], set()
    for url, dest, sparse in (("https://github.com/dagbolade/PL_prediction", "/tmp/m1", ["scrapers/tennis_scraper"]),
                              ("https://github.com/kaalvoetranger-88/st-habibies-bets", "/tmp/m2", None),
                              ("https://github.com/DanielSzakacs/wta_data", "/tmp/m3", None),
                              ("https://github.com/cristiarazvan/tennisML", "/tmp/m4", None)):
        if not _clone(url, dest, sparse):
            continue
        nfile = 0
        for root, _, files in os.walk(dest):
            if "/.git" in root:
                continue
            for fn in files:
                if not fn.lower().endswith((".csv", ".xlsx")):
                    continue
                fp = os.path.join(root, fn)
                try:
                    df = pd.read_csv(fp, low_memory=False) if fn.lower().endswith(".csv") else pd.read_excel(fp)
                except Exception:
                    continue
                cols = set(df.columns)
                if not {"Winner", "Loser", "Date", "W1", "L1"} <= cols or not ({"PSW", "PSL"} <= cols or {"AvgW", "AvgL"} <= cols):
                    continue
                nfile += 1
                try:
                    df["Date"] = pd.to_datetime(df["Date"], dayfirst=("/" in str(df["Date"].iloc[0]))).dt.strftime("%Y-%m-%d")
                except Exception:
                    continue
                wta = "Tier" in cols and "Series" not in cols      # tennis-data: WTA files say Tier, ATP Series
                for r in df.to_dict("records"):
                    # the same match appears in several mirrors, sometimes with the
                    # day and month swapped: same year + players + set scores = same match
                    def _n(v):
                        v = fnum(v)
                        return "" if v is None or math.isnan(v) else str(int(v))
                    k = (str(r.get("Date"))[:4], key_td(str(r.get("Winner"))), key_td(str(r.get("Loser"))),
                         _n(r.get("W1")), _n(r.get("L1")), _n(r.get("W2")), _n(r.get("L2")))
                    if k in seen:
                        continue
                    seen.add(k)
                    tier, ser = r.get("Tier"), r.get("Series")
                    has = lambda v: v is not None and str(v).strip() not in ("", "nan", "None")
                    r["_tour"] = "wta" if (has(tier) and not has(ser)) or (wta and not has(ser)) else "atp"
                    rows.append(r)
        print(f"[mirror] {url}: {nfile} files", flush=True)
    _MIRRORS = rows
    return rows


def tennis_data(tour, yr):
    import pandas as pd
    url = f"https://www.tennis-data.co.uk/{yr}{'w' if tour == 'wta' else ''}/{yr}.xlsx"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=60) as r:
            df = pd.read_excel(io.BytesIO(r.read()))
        print(f"[tennis-data] {tour} {yr}: {len(df)} rows", flush=True)
        return df.to_dict("records")
    except Exception as e:
        print(f"[tennis-data] {tour} {yr} failed: {e}; using git mirrors")
    out = [r for r in _mirror_rows() if r.get("_tour") == tour and str(r.get("Date"))[:4] == str(yr)]
    print(f"[mirror] {tour} {yr}: {len(out)} rows", flush=True)
    return out


def games(r, n):
    gw = gl = 0
    for i in range(1, n + 1):
        a, b = fnum(r.get(f"W{i}")), fnum(r.get(f"L{i}"))
        if a is None or b is None or math.isnan(a) or math.isnan(b):
            continue
        gw += int(a); gl += int(b)
    return gw, gl


def run():
    out = {"years": YEARS, "tours": {}}
    for tour in ("atp", "wta"):
        prof = Profiles(build_events(tour))
        rows = []
        for yr in YEARS:
            rows += tennis_data(tour, yr)
        rows = [r for r in rows if str(r.get("Comment", "")).strip().lower() == "completed"]
        rows.sort(key=lambda r: str(r.get("Date")))
        res = []
        for r in rows:
            psw, psl = fnum(r.get("PSW")), fnum(r.get("PSL"))
            if not psw or not psl or math.isnan(psw) or math.isnan(psl) or psw <= 1 or psl <= 1:
                psw, psl = fnum(r.get("AvgW")), fnum(r.get("AvgL"))
            if not psw or not psl or math.isnan(psw) or math.isnan(psl) or psw <= 1 or psl <= 1:
                continue
            bo = int(fnum(r.get("Best of")) or 3)
            sf = str(r.get("Surface") or "Hard").title()
            sf = sf if sf in ("Hard", "Clay", "Grass") else "Hard"
            date = str(r.get("Date"))[:10].replace("-", "")
            # Sackmann dates a match by its TOURNAMENT start, so stop 16 days
            # short: nothing from this event (this match's own serve numbers
            # included) can leak into the profile used to price it.
            import datetime as _dt
            cut = (_dt.date(int(date[:4]), int(date[4:6]), int(date[6:8])) - _dt.timedelta(days=16)).strftime("%Y%m%d")
            prof.advance(cut)
            kw, kl = key_td(str(r.get("Winner"))), key_td(str(r.get("Loser")))
            pw, pl = prof.prof(kw), prof.prof(kl)
            nw = (pw or {}).get("matches", 0); nl = (pl or {}).get("matches", 0)
            gw, gl = games(r, bo)
            if gw + gl < 12:
                continue
            slam = "grand slam" in str(r.get("Series", "")).lower()
            p_w = (1 / psw) / (1 / psw + 1 / psl)
            ml_w = (psw - 1) * 100 if psw >= 2 else -100 / (psw - 1)
            ml_l = (psl - 1) * 100 if psl >= 2 else -100 / (psl - 1)
            try:
                s_sum, known, _ = TL.serve_sum(pw, pl, tour, sf)
                tb = 10 if (slam and int(date[:4]) >= 2022) else 7
                a, b = TL.anchor(p_w, s_sum, bo, tb)
                dm = TL.match_dist(a, b, bo, tb)
                ga_, gb_ = TL.anchor(p_w, 2 * TL._tour_spw(tour, sf), bo, tb)
                dg = TL.match_dist(ga_, gb_, bo, tb)
            except Exception as e:
                continue
            res.append({"d": date, "bo": bo, "sf": sf, "nw": nw, "nl": nl, "p_w": p_w,
                        "gw": gw, "gl": gl,
                        "tm": _marg(dm, lambda x, y: x + y), "tg": _marg(dg, lambda x, y: x + y),
                        "mm": _marg(dm, lambda x, y: x - y), "mg": _marg(dg, lambda x, y: x - y)})
        print(f"[bt] {tour}: {len(res)} matches priced", flush=True)
        out["tours"][tour] = evaluate(res)
    print(json.dumps(out, indent=1))
    os.makedirs("shots", exist_ok=True)
    with open("shots/bt_tennis_games.json", "w") as f:
        json.dump(out, f, indent=1)


# ---------------------------------------------------------------- scoring
def _marg(d, key):
    m = defaultdict(float)
    for (a, b, _), p in d.items():
        m[key(a, b)] += p
    return dict(m)


def _median_line(m):
    """The half-point line where over/under is closest to 50/50 (a 'fair' book line)."""
    ks = sorted(m)
    if not ks:
        return None
    best, bl = 9.0, None
    for k in range(int(ks[0]), int(ks[-1]) + 1):
        L = k + 0.5
        po = sum(v for x, v in m.items() if x > L)
        if abs(po - 0.5) < best:
            best, bl = abs(po - 0.5), L
    return bl


def evaluate(res):
    def block(rs, min_n):
        rs = [r for r in rs if min(r["nw"], r["nl"]) >= min_n]
        if not rs:
            return {"n": 0}
        ll = {"tot_model": 0.0, "tot_generic": 0.0, "mar_model": 0.0, "mar_generic": 0.0}
        bets = {"total": defaultdict(lambda: [0, 0]), "spread": defaultdict(lambda: [0, 0])}
        err = {"tot_model": 0.0, "tot_generic": 0.0}
        for r in rs:
            T, M = r["gw"] + r["gl"], r["gw"] - r["gl"]
            tm, tg, mm, mg = r["tm"], r["tg"], r["mm"], r["mg"]
            ll["tot_model"] += math.log(max(tm.get(T, 0), 1e-6))
            ll["tot_generic"] += math.log(max(tg.get(T, 0), 1e-6))
            ll["mar_model"] += math.log(max(mm.get(M, 0), 1e-6))
            ll["mar_generic"] += math.log(max(mg.get(M, 0), 1e-6))
            et_m = sum(k * v for k, v in tm.items()); et_g = sum(k * v for k, v in tg.items())
            err["tot_model"] += (T - et_m) ** 2; err["tot_generic"] += (T - et_g) ** 2
            # betting test vs a book that posts the generic fair line
            L = _median_line(tg)
            if L is not None:
                po = sum(v for k, v in tm.items() if k > L)
                pu = sum(v for k, v in tm.items() if k < L)
                for thr in (0.03, 0.05, 0.08):
                    if po - pu > 2 * thr:
                        bets["total"][thr][0] += T > L; bets["total"][thr][1] += 1
                    elif pu - po > 2 * thr:
                        bets["total"][thr][0] += T < L; bets["total"][thr][1] += 1
            # handicap on the market favourite: line = generic fair margin
            fav = r["p_w"] >= 0.5
            mf = mm if fav else {-k: v for k, v in mm.items()}
            gf = mg if fav else {-k: v for k, v in mg.items()}
            Mf = M if fav else -M
            H = _median_line(gf)
            if H is not None:
                pc = sum(v for k, v in mf.items() if k > H)
                pn = sum(v for k, v in mf.items() if k < H)
                for thr in (0.03, 0.05, 0.08):
                    if pc - pn > 2 * thr:
                        bets["spread"][thr][0] += Mf > H; bets["spread"][thr][1] += 1
                    elif pn - pc > 2 * thr:
                        bets["spread"][thr][0] += Mf < H; bets["spread"][thr][1] += 1
        n = len(rs)
        out = {"n": n,
               "loglik_total_per_match": {k: round(v / n, 4) for k, v in ll.items() if k.startswith("tot")},
               "loglik_margin_per_match": {k: round(v / n, 4) for k, v in ll.items() if k.startswith("mar")},
               "rmse_total": {k: round(math.sqrt(v / n), 3) for k, v in err.items()}}
        for mk in ("total", "spread"):
            out[f"bets_{mk}"] = {f"{int(t * 100)}pt": {"n": b[1], "win_pct": round(100 * b[0] / b[1], 1) if b[1] else None}
                                  for t, b in sorted(bets[mk].items())}
        return out
    return {"all": block(res, 0), "both_20plus": block(res, 20), "both_50plus": block(res, 50)}


if __name__ == "__main__":
    run()
