"""
ncaab_provider.py
-----------------
File-backed adjusted-efficiency lookup + win-probability model for men's NCAA
basketball, fed by ncaab_ratings.json (refresh_cbbd_ratings.py). No network on
the request path.

Model (standard Pythagorean efficiency):
    league avg efficiency = avg_eff (points per 100 possessions)
    home_eff = AdjO_home * AdjD_away / avg_eff   (expected pts/100 for home)
    away_eff = AdjO_away * AdjD_home / avg_eff
    margin   = (home_eff - away_eff) * tempo/100 + HOME_COURT
    total    = (home_eff + away_eff) * tempo/100
    P(home)  = normal CDF of margin / MARGIN_SD   (CBB margin SD ~ 11 pts)

Returns None (caller falls back to win%-Elo) if the file is missing or a team
can't be matched.
"""
from __future__ import annotations
import os
import json
import math
import re
import unicodedata

_REPO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ncaab_ratings.json")


def _updated_of(path):
    try:
        with open(path) as f:
            return str((json.load(f) or {}).get("updated") or "")
    except Exception:
        return ""


def _pick_path():
    """The freshest ratings file. The repo copy is rebuilt on GitHub's runners
    (Torvik blocks this server); /data holds whatever this server built itself.
    Whichever was updated last wins, so an old /data file can never shadow a
    newer committed one (it did: the site sat on stale ratings)."""
    if os.environ.get("NCAAB_RATINGS_PATH"):
        return os.environ["NCAAB_RATINGS_PATH"]
    cands = [p for p in ("/data/ncaab_ratings.json", _REPO_PATH, "ncaab_ratings.json") if os.path.exists(p)]
    if not cands:
        return "ncaab_ratings.json"
    # a file for the season being played beats any other, however new
    cur = [p for p in cands if _season_of(p) == _current_season()]
    return max(cur or cands, key=_updated_of)


def _season_of(path):
    try:
        with open(path) as f:
            return int((json.load(f) or {}).get("season") or 0)
    except Exception:
        return 0


def _current_season():
    import datetime as _dt
    t = _dt.date.today()
    if t.month >= 11:
        return t.year + 1
    if t.month <= 4:
        return t.year
    return t.year          # offseason: the season that just ended


_PATH = _pick_path()
HOME_COURT = float(os.environ.get("NCAAB_HOME_COURT", "3.5"))
MARGIN_SD = float(os.environ.get("NCAAB_MARGIN_SD", "11.0"))
_data = None
_logged_miss = set()

# norm(espn location) -> norm(cbbd team), seeded with common men's-CBB oddities.
_ALIASES = {
    "connecticut": "uconn", "uconn": "connecticut",
    "saintmarys": "stmarys", "stmarys": "saintmarys",
    "stjohns": "saintjohns", "saintjohns": "stjohns",
    "ole miss".replace(" ", ""): "mississippi", "mississippi": "olemiss",
    "nccentral": "northcarolinacentral",
}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(c for c in s.lower() if c.isalnum())


def _canon(s: str) -> str:
    """Name key that survives both ratings spellings: Torvik writes "Ohio St." and
    "Saint Mary's", CBBD writes "Ohio State" / "St. Mary's", ESPN "Ohio State"."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ")
    toks = re.sub(r"[^a-z0-9]+", " ", s).split()
    toks = ["st" if t in ("state", "saint") else t for t in toks]
    if len(toks) > 1 and toks[-1] == "university":
        toks = toks[:-1]
    return "".join(toks)


# canon(ESPN location) -> canon(ratings name), for schools the two spell differently.
# Exact matches only: a prefix rule here once sent every "Mississippi ..." school
# (State, Valley State) to Ole Miss's rating.
_CANON_ALIASES = {
    # ESPN names Torvik spells differently. Without these four the model treated
    # the team as non-D1 and handed its opponent a default 18+ point win.
    "selouisiana": ("southeasternlouisiana",), "southeasternlouisiana": ("selouisiana",),
    "southcarolinaupstate": ("uscupstate",), "uscupstate": ("southcarolinaupstate",),
    "uic": ("illinoischicago",), "illinoischicago": ("uic",),
    "utmartin": ("tennesseemartin",), "tennesseemartin": ("utmartin",),
    "olemiss": ("mississippi",), "mississippi": ("olemiss",),
    "uconn": ("connecticut",), "connecticut": ("uconn",),
    "appst": ("appalachianst",), "appalachianst": ("appst",),
    "nccentral": ("northcarolinacentral",), "northcarolinacentral": ("nccentral",),
    "longisland": ("liu", "liubrooklyn"), "liu": ("longisland",),
    "kansascity": ("umkc", "missourikansascity"), "umkc": ("kansascity",),
    "iuindianapolis": ("iupui", "iuindy"), "iupui": ("iuindianapolis",),
    "lsuneworleans": ("neworleans",), "neworleans": ("lsuneworleans",),
    "floridainternational": ("fiu",), "fiu": ("floridainternational",),
    "loyolamaryland": ("loyolamd",), "loyolamd": ("loyolamaryland",),
    "loyolachicago": ("loyolachi",), "californiabaptist": ("calbaptist",),
    "calbaptist": ("californiabaptist",), "calstbakersfield": ("csubakersfield", "bakersfield"),
    "calstfullerton": ("csufullerton", "fullerton"), "calstnorthridge": ("csun", "csunorthridge"),
    "longbeachst": ("lbst", "longbeach"), "southernmiss": ("southernmississippi",),
    "southernmississippi": ("southernmiss",), "utrgv": ("utriograndevalley",),
    "texasriograndevalley": ("utriograndevalley", "utrgv"), "ulmonroe": ("louisianamonroe",),
    "louisianamonroe": ("ulmonroe",), "seattleu": ("seattle",), "ncstate": ("northcarolinast",),
    "northcarolinast": ("ncstate",), "pennsylvania": ("penn",), "penn": ("pennsylvania",),
    "ualbany": ("albany",), "albany": ("ualbany",), "sfaustin": ("stephenfaustin",),
    "stephenfaustin": ("sfaustin",), "grambling": ("gramblingst",), "gramblingst": ("grambling",),
    "mcneese": ("mcneesest",), "mcneesest": ("mcneese",), "nicholls": ("nichollsst",),
    "nichollsst": ("nicholls",), "southeasternlouisiana": ("selouisiana",),
    "umassamherst": ("umass", "massachusetts"), "massachusetts": ("umass",), "umass": ("massachusetts",),
    "miamioh": ("miamiohio",), "miamiohio": ("miamioh",), "miami": ("miamifl",),
    "queens": ("queensnc",), "omaha": ("nebraskaomaha",), "nebraskaomaha": ("omaha",),
    "purduefortwayne": ("fortwayne",), "fortwayne": ("purduefortwayne",),
    "littlerock": ("arkansaslittlerock",), "arkansaslittlerock": ("littlerock",),
    "sandiegost": ("sdsu",), "texasam": ("texasaandm",), "texasaandm": ("texasam",),
    "texasamcorpuschristi": ("texasaandmcorpuschristi", "amcorpuschristi"),
    "prairieviewam": ("prairieviewaandm", "prairieview"), "floridaam": ("floridaaandm",),
    "alabamaam": ("alabamaaandm",), "northcarolinaat": ("ncaandt", "northcarolinaaandt"),
}
_idx = None


def _load():
    global _data
    if _data is None:
        try:
            with open(_PATH) as f:
                _data = json.load(f)
        except Exception:
            _data = {"teams": {}, "avg_eff": 104.0, "tempo": 68.0}
    return _data


def reload():
    global _data, _idx, _PATH
    _data = None
    _idx = None
    if not os.environ.get("NCAAB_RATINGS_PATH"):
        _PATH = _pick_path()
    return _load()


def status():
    """Which ratings file the model is reading and how old it is."""
    import datetime as _dt
    d = _load() or {}
    upd = str(d.get("updated") or "")
    age = None
    try:
        t = _dt.datetime.fromisoformat(upd.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=_dt.timezone.utc)
        age = round((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds() / 3600.0, 1)
    except Exception:
        pass
    teams = d.get("teams") or {}
    return {"path": _PATH, "updated": upd or None, "age_hours": age,
            "teams": len(teams), "season": d.get("season"), "current_season": _current_season(),
            "sources": d.get("sources") or "torvik", "cbbd_at": d.get("cbbd_at"),
            "teams_with_tempo": sum(1 for t in teams.values() if t.get("tempo")),
            "avg_tempo": d.get("tempo"),
            "candidates": {p: (_updated_of(p) or None) for p in ("/data/ncaab_ratings.json", _REPO_PATH)
                           if os.path.exists(p)}}


def _index():
    global _idx
    if _idx is None:
        idx = {}
        for k, v in (_load().get("teams") or {}).items():
            idx.setdefault(_canon((v or {}).get("name") or k), v)
        _idx = idx
    return _idx


def _lookup(name):
    d = _load()
    teams = d.get("teams") or {}
    if not teams:
        return None
    n = _norm(name)
    if n in teams:
        return teams[n]
    idx = _index()
    c = _canon(name)
    if c in idx:
        return idx[c]
    for alt in _CANON_ALIASES.get(c, ()):
        if alt in idx:
            return idx[alt]
    for ak, av in _ALIASES.items():
        if n == ak and av in teams:
            return teams[av]
    best = None
    for k, v in teams.items():
        if k.startswith(n):
            pass                        # ESPN short name is a prefix of the fuller
                                        # ratings name (miami -> miamifl): safe.
        elif n.startswith(k) and len(k) / len(n) >= 0.85:
            pass                        # ratings key is a prefix of a LONGER name;
                                        # only trust it when it covers most of the
                                        # name. Blocks "virginialynchburg" (non-D1)
                                        # from matching "virginia" (UVA).
        else:
            continue
        if best is None or len(k) > len(best[0]):
            best = (k, v)
    return best[1] if best else None


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def predict(home_name, away_name):
    d = _load()
    h = _lookup(home_name)
    a = _lookup(away_name)
    # D1-vs-non-D1 mismatch. Our ratings cover D1 only, so a team that doesn't
    # match is a non-D1 (buy-game) opponent. Never fall through to win%-seeding
    # for these: it favored tiny schools carrying gaudy records against OTHER
    # tiny schools (a 2-0 NAIA side shown as a 96% favorite over a D1 team).
    # Default the D1 side to a decisive win so the weaker team is never favored.
    if bool(h) != bool(a):
        miss = away_name if h else home_name
        if miss not in _logged_miss:
            _logged_miss.add(miss)
            print(f"[ncaab] non-D1 opponent -> default D1 win: {miss!r}")
        d1 = h or a
        try:
            net = float(d1.get("net", 0.0) or 0.0)
        except Exception:
            net = 0.0
        base = 18.0 + max(0.0, min(14.0, net * 0.5))   # stronger D1 -> bigger blowout (18..32)
        margin = (base + HOME_COURT) if h else (-base + HOME_COURT)
        return {
            "prob_home": 0.97 if h else 0.03,
            "exp_margin": round(margin, 1),
            "home_rating": round(h.get("net", 0.0), 1) if h else None,
            "away_rating": round(a.get("net", 0.0), 1) if a else None,
            "confidence": "low",
            "avg_total": None,
            "model": "default-d1",
            "mismatch": True,
        }
    if not h or not a:        # neither side is D1 -> can't rank them, stay neutral
        return None
    avg = d.get("avg_eff") or 104.0
    lg_tempo = d.get("tempo") or 68.0
    tempo = lg_tempo
    th, ta = h.get("tempo"), a.get("tempo")
    if th and ta:
        # each team's pace (CBBD), combined the standard way: a fast team against
        # a slow one meets in between, relative to the D-I average
        tempo = float(th) * float(ta) / float(lg_tempo)
    try:
        home_eff = h["off"] * a["def"] / avg
        away_eff = a["off"] * h["def"] / avg
    except Exception:
        return None
    margin = (home_eff - away_eff) * tempo / 100.0 + HOME_COURT
    total = (home_eff + away_eff) * tempo / 100.0
    prob_home = max(0.02, min(0.98, _norm_cdf(margin / MARGIN_SD)))
    return {
        "prob_home": round(prob_home, 4),
        "exp_margin": round(margin, 1),
        "home_rating": round(h.get("net", 0.0), 1),
        "away_rating": round(a.get("net", 0.0), 1),
        "confidence": "high",
        "avg_total": round(total, 1),
        "tempo": round(tempo, 1),
        "model": "cbbd-adj",
    }
