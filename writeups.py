"""
writeups.py
-----------
Automated, data-driven game writeups for posted plays.

Everything in a writeup comes from data the site already uses, and every
sentence is built from a number it can show:

  ESPN       game summary (venue, neutral site, TV, records, AP rank, season
             team stats, season leaders, last five, BPI, odds), each team's
             schedule (home/road/neutral splits, recent results, next games)
             and season team stats with national ranks (basketball)
  Torvik     adjusted efficiency (college basketball), ranked across D1
  Line Logic the posted play (line, price, stake, playable-to, model line,
             cover probability), the model's game read (ratings, projected
             margin and total, rest, injuries), the line's movement since it
             opened, each team's record against the opening spread in the games
             we graded, and how the model's spread reads at this gap size have
             done

A writeup is built before the game and frozen at the start, like the play it
explains. After the game the final score and the grade are added on top; the
analysis itself is never rewritten after the fact.
"""
from __future__ import annotations

import datetime as dt
import html as _h
import json
import os
import re
import time

LEAGUE = {
    "ncaab": "basketball/mens-college-basketball",
    "wncaab": "basketball/womens-college-basketball",
    "nba": "basketball/nba",
    "wnba": "basketball/wnba",
    "nfl": "football/nfl",
    "ncaaf": "football/college-football",
    "nhl": "hockey/nhl",
}
SPORT_NAME = {"ufc": "UFC", "ncaab": "college basketball", "wncaab": "women's college basketball", "nba": "NBA",
              "wnba": "WNBA", "nfl": "NFL", "ncaaf": "college football", "nhl": "NHL"}
BASKETBALL = {"ncaab", "wncaab", "nba", "wnba"}
COLLEGE = {"ncaab", "wncaab", "ncaaf"}
_CACHE: dict = {}
_STORE = "/data/writeups" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), ".writeups")


# --------------------------------------------------------------------- fetch
def _get(url, params=None, ttl=1800):
    key = url + json.dumps(params or {}, sort_keys=True)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    import httpx
    r = httpx.get(url, params=params, timeout=20, follow_redirects=True,
                  headers={"User-Agent": "Mozilla/5.0 (LineLogic writeups)"})
    r.raise_for_status()
    d = r.json()
    if len(_CACHE) > 500:
        for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:150]:
            _CACHE.pop(k, None)
    _CACHE[key] = (time.time(), d)
    return d


_WARN: list = []


def _safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:
        msg = f"{getattr(fn, '__name__', fn)}: {str(e)[:160]}"
        print(f"[writeup] {msg}")
        _WARN.append(msg)
        return None


def _num(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v).replace("%", "").replace(",", ""))
    except Exception:
        return None


# ------------------------------------------------------------------- parsers
def summary(sport, ref):
    return _get(f"https://site.web.api.espn.com/apis/site/v2/sports/{LEAGUE[sport]}/summary",
                {"event": str(ref)}, ttl=900)


def _score(c):
    s = c.get("score")
    if isinstance(s, dict):
        return _num(s.get("value") if s.get("value") is not None else s.get("displayValue"))
    return _num(s)


def parse_summary(s):
    comp = s["header"]["competitions"][0]
    st = (comp.get("status") or {}).get("type") or {}
    out = {"state": st.get("state") or "pre", "completed": bool(st.get("completed")),
           "date": comp.get("date"), "neutral": bool(comp.get("neutralSite")),
           "season": ((s.get("header") or {}).get("season") or {}).get("year"),
           "tv": [b for b in ((x.get("media") or {}).get("shortName") for x in comp.get("broadcasts") or []) if b],
           "teams": {}}
    for c in comp.get("competitors") or []:
        t = c.get("team") or {}
        recs = {r.get("type"): r.get("summary") for r in c.get("record") or [] if r.get("type")}
        rank = c.get("rank") or ((c.get("curatedRank") or {}).get("current"))
        try:
            rank = int(rank) if rank and int(rank) <= 25 else None
        except Exception:
            rank = None
        logo = None
        for lg in t.get("logos") or []:
            if "dark" in (lg.get("rel") or []):
                logo = lg.get("href")
        logo = logo or t.get("logo") or ((t.get("logos") or [{}])[0].get("href"))
        out["teams"][c.get("homeAway")] = {
            "color": t.get("color"), "alt": t.get("alternateColor"), "logo": logo, "nick": t.get("name"),
            "halves": [_num(l.get("displayValue") if l.get("displayValue") is not None else l.get("value")) for l in c.get("linescores") or []],
            "id": str(t.get("id")), "name": t.get("displayName") or t.get("name"),
            "short": t.get("shortDisplayName") or t.get("location") or t.get("displayName"),
            "location": t.get("location"), "abbr": t.get("abbreviation"), "rank": rank,
            "record": recs.get("total"), "recs": recs, "score": _score(c), "winner": c.get("winner")}
    v = (s.get("gameInfo") or {}).get("venue") or {}
    addr = v.get("address") or {}
    out["venue"] = v.get("fullName")
    out["venue_img"] = ((v.get("images") or [{}])[0] or {}).get("href")
    out["notes"] = [n.get("headline") for n in comp.get("notes") or [] if n.get("headline")]
    out["news"] = [{"title": a.get("headline"), "url": ((a.get("links") or {}).get("web") or {}).get("href")}
                   for a in ((s.get("news") or {}).get("articles") or [])[:6]
                   if a.get("headline") and ((a.get("links") or {}).get("web") or {}).get("href")][:3]
    out["city"] = ", ".join(x for x in (addr.get("city"), addr.get("state")) if x)
    by_id = {t["id"]: ha for ha, t in out["teams"].items()}
    pre = out["state"] == "pre"
    # season stats + season leaders exist only before the game; afterwards ESPN
    # swaps them for the game's box score, which must not be read as season data
    out["stats"], out["leaders"] = {}, {}
    if pre:
        for t in (s.get("boxscore") or {}).get("teams") or []:
            ha = by_id.get(str((t.get("team") or {}).get("id")))
            if ha:
                out["stats"][ha] = {x.get("name"): {"label": x.get("label") or x.get("displayName"),
                                                    "v": x.get("displayValue")}
                                    for x in t.get("statistics") or [] if x.get("name")}
        for t in s.get("leaders") or []:
            ha = by_id.get(str((t.get("team") or {}).get("id")))
            if not ha:
                continue
            rows = []
            for cat in t.get("leaders") or []:
                ldr = (cat.get("leaders") or [None])[0]
                if not ldr:
                    continue
                rows.append({"cat": cat.get("displayName") or cat.get("name"), "key": cat.get("name"),
                             "player": (ldr.get("athlete") or {}).get("displayName"),
                             "v": ldr.get("displayValue"), "detail": ldr.get("summary")})
            out["leaders"][ha] = rows
    out["injuries"] = {}
    for t in s.get("injuries") or []:
        ha = by_id.get(str((t.get("team") or {}).get("id")))
        if not ha:
            continue
        out["injuries"][ha] = [{"player": ((i.get("athlete") or {}).get("displayName")),
                                "status": i.get("status") or ((i.get("type") or {}).get("description")),
                                "detail": ((i.get("details") or {}).get("type"))}
                               for i in t.get("injuries") or [] if (i.get("athlete") or {}).get("displayName")]
    pr = s.get("predictor") or {}
    hp = _num(((pr.get("homeTeam") or {}).get("gameProjection")))
    out["bpi_home"] = hp
    pc = (s.get("pickcenter") or [None])[0] or {}
    out["market"] = {"spread_home": _num(pc.get("spread")), "total": _num(pc.get("overUnder")),
                     "details": pc.get("details"),
                     "ml_home": _num((pc.get("homeTeamOdds") or {}).get("moneyLine")),
                     "ml_away": _num((pc.get("awayTeamOdds") or {}).get("moneyLine")),
                     "provider": (pc.get("provider") or {}).get("name")}
    series = []
    for ss in s.get("seasonseries") or []:
        if ss.get("summary"):
            series.append(ss.get("summary"))
    out["series"] = series
    return out


def schedule(sport, team_id, exclude_ref):
    d = None
    for host in ("site.web.api.espn.com", "site.api.espn.com"):
        try:
            d = _get(f"https://{host}/apis/site/v2/sports/{LEAGUE[sport]}/teams/{team_id}/schedule", ttl=1800)
            if d and d.get("events"):
                break
        except Exception as e:
            _WARN.append(f"schedule {host}: {str(e)[:120]}")
    if not d:
        raise ValueError("no schedule")
    done, nxt = [], []
    for e in d.get("events") or []:
        if str(e.get("id")) == str(exclude_ref):
            continue
        comp = (e.get("competitions") or [{}])[0]
        cs = comp.get("competitors") or []
        me = next((c for c in cs if str((c.get("team") or {}).get("id")) == str(team_id)), None)
        op = next((c for c in cs if c is not me), None)
        if not me or not op:
            continue
        ot = op.get("team") or {}
        site = "neutral" if comp.get("neutralSite") else me.get("homeAway")
        rk = ((op.get("curatedRank") or {}).get("current"))
        row = {"id": str(e.get("id")), "date": e.get("date"), "site": site, "ha": me.get("homeAway"),
               "opp": ot.get("displayName"), "opp_short": ot.get("location") or ot.get("shortDisplayName") or ot.get("displayName"),
               "opp_rank": rk if isinstance(rk, int) and 0 < rk <= 25 else None}
        if ((comp.get("status") or {}).get("type") or {}).get("completed"):
            us, them = _score(me), _score(op)
            if us is None or them is None:
                continue
            row.update(us=int(us), them=int(them), won=(us > them))
            done.append(row)
        else:
            nxt.append(row)
    done.sort(key=lambda r: r["date"] or "")
    nxt.sort(key=lambda r: r["date"] or "")
    sp = {"home": [0, 0], "away": [0, 0], "neutral": [0, 0]}
    for r in done:
        sp[r["site"]][0 if r["won"] else 1] += 1
    n = len(done)
    return {"done": done, "next": nxt, "splits": sp,
            "ppg": round(sum(r["us"] for r in done) / n, 1) if n else None,
            "papg": round(sum(r["them"] for r in done) / n, 1) if n else None,
            "margin": round(sum(r["us"] - r["them"] for r in done) / n, 1) if n else None,
            "vs_ranked": [sum(1 for r in done if r["opp_rank"] and r["won"]),
                          sum(1 for r in done if r["opp_rank"] and not r["won"])]}


def core_stats(sport, team_id, season):
    if sport not in BASKETBALL or not season:
        return {}
    sp, lg = LEAGUE[sport].split("/")
    d = _get(f"https://sports.core.api.espn.com/v2/sports/{sp}/leagues/{lg}/seasons/{season}/types/2/teams/{team_id}/statistics",
             ttl=6 * 3600)
    out = {}
    for cat in ((d.get("splits") or {}).get("categories") or []):
        for x in cat.get("stats") or []:
            nm = x.get("name")
            if nm and nm not in out:
                rk = x.get("rank")
                # ESPN ranks some stats over every NCAA team it lists (rank 400+);
                # a "405th nationally" reads wrong next to 365 D1 teams, so those go unranked
                if sport in COLLEGE and isinstance(rk, int) and rk > 365:
                    rk = None
                out[nm] = {"v": x.get("displayValue"), "num": _num(x.get("value")),
                           "rank": rk, "rd": x.get("rankDisplayValue")}
    return out


_TV = {"t": 0.0, "d": None}


def torvik():
    if _TV["d"] is not None and time.time() - _TV["t"] < 3600:
        return _TV["d"]
    try:
        import ncaab_provider as _NP          # same file the model reads (the freshest one)
        path = _NP._PATH
    except Exception:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ncaab_ratings.json")
    try:
        teams = json.load(open(path))["teams"]
    except Exception:
        return None
    vals = [dict(v, key=k) for k, v in teams.items() if v.get("off") is not None and v.get("def") is not None]
    for key, rev, field in (("net_rank", True, "net"), ("off_rank", True, "off"), ("def_rank", False, "def")):
        for i, v in enumerate(sorted(vals, key=lambda x: x[field], reverse=rev), 1):
            v[key] = i
    d = {"teams": {v["key"]: v for v in vals}, "n": len(vals)}
    _TV.update(t=time.time(), d=d)
    return d


def _norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(c for c in s.lower() if c.isalnum())


def tv_lookup(tv, team):
    if not tv or not team:
        return None
    cands = []
    for s in (team.get("location"), team.get("short"), team.get("name")):
        if s:
            cands += [s, s.replace("State", "St.").replace("Saint", "St."), s.replace(" University", "")]
    for c in cands:
        hit = tv["teams"].get(_norm(c))
        if hit:
            return hit
    return None


# ------------------------------------------------------------------ helpers
def _e(s):
    return _h.escape(str(s)) if s is not None else ""


def _ln(x, pk=True):
    """Spread line text for one side: +11.5 / -3 / PK."""
    if x is None:
        return "—"
    x = float(x)
    if abs(x) < 1e-9:
        return "PK"
    return f"{x:+g}"


def _odds(o):
    if o is None:
        return ""
    o = int(round(float(o)))
    return "EVEN" if abs(o) == 100 else (f"+{o}" if o > 0 else f"−{abs(o)}")


def _imp(o):
    o = float(o)
    return (-o) / ((-o) + 100.0) if o < 0 else 100.0 / (o + 100.0)


def _fair(p):
    if not p or p <= 0 or p >= 1:
        return None
    return -round(100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


def _ord(n):
    n = int(n)
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _an(word):
    w = str(word).lstrip("+-\u2212")
    if w.startswith("8") or re.match(r"^(11|18)(\.|-|$)", w) or re.match(r"^[aeiouAEIOU]", w):
        return "an"
    return "a"


def _w(n):
    return ("zero one two three four five six seven eight nine ten".split()[n]) if isinstance(n, int) and 0 <= n <= 10 else str(n)


def vb(T, sing, plur):
    """Verb agreement: college short names are places ("Houston is"), pro
    short names are mascots ("the Seahawks are")."""
    return plur if T.get("pl") else sing


def _streak(done):
    """('W'|'L', length) of the current streak from oldest-first results."""
    if not done:
        return None, 0
    last = done[-1]["won"]
    n = 0
    for r in reversed(done):
        if r["won"] != last:
            break
        n += 1
    return ("W" if last else "L"), n


def _rk(c):
    """' (54th)' style rank clause from a core stat, '' when unranked."""
    if not c or not c.get("rank"):
        return ""
    return f" ({_ord(c['rank'])})"


def _ct(iso):
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        from espn_provider import to_ct
        ct = to_ct(t)
        return ct.strftime("%a, %b %-d · %-I:%M %p CT")
    except Exception:
        return ""


def _game_phrase(r):
    res = "win" if r["won"] else "loss"
    score = f"{r['us']}-{r['them']}"
    opp = r["opp_short"]
    if r["site"] == "neutral":
        where = f"{'over' if r['won'] else 'to'} {opp} on a neutral floor"
    elif r["site"] == "home":
        where = f"{'over' if r['won'] else 'to'} {opp} at home"
    else:
        where = f"at {opp}"
    return f"{_an(score)} {score} {res} {where}"


_ABBR = (("TOPG", "turnovers a game"), ("DRPG", "defensive rebounds"), ("ORPG", "offensive rebounds"),
         ("RPG", "rebounds"), ("APG", "assists"), ("PPG", "points"), ("FG%", "% shooting"),
         ("FT%", "% at the line"), ("3P%", "% from three"), ("YDS", "yards"), ("TD", "touchdowns"), ("INT", "interceptions"))


def _expand(det):
    """ESPN's leader detail ("41.0 FG%, 71.4 FT%" / "2.1 TOPG, 34.9 MPG") as words."""
    if not det:
        return ""
    withs, mins = [], None
    for part in str(det).split(","):
        part = part.strip()
        if part.endswith(" MPG"):
            mins = part[:-4].strip()
            continue
        for a, b in _ABBR:
            if part.endswith(" " + a):
                num = part[: -len(a)].strip()
                part = f"{num}{b}" if b.startswith("%") else f"{num} {b}"
                break
        withs.append(part)
    out = (", with " + _list(withs)) if withs else ""
    if mins:
        out += f", in {mins} minutes a night"
    return out


def _list(xs):
    xs = [x for x in xs if x]
    if len(xs) <= 1:
        return "".join(xs)
    return ", ".join(xs[:-1]) + " and " + xs[-1]


def _splits_text(sp):
    parts = []
    for k, lab in (("home", "at home"), ("away", "on the road"), ("neutral", "at neutral sites")):
        w, l = sp.get(k, [0, 0])
        if w + l:
            parts.append(f"{w}-{l} {lab}")
    return _list(parts)


# ------------------------------------------------------------- team ATS
def team_ats(db_factory, sport, sched):
    """Record against the opening spread in the games we graded (ATSResult)."""
    if not sched or not sched.get("done"):
        return None
    from models import ATSResult
    ids = [r["id"] for r in sched["done"]]
    by = {}
    with db_factory() as db:
        for r in db.query(ATSResult).filter(ATSResult.sport == sport, ATSResult.ref.in_(ids)).all():
            by[str(r.ref)] = r
    w = l = p = fw = fl = dw = dl = 0
    seq = []
    for g in sched["done"]:
        r = by.get(g["id"])
        if r is None or r.open_spread is None or r.actual_margin is None:
            continue
        line = float(r.open_spread) if g["ha"] == "home" else -float(r.open_spread)
        m = float(r.actual_margin) if g["ha"] == "home" else -float(r.actual_margin)
        d = m + line
        if abs(d) < 1e-9:
            p += 1
            continue
        cov = d > 0
        seq.append(cov)
        w += cov
        l += not cov
        if line < 0:
            fw += cov
            fl += not cov
        else:
            dw += cov
            dl += not cov
    if not (w + l + p):
        return None
    return {"w": w, "l": l, "p": p, "fav": [fw, fl], "dog": [dw, dl], "seq": seq}


def _ats_text(a, name, verb="is"):
    if not a:
        return ""
    s = f"Against the opening spread, {name} {verb} {a['w']}-{a['l']}" + (f"-{a['p']}" if a["p"] else "")
    n = a["w"] + a["l"] + a["p"]
    s += " in the only game we graded" if n == 1 else f" in the {n} games we graded"
    bits = []
    if sum(a["fav"]):
        bits.append(f"{a['fav'][0]}-{a['fav'][1]} as a favorite")
    if sum(a["dog"]):
        bits.append(f"{a['dog'][0]}-{a['dog'][1]} as an underdog")
    if bits:
        s += f" ({_list(bits)})"
    return s + "."


# ------------------------------------------------------------- the writeup
_BB_ROWS = [
    # (label, summary stat, core stat, higher_is_better)
    ("Points per game", "avgPoints", "avgPoints", True),
    ("Points allowed", "avgPointsAgainst", None, False),
    ("Field goal %", "fieldGoalPct", "fieldGoalPct", True),
    ("3-point %", "threePointFieldGoalPct", "threePointFieldGoalPct", True),
    ("3-pointers made", None, "avgThreePointFieldGoalsMade", True),
    ("Free throw %", None, "freeThrowPct", True),
    ("Rebounds", "avgRebounds", "avgRebounds", True),
    ("Offensive rebounds", None, "avgOffensiveRebounds", True),
    ("Assists", "avgAssists", "avgAssists", True),
    ("Turnovers", "avgTotalTurnovers", "avgTurnovers", False),
    ("Steals", "avgSteals", "avgSteals", True),
    ("Blocks", "avgBlocks", "avgBlocks", True),
]


def _stat_val(T, label_key, core_key):
    cs = (T.get("core") or {}).get(core_key) if core_key else None
    if cs and cs.get("v") not in (None, ""):
        return cs.get("v"), cs.get("rank")
    ss = (T.get("stats") or {}).get(label_key) if label_key else None
    if ss and ss.get("v") not in (None, ""):
        return ss.get("v"), None
    return None, None


def _team_para(sport, T, opp_name, ref=0):
    """PickDawgz-style team preview, from what we can show."""
    nm = T["name"]
    paras = []
    sch = T.get("sched") or {}
    rec_ = T.get("record") or "—"
    rk_ = f", No. {T['rank']} in the AP poll" if T.get("rank") else ""
    sp = _splits_text(sch.get("splits") or {})
    s1 = _v(ref, 9 + len(nm),
            f"The {nm} are {rec_}{rk_}" + (f" ({sp})" if sp else "") + ".",
            f"The {nm} come in at {rec_}{rk_}" + (f": {sp}" if sp else "") + ".",
            f"At {rec_}{rk_}, the {nm} have gone " + (sp if sp else "about how you'd expect") + ".")
    done = sch.get("done") or []
    if done:
        last = list(reversed(done[-3:]))
        s1 += f" They come in off {_game_phrase(last[0])}"
        if len(last) > 1:
            s1 += ", after " + _list([_game_phrase(r) for r in last[1:]])
        s1 += "."
    streak = ((T.get("stats") or {}).get("streak") or {}).get("v")
    if streak and re.match(r"^[WL](\d+)$", streak) and int(streak[1:]) >= 3:
        s1 += f" That's {_an(streak[1:]) + ' ' + streak[1:] + '-game winning streak' if streak[0] == 'W' else streak[1:] + ' straight losses'}."
    vr = sch.get("vs_ranked") or [0, 0]
    if sum(vr) and sport in COLLEGE:
        s1 += f" Against ranked teams they're {vr[0]}-{vr[1]}."
    nxt = [r["opp_short"] for r in (sch.get("next") or [])[:2]]
    if nxt:
        s1 += f" Next up: {_list(nxt)}."
    paras.append(s1)

    if sport in BASKETBALL:
        g = lambda lk, ck: _stat_val(T, lk, ck)
        ppg, ppr = g("avgPoints", "avgPoints")
        pa, _ = g("avgPointsAgainst", None)
        fg, fgr = g("fieldGoalPct", "fieldGoalPct")
        t3, t3r = g("threePointFieldGoalPct", "threePointFieldGoalPct")
        t3m, t3mr = g(None, "avgThreePointFieldGoalsMade")
        ft, ftr = g(None, "freeThrowPct")
        reb, rebr = g("avgRebounds", "avgRebounds")
        orb, orbr = g(None, "avgOffensiveRebounds")
        ast, astr = g("avgAssists", "avgAssists")
        to, _ = g("avgTotalTurnovers", "avgTurnovers")
        stl, stlr = g("avgSteals", "avgSteals")
        blk, blkr = g("avgBlocks", "avgBlocks")
        R = lambda r: f" ({_ord(r)} nationally)" if r and sport in COLLEGE else (f" ({_ord(r)} in the league)" if r else "")
        bits = []
        if ppg:
            s = f"Offensively, {T['short']} {vb(T, 'averages', 'average')} {ppg} points per game{R(ppr)}"
            if fg:
                s += f" on {fg}% shooting{R(fgr)}"
            if t3:
                s += f", hitting {t3m + ' threes a game at ' if t3m else ''}{t3}% from deep{R(t3r)}"
            if ft:
                s += f" and {ft}% at the line{R(ftr)}"
            bits.append(s + ".")
        if pa:
            s = f"Defensively they allow {pa} points per game"
            tvd = T.get("torvik")
            if tvd:
                s += f", and Torvik rates their adjusted defense No. {tvd['def_rank']} in Division I"
            bits.append(s + ".")
        if reb or ast:
            s = "They average " + _list([x for x in (
                f"{reb} rebounds{R(rebr)}" if reb else "",
                f"{orb} on the offensive glass{R(orbr)}" if orb else "",
                f"{ast} assists{R(astr)}" if ast else "",
                f"{stl} steals{R(stlr)}" if stl else "",
                f"{blk} blocks{R(blkr)}" if blk else "") if x])
            if to:
                s += f", against {to} turnovers a game"
            bits.append(s + ".")
        if bits:
            paras.append(" ".join(bits))
        tvd = T.get("torvik")
        if tvd and sport == "ncaab":
            paras.append(f"Bart Torvik's adjusted efficiency has {T['short']} at {tvd['net']:+.1f} points per 100 "
                         f"possessions, No. {tvd['net_rank']} of {T.get('tv_n') or 365}, with the No. {tvd['off_rank']} "
                         f"offense ({tvd['off']:.1f}) and No. {tvd['def_rank']} defense ({tvd['def']:.1f}).")
    else:
        st = T.get("stats") or {}
        items = [f"{v['label']} {v['v']}" for k, v in st.items() if k != "streak" and v.get("label") and v.get("v")]
        if items:
            paras.append(f"Season numbers for {T['short']}: " + "; ".join(items[:9]) + ".")

    ld = T.get("leaders") or []
    if ld:
        ps, prev = [], None
        if sport == "nfl":
            qb = _nfl_qb_line(T, ld)
            if qb:
                paras.append(qb)
                ld = [x for x in ld if "passing" not in (x.get("cat") or "").lower()] or ld
        for x in ld[:3]:
            if not x.get("player"):
                continue
            cat = (x.get("cat") or "").lower()
            per = " per game" if "pergame" in str(x.get("key") or "").lower() else ""
            det = _expand(x.get("detail"))
            who = "He also" if x["player"] == prev else x["player"]
            verb = "leads" if who != "He also" else "leads"
            ps.append(f"{who} {verb} {T['short'] if not prev else 'the team'} in {cat} at {x['v']}{per}{det}")
            prev = x["player"]
        if ps:
            paras.append(". ".join(ps) + ".")
    if T.get("ats_text"):
        paras.append(T["ats_text"])
    return paras



def _nfl_qb_line(T, ld):
    """'Will Howard starts at quarterback...' when today's starter isn't the man
    who leads the team in passing. None when he is, or when it isn't known."""
    try:
        import nfl_qb
        r = nfl_qb.for_team(T.get("team_id") or T.get("id"))
        if not r or not r.get("starter"):
            return None
        top = next((x.get("player") for x in ld if "passing" in (x.get("cat") or "").lower()), None)
        if not top or nfl_qb.norm(top) == nfl_qb.norm(r["starter"]):
            return None
        n = int(r.get("own_starts") or 0)
        nth = "his first start" if n == 0 else f"start No. {n + 1}"
        s = f"{r['starter']} is set to start at quarterback, {nth} for {T['short']} this season."
        if r.get("main") and nfl_qb.norm(r["main"]) != nfl_qb.norm(r["starter"]):
            k = r["starts"].get(r["main"])
            s += f" {r['main']} started {k} of their {r['games']} games."
        if r.get("cost"):
            s += " The model takes points off for the change."
        return s
    except Exception:
        return None


# ------------------------------------------------------------ v2 helpers
def _seed(ref, k=0):
    try:
        return int(re.sub(r"\D", "", str(ref)) or 0) + 7919 * k
    except Exception:
        return k


def _v(ref, k, *opts):
    """Pick one phrasing per game, deterministically, so writeups don't all
    read alike but a given game always reads the same."""
    return opts[_seed(ref, k) % len(opts)] if opts else ""


def _lum(hexc):
    try:
        h = str(hexc).lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
        f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
    except Exception:
        return None


def team_color(T):
    """A team color that reads on a dark page: the primary unless it's too dark,
    then the alternate, then a neutral."""
    for c in (T.get("color"), T.get("alt")):
        L = _lum(c)
        if L is not None and 0.06 <= L <= 0.85:
            return "#" + str(c).lstrip("#")
    for c in (T.get("color"), T.get("alt")):
        L = _lum(c)
        if L is not None and L > 0.85:
            return "#" + str(c).lstrip("#")
    return "#c9a86a"


def analytics(T):
    """KenPom-style profile from ESPN's season averages (with national ranks
    where ESPN ranks them)."""
    c = T.get("core") or {}
    n = lambda k: (c.get(k) or {}).get("num")
    rk = lambda k: (c.get(k) or {}).get("rank")
    fga, fgm, tpa, tpm = n("avgFieldGoalsAttempted"), n("avgFieldGoalsMade"), n("avgThreePointFieldGoalsAttempted"), n("avgThreePointFieldGoalsMade")
    fta, poss, to = n("avgFreeThrowsAttempted"), n("avgEstimatedPossessions"), n("avgTotalTurnovers") or n("avgTurnovers")
    out = {}
    # ESPN's ranks for these two don't hold up (a 0.96 points-per-possession
    # team ranked 3rd), so the values are shown without them
    if poss:
        out["poss"] = (round(poss, 1), None)
    ppp = n("pointsPerEstimatedPossessions")
    if ppp:
        out["ppp"] = (round(ppp, 3), None)
    if fga and fgm is not None and tpm is not None:
        out["efg"] = round(100 * (fgm + 0.5 * tpm) / fga, 1)
    if fga and tpa:
        out["three_share"] = round(100 * tpa / fga, 1)
    if fga and fta:
        out["ft_rate"] = round(100 * fta / fga, 1)
    if poss and to:
        out["to_pct"] = round(100 * to / poss, 1)
    two = c.get("twoPointFieldGoalPct")
    if two and two.get("v"):
        out["two"] = (two["v"], two.get("rank"))
    pa = (T.get("sched") or {}).get("papg")
    if pa and poss:
        out["dppp"] = round(pa / poss, 3)
    return out


def last_game(sport, T, ref):
    """Box-score recap of a team's most recent game (from ESPN's summary)."""
    done = (T.get("sched") or {}).get("done") or []
    if not done:
        return None
    g = done[-1]
    s = summary(sport, g["id"])
    comp = s["header"]["competitions"][0]
    me = next((c for c in comp["competitors"] if str((c.get("team") or {}).get("id")) == str(T["id"])), None)
    op = next((c for c in comp["competitors"] if c is not me), None)
    if not me or not op:
        return None
    box = {}
    for t in (s.get("boxscore") or {}).get("teams") or []:
        if str((t.get("team") or {}).get("id")) == str(T["id"]):
            box = {x.get("name"): x.get("displayValue") for x in t.get("statistics") or []}
    halves = [_num(l.get("displayValue") if l.get("displayValue") is not None else l.get("value")) for l in me.get("linescores") or []]
    ohalves = [_num(l.get("displayValue") if l.get("displayValue") is not None else l.get("value")) for l in op.get("linescores") or []]
    star = None
    for t in s.get("leaders") or []:
        if str((t.get("team") or {}).get("id")) != str(T["id"]):
            continue
        cats = {l.get("name"): l for l in t.get("leaders") or []}
        pts = cats.get("points") or (t.get("leaders") or [None])[0]
        if pts and pts.get("leaders"):
            a = pts["leaders"][0]
            star = {"player": (a.get("athlete") or {}).get("displayName"), "pts": a.get("displayValue"),
                    "line": a.get("summary") or a.get("shortDisplayValue")}
            for k in ("rebounds", "assists"):
                lk = cats.get(k)
                if lk and lk.get("leaders") and (lk["leaders"][0].get("athlete") or {}).get("displayName") == star["player"]:
                    star[k] = lk["leaders"][0].get("displayValue")
    return {"g": g, "box": box, "half": (halves[0] if halves else None, ohalves[0] if ohalves else None), "star": star}


def _recap_text(sport, T, R, ref):
    if not R:
        return ""
    g, box = R["g"], R["box"]
    nm = T["short"]
    nk = f"The {T['nick']}" if T.get("nick") and T.get("nick") != nm else nm
    won = g["won"]
    res = "win" if won else "loss"
    head = _v(ref, 11 + int(T["id"] or 0) % 5,
              f"Inside that {g['us']}-{g['them']} {res} to {g['opp_short']}:" if not won else f"Inside that {g['us']}-{g['them']} win over {g['opp_short']}:",
              f"The box score from the {g['opp_short']} {res}:",
              f"That {res} against {g['opp_short']}, by the numbers:")
    h1, oh1 = R["half"]
    if h1 is not None and oh1 is not None and sport in BASKETBALL:
        if h1 > oh1 and not won:
            head += f" {nk} led {int(h1)}-{int(oh1)} at the half and let it get away."
        elif h1 < oh1 and won:
            head += f" {nk} trailed {int(oh1)}-{int(h1)} at the half and came back."
        elif h1 > oh1:
            head += f" {nk} led {int(h1)}-{int(oh1)} at the break and never gave it back."
        else:
            head += f" {nk} trailed {int(oh1)}-{int(h1)} at the break and never caught up."
    bits = []
    fg = box.get("fieldGoalsMade-fieldGoalsAttempted")
    if fg and box.get("fieldGoalPct"):
        bits.append(f"shot {box['fieldGoalPct']}% ({fg})")
    t3 = box.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted")
    if t3:
        bits.append(f"went {t3} from three")
    if box.get("totalRebounds"):
        bits.append(f"grabbed {box['totalRebounds']} rebounds" + (f" ({box['offensiveRebounds']} offensive)" if box.get("offensiveRebounds") else ""))
    if box.get("totalTurnovers") or box.get("turnovers"):
        bits.append(f"turned it over {box.get('totalTurnovers') or box.get('turnovers')} times")
    txt = head
    if bits:
        txt += f" {nk} " + _list(bits) + "."
    if box.get("pointsInPaint"):
        txt += f" {box['pointsInPaint']} of the points came in the paint."
    st = R.get("star")
    if st and st.get("player"):
        extra = [f"{st[k]} {k}" for k in ("rebounds", "assists") if st.get(k)]
        txt += f" {st['player']} led the way with {st['pts']} points" + (f" and {_list(extra)}" if extra else "") + "."
    return txt


def trends(T, total_mkt, ref):
    """Trend notes computed straight from results (no third-party trend feed)."""
    out = []
    done = (T.get("sched") or {}).get("done") or []
    nm = T["short"]
    if len(done) >= 3:
        k, n = _streak(done)
        if n >= 3:
            out.append(f"{nm} {vb(T, 'has', 'have')} {'won' if k == 'W' else 'lost'} {_w(n)} straight.")
        pa = (T.get("sched") or {}).get("papg")
        best = 0
        for m in range(3, min(len(done), 8) + 1):
            mx = max(r["them"] for r in done[-m:])
            if pa and mx <= pa:
                best = m
        if best >= 3:
            mx = max(r["them"] for r in done[-best:])
            out.append(f"{nm} {vb(T, 'has', 'have')} held {_w(best)} straight opponents to {mx} points or fewer.")
        pf = (T.get("sched") or {}).get("ppg")
        best = 0
        for m in range(3, min(len(done), 8) + 1):
            mn = min(r["us"] for r in done[-m:])
            if pf and mn >= pf:
                best = m
        if best >= 3:
            out.append(f"{nm} {vb(T, 'has', 'have')} scored {min(r['us'] for r in done[-best:])} or more in {_w(best)} straight.")
        last3 = done[-3:]
        if all(r["won"] for r in last3):
            out.append(f"{nm}'s last three wins came by an average of {sum(r['us'] - r['them'] for r in last3) / 3:.1f} points.")
    if total_mkt and len(done) >= 5:
        l5 = done[-5:]
        ov = sum(1 for r in l5 if r["us"] + r["them"] > total_mkt)
        if ov >= 4 or ov <= 1:
            out.append(f"{_w(ov).capitalize()} of {nm}'s last five games went over {total_mkt:g} combined points.")
    a = T.get("ats") or {}
    seq = a.get("seq") or []
    if len(seq) >= 3:
        last = seq[-1]
        n = 0
        for x in reversed(seq):
            if x != last:
                break
            n += 1
        if n >= 3:
            out.append(f"{nm} {vb(T, 'has', 'have')} {'covered' if last else 'failed to cover'} the opening spread {_w(n)} straight times in games we graded.")
    return out


def _style_para(A, H, g, total_mkt):
    a, h = A.get("an") or {}, H.get("an") or {}
    if not (a.get("poss") and h.get("poss")):
        return ""
    ra, rh = a["poss"][1], h["poss"][1]
    tempo = ""
    pa_, ph_ = a["poss"][0], h["poss"][0]
    if abs(pa_ - ph_) >= 5:
        fast, slow = (A, H) if pa_ > ph_ else (H, A)
        tempo = (f" That's a {abs(pa_ - ph_):.0f}-possession gap in tempo: {fast['short']} {vb(fast, 'wants', 'want')} to run, "
                 f"{slow['short']} {vb(slow, 'wants', 'want')} to grind, and whoever sets the pace has the edge.")
    elif ra and rh:
        if ra <= 100 and rh <= 100:
            tempo = " Both like to run, so expect plenty of possessions."
        elif ra >= 265 and rh >= 265:
            tempo = " Both play slow, which tends to keep games tight and totals low."
        elif min(ra, rh) <= 100 and max(ra, rh) >= 265:
            fast, slow = (A, H) if ra < rh else (H, A)
            tempo = f" It's a clash of tempos: {fast['short']} wants to run, {slow['short']} wants to grind, and whoever sets the pace has the edge."
    r = lambda x: f" ({_ord(x)})" if x else ""
    out = (f"Pace: {A['short']} {vb(A, 'averages', 'average')} {a['poss'][0]} possessions a game{r(ra)}, "
           f"{H['short']} {h['poss'][0]}{r(rh)}.{tempo}")
    if a.get("ppp") and h.get("ppp"):
        out += (f" Per possession, {A['short']} {vb(A, 'scores', 'score')} {a['ppp'][0]:.2f}{r(a['ppp'][1])}"
                + (f" and {vb(A, 'allows', 'allow')} about {a['dppp']:.2f}" if a.get("dppp") else "")
                + f"; {H['short']} {vb(H, 'scores', 'score')} {h['ppp'][0]:.2f}{r(h['ppp'][1])}"
                + (f" and {vb(H, 'allows', 'allow')} about {h['dppp']:.2f}" if h.get("dppp") else "") + ".")
    if a.get("three_share") and h.get("three_share") and a.get("efg") and h.get("efg"):
        out += (f" Shot diet: {A['short']} {vb(A, 'takes', 'take')} {a['three_share']:.0f}% of {vb(A, 'its', 'their')} shots from three "
                f"with a {a['efg']:.1f}% effective field-goal rate; {H['short']} {h['three_share']:.0f}% at {h['efg']:.1f}%.")
    if a.get("to_pct") and h.get("to_pct"):
        out += (f" Ball security: {A['short']} {vb(A, 'turns', 'turn')} it over on {a['to_pct']:.1f}% of possessions, "
                f"{H['short']} on {h['to_pct']:.1f}%.")
    return out


def headline(ref, P, O, play, S, kind):
    if not play or not P:
        return None, None
    line = play.get("line")
    ml = play.get("model_line")
    slot = int(play.get("slot") or 0)
    pick = lambda opts: opts[(slot + _seed(ref, 1)) % len(opts)] if slot == 0 else opts[slot % len(opts)]
    pk = f"{P['short']} {_ln(line)}" if kind == "spread" and line is not None else f"{P['short']} ({_odds(play.get('price'))})"
    note = (S.get("notes") or [None])[0]
    gap = (float(line) - float(ml)) if (kind == "spread" and line is not None and ml is not None) else None
    ven = S.get("venue") or ""
    if play.get("pass") and line is not None:
        h = _v(ref, 1, f"{O['short']} vs {P['short']}: why the model passes at {_ln(-float(line) if float(line) > 0 else float(line))}",
               f"No edge in {P['short']} vs {O['short']} at this number", f"{P['short']} {_ln(line)}: close, but not a play")
        dek = (f"The raw numbers lean {P['short']}, but the calibrated cover chance is {round(100 * play['prob'])}%, under break-even. "
               "Here's the full picture on both teams.")
        return h, dek
    nick = P.get("nick") or P["short"]
    on = O.get("nick") or O["short"]
    if play.get("lean"):
        # a lean carries no stake: no "we're backing" / "why we're taking" headlines
        sep = "vs" if S.get("neutral") else "at"
        a_, h_ = (O["short"], P["short"]) if play.get("side") == "home" else (P["short"], O["short"])
        h = _v(ref, 1, f"{a_} {sep} {h_}: the model leans {P['short']}",
               f"{pk}: the model's lean, not a play",
               f"{a_} {sep} {h_}: where the model leans, and why it isn't a play")
        if kind == "spread" and ml is not None and line is not None:
            dek = (f"The model makes it {_ln(float(ml))} for {P['short']}; the market says {_ln(float(line))}. "
                   "A lean, not a posted play: here's the data on both sides.")
        else:
            dek = "The model leans this way, but it isn't a posted play: here's what it sees and the case for the other side."
        return h, dek
    if kind != "spread":
        h = pick([f"{pk}: the price is the story", f"Why we're backing {P['short']} at {_odds(play.get('price'))}",
                  f"{P['short']} to win, and why the market's number is off", f"The {nick} at {_odds(play.get('price'))}: the case",
                  f"{P['short']} vs {O['short']}: a moneyline the model likes"])
    elif float(line) >= 15:
        L = f"{abs(float(line)):g}"
        h = pick([f"{pk}: the margin is the bet", f"{O['short']} wins. By {L}? That's the question.",
                  f"Why {L} points is too many in {O['short']} vs {P['short']}",
                  f"{O['short']} by {L}? The model says {abs(float(ml)):g}." if ml is not None else f"{O['short']} by {L}? We doubt it.",
                  f"Getting {L} with the {nick}: the numbers behind it",
                  f"The {nick} and {L} points" + (f" at {ven}" if ven else "") + ": why we're taking them",
                  f"{pk}: {gap:g} points of cushion" if gap else f"{pk}: the cushion case"])
    elif float(line) >= 4:
        L = f"{abs(float(line)):g}"
        h = pick([f"{pk} and {gap:g} points of cushion" if gap else f"The case for {pk}",
                  f"Why {P['short']} keeps it closer than {L}", f"{pk}: taking the points against {O['short']}",
                  f"The {on} are favored by {L}. The model says {abs(float(ml)):g}." if ml is not None and float(ml) > 0 else f"The {on} by {L}? Too many.",
                  f"{P['short']} at {O['short']}: why the points matter" if not S.get("neutral") else f"{P['short']} vs {O['short']}: why the points matter",
                  f"The {nick} getting {L}: the full case"])
    elif float(line) > 0:
        h = pick([f"Wrong favorite? Why we're on {pk}", f"{pk}: the model has this one flipped",
                  f"The market favors {O['short']}. The model doesn't.", f"The {nick} getting points they shouldn't need",
                  f"{pk}: a pick'em the market got backwards"])
    else:
        L = f"{abs(float(line)):g}"
        h = pick([f"Laying {L} with {P['short']}: the case", f"{pk}: the short number we like",
                  f"Why {P['short']} should win this by more than {L}", f"The {nick} minus {L}: why the number's too short"])
    if note:
        h = f"{note}: {h[0].lower() + h[1:] if h[:1].isupper() and not h.startswith(P['short']) and not h.startswith(O['short']) else h}"
    if kind == "spread" and ml is not None and line is not None:
        dek = _v(ref, 2, f"The model makes it {_ln(float(ml))} for {P['short']}; the market says {_ln(float(line))}. Here's the data on both sides.",
                 f"Our number is {_ln(float(ml))}, the market's is {_ln(float(line))}. What both teams have done, what each side's case is, and why we picked this one.",
                 f"A {abs(gap):g}-point disagreement with the market, and everything behind it.")
    else:
        dek = "What the model sees, where the market disagrees, and the honest case for the other side."
    return h, dek


def build(sport, ref, play, g, snap, rel, db_factory):
    """Assemble the writeup payload. `play` is the posted play (dict) or None,
    `g` the model's game read, `snap` the odds snapshot (dict) or None, `rel`
    clv_board.reliability() output."""
    del _WARN[:]
    S = parse_summary(summary(sport, ref))
    season = S.get("season")
    tv = torvik() if sport == "ncaab" else None
    teams = {}
    for ha in ("away", "home"):
        t = dict(S["teams"].get(ha) or {})
        if not t:
            continue
        t["stats"] = S["stats"].get(ha) or {}
        t["leaders"] = S["leaders"].get(ha) or []
        t["injuries"] = S["injuries"].get(ha) or []
        t["sched"] = _safe(schedule, sport, t["id"], ref) or {}
        t["core"] = _safe(core_stats, sport, t["id"], season) or {}
        t["torvik"] = tv_lookup(tv, t) if tv else None
        t["tv_n"] = (tv or {}).get("n")
        a = _safe(team_ats, db_factory, sport, t["sched"])
        t["ats"] = a
        t["pl"] = sport not in COLLEGE
        t["ats_text"] = _ats_text(a, t["short"], vb(t, "is", "are"))
        t["ui"] = team_color(t)
        t["an"] = analytics(t) if sport in BASKETBALL else {}
        rec = _safe(last_game, sport, t, ref)
        t["recap_text"] = _safe(_recap_text, sport, t, rec, ref) if rec else ""
        teams[ha] = t
    if len(teams) < 2:
        raise ValueError("game not found")
    A, H = teams["away"], teams["home"]

    # ---- the play
    side = (play or {}).get("side")
    if side not in ("home", "away"):
        side = None
    kind = (play or {}).get("kind") or "spread"
    P = teams.get(side) if side else None
    O = teams.get("home" if side == "away" else "away") if side else None
    g = g or {}
    odds = g.get("odds") or {}
    sph = odds.get("spread_home")
    if sph is None:
        sph = S["market"].get("spread_home")
    total_mkt = odds.get("total") if odds.get("total") is not None else S["market"].get("total")
    exp_home = g.get("exp_margin")
    ph = g.get("prob_home")

    venue = S.get("venue") or ""
    where = (f"on a neutral floor at {venue}" if S["neutral"] and sport in BASKETBALL else
             f"at {venue}, a neutral site" if S["neutral"] else
             f"at {venue}, {H['short']}'s home {'floor' if sport in BASKETBALL else 'ice' if sport == 'nhl' else 'field'}") if venue else (
        "on a neutral site" if S["neutral"] else f"at {H['short']}")
    if S.get("city") and venue:
        where += f" in {S['city']}"

    sections = []

    # ---- lead: the bottom line
    lead = []
    if play and P and play.get("pass") and kind == "spread" and play.get("line") is not None:
        line, ml = float(play["line"]), float(play["model_line"])
        fav = P if line < 0 else O
        role = "favorites" if line < 0 else "underdogs"
        lead.append(f"{fav['short']} {vb(fav, 'is', 'are')} {_an(f'{abs(line):g}')} {abs(line):g}-point favorite {where}.")
        lead.append(f"On raw numbers the model has {P['short']} {'by ' + format(abs(ml), 'g') if ml < 0 else 'losing by only ' + format(abs(ml), 'g')}, "
                    f"{line - ml:g} points better than the line. But after calibrating for how {role} in spots like this have actually covered, "
                    f"it gives {P['short']} {_ln(line)} a {round(100 * play['prob'])}% chance to cover, short of the 52.4% break-even. "
                    f"No edge at this number: the model passes.")
    elif play and P and kind == "spread" and play.get("line") is not None:
        line = float(play["line"])
        ml = play.get("model_line")
        ml = float(ml) if ml is not None else None
        gap = (line - ml) if ml is not None else None
        if line > 0:
            tvo, tvp = O.get("torvik"), P.get("torvik")
            p_eff_better = bool(tvo and tvp and tvp["net"] > tvo["net"])
            ctx = [f"No. {O['rank']}"] if O.get("rank") else []
            if O.get("record"):
                ctx.append(O["record"])
            ctx_t = f" ({', '.join(ctx)})" if ctx else ""
            pts = f"{abs(line):g}"
            fav = f"{O['short']}{ctx_t} {vb(O, 'is', 'are')} {_an(pts)} {pts}-point favorite {where}"
            flips = ml is not None and ml < -0.25          # the model has our side winning
            close = ml is not None and abs(ml) <= 0.25     # the model calls it a coin flip
            cushion = (f"so {P['short']} {_ln(line)} gets {gap:g} points of cushion over our number."
                       if gap is not None and gap > 0 else "")
            if line >= 10:
                # a big spread is about the margin, never about who's better
                lead.append(f"{fav}. " + ("Nobody is asking who wins this one; the only question is the margin."
                                          if line >= 15 else f"{O['short']} should win; the question is by how much."))
                if ml is not None and ml > 0.25 and cushion:
                    lead.append(f"Our model makes it {O['short']} by about {abs(ml):g}, {cushion}")
            elif line < 4 and (flips or close):
                # the one place "on paper" fits: a small spread where the model
                # thinks the market has the wrong side favored
                lead.append(f"On paper, {O['short']} {vb(O, 'is', 'are')} the better team{ctx_t}, and the market makes "
                            f"{O['short']} {_an(pts)} {pts}-point favorite {where}.")
                if flips:
                    lead.append(f"Our model has it the other way: {P['short']} by {abs(ml):g}. Getting {_ln(line)} on a team we make "
                                f"the favorite is {gap:g} points of value.")
                else:
                    lead.append(f"Our model calls it a coin flip, so {P['short']} {_ln(line)} is {gap:g} points of value.")
            else:
                why_fav = ", mostly on home court" if (p_eff_better and not S["neutral"] and side == "away") else ""
                lead.append(f"{fav}{why_fav}"
                            + (f", though by adjusted efficiency {P['short']} {vb(P, 'is', 'are')} the better team "
                               f"(No. {tvp['net_rank']} to No. {tvo['net_rank']})" if p_eff_better else "") + ".")
                if ml is not None and ml > 0.25 and cushion:
                    lead.append(f"Our model agrees {O['short']} should win, but by about {abs(ml):g} rather than {pts}, {cushion}")
                elif flips:
                    lead.append(f"Our model has it the other way: {P['short']} by {abs(ml):g}. Getting {_ln(line)} on a team we make "
                                f"the favorite is {gap:g} points of value.")
                elif close:
                    lead.append(f"Our model calls it a coin flip, so {P['short']} {_ln(line)} is {gap:g} points of value.")
        elif line < 0:
            lead.append(f"The market asks {P['short']} to win by more than {abs(line):g} {where}.")
            if ml is not None and gap is not None and gap > 0:
                lead.append(f"Our model makes {P['short']} {_an(f'{abs(ml):g}')} {abs(ml):g}-point favorite, so laying {abs(line):g} "
                            f"leaves {gap:g} points of value on our side of the number.")
        else:
            lead.append(f"The market calls this a pick'em {where}; our model makes {P['short']} the better side"
                        + (f" by {abs(ml):g}" if ml else "") + ".")
        if play.get("prob") is not None:
            lead.append(f"The model gives {P['short']} {_ln(line)} a {round(100 * play['prob'])}% chance to cover, "
                        f"where {_odds(play.get('price'))} needs {round(100 * _imp(play.get('price') or -110), 1)}% to break even.")
    elif play and P:
        pr = play.get("prob")
        price = play.get("price")
        if pr is not None and price is not None:
            lead.append(f"The model makes {P['short']} {round(100 * pr)}% to win {where}. At {_odds(price)} the market implies "
                        f"{round(100 * _imp(price), 1)}%, and the model's fair price is {_odds(_fair(pr))}.")
    elif ph is not None:
        fav = H if ph >= 0.5 else A
        lead.append(f"The model makes {fav['short']} {round(100 * max(ph, 1 - ph))}% to win {where}.")
    if play and play.get("pass"):
        pass
    elif play and play.get("lean"):
        lead.append(f"The model's lean: {play.get('pick')}. It isn't a posted play, so it carries no stake and doesn't count "
                    "in the record" + ("; the gap is big enough that missing news is the likelier explanation, so treat it with caution"
                                        if play.get("suspect") else "") + ".")
    elif play:
        st = play.get("stake_u") or 1
        bt = (_ln(play.get("buy_line")) + " (−110)") if kind == "spread" and play.get("buy_line") is not None else (
            _odds(play.get("buy_price")) if play.get("buy_price") is not None else None)
        lead.append(f"The play: {play.get('pick')} ({_odds(play.get('price'))}), {st:g}u" +
                    (f", playable to {bt}" if bt else "") + ".")
    if not lead:
        lead.append("No play is posted on this game, so this is the data without a pick.")
    sections.append({"id": "bottom", "title": "The bottom line", "paras": [" ".join(lead)]})

    # ---- where we disagree with the market
    mk = []
    if sph is not None:
        mfav = H if sph < 0 else A
        mk.append(f"The market: {mfav['short']} {_ln(-abs(sph))}" + (f", total {total_mkt:g}" if total_mkt else "") + ".")
    if snap and snap.get("open_spread") is not None and snap.get("last_spread") is not None:
        o_, l_ = float(snap["open_spread"]), float(snap["last_spread"])
        if P:
            po = o_ if side == "home" else -o_
            pl_ = l_ if side == "home" else -l_
            if abs(pl_ - po) < 0.25:
                mk.append(f"The line opened at {P['short']} {_ln(po)} and hasn't moved meaningfully.")
            elif pl_ > po:
                mk.append(f"It opened {P['short']} {_ln(po)} and has moved to {_ln(pl_)}: more points on our side, "
                          f"meaning the market has drifted toward {O['short']}.")
            else:
                mk.append(f"It opened {P['short']} {_ln(po)} and has moved to {_ln(pl_)}, toward {P['short']}. "
                          f"The market has come our way since the open, the kind of move that usually means sharp money agrees.")
        else:
            mk.append(f"Opened {H['short']} {_ln(o_)}, now {_ln(l_)}.")
    if play and kind == "spread" and play.get("model_line") is not None and P:
        mk.append(f"Our number: {P['short']} {_ln(play['model_line'])}. Posted: {_ln(play.get('line'))}. "
                  f"That {abs(float(play['line']) - float(play['model_line'])):g}-point gap is the whole case: if the model's line is closer to the truth than the market's, "
                  f"{P['short']} {vb(P, 'covers', 'cover')} more often than the price assumes.")
    locked_line = bool(play and kind == "spread" and play.get("model_line") is not None)
    if exp_home is not None and not locked_line:
        fav = H if exp_home >= 0 else A
        s = f"The model's projected final margin is {fav['short']} by {abs(exp_home):.1f}"
        if g.get("avg_total"):
            s += f", with a projected total of about {g['avg_total']:.0f}" + (f" against the market's {total_mkt:g}" if total_mkt else "")
        mk.append(s + ".")
    elif g.get("avg_total"):
        mk.append(f"The model projects a total of about {g['avg_total']:.0f}" + (f" against the market's {total_mkt:g}" if total_mkt else "") + ".")
    if ph is not None:
        fav = H if ph >= 0.5 else A
        mk.append(f"Straight up, the model gives {fav['short']} a {round(100 * max(ph, 1 - ph))}% chance to win.")
    if S.get("bpi_home") is not None:
        bh = S["bpi_home"]
        bf = H if bh >= 50 else A
        mk.append(f"ESPN's BPI, a second opinion we don't use, makes {bf['short']} {max(bh, 100 - bh):.1f}% to win.")
    hr, ar = g.get("home_rating"), g.get("away_rating")
    if hr is not None and ar is not None:
        mk.append(f"Before game-specific adjustments, the model's power ratings have {H['short']} at {hr:.1f} and {A['short']} at {ar:.1f}, "
                  f"a {abs(hr - ar):.1f}-point gap.")
    adj = []
    hcp = g.get("home_edge_pts")
    if S["neutral"] and (hcp is None or abs(hcp) < 0.05):
        adj.append("no home-court edge (neutral site)")
    elif S["neutral"] and hcp:
        adj.append(f"{abs(hcp):.1f} points of home edge for {H['short']}, the listed home team at a neutral site")
    elif hcp is not None and sport != "nhl":
        adj.append(f"{abs(g['home_edge_pts']):.1f} points of home edge for {H['short']}")
    rest = g.get("rest") or {}
    if rest.get("home_days") is not None and rest.get("away_days") is not None:
        adj.append(f"rest: {H['short']} {rest['home_days']} days, {A['short']} {rest['away_days']}")
    inj = g.get("injuries") or {}
    try:                                     # net_pts is in rating points; say it in game points
        import injuries as _inj_u
        _ip = abs(float(inj.get("net_pts") or 0)) * _inj_u._MARGIN_PER_ELO.get(sport, 0.04)
    except Exception:
        _ip = 0.0
    if _ip >= 0.5:
        adj.append(f"injuries and lineup changes move the line {_ip:.1f} points toward {H['short'] if inj['net_pts'] > 0 else A['short']}")
    if adj:
        mk.append("Adjustments applied: " + "; ".join(adj) + ".")
    # three short paragraphs: the market, our number, the other opinions + adjustments
    cut1 = next((i for i, x in enumerate(mk) if x.startswith("Our number") or x.startswith("The model")), len(mk))
    cut2 = next((i for i, x in enumerate(mk) if x.startswith("Straight up") or x.startswith("ESPN's BPI")), len(mk))
    paras_mk = [" ".join(mk[:cut1]), " ".join(mk[cut1:cut2]), " ".join(mk[cut2:])]
    sections.append({"id": "market", "title": "Where we disagree with the market", "paras": [x for x in paras_mk if x]})

    # ---- matchup table + edges
    rows, edges_p, edges_o = [], [], []
    if sport in BASKETBALL:
        for label, sk, ck, hib in _BB_ROWS:
            av, ar_ = _stat_val(A, sk, ck)
            hv, hr_ = _stat_val(H, sk, ck)
            if av is None and hv is None:
                continue
            better = None
            an, hn = _num(av), _num(hv)
            if an is not None and hn is not None and an != hn:
                better = "away" if (an > hn) == hib else "home"
            rows.append({"label": label, "away": av, "away_rank": ar_, "home": hv, "home_rank": hr_, "better": better})
            if ar_ and hr_ and P:
                pr_, or_ = (ar_, hr_) if side == "away" else (hr_, ar_)
                # ESPN ranks run best-first for every stat (fewest turnovers = 1st),
                # so a lower rank is always the better number; only real gaps count
                diff = or_ - pr_
                if abs(diff) >= 30 and min(pr_, or_) <= 100:
                    (edges_p if diff > 0 else edges_o).append((abs(diff), label, pr_, or_))
        for label, key, hib in (("Possessions per game", "poss", None), ("Points per possession", "ppp", True),
                                ("2-point %", "two", True)):
            av_, hv_ = A["an"].get(key), H["an"].get(key)
            if av_ and hv_:
                better = None if hib is None else ("away" if _num(av_[0]) > _num(hv_[0]) else "home")
                rows.append({"label": label, "away": av_[0], "away_rank": av_[1], "home": hv_[0], "home_rank": hv_[1],
                             "better": better, "neutral": hib is None})
        if A.get("torvik") and H.get("torvik"):
            rows.append({"label": "Adj. efficiency (Torvik)", "away": f"{A['torvik']['net']:+.1f}", "away_rank": A["torvik"]["net_rank"],
                         "home": f"{H['torvik']['net']:+.1f}", "home_rank": H["torvik"]["net_rank"],
                         "better": "away" if A["torvik"]["net"] > H["torvik"]["net"] else "home"})
    else:
        keys = [k for k in (A.get("stats") or {}) if k in (H.get("stats") or {}) and k != "streak"]
        for k in keys[:10]:
            rows.append({"label": A["stats"][k]["label"], "away": A["stats"][k]["v"], "home": H["stats"][k]["v"]})
    mp = []
    if P and (edges_p or edges_o):
        edges_p.sort(reverse=True)
        edges_o.sort(reverse=True)
        if edges_p:
            mp.append(f"Where {P['short']} {vb(P, 'has', 'have')} the edge: " + _list([f"{lab.lower()} ({_ord(a)} vs {_ord(b)})" for _, lab, a, b in edges_p[:3]]) + ".")
        if edges_o:
            mp.append(f"Where {O['short']} {vb(O, 'has', 'have')} the edge: " + _list([f"{lab.lower()} ({_ord(b)} vs {_ord(a)})" for _, lab, a, b in edges_o[:3]]) + ".")
        # the turnover battle, the swing stat in most basketball games
        stl_o = (O.get("core") or {}).get("avgSteals")
        to_p = (P.get("core") or {}).get("avgTurnovers") or {}
        if stl_o and stl_o.get("rank") and stl_o["rank"] <= 60:
            mp.append(f"Watch the turnover battle: {O['short']} {vb(O, 'averages', 'average')} {stl_o['v']} steals ({_ord(stl_o['rank'])}), "
                      f"and {P['short']} {vb(P, 'gives', 'give')} it away {((P.get('stats') or {}).get('avgTotalTurnovers') or {}).get('v') or to_p.get('v') or '—'} times a game.")
    style = _style_para(A, H, g, total_mkt) if sport in BASKETBALL else ""
    sections.append({"id": "matchup", "title": _v(ref, 4, "Tale of the tape", "How they match up", "The matchup, stat by stat"),
                     "paras": [x for x in (" ".join(mp), style) if x], "tape": rows,
                     "teams": [A["short"], H["short"]], "colors": [A["ui"], H["ui"]]})

    # ---- team previews (away, then home): season, last game, leaders, form
    for T, O_ in ((A, H), (H, A)):
        paras = _team_para(sport, T, O_["short"], ref)
        rc = T.get("recap_text")
        if rc:
            paras.insert(1, rc)
        sch_ = T.get("sched") or {}
        spl = sch_.get("splits") or {}
        chips = []
        for k_, lab_ in (("home", "Home"), ("away", "Road"), ("neutral", "Neutral")):
            w_, l_ = spl.get(k_, [0, 0])
            if w_ + l_:
                chips.append({"k": lab_, "v": f"{w_}-{l_}"})
        d5 = list(reversed(sch_.get("done") or []))[:5]
        if d5:
            chips.append({"k": "Last 5", "v": f"{sum(1 for r in d5 if r['won'])}-{sum(1 for r in d5 if not r['won'])}"})
        at_ = T.get("ats") or {}
        if at_ and (at_.get("w", 0) + at_.get("l", 0)) >= 3:
            chips.append({"k": "ATS", "v": f"{at_['w']}-{at_['l']}" + (f"-{at_['p']}" if at_.get("p") else "")})
        inj_ = [{"p": i.get("player"), "s": i.get("status") or "listed", "d": i.get("detail") or ""} for i in (T.get("injuries") or [])[:8] if i.get("player")]
        sections.append({"id": "team-" + T["id"], "title": _v(ref, 5 + len(T["id"]), f"{T['name']} preview", f"Scouting {T['name']}", f"{T['name']}: where they stand"),
                         "paras": paras, "logo": T.get("logo"), "color": T["ui"], "chips": chips, "inj": inj_, "inj_team": T["short"],
                         "form": [{"r": "W" if r["won"] else "L", "s": f"{r['us']}-{r['them']}",
                                   "o": ("vs " if r["site"] == "home" else "@ " if r["site"] == "away" else "N ") + r["opp_short"]}
                                  for r in list(reversed((T.get("sched") or {}).get("done") or []))[:5]]})

    # ---- trends computed from the results
    tr = [{"team": T["short"], "color": T["ui"], "t": x} for T in (A, H) for x in trends(T, total_mkt, ref)]
    if tr:
        sections.append({"id": "trends", "title": _v(ref, 6, "By the numbers", "Trends worth knowing", "Streaks and splits"),
                         "trends": tr})

    # ---- the other side, honestly
    if P and O:
        case = []
        if O.get("rank") and not P.get("rank"):
            case.append(f"{O['short']} {vb(O, 'is', 'are')} ranked No. {O['rank']} and {P['short']} {vb(P, 'is not', 'are not')}.")
        tvo, tvp = O.get("torvik"), P.get("torvik")
        if tvo and tvp and tvo["net"] > tvp["net"]:
            case.append(f"Torvik's efficiency gap is {tvo['net'] - tvp['net']:.1f} points per 100 possessions in {O['short']}'s favor "
                        f"(No. {tvo['net_rank']} vs No. {tvp['net_rank']}), which is worth roughly "
                        f"{(tvo['net'] - tvp['net']) * 0.68:.0f} points over a typical 68-possession game. That's the strongest number for the other side.")
        do, dp_ = (O.get("sched") or {}).get("done") or [], (P.get("sched") or {}).get("done") or []
        pk_, pn_ = _streak(dp_)
        if pk_ == "L" and pn_ >= 2:
            case.append(f"{P['short']} {vb(P, 'has', 'have')} lost {_w(pn_)} straight, most recently {_game_phrase(dp_[-1])}.")
        ok_, on_ = _streak(do)
        if ok_ == "W" and on_ >= 3:
            case.append(f"{O['short']} {vb(O, 'has', 'have')} won {_w(on_)} in a row.")
        if S.get("bpi_home") is not None:
            ob = S["bpi_home"] if side == "away" else 100 - S["bpi_home"]
            if ob >= 70:
                case.append(f"ESPN's BPI gives {O['short']} {_an(f'{ob:.1f}')} {ob:.1f}% chance to win.")
        if snap and snap.get("open_spread") is not None and snap.get("last_spread") is not None and kind == "spread":
            po = float(snap["open_spread"]) if side == "home" else -float(snap["open_spread"])
            pl_ = float(snap["last_spread"]) if side == "home" else -float(snap["last_spread"])
            if pl_ > po + 0.25:
                case.append(f"The market has moved toward {O['short']} since it opened ({P['short']} {_ln(po)} to {_ln(pl_)}).")
        if P.get("ats") and O.get("ats"):
            pa, oa = P["ats"], O["ats"]
            if oa["w"] > oa["l"] and pa["w"] < pa["l"] and oa["w"] + oa["l"] >= 5 and pa["w"] + pa["l"] >= 5:
                case.append(f"Against the number, {O['short']} {vb(O, 'is', 'are')} {oa['w']}-{oa['l']} and {P['short']} {vb(P, 'is', 'are')} {pa['w']}-{pa['l']}.")
        why = []
        if play and kind == "spread" and play.get("model_line") is not None:
            gap = float(play["line"]) - float(play["model_line"])
            why.append(f"The price. Even granting all of that, the model's line is {gap:g} points away from the market's.")
            band = _band_for(abs(gap))
            b = ((rel or {}).get("spread") or {}).get(sport, {}).get(band) if band else None
            if b and b.get("n"):
                txt = (f"across every {SPORT_NAME.get(sport, sport)} game the model has graded with a {band.replace('-', ' to ')}-point gap "
                       f"to the opening line, its side has covered {b['cover_pct']}% of {b['n']} (52.4% breaks even)")
                if b["cover_pct"] >= 52.4:
                    why.append(txt[0].upper() + txt[1:] + ".")
                else:
                    case.append("One more for the other side: " + txt + ".")
            role = None
            ln = float(play["line"])
            role = "fav" if ln < 0 else ("dog 15+" if ln >= 15 else ("dog 7-15" if ln >= 7 else "dog <7"))
            rr = ((rel or {}).get("spread_roles") or {}).get(sport, {}).get(role)
            if rr and rr.get("n"):
                lab = {"fav": "favorites", "dog <7": "underdogs of under 7", "dog 7-15": "7-to-15-point underdogs", "dog 15+": "15-plus-point underdogs"}[role]
                txt = f"model spread picks on {lab} have covered {rr['cover_pct']}% of {rr['n']}"
                if rr["cover_pct"] >= 52.4:
                    why.append(txt[0].upper() + txt[1:] + ".")
                else:
                    case.append("And " + txt + ".")
        if play and kind != "spread" and play.get("edge_pct") is not None:
            why.append(f"The price: the model's {round(100 * play['prob'])}% against the market's {round(100 * _imp(play['price']), 1)}% is a "
                       f"{play['edge_pct']:.1f}-point edge.")
        if P.get("ats") and P["ats"]["w"] > P["ats"]["l"] and P["ats"]["w"] + P["ats"]["l"] >= 5:
            why.append(f"{P['short']} {vb(P, 'is', 'are')} {P['ats']['w']}-{P['ats']['l']} against the opening spread this season.")
        rest = g.get("rest") or {}
        pd_, od_ = rest.get(f"{side}_days"), rest.get(f"{'home' if side == 'away' else 'away'}_days")
        if pd_ is not None and od_ is not None and pd_ > od_:
            why.append(f"{P['short']} {vb(P, 'is', 'are')} the fresher team ({pd_} days of rest to {od_}).")
        paras = []
        if case:
            paras.append(" ".join(case))
        if why:
            if (play or {}).get("pass"):
                why = []
            if why:
              paras.append((f"Why the model still leans {P['short']}: " if (play or {}).get("lean") else
                          _v(ref, 8, f"Why we're still on {P['short']}: ", "Our answer: ", f"Why {P['short']} anyway: ")) + " ".join(why))
        if paras:
            sections.append({"id": "other-side", "title": f"The case for {O['short']}" if (play or {}).get("lean") else _v(ref, 7, f"The case for {O['short']}, and why we're not on it",
                                                              f"What {O['short']} backers will tell you", f"The other side: {O['short']}"),
                             "paras": paras})

    # ---- angles + risks
    angles = []
    for T in (A, H):
        if T.get("ats_text"):
            angles.append(T["ats_text"])
    if S.get("series"):
        angles.append("Season series: " + "; ".join(S["series"]) + ".")
    if g.get("avg_total") and total_mkt:
        lean = "over" if g["avg_total"] > total_mkt else "under"
        angles.append(f"Total: the model projects {g['avg_total']:.0f} against {total_mkt:g}, a lean to the {lean} "
                      f"(not a posted play; totals aren't graded).")
    risks = []
    if play:
        if play.get("buy_line") is not None and kind == "spread":
            risks.append(f"Playable to {_ln(play['buy_line'])} at −110. Past that number the model's edge is gone: pass.")
        elif play.get("buy_price") is not None:
            risks.append(f"Playable to {_odds(play['buy_price'])}. Past that price the model's edge is gone: pass.")
        if play.get("caution"):
            risks.append(f"Posted at half stake: {play['caution']}")
    risks.append("The model sees the injury report as of its last data sync. A lineup change after that isn't in these numbers, "
                 "so check availability before you bet.")
    if angles:
        sections.append({"id": "angles", "title": "Betting angles", "bullets": angles})
    sections.append({"id": "risks", "title": "What could change this", "bullets": risks})

    if play and play.get("pass"):
        sections.append({"id": "verdict", "title": "The model passes",
                         "paras": [f"No play on this game at {_ln(play.get('line'))}. The raw projection leans {P['short'] if P else 'one way'}, "
                                   "but the calibrated cover chance doesn't clear the 52.4% break-even. If the line moves far enough, "
                                   "that can change, and a posted play would show up on Today's Plays with its own number."]})
    elif play and play.get("lean"):
        sections.append({"id": "verdict", "title": "The model's lean",
                         "paras": [f"{play.get('pick')}" + (f" ({_odds(play.get('price'))})" if play.get("kind") != "spread" else "") +
                                   ". A lean, not a posted play: plays are posted only when the edge clears the bar at a real price "
                                   "before the game, and only posted plays are staked and graded in the record."]})
    elif play:
        sections.append({"id": "verdict", "title": "Line Logic's pick",
                         "paras": [f"{play.get('pick')} ({_odds(play.get('price'))}) · {play.get('stake_u') or 1:g}u. "
                                   f"Posted before the game and graded at this number, win or lose."]})

    head = {"away": {k: A.get(k) for k in ("name", "short", "abbr", "rank", "record", "logo", "ui")},
            "home": {k: H.get(k) for k in ("name", "short", "abbr", "rank", "record", "logo", "ui")},
            "venue": venue, "city": S.get("city"), "neutral": S["neutral"], "start": S.get("date"),
            "start_ct": _ct(S.get("date")), "tv": S.get("tv") or [], "sport": sport,
            "venue_img": S.get("venue_img"), "notes": S.get("notes") or []}
    hl, dek = headline(ref, P, O, play, S, kind)
    if not hl:
        # no play, no lean: still give the preview a real headline (NHL games with
        # no edge either way had a bare hero with no title)
        try:
            ph = float(g.get("prob_home")) if g and g.get("prob_home") is not None else None
        except Exception:
            ph = None
        a_, h_ = A.get("short") or A.get("name"), H.get("short") or H.get("name")
        sep = "vs" if S.get("neutral") else "at"
        if ph is not None and a_ and h_:
            fav, fp = (h_, ph) if ph >= 0.5 else (a_, 1 - ph)
            hl = _v(ref, 1, f"{a_} {sep} {h_}: the model makes {fav} {round(100 * fp)}%",
                    f"{a_} {sep} {h_} preview: {fav} {round(100 * fp)}% to win",
                    f"{a_} {sep} {h_}: what the model sees")
            dek = ("No play on this one: the market already prices about what the model sees. "
                   "Here's what both teams have done and where the numbers lean.")
        elif a_ and h_:
            hl, dek = f"{a_} {sep} {h_}: the preview", "What both teams have done, and what the model sees."
    head["headline"], head["dek"] = hl, dek
    if S.get("news"):
        sections.append({"id": "news", "title": "Around the game", "links": S["news"]})
    keys, ruler = [], None
    if play and P:
        if kind == "spread" and play.get("line") is not None and play.get("model_line") is not None:
            gp = float(play["line"]) - float(play["model_line"])
            keys.append({"k": "Raw gap" if play.get("pass") else "Cushion", "v": f"{gp:+g} pts",
                         "s": ("market line" if play.get("lean") else "posted line") + " vs our raw line"})
            if play.get("prob"):
                keys.append({"k": "Cover chance", "v": f"{round(100 * play['prob'])}%", "s": "52.4% breaks even at \u2212110"})
            keys.append({"k": "Model line", "v": f"{_ln(play['model_line'])}", "s": P["short"]})
            now = None
            if snap and snap.get("last_spread") is not None:
                now = float(snap["last_spread"]) if side == "home" else -float(snap["last_spread"])
            ruler = {"model": float(play["model_line"]), "posted": float(play["line"]),
                     "buy": float(play["buy_line"]) if play.get("buy_line") is not None else None, "now": now,
                     "team": P["short"], "color": P["ui"], "lean": bool(play.get("lean"))}
        elif play.get("prob") and play.get("price"):
            keys.append({"k": "Win chance", "v": f"{round(100 * play['prob'])}%", "s": f"market implies {round(100 * _imp(play['price']), 1)}%"})
            keys.append({"k": "Fair price", "v": _odds(_fair(play["prob"])), "s": f"posted {_odds(play['price'])}"})
        if g.get("avg_total") and total_mkt:
            keys.append({"k": "Projected total", "v": f"{g['avg_total']:.0f}", "s": f"market {total_mkt:g}"})
        elif P.get("torvik") and O.get("torvik"):
            keys.append({"k": "Torvik rank", "v": f"#{P['torvik']['net_rank']} vs #{O['torvik']['net_rank']}", "s": f"{P['short']} vs {O['short']}"})
    teaser = sections[0]["paras"][0] if sections and sections[0].get("paras") else ""
    pbox = _pick_box(play) if play else None
    if pbox and P:
        pbox["team"] = P["short"]
        # how the raw margin becomes the probability the play is priced on
        if kind == "spread" and play.get("prob_raw") is not None and play.get("prob") is not None and play.get("model_line") is not None:
            raw, cal = float(play["prob_raw"]), float(play["prob"])
            ln_ = float(play["line"])
            fav_by = -float(play["model_line"])
            mtxt = (f"{P['short']} by {abs(fav_by):.1f}" if fav_by > 0 else
                    f"{O['short']} by {abs(fav_by):.1f}" if fav_by < 0 else "a dead-even game")
            pbox["calib"] = {"raw": round(raw, 3), "cal": round(cal, 3),
                             "text": (f"The model's raw margin is {mtxt}. Taken at face value, that makes {P['short']} {_ln(ln_)} "
                                      f"about {round(100 * raw)}% to cover. Raw margins like this have been too confident: the model's past "
                                      f"spread picks covered less often than their raw numbers said, by an amount that grows with the size "
                                      f"of the disagreement. So every raw probability is mapped to how often picks like it actually covered "
                                      f"before anything is posted. Here that gives {round(100 * cal)}%"
                                      + (", under the 52.4% a −110 bet needs, so there's no play." if cal <= 0.524 else
                                         f", {round(100 * cal - 52.4, 1)} points over the 52.4% break-even.")
                                      + " The calibration table is public on the Track Record page.")}
        # confidence: the calibrated edge over break-even, in fifths
        try:
            if kind == "spread" and play.get("prob") is not None:
                e_ = 100 * float(play["prob"]) - 52.4
            else:
                e_ = float(play.get("edge_pct") or 0)
            # same tiers as the edge label on every pick card (slim < 2, solid < 5,
            # strong < 10, outlier beyond), shown as five steps
            sc = 0 if e_ <= 0 else 1 if e_ < 2 else 2 if e_ < 3.5 else 3 if e_ < 5 else 4 if e_ < 10 else 5
            lab = ("No edge" if sc == 0 else "Slim edge" if sc == 1 else "Solid edge" if sc in (2, 3)
                   else "Strong edge" if sc == 4 else "Outlier: verify the line")
            pbox["conf"] = {"score": sc, "label": lab, "edge": round(e_, 1)}
        except Exception:
            pass
        pbox["price_at"] = play.get("posted_at")
        if pbox.get("playable"):
            pbox["kill"] = (f"Past {_ln(play['buy_line'])} at −110 the edge is gone: pass." if kind == "spread" and play.get("buy_line") is not None
                            else f"Worse than {_odds(play.get('buy_price'))}: the edge is gone, pass.")
    return {"sport": sport, "ref": str(ref), "head": head, "pick": pbox,
            "keys": keys[:4], "ruler": ruler,
            "sections": sections, "teaser": teaser[:320],
            "generated_at": dt.datetime.utcnow().isoformat() + "Z", "pregame": S["state"] == "pre",
            "warnings": list(_WARN),
            "sources": ["ESPN (schedule, team and player stats, odds, BPI)"] +
                       (["Bart Torvik (adjusted efficiency)"] if tv else []) +
                       ["Line Logic model, line history and graded results"]}


def _band_for(gap):
    for lo, hi, lab in ((0, 1, "0-1"), (1, 2, "1-2"), (2, 4, "2-4"), (4, 7, "4-7"), (7, 99, "7+")):
        if lo <= gap < hi:
            return lab
    return None


def _pick_box(p):
    return {"lean": bool(p.get("lean")), "pass": bool(p.get("pass")), "pick": p.get("pick"), "price": _odds(p.get("price")), "stake": p.get("stake_u"),
            "line": p.get("line"), "model_line": p.get("model_line"), "kind": p.get("kind"),
            "prob": p.get("prob"), "edge_pct": p.get("edge_pct"),
            "playable": (_ln(p["buy_line"]) + " (−110)") if p.get("buy_line") is not None and p.get("kind") == "spread"
            else (_odds(p["buy_price"]) if p.get("buy_price") is not None else None),
            "caution": p.get("caution"), "posted_at": p.get("posted_at")}


# --------------------------------------------------------------- store/serve
def _path(sport, ref):
    return os.path.join(_STORE, f"{sport}_{re.sub(r'[^0-9A-Za-z_-]', '', str(ref))}.json")


def load(sport, ref):
    try:
        return json.load(open(_path(sport, ref)))
    except Exception:
        return None


def save(d):
    try:
        os.makedirs(_STORE, exist_ok=True)
        with open(_path(d["sport"], d["ref"]), "w") as f:
            json.dump(d, f)
    except Exception as e:
        print(f"[writeup] save failed: {e}")


def get(sport, ref, ctx, refresh=False, max_age=1200, is_posted=None):
    """Serve a writeup: the stored pregame version once the game has started
    (frozen), otherwise a fresh build at most `max_age` seconds old."""
    if sport not in LEAGUE and sport != "ufc":
        return None
    st = load(sport, ref)
    if st and not refresh:
        started = False
        try:
            started = dt.datetime.utcnow() >= dt.datetime.fromisoformat(str(st["head"]["start"]).replace("Z", "").split("+")[0])
        except Exception:
            pass
        age = time.time() - dt.datetime.fromisoformat(st["generated_at"].rstrip("Z")).replace(tzinfo=dt.timezone.utc).timestamp()
        stale_lean = (not started and is_posted is not None and (not st.get("pick") or st["pick"].get("lean"))
                      and is_posted(sport, ref))
        if ((started and st.get("pregame")) or age < max_age) and not stale_lean:
            st["frozen"] = bool(started and st.get("pregame"))
            return st
    play, g, snap, rel, dbf = ctx(sport, ref)
    if sport == "ufc":
        if not g:
            return st
        import writeups_fight
        d = writeups_fight.build_ufc(ref, play, g, snap, rel)
    else:
        d = build(sport, ref, play, g, snap, rel, dbf)
    if d.get("pregame") or not st or not st.get("pregame"):
        save(d)                      # pregame builds, and post-game rebuilds of post-game builds
    else:
        st["frozen"] = True          # a pregame version exists: it stays the record
        return st
    d["frozen"] = False
    return d


# ------------------------------------------------------------------ render
def _rgba(hexc, a):
    try:
        h = str(hexc).lstrip("#")
        return f"rgba({int(h[0:2], 16)},{int(h[2:4], 16)},{int(h[4:6], 16)},{a})"
    except Exception:
        return f"rgba(201,168,106,{a})"


def _ruler_svg(r):
    """The spread on a number line: our line, the playable-to cutoff, the
    posted number and where the market is now. Right is better for our side."""
    vals = [v for v in (r.get("model"), r.get("buy"), r.get("posted"), r.get("now")) if v is not None]
    lo, hi = min(vals) - 1.5, max(vals) + 1.5
    W, X0, X1 = 640, 24, 616
    x = lambda v: X0 + (v - lo) / (hi - lo) * (X1 - X0)
    col = r.get("color") or "#c9a86a"
    out = [f"<svg class='wu-ruler' viewBox='0 0 {W} 136' role='img' aria-label='Spread number line'>"]
    if r.get("buy") is not None:
        out.append(f"<rect x='{x(r['buy']):.1f}' y='48' width='{X1 - x(r['buy']):.1f}' height='14' rx='3' class='wu-rz-ok'/>")
        out.append(f"<rect x='{X0}' y='48' width='{x(r['buy']) - X0:.1f}' height='14' rx='3' class='wu-rz-no'/>")
    out.append(f"<line x1='{X0}' x2='{X1}' y1='55' y2='55' class='wu-rl'/>")
    marks = []
    if r.get("model") is not None:
        marks.append(("Our line", r["model"], "model"))
    if r.get("buy") is not None and r.get("buy") != r.get("posted"):
        marks.append(("Playable to", r["buy"], "buy"))
    marks.append(("Opened" if r.get("lean") else "Posted", r["posted"], "posted"))
    if r.get("now") is not None and abs(r["now"] - r["posted"]) >= 0.25:
        marks.append(("Now", r["now"], "now"))
    marks.sort(key=lambda m: m[1])
    rows = {26: [], 104: [], 128: []}          # label baselines: above the line, below, further below
    for lab, v, kind in marks:
        xv = x(v)
        if kind == "model":
            out.append(f"<path d='M{xv:.1f},43 l9,12 l-9,12 l-9,-12 z' fill='{col}' stroke='rgba(0,0,0,.4)'/>")
        elif kind == "posted":
            out.append(f"<circle cx='{xv:.1f}' cy='55' r='10' class='wu-rp'/>")
        elif kind == "buy":
            out.append(f"<line x1='{xv:.1f}' x2='{xv:.1f}' y1='40' y2='70' class='wu-rb'/>")
        else:
            out.append(f"<line x1='{xv:.1f}' x2='{xv:.1f}' y1='44' y2='66' class='wu-rn'/>")
        txt = f"{lab} {_ln(v)}"
        wdt = 11.5 * len(txt)
        anchor = "start" if xv < wdt / 2 + 10 else ("end" if xv > W - wdt / 2 - 10 else "middle")
        x0 = xv if anchor == "start" else (xv - wdt if anchor == "end" else xv - wdt / 2)
        pref = (26, 104, 128) if kind in ("model", "posted") else (104, 26, 128)
        ty = next((r_ for r_ in pref if all(x0 + wdt + 12 < a_ or x0 > b_ + 12 for a_, b_ in rows[r_])), 128)
        rows[ty].append((x0, x0 + wdt))
        out.append(f"<text x='{xv:.1f}' y='{ty}' text-anchor='{anchor}' class='wu-rt'><tspan class='wu-rtk'>{_e(lab)}</tspan> {_e(_ln(v))}</text>")
    out.append("</svg>")
    return "".join(out)


def render(d, result=None, embed=False):
    """HTML fragment for the site and the public page (classes wu-*)."""
    hd = d["head"]
    A, H = hd["away"], hd["home"]
    ca, ch = A.get("ui") or "#c9a86a", H.get("ui") or "#c9a86a"
    logo = lambda t: (f"<img class='wu-logo' src='{_e(t['logo'])}' alt='' loading='lazy' onerror=\"this.style.display='none'\">"
                      if t.get("logo") else "")
    nm = lambda t: (f"<span class='wu-rk'>No. {t['rank']}</span>" if t.get("rank") else "") + f"<b>{_e(t['name'])}</b>"
    out = ["<article class='wu'>"]
    bg = (f"background-image:linear-gradient(115deg,{_rgba(ca, .55)} 0%,rgba(12,14,18,.82) 42%,rgba(12,14,18,.82) 58%,{_rgba(ch, .55)} 100%)"
          + (f",url('{_e(hd['venue_img'])}')" if hd.get("venue_img") else ""))
    kicker = " · ".join(x for x in [SPORT_NAME.get(hd.get("sport"), "").upper() if hd.get("sport") else "", (hd.get("notes") or [None])[0] or "Game writeup"] if x)
    out.append(f"<header class='wu-hero' style=\"{bg}\"><div class='wu-hero-in'>"
               f"<div class='wu-kicker'>{_e(kicker)}</div>"
               + (f"<h2 class='wu-title'>{_e(hd['headline'])}</h2>" if hd.get("headline") else "")
               + (f"<p class='wu-dek'>{_e(hd['dek'])}</p>" if hd.get("dek") else "")
               + ("" if embed else (
               "<div class='wu-teams2'>"
               f"<div class='wu-tm' style='--tc:{ca}'>{logo(A)}<div class='wu-tmn'>{nm(A)}<em>{_e(A.get('record') or '')}</em></div></div>"
               f"<div class='wu-vs'>{'vs' if hd.get('neutral') else '@'}</div>"
               f"<div class='wu-tm r' style='--tc:{ch}'>{logo(H)}<div class='wu-tmn'>{nm(H)}<em>{_e(H.get('record') or '')}</em></div></div>"
               "</div>"
               f"<div class='wu-meta'>{_e(hd.get('start_ct'))}"
               + (f" · {_e(hd['venue'])}" if hd.get("venue") else "")
               + (f", {_e(hd['city'])}" if hd.get("city") else "")
               + (" · neutral site" if hd.get("neutral") and hd.get("sport") != "ufc" else "")
               + (f" · {_e(' / '.join(hd['tv']))}" if hd.get("tv") else "") + "</div>"))
               + "</div></header>")
    if result:
        cls = {"win": "pos", "loss": "neg"}.get(result.get("result"), "")
        out.append(f"<div class='wu-result {cls}'><b>{_e(result.get('label'))}</b> {_e(result.get('text'))}</div>")
    pk = d.get("pick")
    if pk and pk.get("locked"):
        # Line Logic Pro: the verdict is members-only until the game ends.
        what = ("the model's play: side, stake and the number to play it to" if not (pk.get("lean") or pk.get("pass"))
                else "the model's side, its cover chance and whether it clears the bar")
        out.append("<div class='wu-pick wu-locked'><div class='wu-pick-k'>\U0001F512 Line Logic Pro</div>"
                   f"<div class='wu-pick-v'>The verdict is for Pro members</div>"
                   f"<div class='wu-pick-row'><span>Pro shows {_e(what)}.</span></div>"
                   "<a class='wu-unlock' href='/#pro' onclick=\"return window.llOpenPro?llOpenPro('writeup'):true\">"
                   "Unlock with Pro \u00b7 $10/month</a>"
                   "<div class='wu-lock-s'>It unlocks here for everyone the moment the game ends, win or lose.</div></div>")
        pk = None
    if pk:
        pc = ca if pk.get("pick", "").startswith(A.get("name") or "~") else ch
        prob = pk.get("prob")
        bar = ""
        if prob:
            be = pk.get("be") or 0.524
            bel = (f"Break-even at {_e(pk.get('price') or '')} is {100 * be:.1f}%" if pk.get("be") else "Break-even at −110 is 52.4%")
            bar = (f"<div class='wu-cov'><div class='wu-cov-k'><span>{'Cover' if pk.get('kind') == 'spread' else 'Win'} chance</span>"
                   f"<b>{round(100 * prob)}%</b></div><div class='wu-cov-bar'><i style='width:{min(100, 100 * prob):.1f}%;background:{pc}'></i>"
                   f"<u style='left:{100 * be:.1f}%' title='Break-even'></u></div><div class='wu-cov-s'>{bel}</div></div>")
        cf = pk.get("conf")
        conf = ""
        if cf and not pk.get("pass"):
            conf = ("<div class='wu-conf' title='Calibrated edge over break-even: " + f"{cf['edge']:+.1f}" + " points'>"
                    "<span class='wu-conf-k'>Confidence</span><span class='wu-pips'>"
                    + "".join(f"<i class='{'on' if i < cf['score'] else ''}'></i>" for i in range(5))
                    + f"</span><b>{_e(cf['label'])}</b><em>{cf['score']}/5 · {cf['edge']:+.1f} {_e(cf.get('unit') or 'pts over break-even')}</em></div>")
        when = ""
        if pk.get("price_at"):
            when = f"<span class='wu-when'>Price locked {_e(_ct(pk['price_at']))}</span>"
        elif d.get("generated_at"):
            when = f"<span class='wu-when'>Line as of {_e(_ct(d['generated_at']))}</span>"
        cal = pk.get("calib")
        calb = (f"<details class='wu-calib'><summary>How we got {round(100 * cal['cal'])}%: raw {round(100 * cal['raw'])}% → calibrated {round(100 * cal['cal'])}%</summary>"
                f"<p>{_e(cal['text'])}</p></details>") if cal else ""
        out.append(f"<div class='wu-pick{' lean' if pk.get('lean') else ''}' style='--pc:{pc}'><div class='wu-pick-k'>"
                   + ("The model passes at this number" if pk.get("pass") else "The model's lean · not a posted play" if pk.get("lean") else "Line Logic's play") + when + "</div>"
                   f"<div class='wu-pick-v'>{_e(pk['pick'])} <span>{_e(pk['price'])}</span></div>"
                   "<div class='wu-pick-row'>"
                   + (f"<span><b>{pk.get('stake') or 1:g}u</b> stake</span>" if not pk.get("lean") else "<span>no stake · not in the record</span>")
                   + (f"<span>playable to <b>{_e(pk['playable'])}</b></span>" if pk.get("playable") else "")
                   + "</div>" + (f"<div class='wu-kill'>{_e(pk['kill'])}</div>" if pk.get("kill") and not d.get("frozen") else "")
                   + conf + (_ruler_svg(d["ruler"]) if d.get("ruler") else "") + bar + calb + "</div>")
    if d.get("keys"):
        out.append("<div class='wu-keys'>" + "".join(
            f"<div class='wu-key'><div class='wu-key-v'>{_e(k['v'])}</div><div class='wu-key-k'>{_e(k['k'])}</div><div class='wu-key-s'>{_e(k.get('s') or '')}</div></div>"
            for k in d["keys"]) + "</div>")
    NAV = {"bottom": "Bottom line", "market": "Market", "matchup": "Tape", "trends": "Trends", "other-side": "Other side",
           "angles": "Angles", "risks": "Risks", "verdict": "Verdict", "news": "News"}
    navs = []
    for s in d.get("sections") or []:
        sid = s.get("id") or ""
        lab = NAV.get(sid) or (s["title"].split(" preview")[0].split("Scouting ")[-1].split(":")[0] if sid.startswith("team-") else None)
        if lab:
            navs.append(f"<a href='#wu-{_e(sid)}' onclick=\"return window.wuJump?wuJump('wu-{_e(sid)}'):true\">{_e(lab)}</a>")
    if len(navs) >= 4:
        out.append("<nav class='wu-nav' aria-label='Sections'>" + "".join(navs) + "</nav>")
    sp_, rf_ = _e(d.get("sport") or ""), _e(d.get("ref") or "")
    if sp_ and rf_:
        go = lambda tab, lab: (f"<a href='/#game-{sp_}-{rf_}-{tab}' onclick=\"return window.wuGo?wuGo('{sp_}','{rf_}','{tab}'):true\">{lab} ›</a>")
        links = d.get("go") or [("stats", "Full season stats"), ("trends", "ATS &amp; results"), ("lines", "Lines &amp; money")]
        out.append("<div class='wu-go'>" + "".join(go(t, l) for t, l in links) + "</div>")
    for s in d.get("sections") or []:
        style = f" style='--tc:{s['color']}'" if s.get("color") else ""
        cls = " wu-team" if s.get("color") else ""
        title = (f"<img class='wu-slogo' src='{_e(s['logo'])}' alt='' loading='lazy' onerror=\"this.style.display='none'\">" if s.get("logo") else "") + _e(s["title"])
        out.append(f"<section class='wu-s{cls}' id='wu-{_e(s['id'])}'{style}><h3>{title}</h3>")
        if s.get("chips"):
            out.append("<div class='wu-chips'>" + "".join(f"<span><em>{_e(c['k'])}</em>{_e(c['v'])}</span>" for c in s["chips"]) + "</div>")
        for p in s.get("paras") or []:
            if p:
                out.append(f"<p>{_e(p)}</p>")
        if s.get("inj"):
            def _ic(st):
                st = str(st).lower()
                return "out" if "out" in st else "q" if ("quest" in st or "doubt" in st or "day" in st) else ""
            out.append("<div class='wu-inj'><div class='wu-inj-h'>Injury report</div>" + "".join(
                f"<div class='wu-inj-r'><span class='wu-inj-s {_ic(i['s'])}'>{_e(i['s'])}</span><b>{_e(i['p'])}</b>"
                + (f"<em>{_e(i['d'])}</em>" if i.get("d") else "") + "</div>" for i in s["inj"]) + "</div>")
        elif s.get("id", "").startswith("team-") and "inj" in s:
            out.append(f"<div class='wu-inj none'>No injuries listed for {_e(s.get('inj_team') or 'them')} at the last update.</div>")
        if s.get("tape"):
            ta, th = (s.get("teams") or ["Away", "Home"])
            cA, cH = (s.get("colors") or [ca, ch])
            out.append(f"<div class='wu-tape'><div class='wu-tape-h'><span style='color:{cA}'>{_e(ta)}</span><span></span><span style='color:{cH}'>{_e(th)}</span></div>")
            for r in s["tape"]:
                def side(v, rk, col, better):
                    w = (366 - rk) / 365 * 100 if (rk and rk <= 365) else 0
                    return (f"<div class='wu-tb'><i style='width:{w:.0f}%;background:{col}'></i>"
                            f"<span class='{'b' if better else ''}'>{_e(v if v is not None else '—')}</span>"
                            + (f"<em>{_ord(rk)}</em>" if rk and rk <= 365 else "") + "</div>")
                out.append("<div class='wu-trow'>" + side(r.get("away"), r.get("away_rank"), cA, r.get("better") == "away")
                           + f"<div class='wu-tl'>{_e(r['label'])}</div>"
                           + side(r.get("home"), r.get("home_rank"), cH, r.get("better") == "home").replace("wu-tb'", "wu-tb r'") + "</div>")
            out.append("</div><div class='wu-note'>Bars show national rank (longer is better). "
                       "Ranks from ESPN; efficiency from Torvik. Bold: the better number.</div>")
        if s.get("tale"):
            ta, th = (s.get("teams") or ["Away", "Home"])
            out.append(f"<div class='wu-tale'><div class='wu-tale-r h'><span style='color:{ca}'>{_e(ta)}</span><span></span><span style='color:{ch}'>{_e(th)}</span></div>"
                       + "".join(f"<div class='wu-tale-r'><span class='{'b' if r.get('better') == 'away' else ''}'>{_e(r['away'])}</span>"
                                 f"<em>{_e(r['label'])}</em><span class='{'b' if r.get('better') == 'home' else ''}'>{_e(r['home'])}</span></div>"
                                 for r in s["tale"])
                       + "</div><div class='wu-note'>UFC fights only, from UFC Stats. Bold: the edge on that line.</div>")
        if s.get("form"):
            out.append("<div class='wu-form'><span class='wu-form-k'>Last 5</span>" + "".join(
                f"<span class='wu-g {'w' if f['r'] == 'W' else 'l'}'><b>{f['r']}</b> {_e(f['s'])} <em>{_e(f['o'])}</em></span>"
                for f in s["form"]) + "</div>")
        if s.get("trends"):
            out.append("<ul class='wu-trends'>" + "".join(
                f"<li><i style='background:{t['color']}'></i>{_e(t['t'])}</li>" for t in s["trends"]) + "</ul>")
        if s.get("bullets"):
            out.append("<ul>" + "".join(f"<li>{_e(b)}</li>" for b in s["bullets"]) + "</ul>")
        if s.get("links"):
            out.append("<ul class='wu-news'>" + "".join(
                f"<li><a href='{_e(l['url'])}' target='_blank' rel='noopener nofollow'>{_e(l['title'])}</a> <em>ESPN</em></li>" for l in s["links"]) + "</ul>")
        out.append("</section>")
    gen = d.get("generated_at") or ""
    out.append("<footer class='wu-ft'>Written automatically from the data, " +
               ("locked at the start of the game" if d.get("frozen") else "refreshed until the game starts") +
               f". Last built {_e(_ct(gen))}. Sources: {_e('; '.join(d.get('sources') or []))}."
               + (" Flags show each fighter's country." if d.get("sport") == "ufc" else " Team names and logos belong to their schools and leagues.") + "</footer>")
    out.append("</article>")
    return "".join(out)


CSS = """
.wu{display:flex;flex-direction:column;gap:14px;max-width:780px;margin:0 auto}
.wu-tale{border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-top:6px}
.wu-tale-r{display:grid;grid-template-columns:1fr minmax(120px,1.2fr) 1fr;align-items:center;padding:7px 12px;font-family:"Space Mono",monospace;font-size:13px;border-top:1px solid var(--line)}
.wu-tale-r:first-child{border-top:0}
.wu-tale-r.h{font-family:"Archivo",sans-serif;font-weight:800;font-size:13.5px;background:var(--panel-2,#1e1f1d)}
.wu-tale-r>span:first-child{text-align:left}.wu-tale-r>span:last-child{text-align:right}
.wu-tale-r em{font-style:normal;text-align:center;color:var(--muted);font-family:"Hanken Grotesque",sans-serif;font-size:12px}
.wu-tale-r span.b{color:var(--ink);font-weight:700}.wu-tale-r span:not(.b){color:var(--muted)}
.wu-tale-r.h span{color:inherit}
.wu-hero{border-radius:18px;overflow:hidden;border:1px solid var(--line);background-size:cover;background-position:center;position:relative}
.wu-hero-in{padding:20px 18px 16px;background:linear-gradient(180deg,rgba(10,12,16,.15),rgba(10,12,16,.55))}
.wu-kicker{font-family:"Space Mono",monospace;font-size:10.5px;letter-spacing:.14em;text-transform:uppercase;color:rgba(255,255,255,.78)}
.wu-title{margin:6px 0 4px;font-family:"Archivo",sans-serif;font-weight:900;font-size:26px;line-height:1.12;letter-spacing:-.02em;color:#fff;text-wrap:balance;text-shadow:0 2px 14px rgba(0,0,0,.45)}
.wu-dek{margin:0 0 14px;font-size:14px;line-height:1.5;color:rgba(255,255,255,.86);max-width:60ch}
.wu-teams2{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:10px}
.wu-tm{display:flex;align-items:center;gap:10px;min-width:0}
.wu-tm.r{flex-direction:row-reverse;text-align:right}
.wu-logo{width:58px;height:58px;object-fit:contain;flex:none;filter:drop-shadow(0 3px 10px rgba(0,0,0,.5))}
.wu-tmn{display:flex;flex-direction:column;min-width:0}
.wu-tmn b{font-family:"Archivo",sans-serif;font-weight:800;font-size:17px;line-height:1.15;color:#fff}
.wu-tmn em{font-style:normal;font-family:"Space Mono",monospace;font-size:12px;color:rgba(255,255,255,.75);margin-top:2px}
.wu-rk{font-family:"Space Mono",monospace;font-size:10.5px;color:#f3d48a;letter-spacing:.04em}
.wu-vs{font-family:"Space Mono",monospace;color:rgba(255,255,255,.7);font-size:13px}
.wu-meta{margin-top:12px;font-size:12.5px;color:rgba(255,255,255,.8);line-height:1.45}
.wu-result{border-radius:12px;padding:11px 14px;background:var(--panel);border:1px solid var(--line);font-size:13.5px;color:var(--ink)}
.wu-result.pos{border-color:rgba(95,207,134,.5)}.wu-result.neg{border-color:rgba(238,106,84,.5)}
.wu-result.pos b{color:var(--win)}.wu-result.neg b{color:var(--loss)}
.wu-pick{background:var(--panel);border:1px solid var(--line);border-left:5px solid var(--pc,var(--clay-bright));border-radius:14px;padding:14px 16px}
.wu-pick-k{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.12em;color:var(--clay-bright)}
.wu-pick-v{font-family:"Archivo",sans-serif;font-weight:900;font-size:23px;color:var(--ink);margin-top:4px;letter-spacing:-.01em}
.wu-pick.lean{border-left-style:dashed}
.wu-pick-v span{font-family:"Space Mono",monospace;font-size:14px;color:var(--muted);font-weight:400}
.wu-pick-row{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:6px;font-size:12.5px;color:var(--muted)}
.wu-pick-row b{color:var(--ink)}
.wu-ruler{width:100%;height:auto;display:block;margin:10px 0 2px}
.wu-rz-ok{fill:rgba(95,207,134,.22)}.wu-rz-no{fill:rgba(238,106,84,.12)}
.wu-rl{stroke:var(--muted-2);stroke-width:1.5}
.wu-rp{fill:var(--clay-bright);stroke:rgba(0,0,0,.45);stroke-width:1.5}
.wu-rb{stroke:var(--win);stroke-width:2.5;stroke-dasharray:4 3}
.wu-rn{stroke:var(--ink);stroke-width:2.5}
.wu-rt{font-family:"Space Mono",monospace;font-size:21px;font-weight:700;fill:var(--ink)}
.wu-rtk{fill:var(--muted);font-size:17px;font-weight:400}
.wu-cov{margin-top:8px}
.wu-cov-k{display:flex;justify-content:space-between;font-size:12.5px;color:var(--muted)}.wu-cov-k b{color:var(--ink);font-family:"Space Mono",monospace}
.wu-cov-bar{position:relative;height:10px;border-radius:6px;background:rgba(255,255,255,.07);margin-top:5px;overflow:visible}
.wu-cov-bar i{display:block;height:100%;border-radius:6px}
.wu-cov-bar u{position:absolute;top:-4px;bottom:-4px;width:2px;background:var(--ink);text-decoration:none}
.wu-cov-s{font-size:11px;color:var(--muted-2);margin-top:4px}
.wu-keys{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.wu-key{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 11px;min-width:0}
.wu-key-v{font-family:"Archivo",sans-serif;font-weight:900;font-size:20px;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wu-key-k{font-family:"Space Mono",monospace;font-size:9.5px;text-transform:uppercase;letter-spacing:.08em;color:var(--clay-bright);margin-top:2px}
.wu-key-s{font-size:11px;color:var(--muted-2);margin-top:2px;line-height:1.3}
.wu-s{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:15px 16px}
.wu-s.wu-team{border-top:4px solid var(--tc)}
.wu-s h3{margin:0 0 9px;font-family:"Archivo",sans-serif;font-size:17px;font-weight:800;color:var(--ink);letter-spacing:-.01em;display:flex;align-items:center;gap:9px}
.wu-slogo{width:28px;height:28px;object-fit:contain}
.wu-s p{margin:0 0 10px;font-size:14.5px;line-height:1.64;color:var(--ink);max-width:70ch}
.wu-s p:last-child{margin-bottom:0}
.wu-s ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:7px}
.wu-s li{font-size:14px;line-height:1.55;color:var(--ink)}
.wu-trends{list-style:none;padding:0!important}
.wu-trends li{display:flex;gap:10px;align-items:flex-start}
.wu-trends i{flex:none;width:9px;height:9px;border-radius:50%;margin-top:7px}
.wu-news{list-style:none;padding:0!important}.wu-news a{color:var(--clay-bright);text-decoration:none;font-weight:600}
.wu-news em{font-style:normal;font-size:11px;color:var(--muted-2);margin-left:4px}
.wu-form{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;align-items:center}
.wu-form-k{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted-2);margin-right:2px}
.wu-g{font-family:"Space Mono",monospace;font-size:11px;border:1px solid var(--line);border-radius:8px;padding:3px 7px;color:var(--muted)}
.wu-g b{color:var(--ink)}.wu-g.w b{color:var(--win)}.wu-g.l b{color:var(--loss)}
.wu-g em{font-style:normal;opacity:.8}
.wu-tape{display:flex;flex-direction:column;gap:2px;margin-top:12px}
.wu-tape-h{display:grid;grid-template-columns:1fr minmax(96px,auto) 1fr;font-family:"Space Mono",monospace;font-size:10.5px;text-transform:uppercase;letter-spacing:.08em;font-weight:700;padding-bottom:4px}
.wu-tape-h span:last-child{text-align:right}
.wu-trow{display:grid;grid-template-columns:1fr minmax(96px,auto) 1fr;gap:10px;align-items:center;padding:5px 0;border-bottom:1px solid var(--line)}
.wu-tl{font-size:11.5px;color:var(--muted);text-align:center;line-height:1.2}
.wu-tb{position:relative;height:24px;display:flex;align-items:center;justify-content:flex-end}
.wu-tb i{position:absolute;right:0;top:4px;bottom:4px;border-radius:4px;opacity:.38}
.wu-tb.r{justify-content:flex-start}.wu-tb.r i{left:0;right:auto}
.wu-tb span{position:relative;font-family:"Space Mono",monospace;font-size:12.5px;color:var(--ink);padding:0 6px}
.wu-tb span.b{font-weight:700;color:var(--win)}
.wu-tb em{font-style:normal;font-size:10px;color:var(--muted)}
.wu-note{font-size:11px;color:var(--muted-2);margin-top:6px}
.wu-tb{flex-direction:column;align-items:flex-end;justify-content:center;height:auto;min-height:32px;padding:2px 0}
.wu-tb.r{align-items:flex-start}
.wu-tb em{position:relative;display:block;font-style:normal;font-size:9.5px;line-height:1.1;color:var(--muted);padding:0 6px;font-family:"Space Mono",monospace}
.wu-conf{display:flex;flex-wrap:wrap;align-items:center;gap:6px 9px;margin-top:10px;font-size:12.5px;color:var(--ink)}
.wu-conf-k{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted)}
.wu-pips{display:inline-flex;gap:3px}.wu-pips i{width:16px;height:7px;border-radius:2px;background:var(--line)}.wu-pips i.on{background:var(--pc,var(--clay))}
.wu-conf em{font-style:normal;font-size:11.5px;color:var(--muted)}
.wu-when{display:block;margin-top:3px;font-family:"Space Mono",monospace;font-size:10px;letter-spacing:.04em;text-transform:none;color:var(--muted)}
.wu-locked{border-style:dashed;text-align:left}
.wu-locked .wu-pick-v{font-size:18px}
.wu-unlock{display:inline-block;margin-top:10px;background:var(--gold,#c9a86a);color:#16130b;font-weight:700;border-radius:10px;padding:9px 14px;text-decoration:none;font-size:14px}
.wu-lock-s{margin-top:8px;font-size:12.5px;color:var(--silver,#9aa0a6)}
.wu-kill{margin-top:7px;font-size:12.5px;color:var(--silver);padding-left:9px;border-left:2px solid var(--loss)}
.wu-calib{margin-top:10px;border-top:1px solid var(--line);padding-top:8px}
.wu-calib summary{cursor:pointer;font-size:12.5px;font-weight:700;color:var(--clay-bright,#F2C46A)}
.wu-calib p{margin:7px 0 0;font-size:13px;line-height:1.55;color:var(--silver)}
.wu-nav{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;padding:2px 0;position:sticky;top:0;z-index:2;background:var(--bg,#111211)}
.wu-nav::-webkit-scrollbar{display:none}
.wu-nav a{flex:none;font-size:12px;font-weight:700;color:var(--ink);text-decoration:none;border:1px solid var(--line);border-radius:999px;padding:6px 11px;background:var(--panel)}
.wu-nav a:hover{border-color:var(--clay)}
.wu-go{display:flex;flex-wrap:wrap;gap:6px}
.wu-go a{font-size:12px;font-weight:700;color:var(--clay-bright,#F2C46A);text-decoration:none;border:1px dashed var(--line);border-radius:10px;padding:7px 10px}
.wu-chips{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 10px}
.wu-chips span{font-family:"Space Mono",monospace;font-size:12px;font-weight:700;color:var(--ink);background:var(--panel-2,#1E1F1D);border:1px solid var(--line);border-radius:8px;padding:4px 8px}
.wu-chips em{font-style:normal;font-weight:400;color:var(--muted);margin-right:5px;font-size:10.5px;text-transform:uppercase;letter-spacing:.06em}
.wu-inj{margin-top:10px;border:1px solid var(--line);border-radius:10px;padding:8px 10px;display:flex;flex-direction:column;gap:5px}
.wu-inj.none{font-size:12px;color:var(--muted)}
.wu-inj-h{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted)}
.wu-inj-r{display:flex;align-items:baseline;gap:8px;font-size:13px;flex-wrap:wrap}
.wu-inj-r b{color:var(--ink)}.wu-inj-r em{font-style:normal;font-size:12px;color:var(--muted)}
.wu-inj-s{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.05em;padding:2px 6px;border-radius:6px;border:1px solid var(--line);color:var(--muted)}
.wu-inj-s.out{color:var(--loss);border-color:rgba(238,106,84,.45)}.wu-inj-s.q{color:var(--clay);border-color:rgba(232,176,75,.45)}
.wu-ft{font-size:11.5px;color:var(--muted-2);line-height:1.5;padding:0 4px}
@media(max-width:560px){.wu-title{font-size:21px}.wu-logo{width:44px;height:44px}.wu-tmn b{font-size:14.5px}
.wu-keys{grid-template-columns:repeat(2,minmax(0,1fr))}.wu-s{padding:13px 13px}.wu-s p{font-size:14px}.wu-pick-v{font-size:19px}
.wu-trow,.wu-tape-h{grid-template-columns:1fr 78px 1fr;gap:6px}.wu-tl{font-size:10.5px}.wu-tb span{font-size:11.5px;padding:0 4px}}
"""
