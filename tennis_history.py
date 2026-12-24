"""
tennis_history.py — one match-history table for tennis, kept current.

Why this exists: Jeff Sackmann's archive (the community mirror we build from)
stops in early June 2026, so every tennis number that came from it — form,
streaks, last 5, head-to-heads, this season's record, fatigue — was frozen six
months ago. ESPN's public scoreboard has every ATP/WTA tour-level and Slam
result with set scores (tiebreaks too), so this module stitches the two:

    Sackmann rows  (through the mirror's last tournament, with serve stats)
  + ESPN rows      (everything after that, scores only)

into one compact file, tennis_matches.json, that the Match Lab reads and the
profile builder folds into tennis_profiles.json.

Standard library only: it runs in GitHub Actions and on the server.

Row format (one list per match, columns in COLS):
  d     match date YYYYMMDD (Sackmann's is the tournament start plus a round
        offset, so ordering inside an event is right; ESPN's is the real day)
  tour  0 = ATP, 1 = WTA
  lvl   G Slam, M Masters/1000, A tour, F finals, C Challenger, Q qualifying,
        I ITF, D Davis/BJK Cup, O other
  srf   H / C / G / P (carpet) / "" unknown
  t     index into tourneys
  rnd   round label (Sackmann's R128..F, Q1..Q3, RR; ESPN's mapped to R1..R4,
        QF, SF, F, Q1..Q3)
  bo    best of (3 or 5)
  w, l  winner / loser index into players
  score winner-first score, Sackmann style ("7-6(4) 3-6 6-2", "6-4 3-2 RET")
  min   minutes on court (0 when the source has none)
  wr,lr ranks at the time (0 unknown)
  src   0 Sackmann, 1 ESPN
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import time
import unicodedata
import urllib.request

COLS = ["d", "tour", "lvl", "srf", "t", "rnd", "bo", "w", "l", "score", "min", "wr", "lr", "src"]
C = {k: i for i, k in enumerate(COLS)}

_SRF = {"hard": "H", "clay": "C", "grass": "G", "carpet": "P"}
SURFACE_NAME = {"H": "Hard", "C": "Clay", "G": "Grass", "P": "Carpet"}
_SLAMS = ("australian open", "roland garros", "french open", "wimbledon", "us open")


def norm(name) -> str:
    """Accent-stripped, lowercase, hyphens to spaces, letters/digits only. The
    same rule the ESPN provider uses, so board names find their history."""
    s = "".join(c for c in unicodedata.normalize("NFKD", str(name or ""))
                if not unicodedata.combining(c)).lower().replace("-", " ").replace(".", " ")
    return " ".join("".join(ch for ch in s if ch.isalnum() or ch == " ").split())


# ------------------------------------------------------------------ scores
_SET_RE = re.compile(r"^(\d+)-(\d+)(?:\((\d+)\))?$")


def parse_score(score: str):
    """Winner-first score -> (sets, status). sets = [(w_games, l_games, tb)],
    tb = True when the set went to a tiebreak. status: 'ok', 'ret' (retired or
    defaulted, the last set may be partial), 'wo' (walkover / no play) or 'bad'."""
    s = (score or "").strip()
    if not s:
        return [], "bad"
    up = s.upper()
    if "W/O" in up or up in ("WO", "WALKOVER") or "UNP" in up:
        return [], "wo"
    status = "ok"
    if re.search(r"\b(RET|DEF|ABD|ABN|UNF|DEFAULT)\b", up) or up.endswith(" RE"):
        status = "ret"
    sets = []
    for tok in s.replace("[", "").replace("]", "").split():
        m = _SET_RE.match(tok)
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        tb = bool(m.group(3)) or (max(a, b) == 7 and min(a, b) == 6)
        sets.append((a, b, tb))
    if not sets:
        return [], ("wo" if status == "ret" else "bad")
    return sets, status


def build_score(w_ls, l_ls, retired=False) -> str:
    """Sackmann-style score from ESPN linescores of the winner and the loser."""
    out = []
    for i in range(max(len(w_ls), len(l_ls))):
        a = w_ls[i] if i < len(w_ls) else {}
        b = l_ls[i] if i < len(l_ls) else {}
        try:
            ga, gb = int(float(a.get("value"))), int(float(b.get("value")))
        except Exception:
            continue
        tok = f"{ga}-{gb}"
        ta, tb = a.get("tiebreak"), b.get("tiebreak")
        if (ta is not None or tb is not None) and {ga, gb} == {6, 7}:
            try:
                lose_pts = min(int(ta), int(tb)) if (ta is not None and tb is not None) else int(ta if ta is not None else tb)
                tok += f"({lose_pts})"
            except Exception:
                pass
        out.append(tok)
    s = " ".join(out)
    return (s + " RET") if (retired and s) else s


# ------------------------------------------------------------------ Sackmann
# Sackmann level codes (ATP: G M A F C D S; WTA: G PM P I F D C, ITF by prize
# money '15'..'100') onto ours.
_LVL = {"G": "G", "M": "M", "PM": "M", "A": "A", "P": "A", "I": "A", "F": "F", "C": "C",
        "D": "D", "O": "O", "E": "O", "J": "O", "S": "I", "T": "I", "W": "I"}
# days after the tournament start a round is usually played (Slams run two weeks)
_OFF_SLAM = {"Q1": -6, "Q2": -5, "Q3": -4, "R128": 1, "R64": 3, "R32": 5, "R16": 7,
             "QF": 9, "SF": 11, "F": 13}
_OFF = {"Q1": -2, "Q2": -1, "Q3": 0, "R128": 1, "R64": 1, "R32": 2, "R16": 3,
        "QF": 4, "SF": 5, "F": 6, "RR": 3, "BR": 6, "ER": 1}


def _i(v):
    try:
        return int(float(v))
    except Exception:
        return 0


def _plus_days(d_int, n):
    try:
        d = dt.date(d_int // 10000, (d_int // 100) % 100, d_int % 100) + dt.timedelta(days=n)
        return d.year * 10000 + d.month * 100 + d.day
    except Exception:
        return d_int


_TNAME = {"us open": "US Open", "atp finals": "ATP Finals", "tour finals": "Tour Finals"}


def _tname(n):
    n = (n or "").strip()
    return _TNAME.get(n.lower(), n)


def sackmann_csv_rows(path, tour):
    """Yield compact-ready dicts from one Sackmann CSV."""
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except Exception:
        return
    with f:
        for r in csv.DictReader(f):
            d0 = _i(r.get("tourney_date"))
            if not d0:
                continue
            lvl_raw = (r.get("tourney_level") or "").strip().upper()
            rnd = (r.get("round") or "").strip().upper()
            lvl = _LVL.get(lvl_raw, "I" if lvl_raw.isdigit() else "A")
            if rnd.startswith("Q") and lvl in ("A", "M", "G", "F"):
                lvl = "Q"
            off = (_OFF_SLAM if lvl_raw == "G" else _OFF).get(rnd, 0)
            yield {
                "d": _plus_days(d0, off), "tour": tour, "lvl": lvl,
                "srf": _SRF.get((r.get("surface") or "").strip().lower(), ""),
                "t": _tname(r.get("tourney_name")), "rnd": rnd,
                "bo": _i(r.get("best_of")) or 3,
                "w": (r.get("winner_name") or "").strip(), "l": (r.get("loser_name") or "").strip(),
                "score": (r.get("score") or "").strip(), "min": _i(r.get("minutes")),
                "wr": _i(r.get("winner_rank")), "lr": _i(r.get("loser_rank")), "src": 0,
                "w_ioc": r.get("winner_ioc") or "", "l_ioc": r.get("loser_ioc") or "",
            }


# ------------------------------------------------------------------ ESPN
_SB = "https://site.web.api.espn.com/apis/site/v2/sports/tennis/{lg}/scoreboard?dates={d}&limit=900"
_ROUND = {"round 1": "R1", "round 2": "R2", "round 3": "R3", "round 4": "R4",
          "1st round": "R1", "2nd round": "R2", "3rd round": "R3", "4th round": "R4",
          "round of 128": "R128", "round of 64": "R64", "round of 32": "R32", "round of 16": "R16",
          "quarterfinal": "QF", "quarterfinals": "QF", "semifinal": "SF", "semifinals": "SF",
          "final": "F", "qualifying 1st round": "Q1", "qualifying 2nd round": "Q2",
          "qualifying 3rd round": "Q3", "qualifying final": "QF-Q", "round robin": "RR"}
_NOTE_IOC = re.compile(r"([A-Z][^()&]*?)\s+\(([A-Z]{3})\)")


def _get_json(url, timeout=25, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 LineLogic/1.0",
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


_GENERIC = {"open", "cup", "finals", "final", "tour", "masters", "united", "davis", "olympics",
            "laver", "next gen", "championships", "international", "classic", "ladies", "atp",
            "wta", "grand prix", "challenger", "series", "trophy", "tennis", "billie jean king",
            "hopman", "great", "atp cup", "united cup", "davis cup", "bjk cup"}


def _clean_tname(t):
    """'W75 Prague' / 'Prague CH' / 'Antalya 125 2' / 'Rome Masters' -> 'prague',
    'antalya', 'rome': the city part of an archive tournament name."""
    n = norm(t)
    n = re.sub(r"^w\d+\s+", "", n)
    for _ in range(3):
        n = re.sub(r"\s+(ch|125|\d+|masters|open|ii|iii|2|1)$", "", n).strip()
    return n


def surface_map(rows):
    """(tour, city) -> (year, surface code) from the archive: the latest year's
    surface for each tournament city. ESPN names events by sponsor ("Livesport
    Prague Open"), so the city inside the name finds the archive's surface."""
    m = {}
    for r in rows:
        if r.get("src", 0) != 0 or not r.get("srf") or r.get("lvl") == "I":
            continue
        c = _clean_tname(r["t"])
        if len(c) < 4 or c in _GENERIC:
            continue
        y = r["d"] // 10000
        for key in ((r["tour"], c), (None, c)):
            cur = m.get(key)
            if cur is None or y > cur[0]:
                m[key] = (y, r["srf"])
    return m


def surface_for(name, when, tour=None, smap=None):
    """Surface code for an ESPN event: a city the archive knows (same tour first),
    else the keyword/calendar rules the live board uses."""
    if smap:
        en = " " + norm(name) + " "
        best = None
        for (tr, c), (y, srf) in smap.items():
            if tr not in (tour, None) or len(c) < 4:
                continue
            if re.search(r"\b" + re.escape(c) + r"\b", en):
                rank = (len(c), tr is not None)
                if best is None or rank > best[0]:
                    best = (rank, srf)
        if best:
            return best[1]
    tier = "WTA" if tour == 1 else ("ATP" if tour == 0 else None)
    try:
        from apitennis import _infer_surface
        s = _infer_surface(name, tier, when)
        return _SRF.get(str(s or "").lower(), "")
    except Exception:
        pass
    return _surface_for(name, when)


def _surface_for(name, when):
    try:
        from apitennis import _infer_surface
        s = _infer_surface(name, None, when)
        return _SRF.get(str(s or "").lower(), "")
    except Exception:
        n = (name or "").lower()
        if any(k in n for k in ("roland", "french open", "madrid", "rome", "internazionali", "monte",
                                "barcelona", "hamburg", "gstaad", "umag", "kitzb", "bastad", "estoril",
                                "munich", "geneva", "lyon", "rabat", "bogota", "buenos", "rio", "santiago",
                                "houston", "marrakech", "palermo", "prague", "budapest", "parma", "strasbourg")):
            return "C"
        if any(k in n for k in ("wimbledon", "halle", "queen", "s-hertogenbosch", "stuttgart", "mallorca",
                                "eastbourne", "newport", "berlin", "bad homburg", "nottingham", "birmingham")):
            return "G"
        return "H"


def espn_rows_from_payload(data, seen=None):
    """Finished singles matches from one ESPN scoreboard payload, as compact-ready
    dicts. `seen` (a set of competition ids) de-duplicates across days/leagues."""
    seen = seen if seen is not None else set()
    out = []
    for ev in (data or {}).get("events") or []:
        ename = (ev.get("name") or ev.get("shortName") or "").strip()
        major = bool(ev.get("major")) or any(s in ename.lower() for s in _SLAMS)
        for g in ev.get("groupings") or [{"competitions": ev.get("competitions") or []}]:
            gname = (((g.get("grouping") or {}).get("displayName")) or "").lower()
            if "double" in gname or "mixed" in gname:
                continue
            for c in g.get("competitions") or []:
                cid = str(c.get("id") or "")
                if not cid or cid in seen:
                    continue
                st = ((c.get("status") or {}).get("type") or {})
                name = (st.get("name") or "").upper()
                if not (st.get("completed") or (st.get("state") or "").lower() == "post"):
                    continue
                if "WALKOVER" in name or "CANCEL" in name or "POSTPON" in name:
                    seen.add(cid)
                    continue
                comps = c.get("competitors") or []
                if len(comps) != 2:
                    continue
                wi = [x for x in comps if x.get("winner")]
                if len(wi) != 1:
                    continue
                w = wi[0]
                l = comps[1] if comps[0] is w else comps[0]
                wn = ((w.get("athlete") or {}).get("displayName") or "").strip()
                ln = ((l.get("athlete") or {}).get("displayName") or "").strip()
                if not wn or not ln:
                    continue
                score = build_score(w.get("linescores") or [], l.get("linescores") or [],
                                    retired=("RETIR" in name or "DEFAULT" in name or "DISQ" in name))
                if not score:
                    continue
                seen.add(cid)
                tour = 1 if ("women" in gname or "girls" in gname) else 0
                rlab = (((c.get("round") or {}).get("displayName")) or "").strip()
                rnd = _ROUND.get(rlab.lower(), rlab.upper()[:6] or "R")
                when = c.get("date") or c.get("startDate") or ev.get("date") or ""
                try:
                    dd = dt.datetime.fromisoformat(when.replace("Z", "+00:00")).date()
                except Exception:
                    continue
                q = rnd.startswith("Q")
                lvl = "Q" if q else ("G" if major else ("M" if any(k in ename.lower() for k in ("masters", "1000")) else "A"))
                if "finals" in ename.lower() and not q and "next gen" not in ename.lower():
                    lvl = "F"
                bo = 5 if (major and tour == 0 and not q) else 3
                ioc = {}
                for n in (c.get("notes") or []):
                    for nm, code in _NOTE_IOC.findall(n.get("text") or ""):
                        ioc[norm(nm.split(")")[-1])] = code
                out.append({
                    "d": dd.year * 10000 + dd.month * 100 + dd.day, "tour": tour, "lvl": lvl,
                    "srf": _surface_for(ename, dd), "t": ename, "rnd": rnd, "bo": bo,
                    "w": wn, "l": ln, "score": score, "min": 0,
                    # ESPN's curatedRank is the tournament seed, not the ranking
                    "wr": 0, "lr": 0, "src": 1,
                    "w_ioc": ioc.get(norm(wn), ""), "l_ioc": ioc.get(norm(ln), ""),
                    "cid": cid,
                })
    return out


def espn_rows(start: dt.date, end: dt.date, step=2, log=print):
    """Every finished ATP/WTA singles match ESPN lists between two dates. A day's
    scoreboard carries every event running that day with all of its matches so
    far, so sampling every `step` days (plus the last day) misses nothing."""
    seen, out = set(), []
    days = []
    d = start
    while d <= end:
        days.append(d)
        d += dt.timedelta(days=step)
    if days and days[-1] != end:
        days.append(end)
    for day in days:
        for lg in ("atp", "wta"):
            try:
                data = _get_json(_SB.format(lg=lg, d=day.strftime("%Y%m%d")))
            except Exception as e:
                log(f"[history] espn {lg} {day}: {e}")
                continue
            out.extend(espn_rows_from_payload(data, seen))
    return out


# ------------------------------------------------------------------ names
def _joins(t):
    """Spellings of one name with the spaces taken out, in the orders sources use
    ('Xin Yu Wang' / 'Wang Xinyu' both give 'wangxinyu')."""
    if not t:
        return set()
    return {"".join(t), "".join(reversed(t)), "".join(sorted(t)), t[-1] + "".join(t[:-1])}


def name_candidates(index, name):
    """Archive player(s) an ESPN-style name may be. index = build_name_index().
    Tries: the same words in any order or spacing ('Wang Xinyu' / 'Xin Yu
    Wang'), first initial + surname ('Catherine McNally' / 'Caty McNally'), and
    one name's words inside the other's ('Daniel Merida' / 'Daniel Merida
    Aguilar'). When the exact spelling exists but is a stray one-off and another
    spelling of the same player carries the history, the latter wins."""
    k = norm(name)
    t = k.split()
    if not t:
        return []
    cnt = index["count"]

    ex = index["exact"].get(k)

    def alt():
        c = [x for x in index["tokens"].get(" ".join(sorted(t)), ()) if x != ex]
        if len(c) == 1:
            return c[0]
        hits = set()
        for j in _joins(t):
            hits.update(index["joined"].get(j, ()))
        hits.discard(ex)
        if len(hits) == 1:
            return hits.pop()
        if len(t) == 2:
            # two-word names only: same surname and first names that start alike
            # (Caty/Catherine, Aleksandr/Alexander), never just a shared initial
            # (Jack/John) and never across longer names (Maria ... Garcia)
            c = [x for x in index["init"].get(t[0][0] + " " + t[-1], ())
                 if x != ex and len(norm(x).split()) == 2 and norm(x).split()[0][:3] == t[0][:3]]
            if len(c) == 1:
                return c[0]
        ts = set(t)
        hits = {nm for tok in t for nm, toks in index["by_tok"].get(tok, ())
                if (ts <= toks or toks <= ts) and len(ts & toks) >= 2}
        hits.discard(ex)
        return hits.pop() if len(hits) == 1 else None

    a = alt()
    if ex and a and a != ex and cnt.get(a, 0) >= 5 * max(1, cnt.get(ex, 0)):
        return [a]
    if ex:
        return [ex]
    return [a] if a else []


def build_name_index(names):
    """names: {display name: match count} (or any iterable of names)."""
    if not isinstance(names, dict):
        names = {n: 1 for n in names}
    ex, tok, init, by_tok, joined = {}, {}, {}, {}, {}
    for nm in names:
        k = norm(nm)
        if not k:
            continue
        if k not in ex or names.get(nm, 0) > names.get(ex[k], 0):
            ex[k] = nm
        t = k.split()
        tok.setdefault(" ".join(sorted(t)), set()).add(nm)
        if len(t) >= 2:
            init.setdefault(t[0][0] + " " + t[-1], set()).add(nm)
        for x in t:
            by_tok.setdefault(x, []).append((nm, set(t)))
        for j in _joins(t):
            joined.setdefault(j, set()).add(nm)
    return {"exact": ex, "tokens": {a: sorted(b) for a, b in tok.items()},
            "init": {a: sorted(b) for a, b in init.items()}, "by_tok": by_tok,
            "joined": joined, "count": dict(names)}


# ------------------------------------------------------------------ the file
def compact(rows, meta=None):
    """List of row dicts -> the on-disk structure (name and tournament tables)."""
    players, pidx, tourneys, tidx, ioc = [], {}, [], {}, {}

    def P(name, code):
        k = norm(name)
        if k not in pidx:
            pidx[k] = len(players)
            players.append(name)
        i = pidx[k]
        if code and str(i) not in ioc:
            ioc[str(i)] = code
        return i

    def T(name):
        if name not in tidx:
            tidx[name] = len(tourneys)
            tourneys.append(name)
        return tidx[name]

    rows = sorted(rows, key=lambda r: (r["d"], r["tour"], r["t"]))
    packed = []
    for r in rows:
        packed.append([r["d"], r["tour"], r["lvl"], r["srf"], T(r["t"]), r["rnd"], r["bo"],
                       P(r["w"], r.get("w_ioc")), P(r["l"], r.get("l_ioc")), r["score"],
                       r.get("min") or 0, r.get("wr") or 0, r.get("lr") or 0, r.get("src", 0)])
    out = {"v": 1, "generated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
           "cols": COLS, "players": players, "tourneys": tourneys, "ioc": ioc, "rows": packed}
    out.update(meta or {})
    return out


def expand(data):
    """On-disk structure -> list of row dicts (names resolved)."""
    P, T = data.get("players") or [], data.get("tourneys") or []
    out = []
    for r in data.get("rows") or []:
        out.append({"d": r[0], "tour": r[1], "lvl": r[2], "srf": r[3], "t": T[r[4]], "rnd": r[5],
                    "bo": r[6], "w": P[r[7]], "l": P[r[8]], "score": r[9], "min": r[10],
                    "wr": r[11], "lr": r[12], "src": r[13]})
    return out


def as_sackmann(r):
    """A row dict in the column names build_tennis_profiles.aggregate reads. ESPN
    rows carry no serve stats or minutes, so minutes are estimated from the games
    played (about 5.6 minutes a game on tour) for the fatigue gauge only."""
    sets, status = parse_score(r["score"])
    games = sum(a + b for a, b, _ in sets)
    return {
        "tourney_name": r["t"], "surface": SURFACE_NAME.get(r["srf"], ""),
        "tourney_date": str(r["d"]), "round": r["rnd"], "best_of": str(r["bo"]),
        "winner_name": r["w"], "loser_name": r["l"], "score": r["score"],
        "minutes": str(r["min"]) if r.get("min") else "",
        "minutes_est": str(round(games * 5.6)) if games else "",
        "winner_rank": str(r["wr"] or ""), "loser_rank": str(r["lr"] or ""),
        "tourney_level": r["lvl"], "winner_ioc": r.get("w_ioc", ""), "loser_ioc": r.get("l_ioc", ""),
        "_src": "espn" if r.get("src") == 1 else "sackmann",
    }


def load(path=None):
    """The committed/refreshed history file, newest copy (volume vs build)."""
    try:
        import freshest
        p = path or freshest.pick("tennis_matches.json")
    except Exception:
        p = path or "tennis_matches.json"
    with open(p) as f:
        return json.load(f)
