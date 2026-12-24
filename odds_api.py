"""
The Odds API integration (the-odds-api.com) for real sportsbook lines.

Honest scope notes:
- FREE tier gives live/upcoming odds. We capture the line when a pick is first
  seen ("opening" we record) and refresh toward game time. The latest pre-game
  line is used as a CLOSING proxy.
- TRUE historical closing odds is a PAID endpoint. Without it, CLV is computed
  against our best available near-close line, and we label it as such rather
  than implying a verified official close.
- Quota is limited (free ~500 req/month), so every call is cached hard and we
  fetch one combined request (h2h) per league per refresh.

Set ODDS_API_KEY in the environment to enable. With no key, everything degrades
to the model's own fair odds and the betting metrics show as "needs odds key".
"""
import os
import time
import datetime as dt

API_KEY = os.environ.get("ODDS_API_KEY", "").strip()
BASE = "https://api.the-odds-api.com/v4"

# --- quota governor -------------------------------------------------------
# Free tier is ~500 requests/MONTH. We enforce a hard DAILY ceiling so traffic
# spikes can never drain the month, and we also obey the live remaining-count
# header the API returns. Tennis is split per-tournament (each its own sport
# key), so it is the heaviest consumer; the ceiling keeps it safe.
_DAILY_MAX = int(os.environ.get("ODDS_DAILY_MAX", "30"))   # requests/day, all sports
_MIN_REMAINING = 20    # stop calling if the API says this few are left this month
# Persist across restarts on the /data volume: every deploy used to reset the
# daily counter AND empty the odds cache, so a day of deploys re-bought the same
# lines several times over and tripped the monthly pace guard.
_DATA = "/data" if os.path.isdir("/data") else "."
_SPEND_FILE = os.path.join(_DATA, "odds_spend.json")
try:
    import json as _j0
    with open(_SPEND_FILE) as _f0:
        _spend = _j0.load(_f0) or {"day": None, "count": 0}
except Exception:
    _spend = {"day": None, "count": 0}


def _spend_save():
    try:
        import json as _j1
        with open(_SPEND_FILE, "w") as f:
            _j1.dump(_spend, f)
    except Exception:
        pass

# --- attributed credit accounting ----------------------------------------
# The Odds API bills CREDITS = markets x regions per request, so a props call
# (4 markets) costs 4, a game-odds call (h2h+spreads+totals) costs 3, a tennis
# h2h call costs 1. We attribute every paid call to a category and persist the
# running monthly total, so "where did the 20k credits go?" is answerable
# instead of guessed. Best-effort file; survives restarts, resets each month.
import json as _json
_USAGE_FILE = os.environ.get("ODDS_USAGE_FILE", os.path.join(_DATA, "odds_usage.json"))
_usage = {}


def _usage_load():
    global _usage
    try:
        with open(_USAGE_FILE) as f:
            _usage = _json.load(f) or {}
    except Exception:
        _usage = {}


def _usage_save():
    try:
        with open(_USAGE_FILE, "w") as f:
            _json.dump(_usage, f)
    except Exception:
        pass


_usage_load()


def _charge(category, credits=1):
    """Count one API request against the daily cap AND attribute its credit cost
    (markets x regions) to a category for the month, so usage is observable."""
    _spend["count"] = _spend.get("count", 0) + 1
    _spend_save()
    try:
        mkey = dt.date.today().strftime("%Y-%m")
        u = _usage.setdefault(mkey, {})
        u[category] = u.get(category, 0) + int(credits)
        u["_total"] = u.get("_total", 0) + int(credits)
        u["_requests"] = u.get("_requests", 0) + 1
        _usage_save()
    except Exception:
        pass


def usage(month=None):
    """Per-category credit spend for a month (default current). The Odds API's
    own x-requests-used is the source of truth for the monthly total; this is the
    breakdown of where our calls went."""
    mkey = month or dt.date.today().strftime("%Y-%m")
    return {"month": mkey, "by_category": _usage.get(mkey, {}),
            "months_tracked": sorted(_usage.keys()),
            "api_used": _quota.get("used"), "api_remaining": _quota.get("remaining")}


# Monthly pace governor: spread the plan evenly across the month so a busy
# early stretch can't drain the whole quota in two weeks. If the API says we've
# already used more than today's pro-rated share (plus slack), hold paid calls
# until the pace catches up. ODDS_MONTHLY_PLAN = your plan's monthly credits.
_MONTHLY_PLAN = int(os.environ.get("ODDS_MONTHLY_PLAN", "20000"))
_PACE_SLACK = float(os.environ.get("ODDS_PACE_SLACK", "1.35"))  # allow 35% ahead (the daily cap bounds the month)
_PACE_HEADROOM = float(os.environ.get("ODDS_PACE_HEADROOM", "0.08"))  # but never more than 8% of the plan ahead


def _over_pace():
    """True when month-to-date spend is running ahead of an even daily pace."""
    if _MONTHLY_PLAN <= 0:
        return False
    try:
        used = int(_quota.get("used") or 0)
    except (ValueError, TypeError):
        return False
    if used <= 0:
        return False
    import calendar
    today = dt.date.today()
    dim = calendar.monthrange(today.year, today.month)[1]
    # allowance through END of today, with slack
    # Fixed headroom (a share of the plan), not a multiplier: 35% ahead of an
    # even pace let December 2026 reach the full 20,000 credits by the 23rd and
    # leave nothing for tennis's season start. 8% of the plan ahead of pace is
    # enough for a heavy slate without draining the month early.
    share = today.day / dim
    target = min(_MONTHLY_PLAN * share * _PACE_SLACK, _MONTHLY_PLAN * (share + _PACE_HEADROOM))
    return used > target


_QUOTA_STALE = int(os.environ.get("ODDS_QUOTA_STALE", "1800"))  # re-probe live quota every 30m
_last_probe = {"ts": 0.0}


def _quota_ok():
    today = dt.date.today().isoformat()
    if _spend["day"] != today:
        _spend["day"] = today
        _spend["count"] = 0
    if _spend["count"] >= _DAILY_MAX:
        return False
    # Self-heal: periodically let ONE call through to re-learn the live quota,
    # even if our last snapshot said we were out. Without this, a stale
    # remaining=0 (e.g. carried over from before a monthly plan reset) deadlocks
    # fetching forever — a blocked call never hits the API, so the snapshot is
    # never refreshed and the governor never notices the credits came back.
    if time.time() - _last_probe["ts"] > _QUOTA_STALE:
        _last_probe["ts"] = time.time()
        return True
    rem = _quota.get("remaining")
    try:
        if rem is not None and int(rem) <= _MIN_REMAINING:
            return False
    except (ValueError, TypeError):
        pass
    if _over_pace():
        return False
    return True


def _spend_one():
    _spend["count"] = _spend.get("count", 0) + 1
    _spend_save()

SPORT_KEY = {
    "mlb": "baseball_mlb",
    "ufc": "mma_mixed_martial_arts",
    "nba": "basketball_nba",
    "wnba": "basketball_wnba",
    "nfl": "americanfootball_nfl",
    "nhl": "icehockey_nhl",
    "ncaaf": "americanfootball_ncaaf",
    "ncaab": "basketball_ncaab",
    "ncaabb": "baseball_ncaa",
    # Note: women's college basketball (wncaab) has no market on The Odds API,
    # so it is intentionally omitted and stays model-only. The active-season
    # gate below means a missing/inactive key never costs a quota call anyway.
}

# Tennis is split into per-tournament sport keys (e.g. tennis_atp_french_open).
# We discover the currently-active ones from /sports, cache that list for a day,
# then pull h2h for each. Heavily throttled to protect the monthly quota.
_tennis_keys_cache = {"ts": 0.0, "keys": []}
_TENNIS_KEYS_TTL = 12 * 3600     # refresh active-tournament list twice a day

# Minor-tour tennis (ITF / Challenger / Futures / qualifiers) is the heaviest
# consumer of the odds quota — each is its own per-tournament sport key. We skip
# fetching market odds for them so the monthly budget goes to the main tours.
# Configurable: ODDS_SKIP_TENNIS is a comma-separated list of substrings to drop.
_SKIP_TENNIS = tuple(t.strip().lower() for t in os.environ.get(
    "ODDS_SKIP_TENNIS", "challenger,itf,futures,qual").split(",") if t.strip())


def _is_minor_tennis(key):
    k = (key or "").lower()
    return any(t in k for t in _SKIP_TENNIS)
_TENNIS_ODDS_TTL = 6 * 3600      # odds per tournament refreshed every 6h
_tennis_odds_cache = {}          # sport_key -> (ts, {match_key: odds})

_cache = {}        # sport -> (ts, {match_key: {...odds...}})
_TTL = int(os.environ.get("ODDS_TTL_SECONDS", "2700"))   # 45 min; protects the monthly quota
# Game lines barely move over 45 min, but game-odds is pulled from many routes
# (board warmer, capper, promo). At 3 credits/call x many sports, a short TTL was
# a top credit drain. ODDS_TTL_SECONDS tunes it; raise to spend less.
_quota = {"remaining": None, "used": None}

# In-season ("active") sport keys, from the free /sports list. Used to avoid
# spending a paid odds call on an off-season league (e.g. college football in
# June). Refreshed twice a day; /sports does not count against the quota.
_active_cache = {"ts": 0.0, "keys": set()}
_ACTIVE_TTL = 12 * 3600


def enabled():
    return bool(API_KEY)


def _norm(name):
    return "".join(c for c in (name or "").lower() if c.isalnum())


def american_from_decimal(dec):
    try:
        dec = float(dec)
    except (TypeError, ValueError):
        return None
    if dec <= 1.0:
        return None
    if dec >= 2.0:
        return round((dec - 1) * 100)
    return round(-100 / (dec - 1))


def _active_sport_keys():
    """Set of in-season sport keys from /sports (all=false). This endpoint is
    free (does NOT count against the quota), so we use it to skip a paid odds
    call on a league that isn't currently offered. If the list can't be
    fetched we return whatever we last had (and get_odds will simply proceed)."""
    if not API_KEY:
        return set()
    if time.time() - _active_cache["ts"] < _ACTIVE_TTL and _active_cache["keys"]:
        return _active_cache["keys"]
    try:
        import httpx
        r = httpx.get(f"{BASE}/sports", params={"apiKey": API_KEY, "all": "false"}, timeout=6)
        r.raise_for_status()
        keys = {s.get("key") for s in r.json() if s.get("active")}
    except Exception as e:
        print(f"[odds] active-sport list failed: {e}")
        return _active_cache["keys"]
    if keys:
        _active_cache["ts"] = time.time()
        _active_cache["keys"] = keys
    return keys


def get_odds(sport: str):
    """
    Return {match_key: {home, away, h2h:{home_team, away_team, prices...},
    spread, total, books, fetched}} for a league. match_key is
    norm(home)+'|'+norm(away). Cached; quota-aware. Empty dict if no key.
    """
    if not API_KEY or sport not in SPORT_KEY:
        return {}
    c = _cache.get(sport)
    if c is None:
        c = _disk_get(sport)
        if c:
            _cache[sport] = c
    if c and time.time() - c[0] < _TTL:
        return c[1]
    if not _quota_ok():
        return _cache.get(sport, (0, {}))[1]   # serve last cache; protect quota
    # Don't spend a paid call on an off-season / unoffered league. The /sports
    # check is free; if it says this league isn't active right now, cache empty
    # briefly and bail. (When the season starts it reappears and we resume.)
    active = _active_sport_keys()
    if active and SPORT_KEY[sport] not in active:
        _cache[sport] = (time.time(), {})
        return {}
    url = f"{BASE}/sports/{SPORT_KEY[sport]}/odds"
    params = {"regions": "us", "markets": "h2h,spreads,totals",
              "oddsFormat": "american", "apiKey": API_KEY}
    try:
        import httpx
        r = httpx.get(url, params=params, timeout=6)
        _charge("game_odds", 3)   # h2h + spreads + totals x 1 region
        _quota["remaining"] = r.headers.get("x-requests-remaining")
        _quota["used"] = r.headers.get("x-requests-used")
        r.raise_for_status()
        games = r.json()
    except Exception as e:
        print(f"[odds] {sport} fetch failed: {e}")
        return _cache.get(sport, (0, {}))[1]

    out = {}
    for g in games:
        home, away = g.get("home_team"), g.get("away_team")
        if not home or not away:
            continue
        key = _norm(home) + "|" + _norm(away)
        ml = {}          # team -> american price (consensus = median later)
        spreads = {}
        spread_px = {}   # team -> [(point, price)] so juice can be captured too
        totals = {}
        total_px = {}    # 'over'/'under' -> [(point, price)]
        best_ml = {}     # team -> (price, book_title)  — best (highest) available
        best_sp = {}     # team -> (point, price, book_title) — most favorable line
        books = 0
        for bk in g.get("bookmakers", []) or []:
            books += 1
            bk_title = bk.get("title") or bk.get("key") or "book"
            for mkt in bk.get("markets", []) or []:
                mkey = mkt.get("key")
                for oc in mkt.get("outcomes", []) or []:
                    nm = oc.get("name")
                    price = oc.get("price")
                    point = oc.get("point")
                    if mkey == "h2h" and nm and price is not None:
                        ml.setdefault(nm, []).append(price)
                        # "best" = the price that pays the most for the bettor.
                        # Higher American number is always better (e.g. +150 >
                        # +130, and -105 > -120).
                        cur = best_ml.get(nm)
                        if cur is None or price > cur[0]:
                            best_ml[nm] = (price, bk_title)
                    elif mkey == "spreads" and nm and point is not None:
                        spreads.setdefault(nm, []).append(point)
                        if price is not None:
                            spread_px.setdefault(nm, []).append((point, price))
                        # "best" spread for the bettor: more points first (a higher
                        # `point` is always better for that side — +3.5 beats +3,
                        # -2.5 beats -3), then the better price at that number.
                        cur = best_sp.get(nm)
                        if (cur is None or point > cur[0]
                                or (point == cur[0] and price is not None
                                    and (cur[1] is None or price > cur[1]))):
                            best_sp[nm] = (point, price, bk_title)
                    elif mkey == "totals" and nm and point is not None:
                        totals.setdefault(nm.lower(), []).append(point)
                        if price is not None:
                            total_px.setdefault(nm.lower(), []).append((point, price))
        def med(xs):
            if not xs:
                return None
            xs = sorted(xs)
            n = len(xs)
            return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2

        def px_at(pairs, line):
            """Median price among books quoting at (or within half a point of)
            the consensus line, falling back to all quoted prices."""
            if not pairs or line is None:
                return med([p for _, p in pairs]) if pairs else None
            near = [p for pt, p in pairs if abs(pt - line) <= 0.5]
            return med(near or [p for _, p in pairs])

        sp_h, sp_a = med(spreads.get(home, [])), med(spreads.get(away, []))
        tot_line = med(totals.get("over", []))
        bh, ba = best_ml.get(home), best_ml.get(away)
        bsh, bsa = best_sp.get(home), best_sp.get(away)
        rec = {
            "home_team": home, "away_team": away,
            "ml_home": med(ml.get(home, [])), "ml_away": med(ml.get(away, [])),
            "ml_home_best": bh[0] if bh else None,
            "ml_home_book": bh[1] if bh else None,
            "ml_away_best": ba[0] if ba else None,
            "ml_away_book": ba[1] if ba else None,
            "spread_home": sp_h,
            "spread_away": sp_a,
            "spread_home_price": px_at(spread_px.get(home, []), sp_h),
            "spread_away_price": px_at(spread_px.get(away, []), sp_a),
            "spread_home_best": bsh[0] if bsh else None,
            "spread_home_book": bsh[2] if bsh else None,
            "spread_away_best": bsa[0] if bsa else None,
            "spread_away_book": bsa[2] if bsa else None,
            "total": tot_line,
            "total_over_price": px_at(total_px.get("over", []), tot_line),
            "total_under_price": px_at(total_px.get("under", []), tot_line),
            "books": books,
            "fetched": dt.datetime.utcnow().isoformat(),
        }
        # store under BOTH orderings; The Odds API's home/away can differ from
        # ESPN's, and the consumer remaps prices by team name.
        out[_norm(home) + "|" + _norm(away)] = rec
        out[_norm(away) + "|" + _norm(home)] = rec
    _cache[sport] = (time.time(), out)
    _disk_put(sport, _cache[sport])
    return out


def _disk_get(sport, max_age=12 * 3600):
    """Last game-odds pull for a league from /data (survives deploys)."""
    try:
        import json as _jd
        with open(os.path.join(_DATA, f"odds_game_{sport}.json")) as f:
            d = _jd.load(f)
        ts = float(d.get("ts") or 0)
        if time.time() - ts > max_age:
            return None
        return (ts, d.get("data") or {})
    except Exception:
        return None


def _disk_put(sport, entry):
    try:
        import json as _jd
        with open(os.path.join(_DATA, f"odds_game_{sport}.json"), "w") as f:
            _jd.dump({"ts": entry[0], "data": entry[1]}, f)
    except Exception:
        pass


SOCCER_SPORTKEYS = {
    "epl": "soccer_epl",
    "ucl": "soccer_uefa_champs_league",
    "uel": "soccer_uefa_europa_league",
    "uecl": "soccer_uefa_europa_conference_league",
    "laliga": "soccer_spain_la_liga",
    "seriea": "soccer_italy_serie_a",
    "bundesliga": "soccer_germany_bundesliga",
    "ligue1": "soccer_france_ligue_one",
    "mls": "soccer_usa_mls",
    "ligamx": "soccer_mexico_ligamx",
    "championship": "soccer_england_efl_champ",
    "eredivisie": "soccer_netherlands_eredivisie",
    "ligaportugal": "soccer_portugal_primeira_liga",
    "saudi": "soccer_spl",
    "worldcup": "soccer_fifa_world_cup",
}
_soccer_cache = {}        # league slug -> (ts, {match_key: {...}})


def _imp_amer(o):
    try:
        o = float(o)
    except (TypeError, ValueError):
        return None
    return 100.0 / (o + 100) if o > 0 else (-o) / ((-o) + 100)


def _amer_from_prob(p):
    if not p or p <= 0 or p >= 1:
        return None
    return -round(100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


GOLF_MAJOR_KEYS = [
    "golf_us_open_winner",
    "golf_masters_tournament_winner",
    "golf_pga_championship_winner",
    "golf_the_open_championship_winner",
]
_golf_out_cache = {"ts": 0.0, "data": None}
_GOLF_OUT_TTL = int(os.environ.get("GOLF_ODDS_TTL", "1800"))


def _golf_odds_on():
    # Golf is served by DataGolf, so the Odds API does NOT touch golf by default.
    return os.environ.get("ODDS_GOLF", "0").lower() in ("1", "true", "yes")


def _tennis_odds_on():
    # Tennis odds are disabled until further notice.
    return os.environ.get("ODDS_TENNIS", "0").lower() in ("1", "true", "yes")


def get_golf_outrights():
    """De-vigged outright winner odds for whichever of the 4 majors is currently
    offered (The Odds API only covers majors for golf). Returns:
      {"event","commence","players":{norm_name:{name,american,implied}},"overround"}
    or empty players when no major is active. One paid credit per refresh; cached."""
    empty = {"event": None, "commence": None, "players": {}}
    if not _golf_odds_on():
        return empty                       # golf is DataGolf-only
    if not API_KEY:
        return empty
    if _golf_out_cache["data"] is not None and time.time() - _golf_out_cache["ts"] < _GOLF_OUT_TTL:
        return _golf_out_cache["data"]
    active = _active_sport_keys()
    key = next((k for k in GOLF_MAJOR_KEYS if k in active), None) if active else GOLF_MAJOR_KEYS[0]
    if not key:
        _golf_out_cache.update(ts=time.time(), data=empty)
        return empty
    if not _quota_ok():
        return _golf_out_cache["data"] or empty
    try:
        import httpx
        r = httpx.get(f"{BASE}/sports/{key}/odds",
                      params={"regions": "us", "markets": "outrights",
                              "oddsFormat": "american", "apiKey": API_KEY}, timeout=6)
        r.raise_for_status()
        data = r.json()
        _charge("golf", 1)   # outrights x 1 region
    except Exception as e:
        print(f"[odds] golf outrights failed: {e}")
        return _golf_out_cache["data"] or empty

    import statistics
    title = commence = None
    slots = {}
    for ev in (data or []):
        title = ev.get("sport_title") or title
        commence = ev.get("commence_time") or commence
        for bk in ev.get("bookmakers", []):
            for mk in bk.get("markets", []):
                if mk.get("key") != "outrights":
                    continue
                for oc in mk.get("outcomes", []):
                    nm, pr = oc.get("name"), oc.get("price")
                    imp = _imp_amer(pr)
                    if not nm or imp is None:
                        continue
                    s = slots.setdefault(_norm(nm), {"name": nm, "imps": []})
                    s["imps"].append(imp)
    if not slots:
        out = {"event": title, "commence": commence, "players": {}}
        _golf_out_cache.update(ts=time.time(), data=out)
        return out

    raw = {nn: (s["name"], statistics.median(s["imps"])) for nn, s in slots.items()}
    tot = sum(v[1] for v in raw.values()) or 1.0
    players = {nn: {"name": v[0], "american": _amer_from_prob(v[1]),
                    "implied": round(100 * v[1] / tot, 1)} for nn, v in raw.items()}
    out = {"event": title, "commence": commence, "players": players,
           "overround": round(tot, 3), "field": len(players)}
    _golf_out_cache.update(ts=time.time(), data=out)
    return out


def diag():
    """Snapshot of odds availability so /api/odds/diag can explain a blank board:
    key present?, monthly remaining, today's spend vs cap, in-season keys, and
    how many games are cached per sport."""
    try:
        active = sorted(_active_sport_keys())
    except Exception:
        active = []
    return {
        "key_present": bool(API_KEY),
        "monthly_remaining": _quota.get("remaining"),
        "monthly_used": _quota.get("used"),
        "daily_spent": _spend.get("count"),
        "daily_max": _DAILY_MAX,
        "min_remaining_floor": _MIN_REMAINING,
        "quota_ok": _quota_ok(),
        "over_pace": _over_pace(),
        "monthly_plan": _MONTHLY_PLAN,
        "active_sport_keys": active,
        "cached": {k: len(v[1]) for k, v in _cache.items()},
        "cached_soccer": {k: len(v[1]) for k, v in _soccer_cache.items()},
        "usage_this_month": _usage.get(dt.date.today().strftime("%Y-%m"), {}),
    }


def get_soccer_odds(slug):
    """Real 3-way (home / draw / away) soccer odds via The Odds API, keyed by
    norm(home)+'|'+norm(away). Each value: {ml_home, ml_draw, ml_away, books,
    home_team, away_team} as consensus American odds across books. Quota-aware
    and cached. Returns {} with no key or when the league isn't currently
    offered. Reuses the existing ODDS_API_KEY (no new account needed)."""
    if not API_KEY or slug not in SOCCER_SPORTKEYS:
        return {}
    sk = SOCCER_SPORTKEYS[slug]
    c = _soccer_cache.get(slug)
    if c and time.time() - c[0] < _TTL:
        return c[1]
    if not _quota_ok():
        return _soccer_cache.get(slug, (0, {}))[1]
    active = _active_sport_keys()
    if active and sk not in active:
        _soccer_cache[slug] = (time.time(), {})   # not offered right now; cheap bail
        return {}
    url = f"{BASE}/sports/{sk}/odds"
    params = {"regions": "us,uk,eu", "markets": "h2h",
              "oddsFormat": "american", "apiKey": API_KEY}
    try:
        import httpx
        r = httpx.get(url, params=params, timeout=6)
        _charge("soccer", 3)   # h2h x 3 regions (us,uk,eu)
        _quota["remaining"] = r.headers.get("x-requests-remaining")
        _quota["used"] = r.headers.get("x-requests-used")
        r.raise_for_status()
        games = r.json()
    except Exception as e:
        print(f"[odds] soccer {slug} fetch failed: {e}")
        return _soccer_cache.get(slug, (0, {}))[1]
    out = {}
    for g in games:
        home, away = g.get("home_team"), g.get("away_team")
        if not home or not away:
            continue
        hp, dp, ap = [], [], []         # implied probs per outcome across books
        nbk = 0
        for bk in g.get("bookmakers", []) or []:
            seen = False
            for mkt in bk.get("markets", []) or []:
                if mkt.get("key") != "h2h":
                    continue
                for oc in mkt.get("outcomes", []) or []:
                    nm, price = (oc.get("name") or ""), oc.get("price")
                    ip = _imp_amer(price)
                    if ip is None:
                        continue
                    if nm == home:
                        hp.append(ip); seen = True
                    elif nm == away:
                        ap.append(ip); seen = True
                    elif nm.lower() == "draw":
                        dp.append(ip)
            if seen:
                nbk += 1
        if not hp or not ap:
            continue
        avg = lambda xs: (sum(xs) / len(xs)) if xs else None
        out[_norm(home) + "|" + _norm(away)] = {
            "ml_home": _amer_from_prob(avg(hp)),
            "ml_draw": _amer_from_prob(avg(dp)) if dp else None,
            "ml_away": _amer_from_prob(avg(ap)),
            "books": nbk, "home_team": home, "away_team": away,
        }
    _soccer_cache[slug] = (time.time(), out)
    return out


def quota():
    return dict(_quota)


def all_tennis_keys():
    """Every ACTIVE tennis sport key the Odds API lists right now, UNFILTERED.
    Read-only diagnostic (the /sports list is free, no quota cost) so we can see
    whether a given tournament (e.g. a Challenger) is even offered before deciding
    to un-skip it. Returns a sorted list, or {'error': ...} on failure."""
    try:
        import httpx
        r = httpx.get(f"{BASE}/sports", params={"apiKey": API_KEY, "all": "false"}, timeout=6)
        r.raise_for_status()
        return sorted(s["key"] for s in r.json()
                      if s.get("key", "").startswith("tennis_") and s.get("active"))
    except Exception as e:
        return {"error": str(e)[:200]}


def _active_tennis_keys():
    """Discover currently-active tennis tournament sport keys (cached 12h)."""
    if time.time() - _tennis_keys_cache["ts"] < _TENNIS_KEYS_TTL and _tennis_keys_cache["keys"]:
        return _tennis_keys_cache["keys"]
    if not _quota_ok():
        return _tennis_keys_cache["keys"]
    try:
        import httpx
        # /sports does NOT count against quota (per docs it's free to list)
        r = httpx.get(f"{BASE}/sports", params={"apiKey": API_KEY, "all": "false"}, timeout=6)
        r.raise_for_status()
        keys = [s["key"] for s in r.json()
                if s.get("key", "").startswith("tennis_") and s.get("active")
                and not _is_minor_tennis(s.get("key", ""))]
    except Exception as e:
        print(f"[odds] tennis key discovery failed: {e}")
        return _tennis_keys_cache["keys"]
    _tennis_keys_cache["ts"] = time.time()
    _tennis_keys_cache["keys"] = keys
    return keys


def get_tennis_odds():
    """
    Combined {match_key: odds} across active ATP/WTA tournaments. h2h only,
    each tournament cached 6h and gated by the daily quota ceiling. match_key is
    norm(playerA)+'|'+norm(playerB) for BOTH orderings so lookups are robust.
    """
    if not _tennis_odds_on():
        return {}                          # tennis odds disabled until added
    if not API_KEY:
        return {}
    combined = {}
    for key in _active_tennis_keys():
        c = _tennis_odds_cache.get(key)
        if c and time.time() - c[0] < _TENNIS_ODDS_TTL:
            combined.update(c[1])
            continue
        if not _quota_ok():
            # out of budget for now; use whatever we have cached
            if c:
                combined.update(c[1])
            continue
        try:
            import httpx
            # Costs [markets] credits per request: h2h,totals,spreads = 3 vs 1.
            # Dial back with ODDS_TENNIS_MARKETS=h2h if quota gets tight.
            _ten_mkts = os.environ.get("ODDS_TENNIS_MARKETS", "h2h,totals,spreads")
            r = httpx.get(f"{BASE}/sports/{key}/odds",
                          params={"regions": "us", "markets": _ten_mkts,
                                  "oddsFormat": "american", "apiKey": API_KEY},
                          timeout=6)
            _charge("tennis", _ten_mkts.count(",") + 1)   # markets x 1 region
            _quota["remaining"] = r.headers.get("x-requests-remaining")
            _quota["used"] = r.headers.get("x-requests-used")
            r.raise_for_status()
            games = r.json()
        except Exception as e:
            print(f"[odds] tennis {key} failed: {e}")
            if c:
                combined.update(c[1])
            continue
        book = {}
        for g in games:
            a, b = g.get("home_team"), g.get("away_team")
            if not a or not b:
                continue
            prices = {}
            gm_sp = {}      # player -> [points]   (games handicap)
            gm_sp_px = {}   # player -> [(point, price)]
            gm_tot = []     # total-games lines
            gm_tot_px = {"over": [], "under": []}
            for bk in g.get("bookmakers", []) or []:
                for mkt in bk.get("markets", []) or []:
                    mk = mkt.get("key")
                    for oc in mkt.get("outcomes", []) or []:
                        nm, price, point = oc.get("name"), oc.get("price"), oc.get("point")
                        if mk == "h2h" and nm and price is not None:
                            prices.setdefault(nm, []).append(price)
                        elif mk == "spreads" and nm and point is not None:
                            gm_sp.setdefault(nm, []).append(point)
                            if price is not None:
                                gm_sp_px.setdefault(nm, []).append((point, price))
                        elif mk == "totals" and nm and point is not None:
                            gm_tot.append(point)
                            if price is not None:
                                gm_tot_px[nm.lower()] = gm_tot_px.get(nm.lower(), [])
                                gm_tot_px[nm.lower()].append((point, price))
            def med(xs):
                xs = sorted(xs); n = len(xs)
                return None if not xs else (xs[n//2] if n % 2 else (xs[n//2-1]+xs[n//2])/2)
            def px_at(pairs, line):
                if not pairs:
                    return None
                if line is None:
                    return med([p for _, p in pairs])
                near = [p for pt, p in pairs if abs(pt - line) <= 0.5]
                return med(near or [p for _, p in pairs])
            pa, pb = med(prices.get(a, [])), med(prices.get(b, []))
            sp_a, sp_b = med(gm_sp.get(a, [])), med(gm_sp.get(b, []))
            tl = med(gm_tot)
            rec = {"a": a, "b": b, "odds_a": pa, "odds_b": pb,
                   "spread_a": sp_a, "spread_b": sp_b,
                   "spread_a_price": px_at(gm_sp_px.get(a, []), sp_a),
                   "spread_b_price": px_at(gm_sp_px.get(b, []), sp_b),
                   "total": tl,
                   "total_over_price": px_at(gm_tot_px.get("over", []), tl),
                   "total_under_price": px_at(gm_tot_px.get("under", []), tl)}
            # store under both name orderings for robust matching
            book[_norm(a) + "|" + _norm(b)] = rec
            book[_norm(b) + "|" + _norm(a)] = rec
        _tennis_odds_cache[key] = (time.time(), book)
        combined.update(book)
    return combined


def spend_today():
    """How many requests we've used today (for diagnostics)."""
    return {"day": _spend.get("day"), "count": _spend.get("count"), "cap": _DAILY_MAX}


# ===== real sportsbook PLAYER PROPS (per-event endpoint) ====================
# Player props live on The Odds API's per-event odds endpoint and cost
# [markets x regions] credits each, so we keep the market list focused, cache
# aggressively (15 min) and gate every paid call through the quota governor.
# The /events lookup used to resolve the event id is FREE (no quota cost).

PROP_MARKETS = {
    "mlb":   {"pitcher_strikeouts": "Strikeouts", "batter_hits": "Hits",
              "batter_total_bases": "Total Bases", "batter_home_runs": "Home Runs"},
    "nba":   {"player_points": "Points", "player_rebounds": "Rebounds",
              "player_assists": "Assists", "player_threes": "3-Pointers"},
    # WNBA shares NBA's market keys. Kept to the core 5 to respect the monthly
    # API quota (each market = credits per event). To add more (e.g. blocks,
    # steals, turnovers, PR, PA, RA, double_double), append keys from the docs.
    "wnba":  {"player_points": "Points", "player_rebounds": "Rebounds",
              "player_assists": "Assists", "player_threes": "3-Pointers",
              "player_points_rebounds_assists": "Pts+Reb+Ast"},
    "nfl":   {"player_pass_yds": "Pass Yds", "player_rush_yds": "Rush Yds",
              "player_reception_yds": "Rec Yds", "player_receptions": "Receptions"},
    "ncaab": {"player_points": "Points", "player_rebounds": "Rebounds",
              "player_assists": "Assists"},
}

_events_cache = {}   # sport -> (ts, {match_key: event_id})
_props_cache = {}    # (sport, event_id) -> (ts, [props])
_PROPS_TTL = int(os.environ.get("ODDS_PROPS_TTL", "2700"))   # 45 min; props are 4 credits/call


def _event_id(sport, home, away):
    """Resolve The Odds API event id for a game by matching team names.
    Uses the free /events endpoint (does not count against the quota)."""
    if not API_KEY or sport not in SPORT_KEY:
        return None
    c = _events_cache.get(sport)
    book = c[1] if (c and time.time() - c[0] < 1800) else None
    if book is None:
        try:
            import httpx
            r = httpx.get(f"{BASE}/sports/{SPORT_KEY[sport]}/events",
                          params={"apiKey": API_KEY, "dateFormat": "iso"}, timeout=6)
            r.raise_for_status()
            book = {}
            for e in r.json() or []:
                h, a, eid = e.get("home_team"), e.get("away_team"), e.get("id")
                if h and a and eid:
                    book[_norm(h) + "|" + _norm(a)] = eid
                    book[_norm(a) + "|" + _norm(h)] = eid
            _events_cache[sport] = (time.time(), book)
        except Exception as ex:
            print(f"[odds] events {sport} failed: {ex}")
            book = c[1] if c else {}
    return (book or {}).get(_norm(home) + "|" + _norm(away))


def _imp(o):
    if o is None:
        return None
    return 100.0 / (o + 100) if o > 0 else (-o) / ((-o) + 100)


def _amer(p):
    """American odds from an implied probability (vig included)."""
    if p is None or p <= 0 or p >= 1:
        return None
    return -round(100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


def _median_num(xs):
    xs = sorted(x for x in xs if x is not None)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def get_player_props(sport, home, away):
    """Real sportsbook player props for one game, aggregated across books
    (median line, median over/under price, de-vigged over probability).
    Returns [] on: no key, sport without prop markets, no event match, a plan
    that doesn't include these markets (422), or exhausted quota."""
    if not API_KEY or sport not in PROP_MARKETS or sport not in SPORT_KEY:
        return []
    eid = _event_id(sport, home, away)
    if not eid:
        return []
    ck = (sport, eid)
    c = _props_cache.get(ck)
    if c and time.time() - c[0] < _PROPS_TTL:
        return c[1]
    if not _quota_ok():
        return c[1] if c else []
    labels = PROP_MARKETS[sport]
    try:
        import httpx
        r = httpx.get(f"{BASE}/sports/{SPORT_KEY[sport]}/events/{eid}/odds",
                      params={"apiKey": API_KEY, "regions": "us",
                              "markets": ",".join(labels.keys()),
                              "oddsFormat": "american"}, timeout=6)
        if r.status_code == 422:
            print(f"[odds] props {sport}: markets not on plan / unavailable")
            _props_cache[ck] = (time.time(), [])
            return []
        r.raise_for_status()
        # CREDIT COST: this per-event endpoint bills one credit PER MARKET
        # (x regions=1). NBA = 4 markets = 4 credits per game. This was never
        # counted before, so player props — the single most expensive call —
        # bypassed the daily cap entirely. Now attributed and capped.
        _charge("player_props_" + sport, len(labels))
        _quota["remaining"] = r.headers.get("x-requests-remaining")
        _quota["used"] = r.headers.get("x-requests-used")
        data = r.json() or {}
    except Exception as ex:
        print(f"[odds] props {sport} failed: {ex}")
        return c[1] if c else []
    # Collect every quote, then price ONE line per player/stat: the line most
    # books hang (ties -> nearest the median). Mixing lines -- one book's O 0.5
    # with another's O 2.5 -- produced "best prices" from a different number and
    # fake 20%+ edges.
    acc = {}
    for bk in data.get("bookmakers", []) or []:
        bk_title = bk.get("title") or bk.get("key") or "book"
        for mkt in bk.get("markets", []) or []:
            mkey = mkt.get("key")
            if mkey not in labels:
                continue
            for o in mkt.get("outcomes", []) or []:
                player, point, price = o.get("description"), o.get("point"), o.get("price")
                side = (o.get("name") or "").lower()
                if not player or point is None or side not in ("over", "under"):
                    continue
                try:
                    pt, pv = float(point), (int(price) if price is not None else None)
                except (TypeError, ValueError):
                    continue
                acc.setdefault((mkey, player), []).append((pt, side, pv, bk_title))
    out = []
    for (mkey, player), quotes in acc.items():
        pts = [q[0] for q in quotes]
        med = _median_num(pts)
        if med is None:
            continue
        cnt = {}
        for q in quotes:
            cnt[q[0]] = cnt.get(q[0], set()) | {q[3]}
        line = sorted(cnt, key=lambda x: (-len(cnt[x]), abs(x - med)))[0]
        d = {"over_imp": [], "under_imp": [], "best_over": None, "best_under": None}
        for pt, side, pv, bk_title in quotes:
            if abs(pt - line) > 1e-6 or pv is None:
                continue
            ip = _imp(pv)
            if ip is not None:
                d[side + "_imp"].append(ip)
            key = "best_" + side
            if d[key] is None or pv > d[key][0]:
                d[key] = (pv, bk_title)
        oimp, uimp = _median_num(d["over_imp"]), _median_num(d["under_imp"])
        if oimp is not None and uimp is not None and (oimp + uimp) > 0:
            over_prob = oimp / (oimp + uimp)   # de-vig
        elif oimp is not None:
            over_prob = oimp
        else:
            over_prob = 0.5
        oo, uo = _amer(oimp), _amer(uimp)
        out.append({
            "player": player, "stat": labels[mkey], "label": labels[mkey],
            "line": round(line, 1),
            "over_odds": oo,
            "under_odds": uo,
            "over_prob": round(over_prob, 3),
            "lean": "over" if over_prob >= 0.5 else "under",
            # best available price + which book posts it (line-shopping value)
            "over_best_odds": d["best_over"][0] if d["best_over"] else None,
            "over_book": d["best_over"][1] if d["best_over"] else None,
            "under_best_odds": d["best_under"][0] if d["best_under"] else None,
            "under_book": d["best_under"][1] if d["best_under"] else None,
            "source": "book",
        })
    out.sort(key=lambda p: (p["stat"], p["player"]))
    _props_cache[ck] = (time.time(), out)
    return out


# ---- tennis SCHEDULE (reliable upcoming ATP/WTA, since ESPN's feed lags) -------
_tennis_events_cache = {"ts": 0.0, "events": []}
_TENNIS_EVENTS_TTL = float(os.environ.get("TENNIS_EVENTS_TTL_H", "3")) * 3600


def _tennis_lines_on():
    return os.environ.get("TENNIS_LINES", "1").lower() in ("1", "true", "yes")


def _tennis_consensus(sp_a, sp_b, over, under):
    """Consensus games handicap and total across books: the line most books
    post (ties -> the one nearer the median), priced at the median of the books
    that post exactly that line. Both sides must be priced at the same number."""
    import statistics
    out = {}

    def pick(pairs):
        if not pairs:
            return None
        cnt = {}
        for pt, _ in pairs:
            cnt[pt] = cnt.get(pt, 0) + 1
        med = statistics.median([pt for pt, _ in pairs])
        return max(cnt, key=lambda pt: (cnt[pt], -abs(pt - med)))

    la = pick(sp_a)
    if la is not None:
        pa = [px for pt, px in sp_a if pt == la]
        pb = [px for pt, px in sp_b if pt == -la]
        if pa and pb:
            out.update(spread_home=la, spread_home_price=int(statistics.median(pa)),
                       spread_away=-la, spread_away_price=int(statistics.median(pb)),
                       spread_books=min(len(pa), len(pb)))
    lt = pick(over)
    if lt is not None:
        po = [px for pt, px in over if pt == lt]
        pu = [px for pt, px in under if pt == lt]
        if po and pu:
            out.update(total=lt, over_price=int(statistics.median(po)),
                       under_price=int(statistics.median(pu)), total_books=min(len(po), len(pu)))
    return out


def get_tennis_events():
    """Upcoming ATP/WTA matches from The Odds API — a reliable schedule source for
    the board (ESPN's free tennis feed lags and misses events). One h2h credit per
    active tournament, cached. Returns a list of:
      {tour:'ATP'|'WTA', title, home, away, commence (ISO), ml_home, ml_away, key, id}
    Empty when ODDS_TENNIS is off or there's no key. Only covers tournaments the
    books actually post (so, like everywhere, no ITF/Challenger)."""
    if not _tennis_odds_on() or not API_KEY:
        return []
    if (time.time() - _tennis_events_cache["ts"] < _TENNIS_EVENTS_TTL
            and _tennis_events_cache["events"]):
        return _tennis_events_cache["events"]
    import statistics
    out = []
    for key in _active_tennis_keys():
        if not _quota_ok():
            break
        try:
            import httpx
            # TENNIS_LINES=1 (default) also pulls game spreads + total games in
            # the same request (3 credits instead of 1) for the tennis lines
            # tracker (tennis_track.py). TENNIS_LINES=0 goes back to h2h only.
            _mk = "h2h,spreads,totals" if _tennis_lines_on() else "h2h"
            r = httpx.get(f"{BASE}/sports/{key}/odds",
                          params={"regions": "us", "markets": _mk,
                                  "oddsFormat": "american", "apiKey": API_KEY}, timeout=6)
            _charge("tennis_schedule", _mk.count(",") + 1)   # markets x 1 region
            _quota["remaining"] = r.headers.get("x-requests-remaining")
            _quota["used"] = r.headers.get("x-requests-used")
            r.raise_for_status()
            games = r.json()
        except Exception as e:
            print(f"[odds] tennis events {key} failed: {e}")
            continue
        tour = "WTA" if "wta" in key else "ATP"
        for g in games:
            a, b = g.get("home_team"), g.get("away_team")
            if not a or not b:
                continue
            # Skip bracket placeholders ("TBD", qualifier/bye slots) the book posts
            # before a draw is set — they'd render as TBD-vs-TBD cards.
            _na, _nb = str(a).strip().lower(), str(b).strip().lower()
            _ph = {"tbd", "to be determined", "qualifier", "bye", "q", "walkover",
                   "w/o", "n/a", "unknown"}
            if (_na in _ph or _nb in _ph or _na.startswith("winner of")
                    or _nb.startswith("winner of")):
                continue
            pas, pbs = [], []
            sp = {a: [], b: []}               # player -> [(games handicap, price)]
            tot = {"over": [], "under": []}   # [(total games, price)]
            for bk in g.get("bookmakers", []):
                for mk in bk.get("markets", []):
                    k = mk.get("key")
                    for oc in mk.get("outcomes", []):
                        if oc.get("price") is None:
                            continue
                        if k == "h2h":
                            if oc.get("name") == a:
                                pas.append(oc["price"])
                            elif oc.get("name") == b:
                                pbs.append(oc["price"])
                        elif k == "spreads" and oc.get("point") is not None and oc.get("name") in sp:
                            sp[oc["name"]].append((float(oc["point"]), oc["price"]))
                        elif k == "totals" and oc.get("point") is not None:
                            nm = str(oc.get("name", "")).lower()
                            if nm in tot:
                                tot[nm].append((float(oc["point"]), oc["price"]))
            lines = _tennis_consensus(sp.get(a, []), sp.get(b, []), tot["over"], tot["under"])
            out.append({
                "tour": tour, "title": g.get("sport_title") or key,
                "home": a, "away": b, "commence": g.get("commence_time"),
                "ml_home": int(statistics.median(pas)) if pas else None,
                "ml_away": int(statistics.median(pbs)) if pbs else None,
                "key": key, "id": g.get("id"), **lines,
            })
    _tennis_events_cache.update(ts=time.time(), events=out)
    return out
