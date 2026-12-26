"""
ncaaf_optouts.py: bowl-season absences for college football.

ESPN's college football injury feed is effectively empty (3 stale entries), so
a team whose starting QB and best pass rushers sit out a bowl was priced as if
everyone played. This module keeps a list of confirmed absences (opt-outs for
the draft, transfer-portal departures, injuries, suspensions) and values each
player from his 2026 production, so injuries.py can move the win % and the
projected margin the same way it does for an injured starter.

Sources, merged:
  ncaaf_optouts.json             committed list, kept current during bowl season
                                 (every entry carries the article it came from)
  /data/ncaaf_optouts_admin.json admin adds/removals from the game page

Coaching changes (type "coach", pos HC / OC / DC): a head coach or coordinator
who will not be on the sideline for the bowl (fired, or left for another job and
not coaching the game). Fixed weights in COACH_ELO, capped per team at
COACH_CAP. Only changes after the regular season belong here: a coach fired in
October is already in the team's results. Players who follow a coach out are
listed on their own (portal), so the coach weight is only the lost game plan.

Player value (Elo, 0.045 projected points per Elo; QB starter 110 = ~5 pts):
  position weight (injuries._POS["ncaaf"]) x his role on the team, from CFBD's
  2026 season stats: the starting QB by pass attempts; skill players by
  predicted points added (PPA) rank at their position; defenders by a
  tackles/TFL/sacks/pass-breakup score. A national top-10% producer at his
  position counts extra. Unknown players count at 60% of the position weight.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
SEED_PATH = os.path.join(_HERE, "ncaaf_optouts.json")
ADMIN_PATH = "/data/ncaaf_optouts_admin.json" if os.path.isdir("/data") else "ncaaf_optouts_admin.json"
INDEX_PATH = "/data/ncaaf_player_index.json" if os.path.isdir("/data") else "ncaaf_player_index.json"
INDEX_TTL = 20 * 3600
TYPES = ("opt-out", "portal", "injury", "suspension", "other", "coach")
NONQB_CAP = 200.0          # Elo, ~9 points: a bowl team can lose most of a unit
QB_CAP = 150.0             # Elo, ~7 points: starter + the next man up both gone
# Coaches gone for the bowl. HC ~2 pts, coordinator ~1.3 pts; all three ~3 pts.
COACH_ELO = {"HC": 45.0, "OC": 30.0, "DC": 30.0}
COACH_CAP = 70.0
COACH_POS = {"HC": "HC", "OC": "OC", "DC": "DC", "HEAD COACH": "HC",
             "OFFENSIVE COORDINATOR": "OC", "DEFENSIVE COORDINATOR": "DC"}

_lock = threading.Lock()
_idx = {"t": 0.0, "d": None}

POS_MAP = {"QB": "QB", "RB": "RB", "FB": "RB", "WR": "WR", "TE": "TE",
           "OL": "OL", "OT": "OL", "OG": "OL", "G": "OL", "T": "OL", "C": "OL", "IOL": "OL",
           "DL": "DT", "DT": "DT", "NT": "DT", "DE": "DE", "EDGE": "EDGE", "LB": "LB",
           "ILB": "LB", "OLB": "LB", "MLB": "LB", "CB": "CB", "DB": "CB", "S": "S",
           "SAF": "S", "FS": "S", "SS": "S", "K": "K", "PK": "K", "P": "K", "LS": "K"}
POS_ELO = {"QB": 110, "RB": 10, "WR": 12, "TE": 7, "OL": 6, "DT": 9, "DE": 10, "EDGE": 10,
           "LB": 6, "CB": 10, "S": 7, "K": 3}
_OFF = {"QB", "RB", "WR", "TE"}
_DEF = {"DT", "DE", "EDGE", "LB", "CB", "S"}


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower().replace("&", "and"))


def _season():
    t = dt.date.today()
    return t.year if t.month >= 8 else t.year - 1     # bowls in Jan belong to last fall


# ------------------------------------------------------------------ the list
def _read(path):
    try:
        with open(path) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _key(e):
    return f"{e.get('team_id') or norm(e.get('team'))}|{norm(e.get('player'))}"


def entries():
    """Merged, de-duplicated absences: committed list + admin adds - admin removals."""
    seed = _read(SEED_PATH)
    adm = _read(ADMIN_PATH)
    removed = set(adm.get("removed") or [])
    out = {}
    for src, rows in (("list", seed.get("players") or []), ("admin", adm.get("players") or [])):
        for e in rows:
            if not e.get("player") or not (e.get("team") or e.get("team_id")):
                continue
            k = _key(e)
            if k in removed:
                continue
            out[k] = dict(e, key=k, origin=src)
    return list(out.values())


def admin_add(e):
    e = {k: (str(v).strip()[:200] if isinstance(v, str) else v) for k, v in (e or {}).items()}
    if not e.get("player") or not (e.get("team") or e.get("team_id")):
        raise ValueError("player and team are required")
    e["type"] = e.get("type") if e.get("type") in TYPES else "opt-out"
    e["added"] = dt.datetime.utcnow().isoformat() + "Z"
    with _lock:
        adm = _read(ADMIN_PATH)
        rows = [x for x in (adm.get("players") or []) if _key(x) != _key(e)]
        rows.append(e)
        adm["players"] = rows
        adm["removed"] = [k for k in (adm.get("removed") or []) if k != _key(e)]
        _write(ADMIN_PATH, adm)
    return dict(e, key=_key(e))


def admin_remove(key):
    with _lock:
        adm = _read(ADMIN_PATH)
        adm["players"] = [x for x in (adm.get("players") or []) if _key(x) != key]
        rem = set(adm.get("removed") or [])
        rem.add(key)
        adm["removed"] = sorted(rem)
        _write(ADMIN_PATH, adm)


def _write(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)


# ------------------------------------------------------- player value index
def _fetch_index():
    """Per player: team, position, pass attempts, PPA, defensive score; per team:
    the ranks those imply. 4 CFBD calls, cached ~a day, only when asked for."""
    import cfbd_usage
    key = (os.environ.get("CFBD_KEY") or os.environ.get("CFBD_API_KEY") or "").strip()
    if not key:
        return None
    base = "https://api.collegefootballdata.com"
    yr = _season()
    players = {}

    def P(team, name, pos=None):
        k = f"{norm(team)}|{norm(name)}"
        p = players.setdefault(k, {"team": team, "name": name, "pos": None, "att": 0.0,
                                   "ppa": 0.0, "dscore": 0.0})
        if pos and not p["pos"]:
            p["pos"] = POS_MAP.get(str(pos).upper(), str(pos).upper())
        return p

    r = cfbd_usage.get(base + "/stats/player/season", {"year": yr, "category": "passing"},
                       key=key, source="ncaaf_optouts")
    r.raise_for_status()
    for x in r.json() or []:
        if x.get("statType") == "ATT":
            P(x.get("team"), x.get("player"), x.get("position") or "QB")["att"] = float(x.get("stat") or 0)
    r = cfbd_usage.get(base + "/ppa/players/season", {"year": yr, "threshold": 20},
                       key=key, source="ncaaf_optouts")
    r.raise_for_status()
    for x in r.json() or []:
        tot = ((x.get("totalPPA") or {}).get("all"))
        if tot is not None:
            P(x.get("team"), x.get("name"), x.get("position"))["ppa"] = float(tot)
    r = cfbd_usage.get(base + "/stats/player/season", {"year": yr, "category": "defensive"},
                       key=key, source="ncaaf_optouts")
    r.raise_for_status()
    w = {"TOT": 1.0, "TFL": 4.0, "SACKS": 6.0, "PD": 4.0, "QB HUR": 1.5}
    for x in r.json() or []:
        wt = w.get(str(x.get("statType") or "").upper())
        if wt:
            try:
                P(x.get("team"), x.get("player"), x.get("position"))["dscore"] += wt * float(x.get("stat") or 0)
            except (TypeError, ValueError):
                pass
    r = cfbd_usage.get(base + "/stats/player/season", {"year": yr, "category": "interceptions"},
                       key=key, source="ncaaf_optouts")
    if r.status_code == 200:
        for x in r.json() or []:
            if str(x.get("statType") or "").upper() == "INT":
                try:
                    P(x.get("team"), x.get("player"), x.get("position"))["dscore"] += 8.0 * float(x.get("stat") or 0)
                except (TypeError, ValueError):
                    pass
    return {"season": yr, "built": dt.datetime.utcnow().isoformat() + "Z", "players": players}


def index(force=False):
    now = time.time()
    if not force and _idx["d"] and now - _idx["t"] < INDEX_TTL:
        return _idx["d"]
    d = _read(INDEX_PATH)
    if not force and d.get("players") and d.get("season") == _season():
        try:
            age = now - os.path.getmtime(INDEX_PATH)
        except OSError:
            age = 1e9
        if age < INDEX_TTL:
            _idx.update(t=now, d=d)
            return d
    try:
        fresh = _fetch_index()
    except Exception as e:
        print(f"[optouts] player index fetch failed: {e}")
        fresh = None
    if fresh and len(fresh.get("players") or {}) > 500:
        try:
            _write(INDEX_PATH, fresh)
        except Exception:
            pass
        d = fresh
    # a failed fetch retries in 30 minutes, not a day
    _idx.update(t=now if fresh else now - INDEX_TTL + 1800, d=d or {})
    return _idx["d"]


_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b\.?", re.I)


def pname(s):
    """Player-name key: no suffixes (Jr., III), no punctuation (A.J. = AJ)."""
    return norm(_SUFFIX.sub("", s or ""))


def _team_rows(players, team):
    t = norm(team)
    rows = [p for k, p in players.items() if k.split("|", 1)[0] == t]
    if not rows and t:
        # CFBD vs ESPN spellings ("Miami (OH)" / "Miami OH"): try a looser match
        alt = t.replace("state", "st")
        rows = [p for k, p in players.items() if k.split("|", 1)[0].replace("state", "st") == alt]
    return rows


def _find(rows, name, pos=None):
    key = pname(name)
    hit = [p for p in rows if pname(p["name"]) == key]
    if hit:
        return hit[0]
    # one teammate with the same last name and first initial (Cam / Cameron)
    parts = [x for x in re.split(r"\s+", _SUFFIX.sub("", name or "").strip()) if x]
    if len(parts) >= 2:
        last, fi = norm(parts[-1]), norm(parts[0])[:1]
        hit = [p for p in rows
               if (lambda q: len(q) >= 2 and norm(q[-1]) == last and norm(q[0])[:1] == fi)(
                   [x for x in re.split(r"\s+", _SUFFIX.sub("", p["name"] or "").strip()) if x])]
        if len(hit) == 1:
            return hit[0]
    return None


def value(e, team_names=()):
    """-> (elo, detail) for one absence."""
    cpos = COACH_POS.get(str(e.get("pos") or "").strip().upper())
    if cpos or e.get("type") == "coach":
        cpos = cpos or "HC"
        role = {"HC": "head coach", "OC": "offensive coordinator", "DC": "defensive coordinator"}[cpos]
        return COACH_ELO[cpos], {"pos": cpos, "role": role + " not coaching the bowl", "coach": True}
    idx = index() or {}
    players = idx.get("players") or {}
    name = e.get("player") or ""
    me, rows = None, []
    for tn in [e.get("team")] + list(team_names):
        if not tn:
            continue
        rows = _team_rows(players, tn)
        me = _find(rows, name)
        if me:
            break
    pos = POS_MAP.get(str(e.get("pos") or (me or {}).get("pos") or "").upper()) or (me or {}).get("pos") or "_"
    base = POS_ELO.get(pos, 6)
    if not me:
        if not players:
            # no stats loaded at all: a middling guess beats none
            return round(base * (1.0 if pos == "QB" else 0.6), 1), {"pos": pos, "role": "stats unavailable"}
        if pos in _OFF or pos in _DEF:
            # a QB/skill player or defender with no 2026 production barely played
            return round(base * 0.15, 1), {"pos": pos, "role": "no 2026 stats (reserve)"}
        return round(base * 0.8, 1), {"pos": pos, "role": "starter assumed (no stats for this position)"}
    if pos == "QB":
        top = max([p["att"] for p in rows if p.get("pos") == "QB"] + [me["att"], 1.0])
        share = me["att"] / top
        role = "starting QB" if share >= 0.6 else "backup QB"
        return round(base * (1.0 if share >= 0.6 else max(0.1, share)), 1), {"pos": pos, "role": role,
                                                                               "att": me["att"]}
    if pos in _OFF:
        same = sorted([p for p in rows if p.get("pos") == pos], key=lambda p: -p["ppa"])
        rank = next((i for i, p in enumerate(same) if p is me), 9) + 1
        f = {1: 1.0, 2: 0.7, 3: 0.5}.get(rank, 0.25)
        allp = sorted(p["ppa"] for p in players.values() if p.get("pos") == pos)
        pct = (sum(1 for v in allp if v <= me["ppa"]) / len(allp)) if allp else 0
        star = 1.6 if pct >= 0.9 else 1.3 if pct >= 0.75 else 1.0
        return round(base * f * star, 1), {"pos": pos, "role": f"{pos}{rank} on his team",
                                           "ppa": round(me["ppa"], 1), "pct": round(pct, 2)}
    if pos in _DEF:
        same = sorted([p for p in rows if p.get("pos") in _DEF], key=lambda p: -p["dscore"])
        rank = next((i for i, p in enumerate(same) if p is me), 30) + 1
        f = 1.0 if rank <= 3 else 0.75 if rank <= 8 else 0.5 if rank <= 14 else 0.25
        alld = sorted(p["dscore"] for p in players.values() if p.get("pos") in _DEF)
        pct = (sum(1 for v in alld if v <= me["dscore"]) / len(alld)) if alld else 0
        star = 1.4 if pct >= 0.95 else 1.2 if pct >= 0.85 else 1.0
        return round(base * f * star, 1), {"pos": pos, "role": f"#{rank} defender on his team",
                                           "pct": round(pct, 2)}
    return round(base * 0.8, 1), {"pos": pos, "role": "starter (no stats for this position)"}


def team_penalties():
    """{team key: {"penalty": elo, "players": [...]}} keyed by ESPN team id and by
    normalized team name, ready for injuries.py to merge."""
    by = {}
    for e in entries():
        elo, det = value(e)
        k = str(e.get("team_id") or "") or norm(e.get("team"))
        t = by.setdefault(k, {"team": e.get("team"), "team_id": e.get("team_id"), "qb": 0.0, "other": 0.0,
                              "coach": 0.0, "players": []})
        if det.get("coach"):
            t["coach"] += elo
        elif det.get("pos") == "QB":
            t["qb"] += elo
        else:
            t["other"] += elo
        t["players"].append({"name": e.get("player"), "pos": det.get("pos"), "status": e.get("type") or "opt-out",
                             "impact": round(elo), "role": det.get("role"), "source": e.get("source"),
                             "key": e.get("key"), "optout": True})
    for t in by.values():
        # two QBs who split the job both out = the third string plays: worse than
        # losing one, but not two full starters' worth
        t["penalty"] = round(min(t["qb"], QB_CAP) + min(t["other"], NONQB_CAP)
                             + min(t["coach"], COACH_CAP), 1)
        t["players"].sort(key=lambda x: -x["impact"])
    return by


# ------------------------------------------------------------------- routes
from fastapi import APIRouter, Header, Request          # noqa: E402
from fastapi.responses import JSONResponse              # noqa: E402

router = APIRouter()


def _refresh():
    try:
        import injuries
        injuries.reload("ncaaf")
    except Exception:
        pass


def _is_admin(request, authorization, write=False):
    """Reads may use the session cookie; writes take the bearer token only (as
    paywall's admin routes do), so another site can't post as a signed-in admin."""
    try:
        import paywall
        if write:
            return bool(paywall._admin(request, authorization))
        return bool(paywall.viewer(request, authorization).get("admin"))
    except Exception:
        return False


@router.get("/api/ncaaf/optouts")
def list_optouts(request: Request, team_id: str = "", authorization: str | None = Header(None)):
    """Public: confirmed bowl absences (name, team, position, type, source).
    Each player's model impact is shown to admins only."""
    adm = _is_admin(request, authorization)
    rows = []
    for e in entries():
        if team_id and str(e.get("team_id") or "") not in [x for x in team_id.split(",") if x]:
            continue
        r = {k: e.get(k) for k in ("key", "team", "team_id", "player", "pos", "type", "source", "origin")}
        elo, det = value(e)
        r["role"] = det.get("role")
        if adm:
            r.update(impact_elo=elo, impact_pts=round(elo * 0.045, 1))
        rows.append(r)
    seed = _read(SEED_PATH)
    return {"players": rows, "admin": adm, "list_updated": seed.get("updated"), "count": len(rows)}


@router.post("/api/ncaaf/optouts")
async def add_optout(request: Request, authorization: str | None = Header(None)):
    if not _is_admin(request, authorization, write=True):
        return JSONResponse({"error": "Admins only."}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        e = admin_add({k: body.get(k) for k in ("team", "team_id", "player", "pos", "type", "source")})
    except ValueError as err:
        return JSONResponse({"error": str(err)}, status_code=400)
    _refresh()
    elo, det = value(e)
    return {"ok": True, "entry": e, "impact_pts": round(elo * 0.045, 1), "role": det.get("role")}


@router.delete("/api/ncaaf/optouts")
def remove_optout(request: Request, key: str = "", authorization: str | None = Header(None)):
    if not _is_admin(request, authorization, write=True):
        return JSONResponse({"error": "Admins only."}, status_code=403)
    if not key:
        return JSONResponse({"error": "Missing key."}, status_code=400)
    admin_remove(key)
    _refresh()
    return {"ok": True}
