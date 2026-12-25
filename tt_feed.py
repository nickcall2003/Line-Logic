"""tt_feed.py — table tennis matches, set scores, live scores and lines.

Source: BetsAPI's table tennis Events package (env BETSAPI_TOKEN). Two leagues
to start with: TT Elite Series and Czech Liga Pro. Nothing runs, and the page
stays out of the menu, until the token is set.

Two background threads:
  live      in-play scores (every 15s while someone is looking, else once a
            minute), the schedule, today's finals, and lines for matches about
            to start
  history   walks back one day at a time until TT_BACKFILL_DAYS (3 years) are in,
            newest first, so the page is useful within minutes. It resumes where
            it stopped after a redeploy and yields to the live thread.

The plan allows 3,600 requests an hour; the limiter stays under 3,300.
"""
from __future__ import annotations

import collections
import datetime as dt
import os
import threading
import time

BASE = "https://api.b365api.com"
SPORT = 92
LEAGUES = {29128: "TT Elite Series", 22742: "Czech Liga Pro"}
HOURLY = 3300
HISTORY_CEILING = 2500             # history stops asking once this many went out in the last hour
HISTORY_RESERVE = 900              # and leaves this many of the feed\'s own hourly count
BACKFILL_DAYS = int(os.environ.get("TT_BACKFILL_DAYS", "1096") or 1096)

LIVE: dict = {}                    # match id -> parsed in-play match
_live_lock = threading.Lock()
_calls = collections.deque()
_call_lock = threading.Lock()
_last_call = [0.0]
_seen_view = [0.0]
_started = False
STATUS = {"error": None, "error_at": None, "last_ok": None, "last_live": None, "last_final": None, "remaining": None}


class FeedError(Exception):
    pass


def token():
    return (os.environ.get("BETSAPI_TOKEN") or os.environ.get("BETSAPI_KEY") or "").strip()


def touch():
    """Someone is on the page: poll live scores faster for a few minutes."""
    _seen_view[0] = time.time()


def _used_last_hour():
    cut = time.time() - 3600
    while _calls and _calls[0] < cut:
        _calls.popleft()
    return len(_calls)


def _slot(history=False):
    """Wait for room in the hourly allowance; never two calls inside 0.2s."""
    while True:
        with _call_lock:
            used = _used_last_hour()
            cap = HISTORY_CEILING if history else HOURLY
            # A restart forgets what we already sent, the feed doesn't: history
            # leaves the last of the hour's allowance to live scores.
            if history and STATUS.get("remaining") is not None and STATUS["remaining"] < HISTORY_RESERVE \
                    and time.time() - STATUS.get("remaining_at", 0) < 300:
                cap = 0
            gap = 0.2 - (time.time() - _last_call[0])
            if used < cap and gap <= 0:
                _calls.append(time.time())
                _last_call[0] = time.time()
                return
        time.sleep(max(0.05, gap) if used < cap else 20)


def _get(path, history=False, **params):
    import httpx
    tok = token()
    if not tok:
        raise FeedError("no token")
    last = "no answer"
    for attempt in range(3):
        _slot(history)
        try:
            r = httpx.get(BASE + path, params={**params, "token": tok}, timeout=20.0)
        except Exception as e:
            last = type(e).__name__          # never the URL: it carries the token
            time.sleep(1.5 * (attempt + 1))
            continue
        rem = r.headers.get("X-RateLimit-Remaining")
        if rem and rem.isdigit():
            STATUS["remaining"], STATUS["remaining_at"] = int(rem), time.time()
        if r.status_code == 429:
            last = "rate limited"
            time.sleep(30)
            continue
        try:
            d = r.json()
        except Exception:
            last = f"http {r.status_code}"
            time.sleep(1.5 * (attempt + 1))
            continue
        if d.get("success") == 1:
            STATUS["last_ok"] = time.time()
            STATUS["error"] = None
            return d
        last = str(d.get("error") or f"http {r.status_code}")[:80].replace(tok, "***")
        if last in ("AUTHORIZE_FAILED", "PERMISSION_DENIED"):
            break
        time.sleep(1.5 * (attempt + 1))
    STATUS["error"], STATUS["error_at"] = last, time.time()
    raise FeedError(last)


# ------------------------------------------------------------------- parsing
def _int(v, d=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def set_done(x, y):
    """A finished set: first to 11, two clear."""
    hi, lo = max(x, y), min(x, y)
    return (hi == 11 and lo <= 9) or (hi > 11 and hi - lo == 2)


def parse_event(e):
    """Feed event -> flat dict, or None when it isn't a match we carry."""
    if str(e.get("sport_id") or SPORT) != str(SPORT):
        return None
    lg = _int((e.get("league") or {}).get("id"))
    if lg not in LEAGUES:
        return None
    h, a = e.get("home") or {}, e.get("away") or {}
    mid, pa, pb, ts = _int(e.get("id")), _int(h.get("id")), _int(a.get("id")), _int(e.get("time"))
    if not (mid and pa and pb and ts) or pa == pb:
        return None
    raw = e.get("scores") or {}
    sets = []
    for k in sorted(raw, key=lambda k: _int(k, 99)):
        s = raw[k] or {}
        sets.append((_int(s.get("home")), _int(s.get("away"))))
    st = _int(e.get("time_status"))
    ssa = ssb = None
    ss = str(e.get("ss") or "")
    if ss.count("-") == 1 and "," not in ss:
        x, y = ss.split("-")
        if x.strip().isdigit() and y.strip().isdigit():
            ssa, ssb = int(x), int(y)
    done = [s for s in sets if set_done(*s)]
    sa = sum(1 for s in done if s[0] > s[1])
    sb = len(done) - sa
    cur = next((s for s in sets if not set_done(*s)), None) if st == 1 else None
    out = {"id": mid, "ts": ts, "lg": lg, "a": pa, "b": pb, "an": str(h.get("name") or "?")[:80],
           "bn": str(a.get("name") or "?")[:80], "st": st, "sa": sa, "sb": sb,
           "sc": " ".join(f"{x}-{y}" for x, y in done), "cur": list(cur) if cur else None, "ok": False}
    if st == 3:
        # every set present and adding up to the reported result (best of 5)
        out["ok"] = max(sa, sb) == 3 and len(done) == len([s for s in sets if s != (0, 0)]) and \
            (ssa is None or (ssa, ssb) == (sa, sb))
        if not out["ok"]:
            out["sc"] = ""
            if ssa is not None:
                out["sa"], out["sb"] = ssa, ssb
    return out


# ------------------------------------------------------------------- storage
def _insert():
    from db import engine
    if engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


def save(rows):
    """Upsert matches and the players in them. A stored set score is never
    replaced by an empty one."""
    from sqlalchemy import case, func
    from db import SessionLocal
    from models import TTMatch, TTPlayer
    rows = list({r["id"]: r for r in rows if r}.values())
    if not rows:
        return 0
    insert = _insert()
    names = {}
    for r in rows:
        names[r["a"]] = r["an"]
        names[r["b"]] = r["bn"]
    with SessionLocal() as db:
        pl = [{"id": k, "name": v} for k, v in names.items()]
        for i in range(0, len(pl), 200):
            q = insert(TTPlayer).values(pl[i:i + 200])
            db.execute(q.on_conflict_do_update(index_elements=["id"], set_={"name": q.excluded.name}))
        cols = ("id", "ts", "lg", "a", "b", "st", "sa", "sb", "sc")
        for i in range(0, len(rows), 60):
            part = [{**{c: r[c] for c in cols}, "tries": 0} for r in rows[i:i + 60]]
            for p in part:
                if p["st"] in (1, 2):              # live scores live in memory only
                    p["st"], p["sa"], p["sb"], p["sc"] = 0, 0, 0, ""
            q = insert(TTMatch).values(part)
            x = q.excluded
            keep = (func.length(TTMatch.sc) > 0) & (func.length(x.sc) == 0)
            db.execute(q.on_conflict_do_update(index_elements=["id"], set_={
                "ts": x.ts, "lg": x.lg, "a": x.a, "b": x.b,
                "st": case((keep, TTMatch.st), else_=x.st),
                "sa": case((keep, TTMatch.sa), else_=x.sa),
                "sb": case((keep, TTMatch.sb), else_=x.sb),
                "sc": case((keep, TTMatch.sc), else_=x.sc)}))
        db.commit()
    return len(rows)


def _state(k, v=None):
    from db import SessionLocal
    from models import TTState
    with SessionLocal() as db:
        r = db.get(TTState, k)
        if v is None:
            return r.v if r else None
        if r:
            r.v = str(v)
        else:
            db.add(TTState(k=k, v=str(v)))
        db.commit()
    return v


def _fill_sets(rows, history=False):
    """Finals the list sent without usable set scores: look them up, 10 a call."""
    need = [r for r in rows if r and r["st"] == 3 and not r["ok"] and max(r["sa"], r["sb"]) in (0, 3)]
    got = {}
    for i in range(0, len(need), 10):
        ids = ",".join(str(r["id"]) for r in need[i:i + 10])
        try:
            d = _get("/v1/event/view", history=history, event_id=ids)
        except FeedError:
            continue
        for e in d.get("results") or []:
            p = parse_event(e)
            if p and p["ok"]:
                got[p["id"]] = p
    return [got.get(r["id"], r) if r else r for r in rows]


def fetch_ended(lg, day, history=False, stop_ids=None):
    """Every final for one league on one UTC day. With stop_ids, stops at the
    first page that holds nothing new."""
    out, page = [], 1
    while page <= 12:
        d = _get("/v3/events/ended", history=history, sport_id=SPORT, league_id=lg, day=day.strftime("%Y%m%d"), page=page)
        res = d.get("results") or []
        rows = [p for p in (parse_event(e) for e in res) if p]
        fresh = [r for r in rows if not stop_ids or r["id"] not in stop_ids]
        out += fresh
        pg = d.get("pager") or {}
        per, tot = _int(pg.get("per_page"), 50) or 50, _int(pg.get("total"))
        if not res or page * per >= tot or (stop_ids is not None and not fresh):
            break
        page += 1
    return _fill_sets(out, history)


# ------------------------------------------------------------------- live
_finals = set()                    # ids already stored as finals, this process
_misses: dict = {}                 # finals the feed keeps sending without set scores
_VER = [0]                         # bumps when stored finals change


def finals_version():
    return _VER[0]


def poll_live():
    res = []
    for page in range(1, 6):                 # every table tennis league worldwide shares this list
        d = _get("/v3/events/inplay", sport_id=SPORT, page=page)
        got = d.get("results") or []
        res += got
        pg = d.get("pager") or {}
        if not got or page * (_int(pg.get("per_page"), 50) or 50) >= _int(pg.get("total")):
            break
    now = time.time()
    rows = list({p["id"]: p for p in (parse_event(e) for e in res) if p and p["st"] == 1}.values())
    STATUS["inplay"] = (len(res), len(rows))
    with _live_lock:
        new = [p for p in rows if p["id"] not in LIVE]
        gone = [m for m in LIVE if m not in {p["id"] for p in rows}]
        for p in rows:
            p["at"] = now
            LIVE[p["id"]] = p
        ended = [LIVE.pop(m) for m in gone]
    if new:
        save(new)
    if ended:
        # off the live list: get the finals straight away
        got = _fill_sets([{**p, "st": 3, "ok": False, "sa": 0, "sb": 0} for p in ended])
        good = [g for g in got if g.get("ok")]
        if good:
            save(good)
            _finals.update(g["id"] for g in good)
            _VER[0] += 1
            _on_finals([g["id"] for g in good])
    STATUS["last_live"] = now
    return len(rows)


def poll_schedule():
    rows = []
    horizon = time.time() + 20 * 3600
    for lg in LEAGUES:
        for page in range(1, 9):
            d = _get("/v3/events/upcoming", sport_id=SPORT, league_id=lg, page=page)
            res = d.get("results") or []
            got = [p for p in (parse_event(e) for e in res) if p]
            rows += got
            pg = d.get("pager") or {}
            if not res or page * (_int(pg.get("per_page"), 50) or 50) >= _int(pg.get("total")) or \
                    (got and max(p["ts"] for p in got) > horizon):
                break
    save(rows)
    return len(rows)


def poll_finals():
    today = dt.datetime.now(dt.timezone.utc).date()
    days = [today] if dt.datetime.now(dt.timezone.utc).hour >= 3 else [today - dt.timedelta(days=1), today]
    n = 0
    for lg in LEAGUES:
        for day in days:
            rows = [r for r in fetch_ended(lg, day, stop_ids=_finals)]
            if rows:
                save(rows)
                ok = [r["id"] for r in rows if r["ok"] or r["st"] != 3]
                for r in rows:
                    if not r["ok"] and r["st"] == 3:       # three looks, then let it go
                        _misses[r["id"]] = _misses.get(r["id"], 0) + 1
                        if _misses[r["id"]] >= 3:
                            _finals.add(r["id"])
                _finals.update(ok)
                n += len(rows)
                _on_finals(ok)
    if n:
        _VER[0] += 1
    STATUS["last_final"] = time.time()
    return n


def _fl(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse_odds(d):
    """Last prices posted before the first point, from A's side."""
    odds = (d.get("results") or {}).get("odds") or {}

    def pre(key, *cols):
        for r in odds.get(f"{SPORT}_{key}") or []:            # newest first
            if str(r.get("ss") or "").strip() not in ("", "0-0") or r.get("time_str"):
                continue
            vals = [_fl(r.get(c)) for c in cols]
            if all(v is not None for v in vals) and all(vals[i] > 1 for i, c in enumerate(cols) if c.endswith("_od")):
                return vals
        return None
    out = {}
    ml = pre(1, "home_od", "away_od")
    if ml:
        out["ml_a"], out["ml_b"] = ml
    sp = pre(2, "home_od", "handicap", "away_od")
    if sp:
        out["hcp_a"], out["hcp"], out["hcp_b"] = sp
    to = pre(3, "over_od", "handicap", "under_od")
    if to:
        out["tot_o"], out["tot"], out["tot_u"] = to
    return out


def poll_odds(limit=30):
    """Lines for matches starting inside two hours, refreshed every 15 minutes."""
    from sqlalchemy import or_
    from db import SessionLocal
    from models import TTMatch as M
    now = int(time.time())
    with SessionLocal() as db:
        ids = [r[0] for r in db.query(M.id).filter(
            M.st == 0, M.ts > now, M.ts < now + 7200,
            or_(M.odds_at.is_(None), M.odds_at < now - 900)).order_by(M.ts).limit(limit).all()]
    for mid in ids:
        try:
            o = parse_odds(_get("/v2/event/odds", event_id=mid, odds_market="1,2,3"))
        except FeedError:
            o = {}
        with SessionLocal() as db:
            m = db.get(M, mid)
            if m:
                for k, v in o.items():
                    setattr(m, k, v)
                m.odds_at = int(time.time())
                db.commit()
    if ids:
        try:
            import tt_model
            tt_model.log_reads(ids)
        except Exception as e:
            print(f"[tt] private reads skipped: {type(e).__name__}: {e}")
    return len(ids)


ODDS_BACK_DAYS = 45


def _odds_history_loop():
    """Closing lines for recent finals, newest first, so predictions can be
    graded against the book. Runs on whatever calls live scores leave over."""
    from db import SessionLocal
    from models import TTMatch as M
    time.sleep(60)
    while True:
        try:
            if history_from()[1]:
                time.sleep(300)                # the match history goes first
                continue
            floor = int(time.time()) - ODDS_BACK_DAYS * 86400
            with SessionLocal() as db:
                ids = [r[0] for r in db.query(M.id).filter(M.st == 3, M.sc != "", M.odds_at.is_(None), M.ts > floor)
                       .order_by(M.ts.desc()).limit(40).all()]
            if not ids:
                time.sleep(1800)
                continue
            for mid in ids:
                o = parse_odds(_get("/v2/event/odds", history=True, event_id=mid, odds_market="1,2,3"))
                with SessionLocal() as db:
                    m = db.get(M, mid)
                    if m:
                        for k, v in o.items():
                            setattr(m, k, v)
                        m.odds_at = int(time.time())
                        db.commit()
                STATUS["odds_back"] = STATUS.get("odds_back", 0) + 1
        except FeedError as e:
            print(f"[tt] past lines: {e}")
            time.sleep(300)
        except Exception as e:
            print(f"[tt] past lines: {type(e).__name__}: {e}")
            time.sleep(60)


def _on_finals(ids):
    try:
        import tt_model
        tt_model.grade(ids)
    except Exception as e:
        print(f"[tt] private grading skipped: {type(e).__name__}: {e}")


def _live_loop():
    due = {"live": 0.0, "sched": 0.0, "finals": 0.0, "odds": 0.0}
    backoff = 0
    while True:
        now = time.time()
        watching = now - _seen_view[0] < 240
        try:
            if now >= due["live"]:
                poll_live()
                due["live"] = time.time() + (15 if watching else 60)
            if now >= due["sched"]:
                poll_schedule()
                due["sched"] = time.time() + 900
            if now >= due["finals"]:
                poll_finals()
                due["finals"] = time.time() + 300
            if now >= due["odds"]:
                poll_odds()
                due["odds"] = time.time() + 60
            backoff = 0
        except FeedError as e:
            backoff = min(600, (backoff or 15) * 2)
            print(f"[tt] feed: {e}; next try in {backoff}s")
            time.sleep(backoff)
        except Exception as e:
            print(f"[tt] live loop: {type(e).__name__}: {e}")
            time.sleep(20)
        time.sleep(2)


def history_from():
    """(oldest day every league is loaded back to, still loading?)"""
    got = [_state(f"back:{lg}") for lg in LEAGUES]
    if not all(got):
        return None, True
    day = max(got)
    stop = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=BACKFILL_DAYS)
    return day, dt.date.fromisoformat(day) > stop + dt.timedelta(days=1)


def _history_loop():
    time.sleep(25)
    end = dt.datetime.now(dt.timezone.utc).date()
    stop = end - dt.timedelta(days=BACKFILL_DAYS)
    fails = 0
    while True:
        busy = False
        for lg in LEAGUES:
            k = f"back:{lg}"
            try:
                cur = _state(k)
                day = dt.date.fromisoformat(cur) if cur else end
                if day <= stop:
                    continue
                busy = True
                day = day - dt.timedelta(days=1)
                rows = fetch_ended(lg, day, history=True)
                save(rows)
                _state(k, day.isoformat())
                fails = 0
                if (end - day).days % 5 == 0:
                    _VER[0] += 1
            except FeedError as e:
                fails += 1
                time.sleep(min(900, 30 * fails))
            except Exception as e:
                fails += 1
                print(f"[tt] history {lg}: {type(e).__name__}: {e}")
                time.sleep(min(900, 30 * fails))
        if not busy:
            _VER[0] += 1
            _gap_days(end)
            print("[tt] history complete")
            return


def _gap_days(end):
    """Days the server was down for: re-read the last week once per boot."""
    for lg in LEAGUES:
        for i in range(1, 8):
            try:
                save(fetch_ended(lg, end - dt.timedelta(days=i), history=True))
            except Exception:
                pass


def start():
    global _started
    if _started:
        return
    if not token():
        print("[tt] BETSAPI_TOKEN not set: table tennis is off")
        return
    _started = True
    threading.Thread(target=_live_loop, daemon=True).start()
    threading.Thread(target=_history_loop, daemon=True).start()
    threading.Thread(target=_odds_history_loop, daemon=True).start()
    import tt_model
    threading.Thread(target=tt_model.run_forever, daemon=True).start()
    print("[tt] table tennis feed started")
