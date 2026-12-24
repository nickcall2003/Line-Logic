"""
build_tennis_history.py — writes tennis_matches.json (see tennis_history.py).

    python build_tennis_history.py --arc /tmp/arc            # full build
    python build_tennis_history.py --arc /tmp/arc --no-espn  # Sackmann only

--arc is a clone of Aneeshers/tennis-sackmann-archive (atp/ and wta/ folders).
ESPN is fetched incrementally: rows already in the previous file are reused and
only the last ~10 days before its espn_through date onward are fetched again.
Refuses to write a file that has fewer rows than the previous one by more than
5%, so a bad network day can never shrink the history.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

import tennis_history as H


def _sackmann(arc, tour_from, chall_from, this_year):
    rows = []
    for tour, code in (("atp", 0), ("wta", 1)):
        for y in range(tour_from, this_year + 1):
            rows.extend(H.sackmann_csv_rows(os.path.join(arc, tour, f"{tour}_matches_{y}.csv"), code))
        stem = "atp_matches_qual_chall" if tour == "atp" else "wta_matches_qual_itf"
        for y in range(chall_from, this_year + 1):
            for r in H.sackmann_csv_rows(os.path.join(arc, tour, f"{stem}_{y}.csv"), code):
                # Challengers / WTA 125s and tour-event qualifying; not the ITF circuit
                if r["lvl"] in ("C", "Q") or r["rnd"].startswith("Q"):
                    if r["rnd"].startswith("Q") and r["lvl"] not in ("C",):
                        r["lvl"] = "Q"
                    rows.append(r)
    # walkovers never count
    return [r for r in rows if H.parse_score(r["score"])[1] != "wo" and r["w"] and r["l"]]


def _pair(r):
    return tuple(sorted((H.norm(r["w"]), H.norm(r["l"]))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arc", required=False, default="")
    ap.add_argument("--out", default="tennis_matches.json")
    ap.add_argument("--prev", default="tennis_matches.json")
    ap.add_argument("--tour-from", type=int, default=2020)
    ap.add_argument("--chall-from", type=int, default=2025)
    ap.add_argument("--no-espn", action="store_true")
    ap.add_argument("--espn-step", type=int, default=2)
    a = ap.parse_args()

    today = dt.date.today()
    prev = {}
    try:
        with open(a.prev) as f:
            prev = json.load(f)
    except Exception:
        pass
    prev_rows = H.expand(prev) if prev else []

    if a.arc and os.path.isdir(a.arc):
        sk = _sackmann(a.arc, a.tour_from, a.chall_from, today.year)
    else:
        sk = [r for r in prev_rows if r["src"] == 0]
        print(f"[history] no archive given; reusing {len(sk)} Sackmann rows from {a.prev}")
    if not sk:
        sys.exit("[history] no Sackmann rows: refusing to build")
    sk_tour = [r for r in sk if r["lvl"] in ("G", "M", "A", "F")]
    sk_through = max(r["d"] for r in (sk_tour or sk))
    print(f"[history] Sackmann: {len(sk)} rows, tour-level through {sk_through}")

    espn = []
    espn_through = prev.get("espn_through")
    if not a.no_espn:
        start = dt.date(sk_through // 10000, (sk_through // 100) % 100, sk_through % 100) - dt.timedelta(days=3)
        keep = []
        if espn_through:
            try:
                et = dt.date.fromisoformat(espn_through)
                cut = et - dt.timedelta(days=10)
                if cut > start:
                    keep = [r for r in prev_rows if r["src"] == 1 and r["d"] < int(cut.strftime("%Y%m%d"))]
                    start = cut
            except Exception:
                pass
        fresh = H.espn_rows(start, today, step=a.espn_step)
        print(f"[history] ESPN {start}..{today}: {len(fresh)} finished singles matches "
              f"(+{len(keep)} reused)")
        # a match both sources have stays with Sackmann (it has the serve stats)
        sk_pairs = {}
        for r in sk:
            sk_pairs.setdefault(_pair(r), []).append(r["d"])

        def dup(r):
            for d in sk_pairs.get(_pair(r), ()):
                try:
                    a_ = dt.date(d // 10000, (d // 100) % 100, d % 100)
                    b_ = dt.date(r["d"] // 10000, (r["d"] // 100) % 100, r["d"] % 100)
                    if abs((a_ - b_).days) <= 16:
                        return True
                except Exception:
                    continue
            return False
        seen, espn = set(), []
        for r in keep + fresh:
            k = (_pair(r), r["d"], r["t"])
            if k in seen or dup(r):
                continue
            seen.add(k)
            espn.append(r)
        espn_through = today.isoformat()
    else:
        espn = [r for r in prev_rows if r["src"] == 1]

    rows = sk + espn
    meta = {"sackmann_through": f"{sk_through // 10000}-{(sk_through // 100) % 100:02d}-{sk_through % 100:02d}",
            "espn_through": espn_through, "counts": {"sackmann": len(sk), "espn": len(espn)}}
    out = H.compact(rows, meta)
    n_prev = len(prev.get("rows") or [])
    if n_prev and len(out["rows"]) < 0.95 * n_prev:
        sys.exit(f"[history] REFUSING: {len(out['rows'])} rows vs {n_prev} before")
    with open(a.out, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"[history] wrote {a.out}: {len(out['rows'])} matches, {len(out['players'])} players, "
          f"{os.path.getsize(a.out) / 1e6:.1f} MB (espn {len(espn)})")


if __name__ == "__main__":
    main()
