"""build_tennis_ratings.py — the tennis surface-Elo, rebuilt from every result
we have, so the ratings move with the season.

The committed ratings file had been trained once from Jeff Sackmann's archive,
which ends at Roland Garros 2026: every player's rating was frozen in June, and
the live model priced December matches on June form. This trains the same
engine (predictions.PredictionEngine) on the archive (2015 on, tour +
Challenger/qualifying, from a local clone of the community mirror) and then on
every ATP/WTA result ESPN has had since (tennis_matches.json, src=1, already
under the archive's spellings), in date order, and writes ratings.json with an
"updated" stamp the freshness watchdog reads.

    python build_tennis_ratings.py --arc /tmp/arc --history tennis_matches.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

import tennis_history as H
from predictions import PredictionEngine, _name_key


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arc", required=True, help="clone of Aneeshers/tennis-sackmann-archive")
    ap.add_argument("--history", default="tennis_matches.json")
    ap.add_argument("--start", type=int, default=2015)
    ap.add_argument("--out", default="tennis_elo.json")
    a = ap.parse_args()

    eng = PredictionEngine()
    n_arc = 0
    this_year = dt.date.today().year
    for y in range(a.start, this_year + 1):
        for tour, stems in (("atp", ("atp_matches", "atp_matches_qual_chall")),
                            ("wta", ("wta_matches", "wta_matches_qual_itf"))):
            for stem in stems:
                p = os.path.join(a.arc, tour, f"{stem}_{y}.csv")
                if os.path.exists(p):
                    n_arc += eng._ingest_url(p)
    if n_arc < 100000:
        sys.exit(f"[ratings] only {n_arc} archive matches: refusing to build")

    n_espn = 0
    through = None
    try:
        with open(a.history) as f:
            hist = json.load(f)
        rows = sorted((r for r in H.expand(hist) if r["src"] == 1), key=lambda r: r["d"])
        for r in rows:
            if H.parse_score(r["score"])[1] in ("wo", "bad"):
                continue
            eng.model.update(r["w"], r["l"], H.SURFACE_NAME.get(r["srf"], "Hard"))
            n_espn += 1
        through = hist.get("espn_through")
    except Exception as e:
        sys.exit(f"[ratings] history unreadable ({e}): refusing to build archive-only ratings")

    eng._by_key = {}
    for name, rating in eng.model.overall.items():
        k = _name_key(name)
        if k and rating > eng._by_key.get(k, 0):
            eng._by_key[k] = rating
    out = {"updated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
           "through": through, "trained": {"archive": n_arc, "espn": n_espn},
           "overall": eng.model.overall,
           "surface": {s: dict(v) for s, v in eng.model.surface.items()},
           "matches_overall": eng.model.matches_overall, "by_key": eng._by_key}
    with open(a.out, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    top = sorted(eng.model.overall.items(), key=lambda kv: -kv[1])[:6]
    print(f"[ratings] {len(eng.model.overall)} players from {n_arc} archive + {n_espn} ESPN matches "
          f"(through {through}); top: " + ", ".join(f"{k} {v:.0f}" for k, v in top))


if __name__ == "__main__":
    main()
