"""
nhl_headshots.py — current-season NHL player photos.

ESPN's NHL headshots lag by seasons (old jerseys, no current patches, wrong
team after a trade). The NHL publishes a fresh photo for every rostered player
each season at assets.nhle.com/mugs/nhl/{season}/{team}/{id}.png, and its
roster feed lists them. This keeps a name -> photo map built from all 32
current rosters (refreshed every 12 hours in the background) and swaps any
NHL player photo on the site for the official one.

    fix(url, name, team=None)  -> the NHL photo for that player, else url
    by_id(nhl_id)              -> the NHL photo for an NHL player id, else None
"""
import json
import os
import threading
import time
import unicodedata
import datetime as dt

WEB = "https://api-web.nhle.com/v1"
_HDRS = {"User-Agent": "Mozilla/5.0 (LineLogic)"}
_MAX_AGE = 12 * 3600
_STATE = {"map": None, "ids": None, "names": None, "mtime": 0.0, "building": False, "tried": 0.0}
_LOCK = threading.Lock()

# ESPN / app abbreviations -> NHL's
_ALIAS = {"TB": "TBL", "NJ": "NJD", "SJ": "SJS", "LA": "LAK", "VGS": "VGK", "WAS": "WSH",
          "MON": "MTL", "NAS": "NSH", "CLS": "CBJ", "UTAH": "UTA", "PHX": "ARI"}


def season_id(when=None):
    d = when or dt.date.today()
    return f"{d.year}{d.year + 1}" if d.month >= 9 else f"{d.year - 1}{d.year}"


def _path():
    return "/data/nhl_headshots.json" if os.path.isdir("/data") else \
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "nhl_headshots.json")


def norm(s):
    s = "".join(c for c in unicodedata.normalize("NFKD", str(s or "")) if not unicodedata.combining(c)).lower()
    s = "".join(ch if ch.isalnum() else " " for ch in s)
    words = [w for w in s.split() if w not in ("jr", "sr", "ii", "iii", "iv")]
    return " ".join(words)


def team_code(t):
    t = str(t or "").strip().upper()
    return _ALIAS.get(t, t)


def _get(url):
    import httpx
    r = httpx.get(url, headers=_HDRS, timeout=20, follow_redirects=True)
    r.raise_for_status()
    return r.json()


def build(season=None):
    """Every rostered player's current photo, from the standings' team list and
    each team's roster. Writes the map and returns it (None on failure)."""
    season = season or season_id()
    st = _get(f"{WEB}/standings/now")
    teams = {}
    for row in st.get("standings") or []:
        ab = (row.get("teamAbbrev") or {}).get("default")
        if ab:
            teams[ab] = {"name": (row.get("teamName") or {}).get("default") or "",
                         "common": (row.get("teamCommonName") or {}).get("default") or ""}
    players = []
    for ab in sorted(teams):
        try:
            r = _get(f"{WEB}/roster/{ab}/{season}")
        except Exception as e:
            print(f"[nhl-hs] roster {ab}: {e}")
            continue
        for grp in ("forwards", "defensemen", "goalies"):
            for p in r.get(grp) or []:
                nm = f"{(p.get('firstName') or {}).get('default', '')} {(p.get('lastName') or {}).get('default', '')}".strip()
                if p.get("id") and nm and p.get("headshot"):
                    players.append({"id": int(p["id"]), "name": nm, "team": ab, "pos": p.get("positionCode"),
                                    "headshot": p["headshot"]})
    if len(players) < 300:                      # a partial pull would drop real photos
        print(f"[nhl-hs] only {len(players)} players from {len(teams)} teams; keeping the old map")
        return None
    doc = {"generated": dt.datetime.utcnow().isoformat() + "Z", "season": season, "teams": teams,
           "players": players}
    p = _path()
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.replace(tmp, p)
    print(f"[nhl-hs] {season}: {len(players)} player photos from {len(teams)} teams")
    return doc


def _rebuild_bg():
    with _LOCK:
        if _STATE["building"] or time.time() - _STATE["tried"] < 600:
            return
        _STATE["building"] = True
        _STATE["tried"] = time.time()

    def run():
        try:
            build()
        except Exception as e:
            print(f"[nhl-hs] build failed: {e}")
        finally:
            _STATE["building"] = False
    threading.Thread(target=run, daemon=True).start()


def _load():
    p = _path()
    try:
        mt = os.path.getmtime(p)
    except OSError:
        _rebuild_bg()
        return None
    if time.time() - mt > _MAX_AGE or (_STATE.get("season") and _STATE["season"] != season_id()):
        _rebuild_bg()                          # serve the old map meanwhile
    if _STATE["map"] is not None and _STATE["mtime"] == mt:
        return _STATE
    try:
        doc = json.load(open(p))
    except Exception:
        return None
    by_name, by_id = {}, {}
    for pl in doc.get("players") or []:
        by_name.setdefault(norm(pl["name"]), []).append(pl)
        by_id[int(pl["id"])] = pl
    _STATE.update(map=by_name, ids=by_id, names=doc.get("teams") or {}, mtime=mt, season=doc.get("season"))
    return _STATE


def _team_match(pl, team, names):
    t = str(team or "").strip()
    if not t:
        return False
    if team_code(t) == pl["team"]:
        return True
    nm = names.get(pl["team"]) or {}
    tl = t.lower()
    return bool((nm.get("name") and nm["name"].lower() == tl) or (nm.get("common") and nm["common"].lower() in tl))


def lookup(name, team=None, pos=None):
    """The roster entry for a player name (team / position break ties), or None."""
    s = _load()
    if not s or not name:
        return None
    hits = s["map"].get(norm(name)) or []
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        t = [h for h in hits if _team_match(h, team, s["names"])]
        if len(t) > 1 and pos:                 # same name, same team (Pettersson, VAN): position
            p1 = str(pos).upper()[:1]
            t = [h for h in t if str(h.get("pos") or "")[:1] == p1]
        if len(t) == 1:
            return t[0]
    return None


def fix(url, name, team=None, pos=None):
    hit = lookup(name, team, pos)
    return hit["headshot"] if hit else url


def by_id(pid):
    s = _load()
    try:
        hit = s and s["ids"].get(int(pid))
    except (TypeError, ValueError):
        hit = None
    return hit["headshot"] if hit else None


def status():
    s = _load()
    return {"path": _path(), "players": len(s["ids"]) if s and s.get("ids") else 0,
            "season": (s or {}).get("season"), "building": _STATE["building"]}


if __name__ == "__main__":
    d = build()
    print(json.dumps({"players": len((d or {}).get("players") or [])}))
