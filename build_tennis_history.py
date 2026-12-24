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
                # ("Q" here is qualifying for a tour event; ITF rows, qualifying
                # included, are level "I" and stay out)
                if r["lvl"] in ("C", "Q"):
                    rows.append(r)
    # walkovers never count
    return [r for r in rows if H.parse_score(r["score"])[1] != "wo" and r["w"] and r["l"]]


def _name_counts(rows, tour, since):
    c = {}
    for r in rows:
        if r["tour"] == tour and r["d"] >= since:
            for x in (r["w"], r["l"]):
                c[x] = c.get(x, 0) + 1
    return c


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
        # ESPN spells some players differently from the archive ('Wang Xinyu' /
        # 'Xinyu Wang', 'Catherine McNally' / 'Caty McNally'). Put ESPN rows
        # under the archive's name so a player's history is one list.
        recent = 20240101
        idx = {t: H.build_name_index(_name_counts(sk, t, recent)) for t in (0, 1)}
        renamed = {}
        for r in keep + fresh:
            for f in ("w", "l"):
                c = H.name_candidates(idx[r["tour"]], r[f])
                if c and c[0] != r[f]:
                    renamed[r[f]] = c[0]
                    r[f] = c[0]
        if renamed:
            print(f"[history] {len(renamed)} ESPN names mapped to the archive's spelling, e.g. "
                  + ", ".join(f"{a} -> {b}" for a, b in list(renamed.items())[:8]))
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
        recent = 20240101
        idx = {t: H.build_name_index(_name_counts(sk, t, recent)) for t in (0, 1)}
        n_ren = 0
        for r in espn:
            for f in ("w", "l"):
                c = H.name_candidates(idx[r["tour"]], r[f])
                if c and c[0] != r[f]:
                    r[f] = c[0]
                    n_ren += 1
        sk_keys = {}
        for r in sk:
            sk_keys.setdefault(_pair(r), []).append(r["d"])

        def _dup2(r):
            for d in sk_keys.get(_pair(r), ()):
                if abs((dt.date(d // 10000, (d // 100) % 100, d % 100)
                        - dt.date(r["d"] // 10000, (r["d"] // 100) % 100, r["d"] % 100)).days) <= 16:
                    return True
            return False
        before = len(espn)
        espn = [r for r in espn if not _dup2(r)]
        print(f"[history] reused {before} ESPN rows: {n_ren} names mapped, {before - len(espn)} duplicates dropped")

    # surfaces for ESPN rows, recomputed every build so a fix to the rules
    # reaches rows fetched earlier too
    smap = H.surface_map(sk)
    memo = {}
    for r in espn:
        r["wr"] = r["lr"] = 0     # rows fetched before this fix carried seeds as ranks
        k = (r["t"], r["tour"], r["d"] // 100)
        if k not in memo:
            try:
                when = dt.date(r["d"] // 10000, (r["d"] // 100) % 100, r["d"] % 100)
            except Exception:
                when = None
            memo[k] = H.surface_for(r["t"], when, r["tour"], smap) or r.get("srf", "")
        r["srf"] = memo[k]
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
