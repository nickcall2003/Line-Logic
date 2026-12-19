"""
ncaab_paper.py - "better on paper": a raw box-score check on college games.

WHY
Our college model runs on opponent-adjusted efficiency (Torvik / CBBD). A
second, cruder view looks at the plain season box score: shooting, turnovers,
rebounding, free throws and points per 100 possessions on both ends, ranked
across Division I. Pickle Sports Network publishes picks built that way; over
Dec 2-18, 2026 their picks on the UNDERDOG covered 54-38, and when that view
agreed with our own underdog read we covered 23-11 (51.8% when it didn't).
Seventeen days is not evidence, so this module runs the check on every
college game in the background (a "shadow" test) and reports how it does.

WHAT IT DOES
  * lean(home, away)   -> which team is better on paper, and by how much
  * note(ref, ...)     -> records that lean once per game, before tip-off
  * evaluate(db)       -> joins the notes to graded ATS results (vs the opener)
  * gate()             -> True only once the pre-set bar is met (see GATE_*):
                          then college underdog plays need the dog to be the
                          better team on paper.

Data: CollegeBasketballData team season stats (CBBD_API_KEY). Cached 12h.
Never raises; returns None/{} on any failure.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time

_BASE = "https://api.collegebasketballdata.com"
_TTL = 12 * 3600
_PATH = "/data/ncaab_paper.json" if os.path.isdir("/data") else os.path.join(os.path.dirname(__file__), "ncaab_paper.json")
_STATS = _PATH.replace("ncaab_paper.json", "ncaab_paper_stats.json")   # the scored teams, so a restart doesn't refetch

# Pre-registered bar for the rule to switch on by itself: enough of OUR
# underdog reads graded, the paper-agree group clearly over break-even and
# the paper-disagree group under it.
GATE_MIN_N = 150
GATE_AGREE_MIN = 55.0
GATE_DISAGREE_MAX = 52.4

# stat path, weight, higher_is_better
_SPEC = [
    (("teamStats", "rating"), 2.0, True),
    (("teamStats", "fourFactors", "effectiveFieldGoalPct"), 1.0, True),
    (("teamStats", "fourFactors", "turnoverRatio"), 1.0, False),
    (("teamStats", "fourFactors", "offensiveReboundPct"), 1.0, True),
    (("teamStats", "fourFactors", "freeThrowRate"), 0.5, True),
    (("opponentStats", "rating"), 2.0, False),
    (("opponentStats", "fourFactors", "effectiveFieldGoalPct"), 1.0, False),
    (("opponentStats", "fourFactors", "turnoverRatio"), 1.0, True),
    (("opponentStats", "fourFactors", "offensiveReboundPct"), 1.0, False),
    (("opponentStats", "fourFactors", "freeThrowRate"), 0.5, False),
]

_cache: dict = {"t": 0.0, "teams": {}, "idx": {}, "err": None, "sample_keys": None, "season": None}
_lock = threading.Lock()
_notes: dict = {"t": 0.0, "d": None}
_gate: dict = {"t": 0.0, "v": None}


def _key() -> str:
    return (os.environ.get("CBBD_API_KEY") or os.environ.get("CBB_API_KEY") or "").strip()


def _season() -> int:
    t = dt.date.today()
    return t.year + 1 if t.month >= 8 else t.year      # CBBD labels a season by its ending year


def _dig(d, path):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    try:
        return float(d) if d is not None else None
    except (TypeError, ValueError):
        return None


def _load():
    """team key -> {"name", "score" (0-100), "games"}. Cached."""
    if time.time() - _cache["t"] < _TTL and _cache["teams"]:
        return _cache["teams"]
    with _lock:
        if time.time() - _cache["t"] < _TTL and _cache["teams"]:
            return _cache["teams"]
        if time.time() < _cache.get("retry_at", 0):
            return _cache["teams"] or {}
        try:                                            # a fresh saved copy first (CBBD free tier is ~1,000 calls/month)
            with open(_STATS) as f:
                saved = json.load(f)
            if time.time() - float(saved.get("t", 0)) < _TTL and saved.get("teams"):
                _set_teams(saved["teams"], saved.get("season"), float(saved["t"]))
                return _cache["teams"]
        except Exception:
            pass
        k = _key()
        if not k:
            _cache.update(t=time.time(), err="CBBD_API_KEY not set")
            return {}
        try:
            import httpx
            season = int(os.environ.get("CBBD_SEASON") or _season())
            r = httpx.get(_BASE + "/stats/team/season", params={"season": season},
                          headers={"Authorization": "Bearer " + k, "Accept": "application/json"}, timeout=30)
            r.raise_for_status()
            rows = r.json() or []
        except Exception as e:
            # 429 = the monthly quota or a burst limit: wait 6 hours, not minutes
            wait = 6 * 3600 if "429" in str(e) else 1800
            _cache.update(retry_at=time.time() + wait, err=f"fetch: {e}"[:200])
            return _cache["teams"] or {}
        if rows and isinstance(rows[0], dict):
            _cache["sample_keys"] = {"top": sorted(rows[0].keys())[:40],
                                     "teamStats": sorted((rows[0].get("teamStats") or {}).keys())[:40]}
        rows = [x for x in rows if isinstance(x, dict) and (x.get("games") or 0) >= 3 and x.get("team")]
        if len(rows) < 100:
            _cache.update(retry_at=time.time() + 3 * 3600, err=f"only {len(rows)} teams with 3+ games")
            return _cache["teams"] or {}
        # percentile of every stat across D-I, then the weighted mean
        pct = {}
        for path, w, hib in _SPEC:
            vals = sorted(v for v in (_dig(x, path) for x in rows) if v is not None)
            if len(vals) < 100:
                continue
            n = len(vals)
            pos = {}
            for i, v in enumerate(vals):
                pos.setdefault(v, []).append(i)
            pct[path] = (vals, pos, n, w, hib)
        if not pct:
            _cache.update(retry_at=time.time() + 12 * 3600, err="no usable stat columns")
            return _cache["teams"] or {}
        teams = {}
        for x in rows:
            tot = wsum = 0.0
            for path, (vals, pos, n, w, hib) in pct.items():
                v = _dig(x, path)
                if v is None:
                    continue
                ii = pos[v]
                p = (sum(ii) / len(ii)) / max(1, n - 1)              # 0 worst .. 1 best (ascending)
                tot += w * (p if hib else 1 - p)
                wsum += w
            if wsum:
                teams[x["team"]] = {"name": x["team"], "score": round(100 * tot / wsum, 1),
                                    "games": x.get("games"), "conf": x.get("conference")}
        _set_teams(teams, season, time.time())
        try:
            with open(_STATS + ".tmp", "w") as f:
                json.dump({"t": time.time(), "season": season, "teams": teams}, f)
            os.replace(_STATS + ".tmp", _STATS)
        except Exception as e:
            print(f"[paper] stats save: {e}")
        return teams


def _set_teams(teams, season, t):
    try:
        import ncaab_provider as NP
        idx = {}
        for nm, v in teams.items():
            idx.setdefault(NP._canon(nm), v)
    except Exception:
        idx = {}
    _cache.update(t=t, teams=teams, idx=idx, err=None, season=season)


def _find(name):
    teams = _load()
    if not teams or not name:
        return None
    if name in teams:
        return teams[name]
    try:
        import ncaab_provider as NP
        c = NP._canon(name)
        idx = _cache.get("idx") or {}
        if c in idx:
            return idx[c]
        for alt in NP._CANON_ALIASES.get(c, ()):
            if alt in idx:
                return idx[alt]
    except Exception:
        pass
    return None


def lean(home, away):
    """{"side": "home"|"away", "edge": points of percentile, "home": score,
    "away": score} or None when either team is missing."""
    h, a = _find(home), _find(away)
    if not h or not a:
        return None
    e = round(h["score"] - a["score"], 1)
    return {"side": "home" if e >= 0 else "away", "edge": abs(e), "home": h["score"], "away": a["score"]}


def _notes_load():
    if _notes["d"] is not None and time.time() - _notes["t"] < 300:
        return _notes["d"]
    try:
        with open(_PATH) as f:
            d = json.load(f)
    except Exception:
        d = _notes["d"] or {}
    _notes.update(t=time.time(), d=d if isinstance(d, dict) else {})
    return _notes["d"]


def _notes_save(d):
    try:
        with open(_PATH + ".tmp", "w") as f:
            json.dump(d, f)
        os.replace(_PATH + ".tmp", _PATH)
    except Exception as e:
        print(f"[paper] save: {e}")


_bg = {"busy": False}


def _warm_async():
    """Load the stats off the request path (a board build never waits on CBBD)."""
    if _bg["busy"]:
        return
    _bg["busy"] = True

    def run():
        try:
            _load()
        finally:
            _bg["busy"] = False
    threading.Thread(target=run, daemon=True).start()


def note(ref, day, home, away):
    """Record the paper lean for a game once, before it starts. Non-blocking:
    when the stats aren't loaded yet it starts loading them and skips."""
    try:
        ref = str(ref)
        d = _notes_load()
        if ref in d:
            return d[ref]
        if (not _cache["teams"] or time.time() - _cache["t"] >= _TTL) and time.time() >= _cache.get("retry_at", 0):
            _warm_async()
            if not _cache["teams"]:
                return None
        ln = lean(home, away)
        if not ln:
            return None
        d[ref] = {"d": str(day), "h": home, "a": away, "side": ln["side"], "edge": ln["edge"],
                  "hs": ln["home"], "as": ln["away"], "at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"}
        if len(d) > 6000:                                   # keep the newest season's worth
            for k in sorted(d, key=lambda k: d[k].get("at", ""))[:len(d) - 6000]:
                d.pop(k, None)
        _notes_save(d)
        return d[ref]
    except Exception as e:
        print(f"[paper] note {ref}: {e}")
        return None


def noted(ref):
    return _notes_load().get(str(ref))


def evaluate(db, days=120):
    """Graded college games (vs the opening line) split by the paper lean."""
    from models import ATSResult
    notes = _notes_load()
    since = dt.datetime.now() - dt.timedelta(days=days)
    rows = db.query(ATSResult).filter(ATSResult.sport == "ncaab", ATSResult.settled_date >= since,
                                      ATSResult.result.in_(("cover", "no"))).all()
    acc = {}

    def add(k, won):
        a = acc.setdefault(k, [0, 0])
        a[0 if won else 1] += 1

    for r in rows:
        n = notes.get(str(r.ref))
        if not n or r.open_spread is None or r.actual_margin is None:
            continue
        sp = float(r.open_spread)
        if sp == 0 or float(r.actual_margin) + sp == 0:
            continue
        home_cov = float(r.actual_margin) + sp > 0
        dog = "home" if sp > 0 else "away"
        L = abs(sp)
        b = "<5" if L < 5 else "5-9.5" if L < 10 else "10+"
        paper_dog = n["side"] == dog
        dog_cov = home_cov if dog == "home" else not home_cov
        # the Pickle-style signal: back the dog when it's better on paper
        if paper_dog:
            add("paper on the dog: dog covers", dog_cov)
            add(f"paper on the dog, dog {b}: dog covers", dog_cov)
        else:
            add("paper on the favorite: favorite covers", not dog_cov)
        ours_won = r.result == "cover"
        ours_dog = r.pick_side == dog
        agree = r.pick_side == n["side"]
        add(f"our {'dog' if ours_dog else 'favorite'} reads, paper {'agrees' if agree else 'disagrees'}", ours_won)
        add("all our reads", ours_won)
    out = {k: {"w": v[0], "l": v[1], "n": v[0] + v[1], "pct": round(100 * v[0] / (v[0] + v[1]), 1)}
           for k, v in acc.items() if v[0] + v[1]}
    ag = out.get("our dog reads, paper agrees") or {"n": 0, "pct": 0}
    dg = out.get("our dog reads, paper disagrees") or {"n": 0, "pct": 100}
    n_dog = ag["n"] + dg["n"]
    on = n_dog >= GATE_MIN_N and ag["pct"] >= GATE_AGREE_MIN and dg["pct"] < GATE_DISAGREE_MAX
    return {"splits": out, "notes": len(notes), "graded_matched": sum(v[0] + v[1] for k, v in acc.items() if k == "all our reads"),
            "gate": {"on": on, "our_dog_reads": n_dog, "need": GATE_MIN_N, "agree_min_pct": GATE_AGREE_MIN,
                     "disagree_max_pct": GATE_DISAGREE_MAX,
                     "rule": "When on: a college underdog spread play needs the dog to be the better team on paper."}}


def gate(SessionLocal) -> bool:
    """The rule's on/off, re-checked every 6 hours."""
    if _gate["v"] is not None and time.time() - _gate["t"] < 6 * 3600:
        return _gate["v"]
    v = False
    try:
        with SessionLocal() as db:
            v = bool(evaluate(db)["gate"]["on"])
    except Exception as e:
        print(f"[paper] gate: {e}")
    _gate.update(t=time.time(), v=v)
    return v


def status():
    if not _cache["teams"]:
        _warm_async()                                   # never blocks, never hammers (retry_at)
    return {"teams": len(_cache["teams"]), "season": _cache.get("season"), "error": _cache.get("err"),
            "sample_keys": _cache.get("sample_keys"), "notes": len(_notes_load())}
