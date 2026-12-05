"""
ufc_model.py — a fighter model for UFC bouts, built from every UFC fight on
ufcstats.com (Greco1899/scrape_ufc_stats, refreshed weekly upstream).

What it does
  * Walks every UFC fight in date order and keeps, for each fighter, the state
    they carried INTO each bout: an Elo rating (finishes move it more than split
    decisions), shrunk per-minute striking / grappling rates with recent fights
    weighted more, knockdowns landed and absorbed, KO losses, streak, layoff,
    age, reach, height and stance.
  * Turns a matchup into the difference of those numbers (fighter A minus B) and
    scores it with a logistic model whose weights live in ufc_model_coef.json.
    The weights are fitted offline by a walk-forward test (train on fights
    before a year, test on that year) and checked against historical market prices.
  * Explains the pick: the features that moved the number the most, in plain
    English ("+4 in reach", "lands 2.1 more significant strikes a minute").

Runtime
  refresh()   downloads the CSVs, rebuilds every fighter's current state and
              saves /data/ufc_fighters.json (daily; falls back to the copy on disk).
  predict(a, b, when=None, rounds=3) -> {"p_a", "reasons", ...} or None when
              either fighter is unknown.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import os
import re
import threading
import time
import unicodedata

BASE_URL = "https://raw.githubusercontent.com/Greco1899/scrape_ufc_stats/main/"
FILES = ("ufc_event_details", "ufc_fight_results", "ufc_fight_stats", "ufc_fighter_tott")
_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = "/data" if os.path.isdir("/data") else _HERE
STATE_FILE = os.path.join(_DATA, "ufc_fighters.json")
COEF_FILE = os.path.join(_HERE, "ufc_model_coef.json")
SEED_FILE = os.path.join(_HERE, "ufc_fighters_seed.json")   # shipped copy, used until the first rebuild

# ---------------------------------------------------------------- tuning knobs
ELO_START = 1500.0
ELO_K_NEW = 70.0          # first few UFC fights move the rating more
ELO_K = 55.0              # high K: MMA form is streaky; tuned by walk-forward log-loss
ELO_NEW_FIGHTS = 4
METHOD_MULT = {"ko": 1.2, "sub": 1.2, "dec_u": 1.0, "dec_m": 0.8, "dec_s": 0.6, "other": 0.8}
DECAY = 0.72              # per-fight weight on the past for rate stats
PRIOR_MIN = 12.0          # minutes of league-average "prior" mixed into each rate
PRIOR_ATT = 40.0          # attempts of prior mixed into accuracy / defence
PRIOR_TD_ATT = 6.0

# league-average priors (per minute unless noted), refreshed from the data
PRIORS = {"slpm": 3.8, "sapm": 3.8, "acc": 0.46, "def": 0.54, "td15": 1.4,
          "tdacc": 0.36, "tddef": 0.64, "sub15": 0.4, "ctrl": 0.19, "kd15": 0.3}   # UFC 2015-26 averages

FEATURES = ["elo", "slpm", "sapm", "acc", "def", "td15", "tddef", "tdabs15", "sub15",
            "ctrl", "kd15", "kdabs15", "age", "age_old", "reach", "height", "exp",
            "layoff", "ko_recent", "streak", "debut", "stance"]


# ---------------------------------------------------------------- helpers
def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z ]", " ", s.lower().replace("-", " ").replace("'", ""))
    toks = [t for t in s.split() if t not in ("jr", "sr", "ii", "iii", "iv")]
    return " ".join(toks)


def _pdate(s):
    s = (s or "").strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _of(s):
    """'11 of 25' -> (11, 25)."""
    try:
        a, b = str(s).split(" of ")
        return int(a), int(b)
    except Exception:
        return 0, 0


def _mmss(s):
    try:
        m, sec = str(s).strip().split(":")
        return int(m) * 60 + int(sec)
    except Exception:
        return 0


def _inches(s):
    s = (s or "").strip()
    m = re.match(r"(\d+)' ?(\d+)", s)
    if m:
        return int(m.group(1)) * 12 + int(m.group(2))
    m = re.match(r"(\d+(?:\.\d+)?)\"", s)
    if m:
        return float(m.group(1))
    return None


def _round_lengths(fmt):
    m = re.search(r"\(([\d\-]+)\)", fmt or "")
    if m:
        try:
            return [int(x) * 60 for x in m.group(1).split("-")]
        except ValueError:
            pass
    return [300] * 5


def _method_key(method, details=""):
    m = (method or "").strip().lower()
    if "ko" in m:
        return "ko"
    if "submission" in m:
        return "sub"
    if "split" in m:
        return "dec_s"
    if "majority" in m:
        return "dec_m"
    if "decision" in m:
        return "dec_u"
    return "other"


def _sig(x):
    return 1.0 / (1.0 + math.exp(-x))


_WC_LBS = (("strawweight", 115), ("flyweight", 125), ("bantamweight", 135), ("featherweight", 145),
           ("lightweight", 155), ("welterweight", 170), ("middleweight", 185),
           ("light heavyweight", 205), ("heavyweight", 265))


def wc_lbs(wc):
    """'Women's Flyweight Bout' -> 125; None for catchweight/unknown."""
    w = (wc or "").lower()
    for name, lbs in sorted(_WC_LBS, key=lambda t: -len(t[0])):
        if name in w:
            return lbs
    return None


def _lbs(s):
    m = re.match(r"\s*(\d+)", s or "")
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- loading
SPLIT_NAMES = {}      # name -> [weights] for names shared by two different fighters


def _split_key(name, wc):
    ws = SPLIT_NAMES.get(name)
    if not ws:
        return name
    lb = wc_lbs(wc)
    w = min(ws, key=lambda x: abs(x - lb)) if lb else ws[0]
    return f"{name} #{w}"


def _read(name, src_dir=None):
    if src_dir:
        with open(os.path.join(src_dir, name + ".csv"), newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    import httpx
    r = httpx.get(BASE_URL + name + ".csv", timeout=60, follow_redirects=True)
    r.raise_for_status()
    return list(csv.DictReader(io.StringIO(r.text)))


def load_fights(src_dir=None):
    """Every UFC bout, oldest first, as dicts with per-fighter totals attached."""
    ev = {(r["EVENT"] or "").strip(): _pdate(r["DATE"]) for r in _read("ufc_event_details", src_dir)}
    tott, multi = {}, {}
    for r in _read("ufc_fighter_tott", src_dir):
        k = norm_name(r["FIGHTER"])
        ent = {"reach": _inches(r.get("REACH")), "height": _inches(r.get("HEIGHT")),
               "stance": (r.get("STANCE") or "").strip().lower(), "dob": _pdate(r.get("DOB")),
               "lbs": _lbs(r.get("WEIGHT"))}
        multi.setdefault(k, []).append(ent)
        tott.setdefault(k, ent)
    # Two different active fighters sharing a name (Bruno Silva at 125 and 185):
    # split them by the weight they fight at, so one record doesn't absorb the other's.
    split = {k: v for k, v in multi.items()
             if len(v) > 1 and len({e["lbs"] for e in v if e["lbs"]}) > 1
             and max(e["lbs"] or 0 for e in v) - min(e["lbs"] or 999 for e in v) >= 25}
    for k, ents in split.items():
        for e in ents:
            tott[f"{k} #{e['lbs']}"] = e
    SPLIT_NAMES.clear()
    SPLIT_NAMES.update({k: sorted(e["lbs"] for e in v if e["lbs"]) for k, v in split.items()})
    stats = {}
    for r in _read("ufc_fight_stats", src_dir):
        key = ((r["EVENT"] or "").strip(), (r["BOUT"] or "").strip(), norm_name(r["FIGHTER"]))
        t = stats.setdefault(key, {"kd": 0, "sl": 0, "sa": 0, "tdl": 0, "tda": 0, "sub": 0, "ctrl": 0})
        try:
            t["kd"] += int(float(r["KD"] or 0))
        except ValueError:
            pass
        l, a = _of(r["SIG.STR."])
        t["sl"] += l
        t["sa"] += a
        l, a = _of(r["TD"])
        t["tdl"] += l
        t["tda"] += a
        try:
            t["sub"] += int(float(r["SUB.ATT"] or 0))
        except ValueError:
            pass
        t["ctrl"] += _mmss(r["CTRL"])
    fights, seen = [], set()
    for r in _read("ufc_fight_results", src_dir):
        url = (r.get("URL") or "").strip()
        if url in seen:
            continue
        seen.add(url)
        evn = (r["EVENT"] or "").strip()
        d = ev.get(evn)
        bout = (r["BOUT"] or "").strip()
        if not d or " vs. " not in bout:
            continue
        a, b = [x.strip() for x in bout.split(" vs. ", 1)]
        oc = (r["OUTCOME"] or "").strip().upper()
        res = {"W/L": 1.0, "L/W": 0.0, "D/D": 0.5}.get(oc)   # NC -> None (skip rating)
        lens = _round_lengths(r.get("TIME FORMAT"))
        try:
            rnd = int(r["ROUND"])
        except (TypeError, ValueError):
            rnd = 1
        secs = sum(lens[:max(0, rnd - 1)]) + _mmss(r["TIME"])
        na, nb = _split_key(norm_name(a), r["WEIGHTCLASS"]), _split_key(norm_name(b), r["WEIGHTCLASS"])
        fights.append({
            "date": d, "event": evn, "a": a, "b": b, "na": na, "nb": nb, "res": res,
            "method": _method_key(r["METHOD"]), "method_raw": (r["METHOD"] or "").strip(),
            "secs": max(secs, 30), "rounds": len(lens), "wc": (r["WEIGHTCLASS"] or "").strip(),
            "sa": stats.get((evn, bout, norm_name(a))), "sb": stats.get((evn, bout, norm_name(b))), "url": url,
        })
    fights.sort(key=lambda f: (f["date"], f["url"]))
    return fights, tott


# ---------------------------------------------------------------- fighter state
def _new_state():
    return {"elo": ELO_START, "n": 0, "w": 0, "l": 0, "last": None, "streak": 0,
            "ko_l": [], "min": 0.0,
            # decayed sums: minutes, sig landed/att, sig absorbed/opp att, td landed/att,
            # opp td landed/att, sub att, ctrl secs, opp ctrl secs, kd, kd absorbed
            "S": {k: 0.0 for k in ("t", "sl", "satt", "sab", "oatt", "tdl", "tda", "otdl",
                                   "otda", "sub", "ctrl", "octrl", "kd", "kda")},
            # undecayed UFC career sums (minutes with round stats only) for the
            # tale of the tape - the same figures ufcstats.com prints
            "C": {k: 0.0 for k in ("t", "sl", "satt", "sab", "oatt", "tdl", "tda", "otdl", "otda", "sub")},
            "wc": ""}


def _rate(S, k, per=1.0, prior=None):
    p = PRIORS[prior] if prior else 0.0
    return (S[k] + p / per * PRIOR_MIN) / (S["t"] + PRIOR_MIN) * per


def snapshot(st, tt, when):
    """Feature-ready numbers for one fighter going into a bout on `when`."""
    S = st["S"]
    age = None
    if tt and tt.get("dob") and when:
        age = (when - tt["dob"]).days / 365.25
    lay = (when - st["last"]).days if (st["last"] and when) else None
    return {
        "elo": st["elo"],
        "slpm": _rate(S, "sl", 1, "slpm"),
        "sapm": _rate(S, "sab", 1, "sapm"),
        "acc": (S["sl"] + PRIORS["acc"] * PRIOR_ATT) / (S["satt"] + PRIOR_ATT),
        "def": 1 - (S["sab"] + (1 - PRIORS["def"]) * PRIOR_ATT) / (S["oatt"] + PRIOR_ATT),
        "td15": _rate(S, "tdl", 15, "td15"),
        "tddef": 1 - (S["otdl"] + (1 - PRIORS["tddef"]) * PRIOR_TD_ATT) / (S["otda"] + PRIOR_TD_ATT),
        "tdabs15": (S["otdl"] + PRIORS["td15"] / 15 * PRIOR_MIN) / (S["t"] + PRIOR_MIN) * 15,
        "sub15": _rate(S, "sub", 15, "sub15"),
        "ctrl": (S["ctrl"] / 60 - S["octrl"] / 60) / (S["t"] + PRIOR_MIN),
        "kd15": _rate(S, "kd", 15, "kd15"),
        "kdabs15": (S["kda"] + PRIORS["kd15"] / 15 * PRIOR_MIN) / (S["t"] + PRIOR_MIN) * 15,
        "age": age, "reach": (tt or {}).get("reach"), "height": (tt or {}).get("height"),
        "stance": (tt or {}).get("stance") or "",
        "n": st["n"], "w": st["w"], "l": st["l"], "streak": st["streak"],
        "layoff": lay, "ko_recent": sum(1 for x in st["ko_l"][-3:] if x),
        "minutes": round(st["min"], 1),
    }


def _update(st, mine, theirs, res, method, secs, when):
    """Fold one finished bout into a fighter's state (rates + record; Elo is done pairwise)."""
    d = DECAY
    S = st["S"]
    for k in S:
        S[k] *= d
    mins = secs / 60.0
    S["t"] += mins
    st["min"] += mins
    if mine and theirs:
        C = st.setdefault("C", {k: 0.0 for k in ("t", "sl", "satt", "sab", "oatt", "tdl", "tda",
                                                  "otdl", "otda", "sub")})
        C["t"] += mins
        for k, v in (("sl", mine["sl"]), ("satt", mine["sa"]), ("sab", theirs["sl"]),
                     ("oatt", theirs["sa"]), ("tdl", mine["tdl"]), ("tda", mine["tda"]),
                     ("otdl", theirs["tdl"]), ("otda", theirs["tda"]), ("sub", mine["sub"])):
            C[k] += v
        S["sl"] += mine["sl"]
        S["satt"] += mine["sa"]
        S["sab"] += theirs["sl"]
        S["oatt"] += theirs["sa"]
        S["tdl"] += mine["tdl"]
        S["tda"] += mine["tda"]
        S["otdl"] += theirs["tdl"]
        S["otda"] += theirs["tda"]
        S["sub"] += mine["sub"]
        S["ctrl"] += mine["ctrl"]
        S["octrl"] += theirs["ctrl"]
        S["kd"] += mine["kd"]
        S["kda"] += theirs["kd"]
    else:   # no round stats: count the time at league-average rates
        for k, p in (("sl", "slpm"), ("sab", "sapm")):
            S[k] += PRIORS[p] * mins
        S["satt"] += PRIORS["slpm"] * mins / PRIORS["acc"]
        S["oatt"] += PRIORS["sapm"] * mins / (1 - PRIORS["def"])
    st["n"] += 1
    if res == 1.0:
        st["w"] += 1
        st["streak"] = st["streak"] + 1 if st["streak"] > 0 else 1
    elif res == 0.0:
        st["l"] += 1
        st["streak"] = st["streak"] - 1 if st["streak"] < 0 else -1
    st["ko_l"].append(1 if (res == 0.0 and method == "ko") else 0)
    st["ko_l"] = st["ko_l"][-5:]
    st["last"] = when


def _elo_update(sa, sb, res, method):
    ea = 1 / (1 + 10 ** ((sb["elo"] - sa["elo"]) / 400))
    mult = METHOD_MULT.get(method, 0.8) if res in (0.0, 1.0) else 0.6
    ka = (ELO_K_NEW if sa["n"] < ELO_NEW_FIGHTS else ELO_K) * mult
    kb = (ELO_K_NEW if sb["n"] < ELO_NEW_FIGHTS else ELO_K) * mult
    sa["elo"] += ka * (res - ea)
    sb["elo"] -= kb * (res - ea)


def walk(fights, tott, on_fight=None):
    """Replay every bout in order. `on_fight(f, snapA, snapB)` sees pre-fight
    snapshots (for training/backtests). Returns the final state per fighter."""
    states = {}
    for f in fights:
        sa = states.setdefault(f["na"], _new_state())
        sb = states.setdefault(f["nb"], _new_state())
        if on_fight is not None:
            on_fight(f, snapshot(sa, tott.get(f["na"]), f["date"]),
                     snapshot(sb, tott.get(f["nb"]), f["date"]))
        if f["res"] is not None:
            _elo_update(sa, sb, f["res"], f["method"])
        ra = f["res"]
        rb = None if ra is None else 1 - ra
        _update(sa, f["sa"], f["sb"], ra, f["method"], f["secs"], f["date"])
        _update(sb, f["sb"], f["sa"], rb, f["method"], f["secs"], f["date"])
        sa["wc"] = sb["wc"] = f["wc"]
    return states


# ---------------------------------------------------------------- features
def _stance_edge(a, b):
    sa, sb = a.get("stance", ""), b.get("stance", "")
    if sa == "southpaw" and sb == "orthodox":
        return 1.0
    if sb == "southpaw" and sa == "orthodox":
        return -1.0
    return 0.0


def _lay(x):
    """Ring-rust term: 0 for a normal 2-8 month gap, grows with long layoffs."""
    if x is None:
        return 0.0
    return max(0.0, math.log(max(x, 1) / 365.0)) if x > 365 else 0.0


def features(a, b):
    """Difference vector A - B (dict keyed by FEATURES)."""
    def diff(k, default=0.0):
        x, y = a.get(k), b.get(k)
        if x is None or y is None:
            return default
        return x - y
    age_a, age_b = a.get("age"), b.get("age")
    return {
        "elo": (a["elo"] - b["elo"]) / 100.0,
        "slpm": diff("slpm"), "sapm": diff("sapm"),
        "acc": diff("acc") * 10, "def": diff("def") * 10,
        "td15": diff("td15"), "tddef": diff("tddef") * 10, "tdabs15": diff("tdabs15"),
        "sub15": diff("sub15"), "ctrl": diff("ctrl") * 10,
        "kd15": diff("kd15"), "kdabs15": diff("kdabs15"),
        "age": diff("age") / 5.0 if (age_a and age_b) else 0.0,
        "age_old": ((max(0, (age_a or 30) - 32) - max(0, (age_b or 30) - 32)) / 3.0
                    if (age_a and age_b) else 0.0),
        "reach": diff("reach") / 3.0, "height": diff("height") / 3.0,
        "exp": math.log1p(a["n"]) - math.log1p(b["n"]),
        "layoff": _lay(a.get("layoff")) - _lay(b.get("layoff")),
        "ko_recent": a["ko_recent"] - b["ko_recent"],
        "streak": max(-4, min(4, a["streak"])) / 2.0 - max(-4, min(4, b["streak"])) / 2.0,
        "debut": (1.0 if a["n"] == 0 else 0.0) - (1.0 if b["n"] == 0 else 0.0),
        "stance": _stance_edge(a, b),
    }


# ---------------------------------------------------------------- scoring
_coef = None


def coef():
    global _coef
    if _coef is None:
        try:
            with open(COEF_FILE) as f:
                _coef = json.load(f)
        except Exception:
            _coef = {}
    return _coef


def score(x, c=None):
    c = c or coef()
    w = c.get("w") or {}
    z = sum(w.get(k, 0.0) * x.get(k, 0.0) for k in FEATURES)
    return _sig(z), z


# ---------------------------------------------------------------- live state
_state = {"fighters": {}, "built": None, "n_fights": 0}
_lock = threading.Lock()
_alias = {}


def _snap_json(st, tt):
    s = dict(st)
    s["S"] = {k: round(v, 3) for k, v in st["S"].items()}
    if st.get("C"):
        s["C"] = {k: round(v, 1) for k, v in st["C"].items()}
    s["last"] = st["last"].isoformat() if st["last"] else None
    t = dict(tt or {})
    if t.get("dob"):
        t["dob"] = t["dob"].isoformat()
    s["tt"] = t
    return s


def build_state(src_dir=None, keep_years=8):
    fights, tott = load_fights(src_dir)
    states = walk(fights, tott)
    cutoff = (fights[-1]["date"] if fights else dt.date.today()) - dt.timedelta(days=365 * keep_years)
    out = {}
    names = {}
    for f in fights:
        names[f["na"]] = f["a"]
        names[f["nb"]] = f["b"]
    for k, st in states.items():
        if st["last"] and st["last"] >= cutoff:
            js = _snap_json(st, tott.get(k))
            js["name"] = names.get(k, k)
            out[k] = js
    return {"built": dt.datetime.utcnow().isoformat(timespec="seconds"),
            "through": fights[-1]["date"].isoformat() if fights else None,
            "n_fights": len(fights), "fighters": out, "split": dict(SPLIT_NAMES)}


def _load_disk():
    for fn in (STATE_FILE, SEED_FILE):
        try:
            with open(fn) as f:
                js = json.load(f)
            if js.get("fighters"):
                if fn == SEED_FILE:
                    js["built"] = "2000-01-01T00:00:00"     # force a rebuild when online
                    js["seed"] = True
                return js
        except Exception:
            continue
    return None


def _install(js):
    if not js or not js.get("fighters"):
        return False
    with _lock:
        _state.update(js)
        _alias.clear()
        for k, v in js["fighters"].items():
            if "#" in k:
                continue
            toks = k.split()
            if len(toks) >= 2:
                _alias.setdefault((toks[0][:1], toks[-1]), []).append(k)
                _alias.setdefault(("", toks[-1]), []).append(k)
    return True


def refresh(force=False, max_age_h=20):
    """Rebuild from the upstream CSVs when the saved copy is older than max_age_h."""
    js = _load_disk()
    if js and not force:
        try:
            age = (dt.datetime.utcnow() - dt.datetime.fromisoformat(js["built"])).total_seconds() / 3600
        except Exception:
            age = 999
        if age < max_age_h:
            _install(js)
            return {"ok": True, "source": "disk", "built": js.get("built"), "fighters": len(js["fighters"])}
    try:
        t0 = time.time()
        js = build_state()
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(js, f, separators=(",", ":"))
        os.replace(tmp, STATE_FILE)
        _install(js)
        return {"ok": True, "source": "upstream", "built": js["built"], "through": js["through"],
                "fighters": len(js["fighters"]), "secs": round(time.time() - t0, 1)}
    except Exception as e:
        ok = _install(js) if js else False
        return {"ok": ok, "source": "disk" if ok else None, "error": str(e)[:200]}


def ensure():
    if not _state["fighters"]:
        js = _load_disk()
        if js:
            _install(js)
    return bool(_state["fighters"])


def find(name, wc=None):
    """Look a fighter up by display name (accents, Jr., nickname spellings tolerated).
    `wc` (the bout's weight class) separates two fighters who share a name."""
    if not ensure():
        return None
    k = norm_name(name)
    F = _state["fighters"]
    ws = (_state.get("split") or {}).get(k)
    if ws:
        lb = wc_lbs(wc)
        w = min(ws, key=lambda x: abs(x - lb)) if lb else None
        if w is not None and f"{k} #{w}" in F:
            return F[f"{k} #{w}"]
        live = [F[f"{k} #{x}"] for x in ws if f"{k} #{x}" in F]
        return max(live, key=lambda j: j.get("last") or "") if live else None
    if k in F:
        return F[k]
    toks = k.split()
    if len(toks) >= 2:
        c = _alias.get((toks[0][:1], toks[-1])) or []
        if len(c) == 1:
            return F[c[0]]
        # "Alex Volkanovski" vs "Alexander Volkanovski"
        c2 = [x for x in c if x.split()[0].startswith(toks[0][:3])]
        if len(c2) == 1:
            return F[c2[0]]
        # drop a middle name / second surname
        for cand in _alias.get(("", toks[-1])) or []:
            ct = cand.split()
            if ct[0] == toks[0]:
                return F[cand]
        for cand in F:
            ct = cand.split()
            if len(ct) >= 2 and ct[0] == toks[0] and ct[1] == toks[1]:
                return F[cand]
    return None


def _from_json(js):
    st = dict(js)
    st["last"] = dt.date.fromisoformat(js["last"]) if js.get("last") else None
    tt = dict(js.get("tt") or {})
    if tt.get("dob"):
        tt["dob"] = dt.date.fromisoformat(tt["dob"])
    return st, tt


_LABEL = {
    "elo": "rating", "slpm": "striking output", "sapm": "strikes absorbed", "acc": "striking accuracy",
    "def": "striking defense", "td15": "takedowns", "tddef": "takedown defense",
    "tdabs15": "gets taken down", "sub15": "submission threat", "ctrl": "control time",
    "kd15": "knockdown power", "kdabs15": "chin (knockdowns absorbed)", "age": "age",
    "age_old": "age curve", "reach": "reach", "height": "height", "exp": "UFC experience",
    "layoff": "layoff", "ko_recent": "recent KO losses", "streak": "momentum",
    "debut": "UFC debut", "stance": "southpaw angle",
}


def _reason_text(k, sa, sb, na, nb):
    """One plain-English line for feature k, phrased for the fighter it favors (na)."""
    def f1(v):
        return f"{v:.1f}"
    if k == "elo":
        return f"{na} has the stronger UFC résumé (rating {sa['elo']:.0f} vs {sb['elo']:.0f})"
    if k == "slpm":
        return f"{na} lands {f1(sa['slpm'])} significant strikes a minute ({nb}: {f1(sb['slpm'])})"
    if k == "sapm":
        return f"{na} absorbs {f1(sa['sapm'])} a minute to {nb}'s {f1(sb['sapm'])}"
    if k == "acc":
        return f"{na} is more accurate ({sa['acc']*100:.0f}% vs {sb['acc']*100:.0f}%)"
    if k == "def":
        return f"{na} is harder to hit ({sa['def']*100:.0f}% strike defense vs {sb['def']*100:.0f}%)"
    if k == "td15":
        return f"{na} averages {f1(sa['td15'])} takedowns per 15 min ({nb}: {f1(sb['td15'])})"
    if k == "tddef":
        return f"{na} stuffs {sa['tddef']*100:.0f}% of takedowns ({nb}: {sb['tddef']*100:.0f}%)"
    if k == "tdabs15":
        return f"{nb} gets taken down more ({f1(sb['tdabs15'])} per 15 min)"
    if k == "sub15":
        return f"{na} hunts submissions ({f1(sa['sub15'])} attempts per 15 min)"
    if k == "ctrl":
        return f"{na} wins the control-time battle"
    if k == "kd15":
        return f"{na} has more knockdown power ({sa['kd15']:.2f} per 15 min vs {sb['kd15']:.2f})"
    if k == "kdabs15":
        return f"{nb} has been dropped more often ({sb['kdabs15']:.2f} knockdowns absorbed per 15 min)"
    if k in ("age", "age_old"):
        if sa.get("age") and sb.get("age"):
            return (f"Age curve favors {na}: {sa['age']:.0f} years old to {nb}'s {sb['age']:.0f}")
        return None
    if k == "reach":
        if sa.get("reach") and sb.get("reach"):
            return f"{na} has a {abs(sa['reach']-sb['reach']):.0f}\" reach edge"
        return None
    if k == "height":
        if sa.get("height") and sb.get("height"):
            return f"{na} is {abs(sa['height']-sb['height']):.0f}\" taller"
        return None
    if k == "exp":
        if sa["n"] > sb["n"]:
            return f"{na} has more UFC fights ({sa['n']} vs {sb['n']})"
        return None          # the fresher fighter's "edge" here is just age/mileage, not a scouting fact
    if k == "layoff":
        lay = sb.get("layoff")
        if lay:
            return f"{nb} returns from a {lay/30.4:.0f}-month layoff"
        return None
    if k == "ko_recent":
        return f"{nb} was stopped by strikes {sb['ko_recent']}x in the last 3 fights"
    if k == "streak":
        if sa["streak"] > 0:
            return f"{na} is on a {sa['streak']}-fight win streak"
        if sb["streak"] < 0:
            return f"{nb} has lost {-sb['streak']} straight"
        return None
    if k == "debut":
        return f"{nb} is making their UFC debut"
    if k == "stance":
        return f"{na} is a southpaw facing an orthodox fighter"
    return None


_unmatched = {}


def _debut_json(name):
    """A fighter with no UFC bouts: league-average rates, rating at the start."""
    st = _new_state()
    js = _snap_json(st, None)
    js["name"] = name
    js["debut"] = True
    return js


def blend(p_model, p_market):
    """Market price + fighter model, in log-odds space, with the weights fitted on
    2012-26 closing prices (ufc_model_coef.json). The market carries ~all of its
    own weight; the model adds a measured nudge where the two disagree."""
    b = coef().get("blend") or {}
    wm, wf = float(b.get("market", 1.0)), float(b.get("model", 0.0))

    def lg(p):
        p = min(max(float(p), 1e-4), 1 - 1e-4)
        return math.log(p / (1 - p))
    return _sig(wm * lg(p_market) + wf * lg(p_model))


def predict(name_a, name_b, when=None, top=4, allow_debut=True, wc=None):
    """P(A beats B) plus the biggest reasons either way. A fighter with no UFC
    bouts is scored as a debutant only when the opponent IS known (so a name we
    simply failed to match can't turn a whole bout into guesswork); otherwise None."""
    c = coef()
    if not c.get("w"):
        return None
    ja, jb = find(name_a, wc), find(name_b, wc)
    if not ja:
        _unmatched[name_a] = time.time()
    if not jb:
        _unmatched[name_b] = time.time()
    if (not ja and not jb) or (ja is not None and ja is jb):
        return None
    if not ja or not jb:
        if not allow_debut:
            return None
        ja = ja or _debut_json(name_a)
        jb = jb or _debut_json(name_b)
    when = when or dt.date.today()
    sa_st, ta = _from_json(ja)
    sb_st, tb = _from_json(jb)
    sa, sb = snapshot(sa_st, ta, when), snapshot(sb_st, tb, when)
    x = features(sa, sb)
    p, z = score(x, c)
    w = c["w"]
    contrib = sorted(((w.get(k, 0) * x[k], k) for k in FEATURES if abs(w.get(k, 0) * x[k]) > 0.07),
                     key=lambda t: -abs(t[0]))
    reasons = []
    rate_keys = {"slpm", "sapm", "acc", "def", "td15", "tddef", "tdabs15", "sub15", "ctrl",
                 "kd15", "kdabs15", "ko_recent", "streak"}
    green = sa["n"] == 0 or sb["n"] == 0
    for v, k in contrib:
        if green and k in rate_keys:
            continue            # a debutant's "rates" are league averages, not a scouting fact
        fav_a = v > 0
        line = (_reason_text(k, sa, sb, ja["name"], jb["name"]) if fav_a
                else _reason_text(k, sb, sa, jb["name"], ja["name"]))
        if line:
            reasons.append({"side": "a" if fav_a else "b", "key": k, "label": _LABEL.get(k, k),
                            "text": line, "weight": round(abs(v), 3)})
        if len(reasons) >= top:
            break

    def card(s, j):
        return {"name": j["name"], "ufc_record": f"{s['w']}-{s['l']}", "ufc_fights": s["n"],
                "elo": round(s["elo"]), "slpm": round(s["slpm"], 2), "sapm": round(s["sapm"], 2),
                "acc": round(s["acc"], 3), "def": round(s["def"], 3), "td15": round(s["td15"], 2),
                "tddef": round(s["tddef"], 3), "sub15": round(s["sub15"], 2),
                "kd15": round(s["kd15"], 2), "age": round(s["age"], 1) if s.get("age") else None,
                "reach": s.get("reach"), "height": s.get("height"), "stance": s.get("stance") or None,
                "layoff_days": s.get("layoff"), "streak": s["streak"],
                "career": career(j)}

    def career(j):
        C = j.get("C") or {}
        t = C.get("t") or 0
        if t < 5:
            return None

        def r(a, b, k=1.0):
            return round(a / b * k, 3) if b else None
        return {"minutes": round(t), "slpm": r(C["sl"], t), "acc": r(C["sl"], C["satt"]),
                "sapm": r(C["sab"], t), "def": (round(1 - C["sab"] / C["oatt"], 3) if C["oatt"] else None),
                "td15": r(C["tdl"], t, 15), "tdacc": r(C["tdl"], C["tda"]),
                "tddef": (round(1 - C["otdl"] / C["otda"], 3) if C["otda"] else None),
                "sub15": r(C["sub"], t, 15)}
    ca, cb = card(sa, ja), card(sb, jb)
    ca["debut"], cb["debut"] = bool(ja.get("debut")), bool(jb.get("debut"))
    return {"p_a": round(p, 4), "z": round(z, 3), "reasons": reasons,
            "a": ca, "b": cb, "built": _state.get("built"),
            "through": _state.get("through"), "model": c.get("version")}


def status():
    c = coef()
    return {"model": c.get("version"), "fitted": c.get("fitted"), "built": _state.get("built"),
            "through": _state.get("through"), "fighters": len(_state.get("fighters") or {}),
            "n_fights": _state.get("n_fights"), "blend": c.get("blend"),
            "backtest": c.get("backtest"),
            "unmatched": sorted(_unmatched, key=lambda k: -_unmatched[k])[:40]}
