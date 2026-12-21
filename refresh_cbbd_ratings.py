"""
refresh_cbbd_ratings.py
-----------------------
CollegeBasketballData (CBBD) for the NCAAB ratings file (ncaab_ratings.json).

Two jobs:
  enrich(path)  Torvik stays the backbone. CBBD adds each team's PACE (Torvik's
                team-results CSV has no tempo column, so every game was priced
                at a flat 68 possessions) and CBBD's own adjusted net rating as a
                second opinion. 2 calls, reused for 10 hours between refreshes.
  build()       Fallback when Torvik turns the runner away: CBBD adjusted
                ratings + pace, written in the same shape.

Auth: Bearer token in CBBD_API_KEY (the same key as CollegeFootballData; one
shared monthly quota: Patreon Tier 1 = 5,000 calls).

Season: CBBD labels a season by the year it ENDS. Nov 2026 -> 2027. (This used
to return the calendar year from April on, so a fall build pulled LAST season's
ratings; that file sat in /data and priced the 2026-27 season until Dec 21.)
"""
from __future__ import annotations
import os
import json
import datetime as dt
import unicodedata

CBBD_KEY = os.environ.get("CBBD_API_KEY", "").strip()
OUT = os.environ.get("NCAAB_RATINGS_PATH", "ncaab_ratings.json")
BASE = "https://api.collegebasketballdata.com"
URL = os.environ.get("CBBD_RATINGS_URL", BASE + "/ratings/adjusted")
REUSE_HOURS = float(os.environ.get("CBBD_REUSE_HOURS", "10"))


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(c for c in s.lower() if c.isalnum())


def _canon(s):
    try:
        import ncaab_provider
        return ncaab_provider._canon(s)
    except Exception:
        return _norm(s)


def _season_year(today=None) -> int:
    today = today or dt.date.today()
    return today.year + 1 if today.month >= 11 else today.year


def _key():
    return (os.environ.get("CBBD_API_KEY") or CBBD_KEY or "").strip()


def _get(path_or_url, params):
    import httpx
    url = path_or_url if path_or_url.startswith("http") else BASE + path_or_url
    r = httpx.get(url, params=params, timeout=30.0,
                  headers={"Authorization": f"Bearer {_key()}", "accept": "application/json"})
    r.raise_for_status()
    return r.json() or []


def fetch(season=None):
    season = int(season or os.environ.get("CBBD_SEASON") or _season_year())
    return season, _get(URL, {"season": season})


def fetch_adjusted(season):
    out = {}
    for row in _get(URL, {"season": season}):
        name, off, deff = row.get("team"), row.get("offensiveRating"), row.get("defensiveRating")
        if not name or off is None or deff is None:
            continue
        net = row.get("netRating")
        out[_norm(name)] = {"name": name, "off": float(off), "def": float(deff),
                            "net": round(float(net if net is not None else off - deff), 2),
                            "conf": row.get("conference")}
    return out


def fetch_pace(season):
    """-> {norm name: (name, possessions per 40 min)} from team season stats."""
    out = {}
    for x in _get("/stats/team/season", {"season": season}):
        if not isinstance(x, dict) or not x.get("team"):
            continue
        p = x.get("pace")
        if p is None:
            ts = x.get("teamStats") or {}
            poss, g = ts.get("possessions"), x.get("games")
            try:
                p = float(poss) / float(g) if poss and g else None
            except (TypeError, ValueError):
                p = None
        try:
            p = float(p) if p is not None else None
        except (TypeError, ValueError):
            p = None
        if p is not None and 55.0 <= p <= 85.0 and (x.get("games") or 0) >= 3:
            out[_norm(x["team"])] = (x["team"], round(p, 1))
    return out


def _by_canon(d, name_of):
    idx = {}
    for k, v in d.items():
        idx.setdefault(_canon(name_of(k, v)), v)
    return idx


def _matcher(path, teams):
    """-> look(norm_key, name) giving the key in `teams` for a CBBD/ESPN name."""
    by_name = {(t.get("name") or k): k for k, t in teams.items()}
    try:
        import ncaab_provider as NP
        NP._PATH = path
        NP.reload()
    except Exception:
        NP = None

    def look(k0, name):
        if k0 in teams:
            return k0
        if NP is not None:
            m = NP._lookup(name)
            if m:
                return by_name.get(m.get("name"))
        return None
    return look


def _hours_since(stamp):
    try:
        t = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 3600.0
    except Exception:
        return None


def _finish(data):
    temps = [t.get("tempo") for t in data["teams"].values() if t.get("tempo")]
    if len(temps) >= 200:
        data["tempo"] = round(sum(temps) / len(temps), 2)
    return data


def enrich(path=None, prev=None, season=None):
    """Add CBBD pace + a second adjusted rating to a Torvik-built file in place.
    Reuses the previous file's CBBD numbers for REUSE_HOURS to save calls, and
    keeps them (however old) if CBBD can't be reached. Returns a short note."""
    path = path or OUT
    with open(path) as f:
        data = json.load(f)
    teams = data.get("teams") or {}
    season = int(season or data.get("season") or _season_year())
    prev = prev or {}
    prev_ok = prev.get("season") == data.get("season") and prev.get("cbbd_at")
    age = _hours_since(prev.get("cbbd_at")) if prev_ok else None

    def copy_prev(note):
        pt = prev.get("teams") or {}
        pidx = _by_canon(pt, lambda k, v: v.get("name") or k)
        n = 0
        for k, t in teams.items():
            o = pt.get(k) or pidx.get(_canon(t.get("name") or k))
            if o and o.get("tempo"):
                t["tempo"] = o["tempo"]
                n += 1
            if o and o.get("cbbd_net") is not None:
                t["cbbd_net"] = o["cbbd_net"]
        data["cbbd_at"] = prev.get("cbbd_at")
        return f"{note}: reused CBBD pace for {n} teams"

    if prev_ok and age is not None and age < REUSE_HOURS:
        note = copy_prev(f"CBBD {age:.0f}h old")
    elif not _key():
        note = copy_prev("no CBBD key") if prev_ok else "no CBBD key: flat tempo"
    else:
        try:
            pace = fetch_pace(season)
            adj = fetch_adjusted(season)
        except Exception as e:
            note = copy_prev(f"CBBD failed ({str(e)[:60]})") if prev_ok else f"CBBD failed ({str(e)[:60]}): flat tempo"
        else:
            # CBBD spells teams like ESPN ("UConn", "Ole Miss", "UIC"); map each
            # CBBD name to its Torvik row with the model's own name matcher
            look = _matcher(path, teams)
            hit_p = hit_a = 0
            for k0, (nm, pv) in pace.items():
                k = look(k0, nm)
                if k and pv:
                    teams[k]["tempo"] = pv
                    hit_p += 1
            for k0, a in adj.items():
                k = look(k0, a["name"])
                if k:
                    teams[k]["cbbd_net"] = a["net"]
                    hit_a += 1
            data["cbbd_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            note = f"CBBD pace for {hit_p}/{len(teams)} teams, CBBD rating for {hit_a}"
    _finish(data)
    data["sources"] = "torvik+cbbd" if data.get("cbbd_at") else "torvik"
    with open(path, "w") as f:
        json.dump(data, f)
    print(f"[cbbd] enrich: {note}")
    return note


def build(season=None) -> dict:
    """CBBD-only ratings file (Torvik unavailable)."""
    if not _key():
        raise SystemExit("Set CBBD_API_KEY to refresh adjusted ratings.")
    season = int(season or os.environ.get("CBBD_SEASON") or _season_year())
    teams = fetch_adjusted(season)
    if len(teams) < 300:
        raise RuntimeError(f"CBBD returned {len(teams)} teams for {season}")
    try:
        pace = fetch_pace(season)
        for k, t in teams.items():
            if k in pace:
                t["tempo"] = pace[k][1]
    except Exception as e:
        print(f"[cbbd] pace unavailable: {e}")
    offs = [t["off"] for t in teams.values()]
    data = {"season": season, "updated": dt.datetime.now(dt.timezone.utc).isoformat(),
            "avg_eff": round(sum(offs) / len(offs), 2) if offs else 104.0, "tempo": 68.0,
            "teams": teams, "sources": "cbbd", "cbbd_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    _finish(data)
    with open(OUT, "w") as f:
        json.dump(data, f)
    print(f"[cbbd] wrote {len(teams)} teams for {season} -> {OUT} (avg_eff={data['avg_eff']})")
    return data


if __name__ == "__main__":
    build()
