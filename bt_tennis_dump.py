"""
bt_tennis_dump.py — one row per completed ATP/WTA main-tour match (2019+) with
the market's no-vig win probability, the real games, and tennis_lines' expected
total and margin from (a) each player's serve/return profile as of the week
before and (b) a generic tour-average serve level. Feeds fit_tennis_games.py,
which builds the market-anchored games distributions the site prices from and
measures how much the profiles add.

Run: Actions -> Run analysis script -> bt_tennis_dump.py (packages: pandas openpyxl)
Args: optional years, e.g. "2021 2022 2023 2024 2025".
Writes shots/tennis_games_rows.json.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import sys
from multiprocessing import Pool

import bt_tennis_games as BT
import tennis_lines as TL

YEARS = [int(y) for y in sys.argv[1:]] or [2021, 2022, 2023, 2024, 2025]
BT.YEARS = YEARS
BT.PROFILE_FROM = min(YEARS) - 3


def _summ(args):
    p_w, s_sum, bo, tb = args
    a, b = TL.anchor(p_w, s_sum, bo, tb)
    d = TL.match_dist(a, b, bo, tb)
    et = sum((x + y) * p for (x, y, _), p in d.items())
    em = sum((x - y) * p for (x, y, _), p in d.items())
    return round(et, 3), round(em, 3), round(a, 4), round(b, 4)


def main():
    rows_out = []
    for tour in ("atp", "wta"):
        prof = BT.Profiles(BT.build_events(tour))
        rows = []
        for yr in YEARS:
            rows += BT.tennis_data(tour, yr)
        rows = [r for r in rows if str(r.get("Comment", "")).strip().lower() == "completed"]
        rows.sort(key=lambda r: str(r.get("Date")))
        tasks, meta = [], []
        for r in rows:
            psw, psl = BT.fnum(r.get("PSW")), BT.fnum(r.get("PSL"))
            src = "ps"
            if not psw or not psl or math.isnan(psw) or math.isnan(psl) or psw <= 1 or psl <= 1:
                psw, psl, src = BT.fnum(r.get("AvgW")), BT.fnum(r.get("AvgL")), "avg"
            if not psw or not psl or math.isnan(psw) or math.isnan(psl) or psw <= 1 or psl <= 1:
                continue
            _bo = BT.fnum(r.get("Best of"))
            bo = 5 if (_bo is not None and not math.isnan(_bo) and int(_bo) == 5) else 3
            sf = str(r.get("Surface") or "Hard").title()
            sf = sf if sf in ("Hard", "Clay", "Grass") else "Hard"
            date = str(r.get("Date"))[:10].replace("-", "")
            try:
                cut = (_dt.date(int(date[:4]), int(date[4:6]), int(date[6:8])) - _dt.timedelta(days=16)).strftime("%Y%m%d")
            except Exception:
                continue
            prof.advance(cut)
            kw, kl = BT.key_td(str(r.get("Winner"))), BT.key_td(str(r.get("Loser")))
            pw, pl = prof.prof(kw), prof.prof(kl)
            gw, gl = BT.games(r, bo)
            if gw + gl < 12:
                continue
            series = str(r.get("Series") or r.get("Tier") or "")
            slam = "grand slam" in series.lower()
            tb = 10 if (slam and int(date[:4]) >= 2022) else 7
            p_w = (1 / psw) / (1 / psw + 1 / psl)
            s_sum, known, _ = TL.serve_sum(pw, pl, tour, sf)
            s_gen = 2 * TL._tour_spw(tour, sf)
            sets_w = sum(1 for i in range(1, bo + 1)
                         if BT.fnum(r.get(f"W{i}")) is not None and BT.fnum(r.get(f"L{i}")) is not None
                         and not math.isnan(BT.fnum(r.get(f"W{i}"))) and BT.fnum(r.get(f"W{i}")) > BT.fnum(r.get(f"L{i}")))
            n_sets = sum(1 for i in range(1, bo + 1)
                         if BT.fnum(r.get(f"W{i}")) is not None and not math.isnan(BT.fnum(r.get(f"W{i}"))))
            tasks.append((round(p_w, 4), round(s_sum, 4), bo, tb))
            tasks.append((round(p_w, 3), round(s_gen, 4), bo, tb))
            meta.append({"d": date, "t": tour, "bo": bo, "sf": sf, "tb": tb, "series": series[:24], "src": src,
                         "pw": round(p_w, 4), "gw": gw, "gl": gl, "sets": n_sets,
                         "nw": (pw or {}).get("matches", 0), "nl": (pl or {}).get("matches", 0),
                         "known": known, "s": round(s_sum, 4), "sg": round(s_gen, 4)})
        print(f"[dump] {tour}: {len(meta)} matches to price", flush=True)
        uniq = sorted(set(tasks))
        with Pool(max(2, os.cpu_count() or 2)) as pool:
            res = dict(zip(uniq, pool.map(_summ, uniq, chunksize=32)))
        for i, m in enumerate(meta):
            etp, emp, ap, bp = res[tasks[2 * i]]
            etg, emg, ag, bg = res[tasks[2 * i + 1]]
            m.update(etp=etp, emp=emp, etg=etg, emg=emg, psa=ap, psb=bp)
            rows_out.append(m)
        print(f"[dump] {tour}: done", flush=True)
    os.makedirs("shots", exist_ok=True)
    with open("shots/tennis_games_rows.json", "w") as f:
        json.dump(rows_out, f, separators=(",", ":"))
    print(f"[dump] wrote {len(rows_out)} rows")


if __name__ == "__main__":
    main()
