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
SPORT_NAME = {"ncaab": "college basketball", "wncaab": "women's college basketball", "nba": "NBA",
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
        out["teams"][c.get("homeAway")] = {
            "id": str(t.get("id")), "name": t.get("displayName") or t.get("name"),
            "short": t.get("shortDisplayName") or t.get("location") or t.get("displayName"),
            "location": t.get("location"), "abbr": t.get("abbreviation"), "rank": rank,
            "record": recs.get("total"), "recs": recs, "score": _score(c), "winner": c.get("winner")}
    v = (s.get("gameInfo") or {}).get("venue") or {}
    addr = v.get("address") or {}
    out["venue"] = v.get("fullName")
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
    path = os.environ.get("NCAAB_RATINGS_PATH") or (
        "/data/ncaab_ratings.json" if os.path.exists("/data/ncaab_ratings.json")
        else os.path.join(os.path.dirname(os.path.abspath(__file__)), "ncaab_ratings.json"))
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
        ct = t.astimezone(dt.timezone(dt.timedelta(hours=-6)))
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
    return {"w": w, "l": l, "p": p, "fav": [fw, fl], "dog": [dw, dl]}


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


def _team_para(sport, T, opp_name):
    """PickDawgz-style team preview, from what we can show."""
    nm = T["name"]
    paras = []
    sch = T.get("sched") or {}
    s1 = f"The {nm} are {T.get('record') or '—'}"
    if T.get("rank"):
        s1 += f" and ranked No. {T['rank']} in the AP poll"
    sp = _splits_text(sch.get("splits") or {})
    if sp:
        s1 += f" ({sp})"
    s1 += "."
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
    inj = T.get("injuries") or []
    if inj:
        paras.append("Injury report: " + "; ".join(f"{i['player']} ({i.get('status') or 'listed'})" for i in inj[:6]) + ".")
    if T.get("ats_text"):
        paras.append(T["ats_text"])
    return paras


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
    if play and P and kind == "spread" and play.get("line") is not None:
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
    if play:
        st = play.get("stake_u")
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
    if inj.get("net_pts") and abs(inj["net_pts"]) >= 0.5:
        adj.append(f"injuries move the line {abs(inj['net_pts']):.1f} points toward {H['short'] if inj['net_pts'] > 0 else A['short']}")
    if adj:
        mk.append("Adjustments applied: " + "; ".join(adj) + ".")
    # three short paragraphs: the market, our number, the other opinions + adjustments
    cut1 = next((i for i, x in enumerate(mk) if x.startswith("Our number") or x.startswith("The model")), len(mk))
    cut2 = next((i for i, x in enumerate(mk) if x.startswith("Straight up") or x.startswith("ESPN's BPI")), len(mk))
    paras_mk = [" ".join(mk[:cut1]), " ".join(mk[cut1:cut2]), " ".join(mk[cut2:])]
    sections.append({"id": "market", "title": "Where we disagree with the market", "paras": [x for x in paras_mk if x]})

    # ---- team previews (away, then home)
    for T, O_ in ((A, H), (H, A)):
        sections.append({"id": "team-" + T["id"], "title": f"{T['name']} preview", "paras": _team_para(sport, T, O_["short"]),
                         "form": [{"r": "W" if r["won"] else "L", "s": f"{r['us']}-{r['them']}",
                                   "o": ("vs " if r["site"] == "home" else "@ " if r["site"] == "away" else "N ") + r["opp_short"]}
                                  for r in list(reversed((T.get("sched") or {}).get("done") or []))[:5]]})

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
    sections.append({"id": "matchup", "title": "Matchup breakdown", "paras": [" ".join(mp)] if mp else [], "table": rows,
                     "teams": [A["short"], H["short"]]})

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
            paras.append(f"Why we're still on {P['short']}: " + " ".join(why))
        if paras:
            sections.append({"id": "other-side", "title": f"The case for {O['short']}, and why we're not on it", "paras": paras})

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

    if play:
        sections.append({"id": "verdict", "title": "Line Logic's pick",
                         "paras": [f"{play.get('pick')} ({_odds(play.get('price'))}) · {play.get('stake_u', 1):g}u. "
                                   f"Posted before the game and graded at this number, win or lose."]})

    head = {"away": {k: A.get(k) for k in ("name", "short", "abbr", "rank", "record")},
            "home": {k: H.get(k) for k in ("name", "short", "abbr", "rank", "record")},
            "venue": venue, "city": S.get("city"), "neutral": S["neutral"], "start": S.get("date"),
            "start_ct": _ct(S.get("date")), "tv": S.get("tv") or [], "sport": sport}
    teaser = sections[0]["paras"][0] if sections and sections[0].get("paras") else ""
    return {"sport": sport, "ref": str(ref), "head": head, "pick": _pick_box(play) if play else None,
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
    return {"pick": p.get("pick"), "price": _odds(p.get("price")), "stake": p.get("stake_u"),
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


def get(sport, ref, ctx, refresh=False, max_age=1200):
    """Serve a writeup: the stored pregame version once the game has started
    (frozen), otherwise a fresh build at most `max_age` seconds old."""
    if sport not in LEAGUE:
        return None
    st = load(sport, ref)
    if st and not refresh:
        started = False
        try:
            started = dt.datetime.utcnow() >= dt.datetime.fromisoformat(str(st["head"]["start"]).replace("Z", "").split("+")[0])
        except Exception:
            pass
        age = time.time() - dt.datetime.fromisoformat(st["generated_at"].rstrip("Z")).replace(tzinfo=dt.timezone.utc).timestamp()
        if (started and st.get("pregame")) or age < max_age:
            st["frozen"] = bool(started and st.get("pregame"))
            return st
    play, g, snap, rel, dbf = ctx(sport, ref)
    d = build(sport, ref, play, g, snap, rel, dbf)
    if d.get("pregame") or not st or not st.get("pregame"):
        save(d)                      # pregame builds, and post-game rebuilds of post-game builds
    else:
        st["frozen"] = True          # a pregame version exists: it stays the record
        return st
    d["frozen"] = False
    return d


# ------------------------------------------------------------------ render
def render(d, result=None):
    """HTML fragment for the site and the public page (classes wu-*)."""
    hd = d["head"]
    A, H = hd["away"], hd["home"]
    nm = lambda t: "<span class='wu-n'>" + (f"<span class='wu-rk'>No. {t['rank']}</span> " if t.get("rank") else "") + _e(t["name"]) + "</span>"
    out = ["<article class='wu'>"]
    out.append("<header class='wu-hd'>"
               f"<div class='wu-teams'><div class='wu-t'>{nm(A)}<em>{_e(A.get('record') or '')}</em></div>"
               f"<div class='wu-at'>{'vs' if hd.get('neutral') else '@'}</div>"
               f"<div class='wu-t'>{nm(H)}<em>{_e(H.get('record') or '')}</em></div></div>"
               f"<div class='wu-meta'>{_e(hd.get('start_ct'))}"
               + (f" · {_e(hd['venue'])}" if hd.get("venue") else "")
               + (f", {_e(hd['city'])}" if hd.get("city") else "")
               + (" · neutral site" if hd.get("neutral") else "")
               + (f" · {_e(' / '.join(hd['tv']))}" if hd.get("tv") else "") + "</div></header>")
    if result:
        cls = {"win": "pos", "loss": "neg"}.get(result.get("result"), "")
        out.append(f"<div class='wu-result {cls}'><b>{_e(result.get('label'))}</b> {_e(result.get('text'))}</div>")
    pk = d.get("pick")
    if pk:
        out.append("<div class='wu-pick'><div class='wu-pick-k'>Line Logic's play</div>"
                   f"<div class='wu-pick-v'>{_e(pk['pick'])} <span>{_e(pk['price'])}</span></div>"
                   "<div class='wu-pick-row'>"
                   + f"<span><b>{pk.get('stake') or 1:g}u</b> stake</span>"
                   + (f"<span>model line <b>{_e(_ln(pk['model_line']))}</b></span>" if pk.get("model_line") is not None and pk.get("kind") == "spread" else "")
                   + (f"<span>{'cover' if pk.get('kind') == 'spread' else 'win'} chance <b>{round(100 * pk['prob'])}%</b></span>" if pk.get("prob") else "")
                   + (f"<span>playable to <b>{_e(pk['playable'])}</b></span>" if pk.get("playable") else "")
                   + "</div></div>")
    for s in d.get("sections") or []:
        out.append(f"<section class='wu-s' id='wu-{_e(s['id'])}'><h3>{_e(s['title'])}</h3>")
        for p in s.get("paras") or []:
            if p:
                out.append(f"<p>{_e(p)}</p>")
        if s.get("form"):
            out.append("<div class='wu-form'><span class='wu-form-k'>Last 5</span>" + "".join(
                f"<span class='wu-g {'w' if f['r'] == 'W' else 'l'}' title='{_e(f['o'])} {_e(f['s'])}'><b>{f['r']}</b> {_e(f['s'])} <em>{_e(f['o'])}</em></span>"
                for f in s["form"]) + "</div>")
        if s.get("table"):
            ta, th = (s.get("teams") or ["Away", "Home"])
            rk = lambda r: f" <em>{_ord(r)}</em>" if r else ""
            out.append("<div class='wu-tbl'><div class='wu-tr wu-th'><span></span>"
                       f"<span>{_e(ta)}</span><span>{_e(th)}</span></div>" + "".join(
                f"<div class='wu-tr'><span>{_e(r['label'])}</span>"
                f"<span class='{'b' if r.get('better') == 'away' else ''}'>{_e(r.get('away') if r.get('away') is not None else '—')}{rk(r.get('away_rank'))}</span>"
                f"<span class='{'b' if r.get('better') == 'home' else ''}'>{_e(r.get('home') if r.get('home') is not None else '—')}{rk(r.get('home_rank'))}</span></div>"
                for r in s["table"]) + "</div>"
                + ("<div class='wu-note'>Ranks are national (ESPN; Torvik for efficiency). Highlighted: the better number.</div>"
                   if any(r.get("away_rank") for r in s["table"]) else ""))
        if s.get("bullets"):
            out.append("<ul>" + "".join(f"<li>{_e(b)}</li>" for b in s["bullets"]) + "</ul>")
        out.append("</section>")
    gen = d.get("generated_at") or ""
    out.append("<footer class='wu-ft'>Written automatically from the data, " +
               ("locked at the start of the game" if d.get("frozen") else "refreshed until the game starts") +
               f". Last built {_e(_ct(gen))}. Sources: {_e('; '.join(d.get('sources') or []))}.</footer>")
    out.append("</article>")
    return "".join(out)


CSS = """
.wu{display:flex;flex-direction:column;gap:14px;max-width:760px;margin:0 auto}
.wu-hd{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px}
.wu-teams{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:10px}
.wu-t{font-family:"Archivo",sans-serif;font-weight:800;font-size:18px;color:var(--ink);line-height:1.2;display:flex;flex-direction:column;gap:2px}
.wu-t:last-child{text-align:right;align-items:flex-end}
.wu-t em{font-style:normal;font-family:"Space Mono",monospace;font-size:12px;color:var(--muted);font-weight:400}
.wu-rk{font-family:"Space Mono",monospace;font-size:11px;color:var(--clay-bright);vertical-align:middle;margin-right:2px}
.wu-n{display:block}
.wu-at{font-family:"Space Mono",monospace;color:var(--muted-2);font-size:12px}
.wu-meta{margin-top:10px;font-size:12.5px;color:var(--muted);line-height:1.45}
.wu-result{border-radius:12px;padding:11px 14px;background:var(--panel);border:1px solid var(--line);font-size:13.5px;color:var(--ink)}
.wu-result.pos{border-color:rgba(95,207,134,.45)}.wu-result.neg{border-color:rgba(238,106,84,.45)}
.wu-result.pos b{color:var(--win)}.wu-result.neg b{color:var(--loss)}
.wu-pick{background:var(--panel);border:1px solid var(--clay-bright);border-radius:14px;padding:14px 16px}
.wu-pick-k{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.1em;color:var(--clay-bright)}
.wu-pick-v{font-family:"Archivo",sans-serif;font-weight:800;font-size:22px;color:var(--ink);margin-top:4px}
.wu-pick-v span{font-family:"Space Mono",monospace;font-size:14px;color:var(--muted);font-weight:400}
.wu-pick-row{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:8px;font-size:12.5px;color:var(--muted)}
.wu-pick-row b{color:var(--ink)}
.wu-s{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.wu-s h3{margin:0 0 8px;font-family:"Archivo",sans-serif;font-size:16px;font-weight:800;color:var(--ink);letter-spacing:-.01em}
.wu-s p{margin:0 0 10px;font-size:14.5px;line-height:1.62;color:var(--ink);max-width:68ch}
.wu-s p:last-child{margin-bottom:0}
.wu-s ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:7px}
.wu-s li{font-size:14px;line-height:1.55;color:var(--ink)}
.wu-form{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;align-items:center}
.wu-form-k{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted-2);margin-right:2px}
.wu-g{font-family:"Space Mono",monospace;font-size:11px;border:1px solid var(--line);border-radius:8px;padding:3px 7px;color:var(--muted)}
.wu-g b{color:var(--ink)}.wu-g.w b{color:var(--win)}.wu-g.l b{color:var(--loss)}
.wu-g em{font-style:normal;opacity:.8}
.wu-tbl{display:flex;flex-direction:column;margin-top:10px;border-top:1px solid var(--line)}
.wu-tr{display:grid;grid-template-columns:minmax(0,1.3fr) 1fr 1fr;gap:8px;padding:7px 0;border-bottom:1px solid var(--line);font-size:13px;color:var(--ink)}
.wu-tr span:not(:first-child){text-align:right;font-family:"Space Mono",monospace;font-size:12.5px}
.wu-tr span.b{color:var(--win);font-weight:700}
.wu-tr em{font-style:normal;color:var(--muted-2);font-size:10.5px;font-weight:400}
.wu-th span{font-family:"Space Mono",monospace;font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.wu-note{font-size:11px;color:var(--muted-2);margin-top:6px}
.wu-ft{font-size:11.5px;color:var(--muted-2);line-height:1.5;padding:0 4px}
@media(max-width:520px){.wu-t{font-size:15.5px}.wu-s{padding:13px 13px}.wu-s p{font-size:14px}.wu-pick-v{font-size:19px}}
"""
