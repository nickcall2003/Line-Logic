"""
team_live.py — real-time scores for the team sports, pushed to every open page.

One light ESPN scoreboard request per sport every few seconds while games are
live (the scoreboard carries the score, clock, last play, win probability and
each team's statistical leaders). Changes go out over the existing /ws/live
socket as {"type": "tscore", "games": [...]}, and /api/live/scores serves the
same snapshots for pages that poll instead.

Each live game also gets "heat" items: a player having a big night (a scorer on
pace for 40, a pitcher piling up strikeouts, a receiver over 120 yards, a hat
trick watch), with his headshot and, when we logged a prop line for him, where
he stands against it.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import re
import time

PATHS = {
    "nba": "basketball/nba", "wnba": "basketball/wnba",
    "ncaab": "basketball/mens-college-basketball", "wncaab": "basketball/womens-college-basketball",
    "nfl": "football/nfl", "ncaaf": "football/college-football",
    "nhl": "hockey/nhl", "mlb": "baseball/mlb",
}
EXTRA = {"ncaab": {"groups": "50"}, "wncaab": {"groups": "50"}, "ncaaf": {"groups": "80"}}
HOSTS = ("site.web.api.espn.com", "site.api.espn.com")
HDRS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json", "Referer": "https://www.espn.com/", "Origin": "https://www.espn.com"}

# per sport: {"t": last fetch, "next": next due, "games": {id: snap}}
STATE: dict = {s: {"t": 0.0, "next": 0.0, "games": {}} for s in PATHS}
ON_FINAL: list = []        # callbacks (sport, game_id), run in a worker thread when a game goes final
_PROPS: dict = {}          # (sport, game id) -> (ts, {player_norm: {stat: line}})
_VER = [0]

# regulation shape: periods and minutes per period
SHAPE = {"nba": (4, 12), "wnba": (4, 10), "ncaab": (2, 20), "wncaab": (4, 10),
         "nfl": (4, 15), "ncaaf": (4, 15), "nhl": (3, 20)}
WOMEN = {"wnba", "wncaab"}


def _ct_today():
    try:
        from espn_provider import to_ct
        return to_ct(dt.datetime.utcnow()).date()
    except Exception:
        return (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()


def _clock_secs(c):
    try:
        c = str(c or "0")
        if ":" in c:
            m, s = c.split(":")
            return int(m) * 60 + float(s)
        return float(c)
    except Exception:
        return 0.0


def _progress(sport, period, clock):
    """Share of regulation played (0..1+), for 'on pace' numbers."""
    if sport not in SHAPE or not period:
        return None
    n, mins = SHAPE[sport]
    per = int(period)
    if per > n:                       # overtime: regulation is done
        return 1.0
    left = _clock_secs(clock) / 60.0
    played = (per - 1) * mins + max(0.0, mins - left)
    return max(0.01, played / (n * mins))


def _norm(x):
    return re.sub(r"[^a-z]", "", str(x or "").lower())


def _last(name):
    parts = str(name or "").split()
    if not parts:
        return ""
    if parts[-1].rstrip(".").lower() in ("jr", "sr", "ii", "iii", "iv") and len(parts) > 1:
        return parts[-2]
    return parts[-1]


def _period_name(sport, period):
    p = int(period or 0)
    if sport in ("ncaab",):
        return {1: "1st half", 2: "2nd half"}.get(p, "OT")
    if sport == "nhl":
        return {1: "1st", 2: "2nd", 3: "3rd"}.get(p, "OT")
    if sport == "mlb":
        return f"{p}th" if p > 3 else {1: "1st", 2: "2nd", 3: "3rd"}.get(p, "")
    return {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(p, "OT")


def _next_milestone(v, steps):
    for s in steps:
        if s > v:
            return s
    return None


def _ath(entry):
    a = (entry or {}).get("athlete") or {}
    hs = a.get("headshot")
    if isinstance(hs, dict):
        hs = hs.get("href")
    return {"id": str(a.get("id") or ""), "name": a.get("displayName") or a.get("fullName") or a.get("shortName") or "",
            "short": a.get("shortName") or a.get("displayName") or "", "headshot": hs or None,
            "pos": ((a.get("position") or {}).get("abbreviation") if isinstance(a.get("position"), dict) else None)}


def _leaders(comp):
    """{(side, category): (value, displayValue, athlete)} from competitor- and
    game-level leaders (football keeps its leaders on the competition)."""
    out = {}
    sides = {}
    for t in comp.get("competitors") or []:
        side = t.get("homeAway")
        sides[str((t.get("team") or {}).get("id"))] = side
        for L in t.get("leaders") or []:
            for e in (L.get("leaders") or [])[:1]:
                out.setdefault((side, L.get("name")), []).append((e.get("value"), e.get("displayValue") or "", _ath(e)))
    for L in comp.get("leaders") or []:
        for e in L.get("leaders") or []:
            tid = str(((e.get("team") or {}).get("id")) or ((e.get("athlete") or {}).get("team") or {}).get("id") or "")
            side = sides.get(tid)
            if side:
                out.setdefault((side, L.get("name")), []).append((e.get("value"), e.get("displayValue") or "", _ath(e)))
    return out


def _num(rx, s):
    m = re.search(rx, s or "", re.I)
    return float(m.group(1)) if m else None


def _heat(sport, snap, lead, props):
    """The night's biggest individual performances, worded like a broadcast
    graphic. Highest 'heat' first; at most two per game."""
    if snap["state"] != "in":
        return []
    per, clock = snap.get("period"), snap.get("clock")
    prog = _progress(sport, per, clock)
    det = str(snap.get("detail") or "").lower()
    if "half" in det and ("halftime" in det or det.startswith("half")):
        when = "at halftime"
    elif sport in SHAPE and per and int(per) <= SHAPE[sport][0] and _clock_secs(clock) <= 0:
        when = f"after the {_period_name(sport, per)}" + (" quarter" if sport in ("nba", "wnba", "wncaab", "nfl", "ncaaf") else
                                                         " period" if sport == "nhl" else "")
    elif sport in SHAPE and clock and per and int(per) <= SHAPE[sport][0]:
        when = f"{clock} left in the {_period_name(sport, per)}"
    else:
        when = f"in {_period_name(sport, per)}" if per else ""
    she = sport in WOMEN
    items = []

    def add(heat, side, a, stat, value, text, ask, kind):
        if not a.get("name"):
            return
        hs = a.get("headshot")
        if sport == "nhl":
            try:
                import nhl_headshots as NH        # ESPN's NHL photos are seasons old
                hs = NH.fix(hs, a["name"], (snap.get(side) or {}).get("abbr"), a.get("pos"))
            except Exception:
                pass
        it = {"heat": round(heat, 2), "side": side, "player": a["name"], "short": a["short"], "headshot": hs,
              "pid": a.get("id"), "stat": stat, "value": value, "text": text, "ask": ask, "kind": kind}
        pl = (props or {}).get(_norm(a["name"])) or {}
        ln = pl.get(stat)
        if ln is not None and value is not None:
            it["line"] = ln
            it["line_txt"] = (f"Over his {ln:g} {stat} line" if not she else f"Over her {ln:g} {stat} line") if value > ln \
                else f"{ln - value:g} short of the {ln:g} {stat} line"
        items.append(it)

    if sport in ("nba", "wnba", "ncaab", "wncaab"):
        big = {"nba": (35, 40, 20, [40, 50, 60, 70, 80]), "wnba": (28, 32, 16, [30, 35, 40, 45, 50]),
               "ncaab": (28, 32, 18, [30, 35, 40, 45, 50]), "wncaab": (26, 30, 16, [30, 35, 40, 45, 50])}[sport]
        for side in ("home", "away"):
            for v, dv, a in lead.get((side, "points"), []):
                if v is None:
                    continue
                pace = round(v / prog) if prog else None
                if v >= big[0] or (pace and pace >= big[1] and v >= big[2]):
                    ms = _next_milestone(v, big[3])
                    last = _last(a["name"])
                    txt = f"{a['short']} is on fire: {int(v)} points" + ((f" with {when}" if "left" in when else f" {when}") if when else "") + "."
                    if pace and prog < 0.97 and pace > v:
                        txt += f" On pace for {pace}."
                    add(v / big[1] + 0.6, side, a, "points", v, txt, f"Can {last} get to {ms}?" if ms else None, "pts")
            reb_t, ast_t = (15, 12) if sport == "nba" else (14, 10)
            for v, dv, a in lead.get((side, "rebounds"), []):
                if v and v >= reb_t:
                    add(v / reb_t, side, a, "rebounds", v, f"{a['short']} owns the glass: {int(v)} rebounds" + (f", {when}" if when else "") + ".",
                        f"Does {_last(a['name'])} reach {_next_milestone(v, [15, 20, 25, 30])}?", "reb")
            for v, dv, a in lead.get((side, "assists"), []):
                if v and v >= ast_t:
                    add(v / ast_t, side, a, "assists", v, f"{a['short']} is running the show: {int(v)} assists.",
                        f"Can {_last(a['name'])} reach {_next_milestone(v, [12, 15, 18, 20, 25])}?", "ast")
            for v, dv, a in lead.get((side, "rating"), []):
                p_, r_, s_ = _num(r"(\d+)\s*PTS", dv), _num(r"(\d+)\s*REB", dv), _num(r"(\d+)\s*AST", dv)
                vals = [x or 0 for x in (p_, r_, s_)]
                if sum(1 for x in vals if x >= 10) >= 3:
                    add(2.2, side, a, "triple-double", None, f"Triple-double for {a['short']}: {dv}.", None, "td")
                elif sum(1 for x in vals if x >= 10) == 2 and min(vals) >= 7 and sport in ("nba", "wnba"):
                    add(1.4, side, a, "triple-double", None, f"Triple-double watch: {a['short']} has {dv}.",
                        f"Does {_last(a['name'])} get there?", "td")
    elif sport in ("nfl", "ncaaf"):
        cfb = sport == "ncaaf"
        for side in ("home", "away"):
            for cat, lab, big, pace_big, steps in (("passingYards", "passing", 350 if cfb else 300, 400 if cfb else 350, [300, 350, 400, 450, 500]),
                                                   ("rushingYards", "rushing", 150 if cfb else 120, 175 if cfb else 150, [100, 150, 200, 250]),
                                                   ("receivingYards", "receiving", 150 if cfb else 120, 175 if cfb else 150, [100, 150, 200, 250])):
                for v, dv, a in lead.get((side, cat), []):
                    if v is None:
                        continue
                    pace = round(v / prog) if prog else None
                    td = _num(r"(\d+)\s*TD", dv)
                    if v >= big or (pace and pace >= pace_big and v >= big * 0.55):
                        verb = {"passing": "is dealing", "rushing": "is running wild", "receiving": "is cooking"}[lab]
                        txt = f"{a['short']} {verb}: {int(v)} {lab} yards" + (f" and {int(td)} TD" if td else "") + (f", {when}" if when else "") + "."
                        if pace and prog < 0.97 and pace > v:
                            txt += f" On pace for {pace}."
                        add(v / pace_big + 0.2, side, a, f"{lab} yards", v, txt,
                            f"Does {_last(a['name'])} hit {_next_milestone(v, steps)}?", lab[:4])
    elif sport == "nhl":
        for side in ("home", "away"):
            for v, dv, a in lead.get((side, "goals"), []):
                if v and v >= 3:
                    add(3.0, side, a, "goals", v, f"Hat trick! {a['short']} has {int(v)} goals tonight.", None, "hat")
                elif v and v >= 2:
                    add(1.8, side, a, "goals", v, f"{a['short']} has 2 goals.", f"Hat trick for {_last(a['name'])}?", "hat")
            for v, dv, a in lead.get((side, "points"), []):
                if v and v >= 4:
                    add(1.5 + v / 10, side, a, "points", v, f"{a['short']} has a {int(v)}-point night.", None, "pts")
    elif sport == "mlb":
        for side in ("home", "away"):
            for v, dv, a in lead.get((side, "MLBRating"), []):
                if "IP" in (dv or ""):
                    k, h, ip = _num(r"(\d+)\s*K\b", dv), _num(r"(\d+)\s*H\b", dv), _num(r"([\d.]+)\s*IP", dv)
                    if ip and ip >= 5 and h == 0:
                        add(3.0, side, a, "hits allowed", 0, f"No-hitter watch: {a['short']} has {dv}.", f"Can {_last(a['name'])} finish it?", "nono")
                    elif k and k >= 8:
                        add(k / 8, side, a, "strikeouts", k, f"{a['short']} is dealing: {int(k)} strikeouts ({dv}).",
                            f"Double-digit K's for {_last(a['name'])}?" if k < 10 else f"Can {_last(a['name'])} reach {int(k) + 2}?", "k")
                else:
                    hr = _num(r"(\d+)\s*HR", dv) or (1.0 if re.search(r"\bHR\b", dv or "") else None)
                    if hr and hr >= 2:
                        add(2.0, side, a, "home runs", hr, f"{a['short']} has gone deep {int(hr)} times ({dv}).", "A third?", "hr")
    items.sort(key=lambda x: -x["heat"])
    out, seen = [], {}
    for it in items:
        k = it["player"]
        if k in seen:                       # one card per player; a second note rides along
            if not seen[k].get("extra"):
                seen[k]["extra"] = it["text"]
            continue
        seen[k] = it
        out.append(it)
    return out[:2]


def _parse(sport, ev):
    comp = (ev.get("competitions") or [{}])[0]
    st = (comp.get("status") or ev.get("status") or {})
    ty = st.get("type") or {}
    state = ty.get("state") or "pre"
    snap = {"sport": sport, "id": str(ev.get("id")), "state": state,
            "status": "live" if state == "in" else ("finished" if state == "post" and ty.get("completed") else ("postponed" if state == "post" else "scheduled")),
            "detail": ty.get("shortDetail") or ty.get("detail") or "", "period": st.get("period"),
            "clock": st.get("displayClock"), "start": ev.get("date")}
    for t in comp.get("competitors") or []:
        side = t.get("homeAway")
        if side not in ("home", "away"):
            continue
        try:
            sc = int(float(t.get("score"))) if t.get("score") not in (None, "") else None
        except Exception:
            sc = None
        tm = t.get("team") or {}
        snap[side] = {"score": sc, "abbr": tm.get("abbreviation"), "tid": str(tm.get("id") or ""),
                      "color": ("#" + tm["color"]) if tm.get("color") else None,
                      "name": tm.get("displayName"), "loc": tm.get("location"), "short": tm.get("shortDisplayName")}
    sit = comp.get("situation") or {}
    lp = sit.get("lastPlay") or {}
    if lp:
        tid = str((lp.get("team") or {}).get("id") or "")
        side = "home" if tid and tid == (snap.get("home") or {}).get("tid") else ("away" if tid and tid == (snap.get("away") or {}).get("tid") else None)
        snap["last"] = {"text": lp.get("text"), "side": side, "value": lp.get("scoreValue"), "pid": str(lp.get("id") or "")}
        pr = lp.get("probability") or {}
        if pr.get("homeWinPercentage") is not None:
            snap["wp"] = round(float(pr["homeWinPercentage"]), 3)
    if sport in ("nfl", "ncaaf") and sit:
        snap["down"] = sit.get("shortDownDistanceText") or sit.get("downDistanceText")
        pos = str(sit.get("possession") or "")
        snap["poss"] = "home" if pos and pos == (snap.get("home") or {}).get("tid") else ("away" if pos and pos == (snap.get("away") or {}).get("tid") else None)
        snap["rz"] = bool(sit.get("isRedZone"))
    if sport == "mlb" and sit:
        snap["mlb"] = {k: sit.get(k) for k in ("balls", "strikes", "outs", "onFirst", "onSecond", "onThird")}
    snap["_lead"] = _leaders(comp)
    return snap


async def _fetch(client, sport, day):
    params = dict(EXTRA.get(sport) or {}, dates=day.strftime("%Y%m%d"))
    last = None
    for host in HOSTS:
        try:
            r = await client.get(f"https://{host}/apis/site/v2/sports/{PATHS[sport]}/scoreboard", params=params, headers=HDRS, timeout=10)
            if r.status_code == 200:
                return r.json()
            last = r.status_code
        except Exception as e:
            last = e
    raise RuntimeError(f"scoreboard {sport}: {last}")


def _props_for(sport, gid):
    """{player_norm: {stat: line}} from the props we logged before the game."""
    hit = _PROPS.get((sport, gid))
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    out = {}
    try:
        from db import SessionLocal
        import prop_tracking as PT
        with SessionLocal() as db:
            for p in PT.stored_props(db, sport, gid):
                st = str(p.get("stat") or "").lower()
                key = ("points" if st in ("points", "pts", "player_points") else
                       "rebounds" if st in ("rebounds", "reb", "player_rebounds") else
                       "assists" if st in ("assists", "ast", "player_assists") else
                       "passing yards" if "pass" in st and "yd" in st.replace("yards", "yd") else
                       "rushing yards" if "rush" in st and "yd" in st.replace("yards", "yd") else
                       "receiving yards" if ("rec" in st and "yd" in st.replace("yards", "yd")) else
                       "strikeouts" if st in ("strikeouts", "pitcher_strikeouts", "k", "ks") else None)
                if key and p.get("line") is not None:
                    out.setdefault(_norm(p.get("player")), {})[key] = float(p["line"])
    except Exception:
        out = {}
    _PROPS[(sport, gid)] = (time.time(), out)
    return out


# ---- live play tracker: how each posted play stands right now ----------------
_POSTED: dict = {}         # sport -> (ts, {ref: [play dicts]})
SIGMA = {"nba": 12.0, "wnba": 11.0, "ncaab": 11.0, "wncaab": 11.0, "nfl": 13.5, "ncaaf": 16.0, "nhl": 2.3, "mlb": 4.4}


def _posted_for(sport):
    hit = _POSTED.get(sport)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    out = {}
    try:
        from db import SessionLocal
        from models import PostedPlay
        d0 = dt.datetime.combine(_ct_today() - dt.timedelta(days=1), dt.time.min)
        with SessionLocal() as db:
            for pp in db.query(PostedPlay).filter(PostedPlay.sport == sport, PostedPlay.play_date >= d0).all():
                if pp.kind not in ("spread", "moneyline") or pp.side not in ("home", "away"):
                    continue
                out.setdefault(str(pp.ref), []).append({
                    "id": pp.id, "pick": pp.pick, "side": pp.side, "kind": pp.kind, "line": pp.line, "price": pp.price,
                    "prob": pp.prob, "model_line": pp.model_line, "stake": pp.stake_u})
    except Exception as e:
        print(f"[team-live] posted lookup {sport}: {e}")
    _POSTED[sport] = (time.time(), out)
    return out


def _phi(x):
    import math
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _phi_inv(p):
    # Acklam-free bisection: plenty for 0.01..0.99
    lo, hi = -6.0, 6.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _phi(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _remaining(sport, snap):
    """Share of regulation still to play (0..1)."""
    if sport == "mlb":
        inn = int(snap.get("period") or 1)
        det = str(snap.get("detail") or "").lower()
        half = 0.5 if det.startswith("bot") or det.startswith("mid") else (1.0 if det.startswith("end") else 0.0)
        return max(0.0, (9 - (inn - 1) - half) / 9)
    pr = _progress(sport, snap.get("period"), snap.get("clock"))
    return 0.0 if pr is None else max(0.0, 1 - pr)


def _sweat(sport, snap, plays):
    """Each posted play on this game, scored against the live margin: covering /
    leading or not, by how much, and the chance it cashes from here (a normal
    model of the remaining margin, centred on the model's pregame margin scaled
    to the time left)."""
    out = []
    h, a = (snap.get("home") or {}).get("score"), (snap.get("away") or {}).get("score")
    if h is None or a is None:
        return out
    final = snap.get("state") == "post"
    for p in plays:
        # which team the play is on, by name: the live feed and our board can
        # disagree on who's home (neutral sites, relisted games)
        side = p["side"]
        pk = _norm(re.sub(r"\s+([+-]\d+(\.\d+)?|PK|ML|to win.*)$", "", str(p.get("pick") or ""), flags=re.I))
        best = (0, None)
        for sd in ("home", "away"):
            t = snap.get(sd) or {}
            for nm in (t.get("name"), t.get("short"), t.get("loc")):
                n = _norm(nm)
                if n and (pk.startswith(n) or n.startswith(pk)) and len(n) > best[0]:
                    best = (len(n), sd)
        if best[1]:
            side = best[1]
        m = (h - a) if side == "home" else (a - h)
        sig = SIGMA.get(sport, 12.0)
        if p["kind"] == "spread" and p.get("model_line") is not None:
            exp_full = -float(p["model_line"])
        else:
            try:
                q = float(p.get("prob") or 0.5)
                exp_full = sig * _phi_inv(min(0.99, max(0.01, q))) - (float(p["line"]) if (p["kind"] == "spread" and p.get("line") is not None) else 0.0)
            except Exception:
                exp_full = 0.0
        need = float(p["line"]) if (p["kind"] == "spread" and p.get("line") is not None) else 0.0
        cur = m + need                      # > 0 covering / winning
        r = 0.0 if final else _remaining(sport, snap)
        if final or r <= 0.001:
            pr = 1.0 if cur > 0 else (0.5 if cur == 0 else 0.0)
        else:
            pr = _phi((cur + exp_full * r) / (sig * (r ** 0.5)))
            if p["kind"] != "spread" and snap.get("wp") is not None and sport in ("nba", "ncaab", "wnba", "wncaab", "nfl", "ncaaf"):
                w = float(snap["wp"])
                pr = w if side == "home" else 1 - w               # ESPN's live win probability for straight-up plays
        sp_ = p["kind"] == "spread"
        if final:
            st = ("covered" if cur > 0 else "push" if cur == 0 else "lost") if sp_ else ("won" if cur > 0 else "lost")
        else:
            st = ("covering" if cur > 0 else "even" if cur == 0 else "behind") if sp_ else ("leading" if m > 0 else "tied" if m == 0 else "trailing")
        out.append({"id": p["id"], "pick": p["pick"], "kind": p["kind"], "side": p["side"], "live_side": side, "line": p.get("line"),
                    "price": p.get("price"), "stake": p.get("stake"), "state": st, "by": round(abs(cur), 1), "lead": m,
                    "p": round(pr, 3), "final": final})
    return out


def public(snap):
    return {k: v for k, v in snap.items() if not k.startswith("_")}


async def _tick(client, sport, broadcast):
    S = STATE[sport]
    days = [_ct_today()]
    try:
        from espn_provider import to_ct
        if to_ct(dt.datetime.utcnow()).hour < 5:
            days.append(days[0] - dt.timedelta(days=1))     # late games from last night
    except Exception:
        pass
    new = {}
    for d in days:
        js = await _fetch(client, sport, d)
        for ev in js.get("events") or []:
            sn = _parse(sport, ev)
            if d != days[0] and sn["state"] != "in":
                continue
            new[sn["id"]] = sn
    changed = []
    loop = asyncio.get_running_loop()
    for gid, sn in new.items():
        old = S["games"].get(gid)
        props = None
        if sn["state"] == "in":
            props = await loop.run_in_executor(None, _props_for, sport, gid)
        sn["hot"] = _heat(sport, sn, sn.get("_lead") or {}, props)
        if sn["state"] in ("in", "post"):
            mine = (await loop.run_in_executor(None, _posted_for, sport)).get(gid)
            if mine:
                sn["plays"] = _sweat(sport, sn, mine)
        key = lambda x: (x.get("state"), (x.get("home") or {}).get("score"), (x.get("away") or {}).get("score"),
                         x.get("detail"), x.get("down"), str(x.get("mlb")), tuple((h["player"], h["value"]) for h in x.get("hot") or []),
                         tuple((q["state"], q["by"], round(q["p"], 2)) for q in x.get("plays") or []))
        if old is not None and old.get("state") == "in" and sn["state"] == "post":
            for cb in ON_FINAL:
                try:
                    loop.run_in_executor(None, cb, sport, gid)
                except Exception as e:
                    print(f"[team-live] on_final: {e}")
        if old is None or key(old) != key(sn):
            _VER[0] += 1
            sn["v"] = _VER[0]
            changed.append(sn)
        else:
            sn["v"] = old.get("v", 0)
    S["games"] = new
    S["t"] = time.time()
    live = any(s["state"] == "in" for s in new.values())
    soon = False
    now = dt.datetime.utcnow()
    for s in new.values():
        if s["state"] == "pre" and s.get("start"):
            try:
                t0 = dt.datetime.fromisoformat(str(s["start"]).replace("Z", "+00:00")).replace(tzinfo=None)
                if t0 - dt.timedelta(minutes=20) <= now:
                    soon = True
            except Exception:
                pass
    fast = 10 if sport in ("ncaab", "wncaab") else 6       # the big college slates are heavier to fetch
    S["next"] = time.time() + (fast if live else 20 if soon else (300 if new else 1800))
    if changed and broadcast:
        try:
            await broadcast({"type": "tscore", "sport": sport, "games": [public(x) for x in changed]})
        except Exception as e:
            print(f"[team-live] broadcast: {e}")


async def run(broadcast):
    import httpx
    await asyncio.sleep(8)
    async with httpx.AsyncClient(follow_redirects=True) as client:
        while True:
            now = time.time()
            due = [s for s in PATHS if STATE[s]["next"] <= now]
            for s in due:
                try:
                    await _tick(client, s, broadcast)
                except Exception as e:
                    STATE[s]["next"] = time.time() + 30
                    print(f"[team-live] {s}: {str(e)[:160]}")
            await asyncio.sleep(2)


def snapshot(sport=None):
    out = {}
    for s in ([sport] if sport else PATHS):
        if s in STATE:
            out[s] = {gid: public(g) for gid, g in STATE[s]["games"].items()}
    return out
