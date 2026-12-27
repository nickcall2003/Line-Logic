"""
paywall.py
----------
Line Logic Pro: who's viewing, what a free visitor may see, and Stripe billing.

Free:  every projection (model line, score, win %), live scores, the full public
       record (every play ever posted, graded), the Command Center, matchup
       analysis, player props, and ONE free play a day.
Pro:   every official play the moment it posts (site, alerts, Discord), Best
       Bets, the spread pick and cover chance on every game, the writeup
       verdicts, the value board, the Hot Pick and the model parlays.
       $10/month through Stripe.

The free play: the first official play posted for each slate (the lowest-edge
one if a batch posts together). It is chosen by post time, so it can't be
picked after the fact, and it is never the day's best play by construction.

A paid play stays locked for free visitors until its game is FINAL (not at
tip-off, so nobody can live-bet it). Then it shows in full with its result, so
the record stays 100% public and auditable.

Nothing is locked until PAYWALL=1 is set on the web service. Until then every
visitor is treated as Pro and the site behaves exactly as before. Anyone can
preview the free view with ?ll_view=free (sets a cookie; ?ll_view=pro clears).

Environment (Railway, web service):
  PAYWALL                 "1" to turn locking on
  ADMIN_USERNAMES         your username(s), comma separated: always Pro, never billed
  STRIPE_SECRET_KEY       sk_live_... (or sk_test_... while testing)
  STRIPE_PRICE_ID         price_... for the $10/month plan
  STRIPE_WEBHOOK_SECRET   whsec_... from the webhook endpoint below
  TIP_CASHAPP             your $cashtag, for the tip buttons (e.g. $LineLogic)
  TIP_VENMO               your Venmo username (e.g. @LineLogic)
  TIP_URL                 optional: any other tip link
  PLAYS_BOT_KEY           shared with the Discord bot so it can read full plays
  Webhook endpoint to add in Stripe:  https://www.thelinelogic.com/api/pro/webhook
"""
from __future__ import annotations

import contextvars
import copy
import datetime as dt
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from db import SessionLocal

router = APIRouter()
SITE = os.environ.get("SITE_URL", "https://www.thelinelogic.com").rstrip("/")
PRICE_LABEL = os.environ.get("PRO_PRICE_LABEL", "$10/month")
COOKIE = "ll_session"

# The request being served, for code that has no Request in hand. None means
# server-internal work (warmers, posting, grading): always full data.
_REQ: contextvars.ContextVar = contextvars.ContextVar("ll_req", default=None)


# --------------------------------------------------------------------------- who
def paywall_on() -> bool:
    return os.environ.get("PAYWALL", "").strip().lower() in ("1", "true", "on", "yes")


def admin_names() -> set:
    raw = ",".join([os.environ.get("ADMIN_USERNAMES", ""), os.environ.get("ADMIN_USERNAME", "")])
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def _bot_keys() -> set:
    return {os.environ.get("PLAYS_BOT_KEY", "").strip(), os.environ.get("PROMO_CRON_TOKEN", "").strip()} - {""}


_UCACHE: dict = {}          # token -> (t, info)


def _token(request: Request | None, authorization: str | None = None):
    for a in (authorization, request.headers.get("authorization") if request is not None else None):
        if a:
            p = a.split()
            if len(p) == 2 and p[0].lower() == "bearer":
                return p[1]
    if request is not None:
        return request.cookies.get(COOKIE) or None
    return None


def user_info(token):
    """{'id','username','email','admin','pro_until','plan_status','stripe_customer'}
    for a session token, or None. Cached 30 s per token."""
    if not token or token in _bot_keys():
        return None
    hit = _UCACHE.get(token)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    info = None
    try:
        import accounts
        with SessionLocal() as db:
            u = accounts._user_from_token(db, token)
            if u is not None:
                info = {"id": u.id, "username": u.username, "email": u.email,
                        "admin": (u.username or "").strip().lower() in admin_names(),
                        "pro_until": getattr(u, "pro_until", None),
                        "plan_status": getattr(u, "plan_status", None),
                        "stripe_customer": getattr(u, "stripe_customer", None),
                        "trial_used_at": getattr(u, "trial_used_at", None),
                        "needs_password": getattr(u, "pw_hash", None) == "!restored"}
    except Exception as e:
        print(f"[paywall] user lookup: {e}")
    if len(_UCACHE) > 5000:
        _UCACHE.clear()
    _UCACHE[token] = (time.time(), info)
    return info


def is_pro_info(info) -> bool:
    if not info:
        return False
    if info.get("admin"):
        return True
    pu = info.get("pro_until")
    return bool(pu and pu > dt.datetime.utcnow())


def _preview(request) -> bool:
    if request is None:
        return False
    q = request.query_params.get("ll_view")
    if q == "pro":
        return False
    return q == "free" or request.cookies.get("ll_view") == "free" or request.headers.get("x-ll-view") == "free"


def bot_ok(request: Request | None) -> bool:
    """The Discord bot (or an owner tool) reading full plays with the shared key."""
    if request is None:
        return False
    keys = _bot_keys()
    if not keys:
        return False
    # Header only: the bot's general requests (public slash commands) don't
    # send it, so only its plays feed reads Pro plays.
    got = (request.headers.get("x-ll-key") or "").strip()
    return bool(got and got in keys)


def viewer(request: Request | None = None, authorization: str | None = None) -> dict:
    """{'pro','admin','user','paywall','preview'}: what this request may see."""
    request = request if request is not None else _REQ.get()
    on = paywall_on()
    prev = _preview(request)
    if request is None:
        return {"pro": True, "admin": False, "user": None, "paywall": on, "preview": False}
    if not on and not prev:
        return {"pro": True, "admin": False, "user": None, "paywall": False, "preview": False}
    if bot_ok(request) and not prev:
        return {"pro": True, "admin": False, "user": "bot", "paywall": on, "preview": False}
    info = user_info(_token(request, authorization))
    pro = (is_pro_info(info) if on else True) and not prev
    return {"pro": pro, "admin": bool(info and info.get("admin")), "user": (info or {}).get("username"),
            "paywall": on, "preview": prev}


def locked_for(request: Request | None = None) -> bool:
    """True when this request gets the free view. Server-internal calls (no
    request) always get full data."""
    request = request if request is not None else _REQ.get()
    if request is None:
        return False
    if not paywall_on() and not _preview(request):
        return False
    return not viewer(request)["pro"]


# ------------------------------------------------------------- the free play
_FREE: dict = {"t": 0.0, "by_day": {}, "ids": set(), "refs": set()}
_FREE_PATH = "/data/free_plays.json" if os.path.isdir("/data") else os.path.join(os.path.dirname(__file__), "free_plays.json")


def _free_load():
    try:
        with open(_FREE_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _free_save(d):
    try:
        with open(_FREE_PATH + ".tmp", "w") as f:
            json.dump(d, f)
        os.replace(_FREE_PATH + ".tmp", _FREE_PATH)
    except Exception as e:
        print(f"[paywall] free play save: {e}")


def free_plays() -> dict:
    """{'YYYY-MM-DD': posted-play id} — one free play per slate: the first play
    posted (the lowest edge if several posted in the same batch). Once a day's
    free play is chosen it is stored and never changes."""
    if time.time() - _FREE["t"] < 60:
        return _FREE["by_day"]
    by_day = _free_load()
    try:
        from models import PostedPlay
        with SessionLocal() as db:
            rows = db.query(PostedPlay.id, PostedPlay.play_date, PostedPlay.posted_at, PostedPlay.edge_pct,
                            PostedPlay.sport, PostedPlay.ref).filter(PostedPlay.kind != "prop").all()
        alive = {r[0] for r in rows}
        best: dict = {}
        for pid, day, at, edge, sp, ref in rows:
            k = str(day)[:10]
            # posted_at to the second: a batch shares one timestamp
            key = ((at or dt.datetime.max).replace(microsecond=0), float(edge or 0), pid)
            if k not in best or key < best[k][0]:
                best[k] = (key, pid)
        changed = False
        for k, (_, pid) in best.items():
            if by_day.get(k) not in alive:
                by_day[k] = pid
                changed = True
        if changed:
            _free_save(by_day)
        refs = {(sp, str(ref)) for pid, day, at, edge, sp, ref in rows if pid in set(by_day.values())}
        _FREE.update(t=time.time(), by_day=by_day, ids=set(by_day.values()), refs=refs)
    except Exception as e:
        print(f"[paywall] free play: {e}")
        _FREE["t"] = time.time()
    return _FREE["by_day"]


def free_play_ids() -> set:
    free_plays()
    return _FREE["ids"]


def free_play_refs() -> set:
    """(sport, ref) of the free plays."""
    free_plays()
    return _FREE["refs"]


def is_free_ref(sport, ref) -> bool:
    return (str(sport or ""), str(ref or "")) in free_play_refs()


# ------------------------------------------------------------- free looks
# Free visitors get every game's matchup, market line, injuries and model win %;
# the projection (score, margin, total, model lines, ratings, factors) is Pro,
# except on FREE_LOOKS games per sport per day: the most prominent games that
# carry no value read and no posted play. The first free look of a sport is
# also its featured props game (projections and Player Edge open there).
FREE_LOOKS = 3
_LOOKS_V = "#3"                                     # bump to re-choose a day's looks under new rules
_LOOKS: dict = {"t": 0.0, "d": {}}
_LOOKS_PATH = "/data/free_looks.json" if os.path.isdir("/data") else os.path.join(os.path.dirname(__file__), "free_looks.json")
_POSTED: dict = {"t": 0.0, "refs": set()}
_LOOKS_MISS: dict = {}
try:
    from zoneinfo import ZoneInfo
    _CT = ZoneInfo("America/Chicago")
except Exception:                                   # pragma: no cover
    _CT = None


def _ct_today() -> str:
    return (dt.datetime.now(_CT) if _CT else dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()


def _ct_day_of(g) -> str:
    """The CT date a game is played on (its start), else today."""
    for k in ("start_ts", "kickoff_iso", "bout_iso"):
        v = (g or {}).get(k) if isinstance(g, dict) else None
        if v:
            try:
                t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=dt.timezone.utc)
                return (t.astimezone(_CT) if _CT else t - dt.timedelta(hours=6)).date().isoformat()
            except Exception:
                pass
    return _ct_today()


def _looks_load():
    if time.time() - _LOOKS["t"] < 30:
        return _LOOKS["d"]
    try:
        with open(_LOOKS_PATH) as f:
            d = json.load(f)
        d = d if isinstance(d, dict) else {}
    except Exception:
        d = _LOOKS["d"] or {}
    keep = sorted(d)[-10:]                           # ten days is plenty
    _LOOKS.update(t=time.time(), d={k: d[k] for k in keep})
    return _LOOKS["d"]


def _looks_save():
    try:
        with open(_LOOKS_PATH + ".tmp", "w") as f:
            json.dump(_LOOKS["d"], f)
        os.replace(_LOOKS_PATH + ".tmp", _LOOKS_PATH)
    except Exception as e:
        print(f"[paywall] free looks save: {e}")


def posted_game_refs() -> set:
    """(sport, game ref) of every play posted in the last few days (props by
    their game). Cached a minute."""
    if time.time() - _POSTED["t"] < 60:
        return _POSTED["refs"]
    refs = set()
    try:
        from models import PostedPlay
        since = dt.datetime.combine(dt.date.today() - dt.timedelta(days=3), dt.time.min)
        with SessionLocal() as db:
            for sp, ref, kind in db.query(PostedPlay.sport, PostedPlay.ref, PostedPlay.kind).filter(
                    PostedPlay.play_date >= since).all():
                r = str(ref)
                if kind == "prop":
                    r = re.sub(r"-p\d+$", "", r)
                refs.add((str(sp), r))
    except Exception as e:
        print(f"[paywall] posted refs: {e}")
    _POSTED.update(t=time.time(), refs=refs)
    return refs


def _game_label(g) -> str:
    a, h = (g.get("away") or {}), (g.get("home") or {})
    return f"{a.get('abbr') or a.get('name', '')} @ {h.get('abbr') or h.get('name', '')}"


def _has_value_read(g) -> bool:
    """A game the model disagrees with the market on: a posted or postable
    play, a 3+ point gap to the spread, or 3+ points of win % against the
    no-vig moneyline. Those are what Pro is for, so they are never free looks."""
    try:
        o = g.get("odds") or {}
        em, sh = g.get("exp_margin"), o.get("spread_home")
        if isinstance(em, (int, float)) and isinstance(sh, (int, float)) and abs(em + sh) >= 3.0:
            return True
        ph, mh, ma = g.get("prob_home"), o.get("ml_home"), o.get("ml_away")
        if all(isinstance(x, (int, float)) for x in (ph, mh, ma)) and mh and ma:
            imp = lambda a: (100.0 / (a + 100.0)) if a > 0 else (abs(a) / (abs(a) + 100.0))
            ih, ia = imp(mh), imp(ma)
            if ih + ia > 0 and abs(ph - ih / (ih + ia)) >= 0.03:
                return True
        for k in ("is_play", "posted", "best_bet", "play", "value_pick"):
            if g.get(k):
                return True
        for k in ("edge_pct", "pick_edge", "ml_edge", "model_edge", "edge"):
            v = g.get(k)
            if isinstance(v, (int, float)) and v >= 2.0:
                return True
        a = g.get("ats_pick") or {}
        if isinstance(a, dict):
            e = a.get("edge_pct")
            if isinstance(e, (int, float)) and e >= 2.0:
                return True
            if (a.get("now") or {}).get("edge_pct") is not None and float(a["now"]["edge_pct"]) >= 2.0:
                return True
    except Exception:
        pass
    return False


def free_looks(sport, day, games=None) -> list:
    """[{"id", "label"}] free looks for sport on CT date `day` (chosen once,
    from `games` or the day's board, and kept for the day)."""
    sport, day = str(sport or ""), str(day or _ct_today())
    d = _looks_load()
    got = (d.get(day + _LOOKS_V) or {}).get(sport)
    if got:
        return got
    if games is None and time.time() - _LOOKS_MISS.get((sport, day), 0) < 600:
        return []                                    # nothing to choose from a moment ago
    if games is None:
        try:
            import main as _m
            games = _m._board_games(sport, dt.date.fromisoformat(day)) or []
        except Exception:
            games = []
    posted = posted_game_refs()
    # The day's biggest games are Pro's showcase (blurred for free visitors),
    # never free looks: top 3 by prominence on a big slate, fewer on a small one.
    day_games = [g for g in (games or []) if isinstance(g, dict) and g.get("id") is not None
                 and _ct_day_of(g) == day and not done_status(str(g.get("status") or "").lower())]
    nb = 3 if len(day_games) >= 8 else 2 if len(day_games) >= 5 else 1 if len(day_games) >= 3 else 0
    big = [str(g["id"]) for g in sorted(day_games, key=lambda g: -float(g.get("prominence") or 0))[:nb]]
    cands, soft = [], []
    for g in games or []:
        if not isinstance(g, dict) or g.get("id") is None or _ct_day_of(g) != day:
            continue
        st = str(g.get("status") or "").lower()
        if done_status(st) or st in ("live", "in", "inprogress", "in progress", "halftime"):
            continue
        if (sport, str(g["id"])) in posted or is_free_ref(sport, g["id"]) or str(g["id"]) in big:
            continue
        (soft if _has_value_read(g) else cands).append(g)
    cands.sort(key=lambda g: -float(g.get("prominence") or 0))
    if not cands and soft:
        # a small slate where the model disagrees with every line: still show
        # one game, the one it disagrees with least (never a posted play)
        def _gap(g):
            o = g.get("odds") or {}
            try:
                return abs(float(g.get("exp_margin")) + float(o.get("spread_home")))
            except Exception:
                return 99.0
        soft.sort(key=lambda g: (_gap(g), -float(g.get("prominence") or 0)))
        cands = soft[:1]
    pick = [{"id": str(g["id"]), "label": _game_label(g)} for g in cands[:FREE_LOOKS]]
    if day_games:
        _LOOKS["d"].setdefault(day + _LOOKS_V, {})[sport + ":big"] = big
    if pick:
        _LOOKS["d"].setdefault(day + _LOOKS_V, {})[sport] = pick
        _looks_save()
    else:
        _LOOKS_MISS[(sport, day)] = time.time()
        if day_games:
            _looks_save()
    return pick


def marquee_ids(sport, day=None) -> set:
    """The day's biggest games for a sport (blurred for free visitors)."""
    day = str(day or _ct_today())
    free_looks(sport, day)
    return set((_looks_load().get(day + _LOOKS_V) or {}).get(str(sport) + ":big") or [])


def is_free_look(sport, ref, g=None) -> bool:
    """A free look stops being one the moment a play is posted on it."""
    ref = str(ref or "")
    if (str(sport), ref) in posted_game_refs():
        return False
    day = _ct_day_of(g) if g else _ct_today()
    return any(x.get("id") == ref for x in free_looks(sport, day))


def featured_props_game(sport, day=None):
    """The free look whose props, projections and Player Edge stay open."""
    for x in free_looks(sport, day or _ct_today()):
        if (str(sport), x["id"]) not in posted_game_refs():
            return x
    return None


# ------------------------------------------------------------------ finality
_DONE = {"final", "finished", "post", "closed", "complete", "completed", "ft", "ended", "status_final",
         "full time", "aet", "after penalties", "final/ot", "f/ot", "cancelled", "canceled", "postponed"}


def done_status(s) -> bool:
    t = str(s or "").strip().lower()
    return t in _DONE or t.startswith("final")


def _live_state(sport, ref):
    try:
        import team_live
        sn = (team_live.STATE.get(sport) or {}).get("games", {}).get(str(ref))
        return sn.get("state") if sn else None
    except Exception:
        return None


def _iso_dt(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def game_final(sport, ref, status=None, start=None, hours=6.0) -> bool:
    """True once a game is over. Status words first, then the live engine,
    then (for sports the live engine doesn't watch) a long-past start time."""
    import re as _re
    ref = _re.sub(r"-p\d+$", "", str(ref or ""))      # a prop play's ref: '<game>-p<id>'
    if done_status(status):
        return True
    st = _live_state(sport, ref)
    if st == "post":
        return True
    if st in ("in", "pre"):
        return False
    t0 = _iso_dt(start) if start else None
    return bool(t0 and dt.datetime.utcnow() > t0 + dt.timedelta(hours=hours))


# --------------------------------------------------------------- redaction
_KEEP_LOCKED = ("id", "sport", "kind", "stake_u", "stake", "posted_at", "date", "play_date", "closed")


def lock_play(p: dict) -> dict:
    """What a free visitor sees of a paid play before its game is final: that it
    exists, the sport, the market, the stake and when it was posted. Not the
    game, the side, the line, the price or the start time."""
    out = {k: p.get(k) for k in _KEEP_LOCKED if k in p}
    out.update(locked=True, result=None, units=None)
    return out


def is_graded(p: dict) -> bool:
    return p.get("result") in ("win", "loss", "push")


def _play_open(p: dict, free_ids=None, key="id") -> bool:
    """A posted-play row a free visitor may see in full."""
    if is_graded(p):
        return True
    if p.get(key) in (free_ids if free_ids is not None else free_play_ids()):
        return True
    return game_final(p.get("sport"), p.get("game_ref") or p.get("ref"), p.get("status"))


def redact_plays(plays: list, request: Request | None = None, key="id", locked=None) -> list:
    """Plays list for this viewer: pending paid plays locked; the day's free
    play and every finished play shown in full."""
    free = free_play_ids()
    if not (locked if locked is not None else locked_for(request)):
        out = []
        for p in plays or []:
            q = dict(p)
            if p.get(key) in free:
                q["free_play"] = True
            out.append(q)
        return out
    out = []
    for p in plays or []:
        if _play_open(p, free, key):
            q = dict(p)
            if p.get(key) in free:
                q["free_play"] = True
            out.append(q)
        else:
            out.append(lock_play(p))
    return out


_LEAN_RX = re.compile(r"(chance to cover|to cover|lean|leans|posted play|not a play|the play\b|our pick|the pick\b|"
                      r"value lands|we're on|we like|we'd|backing|the bet\b|bet it|stake|playable|break[- ]even|"
                      r"cushion|takes .+ against the spread|why the model passes|passes at|our way|whole case|"
                      r"covers more often|money agrees|^posted:|agrees with us|on our side|we're getting|getting \+)", re.I)


def scrub_text(s: str) -> str:
    """Drop the sentences that state the model's side or a bet."""
    if not s:
        return s
    parts = re.split(r"(?<=[.!?])\s+", str(s))
    return " ".join(x for x in parts if not _LEAN_RX.search(x)).strip()


def redact_writeup(d: dict) -> dict:
    """A writeup with the verdict taken out: the matchup, scouting, form and
    market sections stay (scrubbed of sentences naming the side); the pick
    box, the bottom line, the verdict and a headline naming the side go."""
    if not isinstance(d, dict) or not d:
        return d
    d = copy.deepcopy(d)
    hd = d.get("head") or {}
    a = ((hd.get("away") or {}).get("short") or (hd.get("away") or {}).get("name") or "Away")
    h = ((hd.get("home") or {}).get("short") or (hd.get("home") or {}).get("name") or "Home")
    sep = "vs" if hd.get("neutral") or d.get("sport") == "ufc" else "at"
    pk = d.get("pick") or {}
    had = bool(pk)
    hd["headline"] = f"{a} {sep} {h}: the model's preview"
    hd["dek"] = ("The matchup and the market are below. The model's side, its cover chance, the stake and the "
                 "number to play it to are for Line Logic Pro members, and unlock for everyone when the game ends.")
    d["pick"] = {"locked": True, "kind": pk.get("kind"), "lean": pk.get("lean"), "pass": pk.get("pass"),
                 "stake": pk.get("stake")} if had else None
    d.pop("ruler", None)
    d["keys"] = [k for k in (d.get("keys") or []) if not re.search(
        r"model|gap|edge|cover|cushion|no-vig|fair|verdict|pick|value|line", str(k.get("k", "")), re.I)][:4]
    # The projection (our number, projected total, ratings) is Pro too, except
    # on the day's free looks.
    proj_open = False
    try:
        proj_open = is_free_look(d.get("sport"), d.get("ref"))
    except Exception:
        pass
    if not proj_open:
        d["keys"] = [k for k in d["keys"] if not re.search(r"proj|total|margin|rating|our number|model",
                                                           str(k.get("k", "")) + " " + str(k.get("s", "")), re.I)]

    def _noproj(p):
        if proj_open or not p:
            return p
        return " ".join(x for x in re.split(r"(?<=[.!?])\s+", str(p))
                        if not (_PROJ_RX.search(x) or re.search(r"our number|power rating|move the line", x, re.I))).strip()
    secs = []
    for s in d.get("sections") or []:
        if s.get("id") in ("bottom", "verdict", "angles", "other-side"):
            continue
        s = dict(s)
        if s.get("paras"):
            s["paras"] = [x for x in (_noproj(scrub_text(p)) for p in s["paras"]) if x]
            if not proj_open and s.get("id") == "market":
                s["paras"].append("Our number on this game (the projected margin and total, and what moves them) "
                                  "is for Line Logic Pro members. Three games a day per sport are free looks.")
        if s.get("items"):
            s["items"] = [x for x in s["items"] if not _LEAN_RX.search(json.dumps(x, ensure_ascii=False))]
        secs.append(s)
    d["sections"] = secs
    d["teaser"] = hd["dek"]
    d["locked"] = True
    if d.get("html"):
        try:
            import writeups as W
            req = _REQ.get()
            emb = bool(req is not None and req.query_params.get("embed") in ("1", "true"))
            d["html"] = W.render(d, d.get("result"), embed=emb)
        except Exception as e:
            print(f"[paywall] writeup render: {e}")
            d["html"] = ""
    return d


_BOARD_PICK_KEYS = ("ats_pick", "pick_edge", "edge", "edge_pct", "best_bet", "value", "play", "posted",
                    "is_play", "hot", "ml_edge", "model_edge", "value_side", "plays", "value_pick")


# The projection: who wins by how much and the total, plus everything it is
# built from (ratings, factors, model lines). Pro outside the free looks.
_PROJ_KEYS = ("exp_margin", "avg_total", "model_margin_raw", "anchored", "home_rating", "away_rating",
              "home_rating_base", "home_edge_pts", "site_edge", "factors", "proj_score", "exp_goals_home",
              "exp_goals_away", "lines", "prob_home_model", "ml_blended", "method", "proj_total",
              "proj_home", "proj_away", "model_total", "model_line", "exp_runs_home", "exp_runs_away")
_PROJ_RX = re.compile(r"(projects?|projected|projection|fair line|model line|model total|\bby \d|"
                      r"rating|total of|points? (better|worse))", re.I)


def redact_game(g: dict) -> dict:
    """A game for a free visitor: matchup, market line, splits, injuries and
    the model's win % stay; the spread pick, cover %, edges and any posted play
    go, and so does the projection (margin, total, ratings, factors) unless the
    game is one of the day's free looks."""
    if not isinstance(g, dict):
        return g
    sp, ref = g.get("sport"), g.get("id")
    if game_final(sp, ref, g.get("status"), g.get("start_ts") or g.get("bout_iso") or g.get("kickoff_iso")):
        return g
    if is_free_ref(sp, ref):
        q = dict(g)
        q["free_play"] = True
        return q
    q = dict(g)
    had = any(q.get(k) is not None for k in _BOARD_PICK_KEYS)
    for k in _BOARD_PICK_KEYS:
        q.pop(k, None)
    look = is_free_look(sp, ref, g)
    if q.get("analysis"):
        paras = (scrub_text(p) for p in str(q["analysis"]).split("\n\n"))
        if not look:
            paras = (" ".join(x for x in re.split(r"(?<=[.!?])\s+", p or "") if not _PROJ_RX.search(x)).strip()
                     for p in paras)
        q["analysis"] = "\n\n".join(x for x in paras if x)
    if had:
        q["pro_locked"] = True
    if look:
        q["free_look"] = True
        return q
    try:
        if str(ref) in marquee_ids(sp, _ct_day_of(g)):
            q["marquee"] = True
    except Exception:
        pass
    hid = False
    for k in _PROJ_KEYS:
        if q.get(k) is not None:
            hid = True
        q.pop(k, None)
    if isinstance(q.get("model"), dict):        # UFC: keep the win %, not the reasons
        q["model"] = {k: v for k, v in q["model"].items() if k in ("p_a", "p_b")}
        hid = True
    if hid:
        q["proj_locked"] = True
    return q


def _pick_looks(games):
    """Choose the day's free looks from a board before it is redacted."""
    try:
        by = {}
        for g in games or []:
            if isinstance(g, dict) and g.get("sport") and g.get("id") is not None:
                by.setdefault((g["sport"], _ct_day_of(g)), []).append(g)
        for (sp, day), gs in by.items():
            free_looks(sp, day, gs)
    except Exception as e:
        print(f"[paywall] free looks: {e}")


def redact_games(games, request: Request | None = None, locked=None):
    if not (locked if locked is not None else locked_for(request)):
        return games
    _pick_looks(games if isinstance(games, list) else
                (games.get("games") if isinstance(games, dict) and isinstance(games.get("games"), list) else []))
    if isinstance(games, list):
        return [redact_game(g) for g in games]
    if isinstance(games, dict) and isinstance(games.get("games"), list):
        out = dict(games)
        out["games"] = [redact_game(g) for g in games["games"]]
        return out
    return redact_game(games) if isinstance(games, dict) else games


def _pick_open(p: dict) -> bool:
    """A board-derived pick row (Best Bets, Free Picks, Value, parlay leg)."""
    sp, ref = p.get("sport"), p.get("id") or p.get("game_id") or p.get("ref")
    if p.get("result") in ("win", "loss", "push", "cover", "no") or (p.get("ats") or {}).get("result"):
        return True
    if is_free_ref(sp, ref):
        return True
    return game_final(sp, ref, p.get("status"), p.get("start_ts"))


def _pick_stub(p: dict) -> dict:
    return {"locked": True, "sport": p.get("sport"), "kind": p.get("kind"), "is_play": p.get("is_play"),
            "stake": ((p.get("premium") or {}).get("stake") or {}).get("units") or p.get("_stake_u") or p.get("stake")}


# --------------------------------------------------- per-endpoint JSON filters
def _f_plays(d, m):
    if isinstance(d, dict) and isinstance(d.get("plays"), list):
        d = dict(d)
        d["plays"] = redact_plays(d["plays"], None, "id", locked=True)
        d["locked_count"] = sum(1 for p in d["plays"] if p.get("locked"))
        req = _REQ.get()
        if req is not None and (req.headers.get("x-ll-bot") or "") == "plays":
            # A Discord bot without the Pro key: give it the free play and the
            # finished plays only, never blank locked rows to post.
            d["plays"] = [p for p in d["plays"] if not p.get("locked")]
    return d


def _f_picklist(key):
    def f(d, m):
        if isinstance(d, dict) and isinstance(d.get(key), list):
            d = dict(d)
            rows = []
            for p in d[key]:
                if not _pick_open(p):
                    rows.append(_pick_stub(p))
                elif is_free_ref(p.get("sport"), p.get("id")):
                    rows.append(dict(p, free_play=True))
                else:
                    rows.append(p)
            d[key] = rows
            d["locked_count"] = sum(1 for p in rows if p.get("locked"))
            d["pro_only"] = True
        return d
    return f


def _f_hot(d, m):
    if isinstance(d, dict) and isinstance(d.get("pick"), dict) and not _pick_open(d["pick"]):
        d = dict(d)
        d["pick"] = _pick_stub(d["pick"])
        d["pro_only"] = True
    return d


def _f_ats_plays(d, m):
    if isinstance(d, dict) and isinstance(d.get("plays"), list):
        d = dict(d)
        keep = [p for p in d["plays"] if p.get("result") or is_free_ref(p.get("sport"), p.get("ref"))
                or game_final(p.get("sport"), p.get("ref"))]
        d["locked_count"] = len(d["plays"]) - len(keep)
        d["plays"] = keep
        d["count"] = len(keep)
    return d


def _f_ats_log(d, m):
    if isinstance(d, dict) and isinstance(d.get("rows"), list):
        d = dict(d)
        d["rows"] = [r for r in d["rows"] if r.get("result") in ("cover", "no", "push", "win", "loss")
                     or is_free_ref(r.get("sport"), r.get("ref"))]
        d["count"] = len(d["rows"])
    return d


def _f_parlays(d, m):
    if isinstance(d, dict) and isinstance(d.get("parlays"), list):
        d = dict(d)
        out = []
        for p in d["parlays"]:
            if p.get("result") not in (None, "pending") or all(_pick_open(l) for l in p.get("legs") or []):
                out.append(p)
                continue
            q = {k: p.get(k) for k in ("name", "blurb", "leg_count", "stake_units", "american", "decimal",
                                       "payout_10", "result")}
            q["legs"] = [l if _pick_open(l) else {"locked": True, "sport": l.get("sport"), "kind": l.get("kind")}
                         for l in p.get("legs") or []]
            q["locked"] = True
            out.append(q)
        d["parlays"] = out
    return d


def _f_writeup(d, m):
    if not isinstance(d, dict) or not d.get("head"):
        return d
    sp, ref = d.get("sport"), d.get("ref")
    if is_free_ref(sp, ref) or game_final(sp, ref, (d.get("head") or {}).get("status"), (d.get("head") or {}).get("start")):
        return d
    return redact_writeup(d)


def _f_writeups_today(d, m):
    if not isinstance(d, dict):
        return d
    d = dict(d)
    ws = []
    for w in d.get("writeups") or []:
        if is_free_ref(w.get("sport"), w.get("ref")):
            w = dict(w, free_play=True)
            ws.append(w)
        elif game_final(w.get("sport"), w.get("ref"), w.get("status"), w.get("start")):
            ws.append(w)
        else:
            ws.append({"sport": w.get("sport"), "locked": True, "stake": w.get("stake"), "ready": w.get("ready")})
    d["writeups"] = ws
    others = []
    for o in d.get("others") or []:
        if game_final(o.get("sport"), o.get("ref"), o.get("status"), o.get("start")) or is_free_ref(o.get("sport"), o.get("ref")):
            others.append(o)
            continue
        o = dict(o)
        sep = "vs" if o.get("neutral") else "at"
        o["headline"] = f"{o.get('away')} {sep} {o.get('home')}: the model's preview"
        o["teaser"] = scrub_text(o.get("teaser") or "")
        o["pick"] = None
        o["kind"] = "locked" if o.get("kind") in ("lean", "pass", "play") else o.get("kind")
        others.append(o)
    d["others"] = others
    return d


def _f_games(d, m):
    return redact_games(d, None, locked=True)


def _f_game(d, m):
    if isinstance(d, dict) and d.get("id") is not None and not d.get("sport") and m:
        d = dict(d, sport=m.group("sport"))
    if isinstance(d, dict) and isinstance(d.get("game"), dict):
        d = dict(d)
        d["game"] = redact_game(d["game"])
        return d
    return redact_game(d) if isinstance(d, dict) else d


# Props: lines, prices, best books and hit rates are free everywhere; the
# model's projection, lean, probability and edge are Pro, except in the day's
# featured props game (a sport's first free look).
_PROP_MODEL_KEYS = ("over_prob", "under_prob", "lean", "projection", "proj", "p", "p_over", "p_under",
                    "edge_pp", "edge", "side", "price", "model_prob", "prob", "fair", "fair_odds",
                    "logic_score", "score", "suspect", "moved", "value", "hit_prob", "ev", "tilt",
                    "best_bet", "proj_note")


def _strip_prop(r, keep_proj=False):
    if not isinstance(r, dict):
        return r
    q = {k: v for k, v in r.items() if k not in _PROP_MODEL_KEYS}
    if keep_proj:
        for k in ("proj", "projection"):
            if r.get(k) is not None:
                q[k] = r[k]
    q["locked"] = True
    return q


def _f_props_board(d, m):
    if not isinstance(d, dict) or not isinstance(d.get("props"), list):
        return d
    d = dict(d)
    sp = d.get("sport") or ""
    feat = featured_props_game(sp) if sp else None
    lab = (feat or {}).get("label")
    rows = [_strip_prop(r, keep_proj=bool(lab) and isinstance(r, dict) and r.get("game") == lab)
            for r in d["props"]]
    rows.sort(key=lambda r: (0 if (lab and r.get("game") == lab) else 1, str(r.get("game")),
                             str(r.get("player")), str(r.get("stat"))))
    d["props"] = rows
    d["pro_locked"] = True
    d["featured_game"], d["featured_id"] = lab, (feat or {}).get("id")
    return d


def _props_open(sport, gid):
    if game_final(sport, gid):
        return True
    feat = featured_props_game(sport)
    return bool(feat) and str(feat.get("id")) == str(gid)


def _f_game_props(d, m):
    if not isinstance(d, dict):
        return d
    sp, gid = m.group("sport"), m.group("gid")
    if _props_open(sp, gid):
        return dict(d, free_look=True) if not game_final(sp, gid) else d
    d = dict(d)
    if isinstance(d.get("props"), list):
        d["props"] = [_strip_prop(r) for r in d["props"]]
    for k in ("first_basket", "first_td", "anytime_td", "scorers"):
        if isinstance(d.get(k), list):
            d[k] = [_strip_prop(r) for r in d[k]]
    d["pro_locked"] = True
    feat = featured_props_game(sp) or {}
    d["featured_game"], d["featured_id"] = feat.get("label"), feat.get("id")
    return d


def _f_props_live(d, m):
    """Live props: the box-score progress stays; the model's side on a game in
    progress is Pro (outside the featured props game). Finished ones stay."""
    if not isinstance(d, dict) or not isinstance(d.get("live"), list):
        return d
    d = dict(d)
    lab = (featured_props_game(d.get("sport") or "") or {}).get("label") if d.get("sport") else None
    out = []
    for r in d["live"]:
        if not isinstance(r, dict) or r.get("result") or (lab and r.get("game") == lab):
            out.append(r)
            continue
        q = {k: v for k, v in r.items() if k not in ("side", "need", "pace", "status", "p", "edge_pp", "proj")}
        q["locked"] = True
        out.append(q)
    d["live"] = out
    d["pro_locked"] = True
    return d


def _f_venom(d, m):
    if not isinstance(d, dict):
        return d
    sp, gid = m.group("sport"), m.group("gid")
    if _props_open(sp, gid):
        return dict(d, free_look=True) if not game_final(sp, gid) else d
    out = {k: d.get(k) for k in ("game_id", "home_team", "away_team") if k in d}
    out["count"] = len(d.get("cards") or [])
    out["cards"] = []
    out["props"] = [_strip_prop(r) for r in (d.get("props") or []) if isinstance(r, dict)]
    out["pro_locked"] = True
    feat = featured_props_game(sp) or {}
    out["featured_game"], out["featured_id"] = feat.get("label"), feat.get("id")
    return out


def _f_live(d, m):
    if isinstance(d, dict) and isinstance(d.get("sports"), dict):
        d = dict(d)
        d["sports"] = {sp: {gid: strip_sweat(sp, g) for gid, g in (gs or {}).items()}
                       for sp, gs in d["sports"].items()}
    return d


def strip_sweat(sport, snap):
    """A live snapshot without the paid plays riding on it (the free play and
    finished games stay)."""
    if not isinstance(snap, dict) or not snap.get("plays"):
        return snap
    if snap.get("state") == "post":
        return snap
    free = free_play_ids()
    keep = [p for p in snap["plays"] if p.get("id") in free or p.get("final")]
    q = dict(snap)
    if keep:
        q["plays"] = keep
    else:
        q.pop("plays", None)
    return q


def _f_quick(d, m):
    """The straight-up board: who the model has winning stays free; the edge
    against the price (the moneyline play) is Pro."""
    if isinstance(d, dict) and isinstance(d.get("picks"), list):
        d = dict(d)
        d["picks"] = [{k: v for k, v in p.items() if k not in ("edge_pct", "stake", "is_play", "value")}
                      for p in d["picks"]]
    return d


_RULES = [
    (re.compile(r"^/api/plays$"), _f_plays),
    (re.compile(r"^/api/picks/quick$"), _f_quick),
    (re.compile(r"^/api/picks/free$"), _f_picklist("picks")),
    (re.compile(r"^/api/picks/best$"), _f_picklist("picks")),
    (re.compile(r"^/api/value$"), _f_picklist("plays")),
    (re.compile(r"^/api/picks/hot$"), _f_hot),
    (re.compile(r"^/api/ats/plays$"), _f_ats_plays),
    (re.compile(r"^/api/ats/log$"), _f_ats_log),
    (re.compile(r"^/api/parlays$"), _f_parlays),
    (re.compile(r"^/api/writeup/(?P<sport>[a-z]+)/[^/]+$"), _f_writeup),
    (re.compile(r"^/api/writeups/today$"), _f_writeups_today),
    (re.compile(r"^/api/live/scores$"), _f_live),
    (re.compile(r"^/api/props/board$"), _f_props_board),
    (re.compile(r"^/api/props/live$"), _f_props_live),
    (re.compile(r"^/api/(?P<sport>nba|wnba|nfl|mlb|soccer|ncaab|ncaaf|nhl)/props/(?P<gid>[^/]+)$"), _f_game_props),
    (re.compile(r"^/api/(?P<sport>[a-z]+)/venom/(?P<gid>[^/]+)$"), _f_venom),
    (re.compile(r"^/api/(?P<sport>ncaabb|mlb|soccer|ufc|nhl|nba|wnba|nfl|ncaaf|ncaab|wncaab)/games$"), _f_games),
    (re.compile(r"^/api/(?P<sport>ncaabb|mlb|soccer|ufc|nhl|nba|wnba|nfl|ncaaf|ncaab|wncaab)/game/[^/]+$"), _f_game),
]


def rule_for(path: str):
    for rx, fn in _RULES:
        m = rx.match(path)
        if m:
            return fn, m
    return None, None


class PaywallMiddleware(BaseHTTPMiddleware):
    """Remembers the request (for code with no Request in hand) and, for a
    free visitor, filters the JSON of the endpoints that carry picks. Added
    INSIDE GZip so it always sees plain JSON."""

    async def dispatch(self, request, call_next):
        tok = _REQ.set(request)
        try:
            resp = await call_next(request)
            return await self._filter(request, resp)
        finally:
            _REQ.reset(tok)

    async def _filter(self, request, resp):
        path = request.url.path
        fn, m = rule_for(path) if path.startswith("/api/") else (None, None)
        if fn is None:
            return resp
        if not locked_for(request):
            return resp
        if resp.status_code != 200 or "json" not in (resp.headers.get("content-type") or ""):
            return resp
        body = b""
        async for chunk in resp.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        if resp.headers.get("content-encoding") == "gzip":
            try:
                body = gzip.decompress(body)
            except Exception:
                return JSONResponse({"error": "unavailable"}, status_code=503)
        try:
            data = json.loads(body or b"null")
            data = fn(data, m)
        except Exception as e:
            print(f"[paywall] filter {path}: {type(e).__name__}: {e}")
            return JSONResponse({"error": "unavailable", "pro_only": True}, status_code=503)
        out = JSONResponse(data, status_code=200)
        out.headers["Cache-Control"] = "private, no-store"
        out.headers["X-LL-View"] = "free"
        return out


# ------------------------------------------------------------------ Stripe
def _stripe(method, path, data=None):
    import httpx
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not key:
        raise RuntimeError("Stripe isn't set up yet")
    r = httpx.request(method, "https://api.stripe.com/v1" + path, data=data, auth=(key, ""), timeout=20)
    j = r.json()
    if r.status_code >= 400:
        raise RuntimeError((j.get("error") or {}).get("message") or f"Stripe {r.status_code}")
    return j


def _set_user(user_id=None, customer=None, created_before=None, **cols):
    """Find the account a Stripe event is about and update it. The Stripe
    customer wins; the user id in Stripe's metadata only counts if that
    account already existed when the subscription started (created_before):
    after the Dec 27, 2026 database loss, ids restarted from 1, so an old
    subscriber's id can belong to someone else now."""
    from models import User
    with SessionLocal() as db:
        u = None
        if customer:
            u = db.query(User).filter(User.stripe_customer == customer).first()
        if u is None and user_id:
            try:
                u = db.query(User).filter(User.id == int(user_id)).first()
            except Exception:
                u = None
            if u is not None and created_before is not None and u.created_at \
                    and u.created_at > created_before + dt.timedelta(minutes=10):
                print(f"[paywall] Stripe metadata user {user_id} was created after the subscription: not linked")
                u = None
        if u is None:
            return None
        for k, v in cols.items():
            setattr(u, k, v)
        db.commit()
        _UCACHE.clear()
        return u.username


def _apply_subscription(sub: dict, user_id=None):
    """Mirror a Stripe subscription onto the user: Pro through the end of the
    paid period (plus a day's grace for renewals in flight)."""
    st = sub.get("status")
    end = sub.get("current_period_end") or (((sub.get("items") or {}).get("data") or [{}])[0].get("current_period_end"))
    until = dt.datetime.utcfromtimestamp(int(end)) if end else None
    if st in ("active", "trialing") and until:
        until = until + dt.timedelta(days=1)
    elif st == "past_due" and until:
        until = until + dt.timedelta(days=3)
    elif st in ("canceled", "unpaid", "incomplete_expired", "incomplete", "paused"):
        until = min(until, dt.datetime.utcnow()) if until else dt.datetime.utcnow()
    uid = user_id or (sub.get("metadata") or {}).get("user_id")
    started = sub.get("start_date") or sub.get("created")
    before = None if user_id else (dt.datetime.utcfromtimestamp(int(started)) if started else None)
    return _set_user(uid, sub.get("customer"), created_before=before, stripe_customer=sub.get("customer"),
                     stripe_sub=sub.get("id"), plan_status=st, pro_until=until)


def _iso(x):
    return x.isoformat() + "Z" if x else None


def tip_options() -> list:
    """Tip buttons: Cash App, Venmo and/or any other link, from env."""
    out = []
    ca = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("TIP_CASHAPP", "").strip().lstrip("$"))
    if ca:
        out.append({"label": "Cash App", "handle": "$" + ca, "url": f"https://cash.app/${ca}"})
    vm = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("TIP_VENMO", "").strip().lstrip("@"))
    if vm:
        out.append({"label": "Venmo", "handle": "@" + vm, "url": f"https://venmo.com/u/{vm}"})
    other = os.environ.get("TIP_URL", "").strip()
    if other.startswith("https://"):
        out.append({"label": "Tip", "handle": "", "url": other})
    return out


@router.get("/api/pro/looks")
def pro_looks(sport: str, date: str | None = None):
    """Today's free looks for a sport (full projection open) and its featured
    props game, for the lock panels."""
    day = date or _ct_today()
    posted = posted_game_refs()
    looks = [x for x in free_looks(sport, day) if (sport, x["id"]) not in posted]
    return JSONResponse({"sport": sport, "date": day, "looks": looks,
                         "props_game": featured_props_game(sport, day)},
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/api/pro/status")
def pro_status(request: Request, authorization: str | None = Header(None)):
    """What this visitor gets, for the app to draw itself. Also refreshes the
    session cookie for a signed-in visitor, so every page request carries it."""
    tok = _token(request, authorization)
    info = user_info(tok)
    v = viewer(request, authorization)
    by_day = free_plays()
    body = {"paywall": v["paywall"], "pro": v["pro"], "admin": bool(info and info.get("admin")),
            "user": (info or {}).get("username"), "preview": v["preview"], "price": PRICE_LABEL,
            "billing": bool(os.environ.get("STRIPE_SECRET_KEY") and os.environ.get("STRIPE_PRICE_ID")),
            "stripe_mode": ("live" if "_live_" in os.environ.get("STRIPE_SECRET_KEY", "")[:9]
                            else "test" if "_test_" in os.environ.get("STRIPE_SECRET_KEY", "")[:9] else None),
            "tips": tip_options(),
            "member": is_pro_info(info) and not (info or {}).get("admin"),
            "pro_until": _iso((info or {}).get("pro_until")),
            "plan_status": (info or {}).get("plan_status"),
            "manage": bool((info or {}).get("stripe_customer")),
            "trial_days": TRIAL_DAYS,
            "trial_eligible": trial_eligible(info, request, v),
            "free_play_ids": sorted(set(by_day.values()))[-14:],
            "needs_password": bool((info or {}).get("needs_password"))}
    r = JSONResponse(body, headers={"Cache-Control": "private, no-store"})
    if info and tok and request.cookies.get(COOKIE) != tok:
        set_session_cookie(r, tok)
    return r


def set_session_cookie(resp, token):
    try:
        import auth as _auth
        age = int(_auth.SESSION_DAYS * 86400)
    except Exception:
        age = 60 * 86400
    resp.set_cookie(COOKIE, token, max_age=age, httponly=True, secure=True, samesite="lax", path="/")


def clear_session_cookie(resp):
    resp.delete_cookie(COOKIE, path="/")


# ------------------------------------------------------------- free trial
# One free week of Pro per account, no card: the fastest way to show what Pro
# is. Never for an account that has had Pro (paid, comped or a trial), and one
# per network per 90 days so it can't be farmed with throwaway accounts.
TRIAL_DAYS = 7
_TRIAL_PATH = "/data/pro_trials.json" if os.path.isdir("/data") else os.path.join(os.path.dirname(__file__), "pro_trials.json")


def _ip_key(request) -> str | None:
    try:
        import accounts
        ip = accounts._client_ip(request)
    except Exception:
        ip = None
    if not ip or ip == "?":
        return None
    salt = os.environ.get("TRIAL_SALT") or os.environ.get("PLAYS_BOT_KEY") or "ll-trial"
    return hashlib.sha256(f"{salt}|{ip}".encode()).hexdigest()[:20]


def _trials_load() -> dict:
    try:
        with open(_TRIAL_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _ip_used_trial(request) -> bool:
    k = _ip_key(request)
    if not k:
        return False
    ts = _trials_load().get(k)
    return bool(ts) and time.time() - float(ts) < 90 * 86400


def trial_eligible(info, request=None, v=None) -> bool:
    if not info or info.get("admin") or not paywall_on():
        return False
    if (v or {}).get("pro") or is_pro_info(info):
        return False
    if info.get("trial_used_at") or info.get("stripe_customer") or info.get("pro_until"):
        return False                                    # has had Pro in some form
    return not (request is not None and _ip_used_trial(request))


@router.post("/api/pro/trial")
def pro_trial(request: Request, authorization: str | None = Header(None)):
    tok = _token(request, authorization)
    info = user_info(tok)
    if not info:
        return JSONResponse({"error": "Create a free account first."}, status_code=401)
    if not trial_eligible(info, request):
        why = ("You already have Pro." if is_pro_info(info) else
               "The free week is one per person, and this account or network has used it. Pro is "
               + PRICE_LABEL + ", cancel anytime.")
        return JSONResponse({"error": why}, status_code=409)
    from models import User
    now = dt.datetime.utcnow()
    until = now + dt.timedelta(days=TRIAL_DAYS)
    with SessionLocal() as db:
        u = db.get(User, info["id"])
        if u is None or u.trial_used_at or u.pro_until or u.stripe_customer:
            return JSONResponse({"error": "The free week is one per account."}, status_code=409)
        u.trial_used_at, u.pro_until, u.plan_status = now, until, "trial"
        db.commit()
    k = _ip_key(request)
    if k:
        d = _trials_load()
        d[k] = time.time()
        d = {a: b for a, b in d.items() if time.time() - float(b) < 120 * 86400}
        try:
            with open(_TRIAL_PATH + ".tmp", "w") as f:
                json.dump(d, f)
            os.replace(_TRIAL_PATH + ".tmp", _TRIAL_PATH)
        except Exception as e:
            print(f"[paywall] trial save: {e}")
    _UCACHE.pop(tok, None)
    print(f"[paywall] trial started: {info.get('username')} until {until.isoformat()}")
    return {"ok": True, "pro_until": _iso(until), "days": TRIAL_DAYS}


@router.post("/api/pro/checkout")
def pro_checkout(request: Request, authorization: str | None = Header(None)):
    info = user_info(_token(request, authorization))
    if not info:
        return JSONResponse({"error": "Create a free account (or sign in) first, so Pro is tied to you."}, status_code=401)
    if is_pro_info(info) and not (info.get("plan_status") == "trial" and not info.get("admin")):
        return JSONResponse({"error": "You already have Pro."}, status_code=409)   # a free week can still subscribe
    price = os.environ.get("STRIPE_PRICE_ID", "").strip()
    if not price or not os.environ.get("STRIPE_SECRET_KEY"):
        return JSONResponse({"error": "Subscriptions open soon."}, status_code=503)
    data = {"mode": "subscription", "line_items[0][price]": price, "line_items[0][quantity]": "1",
            "success_url": f"{SITE}/?pro=welcome&cs={{CHECKOUT_SESSION_ID}}#plays", "cancel_url": f"{SITE}/#pro",
            "client_reference_id": str(info["id"]), "subscription_data[metadata][user_id]": str(info["id"]),
            "metadata[user_id]": str(info["id"]), "allow_promotion_codes": "true"}
    # (no custom_text: Stripe Managed Payments, on by default for this
    # account, rejects it and the whole checkout fails)
    if info.get("stripe_customer"):
        data["customer"] = info["stripe_customer"]
    elif info.get("email"):
        data["customer_email"] = info["email"]
    try:
        s = _stripe("POST", "/checkout/sessions", data)
        return {"url": s.get("url")}
    except Exception as e:
        if "customer" in data and "no such customer" in str(e).lower():
            # a customer id from test mode (or a deleted customer): start fresh
            data.pop("customer", None)
            if info.get("email"):
                data["customer_email"] = info["email"]
            _set_user(info["id"], None, stripe_customer=None, stripe_sub=None)
            try:
                s = _stripe("POST", "/checkout/sessions", data)
                return {"url": s.get("url")}
            except Exception as e2:
                e = e2
        # Stripe's own error text is for us, not the buyer
        print(f"[pro] checkout failed for {info.get('username')}: {e}")
        return JSONResponse({"error": "Checkout couldn't open just now. Please try again in a minute."}, status_code=502)


@router.post("/api/pro/portal")
def pro_portal(request: Request, authorization: str | None = Header(None)):
    info = user_info(_token(request, authorization))
    if not info or not info.get("stripe_customer"):
        return JSONResponse({"error": "No subscription on this account."}, status_code=404)
    try:
        s = _stripe("POST", "/billing_portal/sessions", {"customer": info["stripe_customer"], "return_url": f"{SITE}/#pro"})
        return {"url": s.get("url")}
    except Exception as e:
        print(f"[pro] portal failed for {info.get('username')}: {e}")
        return JSONResponse({"error": "Billing couldn't open just now. Please try again in a minute."}, status_code=502)


def _verify_sig(payload: bytes, header: str, secret: str, tolerance=600) -> bool:
    try:
        pairs = [x.split("=", 1) for x in header.split(",") if "=" in x]
        ts = int(dict(pairs).get("t", "0"))
        sigs = [v for k, v in pairs if k == "v1"]
        if abs(time.time() - ts) > tolerance:
            return False
        mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        return any(hmac.compare_digest(mac, s) for s in sigs)
    except Exception:
        return False


def _sync_subscription(sub_id, user_id=None, fallback=None):
    """Mirror the subscription's CURRENT state from Stripe (events can arrive
    late or out of order, so never trust an older payload over a fresh read).
    Access only ever comes from a subscription Stripe itself returns: even a
    correctly signed event can't grant Pro on its own say-so. If Stripe can't
    be reached the handler errors and Stripe retries the event later."""
    if not sub_id or not re.match(r"^sub_[A-Za-z0-9]+$", str(sub_id)):
        raise RuntimeError("bad subscription id")
    sub = _stripe("GET", f"/subscriptions/{sub_id}")
    return _apply_subscription(sub, user_id)


def _fulfill_session(sess):
    """A finished Checkout Session -> Pro for its account. Idempotent: called
    from the webhook AND when the buyer lands back on the site."""
    if sess.get("mode") != "subscription" or not sess.get("subscription"):
        return None
    if sess.get("status") != "complete" or sess.get("payment_status") not in ("paid", "no_payment_required"):
        return None
    uid = sess.get("client_reference_id") or (sess.get("metadata") or {}).get("user_id")
    return _sync_subscription(sess["subscription"], uid)


_SEEN_EVENTS: dict = {}


@router.post("/api/pro/webhook")
async def pro_webhook(request: Request, stripe_signature: str | None = Header(None)):
    """Stripe -> Line Logic. Verified against the raw body; every handler
    re-reads the subscription from Stripe, so duplicates and out-of-order
    deliveries can't leave an account in the wrong state."""
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    body = await request.body()
    if not secret or not stripe_signature or not _verify_sig(body, stripe_signature, secret):
        return JSONResponse({"error": "bad signature"}, status_code=400)
    ev = json.loads(body or b"{}")
    eid, typ, obj = ev.get("id"), ev.get("type"), ((ev.get("data") or {}).get("object") or {})
    if eid and eid in _SEEN_EVENTS:
        return {"ok": True, "duplicate": True}
    try:
        if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            who = _fulfill_session(obj)
            if who:
                print(f"[pro] subscribed: {who}")
        elif typ in ("customer.subscription.created", "customer.subscription.updated",
                     "customer.subscription.deleted", "customer.subscription.resumed",
                     "customer.subscription.paused"):
            who = _sync_subscription(obj.get("id"), None, fallback=obj)
            print(f"[pro] {typ}: {who}")
        elif typ in ("invoice.paid", "invoice.payment_succeeded", "invoice.payment_failed"):
            sid = obj.get("subscription") or (((obj.get("parent") or {}).get("subscription_details") or {}).get("subscription"))
            if sid:
                _sync_subscription(sid)
    except Exception as e:
        print(f"[pro] webhook {typ} failed: {e}")
        return JSONResponse({"error": "handler failed"}, status_code=500)     # Stripe retries
    if eid:
        if len(_SEEN_EVENTS) > 2000:
            _SEEN_EVENTS.clear()
        _SEEN_EVENTS[eid] = time.time()
    return {"ok": True}


@router.post("/api/pro/sync")
def pro_sync(payload: dict, request: Request, authorization: str | None = Header(None)):
    """The buyer just came back from Checkout: unlock now instead of waiting on
    the webhook. Only the account that started the session can claim it."""
    info = user_info(_token(request, authorization))
    sid = str((payload or {}).get("session_id") or "")
    if not info or not re.match(r"^cs_(test|live)_[A-Za-z0-9]{10,}$", sid):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        sess = _stripe("GET", f"/checkout/sessions/{sid}")
        if str(sess.get("client_reference_id") or "") != str(info["id"]):
            return JSONResponse({"error": "not found"}, status_code=404)
        _fulfill_session(sess)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502)
    _UCACHE.clear()
    v = user_info(_token(request, authorization))
    return {"pro": is_pro_info(v), "pro_until": _iso((v or {}).get("pro_until"))}


# ------------------------------------------------------------------- admin
def _admin(request: Request, authorization: str | None):
    """Admin routes take the bearer token only (not the cookie), so another
    site can't make a signed-in admin's browser call them."""
    a = (authorization or "").split()
    tok = a[1] if len(a) == 2 and a[0].lower() == "bearer" else None
    info = user_info(tok)
    return info if (info and info.get("admin")) else None


@router.post("/api/admin/comp")
def admin_comp(payload: dict, request: Request, authorization: str | None = Header(None)):
    """Admin: give (days>0) or take away (days=0) free Pro for an account."""
    if not _admin(request, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    name = str((payload or {}).get("username") or "").strip()
    try:
        days = max(0, min(3650, int((payload or {}).get("days") or 0)))
    except Exception:
        return JSONResponse({"error": "days must be a number"}, status_code=400)
    from models import User
    with SessionLocal() as db:
        u = db.query(User).filter(User.username == name).first()
        if not u:
            return JSONResponse({"error": "no such account"}, status_code=404)
        now = dt.datetime.utcnow()
        if days > 0:
            u.pro_until = max(u.pro_until or now, now) + dt.timedelta(days=days)
            u.plan_status = u.plan_status if u.stripe_sub else "comp"
        else:
            # days=0 takes Pro away now (a real subscription's next payment
            # turns it back on through the webhook)
            u.pro_until = now
            u.plan_status = "removed"
        db.commit()
        _UCACHE.clear()
        return {"ok": True, "username": u.username, "pro_until": _iso(u.pro_until), "status": u.plan_status}


def _unlinked_subs(linked: set) -> list:
    """Live Stripe subscriptions no account here points at (after the Dec 27,
    2026 database loss, every subscriber until they're linked again)."""
    if not os.environ.get("STRIPE_SECRET_KEY", "").strip():
        return []
    out = []
    try:
        for st in ("active", "trialing", "past_due"):
            j = _stripe("GET", f"/subscriptions?status={st}&limit=100&expand[]=data.customer")
            for sb in j.get("data") or []:
                c = sb.get("customer") or {}
                cid = c.get("id") if isinstance(c, dict) else c
                if cid in linked:
                    continue
                end = sb.get("current_period_end") or (((sb.get("items") or {}).get("data") or [{}])[0]
                                                        .get("current_period_end"))
                out.append({"customer": cid, "email": (c.get("email") if isinstance(c, dict) else None),
                            "name": (c.get("name") if isinstance(c, dict) else None), "status": st,
                            "until": _iso(dt.datetime.utcfromtimestamp(int(end))) if end else None})
    except Exception as e:
        out.append({"error": str(e)[:200]})
    return out


@router.post("/api/admin/link")
def admin_link(payload: dict, request: Request, authorization: str | None = Header(None)):
    """Admin: attach a Stripe customer's subscription to an account (after the
    database loss, subscribers who signed up again)."""
    if not _admin(request, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    name = str((payload or {}).get("username") or "").strip()
    cust = str((payload or {}).get("customer") or "").strip()
    if not re.match(r"^cus_[A-Za-z0-9]{6,}$", cust):
        return JSONResponse({"error": "customer id should look like cus_..."}, status_code=400)
    from models import User
    with SessionLocal() as db:
        u = db.query(User).filter(User.username == name).first()
        if not u:
            return JSONResponse({"error": "no such account"}, status_code=404)
        other = db.query(User).filter(User.stripe_customer == cust, User.id != u.id).first()
        if other:
            return JSONResponse({"error": f"already linked to {other.username}"}, status_code=409)
        uid = u.id
        u.stripe_customer = cust
        db.commit()
    try:
        j = _stripe("GET", f"/subscriptions?customer={cust}&status=all&limit=10")
        subs = j.get("data") or []
        rank = {"active": 0, "trialing": 1, "past_due": 2}
        subs.sort(key=lambda s: (rank.get(s.get("status"), 9), -(s.get("current_period_end") or 0)))
        if subs:
            _apply_subscription(subs[0], user_id=uid)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502)
    _UCACHE.clear()
    with SessionLocal() as db:
        u = db.query(User).filter(User.id == uid).first()
        return {"ok": True, "username": u.username, "pro_until": _iso(u.pro_until), "status": u.plan_status}


@router.post("/api/admin/reset-password")
def admin_reset_password(payload: dict, request: Request, authorization: str | None = Header(None)):
    """Admin: give an account a one-time temporary password (for someone whose
    account came back after the Dec 27, 2026 loss without its password and who
    isn't signed in anywhere). Their other sessions are signed out."""
    if not _admin(request, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    import secrets
    import auth as _auth
    from models import AuthSession, User
    name = str((payload or {}).get("username") or "").strip()
    with SessionLocal() as db:
        u = db.query(User).filter(User.username == name).first()
        if not u:
            return JSONResponse({"error": "no such account"}, status_code=404)
        temp = "-".join(secrets.token_hex(2) for _ in range(3))
        u.pw_hash = _auth.hash_password(temp); u.pw_salt = ""
        db.query(AuthSession).filter(AuthSession.user_id == u.id).delete()
        db.commit()
    _UCACHE.clear()
    return {"ok": True, "username": name, "temp_password": temp}


@router.get("/api/admin/members")
def admin_members(request: Request, authorization: str | None = Header(None)):
    """Admin: accounts, Pro members (paid or comped) and when each runs out."""
    if not _admin(request, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    from models import User
    now = dt.datetime.utcnow()
    with SessionLocal() as db:
        rows = db.query(User).filter(User.pro_until.isnot(None)).order_by(User.pro_until.desc()).all()
        total = db.query(User).count()
        members = [{"username": u.username, "status": u.plan_status, "active": bool(u.pro_until and u.pro_until > now),
                    "pro_until": _iso(u.pro_until), "paid": bool(u.stripe_sub), "customer": u.stripe_customer}
                   for u in rows]
        by = {}
        for m in members:
            k = ("paying" if m["paid"] and m["active"] and m["status"] in ("active", "trialing") else
                 "free_trial" if m["active"] and m["status"] == "trial" and not m["paid"] else
                 "past_due" if m["status"] == "past_due" else
                 "comped" if m["active"] and not m["paid"] else
                 "ended" if not m["active"] else (m["status"] or "other"))
            by[k] = by.get(k, 0) + 1
        mode = ("test" if "_test_" in os.environ.get("STRIPE_SECRET_KEY", "")[:9] else "live")
        linked = {u.stripe_customer for u in rows if u.stripe_customer}
        return {"accounts": total, "unlinked": _unlinked_subs(linked), "active": sum(1 for m in members if m["active"]), "by_status": by,
                "stripe_dash": "https://dashboard.stripe.com/" + ("test/" if mode == "test" else "") + "customers/",
                "paying": sum(1 for m in members if m["active"] and m["paid"]),
                "mrr_usd": 10 * sum(1 for m in members if m["active"] and m["paid"] and m["status"] in ("active", "past_due")),
                "members": members}


@router.get("/api/pro/view")
def pro_view(mode: str = "free"):
    """Preview switch: /api/pro/view?mode=free shows the site as a free visitor
    sees it; mode=pro goes back."""
    r = RedirectResponse("/", status_code=302)
    if mode == "free":
        r.set_cookie("ll_view", "free", max_age=86400, samesite="lax", secure=True, path="/")
    else:
        r.delete_cookie("ll_view", path="/")
    return r


# ---------------------------------------------------------------- push
def push_pro_users(db) -> set:
    """user ids with Pro right now (admins included)."""
    from models import User
    now = dt.datetime.utcnow()
    ids = {u.id for u in db.query(User).filter(User.pro_until.isnot(None), User.pro_until > now).all()}
    names = admin_names()
    if names:
        ids |= {u.id for u in db.query(User).all() if (u.username or "").lower() in names}
    return ids


def request_user_id(request: Request | None):
    info = user_info(_token(request)) if request is not None else None
    return (info or {}).get("id")
