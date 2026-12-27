"""
freshness.py — one watchdog for every input a model reads.

Twice this season a model ran for weeks on data that had stopped updating
without anyone knowing: college basketball on last June's ratings until Dec 21,
the tennis Elo frozen at Roland Garros until Dec 27, NHL player profiles 11 days
old while their rebuild failed quietly. Each had its own refresh path and none
of them said anything when it stopped.

Every input is registered here with how often it must refresh while its sport
is in season. An input is STALE when it's in season, older than its limit AND
the sport has played enough games since to have changed it (a quiet week, like
the Christmas break, never trips it). One that can't be read at all is MISSING:
reported and rebuilt, but it doesn't hold plays on its own. When stale:

  * a "blocks" input holds that sport's new plays (posted plays stay as they
    are); the board shows the read with "data updating" and NO PLAY
  * /api/ops/freshness and /api/ops/health list it
  * an input the server rebuilds itself gets a rebuild attempt right away
    (healers registered by main.py), with the error kept if it fails
  * the GitHub watchdog workflow re-runs the workflow that builds the file, and
    fails loudly (an email from GitHub) if it is still stale hours later
  * admins see a banner on the site
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time

# season windows (month, day) inclusive; wraps the new year when end < start
SEASONS = {
    "nba": ((10, 1), (6, 30)), "nfl": ((9, 1), (2, 20)), "ncaaf": ((8, 24), (1, 25)),
    "ncaab": ((11, 1), (4, 10)), "nhl": ((10, 1), (6, 30)), "mlb": ((3, 15), (11, 5)),
    "wnba": ((5, 1), (10, 31)), "tennis": ((1, 1), (12, 31)), "ufc": ((1, 1), (12, 31)),
    "tt": ((1, 1), (12, 31)),
}


def in_season(sport, today=None):
    today = today or dt.date.today()
    (sm, sd), (em, ed) = SEASONS.get(sport, ((1, 1), (12, 31)))
    md = (today.month, today.day)
    if (em, ed) < (sm, sd):
        return md >= (sm, sd) or md <= (em, ed)
    return (sm, sd) <= md <= (em, ed)


def _parse(ts):
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return dt.datetime.utcfromtimestamp(float(ts)) if ts > 0 else None
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _json_stamp(name, *keys):
    """The newest copy of a data file (volume vs build) and its stamp."""
    try:
        import freshest
        p = freshest.pick(name)
    except Exception:
        p = name
    try:
        with open(p) as f:
            d = json.load(f)
    except Exception:
        return None
    for k in keys:
        t = _parse(d.get(k))
        if t:
            return t
    return None


def _file_mtime(path):
    try:
        return dt.datetime.utcfromtimestamp(os.path.getmtime(path))
    except OSError:
        return None


# --- getters: when was this input last refreshed (UTC), or None -------------
def _elo(sport):
    def g():
        try:
            import espn_elo
            return _file_mtime(espn_elo._path(sport))
        except Exception:
            return None
    return g


def _ncaab():
    try:
        import ncaab_provider
        return _parse(ncaab_provider.status().get("updated"))
    except Exception:
        return None


def _nhl_live():
    try:
        import nhl_provider
        with open(nhl_provider.LIVE_PATH) as f:
            return _parse(json.load(f).get("updated"))
    except Exception:
        return None


def _tennis_ratings():
    for p in ("/data/ratings.json", os.environ.get("RATINGS_FILE", "ratings.json")):
        try:
            with open(p) as f:
                head = f.read(300)
            import re
            m = re.search(r'"updated"\s*:\s*"([^"]+)"', head)
            if m:
                return _parse(m.group(1))
        except Exception:
            continue
    return None                     # an unstamped file is the old frozen one


def _ufc():
    try:
        import ufc_model
        return _parse((ufc_model._state or {}).get("built"))
    except Exception:
        return None


def _tt():
    try:
        import tt_model
        return _parse(tt_model._S.get("at"))
    except Exception:
        return None


def _nfl_qb():
    for p in ("/data/nfl_qb.json", "nfl_qb.json"):
        t = _file_mtime(p)
        if t:
            return t
    return None


# name, sport, what, effect, max hours, games needed since before it counts,
# getter, GitHub workflow that builds it (or None: the server builds it)
REGISTRY = [
    ("nba_ratings", "nba", "NBA power ratings", "blocks", 36, 8, _elo("nba"), None),
    ("nba_player_values", "nba", "NBA player values (injuries)", "warn", 50, 8,
     lambda: _json_stamp("nba_player_values.json", "updated"), "nba-player-values.yml"),
    ("nfl_ratings", "nfl", "NFL team ratings", "blocks", 36, 2, _elo("nfl"), None),
    ("wnba_ratings", "wnba", "WNBA team ratings", "blocks", 36, 6, _elo("wnba"), None),
    ("nfl_qb", "nfl", "NFL starting quarterbacks", "blocks", 30, 0, _nfl_qb, None),
    ("nfl_stats", "nfl", "NFL efficiency stats", "warn", 24 * 9, 8,
     lambda: _json_stamp("nfl_stats.json", "updated"), "refresh-efficiency.yaml"),
    ("ncaab_ratings", "ncaab", "College basketball ratings", "blocks", 120, 40, _ncaab, "ncaab-ratings.yml"),
    ("ncaaf_sp", "ncaaf", "College football SP+ ratings", "blocks", 24 * 10, 15,
     lambda: _json_stamp("ncaaf_sp.json", "updated"), "ncaaf-sp-refresh.yml"),
    ("nhl_stats", "nhl", "NHL team stats", "blocks", 36, 8, _nhl_live, None),
    ("nhl_profiles", "nhl", "NHL player profiles (props)", "warn", 72, 8,
     lambda: _json_stamp("nhl_profiles.json", "generated"), None),
    ("tennis_ratings", "tennis", "Tennis surface-Elo", "blocks", 40, 40, _tennis_ratings,
     "refresh-tennis-profiles.yaml"),
    ("tennis_history", "tennis", "Tennis match history (form, H2H, Lab)", "warn", 40, 40,
     lambda: _json_stamp("tennis_matches.json", "generated"), "refresh-tennis-profiles.yaml"),
    ("ufc_fighters", "ufc", "UFC fighter model", "blocks", 24 * 10, 4, _ufc, None),
    ("mlb_statcast", "mlb", "MLB Statcast profiles", "blocks", 40, 15,
     lambda: _json_stamp("mlb_statcast.json", "generated"), None),
    ("tt_model", "tt", "Table tennis model", "blocks", 36, 0, _tt, None),
]

_GAMES = {}                          # (sport, since) -> (epoch, count)
_HEAL = {}                           # name -> callable
_HEAL_STATE = {}                     # name -> {"at", "ok", "error", "running"}
_LOCK = threading.Lock()
HEAL_EVERY_S = 2 * 3600
HEAL_TIMEOUT_S = 25 * 60


def register_healer(name, fn):
    _HEAL[name] = fn


def _games_since(sport, since):
    """Settled games of a sport after a time (both pick tables), cached 10 min."""
    if since is None:
        return 10 ** 6
    key = (sport, since.replace(minute=0, second=0, microsecond=0))
    hit = _GAMES.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    n = 0
    try:
        from db import SessionLocal
        from models import PickResult
        with SessionLocal() as db:
            n = db.query(PickResult).filter(PickResult.sport == sport,
                                            PickResult.settled_date > since).count()
    except Exception:
        n = 10 ** 6
    _GAMES[key] = (time.time(), n)
    return n


def status():
    now = dt.datetime.utcnow()
    out = []
    for name, sport, what, effect, max_h, min_g, getter, wf in REGISTRY:
        try:
            t = getter()
        except Exception:
            t = None
        age = round((now - t).total_seconds() / 3600, 1) if t else None
        season = in_season(sport)
        stale = False
        # An input we can't read at all is reported (health line, admin banner,
        # GitHub watchdog) but never holds plays by itself: a path or import
        # problem in this process must not switch a whole sport off.
        missing = season and t is None
        if season and t is not None and age > max_h:
            stale = min_g == 0 or _games_since(sport, t) >= min_g
        hs = dict(_HEAL_STATE.get(name) or {})
        out.append({"name": name, "sport": sport, "what": what, "effect": effect,
                    "as_of": (t.isoformat() + "Z") if t else None, "age_h": age, "max_h": max_h,
                    "in_season": season, "stale": stale, "missing": missing, "workflow": wf,
                    "self_heal": name in _HEAL, "last_heal": hs or None})
    return out


_BLOCK = {"t": 0.0, "set": {}}


def blocked():
    """{sport: [what, ...]} for sports holding plays (cached 5 minutes)."""
    if time.time() - _BLOCK["t"] < 300:
        return _BLOCK["set"]
    b = {}
    try:
        for x in status():
            if x["stale"] and x["effect"] == "blocks":
                b.setdefault(x["sport"], []).append(x["what"])
    except Exception:
        b = {}
    _BLOCK.update(t=time.time(), set=b)
    return b


def blocks(sport):
    return (blocked() or {}).get(sport)


def _heal_one(name):
    st = _HEAL_STATE.setdefault(name, {})
    if st.get("running"):
        if time.time() - (st.get("at") or 0) > HEAL_TIMEOUT_S:
            st["error"] = f"rebuild still running after {HEAL_TIMEOUT_S // 60} min (hung?)"
        return
    st.update(at=time.time(), running=True, ok=None, error=None)

    def run():
        try:
            r = _HEAL[name]()
            st["ok"] = True
            st["result"] = str(r)[:200] if r is not None else None
        except Exception as e:
            st["ok"] = False
            st["error"] = f"{type(e).__name__}: {e}"[:300]
        finally:
            st["running"] = False
            st["done_at"] = time.time()
            _BLOCK["t"] = 0.0

    threading.Thread(target=run, daemon=True).start()


def heal():
    """Start a rebuild for every stale input the server can rebuild itself
    (at most once per HEAL_EVERY_S each)."""
    started = []
    for x in status():
        if not (x["stale"] or x["missing"]) or x["name"] not in _HEAL:
            continue
        st = _HEAL_STATE.get(x["name"]) or {}
        if st.get("running") or time.time() - (st.get("at") or 0) >= HEAL_EVERY_S:
            _heal_one(x["name"])
            started.append(x["name"])
    return started


def loop():
    time.sleep(420)
    while True:
        try:
            s = heal()
            if s:
                print(f"[freshness] rebuilding stale inputs: {s}")
        except Exception as e:
            print(f"[freshness] watchdog error: {e}")
        time.sleep(1800)
