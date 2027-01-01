"""
main.py
-------
Run:  uvicorn main:app --reload   (locally)
On Render the start command is: uvicorn main:app --host 0.0.0.0 --port $PORT

DATA FEED (env vars):
  TENNIS_PROVIDER=apitennis + TENNIS_API_KEY=<key>  -> real matches
  (anything else)                                   -> simulated demo

Endpoints:
  GET /api/matches?date=YYYY-MM-DD   -> day's matches (+ prediction, score, prominence)
  GET /api/tournaments?date=...      -> tournaments that day (for the sidebar)
  GET /api/match/{id}                -> detail: analysis, H2H, form, live stats
  WS  /ws/live                       -> pushed live score updates
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Header, Request
from fastapi.responses import FileResponse, JSONResponse, Response, HTMLResponse
from sqlalchemy import func

from db import SessionLocal
from live import LiveEngine
from models import LiveState, Match, Prediction, StatSnapshot
from predictions import PredictionEngine
from ws import manager
import sports

PROVIDER_NAME = os.environ.get("TENNIS_PROVIDER", "mock").lower()
# Real tennis feeds:
#   espn      - FREE ATP/WTA + Slams via ESPN's public API (current default choice)
#   apitennis - legacy paid api-tennis feed
#   sofascore - old free scrape (now IP-gated, kept for reference)
# All three pair with the same Sackmann-trained surface-Elo ratings and Odds API lines.
USE_REAL = PROVIDER_NAME in ("apitennis", "sofascore", "espn")

# Optional AI narrative for write-ups. If ANTHROPIC_API_KEY is set in the
# environment, we use Claude to turn the computed FACTS into richer prose
# (under a strict "use only these facts" instruction). With no key, the
# deterministic template is used — same facts, plainer wording, no cost.
# Circuit breaker for AI narration. When the Anthropic API returns a hard error
# (no credits, bad key) we stop calling it for a cooldown instead of hammering it
# thousands of times a second — that flood was burning quota and spamming logs.
_AI_BREAK = {"until": 0.0, "logged": False}


def _ai_paused():
    import time as _t
    return _t.time() < _AI_BREAK["until"]


def _make_llm_complete():
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    model = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key)
    except Exception as e:
        print(f"[ai] anthropic unavailable, using template ({e})")
        return None

    def complete(prompt: str) -> str:
        import time as _t
        now = _t.time()
        if now < _AI_BREAK["until"]:
            raise RuntimeError("ai narration paused (circuit breaker open)")
        try:
            msg = client.messages.create(
                model=model, max_tokens=400,
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as e:
            es = str(e).lower()
            hard = any(s in es for s in (
                "credit balance", "billing", "insufficient", "authentication",
                "invalid x-api-key", "x-api-key", "permission", "401", "403"))
            cool = float(os.environ.get("AI_BREAK_LONG", "3600") if hard
                         else os.environ.get("AI_BREAK_SHORT", "120"))
            _AI_BREAK["until"] = now + cool
            if not _AI_BREAK["logged"] or hard:
                print(f"[ai] narration paused {int(cool)}s after error: {str(e)[:140]}")
                _AI_BREAK["logged"] = True
            raise
        _AI_BREAK["logged"] = False
        parts = [b.text for b in msg.content if getattr(b, "type", "") == "text"]
        return "\n".join(parts).strip()
    print(f"[ai] AI narrative enabled with {model}")
    return complete


LLM_COMPLETE = _make_llm_complete()

if USE_REAL:
    from seed import build_day
    if PROVIDER_NAME == "espn":
        from espntennis import ESPNTennisProvider
        provider = ESPNTennisProvider()
    elif PROVIDER_NAME == "sofascore":
        from sofatennis import SofaTennisProvider
        provider = SofaTennisProvider()
    else:
        from apitennis import APITennisProvider
        provider = APITennisProvider()
    engine = PredictionEngine()
    _MODEL_STATUS = {"ratings_loaded": 0, "ranking_fallback": 0, "mode": "ranking-only"}
    # Prefer the feed-built ratings on the persistent volume (survives redeploys),
    # then any committed ratings.json. Either gets us out of ranking-only mode.
    _rfile = os.environ.get("RATINGS_FILE", "ratings.json")

    def _safe_ratings_path(p):
        """RATINGS_FILE must be a .json file and never the database: on Dec 27,
        2026 it was set to /data/linelogic.db, and the training fallback below
        writes its ratings to that path."""
        try:
            from db import DATABASE_URL as _DBU
            _dbp = _DBU.replace("sqlite:///", "") if _DBU.startswith("sqlite") else None
        except Exception:
            _dbp = None
        bad = (not str(p).lower().endswith(".json")) or (
            _dbp and os.path.abspath(str(p)) == os.path.abspath(_dbp))
        if bad:
            print(f"[predictions] RATINGS_FILE={p!r} is not a ratings .json file; using ratings.json")
            return "ratings.json"
        return p
    _rfile = _safe_ratings_path(_rfile)
    # tennis_elo.json is the ratings the GitHub workflow rebuilds twice a day
    # (build_tennis_ratings.py); a build-time step may write an empty
    # ratings.json, so the workflow's file is read first.
    loaded = (engine.load_ratings("tennis_elo.json") or engine.load_ratings("/data/ratings.json")
              or engine.load_ratings(_rfile))
    if loaded:
        print("[predictions] loaded ratings from tennis_elo.json or the configured file")
    if not loaded:
        # Phone-friendly fallback: a re-downloaded build is often saved as
        # ratings_8.json / ratings_9.json (the browser's de-dup suffix), and
        # renaming a 20MB file on a phone is painful. Load the NEWEST ratings*.json
        # committed to the repo so the exact filename never has to be fixed.
        try:
            import glob
            for _c in sorted(glob.glob("ratings*.json"), key=os.path.getmtime, reverse=True):
                loaded = engine.load_ratings(_c)
                if loaded:
                    print(f"[predictions] loaded ratings from {_c}")
                    break
        except Exception:
            pass
    if loaded:
        _MODEL_STATUS["ratings_loaded"] = loaded
        _MODEL_STATUS["mode"] = "surface-elo"
        print(f"[predictions] loaded {loaded} precomputed ratings (low-memory mode)")
    elif os.environ.get("TRAIN_AT_RUNTIME", "").lower() in ("1", "true", "yes"):
        # Heavy fallback: train live from CSVs. Only if explicitly enabled, since
        # it loads pandas and can exceed small instances' memory.
        try:
            years = int(os.environ.get("TRAIN_YEARS", "2"))
            this_year = dt.date.today().year
            n = engine.train_from_sackmann(range(this_year - years + 1, this_year + 1))
            print(f"[predictions] trained on {n} matches, {len(engine._by_key)} players")
            # Cache the trained ratings to disk so we DON'T retrain on every boot.
            # Point RATINGS_FILE at the persistent volume (e.g. /data/ratings.json)
            # and the next boot loads this instead of training again.
            try:
                _rf = _safe_ratings_path(os.environ.get("RATINGS_FILE", "ratings.json"))
                # never overwrite anything with an empty or near-empty training run
                # (the archive URLs this trains from have returned 404 since 2026)
                if len(engine.model.overall) >= 1000:
                    engine.export_ratings(_rf)
                    print(f"[predictions] cached ratings -> {_rf} (skips retraining next boot)")
                else:
                    print(f"[predictions] training found {len(engine.model.overall)} players: not saved")
            except Exception as _e:
                print(f"[predictions] could not cache ratings ({_e})")
        except Exception as e:
            print(f"[predictions] history training skipped ({e})")
    else:
        print("[predictions] no ratings.json found; running lean (ranking-only). "
              "Generate ratings.json via build_ratings.py for full strength.")
    try:
        ranks = provider.get_rankings()
        engine.load_rankings(ranks)
        _MODEL_STATUS["ranking_fallback"] = len(ranks)
        print(f"[predictions] loaded {len(ranks)} ranked players as fallback")
    except Exception as e:
        print(f"[predictions] ranking fallback skipped ({e})")
else:
    from mock import MockTennisProvider
    from seed import build_today
    provider = MockTennisProvider()
    engine = None

live_engine = LiveEngine(provider)

# Per-player surface win/loss records (career + by year), generated offline by
# build_surface_records.py from Sackmann CSVs and committed as a small JSON. Used
# by the match detail's Surface tab. Absent file => feature degrades to "no data".
import unicodedata as _ud

def _norm_surface_name(name: str) -> str:
    """Space-preserving normalization that MATCHES build_surface_records.norm_name
    (lowercase, accent-stripped, whitespace-collapsed) so live names line up with
    the dataset keys. Distinct from the alphanumeric-only _norm_player used by the
    props matcher below."""
    if not name:
        return ""
    s = _ud.normalize("NFKD", str(name))
    s = "".join(c for c in s if not _ud.combining(c))
    return " ".join(s.lower().split())

SURFACE_RECORDS: dict = {}
# Live tennis feeds give abbreviated names ("A. Zverev"); the Sackmann dataset is
# keyed by full names ("alexander zverev"). This secondary index maps
# "<initial> <lastname...>" -> full key so abbreviated names still resolve. A key
# that maps to two different players is set to None (ambiguous) and not matched.
SURFACE_ABBREV: dict = {}
_srf = os.environ.get("SURFACE_RECORDS_FILE", "surface_records.json")

def _abbrev_key(norm_full: str):
    toks = [t.strip(".") for t in norm_full.split() if t.strip(".")]
    if len(toks) < 2:
        return None
    return toks[0][0] + " " + " ".join(toks[1:])

def _rebuild_surface_abbrev():
    global SURFACE_ABBREV
    idx: dict = {}
    for k in SURFACE_RECORDS.keys():
        ak = _abbrev_key(k)
        if not ak:
            continue
        if ak in idx and idx[ak] != k:
            idx[ak] = None          # collision -> ambiguous, don't guess
        else:
            idx[ak] = k
    SURFACE_ABBREV = idx

def _resolve_surface_rec(name: str):
    """Find a player's record by exact name, then by initial+lastname fallback."""
    norm = _norm_surface_name(name)
    rec = SURFACE_RECORDS.get(norm)
    if rec:
        return rec
    toks = [t.strip(".") for t in norm.split() if t.strip(".")]
    if len(toks) >= 2 and len(toks[0]) == 1:
        fk = SURFACE_ABBREV.get(toks[0][0] + " " + " ".join(toks[1:]))
        if fk:
            return SURFACE_RECORDS.get(fk)
    return None

def _build_surface_records_bg():
    """Build records from Sackmann CSVs and cache to _srf. Runs in a background
    thread so a slow first boot (pulling ~20 CSVs) never blocks the server from
    answering Railway's health check. The freshly built set REPLACES the cache
    only if it is non-empty and not smaller than what we already have, so a fetch
    outage can never wipe a good cache (which is what happened before)."""
    global SURFACE_RECORDS
    try:
        import build_surface_records as _bsr
        _y0 = int(os.environ.get("SURFACE_START_YEAR", "2015"))
        _y1 = dt.date.today().year
        _store, _tot = {}, 0
        _atp_rows, _wta_rows = 0, 0
        print(f"[surface] background build {_y0}..{_y1} started (server is already live) ...")
        for _yr in range(_y0, _y1 + 1):
            _ar = _bsr.aggregate(_bsr._fetch_csv(_bsr.ATP_URL.format(year=_yr)), _store)
            _wr = _bsr.aggregate(_bsr._fetch_csv(_bsr.WTA_URL.format(year=_yr)), _store)
            _atp_rows += _ar; _wta_rows += _wr; _tot += _ar + _wr
        print(f"[surface] fetch tally: ATP rows={_atp_rows:,}, WTA rows={_wta_rows:,}, "
              f"unique players={len(_store):,}")
        _mm = int(os.environ.get("SURFACE_MIN_MATCHES", "0"))
        if _mm > 0:
            _store = {k: v for k, v in _store.items() if _bsr._career_total(v) >= _mm}
        # Safety: never replace a good cache with an empty/smaller partial build.
        _prev = len(SURFACE_RECORDS)
        _floor = int(os.environ.get("SURFACE_MIN_PLAYERS", "800"))
        if not _store or (len(_store) < _prev and len(_store) < _floor):
            print(f"[surface] build yielded {len(_store):,} players (have {_prev:,}); "
                  f"keeping existing cache, NOT overwriting. Check the fetch tally above "
                  f"\u2014 0 rows means the data host is unreachable from this server.")
            return
        SURFACE_RECORDS = _store
        _rebuild_surface_abbrev()
        try:
            with open(_srf, "w") as _f:
                json.dump(_store, _f, separators=(",", ":"))
            print(f"[surface] built {len(_store):,} players from {_tot:,} matches -> {_srf} "
                  f"(cached; future boots load instantly)")
        except Exception as _e:
            print(f"[surface] built {len(_store):,} players in-memory; cache write failed ({_e})")
    except Exception as _e:
        print(f"[surface] background build failed ({_e})")

def _load_surface_records():
    """Load surface records from the first source that actually has data:
      1. SURFACE_RECORDS_FILE (e.g. a persistent volume), then
      2. ./surface_records.json committed in the repo (built by GitHub Actions).
    Runtime fetching from Sackmann is intentionally NOT the primary path: GitHub
    and jsDelivr block this host's datacenter IP (403/404), so the data is built
    elsewhere and shipped in the repo. Returns the path that loaded, or None."""
    global SURFACE_RECORDS
    candidates = []
    _here = os.path.dirname(os.path.abspath(__file__))
    for p in ("/data/surface_records.json", _srf, "surface_records.json",
              os.path.join(_here, "surface_records.json"),
              "/app/surface_records.json"):
        if p and p not in candidates:
            candidates.append(p)
    # newest real file first: an empty repo copy or an old /data copy must not win
    def _srank(p):
        try:
            return (os.path.getsize(p) > 100, os.path.getmtime(p))
        except Exception:
            return (False, 0.0)
    candidates.sort(key=_srank, reverse=True)
    for p in candidates:
        try:
            with open(p) as _f:
                data = json.load(_f)
        except FileNotFoundError:
            continue
        except Exception as _e:
            print(f"[surface] could not parse {p} ({_e})")
            continue
        if data:
            SURFACE_RECORDS = data
            _rebuild_surface_abbrev()
            print(f"[surface] loaded records for {len(SURFACE_RECORDS):,} players from {p}")
            return p
    return None

_loaded_from = _load_surface_records()
if _loaded_from is None:
    # Nothing usable on disk yet. Runtime self-build only happens if explicitly
    # enabled AND can reach the data (it usually can't from Railway); the builder
    # is guarded so it can never overwrite a good cache.
    if os.environ.get("BUILD_SURFACE_AT_RUNTIME", "").lower() in ("1", "true", "yes"):
        import threading
        threading.Thread(target=_build_surface_records_bg, daemon=True).start()
        print("[surface] no data on disk; attempting background self-build (note: "
              "GitHub/jsDelivr block this host, so this may yield 0, the "
              "GitHub Actions workflow is the reliable source).")
    else:
        print("[surface] no surface_records.json on disk; Surface tab hidden until "
              "the committed data file is present (built by the GitHub Action).")


def _player_surface_card(name: str):
    """Both-surface record block for one player, current year highlighted by the
    caller. Returns None if we have no history for this player."""
    rec = _resolve_surface_rec(name)
    if not rec:
        return None
    this_year = str(dt.date.today().year)
    out = {"name": rec.get("name", name), "surfaces": {}}
    for surf in ("Hard", "Clay", "Grass", "Carpet"):
        s = (rec.get("surfaces") or {}).get(surf)
        if not s:
            continue
        cw, cl = s.get("career", [0, 0])
        yw, yl = (s.get("by_year") or {}).get(this_year, [0, 0])
        if cw + cl == 0:
            continue
        out["surfaces"][surf] = {
            "career": {"w": cw, "l": cl,
                       "pct": round(100 * cw / (cw + cl)) if (cw + cl) else None},
            "year": {"w": yw, "l": yl,
                     "pct": round(100 * yw / (yw + yl)) if (yw + yl) else None},
        }
    return out if out["surfaces"] else None


def _surface_record_str(name: str, surface: str):
    """Career W-L (pct) for a player on one surface, e.g. '42\u20138 (84%)'. For
    the analysis write-up. None if unknown."""
    rec = _resolve_surface_rec(name)
    if not rec or not surface:
        return None
    s = (rec.get("surfaces") or {}).get(str(surface).title())
    if not s:
        return None
    w, l = s.get("career", [0, 0])
    if w + l == 0:
        return None
    return f"{w}\u2013{l} ({round(100 * w / (w + l))}%)"


_built_dates: set[str] = set()


_build_attempts = {}   # key -> last attempt timestamp (throttle re-tries)


def _ensure_day(day: dt.date) -> None:
    if not USE_REAL:
        return
    import time as _t
    key = day.isoformat()
    # Today and future days are still filling in — on grass/clay swing days the
    # singles main draws post hours after the doubles and qualifying do, so we
    # must NOT freeze a day on its first partial build. Only PAST days are
    # immutable once built.
    is_open = day >= dt.date.today()
    if key in _built_dates and not is_open:
        return
    start = dt.datetime.combine(day, dt.time.min)
    end = dt.datetime.combine(day, dt.time.max)
    # PAST days: if rows already exist (e.g. persisted across a restart), mark
    # built and skip the expensive rebuild — this is what stops the
    # rebuild-on-every-boot loop. We deliberately DON'T take this shortcut for
    # today/future, so a stale partial slate can refresh into the full one.
    if not is_open:
        try:
            with SessionLocal() as db:
                has = db.query(Match.id).filter(Match.scheduled >= start,
                                                Match.scheduled <= end).first()
            if has:
                _built_dates.add(key)
                return
        except Exception as e:
            print(f"[build] db check failed for {key}: {e}")
    # Throttle rebuilds. Open days refresh every TENNIS_REFRESH_MINUTES so new
    # singles get pulled in through the day; past empty days retry once a minute.
    throttle = int(os.environ.get("TENNIS_REFRESH_MINUTES", "30")) * 60 if is_open else 60
    last = _build_attempts.get(key, 0)
    if _t.time() - last < throttle:
        return
    _build_attempts[key] = _t.time()
    try:
        build_day(provider, engine, dt.datetime(day.year, day.month, day.day))
        # Only PAST days get permanently marked built; open days stay refreshable.
        if not is_open:
            with SessionLocal() as db:
                has = db.query(Match.id).filter(Match.scheduled >= start,
                                                Match.scheduled <= end).first()
            if has:
                _built_dates.add(key)
    except Exception as e:
        print(f"[build] could not build {key}: {e}")



def _backfill_results(days: int) -> None:
    """Populate accuracy history: replay the past `days` days through each sport's
    board so finished games settle into PickResults (which power the 30-day
    figures). Reuses the existing endpoint settling logic. Throttled + guarded.

    Pass 1 (team sports) is cheap — just provider reads. Pass 2 (tennis) is heavy
    because it builds each past day, so it's last and opt-in."""
    if not USE_REAL or days <= 0:
        return
    import time as _t
    today = dt.date.today()
    try:
        _settle_stale_tennis()   # clear canceled/stuck tennis bets on startup too
        try:
            _reinfer_tennis_surfaces()   # correct stale/wrong stored surfaces + re-predict
        except Exception as _se:
            print(f"[surface] startup reinfer skipped: {_se}")
    except Exception as e:
        print(f"[backfill] stale-tennis sweep failed: {e}")

    # Never replay a day from before a database rescue (Dec 27, 2026): its
    # pre-game reads are gone, so a "settled" side would be recomputed after
    # the final (look-ahead). The window reopens on its own as days pass.
    floor = None
    try:
        import db_rescue
        ws = db_rescue.quiet_windows()
        if ws:
            floor = max(b for _a, b in ws).date()
    except Exception:
        floor = None
    # Pass 1: team sports (cheap reads) — settles NCAA / MLB / NBA / NFL / UFC / soccer.
    for off in range(1, days + 1):
        if floor and today - dt.timedelta(days=off) <= floor:
            print(f"[results-backfill] stopping at {floor}: days before the database rescue have no pre-game reads")
            break
        d = (today - dt.timedelta(days=off)).isoformat()
        for label in ("ncaabb", "mlb", "nba", "nfl", "ufc", "soccer"):
            try:
                if label == "ncaabb":
                    ncaabb_games(date=d)
                elif label == "mlb":
                    mlb_games(date=d)
                elif label == "ufc":
                    ufc_games(date=d)
                elif label == "soccer":
                    soccer_games(date=d, league="all")
                else:
                    team_games(label, date=d)
            except Exception as e:
                print(f"[results-backfill] {d}/{label} skipped: {e}")
            _t.sleep(0.4)
        _t.sleep(0.5)
    print(f"[results-backfill] team sports done ({days} days)")

    # Pass 2: tennis — builds each past day (heavier). Opt-in via env var.
    if os.environ.get("RESULTS_BACKFILL_TENNIS", "0") == "1":
        for off in range(1, days + 1):
            if floor and today - dt.timedelta(days=off) <= floor:
                break
            d = (today - dt.timedelta(days=off)).isoformat()
            try:
                list_matches(date=d)   # builds (if needed) + settles tennis
            except Exception as e:
                print(f"[results-backfill] {d}/tennis skipped: {e}")
            _t.sleep(1.5)
        print(f"[results-backfill] tennis done ({days} days)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        from db import init_db
        init_db()
    except Exception as e:
        print(f"[startup] init_db failed: {e}")

    # One-time schema catch-up: older DBs predate these odds_snapshot columns, so
    # every ATS query was failing with "no such column: odds_snapshot.open_spread".
    # Add any that are missing; a duplicate just rolls back harmlessly.
    try:
        from sqlalchemy import text as _sqltext
        with SessionLocal() as _mdb:
            for _col in ("open_spread", "last_spread"):
                try:
                    _mdb.execute(_sqltext(
                        f"ALTER TABLE odds_snapshot ADD COLUMN {_col} FLOAT"))
                    _mdb.commit()
                    print(f"[migrate] added odds_snapshot.{_col}")
                except Exception:
                    _mdb.rollback()
            for _col, _typ in (("buy_line", "FLOAT"), ("buy_price", "INTEGER"), ("model_line", "FLOAT"),
                               ("caution", "TEXT")):
                try:
                    _mdb.execute(_sqltext(f"ALTER TABLE posted_plays ADD COLUMN {_col} {_typ}"))
                    _mdb.commit()
                    print(f"[migrate] added posted_plays.{_col}")
                except Exception:
                    _mdb.rollback()
            # ats_results gained team-name columns for the public results log.
            for _col in ("home_name", "away_name"):
                try:
                    _mdb.execute(_sqltext(
                        f"ALTER TABLE ats_results ADD COLUMN {_col} VARCHAR(80)"))
                    _mdb.commit()
                    print(f"[migrate] added ats_results.{_col}")
                except Exception:
                    _mdb.rollback()
    except Exception as e:
        print(f"[migrate] odds_snapshot check skipped: {e}")

    # Loud check: are accounts/bets on durable storage? Surfaces the #1 footgun
    # (SQLite on Railway's ephemeral disk) in the deploy logs immediately.
    try:
        import os as _os
        from db import DATABASE_URL as _DBU
        if _DBU.startswith("postgresql"):
            print("[storage] OK: external Postgres, data persists across redeploys.")
        else:
            _p = _DBU.replace("sqlite:///", "")
            _mounted = _os.path.ismount(_os.path.dirname(_p) or ".") or _os.path.ismount("/data")
            if _mounted:
                print(f"[storage] OK: SQLite on a mounted volume ({_p}), survives redeploys.")
            else:
                print("=" * 70)
                print("[storage] !!! WARNING: SQLite is on EPHEMERAL disk at "
                      f"{_p}. Accounts and bets will be ERASED on every redeploy.")
                print("[storage] Fix: attach a Railway Volume mounted at /data, OR set "
                      "DATABASE_URL to a managed Postgres (Neon/Supabase/Railway).")
                print("=" * 70)
    except Exception as e:
        print(f"[storage] durability check failed: {e}")

    run_bg = os.environ.get("RUN_BACKGROUND", "1") == "1"
    startup_build = os.environ.get("STARTUP_BUILD", "0") == "1"

    # Warren Nolan RPI warm-up — light, runs whenever background is on.
    if USE_REAL and run_bg:
        # Delay the RPI warm-up so the heavy parse doesn't run during the Railway
        # healthcheck window. The app passes /healthz first; RPI loads ~60s later.
        def _warm_rpi():
            import time as _t
            _t.sleep(60)
            try:
                import warrennolan
                warrennolan.warm()
            except Exception as e:
                print(f"[startup] warrennolan warm failed: {e}")
        import threading as _thr
        _thr.Thread(target=_warm_rpi, daemon=True).start()

        # Pre-warm the pro roster-move boards (MLB via statsapi, NBA/NFL/NHL via
        # ESPN per-team pages) a bit after boot so they're ready on first view.
        # Each board() call builds in its own background thread and caches.
        def _warm_pro_moves():
            import time as _t
            _t.sleep(75)
            try:
                import pro_moves
                for _lg in ("mlb", "nba", "nfl", "nhl"):
                    try:
                        pro_moves.board(_lg)
                    except Exception as e:
                        print(f"[pro-moves] warm {_lg} failed: {e}")
                try:
                    pro_moves.cbase_board()
                except Exception as e:
                    print(f"[pro-moves] warm cbase failed: {e}")
            except Exception as e:
                print(f"[pro-moves] warm setup failed: {e}")
        _thr.Thread(target=_warm_pro_moves, daemon=True).start()

        # Keep win-total projections warm so NBA/CBB (30-100 team schedules)
        # load instantly instead of building live on the first click.
        def _warm_wintotals():
            import time as _t
            _t.sleep(45)
            while True:
                try:
                    import win_totals_provider as WTP
                    for _s in sorted(WIN_TOTAL_SPORTS):
                        try:
                            data = _json_clean(WTP.project_league(_s))
                            _wt_cache[_s] = (_t.time(), data)
                            n = len((data or {}).get("teams") or [])
                            print(f"[wintotals] warmed {_s}: {n} teams")
                        except Exception as e:
                            print(f"[wintotals] warm {_s} failed: {e}")
                        _t.sleep(3)
                except Exception as e:
                    print(f"[wintotals] warm setup failed: {e}")
                _t.sleep(max(300, _WT_TTL - 300))   # refresh a bit before TTL
        _thr.Thread(target=_warm_wintotals, daemon=True).start()

        # One-time backfill: older ATS rows were graded before we captured team
        # names. Fill them from the game cache (keyed by sport+ref) so the public
        # log shows matchups instead of blanks.
        def _ats_name_backfill():
            import time as _t, json as _json
            _t.sleep(55)
            try:
                from models import ATSResult, GameCache
                with SessionLocal() as db:
                    rows = db.query(ATSResult).filter(ATSResult.home_name.is_(None)).all()
                    if not rows:
                        return
                    filled = 0
                    for r in rows:
                        gc = db.query(GameCache).filter_by(sport=r.sport, ref=str(r.ref)).first()
                        if not gc or not gc.payload:
                            continue
                        try:
                            g = _json.loads(gc.payload)
                        except Exception:
                            continue
                        hn = (g.get("home") or {}).get("name")
                        an = (g.get("away") or {}).get("name")
                        if hn:
                            r.home_name = hn[:80]
                            r.away_name = (an or "")[:80]
                            filled += 1
                    if filled:
                        db.commit()
                    print(f"[ats] name backfill filled {filled}/{len(rows)}")
            except Exception as e:
                print(f"[ats] name backfill skipped: {e}")
        _thr.Thread(target=_ats_name_backfill, daemon=True).start()

        # One-shot DEPTH PROBE: the Season-depth panel shows zeros for college
        # (ncaaf/ncaab) because ESPN's old standings endpoint no longer carries
        # points-for/against for those leagues (and may be failing outright).
        # This tries several candidate endpoints from Railway (which CAN reach
        # ESPN) and prints, per endpoint: HTTP status, team count, and a sample
        # team's full stat name->value map, plus the per-team statistics feed
        # (the real "stat sheet"). Search Railway logs for [depthprobe] and
        # paste the output. Disable later with DEPTH_PROBE=0.
        def _depth_probe():
            import time as _t, json as _json
            _t.sleep(30)
            if os.environ.get("DEPTH_PROBE", "0") != "1":
                return
            try:
                import httpx
            except Exception as e:
                print(f"[depthprobe] httpx missing: {e}")
                return
            yr = __import__("datetime").datetime.utcnow().year
            UA = {"User-Agent": "Mozilla/5.0"}

            def _grab(url):
                try:
                    r = httpx.get(url, timeout=18, follow_redirects=True, headers=UA)
                    return r.status_code, r.text
                except Exception as e:
                    return None, f"ERR {e}"

            def _collect_entries(node, acc):
                if isinstance(node, dict):
                    if isinstance(node.get("entries"), list):
                        for e in node["entries"]:
                            if isinstance(e, dict) and e.get("team"):
                                acc.append(e)
                    for v in node.values():
                        _collect_entries(v, acc)
                elif isinstance(node, list):
                    for v in node:
                        _collect_entries(v, acc)

            def _entry_stats(e):
                tm = e.get("team") or {}
                nm = tm.get("displayName") or tm.get("name") or "?"
                sv = {}
                for s in (e.get("stats") or []):
                    if s.get("name") is not None:
                        sv[s["name"]] = s.get("value")
                        dv = s.get("displayValue")
                        if dv not in (None, ""):
                            sv[s["name"] + "/d"] = dv
                return str(tm.get("id") or ""), nm, sv

            def _dump_standings(tag, url):
                st, body = _grab(url)
                if st != 200 or not isinstance(body, str) or not body.startswith(("{", "[")):
                    print(f"[depthprobe] {tag} status={st} bytes={len(body) if body else 0} url={url} head={str(body)[:120]}")
                    return None
                try:
                    data = _json.loads(body)
                except Exception as e:
                    print(f"[depthprobe] {tag} status=200 JSON-FAIL {e} url={url}")
                    return None
                acc = []
                _collect_entries(data, acc)
                print(f"[depthprobe] {tag} status=200 bytes={len(body)} teams={len(acc)} url={url}")
                if acc:
                    for e in acc[:1]:
                        tid, nm, sv = _entry_stats(e)
                        print(f"[depthprobe]   SAMPLE {nm} id={tid} stats={_json.dumps(sv)[:900]}")
                return acc

            def _dump_teamstats(tag, sportword, league):
                # team list -> pick a sample id -> per-team statistics (the stat sheet)
                st, body = _grab(f"https://site.web.api.espn.com/apis/site/v2/sports/{sportword}/{league}/teams")
                tid = None; tnm = None
                try:
                    data = _json.loads(body)
                    lst = (((data.get("sports") or [{}])[0].get("leagues") or [{}])[0].get("teams") or [])
                    if lst:
                        tid = str(((lst[0] or {}).get("team") or {}).get("id") or "")
                        tnm = ((lst[0] or {}).get("team") or {}).get("displayName")
                    print(f"[depthprobe] {tag} teams-list status={st} count={len(lst)} sample={tnm}#{tid}")
                except Exception as e:
                    print(f"[depthprobe] {tag} teams-list status={st} parse-fail {e}")
                if not tid:
                    return
                st2, body2 = _grab(f"https://site.web.api.espn.com/apis/site/v2/sports/{sportword}/{league}/teams/{tid}/statistics")
                if st2 != 200 or not body2.startswith("{"):
                    print(f"[depthprobe] {tag} teamstats status={st2} bytes={len(body2) if body2 else 0} head={str(body2)[:120]}")
                    return
                try:
                    d2 = _json.loads(body2)
                    cats = (((d2.get("results") or {}).get("stats") or {}).get("categories")) or \
                           (((d2.get("statistics") or {}).get("splits") or {}).get("categories")) or []
                    print(f"[depthprobe] {tag} teamstats status=200 categories={[c.get('name') for c in cats][:12]}")
                    for c in cats:
                        if c.get("name") in ("scoring", "general", "scoringPerGame", "offense", "defensive", "defense"):
                            pairs = {(s.get("name") or s.get("abbreviation")): (s.get("displayValue") or s.get("value"))
                                     for s in (c.get("stats") or [])}
                            print(f"[depthprobe]   {tag} cat={c.get('name')} {_json.dumps(pairs)[:700]}")
                except Exception as e:
                    print(f"[depthprobe] {tag} teamstats parse-fail {e}")

            def _dump_sched(tag, sw, lg, acc, name_substr):
                # find a played team by name in the standings entries, then sum
                # its completed-game scores (confirms the schedule-feed fix).
                tid = tnm = None
                for e in (acc or []):
                    tm = e.get("team") or {}
                    nm = tm.get("displayName") or ""
                    if name_substr.lower() in nm.lower():
                        tid = str(tm.get("id") or ""); tnm = nm; break
                if not tid:
                    print(f"[depthprobe] {tag} sched: '{name_substr}' not found in standings")
                    return
                st, body = _grab(f"https://site.web.api.espn.com/apis/site/v2/sports/{sw}/{lg}/teams/{tid}/schedule")
                if st != 200 or not body.startswith("{"):
                    print(f"[depthprobe] {tag} sched status={st} head={str(body)[:120]}")
                    return
                try:
                    d = _json.loads(body)
                    pf = pa = g = w = 0
                    for ev in (d.get("events") or []):
                        comp = (ev.get("competitions") or [{}])[0]
                        stt = (comp.get("status") or ev.get("status") or {}).get("type") or {}
                        if not stt.get("completed"):
                            continue
                        cs = comp.get("competitors") or []
                        me = next((x for x in cs if str((x.get("team") or {}).get("id")) == tid), None)
                        op = next((x for x in cs if str((x.get("team") or {}).get("id")) != tid), None)
                        if not me or not op:
                            continue
                        def _sc(c):
                            s = c.get("score"); return (s.get("value") if isinstance(s, dict) else s)
                        ms, oss = _sc(me), _sc(op)
                        try:
                            ms = float(ms); oss = float(oss)
                        except Exception:
                            continue
                        pf += ms; pa += oss; g += 1
                        if me.get("winner") is True or ms > oss:
                            w += 1
                    if g:
                        print(f"[depthprobe] {tag} sched {tnm}#{tid}: games={g} ppg={round(pf/g,1)} papg={round(pa/g,1)} diff={round(pf-pa,1)} win%={round(100*w/g,1)}")
                    else:
                        print(f"[depthprobe] {tag} sched {tnm}#{tid}: no completed games yet")
                except Exception as e:
                    print(f"[depthprobe] {tag} sched parse-fail {e}")

            try:
                probes = [
                    ("ncaaf", "football", "college-football", "Ohio State"),
                    ("ncaab", "basketball", "mens-college-basketball", "Washington"),
                    ("nfl", "football", "nfl", "Buffalo"),
                ]
                for sp, sw, lg, team in probes:
                    print(f"[depthprobe] ===== {sp} =====")
                    acc = _dump_standings(f"{sp}/site.api.v2", f"https://site.web.api.espn.com/apis/v2/sports/{sw}/{lg}/standings")
                    _dump_standings(f"{sp}/cdn.core", f"https://cdn.espn.com/core/{lg}/standings?xhr=1")
                    _dump_sched(f"{sp}", sw, lg, acc, team)
                    _t.sleep(1)
                print("[depthprobe] ===== done =====")
            except Exception as e:
                print(f"[depthprobe] setup failed: {e}")
        _thr.Thread(target=_depth_probe, daemon=True).start()

        # One-shot SPORTSDB PROBE: confirms whether this host can reach
        # TheSportsDB and what it returns (cutout/render availability + venue
        # fanart) for a few known players. Search Railway logs for
        # [sportsdbprobe] and paste. Disable with SPORTSDB_PROBE=0.
        def _sportsdb_probe():
            import time as _t
            _t.sleep(35)
            if os.environ.get("SPORTSDB_PROBE", "0") != "1":
                return
            try:
                import sportsdb
            except Exception as e:
                print(f"[sportsdbprobe] import failed: {e}")
                return
            print(f"[sportsdbprobe] ===== key={sportsdb._KEY} =====")
            tests = [("nba", "Jalen Brunson"), ("nba", "Karl-Anthony Towns"),
                     ("nfl", "Isaiah Likely"), ("nfl", "Patrick Mahomes"),
                     ("nhl", "Connor McDavid"), ("mlb", "Aaron Judge")]
            for sp, nm in tests:
                try:
                    r = sportsdb._get(
                        "https://www.thesportsdb.com/api/v1/json/%s/searchplayers.php"
                        % sportsdb._KEY, {"p": nm})
                    body = r.text or ""
                    print(f"[sportsdbprobe] {sp}/{nm} http={r.status_code} bytes={len(body)}")
                    try:
                        players = (r.json() or {}).get("player") or []
                    except Exception:
                        players = []
                    print(f"[sportsdbprobe]   matches={len(players)} "
                          + "; ".join(f"{p.get('strPlayer')}|{p.get('strSport')}|"
                                      f"cut={bool(p.get('strCutout'))}|ren={bool(p.get('strRender'))}"
                                      for p in players[:4]))
                    a = sportsdb.player_assets(nm, sp) or {}
                    print(f"[sportsdbprobe]   resolved cutout={ (a.get('cutout') or '')[:70] } "
                          f"fanart={ (a.get('fanart') or '')[:70] } stadium={ (a.get('stadium') or '')[:60] }")
                except Exception as e:
                    print(f"[sportsdbprobe] {sp}/{nm} ERR {str(e)[:160]}")
                _t.sleep(1)
            print("[sportsdbprobe] ===== done =====")
        _thr.Thread(target=_sportsdb_probe, daemon=True).start()

        # One-shot WIKIPEDIA PROBE: TheSportsDB's free tier is paywalled (403),
        # so check whether Wikipedia (free, no key) is reachable and returns a
        # real photo for the same players. Search logs for [wikiprobe]. Disable
        # with WIKI_PROBE=0.
        def _wiki_probe():
            import time as _t
            _t.sleep(40)
            if os.environ.get("WIKI_PROBE", "0") != "1":
                return
            try:
                import wikiphoto
                import httpx
            except Exception as e:
                print(f"[wikiprobe] import failed: {e}")
                return
            print("[wikiprobe] ===== start =====")
            # Ambiguous names (Josh Allen=QB vs LB, Josh Hart) are exactly the ones
            # whose bare title is a disambiguation page with no photo -> headshot
            # fallback. Pass the sport so the resolver's search bias kicks in.
            samples = [
                ("Josh Allen", "nfl"), ("Patrick Mahomes", "nfl"),
                ("Josh Hart", "nba"), ("Jalen Brunson", "nba"),
                ("Connor McDavid", "nhl"),
            ]
            for nm, sp in samples:
                try:
                    bare = wikiphoto._img_of(wikiphoto._summary(nm))
                    resolved = wikiphoto.photo(nm, sp)
                    print(f"[wikiprobe] {nm} ({sp}) bare_img="
                          + ("yes" if wikiphoto._acceptable(bare, nm) else "NO")
                          + " resolved=" + (resolved.rsplit("/", 1)[-1][:60]
                                            if resolved else "NONE"))
                    if resolved:
                        ir = httpx.get(resolved, timeout=10, follow_redirects=True,
                                       headers={"User-Agent": wikiphoto._UA})
                        clen = ir.headers.get("content-length") or len(ir.content or b"")
                        print(f"[wikiprobe]   IMG_FETCH http={ir.status_code} "
                              f"type={ir.headers.get('content-type')} bytes={clen}")
                except Exception as e:
                    print(f"[wikiprobe] {nm} ERR {str(e)[:170]}")
                _t.sleep(1)
            print("[wikiprobe] ===== done =====")
        _thr.Thread(target=_wiki_probe, daemon=True).start()

        # One-shot INJURY PROBE (CBB): ESPN's college-basketball injury feed is
        # thin/laggy, so dump exactly what it returns before we trust or re-weight
        # it -- how many teams/players, a sample, whether a watched team (Kansas)
        # and player (Council) actually appear, and what the MODEL ends up with
        # after processing. Logs [injprobe]. Enable INJURY_PROBE=1; override the
        # watch with INJURY_PROBE_TEAM / INJURY_PROBE_PLAYER. Disable with =0.
        def _injury_probe():
            import time as _t
            _t.sleep(45)
            if os.environ.get("INJURY_PROBE", "0") != "1":
                return
            try:
                import injuries as _inj
            except Exception as e:
                print(f"[injprobe] import failed: {e}")
                return
            wteam = os.environ.get("INJURY_PROBE_TEAM", "kansas").lower()
            wplayer = os.environ.get("INJURY_PROBE_PLAYER", "council").lower()
            print("[injprobe] ===== start (ncaab) =====")
            url = _inj._inj_url("ncaab")
            print(f"[injprobe] url={url}")
            try:
                data = _inj._ep._get(url, {}) or {}
            except Exception as e:
                print(f"[injprobe] FETCH FAILED: {str(e)[:200]}")
                data = None
            if data is not None:
                blocks = data.get("injuries") or []
                total_players = teams_with = shown = 0
                hit_team, hit_player = [], []
                for blk in blocks:
                    team = blk.get("team") or {}
                    tname = team.get("displayName") or team.get("name") or "?"
                    items = blk.get("injuries") or blk.get("items") or []
                    if items:
                        teams_with += 1
                    for it in items:
                        total_players += 1
                        ath = it.get("athlete") or {}
                        nm = ath.get("displayName", "?")
                        pos = ((ath.get("position") or {}).get("abbreviation")
                               or (ath.get("position") or {}).get("name") or "?")
                        status = (it.get("status") or (it.get("type") or {}).get("description")
                                  or (it.get("details") or {}).get("type") or "?")
                        if shown < 30:
                            print(f"[injprobe]   {tname} | {nm} | {pos} | {status}")
                            shown += 1
                        if wteam in tname.lower():
                            hit_team.append(f"{nm} ({pos}, {status})")
                        if wplayer in nm.lower():
                            hit_player.append(f"{tname}: {nm} ({pos}, {status})")
                print(f"[injprobe] BLOCKS={len(blocks)} teams_with_injuries={teams_with} "
                      f"total_player_rows={total_players}")
                print(f"[injprobe] WATCH team '{wteam}': "
                      + ("; ".join(hit_team) if hit_team else "NOT LISTED in feed"))
                print(f"[injprobe] WATCH player '{wplayer}': "
                      + ("; ".join(hit_player) if hit_player else "NOT FOUND in feed"))
            try:                                  # what the MODEL actually uses:
                tbl = _inj._table("ncaab")
                bn = tbl.get("by_name") or {}
                print(f"[injprobe] MODEL table: {len(bn)} teams carry an injury penalty")
                wt = _inj._norm(wteam)
                ent = next((v for k, v in bn.items() if wt in k), None)
                if ent:
                    plys = ", ".join(f"{p['name']}({p['impact']})" for p in ent.get("players", []))
                    print(f"[injprobe] MODEL '{wteam}' penalty={ent.get('penalty')} players=[{plys}]")
                else:
                    print(f"[injprobe] MODEL '{wteam}': no penalty entry")
            except Exception as e:
                print(f"[injprobe] table failed: {str(e)[:170]}")
            print("[injprobe] ===== done =====")
        _thr.Thread(target=_injury_probe, daemon=True).start()

        # SOURCE PROBE (opt-in, SOURCE_PROBE=1): tests every candidate game-data
        # source FROM THIS SERVER and logs which return data. [srcprobe]
        # On demand any time at /api/probe/sources.
        def _source_probe():
            import time as _t
            _t.sleep(25)
            if os.environ.get("SOURCE_PROBE", "0") != "1":
                return
            try:
                import source_probe
                print("[srcprobe] ===== start =====")
                for line in source_probe.run():
                    print("[srcprobe] " + line)
                print("[srcprobe] ===== done =====")
            except Exception as e:
                print(f"[srcprobe] failed: {e}")
        _thr.Thread(target=_source_probe, daemon=True).start()


    # Results backfill — fills the 30-day accuracy by replaying past finished
    # games into PickResults. Own daemon thread, delayed so the app is healthy
    # first; gated + throttled so it stays safe.
    rb_days = int(os.environ.get("RESULTS_BACKFILL_DAYS", "0") or 0)
    if USE_REAL and run_bg and rb_days > 0:
        def _results_bg():
            import time as _t
            _t.sleep(30)
            try:
                _backfill_results(rb_days)
            except Exception as e:
                print(f"[startup] results backfill failed: {e}")
        import threading as _thr
        _thr.Thread(target=_results_bg, daemon=True).start()

    if USE_REAL and run_bg:
        import threading as _thr_tla
        _thr_tla.Thread(target=_tennis_lookahead, daemon=True).start()

        def _tennis_dedup_once():
            """One pass over every stored day for matches ESPN listed in both tour
            feeds (combined events) before the Jan 1 2027 fix: drop any second
            copy, re-file rows under the draw's tour, and remove graded results
            whose match row no longer exists (a duplicate's result, counted
            twice). Counts only in the log."""
            import time as _t
            _t.sleep(45)
            mark = "/data/tennis_dedup_v3.done" if os.path.isdir("/data") else "tennis_dedup_v3.done"
            if os.path.exists(mark):
                return
            try:
                from seed import purge_cross_tour_dupes
                from models import PickResult
                with SessionLocal() as db:
                    days = sorted({r[1].date() for r in db.query(Match.provider_match_id, Match.scheduled).all()
                                   if str(r[0] or "").split(":", 1)[0] in ("atp", "wta") and r[1]})
                tot = {"days": len(days), "removed": 0, "results_removed": 0, "retagged": 0, "redated": 0,
                       "plays_moved": 0, "unresolved": 0, "failed": 0, "orphan_results_removed": 0}
                for d in days:
                    st = purge_cross_tour_dupes(d, provider)
                    for k in ("removed", "results_removed", "retagged", "redated", "plays_moved",
                              "unresolved", "failed"):
                        tot[k] += st.get(k, 0)
                # graded tennis results whose match is gone (post-rescue only: every
                # tennis result since Dec 27 points at a row in this database)
                since = dt.datetime(2026, 12, 27, 16, 5)
                with SessionLocal() as db:
                    live_ids = {str(r[0]) for r in db.query(Match.id).all()}
                    orph = [p for p in db.query(PickResult).filter(PickResult.sport == "tennis",
                                                                   PickResult.settled_date >= since).all()
                            if str(p.ref) not in live_ids]
                    for p in orph:
                        db.delete(p)
                    db.commit()
                    tot["orphan_results_removed"] = len(orph)
                print(f"[tennis-dedup] sweep v3: {tot} first={days[0] if days else None} last={days[-1] if days else None}")
                if not tot["unresolved"] and not tot["failed"]:
                    open(mark, "w").write(json.dumps(tot))
            except Exception as e:
                print(f"[tennis-dedup] sweep failed: {e}")
        _thr_tla.Thread(target=_tennis_dedup_once, daemon=True).start()

    # Tennis odds warmer — snapshots today's tennis picks' market line from
    # api-tennis (included in the plan) every ~30 min, so units/ROI/CLV settle
    # even for matches no one opened. Independent of the Odds API; the provider
    # caches the whole-day odds pull (~1 request per cycle). Disable: TENNIS_ODDS=0.
    if USE_REAL and run_bg and os.environ.get("TENNIS_ODDS", "1") == "1":
        def _tennis_odds_bg():
            import time as _t
            from models import OddsSnapshot
            _t.sleep(160)   # let the first build settle + pass healthcheck
            refresh = int(os.environ.get("TENNIS_ODDS_REFRESH", "3600") or 3600)
            while True:
                try:
                    plays = _gather_plays(dt.date.today())
                    tennis = [p for p in plays
                              if p.get("sport") == "tennis" and p.get("pmid")]
                    # Skip matches snapshotted within `refresh` secs so each match
                    # costs ~1 odds request/hour (opening line captured once, then
                    # occasional refresh for CLV) — keeps us well under the cap.
                    recent = set()
                    if tennis:
                        cutoff = dt.datetime.utcnow() - dt.timedelta(seconds=refresh)
                        with SessionLocal() as db:
                            for s in (db.query(OddsSnapshot)
                                        .filter(OddsSnapshot.sport == "tennis",
                                                OddsSnapshot.last_seen >= cutoff).all()):
                                recent.add(s.ref)
                    n = 0
                    # ONE odds request for the entire day's slate (ITF included) —
                    # not one-per-match. Keeps tennis odds at ~1 call per cycle no
                    # matter how many matches, so ITF adds no odds cost.
                    day_book = {}
                    try:
                        prov = globals().get("provider")
                        if prov is not None and hasattr(prov, "get_odds"):
                            day_book = prov.get_odds(day=dt.date.today()) or {}
                    except Exception:
                        day_book = {}
                    for p in tennis:
                        if str(p["id"]) in recent:
                            continue
                        try:
                            _attach_tennis_market(p, book=day_book)
                            if p.get("market_odds") is not None:
                                n += 1
                        except Exception:
                            pass
                    if n:
                        print(f"[tennis-odds] snapshotted {n} new match lines")
                except Exception as e:
                    print(f"[tennis-odds] warmer error: {e}")
                _t.sleep(int(os.environ.get("TENNIS_ODDS_SECS", "1800") or 1800))
        import threading as _thr_to
        _thr_to.Thread(target=_tennis_odds_bg, daemon=True).start()

    # Umpire-tendency builder — folds new MLB finals into the per-home-plate-ump
    # run/strikeout profile, computed from the free statsapi. Incremental, so
    # after the first backfill each daily cycle is cheap. Disable: UMP_STATS=0.
    if USE_REAL and run_bg and os.environ.get("UMP_STATS", "1") == "1":
        def _umpire_bg():
            import time as _t
            _t.sleep(200)   # let startup settle + pass healthcheck
            while True:
                try:
                    import umpire_stats
                    for _ in range(6):          # chip through any backlog
                        r = umpire_stats.refresh(days=75, max_games=120)
                        if not r.get("more_pending"):
                            break
                        _t.sleep(20)
                    print(f"[umpire] {umpire_stats.summary()}")
                except Exception as e:
                    print(f"[umpire] bg error: {e}")
                _t.sleep(int(os.environ.get("UMP_STATS_SECS", "86400") or 86400))
        import threading as _thr_um
        _thr_um.Thread(target=_umpire_bg, daemon=True).start()

    # Odds-snapshot warmer — OFF by default. On a free Odds API tier this loop
    # can consume the whole monthly quota and starve the live board's edge/odds.
    # Only enable (ODDS_SNAPSHOT=1) if you have quota headroom (paid plan).
    if run_bg and os.environ.get("ODDS_SNAPSHOT", "0") == "1":
        def _odds_snapshot_bg():
            import time as _t
            _t.sleep(150)
            every = max(1, int(os.environ.get("ODDS_SNAPSHOT_HOURS", "12") or 12)) * 3600
            while True:
                try:
                    import odds_api
                    if odds_api.enabled():
                        today = dt.date.today().isoformat()
                        jobs = [
                            ("mlb", lambda: mlb_games(date=today)),
                            ("ncaabb", lambda: ncaabb_games(date=today)),
                            ("ufc", lambda: ufc_games(date=None)),
                            ("nba", lambda: team_games("nba", date=today)),
                            ("nfl", lambda: team_games("nfl", date=today)),
                            ("nhl", lambda: team_games("nhl", date=today)),
                            ("ncaaf", lambda: team_games("ncaaf", date=today)),
                            ("ncaab", lambda: team_games("ncaab", date=today)),
                            ("soccer", lambda: soccer_games(date=today, league="all")),
                        ]
                        n = 0
                        for name, fn in jobs:
                            try:
                                fn()
                                n += 1
                            except Exception as e:
                                print(f"[odds-snapshot] {name} failed: {e}")
                            _t.sleep(3)
                        print(f"[odds-snapshot] cycle done ({n} boards)")
                except Exception as e:
                    print(f"[odds-snapshot] loop error: {e}")
                _t.sleep(every)
        import threading as _thr_os
        _thr_os.Thread(target=_odds_snapshot_bg, daemon=True).start()

    # Golf matchup tracker — records DataGolf 3-balls at tee-off and grades them
    # on round scores so golf shows up in /api/accuracy units/ROI. No-op without
    # DATAGOLF_KEY. Disable with GOLF_TRACKER=0.
    if run_bg and os.environ.get("GOLF_TRACKER", "0") == "1":
        def _golf_tracker_bg():
            import time as _t
            _t.sleep(180)
            try:
                import datagolf_api
            except Exception:
                return
            tours = [t.strip() for t in
                     os.environ.get("GOLF_TRACKER_TOURS", "pga").split(",") if t.strip()]
            while True:
                if datagolf_api.enabled():
                    import golf_tracker
                    for tr in tours:
                        try:
                            a = golf_tracker.record(tr)
                            s = golf_tracker.settle(tr)
                            if a or s:
                                print(f"[golf-tracker] {tr}: +{a} recorded, {s} settled")
                        except Exception as e:
                            print(f"[golf-tracker] {tr} error: {e}")
                _t.sleep(int(os.environ.get("GOLF_TRACKER_SECS", "3600") or 3600))
        import threading as _thr_gt
        _thr_gt.Thread(target=_golf_tracker_bg, daemon=True).start()

    # Closing-line capture for tracked (tournament) picks — snapshots each pending
    # spread/total/ml pick's book line while its game is pre-game and freezes it at
    # start, so the leaderboard can show CLV ("did they beat the close"). Cheap: the
    # book reads share SGO's cached per-league slate. Disable with CAPPER_CLOSES=0.
    if run_bg and os.environ.get("CAPPER_CLOSES", "1") == "1":
        def _capper_closes_bg():
            import time as _t
            _t.sleep(160)   # let startup settle + pass healthcheck
            import capper_routes as _cap
            while True:
                try:
                    n = _cap.sweep_closes()
                    if n:
                        print(f"[capper-closes] snapshotted {n} pick(s)")
                except Exception as e:
                    print(f"[capper-closes] loop error: {e}")
                _t.sleep(int(os.environ.get("CAPPER_CLOSES_SECS", "600") or 600))
        import threading as _thr_cc
        _thr_cc.Thread(target=_capper_closes_bg, daemon=True).start()

    # AI narration warmer — pre-narrates today's board in the background so user
    # page loads are instant and fully Claude-written. No-op without a key.
    if run_bg and LLM_COMPLETE is not None:
        def _narration_warmer():
            import time as _t
            import narrate as _nar, premium as _prem
            _t.sleep(90)   # pass healthcheck + let the first build settle
            while True:
                try:
                    if _ai_paused():
                        _t.sleep(300)
                        continue
                    target = dt.date.today()
                    plays = [p for p in _gather_plays(target) if p.get("kind") != "draw"]
                    slate = [dict(p) for p in plays]
                    for p in plays:
                        if _ai_paused():
                            break   # breaker tripped mid-pass; stop hammering
                        _nar.warm(_long_reason(p), kind="reason",
                                  sport=p["sport"], llm=LLM_COMPLETE)
                        pf = _prem.premium_facts(p, slate, SessionLocal)
                        _nar.warm(pf["text"], kind="premium",
                                  sport=p["sport"], llm=LLM_COMPLETE)
                except Exception as e:
                    print(f"[ai] narration warmer failed: {e}")
                _t.sleep(int(os.environ.get("AI_WARM_INTERVAL", "1800")))
        import threading as _thr_nw
        _thr_nw.Thread(target=_narration_warmer, daemon=True).start()
        print("[ai] narration warmer started")

    # ---- prop auto-logger -------------------------------------------------
    # Sweeps the whole slate on a loop so EVERY game's props get logged (not just
    # the ones someone opens), then grades them once games finish. This is what
    # makes the prop model-quality record a complete, unbiased sample.
    if run_bg and os.environ.get("PROPS_AUTOLOG", "1").strip().lower() not in ("0", "false", "no"):
        def _props_sweeper():
            # Base sweep every PROPS_AUTOLOG_INTERVAL (6h), plus one extra sweep
            # 30-90 minutes before each tip-off window so every prop's closing
            # number is captured close to the game (that is what the props
            # closing-line test needs). Same free-tier data budget as before:
            # ~4 base sweeps + 1-3 pre-tip sweeps a day.
            import time as _t
            _t.sleep(120)          # let startup settle first
            last, pre_done = 0.0, set()
            base = int(os.environ.get("PROPS_AUTOLOG_INTERVAL", "21600"))
            while True:
                due = time.time() - last >= base
                if not due:
                    try:
                        now = dt.datetime.utcnow()
                        day_ = (now - dt.timedelta(hours=6)).date()
                        for sp_ in ("nba", "nfl"):
                            if day_.month not in SPORT_SEASON.get(sp_, set(range(1, 13))):
                                continue
                            gl = team_games(sp_, day_.isoformat())
                            gl = gl.get("games") if isinstance(gl, dict) else gl
                            for g_ in gl or []:
                                st_ = _parse_iso_utc(g_.get("start_ts"))
                                if st_ is None or str(g_.get("status") or "").lower() not in ("scheduled", "pre", ""):
                                    continue
                                mins = (st_ - now).total_seconds() / 60
                                win = (sp_, st_.strftime("%Y-%m-%dT%H"))
                                if 30 <= mins <= 90 and win not in pre_done:
                                    pre_done.add(win)
                                    due = True
                    except Exception as e:
                        print(f"[props] pre-tip check failed: {e}")
                if due:
                    last = time.time()
                    try:
                        res = _autolog_props()
                        if res.get("logged"):
                            print(f"[props] autolog {res['logged']}")
                        # grade anything that has finished (yesterday included)
                        g = _settle_props(days=3)
                        if g.get("graded"):
                            print(f"[props] graded {g['graded']}")
                    except Exception as e:
                        print(f"[props] autolog sweep failed: {e}")
                else:
                    # backup for the instant grading (a restart mid-game, a missed final):
                    # every 10 minutes, grade anything that has finished
                    try:
                        g = _settle_props(days=2)
                        if g.get("graded"):
                            print(f"[props] graded {g['graded']} (sweep)")
                    except Exception as e:
                        print(f"[props] settle sweep failed: {e}")
                _t.sleep(600)
        import threading as _thr_pa
        _thr_pa.Thread(target=_props_sweeper, daemon=True).start()
        print("[props] auto-logger started")

        def _props_backfill():
            # once per process: props that never graded (blocks, steals, combos,
            # NFL yards, or a 'Jr.' name mismatch) get graded from their final box
            import time as _t
            _t.sleep(300)
            try:
                g = _settle_props(days=21)
                print(f"[props] backfill graded {g.get('graded')}")
            except Exception as e:
                print(f"[props] backfill failed: {e}")
        _thr_pa.Thread(target=_props_backfill, daemon=True).start()

    # ---- Defense vs Position warmer --------------------------------------
    # Building the DvP tables walks ~100 box scores, so warm the cache in the
    # background and refresh it periodically — every page request then hits a
    # ready table instead of triggering the heavy build inline.
    if run_bg:
        def _nfl_recheck_dec27():
            """One time only, Dec 27, 2026 (Nick's call). That morning's NFL plays
            went out on team ratings frozen since October and a Steelers number
            that still counted Aaron Rodgers. Once the ratings are current, any of
            them that no longer clears the bar is pulled before its kickoff, with
            the reason written into the locked record."""
            import time as _t
            day = dt.date(2026, 12, 27)
            flag = "/data/nfl_recheck_2026-12-27.json"
            _t.sleep(75)
            for _ in range(40):
                try:
                    if os.path.exists(flag) or (dt.datetime.utcnow() - dt.timedelta(hours=6)).date() != day:
                        return
                    import espn_elo, nfl_qb
                    age = espn_elo.age_hours("nfl")
                    if age is not None and age < 12 and (nfl_qb.load() or {}).get("teams"):
                        res = _pull_bad_plays("nfl", day, "pulled before kickoff: posted on out-of-date team "
                                              "ratings and quarterbacks; no longer a play on the corrected numbers")
                        if res.get("ok"):
                            with open(flag, "w") as f:
                                json.dump(res, f)
                            print(f"[plays] NFL recheck: {res}")
                            return
                except Exception as e:
                    print(f"[plays] NFL recheck failed: {e}")
                _t.sleep(45)
        import threading as _thr_rc
        _thr_rc.Thread(target=_nfl_recheck_dec27, daemon=True).start()

        def _nfl_qb_loop():
            """Who starts at QB for every NFL team: hourly, every 15 minutes on a
            game morning (inactives come out 90 minutes before kickoff)."""
            import time as _t
            _t.sleep(45)
            while True:
                wait = 3600
                try:
                    import espn_elo, injuries, nfl_qb
                    if espn_elo.in_season("nfl"):
                        n = nfl_qb.refresh()
                        injuries.reload("nfl")
                        print(f"[nfl-qb] {n} starters")
                        ct = dt.datetime.utcnow() - dt.timedelta(hours=6)
                        if ct.weekday() in (0, 3, 5, 6) and 8 <= ct.hour <= 19:
                            wait = 900
                except Exception as e:
                    print(f"[nfl-qb] refresh failed: {e}")
                    wait = 600
                _t.sleep(wait)
        import threading as _thr_qb
        _thr_qb.Thread(target=_nfl_qb_loop, daemon=True).start()

    if run_bg and os.environ.get("ELO_AUTO", "1").strip().lower() not in ("0", "false", "no"):
        def _elo_refresher():
            """Rebuild each Elo-driven sport's ratings once a day while it's in
            season. (The NBA file had sat untouched since June, so this season
            was being projected from last season's final ratings.)"""
            import time as _t
            _t.sleep(240)
            sports_ = [s.strip() for s in os.environ.get("ELO_AUTO_SPORTS", "nba,nfl").split(",") if s.strip()]
            if "nfl" not in sports_:         # the NFL file sat frozen from Oct 22 to Dec 27, 2026
                sports_.append("nfl")
            max_age = float(os.environ.get("ELO_MAX_AGE_H", "20"))
            while True:
                for sp in sports_:
                    try:
                        import espn_elo
                        age = espn_elo.age_hours(sp)
                        if espn_elo.in_season(sp) and (age is None or age > max_age) \
                                and not _ELO_BUILD["running"]:
                            _ELO_BUILD["running"] = True
                            print(f"[elo] auto-rebuild {sp} (age {age})")
                            _run_elo_build(sp, None, None, 2)
                            print(f"[elo] auto-rebuild {sp} done: {(_ELO_BUILD.get('report') or {}).get('games')} games")
                            try:
                                _plays_cache.clear()
                                import espn_provider as _epc
                                _epc._cache.clear()
                            except Exception:
                                pass
                    except Exception as e:
                        _ELO_BUILD["running"] = False
                        print(f"[elo] auto-rebuild {sp} failed: {e}")
                # NBA injury weights by real scoring (a star out costs more than
                # a bench player): rebuild daily in season.
                try:
                    up = "/data/nba_usage.json"
                    uage = (_t.time() - os.path.getmtime(up)) / 3600.0 if os.path.exists(up) else None
                    import espn_elo as _ee
                    if _ee.in_season("nba") and (uage is None or uage > 24):
                        r = injuries_usage_build(sport="nba", confirm="yes", season=0)
                        print(f"[injuries] nba usage rebuilt: {getattr(r, 'body', b'')[:120]}")
                except Exception as e:
                    print(f"[injuries] usage rebuild failed: {e}")
                # NFL starting-QB map (an injured backup QB costs nothing).
                try:
                    import injuries as _injm
                    qp = "/data/nfl_qb.json"
                    qage = (_t.time() - os.path.getmtime(qp)) / 3600.0 if os.path.exists(qp) else None
                    if qage is None or qage > 20:
                        n, yr = _injm.build_qb("nfl")
                        _injm.reload("nfl")
                        print(f"[injuries] nfl QB map: {n} QBs ({yr})")
                except Exception as e:
                    print(f"[injuries] nfl QB map failed: {e}")
                # UFC fighter model: rebuild every fighter's state from ufcstats
                # (upstream CSVs refresh weekly; this is a no-op when < 20h old).
                try:
                    import ufc_model
                    r = ufc_model.refresh()
                    print(f"[ufc-model] {r}")
                except Exception as e:
                    print(f"[ufc-model] refresh failed: {e}")
                # (Best Bets warming lives in its own faster loop below.)
                # NHL goals for/against: refresh from the NHL public API daily
                # in season (the committed file dated from June 2026).
                try:
                    import nhl_provider, refresh_nhl_stats
                    lp = nhl_provider.LIVE_PATH
                    age = (_t.time() - os.path.getmtime(lp)) / 3600.0 if os.path.exists(lp) else None
                    mon = dt.date.today().month
                    if (mon >= 10 or mon <= 6) and (age is None or age > max_age):
                        teams = refresh_nhl_stats.build(refresh_nhl_stats.fetch(refresh_nhl_stats.STANDINGS_URL))
                        if len(teams) >= 30:
                            doc = {"_comment": "server refresh " + dt.datetime.utcnow().isoformat() + "Z",
                                   "updated": dt.datetime.utcnow().isoformat() + "Z", "teams": teams}
                            with open(lp, "w", encoding="utf-8") as f:
                                json.dump(doc, f)
                            print(f"[nhl] stats refreshed: {nhl_provider.reload()} teams")
                except Exception as e:
                    print(f"[nhl] stats refresh failed: {e}")
                _t.sleep(3600)
        import threading as _thr_elo
        _thr_elo.Thread(target=_elo_refresher, daemon=True).start()
        print("[elo] daily refresher started")

        def _best_warmer():
            """Keep today's Best Bets (default filters) built so the page loads
            instantly instead of the ~30s cold build visitors were seeing."""
            import time as _t
            _t.sleep(150)
            while True:
                try:
                    _ct = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date().isoformat()
                    best_bets(date=_ct, sport=None, min_prob=0.0, min_edge=0.0)
                except Exception as e:
                    print(f"[best] warm failed: {e}")
                try:
                    import push
                    if push._load_queue() and not push.quiet_now():
                        push.flush(SessionLocal)      # overnight plays -> morning digest
                except Exception as e:
                    print(f"[push] flush failed: {e}")
                _push_results_check()                 # a slate's results, once it's all graded
                _morning_tasks()                      # daily receipts + ledger anchor
                try:
                    _health_alert()                   # private 14-day CLV check (MODEL_HEALTH_WEBHOOK)
                except Exception as e:
                    print(f"[health] {e}")
                try:
                    _writeups_prebuild()              # today's play writeups, built before tip
                except Exception as e:
                    print(f"[writeup] prebuild: {e}")
                _splits_warm()                        # DK betting splits
                _track_tick()                         # tracked bets: closing lines + grading
                _trends_warm()                        # season finals + lines for team trends
                _backfill_buy_to()                    # playable-to for earlier spread plays
                _injury_watch()                       # key-player status changes -> Discord
                _tennis_lines_tick()                  # tennis game spreads + totals: lock, close, grade
                _t.sleep(max(60, _BEST_TTL - 60))
        _thr_elo.Thread(target=_best_warmer, daemon=True).start()
        _thr_elo.Thread(target=_gamepage_warmer, daemon=True).start()

    if run_bg and os.environ.get("DVP_WARM", "1").strip().lower() not in ("0", "false", "no"):
        def _dvp_warmer():
            import time as _t
            _t.sleep(150)      # let startup settle first
            while True:
                try:
                    import dvp
                    d = dvp.nfl_dvp()
                    print(f"[dvp] nfl warmed: {d.get('games_counted')} games")
                except Exception as e:
                    print(f"[dvp] nfl warm failed: {e}")
                try:
                    import dvp
                    d = dvp.nba_dvp()
                    print(f"[dvp] nba warmed: {d.get('games_counted')} games")
                except Exception as e:
                    print(f"[dvp] nba warm failed: {e}")
                for _cs in ("ncaaf", "ncaab"):
                    try:
                        import dvp
                        d = dvp.college_ratings(_cs)
                        print(f"[dvp] {_cs} ratings warmed: {d.get('teams_counted')} teams")
                    except Exception as e:
                        print(f"[dvp] {_cs} ratings warm failed: {e}")
                try:
                    import cbb_portal
                    # The portal moves happen in spring; in season the board barely
                    # changes, so rebuild it weekly (~5-8 calls of the shared
                    # CFBD/CBBD quota), not on every restart
                    _pf = getattr(cbb_portal, "OUT", "/data/cbb_portal.json")
                    _fresh = os.path.exists(_pf) and (_t.time() - os.path.getmtime(_pf)) < 7 * 86400
                    if _fresh:
                        try:   # an empty board (built while the quota was out) isn't fresh
                            with open(_pf) as _pff:
                                _fresh = bool((json.load(_pff) or {}).get("teams"))
                        except Exception:
                            _fresh = False
                    if cbb_portal._key() and _fresh:
                        cbb_portal.board()                     # loads the saved board
                    elif cbb_portal._key():
                        d = cbb_portal.build()   # synchronous warm (already in bg thread)
                        print(f"[cbb-portal] warmed: {len(d.get('teams') or [])} teams, "
                              f"season {d.get('season')}, {d.get('count_entries')} moves")
                except Exception as e:
                    print(f"[cbb-portal] warm failed: {e}")
                try:
                    import cfb_portal
                    cfb_portal.OUT = "/data/cfb_portal.json"
                    _cp = cfb_portal.load()
                    try:
                        _cp_age = _t.time() - os.path.getmtime(cfb_portal.OUT)
                    except Exception:
                        _cp_age = 1e9
                    # rebuild when missing, when a new portal cycle starts (Jan),
                    # or every 2 weeks while the portal is moving (Dec-Feb)
                    _cp_stale = ((not _cp or not _cp.get("teams"))
                                 or _cp.get("season") != cfb_portal._default_year()
                                 or (_cp_age > 14 * 86400 and dt.date.today().month in (12, 1, 2)))
                    if cfb_portal._key() and _cp_stale:
                        d = cfb_portal.build()
                        print(f"[cfb-portal] warmed: {d.get('ranked')} teams, "
                              f"season {d.get('season')}")
                except Exception as e:
                    print(f"[cfb-portal] warm failed: {e}")
                _t.sleep(int(os.environ.get("DVP_WARM_INTERVAL", "21600")))  # 6h
        import threading as _thr_dvp
        _thr_dvp.Thread(target=_dvp_warmer, daemon=True).start()
        print("[dvp] warmer started")
        if _pw is not None:
            _pw.start()
        _thr_dvp.Thread(target=_backfill_ats_close, daemon=True).start()
        if _ph is not None:
            _ph.start()
        if _ttf is not None:
            _ttf.start()
        if not _regrade_state().get("done"):
            _thr_dvp.Thread(target=_regrade_props_job, daemon=True).start()
        else:
            _thr_dvp.Thread(target=_regrade_pending_loop, daemon=True).start()

    if USE_REAL and run_bg and startup_build:
        def _startup_bg():
            import time as _t
            _t.sleep(5)
            try:
                _ensure_day(dt.date.today())
            except Exception as e:
                print(f"[startup] ensure_day failed: {e}")
            bf = int(os.environ.get("BACKFILL_DAYS", "0") or 0)
            if bf > 0:
                try:
                    _backfill_recent(bf)
                except Exception as e:
                    print(f"[startup] backfill failed: {e}")
        import threading as _thr
        _thr.Thread(target=_startup_bg, daemon=True).start()
        _thr.Thread(target=_prewarm_all, daemon=True).start()
        _thr.Thread(target=_warm_quick_board, daemon=True).start()
    elif USE_REAL is False:
        build_today(provider)

    task = asyncio.create_task(live_engine.run()) if run_bg else None
    team_task = None
    if run_bg and os.environ.get("TEAM_LIVE", "1") != "0":
        try:
            import team_live
            team_live.ON_FINAL.append(_props_on_final)      # grade a game's props the moment it ends
            async def _tl_broadcast(msg):
                # The socket goes to every visitor, so with Pro on it carries no
                # paid play still in progress (Pro pages poll /api/live/scores).
                if paywall.paywall_on() and isinstance(msg, dict) and msg.get("type") == "tscore":
                    msg = dict(msg, games=[paywall.strip_sweat(msg.get("sport"), g) for g in msg.get("games") or []])
                await manager.broadcast(msg)
            team_task = asyncio.create_task(team_live.run(_tl_broadcast))
            print("[team-live] started")
        except Exception as e:
            print(f"[team-live] not started: {e}")
    yield
    live_engine.running = False
    if task:
        task.cancel()
    if team_task:
        team_task.cancel()




def _warm_quick_board():
    """Keep the enriched board cache hot.

    Building the board calls the odds providers per play (tennis hits its API
    once per match), so a cold rebuild can take long enough to time out the
    caller — which is what made the daily Discord card miss. This refreshes the
    cache in the background a little before it expires, so every real request
    (site, bot, daily post) hits a warm copy. PICKS_QUICK_WARM=0 disables."""
    import time as _t
    if os.environ.get("PICKS_QUICK_WARM", "1") != "1":
        print("[warm] quick-board warmer disabled")
        return
    ttl = int(os.environ.get("PICKS_QUICK_TTL", "600") or 600)
    interval = max(60, int(ttl * 0.8))
    _t.sleep(90)   # let the app finish coming up first
    while True:
        try:
            t0 = _t.time()
            res = picks_quick()
            print(f"[warm] board cached: {res.get('count', 0)} plays "
                  f"in {_t.time() - t0:.1f}s")
        except Exception as e:
            print(f"[warm] quick board failed: {e}")
        _t.sleep(interval)


def _tennis_lookahead():
    """Auto-build today + the next few days of the tennis slate so new
    tournaments appear on the site without anyone navigating to them.

    Light by design: _ensure_day skips any day already in the DB, so this only
    does real fetch work when a brand-new day or freshly-released draw first
    shows up. Re-checks a few times a day, which also covers the date rolling
    over at midnight. Controlled by TENNIS_LOOKAHEAD_DAYS (0 disables)."""
    import time as _t
    n = int(os.environ.get("TENNIS_LOOKAHEAD_DAYS", "3") or 0)
    if n <= 0:
        print("[tennis-lookahead] disabled (set TENNIS_LOOKAHEAD_DAYS>0)")
        return
    _t.sleep(60)  # let the app finish coming up first
    while True:
        try:
            today = dt.date.today()
            for off in range(0, n + 1):
                d = today + dt.timedelta(days=off)
                try:
                    _ensure_day(d)
                except Exception as e:
                    print(f"[tennis-lookahead] {d}: {e}")
                _t.sleep(2.0)
        except Exception as e:
            print(f"[tennis-lookahead] loop error: {e}")
        _t.sleep(6 * 3600)  # ~4x/day: picks up new draws and the date rollover


def _prewarm_all():
    """Keep the current slate warm so navigation is fast. OFF by default because
    on a single CPU the background fetching competes with serving pages. Enable
    with PREWARM=1 once on a 2+ CPU instance. (Added during the NCAA work; left
    running it was overloading the one core, causing the whole site to hang.)"""
    import time as _t
    if os.environ.get("PREWARM", "0") != "1":
        print("[prewarm] disabled (set PREWARM=1 to enable, recommended only on 2+ CPU)")
        return
    _t.sleep(45)
    first = True
    while True:
        try:
            today = dt.date.today()
            for off in range(0, 8):
                d = today + dt.timedelta(days=off)
                try:
                    ncaabb_games(date=d.isoformat())
                except Exception as e:
                    print(f"[prewarm] ncaabb {d}: {e}")
                _t.sleep(3.0)
            if first:
                print("[prewarm] initial slate cached"); first = False
        except Exception as e:
            print(f"[prewarm] loop error: {e}")
        _t.sleep(1800)


def _prewarm_ncaabb():
    """Kept for compatibility; the unified _prewarm_all covers college baseball."""
    _prewarm_all()


app = FastAPI(title="Tennis Predictions", lifespan=lifespan)
# Compress responses: the single-page shell is ~900KB of HTML and the record
# endpoints are JSON; gzip cuts both to a fraction on phones.
# Line Logic Pro (paywall.py): remembers each request and filters the pick
# endpoints for free visitors. Added BEFORE GZip so it sits inside it and
# always sees plain JSON. Does nothing until PAYWALL=1.
import paywall
app.add_middleware(paywall.PaywallMiddleware)
app.include_router(paywall.router)
from fastapi.middleware.gzip import GZipMiddleware as _GZip
app.add_middleware(_GZip, minimum_size=1024)

# College football bowl absences (ncaaf_optouts.py): opt-outs, portal exits,
# injuries; merged into the injury move by injuries.py.
try:
    import ncaaf_optouts as _oo
    app.include_router(_oo.router)
except Exception as _oo_err:
    print(f"[startup] ncaaf opt-outs not loaded: {_oo_err}")

# Price Watch (price_watch.py): Pro members name a number, the checker pings
# them when a book gets there. Reads the same cached board the site serves.
try:
    import price_watch as _pw
    app.include_router(_pw.router)
    # names resolve at call time: both handlers are defined further down
    _pw.set_fetcher(lambda sport, day: nhl_slate(date=day) if sport == "nhl" else team_games(sport, date=day))
except Exception as _pw_err:
    _pw = None
    print(f"[startup] price watch not loaded: {_pw_err}")

# Tennis Match Lab (tennis_lab.py): head-to-head and both players' recent
# matches from tennis_matches.json, which the Labs on the match page count from.
try:
    import tennis_lab as _tlab
    app.include_router(_tlab.router)
except Exception as _tlab_err:
    print(f"[startup] tennis lab not loaded: {_tlab_err}")

# Table tennis (tt_feed.py, tt_lab.py, ll-tt.js): off until BETSAPI_TOKEN is set.
try:
    import tt_feed as _ttf
    import tt_lab as _ttl
    app.include_router(_ttl.router)
except Exception as _tt_err:
    _ttf = None
    print(f"[startup] table tennis not loaded: {_tt_err}")

# Projection history (proj_history.py): every board build stores a snapshot
# of a pregame game's model and market numbers when they move.
try:
    import proj_history as _ph
    app.include_router(_ph.router)
    _ph.set_fetcher(lambda sport, day: team_games(sport, date=day))
except Exception as _ph_err:
    _ph = None
    print(f"[startup] projection history not loaded: {_ph_err}")

# Automatic bet tracker (tracker.py).
try:
    from tracker import router as tracker_router
    app.include_router(tracker_router)
except Exception as _trk_err:
    print(f"[startup] tracker router not loaded: {_trk_err}")


@app.get("/api/edge/reliability")
def edge_reliability_api():
    """Stated edge vs realised edge, by edge size and sport (clv_board.reliability)."""
    import clv_board
    try:
        return clv_board.reliability(SessionLocal)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)


@app.get("/api/clv/board")
def clv_board_api(days: int = 0):
    """Every model lean against the closing line, by sport, market and edge size
    (see clv_board.py). days=0 = all time."""
    import clv_board
    try:
        return JSONResponse(clv_board.board(SessionLocal, days=(int(days) or None)),
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        print(f"[clv] board failed: {e}")
        return {"error": "unavailable"}


@app.get("/api/clv/trust")
def clv_trust_api():
    """Per-sport: how much of the model's disagreement with the closing spread
    the results bear out (see clv_board.trust_fit)."""
    import clv_board
    return clv_board.trust(SessionLocal)


@app.get("/api/{sport}/matchup")
def team_matchup(sport: str, home: str = "", away: str = ""):
    """Pre-game stat sheet: both teams' season numbers side by side, with league
    ranks for scoring, allowed and margin (see matchup.py)."""
    import matchup as _mu
    if not (re.match(r"^[0-9]{1,8}$", home or "") and re.match(r"^[0-9]{1,8}$", away or "")):
        return {"error": "team ids required"}
    try:
        return _mu.matchup(sport, home, away)
    except Exception as e:
        print(f"[matchup] {sport} failed: {e}")
        return {"error": "unavailable"}


@app.get("/api/{sport}/trends")
def team_trends(sport: str, home: str = "", away: str = ""):
    """Results & trends for both teams of a game: closing line per final, ATS and
    over/under records (overall, home/away, fav/dog, last 10)."""
    import trends as _tr
    if sport not in _tr.SPORTS:
        return {"error": "unsupported sport"}
    out = {"sport": sport, "source": "Closing line from ESPN's odds feed (DraftKings)"}
    for k, tid in (("home", home), ("away", away)):
        if tid and re.match(r"^[0-9]{1,8}$", tid):
            try:
                out[k] = _tr.team(sport, tid, fetch_ok=True)
            except Exception as e:
                print(f"[trends] {sport} {tid} failed: {e}")
    return out


def _backfill_buy_to():
    """Playable-to numbers for pending spread plays posted before they existed
    (or whose game wasn't on a board at posting): from the board's model margin."""
    try:
        from models import PostedPlay
        since = dt.datetime.combine(_ct_today() - dt.timedelta(days=1), dt.time.min)
        with SessionLocal() as db:
            rows = (db.query(PostedPlay).filter(PostedPlay.kind == "spread", PostedPlay.buy_line.is_(None),
                                                PostedPlay.model_line.is_(None), PostedPlay.play_date >= since).all())
            if not rows:
                return
            boards = {}
            n = 0
            for pp in rows:
                if _posted_result(db, pp):
                    continue
                key = (pp.sport, pp.play_date.date().isoformat())
                if key not in boards:
                    try:
                        gs = team_games(pp.sport, key[1])
                        boards[key] = {str(g.get("id")): g for g in (gs if isinstance(gs, list) else [])}
                    except Exception:
                        boards[key] = {}
                g = boards[key].get(str(pp.ref))
                if not g or g.get("exp_margin") is None or g.get("status") in ("live", "finished"):
                    continue
                bl, fair = _spread_buy_to(pp.sport, pp.side, pp.line, g.get("exp_margin"))
                pp.model_line = fair
                if bl is not None:
                    pp.buy_line, pp.buy_price = bl, -110
                n += 1
            if n:
                db.commit()
                print(f"[plays] playable-to filled for {n} plays")
    except Exception as e:
        print(f"[plays] buy-to backfill failed: {e}")


def _injury_watch():
    """Key-player status changes (ruled out, cleared, newly questionable) on
    today's games: the boards re-run on the fresh report; post each change with
    what the model now says, so nobody bets a number that just moved."""
    try:
        import injuries as _inj
        today = _ct_today()
        for sp in ("nba", "nfl", "ncaab", "ncaaf", "wnba", "wncaab"):
            try:
                if today.month not in SPORT_SEASON.get(sp, set(range(1, 13))):
                    continue
            except Exception:
                pass
            ch = _inj.key_changes(sp)
            if not ch:
                continue
            try:
                games = team_games(sp, today.isoformat())
                games = games if isinstance(games, list) else []
            except Exception:
                games = []
            lines = []
            for c in ch[:8]:
                g = next((x for x in games if c.get("tid") and c["tid"] in (str(x["home"].get("team_id")), str(x["away"].get("team_id")))
                          and x.get("status") not in ("live", "finished")), None)
                if g is None:
                    continue                    # not playing today: no number to move
                verb = {"out": "ruled OUT", "playing": "cleared / off the report",
                        "uncertain": f"now {c['status']}"}.get(c["after"], c["status"])
                em = g.get("exp_margin")
                fav = g["home"]["abbr"] if (em or 0) >= 0 else g["away"]["abbr"]
                mk = (g.get("odds") or {}).get("spread_home")
                ha = g["home"]["abbr"]
                mkt = f", market {ha} {mk:+g}" if mk is not None else ""
                lines.append(f"• **{c['name']}** ({c.get('team') or ''}) {verb} — "
                             f"{g['away']['abbr']} @ {ha}: model {fav} by {abs(em or 0):.1f}{mkt}")
            if lines:
                _discord_post(f"🩺 **{sp.upper()} injury update** — the model re-ran:\n" + "\n".join(lines) +
                              "\nPlays on games with a key player still questionable wait until the status is known.")
    except Exception as e:
        print(f"[injury] watch failed: {e}")


_TRENDS_BOOT = []


def _tennis_lines_tick():
    """Paper-track tennis games handicaps and total games (tennis_track.py):
    lock the model's side on first sighting, refresh the close until the start,
    grade from ESPN set scores. Uses the cached odds-API tennis events (no extra
    requests beyond the board's own refresh)."""
    try:
        import odds_api
        import tennis_track as TT
        evs = odds_api.get_tennis_events() or []
        with SessionLocal() as db:
            new, upd = TT.log(db, evs)
            if new:
                print(f"[tennis-lines] {new} new line(s) locked, {upd} refreshed")
            try:
                from espntennis import ESPNTennisProvider
                g = TT.grade(db, ESPNTennisProvider().final_results)
                if g:
                    print(f"[tennis-lines] graded {g}")
            except Exception as e:
                print(f"[tennis-lines] grade failed: {e}")
        _tennis_post_plays()
    except Exception as e:
        print(f"[tennis-lines] tick failed: {e}")


# Tennis posts GAME SPREADS only (moneylines stay off: the market's match price
# beats the model's). A spread posts when the calibrated model, with both
# players' serve/return profiles in play, clears TENNIS_SPREAD_MIN_EV at the
# real price. Half stake until the tracked lines prove they beat the close.
TENNIS_SPREAD_MIN_EV = float(os.environ.get("TENNIS_SPREAD_MIN_EV", "0.05"))
TENNIS_SPREAD_MAX_EV = 0.20


def _tennis_spread_caution():
    """Half-stake note until tennis game spreads have proven themselves against
    the closing line (120+ tracked lines that moved, 50%+ toward the model)."""
    try:
        import tennis_track as TT
        with SessionLocal() as db:
            rec = TT.record(db, 365).get("spread", {}).get("all") or {}
        mv = (rec.get("toward") or 0) + (rec.get("against") or 0)
        if mv >= 120 and (rec.get("beat_pct") or 0) >= 50:
            return None
        return (f"Tennis game spreads are new: half stake until the tracked lines prove they beat the "
                f"closing line ({mv} of 120 measured so far)")
    except Exception:
        return "Tennis game spreads are new: half stake until they prove they beat the closing line"


def _tennis_post_plays():
    if os.environ.get("TENNIS_SPREAD_PLAYS", "1") != "1":
        return
    try:
        import tennis_track as TT
        from clv import american_to_prob
        now = dt.datetime.utcnow()
        plays = []
        for ref, (e, reads) in list(TT.LAST_READS.items()):
            r = reads.get("spread")
            m = reads.get("_model") or {}
            start = TT._parse_dt(e.get("commence"))
            if not r or start is None or start <= now + dt.timedelta(minutes=10) or start > now + dt.timedelta(hours=36):
                continue
            if not m.get("calibrated") or not (m.get("profile_shift") or {}).get("used"):
                continue                     # no player info in play: the book knows at least as much
            ev = float(r["ev"])
            price = int(r["p1"] if r["side"] == "a" else r["p2"])
            if not (TENNIS_SPREAD_MIN_EV <= ev <= TENNIS_SPREAD_MAX_EV) or not (-250 <= price <= 250):
                continue
            imp = american_to_prob(price)
            prob = float(r["p"])
            if imp is None or not (0.30 <= prob <= 0.85):
                continue
            side = "home" if r["side"] == "a" else "away"
            line = float(r["line"]) if r["side"] == "a" else -float(r["line"])
            name = e.get("home") if r["side"] == "a" else e.get("away")
            ct = start - dt.timedelta(hours=6)
            plays.append({"sport": "tennis", "id": ref, "kind": "spread", "market_odds": price,
                          "prob": round(prob, 4), "edge_pct": round(100 * (prob - imp), 1),
                          "pick": f"{name} {_fmt_spread(line)} games",
                          "match": f"{e.get('home')} vs {e.get('away')}",
                          "event_time": ct.strftime("%-I:%M %p CT"), "league": e.get("title"),
                          "ats": {"side": side, "line": line},
                          "_buy": (None, None, None), "_caution_override": True,
                          "play_day": ct.date()})
        if not plays:
            return
        why = _tennis_spread_caution()
        by_day = {}
        for p in plays:
            p["_caution_text"] = why
            by_day.setdefault(p.pop("play_day"), []).append(p)
        for day, ps in by_day.items():
            _post_plays(day, ps)
    except Exception as e:
        print(f"[tennis-lines] post failed: {e}")


@app.get("/api/tennis/lines")
def tennis_lines_api(days: int = 120):
    """Tennis game spreads and total games: the model's read on every line the
    books post (locked at first sighting), how often the line moved its way,
    and how the side did at the opening price. Plus today's open reads."""
    import tennis_track as TT
    from models import TennisLine
    with SessionLocal() as db:
        out = TT.record(db, days)
        now = dt.datetime.utcnow()
        rows = (db.query(TennisLine).filter(TennisLine.result.is_(None), TennisLine.start.isnot(None),
                                            TennisLine.start > now - dt.timedelta(hours=3))
                .order_by(TennisLine.start).limit(200).all())
        out["open"] = [{"ref": r.ref, "market": r.market, "tour": r.tour, "tournament": r.tournament,
                        "start": r.start.isoformat() + "Z", "a": r.player_a, "b": r.player_b,
                        "side": r.open_side, "line": r.open_line, "price_1": r.open_price_1,
                        "price_2": r.open_price_2, "p": r.open_p, "mkt": r.open_mkt, "ev": r.open_ev,
                        "now_line": r.last_line, "now_side": r.last_side, "now_ev": r.last_ev}
                       for r in rows]
    return out


def _trends_warm():
    """First call fills the whole season in its own thread (one request per past
    date, kept on the volume); later calls top up yesterday/today."""
    def run(budget):
        try:
            import trends as _tr
            n = _tr.warm(budget=budget)
            if n:
                print(f"[trends] filled {n} scoreboard days")
        except Exception as e:
            print(f"[trends] warm failed: {e}")
    if not _TRENDS_BOOT:
        _TRENDS_BOOT.append(1)
        threading.Thread(target=run, args=(600,), daemon=True).start()
    else:
        run(8)


@app.get("/api/splits/{sport}")
def splits_board(sport: str):
    """Raw DraftKings betting splits for a league (next 7 days)."""
    import splits as _spl
    return {"sport": sport, "events": _spl.fetch(sport), "source": "DraftKings Sportsbook (DK Network)"}


@app.get("/api/splits/{sport}/match")
def splits_match(sport: str, home: str = "", away: str = "", home_abbr: str = "", away_abbr: str = "",
                 home_loc: str = "", away_loc: str = ""):
    import splits as _spl
    g = {"home": {"name": home, "abbr": home_abbr, "location": home_loc},
         "away": {"name": away, "abbr": away_abbr, "location": away_loc}}
    return _spl.match(sport, g) or {"markets": {}, "sharp": [], "none": True}


def _track_final(sport, ref, game_date):
    """Final score for a tracked bet's game, or None while it isn't final."""
    from models import PickResult
    d = dt.date.fromisoformat(game_date) if game_date else _ct_today()
    s = sports.get(sport)
    g = None
    for day in (d, d + dt.timedelta(days=1), d - dt.timedelta(days=1)):
        try:
            if sport == "nhl":
                from nhl_games import get_games as _nhg
                g = next((x for x in _nhg(day) if str(x["id"]) == str(ref)), None)
            elif s and s.game:
                g = s.game(day, ref)
        except Exception:
            g = None
        if g:
            break
    if g:
        if g.get("status") != "finished":
            return None
        sc = g.get("score") or {}
        hs = sc.get("home") if sc.get("home") is not None else (g.get("home") or {}).get("score")
        as_ = sc.get("away") if sc.get("away") is not None else (g.get("away") or {}).get("score")
        try:
            return {"home": int(hs), "away": int(as_), "winner": g.get("winner")}
        except (TypeError, ValueError):
            # no score (a fight): the result alone grades the moneyline
            return {"home": None, "away": None, "winner": g.get("winner")} if g.get("winner") else None
    with SessionLocal() as db:                    # moneyline-only sports: graded winner
        r = db.query(PickResult).filter_by(sport=sport, ref=str(ref)).first()
        if r is not None and r.actual in ("home", "away", "draw"):
            return {"home": None, "away": None, "winner": r.actual}
    return None


_TRACK_CLOSE = {}


def _track_close(sport, ref):
    c = dict(_TRACK_CLOSE.get((sport, str(ref))) or {})
    if c.get("spread_home") is None or (c.get("ml_home") is None and c.get("ml_away") is None):
        from models import OddsSnapshot
        with SessionLocal() as db:
            s = db.query(OddsSnapshot).filter_by(sport=sport, ref=str(ref)).first()
            if s is not None:
                if c.get("spread_home") is None and s.last_spread is not None:
                    c["spread_home"] = s.last_spread
                if s.last_odds is not None:
                    c.setdefault("ml_home" if s.side == "home" else "ml_away", s.last_odds)
    if c.get("spread_home") is None or c.get("total") is None:
        try:                                        # DraftKings close from ESPN's odds feed
            import trends as _tr
            if sport in _tr.CORE_LG:
                sp, tot, _bk = _tr._core_line(sport, ref)
                if c.get("spread_home") is None and sp is not None:
                    c["spread_home"] = sp
                if c.get("total") is None and tot is not None:
                    c["total"] = tot
        except Exception:
            pass
    return c


def _track_tick():
    """Every warm cycle: remember the latest pre-game number for tracked games
    starting soon (the closing line), then grade whatever went final."""
    try:
        import tracker
        from models import TrackedBet
        now = dt.datetime.utcnow()
        soon = {}
        with SessionLocal() as db:
            for b in db.query(TrackedBet).filter(TrackedBet.status == "pending").all():
                try:
                    st = dt.datetime.fromisoformat(str(b.start_iso).replace("Z", "+00:00")).replace(tzinfo=None)
                except Exception:
                    continue
                if now - dt.timedelta(minutes=5) <= st <= now + dt.timedelta(minutes=40):
                    soon.setdefault((b.sport, b.game_date), set()).add(str(b.ref))
        for (sp, gd), refs in soon.items():
            try:
                games = (nhl_slate(date=gd) if sp == "nhl" else ufc_games(date=gd) if sp == "ufc"
                         else soccer_games(date=gd) if sp == "soccer" else team_games(sp, gd))
                if hasattr(games, "body"):                  # nhl_slate answers with a JSONResponse
                    games = json.loads(games.body)
                games = games.get("games") if isinstance(games, dict) else games
                for g in games or []:
                    if str(g.get("id")) in refs and g.get("status") not in ("live", "finished") and g.get("odds"):
                        o = g["odds"]
                        _TRACK_CLOSE[(sp, str(g["id"]))] = {"spread_home": o.get("spread_home"), "total": o.get("total"),
                                                           "ml_home": o.get("ml_home"), "ml_away": o.get("ml_away")}
            except Exception as e:
                print(f"[track] close capture {sp} failed: {e}")
        n = tracker.grade(_track_final, _track_close)
        if n:
            print(f"[track] graded {n}")
    except Exception as e:
        print(f"[track] tick failed: {e}")


def _splits_warm():
    """Refresh betting splits for leagues in season (10-minute cache)."""
    try:
        import splits as _spl
        mo = dt.date.today().month
        for sp in _spl.LEAGUES:
            try:
                if mo not in SPORT_SEASON.get(sp, set(range(1, 13))):
                    continue
            except Exception:
                pass
            _spl.fetch(sp)
    except Exception as e:
        print(f"[splits] warm failed: {e}")


# User accounts, sessions, synced bet log, storage health — see accounts.py.
try:
    from accounts import router as accounts_router
    app.include_router(accounts_router)
except Exception as _acct_err:
    print(f"[startup] accounts router not loaded: {_acct_err}")

# Performance & accuracy reporting endpoints — see reports.py.
try:
    from reports import router as reports_router
    app.include_router(reports_router)
except Exception as _rep_err:
    print(f"[startup] reports router not loaded: {_rep_err}")

# Favicon, icons, PWA manifest + service worker — see static_routes.py.
try:
    from static_routes import router as static_router
    app.include_router(static_router)
except Exception as _static_err:
    print(f"[startup] static router not loaded: {_static_err}")

# Per-game market lines for the bet-from-a-game picker — see markets_routes.py.
try:
    from markets_routes import router as markets_router
    app.include_router(markets_router)
except Exception as _mkt_err:
    print(f"[startup] markets router not loaded: {_mkt_err}")

# Surface / ratings build + ops endpoints — split out to keep main.py phone-sized.
try:
    from ops_routes import router as ops_router
    app.include_router(ops_router)
except Exception as _ops_err:
    print(f"[startup] ops router not loaded: {_ops_err}")

try:
    from chat_routes import router as chat_router
    app.include_router(chat_router)
except Exception as _chat_err:
    print(f"[startup] chat router not loaded: {_chat_err}")

try:
    from promo_routes import router as promo_router
    app.include_router(promo_router)
except Exception as _promo_err:
    print(f"[startup] promo router not loaded: {_promo_err}")

try:
    from stocks_routes import router as stocks_router
    app.include_router(stocks_router)
except Exception as _stocks_err:
    print(f"[startup] stocks router not loaded: {_stocks_err}")

# FBS transfer-portal board (thelinelogic.com/portal) — see portal_routes.py.
try:
    from portal_routes import router as portal_router
    app.include_router(portal_router)
except Exception as _portal_err:
    print(f"[startup] portal router not loaded: {_portal_err}")

# SEO landing pages (/nfl-predictions, /nfl-player-props, /model-track-record, ...)
# + sitemap.xml / robots.txt — organic-traffic engine, see seo_pages.py.
try:
    from seo_pages import router as seo_router
    app.include_router(seo_router)
except Exception as _seo_err:
    print(f"[startup] seo router not loaded: {_seo_err}")

# First-party page analytics (beacon /api/hit, /api/stats, /stats dashboard) —
# privacy-safe, no third-party account. See analytics.py.
try:
    from analytics import router as analytics_router
    app.include_router(analytics_router)
except Exception as _an_err:
    print(f"[startup] analytics router not loaded: {_an_err}")


def _admin_ok(request) -> bool:
    """Owner only: ?token=<PROMO_CRON_TOKEN>, or the owner's own sign-in sent as
    a bearer token. The session cookie alone is not enough, so a link on another
    site can't use a signed-in owner's browser to run one of these."""
    auth = request.headers.get("authorization")
    return bool(_is_owner(request.query_params.get("token", ""), auth) or paywall._admin(request, auth))


# Maintenance addresses outside /api/admin that reset, regrade or rebuild
# something. The site never calls them over the web (its own jobs call the
# functions directly), so only the owner needs them. Their *-status pages stay open.
_OWNER_ONLY = frozenset((
    "/api/golf/tracker-reset", "/api/golf/tracker-regrade", "/api/golf/tracker-recover", "/api/golf/tracker-settle",
    "/api/mlb/regrade", "/api/parlays/rebuild", "/api/ratings/reset-volume", "/api/ratings/build-from-feed",
    "/api/elo/build", "/api/elo/backtest", "/api/refresh/ncaaf", "/api/refresh/ncaab",
    "/api/injuries/usage/build", "/api/injuries/qb/build", "/api/portal/build",
    "/api/tennis/resync", "/api/tennis/surface-backfill", "/api/tennis/profiles/build",
    "/api/mlb/statcast/build", "/api/nfl/profiles/build", "/api/nhl/profiles/build",
))


@app.middleware("http")
async def _admin_gate(request, call_next):
    """Every /api/admin/* address needs the owner, previews included (a preview
    lists Pro plays). Until Dec 27, 2026 the ones that pull, restore or re-lock a
    posted play ran for anyone who had the link."""
    path = re.sub(r"/{2,}", "/", str(request.scope.get("path") or "")).lower()
    if path.startswith("/api/admin/") or path.rstrip("/") in _OWNER_ONLY:
        from starlette.concurrency import run_in_threadpool
        try:
            ok = await run_in_threadpool(_admin_ok, request)
        except Exception:
            ok = False
        if not ok:
            return JSONResponse({"error": "forbidden"}, status_code=403, headers={"Cache-Control": "no-store"})
    return await call_next(request)


@app.middleware("http")
async def _collapse_slashes(request, call_next):
    """The bare domain (thelinelogic.com) forwards to www with a doubled slash
    (www.thelinelogic.com//picks), which 404'd every shared deep link that left
    off the www. Send those to the single-slash address."""
    path = request.url.path
    if path.startswith("//"):
        from fastapi.responses import RedirectResponse
        q = request.url.query
        return RedirectResponse(re.sub(r"/{2,}", "/", path) + (("?" + q) if q else ""), status_code=301)
    return await call_next(request)


@app.middleware("http")
async def _no_cache_api(request, call_next):
    """Prevent edge/CDN/browser caching of API responses. A stale cached empty
    response on /api/ncaabb/games was masking live code for hours; this ensures
    every API call reflects current server state."""
    resp = await call_next(request)
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


def _sets_list(csv: str):
    return [int(x) for x in csv.split(",")] if csv else []


def _match_row(db, m):
    pred = db.query(Prediction).filter_by(match_id=m.id).one_or_none()
    live = db.query(LiveState).filter_by(match_id=m.id).one_or_none()
    predicted = correct = None
    confidence = "high"
    if pred is not None:
        predicted = "a" if pred.prob_a >= 0.5 else "b"
        confidence = getattr(pred, "confidence", "high")
        if live and live.status == "finished" and live.winner in ("a", "b"):
            correct = (predicted == live.winner)
    return {
        "id": m.id, "tier": m.tier, "tournament": m.tournament,
        "tournament_key": m.tournament_key, "round": m.round,
        "surface": m.surface, "player_a": m.player_a, "player_b": m.player_b,
        "scheduled": m.scheduled.isoformat(), "event_time": m.event_time,
        "status": m.status, "prominence": m.prominence or 0,
        "weather": getattr(m, "weather", None),
        "predicted_winner": predicted, "correct": correct,
        "prediction": None if not pred else {
            "prob_a": pred.prob_a, "confidence": confidence,
        },
        "score": None if not live else {
            "sets_a": _sets_list(live.sets_a), "sets_b": _sets_list(live.sets_b),
            "game_a": live.game_a, "game_b": live.game_b,
            "server": live.server, "status": live.status, "winner": live.winner,
        },
    }


@app.get("/api/tennis/rows")
def tennis_rows(date: str | None = None):
    """Read-only: every stored tennis match for a day with its feed id and tour
    (the board's own data plus the provider id), for checking duplicates."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    with SessionLocal() as db:
        rows = (db.query(Match)
                  .filter(Match.scheduled >= dt.datetime.combine(target, dt.time.min),
                          Match.scheduled <= dt.datetime.combine(target, dt.time.max))
                  .order_by(Match.id).all())
        return {"date": target.isoformat(), "n": len(rows),
                "rows": [{"id": m.id, "pmid": m.provider_match_id, "tier": m.tier,
                          "a": m.player_a, "b": m.player_b, "status": m.status} for m in rows]}


@app.get("/api/tennis/debug")
def tennis_debug(date: str | None = None):
    """Read-only diagnostic: what does the tennis API actually return for a date?
    Surfaces the raw success/error (api-tennis returns HTTP 200 even on an
    expired key or blown quota, with success:0 + a message that _call swallows),
    so we can tell 'no data yet' from 'filtered out' from 'auth/quota error'."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    out = {"date": target.isoformat()}
    try:
        if not hasattr(provider, "_call"):
            return {"error": "not using the live API-Tennis provider", **out}
        import httpx
        from apitennis import BASE_URL
        d = target.strftime("%Y-%m-%d")
        # Direct call that does NOT swallow the API's own status fields.
        params = {"method": "get_fixtures", "APIkey": provider.api_key,
                  "timezone": getattr(provider, "timezone", "America/Chicago"),
                  "date_start": d, "date_stop": d}
        r = httpx.get(BASE_URL, params=params, timeout=20.0)
        out["http_status"] = r.status_code
        try:
            data = r.json()
        except Exception:
            data = {}
            out["raw_text"] = (r.text or "")[:300]
        if isinstance(data, dict):
            out["resp_keys"] = list(data.keys())
            out["api_success"] = data.get("success")
            err = data.get("error") or data.get("Error") or data.get("message") or data.get("msg")
            if err:
                out["api_error"] = err
            res = data.get("result")
            out["result_count"] = len(res) if isinstance(res, list) else (
                "none" if res is None else "non-list:" + type(res).__name__)
            if isinstance(res, list) and res:
                out["result0"] = str(res[0])[:500]
            elif res is not None and not isinstance(res, list):
                out["result_value"] = str(res)[:500]
        out["raw_text"] = (r.text or "")[:700]
        out["key_set"] = bool(getattr(provider, "api_key", None))
        out["key_tail"] = ("\u2026" + provider.api_key[-4:]) if getattr(provider, "api_key", None) else None
        out["req_count_today"] = getattr(provider, "_req_count", None)
        out["last_error"] = getattr(provider, "last_error", None)
        # Then the normal (swallowed) path + classification, for comparison.
        from collections import Counter
        raw = provider._call("get_fixtures", date_start=d, date_stop=d)
        out["raw_fixtures"] = len(raw)
        out["event_types"] = dict(Counter((f.get("event_type_type") or "?") for f in raw))
        try:
            from apitennis import _classify_tier
            tiers = Counter()
            for f in raw:
                tiers[_classify_tier(f) or "EXCLUDED"] += 1
            out["classified"] = dict(tiers)
        except Exception as e:
            out["classify_error"] = str(e)
        out["sample"] = [{"tournament": f.get("tournament_name"),
                          "type": f.get("event_type_type"),
                          "date": f.get("event_date"),
                          "a": f.get("event_first_player"),
                          "b": f.get("event_second_player")} for f in raw[:10]]
    except Exception as e:
        out["error"] = str(e)
    return out


@app.get("/api/tennis/sofa-debug")
def tennis_sofa_debug(date: str | None = None):
    """SofaScore-aware diagnostic. Shows exactly what the SofaScore provider
    returns for a date and where the pipeline stands: is the provider active, is
    the raw fetch working, how many events, how they classify by tier, and how
    many rankings loaded. This is the tool for diagnosing an empty /api/matches
    on the sofascore provider."""
    out = {"provider_name": PROVIDER_NAME, "use_real": USE_REAL}
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    out["date"] = target.isoformat()
    try:
        if PROVIDER_NAME != "sofascore":
            out["note"] = ("TENNIS_PROVIDER is not 'sofascore' (it's '%s'). Set "
                           "TENNIS_PROVIDER=sofascore in Railway variables." % PROVIDER_NAME)
            return out
        # Raw fetch straight from SofaScore, trying each known schedule path.
        dk = target.strftime("%Y-%m-%d")
        # Also try adjacent dates: a future day whose card isn't published yet can
        # 404, which would look like a broken path when it's really just "no data".
        multi = {}
        for off in (-1, 0, 1):
            dd = (target + dt.timedelta(days=off)).strftime("%Y-%m-%d")
            ev, used = provider._fetch_schedule_raw(dd)
            multi[dd] = {"events": len(ev), "path_used": used,
                         "last_error": provider.last_error}
        out["multi_date"] = multi
        # Broad path discovery: try many candidate URL shapes at once and report
        # each HTTP status, so ONE request reveals the route that returns 200.
        try:
            out["path_discovery"] = provider.discover_schedule_path(dk)
        except Exception as e:
            out["path_discovery_error"] = str(e)
        # Use the provider's own discovery for the authoritative count.
        events, used = provider._fetch_schedule_raw(dk)
        out["schedule_path_used"] = used
        out["raw_event_count"] = len(events)
        out["last_error"] = getattr(provider, "last_error", None)
        # Tier classification breakdown.
        from collections import Counter
        from sofatennis import _classify_tier as _ct
        tiers = Counter()
        samples = []
        for ev in events:
            t = _ct(ev.get("tournament") or {}) or "EXCLUDED"
            tiers[t] += 1
            if len(samples) < 12:
                samples.append({
                    "tournament": (ev.get("tournament") or {}).get("name"),
                    "category": ((ev.get("tournament") or {}).get("category") or {}).get("name"),
                    "tier": t,
                    "a": (ev.get("homeTeam") or {}).get("name"),
                    "b": (ev.get("awayTeam") or {}).get("name"),
                    "status": (ev.get("status") or {}).get("type"),
                })
        out["by_tier"] = dict(tiers)
        out["samples"] = samples
        # What get_schedule actually yields after filtering.
        try:
            sched = provider.get_schedule(dt.datetime.combine(target, dt.time(12, 0)))
            out["scheduled_after_filter"] = len(sched)
        except Exception as e:
            out["schedule_error"] = "%s: %s" % (type(e).__name__, e)
        # Rankings health (drives prediction quality).
        try:
            # Probe each candidate ranking type so we can see which is tennis.
            rank_probe = {}
            for tid in (1, 2, 3, 4, 5, 6):
                d = provider._get(f"/rankings/type/{tid}")
                rows = (d or {}).get("rankings") or []
                first = None
                if rows:
                    t0 = rows[0].get("team") or rows[0].get("player") or {}
                    first = (t0.get("name") if isinstance(t0, dict) else None) or rows[0].get("name")
                rank_probe[tid] = {"rows": len(rows), "first": first}
            out["ranking_type_probe"] = rank_probe
            ranks = provider.get_rankings()
            out["rankings_loaded"] = len(ranks)
            out["rankings_sample"] = dict(list(ranks.items())[:5])
        except Exception as e:
            out["rankings_error"] = "%s: %s" % (type(e).__name__, e)
    except Exception as e:
        import traceback
        out["error"] = "%s: %s" % (type(e).__name__, e)
        out["trace"] = traceback.format_exc()[-800:]
    return out


def _run_ratings_build(start, chunk_days=1):
    """Wrapper: always clears the running flag, captures any fatal error."""
    try:
        _run_ratings_build_inner(start, chunk_days)
    except Exception as e:
        import traceback
        cur = _RATINGS_BUILD.get("report") or {}
        cur["fatal"] = f"{type(e).__name__}: {e}"
        cur["trace"] = traceback.format_exc()[-1200:]
        _RATINGS_BUILD["report"] = cur
    finally:
        _RATINGS_BUILD["running"] = False


def _run_ratings_build_inner(start, chunk_days=1):
    """Train the surface-Elo from the api-tennis feed (which Railway reaches) and
    export ratings.json to the volume, then hot-load it — moving the tennis model
    from ranking-only to full surface-Elo. Mirrors the surface-records build."""
    global engine
    import apitennis as _at
    from predictions import PredictionEngine, _name_key
    report = {"start": start, "chunk_days": chunk_days, "matches": 0,
              "players_so_far": 0, "calls": 0, "errors": [], "by_year": {}}
    _RATINGS_BUILD["report"] = report
    prov = _at.APITennisProvider()
    eng = PredictionEngine()                      # fresh, empty surface-Elo

    def _grab(d0, d1):
        return prov._call("get_fixtures", date_start=d0.isoformat(), date_stop=d1.isoformat())

    today = dt.date.today()
    if start < 2010:
        start = 2010
    span = max(1, min(31, chunk_days))
    cur = dt.date(start, 1, 1)
    empty = 0
    while cur <= today:
        cend = min(cur + dt.timedelta(days=span - 1), today)
        try:
            rows = _grab(cur, cend)
            report["calls"] += 1
        except Exception as ex:
            rows = []
            if "timeout" not in (type(ex).__name__ + str(ex)).lower():
                d = cur
                while d <= cend:
                    try:
                        rows += _grab(d, d) or []
                        report["calls"] += 1
                    except Exception:
                        pass
                    d += dt.timedelta(days=1)
        n = 0
        for fix in rows or []:
            if not fix.get("event_winner"):
                continue
            win = _at._winner(fix.get("event_winner"))
            if not win:
                continue
            pa = (fix.get("event_first_player") or "").strip()
            pb = (fix.get("event_second_player") or "").strip()
            if not pa or not pb or "/" in pa or "/" in pb:
                continue
            tier = _at._classify_tier(fix)
            if tier not in ("ATP", "WTA"):
                continue
            ds = (fix.get("event_date") or "").strip()
            try:
                when = dt.date.fromisoformat(ds)
            except Exception:
                when = cur
            surface = _at._infer_surface(fix.get("tournament_name") or "", tier, when)
            w = pa if win == "a" else pb
            l = pb if win == "a" else pa
            eng.model.update(w, l, surface)       # sequential Elo update (chronological)
            n += 1
        report["matches"] += n
        if n:
            report["by_year"][f"{cur:%Y}"] = report["by_year"].get(f"{cur:%Y}", 0) + n
            empty = 0
        else:
            empty += 1
        report["players_so_far"] = len(eng.model.overall)
        _RATINGS_BUILD["report"] = dict(report)
        if report["matches"] == 0 and empty >= 8:
            report["aborted"] = f"no matches from {start} — try a later &start="
            break
        cur = cend + dt.timedelta(days=1)

    # index best rating per name-key (mirrors train_from_sackmann)
    for name, rating in eng.model.overall.items():
        k = _name_key(name)
        if k and rating > eng._by_key.get(k, 0):
            eng._by_key[k] = rating
    report["players"] = len(eng.model.overall)
    if len(eng.model.overall) >= 100:
        path = "/data/ratings.json"
        try:
            eng.export_ratings(path)
            report["saved_to"] = path
        except Exception as e:
            report["save_error"] = str(e)
        try:
            if engine is not None:
                n2 = engine.load_ratings(path)
                if "_MODEL_STATUS" in globals():
                    _MODEL_STATUS["ratings_loaded"] = n2
                    _MODEL_STATUS["mode"] = "surface-elo"
                report["live_loaded"] = n2
        except Exception as e:
            report["load_error"] = str(e)
        report["status"] = "DONE, ratings.json saved + loaded; tennis model is now surface-Elo"
    else:
        report["status"] = f"too few players ({len(eng.model.overall)}), not saved"
    _RATINGS_BUILD["report"] = report


@app.get("/api/ratings/build-from-feed")
def ratings_build_from_feed(confirm: str = "", start: int = 2024, chunk: int = 1, force: str = ""):
    """Train the tennis surface-Elo from the api-tennis feed and write ratings.json
    to the volume (then hot-load it). Moves the model off ranking-only. Background;
    poll /api/ratings/build-status. &force=yes clears a stuck run."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to run",
                             "effect": "train surface-Elo from feed -> /data/ratings.json -> live"})
    if _RATINGS_BUILD["running"] and force != "yes":
        return JSONResponse({"status": "already running",
                             "tip": "add &force=yes if stuck", "poll": "/api/ratings/build-status"})
    _RATINGS_BUILD["running"] = True
    _RATINGS_BUILD["report"] = None
    import threading
    threading.Thread(target=_run_ratings_build, args=(start, chunk), daemon=True).start()
    return JSONResponse({"status": "ratings build started", "poll": "/api/ratings/build-status"})


@app.get("/api/ratings/build-status")
def ratings_build_status():
    return JSONResponse({"running": _RATINGS_BUILD["running"], "report": _RATINGS_BUILD["report"]},
                        headers={"Cache-Control": "no-store"})


_ELO_BUILD = {"running": False, "report": None}


def _run_elo_build(sport, start, end, seasons):
    try:
        import espn_elo
        s = dt.date.fromisoformat(start) if start else None
        e = dt.date.fromisoformat(end) if end else None
        rep = espn_elo.build(sport, s, e, seasons=seasons,
                             progress=lambda r: _ELO_BUILD.__setitem__("report", r))
        try:
            espn_elo.reload(sport)
        except Exception:
            pass
        _ELO_BUILD["report"] = rep
    except Exception as ex:
        import traceback
        _ELO_BUILD["report"] = {"fatal": f"{type(ex).__name__}: {ex}",
                                "trace": traceback.format_exc()[-1000:]}
    finally:
        _ELO_BUILD["running"] = False


_ELO_BT = {"running": False, "report": None}


def _run_elo_backtest(sport, seasons):
    """Walk-forward test of rebuilt Elo variants against every graded ATS game
    this season (joined by ESPN event id), next to the live (frozen) model."""
    import espn_elo, ats
    from models import ATSResult
    try:
        with SessionLocal() as db:
            rows = [(r.ref, r.open_spread, r.actual_margin, r.model_margin)
                    for r in db.query(ATSResult).filter(ATSResult.sport == sport).all()]
        store = {}
        variants = [("k20_r25", 20.0, 0.25), ("k20_r50", 20.0, 0.50),
                    ("k30_r25", 30.0, 0.25), ("k30_r50", 30.0, 0.50)]

        def score(getm):
            cov = no = 0
            ae = ae_mkt = 0.0
            n = 0
            xs, ys = [], []
            for ref, op, act, live in rows:
                m = getm(ref, live)
                if m is None or op is None or act is None:
                    continue
                n += 1
                ae += abs(act - m)
                ae_mkt += abs(act + op)
                xs.append(m + op)
                ys.append(act + op)
                side = ats.pick_side(m, op)
                res, _ = ats.grade(op, act, side)
                if res == "cover":
                    cov += 1
                elif res == "no":
                    no += 1
            slope = None
            if len(xs) > 2:
                mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
                sxx = sum((x - mx) ** 2 for x in xs)
                if sxx:
                    slope = round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx, 3)
            return {"n": n, "record": f"{cov}-{no}",
                    "cover_pct": round(100 * cov / (cov + no), 1) if (cov + no) else None,
                    "units": round(cov * 0.909 - no, 2),
                    "mae": round(ae / n, 2) if n else None,
                    "mae_market": round(ae_mkt / n, 2) if n else None,
                    "skill_slope": slope}

        out = {"sport": sport, "graded_rows": len(rows),
               "live_model": score(lambda ref, live: live)}
        for name, k, rg in variants:
            _ELO_BT["report"] = dict(out, status=f"running {name}")
            preds = espn_elo.walkforward(sport, seasons=seasons, k=k, regress=rg, store=store)
            out[name] = score(lambda ref, live, p=preds: p.get(str(ref)))
            out[name]["predicted_games"] = len(preds)
        out["status"] = "done"
        _ELO_BT["report"] = out
    except Exception as ex:
        import traceback
        _ELO_BT["report"] = {"fatal": f"{type(ex).__name__}: {ex}",
                             "trace": traceback.format_exc()[-1200:]}
    finally:
        _ELO_BT["running"] = False


@app.get("/api/elo/backtest")
def elo_backtest(sport: str = "nba", confirm: str = "", seasons: int = 2):
    """Start (confirm=yes) or read the walk-forward Elo backtest for a sport."""
    sport = (sport or "nba").lower()
    if confirm == "yes" and not _ELO_BT["running"]:
        _ELO_BT["running"] = True
        _ELO_BT["report"] = {"status": "starting"}
        import threading
        threading.Thread(target=_run_elo_backtest, args=(sport, max(1, seasons)),
                         daemon=True).start()
    return JSONResponse({"running": _ELO_BT["running"], "report": _ELO_BT["report"]},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/elo/build")
def elo_build(sport: str = "", confirm: str = "", start: str = "", end: str = "",
              seasons: int = 2, force: str = ""):
    """Build MOV-weighted team Elo from ESPN results (nba/nfl/ncaaf/ncaab) with
    multi-season carryover, writing /data/{sport}_elo.json and hot-loading it.
    &seasons=N controls how many past seasons to fold in (default 2). Background;
    poll /api/elo/build-status."""
    sport = (sport or "").lower()
    if confirm != "yes" or not sport:
        return JSONResponse({"note": "append ?sport=nba&confirm=yes (optional &seasons=2 &start=&end=)",
                             "sports": ["nba", "wnba", "nfl", "ncaaf", "ncaab", "wncaab"]})
    if _ELO_BUILD["running"] and force != "yes":
        return JSONResponse({"status": "already running", "poll": "/api/elo/build-status",
                             "tip": "add &force=yes if stuck"})
    _ELO_BUILD["running"] = True
    _ELO_BUILD["report"] = None
    import threading
    threading.Thread(target=_run_elo_build, args=(sport, start or None, end or None, max(1, seasons)),
                     daemon=True).start()
    return JSONResponse({"status": f"{sport} elo build started ({seasons} season(s), MOV)",
                         "poll": "/api/elo/build-status"})


@app.get("/api/elo/build-status")
def elo_build_status():
    return JSONResponse({"running": _ELO_BUILD["running"], "report": _ELO_BUILD["report"]},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/refresh/ncaaf")
def refresh_ncaaf(confirm: str = "", year: int = 0):
    """Build NCAAF SP+ ratings from CFBD (your CFBD_API_KEY) -> /data, hot-reload.
    SP+ preseason ratings are published over the summer, so this is useful now."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes (optional &year=2026)"})
    path = "/data/ncaaf_sp.json"
    try:
        import refresh_cfbd_sp as _r
        _r.OUT = path
        data = _r.build(year or None)
    except SystemExit as e:
        return JSONResponse({"error": str(e), "tip": "set CFBD_API_KEY on Railway"}, status_code=400)
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]},
                            status_code=500)
    n = 0
    try:
        import ncaaf_provider
        ncaaf_provider._PATH = path
        n = ncaaf_provider.reload()
    except Exception as e:
        return JSONResponse({"status": "built but reload failed", "error": str(e),
                             "teams": len(data.get("teams", {})), "path": path})
    return JSONResponse({"status": "done", "teams": len(data.get("teams", {})),
                         "loaded": n, "path": path, "season": data.get("season")})


@app.get("/api/refresh/ncaab")
def refresh_ncaab(confirm: str = "", season: int = 0):
    """Build NCAAB adjusted ratings from CBBD (your CBBD_API_KEY) -> /data, hot-reload.
    Note: college-hoops ratings may be sparse until the season tips off (Nov)."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes (optional &season=2026)"})
    path = "/data/ncaab_ratings.json"
    try:
        import refresh_cbbd_ratings as _r
        _r.OUT = path
        data = _r.build(season or None)
    except SystemExit as e:
        return JSONResponse({"error": str(e), "tip": "set CBBD_API_KEY on Railway"}, status_code=400)
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]},
                            status_code=500)
    n = 0
    try:
        import ncaab_provider
        ncaab_provider._PATH = path
        n = ncaab_provider.reload()
    except Exception as e:
        return JSONResponse({"status": "built but reload failed", "error": str(e),
                             "teams": len(data.get("teams", {})), "path": path})
    return JSONResponse({"status": "done", "teams": len(data.get("teams", {})),
                         "loaded": n, "path": path, "season": data.get("season")})


def _extract_ppg(athlete_row, ppg_idx):
    """Pull points-per-game from an ESPN byathlete row using the offensive
    avgPoints column index resolved from the page schema. Defensive: returns
    None if the shape isn't what we expect."""
    try:
        for cat in (athlete_row.get("categories") or []):
            if (cat.get("name") or "").lower().startswith("off"):
                totals = cat.get("totals") or cat.get("values") or []
                if ppg_idx is not None and ppg_idx < len(totals):
                    return float(totals[ppg_idx])
        # fallback: a flat stats list
        st = athlete_row.get("stats") or []
        if ppg_idx is not None and ppg_idx < len(st):
            return float(st[ppg_idx])
    except Exception:
        return None
    return None


@app.get("/api/injuries/usage/build")
def injuries_usage_build(sport: str = "nba", confirm: str = "", season: int = 0):
    """Best-effort: weight injured players by real scoring so a star out costs
    more than a bench player. Pulls ESPN per-athlete season scoring, writes
    /data/{sport}_usage.json. Off-season the feed is sparse -> reports few
    players and the model keeps using position value. In-season this makes NBA
    injuries individual rather than positional."""
    sport = (sport or "").lower()
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes (sport=nba)", "supported": ["nba"]})
    league = {"nba": ("basketball", "nba")}.get(sport)
    if not league:
        return JSONResponse({"error": f"usage build only supports nba right now"}, status_code=400)
    import espn_provider as ep, injuries, json as _json
    _t0 = dt.date.today()
    # ESPN labels an NBA season by the year it ENDS (2026-27 = 2027); the old
    # default read LAST season's scoring all fall.
    yr = season or (_t0.year + 1 if _t0.month >= 10 else _t0.year)
    url = (f"https://site.web.api.espn.com/apis/common/v3/sports/"
           f"{league[0]}/{league[1]}/statistics/byathlete")
    usage = {}
    gpm, team_of, team_gp = {}, {}, {}
    got = 0
    try:
        for page in range(1, 8):
            data = ep._get(url, {"region": "us", "lang": "en", "season": yr, "seasontype": 2,
                                 "limit": 50, "page": page, "sort": "offensive.avgPoints:desc"})
            # resolve the avgPoints column index from the page schema once
            ppg_idx = None
            for cat in (data.get("categories") or []):
                if (cat.get("name") or "").lower().startswith("off"):
                    names = cat.get("names") or cat.get("labels") or []
                    for i, nm in enumerate(names):
                        if str(nm).lower() in ("avgpoints", "pts", "ppg", "points"):
                            ppg_idx = i
                            break
            aths = data.get("athletes") or []
            if not aths:
                break
            gp_idx = 0
            for cat in (data.get("categories") or []):
                if (cat.get("name") or "").lower() == "general":
                    for i, nm in enumerate(cat.get("names") or []):
                        if str(nm).lower() in ("gamesplayed", "gp"):
                            gp_idx = i
                            break
            for row in aths:
                ath = row.get("athlete") or {}
                name = ath.get("displayName")
                ppg = _extract_ppg(row, ppg_idx)
                if name and ppg is not None and ppg >= 0:
                    k = injuries._norm(name)
                    usage[k] = round(max(0.3, min(1.8, ppg / 14.0)), 3)
                    got += 1
                    # games played + team, so an injury's age can be bootstrapped
                    # from games already missed (the rating has seen those).
                    try:
                        tm = (ath.get("teamShortName")
                              or ((ath.get("teams") or [{}])[0].get("abbreviation")))
                        gp = None
                        for cat in (row.get("categories") or []):
                            if (cat.get("name") or "").lower() == "general":
                                v = cat.get("values") or []
                                gp = v[gp_idx] if gp_idx < len(v) else None
                        if tm and gp is not None:
                            gpm[k] = float(gp)
                            team_of[k] = str(tm).upper()
                            team_gp[team_of[k]] = max(team_gp.get(team_of[k], 0.0), float(gp))
                    except Exception:
                        pass
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-700:]},
                            status_code=500)
    if got < 20:
        return JSONResponse({"status": "too few players parsed (likely off-season or schema change)",
                             "parsed": got, "season": yr,
                             "note": "model keeps using position value until this populates in-season"})
    path = f"/data/{sport}_usage.json"
    try:
        with open(path, "w") as f:
            _json.dump({"sport": sport, "season": yr, "usage": usage,
                        "gp": gpm, "team_of": team_of, "team_gp": team_gp}, f)
    except Exception as e:
        return JSONResponse({"error": f"write failed: {e}"}, status_code=500)
    n = injuries.load_usage(sport)
    injuries.reload(sport)
    return JSONResponse({"status": "done", "players": got, "loaded": n, "path": path, "season": yr,
                         "with_games": len(gpm), "teams": len(team_gp)})


@app.get("/api/rest/diag")
def rest_diag(sport: str = "nba", date: str = ""):
    """Show computed rest days per team for a date (scanned from ESPN)."""
    sport = (sport or "").lower()
    try:
        import schedule
        if not schedule.enabled(sport):
            return JSONResponse({"sport": sport, "enabled": False,
                                 "supported": [s for s in schedule._CFG]})
        target = dt.date.fromisoformat(date) if date else dt.date.today()
        tbl = schedule.rest_table(sport, target)
        return JSONResponse({"sport": sport, "date": target.isoformat(),
                             "teams_found": len(tbl),
                             "rest_days": dict(sorted(tbl.items(), key=lambda x: x[1]))},
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-700:]},
                            status_code=500)


@app.get("/api/push/key")
def push_key():
    import push
    if not push.enabled():
        return JSONResponse({"enabled": False}, status_code=404)
    try:
        return JSONResponse({"enabled": True, "key": push.public_key()})
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request):
    """Store a browser's push subscription (endpoint + keys only)."""
    from models import PushSub
    try:
        body = await request.json()
        sub = body.get("subscription") or body
        ep, keys = str(sub.get("endpoint") or ""), sub.get("keys") or {}
        if not ep.startswith("https://") or len(ep) > 800 or not keys.get("p256dh") or not keys.get("auth"):
            return JSONResponse({"ok": False, "error": "bad subscription"}, status_code=400)
        import push
        with SessionLocal() as db:
            row = db.query(PushSub).filter_by(endpoint=ep).first()
            if row is None:
                row = PushSub(endpoint=ep, created_at=dt.datetime.utcnow(), fails=0)
                db.add(row)
            row.p256dh, row.auth = str(keys["p256dh"])[:200], str(keys["auth"])[:100]
            if isinstance(body.get("prefs"), dict):
                row.prefs = json.dumps(push.clean_prefs(body["prefs"]))
            uid = paywall.request_user_id(request)
            if uid:
                row.user_id = uid          # Pro members get the full play in each alert
            db.commit()
            pr = push.prefs_of(row)
        return JSONResponse({"ok": True, "prefs": pr})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}"}, status_code=400)


@app.post("/api/push/prefs")
async def push_prefs(request: Request):
    """Read (no prefs in the body) or change one subscription's alert choices:
    {"endpoint", "prefs": {"plays": bool, "results": bool}}."""
    from models import PushSub
    import push
    try:
        body = await request.json()
        ep = str(body.get("endpoint") or "")
        with SessionLocal() as db:
            row = db.query(PushSub).filter_by(endpoint=ep).first()
            if row is None:
                return JSONResponse({"ok": False, "error": "not subscribed"}, status_code=404)
            if isinstance(body.get("prefs"), dict):
                row.prefs = json.dumps(push.clean_prefs(body["prefs"]))
            uid = paywall.request_user_id(request)
            if uid and getattr(row, "user_id", None) != uid:
                row.user_id = uid          # link the device to the signed-in account (Pro alerts)
            db.commit()
            return JSONResponse({"ok": True, "prefs": push.prefs_of(row)})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}"}, status_code=400)


def _push_results_check():
    """Once every posted play on a slate (today or yesterday, Central) is graded,
    send the slate's results to subscribers who chose results alerts."""
    try:
        import push
        from models import PostedPlay
        from espn_provider import to_ct
        today = to_ct(dt.datetime.utcnow()).date()
        with SessionLocal() as db:
            for day in (today - dt.timedelta(days=1), today):
                d0 = dt.datetime.combine(day, dt.time.min)
                pps = (db.query(PostedPlay).filter(PostedPlay.play_date >= d0,
                                                   PostedPlay.play_date < d0 + dt.timedelta(days=1))
                       .order_by(PostedPlay.posted_at).all())
                pps = [x for x in pps if x.kind != "draw"]
                if not pps:
                    continue
                rows = []
                for pp in pps:
                    res = _posted_result(db, pp)
                    if res is None:
                        rows = None
                        break
                    rows.append({"pick": pp.pick, "sport": pp.sport, "result": res, "units": _play_units(pp, res)})
                if rows:
                    push.results_digest(SessionLocal, day, rows)
    except Exception as e:
        print(f"[push] results check failed: {e}")


@app.post("/api/push/unsubscribe")
async def push_unsubscribe(request: Request):
    from models import PushSub
    try:
        body = await request.json()
        ep = str(body.get("endpoint") or "")
        with SessionLocal() as db:
            db.query(PushSub).filter_by(endpoint=ep).delete()
            db.commit()
        return JSONResponse({"ok": True})
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)


@app.post("/api/push/test")
async def push_test(request: Request):
    """Send a test alert to the caller's own subscription only."""
    from models import PushSub
    import push
    try:
        body = await request.json()
        ep = str(body.get("endpoint") or "")
        with SessionLocal() as db:
            row = db.query(PushSub).filter_by(endpoint=ep).first()
            if row is None:
                return JSONResponse({"ok": False, "error": "not subscribed"}, status_code=404)
            pr = push.prefs_of(row)
            what = " and ".join(x for x, on in (("when new plays post", pr["plays"]),
                                                ("when the night's results are in", pr["results"])) if on)
            r = push.send_one(row, {"title": "Line Logic alerts are on",
                                    "body": f"You'll hear from us {what or 'when new plays post'}. Never overnight.",
                                    "url": "/#plays", "tag": "ll-test"})
        return JSONResponse({"ok": r == "ok", "result": r})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}"}, status_code=400)


@app.get("/api/push/stats")
def push_stats():
    from models import PushSub
    import push
    with SessionLocal() as db:
        n = db.query(PushSub).count()
    try:
        import pywebpush  # noqa: F401
        lib = True
    except Exception:
        lib = False
    return JSONResponse({"enabled": push.enabled(), "subscribers": n, "quiet_now": push.quiet_now(),
                         "queued": len(push._load_queue()), "pywebpush": lib})


@app.get("/api/admin/free-relock")
def free_relock(date: str = "", confirm: str = ""):
    """Rebuild a day's locked Free Picks under the current rules, only if none of
    the locked games has started (a set locked by older code — e.g. no-market
    chalk — is replaced before anything is graded). Preview by default."""
    from models import LockedPickSet, PickLog
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    d0 = dt.datetime.combine(target, dt.time.min)
    with SessionLocal() as db:
        row = db.query(LockedPickSet).filter_by(view="free", pick_date=d0).first()
        if row is None:
            return JSONResponse({"note": "no locked set for that day"})
        old = json.loads(row.payload)
        started = [p for p in old if _pick_result_status(p["sport"], str(p["id"])) is not None
                   or str(p.get("status") or "").lower() in ("live", "finished")]
        info = {"date": target.isoformat(), "locked": [f"{p['sport']} {p.get('pick')} ({p.get('market_odds')})" for p in old],
                "started": len(started)}
        if started:
            return JSONResponse(dict(info, refused="a locked pick has already started or settled"))
        if confirm != "yes":
            return JSONResponse(dict(info, preview=True, note="append &confirm=yes to rebuild"))
        with open(f"/data/free_relock_{target.isoformat()}.json", "w") as f:
            f.write(row.payload)
        db.delete(row)
        db.query(PickLog).filter(PickLog.view == "free", PickLog.shown_date == d0).delete()
        db.commit()
    out = free_picks(target.isoformat())
    picks = out.get("picks") if isinstance(out, dict) else None
    return JSONResponse(dict(info, rebuilt=[f"{p['sport']} {p.get('pick')} ({p.get('market_odds')}, edge {p.get('edge_pct')})"
                                            for p in (picks or [])]))


@app.get("/api/admin/revalidate-plays")
def revalidate_plays(date: str = "", confirm: str = ""):
    """One-off: today's pending MONEYLINE posted plays for sports priced on the
    market blend (NHL, UFC) were posted on the unblended probability. Drop any
    that is not a value play under the current rules, before its game starts.
    Preview by default; ?confirm=yes applies with a backup (undo through
    /api/admin/relock-spreads?undo=<file>)."""
    import json as _j
    from models import PostedPlay
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    day = dt.datetime.combine(target, dt.time.min)
    try:
        from zoneinfo import ZoneInfo
        now_ct = dt.datetime.now(ZoneInfo("America/Chicago")).replace(tzinfo=None)
    except Exception:
        now_ct = dt.datetime.utcnow() - dt.timedelta(hours=6)

    def started(ev):
        try:
            t = dt.datetime.strptime(str(ev).replace(" CT", "").strip(), "%I:%M %p").time()
            return now_ct >= dt.datetime.combine(target, t) - dt.timedelta(minutes=5)
        except Exception:
            return True                      # unknown start: leave it alone
    plays = {}
    for q in _gather_plays(target):
        q = dict(q)
        if q.get("kind") == "spread" or q.get("sport") not in ML_MARKET_BLEND:
            continue
        try:
            _enrich_odds(q)
        except Exception:
            continue
        plays[(q["sport"], str(q["id"]))] = q
    plan, backup = [], {"posted": [], "ats": []}
    cols = ["id", "play_date", "sport", "ref", "kind", "side", "pick", "match", "event_time",
            "league", "price", "line", "prob", "edge_pct", "stake_u", "posted_at"]
    with SessionLocal() as db:
        for pp in db.query(PostedPlay).filter(PostedPlay.play_date == day,
                                              PostedPlay.kind == "moneyline").all():
            if pp.sport not in ML_MARKET_BLEND or _posted_result(db, pp) is not None:
                continue
            if started(pp.event_time):
                continue
            q = plays.get((pp.sport, str(pp.ref)))
            if q is None or _is_value_play(q):
                continue
            plan.append({"sport": pp.sport, "pick": pp.pick, "posted_edge": pp.edge_pct,
                         "edge_now": q.get("edge_pct"), "market_now": q.get("market_odds"),
                         "action": "drop"})
            if confirm == "yes":
                backup["posted"].append({c: (getattr(pp, c).isoformat() if isinstance(getattr(pp, c), dt.datetime)
                                             else getattr(pp, c)) for c in cols})
                db.delete(pp)
        if confirm == "yes" and plan:
            fn = f"revalidate_{dt.datetime.utcnow().strftime('%Y%m%dT%H%M%S')}.json"
            with open(f"/data/{fn}", "w") as f:
                _j.dump(backup, f)
            db.commit()
            return JSONResponse({"applied": len(plan), "plan": plan,
                                 "undo": f"/api/admin/relock-spreads?undo={fn}"})
    return JSONResponse({"preview": confirm != "yes", "changes": len(plan), "plan": plan})


@app.get("/api/admin/drop-suspect")
def drop_suspect(date: str = "", confirm: str = ""):
    """One-off: spread plays were screened for 'model too far off the line' on
    the market-ANCHORED margin, which hid 15-20 point disagreements. Drop any
    pending, not-started posted spread play whose RAW model margin is beyond the
    sport's limit at the number it was posted. Backup + undo as relock."""
    import json as _j
    from models import PostedPlay, ATSPlay
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    day = dt.datetime.combine(target, dt.time.min)
    plan, backup = [], {"posted": [], "ats": []}
    pcols = ["id", "play_date", "sport", "ref", "kind", "side", "pick", "match", "event_time",
             "league", "price", "line", "prob", "edge_pct", "stake_u", "posted_at"]
    acols = ["id", "sport", "ref", "side", "open_spread", "cover_prob", "edge_pct", "logged_at",
             "home_name", "away_name"]

    def row(r, cols):
        return {c: (getattr(r, c).isoformat() if isinstance(getattr(r, c), dt.datetime) else getattr(r, c))
                for c in cols}
    with SessionLocal() as db:
        pps = db.query(PostedPlay).filter(PostedPlay.play_date == day, PostedPlay.kind == "spread").all()
        for sp in sorted({p.sport for p in pps}):
            try:
                games = {str(g.get("id")): g for g in (team_games(sp, target.isoformat()) or [])}
            except Exception:
                continue
            for pp in [p for p in pps if p.sport == sp]:
                g = games.get(str(pp.ref))
                if not g or str(g.get("status") or "").lower() not in _PRE_STATES or pp.line is None:
                    continue
                raw = g.get("model_margin_raw") if g.get("model_margin_raw") is not None else g.get("exp_margin")
                if raw is None:
                    continue
                home_line = pp.line if pp.side == "home" else -pp.line
                gap = abs(float(raw) + float(home_line))
                if gap <= ATS_MAX_EDGE.get(sp, 9.0):
                    continue
                plan.append({"sport": sp, "pick": pp.pick, "raw_margin": raw, "gap": round(gap, 1)})
                if confirm == "yes":
                    backup["posted"].append(row(pp, pcols))
                    ap = db.query(ATSPlay).filter_by(sport=sp, ref=str(pp.ref)).first()
                    if ap is not None:
                        backup["ats"].append(row(ap, acols))
                        db.delete(ap)
                    db.delete(pp)
        if confirm == "yes" and plan:
            fn = f"drop_suspect_{dt.datetime.utcnow().strftime('%Y%m%dT%H%M%S')}.json"
            with open(f"/data/{fn}", "w") as f:
                _j.dump(backup, f)
            db.commit()
            return JSONResponse({"applied": len(plan), "plan": plan,
                                 "undo": f"/api/admin/relock-spreads?undo={fn}"})
    return JSONResponse({"preview": confirm != "yes", "changes": len(plan), "plan": plan})


def _pull_bad_plays(sport, target, reason):
    """Pull posted spread plays that the CURRENT numbers no longer support, before
    their games start. Used when the data behind a post turns out to be wrong, not
    for ordinary line moves. Each one stays in the ledger as a 'void' entry with
    the reason; a backup goes to /data (undo: /api/admin/relock-spreads?undo=).
    Leaves a play alone when its game has no current line to judge it against."""
    import ats
    import espn_provider as _epc
    import ledger
    from models import ATSPlay, PostedPlay
    _plays_cache.clear()
    try:
        _epc._cache.clear()
    except Exception:
        pass
    games = {str(g.get("id")): g for g in (team_games(sport, target.isoformat()) or [])}
    if not games:
        return {"ok": False, "why": "no games came back"}
    now = dt.datetime.utcnow()
    pcols = ["id", "play_date", "sport", "ref", "kind", "side", "pick", "match", "event_time",
             "league", "price", "line", "prob", "edge_pct", "stake_u", "posted_at"]
    acols = ["id", "sport", "ref", "side", "open_spread", "cover_prob", "edge_pct", "logged_at",
             "home_name", "away_name"]

    def row(r, cols):
        return {c: (getattr(r, c).isoformat() if isinstance(getattr(r, c), dt.datetime) else getattr(r, c))
                for c in cols}
    pulled, kept, skipped, backup = [], [], [], {"posted": [], "ats": []}
    with SessionLocal() as db:
        for pp in db.query(PostedPlay).filter(
                PostedPlay.sport == sport, PostedPlay.kind == "spread",
                PostedPlay.play_date == dt.datetime.combine(target, dt.time.min)).all():
            g = games.get(str(pp.ref))
            nw = ((g or {}).get("ats_pick") or {}).get("now")
            st = _parse_iso_utc((g or {}).get("start_ts"))
            if (not g or not nw or st is None or now >= st - dt.timedelta(minutes=10)
                    or str(g.get("status") or "").lower() not in _PRE_STATES):
                skipped.append(pp.pick)
                continue
            if (nw.get("side") == pp.side and not nw.get("suspect")
                    and (nw.get("edge_pct") or 0) >= ats.PLAY_MIN_EDGE):
                kept.append({"pick": pp.pick, "edge_now": nw.get("edge_pct")})
                bl, fair = _spread_buy_to(sport, pp.side, nw.get("line"),
                                          (g.get("ats_pick") or {}).get("model_margin"))
                pp.buy_line, pp.model_line = bl, fair    # guidance only, not the locked play
                continue
            backup["posted"].append(row(pp, pcols))
            ap = db.query(ATSPlay).filter_by(sport=sport, ref=str(pp.ref)).first()
            if ap is not None:
                backup["ats"].append(row(ap, acols))
                db.delete(ap)
            pulled.append({"id": pp.id, "pick": pp.pick, "side_now": nw.get("team"),
                           "edge_now": nw.get("edge_pct"), "margin_now": (g.get("ats_pick") or {}).get("model_margin")})
            db.delete(pp)
        fn = f"pulled_{sport}_{now.strftime('%Y%m%dT%H%M%S')}.json"
        with open(f"/data/{fn}", "w") as f:
            json.dump(backup, f)
        db.commit()
        ledger.reconcile(db, reasons={p["id"]: reason for p in pulled})
    _plays_cache.clear()
    return {"ok": True, "pulled": pulled, "kept": kept, "skipped": skipped, "backup": fn}


@app.get("/api/admin/relock-spreads")
def relock_spreads(date: str = "", confirm: str = "", undo: str = ""):
    """One-off repair: spread plays posted before Dec 5 ~12:15 UTC locked the
    OPENING line even when the market had already moved. For games that have
    not started, re-lock each posted spread play (Today's Plays + the official
    ATS play log) at the number on the board now, re-stamped with the current
    time; drop it if it is no longer a play at that number. Preview by default;
    ?confirm=yes applies (with a backup); ?undo=<backup file> restores."""
    import json as _j
    from models import PostedPlay, ATSPlay
    import ats
    if undo:
        try:
            with open(f"/data/{os.path.basename(undo)}") as f:
                bk = _j.load(f)
            with SessionLocal() as db:
                for r in bk.get("posted", []):
                    row = db.query(PostedPlay).filter_by(id=r["id"]).first()
                    if row is None:
                        row = PostedPlay(id=r["id"])
                        db.add(row)
                    for k, v in r.items():
                        if k in ("play_date", "posted_at") and v:
                            v = dt.datetime.fromisoformat(v)
                        setattr(row, k, v)
                for r in bk.get("ats", []):
                    row = db.query(ATSPlay).filter_by(id=r["id"]).first()
                    if row is None:
                        row = ATSPlay(id=r["id"])
                        db.add(row)
                    for k, v in r.items():
                        if k == "logged_at" and v:
                            v = dt.datetime.fromisoformat(v)
                        setattr(row, k, v)
                db.commit()
            return JSONResponse({"restored": True, "posted": len(bk.get("posted", [])),
                                 "ats": len(bk.get("ats", []))})
        except Exception as e:
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    day = dt.datetime.combine(target, dt.time.min)
    plan = []

    def _cols(row, names):
        out = {}
        for n in names:
            v = getattr(row, n)
            out[n] = v.isoformat() if isinstance(v, dt.datetime) else v
        return out
    pcols = ["id", "play_date", "sport", "ref", "kind", "side", "pick", "match", "event_time",
             "league", "price", "line", "prob", "edge_pct", "stake_u", "posted_at"]
    acols = ["id", "sport", "ref", "side", "open_spread", "cover_prob", "edge_pct", "logged_at",
             "home_name", "away_name"]
    backup = {"posted": [], "ats": []}
    now = dt.datetime.utcnow()
    try:
        with SessionLocal() as db:
            pps = db.query(PostedPlay).filter(PostedPlay.play_date == day,
                                              PostedPlay.kind == "spread").all()
            for sp in ATS_SPORTS:
                try:
                    games = team_games(sp, target.isoformat()) or []
                except Exception:
                    games = []
                pre = {str(g.get("id")): g for g in games
                       if str(g.get("status") or "").lower() in _PRE_STATES}
                if not pre:
                    continue
                aps = {a.ref: a for a in db.query(ATSPlay).filter(
                    ATSPlay.sport == sp, ATSPlay.ref.in_(list(pre))).all()}
                ppm = {p.ref: p for p in pps if p.sport == sp and p.ref in pre}
                for ref in sorted(set(aps) | set(ppm)):
                    g, ap, pp = pre[ref], aps.get(ref), ppm.get(ref)
                    nw = (g.get("ats_pick") or {}).get("now")
                    side = pp.side if pp is not None else ap.side
                    cur = (pp.line if pp is not None else
                           (ap.open_spread if ap.side == "home" else -ap.open_spread))
                    keep = bool(nw and nw.get("side") == side and not nw.get("suspect")
                                and (nw.get("edge_pct") or 0) >= ats.PLAY_MIN_EDGE)
                    if not nw or abs(float(nw["line"]) - float(cur)) < 0.05:
                        continue       # same number still on the board: the post stands
                    plan.append({"sport": sp, "ref": ref,
                                 "pick": pp.pick if pp is not None else f"{side} {cur:+g}",
                                 "posted_line": cur, "now_line": nw.get("line") if nw else None,
                                 "now_edge": nw.get("edge_pct") if nw else None,
                                 "posted_play": pp is not None,
                                 "action": "relock" if keep else "drop"})
                    if confirm != "yes":
                        continue
                    if pp is not None:
                        backup["posted"].append(_cols(pp, pcols))
                    if ap is not None:
                        backup["ats"].append(_cols(ap, acols))
                    if keep:
                        if pp is not None:
                            pp.line = float(nw["line"])
                            pp.prob = float(nw["cover_prob"])
                            pp.edge_pct = float(nw["edge_pct"])
                            pp.stake_u = _play_stake_units(pp.prob, -110.0)
                            pp.pick = f"{nw.get('team') or ''} {nw['line_str']}"[:160]
                            pp.posted_at = now
                        if ap is not None:
                            ap.open_spread = float(nw["line"] if nw["side"] == "home" else -nw["line"])
                            ap.cover_prob = float(nw["cover_prob"])
                            ap.edge_pct = float(nw["edge_pct"])
                            ap.logged_at = now
                    else:
                        if pp is not None:
                            db.delete(pp)
                        if ap is not None:
                            db.delete(ap)
            if confirm == "yes" and plan:
                fn = f"relock_spreads_{now.strftime('%Y%m%dT%H%M%S')}.json"
                with open(f"/data/{fn}", "w") as f:
                    _j.dump(backup, f)
                db.commit()
                return JSONResponse({"applied": len(plan), "plan": plan, "backup": fn,
                                     "undo": f"/api/admin/relock-spreads?undo={fn}"})
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}",
                             "trace": traceback.format_exc()[-800:]}, status_code=500)
    return JSONResponse({"preview": True, "changes": len(plan), "plan": plan,
                         "note": "append &confirm=yes to apply"})


@app.get("/api/injuries/qb/build")
def injuries_qb_build(sport: str = "nfl", confirm: str = ""):
    """Rebuild the starting-QB share map for football injury weights."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes", "supported": ["nfl", "ncaaf"]})
    try:
        import injuries
        n, yr = injuries.build_qb((sport or "nfl").lower())
        injuries.reload((sport or "nfl").lower())
        top = sorted((injuries._QB_SHARE.get(sport) or {}).items(), key=lambda kv: -kv[1])
        return JSONResponse({"sport": sport, "qbs": n, "season": yr,
                             "backups": [k for k, v in top if v < 0.5][:20]})
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


@app.get("/api/injuries/qb")
def injuries_qb():
    """Today's starting QB per NFL team and what the model charges for a new one."""
    try:
        import nfl_qb
        d = nfl_qb.load() or {}
        rows = sorted((d.get("teams") or {}).values(), key=lambda r: -(r.get("cost") or 0))
        age = round((time.time() - d["updated"]) / 60) if d.get("updated") else None
        return JSONResponse({"age_min": age, "teams": rows}, headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


@app.get("/api/injuries/diag")
def injuries_diag(sport: str = "nba"):
    """Show the per-team injury penalties (Elo pts) and the weighted players the
    model is docking for. Confirms the ESPN injuries feed is parsing."""
    sport = (sport or "").lower()
    try:
        import injuries
        if not injuries.enabled(sport):
            supported = [s for s in injuries._POS if injuries._inj_url(s)]
            return JSONResponse({"sport": sport, "enabled": False, "supported": supported})
        injuries.reload(sport)
        tbl = injuries._table(sport)
        by_id = tbl.get("by_id") or {}
        seen, teams = set(), []
        for src in (by_id, tbl.get("by_name") or {}):
            for v in src.values():
                key = v.get("team") or id(v)
                if key in seen:
                    continue
                seen.add(key)
                teams.append(v)
        teams.sort(key=lambda x: -x.get("penalty", 0))
        return JSONResponse({"sport": sport, "enabled": True, "teams_with_injuries": len(teams),
                             "teams": teams[:40]}, headers={"Cache-Control": "no-store"})
    except Exception as e:
        import traceback
        return JSONResponse({"sport": sport, "error": f"{type(e).__name__}: {e}",
                             "trace": traceback.format_exc()[-800:]}, status_code=500)


@app.get("/api/models/diag")
def models_diag():
    """One-shot health check of every sport's model: is it running on real ratings
    or a fallback? For each team sport we look for its ratings/stats file (the
    thing a refresh script builds from an external stats API) and report whether
    it's present, how fresh it is, and how many teams it covers. Mirrors what
    tennis model-diag does, across all sports."""
    import time as _t

    def _probe(fname, envk):
        cands = []
        if envk and os.environ.get(envk):
            cands.append(os.environ[envk])
        cands += [fname, f"/data/{fname}", f"/app/{fname}",
                  os.path.join(os.path.dirname(os.path.abspath(__file__)), fname)]
        for p in cands:
            try:
                if os.path.exists(p):
                    age_h = round((_t.time() - os.path.getmtime(p)) / 3600.0, 1)
                    teams = None
                    try:
                        with open(p) as f:
                            d = json.load(f)
                        if isinstance(d, dict) and isinstance(d.get("teams"), (dict, list)):
                            teams = len(d["teams"])           # nba/nfl/ncaa*/nhl stats files
                        elif isinstance(d, dict) and isinstance(d.get("ratings"), dict):
                            teams = len(d["ratings"])         # espn_elo files
                        elif isinstance(d, (dict, list)):
                            teams = len(d)
                    except Exception:
                        pass
                    status = "full" if age_h <= 24 * 10 else "STALE (refresh)"
                    return {"file": p, "teams": teams, "age_hours": age_h, "status": status}
            except Exception:
                continue
        return {"file": None, "status": "FALLBACK (no ratings file, records-only)"}

    out = {}
    out["tennis"] = dict(globals().get("_MODEL_STATUS",
                         {"ratings_loaded": 0, "mode": "ranking-only"}))
    for sport, (fname, envk) in {
        "nba": ("nba_stats.json", "NBA_STATS_PATH"),
        "nfl": ("nfl_stats.json", "NFL_STATS_PATH"),
        "nhl": ("nhl_stats.json", "NHL_STATS_PATH"),
        "ncaab": ("ncaab_ratings.json", "NCAAB_RATINGS_PATH"),
        "ncaaf": ("ncaaf_sp.json", "NCAAF_SP_PATH"),
        "ncaa_baseball": ("ncaa_stats.json", None),
    }.items():
        out[sport] = _probe(fname, envk)
    # Sports with no stats file may still have an ESPN-results Elo we built.
    for sport in ("nba", "nfl", "ncaaf", "ncaab"):
        if out.get(sport, {}).get("file") is None:
            ep = f"/data/{sport}_elo.json"
            try:
                if os.path.exists(ep):
                    with open(ep) as f:
                        ed = json.load(f)
                    n = len(ed.get("ratings", {}) or {})
                    age = round((_t.time() - os.path.getmtime(ep)) / 3600.0, 1)
                    out[sport] = {"file": ep, "teams": n, "age_hours": age,
                                  "status": "elo (ESPN results)" if n else "FALLBACK (empty elo)"}
            except Exception:
                pass
    try:
        import glob as _gl
        out["_elo_files"] = {os.path.basename(p): {"age_hours": round((_t.time() - os.path.getmtime(p)) / 3600.0, 1)}
                             for p in _gl.glob("/data/*_elo.json")}
        out["_nfl_epa_enabled"] = os.environ.get("NFL_EPA", "0") == "1"
    except Exception:
        pass
    try:
        import datagolf_api
        out["golf"] = {"status": "full (DataGolf live)" if datagolf_api.enabled()
                       else "FALLBACK (DataGolf not configured)"}
    except Exception as e:
        out["golf"] = {"status": f"unknown ({e})"}
    out["mlb"] = {"status": "live (MLB Stats API records/Elo, no static ratings file)"}
    out["soccer"] = {"status": "live (provider form/odds, no static ratings file)"}
    out["_legend"] = ("full = real ratings loaded; FALLBACK = running on records/win% "
                      "only (weaker, like tennis ranking-only was); STALE = file too old, re-run refresh")
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _tennis_set_complete(g1, g2):
    hi, lo = max(g1, g2), min(g1, g2)
    return (hi >= 6 and hi - lo >= 2) or hi == 7


@app.get("/api/tennis/winprob")
def tennis_winprob_ep(match_id: str):
    """Live in-match win probability from the current score. Uses a neutral
    serve model so the number reflects the MATCH STATE (who's ahead and how
    safe the lead is), updating as games and sets are won. Honest: it's a
    score-based read, not a player-strength forecast."""
    if not USE_REAL:
        return JSONResponse({"error": "tennis provider inactive"}, status_code=503)
    import tennis_winprob as twp
    from apitennis import _sets, _server
    fix = {}
    try:
        fix = provider.raw_fixture(match_id) or {}
    except Exception:
        fix = {}
    if not fix:
        try:
            provider._refresh_live()
            fix = getattr(provider, "_fixtures", {}).get(str(match_id)) or {}
        except Exception:
            pass
    if not fix:
        return JSONResponse({"error": "no live fixture for that match"}, status_code=404)
    a_list, b_list = _sets(fix.get("scores"))
    status = (fix.get("event_status") or "").strip()
    pa = fix.get("event_first_player") or "Player A"
    pb = fix.get("event_second_player") or "Player B"
    a_serving = (_server(fix.get("event_serve")) != "b")
    sa = sb = cur_ga = cur_gb = 0
    for i in range(len(a_list)):
        g1, g2 = a_list[i], b_list[i]
        if _tennis_set_complete(g1, g2):
            if g1 > g2:
                sa += 1
            else:
                sb += 1
        else:
            cur_ga, cur_gb = g1, g2
    best_of = 5 if max(sa, sb) >= 2 else 3
    P = 0.62  # neutral serve -> score-driven

    def wp(_sa, _sb, _ga, _gb, _srv):
        return twp.match_prob(_sa, _sb, _ga, _gb, _srv, best_of, P, P)

    cur = wp(sa, sb, cur_ga, cur_gb, a_serving)
    momentum = [{"label": "Start", "prob_a": round(wp(0, 0, 0, 0, True) * 100, 1)}]
    ra = rb = 0
    for i in range(len(a_list)):
        g1, g2 = a_list[i], b_list[i]
        if _tennis_set_complete(g1, g2):
            if g1 > g2:
                ra += 1
            else:
                rb += 1
            momentum.append({"label": "Set %d" % (i + 1),
                             "prob_a": round(wp(ra, rb, 0, 0, True) * 100, 1)})
    finished = status.lower() in ("finished", "ended")
    if not finished:
        momentum.append({"label": "Now", "prob_a": round(cur * 100, 1)})
    return {"match_id": str(match_id), "player_a": pa, "player_b": pb,
            "sets": [sa, sb], "current_games": [cur_ga, cur_gb],
            "server": "a" if a_serving else "b", "best_of": best_of,
            "status": status, "finished": finished,
            "prob_a": round(cur * 100, 1), "prob_b": round((1 - cur) * 100, 1),
            "momentum": momentum}


@app.get("/api/tennis/season-diag")
def tennis_season_diag(match_key: str = ""):
    """Trace why the pre-match season form is or isn't populating for a match:
    shows the H2H shape, whether recent results carry a match id, whether an old
    match still serves statistics, and the aggregated averages."""
    if not USE_REAL:
        return JSONResponse({"error": "tennis provider not active (mock mode)"})
    if not match_key:
        try:
            provider.get_schedule(dt.datetime.combine(dt.date.today(), dt.time()))
            provider._refresh_live()
        except Exception:
            pass
        fx = getattr(provider, "_fixtures", {}) or {}
        if not fx:
            return JSONResponse({"error": "no matches loaded right now; try again when matches are scheduled"})
        match_key = next(iter(fx.keys()))
    try:
        fix = provider.raw_fixture(match_key) or {}
        pa = str(fix.get("first_player_key") or "")
        pb = str(fix.get("second_player_key") or "")
        h2h = provider.get_h2h(pa, pb) or {}
        fpr = h2h.get("firstPlayerResults") or []
        spr = h2h.get("secondPlayerResults") or []
        sample = fpr[0] if fpr else {}
        ka = [str(r.get("event_key")) for r in fpr if isinstance(r, dict) and r.get("event_key")]
        kb = [str(r.get("event_key")) for r in spr if isinstance(r, dict) and r.get("event_key")]
        hist = None
        if ka:
            tf = provider.raw_fixture(ka[0]) or {}
            hist = {"match_key": ka[0], "top_level_keys": sorted(tf.keys()),
                    "has_statistics": bool(tf.get("statistics")),
                    "stat_count": len(tf.get("statistics") or [])}
        from apitennis import _infer_surface as _surf
        msurf = _surf(fix.get("tournament_name"), when=fix.get("event_date"))
        sa = provider.player_serve_averages(pa, ka, surface=msurf)
        sb = provider.player_serve_averages(pb, kb, surface=msurf)
        return JSONResponse({
            "players": {"a": pa, "b": pb,
                        "names": [fix.get("event_first_player"), fix.get("event_second_player")]},
            "h2h_top_keys": sorted(h2h.keys()),
            "firstPlayerResults_count": len(fpr),
            "secondPlayerResults_count": len(spr),
            "sample_result_keys": sorted(sample.keys()) if isinstance(sample, dict) else None,
            "match_keys_found_a": len(ka), "match_keys_found_b": len(kb),
            "historical_fixture_test": hist,
            "season_avg_a": sa, "season_avg_b": sb,
        }, headers={"Cache-Control": "no-store"})
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1000:]},
                            status_code=500)


@app.get("/api/tennis/match-detail")
def tennis_match_detail(match_key: str = ""):
    """Serve/return detail sheet for one match. While the match is live (or
    finished) this returns the in-match stats that take over the sheet."""
    if not USE_REAL:
        return JSONResponse({"error": "tennis provider not active (mock mode)"})
    if not match_key:
        return JSONResponse({"error": "pass ?match_key=<id>"})
    try:
        return JSONResponse(provider.match_statistics(match_key),
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]},
                            status_code=500)


@app.get("/api/tennis/stats-probe")
def tennis_stats_probe(match_key: str = "", date: str = ""):
    """Confirm what a tennis fixture actually carries (statistics / point-by-point)
    so the serve-return detail sheet is built against real data. Best run during
    or just after a live match. Call with no match_key first to list loaded IDs."""
    if not USE_REAL:
        return JSONResponse({"error": "tennis provider not active (mock mode)"})
    try:
        d = dt.date.fromisoformat(date) if date else dt.date.today()
        try:
            provider.get_schedule(dt.datetime.combine(d, dt.time()))
            provider._refresh_live()
        except Exception:
            pass
        if not match_key:
            fx = getattr(provider, "_fixtures", {}) or {}
            # prefer an in-play match so the probe actually shows live stats
            live_ids = [k for k, v in fx.items()
                        if str((v or {}).get("event_live") or "") == "1"]
            if live_ids:
                probe = provider.raw_fixture_probe(live_ids[0])
                probe["auto_picked_live_match"] = live_ids[0]
                return JSONResponse(probe, headers={"Cache-Control": "no-store"})
            return JSONResponse({"hint": "no live match right now — run this while a match is in play, "
                                         "or pass ?match_key=<id>",
                                 "loaded_match_ids": list(fx.keys())[:60]},
                                headers={"Cache-Control": "no-store"})
        return JSONResponse(provider.raw_fixture_probe(match_key),
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        import traceback
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]},
                            status_code=500)


@app.get("/api/tennis/model-diag")
def tennis_model_diag():
    """Reports whether the tennis model is running its full surface-Elo (a
    ratings.json was loaded) or the weak ranking-only fallback. Ranking-only is
    what makes it over-pick underdogs the market correctly fades."""
    st = dict(globals().get("_MODEL_STATUS",
                            {"ratings_loaded": 0, "ranking_fallback": 0, "mode": "ranking-only"}))
    st["explanation"] = ("surface-elo = full strength; ranking-only = predicting from "
                         "ATP/WTA rank position only (no form/surface/matchups), which "
                         "disagrees with the market and over-picks underdogs")
    st["ratings_file"] = os.environ.get("RATINGS_FILE", "ratings.json")
    for p in ("/data/ratings.json", "ratings.json", "/app/ratings.json"):
        if os.path.exists(p):
            st["ratings_file_on_disk"] = p
            break
    return JSONResponse(st, headers={"Cache-Control": "no-store"})


@app.get("/api/tennis/odds-diag")
def tennis_odds_diag(date: str | None = None):
    """Read-only: is api-tennis returning Home/Away odds per match, and are
    tennis picks snapshotting a line? get_odds is per-match (keyed by event id),
    so we sample a few of today's tour matches and fetch each one's odds."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    out = {"date": target.isoformat()}
    try:
        if not hasattr(provider, "get_odds"):
            return {"error": "not using the live API-Tennis provider", **out}
        _ensure_day(target)
        with SessionLocal() as db:
            rows = (db.query(Match)
                      .filter(Match.scheduled >= dt.datetime.combine(target, dt.time.min),
                              Match.scheduled <= dt.datetime.combine(target, dt.time.max))
                      .order_by(Match.scheduled).limit(8).all())
            matches = [(m.provider_match_id, m.player_a, m.player_b) for m in rows]
        out["sampled_matches"] = len(matches)
        sample = []
        priced = 0
        for pmid, a, b in matches:
            dec_a, dec_b = _tennis_odds_for(pmid, a, b)
            if dec_a and dec_b:
                priced += 1
            sample.append({"pmid": pmid, "a": a, "b": b,
                           "dec_a": dec_a, "dec_b": dec_b,
                           "amer_a": _dec_to_amer(dec_a) if dec_a else None,
                           "amer_b": _dec_to_amer(dec_b) if dec_b else None})
        out["matches_priced"] = priced
        out["sample"] = sample
        # raw get_odds for the first match, so we can see exactly what comes back
        if matches:
            pmid0 = matches[0][0]
            try:
                raw = provider._call("get_odds", match_key=str(pmid0))
                out["raw_first"] = {"pmid": pmid0,
                                    "type": type(raw).__name__,
                                    "keys": list(raw.keys())[:5] if isinstance(raw, dict) else None,
                                    "snippet": str(raw)[:400]}
            except Exception as e:
                out["raw_first_error"] = str(e)
        out["req_count_today"] = getattr(provider, "_req_count", None)
        out["last_error"] = getattr(provider, "last_error", None)
        try:
            from models import OddsSnapshot, PickResult
            with SessionLocal() as db:
                out["tennis_snapshots"] = db.query(OddsSnapshot).filter_by(sport="tennis").count()
                settled = db.query(PickResult).filter_by(sport="tennis").all()
                out["tennis_settled"] = len(settled)
                out["tennis_settled_with_odds"] = sum(1 for r in settled if r.taken_odds is not None)
        except Exception as e:
            out["store_error"] = str(e)
    except Exception as e:
        out["error"] = str(e)
    return out


_TEAM_EVENT_KEYS = ("davis cup", "billie jean king", "bjk cup", "united cup",
                    "laver cup", "atp cup", "fed cup", "world team", "teams")


def _is_tennis_team_event(m):
    """True for national-team competitions (Davis Cup, BJK Cup, United/Laver Cup).
    These are country-vs-country with no player-level odds; the classifier now
    excludes them from new slates, but this also hides any already-loaded rows so
    they stop showing as phantom 'awaiting market' cards immediately."""
    name = (getattr(m, "tournament", "") or "").lower()
    return any(k in name for k in _TEAM_EVENT_KEYS)


@app.get("/api/matches")
def list_matches(date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_day(target)
    with SessionLocal() as db:
        rows = (db.query(Match)
                  .filter(Match.scheduled >= dt.datetime.combine(target, dt.time.min),
                          Match.scheduled <= dt.datetime.combine(target, dt.time.max))
                  .order_by(Match.scheduled).all())
        rows = [m for m in rows if not _is_tennis_team_event(m)]
        # Pull the day's market lines in ONE cached call so each card can show the
        # market price + model edge like the other sports. Aligned by player name
        # so ml_home always = player_a's price (the model's prob_a side).
        odds_book = {}
        try:
            prov = globals().get("provider")
            if prov is not None and hasattr(prov, "get_odds"):
                odds_book = prov.get_odds(day=target) or {}
        except Exception:
            odds_book = {}

        def _ml_pair(m):
            od = odds_book.get(str(m.provider_match_id))
            if not od or not (od.get("a") and od.get("b")):
                return None
            from odds_api import _norm
            da, db2, f, s = od["a"], od["b"], od.get("first"), od.get("second")

            def _same(x, y):
                x, y = _norm(x or ""), _norm(y or "")
                return bool(x) and bool(y) and (x == y or x.split()[-1] == y.split()[-1])
            if _same(m.player_a, s) or _same(m.player_b, f):
                da, db2 = db2, da           # feed order is flipped vs player_a/b
            am_a, am_b = _dec_to_amer(da), _dec_to_amer(db2)
            if am_a is None or am_b is None:
                return None
            return {"ml_home": am_a, "ml_away": am_b}

        result = []
        for m in rows:
            ml = _ml_pair(m)
            tier = (m.tier or "").upper()
            row = _match_row(db, m)
            if ml:
                row["odds"] = ml
                # authoritative edge% = model prob(picked side) - market implied%.
                # Can be negative (model likes a favorite the market likes even more).
                try:
                    pr = (row.get("prediction") or {}).get("prob_a")
                    if pr is not None:
                        favA = pr >= 0.5
                        mkt = ml["ml_home"] if favA else ml["ml_away"]
                        if mkt is not None:
                            mimp = 100.0 / (mkt + 100) if mkt > 0 else abs(mkt) / (abs(mkt) + 100.0)
                            mp = pr if favA else (1 - pr)
                            row["edge_pct"] = round((mp - mimp) * 100, 1)
                except Exception:
                    pass
            # ITF/futures floods the board. We still show these tournaments, but
            # only when there's something useful to show — a model pick OR a price
            # — so we don't render empty "Awaiting market" shells with no
            # prediction at all. Tour/challenger, anything priced, and anything
            # live or finished always show.
            if (tier == "ITF" and m.status not in ("live", "finished")
                    and not ml and not row.get("prediction")):
                continue
            result.append(row)
        # log settled tennis picks for the accuracy tracker (best-effort)
        try:
            wrote = False
            for r in result:
                sc = r.get("score") or {}
                if r["status"] == "finished" and r.get("predicted_winner") and sc.get("winner") in ("a", "b"):
                    _record_result(db, "tennis", r["id"], r["predicted_winner"], sc["winner"])
                    wrote = True
            if wrote:
                db.commit()
        except Exception as e:
            db.rollback()
            print(f"[accuracy] tennis log skipped: {e}")
        return result


@app.get("/api/tournaments")
def list_tournaments(date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_day(target)
    with SessionLocal() as db:
        rows = (db.query(Match)
                  .filter(Match.scheduled >= dt.datetime.combine(target, dt.time.min),
                          Match.scheduled <= dt.datetime.combine(target, dt.time.max))
                  .all())
        groups = {}
        for m in rows:
            if _is_tennis_team_event(m):
                continue
            k = m.tournament_key or m.tournament
            g = groups.setdefault(k, {"key": k, "name": m.tournament, "tier": m.tier,
                                      "count": 0, "live": 0})
            g["count"] += 1
            if m.status == "live":
                g["live"] += 1
        vals = list(groups.values())
        # When the same tournament name exists for both tours (e.g. an ATP and a
        # WTA event share a name), prefix each with its tour to tell them apart.
        from collections import defaultdict
        tiers_by_name = defaultdict(set)
        for g in vals:
            tiers_by_name[g["name"]].add(g.get("tier"))
        for g in vals:
            if len(tiers_by_name[g["name"]]) > 1 and g.get("tier") in ("ATP", "WTA"):
                g["name"] = g["tier"] + " " + g["name"]
        # alphabetical by (display) name
        return sorted(vals, key=lambda g: (g["name"] or "").lower())


def _tennis_stats_from_array(fix):
    """Build the match-stats structure the detail sheet expects directly from the
    feed's clean `statistics` array (aces, serve %, break points, return points),
    which is far more reliable than reconstructing it from point-by-point."""
    arr = (fix or {}).get("statistics") or []
    if not arr:
        return None
    p1key = str(fix.get("first_player_key") or "")
    p2key = str(fix.get("second_player_key") or "")
    sides = {p1key: {}, p2key: {}}
    for s in arr:
        if not isinstance(s, dict) or s.get("stat_period") != "match":
            continue
        pk = str(s.get("player_key") or "")
        if pk in sides:
            sides[pk][s.get("stat_name")] = s

    def _pct(v):
        try:
            return round(float(str(v).replace("%", "").strip()))
        except (TypeError, ValueError):
            return None

    def _build(d):
        def g(name):
            return d.get(name) or {}
        sp, rp = g("Service Points Won"), g("Return Points Won")
        bps, bpc = g("Break Points Saved"), g("Break Points Converted")
        tp = g("Total Points Won")
        return {
            "service_points_won": sp.get("stat_won"), "service_points_total": sp.get("stat_total"),
            "service_points_pct": _pct(sp.get("stat_value")),
            "break_points_saved": bps.get("stat_won") or 0, "break_points_faced": bps.get("stat_total") or 0,
            "return_points_won": rp.get("stat_won"), "return_points_total": rp.get("stat_total"),
            "return_points_pct": _pct(rp.get("stat_value")),
            "break_points_won": bpc.get("stat_won") or 0, "break_points_chances": bpc.get("stat_total") or 0,
            "service_games_won": 0, "service_games_total": 0, "service_games_pct": None,
            "games_won": 0,
            "total_points_won": (tp.get("stat_won") if tp.get("stat_won") is not None else _pct(tp.get("stat_value"))),
            "aces": g("Aces").get("stat_value"),
            "double_faults": g("Double Faults").get("stat_value"),
            "first_serve_pct": _pct(g("1st serve percentage").get("stat_value")),
            "first_serve_won_pct": _pct(g("1st serve points won").get("stat_value")),
            "second_serve_won_pct": _pct(g("2nd serve points won").get("stat_value")),
        }
    a, b = _build(sides.get(p1key, {})), _build(sides.get(p2key, {}))
    if a.get("service_points_total") is None and b.get("service_points_total") is None:
        return None
    return {"has_data": True, "a": a, "b": b}


def _parse_h2h(raw, name_a, name_b):
    """Best-effort parse of get_H2H into (h2h_string, form_a, form_b, recent_a, recent_b)."""
    if not raw:
        return None, None, None, [], []
    h2h_list = raw.get("H2H") or raw.get("firstPlayer_VS_secondPlayer") or []
    a_wins = b_wins = 0
    for g in h2h_list:
        w = g.get("event_winner")
        fp = g.get("event_first_player", "")
        if w == "First Player":
            winner_name = fp
        elif w == "Second Player":
            winner_name = g.get("event_second_player", "")
        else:
            continue
        if name_a.split()[-1].lower() in (winner_name or "").lower():
            a_wins += 1
        elif name_b.split()[-1].lower() in (winner_name or "").lower():
            b_wins += 1
    h2h_str = None
    if a_wins or b_wins:
        if a_wins > b_wins:
            h2h_str = f"{name_a} leads {a_wins}-{b_wins}"
        elif b_wins > a_wins:
            h2h_str = f"{name_b} leads {b_wins}-{a_wins}"
        else:
            h2h_str = f"tied {a_wins}-{b_wins}"

    def form_of(results, who_last):
        if not results:
            return None, []
        wins = 0
        recent = []
        for g in results[:10]:
            w = g.get("event_winner")
            fp, sp = g.get("event_first_player", ""), g.get("event_second_player", "")
            won = (w == "First Player" and who_last in fp.lower()) or \
                  (w == "Second Player" and who_last in sp.lower())
            opp = sp if who_last in fp.lower() else fp
            recent.append(("W" if won else "L") + f" vs {opp.split()[-1] if opp else '?'}")
            if won:
                wins += 1
        n = min(10, len(results))
        return (f"Won {wins} of last {n}" if n else None), recent

    fa, ra = form_of(raw.get("firstPlayerResults"), name_a.split()[-1].lower())
    fb, rb = form_of(raw.get("secondPlayerResults"), name_b.split()[-1].lower())
    return h2h_str, fa, fb, ra, rb


@app.get("/api/match/{match_id}")
def match_detail(match_id: int):
    from analysis import MatchContext, generate_writeup
    from tennis_stats import compute_stats
    with SessionLocal() as db:
        m = db.get(Match, match_id)
        if not m:
            return {"error": "not found"}
        pred = db.query(Prediction).filter_by(match_id=m.id).one_or_none()
        live = db.query(LiveState).filter_by(match_id=m.id).one_or_none()
        prob_a = pred.prob_a if pred else 0.5
        confidence = getattr(pred, "confidence", "high") if pred else "low"

        h2h = fa = fb = None
        ra_list = rb_list = []
        stats = None

        raw_h2h = {}
        if USE_REAL and hasattr(provider, "raw_fixture"):
            try:
                raw_h2h = provider.get_h2h(m.player_a_key, m.player_b_key) or {}
                h2h, fa, fb, ra_list, rb_list = _parse_h2h(raw_h2h, m.player_a, m.player_b)
            except Exception as e:
                print(f"[detail] h2h failed: {e}")
            try:
                fix = provider.raw_fixture(m.provider_match_id)
                stats = _tennis_stats_from_array(fix) or compute_stats(fix.get("pointbypoint"))
                # pre-match (no live stats yet): show each player's SEASON serve/
                # return form, aggregated from their recent matches.
                if not (stats and stats.get("has_data")) and hasattr(provider, "player_serve_averages"):
                    # use the FIXTURE's player keys (what the stats are keyed by),
                    # and pull H2H with those same keys so recent matches line up.
                    p1k = str((fix or {}).get("first_player_key") or m.player_a_key or "")
                    p2k = str((fix or {}).get("second_player_key") or m.player_b_key or "")
                    h2hs = (provider.get_h2h(p1k, p2k) or raw_h2h or {}) if (p1k and p2k) else (raw_h2h or {})
                    ka = [str(r.get("event_key")) for r in (h2hs.get("firstPlayerResults") or []) if isinstance(r, dict) and r.get("event_key")]
                    kb = [str(r.get("event_key")) for r in (h2hs.get("secondPlayerResults") or []) if isinstance(r, dict) and r.get("event_key")]
                    sa = provider.player_serve_averages(p1k, ka, surface=getattr(m, "surface", None))
                    sb = provider.player_serve_averages(p2k, kb, surface=getattr(m, "surface", None))
                    if sa or sb:
                        stats = {"has_data": True, "season": True,
                                 "matches_a": (sa or {}).get("_matches"),
                                 "matches_b": (sb or {}).get("_matches"),
                                 "a": sa or {}, "b": sb or {}}
            except Exception as e:
                print(f"[detail] stats failed: {e}")

        # The ESPN feed has no head-to-head or recent results of its own, so the
        # match history (tennis_history / tennis_lab) fills them; without this
        # the H2H line and both form strips were blank on every match.
        if not h2h and not fa and not fb:
            try:
                import tennis_lab as _tl
                _tour = 1 if (m.tier or "").upper() == "WTA" else (0 if (m.tier or "").upper() == "ATP" else None)
                h2h, fa, fb, ra_list, rb_list = _tl.summary(m.player_a, m.player_b, _tour)
            except Exception as e:
                print(f"[detail] history h2h failed: {e}")

        # data-backed facts for the deeper writeup
        facts = {}
        if USE_REAL and engine is not None:
            try:
                facts = engine.analysis_facts(m.player_a, m.player_b, m.surface)
            except Exception as e:
                print(f"[detail] facts failed: {e}")

        form_form_a = form_form_b = None
        ctx = MatchContext(
            player_a=m.player_a, player_b=m.player_b, tier=m.tier, surface=m.surface,
            prob_a=prob_a, confidence=confidence, form_a=fa, form_b=fb,
            h2h=h2h, recent_a=ra_list, recent_b=rb_list,
            facts=facts, weather=m.weather, weather_effect=m.weather_effect,
        )
        # Same in-depth, AI-written rationale used under Best Bets, for EVERY match:
        # who the model favours and by how much (Elo edge), whether the surface
        # suits them, plus form/rest/H2H and conditions. Falls back to the
        # standard writeup if the Best Bets pipeline is unavailable.
        writeup = None
        try:
            import narrate
            prob = max(prob_a, 1 - prob_a)
            pick = m.player_a if prob_a >= 0.5 else m.player_b
            opp = m.player_b if prob_a >= 0.5 else m.player_a
            _tctx = {"opponent": opp, "round": m.round, "surface": m.surface,
                     "tournament": m.tournament, "weather": m.weather,
                     "weather_effect": m.weather_effect,
                     "rating_gap": facts.get("rating_gap"),
                     "edge_size": facts.get("edge_size"),
                     "surface_note": facts.get("surface_note")}
            _tctx["surface_record"] = _surface_record_str(pick, m.surface)
            _p = {"sport": "tennis", "prob": round(prob, 3),
                  "pick": f"{pick} to win", "confidence": confidence, "ctx": _tctx}
            writeup = narrate.prose(_long_reason(_p), kind="reason", sport="tennis",
                                    llm=LLM_COMPLETE, budget={"left": 1})
        except Exception as e:
            print(f"[detail] best-bets rationale failed: {e}")
        if not writeup:
            writeup = generate_writeup(ctx, LLM_COMPLETE)

        lines = None
        props = None
        try:
            from betting import tennis_lines, tennis_props
            bo = 5 if (m.best_of == 5) else 3
            lines = tennis_lines(prob_a, bo)
            props = tennis_props(prob_a, bo)
        except Exception as e:
            print(f"[detail] lines failed: {e}")

        tns_odds = None
        try:
            # Match-winner moneyline from api-tennis (included in the plan).
            dec_a, dec_b = _tennis_odds_for(m.provider_match_id, m.player_a, m.player_b)
            if dec_a and dec_b:
                tns_odds = {"ml_a": _dec_to_amer(dec_a), "ml_b": _dec_to_amer(dec_b)}
        except Exception as e:
            print(f"[detail] tennis odds failed: {e}")

        return {
            "id": m.id, "tier": m.tier, "tournament": m.tournament, "round": m.round,
            "surface": m.surface, "player_a": m.player_a, "player_b": m.player_b,
            "event_time": m.event_time, "status": m.status,
            "best_of": m.best_of, "odds": tns_odds,
            "prediction": {"prob_a": prob_a, "confidence": confidence},
            "analysis": writeup,
            "surface_records": {
                "current": m.surface,
                "a": _player_surface_card(m.player_a),
                "b": _player_surface_card(m.player_b),
            },
            "h2h": h2h, "form_a": fa, "form_b": fb,
            "recent_a": ra_list, "recent_b": rb_list,
            "weather": m.weather, "weather_effect": m.weather_effect,
            "lines": lines, "props": props,
            "score": None if not live else {
                "sets_a": _sets_list(live.sets_a), "sets_b": _sets_list(live.sets_b),
                "game_a": live.game_a, "game_b": live.game_b,
                "server": live.server, "status": live.status, "winner": live.winner,
            },
            "stats": stats,
        }


_recorded_refs = set()   # in-memory guard: skip results we've already logged this run


@app.get("/api/admin/regrade")
@app.post("/api/admin/regrade")
def admin_regrade(result: str, ref: str = "", player: str = "", opponent: str = "",
                  sport: str = "tennis", token: str = "", authorization: str | None = Header(None)):
    """Owner-only: correct a settled pick (e.g. a tennis retirement that wrongly
    voided). Pass ?player=<name> (easiest) or ?ref=<match id>. result = win | loss
    | void from the MODEL PICK's point of view (opponent retired = win). Clears any
    prior result and re-records with real odds so units/ROI update."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    ok = bool(admin_tok) and (token or "").strip().strip('"') == admin_tok
    if not ok:
        try:
            import accounts
            _adm = os.environ.get("ADMIN_USERNAME", "").strip().lower()
            with SessionLocal() as _db:
                _u = accounts._user_from_token(_db, accounts._bearer(authorization))
            ok = bool(_u and _adm and (getattr(_u, "username", "") or "").strip().lower() == _adm)
        except Exception:
            ok = False
    if not ok:
        return {"error": "forbidden"}
    result = (result or "").strip().lower()
    if result not in ("win", "loss", "void", "reset", "clear"):
        return {"error": "result must be win, loss, void, or reset"}
    from models import PickResult
    with SessionLocal() as db:
        m = None
        if str(ref).isdigit():
            m = db.query(Match).filter(Match.id == int(ref)).one_or_none()
        if m is None and player:
            pl = player.strip().lower()
            op = opponent.strip().lower()
            lo = dt.datetime.now() - dt.timedelta(days=28)
            cands = []
            for x in db.query(Match).filter(Match.scheduled >= lo).all():
                a = (getattr(x, "player_a", "") or "").lower()
                b = (getattr(x, "player_b", "") or "").lower()
                if pl in a or pl in b:
                    if op and not (op in a or op in b):
                        continue                    # opponent given but not in this match
                    cands.append(x)
            cands.sort(key=lambda x: x.scheduled, reverse=True)
            if cands:
                m = cands[0]
                ref = str(m.id)
        if m is None:
            return {"error": "no tennis match found, pass ?player=<name>&opponent=<name> or ?ref=<id>"}
        matchup = (getattr(m, "player_a", "") or "?") + " vs " + (getattr(m, "player_b", "") or "?")
        # RESET: remove any existing result (un-grade). Use for a wrongly graded or
        # not-yet-played match.
        if result in ("reset", "clear"):
            n = db.query(PickResult).filter(PickResult.sport == sport, PickResult.ref == str(ref)).delete()
            db.commit()
            _recorded_refs.discard((sport, str(ref)))
            return {"ok": True, "match_id": str(ref), "matchup": matchup, "graded": "reset", "removed": n}
        pw = (_match_row(db, m) or {}).get("predicted_winner")
        if not pw:
            prev = db.query(PickResult).filter(PickResult.sport == sport, PickResult.ref == str(ref)).first()
            pw = getattr(prev, "predicted", None) if prev else None
        if pw not in ("a", "b"):
            return {"error": "found match (" + matchup + ") but couldn't resolve the model's pick side",
                    "match_id": str(ref)}
        if result == "win":
            actual = pw
        elif result == "loss":
            actual = "b" if pw == "a" else "a"
        else:
            actual = "canceled"
        db.query(PickResult).filter(PickResult.sport == sport, PickResult.ref == str(ref)).delete()
        db.commit()
    _recorded_refs.discard((sport, str(ref)))
    with SessionLocal() as db:
        _record_result(db, sport, str(ref), pw, actual)
        db.commit()
    return {"ok": True, "sport": sport, "match_id": str(ref), "matchup": matchup,
            "picked_side": pw, "graded": result, "actual": actual}


def _norm_team(s):
    return "".join(c for c in (s or "").lower() if c.isalnum())


def _odds_rec_sides(home_name, o):
    """Map an odds_api record's prices to OUR home/away by team name (The Odds
    API's home/away designation can be the reverse of ESPN's)."""
    if _norm_team(home_name) == _norm_team(o.get("home_team", "")):
        return o.get("ml_home"), o.get("ml_away")
    return o.get("ml_away"), o.get("ml_home")


def _odds_rec_books(home_name, o):
    """Same orientation as _odds_rec_sides, for the best-price book per side."""
    if _norm_team(home_name) == _norm_team(o.get("home_team", "")):
        return o.get("ml_home_book"), o.get("ml_away_book")
    return o.get("ml_away_book"), o.get("ml_home_book")


def _odds_rec_spreads(home_name, o):
    """Oriented spread + best-spread-book per side: (sp_home, sp_away, book_home,
    book_away). Same home/away remap as _odds_rec_sides."""
    if _norm_team(home_name) == _norm_team(o.get("home_team", "")):
        return (o.get("spread_home"), o.get("spread_away"),
                o.get("spread_home_book"), o.get("spread_away_book"))
    return (o.get("spread_away"), o.get("spread_home"),
            o.get("spread_away_book"), o.get("spread_home_book"))


# Moneyline sports whose own model is weaker than the market: the shown win
# probability is blended toward the de-vigged price. NHL: linear, 60% market
# (Dec 2026 log-loss audit). UFC: the fighter model (ufc_model.py) is stacked
# on the price in log-odds space with weights fitted on 2012-26 market prices
# (ufc_model_coef.json) — the market keeps ~all its weight and the model adds a
# measured nudge. A bout the fighter model can't read is shown at the market.
ML_MARKET_BLEND = {"ufc": 1.0, "nhl": 0.6}
UFC_MIN_EDGE = 3.0      # UFC plays need 3+ pts: in the 2015-26 test the 2-3 pt band was ~break-even


def _blend_ml_market(sport, g):
    w = ML_MARKET_BLEND.get(sport)
    o = g.get("odds") or {}
    if not w or g.get("ml_blended") or o.get("ml_home") is None or o.get("ml_away") is None:
        return
    try:
        from clv import american_to_prob
        ih, ia = american_to_prob(o["ml_home"]), american_to_prob(o["ml_away"])
        if not ih or not ia:
            return
        mh = ih / (ih + ia)
        if sport == "ufc":
            pf = g.get("prob_home_fighter")
            g["prob_home_market"] = round(mh, 4)
            if pf is not None:
                import ufc_model
                g["prob_home_model"] = round(float(pf), 4)
                g["prob_home"] = round(ufc_model.blend(float(pf), mh), 4)
                g["ml_blended"] = "stack"
            else:
                g["prob_home_model"] = None
                g["prob_home"] = round(mh, 4)
                g["ml_blended"] = 1.0
            g["prob_away"] = round(1 - g["prob_home"], 4)
            top = max(g["prob_home"], g["prob_away"])
            g["confidence"] = "high" if top >= 0.66 else "medium" if top >= 0.56 else "low"
            return
        ph = float(g["prob_home"])
        g["prob_home_model"] = round(ph, 4)
        g["prob_home"] = round(w * mh + (1 - w) * ph, 4)
        if "prob_away" in g:
            g["prob_away"] = round(1 - g["prob_home"], 4)
        g["ml_blended"] = w
    except Exception:
        pass


# ---- home/away orientation ---------------------------------------------------
# Every stored game number (opening spread, model margin, ML prices, the pick
# side, the final margin) is HOME-relative. Feeds occasionally swap which team
# is home after we've stored them (neutral-site games: Duquesne-Robert Morris on
# Dec 9, 2026 was posted with RMU home and finished with DUQ home, and graded
# RMU +10 a win while RMU lost by 23). Each stored row now records which team
# was home; when the feed flips, every row for that game is re-oriented at once
# so the numbers always agree with the game as it's listed now.
_ORIENT_NOW = {}                 # (sport, ref) -> (home_key, away_key) as last seen
_ORIENT_LOCK = threading.Lock()
_ORIENT_FIXED = {"done": False, "notes": []}


def _tkey(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())[:80] or None


def _game_keys(g):
    try:
        return _tkey((g.get("home") or {}).get("name")), _tkey((g.get("away") or {}).get("name"))
    except Exception:
        return None, None


def _sw(side):
    return {"home": "away", "away": "home"}.get(side, side)


def _flip_game_rows(db, sport, ref):
    """Re-orient every stored row of one game to the other home/away listing.
    Results (cover/no/push, correct) don't change: only which side is called
    home. Posted plays aren't touched (they're locked and hashed); they're
    graded by team name instead (_pp_side)."""
    from models import OddsSnapshot, PregameLock, ATSPlay, ATSResult, PickResult
    neg = lambda x: (-x if x is not None else None)
    for r in db.query(OddsSnapshot).filter_by(sport=sport, ref=ref).all():
        r.side = _sw(r.side)
        r.open_spread, r.last_spread, r.open_margin = neg(r.open_spread), neg(r.last_spread), neg(r.open_margin)
        if r.open_prob_home is not None:
            r.open_prob_home = 1 - r.open_prob_home
        r.ml_home_open, r.ml_away_open = r.ml_away_open, r.ml_home_open
        r.ml_home_last, r.ml_away_last = r.ml_away_last, r.ml_home_last
        r.home_key, r.away_key = r.away_key, r.home_key
    for r in db.query(PregameLock).filter_by(sport=sport, ref=ref).all():
        r.side, r.exp_margin = _sw(r.side), neg(r.exp_margin)
        r.home_key, r.away_key = r.away_key, r.home_key
    for r in db.query(ATSPlay).filter_by(sport=sport, ref=ref).all():
        r.side, r.open_spread = _sw(r.side), neg(r.open_spread)
        r.home_name, r.away_name = r.away_name, r.home_name
    for r in db.query(ATSResult).filter_by(sport=sport, ref=ref).all():
        r.open_spread, r.model_margin, r.actual_margin = neg(r.open_spread), neg(r.model_margin), neg(r.actual_margin)
        r.pick_side = _sw(r.pick_side)
        if getattr(r, "close_spread", None) is not None:
            r.close_spread, r.close_side = neg(r.close_spread), _sw(r.close_side)
        r.home_name, r.away_name = r.away_name, r.home_name
    for r in db.query(PickResult).filter_by(sport=sport, ref=ref).all():
        r.predicted, r.actual = _sw(r.predicted), _sw(r.actual)


def _orient_repair_once():
    """One pass over games graded before rows carried their orientation: where a
    spread result's team names are the reverse of the posted play's or the
    logged spread play's, the final margin was stored in the other listing than
    the opener and model margin it was graded against. Put the margin back in
    the opener's listing and re-grade."""
    if _ORIENT_FIXED["done"]:
        return
    _ORIENT_FIXED["done"] = True
    try:
        import ats as _ats
        from models import PostedPlay, ATSPlay, ATSResult, PickResult, OddsSnapshot, PregameLock
        with SessionLocal() as db:
            era = {}                      # (sport, ref) -> (home_key, away_key) when the opener/play was logged
            for r in db.query(ATSPlay).all():
                hk, ak = _tkey(r.home_name), _tkey(r.away_name)
                if hk and ak:
                    era[(r.sport, str(r.ref))] = (hk, ak)
            for pp in db.query(PostedPlay).all():
                m = str(pp.match or "")
                if " @ " in m and (pp.sport, str(pp.ref)) not in era:
                    a, h = m.split(" @ ", 1)
                    if _tkey(h) and _tkey(a):
                        era[(pp.sport, str(pp.ref))] = (_tkey(h), _tkey(a))
            for (sp, ref), (hk, ak) in era.items():
                r = db.query(ATSResult).filter_by(sport=sp, ref=ref).first()
                if r is None or r.actual_margin is None:
                    continue
                if (_tkey(r.home_name), _tkey(r.away_name)) != (ak, hk):
                    continue
                old = r.result
                r.actual_margin = -r.actual_margin
                r.home_name, r.away_name = r.away_name, r.home_name
                res, cov = _ats.grade(r.open_spread, r.actual_margin, r.pick_side)
                if res:
                    r.result, r.covered = res, bool(cov)
                # the moneyline row was graded off the same flipped final
                pr = db.query(PickResult).filter_by(sport=sp, ref=ref).first()
                if pr is not None and pr.actual in ("home", "away"):
                    pr.actual = _sw(pr.actual)
                    pr.correct = (str(pr.predicted) == str(pr.actual))
                for row in (db.query(OddsSnapshot).filter_by(sport=sp, ref=ref).first(),
                            db.query(PregameLock).filter_by(sport=sp, ref=ref).first()):
                    if row is not None and not row.home_key:
                        row.home_key, row.away_key = hk, ak
                note = f"{sp}:{ref} {r.away_name} @ {r.home_name}: spread result {old} -> {r.result}"
                _ORIENT_FIXED["notes"].append(note)
                print(f"[orient] repaired {note}")
            db.commit()
    except Exception as e:
        print(f"[orient] repair failed: {e}")


def _orient_guard(sport, games):
    """Tag stored rows with today's home/away listing, and re-orient a game's
    rows the moment its feed swaps home and away. Never raises."""
    keys = {}
    for g in games or []:
        hk, ak = _game_keys(g)
        if hk and ak and hk != ak and g.get("id") is not None:
            keys[str(g["id"])] = (hk, ak)
            _ORIENT_NOW[(sport, str(g["id"]))] = (hk, ak)
    if not keys or sport == "tennis":
        return
    try:
        with _ORIENT_LOCK:
            _orient_repair_once()
            from models import OddsSnapshot, PregameLock
            with SessionLocal() as db:
                changed, flipped = False, set()
                refs = list(keys)
                for i in range(0, len(refs), 400):
                    chunk = refs[i:i + 400]
                    for model in (OddsSnapshot, PregameLock):
                        for row in db.query(model).filter(model.sport == sport, model.ref.in_(chunk)).all():
                            hk, ak = keys[str(row.ref)]
                            if not row.home_key:
                                row.home_key, row.away_key = hk, ak
                                changed = True
                            elif (row.home_key, row.away_key) == (ak, hk) and str(row.ref) not in flipped:
                                flipped.add(str(row.ref))
                                _flip_game_rows(db, sport, str(row.ref))
                                changed = True
                                print(f"[orient] {sport}:{row.ref} home/away swapped by the feed; stored rows re-oriented")
                if changed:
                    db.commit()
    except Exception as e:
        print(f"[orient] guard {sport} failed: {e}")


def _espn_odds_fill(g):
    """No line from the odds feeds: use the one ESPN prints (DraftKings for most
    games). SportsGameOdds is often rate-limited and the Odds API doesn't list
    most college basketball games, which left most of a college night on
    'Awaiting market' while ESPN had every D-I line."""
    if g.get("odds"):
        return
    e = g.get("espn_odds") or {}
    if e.get("spread_home") is None and e.get("ml_home") is None:
        return
    b = e.get("book") or "ESPN"
    g["odds"] = {"ml_home": e.get("ml_home"), "ml_away": e.get("ml_away"),
                 "ml_home_book": b if e.get("ml_home") is not None else None,
                 "ml_away_book": b if e.get("ml_away") is not None else None,
                 "spread_home": e.get("spread_home"), "spread_away": e.get("spread_away"),
                 "spread_home_book": b if e.get("spread_home") is not None else None,
                 "spread_away_book": b if e.get("spread_away") is not None else None,
                 "spread_home_price": e.get("spread_home_price"), "spread_away_price": e.get("spread_away_price"),
                 "total": e.get("total"), "books": [b], "source": "espn"}


def _attach_odds(sport, games):
    """Attach real market odds to each game and snapshot the pick's line.

    Load-balances two free odds sources: SportsGameOdds (SGO) covers the major
    team leagues + UFC on its own quota, so for those sports we DON'T spend a
    scarce Odds API call — we reserve the Odds API's limited monthly quota for
    the sports SGO can't do (tennis, golf, NCAA baseball, WNBA). Falls through to
    SGO below so the model-vs-market edge renders on either source."""
    _orient_guard(sport, games)          # before anything reads or writes home-relative rows
    book = {}
    sgo_covers = False
    try:
        import sgo_api
        sgo_covers = (sgo_api.available() and sport in getattr(sgo_api, "SGO_LEAGUE", {}))
    except Exception:
        sgo_covers = False
    try:
        import odds_api
        if odds_api.enabled() and not sgo_covers:
            book = odds_api.get_odds(sport) or {}
    except Exception as e:
        print(f"[odds] odds-api {sport} skipped: {e}")
    sgo = None
    try:
        import sgo_api
        if sgo_api.enabled():
            sgo = sgo_api
    except Exception:
        sgo = None
    for g in games:
        if g.get("odds"):
            continue                          # provider already attached (soccer)
        o = book.get(_norm_team(g["home"]["name"]) + "|" + _norm_team(g["away"]["name"])) if book else None
        if o:
            mlh, mla = _odds_rec_sides(g["home"]["name"], o)
            hb, ab = _odds_rec_books(g["home"]["name"], o)
            sph, spa, spbh, spba = _odds_rec_spreads(g["home"]["name"], o)
            g["odds"] = {"ml_home": mlh, "ml_away": mla,
                         "ml_home_book": hb, "ml_away_book": ab,
                         "spread_home": sph, "spread_away": spa,
                         "spread_home_book": spbh, "spread_away_book": spba,
                         "total": o.get("total"),
                         "books": o.get("books")}
        elif sgo is not None:
            try:                              # full read: ml + SPREAD + total, so
                                              # the market anchor has a line to pull to
                so = sgo.get_game_markets(sport, g["home"]["name"], g["away"]["name"])
            except Exception:
                so = None
            if so and (so.get("ml_home") is not None or so.get("ml_away") is not None
                       or so.get("spread_home") is not None):
                _sb = "SportsGameOdds"
                g["odds"] = {"ml_home": so.get("ml_home"), "ml_away": so.get("ml_away"),
                             "ml_draw": so.get("ml_draw"),
                             "ml_home_book": _sb if so.get("ml_home") is not None else None,
                             "ml_away_book": _sb if so.get("ml_away") is not None else None,
                             "spread_home": so.get("spread_home"), "spread_away": so.get("spread_away"),
                             "spread_home_book": _sb if so.get("spread_home") is not None else None,
                             "spread_away_book": _sb if so.get("spread_away") is not None else None,
                             "total": so.get("total"),
                             "books": [_sb]}
        _espn_odds_fill(g)
        if g.get("odds"):
            # Anchor the model margin to the market BEFORE snapshotting, so the
            # pick/side and its CLV reflect the number we actually show.
            try:
                import market_anchor
                market_anchor.anchor_game(sport, g)
            except Exception:
                pass
            _blend_ml_market(sport, g)
            # snapshot the side we pick (CLV) — PRE-GAME ONLY: in-play prices
            # must never become the "closing line" (or flip the pick side).
            side = "home" if g["prob_home"] >= 0.5 else "away"
            taken = g["odds"]["ml_home"] if side == "home" else g["odds"]["ml_away"]
            # The feed's status can still read "scheduled" for a few minutes
            # after the start, while books are already quoting live prices: the
            # scheduled start time is the hard cutoff for the closing number.
            _st = _parse_iso_utc(g.get("start_ts"))
            _clock_ok = _st is None or dt.datetime.utcnow() < _st
            if taken is not None and _clock_ok and str(g.get("status") or "").lower() in _PRE_STATES:
                try:
                    _o = g.get("odds") or {}
                    _snapshot_odds(sport, str(g["id"]), side, int(round(taken)),
                                   prob=(g["prob_home"] if side == "home" else g.get("prob_away", 1 - g["prob_home"])),
                                   spread=_o.get("spread_home"), margin=g.get("exp_margin"),
                                   prob_home=g.get("prob_home"), ml_home=_o.get("ml_home"), ml_away=_o.get("ml_away"))
                    _log_projection(sport, str(g["id"]), margin=g.get("exp_margin"), prob_home=g.get("prob_home"),
                                    spread=_o.get("spread_home"), total=_o.get("total"),
                                    ml_home=_o.get("ml_home"), ml_away=_o.get("ml_away"))
                except Exception:
                    pass
    _attach_ats_picks(sport, games)
    _lock_pregame(sport, games)
    return games


def _attach_odds_one(sport, g):
    _orient_guard(sport, [g])
    _attach_odds_one_inner(sport, g)
    # Same treatment as the board, whichever source priced the game: the
    # Odds-API path used to return before anchoring, so a game's detail page
    # showed the raw margin (HOU by 31.8) while its board card showed 28.1.
    if g.get("odds") and not g.get("anchored"):
        try:
            import market_anchor
            market_anchor.anchor_game(sport, g)
        except Exception:
            pass
    if g.get("odds"):
        _blend_ml_market(sport, g)
    _attach_ats_picks(sport, [g])
    _lock_pregame(sport, [g])
    return g


def _attach_odds_one_inner(sport, g):
    """Attach market odds to a single detail game so the live edge can render.
    Odds API first, then SportsGameOdds (free) fallback. Pure read (no CLV
    snapshot); no-op when nothing matches."""
    if g.get("odds"):
        return g
    o = None
    try:
        import odds_api
        if odds_api.enabled():
            book = odds_api.get_odds(sport) or {}
            o = book.get(_norm_team(g["home"]["name"]) + "|" + _norm_team(g["away"]["name"]))
    except Exception as e:
        print(f"[odds] detail attach {sport} skipped: {e}")
    if o:
        mlh, mla = _odds_rec_sides(g["home"]["name"], o)
        hb, ab = _odds_rec_books(g["home"]["name"], o)
        sph, spa, spbh, spba = _odds_rec_spreads(g["home"]["name"], o)
        g["odds"] = {"ml_home": mlh, "ml_away": mla,
                     "ml_home_book": hb, "ml_away_book": ab,
                     "spread_home": sph, "spread_away": spa,
                     "spread_home_book": spbh, "spread_away_book": spba,
                     "total": o.get("total"),
                     "books": o.get("books")}
        return g
    try:
        import sgo_api
        if sgo_api.enabled():
            so = sgo_api.get_game_markets(sport, g["home"]["name"], g["away"]["name"])
            if so and (so.get("ml_home") is not None or so.get("ml_away") is not None
                       or so.get("spread_home") is not None):
                _sb = "SportsGameOdds"
                g["odds"] = {"ml_home": so.get("ml_home"), "ml_away": so.get("ml_away"),
                             "ml_draw": so.get("ml_draw"),
                             "ml_home_book": _sb if so.get("ml_home") is not None else None,
                             "ml_away_book": _sb if so.get("ml_away") is not None else None,
                             "spread_home": so.get("spread_home"), "spread_away": so.get("spread_away"),
                             "spread_home_book": _sb if so.get("spread_home") is not None else None,
                             "spread_away_book": _sb if so.get("spread_away") is not None else None,
                             "total": so.get("total"),
                             "books": [_sb]}
    except Exception as e:
        print(f"[odds] detail sgo {sport} skipped: {e}")
    _espn_odds_fill(g)
    if g.get("odds"):
        try:
            import market_anchor
            market_anchor.anchor_game(sport, g)
        except Exception:
            pass
        _blend_ml_market(sport, g)
    return g


_PRE_STATES = ("scheduled", "pre", "upcoming", "not_started", "ns", "")


def _lock_pregame(sport, games):
    """Upsert each not-yet-started game's model pick into pregame_locks. A game
    that has started is never touched again, so grading always sees the last
    pre-game read. Best-effort; never raises."""
    if not games or sport == "tennis":
        return
    rows = []
    for g in games:
        try:
            if str(g.get("status") or "").lower() not in _PRE_STATES:
                continue
            ph = g.get("prob_home")
            if ph is None or g.get("id") is None:
                continue
            pd_ = g.get("prob_draw")
            pa = g.get("prob_away", 1 - ph)
            if pd_ is not None:
                probs = {"home": ph, "draw": pd_, "away": pa}
                side = max(probs, key=probs.get)
            else:
                side = "home" if ph >= pa else "away"
                probs = {"home": ph, "away": pa}
            rows.append((str(g["id"]), side, float(probs[side]),
                         g.get("exp_margin")))
        except Exception:
            continue
    if not rows:
        return
    try:
        from models import PregameLock
        now = dt.datetime.utcnow()
        with SessionLocal() as db:
            have = {r.ref: r for r in db.query(PregameLock).filter(
                PregameLock.sport == sport, PregameLock.ref.in_([r[0] for r in rows])).all()}
            for ref, side, prob, em in rows:
                lk = have.get(ref)
                if lk is None:
                    _ok = _ORIENT_NOW.get((sport, str(ref))) or (None, None)
                    db.add(PregameLock(sport=sport, ref=ref, side=side, prob=prob, home_key=_ok[0], away_key=_ok[1],
                                       exp_margin=(float(em) if em is not None else None),
                                       updated_at=now))
                else:
                    lk.side, lk.prob, lk.updated_at = side, prob, now
                    if em is not None:
                        lk.exp_margin = float(em)
            db.commit()
    except Exception as e:
        print(f"[lock] {sport} pregame lock failed: {e}")


def _pregame(db, sport, ref):
    try:
        from models import PregameLock
        return db.query(PregameLock).filter_by(sport=sport, ref=str(ref)).first()
    except Exception:
        return None


MODEL_VERSION = "4.5"
_PROJ_LAST = {}          # (sport, ref) -> (margin, spread, ts) of the last logged read


def _log_projection(sport, ref, margin=None, prob_home=None, spread=None, total=None,
                    ml_home=None, ml_away=None):
    """Append the model's read to projection_log when it changed enough (margin
    0.5+, a new spread or moneyline) or 3 hours passed. Never edits old rows."""
    from models import ProjectionLog
    k = (sport, str(ref))
    prev = _PROJ_LAST.get(k)
    now = time.time()
    if prev is not None:
        pm, ps, pml, pt = prev
        changed = ((margin is not None and pm is not None and abs(float(margin) - pm) >= 0.5)
                   or (spread is not None and spread != ps) or ((ml_home, ml_away) != pml))
        if not changed and now - pt < 3 * 3600:
            return
    _PROJ_LAST[k] = (None if margin is None else float(margin), spread, (ml_home, ml_away), now)
    try:
        with SessionLocal() as db:
            db.add(ProjectionLog(sport=sport, ref=str(ref), at=dt.datetime.utcnow(),
                                 margin=None if margin is None else round(float(margin), 2),
                                 prob_home=None if prob_home is None else round(float(prob_home), 4),
                                 spread_home=spread, total=total,
                                 ml_home=None if ml_home is None else int(round(float(ml_home))),
                                 ml_away=None if ml_away is None else int(round(float(ml_away))),
                                 model_version=MODEL_VERSION))
            db.commit()
    except Exception as e:
        print(f"[projlog] {sport} {ref} failed: {e}")


def _snapshot_odds(sport, ref, side, odds, prob=None, subcat=None, gate=None,
                   spread=None, margin=None, prob_home=None, ml_home=None, ml_away=None):
    """Record/refresh the market line for a pick (open = first seen, last = now).
    Also captures the model's probability and sub-league tag (tennis tour) for the
    picked side so every settled game carries them for edge/wager/tour tracking.

    `spread`: current HOME-RELATIVE spread; frozen as open_spread on first sighting
    (the opening line ATS grades against) and tracked as last_spread.

    `gate`: a skip-reason string means "do not OPEN a wager on this pick". An
    EXISTING snapshot is still refreshed, because a wager already taken must keep
    capturing its closing line or its CLV is lost. Blocking only the create is
    what makes the gate safe to toggle mid-day."""
    from models import OddsSnapshot
    now = dt.datetime.utcnow()
    try:
        with SessionLocal() as db:
            row = db.query(OddsSnapshot).filter_by(sport=sport, ref=ref).first()
            if row is None and gate:
                return                        # gated: never becomes a tracked wager
            _mh = None if ml_home is None else int(round(float(ml_home)))
            _ma = None if ml_away is None else int(round(float(ml_away)))
            # an American price is never inside (-100, +100): anything there is a
            # puck line or a decimal leaking in (an NHL close was stored as -1)
            _mh = _mh if (_mh is not None and abs(_mh) >= 100) else None
            _ma = _ma if (_ma is not None and abs(_ma) >= 100) else None
            if row is None:
                _ok = _ORIENT_NOW.get((sport, str(ref))) or (None, None)
                db.add(OddsSnapshot(sport=sport, ref=ref, side=side, home_key=_ok[0], away_key=_ok[1],
                                    open_odds=odds, last_odds=odds, prob=prob,
                                    subcat=subcat, first_seen=now, last_seen=now,
                                    open_spread=spread, last_spread=spread,
                                    open_margin=margin, open_prob_home=prob_home,
                                    ml_home_open=_mh, ml_away_open=_ma, ml_home_last=_mh, ml_away_last=_ma))
            else:
                if side is not None and row.side is not None and str(row.side) != str(side) and odds is not None:
                    # The model switched sides. open_odds belonged to the OTHER
                    # player, so pricing the new pick (and its CLV) at it was
                    # wrong; the new side is taken at its first price.
                    row.open_odds = odds
                    row.first_seen = now
                row.last_odds = odds
                row.last_seen = now
                row.side = side
                if _mh is not None:
                    row.ml_home_last = _mh
                    if row.ml_home_open is None:
                        row.ml_home_open = _mh
                if _ma is not None:
                    row.ml_away_last = _ma
                    if row.ml_away_open is None:
                        row.ml_away_open = _ma
                # open_margin / open_prob_home are set only at first sighting: a
                # snapshot older than these columns stays out of the strict test
                if prob is not None:
                    row.prob = prob
                if subcat is not None:
                    row.subcat = subcat
                if spread is not None:
                    row.last_spread = spread
                    if row.open_spread is None:
                        row.open_spread = spread
            db.commit()
    except Exception:
        pass


# ---- ATS-led recommendations (team sports) ---------------------------------
# Team sports are recommended and graded against the SPREAD; their moneyline
# record is kept but no longer the headline. UFC/MLB/tennis/soccer stay on the
# moneyline (no meaningful spread market). The ats_pick below is the exact play
# the ATS record grades: the model's side vs the OPENING spread.
ATS_SPORTS = ("nba", "nfl", "ncaab", "ncaaf", "wnba")   # NHL: puck line isn't a -110 market
_ATS_SIGMA = {"nba": 11.5, "wnba": 11.0, "ncaab": 12.0, "nfl": 13.0,
              "ncaaf": 16.0, "nhl": 1.9}
ATS_BREAKEVEN = 0.5238          # -110 juice
# Calibration from /api/ats/calibration (1,000+ graded games, Dec 2026): the raw
# normal-CDF cover probability is far too confident. Realised cover rates sit
# around 55-61% for 3-9 point disagreements, not the 61-73% the raw curve
# claims, so the displayed probability is shrunk toward 50% and capped.
ATS_CAL_K = 0.35
ATS_CAL_CAP = 0.60
# Per-sport shrink, from how much each model's disagreement with the opener has
# actually predicted the result (fit on graded games, pulled toward 0.35). The
# NBA uses its own gap curve (ATS_GAP_CURVE, below) instead of a shrink.
ATS_CAL_K_SPORT = {"nba": 0.15, "wnba": 0.15, "ncaab": 0.30, "ncaaf": 0.30,
                   "nfl": 0.45, "nhl": 0.45}
# Beyond these model-vs-opener gaps (points; goals for NHL) the model has been
# WRONG more than right: NBA games with 9+ points of disagreement covered 36%
# (-17.8u). A gap that big usually means news the model can't see (injuries,
# rest, lineup) or a bad line. Such games are flagged, never recommended.
ATS_MAX_EDGE = {"nba": 14.0, "wnba": 8.0, "nfl": 7.0, "ncaab": 9.0,
                "ncaaf": 14.0, "nhl": 2.0}
# NBA, rebuilt Dec 5 on three walk-forward seasons (2,959 games vs ESPN BET's
# opener, power ratings): gaps under 5 points covered ~50%, 5-7 51%, 7-9 54%,
# 9-12 69%, 12+ 78%. So the cover % is a ramp on the size of the gap (no edge
# below 5 points, ~60% by 11) and a play needs ~7.5+ points. The 9+ point gaps
# that went 20-36 live this fall came from the frozen June ratings file, and
# were the model on the market FAVORITE; 69 of 72 winning historical big gaps
# had the model on the underdog — so a big gap on the favorite is flagged.
ATS_GAP_CURVE = {"nba": (5.0, 6.0, 0.10)}     # (no-edge gap, ramp width, max lift)
# Model on the market FAVORITE with a big gap: flagged, never a play. College
# hoops (Dec 17, 2026, /api/ats/calibration): favorites with a 6-12 pt gap covered
# 21 of 49 (43%), while favorites with a 3-6 pt gap covered 53 of 91 (58%), the
# same rate as underdogs at 3-6 (102 of 179, 57%).
ATS_FAV_SUSPECT = {"ncaab": 6.0}
# One team missing far more than the other (the injury feed's fresh, not yet
# priced-in absence load, in rating points, home vs away): the read is shown but
# never a play. NBA, Dec 27 2026, every graded 2026-27 game with an opener,
# checked against who actually sat (box scores, bt_nba_box.py): when one side
# was missing about a key starter's production more than the other, the
# model's side covered 51 of 114 (44.7%) whichever team it backed; every other
# game 150-128 (54.0%). The injury feed's player values are rough, so a big
# absence gap is where the model's number is least trustworthy and the
# market's most informed. 75 points of fresh load is about one key starter.
ATS_INJ_SUSPECT = {"nba": 75.0}
# Model on the market FAVORITE: no measured edge, so the cover % is pulled to 50%
# (no play, no warning). NBA: 69 of 72 winning big gaps over three seasons were
# the model on the underdog. College hoops used to be damped the same way (Dec 6
# sample: favorites 36-34 at 3-9 pts), which made EVERY college play an underdog;
# with 1,000+ graded games the favorite side holds up below a 6 pt gap, so from
# Dec 17 college favorites are calibrated like underdogs (big gaps flagged above).
ATS_FAV_DAMP = {"nba": 0.0}


def _ats_fav_damp(sport, side, line_home, cp):
    d = ATS_FAV_DAMP.get(sport)
    if d is None or line_home is None or cp is None:
        return cp
    lh = float(line_home)
    fav = "home" if lh < 0 else ("away" if lh > 0 else None)
    if fav is None or side != fav:
        return cp
    return 0.5 + d * (cp - 0.5)


def _ats_cal(p_raw, sport=None):
    gc = ATS_GAP_CURVE.get(sport)
    if gc:
        from statistics import NormalDist
        pr = min(0.9999, max(0.0001, float(p_raw)))
        gap = _ATS_SIGMA.get(sport, 12.0) * NormalDist().inv_cdf(pr)
        lift = gc[2] * min(1.0, max(0.0, (abs(gap) - gc[0]) / gc[1]))
        return 0.5 + (lift if gap >= 0 else -lift)
    k = ATS_CAL_K_SPORT.get(sport, ATS_CAL_K)
    return min(ATS_CAL_CAP, max(1 - ATS_CAL_CAP, 0.5 + k * (p_raw - 0.5)))


def _ats_fav_suspect(sport, side, line_home, gap):
    """A big model-vs-line gap with the model on the market FAVORITE (NBA)."""
    lim = ATS_FAV_SUSPECT.get(sport)
    if lim is None or line_home is None or gap < lim:
        return False
    fav = "home" if float(line_home) < 0 else ("away" if float(line_home) > 0 else None)
    return fav is not None and side == fav
# Free/Best pick logs on or after this date are graded ATS for team sports;
# earlier logs keep their original straight-up grading (no retroactive rewrite).
ATS_PICKS_CUTOVER = dt.datetime(2026, 12, 5)


def _fmt_spread(x):
    if x is None:
        return ""
    x = round(float(x) * 2) / 2
    if x == 0:
        return "PK"
    return f"+{x:g}" if x > 0 else f"{x:g}"


def _ats_pick_for(sport, g, open_spread=None, graded=None):
    """Build the ATS play for one game. `graded` = (result, side, open) from
    ats_results when the game has already been graded. Never raises."""
    import math
    try:
        odds = g.get("odds") or {}
        cur = odds.get("spread_home")
        basis, opener = "open", None
        if graded:
            result, side, op = graded[:3]
            if len(graded) >= 5:
                basis, opener = graded[3], graded[4]
        else:
            result, side, op = None, None, None
        op = op if op is not None else (open_spread if open_spread is not None else cur)
        em = g.get("exp_margin")
        if op is None or em is None:
            return None
        _rawm = float(g.get("model_margin_raw") if g.get("model_margin_raw") is not None else em)
        import ats
        if side is None:
            side = ats.pick_side(float(em), float(op))
            if side is None:
                return None
        sig = _ATS_SIGMA.get(sport, 12.0)
        p_home = 0.5 * (1 + math.erf(((float(em) + float(op)) / sig) / math.sqrt(2)))
        cp_raw = p_home if side == "home" else 1 - p_home
        cp = _ats_fav_damp(sport, side, op, _ats_cal(cp_raw, sport))
        team = g.get("home") if side == "home" else g.get("away")
        team = team or {}
        line = float(op) if side == "home" else -float(op)
        out = {"side": side, "team": team.get("name"), "abbr": team.get("abbr"),
               "line": round(line, 1), "line_str": _fmt_spread(line),
               "cover_prob": round(cp, 3), "cover_prob_raw": round(cp_raw, 3),
               "edge_pct": round((cp - ATS_BREAKEVEN) * 100, 1),
               "edge_pts": round(abs(float(em) + float(op)), 1),
               # judged on the model's RAW margin: the market anchor shrinks a
               # 19-point disagreement to 8.5, but that size of gap is exactly
               # the "news the model can't see" case the flag exists for
               "suspect": (abs(_rawm + float(op)) > ATS_MAX_EDGE.get(sport, 9.0)
                           or _ats_fav_suspect(sport, side, op, abs(float(em) + float(op)))),
               "model_margin": round(float(em), 1),
               # cover % pulled to 50% because the model is on the market favorite
               # (no measured edge there in this sport): the board says so
               "fav_damped": bool(ATS_FAV_DAMP.get(sport) is not None and cp != _ats_cal(cp_raw, sport)),
               "result": result, "graded_at": (basis if result else None)}
        if result and basis == "close" and opener and opener[0] and opener[2] is not None:
            # the same game against the opener, for the card's tooltip
            _ol = float(opener[2]) if opener[1] == "home" else -float(opener[2])
            _ot = (g.get("home") if opener[1] == "home" else g.get("away")) or {}
            out["open_grade"] = {"result": opener[0], "line_str": _fmt_spread(_ol),
                                 "abbr": _ot.get("abbr"), "side": opener[1]}
        if cur is not None:
            cl = float(cur) if side == "home" else -float(cur)
            out["cur_line"] = round(cl, 1)
            out["cur_line_str"] = _fmt_spread(cl)
            ph2 = 0.5 * (1 + math.erf(((float(em) + float(cur)) / sig) / math.sqrt(2)))
            out["cur_cover_prob"] = round(_ats_fav_damp(sport, side, cur, _ats_cal(ph2 if side == "home" else 1 - ph2, sport)), 3)
            if not result:
                # The play you can actually bet right now: side and cover odds
                # against the CURRENT number. Posted plays lock this, not the
                # opener, so a play first posted after the line moved is graded
                # at the line that was really available.
                # A bettor can only take a half-point number: round the
                # consensus line (e.g. 3.8) to the one shown and graded (+4).
                curr = round(float(cur) * 2) / 2
                ns = ats.pick_side(float(em), curr) if not graded else None
                if ns:
                    ph2 = 0.5 * (1 + math.erf(((float(em) + curr) / sig) / math.sqrt(2)))
                    ncr = ph2 if ns == "home" else 1 - ph2
                    ncp = _ats_fav_damp(sport, ns, curr, _ats_cal(ncr, sport))
                    nt = (g.get("home") if ns == "home" else g.get("away")) or {}
                    nl = curr if ns == "home" else -curr
                    out["now"] = {"side": ns, "team": nt.get("name"), "abbr": nt.get("abbr"),
                                  "line": round(nl, 1), "line_str": _fmt_spread(nl),
                                  "fav_damped": bool(ATS_FAV_DAMP.get(sport) is not None and ncp != _ats_cal(ncr, sport)),
                                  "cover_prob": round(ncp, 3), "cover_prob_raw": round(ncr, 3),
                                  "edge_pct": round((ncp - ATS_BREAKEVEN) * 100, 1),
                                  "edge_pts": round(abs(float(em) + curr), 1),
                                  "suspect": (abs(_rawm + curr) > ATS_MAX_EDGE.get(sport, 9.0)
                                              or _ats_fav_suspect(sport, ns, curr, abs(float(em) + curr)))}
        if not result:
            try:
                import freshness as _fr
                _bl = _fr.blocks(sport)
            except Exception:
                _bl = None
            if _bl:
                out["suspect"] = True
                out["stale_what"] = ", ".join(_bl)
                if out.get("now"):
                    out["now"]["suspect"] = True
                    out["now"]["stale_what"] = out["stale_what"]
        if sport in ATS_INJ_SUSPECT and not result:
            _inj = g.get("injuries") or {}
            try:
                _ig = abs(float(_inj.get("away_pts") or 0) - float(_inj.get("home_pts") or 0))
            except (TypeError, ValueError):
                _ig = 0.0
            if _ig >= ATS_INJ_SUSPECT[sport]:
                _short = "away" if float(_inj.get("away_pts") or 0) > float(_inj.get("home_pts") or 0) else "home"
                _who = [x.get("name") for x in (_inj.get(_short) or [])[:3] if x.get("name")]
                _tm = (g.get(_short) or {}).get("abbr")
                out["suspect"] = True
                out["inj_flag"] = {"team": _tm, "players": _who}
                if out.get("now"):
                    out["now"]["suspect"] = True
                    out["now"]["inj_flag"] = out["inj_flag"]
        if sport == "ncaab" and not result and _ncaab_ratings_stale():
            # ratings too old to trust: shown, never a play (see NCAAB_RATINGS_MAX_AGE_H)
            out["suspect"] = True
            out["stale"] = round(_ncaab_ratings_age() or 0)
            if out.get("now"):
                out["now"]["suspect"] = True
                out["now"]["stale"] = out["stale"]
        return out
    except Exception:
        return None


def _attach_ats_picks(sport, games):
    """Attach g['ats_pick'] to every game of an ATS sport (one batched read of
    the frozen openers and any graded results). Best-effort; never raises."""
    if sport not in ATS_SPORTS or not games:
        return games
    opens, graded, closes = {}, {}, {}
    try:
        from models import OddsSnapshot, ATSResult
        refs = [str(g.get("id")) for g in games if g.get("id") is not None]
        with SessionLocal() as db:
            for i in range(0, len(refs), 400):
                chunk = refs[i:i + 400]
                for ref, osp, lsp in (db.query(OddsSnapshot.ref, OddsSnapshot.open_spread,
                                               OddsSnapshot.last_spread)
                                      .filter(OddsSnapshot.sport == sport,
                                              OddsSnapshot.ref.in_(chunk)).all()):
                    if osp is not None:
                        opens[str(ref)] = osp
                    if lsp is not None:
                        closes[str(ref)] = lsp
                for ref, res, side, osp, cres, cside, csp in (
                        db.query(ATSResult.ref, ATSResult.result, ATSResult.pick_side,
                                 ATSResult.open_spread, ATSResult.close_result,
                                 ATSResult.close_side, ATSResult.close_spread)
                        .filter(ATSResult.sport == sport, ATSResult.ref.in_(chunk)).all()):
                    # the card shows the pick at the number it last showed (the
                    # close); the opener grade rides along for the tooltip
                    graded[str(ref)] = ((cres, cside, csp, "close", (res, side, osp)) if cres
                                        else (res, side, osp))
    except Exception as e:
        print(f"[ats] attach lookup {sport} failed: {e}")
    for g in games:
        try:
            ref = str(g.get("id"))
            gr = graded.get(ref)
            if gr is None and str(g.get("status") or "") in ("live", "finished") and ref in closes:
                # under way: the pick is the one shown at kickoff, at the closing number
                gr = (None, None, closes[ref], "close", None)
            ap = _ats_pick_for(sport, g, opens.get(ref), gr)
            if ap:
                g["ats_pick"] = ap
        except Exception:
            pass
    _log_ats_plays(sport, games)
    _attach_posted_spreads(sport, games)
    return games


def _attach_posted_spreads(sport, games):
    """g['ats_pick']['posted']: the official spread play for this game (side and
    the number it was posted at, graded at that number), so the board shows the
    same play and result as Today's Plays and the official record."""
    try:
        import ats as _ats
        from models import ATSPlay, ATSResult
        refs = [str(g.get("id")) for g in games if g.get("ats_pick")]
        if not refs:
            return
        from models import PostedPlay
        with SessionLocal() as db:
            # The board's "Posted play" is the SAME play as Today's Plays and the
            # official record (posted_plays): same side, same number. The older
            # ATS log (ats_plays) is an internal opener-vs-model study and no
            # longer shows on the board as a posted play.
            plays = {}
            for pp in db.query(PostedPlay).filter(PostedPlay.sport == sport, PostedPlay.ref.in_(refs),
                                                  PostedPlay.kind == "spread").all():
                if pp.line is None or pp.side not in ("home", "away"):
                    continue
                plays[pp.ref] = type("P", (), {
                    "side": pp.side, "open_spread": (pp.line if pp.side == "home" else -pp.line),
                    "cover_prob": float(pp.prob or 0), "edge_pct": float(pp.edge_pct or 0),
                    "logged_at": pp.posted_at, "price": pp.price, "stake_u": pp.stake_u})()
            margins = {str(r): m for r, m in db.query(ATSResult.ref, ATSResult.actual_margin).filter(
                ATSResult.sport == sport, ATSResult.ref.in_(list(plays))).all()} if plays else {}
        for g in games:
            ref = str(g.get("id"))
            p = plays.get(ref)
            if p is None:
                continue
            line = p.open_spread if p.side == "home" else -p.open_spread
            team = (g.get("home") if p.side == "home" else g.get("away")) or {}
            am = margins.get(ref)
            sc = g.get("score") or {}
            if am is None and g.get("status") == "finished" and sc.get("home") is not None \
                    and sc.get("away") is not None:
                am = float(sc["home"]) - float(sc["away"])
            res = _ats.grade(p.open_spread, am, p.side)[0] if am is not None else None
            g["ats_pick"]["posted"] = {
                "side": p.side, "team": team.get("name"), "abbr": team.get("abbr"),
                "line": round(line, 1), "line_str": _fmt_spread(line),
                "cover_prob": round(p.cover_prob, 3), "edge_pct": round(p.edge_pct, 1),
                "price": p.price, "stake_u": p.stake_u,
                "posted_at": p.logged_at.isoformat() + "Z", "result": res}
    except Exception as e:
        print(f"[ats] posted attach {sport} failed: {e}")


def _log_ats_plays(sport, games, picks=None):
    """Lock in a recommended spread play the first time a not-yet-started game
    rates LEAN or better. Never changes a logged play. Best-effort."""
    import ats
    cands = []
    for g in games:
        ap = (picks or {}).get(str(g.get("id"))) if picks is not None else g.get("ats_pick")
        if not ap or ap.get("result") or ap.get("suspect"):
            continue
        if g.get("status") not in (None, "scheduled", "pre"):
            continue
        if ap.get("now"):
            ap = ap["now"]                 # lock the number available now
            if ap.get("suspect"):
                continue
        if (ap.get("edge_pct") or 0) < ats.PLAY_MIN_EDGE or ap.get("line") is None:
            continue
        op = ap["line"] if ap["side"] == "home" else -ap["line"]
        cands.append((str(g.get("id")), ap, op, (g.get("home") or {}).get("name"),
                      (g.get("away") or {}).get("name")))
    if not cands:
        return
    try:
        from models import ATSPlay
        with SessionLocal() as db:
            have = {r for (r,) in db.query(ATSPlay.ref).filter(
                ATSPlay.sport == sport, ATSPlay.ref.in_([c[0] for c in cands])).all()}
            now = dt.datetime.utcnow()
            for ref, ap, op, hn, an in cands:
                if ref in have:
                    continue
                db.add(ATSPlay(sport=sport, ref=ref, side=ap["side"], open_spread=float(op),
                               cover_prob=float(ap["cover_prob"]), edge_pct=float(ap["edge_pct"]),
                               logged_at=now, home_name=(hn or None), away_name=(an or None)))
            db.commit()
    except Exception as e:
        print(f"[ats] play log {sport} failed: {e}")


def _ats_for_unpriced(sport, games):
    """{ref: ats_pick} for raw provider games (the picks gatherer reads games
    without going through the board's odds attach). Uses the frozen opener and
    the last seen spread from the odds snapshot, anchored exactly like the board,
    so the pick matches what the board shows and what the ATS record grades."""
    out = {}
    if sport not in ATS_SPORTS or not games:
        return out
    need = [g for g in games if not g.get("ats_pick")]
    for g in games:
        if g.get("ats_pick"):
            out[str(g.get("id"))] = g["ats_pick"]
    if not need:
        return out
    snaps, graded = {}, {}
    try:
        from models import OddsSnapshot, ATSResult
        refs = [str(g.get("id")) for g in need]
        with SessionLocal() as db:
            for i in range(0, len(refs), 400):
                chunk = refs[i:i + 400]
                for ref, osp, lsp in (db.query(OddsSnapshot.ref, OddsSnapshot.open_spread,
                                               OddsSnapshot.last_spread)
                                      .filter(OddsSnapshot.sport == sport,
                                              OddsSnapshot.ref.in_(chunk)).all()):
                    snaps[str(ref)] = (osp, lsp)
                for ref, res, side, osp, cres, cside, csp in (
                        db.query(ATSResult.ref, ATSResult.result, ATSResult.pick_side,
                                 ATSResult.open_spread, ATSResult.close_result,
                                 ATSResult.close_side, ATSResult.close_spread)
                        .filter(ATSResult.sport == sport, ATSResult.ref.in_(chunk)).all()):
                    # the card shows the pick at the number it last showed (the
                    # close); the opener grade rides along for the tooltip
                    graded[str(ref)] = ((cres, cside, csp, "close", (res, side, osp)) if cres
                                        else (res, side, osp))
    except Exception as e:
        print(f"[ats] unpriced lookup {sport} failed: {e}")
        return out
    for g in need:
        ref = str(g.get("id"))
        osp, lsp = snaps.get(ref, (None, None))
        if osp is None and lsp is None and ref not in graded:
            continue
        c = dict(g)
        if not c.get("odds") and lsp is not None:
            c["odds"] = {"spread_home": lsp}
            try:
                import market_anchor
                market_anchor.anchor_game(sport, c)
            except Exception:
                pass
        ap = _ats_pick_for(sport, c, osp, graded.get(ref))
        if ap:
            out[ref] = ap
    return out


def _ats_result_status(sport, ref):
    """'win'/'loss'/'push'/None for a spread pick, from ats_results."""
    from models import ATSResult
    try:
        with SessionLocal() as db:
            r = db.query(ATSResult).filter_by(sport=sport, ref=str(ref)).first()
            if r is None:
                return None
            return {"cover": "win", "no": "loss", "push": "push"}.get(r.result)
    except Exception:
        return None


# ---- what counts as a PLAY (Free Picks / Best Bets / Hot Pick) -------------
# A play needs a real market price and a real edge at that price. Ranking by
# raw win probability had turned Free Picks into 95-98% favorites at fair odds
# around -4000 (unbettable chalk, often with no market at all).
PLAY_MIN_EDGE = 2.0          # percentage points over the price's implied prob
PLAY_MAX_EDGE = 15.0         # bigger "edges" are almost always a bad/stale line
# Moneylines: good-value prices only (Dec 12, 2026, with Line Logic Pro): no
# heavy chalk past -150 and no longshots past +200. Spreads post at -110.
PLAY_ODDS_RANGE = (-150, 200)
PLAY_EXCLUDE = {"tennis"}    # wagers paused: the model hasn't beaten the close
# Soccer: pregame probabilities ARE the market's no-vig 3-way price (a 4-season
# walk-forward Dixon-Coles model lost to it on log-loss, and its home/away
# "edges" lost 7-12% ROI). So H/A soccer is never a value play. A draw play is
# allowed only if a game ever carries an independent draw view that beats the
# market's draw price by this much (dormant while soccer uses market probs).
SOCCER_DRAW_MIN_EDGE = 4.0
SOCCER_DRAW_MAX_ODDS = 330

# ---- Today's Plays: the daily card (Dec 17, 2026) ---------------------------
# The card had become one bet repeated: 84 of 115 plays in 30 days were college
# basketball spreads and every one was an underdog (41-43-1, -5.2u), with 25
# plays on a single day. Value is still the entry ticket (_is_value_play); the
# card then keeps a mix: a cap per sport, one big underdog a day, a day total,
# sports taken in turn by their best edge, and player props from proven markets.
CARD_MAX_PLAYS = 10                      # game plays (spreads + moneylines) a day
CARD_SPORT_MAX = {"ncaab": 3, "nfl": 5, "nhl": 2}
CARD_SPORT_MAX_DEFAULT = 3
# A "big underdog": a spread dog getting 10+ points, or a moneyline at +150 or
# longer. At most one a day (spread dogs of 15+ went 11-14, -4.0u, Dec 5-16).
CARD_BIG_DOG_LINE = 10.0
CARD_BIG_DOG_PRICE = 150
CARD_BIG_DOG_MAX = 1
# No spread plays on underdogs past these numbers. College hoops dogs of 20+ have
# covered 69 of 133 games all season (51.9%), under the 52.4% it takes at -110.
SPREAD_DOG_MAX = {"ncaab": 19.5, "nba": 14.5, "wnba": 14.5, "nfl": 14.5, "ncaaf": 21.5}
# Spread plays need this edge (cover % minus 52.4%). College hoops plays at
# 2.0-2.5 went 24-25 at the posted number; the card takes fewer, firmer reads.
SPREAD_MIN_EDGE = {"ncaab": 2.5}
# Pick'em moneylines: in a game whose spread is 2.5 or less, the model's side
# goes out on the moneyline when that pays more at the same read.
PICKEM_MAX_LINE = 2.5
PICKEM_ODDS = (-150, 150)
# Player props join the card only from markets that have made money as
# posted-style plays (evaluate's side at its price, graded props of the last 90
# days): at least PROP_SEG_MIN_N with a positive edge, ROI of PROP_SEG_MIN_ROI%+.
CARD_PROPS_MAX = 2
PROP_STAKE_U = 0.5
# Daily risk: game plays stop at CARD_GAME_RISK_U of stake, props add at most
# CARD_PROPS_MAX x PROP_STAKE_U, so a day never risks more than about 6u. Fewer,
# firmer bets keep a bad night to a bad night (Dec 15-16 risked 10.5u, -7.7u).
CARD_GAME_RISK_U = 5.0
PROP_MIN_EDGE = 1.5
PROP_MAX_EDGE = 12.0
PROP_ODDS = (-140, 125)
PROP_SEG_MIN_N = 60
PROP_SEG_MIN_ROI = 3.0
PROP_SPORTS = ("nba", "nfl", "wnba", "mlb")


# College hoops ratings must be current. From opening night to Dec 21, 2026 the
# model read last season's June ratings file (a stale /data copy shadowed the
# fresh one) and went 44.6% ATS over its last 213 games; the same games priced
# with that week's ratings went 62.6%. If the ratings file stops refreshing for
# this long, no college play posts until it does.
NCAAB_RATINGS_MAX_AGE_H = float(os.environ.get("NCAAB_RATINGS_MAX_AGE_H", "120"))
_NR_AGE = {"t": 0.0, "age": None}


def _ncaab_ratings_age():
    now = time.time()
    if now - _NR_AGE["t"] > 600:
        try:
            import ncaab_provider as _NP
            _NR_AGE["age"] = _NP.status().get("age_hours")
        except Exception:
            _NR_AGE["age"] = None
        _NR_AGE["t"] = now
    return _NR_AGE["age"]


_NR_GAMES = {"t": 0.0, "upd": None, "n": None}


def _ncaab_games_since_ratings():
    """College games graded since the ratings file was built (cached 10 min).
    The file's stamp only moves when a rating changes, so over the Christmas
    break (almost no games) it ages without being out of date."""
    now = time.time()
    if now - _NR_GAMES["t"] > 600:
        _NR_GAMES["t"] = now
        try:
            import ncaab_provider as _NP
            upd = _NP.status().get("updated")
            since = dt.datetime.fromisoformat(str(upd).replace("Z", "+00:00")).replace(tzinfo=None)
            from models import ATSResult
            with SessionLocal() as db:
                _NR_GAMES["n"] = db.query(ATSResult).filter(ATSResult.sport == "ncaab",
                                                            ATSResult.settled_date > since).count()
            _NR_GAMES["upd"] = upd
        except Exception:
            _NR_GAMES["n"] = None
    return _NR_GAMES["n"]


def _ncaab_ratings_stale():
    """Old AND behind: past NCAAB_RATINGS_MAX_AGE_H with at least a normal
    day's worth of games (40) played since. Age alone flagged the whole board
    after a holiday break when nothing had happened to change a rating."""
    a = _ncaab_ratings_age()
    if a is None:
        return True
    if a <= NCAAB_RATINGS_MAX_AGE_H:
        return False
    n = _ncaab_games_since_ratings()
    return n is None or n >= 40


def _is_value_play(p):
    try:
        if p.get("sport") in PLAY_EXCLUDE or p.get("suspect_line"):
            return False
        if p.get("sport") == "ncaab" and _ncaab_ratings_stale():
            return False
        try:
            import freshness as _fr
            if _fr.blocks(p.get("sport")):
                return False                 # a model input is out of date: no new plays
        except Exception:
            pass
        if p.get("injury_hold"):
            return False                     # a key player's status is still open: wait for it
        e = p.get("edge_pct")
        mo = p.get("market_odds")
        if e is None or mo is None:
            return False
        mo = float(mo)
        if p.get("sport") == "soccer":
            if p.get("kind") != "draw":
                return False
            return (SOCCER_DRAW_MIN_EDGE <= float(e) <= PLAY_MAX_EDGE
                    and 0 < mo <= SOCCER_DRAW_MAX_ODDS)
        if p.get("sport") == "ufc" and (p.get("ml_blended") != "stack" or float(e) < UFC_MIN_EDGE):
            return False                     # UFC: fighter-model reads only, 3+ pts
        if not (PLAY_MIN_EDGE <= float(e) <= PLAY_MAX_EDGE):
            return False
        if p.get("kind") == "spread":
            if float(e) < SPREAD_MIN_EDGE.get(p.get("sport"), PLAY_MIN_EDGE):
                return False
            if p.get("sport") == "ncaab" and not _paper_ok(p):
                return False                 # an underdog that isn't the better team on paper
            ln = (p.get("ats") or {}).get("line")
            if ln is not None and float(ln) > SPREAD_DOG_MAX.get(p.get("sport"), 99):
                return False                 # a dog this big hasn't paid: never a play
        if mo < 0 and mo < PLAY_ODDS_RANGE[0]:
            return False
        if mo > 0 and mo > PLAY_ODDS_RANGE[1]:
            return False
        # A market that loses to the closing line is never switched off: its
        # plays post at reduced stake with a caution note (_play_caution).
        return True
    except Exception:
        return False


def _play_caution(p):
    """None, or why this play goes out at reduced stake: its sport, market and
    edge size have clearly lost to the closing line (clv_board.caution)."""
    try:
        import clv_board
        sp = p.get("sport")
        if p.get("kind") == "spread":
            gap = (p.get("ats") or {}).get("edge_pts")
            why = clv_board.caution(SessionLocal, sp, "spread", gap, gap_pts=gap)
            if why or gap is None:
                return why
            # Stakes follow results: if spread reads this far off the line have
            # covered under break-even (52.4% at -110) over 100+ games, half stake.
            rel = clv_board.reliability(SessionLocal).get("spread", {})
            g = abs(float(gap))
            lab = next((l for lo, hi, l in clv_board.REL_SP_BANDS if lo <= g < hi), "7+")
            for key, need in ((sp, 50), ("all", 100)):
                b = (rel.get(key) or {}).get(lab)
                if b and b["n"] >= need:
                    if b["cover_pct"] < 52.4:
                        nm = "" if key == "all" else f"{str(sp).upper()} "
                        return (f"{nm}spread reads {lab} points off the line have covered {b['cover_pct']}% "
                                f"({b['n']} games), under the 52.4% it takes to profit at -110")
                    break
            return None
        if p.get("kind") == "draw":
            return None
        return clv_board.caution(SessionLocal, sp, "moneyline", p.get("edge_pct"))
    except Exception:
        return None


def _paper_ok(p):
    """College underdog spread plays need the dog to be the better team on
    paper (raw season box score), but only once ncaab_paper's shadow test has
    cleared its pre-set bar. Until then this always passes."""
    try:
        ap = p.get("ats") or {}
        if ap.get("line") is None or float(ap["line"]) <= 0:
            return True
        import ncaab_paper
        if not ncaab_paper.gate(SessionLocal):
            return True
        n = ncaab_paper.noted(p.get("id"))
        return (not n) or n.get("side") == ap.get("side")
    except Exception:
        return True


def _card_big_dog(p):
    """A spread underdog getting CARD_BIG_DOG_LINE+ points, or a moneyline at
    +CARD_BIG_DOG_PRICE or longer."""
    try:
        if p.get("kind") == "spread":
            ln = (p.get("ats") or {}).get("line")
            return ln is not None and float(ln) >= CARD_BIG_DOG_LINE
        if p.get("kind") in ("moneyline", None):
            mo = p.get("market_odds")
            return mo is not None and float(mo) >= CARD_BIG_DOG_PRICE
    except Exception:
        pass
    return False


def _card_row_big_dog(r):
    """_card_big_dog for a PostedPlay row."""
    try:
        if r.kind == "spread":
            return r.line is not None and float(r.line) >= CARD_BIG_DOG_LINE
        if r.kind == "moneyline":
            return r.price is not None and float(r.price) >= CARD_BIG_DOG_PRICE
    except Exception:
        pass
    return False


def _pickem_ml(p, snaps=None, force=False):
    """Pick'em moneyline: in a game with a spread of PICKEM_MAX_LINE or less,
    play the model's side on the moneyline when it pays more than the spread at
    the same read. The model's edge over the market at the spread (cover % - 50%)
    carries over to the no-vig moneyline, since near pick'em the two bets differ
    only by the few results inside the number. force=True converts regardless
    (the game was already posted on the moneyline). In place; True if converted."""
    try:
        if p.get("kind") != "spread" or p.get("sport") not in ATS_SPORTS:
            return False
        ap = p.get("ats") or {}
        ln, side, cp = ap.get("line"), ap.get("side"), p.get("prob")
        if ln is None or side not in ("home", "away") or cp is None:
            return False
        if abs(float(ln)) > PICKEM_MAX_LINE and not force:
            return False
        sn = (snaps or {}).get((p["sport"], str(p.get("id"))))
        if sn is None:
            from models import OddsSnapshot
            with SessionLocal() as db:
                sn = db.query(OddsSnapshot).filter_by(sport=p["sport"], ref=str(p.get("id"))).first()
        if sn is None:
            return False
        mine = sn.ml_home_last if side == "home" else sn.ml_away_last
        other = sn.ml_away_last if side == "home" else sn.ml_home_last
        if mine is None or other is None:
            return False
        from clv import american_to_prob
        im, io = american_to_prob(mine), american_to_prob(other)
        if not im or not io:
            return False
        nv = im / (im + io)
        pw = max(0.02, min(0.98, nv + (float(cp) - 0.5)))
        dec = 1 + (mine / 100.0 if mine > 0 else 100.0 / abs(mine))
        ev_ml, ev_sp = pw * dec - 1, float(cp) * (1 + 100 / 110.0) - 1
        edge = (pw - im) * 100
        if not force:
            if not (PICKEM_ODDS[0] <= mine <= PICKEM_ODDS[1]):
                return False
            if edge < PLAY_MIN_EDGE or ev_ml < ev_sp + 0.005:
                return False
        team = ap.get("team") or ""
        p.update({"kind": "moneyline", "pick": f"{team} to win", "pick_side": side,
                  "prob": round(pw, 3), "cal_prob": round(pw, 3), "market_odds": int(mine),
                  "edge_pct": round(edge, 1), "pickem_ml": True,
                  "fair_odds": (-round(100 * pw / (1 - pw)) if pw >= 0.5 else round(100 * (1 - pw) / pw))})
        p.setdefault("ctx", {})
        if isinstance(p["ctx"], dict):
            p["ctx"]["pick_side"] = side
        return True
    except Exception as e:
        print(f"[card] pickem {p.get('sport')}/{p.get('id')}: {e}")
        return False


def _play_stake_estimate(p):
    """The stake _post_plays would give this play (quarter-Kelly, halved on a
    caution), for the card's daily risk limit."""
    if p.get("kind") == "prop":
        return PROP_STAKE_U
    try:
        st = _play_stake_units(float(p.get("cal_prob") or p.get("prob") or 0), float(p.get("market_odds")))
        why = p.get("_caution_text") if p.get("_caution_override") else _play_caution(p)
        if why:
            import clv_board
            st = max(0.5, round(st * clv_board.CAUTION_STAKE * 2) / 2)
        return float(st)
    except Exception:
        return 1.0


def _card_pregame(p, now=None, day=None):
    if str(p.get("status") or "").lower() not in ("", "scheduled", "pre", "pregame", "upcoming", "ns"):
        return False
    return _play_pregame_ok(p, now or dt.datetime.utcnow(), day if isinstance(day, dt.date) else None)


def _card_select(plays, target):
    """Today's Plays as a card, not a list: of the value plays (is_play from
    _is_value_play), keep what's already posted, then fill the day's open slots
    sport by sport in turn (each sport's best edge first) under CARD_SPORT_MAX,
    CARD_BIG_DOG_MAX and CARD_MAX_PLAYS. A value play left off says why
    (card_note). Posted plays are never touched."""
    try:
        from models import PostedPlay
        d0 = dt.datetime.combine(target, dt.time.min)
        with SessionLocal() as db:
            rows = [r for r in db.query(PostedPlay).filter(PostedPlay.play_date == d0).all()
                    if r.kind not in ("draw", "prop")]
    except Exception as e:
        print(f"[card] posted read failed: {e}")
        rows = []
    posted = {(r.sport, str(r.ref)) for r in rows}
    n_total = len(rows)
    risk = sum(float(r.stake_u or 0) for r in rows)
    by_sport = {}
    for r in rows:
        by_sport[r.sport] = by_sport.get(r.sport, 0) + 1
    big = sum(1 for r in rows if _card_row_big_dog(r))
    now = dt.datetime.utcnow()
    pool = {}
    for p in plays:
        if not p.get("is_play"):
            continue
        if (p.get("sport"), str(p.get("id"))) in posted:
            continue                              # already on the card
        if p.get("kind") == "draw" or not _card_pregame(p, now, target):
            p["is_play"] = False
            continue
        p["is_play"] = False                      # until it wins a slot
        pool.setdefault(p["sport"], []).append(p)
    for lst in pool.values():
        lst.sort(key=lambda q: -float(q.get("edge_pct") or 0))
    order = sorted(pool, key=lambda sp: -float(pool[sp][0].get("edge_pct") or 0))
    took = True
    while took and n_total < CARD_MAX_PLAYS:
        took = False
        for sp in order:
            if n_total >= CARD_MAX_PLAYS:
                break
            if by_sport.get(sp, 0) >= CARD_SPORT_MAX.get(sp, CARD_SPORT_MAX_DEFAULT):
                continue
            lst = pool[sp]
            while lst:
                q = lst.pop(0)
                if _card_big_dog(q) and big >= CARD_BIG_DOG_MAX:
                    q["card_note"] = "Today's one big-underdog slot is taken"
                    continue
                st = _play_stake_estimate(q)
                if risk + st > CARD_GAME_RISK_U + 1e-9:
                    q["card_note"] = f"Today's risk limit ({CARD_GAME_RISK_U:g}u on game plays) is reached"
                    continue
                risk += st
                q["is_play"] = True
                n_total += 1
                by_sport[sp] = by_sport.get(sp, 0) + 1
                big += 1 if _card_big_dog(q) else 0
                took = True
                break
    for sp, lst in pool.items():
        for q in lst:
            if q.get("card_note"):
                continue
            if by_sport.get(sp, 0) >= CARD_SPORT_MAX.get(sp, CARD_SPORT_MAX_DEFAULT):
                q["card_note"] = f"Today's {str(sp).upper()} slots are full"
            elif n_total >= CARD_MAX_PLAYS:
                q["card_note"] = "Today's card is full"
    return plays


_PROP_SEG = {"t": 0.0, "ok": {}, "all": {}}


def _prop_segments(max_age=6 * 3600):
    """{(sport, stat label): {...}} for prop markets proven as plays: the side
    prop_value.evaluate picks, priced at the stored line and prices, graded
    props of the last 90 days with a positive edge. Cached 6 hours."""
    if time.time() - _PROP_SEG["t"] < max_age:
        return _PROP_SEG["ok"]
    ok, every = {}, {}
    try:
        import prop_value as PV
        import prop_tracking as PT
        from models import PropResult
        since = dt.datetime.now() - dt.timedelta(days=90)
        with SessionLocal() as db:
            rows = (db.query(PropResult.sport, PropResult.stat, PropResult.line, PropResult.projection,
                             PropResult.lean, PropResult.actual, PropResult.odds, PropResult.other_odds)
                    .filter(PropResult.settled_date >= since, PropResult.actual.isnot(None),
                            PropResult.odds.isnot(None), PropResult.other_odds.isnot(None)).all())
        acc = {}
        for sp, stat, line, proj, lean, act, odds, oth in rows:
            if line is None or proj is None or float(act) == float(line):
                continue
            ov, un = (odds, oth) if lean == "OVER" else (oth, odds)
            ev = PV.evaluate(proj, line, stat, ov, un)
            if not ev or ev["edge_pp"] <= 0:
                continue
            price = ov if ev["side"] == "OVER" else un
            win = (float(act) > float(line)) == (ev["side"] == "OVER")
            d = acc.setdefault((sp, PT._stat_label(stat)), {"n": 0, "w": 0, "u": 0.0})
            d["n"] += 1
            d["w"] += 1 if win else 0
            d["u"] += ((price / 100.0 if price > 0 else 100.0 / abs(price)) if win else -1.0)
        for k, d in acc.items():
            row = {"n": d["n"], "win_pct": round(100 * d["w"] / d["n"], 1),
                   "roi_pct": round(100 * d["u"] / d["n"], 1)}
            every[k] = row
            if d["n"] >= PROP_SEG_MIN_N and row["roi_pct"] >= PROP_SEG_MIN_ROI:
                ok[k] = row
    except Exception as e:
        print(f"[card] prop segments failed: {e}")
    _PROP_SEG.update(t=time.time(), ok=ok, all=every)
    return ok


def _prop_card(target, room):
    """Up to `room` prop plays for the day: today's priced props, pregame, in a
    proven market (_prop_segments), edge PROP_MIN_EDGE-PROP_MAX_EDGE at a price
    inside PROP_ODDS; one per game and per player, biggest edge first."""
    if room <= 0:
        return []
    if not _regrade_state().get("done"):
        return []                                 # the market gate needs clean grades first
    segs = _prop_segments()
    if not segs:
        return []
    out = []
    try:
        import prop_value as PV
        import prop_tracking as PT
        from models import PropResult, PostedPlay
        d0 = dt.datetime.combine(target, dt.time.min)
        cands = []
        now = dt.datetime.utcnow()
        with SessionLocal() as db:
            taken = db.query(PostedPlay.ref, PostedPlay.pick).filter(PostedPlay.play_date == d0,
                                                                     PostedPlay.kind == "prop").all()
            games_used = {str(r[0]).rsplit("-p", 1)[0] for r in taken}
            players_used = {str(r[1]).split(" Over ")[0].split(" Under ")[0].strip().lower() for r in taken}
            for sp in sorted({k[0] for k in segs}):
                if sp not in PROP_SPORTS:
                    continue
                games = {}
                try:
                    for g in _board_games(sp, target) or []:
                        if _card_pregame(g, now, target):
                            games[str(g.get("id"))] = g
                except Exception as e:
                    print(f"[card] prop games {sp}: {e}")
                if not games:
                    continue
                rows = (db.query(PropResult).filter(PropResult.sport == sp, PropResult.actual.is_(None),
                                                    PropResult.game_ref.in_(list(games))).all())
                for r in rows:
                    lab = PT._stat_label(r.stat)
                    if (sp, lab) not in segs or r.line is None or r.projection is None:
                        continue
                    ov = r.odds if r.lean == "OVER" else r.other_odds
                    un = r.other_odds if r.lean == "OVER" else r.odds
                    if ov is None or un is None:
                        continue
                    if r.close_at is not None and (dt.datetime.now() - r.close_at) > dt.timedelta(hours=8):
                        continue                  # a stale quote isn't a number you can bet
                    ev = PV.evaluate(r.projection, r.line, r.stat, ov, un)
                    if not ev or ev.get("suspect"):
                        continue
                    e = float(ev["edge_pp"])
                    price = ov if ev["side"] == "OVER" else un
                    if not (PROP_MIN_EDGE <= e <= PROP_MAX_EDGE) or not (PROP_ODDS[0] <= price <= PROP_ODDS[1]):
                        continue
                    g = games[str(r.game_ref)]
                    cands.append((e, r, ev, price, g, lab))
        cands.sort(key=lambda c: -c[0])
        for e, r, ev, price, g, lab in cands:
            if len(out) >= room:
                break
            gref = str(r.game_ref)
            if gref in games_used or r.player.strip().lower() in players_used:
                continue
            games_used.add(gref)
            players_used.add(r.player.strip().lower())
            side = "over" if ev["side"] == "OVER" else "under"
            a, h = (g.get("away") or {}).get("name", ""), (g.get("home") or {}).get("name", "")
            out.append({"sport": r.sport, "id": f"{gref}-p{r.id}", "kind": "prop", "side": side,
                        "pick": f"{r.player} {'Over' if side == 'over' else 'Under'} {float(r.line):g} {lab}",
                        "match": f"{a} @ {h}", "event_time": g.get("event_time"), "status": g.get("status"),
                        "tournament": lab, "market_odds": int(price), "prob": float(ev["p"]),
                        "cal_prob": float(ev["p"]), "edge_pct": round(e, 1), "prop_line": float(r.line),
                        "proj": round(float(r.projection), 1), "game_ref": gref, "is_play": True})
    except Exception as e:
        print(f"[card] props failed: {e}")
    return out


def _play_stake_units(prob, odds, max_u=3.0):
    """Quarter-Kelly stake in units (1u = 1% of bankroll), capped lower on
    longshots where the probability is least certain; min 0.5u for a play."""
    try:
        b = odds / 100.0 if odds > 0 else 100.0 / abs(odds)
        f = prob - (1 - prob) / b
        if f <= 0:
            return 0.5
        u = f * 0.25 * 100
        ceil = max_u * min(1.0, max(0.12, (prob - 0.45) / 0.30))
        u = min(u, ceil, max_u)
        return max(0.5, round(u * 2) / 2)
    except Exception:
        return 1.0


def _ml_buy_to(sport, kind, prob, price):
    """Worst moneyline price a play still clears its minimum edge at."""
    import math
    try:
        min_e = (UFC_MIN_EDGE if sport == "ufc" else SOCCER_DRAW_MIN_EDGE if kind == "draw" else PLAY_MIN_EDGE) / 100.0
        imp = float(prob) - min_e
        if not (0.02 < imp < 0.98):
            return None
        am = -100.0 * imp / (1 - imp) if imp >= 0.5 else 100.0 * (1 - imp) / imp
        am = math.ceil(am)
        if -100 < am < 100:
            am = -100 if imp >= 0.5 else 100
        am = max(am, PLAY_ODDS_RANGE[0])
        if price is not None and float(price) < am:      # already past it
            return None
        return int(am)
    except Exception:
        return None


def _spread_buy_to(sport, side, line, model_margin):
    """Worst half-point spread (at -110) a spread play still qualifies at, and
    the model's own fair line for that side."""
    import math
    import ats
    try:
        if side not in ("home", "away") or line is None or model_margin is None:
            return None, None
        sig = _ATS_SIGMA.get(sport, 12.0)
        em_side = float(model_margin) if side == "home" else -float(model_margin)
        fair = round(-em_side * 2) / 2
        best, ln = None, round(float(line) * 2) / 2
        for _ in range(60):
            p_raw = 0.5 * (1 + math.erf(((em_side + ln) / sig) / math.sqrt(2)))
            line_home = ln if side == "home" else -ln
            cp = _ats_fav_damp(sport, side, line_home, _ats_cal(p_raw, sport))
            if (cp - ATS_BREAKEVEN) * 100 < ats.PLAY_MIN_EDGE:
                break
            best = ln
            ln -= 0.5
        return best, fair
    except Exception:
        return None, None


def _play_buy_to(p, kind, side, prob, price):
    """(buy_line, buy_price, model_line) for a play about to be posted."""
    if p.get("_buy") is not None:
        return p["_buy"]
    if kind == "spread":
        ap = p.get("ats") or {}
        bl, fair = _spread_buy_to(p.get("sport"), side, ap.get("line"), ap.get("model_margin"))
        return bl, (-110 if bl is not None else None), fair
    return None, _ml_buy_to(p.get("sport"), kind, prob, price), None


def _buy_to_txt(kind, line, price):
    if kind == "spread" and line is not None:
        return f"{_fmt_spread(line)} (-110)"
    if price is not None:
        return "EVEN" if abs(price) == 100 else (f"+{price}" if price > 0 else str(price))
    return ""


def _play_pregame_ok(p, now_utc, day=None):
    """False when the play's listed start time (event_time, 'h:mm AM/PM CT' on
    the play's day) has already passed. A second guard behind the status check,
    for feeds that are slow to flip a game to live."""
    try:
        et = str(p.get("event_time") or "").strip()
        m = re.match(r"^(\d{1,2}):(\d{2})\s*([AP]M)\s*CT$", et, re.I)
        if not m:
            return True
        hh, mm = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0), int(m.group(2))
        from espn_provider import to_ct
        ct_now = to_ct(now_utc)
        d = day or ct_now.date()
        start = dt.datetime.combine(d, dt.time(hh, mm))
        if hh < 5 and d == ct_now.date() and ct_now.hour >= 12:
            start += dt.timedelta(days=1)          # a 12:30 AM CT tip belongs to the night after
        return ct_now < start - dt.timedelta(minutes=2)
    except Exception:
        return True


# Until Dec 9, 2026 every provider converted start times with a flat UTC-5, so in
# standard time (Nov-Mar) each stored "H:MM PM CT" was an hour late.
_TZ_FIX_AT = dt.datetime(2026, 12, 9, 18, 0)


def _event_time_fixed(pp):
    """A posted play's start time as it should read (pre-fix winter times corrected)."""
    et = str(getattr(pp, "event_time", "") or "")
    try:
        m = re.match(r"^(\d{1,2}):(\d{2})\s*([AP]M)\s*CT$", et.strip(), re.I)
        from espn_provider import ct_offset_hours
        if m and pp.posted_at and pp.posted_at < _TZ_FIX_AT and ct_offset_hours(pp.posted_at) == -6:
            hh = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
            t = (dt.datetime(2000, 1, 2, hh, int(m.group(2))) - dt.timedelta(hours=1))
            return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'} CT"
    except Exception:
        pass
    return et


def _play_lead_min(pp):
    """Minutes between posting and the listed start (CT), or None. Shown on every
    play so anyone can see it went out before the game, not during it."""
    try:
        m = re.match(r"^(\d{1,2}):(\d{2})\s*([AP]M)\s*CT$", str(pp.event_time or "").strip(), re.I)
        if not m or pp.play_date is None or pp.posted_at is None:
            return None
        hh = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
        start_ct = dt.datetime.combine(pp.play_date.date(), dt.time(hh, int(m.group(2))))
        from espn_provider import to_ct, ct_offset_hours
        if pp.posted_at < _TZ_FIX_AT and ct_offset_hours(pp.posted_at) == -6:
            start_ct -= dt.timedelta(hours=1)      # stored before Dec 9: listed an hour late in winter
        return int(round((start_ct - to_ct(pp.posted_at)).total_seconds() / 60))
    except Exception:
        return None


def _post_plays(target, plays):
    """Lock each value play into posted_plays the first time it qualifies."""
    if not plays:
        return
    new = []
    try:
        from models import PostedPlay
        now = dt.datetime.utcnow()
        day = dt.datetime.combine(target, dt.time.min)
        new = []
        with SessionLocal() as db:
            for p in plays:
                kind = p.get("kind") if p.get("kind") in ("spread", "draw", "prop") else "moneyline"
                ref = str(p.get("id"))
                # Never post once the game has started: the odds feed shows LIVE
                # lines after kickoff, and a play locked at a live number is not
                # a pregame play (Dec 6: four NFL spreads went out mid-game).
                if str(p.get("status") or "").lower() not in ("", "scheduled", "pre", "pregame", "upcoming", "ns"):
                    continue
                if not _play_pregame_ok(p, now, target if isinstance(target, dt.date) else None):
                    continue
                if db.query(PostedPlay.id).filter_by(sport=p["sport"], ref=ref, kind=kind).first():
                    continue
                if kind in ("spread", "moneyline") and db.query(PostedPlay.id).filter(
                        PostedPlay.sport == p["sport"], PostedPlay.ref == ref,
                        PostedPlay.kind.in_(("spread", "moneyline"))).first():
                    continue                     # one play per game: its spread OR its moneyline
                price = p.get("market_odds")
                if price is None:
                    continue
                if kind == "prop":
                    prob = float(p.get("prob") or 0)
                    db.add(PostedPlay(
                        play_date=day, sport=p["sport"], ref=ref, kind="prop", side=p.get("side"),
                        pick=str(p.get("pick") or "")[:160], match=(p.get("match") or "")[:200],
                        event_time=p.get("event_time"), league=(p.get("tournament") or None),
                        price=int(round(float(price))), line=p.get("prop_line"), prob=prob,
                        edge_pct=float(p.get("edge_pct") or 0), stake_u=PROP_STAKE_U, posted_at=now,
                        buy_line=None, buy_price=None, model_line=p.get("proj"), caution=None))
                    p["_stake_u"] = PROP_STAKE_U
                    p["_buy_to"] = None
                    p["_caution"] = None
                    new.append(p)
                    continue
                ap = p.get("ats") or {}
                prob = float(p.get("cal_prob") or p.get("prob") or 0)
                side = (ap.get("side") if kind == "spread" else
                        "draw" if kind == "draw" else
                        (p.get("pick_side") or (p.get("ctx") or {}).get("pick_side")))
                if side is None and kind == "moneyline" and " @ " in (p.get("match") or ""):
                    aw, hm = [x.strip().lower() for x in p["match"].split(" @ ", 1)]
                    pk = re.sub(r"\s+to\s+win\s*$", "", str(p.get("pick") or ""), flags=re.I).strip().lower()
                    side = "home" if pk == hm else ("away" if pk == aw else None)
                bl, bp, ml_fair = _play_buy_to(p, kind, side, prob, price)
                stake = _play_stake_units(prob, float(price))
                why = p.get("_caution_text") if p.get("_caution_override") else _play_caution(p)
                if why:
                    import clv_board
                    stake = max(0.5, round(stake * clv_board.CAUTION_STAKE * 2) / 2)
                db.add(PostedPlay(
                    play_date=day, sport=p["sport"], ref=ref, kind=kind,
                    side=side, pick=str(p.get("pick") or "")[:160],
                    match=(p.get("match") or "")[:200], event_time=p.get("event_time"),
                    league=(p.get("tournament") or p.get("league") or None),
                    price=int(round(float(price))),
                    line=(ap.get("line") if kind == "spread" else None),
                    prob=prob, edge_pct=float(p.get("edge_pct") or 0),
                    stake_u=stake, posted_at=now,
                    buy_line=bl, buy_price=bp, model_line=ml_fair, caution=(why or None) and why[:240]))
                p["_buy_to"] = _buy_to_txt(kind, bl, bp)
                p["_stake_u"] = stake
                p["_caution"] = why
                new.append(p)
            db.commit()
            if new:
                try:
                    import ledger
                    ledger.reconcile(db)          # chain the new plays right away
                except Exception as e:
                    print(f"[ledger] reconcile failed: {e}")
    except Exception as e:
        print(f"[plays] post failed: {e}")
        return
    if new:
        _alert_new_plays(target, new)
        try:
            import push
            push.notify(SessionLocal, new)
        except Exception as e:
            print(f"[push] notify failed: {e}")


def _alert_new_plays(target, plays):
    """Discord digest of newly posted plays. ON by default since Dec 5, 2026
    (Nick's call); PLAY_ALERTS=0 turns it off. One message per scan, biggest
    edges first."""
    if os.environ.get("PLAY_ALERTS", "1") != "1":
        return
    try:
        import db_rescue
        if db_rescue.posting_paused():
            print(f"[plays] {len(plays)} new play(s) not posted: database restore in progress")
            return
    except Exception:
        pass
    if _bot_feed_live():
        print(f"[plays] {len(plays)} new play(s): LineBot is posting them (webhook stands down)")
        return
    hook = os.environ.get("PLAY_ALERTS_WEBHOOK", "").strip() or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not hook:
        return
    locked_n = 0
    if paywall.paywall_on():
        # Line Logic Pro: the public channel gets the free play only.
        paywall._FREE["t"] = 0
        free = [p for p in plays if paywall.is_free_ref(p.get("sport"), p.get("id"))]
        locked_n = len(plays) - len(free)
        plays = free
        if not plays:
            try:
                import httpx
                httpx.post(hook, json={"content": f"\U0001F512 **{locked_n} new Line Logic Pro play{'s' if locked_n != 1 else ''} posted** "
                                                  f"({target.strftime('%b %-d')}). Every play unlocks here when its game ends: "
                                                  "https://www.thelinelogic.com/#pro"}, timeout=10.0)
            except Exception as e:
                print(f"[plays] alert failed: {e}")
            return
    try:
        import httpx
        ps = sorted(plays, key=lambda p: -float(p.get("edge_pct") or 0))
        lines = [f"**New play{'s' if len(ps) > 1 else ''} posted** ({target.strftime('%b %-d')})"]
        for p in ps[:12]:
            o = p.get("market_odds")
            price = (f"+{int(o)}" if o and o > 0 else f"{int(o)}") if o is not None else ""
            bt = p.get("_buy_to")
            stake = p.get("_stake_u")
            lines.append(f"• {str(p.get('sport','')).upper()} — **{p.get('pick')}** {price}"
                         f"{f' · {stake:g}u' if stake else ''} · edge +{p.get('edge_pct')}%"
                         f"{f' · playable to **{bt}**' if bt else ''} · {p.get('match','')}"
                         f"{(' · ⚠️ half stake: ' + str(p.get('_caution'))[:140]) if p.get('_caution') else ''}")
        if len(ps) > 12:
            lines.append(f"…and {len(ps) - 12} more")
        if locked_n:
            lines[0] = f"**Today's free play** ({target.strftime('%b %-d')})"
            lines.append(f"\U0001F512 Plus {locked_n} Line Logic Pro play{'s' if locked_n != 1 else ''}: https://www.thelinelogic.com/#pro")
        lines.append("Past the playable-to number, the edge is gone: pass. Every play is locked and graded at "
                     "the posted price. Tap Tail to track it: https://www.thelinelogic.com/#plays")
        httpx.post(hook, json={"content": "\n".join(lines)[:1990]}, timeout=10.0)
    except Exception as e:
        print(f"[plays] alert failed: {e}")


def _pp_team_key(pp):
    t = re.sub(r"\s+([+-]\d+(\.\d+)?|PK|ML|to win)\s*$", "", str(pp.pick or "").strip(), flags=re.I)
    return _tkey(t)


def _pp_side(db, pp, names=None):
    """Which side the posted team is on in the stored rows' current listing:
    by team name, so a feed that later swaps home and away can't grade the
    play as the other team. Falls back to the side it was posted on."""
    k = _pp_team_key(pp)
    if not k:
        return pp.side
    cands = []
    if names and names[0] and names[1]:
        cands.append((_tkey(names[0]), _tkey(names[1])))
    try:
        from models import OddsSnapshot
        sn = db.query(OddsSnapshot.home_key, OddsSnapshot.away_key).filter_by(sport=pp.sport, ref=str(pp.ref)).first()
        if sn and sn[0] and sn[1]:
            cands.append((sn[0], sn[1]))
    except Exception:
        pass
    for hk, ak in cands:
        if hk == k and ak != k:
            return "home"
        if ak == k and hk != k:
            return "away"
        ph = bool(hk) and (hk.startswith(k) or k.startswith(hk))
        pa = bool(ak) and (ak.startswith(k) or k.startswith(ak))
        if ph != pa:
            return "home" if ph else "away"
    return pp.side


def _game_ref(pp):
    """The game a posted play belongs to (a prop's ref is '<game>-p<id>')."""
    ref = str(getattr(pp, "ref", None) if not isinstance(pp, dict) else pp.get("ref"))
    kind = getattr(pp, "kind", None) if not isinstance(pp, dict) else pp.get("kind")
    return ref.rsplit("-p", 1)[0] if kind == "prop" else ref


def _prop_row(db, pp):
    """The PropResult row behind a posted prop play (ref '<game>-p<id>')."""
    try:
        from models import PropResult
        return db.get(PropResult, int(str(pp.ref).rsplit("-p", 1)[1]))
    except Exception:
        return None


def _posted_result(db, pp):
    """'win'/'loss'/'push'/None for a posted play, graded at what was posted.
    A play re-entered after the Dec 27, 2026 database loss falls back to the
    grade the site published for it when its game isn't in the tables."""
    r = _posted_result_live(db, pp)
    if r is None:
        try:
            import restored
            r = restored.result(pp)
        except Exception:
            r = None
    return r


def _posted_result_live(db, pp):
    from models import ATSResult, PickResult
    if pp.kind == "prop":
        r = _prop_row(db, pp)
        if r is None or pp.line is None:
            return None
        if r.actual is None:
            # no stat line once the game is long over = the player didn't play:
            # books void the bet, so it's a push (no action)
            t0 = r.close_at or pp.posted_at
            if t0 and dt.datetime.now() - t0 > dt.timedelta(hours=30):
                return "push"
            return None
        a = float(r.actual)
        if a == float(pp.line):
            return "push"
        return "win" if (a > float(pp.line)) == (pp.side == "over") else "loss"
    if pp.kind == "spread" and pp.sport == "tennis":
        from models import TennisLine
        t = db.query(TennisLine).filter_by(ref=pp.ref, market="spread").first()
        if t is None or t.result is None or pp.line is None:
            return None
        if t.result == "void" or t.games_a is None:
            return "push"                    # retirement / walkover: no action
        m = (t.games_a - t.games_b) if pp.side == "home" else (t.games_b - t.games_a)
        d = m + pp.line
        return "win" if d > 0 else ("loss" if d < 0 else "push")
    if pp.kind == "spread":
        r = db.query(ATSResult).filter_by(sport=pp.sport, ref=pp.ref).first()
        if r is None or pp.line is None or pp.side not in ("home", "away"):
            return None
        side = _pp_side(db, pp, (r.home_name, r.away_name))
        m = r.actual_margin if side == "home" else -r.actual_margin
        d = m + pp.line
        return "win" if d > 0 else ("loss" if d < 0 else "push")
    r = db.query(PickResult).filter_by(sport=pp.sport, ref=pp.ref).first()
    if r is None:
        return None
    if str(getattr(r, "actual", "")).lower() in ("canceled", "cancelled", "void"):
        return "push"
    if pp.side and r.actual in ("home", "away", "draw"):
        side = pp.side if pp.side == "draw" or pp.sport in ("tennis", "ufc") else _pp_side(db, pp)
        return "win" if side == r.actual else "loss"
    return "win" if r.correct else "loss"


def _posted_clv(db, pp):
    """Did the posted price/line beat the closing (last pre-game) number?
    Returns (close_str, beat: True/False/None). Restored plays (Dec 27, 2026)
    fall back to the closing number the site published for them."""
    cl, beat = _posted_clv_live(db, pp)
    if cl is None:
        try:
            import restored
            cl, beat = restored.clv(pp)
        except Exception:
            pass
    return cl, beat


def _posted_clv_live(db, pp):
    from models import OddsSnapshot
    if pp.kind == "prop":
        r = _prop_row(db, pp)
        if r is None or r.line is None or pp.line is None:
            return None, None
        cl = float(r.line)
        txt = f"{'o' if pp.side == 'over' else 'u'}{cl:g}"
        if cl != float(pp.line):
            # over: a higher closing number means we got the better one
            return txt, (cl > float(pp.line)) == (pp.side == "over")
        mine = r.odds if (r.lean or "").upper() == (pp.side or "").upper() else r.other_odds
        if mine is None:
            return txt, None
        from clv import american_to_prob
        a, b = american_to_prob(pp.price), american_to_prob(mine)
        if a is None or b is None or a == b:
            return txt, None
        return f"{txt} {'+' if mine > 0 else ''}{mine}", a < b
    if pp.sport == "tennis" and pp.kind == "spread":
        from models import TennisLine
        t = db.query(TennisLine).filter_by(ref=pp.ref, market="spread").first()
        if t is None or t.last_line is None or pp.line is None:
            return None, None
        close = t.last_line if pp.side == "home" else -t.last_line
        txt = f"{close:+g}" if close else "PK"
        return txt, (None if close == pp.line else pp.line > close)
    s = db.query(OddsSnapshot).filter_by(sport=pp.sport, ref=pp.ref).first()
    if s is None:
        return None, None
    side = pp.side if pp.sport in ("ufc",) else _pp_side(db, pp)
    if pp.kind == "spread":
        if s.last_spread is None or pp.line is None or side not in ("home", "away"):
            return None, None
        close = s.last_spread if side == "home" else -s.last_spread
        close = round(close * 2) / 2
        txt = f"{close:+g}" if close else "PK"
        if close == pp.line:
            return txt, None
        return txt, pp.line > close
    last = None
    if side in ("home", "away"):
        # both sides' last moneyline are kept (from Dec 2026); the older single
        # last_odds only follows whichever side the model leaned at the time
        last = getattr(s, "ml_home_last" if side == "home" else "ml_away_last", None)
    if last is None and s.last_odds is not None and side and s.side == side:
        last = s.last_odds
    if last is None:
        return None, None
    if abs(last) < 100:
        return None, None                      # not a moneyline price (see _snapshot_odds)
    from clv import american_to_prob
    a, b = american_to_prob(pp.price), american_to_prob(last)
    txt = f"+{last}" if last > 0 else str(last)
    if a is None or b is None or a == b:
        return txt, None
    # A favorite that "closed" as a clear underdog (or the reverse) is almost
    # always the other team's price stored on this side: NHL plays posted at
    # -124 to -153 showed closes of +110 to +115, the opponents' numbers. Not
    # counted either way rather than scored as a lost close.
    if (pp.price < 0) != (last < 0) and abs(a - b) > 0.10:
        return None, None
    return txt, a < b


def _play_units(pp, res):
    if res == "win":
        o = pp.price
        return round(pp.stake_u * (o / 100.0 if o > 0 else 100.0 / abs(o)), 2)
    if res == "loss":
        return -pp.stake_u
    return 0.0


def _as_spread_play(p):
    """Turn a team-sport play into its spread version (in place). Returns False
    when the game has no spread to play, so callers can drop it."""
    if p.get("sport") not in ATS_SPORTS:
        return True
    ap = p.get("ats")
    if not ap or ap.get("cover_prob") is None:
        return False
    if ap.get("now") and ap["now"].get("cover_prob") is not None:
        # Play the number that's on the board now; keep the opener for context.
        nw = ap["now"]
        ap = dict(ap, **{k: nw[k] for k in nw}, open_line_str=ap.get("line_str"),
                 open_side=ap.get("side"))
        ap["cur_line"], ap["cur_line_str"] = nw["line"], nw["line_str"]
        ap["cur_cover_prob"] = nw["cover_prob"]
        p["ats"] = ap
    cp = float(ap["cover_prob"])
    p["kind"] = "spread"
    p["win_prob"] = p.get("prob")
    p["win_pick"] = p.get("pick")
    p["pick"] = f"{ap.get('team')} {ap.get('line_str')}"
    p["prob"] = round(cp, 3)
    conf = ("high" if cp >= 0.575 else "medium" if cp >= 0.545 else "low")
    p["confidence"] = conf
    # Rank spread plays on a scale comparable to moneyline favourites:
    # break-even (52.4%) ~ 0.62, 56% ~ 0.75, 60% (the cap) ~ 0.89.
    p["score_key"] = min(0.95, 0.62 + 3.5 * (cp - ATS_BREAKEVEN)) + 0.05 * _confidence_rank(conf)
    if ap.get("suspect"):
        # Model this far off the number has lost money historically (usually
        # news it can't see) — show it, flagged, but never at the top.
        p["score_key"] -= 0.5
        p["suspect_line"] = True
        p["confidence"] = "low"
    return True


def _backfill_ats_close():
    """Grade already-settled games at their closing number too (once per row):
    the locked pregame margin vs OddsSnapshot.last_spread. Idempotent."""
    from models import ATSResult, OddsSnapshot
    import ats
    n = 0
    try:
        with SessionLocal() as db:
            rows = db.query(ATSResult).filter(ATSResult.close_result.is_(None)).all()
            if not rows:
                return 0
            snaps = {(s.sport, str(s.ref)): s.last_spread
                     for s in db.query(OddsSnapshot.sport, OddsSnapshot.ref, OddsSnapshot.last_spread)
                     .filter(OddsSnapshot.last_spread.isnot(None)).all()}
            for r in rows:
                cl = snaps.get((r.sport, str(r.ref)))
                side, res = ats.close_grade(r.model_margin, cl, r.actual_margin)
                if res:
                    r.close_spread, r.close_side, r.close_result = float(cl), side, res
                    n += 1
            db.commit()
    except Exception as e:
        print(f"[ats] close backfill failed: {e}")
    if n:
        print(f"[ats] graded {n} settled games at their closing number")
    return n


def _grade_ats(db, sport, g):
    """Grade one finished team game ATS vs its OPENING spread. Pulls the frozen
    open_spread from the game's OddsSnapshot, computes the final home-relative
    margin from the score, records cover/no/push. No-op if no opener or score."""
    from models import OddsSnapshot
    import ats
    ref = str(g.get("id"))
    if (sport, ref) not in _ORIENT_NOW:
        _orient_guard(sport, [g])
    snap = db.query(OddsSnapshot).filter_by(sport=sport, ref=ref).first()
    if not snap or snap.open_spread is None:
        return None
    score = g.get("score") or {}
    hs, as_ = score.get("home"), score.get("away")
    if hs is None or as_ is None:
        return None
    model_margin = g.get("exp_margin")
    lock = _pregame(db, sport, ref)
    if lock is not None and lock.exp_margin is not None:
        model_margin = lock.exp_margin      # the pre-game projection, not a post-game one
    if model_margin is None:
        return None
    try:
        hn = (g.get("home") or {}).get("name")
        an = (g.get("away") or {}).get("name")
    except Exception:
        hn = an = None
    return ats.record_ats(db, sport, ref, float(snap.open_spread),
                          float(model_margin), float(hs) - float(as_),
                          subcat=getattr(snap, "subcat", None),
                          home_name=hn, away_name=an,
                          close_spread=snap.last_spread)


def _is_soccer_push(r):
    """A soccer 'to win' pick that drew. In the real 3-way market a 'to win' bet
    LOSES on a draw, so by default (Dec 2026) draws count as losses — treating
    them as pushes excluded ~1 in 4 results and showed a 71% hit rate nobody
    could actually bet. SOCCER_DRAW_PUSH=1 restores the old draw-no-bet view."""
    if os.environ.get("SOCCER_DRAW_PUSH", "0") != "1":
        return False
    return (getattr(r, "sport", None) == "soccer"
            and str(getattr(r, "actual", "")) == "draw"
            and str(getattr(r, "predicted", "")) in ("home", "away"))


def _is_push(r):
    """True if a settled pick is a PUSH (no win, no loss): a soccer 'to win' pick
    that drew, OR any match recorded as canceled/walkover/abandoned. Pushes are
    excluded from W/L, units, ROI and CLV, and they void a parlay leg (the slip
    pays on its remaining legs)."""
    if _is_soccer_push(r):
        return True
    return str(getattr(r, "actual", "")).strip().lower() in (
        "canceled", "cancelled", "push", "void", "walkover", "abandoned",
        "postponed", "suspended", "ppd")


STALE_TENNIS_HOURS = int(os.environ.get("TENNIS_STALE_HOURS", "48"))


def _reinfer_tennis_surfaces():
    """Correct stored tennis surfaces for upcoming matches (and re-run their
    predictions on the corrected surface). Fixes stale/wrong values, e.g. clay
    ITF events that were mislabeled grass before the surface-logic fix."""
    try:
        from apitennis import _infer_surface
    except Exception:
        return
    try:
        with SessionLocal() as db:
            now = dt.datetime.now()
            rows = (db.query(Match, Prediction)
                      .outerjoin(Prediction, Prediction.match_id == Match.id)
                      .filter(Match.scheduled >= now - dt.timedelta(hours=18))
                      .all())
            changed = 0
            for m, pred in rows:
                if not m.tournament:
                    continue
                new = _infer_surface(m.tournament, m.tier, m.scheduled)
                if not new or new == m.surface:
                    continue
                m.surface = new
                changed += 1
                if pred is not None and engine is not None:
                    try:
                        res = engine.predict_feed(m.player_a, m.player_b, new)
                        if res and res[0] is not None:
                            pred.prob_a = res[0]
                            if len(res) > 1 and res[1]:
                                pred.confidence = res[1]
                    except Exception:
                        pass
            if changed:
                db.commit()
                print(f"[surface] corrected {changed} tennis surfaces + re-predicted")
    except Exception as e:
        print(f"[surface] reinfer failed: {e}")


def _settle_stale_tennis(hours=None):
    """A tennis match that never reached 'finished' but whose start time is well
    past (canceled / walkover / postponed / abandoned) settles as a PUSH, so single
    bets and parlay legs stop hanging in 'pending' forever. Also mops up any
    finished-but-unrecorded matches in the same window."""
    from models import PickResult
    now = dt.datetime.now()
    cutoff = now - dt.timedelta(hours=(hours or STALE_TENNIS_HOURS))
    lo = now - dt.timedelta(days=14)
    pushed = 0
    try:
        with SessionLocal() as db:
            have = {str(x.ref) for x in
                    db.query(PickResult).filter(PickResult.sport == "tennis").all()}
            stale = (db.query(Match)
                       .filter(Match.scheduled < cutoff, Match.scheduled >= lo)
                       .all())
            wrote = False
            _dayres = {}

            def _final(mm):
                """Definitive (status, winner) for a match, re-fetched per date and
                cached. Catches retirements the live feed dropped before recording."""
                try:
                    day = mm.scheduled.date() if hasattr(mm.scheduled, "date") else mm.scheduled
                    k = str(day)
                    if k not in _dayres:
                        _dayres[k] = provider.final_results(day) or {}
                    return _dayres[k].get(str(mm.provider_match_id))
                except Exception:
                    return None

            # 1) settle newly-stale tracked picks, re-fetch the real result before voiding
            for m in stale:
                if str(m.id) in have:
                    continue
                row = _match_row(db, m)
                pw = row.get("predicted_winner")
                if not pw:
                    continue                       # not a tracked pick
                sc = row.get("score") or {}
                winner = sc.get("winner") if row.get("status") == "finished" else None
                if winner not in ("a", "b"):
                    fr = _final(m)                 # definitive result (catches retirements)
                    if fr and fr[0] == "finished" and fr[1] in ("a", "b"):
                        winner = fr[1]
                if winner in ("a", "b"):
                    _record_result(db, "tennis", m.id, pw, winner)
                else:
                    _record_result(db, "tennis", m.id, pw, "canceled")
                    pushed += 1
                wrote = True

            # 2) fix ALREADY-voided tennis picks: a retirement the feed reported late
            #    should flip from void to a real win/loss, restoring units/ROI.
            try:
                voids = (db.query(PickResult)
                           .filter(PickResult.sport == "tennis",
                                   PickResult.actual.in_(["canceled", "cancelled", "void"]))
                           .all())
                recent = {str(mm.id): mm for mm in
                          db.query(Match).filter(Match.scheduled >= lo).all()}
                for pr in voids:
                    m = recent.get(str(pr.ref))
                    if not m:
                        continue
                    fr = _final(m)
                    if fr and fr[0] == "finished" and fr[1] in ("a", "b"):
                        pw = getattr(pr, "predicted", None) or (_match_row(db, m) or {}).get("predicted_winner")
                        if pw not in ("a", "b"):
                            continue
                        db.delete(pr)
                        db.commit()
                        _recorded_refs.discard(("tennis", str(pr.ref)))
                        _record_result(db, "tennis", m.id, pw, fr[1])
                        wrote = True
            except Exception as _ve:
                print(f"[stale-tennis] void re-check failed: {_ve}")

            if wrote:
                db.commit()
    except Exception as e:
        print(f"[stale-tennis] settle failed: {e}")
    return pushed


def _capper_pick_won(pick_text, match_text, actual):
    """Did this capper pick win? Handles BOTH result conventions in the results
    log: actual='home'/'away' (team sports; match reads 'Away @ Home') and
    actual=<name> (tennis and similar). Returns True/False, or None when it
    can't be determined — callers leave those pending rather than guess."""
    a = str(actual or "").strip().lower()
    p = (pick_text or "").lower()
    m = (match_text or "")
    if not a:
        return None
    if a in ("home", "away"):
        if "@" not in m:
            return None
        away, home = m.split("@", 1)
        away, home = away.strip().lower(), home.strip().lower()
        picked_home = bool(home) and home in p
        picked_away = bool(away) and away in p
        if picked_home and not picked_away:
            return a == "home"
        if picked_away and not picked_home:
            return a == "away"
        return None                      # ambiguous — don't guess
    return a in p                        # name-based result


def _capper_side_of(match, pick):
    """Which side ('home'|'away') a capper pick sits on, by token overlap between
    the pick's team words and each side of 'Away @ Home'. None if ambiguous. Uses
    the SAME token logic capture uses to place the side, so the two always agree."""
    import re as _re
    parts = _re.split(r"\s+@\s+|\s+vs\.?\s+", match or "")
    if len(parts) != 2:
        return None
    away_nm, home_nm = parts[0].strip(), parts[1].strip()

    def _toks(s):
        return set(w for w in _re.sub(r"[^a-z ]", " ", (s or "").lower()).split() if len(w) > 2)
    pset, hset, aset = _toks(pick), _toks(home_nm), _toks(away_nm)
    hh, ah = len(pset & hset), len(pset & aset)
    if hh > ah:
        return "home"
    if ah > hh:
        return "away"
    return None


def _capper_settle_units(r, won):
    """Set status + units on r for a decided win/loss at its captured odds."""
    stake = r.stake_units or 1.0
    odds = r.market_odds
    r.status = "win" if won else "loss"
    if not won:
        r.units_pl = -stake
    elif odds is None:
        r.units_pl = stake
    elif odds > 0:
        r.units_pl = stake * (odds / 100.0)
    else:
        r.units_pl = stake * (100.0 / abs(odds))
    r.graded_at = dt.datetime.now()


def _capper_line_result(r):
    """Grade a total (over/under) against the final score persisted in game_store.
    Returns 'win' | 'loss' | 'push', or None if the score isn't available yet
    (leave the pick pending). Spread grading slots in here once spread capture
    ships; for now only totals are produced."""
    if r.line is None:
        return None
    try:
        import game_store
        sc = game_store.game_final_score(r.sport, r.ref, r.event_date)
    except Exception:
        sc = None
    if not sc:
        return None
    home, away = sc
    mtype = (getattr(r, "market_type", None) or "ml").lower()
    if mtype == "total":
        combined = home + away
        side = (r.pick or "").lower()
        if "over" in side:
            over = True
        elif "under" in side:
            over = False
        else:
            return None
        if combined == r.line:
            return "push"
        hit = (combined > r.line) if over else (combined < r.line)
        return "win" if hit else "loss"
    if mtype == "spread":
        which = _capper_side_of(r.match, r.pick)
        if which is None:
            return None
        margin = (home - away) if which == "home" else (away - home)
        adj = margin + r.line          # r.line is signed from the picked side's view
        if adj == 0:
            return "push"
        return "win" if adj > 0 else "loss"
    return None


def _capper_apply_result(r, actual):
    """Set status/units on a CapperPick from a settled result. Returns True if
    graded, False if it stays pending. Moneyline grades off the settled winner
    (`actual`); totals/spreads grade off the final score in game_store."""
    a = str(actual or "").strip().lower()
    if a in ("canceled", "cancelled", "void", "draw", "push"):
        r.status, r.units_pl = "push", 0.0
        r.graded_at = dt.datetime.now()
        return True
    mtype = (getattr(r, "market_type", None) or "ml").lower()
    if mtype in ("total", "spread"):
        outcome = _capper_line_result(r)
        if outcome is None:
            return False                 # score not persisted yet — stay pending
        if outcome == "push":
            r.status, r.units_pl = "push", 0.0
            r.graded_at = dt.datetime.now()
            return True
        _capper_settle_units(r, outcome == "win")
        return True
    won = _capper_pick_won(r.pick, r.match, actual)
    if won is None:
        return False                     # undecidable — leave pending
    _capper_settle_units(r, won)
    return True


def _catchup_grade_cappers():
    """Grade pending capper picks whose game was ALREADY settled.

    _grade_capper_picks only fires when a game settles. If a pick was tracked
    after its game had already been graded (or the grading code shipped later),
    that moment has passed and the pick would sit pending forever. This sweeps
    pending picks and grades them from the stored PickResult. Cheap — the table
    is small and we only look at pending rows."""
    from models import CapperPick, PickResult
    graded = 0
    try:
        with SessionLocal() as db:
            pend = (db.query(CapperPick)
                      .filter(CapperPick.status == "pending",
                              CapperPick.ref.isnot(None)).all())
            if not pend:
                return 0
            for r in pend:
                pr = (db.query(PickResult)
                        .filter_by(sport=r.sport, ref=str(r.ref)).first())
                if not pr or pr.actual is None:
                    continue          # game not settled yet — leave pending
                if _capper_apply_result(r, pr.actual):
                    graded += 1
            if graded:
                db.commit()
                print(f"[capper] catch-up graded {graded} pick(s)")
    except Exception as e:
        print(f"[capper] catch-up grading failed: {e}")
    return graded


# --- capper endpoints live in capper_routes.py (extracted to keep main.py small) ---


def _grade_capper_picks(db, sport, ref, actual):
    """Grade every pending capper pick on this game. Called from _record_result,
    so cappers settle at the same moment the model's own pick does — same result
    data, same timing. Wrapped by the caller so it can never break settling."""
    from models import CapperPick
    ref_s = str(ref)
    actual_s = str(actual).strip()
    rows = (db.query(CapperPick)
              .filter(CapperPick.sport == sport,
                      CapperPick.ref == ref_s,
                      CapperPick.status == "pending").all())
    if not rows:
        return
    # draws / cancellations void the bet (stake returned, no P&L)
    n = 0
    for r in rows:
        if _capper_apply_result(r, actual_s):
            n += 1
    if n:
        print(f"[capper] graded {n} pick(s) on {sport}:{ref_s} -> {actual_s}")


def _record_result(db, sport, ref, predicted, actual):
    """Upsert a settled pick into the results log (no-op if already recorded).
    If we captured a market line for this pick, store taken (open) and close
    (last-seen) odds so the performance metrics can compute units/ROI/CLV."""
    from models import PickResult, OddsSnapshot
    ref = str(ref)
    # Grade any member-tracked picks on this game (independent of whether the
    # model's own result was already recorded). Never allowed to break settling.
    try:
        _grade_capper_picks(db, sport, ref, actual)
    except Exception as e:
        print(f"[capper] grading failed for {sport}:{ref}: {e}")
    memo = (sport, ref)
    if memo in _recorded_refs:
        return
    exists = db.query(PickResult).filter_by(sport=sport, ref=ref).first()
    if exists:
        _recorded_refs.add(memo)
        return
    # Grade the PRE-GAME pick when we have it. A side recomputed now (after the
    # final) can lean on post-game records/ratings that already contain this
    # result — the look-ahead that inflated the UFC record.
    lock = _pregame(db, sport, ref)
    if lock is not None and lock.side and str(actual) not in ("canceled", "cancelled"):
        predicted = lock.side
    taken = close = None
    snap = None
    try:
        snap = db.query(OddsSnapshot).filter_by(sport=sport, ref=ref).first()
        if snap and (not getattr(snap, "side", None) or str(snap.side) == str(predicted)):
            taken = snap.open_odds     # only price a pick at its OWN side's odds
            close = snap.last_odds
    except Exception:
        pass
    prob = (snap.prob if snap is not None and getattr(snap, "prob", None) is not None
            and taken is not None else None)
    if prob is None and lock is not None and lock.prob is not None:
        prob = float(lock.prob)
    if prob is None:
        prob = _lookup_locked_prob(db, sport, ref)
    subcat = snap.subcat if snap is not None and getattr(snap, "subcat", None) is not None else None
    db.add(PickResult(sport=sport, ref=ref, settled_date=dt.datetime.now(),
                      predicted=str(predicted), actual=str(actual),
                      correct=(str(predicted) == str(actual)),
                      taken_odds=taken, close_odds=close, prob=prob, subcat=subcat))
    _recorded_refs.add(memo)


def _lookup_locked_prob(db, sport, ref):
    """Find the model probability this pick was shown with, from the locked daily
    sets. Lets the settled record carry the prob so we can tell which picks were
    real +edge wagers vs no-edge chalk. Bounded to recent sets for speed."""
    import json
    from models import LockedPickSet
    try:
        cutoff = dt.datetime.now() - dt.timedelta(days=21)
        for row in db.query(LockedPickSet).filter(LockedPickSet.pick_date >= cutoff).all():
            for p in json.loads(row.payload):
                if (p.get("sport") == sport and str(p.get("id")) == str(ref)
                        and p.get("prob") is not None):
                    return float(p["prob"])
    except Exception:
        pass
    return None


def _tennis_odds_for(pmid, player_a, player_b):
    """Best Home/Away decimals for ONE match, fetched per-match from api-tennis
    (get_odds is per-match, keyed by event id), with the first value aligned to
    player_a. api-tennis Home == first player == player_a, so alignment holds by
    construction; we double-check by name when the feed carries them. Returns
    (None, None) if no odds are posted for this match yet."""
    prov = globals().get("provider")
    if prov is None or not hasattr(prov, "get_odds") or not pmid:
        return None, None
    try:
        from odds_api import _norm
        book = prov.get_odds(match_key=pmid)   # {pmid: {...}}, cached per match
        od = (book or {}).get(str(pmid))
        if not od:
            # Fallback to the whole-day feed, which reliably carries ITF / lower-tier
            # events that the per-match endpoint often omits. Cached -> one call.
            import datetime as _dt
            day = prov.get_odds(day=_dt.date.today()) or {}
            od = day.get(str(pmid))
        if not od:
            return None, None
        f, s = od.get("first"), od.get("second")
        if f and s and _norm(f) == _norm(player_b) and _norm(s) == _norm(player_a):
            return od["b"], od["a"]            # feed listed them flipped
        return od["a"], od["b"]
    except Exception:
        return None, None


def _attach_tennis_market(p, book=None):
    """Attach api-tennis market odds + de-vigged edge to a tennis pick. The price
    is aligned by matching the pick's NAME against the odds feed's own player
    names (not by list position, which can differ from the board order and was
    handing the pick the OPPONENT's price — a favorite showing +1176). Settlement
    side stays in board order so grading is unaffected.

    Pass `book` (the whole day's get_odds(day=...) result) to look the match up
    locally instead of making a per-match API call — this is how the background
    warmer prices the entire slate (ITF included) in ONE request."""
    from clv import american_to_prob
    from odds_api import _norm
    names = [n.strip() for n in p.get("match", "").split(" vs ")]
    if len(names) != 2:
        return
    pmid = p.get("pmid")
    prov = globals().get("provider")
    if not pmid or prov is None or not hasattr(prov, "get_odds"):
        return
    try:
        if book is not None:
            od = book.get(str(pmid))
        else:
            od = (prov.get_odds(match_key=pmid) or {}).get(str(pmid))
            if not od:
                # ITF / lower-tier events are often absent from the per-match
                # endpoint but present in the day feed (cached, one call).
                import datetime as _dt
                od = (prov.get_odds(day=_dt.date.today()) or {}).get(str(pmid))
    except Exception:
        return
    if not od:
        return
    da, db = od.get("a"), od.get("b")          # 'a' aligns to feed 'first', 'b' to 'second'
    if not (da and db):
        return
    f, s = od.get("first"), od.get("second")

    def _same(x, y):
        x, y = _norm(x or ""), _norm(y or "")
        if not x or not y:
            return False
        return x == y or (x.split()[-1] == y.split()[-1])

    pick = p.get("pick", "").replace(" to win", "").strip()
    # Price alignment: prefer the odds feed's own names; fall back to board order.
    if _same(pick, f):
        dec, used = da, "a"
    elif _same(pick, s):
        dec, used = db, "b"
    elif _same(pick, names[0]):
        dec, used = da, "a"
    elif _same(pick, names[1]):
        dec, used = db, "b"
    else:
        return                                  # can't align confidently -> keep fair odds only
    other = db if used == "a" else da
    # Backstop: a model favorite handed a big-longshot price while the opponent is
    # a heavy favorite means the alignment is still wrong -> take the short side.
    if (p.get("prob") or 0) >= 0.55 and dec >= 4.0 and other <= 1.5:
        dec = other
    am = _dec_to_amer(dec)
    if am is None:
        return
    p["market_odds"] = am
    # Honest edge: calibrated model prob vs the DE-VIGGED market (both sides known
    # here, so we can strip the overround instead of comparing to a vig-inflated
    # single-side price).
    try:
        from calibrate import calibrate as _calib
        cprob = _calib("tennis", p.get("prob"))
        ia, ib = 1.0 / dec, 1.0 / other
        devig = ia / (ia + ib) if (ia + ib) else None
        if cprob is not None and devig is not None:
            p["cal_prob"] = round(cprob, 3)
            p["edge_pct"] = round((cprob - devig) * 100, 1)
    except Exception:
        pass
    bside = "a" if _same(pick, names[0]) else "b"   # settlement stays in board order

    # WAGER GATE (not a model change). The pick, its price and its edge stay on
    # the board exactly as computed above; this only decides whether the pick is
    # allowed to become a TRACKED WAGER. See tennis_gate.py for the audit numbers
    # behind each rule. Skips are labelled, never silent.
    gate_reason = None
    try:
        import tennis_gate
        allowed, gate_reason = tennis_gate.check(
            edge_pct=p.get("edge_pct"), market_odds=am,
            ref=p.get("id"), pick=p.get("pick"))
        if not allowed:
            p["wager_skipped"] = gate_reason
            p["wager_skip_text"] = tennis_gate.REASON_TEXT.get(gate_reason, gate_reason)
    except Exception as _ge:
        print(f"[tennis_gate] not applied: {_ge}")   # fail open, never lose the board
        gate_reason = None

    _snapshot_odds("tennis", str(p["id"]), bside, am, prob=p.get("prob"),
                   subcat=p.get("tier"), gate=gate_reason)


@app.get("/api/tennis/gate-diag")
def tennis_gate_diag():
    """What the wager gate is doing right now: live env config, allow/skip counts
    since the last restart, and a sample of recent skips with their reason."""
    try:
        import tennis_gate
        return tennis_gate.stats()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


@app.get("/api/mlb/games")
def mlb_games(date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from mlb_provider import get_games
        games = get_games(target)
    except Exception as e:
        print(f"[mlb] games failed: {e}")
        return []
    try:
        import injuries
        for g in games:
            if g.get("status") != "finished":
                injuries.game_adjust("mlb", g)
    except Exception as e:
        print(f"[mlb] injuries skipped: {e}")
    games = _attach_odds("mlb", games)
    try:
        with SessionLocal() as db:
            wrote = False
            for g in games:
                if g.get("status") == "finished" and g.get("winner") in ("home", "away"):
                    predicted = "home" if g["prob_home"] >= 0.5 else "away"
                    _record_result(db, "mlb", g["id"], predicted, g["winner"])
                    wrote = True
                elif g.get("status") == "postponed":
                    # clear any bogus result a prior postponed-as-finished bug recorded
                    from models import PickResult
                    if db.query(PickResult).filter_by(sport="mlb", ref=str(g["id"])).delete():
                        wrote = True
            if wrote:
                db.commit()
    except Exception as e:
        print(f"[accuracy] mlb log skipped: {e}")
    return games


@app.get("/api/mlb/regrade")
def mlb_regrade(confirm: str = "", days: int = 4):
    """Re-sweep recent MLB days: records finished games and voids any bogus result
    a postponed/cancelled game left behind. Use to clear a postponed game (e.g. a
    rain-out) that was wrongly marked a loss."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to re-grade recent MLB days"})
    today = dt.date.today()
    swept = []
    for off in range(0, max(1, days)):
        d = (today - dt.timedelta(days=off)).isoformat()
        try:
            mlb_games(d)
            swept.append(d)
        except Exception as e:
            swept.append(f"{d}: {type(e).__name__}")
    return JSONResponse({"reswept": swept, "note": "postponed games voided, finished re-recorded"},
                        headers={"Cache-Control": "no-store"})


def _mlb_writeup(g):
    fav_home = g["prob_home"] >= 0.5
    fav = g["home"] if fav_home else g["away"]
    dog = g["away"] if fav_home else g["home"]
    favp = round((g["prob_home"] if fav_home else 1 - g["prob_home"]) * 100)
    s = [f"The model favors {fav['name']} at {favp}% to win at home."
         if fav_home else
         f"The model favors {fav['name']} at {favp}% on the road."]
    fs, ds = fav["starter"], dog["starter"]
    if fs.get("era") is not None and ds.get("era") is not None:
        s.append(f"On the mound: {fs['name']} ({fs['era']:.2f} ERA) versus "
                 f"{ds['name']} ({ds['era']:.2f} ERA).")
    elif fs.get("name") or ds.get("name"):
        s.append(f"Probables: {fs.get('name','TBD')} vs {ds.get('name','TBD')}.")
    if g.get("park_factor") and abs(g["park_factor"] - 1.0) >= 0.04:
        env = "hitter-friendly" if g["park_factor"] > 1 else "pitcher-friendly"
        s.append(f"{g.get('venue','The park')} plays {env} (park factor {g['park_factor']:.2f}).")
    if g.get("weather"):
        s.append(f"Conditions: {g['weather']}.")
    s.append(f"Projected runs: {g['exp_runs_home']} (home) to {g['exp_runs_away']} (away). "
             f"Confidence is {g['confidence']}.")
    return " ".join(s)


_MLB_AI_PROMPT = """You are a baseball analyst writing a short MLB game preview.
Write 2-3 tight paragraphs on why the model favors the pick. Use ONLY these facts; do not
invent any stat, injury, or result. Cover the projected runs, starting pitching matchup,
bullpen, park and weather. Natural prose, no markdown.

FACTS:
{facts}
"""


def _mlb_analysis(g):
    base = _mlb_writeup(g)
    if LLM_COMPLETE is None:
        return base
    import json as _j
    facts = {
        "favorite": g["home"]["name"] if g["prob_home"] >= 0.5 else g["away"]["name"],
        "home_team": g["home"]["name"], "away_team": g["away"]["name"],
        "home_win_pct": round(g["prob_home"] * 100), "away_win_pct": round((1 - g["prob_home"]) * 100),
        "proj_runs_home": g["exp_runs_home"], "proj_runs_away": g["exp_runs_away"],
        "home_starter": g["home"]["starter"], "away_starter": g["away"]["starter"],
        "home_bullpen_era": g["home"].get("bullpen_era"), "away_bullpen_era": g["away"].get("bullpen_era"),
        "park_factor": g.get("park_factor"), "venue": g.get("venue"), "weather": g.get("weather"),
        "confidence": g["confidence"],
    }
    try:
        text = LLM_COMPLETE(_MLB_AI_PROMPT.format(facts=_j.dumps(facts, indent=2))).strip()
        return text or base
    except Exception:
        return base


@app.get("/api/mlb/game/{game_id}")
def mlb_game(game_id: int, date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from mlb_provider import get_game
        g = get_game(target, game_id)
    except Exception as e:
        print(f"[mlb] game failed: {e}")
        g = None
    if not g:
        return {"error": "not found"}
    g = dict(g)
    g["analysis"] = _mlb_analysis(g)
    try:
        from betting import mlb_lines
        g["lines"] = mlb_lines(g["exp_runs_home"], g["exp_runs_away"])
    except Exception as e:
        print(f"[mlb] lines failed: {e}")
    g = _attach_odds_one("mlb", g)
    _attach_depth("mlb", g)
    return g


@app.get("/api/mlb/matchups/{game_id}")
def mlb_matchups(game_id: int, date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from mlb_provider import get_matchups
        return get_matchups(target, game_id)
    except Exception as e:
        print(f"[mlb] matchups failed: {e}")
        return {"error": "unavailable"}


@app.get("/api/mlb/injuries/{game_id}")
def mlb_injuries(game_id: int, date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from mlb_provider import get_game_injuries
        return get_game_injuries(target, game_id)
    except Exception as e:
        print(f"[mlb] injuries failed: {e}")
        return {"error": "unavailable"}


def _confidence_rank(conf):
    return {"high": 3, "medium": 2, "low": 1}.get(conf, 0)


_plays_cache = {}   # date -> (ts, plays)
_PLAYS_TTL = 120     # seconds; picks don't need to refetch every click


def _gather_plays(target: dt.date):
    """Collect candidate plays across sports for a day (cached to stay fast)."""
    import time as _t
    key = target.isoformat()
    c = _plays_cache.get(key)
    if c and _t.time() - c[0] < _PLAYS_TTL:
        return [dict(p) for p in c[1]]   # copy so callers can mutate freely
    plays = _gather_plays_uncached(target)
    _plays_cache[key] = (_t.time(), [dict(p) for p in plays])
    return plays


def _gather_plays_uncached(target: dt.date):
    plays = []
    # --- tennis (from DB) ---
    with SessionLocal() as db:
        rows = (db.query(Match, Prediction, LiveState)
                  .join(Prediction, Prediction.match_id == Match.id)
                  .outerjoin(LiveState, LiveState.match_id == Match.id)
                  .filter(Match.scheduled >= dt.datetime.combine(target, dt.time.min),
                          Match.scheduled <= dt.datetime.combine(target, dt.time.max))
                  .all())
        for m, pred, live in rows:
            if _is_tennis_team_event(m):
                continue
            if live and live.status == "finished":
                continue
            prob = max(pred.prob_a, 1 - pred.prob_a)
            pick = m.player_a if pred.prob_a >= 0.5 else m.player_b
            other = m.player_b if pred.prob_a >= 0.5 else m.player_a
            tctx = {"opponent": other, "round": m.round, "surface": m.surface,
                    "tournament": m.tournament, "weather": getattr(m, "weather", None),
                    "weather_effect": getattr(m, "weather_effect", None)}
            try:
                if engine is not None:
                    facts = engine.analysis_facts(m.player_a, m.player_b, m.surface or "Unknown")
                    tctx["rating_gap"] = facts.get("rating_gap")
                    tctx["edge_size"] = facts.get("edge_size")
                    tctx["surface_note"] = facts.get("surface_note")
            except Exception:
                pass
            tctx["surface_record"] = _surface_record_str(pick, m.surface)
            plays.append({
                "sport": "tennis", "id": m.id, "kind": "moneyline",
                "pmid": m.provider_match_id, "tier": m.tier,
                "match": f"{m.player_a} vs {m.player_b}", "tournament": m.tournament,
                "pick": f"{pick} to win", "prob": round(prob, 3),
                "confidence": getattr(pred, "confidence", "high"),
                "event_time": m.event_time, "surface": m.surface,
                "ctx": tctx,
                "score_key": prob + 0.05 * _confidence_rank(getattr(pred, "confidence", "high")),
            })
    # --- MLB (live from provider) ---
    if USE_REAL:
        try:
            from mlb_provider import get_games
            _mg = get_games(target)
            _lock_pregame("mlb", _mg)
            for g in _mg:
                if g["status"] == "finished":
                    continue
                prob = max(g["prob_home"], 1 - g["prob_home"])
                pick = g["home"]["name"] if g["prob_home"] >= 0.5 else g["away"]["name"]
                fav = g["home"] if g["prob_home"] >= 0.5 else g["away"]
                dog = g["away"] if g["prob_home"] >= 0.5 else g["home"]
                plays.append({
                    "sport": "mlb", "id": g["id"], "kind": "moneyline",
                    "match": f"{g['away']['name']} @ {g['home']['name']}",
                    "h2h": g.get("h2h"),
                    "tournament": g.get("venue", ""),
                    "pick": f"{pick} to win", "prob": round(prob, 3),
                    "confidence": g["confidence"], "event_time": g.get("event_time"),
                    "status": g.get("status"),
                    "ctx": {"exp_runs_fav": fav.get("exp_runs") if isinstance(fav, dict) else None,
                            "fav_starter": (fav.get("starter") or {}).get("name"),
                            "fav_era": (fav.get("starter") or {}).get("era"),
                            "exp_runs_home": g.get("exp_runs_home"), "exp_runs_away": g.get("exp_runs_away"),
                            "venue": g.get("venue"), "weather": g.get("weather")},
                    "score_key": prob + 0.05 * _confidence_rank(g["confidence"]),
                })
        except Exception as e:
            print(f"[picks] mlb gather failed: {e}")
    # --- team sports via the registry (nba, nfl, ncaabb, nhl) — one loop ---
    for _key in sports.GENERIC_TEAM_KEYS:
        _sp = sports.get(_key)
        try:
            _gl = _board_games(_key, target)
            _lock_pregame(_key, _gl)
            _atsmap = _ats_for_unpriced(_key, [x for x in _gl if x.get("status") != "finished"])
            _log_ats_plays(_key, _gl, picks=_atsmap)
            for g in _gl:
                if g.get("status") == "finished":
                    continue
                prob = max(g["prob_home"], 1 - g["prob_home"])
                pick = g["home"]["name"] if g["prob_home"] >= 0.5 else g["away"]["name"]
                fav = g["home"] if g["prob_home"] >= 0.5 else g["away"]
                dog = g["away"] if g["prob_home"] >= 0.5 else g["home"]
                plays.append({
                    "sport": _key, "id": g["id"], "kind": "moneyline",
                    "match": f"{g['away']['name']} @ {g['home']['name']}",
                    "h2h": g.get("h2h"),
                    "tournament": g.get("venue", ""),
                    "pick": f"{pick} to win", "prob": round(prob, 3),
                    "confidence": g["confidence"], "event_time": g.get("event_time"),
                    "status": g.get("status"),
                    "ctx": {"fav_record": fav.get("record"), "dog_record": dog.get("record"),
                            "exp_margin": g.get("exp_margin"), "fav_name": fav.get("name"),
                            "dog_name": dog.get("name"), "factors": g.get("factors"),
                            "avg_total": g.get("avg_total")},
                    "ats": _atsmap.get(str(g["id"])),
                    "injury_hold": g.get("injury_hold"),
                    "score_key": prob + 0.05 * _confidence_rank(g["confidence"]),
                })
        except Exception as e:
            print(f"[picks] {_key} gather failed: {e}")
    # --- soccer (all 15 leagues, live-today aggregate) ---
    try:
        import soccer_provider
        _sg = soccer_provider.get_today(target)
        _lock_pregame("soccer", _sg)
        for g in _sg:
            if g.get("status") == "finished":
                continue
            ph, pdw, pa = g["prob_home"], (g.get("prob_draw") or 0.0), g["prob_away"]
            probs = {"home": ph, "draw": pdw, "away": pa}
            side = max(probs, key=probs.get)
            prob = probs[side]
            od = g.get("odds") or {}
            if side == "home":
                pick = f"{g['home']['name']} to win"; opp = g["away"]["name"]
            elif side == "away":
                pick = f"{g['away']['name']} to win"; opp = g["home"]["name"]
            else:
                pick = "Draw"; opp = f"{g['away']['name']} / {g['home']['name']}"
            conf = "high" if prob >= 0.55 else "medium" if prob >= 0.42 else "low"
            plays.append({
                "sport": "soccer", "id": g["id"], "league": g["league"], "kind": "moneyline",
                "match": f"{g['away']['name']} @ {g['home']['name']}",
                "h2h": g.get("h2h"),
                "tournament": g.get("league_label", ""),
                "pick": pick, "prob": round(prob, 3),
                "confidence": conf, "event_time": g.get("event_time"),
                "status": g.get("status"),
                "ctx": {"pick_side": side, "opponent": opp,
                        "prob_home": g["prob_home"], "prob_draw": g.get("prob_draw"),
                        "prob_away": g["prob_away"],
                        "exp_goals_home": g.get("exp_goals_home"),
                        "exp_goals_away": g.get("exp_goals_away"),
                        "home_name": g["home"]["name"], "away_name": g["away"]["name"],
                        "home_record": g["home"].get("record"),
                        "away_record": g["away"].get("record"),
                        "league_label": g.get("league_label"), "venue": g.get("venue"),
                        "minute": g.get("minute"), "status": g["status"],
                        "score_home": g["score"]["home"], "score_away": g["score"]["away"],
                        "market_home": od.get("ml_home"), "market_draw": od.get("ml_draw"),
                        "market_away": od.get("ml_away")},
                "score_key": prob + 0.05 * _confidence_rank(conf),
            })
            # The model can also call the DRAW as a bet: when it rates the draw
            # well above the market's no-vig draw price. Separate entry (kind
            # "draw") so the 3-way pick above keeps its own record.
            try:
                mh, md, ma = od.get("ml_home"), od.get("ml_draw"), od.get("ml_away")
                if side != "draw" and None not in (mh, md, ma) and g.get("status") != "live":
                    from clv import american_to_prob as _a2p
                    ih, idr, ia = _a2p(mh), _a2p(md), _a2p(ma)
                    tot = (ih or 0) + (idr or 0) + (ia or 0)
                    if tot and idr and (pdw - idr / tot) * 100 >= SOCCER_DRAW_MIN_EDGE:
                        d = dict(plays[-1])
                        d["ctx"] = dict(d["ctx"], pick_side="draw",
                                        opponent=f"{g['away']['name']} / {g['home']['name']}")
                        d.update({"kind": "draw", "pick": "Draw", "prob": round(pdw, 3),
                                  "confidence": "low", "score_key": pdw - 0.2,
                                  "draw_value": True})
                        plays.append(d)
            except Exception:
                pass
    except Exception as e:
        print(f"[picks] soccer gather failed: {e}")
    # --- UFC: fighter model stacked on the price; bouts on this (Central) day ---
    try:
        plays.extend(_ufc_plays(target))
    except Exception as e:
        print(f"[picks] ufc gather failed: {e}")
    plays.sort(key=lambda p: -p["score_key"])
    return plays


def _board_games(key, target):
    """The exact games the board shows for this sport and day: same injury,
    rest, neutral-site and market adjustments and the same spread pick. Plays
    are built from these so a posted side and probability always match the
    board (Dec 2026: NHL plays came from the raw model while the board showed
    the adjusted one, so the two could pick opposite teams)."""
    try:
        r = team_games(key, target.isoformat())
        if hasattr(r, "body"):
            r = json.loads(r.body)
        if isinstance(r, dict):
            r = r.get("games") or []
        if isinstance(r, list) and r:
            return r
    except Exception as e:
        print(f"[picks] {key} board games failed, using raw provider: {e}")
    return sports.get(key).games(target) or []


def _ct_date_of(iso):
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(ZoneInfo("America/Chicago")).date()
    except Exception:
        return None


def _ufc_plays(target):
    """Play candidates for a UFC card on `target`: each priced bout, on the side
    the stacked (fighter model + market) number likes better than the price."""
    import ufc_provider
    from clv import american_to_prob
    games = [g for g in (ufc_provider.get_games(target) or [])
             if _ct_date_of(g.get("kickoff_iso")) == target]
    if not games:
        return []
    _attach_odds("ufc", games)
    out = []
    for g in games:
        if str(g.get("status") or "").lower() not in _PRE_STATES:
            continue
        o = g.get("odds") or {}
        if o.get("ml_home") is None or o.get("ml_away") is None:
            continue
        ih, ia = american_to_prob(o["ml_home"]), american_to_prob(o["ml_away"])
        if not ih or not ia:
            continue
        ph = float(g["prob_home"])
        side = "home" if (ph - ih) >= ((1 - ph) - ia) else "away"
        me, op = (g["home"], g["away"]) if side == "home" else (g["away"], g["home"])
        p_side = ph if side == "home" else 1 - ph
        mo = o["ml_home"] if side == "home" else o["ml_away"]
        imp = ih if side == "home" else ia
        pf, pm = g.get("prob_home_model"), g.get("prob_home_market")
        m = g.get("model") or {}
        out.append({
            "sport": "ufc", "id": g["id"], "kind": "moneyline",
            "match": f"{g['away']['name']} vs {g['home']['name']}",
            "tournament": " · ".join(x for x in (g.get("event_label"), g.get("weight_class")) if x),
            "pick": f"{me['name']} to win", "pick_side": side,
            "prob": round(p_side, 3), "confidence": g.get("confidence") or "low",
            "event_time": g.get("event_time"),
            "market_odds": mo, "edge_pct": round((p_side - imp) * 100, 1),
            "ml_blended": g.get("ml_blended"),
            "ctx": {"pick_side": side, "opponent": op["name"], "fighter": me["name"],
                    "p_model": (None if pf is None else round(pf if side == "home" else 1 - pf, 3)),
                    "p_market": (None if pm is None else round(pm if side == "home" else 1 - pm, 3)),
                    "reasons": [r for r in (m.get("reasons") or [])],
                    "me": m.get(side) or {}, "op": m.get("away" if side == "home" else "home") or {},
                    "weight_class": g.get("weight_class"), "is_main": g.get("is_main"),
                    "event": g.get("event_label"), "record_me": me.get("record"),
                    "record_op": op.get("record")},
            "score_key": p_side + (0.2 if g.get("ml_blended") == "stack" else 0),
        })
    return out


def _enrich_odds(p):
    """Attach the model's fair odds (always) and, if available, the market line
    and CLV for this pick. Honest: fair odds are derived from the model's own
    probability; market odds come from the configured odds source if any."""
    from clv import american_to_prob
    from calibrate import calibrate as _calib
    prob = p.get("prob")
    if p.get("kind") == "spread" and prob:
        # Spread play: priced at the standard -110 (the ATS record's assumption).
        # The ML calibration curve doesn't apply to cover probabilities.
        p["cal_prob"] = round(prob, 3)
        p["fair_odds"] = (-round(100 * prob / (1 - prob)) if prob >= 0.5
                          else round(100 * (1 - prob) / prob))
        p["market_odds"] = -110
        p["edge_pct"] = round((prob - ATS_BREAKEVEN) * 100, 1)
        return p
    if p.get("kind") == "draw":
        cprob = prob                 # draw prob is already calibrated in soccer_provider
    else:
        cprob = _calib(p["sport"], prob) if prob else None   # honest, overconfidence-corrected
    if cprob is not None:
        p["cal_prob"] = round(cprob, 3)
    if prob:
        # fair American odds from model probability (no vig)
        if prob >= 0.5:
            fair = -round(100 * prob / (1 - prob))
        else:
            fair = round(100 * (1 - prob) / prob)
        p["fair_odds"] = fair
    # soccer: ESPN 3-way moneylines (carried in ctx) -> market price + de-vigged edge
    if p["sport"] == "soccer":
        sctx = p.get("ctx") or {}
        mh, md, ma = sctx.get("market_home"), sctx.get("market_draw"), sctx.get("market_away")
        side = sctx.get("pick_side")
        pick_ml = md if side == "draw" else mh if side == "home" else ma
        if pick_ml is not None:
            p["market_odds"] = pick_ml
            ih = american_to_prob(mh) if mh is not None else None
            idr = american_to_prob(md) if md is not None else None
            ia = american_to_prob(ma) if ma is not None else None
            tot = sum(x for x in (ih, idr, ia) if x is not None)
            side_imp = idr if side == "draw" else ih if side == "home" else ia
            if tot and side_imp is not None and cprob is not None:
                p["edge_pct"] = round((cprob - side_imp / tot) * 100, 1)
        # market odds: team sports via snapshot, tennis via per-tournament feed
    try:
        # The board snapshots whichever source priced the game — The Odds API OR
        # the free SGO fallback. Reading was previously gated on
        # odds_api.enabled(), so when only SGO was configured the snapshot
        # existed but was never read back and /track showed "— ". Read the
        # snapshot for any snapshotted team sport, whatever wrote it.
        if p["sport"] in ("mlb", "nba", "nfl", "wnba", "nhl", "ncaabb", "ncaab", "ncaaf"):
            from models import OddsSnapshot
            with SessionLocal() as db:
                snap = db.query(OddsSnapshot).filter_by(sport=p["sport"], ref=str(p["id"])).first()
            if snap and snap.last_odds is not None:
                p["market_odds"] = snap.last_odds
                mp = american_to_prob(snap.last_odds)
                if cprob is not None and mp is not None:
                    p["edge_pct"] = round((cprob - mp) * 100, 1)
            elif p.get("market_odds") is None:
                # No snapshot yet — the board hasn't been rendered for this game,
                # which is the common case for a /track lookup. Do a live, free,
                # cached SGO read so the tracked price isn't blank. Picks the
                # price for the MODEL's side (matching how the snapshot behaves).
                try:
                    import sgo_api
                    m = (p.get("match") or "")
                    parts = re.split(r"\s+@\s+|\s+vs\.?\s+", m)
                    if len(parts) == 2:
                        away_nm, home_nm = parts[0].strip(), parts[1].strip()
                        # Which side did the model pick? The pick label may be a
                        # bare team name OR "<Team> to win", so strip the suffix
                        # and match on team-name tokens (the last word is often
                        # "win", which matches neither side — the old bug).
                        pk = re.sub(r"\s+to\s+win\s*$", "", (p.get("pick") or ""),
                                    flags=re.I).strip().lower()

                        def _toks(s):
                            return set(w for w in re.sub(r"[^a-z ]", " ", (s or "").lower()).split()
                                       if len(w) > 2)
                        pset, hset, aset = _toks(pk), _toks(home_nm), _toks(away_nm)
                        hh, ah = len(pset & hset), len(pset & aset)
                        if hh > ah:
                            side = "home"
                        elif ah > hh:
                            side = "away"
                        else:
                            side = "home" if (p.get("prob") or 0) >= 0.5 else "away"

                        mo = None
                        # (a) free SGO read
                        if sgo_api.available():
                            so = sgo_api.get_game_odds(p["sport"], home_nm, away_nm)
                            if so:
                                mo = so.get("ml_home") if side == "home" else so.get("ml_away")
                        # (b) The Odds API, if SGO missed and this league is covered
                        if mo is None:
                            try:
                                import odds_api
                                if odds_api.enabled() and p["sport"] in getattr(odds_api, "SPORT_KEY", {}):
                                    book = odds_api.get_odds(p["sport"]) or {}
                                    key = odds_api._norm(home_nm) + "|" + odds_api._norm(away_nm)
                                    o = book.get(key)
                                    if o:
                                        mo = o.get("ml_home") if side == "home" else o.get("ml_away")
                            except Exception:
                                pass
                        if mo is not None:
                            p["market_odds"] = mo
                            mp = american_to_prob(mo)
                            if cprob is not None and mp is not None:
                                p["edge_pct"] = round((cprob - mp) * 100, 1)
                except Exception:
                    pass
    except Exception:
        pass
    # tennis market odds come from api-tennis (included in the plan), not the
    # Odds API — keeps Odds API credits for the team sports + soccer.
    if p["sport"] == "tennis":
        try:
            _attach_tennis_market(p)
        except Exception:
            pass
    # Line movement (opening -> current) relative to OUR pick, from the saved
    # snapshot. Honest: this is real movement vs the side we're on, not a public
    # bet-% reverse-line-movement signal (no free feed carries bet %).
    try:
        from models import OddsSnapshot
        with SessionLocal() as db:
            snap = db.query(OddsSnapshot).filter_by(sport=p["sport"], ref=str(p["id"])).first()
        if (snap and snap.open_odds is not None and snap.last_odds is not None
                and snap.open_odds != snap.last_odds
                and (not p.get("pick_side") or not snap.side or snap.side == p["pick_side"])):
            op = american_to_prob(snap.open_odds)
            lp = american_to_prob(snap.last_odds)
            if op is not None and lp is not None:
                d = round((lp - op) * 100, 1)   # +: implied prob rose on our side
                if abs(d) >= 0.5:
                    p["line_move"] = {"open": snap.open_odds, "now": snap.last_odds,
                                      "delta_pct": d, "toward": d > 0}
    except Exception:
        pass
    # Sports where the market has out-predicted the model (NHL, UFC) are shown
    # on the board blended toward the market price; price the PLAY on that same
    # blended number, or a play can post an "edge" the board itself doesn't show.
    try:
        w = ML_MARKET_BLEND.get(p["sport"])
        mo = p.get("market_odds")
        if (w and p["sport"] != "ufc" and p.get("kind") not in ("spread", "draw") and not p.get("ml_blended")
                and mo is not None and prob):
            mimp = american_to_prob(mo)
            if mimp:
                mnv = max(0.01, min(0.99, mimp / 1.045))      # this side, margin removed
                bl = w * mnv + (1 - w) * float(prob)
                cb = _calib(p["sport"], bl) if bl >= 0.5 else 1 - _calib(p["sport"], 1 - bl)
                p["prob_model"] = round(float(prob), 3)
                p["prob"] = round(bl, 3)
                p["cal_prob"] = round(cb, 3)
                p["edge_pct"] = round((cb - mimp) * 100, 1)
                p["fair_odds"] = (-round(100 * cb / (1 - cb)) if cb >= 0.5
                                  else round(100 * (1 - cb) / cb))
                p["ml_blended"] = w
    except Exception:
        pass


def _amer_to_dec(a):
    a = float(a)
    return 1 + (a / 100 if a > 0 else 100 / (-a))


def _dec_to_amer(d):
    if d <= 1:
        return None
    return round((d - 1) * 100) if d >= 2 else -round(100 / (d - 1))


STAKE_BY_LEGS = {2: 1.0, 3: 0.75, 4: 0.5}
# Skip parlay legs that are heavier favorites than this (American). Stacking
# -1400 chalk yields a -700 two-leg with no value; this keeps real payouts.
PARLAY_LEG_FLOOR = int(os.environ.get("PARLAY_MIN_LEG_ODDS", "-350"))


def _build_parlays(target):
    """Build (but do NOT persist) the day's parlays from the best plays."""
    try:
        plays = [dict(p) for p in _gather_plays(target)]
        plays = [p for p in plays if _as_spread_play(p)]   # spreads for football/hoops
    except Exception as e:
        print(f"[parlays] gather failed: {e}")
        return []
    cands = []
    for p in plays:
        try:
            _enrich_odds(p)
        except Exception:
            pass
        # Legs must be bettable value: a real market price and a positive edge
        # at it (Dec 2026: legs used to include model-priced, no-market chalk).
        if not _is_value_play(p) or p.get("kind") == "draw":
            continue
        prob = p.get("cal_prob") or p.get("prob")
        if prob is None or prob > 0.97:
            continue
        odds = p.get("market_odds")
        priced = "market"
        if odds is None:
            continue
        if int(odds) < PARLAY_LEG_FLOOR:
            continue                          # too chalky to add value
        edge = p.get("edge_pct")
        _ap = p.get("ats") or {}
        cands.append({
            "sport": p["sport"], "game_id": str(p.get("id")),
            "league": p.get("league"),
            "kind": "spread" if p.get("kind") == "spread" else "moneyline",
            "ats_side": _ap.get("side") if p.get("kind") == "spread" else None,
            "ats_line": _ap.get("line") if p.get("kind") == "spread" else None,
            "match": p.get("match", ""), "pick": p.get("pick", ""),
            "odds": int(odds), "prob": round(prob, 3),
            "edge": edge, "priced": priced, "event_time": p.get("event_time"),
            "_score": (edge if edge is not None else 0.0) + prob * 10,
        })
    if len(cands) < 2:
        return []

    def pick_legs(n, key, min_odds=None):
        chosen, seen = [], set()
        for c in sorted(cands, key=key, reverse=True):
            if c["game_id"] in seen:
                continue
            if min_odds is not None and c["odds"] < min_odds:
                continue
            chosen.append({k: v for k, v in c.items() if k != "_score"})
            seen.add(c["game_id"])
            if len(chosen) == n:
                break
        return chosen

    def make(legs, name, blurb):
        dec, prob = 1.0, 1.0
        any_model = False
        for L in legs:
            dec *= _amer_to_dec(L["odds"])
            prob *= L["prob"]
            if L["priced"] == "model":
                any_model = True
        n = len(legs)
        return {"name": name, "blurb": blurb, "legs": legs, "leg_count": n,
                "stake_units": STAKE_BY_LEGS.get(n, 0.5),
                "decimal": round(dec, 2), "american": _dec_to_amer(dec),
                "model_prob": round(prob, 3), "payout_10": round(10 * dec, 2),
                "ev_pct": round((prob * dec - 1) * 100, 1),
                "any_model_priced": any_model, "result": "pending", "units_pl": None}

    out = []
    safe = pick_legs(2, lambda c: c["prob"])
    if len(safe) == 2:
        out.append(make(safe, "Safe Two",
                        "The two highest-confidence model picks, in different games."))
    value = pick_legs(3, lambda c: c["_score"])
    if len(value) == 3:
        out.append(make(value, "Value Three",
                        "The three best model-edge plays across the slate."))
    longshot = pick_legs(4, lambda c: c["_score"], min_odds=-160)
    if len(longshot) < 3:
        longshot = pick_legs(4, lambda c: c["_score"])
    if len(longshot) >= 3:
        out.append(make(longshot,
                        "Longshot " + ("Four" if len(longshot) == 4 else "Three"),
                        "A bigger-payout stack of edge plays at longer prices."))
    return out


_parlay_table_ready = False


def _ensure_parlay_table():
    global _parlay_table_ready
    if _parlay_table_ready:
        return
    try:
        from models import ParlaySlip
        with SessionLocal() as db:
            bind = db.get_bind()
        ParlaySlip.__table__.create(bind=bind, checkfirst=True)
        _parlay_table_ready = True
    except Exception as e:
        print(f"[parlays] ensure table failed: {e}")


def _load_slips(target):
    """Locked parlays for a date as full parlay dicts (with result + units), or []."""
    _ensure_parlay_table()
    from models import ParlaySlip
    d0 = dt.datetime.combine(target, dt.time.min)
    d1 = dt.datetime.combine(target, dt.time.max)
    out = []
    try:
        with SessionLocal() as db:
            rows = (db.query(ParlaySlip)
                      .filter(ParlaySlip.slip_date >= d0, ParlaySlip.slip_date <= d1)
                      .order_by(ParlaySlip.id).all())
            for r in rows:
                try:
                    p = json.loads(r.legs_json)
                except Exception:
                    continue
                p["result"] = r.result
                p["units_pl"] = r.units_pl
                p["stake_units"] = r.stake_units
                out.append(p)
    except Exception as e:
        print(f"[parlays] load failed: {e}")
    return out


def _save_slips(target, parlays):
    _ensure_parlay_table()
    from models import ParlaySlip
    d = dt.datetime.combine(target, dt.time.min)
    try:
        with SessionLocal() as db:
            for p in parlays:
                if db.query(ParlaySlip).filter_by(slip_date=d, name=p["name"]).first():
                    continue
                db.add(ParlaySlip(
                    slip_date=d, name=p["name"], leg_count=p["leg_count"],
                    stake_units=p["stake_units"], decimal_odds=p["decimal"],
                    american=p.get("american"), model_prob=p["model_prob"],
                    legs_json=json.dumps(p), result="pending"))
            db.commit()
    except Exception as e:
        print(f"[parlays] save failed: {e}")


def _parlay_spread_leg(db, L):
    """A settled spread leg as a PickResult-like object (correct / push), or None."""
    from models import ATSResult
    from types import SimpleNamespace
    r = db.query(ATSResult).filter_by(sport=L.get("sport"), ref=str(L.get("game_id"))).first()
    side, line = L.get("ats_side"), L.get("ats_line")
    if r is None or side not in ("home", "away") or line is None:
        return None
    mg = r.actual_margin if side == "home" else -r.actual_margin
    d = mg + float(line)
    if d == 0:
        return SimpleNamespace(sport=L.get("sport"), correct=False, actual="canceled", predicted=side)
    return SimpleNamespace(sport=L.get("sport"), correct=d > 0, actual=side if d > 0 else "other",
                           predicted=side)


_PSB = {"t": 0.0, "busy": False}


def _settle_parlays_bg():
    """Settling (props, stale tennis, the ladder, then slips) took ~6 s and ran
    inside every Parlays page load. Run it off the request, at most every 2 min."""
    if _PSB["busy"] or time.time() - _PSB["t"] < 120:
        return
    _PSB["busy"], _PSB["t"] = True, time.time()

    def _go():
        try:
            _settle_parlays()
        except Exception as e:
            print(f"[parlays] background settle: {e}")
        finally:
            _PSB["busy"] = False
    threading.Thread(target=_go, daemon=True).start()


def _settle_parlays():
    """Grade pending slips once every leg has a settled game result. Soccer legs
    are graded on demand here (other sports settle via their own boards)."""
    _ensure_parlay_table()
    from models import ParlaySlip, PickResult
    _settle_stale_tennis()   # push out canceled/stuck tennis so legs stop hanging
    try:
        _settle_props()      # grade player props from final boxscores (model-quality only)
    except Exception as _pe:
        print(f"[props] periodic settle skipped: {_pe}")
    try:
        _settle_ladder()     # roll/reset the daily ladder challenge
    except Exception as _le:
        print(f"[ladder] periodic settle skipped: {_le}")
    try:
        with SessionLocal() as db:
            pend = db.query(ParlaySlip).filter(ParlaySlip.result == "pending").all()
            pend_data = [(s.slip_date, json.loads(s.legs_json).get("legs", [])) for s in pend]
    except Exception as e:
        print(f"[parlays] settle load failed: {e}")
        return
    if not pend_data:
        return
    # grade any soccer legs that aren't settled yet (targeted, cheap)
    try:
        import soccer_provider
        with SessionLocal() as db:
            have = {str(r.ref) for r in
                    db.query(PickResult).filter(PickResult.sport == "soccer").all()}
            touched = False
            for sdate, legs in pend_data:
                for L in legs:
                    if L.get("sport") != "soccer":
                        continue
                    gid = str(L.get("game_id"))
                    if gid in have:
                        continue
                    try:
                        g = soccer_provider.get_game(sdate.date(), gid, L.get("league") or "epl")
                    except Exception:
                        g = None
                    if g and g.get("status") == "finished" and g.get("winner"):
                        _sp = {"home": g["prob_home"], "draw": (g.get("prob_draw") or 0.0),
                               "away": g["prob_away"]}
                        predicted = max(_sp, key=_sp.get)
                        _record_result(db, "soccer", gid, predicted, g["winner"])
                        have.add(gid)
                        touched = True
            if touched:
                db.commit()
    except Exception as e:
        print(f"[parlays] soccer leg settle failed: {e}")
    # grade any tennis legs not settled yet (mirror the soccer path so parlays
    # don't hang waiting for someone to open the tennis board)
    try:
        with SessionLocal() as db:
            have_t = {str(r.ref) for r in
                      db.query(PickResult).filter(PickResult.sport == "tennis").all()}
            touched = False
            for sdate, legs in pend_data:
                for L in legs:
                    if L.get("sport") != "tennis":
                        continue
                    mid = str(L.get("game_id"))
                    if mid in have_t or not mid.isdigit():
                        continue
                    mt = db.query(Match).filter(Match.id == int(mid)).first()
                    if not mt:
                        continue
                    row = _match_row(db, mt)
                    sc = row.get("score") or {}
                    if (row.get("status") == "finished" and row.get("predicted_winner")
                            and sc.get("winner") in ("a", "b")):
                        _record_result(db, "tennis", row["id"],
                                       row["predicted_winner"], sc["winner"])
                        have_t.add(mid)
                        touched = True
            if touched:
                db.commit()
    except Exception as e:
        print(f"[parlays] tennis leg settle failed: {e}")
    # grade the slips themselves
    try:
        with SessionLocal() as db:
            pend = db.query(ParlaySlip).filter(ParlaySlip.result == "pending").all()
            res = {(r.sport, str(r.ref)): r for r in
                   db.query(PickResult).filter(
                       PickResult.settled_date >= dt.datetime.now() - dt.timedelta(days=60)).all()}
            changed = False
            for slip in pend:
                try:
                    legs = json.loads(slip.legs_json).get("legs", [])
                except Exception:
                    continue
                rows = []
                for L in legs:
                    if L.get("kind") == "spread":
                        rows.append(_parlay_spread_leg(db, L))
                    else:
                        rows.append(res.get((L.get("sport"), str(L.get("game_id")))))
                if not rows or any(r is None for r in rows):
                    continue                       # not fully settled yet
                # pushes (and canceled games) void the leg; the slip pays on the rest
                live = [(L, r) for L, r in zip(legs, rows) if not _is_push(r)]
                if not live:                       # every leg pushed -> void slip
                    slip.result = "push"
                    slip.units_pl = 0.0
                    slip.settled_date = dt.datetime.now()
                    changed = True
                    continue
                won = all(bool(r.correct) for _, r in live)
                if won:
                    dec = 1.0
                    for L, _ in live:
                        dec *= (_amer_to_dec(L.get("odds")) or 1.0)
                    slip.units_pl = round(slip.stake_units * (dec - 1), 3)
                    slip.result = "win"
                else:
                    slip.units_pl = -slip.stake_units
                    slip.result = "loss"
                slip.settled_date = dt.datetime.now()
                changed = True
            if changed:
                db.commit()
    except Exception as e:
        print(f"[parlays] settle grade failed: {e}")


@app.get("/api/parlays")
def parlays(date: str | None = None):
    """Locked daily parlays — frozen on first view so they don't drift through
    the day — each with its stake (units), settled result, and unit P&L."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _settle_parlays_bg()
    stored = _load_slips(target)
    if stored:
        return {"parlays": stored, "date": target.isoformat(), "locked": True}
    today = dt.date.today()
    built = _build_parlays(target) if target >= today else []
    if built and target == today:
        _save_slips(target, built)
        return {"parlays": _load_slips(target) or built,
                "date": target.isoformat(), "locked": True}
    return {"parlays": built, "date": target.isoformat(), "locked": False}


@app.get("/api/parlays/rebuild")
def parlays_rebuild(confirm: str = "", date: str | None = None):
    """Clear the frozen slips for a date and rebuild them at current prices (slips
    are normally locked on first view, so use this after a pricing fix). Returns a
    preview of the new legs + odds so you can verify favorites read correctly.
    Defaults to today."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to clear & rebuild this date's slips"})
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_parlay_table()
    from models import ParlaySlip
    d0 = dt.datetime.combine(target, dt.time.min)
    d1 = d0 + dt.timedelta(days=1)
    try:
        with SessionLocal() as db:
            n = (db.query(ParlaySlip)
                   .filter(ParlaySlip.slip_date >= d0, ParlaySlip.slip_date < d1)
                   .delete())
            db.commit()
    except Exception as e:
        return JSONResponse({"error": str(e)})
    built = _build_parlays(target)
    if built:
        _save_slips(target, built)
    preview = [{"name": p["name"],
                "legs": [{"pick": L.get("pick"), "odds": L.get("odds"),
                          "priced": L.get("priced")} for L in p["legs"]]}
               for p in built]
    return JSONResponse({"cleared": n, "rebuilt": len(built), "date": target.isoformat(),
                         "preview": preview}, headers={"Cache-Control": "no-store"})


@app.get("/api/parlays/record")
def parlays_record(days: int = 30):
    """Rolling W/L and unit P&L across the locked parlays."""
    _settle_parlays_bg()
    _ensure_parlay_table()
    from models import ParlaySlip
    since = dt.datetime.now() - dt.timedelta(days=days)
    wins = losses = pending = pushes = 0
    units_pl = units_staked = 0.0
    try:
        with SessionLocal() as db:
            rows = db.query(ParlaySlip).filter(ParlaySlip.slip_date >= since).all()
        for r in rows:
            if r.result == "win":
                wins += 1
            elif r.result == "loss":
                losses += 1
            elif r.result == "push":
                pushes += 1            # void (a drawn soccer leg): no stake/PL effect
                continue
            else:
                pending += 1
                continue
            units_staked += (r.stake_units or 0)
            units_pl += (r.units_pl or 0)
    except Exception as e:
        print(f"[parlays] record failed: {e}")
    decided = wins + losses
    return {"days": days, "wins": wins, "losses": losses, "pending": pending, "pushes": pushes,
            "win_pct": round(100 * wins / decided, 1) if decided else None,
            "units_pl": round(units_pl, 2), "units_staked": round(units_staked, 2),
            "roi_pct": round(100 * units_pl / units_staked, 1) if units_staked else None}


def _short_reason(p):
    pct = round(p["prob"] * 100)
    name = p["pick"].replace(" to win", "")
    return f"{name}, {pct}% to win, {p['confidence']} confidence."


def _spread_reason(p):
    ap = p.get("ats") or {}
    ctx = p.get("ctx") or {}
    pct = round(p["prob"] * 100)
    s = [f"The model takes {p['pick']} against the spread, projecting a cover {pct}% of "
         f"the time versus the 52.4% break-even at standard -110."]
    mg = ap.get("model_margin", ctx.get("exp_margin"))
    parts = [x.strip() for x in str(p.get("match") or "").split(" @ ", 1)]
    if mg is not None and len(parts) == 2:
        fav = parts[1] if mg > 0 else parts[0]
        if abs(mg) < 0.5:
            s.append("The model projects a pick'em game.")
        else:
            s.append(f"Its projected margin is {fav} by {abs(mg):.1f} (after weighing the market "
                     f"line), {ap.get('edge_pts', 0):.1f} points from the number.")
    if ap.get("suspect"):
        s.append("Caution: the model is unusually far from this number. Gaps this big have "
                 "historically lost, because they usually mean news the model can't see "
                 "(injuries, rest, lineups) or a bad line, so treat this as a flag, not a play.")
    if p.get("posted_at"):
        s.append(f"Posted at {ap.get('line_str')} and graded at that number.")
    elif ap.get("open_line_str") and ap.get("open_line_str") != ap.get("line_str"):
        s.append(f"It opened at {ap.get('open_line_str')}; the play is the current number.")
    if ctx.get("fav_record") and ctx.get("dog_record"):
        s.append(f"Records: {ctx.get('fav_name','the favorite')} {ctx['fav_record']}, "
                 f"{ctx.get('dog_name','the opponent')} {ctx['dog_record']}.")
    if p.get("win_prob") is not None and p.get("win_pick"):
        s.append(f"Straight up, the model has {p['win_pick'].replace(' to win', '')} at "
                 f"{round(p['win_prob'] * 100)}% to win.")
    # the spread play's edge tier (same words as the card's edge label), not the
    # straight-up game confidence, which said "medium" beside a "solid edge" tag
    _e = p.get("edge_pct")
    try:
        _e = float(_e)
    except Exception:
        _e = None
    tier = ("no edge" if _e is None or _e < 0 else "a slim edge" if _e < 2 else "a solid edge" if _e < 5
            else "a strong edge" if _e < 10 else "an outlier edge (verify the line)")
    s.append(f"That's {tier} by the site's scale. Confirm late injury news before you bet.")
    return " ".join(s)


def _long_reason(p):
    """In-depth, premium-grade rationale for Best Bets, from gathered context."""
    if p.get("kind") == "spread":
        return _spread_reason(p)
    pct = round(p["prob"] * 100)
    name = p["pick"].replace(" to win", "")
    ctx = p.get("ctx") or {}
    s = []
    if p["sport"] == "tennis":
        opp = ctx.get("opponent", "the field")
        surf = (ctx.get("surface") or "").lower()
        lead = f"The model rates {name} a {pct}% favorite over {opp}"
        if surf and surf != "unknown":
            lead += f" on {surf}"
        s.append(lead + ".")
        gap = ctx.get("rating_gap")
        edge = ctx.get("edge_size")
        if gap is not None and edge:
            s.append(f"That stems from a {edge} rating edge of about {gap} Elo points, "
                     f"the model's core measure of head-to-head strength.")
        if ctx.get("surface_note"):
            s.append(ctx["surface_note"].capitalize() + ".")
        if ctx.get("surface_record"):
            on = surf if (surf and surf != "unknown") else "this surface"
            s.append(f"On {on}, {name} carries a career record of {ctx['surface_record']}.")
        if ctx.get("round"):
            s.append(f"Round: {ctx['round']}. The projection also folds in each player's "
                     f"recent form, days of rest, and prior meetings.")
        else:
            s.append("The projection folds in recent form, rest, and prior meetings.")
        if ctx.get("weather"):
            wx = f"Conditions at the venue: {ctx['weather']}."
            if ctx.get("weather_effect"):
                wx += f" {ctx['weather_effect']}"
            s.append(wx)
        s.append(f"Overall confidence: {p['confidence']}.")
    elif p["sport"] == "mlb":
        s.append(f"The model makes {name} a {pct}% favorite on the moneyline.")
        eh, ea = ctx.get("exp_runs_home"), ctx.get("exp_runs_away")
        if eh is not None and ea is not None:
            s.append(f"Run projection: {ea} for the away side and {eh} for the home side, "
                     f"from each lineup's offense against the opposing staff.")
        if ctx.get("fav_starter") and ctx.get("fav_era") is not None:
            s.append(f"{name}'s probable starter {ctx['fav_starter']} carries a "
                     f"{ctx['fav_era']:.2f} ERA, weighted with recent bullpen workload.")
        extras = []
        if ctx.get("venue"):
            extras.append(f"park factor at {ctx['venue']}")
        if ctx.get("weather"):
            extras.append(f"weather ({ctx['weather']})")
        if extras:
            s.append("The run environment is adjusted for " + " and ".join(extras) + ".")
        s.append("Recent form over each team's last 10 games is blended into the offense estimate. "
                 f"Confidence: {p['confidence']}.")
    elif p["sport"] == "ncaabb":
        s.append(f"The model makes {name} a {pct}% college baseball pick.")
        if ctx.get("fav_record") and ctx.get("dog_record"):
            s.append(f"Records: {ctx.get('fav_name','favorite')} at {ctx['fav_record']} "
                     f"versus {ctx.get('dog_name','opponent')} at {ctx['dog_record']}.")
        facts = ctx.get("factors") or []
        rpi = next((f for f in facts if "RPI" in f), None)
        if rpi:
            s.append(rpi + " — strength of schedule is decisive in college baseball, "
                     "so the model leans on RPI to correct raw records.")
        else:
            s.append("Live RPI wasn't available here, so this rests on records alone "
                     "— lower confidence.")
        if ctx.get("exp_margin") is not None:
            mg = abs(ctx["exp_margin"])
            s.append(f"Projected margin about {mg:.0f} run{'s' if mg != 1 else ''}.")
        s.append(f"Confidence: {p['confidence']}. Confirm the weekend rotation yourself — "
                 f"probable starters aren't in the free college feed.")
    elif p["sport"] == "nhl":
        cp = p.get("cal_prob")
        pct_show = round(cp * 100) if cp else pct
        s.append(f"The model makes {name} a {pct_show}% NHL moneyline pick"
                 + (" after blending with the market price" if p.get("ctx", {}).get("ml_blended") else "") + ".")
        if ctx.get("fav_record") and ctx.get("dog_record"):
            s.append(f"Records (W-L-OTL): {ctx.get('fav_name','the favorite')} {ctx['fav_record']} "
                     f"versus {ctx.get('dog_name','the opponent')} {ctx['dog_record']}.")
        facts = ctx.get("factors") or []
        xg = next((f for f in facts if "xG model" in f), None)
        if xg:
            tot = ctx.get("avg_total")
            s.append(xg + (f" Projected total about {tot} goals." if tot else "")
                     + " Expected goals come from each side's scoring and goals-against rates, with home ice.")
        else:
            s.append("Team goal stats weren't available here, so this rests on records alone "
                     "— lower confidence.")
        s.append(f"Confidence: {p['confidence']}. The projection uses each side's probable "
                 f"starting goalie (season save %) and current injuries; goalie news after the "
                 f"post can move it, and hockey is high-variance either way.")
    elif p["sport"] == "soccer" and ctx.get("pick_side") == "draw":
        home = ctx.get("home_name", "the home side")
        away = ctx.get("away_name", "the away side")
        lg = ctx.get("league_label", "this competition")
        ph = round((ctx.get("prob_home") or 0) * 100)
        pa = round((ctx.get("prob_away") or 0) * 100)
        s.append(f"In {lg}, the model's edge is on the DRAW at {pct}% — it reads "
                 f"{home} vs {away} as tight and evenly matched, with {home} at {ph}% "
                 f"and {away} at {pa}%.")
        eh, ea = ctx.get("exp_goals_home"), ctx.get("exp_goals_away")
        if eh is not None and ea is not None:
            s.append(f"Projected goals are close ({eh} vs {ea}) — the profile that most "
                     f"often finishes level.")
        hr, ar = ctx.get("home_record"), ctx.get("away_record")
        if hr or ar:
            s.append(f"Form and standing: {home} {hr or 'n/a'}, {away} {ar or 'n/a'}.")
        if ctx.get("status") == "live":
            sh, sa, mn = ctx.get("score_home"), ctx.get("score_away"), ctx.get("minute")
            s.append(f"Live at {mn}': {away} {sa}–{sh} {home}; the model still leans level.")
        s.append(f"Confidence: {p['confidence']}. The draw is a genuine 3-way market play, "
                 f"usually at a longer price than either side.")
    elif p["sport"] == "soccer":
        is_home = ctx.get("pick_side") == "home"
        home = ctx.get("home_name", "the home side")
        away = ctx.get("away_name", "the away side")
        opp = ctx.get("opponent", "the opponent")
        lg = ctx.get("league_label", "this competition")
        pdw = round((ctx.get("prob_draw") or 0) * 100)
        opp_pct = round(((ctx.get("prob_away") if is_home else ctx.get("prob_home")) or 0) * 100)
        where = "at home" if is_home else "on the road"
        s.append(f"In {lg}, {name} are a {pct}% pick to win {where}, "
                 f"with the draw at {pdw}% and {opp} at {opp_pct}%"
                 + (" — the sportsbook market's own three-way price with the margin removed, "
                    "which has out-predicted every goals model we've tested." if ctx.get("market_home") is not None
                    else "."))
        eh, ea = ctx.get("exp_goals_home"), ctx.get("exp_goals_away")
        if eh is not None and ea is not None:
            mine, theirs = (eh, ea) if is_home else (ea, eh)
            tail = (" plus a quantified home-field bump." if is_home
                    else f" — and {name} keep the expected-goals edge even away from home.")
            s.append(f"The goals model projects about {mine} for {name} versus {theirs} for "
                     f"{opp}, from each side's scoring and conceding rates{tail}")
        hr, ar = ctx.get("home_record"), ctx.get("away_record")
        if hr or ar:
            s.append(f"Form and standing: {home} {hr or 'n/a'}, {away} {ar or 'n/a'}.")
        if ctx.get("status") == "live":
            sh, sa, mn = ctx.get("score_home"), ctx.get("score_away"), ctx.get("minute")
            s.append(f"Live at {mn}': {away} {sa}–{sh} {home}. The win probability already "
                     f"reflects the current scoreline and the time left to play.")
        s.append(f"Confidence: {p['confidence']}. Soccer carries genuine draw risk, so this is a "
                 f"moneyline lean rather than a lock — the three-way split shows how much the "
                 f"draw absorbs.")
    elif p["sport"] == "ufc":
        opp = ctx.get("opponent", "the opponent")
        pmod, pmk = ctx.get("p_model"), ctx.get("p_market")
        wc = (ctx.get("weight_class") or "").replace(" Bout", "")
        if p.get("ml_blended") == "stack" and pmod is not None and pmk is not None:
            s.append(f"{name} is a {pct}% pick over {opp}{' at ' + wc.lower() if wc else ''}. "
                     f"The price says {round(pmk * 100)}% with the margin removed; the fighter model "
                     f"says {round(pmod * 100)}%. We keep almost all of the market's number and let the "
                     f"model move it — the mix that beat the market price over 4,900 UFC fights from 2015-26.")
        else:
            s.append(f"{name} is a {pct}% pick over {opp}, straight from the de-vigged price "
                     f"— the fighter model has no UFC history on one of them, so it stays out.")
        rs = [r for r in (ctx.get("reasons") or [])
              if (r.get("side") == "a") == (ctx.get("pick_side") == "home")]
        against = [r for r in (ctx.get("reasons") or []) if r not in rs]
        if rs:
            s.append("For " + name + ": " + "; ".join(r["text"] for r in rs[:3]) + ".")
        if against:
            s.append("Against: " + against[0]["text"] + ".")
        me = ctx.get("me") or {}
        if me.get("ufc_record"):
            s.append(f"UFC record {me['ufc_record']}"
                     + (f", career {ctx['record_me']}" if ctx.get("record_me") else "") + ".")
        s.append("MMA is high-variance: one punch flips any fight, so stakes stay small.")
    else:  # team sports on the moneyline (NHL, women's college hoops, ...)
        league = {"wncaab": "women's college basketball", "nhl": "NHL", "ncaab": "college basketball",
                  "ncaaf": "college football", "nba": "NBA", "nfl": "NFL",
                  "wnba": "WNBA"}.get(p["sport"], p["sport"].upper())
        s.append(f"The model makes {name} a {pct}% {league} favorite.")
        if ctx.get("fav_record") and ctx.get("dog_record"):
            s.append(f"Season records: {ctx.get('fav_name','the favorite')} at {ctx['fav_record']} "
                     f"versus {ctx.get('dog_name','the opponent')} at {ctx['dog_record']}.")
        if ctx.get("exp_margin") is not None:
            mg = abs(ctx["exp_margin"])
            unit = "goal" if p["sport"] == "nhl" else "point"
            how = {"nhl": "from each team's goals for and against and the probable goalies, "
                          "blended toward the market price",
                   "wncaab": "from team ratings built on this season's results, with home court"}.get(
                p["sport"], "from team ratings built on this season's results, adjusted for "
                            "home advantage, rest and injuries")
            s.append(f"The projected margin is about {mg:.1f} {unit}{'s' if mg != 1 else ''}, {how}.")
        s.append(f"Confidence: {p['confidence']}.")
    return " ".join(s)


def _log_shown_picks(view, target, picks):
    """Record which picks a view surfaced today, so its W/L can be attributed."""
    if not picks:
        return
    from models import PickLog
    try:
        with SessionLocal() as db:
            for p in picks:
                if p.get("kind") == "draw":
                    continue          # graded on the draw in posted plays, not the pick log
                exists = db.query(PickLog).filter_by(view=view, sport=p["sport"],
                                                     ref=str(p["id"]),
                                                     shown_date=dt.datetime.combine(target, dt.time.min)).first()
                if not exists:
                    db.add(PickLog(view=view, sport=p["sport"], ref=str(p["id"]),
                                   shown_date=dt.datetime.combine(target, dt.time.min),
                                   prob=p.get("prob")))
            db.commit()
    except Exception as e:
        print(f"[picklog] {view} skipped: {e}")


def _graded_posted(since=None, until=None):
    """{slate date iso: [graded posted plays]} at the posted price and stake."""
    from models import PostedPlay
    by = {}
    with SessionLocal() as db:
        q = db.query(PostedPlay)
        if since is not None:
            q = q.filter(PostedPlay.play_date >= since)
        if until is not None:
            q = q.filter(PostedPlay.play_date < until)
        for pp in q.all():
            res = _posted_result(db, pp)
            if res not in ("win", "loss", "push"):
                continue
            u = _play_units(pp, res)
            _cl, beat = (None, None)
            try:
                _cl, beat = _posted_clv(db, pp)
            except Exception:
                pass
            by.setdefault(pp.play_date.date().isoformat(), []).append({
                "id": pp.id, "sport": pp.sport, "kind": pp.kind, "pick": pp.pick, "match": pp.match,
                "price": pp.price, "line": pp.line, "edge_pct": round(pp.edge_pct, 1),
                "stake_u": pp.stake_u, "result": res, "units": round(u, 2), "beat_close": beat})
    return by


def _odds_band(price):
    if price is None:
        return "Other"
    if price < -150:
        return "favorites"
    if price <= 150:
        return "coin flips"
    return "underdogs"


@app.get("/api/plays/splits")
def plays_splits():
    """The posted-play record cut by market and price band, sport and stake:
    sample size, record, units, ROI and how often the close moved our way."""
    by = _graded_posted()
    rows = [x for d in by.values() for x in d]

    def seg(keyf):
        out = {}
        for x in rows:
            k = keyf(x)
            d = out.setdefault(k, {"n": 0, "w": 0, "l": 0, "p": 0, "units": 0.0, "risked": 0.0, "beat": 0, "clv_n": 0})
            d["n"] += 1
            d["w" if x["result"] == "win" else "l" if x["result"] == "loss" else "p"] += 1
            d["units"] += x["units"]
            if x["result"] != "push":
                d["risked"] += float(x["stake_u"] or 0)
            if x.get("beat_close") is not None:
                d["clv_n"] += 1
                d["beat"] += 1 if x["beat_close"] else 0
        res = []
        for k, d in out.items():
            res.append({"key": k, "n": d["n"], "w": d["w"], "l": d["l"], "p": d["p"],
                        "units": round(d["units"], 2),
                        "roi_pct": round(100 * d["units"] / d["risked"], 1) if d["risked"] else None,
                        "beat_close_pct": round(100 * d["beat"] / d["clv_n"]) if d["clv_n"] else None,
                        "clv_n": d["clv_n"]})
        return sorted(res, key=lambda r: -r["n"])

    def market(x):
        if x["kind"] == "spread":
            return "Spreads"
        if x["kind"] == "draw":
            return "Draws (3-way)"
        return "ML " + _odds_band(x["price"])

    def stake(x):
        u = float(x["stake_u"] or 0)
        return "0.5u" if u < 1 else ("1\u20131.5u" if u < 2 else "2u+")
    return JSONResponse({"n": len(rows), "market": seg(market), "sport": seg(lambda x: x["sport"]),
                         "stake": seg(stake)}, headers={"Cache-Control": "no-store"})


_PL_CACHE = {"t": 0.0, "rows": None}
_PL_LOCK = threading.Lock()


def _am_from_prob(p):
    try:
        p = float(p)
    except Exception:
        return None
    if not (0.01 < p < 0.99):
        return None
    return int(round(-100 * p / (1 - p))) if p >= 0.5 else int(round(100 * (1 - p) / p))


def _posted_ledger(max_age=90):
    """Every posted play with its full receipt, newest slate first: when it was
    posted (and how long before the start), the posted price against the model's
    fair price, the closing number and closing-line value, the result and units,
    and whether its writeup exists. Cached briefly: the Recent Results page,
    the Command Center ledger and the 7-day card all read it."""
    now = time.time()
    if _PL_CACHE["rows"] is not None and now - _PL_CACHE["t"] < max_age:
        return _PL_CACHE["rows"]
    with _PL_LOCK:
        if _PL_CACHE["rows"] is not None and time.time() - _PL_CACHE["t"] < max_age:
            return _PL_CACHE["rows"]
        from models import PostedPlay, OddsSnapshot
        import perf_center as _pc
        try:
            import writeups as _WU
        except Exception:
            _WU = None
        out = []
        with SessionLocal() as db:
            for pp in db.query(PostedPlay).order_by(PostedPlay.play_date.desc(), PostedPlay.posted_at.asc()).all():
                if pp.kind == "draw":
                    continue
                res = _posted_result(db, pp)
                cl, beat = (None, None)
                try:
                    cl, beat = _posted_clv(db, pp)
                except Exception:
                    pass
                sn = db.query(OddsSnapshot).filter_by(sport=pp.sport, ref=str(pp.ref)).first()
                clv = imp = nv = None
                if pp.kind == "spread":
                    cn = _num_or_none(cl)
                    if cn is not None and pp.line is not None:
                        clv = round(float(pp.line) - cn, 1)
                elif pp.kind == "prop":
                    imp = _pc._imp(pp.price)
                    sn = None
                else:
                    imp = _pc._imp(pp.price)
                    nv = _pc._nv_close(sn, pp.side)
                    if nv is not None:
                        clv = round(100.0 * (nv * _pc._dec(pp.price) - 1.0), 1)
                has_wu = False
                if _WU is not None and pp.kind != "prop" and pp.sport in getattr(_WU, "LEAGUE", {}):
                    try:
                        has_wu = bool(_WU.load(pp.sport, pp.ref))
                    except Exception:
                        has_wu = False
                out.append({
                    "id": pp.id, "date": pp.play_date.date().isoformat(), "sport": pp.sport, "ref": str(pp.ref),
                    "kind": pp.kind, "side": pp.side, "pick": pp.pick, "match": pp.match, "league": pp.league,
                    "event_time": _event_time_fixed(pp), "posted_at": pp.posted_at.isoformat() + "Z",
                    "game_ref": _game_ref(pp),
                    "lead_min": _play_lead_min(pp), "price": pp.price, "line": pp.line,
                    "prob": round(pp.prob, 3), "fair": _am_from_prob(pp.prob), "edge_pct": round(pp.edge_pct, 1),
                    "stake_u": pp.stake_u, "caution": pp.caution, "buy_line": pp.buy_line,
                    "buy_price": pp.buy_price, "model_line": pp.model_line,
                    "close": cl, "close_num": _num_or_none(cl), "beat_close": beat, "clv": clv,
                    "imp": round(imp, 4) if imp is not None else None, "close_nv": round(nv, 4) if nv is not None else None,
                    "close_at": (sn.last_seen.isoformat() + "Z") if (sn is not None and sn.last_seen) else None,
                    "result": res, "units": round(_play_units(pp, res), 2) if res else None, "wu": has_wu})
        _PL_CACHE.update(t=time.time(), rows=out)
        return out


@app.get("/api/plays/weeks")
def plays_weeks(weeks: int = 8):
    """The record week by week (Mon-Sun, by slate date): record, units, ROI and
    how often the posted number beat the close. The honest consistency check:
    how many weeks finished in the green."""
    weeks = max(1, min(int(weeks or 8), 26))
    out = {}
    for x in _posted_ledger():
        if x.get("result") not in ("win", "loss", "push"):
            continue
        try:
            d = dt.date.fromisoformat(str(x["date"])[:10])
        except Exception:
            continue
        mon = d - dt.timedelta(days=d.weekday())
        w = out.setdefault(mon, {"w": 0, "l": 0, "p": 0, "units": 0.0, "risked": 0.0, "beat": 0, "clv_n": 0})
        w[{"win": "w", "loss": "l", "push": "p"}[x["result"]]] += 1
        w["units"] += float(x.get("units") or 0)
        w["risked"] += float(x.get("stake_u") or 0)
        if x.get("beat_close") is not None:
            w["clv_n"] += 1
            w["beat"] += 1 if x["beat_close"] else 0
    this_mon = _ct_today() - dt.timedelta(days=_ct_today().weekday())
    rows = []
    for mon in sorted(out, reverse=True)[:weeks]:
        w = out[mon]
        rows.append({"week": mon.isoformat(), "label": f"{mon.strftime('%b')} {mon.day}",
                     "current": mon == this_mon, "w": w["w"], "l": w["l"], "p": w["p"],
                     "units": round(w["units"], 2),
                     "roi_pct": round(100 * w["units"] / w["risked"], 1) if w["risked"] else None,
                     "beat_close_pct": round(100 * w["beat"] / w["clv_n"]) if w["clv_n"] else None})
    done = [r for r in rows if not r["current"]]
    return {"weeks": rows, "finished": len(done), "green": sum(1 for r in done if r["units"] > 0),
            "units": round(sum(r["units"] for r in rows), 2),
            "note": "Weeks run Monday to Sunday by slate date; the current week is still in progress."}


@app.get("/api/plays/recent")
def plays_recent(days: int = 7, sport: str = "", market: str = ""):
    """Graded posted plays for the last N slates, newest first: the betting
    receipts (graded at the posted price and stake). Optional sport and market
    (spread | ml) filters."""
    days = max(1, min(int(days or 7), 90))
    since = (_ct_today() - dt.timedelta(days=days)).isoformat()
    by = {}
    for x in _posted_ledger():
        if x["result"] not in ("win", "loss", "push") or x["date"] < since:
            continue
        if sport and x["sport"] != sport:
            continue
        if market == "spread" and x["kind"] != "spread":
            continue
        if market == "ml" and x["kind"] in ("spread", "prop"):
            continue
        if market == "prop" and x["kind"] != "prop":
            continue
        by.setdefault(x["date"], []).append(x)
    out = []
    for day in sorted(by, reverse=True):
        ps = sorted(by[day], key=lambda x: -x["edge_pct"])
        w = sum(1 for x in ps if x["result"] == "win")
        l = sum(1 for x in ps if x["result"] == "loss")
        out.append({"date": day, "w": w, "l": l, "pushes": len(ps) - w - l,
                    "units": round(sum(x["units"] for x in ps), 2), "plays": ps})
    tw = sum(d["w"] for d in out)
    tl = sum(d["l"] for d in out)
    tp = sum(d["pushes"] for d in out)
    tu = round(sum(d["units"] for d in out), 2)
    risk = sum(x["stake_u"] for d in out for x in d["plays"] if x["result"] != "push")
    bn = [x["beat_close"] for d in out for x in d["plays"] if x["beat_close"] is not None]
    sports = sorted({x["sport"] for x in _posted_ledger() if x["result"] in ("win", "loss", "push")})
    return JSONResponse({"days": out, "sports": sports,
                         "summary": {"w": tw, "l": tl, "p": tp, "units": tu, "n": tw + tl + tp,
                                     "record": f"{tw}-{tl}" + (f"-{tp}" if tp else ""),
                                     "roi_pct": round(100 * tu / risk, 1) if risk else None,
                                     "beat_close_pct": round(100 * sum(bn) / len(bn), 1) if bn else None,
                                     "clv_n": len(bn)}},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/perf/ledger")
def perf_ledger():
    """Every graded posted play's receipt, newest first, for the Command Center
    ledger: logged time, stake, posted vs fair price, the close, no-vig CLV,
    result and units."""
    rows = [x for x in _posted_ledger() if x["result"] in ("win", "loss", "push")]
    return JSONResponse({"generated": dt.datetime.utcnow().isoformat() + "Z", "rows": rows},
                        headers={"Cache-Control": "public, max-age=60"})


_CURVE_CACHE = {}


@app.get("/api/plays/curve")
def plays_curve(bankroll: float = 100.0):
    bankroll = max(1.0, min(float(bankroll or 100.0), 1e7))
    hit = _CURVE_CACHE.get(bankroll)
    if hit and time.time() - hit[0] < 120:
        return JSONResponse(hit[1], headers={"Cache-Control": "no-store"})
    out = _plays_curve_build(bankroll)
    _CURVE_CACHE[bankroll] = (time.time(), out)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _plays_curve_build(bankroll):
    """Follow-along curve: every graded posted play since the record began,
    cumulative units by day, and what a bankroll would be at 1 unit = 1% of the
    STARTING bankroll (flat, no compounding - the stakes shown on each play)."""
    by = _graded_posted()
    days, cum, staked = [], 0.0, 0.0
    w = l = p = 0
    beat = clvn = 0
    for d in sorted(by):
        ps = by[d]
        du = round(sum(x["units"] for x in ps), 2)
        cum = round(cum + du, 2)
        staked += sum(float(x["stake_u"] or 0) for x in ps)
        dw = sum(1 for x in ps if x["result"] == "win")
        dl = sum(1 for x in ps if x["result"] == "loss")
        w, l, p = w + dw, l + dl, p + (len(ps) - dw - dl)
        for x in ps:
            if x.get("beat_close") is not None:
                clvn += 1
                beat += 1 if x["beat_close"] else 0
        days.append({"date": d, "w": dw, "l": dl, "units": du, "cum_units": cum,
                     "bankroll": round(bankroll * (1 + cum / 100.0), 2)})
    return {
        "start": days[0]["date"] if days else None, "days": days,
        "record": f"{w}-{l}" + (f"-{p}" if p else ""), "units": cum,
        "roi_pct": round(100 * cum / staked, 1) if staked else None,
        "bankroll_start": bankroll, "bankroll_now": round(bankroll * (1 + cum / 100.0), 2),
        "beat_close_pct": round(100 * beat / clvn, 1) if clvn else None,
        "note": "1 unit = 1% of the starting bankroll; every posted play at its posted price and stake."}


def _ct_today():
    return (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()


@app.get("/api/plays/recap")
def plays_recap(date: str | None = None):
    """One slate's receipts (default: yesterday, Central): record, units, the
    best and worst result, and how many beat the closing number."""
    d = dt.date.fromisoformat(date) if date else _ct_today() - dt.timedelta(days=1)
    day0 = dt.datetime.combine(d, dt.time.min)
    ps = _graded_posted(day0, day0 + dt.timedelta(days=1)).get(d.isoformat(), [])
    w = sum(1 for x in ps if x["result"] == "win")
    l = sum(1 for x in ps if x["result"] == "loss")
    clv = [x["beat_close"] for x in ps if x.get("beat_close") is not None]
    best = max(ps, key=lambda x: x["units"]) if ps else None
    return JSONResponse({"date": d.isoformat(), "graded": len(ps), "w": w, "l": l,
                         "pushes": len(ps) - w - l, "units": round(sum(x["units"] for x in ps), 2),
                         "beat_close": sum(1 for c in clv if c), "clv_n": len(clv),
                         "best": best, "plays": sorted(ps, key=lambda x: -x["units"])},
                        headers={"Cache-Control": "no-store"})


def _is_owner(token="", authorization=None):
    """Owner check: the PROMO_CRON_TOKEN token, or signed in as ADMIN_USERNAME."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip().strip('"') == admin_tok:
        return True
    try:
        import accounts
        adm = os.environ.get("ADMIN_USERNAME", "").strip().lower()
        with SessionLocal() as _db:
            u = accounts._user_from_token(_db, accounts._bearer(authorization))
        return bool(u and adm and (getattr(u, "username", "") or "").strip().lower() == adm)
    except Exception:
        return False


@app.get("/api/ledger")
def ledger_export(since: int = 0, token: str = "", authorization: str | None = Header(None)):
    """Owner-only: the hash-chained ledger of every posted play (see ledger.py).
    The public page shows the plain-language status from /api/ledger/verify."""
    if not _is_owner(token, authorization):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    import ledger
    with SessionLocal() as db:
        try:
            ledger.reconcile(db)
        except Exception as e:
            print(f"[ledger] reconcile failed: {e}")
        return JSONResponse(ledger.export(db, since_seq=max(0, int(since or 0))),
                            headers={"Cache-Control": "no-store"})


@app.get("/api/ledger/verify")
def ledger_verify(token: str = "", authorization: str | None = Header(None)):
    """Public: is the locked record intact, and how much does it hold (no hashes).
    Owner: the full check with the head hash and the daily seals."""
    import ledger
    from models import LedgerAnchor, LedgerEntry, PostedPlay
    with SessionLocal() as db:
        try:
            ledger.reconcile(db)
        except Exception as e:
            print(f"[ledger] reconcile failed: {e}")
        v = ledger.verify(db)
        kinds = dict(db.query(LedgerEntry.kind, func.count(LedgerEntry.id)).group_by(LedgerEntry.kind).all())
        first = db.query(func.min(PostedPlay.posted_at)).scalar()
        seals = db.query(func.count(LedgerAnchor.id)).scalar() or 0
        out = {"intact": v["intact"], "plays_locked": int(kinds.get("post", 0)),
               "corrections": int(kinds.get("amend", 0)), "pulled": int(kinds.get("void", 0)),
               "since": first.date().isoformat() if first else None, "daily_seals": int(seals),
               "checked_at": dt.datetime.utcnow().isoformat() + "Z"}
        if _is_owner(token, authorization):
            out["owner"] = {"verify": v, "anchors": ledger.export(db, since_seq=10 ** 9)["anchors"]}
        return out


def _posting_paused():
    try:
        import db_rescue
        return db_rescue.posting_paused()
    except Exception:
        return False


def _discord_post(text):
    hook = os.environ.get("PLAY_ALERTS_WEBHOOK", "").strip() or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not hook or os.environ.get("PLAY_ALERTS", "1") != "1" or _posting_paused():
        return False
    import httpx
    r = httpx.post(hook, json={"content": text[:1990]}, timeout=10.0)
    return r.status_code < 300


def _discord_post_image(text, png, name="linelogic-results.png"):
    """Webhook post with an attached image. Falls back to text only."""
    hook = os.environ.get("PLAY_ALERTS_WEBHOOK", "").strip() or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not hook or os.environ.get("PLAY_ALERTS", "1") != "1" or _posting_paused():
        return False
    import httpx
    try:
        r = httpx.post(hook, data={"payload_json": json.dumps({"content": text[:1990]})},
                       files={"files[0]": (name, png, "image/png")}, timeout=20.0)
        if r.status_code < 300:
            return True
    except Exception as e:
        print(f"[discord] image post failed: {e}")
    return _discord_post(text)


def _day_card_png(rc, cv):
    import share_cards
    d = dt.date.fromisoformat(rc["date"])
    return share_cards.render_day_card({
        "date_label": d.strftime("%a, %b %-d"), "wins": rc["w"], "losses": rc["l"], "pushes": rc.get("pushes") or 0,
        "units": rc["units"], "beat_close": rc.get("beat_close"), "clv_n": rc.get("clv_n"),
        "record": cv.get("record"), "record_units": cv.get("units"),
        "record_since": dt.date.fromisoformat(cv["start"]).strftime("%b %-d") if cv.get("start") else "",
        "plays": [{"sport": x["sport"], "pick": x["pick"], "price": x["price"], "result": x["result"],
                   "units": x["units"]} for x in rc.get("plays") or []]})


@app.get("/api/card/day")
def card_day():
    """Yesterday's posted plays as a results graphic (PNG), win or lose."""
    try:
        import json as _j
        rc = _j.loads(plays_recap().body)
        if not rc.get("graded"):
            return JSONResponse({"error": "nothing graded yesterday"}, status_code=404)
        png = _day_card_png(rc, _plays_curve_build(100.0))
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=600",
                             "Content-Disposition": 'inline; filename="linelogic-results.png"'})


def _morning_tasks():
    """Once a day after 9 AM Central: post yesterday's receipts to Discord with
    the ledger's head hash, and record that hash as the day's anchor."""
    now_ct = dt.datetime.utcnow() - dt.timedelta(hours=6)
    if now_ct.hour < 9:
        return
    import ledger
    day = now_ct.date().isoformat()
    marker = f"/data/recap_sent_{day}" if os.path.isdir("/data") else None
    if marker and os.path.exists(marker):
        return
    try:
        import json as _j
        with SessionLocal() as db:
            ledger.reconcile(db)
            rc = _j.loads(plays_recap().body)
            cv = _plays_curve_build(100.0)

            def post(dday, h):
                lines = []
                if not rc.get("graded"):
                    return False              # nothing graded yesterday: anchor quietly
                if rc.get("graded"):
                    u = rc["units"]
                    lines.append(f"**Yesterday's posted plays ({dt.date.fromisoformat(rc['date']).strftime('%b %-d')}): "
                                 f"{rc['w']}-{rc['l']}{('-' + str(rc['pushes'])) if rc['pushes'] else ''}, "
                                 f"{'+' if u >= 0 else ''}{u}u**")
                    for x in rc["plays"][:10]:
                        mark = "✅" if x["result"] == "win" else ("❌" if x["result"] == "loss" else "➖")
                        pr = x["price"]
                        lines.append(f"{mark} {x['sport'].upper()} {x['pick']} ({'+' if pr > 0 else ''}{pr}) "
                                     f"{'+' if x['units'] >= 0 else ''}{x['units']}u")
                    if rc.get("clv_n"):
                        lines.append(f"Beat the closing number on {rc['beat_close']} of {rc['clv_n']}.")
                if cv.get("start"):
                    cu = cv["units"]
                    lines.append(f"Record since {dt.date.fromisoformat(cv['start']).strftime('%b %-d')}: {cv['record']}, "
                                 f"{'+' if cu >= 0 else ''}{cu}u (${cv['bankroll_start']:.0f} → ${cv['bankroll_now']:.2f}).")
                lines.append(f"🔒 Record sealed (seal `{h['hash'][:10]}`): every play posted so far is locked and "
                             f"can't be edited or removed. https://www.thelinelogic.com/#verify")
                try:
                    png = _day_card_png(rc, cv)
                except Exception as e:
                    print(f"[morning] results card failed: {e}")
                    png = None
                if png:
                    return _discord_post_image("\n".join(lines), png)
                return _discord_post("\n".join(lines))
            ledger.anchor_today(db, post, day)
        if marker:
            open(marker, "w").write("1")
    except Exception as e:
        print(f"[morning] failed: {e}")


_PLAYS_SCAN = {"running": False}


_BOT_FEED = {"last": 0.0}      # when LineBot last polled /api/plays for its alerts


def _bot_feed_live(max_age=900):
    """True while the Discord bot is posting plays itself (polled recently), so
    the plain webhook alert stands down instead of double-posting."""
    return time.time() - _BOT_FEED["last"] < max_age


def _num_or_none(txt):
    try:
        t = str(txt or "").strip().upper()
        if not t:
            return None
        if t in ("PK", "EVEN"):
            return 0.0
        return float(t.replace("+", ""))
    except ValueError:
        return None


@app.get("/api/plays")
def todays_plays(date: str | None = None, x_ll_bot: str | None = Header(None)):
    """Every play Line Logic posted for a slate, graded at the posted price and
    stake, plus the all-time posted-plays record."""
    from models import PostedPlay
    if x_ll_bot == "plays":
        _BOT_FEED["last"] = time.time()
        if _posting_paused():
            # Database restore in progress: the bot would see today's plays as new.
            return JSONResponse({"date": date, "count": 0, "plays": [], "paused": "database restore"})
    if date:
        target = dt.date.fromisoformat(date)
    else:
        target = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()
    # Today's board is scanned by the background warmer; never make a visitor
    # wait on a cold scan. If nothing is cached yet, kick one off in background.
    if target >= (dt.datetime.utcnow() - dt.timedelta(hours=6)).date():
        ck = (target.isoformat(), "", 0.0, 0.0)
        if ck not in _best_cache and not _PLAYS_SCAN["running"]:
            def _scan():
                _PLAYS_SCAN["running"] = True
                try:
                    best_bets(date=target.isoformat(), sport=None, min_prob=0.0, min_edge=0.0)
                except Exception as e:
                    print(f"[plays] scan failed: {e}")
                finally:
                    _PLAYS_SCAN["running"] = False
            import threading
            threading.Thread(target=_scan, daemon=True).start()
    day = dt.datetime.combine(target, dt.time.min)
    out = []
    with SessionLocal() as db:
        rows = db.query(PostedPlay).filter(PostedPlay.play_date == day).order_by(PostedPlay.posted_at).all()
        if x_ll_bot == "plays":
            try:
                import db_rescue
                rows = [pp for pp in rows if not db_rescue.in_quiet_window(pp.posted_at, pp.id)]
            except Exception:
                pass
        for pp in rows:
            res = _posted_result(db, pp)
            cl, beat = _posted_clv(db, pp)
            out.append({"id": pp.id, "close": cl, "close_num": _num_or_none(cl), "beat_close": beat, "closed": res is not None,
                        "sport": pp.sport, "ref": pp.ref, "game_ref": _game_ref(pp), "kind": pp.kind, "side": pp.side,
                        "pick": pp.pick, "match": pp.match, "event_time": _event_time_fixed(pp),
                        "league": pp.league, "price": pp.price, "line": pp.line,
                        "prob": round(pp.prob, 3), "edge_pct": round(pp.edge_pct, 1),
                        "stake_u": pp.stake_u, "posted_at": pp.posted_at.isoformat() + "Z",
                        "buy_line": pp.buy_line,
                        "buy_price": (pp.buy_price if pp.buy_price is not None else
                                      (_ml_buy_to(pp.sport, pp.kind, pp.prob, pp.price) if pp.kind not in ("spread", "prop") else None)),
                        "model_line": pp.model_line, "caution": pp.caution,
                        "lead_min": _play_lead_min(pp),
                        "result": res, "units": _play_units(pp, res) if res else None})
        allr = db.query(PostedPlay).all()
        w = l = pu = 0
        units = risked = 0.0
        by = {}
        clv_n = clv_b = 0
        for pp in allr:
            res = _posted_result(db, pp)
            if res is not None:            # only once the closing number is final
                _, beat = _posted_clv(db, pp)
                if beat is not None:
                    clv_n += 1
                    clv_b += 1 if beat else 0
            if res not in ("win", "loss"):
                if res == "push":
                    pu += 1
                    by.setdefault(pp.sport, {"w": 0, "l": 0, "p": 0, "units": 0.0, "risked": 0.0})["p"] += 1
                continue
            u = _play_units(pp, res)
            w += res == "win"
            l += res == "loss"
            units += u
            risked += pp.stake_u
            b = by.setdefault(pp.sport, {"w": 0, "l": 0, "p": 0, "units": 0.0, "risked": 0.0})
            b["w"] += res == "win"; b["l"] += res == "loss"; b["units"] += u; b["risked"] += pp.stake_u
    for b in by.values():
        b["units"] = round(b["units"], 2)
        b["roi_pct"] = round(100 * b["units"] / b["risked"], 1) if b["risked"] else None
    # each play's writeup headline + both teams' logos/colors, for the card banner
    try:
        import writeups as _WU
        for x in out:
            if x.get("sport") in _WU.LEAGUE:
                st = _WU.load(x["sport"], x["ref"])
                if st:
                    hd = st.get("head") or {}
                    x["wu"] = {"h": hd.get("headline"), "la": (hd.get("away") or {}).get("logo"),
                               "lh": (hd.get("home") or {}).get("logo"), "ca": (hd.get("away") or {}).get("ui"),
                               "ch": (hd.get("home") or {}).get("ui")}
    except Exception as e:
        print(f"[plays] writeup banner: {e}")
    dw = sum(1 for x in out if x["result"] == "win")
    dl = sum(1 for x in out if x["result"] == "loss")
    try:
        _fp = paywall.free_play_ids()
        for x in out:
            if x["id"] in _fp:
                x["free_play"] = True
    except Exception:
        pass
    return JSONResponse({
        "date": target.isoformat(), "count": len(out), "plays": out, "paywall": paywall.paywall_on(),
        "day": {"w": dw, "l": dl, "pending": sum(1 for x in out if x["result"] is None),
                "units": round(sum(x["units"] or 0 for x in out), 2)},
        "record": {"w": w, "l": l, "pushes": pu, "units": round(units, 2),
                   "roi_pct": round(100 * units / risked, 1) if risked else None,
                   "clv_n": clv_n, "beat_close_pct": round(100 * clv_b / clv_n, 1) if clv_n else None,
                   "since": "2026-12-05", "by_sport": by},
        "rules": "A play needs a 2-15 point edge at a real price: spreads vs -110, moneylines only "
                 "between -150 and +200 (-250 to +250 before Dec 12, 2026). From Dec 17, 2026 the day is a "
                 "card: at most 10 game plays, 3 per sport (NFL 5, NHL 2), sports taken in turn by their "
                 "best edge, game plays stop at 5u of stake a day, one big underdog a day (+10 or more on a "
                 "spread, +150 or longer on a moneyline), "
                 "no college spread dogs of 20+, college plays need 2.5+ points, college favorites count "
                 "(big-gap favorites are flagged), a close game's side can go out on the moneyline, and up to "
                 "2 player props (flat 0.5u) from prop markets that have made money as plays over 90 days. "
                 "Locked when first posted; graded at that price; stake = quarter-Kelly, 1u = 1% of bankroll.",
        "card": {"max_plays": CARD_MAX_PLAYS, "game_risk_u": CARD_GAME_RISK_U,
                 "per_sport": dict(CARD_SPORT_MAX, default=CARD_SPORT_MAX_DEFAULT),
                 "big_dog_max": CARD_BIG_DOG_MAX, "props_max": CARD_PROPS_MAX,
                 "prop_markets": sorted(f"{a}|{b}" for a, b in _PROP_SEG.get("ok", {}))}},
        headers={"Cache-Control": "no-store"})


@app.get("/api/perf/rows")
def perf_rows():
    """Every graded result behind the site's numbers, one compact row each,
    tagged by population (posted plays, model spreads, model moneylines, props)
    so the Performance Command Center can filter and re-total in the browser."""
    import perf_center
    try:
        return JSONResponse(perf_center.payload(SessionLocal, _posted_result, _posted_clv,
                                                _play_units, _is_push),
                            headers={"Cache-Control": "public, max-age=300"})
    except Exception as e:
        return JSONResponse({"error": str(e), "rows": []}, status_code=200)


@app.get("/api/model/health")
def model_health(days: int = 14):
    """Rolling closing-line health per group, sport and market (default 14 days),
    with anything below the warning thresholds listed under 'flagged'."""
    import perf_center
    d = perf_center.payload(SessionLocal, _posted_result, _posted_clv, _play_units, _is_push)
    return JSONResponse(perf_center.health(d, max(3, min(int(days or 14), 90))),
                        headers={"Cache-Control": "no-store"})


def _health_alert():
    """Once a day after 9 AM CT: if a private MODEL_HEALTH_WEBHOOK is set, post
    any group whose 14-day closing-line numbers fell below the thresholds. Quiet
    when everything is healthy, and never posted to the public channels."""
    hook = os.environ.get("MODEL_HEALTH_WEBHOOK", "").strip()
    if not hook:
        return
    now_ct = dt.datetime.utcnow() - dt.timedelta(hours=6)
    if now_ct.hour < 9:
        return
    marker = f"/data/health_sent_{now_ct.date().isoformat()}" if os.path.isdir("/data") else None
    if marker and os.path.exists(marker):
        return
    try:
        import perf_center, httpx
        d = perf_center.payload(SessionLocal, _posted_result, _posted_clv, _play_units, _is_push)
        h = perf_center.health(d)
        if h["flagged"]:
            lines = [f"**Model health, last {h['days']} days: {len(h['flagged'])} group(s) need a look**"]
            for x in h["flagged"][:12]:
                lines.append(f"- {x['group']} {x['sport'].upper()} {x['market']}: " + "; ".join(x["flags"]) +
                             f" (record {x['record']}, {'+' if x['units'] >= 0 else ''}{x['units']}u)")
            httpx.post(hook, json={"content": "\n".join(lines)[:1900]}, timeout=10)
        if marker:
            open(marker, "w").write("1")
    except Exception as e:
        print(f"[health] alert failed: {e}")


# ---- automated writeups for posted plays (writeups.py) ----------------------
def _writeup_play(db, sport, ref):
    from models import PostedPlay
    pp = (db.query(PostedPlay).filter(PostedPlay.sport == sport, PostedPlay.ref == str(ref),
                                      PostedPlay.kind.notin_(("draw", "prop")))
          .order_by(PostedPlay.posted_at.desc()).first())
    if pp is None:
        return None, None
    d = {k: getattr(pp, k, None) for k in ("sport", "ref", "kind", "side", "pick", "match", "line", "price", "prob",
                                           "edge_pct", "stake_u", "model_line", "buy_line", "buy_price", "caution")}
    d["posted_at"] = pp.posted_at.isoformat() + "Z" if pp.posted_at else None
    d["play_date"] = pp.play_date.date().isoformat() if pp.play_date else None
    # its place in the day's posts: gives each writeup on a slate its own headline
    try:
        same = (db.query(PostedPlay.ref).filter(PostedPlay.play_date == pp.play_date,
                                                PostedPlay.kind.notin_(("draw", "prop")))
                .order_by(PostedPlay.posted_at, PostedPlay.id).all())
        refs = [str(x[0]) for x in same]
        d["slot"] = refs.index(str(pp.ref)) + 1 if str(pp.ref) in refs else 0
    except Exception:
        d["slot"] = 0
    return pp, d


def _writeup_ctx(sport, ref):
    """Everything a writeup needs from our side: the posted play, the model's
    game read, the line history and the reliability tables."""
    import clv_board
    from models import OddsSnapshot
    with SessionLocal() as db:
        _, play = _writeup_play(db, sport, ref)
        sn = db.query(OddsSnapshot).filter_by(sport=sport, ref=str(ref)).first()
        snap = ({k: getattr(sn, k, None) for k in ("open_spread", "last_spread", "ml_home_open", "ml_away_open",
                                                     "ml_home_last", "ml_away_last")} if sn else None)
    g = None
    try:
        g = (ufc_game(str(ref), date=(play or {}).get("play_date")) if sport == "ufc"
             else team_game(sport, str(ref), date=(play or {}).get("play_date")))
        if not isinstance(g, dict) or g.get("error"):
            g = None
    except Exception as e:
        print(f"[writeup] model read {sport}/{ref}: {e}")
    if play is None and g:
        play = _writeup_lean(sport, g)
    # the raw (uncalibrated) cover chance at the play's number, so the writeup can
    # show how the model's raw margin becomes the probability the play is priced on
    try:
        if play and play.get("kind") == "spread" and play.get("model_line") is not None and play.get("line") is not None:
            import math as _math
            sig = _ATS_SIGMA.get(sport, 12.0)
            play = dict(play)
            play["prob_raw"] = round(0.5 * (1 + _math.erf(((-float(play["model_line"]) + float(play["line"])) / sig) / _math.sqrt(2))), 3)
            play["sigma"] = sig
    except Exception:
        pass
    try:
        rel = clv_board.reliability(SessionLocal)
    except Exception:
        rel = None
    return play, g, snap, rel, SessionLocal


def _writeup_lean(sport, g):
    """For a game with no posted play: the model's lean, shaped like a play so
    the writeup can make its case, but flagged so it's never presented as one
    (no stake, not posted, not in the record)."""
    ap = g.get("ats_pick") if isinstance(g.get("ats_pick"), dict) else None
    if ap and ap.get("side") in ("home", "away") and ap.get("line") is not None and ap.get("cover_prob") is not None:
        em = ap.get("model_margin", g.get("exp_margin"))
        if em is None:
            return None
        side = ap["side"]
        team = (g.get(side) or {}).get("name") or ap.get("team") or ""
        return {"kind": "spread", "side": side, "pick": f"{team} {ap.get('line_str') or ap['line']}",
                "line": float(ap["line"]), "price": -110, "prob": float(ap["cover_prob"]),
                "edge_pct": ap.get("edge_pct"), "model_line": round(-float(em) if side == "home" else float(em), 1),
                "stake_u": None, "buy_line": None, "buy_price": None, "lean": True,
                "suspect": bool(ap.get("suspect")),
                # calibrated cover chance under break-even: the raw margin leans one
                # way but there's no edge at this price, so the writeup says pass
                "pass": float(ap["cover_prob"]) <= ATS_BREAKEVEN}
    o = g.get("odds") or {}
    ph = g.get("prob_home")
    if ph is None or o.get("ml_home") is None or o.get("ml_away") is None:
        return None
    imp = lambda x: (-x) / ((-x) + 100.0) if x < 0 else 100.0 / (x + 100.0)
    eh, ea = ph - imp(float(o["ml_home"])), (1 - ph) - imp(float(o["ml_away"]))
    side = "home" if eh >= ea else "away"
    e, pr, price = (eh, ph, o["ml_home"]) if side == "home" else (ea, 1 - ph, o["ml_away"])
    if e <= 0:
        return None
    team = (g.get(side) or {}).get("name") or ""
    return {"kind": "moneyline", "side": side, "pick": f"{team} to win", "price": int(price), "prob": round(pr, 3),
            "edge_pct": round(100 * e, 1), "stake_u": None, "buy_line": None, "buy_price": None, "lean": True}


def _writeup_result(sport, ref):
    """Final score + grade line once the game is over (added on top of the
    frozen writeup, never written into it)."""
    import writeups as W
    with SessionLocal() as db:
        pp, play = _writeup_play(db, sport, ref)
        if pp is None:
            return None
        res = _posted_result(db, pp)
    if res not in ("win", "loss", "push"):
        return None
    try:
        S = W.parse_summary(W.summary(sport, ref))
        a, h = S["teams"]["away"], S["teams"]["home"]
        fin = f"Final: {a['short']} {int(a['score'])}, {h['short']} {int(h['score'])}."
    except Exception:
        fin = "Final."
    u = _play_units(pp, res)
    if pp.kind == "spread":
        verb = {"win": "covered", "loss": "didn't cover", "push": "pushed"}[res]
    else:
        verb = {"win": "won", "loss": "lost", "push": "was a push"}[res]
    return {"result": res, "label": {"win": "WIN", "loss": "LOSS", "push": "PUSH"}[res],
            "text": f"{fin} {play['pick']} {verb} ({'+' if u >= 0 else ''}{u:.2f}u)."}


def _writeup_is_posted(sport, ref):
    with SessionLocal() as db:
        pp, _ = _writeup_play(db, sport, ref)
    return pp is not None


def writeup_payload(sport, ref, refresh=False, embed=False):
    import writeups as W
    d = W.get(sport, str(ref), _writeup_ctx, refresh=refresh, is_posted=_writeup_is_posted)
    if d is None:
        return None
    res = _writeup_result(sport, ref)
    d = dict(d, result=res)
    d["html"] = W.render(d, res, embed=embed)
    d["css"] = W.CSS          # one stylesheet for the site view and the public page
    return d


@app.get("/api/writeup/{sport}/{ref}")
def writeup_api(sport: str, ref: str, refresh: int = 0, embed: int = 0):
    try:
        d = writeup_payload(sport, ref, refresh=bool(refresh), embed=bool(embed))
    except Exception as e:
        print(f"[writeup] {sport}/{ref}: {e}")
        return JSONResponse({"error": "Couldn't build this writeup right now."}, status_code=200)
    if d is None:
        return JSONResponse({"error": "Writeups cover team-sport plays."}, status_code=200)
    return JSONResponse(d, headers={"Cache-Control": "no-store"})


def _writeups_today_rows(day=None):
    import writeups as W
    from models import PostedPlay
    day = day or (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()
    lo = dt.datetime.combine(day, dt.time())
    with SessionLocal() as db:
        pps = (db.query(PostedPlay).filter(PostedPlay.play_date >= lo, PostedPlay.play_date < lo + dt.timedelta(days=1),
                                           PostedPlay.kind.notin_(("draw", "prop"))).order_by(PostedPlay.posted_at).all())
        rows = [{"sport": pp.sport, "ref": pp.ref, "pick": pp.pick, "match": pp.match, "price": pp.price,
                 "stake": pp.stake_u, "event_time": _event_time_fixed(pp)} for pp in pps if pp.sport in W.LEAGUE or pp.sport == "ufc"]
    for r in rows:
        st = W.load(r["sport"], r["ref"])
        r["teaser"] = (st or {}).get("teaser")
        r["start_ct"] = ((st or {}).get("head") or {}).get("start_ct")
        r["ready"] = bool(st)
    return rows


_TTLC = {}
_TTLC_LOCK = threading.Lock()


def _ttl_get(key, ttl, fn):
    """Small in-process cache for slow, shared reads (news, preview lists).
    A stale value is served while one caller refreshes it."""
    now = time.time()
    hit = _TTLC.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    if hit and not _TTLC_LOCK.acquire(blocking=False):
        return hit[1]                     # someone is already refreshing: serve the old copy
    elif not hit:
        _TTLC_LOCK.acquire()
    try:
        val = fn()
        _TTLC[key] = (time.time(), val)
        return val
    finally:
        _TTLC_LOCK.release()


@app.get("/api/writeups/today")
def writeups_today(date: str | None = None):
    day = dt.date.fromisoformat(date) if date else None
    others = []
    if day is None:
        try:
            import seo_pages as _seo
            others = _ttl_get("wu_others", 120, lambda: [r for r in _seo._previews() if r["kind"] != "play"])
        except Exception as e:
            print(f"[writeups] previews: {e}")
    return JSONResponse({"date": (day or (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()).isoformat(),
                         "writeups": _writeups_today_rows(day), "others": others}, headers={"Cache-Control": "no-store"})


_WU_LAST = {"t": 0.0}


def _writeups_prebuild():
    """Every 10 minutes: build or refresh the writeup for each of today's posted
    plays that hasn't started, so it's stored (and frozen) before tip."""
    import writeups as W
    if time.time() - _WU_LAST["t"] < 600:
        return
    _WU_LAST["t"] = time.time()
    done = 0
    for r in _writeups_today_rows():
        st = W.load(r["sport"], r["ref"])
        try:
            if st:
                start = dt.datetime.fromisoformat(str(st["head"]["start"]).replace("Z", "").split("+")[0])
                if dt.datetime.utcnow() >= start:
                    continue
                age = time.time() - dt.datetime.fromisoformat(st["generated_at"].rstrip("Z")).replace(
                    tzinfo=dt.timezone.utc).timestamp()
                if age < 1500:
                    continue
            W.get(r["sport"], r["ref"], _writeup_ctx, refresh=True)
            done += 1
        except Exception as e:
            print(f"[writeup] prebuild {r['sport']}/{r['ref']}: {e}")
        if done >= 8:
            break
    if done:
        print(f"[writeup] prebuilt {done}")


def _gamepage_warm_once(max_builds=30):
    """Today's game pages, ready before anyone opens them: both teams' season
    stat sheets (Stats tab), their trends (Trends tab) and a writeup for every
    game that has none yet or an old one (posted plays have their own faster
    prebuild). ESPN calls are cached for hours, so a warm pass is cheap."""
    import writeups as W
    import matchup as _mu
    import trends as _tr
    day = _ct_today().isoformat()
    built = 0
    for sp in ("ncaab", "nba", "nfl", "ncaaf", "nhl"):
        try:
            gs = team_games(sp, day)
        except Exception:
            continue
        gs = [g for g in (gs if isinstance(gs, list) else []) if g.get("status") == "scheduled"]
        if not gs:
            continue
        try:
            _mu.league_table(sp)
        except Exception:
            pass
        for g in gs:
            for side in ("home", "away"):
                tid = str((g.get(side) or {}).get("team_id") or "")
                if not tid:
                    continue
                try:
                    _mu.team_stats(sp, tid)
                except Exception:
                    pass
                if sp in _tr.SPORTS:
                    try:
                        _tr.team(sp, tid, fetch_ok=True)
                    except Exception:
                        pass
            if sp in W.LEAGUE and built < max_builds:
                try:
                    st = W.load(sp, str(g.get("id")))
                    age = None
                    if st and st.get("generated_at"):
                        age = time.time() - dt.datetime.fromisoformat(st["generated_at"].rstrip("Z")).replace(
                            tzinfo=dt.timezone.utc).timestamp()
                    if st is None or age is None or age > 5400:
                        W.get(sp, str(g.get("id")), _writeup_ctx, refresh=bool(st), is_posted=_writeup_is_posted)
                        built += 1
                        time.sleep(1.5)
                except Exception as e:
                    print(f"[gamepage] writeup {sp}/{g.get('id')}: {e}")
    # the next UFC card, from four days out
    try:
        fights = [g for g in (ufc_games(date=day).get("games") or []) if g.get("status") == "scheduled"]
        k0 = _parse_iso_utc(fights[0].get("kickoff_iso")) if fights else None
        if k0 is not None and (k0 - dt.datetime.utcnow()).days <= 4:
            for g in fights:
                if built >= max_builds + 15:
                    break
                st = W.load("ufc", str(g.get("id")))
                age = None
                if st and st.get("generated_at"):
                    age = time.time() - dt.datetime.fromisoformat(st["generated_at"].rstrip("Z")).replace(
                        tzinfo=dt.timezone.utc).timestamp()
                if st is None or age is None or age > 5400:
                    W.get("ufc", str(g.get("id")), _writeup_ctx, refresh=bool(st), is_posted=_writeup_is_posted)
                    built += 1
                    time.sleep(1.0)
    except Exception as e:
        print(f"[gamepage] ufc writeups: {e}")
    if built:
        print(f"[gamepage] built {built} writeups")
    return built


_OG_DIR = "/data/og" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), ".og")


@app.get("/og/{sport}/{ref}.png", include_in_schema=False)
def og_preview(sport: str, ref: str):
    """The link-preview image for a game's preview page: both teams in their
    colors, the headline, and the play, lean or pass. Cached per writeup build."""
    import writeups as W
    import share_cards
    from fastapi.responses import FileResponse, RedirectResponse
    if (sport not in W.LEAGUE and sport != "ufc") or not re.match(r"^[0-9A-Za-z_-]{1,40}$", ref or ""):
        return RedirectResponse("/og-image.png")
    st = W.load(sport, ref)
    if st is None:
        try:
            st = writeup_payload(sport, ref)
        except Exception:
            st = None
    if not st or not st.get("head"):
        return RedirectResponse("/og-image.png")
    key = re.sub(r"\W", "", str(st.get("generated_at") or ""))[:14]
    # Line Logic Pro: link previews are public, so with the paywall on they
    # never show a pick before the game is over (the free play excepted).
    if paywall.paywall_on() and not paywall.is_free_ref(sport, ref) and not paywall.game_final(
            sport, ref, None, (st.get("head") or {}).get("start")):
        st = paywall.redact_writeup(st)
        key += "L"
    os.makedirs(_OG_DIR, exist_ok=True)
    path = os.path.join(_OG_DIR, f"{sport}_{ref}_{key}.png")
    hdrs = {"Cache-Control": "public, max-age=3600"}
    if os.path.exists(path):
        return FileResponse(path, media_type="image/png", headers=hdrs)
    hd, pk = st["head"], st.get("pick") or {}
    kind = "pass" if pk.get("pass") else "lean" if pk.get("lean") else ("play" if pk.get("pick") else None)
    if pk.get("locked"):
        kind, pk = None, {}
    try:
        png = share_cards.render_preview_og({
            "sport_label": str(W.SPORT_NAME.get(sport, sport)).upper() if sport not in ("nba", "nfl", "nhl", "wnba") else sport.upper(),
            "away": hd.get("away"), "home": hd.get("home"), "neutral": hd.get("neutral"),
            "when": hd.get("start_ct"), "headline": hd.get("headline"), "kind": kind,
            "pick": pk.get("pick"), "price": pk.get("price"), "prob": pk.get("prob"),
            "model_line": pk.get("model_line"), "stake": pk.get("stake"), "spread": pk.get("kind") == "spread"})
    except Exception as e:
        print(f"[og] {sport}/{ref}: {e}")
        return RedirectResponse("/og-image.png")
    try:
        with open(path, "wb") as f:
            f.write(png)
    except Exception:
        pass
    return Response(content=png, media_type="image/png", headers=hdrs)


def _gamepage_warmer():
    time.sleep(240)
    while True:
        try:
            _gamepage_warm_once()
        except Exception as e:
            print(f"[gamepage] warm failed: {e}")
        try:
            import seo_pages as _seo
            _seo.warm_pages()
        except Exception as e:
            print(f"[seo] warm failed: {e}")
        try:
            import seo_pages as _seo
            n = _seo.indexnow_ping(_seo.preview_urls())
            if n:
                print(f"[indexnow] submitted {n} new urls")
        except Exception as e:
            print(f"[indexnow] {e}")
        try:
            _settle_ladder()
        except Exception as e:
            print(f"[ladder] settle failed: {e}")
        try:
            import promo_routes as _pr_mod
            c = _pr_mod._ladder_cache
            if c.get("data") is None or time.time() - c.get("t", 0) > 420:
                _pr_mod.build_ladder(force=True)
        except Exception as e:
            print(f"[ladder] warm failed: {e}")
        time.sleep(600)


@app.get("/api/perf/summary")
def perf_summary():
    """Totals per group from the same rows as the Command Center, so the
    homepage's record rows and the Command Center agree to the cent."""
    import perf_center
    d = perf_center.payload(SessionLocal, _posted_result, _posted_clv, _play_units, _is_push)
    out = {}
    for r in d.get("rows", []):
        g = out.setdefault(r[0], {"w": 0, "l": 0, "p": 0, "units": 0.0, "risk": 0.0, "sports": set()})
        g["w"] += r[6] == "W"; g["l"] += r[6] == "L"; g["p"] += r[6] == "P"
        g["units"] += r[7]
        if r[6] != "P":
            g["risk"] += r[5]
        g["sports"].add(r[1])
    for g in out.values():
        g["units"] = round(g["units"], 2)
        g["risk"] = round(g["risk"], 2)
        g["n"] = g["w"] + g["l"]
        g["graded"] = g["w"] + g["l"] + g["p"]
        g["sports"] = sorted(g["sports"])
    return JSONResponse({"generated": d.get("generated"), "groups": out},
                        headers={"Cache-Control": "public, max-age=300"})


@app.get("/api/perf/rows.csv")
def perf_rows_csv():
    """The same rows as /api/perf/rows as a CSV download, so anyone can check
    the Command Center's math in a spreadsheet."""
    import csv, io, perf_center
    d = perf_center.payload(SessionLocal, _posted_result, _posted_clv, _play_units, _is_push)
    pops = d.get("pops", {})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["group", "sport", "market", "date", "odds", "stake_u", "result", "units",
                "beat_close", "clv", "edge", "prob"])
    mk = {"sp": "spread", "ml": "moneyline", "pr": "prop"}
    for r in d.get("rows", []):
        w.writerow([pops.get(r[0], r[0]), r[1], mk.get(r[2], r[2]), r[3], r[4], r[5],
                    {"W": "win", "L": "loss", "P": "push"}.get(r[6], r[6]), r[7],
                    "" if r[8] is None else ("yes" if r[8] else "no"),
                    "" if r[9] is None else r[9], "" if r[10] is None else r[10],
                    "" if len(r) < 12 or r[11] is None else r[11]])
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=line-logic-graded-results.csv",
                             "Cache-Control": "public, max-age=300"})


def _merge_posted(plays, target, pending_only=False):
    """Overlay each play that was POSTED with exactly what was posted (number,
    price, probability, edge, stake, time), so every view shows the same play
    Today's Plays shows. Plays not posted pass through unchanged."""
    try:
        from models import PostedPlay
        d0 = dt.datetime.combine(target, dt.time.min)
        with SessionLocal() as db:
            rows = db.query(PostedPlay).filter(PostedPlay.play_date == d0).all()
            posted = {(r.sport, str(r.ref), r.kind): r for r in rows
                      if r.kind != "draw" and (not pending_only or _posted_result(db, r) is None)}
        for p in plays:
            kind = "spread" if p.get("kind") == "spread" else "moneyline"
            r = posted.get((p.get("sport"), str(p.get("id")), kind))
            if r is None:
                continue
            p.update({"pick": r.pick, "prob": round(r.prob, 3), "cal_prob": round(r.prob, 3),
                      "edge_pct": round(r.edge_pct, 1), "market_odds": r.price,
                      "stake_u": r.stake_u, "posted_at": r.posted_at.isoformat() + "Z",
                      "fair_odds": (-round(100 * r.prob / (1 - r.prob)) if r.prob >= 0.5
                                    else round(100 * (1 - r.prob) / r.prob)),
                      "is_play": True, "buy_line": r.buy_line,
                      "buy_price": (r.buy_price if r.buy_price is not None else
                                    (_ml_buy_to(r.sport, r.kind, r.prob, r.price) if r.kind != "spread" else None)),
                      "model_line": r.model_line, "caution": r.caution, "lead_min": _play_lead_min(r)})
            if kind == "spread" and isinstance(p.get("ats"), dict) and r.line is not None:
                p["ats"] = dict(p["ats"], line=r.line, line_str=_fmt_spread(r.line),
                                cover_prob=round(r.prob, 3))
    except Exception as e:
        print(f"[posted] merge failed: {e}")
    return plays


@app.get("/api/picks/free")
def free_picks(date: str | None = None):
    """The FOUR best plays of the day, LOCKED once chosen so the same picks stay
    listed all day (each showing its win/loss as games finish) and the record
    matches exactly what's shown — they no longer drop off when a game ends."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_day(target)
    from models import LockedPickSet
    d0 = dt.datetime.combine(target, dt.time.min)

    locked = None
    try:
        with SessionLocal() as db:
            row = db.query(LockedPickSet).filter_by(view="free", pick_date=d0).first()
            if row:
                locked = json.loads(row.payload)
    except Exception as e:
        print(f"[free] lock load failed: {e}")

    if locked is None:
        plays = [p for p in _gather_plays(target) if _as_spread_play(p)]
        for p in plays:
            try:
                _enrich_odds(p)
            except Exception:
                pass
        # value at a real price first (biggest edge), never raw win probability
        # Free Picks are the day's four biggest POSTED plays, shown exactly as
        # posted (number, price, edge, stake) so they match Today's Plays.
        ranked = [p for p in _merge_posted(plays, target, pending_only=True) if p.get("posted_at")]
        preview = False
        if not ranked:      # nothing posted yet: show the current value plays as a
            # PREVIEW and don't lock them (locking unposted numbers made Free Picks
            # show e.g. Fairfield +23 while the posted play was +24)
            ranked = [p for p in plays if _is_value_play(p) and p.get("kind") != "draw"]
            preview = True
        ranked.sort(key=lambda p: -float(p.get("edge_pct") or 0))
        strong = ranked[:4]
        import narrate
        budget = {"left": int(os.environ.get("AI_MAX_PER_REQUEST", "10"))}
        out = []
        for p in strong:
            p["reason"] = narrate.prose(_long_reason(p), kind="reason",
                                        sport=p["sport"], llm=LLM_COMPLETE, budget=budget)
            p["pick_side"] = (p.get("ctx") or {}).get("pick_side")   # keep for settling
            p.pop("score_key", None)
            p.pop("ctx", None)
            out.append(p)
        if preview:
            for p in out:
                p["preview"] = True
            return {"date": target.isoformat(), "picks": out, "locked": False, "preview": True}
        if out:                                   # lock the set for the day (once)
            try:
                with SessionLocal() as db:
                    if not db.query(LockedPickSet).filter_by(view="free", pick_date=d0).first():
                        db.add(LockedPickSet(view="free", pick_date=d0,
                                             payload=json.dumps(out, default=str)))
                        db.commit()
            except Exception as e:
                print(f"[free] lock save failed: {e}")
            _log_shown_picks("free", target, out)
        locked = out

    # each load: show every pick exactly as it was POSTED (number, price, stake)
    # and grade posted ones the way the official record does, at the posted number
    locked = _merge_posted(locked, target)
    posted_rows = {}
    try:
        from models import PostedPlay
        with SessionLocal() as db:
            for r in db.query(PostedPlay).filter(PostedPlay.play_date == d0).all():
                posted_rows[(r.sport, str(r.ref), r.kind)] = _posted_result(db, r)
    except Exception as e:
        print(f"[free] posted results failed: {e}")
    for p in locked:
        kind = "spread" if p.get("kind") == "spread" else "moneyline"
        key = (p.get("sport"), str(p.get("id")), kind)
        if key in posted_rows:
            p["result"] = posted_rows[key]
            p["official"] = True
            continue
        p["official"] = False
        _settle_locked_pick(p, target)
        if p.get("kind") == "spread":
            p["result"] = _ats_result_status(p["sport"], str(p["id"]))
        else:
            p["result"] = _pick_result_status(p["sport"], str(p["id"]))
    return {"date": target.isoformat(), "picks": locked, "locked": True}


def _settle_locked_pick(p, target):
    """Best-effort settle of a locked pick's game so its W/L shows even if that
    sport's board was never opened. No-op once a result already exists."""
    sport, ref = p.get("sport"), str(p.get("id"))
    if p.get("kind") == "spread":
        _settle_spread_pick(p, target)
        return
    side = p.get("pick_side")
    if not sport or not side or sport == "tennis":
        return
    from models import PickResult
    try:
        with SessionLocal() as db:
            if db.query(PickResult).filter_by(sport=sport, ref=ref).first():
                return
    except Exception:
        return
    g = None
    try:
        if sport == "soccer":
            import soccer_provider
            g = soccer_provider.get_game(target, ref, p.get("league") or "epl")
        elif sport == "ufc":
            import ufc_provider
            g = ufc_provider.get_game(target, ref)
        elif sport == "mlb":
            import mlb_provider
            g = mlb_provider.get_game(target, int(ref))
        else:
            sp = sports.get(sport)
            if sp and sp.game:
                g = sp.game(target, ref)
    except Exception:
        g = None
    if not g or g.get("status") != "finished" or not g.get("winner"):
        return
    try:
        with SessionLocal() as db:
            _record_result(db, sport, ref, side, g["winner"])
            db.commit()
    except Exception as e:
        print(f"[free] settle {sport}:{ref} failed: {e}")


def _settle_spread_pick(p, target):
    """Grade a locked spread pick ATS once its game is final (no-op after)."""
    sport, ref = p.get("sport"), str(p.get("id"))
    if _ats_result_status(sport, ref) is not None:
        return
    try:
        sp = sports.get(sport)
        g = sp.game(target, ref) if (sp and sp.game) else None
    except Exception:
        g = None
    if not g or g.get("status") != "finished":
        return
    try:
        with SessionLocal() as db:
            _grade_ats(db, sport, g)
    except Exception as e:
        print(f"[free] ats settle {sport}:{ref} failed: {e}")


def _pick_result_status(sport, ref):
    """Return 'win'/'loss'/None for a pick that has settled (for Free Picks)."""
    from models import PickResult
    try:
        with SessionLocal() as db:
            r = db.query(PickResult).filter_by(sport=sport, ref=str(ref)).first()
            if r is None:
                return None
            if _is_push(r):
                return "push"
            return "win" if r.correct else "loss"
    except Exception:
        return None


def _kelly_units(prob, american):
    """Quarter-Kelly stake in units (1u = 1% bankroll), capped at 4u. None when
    there's no edge. Display-only — never used to grade results."""
    try:
        prob = float(prob); american = float(american)
    except (TypeError, ValueError):
        return None
    b = american / 100.0 if american > 0 else 100.0 / abs(american)
    if b <= 0:
        return None
    f = prob - (1 - prob) / b
    if f <= 0:
        return None
    u = min(f * 0.25 * 100, 4)
    return round(u, 1) if u >= 0.1 else None


_HOT_PATH = "/data/hot_pick.json" if os.path.isdir("/data") else "hot_pick.json"


def _hot_load_all():
    try:
        import json
        with open(_HOT_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _hot_save_all(store):
    try:
        import json
        with open(_HOT_PATH, "w") as f:
            json.dump(store, f)
    except Exception:
        pass


@app.get("/api/picks/hot")
def hot_pick(date: str | None = None):
    """'Hot Pick of the Day' = the biggest-edge play we actually POSTED today (so
    it always matches Today's Plays, its price and its stake). Locked once
    chosen and persisted on the data volume; replaced only if the locked pick
    isn't a posted play (e.g. chosen by older rules) and nothing has graded."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    iso = target.isoformat()
    store = _hot_load_all()
    day = dt.datetime.combine(target, dt.time.min)
    try:
        from models import PostedPlay
        with SessionLocal() as db:
            rows = db.query(PostedPlay).filter(PostedPlay.play_date == day).all()
            posted = {(r.sport, str(r.ref)): r for r in rows}
            cur = store.get(iso)
            if cur and (cur.get("sport"), str(cur.get("id"))) in posted:
                pick = dict(cur)
                _hot_attach_result(pick)
                return {"date": iso, "pick": pick, "locked": True}
            pend = [r for r in rows if r.kind != "prop" and _posted_result(db, r) is None]
            if not pend:
                return {"date": iso, "pick": None, "locked": False}
            best = max(pend, key=lambda r: r.edge_pct)
            pick = {"sport": best.sport, "pick": best.pick, "match": best.match,
                    "prob": round(best.prob, 3), "edge_pct": round(best.edge_pct, 1),
                    "market_odds": best.price, "line": best.line, "kind": best.kind,
                    "event_time": best.event_time, "kelly_units": best.stake_u,
                    "id": best.ref, "posted_at": best.posted_at.isoformat() + "Z"}
    except Exception as e:
        print(f"[hot] failed: {e}")
        return {"date": iso, "pick": None, "locked": False}
    store[iso] = pick
    for old in sorted(store)[:-10]:
        store.pop(old, None)
    _hot_save_all(store)
    pick = dict(pick)
    _hot_attach_result(pick)
    return {"date": iso, "pick": pick, "locked": True}


def _hot_attach_result(pick):
    """Look up the locked pick's settled outcome (if its game has finished) and
    tag it win/loss so the card can show the result and fire confetti."""
    if not pick or pick.get("id") is None:
        return
    try:
        from models import PostedPlay
        with SessionLocal() as db:
            pp = db.query(PostedPlay).filter_by(sport=pick["sport"], ref=str(pick["id"]),
                                                kind=pick.get("kind") or "moneyline").first()
            if pp is not None:
                r = _posted_result(db, pp)
                if r in ("win", "loss", "push"):
                    pick["result"] = r
                    pick["settled"] = True
                return
    except Exception:
        pass
    if pick.get("kind") == "spread":
        r = _ats_result_status(pick["sport"], str(pick["id"]))
        if r in ("win", "loss", "push"):
            pick["result"] = r
            pick["settled"] = True
        return
    try:
        from models import PickResult
        with SessionLocal() as db:
            rr = (db.query(PickResult)
                    .filter_by(sport=pick["sport"], ref=str(pick["id"])).first())
        if rr is not None:
            pick["result"] = "win" if rr.correct else "loss"
            pick["settled"] = True
    except Exception:
        pass


@app.get("/api/officials/{sport}/{game_id}")
def officials(sport: str, game_id: str):
    """Officiating crew for a game — ASSIGNMENT plus, for MLB, the home-plate
    umpire's run/strikeout tendency computed from the free statsapi. NFL/NBA/NCAA
    referees are best-effort from ESPN (names only — no tendency feed exists)."""
    sp = (sport or "").lower()
    try:
        if sp == "mlb":
            from mlb_provider import get_officials
            data = get_officials(int(game_id))
            try:
                import umpire_stats
                hp = data.get("home_plate")
                if hp:
                    data["hp_tendency"] = umpire_stats.get_tendency(hp)
                    data["hp_runs_factor"] = umpire_stats.runs_factor(hp)
            except Exception:
                pass
            return data
        if sp in ("nba", "wnba", "nfl", "ncaaf", "ncaab", "wncaab"):
            from espn_provider import get_officials
            return get_officials(sp, game_id)
    except Exception as e:
        return {"sport": sp, "officials": [], "error": str(e)}
    return {"sport": sp, "officials": [], "unsupported": True}


@app.get("/api/umpires/refresh")
def umpires_refresh(days: int = 70, max_games: int = 120):
    """Fold recent FINAL games into the per-umpire tendency table (incremental).
    First backfill is API-heavy, so it's capped per call — hit it again while
    'more_pending' is true to continue."""
    import umpire_stats
    return umpire_stats.refresh(days=days, max_games=max_games)


@app.get("/api/umpires/diag")
def umpires_diag(name: str | None = None):
    import umpire_stats
    out = umpire_stats.summary()
    if name:
        out["tendency"] = umpire_stats.get_tendency(name)
        out["runs_factor"] = umpire_stats.runs_factor(name)
    return out


def _clv_proven_sports(min_n: int = 30, min_clv: float = 50.0):
    """Sports that have actually beaten the closing line (CLV >= min_clv%) over at
    least min_n graded picks. CLV is the honest proof a model beats the market —
    until a sport clears this bar we PREDICT it but must not RECOMMEND wagers on
    it, because its 'edges' haven't shown they're real. Protects users from the
    model's own overconfidence (e.g. tennis edges currently run ~23% CLV)."""
    from collections import defaultdict
    from models import PickResult
    from clv import american_to_prob
    n = defaultdict(int); beat = defaultdict(int)
    try:
        with SessionLocal() as db:
            for r in db.query(PickResult).all():
                if r.taken_odds is None or abs(r.taken_odds) < 100:
                    continue
                if r.close_odds is None or abs(r.close_odds) < 100:
                    continue
                if r.close_odds == r.taken_odds:
                    continue          # price never moved: no CLV evidence
                n[r.sport] += 1
                if american_to_prob(r.taken_odds) < american_to_prob(r.close_odds):
                    beat[r.sport] += 1
    except Exception:
        return set()
    return {s for s in n if n[s] >= min_n and 100.0 * beat[s] / n[s] >= min_clv}


@app.get("/api/calib")
def calib_params_all():
    """Per-sport calibration coefficients so the client can show the same honest,
    overconfidence-corrected probabilities and edges the backend uses."""
    from calibrate import calib_params
    sports = ("tennis", "mlb", "nba", "nfl", "nhl", "ncaabb", "ncaaf",
              "ncaab", "wncaab", "soccer", "ufc", "golf")
    out = {}
    for s in sports:
        try:
            a, b, n = calib_params(s)
            out[s] = {"a": round(a, 4), "b": round(b, 4), "n": n}
        except Exception:
            pass
    return out


@app.get("/api/value")
def value_board(date: str | None = None, min_edge: float = 2.0):
    """Cross-sport VALUE board: today's recommended +EV plays only, ranked by the
    model's edge over the live market. The 'what should I actually bet today' view.
    Honest by construction — a play appears solely when the model beats a real
    market price AND its sport has proven it beats the closing line, so no-edge
    chalk and unproven 'edges' never show up here."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_day(target)
    proven = _clv_proven_sports()
    out = []
    for p in _gather_plays(target):
        if p.get("sport") not in proven:
            continue
        p = dict(p)
        try:
            _enrich_odds(p)
        except Exception:
            continue
        e, mo, prob = p.get("edge_pct"), p.get("market_odds"), p.get("prob")
        cprob = p.get("cal_prob", prob)
        if e is None or mo is None or cprob is None or e < min_edge:
            continue
        stake = None
        try:
            b = (mo / 100.0) if mo > 0 else (100.0 / abs(mo))
            f = (b * cprob - (1 - cprob)) / b
            u = max(0.0, f * 0.25 * 100)
            stake = round(u, 1) if u >= 0.5 else 0
        except Exception:
            pass
        out.append({
            "sport": p["sport"], "id": p.get("id"),
            "match": p.get("match"), "pick": p.get("pick"),
            "prob": cprob, "raw_prob": prob,
            "market_odds": mo, "fair_odds": p.get("fair_odds"),
            "edge_pct": e, "stake": stake,
            "confidence": p.get("confidence"), "event_time": p.get("event_time"),
        })
    out.sort(key=lambda x: x["edge_pct"], reverse=True)
    return {"date": target.isoformat(), "count": len(out),
            "min_edge": min_edge, "proven_sports": sorted(proven), "plays": out}


@app.get("/api/picks/best")
def best_bets(date: str | None = None, sport: str | None = None,
              min_prob: float = 0.0, min_edge: float = 0.0):
    """Larger, filterable board with in-depth rationale (premium-style).
    Filterable by sport, model win% (min_prob) and market edge% (min_edge), all
    of which work for every sport including tennis."""
    import time as _tm
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    ck = (target.isoformat(), sport or "", float(min_prob), float(min_edge))
    hit = _best_cache.get(ck)
    if hit is None and ck[1:] == ("", 0.0, 0.0):
        try:                                 # warm start after a deploy
            with open("/data/best_cache.json") as f:
                d = json.load(f)
            if d.get("date") == ck[0] and _tm.time() - float(d.get("ts", 0)) < 6 * _BEST_TTL:
                hit = _best_cache[ck] = (float(d["ts"]), d["res"])
        except Exception:
            pass
    if hit and _tm.time() - hit[0] < _BEST_TTL:
        return hit[1]
    if hit and _tm.time() - hit[0] < 6 * _BEST_TTL and not getattr(_best_local, "force", False):
        # stale-while-revalidate: answer instantly, rebuild once in the background
        if not _best_rebuilding.get(ck):
            import threading
            _best_rebuilding[ck] = True

            def _rb():
                _best_local.force = True
                try:
                    best_bets(date=date, sport=sport, min_prob=min_prob, min_edge=min_edge)
                except Exception as e:
                    print(f"[best] background rebuild failed: {e}")
                finally:
                    _best_rebuilding.pop(ck, None)
            threading.Thread(target=_rb, daemon=True).start()
        return hit[1]
    _ensure_day(target)
    plays = [p for p in _gather_plays(target) if _as_spread_play(p)]
    posted_kind = {}
    try:
        from models import PostedPlay
        with SessionLocal() as db:
            for sp_, ref_, k_ in db.query(PostedPlay.sport, PostedPlay.ref, PostedPlay.kind).filter(
                    PostedPlay.play_date == dt.datetime.combine(target, dt.time.min)).all():
                if k_ not in ("draw", "prop"):
                    posted_kind[(sp_, str(ref_))] = k_
    except Exception as e:
        print(f"[best] posted kinds: {e}")
    for p in plays:
        try:
            _enrich_odds(p)
        except Exception:
            pass
        # a close game's spread play may go out on the moneyline (pick'em ML);
        # a game already posted keeps the market it was posted in
        pk_ = posted_kind.get((p.get("sport"), str(p.get("id"))))
        if pk_ == "moneyline" and p.get("kind") == "spread":
            _pickem_ml(p, force=True)
        elif pk_ is None:
            _pickem_ml(p)
        p["is_play"] = _is_value_play(p)
    _card_select(plays, target)
    _merge_posted(plays, target)
    # value plays first (by edge at the price), then everything else by edge
    plays.sort(key=lambda p: (not p.get("is_play"), -float(p.get("edge_pct") if p.get("edge_pct") is not None else -99)))
    import premium, narrate
    slate = [dict(p) for p in plays]        # stable snapshot for slate ranking
    budget = {"left": int(os.environ.get("AI_MAX_PER_REQUEST", "10"))}
    out = []
    for p in plays:
        if sport and p["sport"] != sport:
            continue
        if p["prob"] < min_prob:
            continue
        if min_edge > 0 and (p.get("edge_pct") is None or p.get("edge_pct", 0) < min_edge):
            continue                        # edge filter (needs a captured market line)
        try:
            p["reason"] = narrate.prose(_long_reason(p), kind="reason",
                                        sport=p["sport"], llm=LLM_COMPLETE, budget=budget)
            # premium "why it's a best bet" layer (paywall-ready)
            pf = premium.premium_facts(p, slate, SessionLocal)
            pf["text"] = narrate.prose(pf["text"], kind="premium",
                                       sport=p["sport"], llm=LLM_COMPLETE, budget=budget)
            p["premium"] = pf
        except Exception as _pe:
            print(f"[best] enrich failed for {p.get('sport')}/{p.get('id')}: {_pe}")
        p.pop("score_key", None)
        p.pop("ctx", None)
        out.append(p)
    # log the posted PLAYS (so the Best Bets record reflects real bets, not chalk)
    if not sport and min_prob == 0.0 and min_edge == 0.0:
        _log_shown_picks("best", target, [p for p in out if p.get("is_play")])
        _post_plays(target, [p for p in out if p.get("is_play")])
        try:
            from models import PostedPlay
            with SessionLocal() as db:
                n_props = db.query(PostedPlay.id).filter(
                    PostedPlay.play_date == dt.datetime.combine(target, dt.time.min),
                    PostedPlay.kind == "prop").count()
            _post_plays(target, _prop_card(target, CARD_PROPS_MAX - n_props))
        except Exception as e:
            print(f"[best] prop plays failed: {e}")
    res = {"date": target.isoformat(), "count": len(out), "picks": out,
           "plays": sum(1 for p in out if p.get("is_play"))}
    _best_cache[ck] = (_tm.time(), res)
    if ck[1:] == ("", 0.0, 0.0):            # the default board survives restarts
        try:
            with open("/data/best_cache.json", "w") as f:
                json.dump({"ts": _best_cache[ck][0], "date": ck[0], "res": res}, f, default=str)
        except Exception:
            pass
    return res


_best_cache = {}
_best_rebuilding = {}
import threading as _bb_thr
_best_local = _bb_thr.local()
_BEST_TTL = 300


_HC_DEFAULT = {"nba": 2.5, "wnba": 2.5, "nfl": 2.0, "ncaaf": 2.5,
               "ncaab": 3.5, "wncaab": 3.0}

def _team_writeup(g, sport):
    league = sport.upper()
    H, A = g["home"], g["away"]
    favHome = g["prob_home"] >= 0.5
    fav = H if favHome else A
    dog = A if favHome else H
    favp = round((g["prob_home"] if favHome else 1 - g["prob_home"]) * 100)
    margin = abs(g.get("exp_margin") or 0)
    home_side = "on a neutral site" if g.get("neutral") else ("at home" if favHome else "on the road")
    paras = []

    # P1 — the pick, the records, and the raw rating gap (the "spreadsheet")
    p1 = [f"The model makes {fav['name']} the {league} pick at {favp}% to win, playing {home_side}."]
    if fav.get("record") and dog.get("record"):
        p1.append(f"They come in {fav['record']} to {dog['name']}'s {dog['record']}.")
    hr, ar = g.get("home_rating"), g.get("away_rating")
    if hr is not None and ar is not None:
        fr, dr = (hr, ar) if favHome else (ar, hr)
        p1.append(f"On raw team strength the rating model has {fav['name']} at {fr:.0f} and "
                  f"{dog['name']} at {dr:.0f} — a {abs(hr - ar):.0f}-point gap before any "
                  f"game-specific adjustment.")
    paras.append(" ".join(p1))

    # P2 — model line vs market line: where the model disagrees (the edge)
    p2 = [f"Its projected final margin is {fav['name']} by {margin:.0f}."]
    odds = g.get("odds") or {}
    sph = odds.get("spread_home")
    if sph is not None:
        model_home = g.get("exp_margin") or 0      # model home-relative margin
        market_home = -sph                          # market home-relative margin
        diff = model_home - market_home
        mfav = H if sph < 0 else A
        if abs(diff) >= 0.5:
            vteam = H if diff > 0 else A
            p2.append(f"The market has {mfav['name']} laying {abs(sph):.1f}; the model's fair "
                      f"number is {fav['name']} -{margin:.1f}. That's a {abs(diff):.1f}-point "
                      f"disagreement, and the value lands on {vteam['name']} against the market line.")
        else:
            p2.append(f"The market has {mfav['name']} -{abs(sph):.1f}, essentially in line with "
                      f"the model — little betting edge here even though there's a clear favorite.")
    else:
        p2.append("No market spread is posted yet, so this is the model's standalone projection.")
    mt, at = odds.get("total"), g.get("avg_total")
    if at is not None and mt is not None:
        p2.append(f"On the total, the model projects {at:.0f} to the market's {mt:.1f}.")
    elif at is not None:
        p2.append(f"Projected combined total is about {at:.0f}.")
    paras.append(" ".join(p2))

    # P3 — the situational adjustments actually applied (home court, rest, injuries)
    p3 = []
    hc = g.get("home_edge_pts")
    if sport == "nhl":
        p3.append(f"Home ice is worth about {(hc if hc is not None else 0.15):.2f} goals to {H['name']} in the model.")
    elif g.get("neutral") and (hc is None or abs(hc) < 0.05):
        p3.append("It's a neutral site, so no home-court edge is applied.")
    else:
        hcpts = hc if hc is not None else _HC_DEFAULT.get(sport, 2.5)
        p3.append(f"{H['name']} get about {abs(hcpts):.1f} points of home-court edge baked in.")
    rest = g.get("rest") or {}
    hd, ad = rest.get("home_days"), rest.get("away_days")
    if hd is not None and ad is not None and hd != ad:
        fresher = H if hd > ad else A
        p3.append(f"On rest, {fresher['name']} are fresher ({hd} days to {ad}) and the model leans that way.")
    inj = g.get("injuries") or {}
    net = inj.get("net_pts")
    nplayers = len(inj.get("home") or []) + len(inj.get("away") or [])
    if net and abs(net) >= 0.5 and nplayers:
        iside = H if net > 0 else A
        p3.append(f"Injuries are priced in: the current report shifts the line about {abs(net):.1f} "
                  f"points toward {iside['name']} ({nplayers} player{'s' if nplayers != 1 else ''} accounted for).")
    if p3:
        paras.append(" ".join(p3))

    # P4 — confidence + an accurate caveat
    paras.append(f"Model confidence on this game: {g.get('confidence','')}. It blends team "
                 f"ratings, home court, rest, and the injuries posted at the last data sync — but "
                 f"it can't see news that breaks after that, so confirm late lineup and availability "
                 f"before you bet.")
    return "\n\n".join(paras)


_TEAM_AI_PROMPT = """You are a {league} analyst writing a short game preview.
Use ONLY these facts; invent nothing. 2-3 tight paragraphs on why the model favors the pick,
covering records, the projected margin, and home/road. Natural prose, no markdown.

FACTS:
{facts}
"""


def _ncaabb_writeup(g):
    """Multi-paragraph analysis for a college baseball game, honest about scope."""
    fav = g["home"] if g["prob_home"] >= 0.5 else g["away"]
    dog = g["away"] if g["prob_home"] >= 0.5 else g["home"]
    favp = round((g["prob_home"] if g["prob_home"] >= 0.5 else 1 - g["prob_home"]) * 100)
    margin = abs(g["exp_margin"])
    home_side = "at home" if g["prob_home"] >= 0.5 else "on the road"
    factors = g.get("factors") or []
    model = g.get("model", "")
    paras = []
    p1 = [f"The model makes {fav['name']} the pick at {favp}% to win, playing {home_side}."]
    if fav["record"] and dog["record"]:
        p1.append(f"Season records: {fav['name']} at {fav['record']} versus "
                  f"{dog['name']} at {dog['record']}.")
    paras.append(" ".join(p1))

    run_fact = next((f for f in factors if "Run model" in f), None)
    rpi_fact = next((f for f in factors if "RPI" in f), None)
    if run_fact:
        tot = g.get("avg_total")
        paras.append("This projection uses the full run-expectancy engine — the same "
                     "model as MLB — driven by each team's actual offense and pitching. "
                     + run_fact + (f" Projected total: about {tot} runs." if tot else ""))
    elif rpi_fact:
        paras.append("Strength of schedule matters enormously in college baseball, where "
                     "a team can pad its record against weak opponents. " + rpi_fact +
                     " — RPI weighs who they've actually played, and the model leans on it "
                     "to correct raw win-loss records.")
    else:
        paras.append("Note: detailed team stats and RPI weren't available for this matchup, "
                     "so the projection rests on win-loss records and ranking alone — treat "
                     "the edge as lower-confidence.")

    tail = (f"Projected margin is about {margin:.0f} run{'s' if margin != 1 else ''} "
            f"in {fav['name']}'s favor. Model confidence: {g['confidence']}.")
    if model != "run-expectancy":
        tail += (" Honest caveat: this is a team-strength model — ESPN's free college feed "
                 "doesn't expose probable starters or bullpen usage, so confirm the weekend "
                 "rotation yourself.")
    else:
        tail += (" Caveat: team-level offense and pitching drive this; it does not yet model "
                 "the specific weekend starter, so confirm the probable pitcher yourself.")
    paras.append(tail)
    return "\n\n".join(paras)


def _nhl_writeup(g):
    """Hockey analysis writeup, honest about scope (no goalie/injury data)."""
    fav = g["home"] if g["prob_home"] >= 0.5 else g["away"]
    dog = g["away"] if g["prob_home"] >= 0.5 else g["home"]
    favp = round((g["prob_home"] if g["prob_home"] >= 0.5 else 1 - g["prob_home"]) * 100)
    home_side = "at home" if g["prob_home"] >= 0.5 else "on the road"
    factors = g.get("factors") or []
    total = g.get("avg_total")
    paras = []
    p1 = [f"The model makes {fav['name']} the pick at {favp}% to win, playing {home_side}."]
    if fav["record"] and dog["record"]:
        p1.append(f"Records (W-L-OTL): {fav['name']} {fav['record']} versus {dog['name']} {dog['record']}.")
    paras.append(" ".join(p1))

    xg_fact = next((f for f in factors if "xG model" in f), None)
    if xg_fact:
        paras.append("This uses a Poisson goals model: each side's expected goals come from their "
                     "scoring and goals-against rates against the opponent, with home ice. "
                     + xg_fact + (f" Projected total: about {total} goals." if total else ""))
    else:
        paras.append("Note: team goal stats weren't available for this matchup, so the projection "
                     "rests on records alone, treat the edge as lower-confidence.")

    paras.append("Hockey is high-variance, a hot goalie or an OT bounce swings games, so weigh the "
                 "edge accordingly. The model uses team goals-for/against and home ice; it does not "
                 "yet account for the starting goalie, injuries, or rest, so confirm the projected "
                 f"starter yourself. Model confidence: {g['confidence']}.")
    return "\n\n".join(paras)


def _team_analysis(g, sport):
    # The deterministic writeup pulls the model line, market line, ratings, rest
    # and injuries into one accurate preview — richer and safer than the old AI
    # prompt (which saw only records + margin and could drift off the real
    # inputs), and it doesn't depend on LLM credits. So it's the source of truth.
    return _team_writeup(g, sport)


# Active months per sport (1-12). Out-of-season sports are hidden from the home
# grid + menu and reappear when their season window opens (windows are generous
# on the front edge so a sport returns ahead of its first games).
SPORT_SEASON = {
    "tennis": set(range(1, 13)),
    "soccer": set(range(1, 13)),
    "mlb":    {3, 4, 5, 6, 7, 8, 9},   # regular season; auto-hides Oct-Feb offseason
    "nba":    {10, 11, 12, 1, 2, 3, 4, 5, 6},
    "wnba":   {5, 6, 7, 8, 9, 10},
    "nhl":    {9, 10, 11, 12, 1, 2, 3, 4, 5, 6},
    "ncaabb": {2, 3, 4, 5, 6},
    "nfl":    {8, 9, 10, 11, 12, 1, 2},
    "ncaaf":  {8, 9, 10, 11, 12, 1},
    "ncaab":  {10, 11, 12, 1, 2, 3, 4},
    "wncaab": {10, 11, 12, 1, 2, 3, 4},
    "ufc":    set(range(1, 13)),
}


@app.get("/api/sports")
def sports_meta():
    """Registry metadata so the frontend builds its tabs/tiles/labels/colors
    dynamically. Adding a sport in sports.py surfaces it here automatically.
    Each entry carries an `active` flag (in-season) so the UI can hide
    out-of-season sports."""
    meta = sports.public_meta()
    mo = dt.date.today().month
    # Force-hide sports regardless of season. NBA is now in season (tips late Oct),
    # so it's shown; WNBA's season is over, so it's hidden by default. Override with
    # the HIDDEN_SPORTS env var (comma-separated keys, or empty to show all).
    _hs = os.environ.get("HIDDEN_SPORTS")
    # Golf is hidden by default now (we don't track it, and it's volatile).
    # Set HIDDEN_SPORTS to override (e.g. "" shows all, "wnba" re-enables golf).
    # wncaab (women's CBB) hidden by request. MLB is handled by its season window
    # (SPORT_SEASON) now, so it hides in the offseason and returns in spring on its
    # own — no need to list it here.
    hidden = {s.strip().lower() for s in
              ((_hs if _hs is not None else "wnba,golf,wncaab").split(",")) if s.strip()}
    for entry in meta:
        in_season = mo in SPORT_SEASON.get(entry["key"], set(range(1, 13)))
        entry["active"] = in_season and entry["key"] not in hidden
    # Golf is served by a dedicated leaderboard view, not the matchup registry,
    # so it isn't in sports.py SPORTS. Surface it here so the home grid shows it \u2014
    # but let HIDDEN_SPORTS hide it like any other sport (set HIDDEN_SPORTS to
    # include "golf" to remove it, no code change needed).
    if "golf" not in hidden and not any(e.get("key") == "golf" for e in meta):
        meta.append({"key": "golf", "label": "Golf", "emoji": "\u26F3",
                     "color": "#3f9b59", "team": False, "has_props": False,
                     "blurb": "Leaderboards \u00b7 projections \u00b7 matchups",
                     "active": True})
    return meta


# ----------------------------- SOCCER (multi-league) -----------------------
# Defined BEFORE the generic /api/{sport}/... routes so these literal paths win
# route matching and the league query param is honored.
@app.get("/api/soccer/leagues")
def soccer_leagues():
    import soccer_provider
    return {"leagues": soccer_provider.leagues()}


def _settle_soccer(games):
    """Grade finished soccer matches into PickResult (home/away/draw). A draw
    means a moneyline 'to win' pick was wrong."""
    try:
        with SessionLocal() as db:
            for g in games:
                if g.get("status") != "finished" or not g.get("winner"):
                    continue
                _sp = {"home": g["prob_home"], "draw": (g.get("prob_draw") or 0.0),
                       "away": g["prob_away"]}
                predicted = max(_sp, key=_sp.get)
                _record_result(db, "soccer", g["id"], predicted, g["winner"])
            db.commit()
    except Exception as e:
        print(f"[soccer] settle failed: {e}")


@app.get("/api/soccer/games")
def soccer_games(date: str | None = None, league: str | None = None):
    import soccer_provider
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    lg = league or "all"
    if lg in ("all", "today"):
        games = soccer_provider.get_today(target)
    else:
        games = soccer_provider.get_games(target, lg)
    # Attach real 3-way odds for the viewed league and snapshot the predicted
    # side so soccer can track units/CLV (quota-light: one league at a time,
    # cached; no-ops without an odds key, quota, or a match).
    if lg not in ("all", "today"):
        try:
            import odds_api
            if odds_api.enabled():
                sodds = odds_api.get_soccer_odds(lg) or {}
                for g in games:
                    if not g.get("odds"):
                        o = sodds.get(_norm_team(g["home"]["name"]) + "|" + _norm_team(g["away"]["name"]))
                        if o:
                            g["odds"] = {"ml_home": o.get("ml_home"), "ml_draw": o.get("ml_draw"),
                                         "ml_away": o.get("ml_away"), "books": o.get("books")}
                    if g.get("odds"):
                        sp = {"home": g.get("prob_home", 0), "draw": g.get("prob_draw", 0),
                              "away": g.get("prob_away", 0)}
                        side = max(sp, key=sp.get)
                        taken = {"home": g["odds"].get("ml_home"), "draw": g["odds"].get("ml_draw"),
                                 "away": g["odds"].get("ml_away")}.get(side)
                        if taken is not None:
                            try:
                                _snapshot_odds("soccer", str(g["id"]), side, int(round(taken)))
                            except Exception:
                                pass
        except Exception as e:
            print(f"[soccer] odds attach failed: {e}")
    _lock_pregame("soccer", games)
    _settle_soccer(games)
    return {"games": games, "league": ("all" if lg in ("all", "today") else lg),
            "leagues": soccer_provider.leagues()}


def _settle_ufc(games):
    """Grade finished bouts into PickResult (predicted = higher win prob)."""
    try:
        with SessionLocal() as db:
            for g in games:
                if g.get("status") != "finished" or not g.get("winner"):
                    continue
                predicted = "home" if g["prob_home"] >= g["prob_away"] else "away"
                _record_result(db, "ufc", g["id"], predicted, g["winner"])
            db.commit()
    except Exception as e:
        print(f"[ufc] settle failed: {e}")


@app.get("/api/ufc/games")
def ufc_games(date: str | None = None):
    import ufc_provider
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    games = ufc_provider.get_games(target)
    _attach_odds("ufc", games)
    _settle_ufc(games)
    _attach_splits("ufc", games)
    label = games[0]["event_label"] if games else "UFC"
    return {"games": games, "event": label}


@app.get("/api/ufc/game/{game_id}")
def ufc_game(game_id: str, date: str | None = None):
    import ufc_provider
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    g = ufc_provider.get_game(target, game_id)
    if g:
        _attach_odds_one("ufc", g)
        tale = None
        try:
            tale = ufc_provider.fighter_tale(target, g)   # API-Sports (lazy, cached)
        except Exception as e:
            print(f"[ufc] tale failed: {e}")
        try:
            tale = ufc_provider.tale_from_model(g, tale)  # fill gaps from ufcstats data
        except Exception as e:
            print(f"[ufc] tale fill failed: {e}")
        if tale:
            g["tale"] = tale
    return g or {"error": "not found"}


@app.get("/api/ufc/model")
def ufc_model_status(a: str = "", b: str = "", wc: str = "", refresh: int = 0):
    """Fighter-model status (build date, fights, blend weights, 2015-26 backtest,
    names it couldn't match), or a head-to-head read: ?a=Fighter A&b=Fighter B."""
    import ufc_model
    out = {}
    if refresh:
        out["refresh"] = ufc_model.refresh(max_age_h=1)     # at most hourly from here
    ufc_model.ensure()
    if a and b:
        r = ufc_model.predict(a, b, wc=wc or None)
        out["read"] = r if r else {"error": "fighter not found", "a": bool(ufc_model.find(a, wc or None)),
                                   "b": bool(ufc_model.find(b, wc or None))}
    out["status"] = ufc_model.status()
    return out


@app.get("/api/mma/raw/{endpoint}")
def _mma_raw(endpoint: str, date: str | None = None, id: str | None = None,
             fight: str | None = None):
    """Inspect raw API-Sports MMA responses (for locking field mappings):
      /api/mma/raw/fights?date=YYYY-MM-DD
      /api/mma/raw/fighters?id=<fighterId>
      /api/mma/raw/statistics?fight=<fightId>
    """
    import apisports_mma
    if endpoint == "fights":
        params = {"date": date or dt.date.today().isoformat()}
        body = apisports_mma.raw_get("/fights", params)
    elif endpoint == "fighters":
        body = apisports_mma.raw_get("/fighters", {"id": id} if id else {})
    elif endpoint == "statistics":
        body = apisports_mma.raw_get("/fights/statistics/fighters",
                                     {"fight": fight} if fight else {})
    else:
        body = {"error": "endpoint must be: fights | fighters | statistics"}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# --- golf endpoints live in golf_routes.py (extracted to keep main.py small).
# Wrapped like the other routers: if the file is missing from a deploy, golf
# 404s but the site boots. ---
try:
    from golf_routes import router as _golf_router
    app.include_router(_golf_router)
except Exception as _e:
    print(f"[startup] golf router not loaded: {_e}")


@app.get("/api/mma/diag")
def _mma_diag():
    try:
        import apisports_mma
        return JSONResponse(apisports_mma.diag(), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/api/ufc/tale/diag")
def _ufc_tale_diag(name: str = "Ilia Topuria"):
    out = {}
    try:
        import ufcstats
        out["ufcstats"] = ufcstats.diag(name)
    except Exception as e:
        out["ufcstats_error"] = str(e)
    try:
        import apisports_mma
        out["apisports"] = apisports_mma.diag()
    except Exception as e:
        out["apisports_error"] = str(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/soccer/game/{game_id}")
def soccer_game(game_id: str, date: str | None = None, league: str | None = None):
    import soccer_provider
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    lg = league or soccer_provider.DEFAULT_LEAGUE
    g = soccer_provider.get_game(target, game_id, lg)
    if g:
        try:
            import espn_depth, understat
            slug = soccer_provider._SLUG.get(lg, lg)
            d = espn_depth.match_depth("soccer", g["home"]["name"], g["away"]["name"], league=slug)
            xg = understat.xg_bars(lg, g["home"]["name"], g["away"]["name"])
            if d and xg:
                d["bars"] = xg + d["bars"]
                d["source"] = "ESPN + Understat"
            elif not d and xg:
                d = {"source": "Understat",
                     "away": {"name": g["away"]["name"], "bio": []},
                     "home": {"name": g["home"]["name"], "bio": []}, "bars": xg}
            if d:
                g["depth"] = d
        except Exception as e:
            print(f"[soccer] depth failed: {e}")
    return g or {"error": "not found"}


@app.get("/api/soccer/stats/diag")
def _soccer_stats_diag(league: str | None = None):
    try:
        lg = league or "epl"
        import espn_depth, understat, soccer_provider
        esp = espn_depth.diag("soccer", soccer_provider._SLUG.get(lg, lg))
        und = understat.diag(lg)
        return JSONResponse({"league": lg, "espn": esp, "understat": und},
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/api/soccer/props/{game_id}")
def soccer_props(game_id: str, date: str | None = None,
                 league: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    lg = league or soccer_provider.DEFAULT_LEAGUE
    try:
        g = soccer_provider.get_game(target, game_id, lg)
        if g:
            b = _book_props("soccer", g)
            if b:
                return _enrich_props("soccer", game_id, target,
                                     {"game_id": game_id, "props": b,
                                      "source": "book"}, g.get("status"), lg)
    except Exception as e:
        print(f"[soccer] props failed: {e}")
    return {"props": []}


@app.get("/api/soccer/boxscore/{game_id}")
def soccer_boxscore(game_id: str, date: str | None = None, league: str | None = None):
    import soccer_provider
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    lg = league or soccer_provider.DEFAULT_LEAGUE
    return soccer_provider.get_boxscore(target, game_id, lg)


@app.get("/api/{sport}/plays/{game_id}")
def game_plays(sport: str, game_id: str):
    """Live play-by-play for one game. MLB uses the official stats API (its ids
    aren't ESPN ids); everything else uses the ESPN summary `plays` feed."""
    sport = sport.lower()
    try:
        if sport == "mlb":
            import mlb_provider as MP
            return MP.get_plays(game_id)
        import espn_provider as EP
        return EP.get_plays(sport, game_id)
    except Exception as e:
        return {"supported": True, "plays": [], "count": 0, "error": str(e)[:120]}


@app.get("/api/{sport}/games")
def team_games(sport: str, date: str | None = None, debug: int = 0):
    # College baseball has its own dedicated handler (Highlightly + ESPN). This
    # generic route is registered BEFORE /api/ncaabb/games, so without this
    # delegation it would shadow it and return [] for every college game. That
    # shadowing was the root cause of college baseball never displaying.
    if sport == "ncaabb":
        return ncaabb_games(date=date, debug=debug)
    if sport == "nhl":
        return nhl_slate(date=date, debug=debug)
    s = sports.get(sport)
    if not s or s.kind != "espn":      # only nba/nfl are served here
        return []
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        games = s.games(target)
    except Exception as e:
        print(f"[{sport}] games failed: {e}")
        return []
    games = _attach_odds(sport, games)
    try:
        with SessionLocal() as db:
            wrote = False
            for g in games:
                if g.get("status") == "finished" and g.get("winner") in ("home", "away"):
                    predicted = "home" if g["prob_home"] >= 0.5 else "away"
                    _record_result(db, sport, g["id"], predicted, g["winner"])
                    wrote = True
                    try:
                        _grade_ats(db, sport, g)     # grade ATS vs opening spread
                    except Exception as _e:
                        print(f"[ats] {sport}/{g.get('id')} skipped: {_e}")
            if wrote:
                db.commit()
    except Exception as e:
        print(f"[accuracy] {sport} log skipped: {e}")
    try:
        import game_store
        game_store.save_games(sport, target, games)
    except Exception:
        pass
    if _ph is not None:
        _ph.record(sport, target, games)
    _attach_splits(sport, games)
    return games


def _attach_splits(sport, games):
    """Betting splits on each unfinished game (cached; warmed in the background)."""
    try:
        import splits as _spl
        if sport in _spl.LEAGUES:
            for g in games:
                if g.get("status") != "finished":
                    m = _spl.match(sport, g, fetch_ok=False)
                    if m:
                        g["splits"] = m
    except Exception as e:
        print(f"[splits] {sport} attach skipped: {e}")


@app.get("/api/ncaabb/ping")
def ncaabb_ping():
    """
    Connectivity test that CANNOT hang. Each external host is pinged exactly once
    with a hard 3-second timeout, fully isolated so one failure never blocks the
    others, and NO per-game logic runs. Tells us definitively which hosts the
    Render server can reach and whether the Highlightly key authenticates.
    """
    import time as _t
    results = {}

    def _probe(label, method):
        t0 = _t.time()
        try:
            info = method()
            results[label] = {"ok": True, "ms": int((_t.time() - t0) * 1000), **info}
        except Exception as e:
            results[label] = {"ok": False, "ms": int((_t.time() - t0) * 1000),
                              "error": type(e).__name__, "detail": str(e)[:200]}

    def _espn():
        import httpx
        url = ("https://site.web.api.espn.com/apis/site/v2/sports/baseball/"
               "college-baseball/scoreboard")
        r = httpx.get(url, params={"limit": 5}, timeout=3.0)
        j = r.json()
        return {"status": r.status_code, "events": len(j.get("events", []) or [])}

    def _highlightly():
        import httpx
        import highlightly as hl
        if not hl.enabled():
            return {"note": "no key set / breaker open"}
        headers = {"x-rapidapi-key": hl.API_KEY}
        if hl.PLATFORM == "rapidapi":
            headers["x-rapidapi-host"] = hl.HOST
        r = httpx.get(hl.BASE + "/teams", params={"league": "NCAA"},
                      headers=headers, timeout=3.0)
        return {"status": r.status_code, "host": hl.HOST,
                "platform": hl.PLATFORM, "body": r.text[:300]}

    def _highlightly_matches():
        import httpx
        import highlightly as hl
        if not hl.enabled():
            return {"note": "no key set"}
        headers = {"x-rapidapi-key": hl.API_KEY}
        if hl.PLATFORM == "rapidapi":
            headers["x-rapidapi-host"] = hl.HOST
        # probe the games endpoint for the super-regional weekend
        r = httpx.get(hl.BASE + "/matches",
                      params={"league": "NCAA", "date": "2026-06-07",
                              "timezone": "America/Chicago"},
                      headers=headers, timeout=3.0)
        return {"status": r.status_code, "body": r.text[:400]}

    def _warrennolan():
        import httpx
        r = httpx.get("https://www.warrennolan.com/baseball/2026/rpi-live",
                      timeout=3.0,
                      headers={"User-Agent": "LineLogic/1.0 connectivity check"})
        return {"status": r.status_code, "bytes": len(r.text)}

    _probe("espn", _espn)
    _probe("highlightly", _highlightly)
    _probe("highlightly_matches", _highlightly_matches)
    _probe("warrennolan", _warrennolan)
    results["_summary"] = {
        "reachable": [k for k, v in results.items()
                      if isinstance(v, dict) and v.get("ok")],
        "note": "Each host hard-capped at 3s; total worst case ~9s.",
    }
    return results


@app.get("/api/ncaabb/hl-debug")
def ncaabb_hl_debug(team: str = "Texas"):
    """Deep diagnostic: hits several plausible Highlightly endpoints and shows the
    RAW response shape so we can see exactly what the direct platform returns."""
    import highlightly as hl
    out = {"enabled": hl.enabled(), "host": hl.HOST, "platform": hl.PLATFORM}
    if not hl.enabled():
        out["note"] = "Set HIGHLIGHTLY_API_KEY in Render to enable."
        return out
    import httpx
    headers = ({"x-rapidapi-key": hl.API_KEY, "x-rapidapi-host": hl.HOST}
               if hl.PLATFORM == "rapidapi" else {"x-api-key": hl.API_KEY})
    # try a range of likely endpoints/params and capture status + a small sample
    probes = [
        ("/teams?name=Texas&limit=3", "/teams", {"name": "Texas", "limit": 3}),
        ("/teams?league=NCAA&limit=3", "/teams", {"league": "NCAA", "limit": 3}),
        ("/teams?limit=3", "/teams", {"limit": 3}),
        ("/leagues?limit=10", "/leagues", {"limit": 10}),
        ("/baseball/teams?name=Texas", "/baseball/teams", {"name": "Texas", "limit": 3}),
    ]
    out["probes"] = {}
    for label, path, params in probes:
        try:
            r = httpx.get(hl.BASE + path, params=params, headers=headers, timeout=15)
            body = r.text[:600]
            out["probes"][label] = {"status": r.status_code, "body": body}
        except Exception as e:
            out["probes"][label] = {"error": str(e)}
    return out


@app.get("/api/ncaabb/debug")
def ncaabb_debug(date: str | None = None):
    """Diagnostic: shows raw ESPN counts per query variant AND what the real
    provider returns after processing, so we can see exactly where games drop."""
    import httpx
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    ds = target.strftime("%Y%m%d")
    nxt = (target + dt.timedelta(days=1)).strftime("%Y%m%d")
    prv = (target - dt.timedelta(days=1)).strftime("%Y%m%d")
    SB = "https://site.web.api.espn.com/apis/site/v2/sports/baseball/college-baseball/scoreboard"
    variants = {
        "single": {"dates": ds, "limit": 400},
        "range": {"dates": f"{prv}-{nxt}", "limit": 400},
    }
    out = {"date": target.isoformat(), "raw_espn": {}}
    for label, params in variants.items():
        try:
            r = httpx.get(SB, params=params, timeout=15)
            j = r.json()
            evs = j.get("events", []) or []
            sample = []
            for e in evs[:6]:
                comp = (e.get("competitions") or [{}])[0]
                cs = comp.get("competitors", [])
                names = [c.get("team", {}).get("displayName", "?") for c in cs]
                sample.append({"raw_date": e.get("date", ""), "teams": names})
            out["raw_espn"][label] = {"status": r.status_code, "event_count": len(evs),
                                      "sample": sample}
        except Exception as e:
            out["raw_espn"][label] = {"error": str(e)}
    # Highlightly games path (the new primary source)
    try:
        import highlightly as hl
        if hl.enabled():
            hg = hl.get_games(target)
            out["highlightly_games"] = {
                "enabled": True, "count": len(hg),
                "sample": [{"teams": x["away"]["name"] + " @ " + x["home"]["name"],
                            "status": x["status"], "time": x.get("event_time")}
                           for x in hg[:6]]}
        else:
            out["highlightly_games"] = {"enabled": False,
                                        "note": "no key or breaker open"}
    except Exception as e:
        import traceback
        out["highlightly_games"] = {"error": str(e), "trace": traceback.format_exc()[-600:]}
    # ESPN provider output
    try:
        from ncaab_baseball import get_games as espn_games, _cache
        _cache.clear()
        g = espn_games(target)
        out["espn_provider"] = {"count": len(g),
                                "sample": [x["away"]["name"] + " @ " + x["home"]["name"]
                                           for x in g[:6]]}
    except Exception as e:
        import traceback
        out["espn_provider"] = {"error": str(e), "trace": traceback.format_exc()[-600:]}
    # the ACTUAL endpoint the frontend calls (Highlightly-first, ESPN fallback)
    try:
        final = ncaabb_games(date=target.isoformat())
        if isinstance(final, dict):
            gl = final.get("games", final)
        else:
            gl = final
        out["FINAL_endpoint"] = {"count": len(gl),
                                 "sample": [x["away"]["name"] + " @ " + x["home"]["name"]
                                            for x in gl[:6]] if gl else []}
    except Exception as e:
        import traceback
        out["FINAL_endpoint"] = {"error": str(e), "trace": traceback.format_exc()[-600:]}
    return out


@app.get("/api/ncaabb/games")
def ncaabb_games(date: str | None = None, debug: int = 0):
    """College baseball games for a date. Tries BOTH sources and returns whichever
    has games (Highlightly preferred), so one source failing never yields an empty
    board when the other has data. ?debug=1 returns a diagnostic wrapper."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    diag = {"hl_enabled": False, "hl_count": 0, "hl_error": None,
            "espn_count": 0, "espn_error": None, "source": "none"}
    hl_games, espn_games = [], []
    # 1) Highlightly
    try:
        import highlightly as hl
        diag["hl_enabled"] = hl.enabled()
        if hl.enabled():
            hl_games = hl.get_games(target) or []
            diag["hl_count"] = len(hl_games)
    except Exception as e:
        diag["hl_error"] = str(e)[:200]
        print(f"[ncaabb] highlightly games failed: {e}")
    # 2) ESPN — fetch it whenever Highlightly didn't yield games (independent path)
    if not hl_games:
        try:
            from ncaab_baseball import get_games as espn_get
            espn_games = espn_get(target) or []
            diag["espn_count"] = len(espn_games)
        except Exception as e:
            diag["espn_error"] = str(e)[:200]
            print(f"[ncaabb] espn games failed: {e}")
    games = hl_games or espn_games
    diag["source"] = "highlightly" if hl_games else ("espn" if espn_games else "none")
    games = _attach_odds("ncaabb", games)   # attach market + snapshot pick line (units/CLV)
    # settle finished games for accuracy
    try:
        with SessionLocal() as db:
            wrote = False
            for g in games:
                if g.get("status") == "finished" and g.get("winner") in ("home", "away"):
                    predicted = "home" if g["prob_home"] >= 0.5 else "away"
                    _record_result(db, "ncaabb", g["id"], predicted, g["winner"])
                    wrote = True
            if wrote:
                db.commit()
    except Exception as e:
        print(f"[accuracy] ncaabb log skipped: {e}")
    try:
        import game_store
        game_store.save_games("ncaabb", target, games)
    except Exception:
        pass
    _NOCACHE = {"Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache", "Expires": "0"}
    if debug:
        return JSONResponse({"diag": diag, "count": len(games), "games": games},
                            headers=_NOCACHE)
    return JSONResponse(games, headers=_NOCACHE)


@app.get("/api/ncaabb/game/{game_id}")
def ncaabb_game(game_id: str, date: str | None = None):
    """One college baseball game with analysis writeup."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from ncaab_baseball import get_games
        games = get_games(target)
    except Exception:
        games = []
    g = next((x for x in games if str(x["id"]) == str(game_id)), None)
    if not g:
        return {"error": "not found"}
    g = dict(g)
    g["analysis"] = _ncaabb_writeup(g)
    g = _attach_odds_one("ncaabb", g)
    return g


@app.get("/api/nhl/games")
def nhl_slate(date: str | None = None, debug: int = 0):
    """NHL games for a date: ESPN scoreboard backbone + the Poisson xG model."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    games = []
    try:
        from nhl_games import get_games as nhl_get
        games = nhl_get(target) or []
    except Exception as e:
        print(f"[nhl] games failed: {e}")
    try:
        import injuries, schedule
        for g in games:
            if g.get("status") != "finished":
                injuries.game_adjust("nhl", g)
                schedule.game_adjust("nhl", g, target)
    except Exception as e:
        print(f"[nhl] injuries skipped: {e}")
    # attach odds so the puck-line spread gets snapshotted (opening line for ATS)
    try:
        games = _attach_odds("nhl", games)
    except Exception as e:
        print(f"[nhl] odds attach skipped: {e}")
    # settle finished games for accuracy + ATS (vs the opening puck line)
    try:
        with SessionLocal() as db:
            wrote = False
            for g in games:
                if g.get("status") == "finished" and g.get("winner") in ("home", "away"):
                    predicted = "home" if g["prob_home"] >= 0.5 else "away"
                    _record_result(db, "nhl", g["id"], predicted, g["winner"])
                    wrote = True
                    try:
                        _grade_ats(db, "nhl", g)
                    except Exception as _e:
                        print(f"[ats] nhl/{g.get('id')} skipped: {_e}")
            if wrote:
                db.commit()
    except Exception as e:
        print(f"[accuracy] nhl log skipped: {e}")
    try:
        import game_store
        game_store.save_games("nhl", target, games)
    except Exception:
        pass
    if _ph is not None:
        _ph.record("nhl", target, games)
    _attach_splits("nhl", games)
    _NOCACHE = {"Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache", "Expires": "0"}
    if debug:
        return JSONResponse({"count": len(games), "games": games}, headers=_NOCACHE)
    return JSONResponse(games, headers=_NOCACHE)


@app.get("/api/nhl/game/{game_id}")
def nhl_game(game_id: str, date: str | None = None):
    """One NHL game with analysis writeup."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from nhl_games import get_games
        games = get_games(target)
    except Exception:
        games = []
    g = next((x for x in games if str(x["id"]) == str(game_id)), None)
    if not g:
        return {"error": "not found"}
    g = dict(g)
    g["analysis"] = _nhl_writeup(g)
    g = _attach_odds_one("nhl", g)
    _attach_depth("nhl", g)
    return g


@app.get("/api/{sport}/boxscore/{game_id}")
def game_boxscore(sport: str, game_id: str, date: str | None = None):
    """Live player box score for one game (powers the per-game Live Stats tab)."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        if sport == "ncaabb":
            from ncaab_baseball import get_boxscore
            return get_boxscore(target, game_id)
        if sport == "mlb":
            from mlb_provider import get_boxscore
            return get_boxscore(target, int(game_id))
        from espn_provider import get_boxscore
        return get_boxscore(sport, target, game_id)
    except Exception as e:
        print(f"[{sport}] boxscore failed: {e}")
        return {"teams": []}


def _attach_depth(sport, g):
    """Attach season team depth (ESPN standings) to a team-sport game, lazy."""
    try:
        import espn_depth
        d = espn_depth.match_depth(sport, g["home"]["name"], g["away"]["name"])
        if d:
            g["depth"] = d
    except Exception as e:
        print(f"[{sport}] depth failed: {e}")
    return g


@app.get("/api/{sport}/depth/diag")
def _depth_diag(sport: str):
    try:
        import espn_depth
        return JSONResponse(espn_depth.diag(sport), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/api/{sport}/game/{game_id}")
def team_game(sport: str, game_id: str, date: str | None = None):
    if sport == "ncaabb":
        return ncaabb_game(game_id=game_id, date=date)
    if sport == "nhl":
        return nhl_game(game_id=game_id, date=date)
    s = sports.get(sport)
    if not s or s.kind != "espn":
        return {"error": "bad sport"}
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        g = s.game(target, game_id)
    except Exception as e:
        print(f"[{sport}] game failed: {e}")
        g = None
    if not g:
        return {"error": "not found"}
    g = dict(g)
    try:
        from betting import team_lines
        g["lines"] = team_lines(g["prob_home"], g["exp_margin"], sport)
    except Exception as e:
        print(f"[{sport}] lines failed: {e}")
    g = _attach_odds_one(sport, g)
    # the writeup reads the market line, so it's written after the odds attach
    # (it used to say "no market spread is posted yet" on priced games)
    g["analysis"] = _team_analysis(g, sport)
    _attach_depth(sport, g)
    return g


def _book_props(sport, g, allow_paid=True):
    """Resolve real sportsbook player props: SportsGameOdds (free tier includes
    props) first, then The Odds API. Returns a props list or None. Soccer
    passes its per-match league (one of 15) to SportsGameOdds.

    allow_paid=False skips the paid Odds-API fallback entirely — used by the
    background auto-logger so slate-wide prop logging never spends credits
    (it falls back to the model projection instead). Only a real user opening a
    game spends a paid prop credit."""
    home, away = g["home"]["name"], g["away"]["name"]
    sgo_league = None
    if sport == "soccer":
        try:
            import sgo_api
            sgo_league = sgo_api.SGO_SOCCER.get(g.get("league"))
        except Exception:
            sgo_league = None
        if not sgo_league:
            return None
    try:
        import sgo_api
        if sgo_api.enabled():
            # only the background sweep may spend the free monthly quota
            b = sgo_api.get_player_props(sport, home, away, league=sgo_league,
                                         fetch=not allow_paid)
            if sport == "mlb" and b:
                b = [p for p in b
                     if (p.get("stat") or "").strip().lower() != "points"]
            if b:
                return b
    except Exception as e:
        print(f"[{sport}] sgo props failed: {e}")
    if sport == "soccer":
        return None                       # no Odds-API soccer player props
    if not allow_paid:
        return None                       # background sweep: never spend credits
    try:
        import odds_api
        b = odds_api.get_player_props(sport, home, away)
        if b:
            return b
    except Exception as e:
        print(f"[{sport}] odds-api props failed: {e}")
    return None


# ===== NEW PROP FORMAT: actual / hit grading from the box score =====
# Map a prop's stat -> (box-score group hint, [candidate column labels]).
# group hint None = search every group. Column match is case-insensitive and
# prefix-tolerant; multi-column entries are summed (combo props like PRA).
_BOX_COLS = {
    "mlb": {
        # SportsGameOdds labels (lowercased) -> (box group hint, [columns])
        "batting basesonballs": ("batting", [["BB"]]),
        "batting doubles": ("batting", [["2B"]]),
        "batting hits": ("batting", [["H"]]),
        "batting homeruns": ("batting", [["HR"]]),
        "batting rbi": ("batting", [["RBI"]]),
        "batting stolenbases": ("batting", [["SB"]]),
        "batting strikeouts": ("batting", [["K"]]),
        "batting totalbases": ("batting", [["TB"]]),
        "batting triples": ("batting", [["3B"]]),
        "batting hits+runs+rbi": ("batting", [["H"], ["R"], ["RBI"]]),
        "pitching basesonballs": ("pitching", [["BB"]]),
        "pitching earnedruns": ("pitching", [["ER"]]),
        "pitching hits": ("pitching", [["H"]]),
        "pitching outs": ("pitching", [["OUT", "IP"]]),
        "pitching strikeouts": ("pitching", [["K", "SO"]]),
        # legacy / canonical aliases
        "strikeouts": ("pitching", [["K", "SO"]]),
        "hits": ("batting", [["H"]]),
        "total bases": ("batting", [["TB"]]),
        "home runs": ("batting", [["HR"]]),
        "rbis": ("batting", [["RBI"]]),
        "runs": ("batting", [["R"]]),
        "stolen bases": ("batting", [["SB"]]),
        "walks": ("pitching", [["BB"]]),
    },
    "nba": {
        "points": (None, [["PTS"]]),
        "rebounds": (None, [["REB"]]),
        "assists": (None, [["AST"]]),
        "threes": (None, [["3PT"]]),
        "3-pt made": (None, [["3PT"]]),
        "three pointers": (None, [["3PT"]]),
        "steals": (None, [["STL"]]),
        "blocks": (None, [["BLK"]]),
        "turnovers": (None, [["TO"]]),
        "points + rebounds + assists": (None, [["PTS"], ["REB"], ["AST"]]),
        "pts + reb + ast": (None, [["PTS"], ["REB"], ["AST"]]),
        "points + rebounds": (None, [["PTS"], ["REB"]]),
        "points + assists": (None, [["PTS"], ["AST"]]),
        "rebounds + assists": (None, [["REB"], ["AST"]]),
        "threepointersmade": (None, [["3PT"]]),
        "points+assists": (None, [["PTS"], ["AST"]]),
        "points+rebounds": (None, [["PTS"], ["REB"]]),
        "rebounds+assists": (None, [["REB"], ["AST"]]),
        "blocks+steals": (None, [["BLK"], ["STL"]]),
        "points+rebounds+assists": (None, [["PTS"], ["REB"], ["AST"]]),
    },
    "nfl": {
        "passing yards": ("passing", [["YDS"]]),
        "pass yards": ("passing", [["YDS"]]),
        "passing touchdowns": ("passing", [["TD"]]),
        "passing tds": ("passing", [["TD"]]),
        "interceptions": ("passing", [["INT"]]),
        "completions": ("passing", [["C/ATT", "COMP"]]),
        "rushing yards": ("rushing", [["YDS"]]),
        "rush yards": ("rushing", [["YDS"]]),
        "rushing attempts": ("rushing", [["CAR", "ATT"]]),
        "carries": ("rushing", [["CAR", "ATT"]]),
        "receiving yards": ("receiving", [["YDS"]]),
        "rec yards": ("receiving", [["YDS"]]),
        "receptions": ("receiving", [["REC"]]),
    },
    "soccer": {
        "shots": (None, [["totalshots", "shots"]]),
        "total shots": (None, [["totalshots", "shots"]]),
        "shots on target": (None, [["shotsontarget", "shotsongoal"]]),
        "shots on goal": (None, [["shotsontarget", "shotsongoal"]]),
        "goals": (None, [["totalgoals", "goals"]]),
        "assists": (None, [["goalassists", "assists"]]),
        "goals + assists": (None, [["totalgoals", "goals"], ["goalassists", "assists"]]),
        "saves": (None, [["saves"]]),
        "passes": (None, [["totalpasses", "passes"]]),
        "tackles": (None, [["totaltackles", "tackles"]]),
        "fouls": (None, [["foulscommitted", "fouls"]]),
        "tackles won": (None, [["effectivetackles", "totaltackles"]]),
    },
}


def _box_num(raw):
    """Parse a box-score cell to a number. 'made-att' / 'comp/att' -> first part."""
    if raw is None:
        raise ValueError("none")
    s = str(raw).strip()
    if not s or s in ("-", "--"):
        raise ValueError("blank")
    for sep in ("-", "/"):
        if sep in s:
            s = s.split(sep)[0]
    return float(s)


def _norm_name(s):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z ]", "", s.lower()).strip()


def _name_match(box_name, prop_name):
    a, b = _norm_name(box_name).split(), _norm_name(prop_name).split()
    if not a or not b:
        return False
    if " ".join(a) == " ".join(b):
        return True
    return a[-1] == b[-1] and a[0][:1] == b[0][:1]   # last name + first initial


def _actual_from_box(box, player, stat, sport):
    """Best-effort: a player's actual value for a stat from a parsed box score."""
    if not box or not box.get("teams"):
        return None
    spec = (_BOX_COLS.get(sport) or {}).get((stat or "").lower())
    if not spec:
        return None
    grp_hint, col_names = spec
    for team in box["teams"]:
        for grp in team.get("groups", []):
            if grp_hint and grp_hint not in (grp.get("title") or "").lower():
                continue
            cols = [str(c).lower() for c in (grp.get("columns") or [])]
            idxs = []
            for aliases in col_names:          # each term: match ANY alias, then SUM terms
                ci = None
                for cn in aliases:
                    cn = cn.lower()
                    ci = next((i for i, c in enumerate(cols)
                               if c == cn or c.startswith(cn)), None)
                    if ci is not None:
                        break
                if ci is None:
                    idxs = None
                    break
                idxs.append(ci)
            if not idxs:
                continue
            for row in grp.get("rows", []):
                if not _name_match(row.get("name", ""), player or ""):
                    continue
                stats = row.get("stats") or []
                try:
                    return round(sum(_box_num(stats[i]) for i in idxs), 1)
                except (IndexError, ValueError, TypeError):
                    return None
    return None


def _grade_prop(p):
    """Set hit (over/under/push) vs line and whether the model's lean was right."""
    line, actual = p.get("line"), p.get("actual")
    if line is None or actual is None:
        return
    try:
        line, actual = float(line), float(actual)
    except (ValueError, TypeError):
        return
    p["hit"] = "push" if actual == line else ("over" if actual > line else "under")
    lean = p.get("lean")
    if p["hit"] == "push":
        p["model_correct"] = None
    elif lean in ("over", "under"):
        p["model_correct"] = (lean == p["hit"])


_proj_cache = {}          # (sport, player, stat) -> (ts, projection)
_PROJ_TTL = 3 * 3600


def _project_from_games(games):
    """Recency-weighted projection from a last-N game log. Sorts by date
    (most recent first) when dates are usable; linear weights give the newest
    game ~N x the oldest. Falls back to a flat average when order is unknown."""
    vals = [g.get("value") for g in (games or [])
            if isinstance(g.get("value"), (int, float))]
    if not vals:
        return None
    dated = [(g.get("date") or "", g.get("value")) for g in games
             if isinstance(g.get("value"), (int, float))]
    if all(d for d, _ in dated) and len({d for d, _ in dated}) > 1:
        try:
            dated.sort(key=lambda x: x[0], reverse=True)   # most recent first
            ordered = [v for _, v in dated]
            n = len(ordered)
            acc = wsum = 0.0
            for i, v in enumerate(ordered):
                w = n - i
                acc += w * v
                wsum += w
            if wsum:
                return round(acc / wsum, 1)
        except Exception:
            pass
    return round(sum(vals) / len(vals), 1)


def _prop_log(sport, game_id, date, player, stat, line, league=None):
    try:
        if sport == "soccer":
            import soccer_provider
            return soccer_provider.get_prop_history(
                date, game_id, player, stat, line,
                league or soccer_provider.DEFAULT_LEAGUE)
        if sport == "mlb":
            from mlb_provider import get_prop_history
            return get_prop_history(date, int(game_id), player, stat, line)
        if sport in ("nba", "wnba", "nfl", "nhl"):
            from espn_provider import get_prop_history
            return get_prop_history(sport, date, game_id, player, stat, line)
    except Exception:
        return None
    return None


def _projection_for(sport, game_id, date, player, stat, line, league=None):
    key = (sport, (player or "").lower(), (stat or "").lower())
    c = _proj_cache.get(key)
    if c and time.time() - c[0] < _PROJ_TTL:
        return c[1]
    h = _prop_log(sport, game_id, date, player, stat, line, league)
    proj = _project_from_games((h or {}).get("games") or []) if h else None
    _proj_cache[key] = (time.time(), proj)
    return proj


_STAT_SYN = {
    "ks": "strikeouts", "k": "strikeouts", "so": "strikeouts",
    "pitcher strikeouts": "strikeouts", "strikeout": "strikeouts",
    "pts": "points", "reb": "rebounds", "rebound": "rebounds",
    "ast": "assists", "assist": "assists", "rbis": "rbi",
    "hr": "home runs", "homerun": "home runs", "homeruns": "home runs",
    "tb": "total bases", "rush yds": "rushing yards", "rec yds": "receiving yards",
    "pass yds": "passing yards", "3 pointers": "threes", "3pt made": "threes",
    "three pointers made": "threes", "passing tds": "passing touchdowns",
    "3 pt made": "threes", "3 pointers": "threes", "3pt made": "threes",
    "3s": "threes", "3 pointers made": "threes", "3 point made": "threes",
}


def _norm_player(s):
    return "".join(c for c in (s or "").lower() if c.isalnum())


def _norm_stat(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9+ ]", " ", s)
    s = re.sub(r"\b(player|total|o u|over under|prop|alt)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _STAT_SYN.get(s, s)


def _model_projection_map(sport, game_id, date):
    """{(player_norm, stat_norm): projection} from the model props, used to
    backfill book props that have no game-log projection (restores the
    projection that used to show before book lines became the source)."""
    try:
        if sport == "mlb":
            from mlb_provider import get_props
            mp = get_props(date, int(game_id))
        elif sport in ("nba", "wnba", "nfl", "ncaaf", "ncaab", "wncaab"):
            from espn_provider import get_props
            mp = get_props(sport, date, game_id)
        else:
            return {}
    except Exception as e:
        print(f"[{sport}] model projection map failed: {e}")
        return {}
    out = {}
    for p in (mp or {}).get("props", []):
        proj = p.get("projection")
        if proj is None:
            continue
        out[(_norm_player(p.get("player")),
             _norm_stat(p.get("label") or p.get("stat")))] = proj
    return out


def _enrich_projections(sport, game_id, date, props, league=None):
    """Best-effort, time-boxed parallel fill of `projection` for props that
    lack one (book lines). Cached per player+stat; whatever doesn't finish in
    the budget is filled lazily on the client instead."""
    if sport not in ("mlb", "nba", "wnba", "nfl", "soccer", "nhl"):
        return
    need = [p for p in props if p.get("projection") is None][:30]
    if not need:
        return
    ex = None
    try:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        futs = {ex.submit(_projection_for, sport, game_id, date,
                          p.get("player"), p.get("stat") or p.get("label"),
                          p.get("line"), league): p for p in need}
        deadline = time.time() + 7.0
        for fut in concurrent.futures.as_completed(
                futs, timeout=max(0.1, deadline - time.time())):
            p = futs[fut]
            try:
                pr = fut.result()
                if pr is not None:
                    p["projection"] = pr
            except Exception:
                pass
            if time.time() >= deadline:
                break
    except Exception:
        pass
    finally:
        if ex is not None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
    # backfill any still-missing projections from the model's own numbers
    missing = [p for p in props if p.get("projection") is None]
    if missing and sport in ("mlb", "nba", "wnba", "nfl"):
        mm = _model_projection_map(sport, game_id, date)
        if mm:
            for p in missing:
                k = (_norm_player(p.get("player")),
                     _norm_stat(p.get("stat") or p.get("label")))
                if k in mm:
                    p["projection"] = mm[k]


def _props_boxscore(sport, game_id, date, league=None):
    if sport == "soccer":
        import soccer_provider
        return soccer_provider.get_player_boxscore(
            date, game_id, league or soccer_provider.DEFAULT_LEAGUE)
    if sport == "mlb":
        from mlb_provider import get_boxscore
        return get_boxscore(date, int(game_id))
    if sport == "ncaabb":
        from ncaab_baseball import get_boxscore
        return get_boxscore(date, game_id)
    from espn_provider import get_boxscore
    return get_boxscore(sport, date, game_id)


_LIVE_OR_FINAL = ("live", "final", "finished", "in", "post",
                  "in_progress", "completed", "closed")
_FINAL_ONLY = ("final", "finished", "post", "completed", "closed")


def _enrich_props(sport, game_id, date, result, status, league=None):
    """Grade each prop's actual vs the line from the box score (cheap: one
    fetch). Pre-game props simply keep actual=None. Projection is passed
    through if the model already set it; book props get theirs lazily on the
    client via prop-history."""
    props = (result or {}).get("props") or []
    if not props:
        return result
    box = None
    if sport in ("mlb", "nba", "wnba", "nfl", "soccer") and status and str(status).lower() in _LIVE_OR_FINAL:
        try:
            box = _props_boxscore(sport, game_id, date, league)
        except Exception as e:
            print(f"[{sport}] props boxscore failed: {e}")
            box = None
    _enrich_projections(sport, game_id, date, props, league)
    for p in props:
        if box is not None and p.get("actual") is None:
            try:
                a = _actual_from_box(box, p.get("player"),
                                     p.get("stat") or p.get("label"), sport)
                if a is not None:
                    p["actual"] = a
            except Exception:
                pass
        _grade_prop(p)
    # Persist for model-quality tracking (separate from the betting record).
    # Grades are written ONLY from a FINAL box score: during a live game
    # `actual` is the running stat line, and writing it graded props at
    # whatever the player had when someone opened the page (Dec 17, 2026:
    # Zubac Under 14.5 graded at 2 points in the first quarter; he scored 16).
    final = bool(status) and str(status).lower() in _FINAL_ONLY
    try:
        import prop_tracking as PT
        with SessionLocal() as _db:
            PT.log_props(_db, sport, game_id, props,
                         pregame=not (status and str(status).lower() in _LIVE_OR_FINAL))
            done = {}
            for p in (props if final else []):
                a = p.get("actual")
                if a is None:
                    continue
                st = (p.get("stat") or p.get("label") or "").strip().lower()
                nm = (p.get("player") or "").strip().lower()
                if nm and st:
                    done[(nm, st)] = a
            if done:
                PT.grade_props(_db, sport, game_id, done)
    except Exception as _pe:
        print(f"[{sport}] prop tracking failed: {_pe}")
    result["graded"] = (box is not None)
    return result


@app.get("/api/mlb/props/{game_id}")
def mlb_props(game_id: int, date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    status = None
    # 1) real sportsbook lines: SportsGameOdds (free props) then The Odds API
    try:
        from mlb_provider import get_game
        g = get_game(target, game_id)
        if g:
            status = g.get("status")
            b = _book_props("mlb", g)
            if b:
                return _enrich_props("mlb", game_id, target,
                                     {"game_id": game_id, "props": b,
                                      "source": "book"}, status)
    except Exception as e:
        print(f"[mlb] book props failed: {e}")
    # 2) fall back to model projections
    try:
        from mlb_provider import get_props
        return _enrich_props("mlb", game_id, target,
                             get_props(target, game_id), status)
    except Exception as e:
        print(f"[mlb] props failed: {e}")
        return {"props": []}


@app.get("/api/{sport}/props/{game_id}")
def team_props(sport: str, game_id: str, date: str | None = None,
               allow_paid: bool = True):
    if sport not in ("nba", "wnba", "nfl"):
        return {"props": []}
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    status = None
    # 1) real sportsbook lines: SportsGameOdds (free props) then The Odds API
    try:
        from espn_provider import get_game
        g = get_game(sport, target, game_id)
        if not g:
            # get_game can miss (cache/date edge). Rebuild the teams from the slate
            # so book props still resolve — the books have the lines either way.
            try:
                slate = team_games(sport, target.isoformat())
                for row in ((slate.get("games") if isinstance(slate, dict) else slate) or []):
                    if str(row.get("id") or row.get("game_id")) == str(game_id):
                        g = {"home": row.get("home") or {}, "away": row.get("away") or {},
                             "status": row.get("status")}
                        break
            except Exception:
                g = None
        if g:
            status = g.get("status")
            b = _book_props(sport, g, allow_paid=allow_paid)
            if b:
                return _enrich_props(sport, game_id, target,
                                     {"game_id": game_id, "props": b,
                                      "source": "book"}, status)
    except Exception as e:
        print(f"[{sport}] book props failed: {e}")
    # 2) fall back to model projections
    try:
        from espn_provider import get_props
        res = _enrich_props(sport, game_id, target,
                            get_props(sport, target, game_id), status)
        if (res or {}).get("props"):
            return res
    except Exception as e:
        print(f"[{sport}] props failed: {e}")
    # 3) STORED props: once a game ends the books pull their lines, so serve the
    #    props we already logged (with their graded actuals). This is what makes a
    #    finished game keep showing its props instead of going blank.
    try:
        import prop_tracking as PT
        with SessionLocal() as db:
            stored = PT.stored_props(db, sport, game_id)
        if stored:
            return {"game_id": game_id, "props": stored, "source": "stored",
                    "graded": any(p.get("actual") is not None for p in stored)}
    except Exception as e:
        print(f"[{sport}] stored props failed: {e}")
    return {"props": []}


@app.get("/api/soccer/prop-history/{game_id}")
def soccer_prop_history(game_id: str, player: str, stat: str, line: float,
                        date: str | None = None, league: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        import soccer_provider
        return soccer_provider.get_prop_history(
            target, game_id, player, stat, line,
            league or soccer_provider.DEFAULT_LEAGUE)
    except Exception as e:
        print(f"[soccer] prop-history failed: {e}")
        return {"games": []}


@app.get("/api/mlb/prop-history/{game_id}")
def mlb_prop_history(game_id: int, player: str, stat: str, line: float,
                     date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from mlb_provider import get_prop_history
        return get_prop_history(target, game_id, player, stat, line)
    except Exception as e:
        print(f"[mlb] prop-history failed: {e}")
        return {"games": []}


@app.post("/api/admin/hoops-upload")
def hoops_upload(payload: dict, token: str = ""):
    """Owner-only: receive the advanced hoops stats fetched from a NON-datacenter
    IP (see fetch_hoops.py, run on your PC). Saved to the Railway volume and used
    by the prop projections. stats.nba.com blocks this server, so this is how the
    real defensive ratings / usage / defense-vs-position get in."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if not admin_tok or (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    try:
        import hoops_advanced as HA
        return HA.save_uploaded(payload)
    except Exception as e:
        return {"error": str(e)[:300]}


def _parse_iso_utc(s_):
    try:
        return dt.datetime.fromisoformat(str(s_).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _autolog_props(day=None, sports=("nba", "wnba", "nfl", "mlb")):
    """Load + log props for EVERY game on the slate, so prop tracking is a complete,
    unbiased sample instead of only the games someone happened to open. Idempotent:
    re-running refreshes ungraded props and grades any that have finished.
    Best-effort per game; one bad game never stops the sweep."""
    # the slate is the CENTRAL day: the server clock is UTC, so after 6 PM CT
    # date.today() was already tomorrow and tonight's games missed their last
    # pre-tip refresh (the props' closing line)
    day = day or (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()
    out = {"date": day.isoformat(), "logged": {}, "errors": 0}
    for sport in sports:
        # only sweep sports that are actually in season today
        try:
            if day.month not in SPORT_SEASON.get(sport, set(range(1, 13))):
                continue
        except Exception:
            pass
        n = 0
        try:
            games = team_games(sport, day.isoformat())
            rows = games.get("games") if isinstance(games, dict) else games
            for g in (rows or []):
                gid = g.get("id") or g.get("game_id")
                if not gid:
                    continue
                try:
                    # going through team_props means props get logged + graded by the
                    # same path the UI uses (no duplicate logic to drift). allow_paid
                    # =False so this background slate sweep NEVER spends paid credits
                    # — it logs SGO (free) or the model projection; paid prop credits
                    # are reserved for a real user opening a game.
                    res = team_props(sport, str(gid), date=day.isoformat(),
                                     allow_paid=False)
                    n += len((res or {}).get("props") or [])
                except Exception as e:
                    out["errors"] += 1
                    print(f"[autolog] {sport}/{gid}: {e}")
        except Exception as e:
            out["errors"] += 1
            print(f"[autolog] {sport} slate failed: {e}")
        if n:
            out["logged"][sport] = n
    return out


@app.get("/api/props-source-diag")
def props_source_diag(sport: str = "wnba", date: str | None = None, token: str = ""):
    """Which prop source actually works for this sport today? Shows, per game,
    what SportsGameOdds, The Odds API, and the model projection each return."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    day = dt.date.fromisoformat(date) if date else dt.date.today()
    out = {"sport": sport, "date": day.isoformat(), "games": []}
    try:
        games = team_games(sport, day.isoformat())
        rows = (games.get("games") if isinstance(games, dict) else games) or []
    except Exception as e:
        return {"error": f"slate failed: {str(e)[:150]}"}
    for g in rows[:3]:
        gid = g.get("id") or g.get("game_id")
        entry = {"game_id": gid,
                 "matchup": f"{(g.get('away') or {}).get('name')} @ {(g.get('home') or {}).get('name')}",
                 "status": g.get("status")}
        try:
            from espn_provider import get_game
            gg = get_game(sport, day, str(gid))
            home = (gg or {}).get("home", {}).get("name")
            away = (gg or {}).get("away", {}).get("name")
            entry["espn_teams"] = [away, home]
            try:
                import sgo_api
                entry["sgo_enabled"] = sgo_api.enabled()
                sp = sgo_api.get_player_props(sport, home, away) if sgo_api.enabled() else None
                entry["sgo_props"] = len(sp or [])
            except Exception as e:
                entry["sgo_error"] = str(e)[:120]
            try:
                import odds_api
                entry["oddsapi_enabled"] = odds_api.enabled()
                op = odds_api.get_player_props(sport, home, away) if odds_api.enabled() else None
                entry["oddsapi_props"] = len(op or [])
            except Exception as e:
                entry["oddsapi_error"] = str(e)[:120]
            try:
                from espn_provider import get_props as _mp
                mp = _mp(sport, day, str(gid))
                entry["model_props"] = len((mp or {}).get("props") or [])
            except Exception as e:
                entry["model_error"] = str(e)[:120]
            # what the ACTUAL endpoint the UI/chat calls returns (the real test)
            try:
                tp = team_props(sport, str(gid), date=day.isoformat())
                entry["team_props_count"] = len((tp or {}).get("props") or [])
                entry["team_props_source"] = (tp or {}).get("source")
            except Exception as e:
                entry["team_props_error"] = str(e)[:160]
            try:
                entry["get_game_ok"] = bool(get_game(sport, day, str(gid)))
            except Exception as e:
                entry["get_game_error"] = str(e)[:120]
        except Exception as e:
            entry["error"] = str(e)[:150]
        out["games"].append(entry)
    return out


@app.get("/api/props/autolog")
def props_autolog(date: str | None = None, token: str = ""):
    """Manually trigger the slate-wide prop logging sweep (also runs on a schedule)."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    day = dt.date.fromisoformat(date) if date else None
    return _autolog_props(day)


@app.get("/api/props/record")
def props_record(sport: str | None = None, days: int = 30):
    """How the PROJECTION model is performing on player props. Model-quality only —
    these results never touch the site's win/loss record, units, or ROI."""
    try:
        import prop_tracking as PT
        with SessionLocal() as db:
            return PT.prop_record(db, sport, days)
    except Exception as e:
        return {"error": str(e)[:200], "graded": 0}


_DATA_FILES = ("ncaab_ratings.json", "ncaaf_sp.json", "ncaaf_adv.json", "ncaaf_roster.json",
               "nfl_stats.json", "nfl_profiles.json", "nfl_qb.json", "nhl_profiles.json",
               "nhl_stats_live.json", "nhl_stats.json", "tennis_profiles.json", "ratings.json",
               "surface_records.json", "mlb_statcast.json", "hoops_adv.json", "nba_usage.json",
               "ncaab_paper.json", "cbb_portal.json", "cfb_portal.json")


@app.get("/api/ops/data-files")
def ops_data_files():
    """Public: every model data file on the server and in the build, with its
    season/updated stamps and age, so a stale copy can't hide again."""
    import json as _j
    here = os.path.dirname(os.path.abspath(__file__))
    now = time.time()
    out = {}
    for name in _DATA_FILES:
        row = {}
        for tag, p in (("data", "/data/" + name), ("build", os.path.join(here, name))):
            if not os.path.exists(p):
                continue
            info = {"age_days": round((now - os.path.getmtime(p)) / 86400.0, 1),
                    "kb": os.path.getsize(p) // 1024}
            try:
                with open(p) as f:
                    d = _j.load(f)
                if isinstance(d, dict):
                    for k in ("season", "year", "updated", "generated", "built", "asof", "as_of", "fetched_at"):
                        if d.get(k) is not None and not isinstance(d.get(k), (dict, list)):
                            info[k] = d[k]
                    for k in ("teams", "players", "fighters", "profiles"):
                        if isinstance(d.get(k), (dict, list)):
                            info["n_" + k] = len(d[k])
            except Exception as e:
                info["read_error"] = str(e)[:80]
            row[tag] = info
        if row:
            out[name] = row
    return out


@app.get("/api/cfbd/usage")
def cfbd_usage_status(probe: int = 0):
    """Public: calls this server made to CollegeFootballData/CollegeBasketballData
    this month (one shared quota), the last status and quota headers. ?probe=1
    makes one cheap test call (at most every 15 minutes)."""
    import cfbd_usage
    out = cfbd_usage.status()
    if probe:
        out["probe"] = cfbd_usage.probe()
    return out


@app.get("/api/ncaab/ratings-status")
def ncaab_ratings_status():
    """Public: which college ratings file the model reads, how old it is, and how
    many graded spread games had a locked pregame projection (by week)."""
    out = {}
    try:
        import ncaab_provider as NP
        out["ratings"] = NP.status()
    except Exception as e:
        out["ratings"] = {"error": str(e)[:160]}
    try:
        import ncaaf_provider as FP
        out["ncaaf_sp"] = {"path": FP._PATH, "updated": (FP._load() or {}).get("updated")}
    except Exception as e:
        out["ncaaf_sp"] = {"error": str(e)[:120]}
    try:
        from models import ATSResult, PregameLock
        with SessionLocal() as db:
            rows = db.query(ATSResult.ref, ATSResult.settled_date).filter(ATSResult.sport == "ncaab").all()
            locks = {r[0] for r in db.query(PregameLock.ref).filter(PregameLock.sport == "ncaab").all()}
        wk = {}
        for ref, d in rows:
            if not d:
                continue
            k = (d.date() - dt.timedelta(days=d.weekday())).isoformat()
            a = wk.setdefault(k, [0, 0])
            a[0] += 1
            a[1] += 1 if ref in locks else 0
        out["pregame_lock_coverage"] = {k: {"graded": v[0], "with_lock": v[1]} for k, v in sorted(wk.items())}
    except Exception as e:
        out["pregame_lock_coverage"] = {"error": str(e)[:160]}
    return out


@app.get("/api/ncaab/paper-test")
def ncaab_paper_test(days: int = 120):
    """Shadow test: college games split by the raw box-score ("on paper") lean,
    graded against the opening line, and whether the rule has switched on."""
    try:
        import ncaab_paper
        with SessionLocal() as db:
            out = ncaab_paper.evaluate(db, max(7, min(int(days), 365)))
        out["status"] = ncaab_paper.status()
        return out
    except Exception as e:
        return {"error": str(e)[:200]}


@app.get("/api/props/segments")
def props_segments(days: int = 60, sport: str | None = None):
    """Which prop markets have made money as posted plays (sport+stat x edge)."""
    try:
        import prop_tracking as PT
        with SessionLocal() as db:
            return PT.segments(db, max(7, min(int(days), 180)), sport)
    except Exception as e:
        return {"error": str(e)[:200]}


@app.get("/api/props/value-test")
def props_value_test(days: int = 60, sport: str = ""):
    """Graded props re-priced at both sides: win % and ROI by edge band."""
    import prop_tracking as PT
    with SessionLocal() as db:
        return PT.value_test(db, days, sport or None)


@app.get("/api/props/clv")
def props_clv(days: int = 60, sport: str = ""):
    """Player props against the closing line: the model's side at first sighting
    vs where the prop closed (prop_tracking.clv). 10-minute cache."""
    import prop_tracking as PT
    k = (days, sport or "")
    c = _PROP_CLV.get(k)
    if c and time.time() - c[0] < 600:
        return c[1]
    with SessionLocal() as db:
        out = PT.clv(db, days, sport or None)
    _PROP_CLV[k] = (time.time(), out)
    return out


_PROP_CLV: dict = {}


@app.get("/api/props/export")
def props_export(days: int = 60, sport: str = ""):
    """Graded props with both prices, for the prop-play backtest (read-only)."""
    from models import PropResult
    since = dt.datetime.now() - dt.timedelta(days=max(1, min(days, 365)))
    with SessionLocal() as db:
        q = db.query(PropResult).filter(PropResult.settled_date >= since, PropResult.actual.isnot(None))
        if sport:
            q = q.filter(PropResult.sport == sport)
        rows = [[r.sport, r.settled_date.date().isoformat() if r.settled_date else None, r.game_ref,
                 r.player, r.stat, r.line, r.projection, r.lean, r.actual, r.odds, r.other_odds]
                for r in q.all()]
    return {"n": len(rows), "cols": ["sport", "date", "ref", "player", "stat", "line", "projection",
                                     "lean", "actual", "odds", "other_odds"], "rows": rows}


_PROP_BOARD: dict = {}


@app.get("/api/props/board")
def props_board(sport: str = "nba", limit: int = 60):
    """The Player Props hub: today's priced props for one sport that haven't
    tipped yet (rows stop refreshing at tip), the model's projection vs the
    line, its probability on the better side, the price, the edge in points
    and how the line has moved since it first showed; plus the projection
    model's graded record by stat and its closing-line test. 5-minute cache."""
    import prop_tracking as PT
    import prop_value as PV
    from models import PropResult
    k = (sport, limit)
    c = _PROP_BOARD.get(k)
    if c and time.time() - c[0] < 300:
        return c[1]
    now = dt.datetime.now()
    out = {"sport": sport, "props": []}
    # only games that haven't started: today's (and tomorrow's) scheduled games on the board
    ids, games = set(), {}
    ct_today = (dt.datetime.utcnow() - dt.timedelta(hours=6)).date()
    for d_ in (ct_today, ct_today + dt.timedelta(days=1)):
        try:
            for g in _board_games(sport, d_) or []:
                if str(g.get("status") or "").lower() in ("", "scheduled", "pre", "pregame"):
                    ids.add(str(g.get("id")))
                    games[str(g.get("id"))] = f"{(g.get('away') or {}).get('abbr') or (g.get('away') or {}).get('name', '')} @ " \
                                              f"{(g.get('home') or {}).get('abbr') or (g.get('home') or {}).get('name', '')}"
        except Exception as e:
            print(f"[props-board] games {sport} {d_}: {e}")
    with SessionLocal() as db:
        rows = (db.query(PropResult).filter(PropResult.sport == sport, PropResult.actual.is_(None),
                                            PropResult.game_ref.in_(list(ids)))
                .all()) if ids else []
        out["games"] = len(ids)
        # Recent form from our own graded history: what the player actually did
        # in the games we tracked this stat (one result per game, newest first).
        hist = {}
        if rows:
            try:
                names = list({r.player for r in rows})
                since_h = dt.datetime.utcnow() - dt.timedelta(days=120)
                for h_ in (db.query(PropResult.player, PropResult.stat, PropResult.game_ref, PropResult.actual, PropResult.settled_date)
                           .filter(PropResult.sport == sport, PropResult.actual.isnot(None),
                                   PropResult.player.in_(names), PropResult.settled_date >= since_h)
                           .order_by(PropResult.settled_date.desc()).all()):
                    key = (h_[0], PT._stat_key(h_[1]))
                    lst = hist.setdefault(key, {})
                    if h_[2] not in lst:
                        lst[h_[2]] = float(h_[3])
            except Exception as e:
                print(f"[props-board] history {sport}: {e}")
        for r in rows:
            ov = r.odds if r.lean == "OVER" else r.other_odds
            un = r.other_odds if r.lean == "OVER" else r.odds
            if ov is None or un is None or r.line is None or r.projection is None:
                continue
            ev = PV.evaluate(r.projection, r.line, r.stat, ov, un)
            if not ev:
                continue
            side = ev["side"]
            mv = None
            if r.open_line is not None and float(r.open_line) != float(r.line):
                up = float(r.line) > float(r.open_line)
                mv = {"from": r.open_line, "toward": up == (side == "OVER")}
            vals = [v for g_, v in (hist.get((r.player, PT._stat_key(r.stat))) or {}).items() if g_ != r.game_ref]
            form = None
            if vals:
                ln = float(r.line)
                def _hit(xs):
                    return {"n": len(xs), "over": sum(1 for x in xs if x > ln), "avg": round(sum(xs) / len(xs), 1)}
                form = {"l5": _hit(vals[:5]), "l10": _hit(vals[:10]), "all": _hit(vals)}
            out["props"].append({"player": r.player, "stat": r.stat, "game": games.get(str(r.game_ref), r.game_ref), "line": r.line,
                                 "proj": round(float(r.projection), 1), "side": side, "p": ev["p"],
                                 "p_over": ev.get("p_over"),
                                 "edge_pp": ev["edge_pp"], "price": ov if side == "OVER" else un,
                                 "over": ov, "under": un, "moved": mv, "form": form,
                                 "suspect": bool(ev.get("suspect")),
                                 "updated": (r.close_at.isoformat() + "Z") if r.close_at else None})
        out["props"].sort(key=lambda x: -(x["edge_pp"] or -99))
        out["props"] = out["props"][:max(1, min(int(limit), 200))]
        try:
            out["record"] = PT.prop_record(db, sport, 60, priced=True)
        except Exception:
            out["record"] = None
        try:
            out["clv"] = PT.clv(db, 60, sport)
        except Exception:
            out["clv"] = None
        try:
            out["value"] = PT.value_test(db, 60, sport)
        except Exception:
            out["value"] = None
    out["note"] = ("Model-quality tracking: props are not posted plays and never count toward the betting record. "
                   "Edge = the model's probability on the better side minus the price's implied probability "
                   "(percentage points).")
    _PROP_BOARD[k] = (time.time(), out)
    return out


@app.get("/api/props/recent")
def props_recent(sport: str | None = None, limit: int = 60):
    """Recently graded props: projection vs. line vs. what the player actually did."""
    try:
        import prop_tracking as PT
        with SessionLocal() as db:
            return {"props": PT.recent_props(db, sport, limit)}
    except Exception as e:
        return {"error": str(e)[:200], "props": []}


@app.get("/api/sportsdb/diag")
def sportsdb_diag(player: str = "Jalen Brunson", sport: str = "nba"):
    """Confirm whether Railway can reach TheSportsDB and what it returns for a
    player (cutout/render availability + venue art). Hit this and paste it."""
    import sportsdb
    info = {"key": sportsdb._KEY, "player": player, "sport": sport}
    try:
        r = sportsdb._get("https://www.thesportsdb.com/api/v1/json/%s/searchplayers.php"
                          % sportsdb._KEY, {"p": player})
        info["http_status"] = r.status_code
        info["bytes"] = len(r.text or "")
        players = (r.json() or {}).get("player") or []
        info["match_count"] = len(players)
        info["samples"] = [{"name": p.get("strPlayer"), "sport": p.get("strSport"),
                            "team": p.get("strTeam"), "cutout": bool(p.get("strCutout")),
                            "render": bool(p.get("strRender"))} for p in players[:5]]
    except Exception as e:
        info["fetch_error"] = str(e)[:250]
    try:
        info["resolved"] = sportsdb.player_assets(player, sport)
    except Exception as e:
        info["resolve_error"] = str(e)[:250]
    return info


@app.get("/api/props/movement")
def props_movement(sport: str = "", game_ref: str = ""):
    """Projection-movement series per prop for a game: how each player's model
    projection has moved over time. Empty until snapshots accumulate."""
    if not sport or not game_ref:
        return {"movement": {}}
    try:
        import prop_tracking as PT
        with SessionLocal() as db:
            return {"movement": PT.game_movement(db, sport, str(game_ref))}
    except Exception as e:
        return {"error": str(e)[:200], "movement": {}}


def _props_grade_game(sport, ref):
    """Grade one finished game's props right away from ESPN's final box score."""
    try:
        import prop_tracking as PT
        from espn_provider import final_player_stats
        actuals = final_player_stats(sport, None, str(ref))
        if not actuals:
            return 0
        with SessionLocal() as db:
            n = PT.grade_props(db, sport, str(ref), actuals)
        if n:
            print(f"[props] graded {n} for {sport}:{ref} at the final")
            _PROP_BOARD.clear()
            _PROPS_LIVE.clear()
        return n
    except Exception as e:
        print(f"[props] grade {sport}:{ref} failed: {e}")
        return 0


def _props_on_final(sport, ref):
    """team_live calls this when a game goes final (in a worker thread)."""
    if sport in ("nba", "wnba", "nfl"):
        _props_grade_game(sport, ref)


_PROPS_LIVE: dict = {}
_PROPS_BOX: dict = {}


def _props_box(sport, ref, final=False):
    """Box score for a started game: 20 s cache while it's on, an hour once final."""
    from espn_provider import box_stats
    k = (sport, str(ref))
    hit = _PROPS_BOX.get(k)
    if hit:
        ttl = 3600 if hit[1].get("state") == "post" else 20
        if time.time() - hit[0] < ttl:
            return hit[1]
    b = box_stats(sport, str(ref)) or {}
    if b:
        _PROPS_BOX[k] = (time.time(), b)
    return b


@app.get("/api/props/live")
def props_live(sport: str = "nba"):
    """Props on games that have started: each priced prop with the player's
    current number from ESPN's live box score, the game clock, his pace, and
    where it stands (over already hit, under already lost, still alive). Games
    that have ended are graded here on the spot. 15-second cache."""
    if sport not in ("nba", "wnba", "nfl"):
        return {"sport": sport, "live": [], "final": []}
    c = _PROPS_LIVE.get(sport)
    if c and time.time() - c[0] < 15:
        return c[1]
    import prop_tracking as PT
    import prop_value as PV
    import team_live as TL
    from espn_provider import pname
    from models import PropResult
    ct_now = dt.datetime.utcnow() - dt.timedelta(hours=6)
    days = [ct_now.date()] + ([ct_now.date() - dt.timedelta(days=1)] if ct_now.hour < 12 else [])
    games = {}
    for d_ in days:
        try:
            for g in _board_games(sport, d_) or []:
                stt = str(g.get("status") or "").lower()
                if stt in ("", "scheduled", "pre", "pregame", "postponed", "canceled", "cancelled"):
                    continue
                games[str(g.get("id"))] = g
        except Exception as e:
            print(f"[props-live] games {sport} {d_}: {e}")
    # the live poller is fresher than the board (6 s vs a few minutes): a game that
    # just tipped shows up here at once, and scores come from it
    try:
        for gid, sn in (TL.STATE.get(sport) or {}).get("games", {}).items():
            if sn.get("state") in ("in", "post"):
                g = games.setdefault(str(gid), {"away": {"abbr": (sn.get("away") or {}).get("abbr")},
                                                "home": {"abbr": (sn.get("home") or {}).get("abbr")}})
                g["score"] = {"away": (sn.get("away") or {}).get("score"), "home": (sn.get("home") or {}).get("score")}
    except Exception:
        pass
    out = {"sport": sport, "live": [], "final": [], "t": time.time()}
    if not games:
        _PROPS_LIVE[sport] = (time.time(), out)
        return out
    with SessionLocal() as db:
        rows = db.query(PropResult).filter(PropResult.sport == sport, PropResult.game_ref.in_(list(games))).all()
    by_game = {}
    for r in rows:
        by_game.setdefault(str(r.game_ref), []).append(r)
    try:                                   # all box scores at once (was ~0.5 s per game, one after another)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(lambda ref_: _props_box(sport, ref_), list(by_game)))
    except Exception as e:
        print(f"[props-live] prefetch: {e}")
    for ref, rs in by_game.items():
        g = games.get(ref) or {}
        b = _props_box(sport, ref)
        if not b:
            continue
        state = b.get("state")
        if state == "post" and any(r.actual is None for r in rs):
            if _props_grade_game(sport, ref):
                with SessionLocal() as db:
                    rs = db.query(PropResult).filter(PropResult.sport == sport, PropResult.game_ref == ref).all()
        prog = TL._progress(sport, b.get("period"), b.get("clock")) if state == "in" else None
        match = f"{(g.get('away') or {}).get('abbr') or ''} @ {(g.get('home') or {}).get('abbr') or ''}"
        score = f"{(g.get('away') or {}).get('abbr') or ''} {(g.get('score') or {}).get('away', '')}, {(g.get('home') or {}).get('abbr') or ''} {(g.get('score') or {}).get('home', '')}"
        for r in rs:
            ov = r.odds if r.lean == "OVER" else r.other_odds
            un = r.other_odds if r.lean == "OVER" else r.odds
            if ov is None or un is None or r.line is None or r.projection is None:
                continue
            ev = PV.evaluate(r.projection, r.line, r.stat, ov, un)
            if not ev:
                continue
            side, line = ev["side"], float(r.line)
            lab = PT._stat_label(r.stat)
            pl = (b.get("players") or {}).get(pname(r.player)) or {}
            cur = (pl.get("stats") or {}).get(lab)
            if cur is None and state == "post" and r.actual is not None:
                cur = float(r.actual)
            row = {"player": r.player, "stat": lab, "line": line, "side": side, "proj": round(float(r.projection), 1),
                   "p": ev["p"], "edge_pp": ev["edge_pp"], "price": ov if side == "OVER" else un, "game": match,
                   "ref": ref, "cur": cur, "team": pl.get("team"), "headshot": pl.get("headshot"),
                   "suspect": bool(ev.get("suspect"))}
            if state == "post":
                if cur is None:
                    continue                          # didn't play: no grade to show
                res = "push" if cur == line else ("win" if (cur > line) == (side == "OVER") else "loss")
                row.update(result=res, detail="Final", score=score)
                out["final"].append(row)
            else:
                pace = round(cur / prog, 1) if (cur is not None and prog and prog >= 0.08) else None
                if cur is None:
                    status, need = "dnp", None        # hasn't checked in (or isn't in the box yet)
                elif side == "OVER":
                    # an over is won the moment it passes the line; "need" = what it still takes
                    status = "hit" if cur > line else "alive"
                    need = None if cur > line else int(math.floor(line) + 1 - cur)
                else:
                    # an under is lost the moment it passes the line; "need" = room left
                    status = "lost" if cur > line else "alive"
                    need = None if cur > line else int(math.ceil(line) - 1 - cur)
                row.update(status=status, need=need, pace=pace, progress=round(prog, 3) if prog else None,
                           detail=b.get("detail") or "", clock=b.get("clock"), period=b.get("period"), score=score)
                out["live"].append(row)
    rank = {"hit": 0, "alive": 1, "lost": 2, "dnp": 3}
    out["live"].sort(key=lambda x: (rank.get(x["status"], 9), -(x["edge_pp"] or -99)))
    out["final"].sort(key=lambda x: -(x["edge_pp"] or -99))
    fw = sum(1 for x in out["final"] if x["result"] == "win")
    fl = sum(1 for x in out["final"] if x["result"] == "loss")
    out["final_record"] = {"w": fw, "l": fl, "p": sum(1 for x in out["final"] if x["result"] == "push")}
    out["live"] = out["live"][:200]
    out["final"] = out["final"][:200]
    _PROPS_LIVE[sport] = (time.time(), out)
    return out


# ---- one-time prop regrade (Dec 17, 2026) ---------------------------------
# Until Dec 17 a game page opened DURING a game wrote the running stat line as
# the final result, so many props were graded at an early-game number (Unders
# won, Overs lost). This re-checks every graded NBA/WNBA/NFL prop of the last
# 120 days against ESPN's final box score once, in the background, and the
# prop plays wait for it (their market gate reads these grades).
_REGRADE_PATH = "/data/props_regrade_v1.json" if os.path.isdir("/data") else "props_regrade_v1.json"
# Left as graded on purpose (owner's call): the Dec 17 Zubac Under 14.5 prop play.
_REGRADE_KEEP_GAMES = {("nba", "401910130")}
_REGRADE = {"running": False}


def _regrade_state():
    try:
        with open(_REGRADE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _regrade_save(st):
    try:
        with open(_REGRADE_PATH + ".tmp", "w") as f:
            json.dump(st, f)
        os.replace(_REGRADE_PATH + ".tmp", _REGRADE_PATH)
    except Exception as e:
        print(f"[regrade] save failed: {e}")


def _regrade_props_job(days=120):
    if _REGRADE.get("running"):
        return
    _REGRADE["running"] = True
    st = _regrade_state()
    st.update(started=st.get("started") or dt.datetime.utcnow().isoformat() + "Z", done=False)
    st.setdefault("games_done", [])
    st.setdefault("checked", 0)
    st.setdefault("changed", 0)
    st.setdefault("flips", {})
    st.setdefault("by_stat", {})
    try:
        import prop_tracking as PT
        from espn_provider import final_player_stats
        from models import PropResult, PostedPlay
        since = dt.datetime.now() - dt.timedelta(days=days)
        with SessionLocal() as db:
            games = sorted({(r[0], str(r[1]), r[2].date() if r[2] else None) for r in
                            db.query(PropResult.sport, PropResult.game_ref, PropResult.settled_date).filter(
                                PropResult.settled_date >= since, PropResult.actual.isnot(None),
                                PropResult.sport.in_(("nba", "wnba", "nfl"))).all()},
                           key=lambda x: (x[2] or dt.date.min), reverse=True)
            keep_ids = set()
            for (ref,) in db.query(PostedPlay.ref).filter(PostedPlay.kind == "prop").all():
                base, _, pid = str(ref).rpartition("-p")
                if pid.isdigit() and any(base == g for _, g in _REGRADE_KEEP_GAMES):
                    keep_ids.add(int(pid))
        seen_games = set()
        done = set(st["games_done"])
        st["games_total"] = len({(a, b) for a, b, _ in games})
        for sp, ref, day in games:
            if (sp, ref) in seen_games or f"{sp}:{ref}" in done:
                continue
            seen_games.add((sp, ref))
            try:
                actuals = final_player_stats(sp, day, ref)
            except Exception as e:
                print(f"[regrade] {sp}:{ref} fetch failed: {e}")
                actuals = {}
            if actuals:
                with SessionLocal() as db:
                    before = {r.id: (r.stat, r.correct) for r in db.query(PropResult).filter(
                        PropResult.sport == sp, PropResult.game_ref == ref, PropResult.actual.isnot(None)).all()}
                    chk, chg, fl = PT.regrade_game(db, sp, ref, actuals, skip_ids=keep_ids)
                    if chg:
                        for r in db.query(PropResult).filter(PropResult.sport == sp, PropResult.game_ref == ref).all():
                            b = before.get(r.id)
                            if b and b[1] != r.correct:
                                lab = f"{sp}|{PT._stat_label(r.stat)}"
                                st["by_stat"][lab] = st["by_stat"].get(lab, 0) + 1
                st["checked"] += chk
                st["changed"] += chg
                for k, v in fl.items():
                    st["flips"][k] = st["flips"].get(k, 0) + v
                st["games_done"].append(f"{sp}:{ref}")
            if len(seen_games) % 20 == 0:
                _regrade_save(st)
            time.sleep(0.4)
        st.update(done=True, finished=dt.datetime.utcnow().isoformat() + "Z")
        _PROP_SEG["t"] = 0                       # the prop-market gate re-reads clean grades
        print(f"[regrade] done: {st['checked']} checked, {st['changed']} corrected, {st['flips']}")
    except Exception as e:
        st["error"] = str(e)[:300]
        print(f"[regrade] failed: {e}")
    finally:
        _regrade_save(st)
        _REGRADE["running"] = False


def _regrade_pending_loop(tries=36, wait=1200):
    """Games that were still going when the regrade ran (their props may have
    been graded live before the fix) get re-checked once their box score is
    final: every 20 minutes for up to 12 hours."""
    try:
        import prop_tracking as PT
        from espn_provider import final_player_stats
        from models import PropResult, PostedPlay
        st = _regrade_state()
        if not st.get("recent_checked"):
            done = set(st.get("games_done") or [])
            since = dt.datetime.now() - dt.timedelta(days=2)
            with SessionLocal() as db:
                rows = db.query(PropResult.sport, PropResult.game_ref, PropResult.settled_date).filter(
                    PropResult.settled_date >= since, PropResult.actual.isnot(None),
                    PropResult.sport.in_(("nba", "wnba", "nfl"))).all()
            pend = {}
            for sp, ref, sd in rows:
                if f"{sp}:{ref}" not in done:
                    pend[f"{sp}:{ref}"] = (sd.date().isoformat() if sd else None)
            st["pending"] = [[k, v] for k, v in pend.items()]
            st["recent_checked"] = True
            _regrade_save(st)
        with SessionLocal() as db:
            keep_ids = set()
            for (ref,) in db.query(PostedPlay.ref).filter(PostedPlay.kind == "prop").all():
                base, _, pid = str(ref).rpartition("-p")
                if pid.isdigit() and any(base == g for _, g in _REGRADE_KEEP_GAMES):
                    keep_ids.add(int(pid))
        for _ in range(tries):
            st = _regrade_state()
            pend = st.get("pending") or []
            if not pend:
                return
            left = []
            for key, day in pend:
                sp, _, ref = key.partition(":")
                try:
                    actuals = final_player_stats(sp, dt.date.fromisoformat(day) if day else None, ref)
                except Exception:
                    actuals = {}
                if not actuals:
                    left.append([key, day])
                    continue
                with SessionLocal() as db:
                    chk, chg, fl = PT.regrade_game(db, sp, ref, actuals, skip_ids=keep_ids)
                st["checked"] = st.get("checked", 0) + chk
                st["changed"] = st.get("changed", 0) + chg
                for k, v in fl.items():
                    st.setdefault("flips", {})[k] = st["flips"].get(k, 0) + v
                st.setdefault("games_done", []).append(key)
                time.sleep(0.4)
            st["pending"] = left
            _regrade_save(st)
            _PROP_SEG["t"] = 0
            if not left:
                return
            time.sleep(wait)
    except Exception as e:
        print(f"[regrade] pending loop failed: {e}")


@app.get("/api/props/regrade-status")
def props_regrade_status():
    st = _regrade_state()
    return {k: v for k, v in st.items() if k != "games_done"} | {
        "games_checked": len(st.get("games_done") or []), "running": bool(_REGRADE.get("running"))}


@app.get("/api/props/settle")
def props_settle(days: int = 3, token: str = ""):
    """Grade finished games' props with the players' ACTUAL stats. Runs on a
    schedule; can be triggered manually with the owner token."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    return _settle_props(days)


def _settle_props(days=3):
    """For each recent game with logged, ungraded props: pull the final boxscore and
    grade the model's leans. Best-effort; never raises."""
    graded = 0
    try:
        import prop_tracking as PT
        from espn_provider import final_player_stats
        from models import PropResult
        with SessionLocal() as db:
            since = dt.datetime.now() - dt.timedelta(days=days)
            rows = db.query(PropResult).filter(
                PropResult.settled_date >= since,
                PropResult.actual.is_(None)).all()
            pending = {}
            for r in rows:
                pending.setdefault((r.sport, r.game_ref), []).append(r)
            for (sport, ref), items in pending.items():
                if sport not in ("nba", "wnba", "nfl"):
                    continue          # MLB grading uses its own boxscore shape
                day = items[0].settled_date.date() if items[0].settled_date else dt.date.today()
                actuals = final_player_stats(sport, day, ref)
                if not actuals:
                    continue
                graded += PT.grade_props(db, sport, ref, actuals)
    except Exception as e:
        print(f"[props] settle failed: {e}")
    return {"graded": graded}


@app.get("/api/hoops-adv-diag")
def hoops_adv_diag(sport: str = "wnba"):
    """Is stats.nba.com/stats.wnba.com reachable from this server? (Datacenter IPs
    are often blocked.) Shows whether advanced stats can be used at all."""
    import time as _t
    t0 = _t.time()
    try:
        import hoops_advanced as HA
        up = HA.uploaded_status()
        ta = HA.team_advanced(sport)          # uploaded snapshot first, then live probe
        elapsed = round(_t.time() - t0, 1)
        if not ta:
            return {"uploaded": up, "reachable": False, "elapsed_sec": elapsed,
                    "health": dict(HA._health), "season": HA._season(sport),
                    "meaning": ("stats.nba.com is NOT reachable from this server "
                                "(datacenter IP likely blocked). Props still work, "
                                "they fall back to the ESPN proxy.")}
        pu = HA.player_usage(sport)
        return {"uploaded": up, "reachable": True, "elapsed_sec": elapsed, "teams": len(ta),
                "sample_team": list(ta.items())[:2],
                "usage_ok": bool(pu),
                "sample_player": (list(pu.items())[:2] if pu else None),
                "season": HA._season(sport)}
    except Exception as e:
        return {"reachable": False, "error": str(e)[:300],
                "elapsed_sec": round(_t.time() - t0, 1)}


@app.get("/api/prop-diag")
def prop_diag(player: str, sport: str = "wnba", stat: str = "points"):
    """Diagnostic: shows exactly where WNBA prop projection resolution succeeds or
    fails (search hits, resolved athlete id, gamelog labels + event count)."""
    out = {"player": player, "sport": sport, "stat": stat}
    try:
        from espn_provider import _athlete_id_by_name, _get, GAMELOG, _LOG_LABEL
        sdata = _get("https://site.web.api.espn.com/apis/search/v2",
                     {"query": player, "limit": 8})
        hits = []
        for grp in (sdata.get("results") or []):
            for it in (grp.get("contents") or []):
                if it.get("type") == "player":
                    hits.append({"name": it.get("displayName"),
                                 "subtitle": it.get("subtitle"), "uid": it.get("uid")})
        out["search_player_hits"] = hits[:6]
        pid = _athlete_id_by_name(sport, player)
        out["resolved_pid"] = pid
        out["stat_col_target"] = _LOG_LABEL.get((stat or "").lower())
        if pid and sport in GAMELOG:
            gdata = _get(GAMELOG[sport].format(pid=pid))
            out["gamelog_names"] = gdata.get("names")
            out["gamelog_labels"] = gdata.get("labels")
            st = gdata.get("seasonTypes") or []
            out["gamelog_event_count"] = sum(
                len(cat.get("events", [])) for s in st for cat in (s.get("categories") or []))
    except Exception as e:
        out["error"] = str(e)[:400]
    return out


@app.get("/api/{sport}/prop-history/{game_id}")
def team_prop_history(sport: str, game_id: str, player: str, stat: str,
                      line: float, date: str | None = None):
    if sport not in ("nba", "wnba", "nfl", "nhl"):
        return {"history": []}
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    try:
        from espn_provider import get_prop_history
        return get_prop_history(sport, target, game_id, player, stat, line)
    except Exception as e:
        print(f"[{sport}] prop-history failed: {e}")
        return {"history": []}


@app.get("/api/news/{sport}")
def sport_news(sport: str, date: str | None = None):
    """News headlines + today's injury report for a sport.
    Injuries from ESPN (structured); headlines from Yardbarker (trades, signings,
    free agency, transfer portal) with ESPN headlines as a fallback."""
    if sport not in ("nba", "wnba", "nfl", "mlb"):
        return {"news": [], "injuries": [], "headlines": []}
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    return _ttl_get(f"news:{sport}:{target}", 300, lambda: _sport_news(sport, target))


def _sport_news(sport, target):
    news = injuries = headlines = []
    try:
        from espn_provider import get_news, get_injuries
        news = get_news(sport)
        injuries = get_injuries(sport, target)
    except Exception as e:
        print(f"[news] {sport} espn failed: {e}")
    try:
        from yardbarker import get_headlines
        headlines = get_headlines(sport, limit=20)
    except Exception as e:
        print(f"[news] {sport} yardbarker failed: {e}")
    return {"sport": sport, "news": news, "injuries": injuries, "headlines": headlines}


@app.get("/api/ats")
def ats_record(sport: str | None = None, days: int = 0):
    """The model's against-the-spread record vs the OPENING line (first spread we
    recorded per game). Its own metric, separate from straight-up accuracy.
    ?sport= filters to one sport; ?days= limits to a recent window."""
    import ats
    try:
        with SessionLocal() as db:
            return ats.record(db, sport=sport or None, days=(days or None))
    except Exception as e:
        return {"error": str(e), "by_sport": {}, "overall": {}}


@app.get("/api/ats/log")
def ats_log(sport: str | None = None, days: int = 0, limit: int = 200,
            result: str | None = None, all_games: int = 0):
    """Public game-by-game ATS history, newest first: matchup, the side the model
    took, that side's number, final margin and cover/no/push. The scrollable
    proof behind the ATS record. ?sport=, ?days=, ?result=cover|no|push, ?limit=."""
    import ats
    try:
        with SessionLocal() as db:
            fn = ats.log if all_games else ats.log_official
            rows = fn(db, sport=sport or None, days=(days or None),
                      limit=limit, result=result or None)
            return {"count": len(rows), "rows": rows}
    except Exception as e:
        return {"error": str(e), "count": 0, "rows": []}


@app.get("/api/ats/official")
def ats_official(sport: str | None = None, days: int = 0):
    """The official spread record: every game graded through Dec 4 2026, then
    only plays posted before the game (LEAN or better). Headline numbers."""
    import ats
    try:
        with SessionLocal() as db:
            return ats.record_official(db, sport=sport or None, days=(days or None))
    except Exception as e:
        return {"error": str(e), "by_sport": {}, "overall": {}}


@app.get("/api/ats/plays")
def ats_plays_today(date: str | None = None, sport: str | None = None):
    """Spread plays logged (locked) for a day, with results once graded."""
    from models import ATSPlay, ATSResult
    import ats
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    d0 = dt.datetime.combine(target, dt.time.min) - dt.timedelta(hours=12)
    d1 = dt.datetime.combine(target, dt.time.max) + dt.timedelta(hours=12)
    try:
        with SessionLocal() as db:
            q = db.query(ATSPlay).filter(ATSPlay.logged_at >= d0, ATSPlay.logged_at <= d1)
            if sport:
                q = q.filter(ATSPlay.sport == sport)
            ps = q.order_by(ATSPlay.logged_at).all()
            res = {(r.sport, r.ref): r for r in db.query(ATSResult).filter(
                ATSResult.ref.in_([p.ref for p in ps] or ["-"])).all()}
            out = []
            for p in ps:
                r = res.get((p.sport, p.ref))
                g = ats.grade(p.open_spread, r.actual_margin, p.side)[0] if r else None
                team = p.home_name if p.side == "home" else p.away_name
                line = p.open_spread if p.side == "home" else -p.open_spread
                out.append({"sport": p.sport, "ref": p.ref, "team": team, "side": p.side,
                            "line": round(line, 1),
                            # -1: re-entered after the Dec 27, 2026 loss without its model numbers
                            "cover_prob": p.cover_prob if p.cover_prob >= 0 else None,
                            "edge_pct": p.edge_pct if p.edge_pct >= 0 else None, "result": g,
                            "matchup": f"{p.away_name} @ {p.home_name}",
                            "logged_at": p.logged_at.isoformat() + "Z"})
            return {"date": target.isoformat(), "count": len(out), "plays": out}
    except Exception as e:
        return {"error": str(e), "plays": []}


@app.get("/api/ats/rows")
def ats_rows(sport: str = "nba", days: int = 0):
    """Raw graded ATS rows for model diagnostics: date, teams, model margin,
    opening spread, final margin (all home-relative), side and result."""
    from models import ATSResult
    try:
        with SessionLocal() as db:
            q = db.query(ATSResult).filter(ATSResult.sport == sport)
            if days:
                q = q.filter(ATSResult.settled_date >= dt.datetime.utcnow() - dt.timedelta(days=days))
            rows = q.order_by(ATSResult.settled_date).all()
            return {"sport": sport, "n": len(rows), "cols": ["date", "ref", "home", "away", "model", "open", "actual", "side", "result"],
                    "rows": [[r.settled_date.strftime("%Y-%m-%d") if r.settled_date else None, r.ref,
                              getattr(r, "home_name", None), getattr(r, "away_name", None),
                              round(r.model_margin, 2), r.open_spread, r.actual_margin,
                              r.pick_side, r.result] for r in rows]}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/ml/rows")
def ml_rows(sport: str = "nhl", days: int = 0):
    """Raw settled moneyline reads for model diagnostics (the straight-up twin of
    /api/ats/rows): date, ref, picked side, winner, model probability for the
    pick, the price taken and the closing price. Settled games only."""
    from models import PickResult
    try:
        with SessionLocal() as db:
            q = db.query(PickResult).filter(PickResult.sport == sport)
            if days:
                q = q.filter(PickResult.settled_date >= dt.datetime.utcnow() - dt.timedelta(days=days))
            rows = q.order_by(PickResult.settled_date).all()
            return {"sport": sport, "n": len(rows),
                    "cols": ["date", "ref", "pick", "actual", "correct", "prob", "odds", "close", "sub"],
                    "rows": [[r.settled_date.strftime("%Y-%m-%d") if r.settled_date else None, r.ref,
                              r.predicted, r.actual, bool(r.correct),
                              (round(r.prob, 4) if r.prob is not None else None),
                              r.taken_odds, r.close_odds, r.subcat] for r in rows]}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/ats/calibration")
def ats_calibration(days: int = 0):
    """How the ATS cover rate actually moves with the model's edge vs the opener,
    per sport: graded games bucketed by |model margin + opening spread| (points),
    with the realised cover %, the model's claimed cover % (normal-CDF) and flat
    -110 units. This is what calibrates the displayed cover probability."""
    import math
    from models import ATSResult
    try:
        with SessionLocal() as db:
            q = db.query(ATSResult)
            if days:
                q = q.filter(ATSResult.settled_date >= dt.datetime.utcnow() - dt.timedelta(days=days))
            rows = q.all()
    except Exception as e:
        return {"error": str(e)}
    edges = [0, 1, 2, 3, 4, 6, 9, 12, 1e9]
    out = {}
    side_out = {}
    for r in rows:
        if r.result not in ("cover", "no"):
            continue
        e = abs(r.model_margin + r.open_spread)
        sig = _ATS_SIGMA.get(r.sport, 12.0)
        claim = 0.5 * (1 + math.erf((e / sig) / math.sqrt(2)))
        # was the model on the market favorite or the underdog?
        fav = "home" if (r.open_spread or 0) < 0 else ("away" if (r.open_spread or 0) > 0 else None)
        who = "pick'em" if fav is None else ("favorite" if r.pick_side == fav else "underdog")
        lab2 = next((f"{edges[i]:g}-{edges[i+1]:g}" if edges[i + 1] < 1e8 else f"{edges[i]:g}+")
                    for i in range(len(edges) - 1) if edges[i] <= e < edges[i + 1])
        sb = side_out.setdefault(r.sport, {}).setdefault(who, {}).setdefault(lab2, {"n": 0, "cov": 0})
        sb["n"] += 1
        sb["cov"] += 1 if r.result == "cover" else 0
        sp = out.setdefault(r.sport, {})
        for i in range(len(edges) - 1):
            if edges[i] <= e < edges[i + 1]:
                lab = f"{edges[i]:g}-{edges[i+1]:g}" if edges[i + 1] < 1e8 else f"{edges[i]:g}+"
                b = sp.setdefault(lab, {"n": 0, "cov": 0, "claim": 0.0})
                b["n"] += 1
                b["cov"] += 1 if r.result == "cover" else 0
                b["claim"] += claim
                break
    res = {}
    for sp, bs in out.items():
        res[sp] = {lab: {"n": b["n"], "cover_pct": round(100 * b["cov"] / b["n"], 1),
                         "claimed_pct": round(100 * b["claim"] / b["n"], 1),
                         "units": round(b["cov"] * 0.909 - (b["n"] - b["cov"]), 2)}
                   for lab, b in bs.items()}
    # By the SIZE of the line the model took (Dec 17): is a +20 underdog the
    # same bet as a +3 one? Only reads that would be plays (gap >= 3 pts).
    lb = [(0, 0.1, "pk"), (0.5, 3, "0.5-2.5"), (3, 5, "3-4.5"), (5, 7.5, "5-7"), (7.5, 10, "7.5-9.5"),
          (10, 15, "10-14.5"), (15, 20, "15-19.5"), (20, 99, "20+")]
    line_out = {}
    for r in rows:
        if r.result not in ("cover", "no") or r.open_spread is None:
            continue
        if abs(r.model_margin + r.open_spread) < 3:
            continue
        L = abs(float(r.open_spread))
        fav = "home" if r.open_spread < 0 else ("away" if r.open_spread > 0 else None)
        who = "pick'em" if fav is None else ("favorite" if r.pick_side == fav else "underdog")
        lab3 = next((l for lo, hi, l in lb if lo <= L < hi), None)
        if lab3 is None:
            continue
        b = line_out.setdefault(r.sport, {}).setdefault(who, {}).setdefault(lab3, {"n": 0, "cov": 0})
        b["n"] += 1
        b["cov"] += 1 if r.result == "cover" else 0
    by_line = {sp: {who: {lab: {"n": b["n"], "cover_pct": round(100 * b["cov"] / b["n"], 1),
                                 "units": round(b["cov"] * 0.909 - (b["n"] - b["cov"]), 2)}
                          for lab, b in bs.items()} for who, bs in ws.items()} for sp, ws in line_out.items()}
    by_side = {sp: {who: {lab: {"n": b["n"], "cover_pct": round(100 * b["cov"] / b["n"], 1),
                                 "units": round(b["cov"] * 0.909 - (b["n"] - b["cov"]), 2)}
                          for lab, b in sorted(bs.items(), key=lambda kv: float(kv[0].split("-")[0].rstrip("+")))}
                    for who, bs in ws.items()} for sp, ws in side_out.items()}
    return {"buckets": res, "by_side": by_side, "by_line": by_line}


@app.get("/api/clv")
def clv_report(days: int = 30):
    """Per-sport Closing Line Value over the last N days, from settled picks that
    captured both a taken and a closing line. CLV only -- no ROI/units."""
    from models import PickResult
    from clv import summarize
    import odds_api
    since = dt.datetime.now() - dt.timedelta(days=days)
    persport, allbets = {}, []
    with SessionLocal() as db:
        rows = db.query(PickResult).filter(
            PickResult.settled_date >= since,
            PickResult.taken_odds.isnot(None)).all()
    for r in rows:
        if _is_push(r):
            continue
        bet = {"odds": r.taken_odds, "won": bool(r.correct), "close_odds": r.close_odds}
        persport.setdefault(r.sport, []).append(bet)
        allbets.append(bet)
    def _clv_only(bets):
        s = summarize(bets)
        return {"avg_clv": s["avg_clv"], "beat_close_pct": s["beat_close_pct"],
                "clv_sample": s["clv_sample"], "beat_close": s["beat_close"]}
    return {"days": days,
            "by_sport": {sp: _clv_only(b) for sp, b in persport.items()},
            "overall": _clv_only(allbets),
            "odds_enabled": odds_api.enabled()}


# ═══════════════════════════════════════════════════════════════════════════════
# SHARE CARDS — branded, post-ready PNGs straight from the DB (share_cards.py).
#   /api/card/pick   — a single pick: matchup, fair vs best-market + book, edge.
#   /api/card/recap  — transparency: W-L, units, ROI, CLV + per-sport breakdown.
# Rendered with Pillow (no browser), so they work on any host. Public by design
# (meant to be shared); cache lightly.
# ═══════════════════════════════════════════════════════════════════════════════
def _f(v):
    """Parse an optional float query param; '' / None -> None."""
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


@app.get("/api/probe/sources")
def probe_sources():
    """Which game-data sources can this server reach right now? Plain text."""
    import source_probe
    return Response(content="\n".join(source_probe.run()), media_type="text/plain")


@app.get("/api/probe/injuries")
def probe_injuries(sport: str = "ncaab", team: str = "kansas", player: str = "council"):
    """Read-only diagnostic: what does ESPN's injury feed return for a sport, and
    what does the model end up with after processing it? Open it in a browser:
      /api/probe/injuries?sport=ncaab&team=kansas&player=council
    Lives under /api/ so the service worker doesn't swallow it (that's why plain
    page-style routes come back as the app shell). No env var, no redeploy."""
    import injuries as _inj
    out = []
    P = out.append
    wteam, wplayer = (team or "").lower(), (player or "").lower()
    P(f"injury probe - sport={sport} team~{wteam!r} player~{wplayer!r}")
    url = _inj._inj_url(sport)
    P(f"url = {url}")
    data = None
    try:
        data = _inj._ep._get(url, {}) or {}
    except Exception as e:
        P(f"FETCH FAILED: {str(e)[:200]}")
    if data is not None:
        blocks = data.get("injuries") or []
        total = teams_with = 0
        hit_team, hit_player, sample = [], [], []
        for blk in blocks:
            tm = blk.get("team") or {}
            tname = tm.get("displayName") or tm.get("name") or "?"
            items = blk.get("injuries") or blk.get("items") or []
            if items:
                teams_with += 1
            for it in items:
                total += 1
                ath = it.get("athlete") or {}
                nm = ath.get("displayName", "?")
                pos = ((ath.get("position") or {}).get("abbreviation")
                       or (ath.get("position") or {}).get("name") or "?")
                status = (it.get("status") or (it.get("type") or {}).get("description")
                          or (it.get("details") or {}).get("type") or "?")
                if len(sample) < 40:
                    sample.append(f"  {tname} | {nm} | {pos} | {status}")
                if wteam and wteam in tname.lower():
                    hit_team.append(f"{nm} ({pos}, {status})")
                if wplayer and wplayer in nm.lower():
                    hit_player.append(f"{tname}: {nm} ({pos}, {status})")
        P(f"BLOCKS={len(blocks)} teams_with_injuries={teams_with} total_player_rows={total}")
        P(f"WATCH team '{wteam}': " + ("; ".join(hit_team) if hit_team else "NOT LISTED in feed"))
        P(f"WATCH player '{wplayer}': " + ("; ".join(hit_player) if hit_player else "NOT FOUND in feed"))
        P("")
        P("sample (first 40 rows):")
        out.extend(sample or ["  (none)"])
    try:
        tbl = _inj._table(sport)
        bn = tbl.get("by_name") or {}
        P("")
        P(f"MODEL table: {len(bn)} teams carry an injury penalty")
        wt = _inj._norm(wteam)
        ent = next((v for k, v in bn.items() if wt and wt in k), None)
        if ent:
            plys = ", ".join(f"{p['name']}({p['impact']})" for p in ent.get("players", []))
            P(f"MODEL '{wteam}' penalty={ent.get('penalty')} players=[{plys}]")
        else:
            P(f"MODEL '{wteam}': no penalty entry")
    except Exception as e:
        P(f"table failed: {str(e)[:170]}")
    return Response(content="\n".join(out), media_type="text/plain")


@app.get("/api/card/pick")
def card_pick(sport: str = "", away: str = "", home: str = "", pick: str = "",
              line: str = "", fair: str = "", market: str = "", book: str = "",
              edge: str = "", prob: str = "", date: str = "", vs: int = 0,
              model_spread: str = "", market_spread: str = "",
              spread_book: str = "", best_book: str = "", kind: str = ""):
    """Render a branded PICK card as a PNG. The frontend passes exactly what's on
    screen (so the image can never drift from the card the user is looking at);
    every field is optional and missing ones render as em dashes. vs=1 shows the
    two sides as 'A vs B' (tennis/MMA) instead of 'Away @ Home'. Spread fields add
    a model-vs-market spread row and name the best book to place the wager."""
    try:
        import share_cards
        png = share_cards.render_pick_card({
            "sport": sport, "away": away, "home": home, "pick": pick,
            "line": line, "fair": _f(fair), "market": _f(market),
            "book": book, "edge": _f(edge), "prob": _f(prob),
            "event_time": date or None, "vs": bool(vs),
            "model_spread": _f(model_spread), "market_spread": _f(market_spread),
            "spread_book": spread_book, "best_book": best_book, "kind": kind,
        })
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=300",
                             "Content-Disposition": 'inline; filename="linelogic-pick.png"'})


@app.get("/api/card/prop")
def card_prop(sport: str = "", player: str = "", pos: str = "", team: str = "",
              opp: str = "", prop: str = "", proj: str = "", line: str = "",
              side: str = "", hit: str = "", book: str = "", odds: str = "",
              score: str = "", arch: str = "", style: str = "",
              img: str = "", edge: str = ""):
    """Render a branded Player-Edge PROP card as a PNG from exactly what's on the
    expanded player tile: the model projection, the line/side, hit %, Logic Score,
    best book and the player's archetype. Two styles: 'full' (default, all stats)
    and 'spotlight' (minimal, model verdict — social-friendly). Fields optional."""
    try:
        import share_cards
        png = share_cards.render_prop_card({
            "sport": sport, "player": player, "pos": pos, "team": team,
            "opp": opp, "prop": prop, "proj": _f(proj), "line": line or None,
            "side": side, "hit": _f(hit), "book": book, "odds": _f(odds),
            "score": _f(score), "arch": arch, "style": (style or "full"),
            "img": img, "edge": _f(edge),
        })
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=60",
                             "Content-Disposition": 'inline; filename="linelogic-prop.png"'})


def _recap_data(days: int = 30, sport: str | None = None):
    """Aggregate settled picks into W-L / units / ROI / CLV + a per-sport breakdown.
    Units use flat 1u staking at the taken price (same convention as /api/mlb/diag),
    so the number is honest and reproducible. CLV = did we beat the close."""
    from models import PickResult
    from collections import defaultdict

    def imp(o):
        if o is None:
            return None
        o = float(o)
        return (-o / (-o + 100.0)) if o < 0 else (100.0 / (o + 100.0))

    def payout(o, won):
        if o is None:
            return 0.0
        o = float(o)
        if won:
            return (o / 100.0) if o > 0 else (100.0 / -o)
        return -1.0

    since = dt.datetime.now() - dt.timedelta(days=days)
    with SessionLocal() as db:
        q = db.query(PickResult).filter(PickResult.settled_date >= since)
        if sport:
            q = q.filter(PickResult.sport == sport)
        rows = q.all()

    agg = defaultdict(lambda: {"w": 0, "l": 0, "p": 0, "u": 0.0, "np": 0,
                               "clv_sum": 0.0, "clv_n": 0, "beat": 0})
    tot = {"w": 0, "l": 0, "p": 0, "u": 0.0, "np": 0,
           "clv_sum": 0.0, "clv_n": 0, "beat": 0}

    def _add(bkt, r):
        if _is_push(r):
            bkt["p"] += 1
            return
        if r.correct:
            bkt["w"] += 1
        else:
            bkt["l"] += 1
        if r.taken_odds is not None:
            bkt["u"] += payout(r.taken_odds, r.correct)
            bkt["np"] += 1
            if r.close_odds is not None:
                c = imp(r.close_odds) - imp(r.taken_odds)
                bkt["clv_sum"] += c
                bkt["clv_n"] += 1
                if c > 0:
                    bkt["beat"] += 1

    for r in rows:
        _add(agg[r.sport], r)
        _add(tot, r)

    by_sport = []
    for sp, b in agg.items():
        if b["w"] + b["l"] + b["p"] == 0:
            continue
        by_sport.append({"sport": sp, "wins": b["w"], "losses": b["l"],
                         "units": round(b["u"], 2) if b["np"] else None})
    by_sport.sort(key=lambda x: (x["units"] if x["units"] is not None else -999),
                  reverse=True)

    win_pct = round(100.0 * tot["w"] / (tot["w"] + tot["l"]), 1) if (tot["w"] + tot["l"]) else 0.0
    roi = round(100.0 * tot["u"] / tot["np"], 1) if tot["np"] else None
    avg_clv = round(100.0 * tot["clv_sum"] / tot["clv_n"], 1) if tot["clv_n"] else None
    beat_pct = round(100.0 * tot["beat"] / tot["clv_n"], 1) if tot["clv_n"] else None
    return {
        "window": ("LAST %d DAYS" % days) if days not in (0, None) else "ALL TIME",
        "wins": tot["w"], "losses": tot["l"], "pushes": tot["p"],
        "win_pct": win_pct,
        "units": round(tot["u"], 2) if tot["np"] else None,
        "roi_pct": roi, "avg_clv": avg_clv, "beat_close_pct": beat_pct,
        "graded": tot["w"] + tot["l"] + tot["p"],
        "by_sport": by_sport,
    }


@app.get("/api/card/recap")
def card_recap(days: int = 30, sport: str = "", debug: int = 0):
    """Render a branded TRANSPARENCY RECAP card as a PNG from every graded pick in
    the window. ?debug=1 returns the computed numbers as JSON instead."""
    try:
        data = _recap_data(days=days, sport=(sport or None))
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)
    if debug:
        return JSONResponse(data)
    try:
        import share_cards
        png = share_cards.render_recap_card(data)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=600",
                             "Content-Disposition": 'inline; filename="linelogic-recap.png"'})





@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    await manager.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except Exception:
        # ANY disconnect/error path must clean up, or dead sockets pile up in the
        # broadcast list and the live engine wastes the single CPU pinging them.
        pass
    finally:
        await manager.disconnect(ws)


@app.get("/api/cbb_v53")
def cbb_v53(date: str | None = None):
    """Brand-new endpoint name (never existed before) to bypass any possibility
    of a stale route. Returns full diagnostics always. If THIS returns games but
    /api/ncaabb/games doesn't, the problem is route/deploy staleness."""
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    out = {"date": target.isoformat(), "hl_enabled": False, "hl_count": 0,
           "hl_error": None, "espn_count": 0, "espn_error": None,
           "hl_sample": [], "espn_sample": []}
    try:
        import highlightly as hl
        out["hl_enabled"] = hl.enabled()
        if hl.enabled():
            hg = hl.get_games(target) or []
            out["hl_count"] = len(hg)
            out["hl_sample"] = [g["away"]["name"] + " @ " + g["home"]["name"] for g in hg[:6]]
    except Exception as e:
        import traceback
        out["hl_error"] = traceback.format_exc()[-500:]
    try:
        from ncaab_baseball import get_games as espn_get
        eg = espn_get(target) or []
        out["espn_count"] = len(eg)
        out["espn_sample"] = [g["away"]["name"] + " @ " + g["home"]["name"] for g in eg[:6]]
    except Exception as e:
        import traceback
        out["espn_error"] = traceback.format_exc()[-500:]
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/version")
def version():
    """Backend build marker that PROVES which ncaabb_games code is live by
    introspecting the actual function signature, not a hardcoded string."""
    import inspect
    try:
        sig = str(inspect.signature(ncaabb_games))
        src = inspect.getsource(ncaabb_games)
        has_debug_return = '"diag": diag' in src
        has_jsonresponse = "JSONResponse" in src
        line_count = src.count("\n")
    except Exception:
        sig = "?"; has_debug_return = False; has_jsonresponse = False; line_count = 0
    return {"backend_build": "v68",
            "ncaabb_games_signature": sig,
            "has_debug_return": has_debug_return,
            "uses_JSONResponse": has_jsonresponse,
            "function_line_count": line_count}


@app.get("/api/live/scores")
def live_scores(sport: str = ""):
    """Live score snapshots for the team sports (score, clock, last play, win
    probability, players having a big night). Pages poll this when the live
    socket isn't connected; the socket pushes the same objects as they change."""
    import team_live
    sp = sport if sport in team_live.PATHS else None
    return JSONResponse({"t": time.time(), "sports": team_live.snapshot(sp)},
                        headers={"Cache-Control": "no-store"})


@app.get("/healthz")
@app.head("/healthz")
def healthz():
    """Lightweight health check for the platform's router (Railway/Render). Always
    fast, no DB or network, so the app is marked healthy and receives traffic."""
    return {"ok": True, "up_s": int(time.time() - _BOOT_AT)}


_BOOT_AT = time.time()


@app.get("/api/sgo/diag")
def sgo_diag(sport: str = "ncaaf"):
    """Why a team sport has no SportsGameOdds prices: the first scheduled game's
    match attempt plus the teams SGO actually returned."""
    try:
        import sgo_api
        games = team_games(sport) or []
        g = next((x for x in games if str(x.get("status") or "").lower() in _PRE_STATES), None)
        if not g:
            return JSONResponse({"sport": sport, "note": "no scheduled game today"})
        d = sgo_api.diag_game(sport, g["home"]["name"], g["away"]["name"])
        evs = sgo_api._league_events(sgo_api.SGO_LEAGUE.get(sport)) or []
        d["our_game"] = f"{g['away']['name']} @ {g['home']['name']}"
        d["all_events"] = [f"{(((e.get('teams') or {}).get('away') or {}).get('names') or {}).get('long')} @ "
                           f"{(((e.get('teams') or {}).get('home') or {}).get('names') or {}).get('long')} "
                           f"{(e.get('status') or {}).get('startsAt', '')}" for e in evs[:60]]
        d["event_limit"] = sgo_api.EVENT_LIMIT
        return JSONResponse(d, headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


@app.get("/api/odds/diag")
def _odds_diag():
    out = {"odds_api": None, "sgo_enabled": False, "sgo_game_odds_sample": None}
    try:
        import odds_api
        out["odds_api"] = odds_api.diag()
    except Exception as e:
        out["odds_api"] = {"error": str(e)}
    try:
        import sgo_api
        out["sgo_enabled"] = sgo_api.enabled()
    except Exception as e:
        out["sgo_enabled"] = f"error: {e}"
    # live test: does the SGO fallback return a game line for today's first MLB game?
    try:
        import mlb_provider
        games = mlb_provider.get_games(dt.date.today()) or []
        if games:
            g = games[0]
            import sgo_api
            so = sgo_api.get_game_odds("mlb", g["home"]["name"], g["away"]["name"])
            out["sgo_game_odds_sample"] = {"match": g["away"]["name"] + " @ " + g["home"]["name"],
                                           "odds": so}
            try:
                out["sgo_debug"] = sgo_api.diag_game("mlb", g["home"]["name"], g["away"]["name"])
            except Exception as e:
                out["sgo_debug"] = {"error": str(e)}
        else:
            out["sgo_game_odds_sample"] = {"note": "no MLB games today to sample"}
    except Exception as e:
        out["sgo_game_odds_sample"] = {"error": str(e)}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/dvp/nfl")
def _dvp_nfl(scoring: str = "ppr"):
    """Defense vs Position tables for the NFL (QB/RB/WR/TE), auto-built from box
    scores. scoring = ppr | half | standard changes only the Pts column."""
    try:
        import dvp
        return JSONResponse(dvp.nfl_dvp(scoring),
                            headers={"Cache-Control": "public, max-age=1800"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "tables": {}},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/cbb-portal")
def _cbb_portal():
    """NCAAB transfer-portal board, teams ranked by net production value gained
    vs lost (CollegeBasketballData). Needs CBBD_API_KEY."""
    try:
        import cbb_portal
        return JSONResponse(cbb_portal.board(),
                            headers={"Cache-Control": "public, max-age=3600"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "teams": []},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/cbb-portal/raw")
def _cbb_portal_raw(year: int = 0):
    """Raw CBBD portal + player-stats samples so we can see the EXACT JSON keys
    and whether names are actually present. Read-only, tiny."""
    try:
        import cbb_portal
        yr = year or cbb_portal._default_years()[0]
        portal = cbb_portal._get_safe("/recruiting/portal", {"year": yr})
        stats = cbb_portal._get_safe("/stats/player/season", {"season": yr - 1})
        out = {"year_tried": yr, "portal_count": len(portal),
               "portal_sample": portal[:4],
               "stats_count": len(stats),
               "stats_sample": stats[:2]}
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, headers={"Cache-Control": "no-store"})


@app.get("/api/cbb-portal/status")
def _cbb_portal_status():
    try:
        import cbb_portal
        return JSONResponse(cbb_portal.status(), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, headers={"Cache-Control": "no-store"})


@app.get("/api/cbb-portal/build")
def _cbb_portal_build(token: str = "", year: int = 0):
    """Force a rebuild (owner token). Use ?year= to pin the portal cycle."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        import cbb_portal
        d = cbb_portal.build(year=year or None)
        return JSONResponse({"status": "done", "season": d.get("season"),
                             "entries": d.get("count_entries"),
                             "teams": len(d.get("teams") or [])},
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, headers={"Cache-Control": "no-store"})


@app.get("/api/moves/{sport}")
def _roster_moves(sport: str):
    """Roster-change feed for a sport: trades, signings, free agency and (for
    college) transfer-portal activity — the moves that actually shift the model's
    ratings. Pulled from the Yardbarker transaction feed; NCAAF also carries a
    link to the full value-ranked portal board. Busiest in the offseason and
    around each league's trade deadline."""
    sport = (sport or "").lower()
    out = {"sport": sport, "moves": [], "kind": "trades"}
    if sport in ("ncaaf", "ncaab", "wncaab"):
        out["kind"] = "portal"
    if sport == "ncaaf":
        out["portal_board"] = "/portal"   # the ranked, value-scored CFB board
    try:
        from yardbarker import get_headlines
        out["moves"] = get_headlines(sport, limit=30, only_transactions=True)
    except Exception as e:
        print(f"[moves] {sport} failed: {e}")
    return out


@app.get("/api/pro-moves/{sport}")
def _pro_moves(sport: str):
    """Pro roster-change board (nba/mlb/nfl/nhl): per team, who they ADDED and
    LOST via trades / free agency / waivers from the start of the most recent
    offseason through today. Same shape as the college portal boards, so the
    frontend renders it identically. Builds in a background thread (never blocks
    the request); cached, settled moves never change."""
    try:
        import pro_moves
        return JSONResponse(pro_moves.board(sport),
                            headers={"Cache-Control": "public, max-age=3600"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "teams": []},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/cbase-portal")
def _cbase_portal():
    """College baseball transfer board (per school), parsed from ESPN's ranked
    top transfers. Each entry carries the player's overall rank. Cached ~12h."""
    try:
        import pro_moves
        return JSONResponse(pro_moves.cbase_board(),
                            headers={"Cache-Control": "public, max-age=3600"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "teams": []},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/dvp/nba")
def _dvp_nba():
    """Defense vs Position tables for the NBA (PG/SG/SF/PF/C), auto-built from box
    scores — points, rebounds, assists, 3s, steals, blocks, turnovers allowed."""
    try:
        import dvp
        return JSONResponse(dvp.nba_dvp(),
                            headers={"Cache-Control": "public, max-age=1800"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "tables": {}},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/ratings/{sport}")
def _college_ratings(sport: str):
    """Opponent-adjusted team ratings (SRS) for a college sport (ncaaf/ncaab)."""
    if sport not in ("ncaaf", "ncaab", "wncaab"):
        return JSONResponse({"error": "unsupported", "rows": []},
                            headers={"Cache-Control": "no-store"})
    try:
        import dvp
        return JSONResponse(dvp.college_ratings(sport),
                            headers={"Cache-Control": "public, max-age=1800"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300], "rows": []},
                            headers={"Cache-Control": "no-store"})


@app.get("/api/dvp/nfl-probe")
def _dvp_nfl_probe(game_id: str | None = None):
    """TEMP: dump one NFL game's box-score groups so we can confirm ESPN's exact
    column labels + whether position is present, before building the DvP tables."""
    try:
        import dvp
        return JSONResponse(dvp.nfl_probe(game_id), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, headers={"Cache-Control": "no-store"})


@app.get("/api/dvp/nba-probe")
def _dvp_nba_probe(game_id: str | None = None):
    """TEMP: confirm NBA box-score labels + resolved roster positions."""
    try:
        import dvp
        return JSONResponse(dvp.nba_probe(game_id), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, headers={"Cache-Control": "no-store"})


@app.get("/api/odds/usage")
def _odds_usage(month: str | None = None):
    """Where the Odds-API credits went this month, by category (player props by
    sport, game odds, tennis, soccer, golf). The API's own x-requests-used is the
    authoritative monthly total; this is the attributed breakdown."""
    try:
        import odds_api
        return JSONResponse(odds_api.usage(month), headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, headers={"Cache-Control": "no-store"})


@app.get("/api/surface/diag")
def _surface_diag(name: str = "A. Zverev", name2: str = "V. Kopriva"):
    """Diagnose surface-record lookups. ?name=...&name2=... to test specific
    players. Shows whether they resolve and (if so) the matched full key."""
    def probe(n):
        norm = _norm_surface_name(n)
        toks = [t.strip(".") for t in norm.split() if t.strip(".")]
        abbr = (toks[0][0] + " " + " ".join(toks[1:])) if (len(toks) >= 2 and len(toks[0]) == 1) else None
        rec = _resolve_surface_rec(n)
        return {
            "input": n, "normalized": norm, "abbrev_key": abbr,
            "direct_hit": norm in SURFACE_RECORDS,
            "abbrev_hit": SURFACE_ABBREV.get(abbr) if abbr else None,
            "resolved": bool(rec),
            "matched_name": (rec.get("name") if rec else None),
        }
    keys = list(SURFACE_RECORDS.keys())
    out = {
        "players_loaded": len(SURFACE_RECORDS),
        "abbrev_index_size": len(SURFACE_ABBREV),
        "sample_keys": keys[:25],
        "zverev_like_keys": [k for k in keys if "zverev" in k][:10],
        "kopriva_like_keys": [k for k in keys if "kopriva" in k][:10],
        "wta_coverage_probe": {nm: bool(_resolve_surface_rec(nm)) for nm in
                               ("Iga Swiatek", "Aryna Sabalenka", "Coco Gauff",
                                "Elena Rybakina", "Jessica Pegula")},
        "probe_a": probe(name),
        "probe_b": probe(name2),
    }
    try:
        from apitennis import _infer_surface
        out["surface_inference_examples"] = {
            t: _infer_surface(t, tr) for t, tr in (
                ("French Open", "ATP"), ("Wimbledon", "WTA"),
                ("Porsche Tennis Grand Prix Stuttgart", "WTA"),
                ("Boss Open Stuttgart", "ATP"), ("Cincinnati Open", "ATP"))}
    except Exception as e:
        out["surface_inference_examples"] = {"error": str(e)}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/tennis/surface-backfill")
def _surface_backfill(confirm: str = ""):
    """One-time fill-in: tennis matches stored before surface inference existed
    carry surface='Unknown'. Recompute them with the same tournament inference new
    matches now use. Safe to re-run; only touches rows still marked Unknown."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to run",
                             "effect": "sets surface for tennis matches currently 'Unknown'"})
    try:
        from apitennis import _infer_surface
    except Exception as e:
        return JSONResponse({"error": f"infer import failed: {e}"})
    updated, by_surface = 0, {}
    try:
        with SessionLocal() as db:
            rows = db.query(Match).filter(Match.surface == "Unknown").all()
            for m in rows:
                surf = _infer_surface(m.tournament, m.tier, m.scheduled)
                if surf and surf != "Unknown":
                    m.surface = surf
                    by_surface[surf] = by_surface.get(surf, 0) + 1
                    updated += 1
            if updated:
                db.commit()
    except Exception as e:
        return JSONResponse({"error": str(e)})
    return JSONResponse({"updated": updated, "by_surface": by_surface},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/surface/fetchtest")
def _surface_fetchtest():
    """Probe, from the running server, several URL forms for one Sackmann CSV so
    we can see which (if any) the host actually serves. Decides network-vs-URL."""
    import urllib.request as _ur, urllib.error as _ue
    repo = "tennis_wta"
    fname = "wta_matches_2024.csv"
    _tok = (os.environ.get("DATA_TOKEN")
            or os.environ.get("GITHUB_DATA_TOKEN")
            or os.environ.get("GH_DATA_TOKEN") or "")
    _ua = {"User-Agent": "linelogic-surface/1.0"}
    # GitHub's contents API with the "raw" media type streams the file directly
    # (no 1MB base64 cap) and api.github.com is essentially never IP-blocked.
    _api_h = dict(_ua); _api_h["Accept"] = "application/vnd.github.raw"
    if _tok:
        _api_h["Authorization"] = f"Bearer {_tok}"
    candidates = [
        ("raw_master",    f"https://raw.githubusercontent.com/JeffSackmann/{repo}/master/{fname}", _ua),
        ("github_api_raw", f"https://api.github.com/repos/JeffSackmann/{repo}/contents/{fname}?ref=master", _api_h),
        # --- host-reachability checks (do GitHub hosts answer Railway AT ALL?) ---
        ("api_ratelimit", "https://api.github.com/rate_limit", _api_h),
        ("github_git_refs", f"https://github.com/JeffSackmann/{repo}.git/info/refs?service=git-upload-pack", _ua),
    ]
    results = []
    for label, url, hdrs in candidates:
        row = {"label": label, "url": url}
        if label in ("github_api_raw", "api_ratelimit"):
            row["auth"] = "bearer-token" if _tok else "anonymous(60/hr)"
        try:
            req = _ur.Request(url, headers=hdrs)
            with _ur.urlopen(req, timeout=30) as r:
                data = r.read().decode("utf-8", "replace")
            row["status"] = getattr(r, "status", 200)
            row["bytes"] = len(data)
            row["lines"] = data.count("\n")
            row["first_line"] = data.split("\n", 1)[0][:200]
        except _ue.HTTPError as e:
            row["error"] = f"HTTPError {e.code}"
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {e}"
        results.append(row)
    reachable = [r["label"] for r in results if "status" in r]
    return JSONResponse({"file": fname, "hosts_that_answered": reachable, "results": results},
                        headers={"Cache-Control": "no-store"})


# ---- favicon / app icons (embedded so they survive a forgotten git add) ----
import base64 as _b64
@app.get("/")
@app.head("/")
def index():
    # No-cache so every deploy reaches the browser immediately. index.html is
    # small; the cost is negligible and it prevents stale-frontend confusion.
    # HEAD is accepted too so platform health checks don't get a 405.
    _h = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
    try:
        import seo_pages
        meta = seo_pages.gsv_meta()             # Search Console "HTML tag" verification, if set
        if meta:
            with open("index.html", encoding="utf-8") as f:
                return HTMLResponse(f.read().replace("<head>", "<head>" + meta, 1), headers=_h)
    except Exception:
        pass
    return FileResponse("index.html", headers=_h)


def _maybe_void_ladder_leg(db, leg, now, stale_days):
    """If a leg has been unsettled longer than stale_days and still can't be graded
    (game never posted a result, bad ref, etc.), void it: mark it settled with
    result='void' so it's excluded from the W/L record and the bankroll/rung are
    left untouched. This guarantees the ladder can never freeze for days on an
    ungradable leg again -- the next day picks a fresh one. Returns True if voided."""
    if not leg.pick_date:
        return False
    if (now - leg.pick_date).days >= stale_days:
        leg.settled = True
        leg.result = "void"
        return True
    return False


_LADDER_FIX = {"done": False, "notes": []}


def _settle_ladder():
    """Grade finished ladder legs into the challenge state, using the SAME win/loss
    the pick record uses (PickResult).

    Walks EVERY unsettled leg oldest-first so older legs always catch up. Handles
    two leg shapes:
      * single-game leg -> settle from its PickResult (sport+ref).
      * COMBO leg (game_ref 'combo:g1,g2,...') -> wins only if ALL sub-games win,
        loses if ANY loses, else stays pending. (The old code matched a single
        PickResult by ref, so a combo's synthetic ref never matched and the leg sat
        unsettled forever -- freezing the ladder and re-posting the same pick daily.)
    A leg that stays ungradable past LADDER_STALE_DAYS is voided so it can't freeze
    the ladder."""
    settled = []
    try:
        import ladder as L
        from models import LadderLeg, PickResult
        stale_days = int(os.environ.get("LADDER_STALE_DAYS", "4"))
        now = dt.datetime.utcnow()
        with SessionLocal() as db:
            def _pr(sport, ref):
                q = db.query(PickResult).filter(PickResult.ref == ref)
                if sport and sport != "combo":
                    q = q.filter(PickResult.sport == sport)
                return q.first()

            legs = (db.query(LadderLeg)
                      .filter(LadderLeg.settled == False)  # noqa: E712
                      .order_by(LadderLeg.pick_date.asc(), LadderLeg.id.asc()).all())
            for leg in legs:
                ref = leg.game_ref or ""
                if ref.startswith("combo:"):
                    gids = [g for g in ref[len("combo:"):].split(",") if g]
                    prs = [_pr(None, g) for g in gids] if gids else []
                    if gids and any(pr is not None and pr.correct is False for pr in prs):
                        L.settle_leg(db, leg, False)          # any leg lost -> combo loses
                    elif gids and all(pr is not None and pr.correct is True for pr in prs):
                        L.settle_leg(db, leg, True)           # every leg won -> combo wins
                    elif _maybe_void_ladder_leg(db, leg, now, stale_days):
                        pass                                  # ungradable too long -> voided
                    else:
                        continue                              # still pending
                else:
                    if not ref:
                        if not _maybe_void_ladder_leg(db, leg, now, stale_days):
                            continue
                    elif L._spread_parts(leg.pick):
                        # a spread leg grades against its spread, not the winner
                        g = L.grade_spread_leg(db, leg)
                        if g is None:
                            if not _maybe_void_ladder_leg(db, leg, now, stale_days):
                                continue
                        else:
                            L.settle_leg(db, leg, g)
                    else:
                        pr = _pr(leg.sport, ref)
                        if not pr or pr.correct is None:
                            if not _maybe_void_ladder_leg(db, leg, now, stale_days):
                                continue                      # not graded yet -> wait
                        else:
                            L.settle_leg(db, leg, bool(pr.correct))
                settled.append({"date": str(leg.pick_date)[:10], "rung": leg.rung,
                                "pick": leg.pick, "result": leg.result})
            db.commit()
            if not _LADDER_FIX["done"]:
                _LADDER_FIX["done"] = True
                try:
                    _LADDER_FIX["notes"] = L.repair(db)
                except Exception as _re:
                    print(f"[ladder] repair failed: {_re}")
            elif settled:
                L.replay(db)
            if settled or _LADDER_FIX["notes"]:
                try:
                    import promo_routes as _pr_mod
                    _pr_mod._ladder_cache["data"] = None
                except Exception:
                    pass
            pending = (db.query(LadderLeg)
                         .filter(LadderLeg.settled == False).count())  # noqa: E712
        return {"settled": len(settled), "legs": settled, "still_pending": pending}
    except Exception as e:
        print(f"[ladder] settle failed: {e}")
        return {"settled": 0, "error": str(e)[:150]}


@app.get("/api/ladder/settle")
def ladder_settle(token: str = ""):
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    return _settle_ladder()


@app.get("/api/nhl/data-probe")
def nhl_data_probe():
    """Gate test for the NHL Player Edge: what advanced-data sources can THIS server
    reach? Tries the official NHL stats API (skater/goalie season summaries) and
    MoneyPuck's expected-goals CSV, and reports status + a sample of the fields each
    returns, so the builder targets whatever is reachable."""
    import httpx
    out = {}
    ua = {"User-Agent": "Mozilla/5.0 (LineLogic NHLProbe)"}
    # current season id (e.g. 20262027) and the prior completed one
    y = dt.date.today().year
    seasons = [f"{y}{y+1}", f"{y-1}{y}"] if dt.date.today().month >= 9 else [f"{y-1}{y}", f"{y-2}{y-1}"]
    tries = {
        "nhl_skater_summary": f"https://api.nhle.com/stats/rest/en/skater/summary?limit=5&start=0&cayenneExp=seasonId={seasons[0]}%20and%20gameTypeId=2",
        "nhl_skater_prev": f"https://api.nhle.com/stats/rest/en/skater/summary?limit=5&start=0&cayenneExp=seasonId={seasons[1]}%20and%20gameTypeId=2",
        "nhl_goalie_summary": f"https://api.nhle.com/stats/rest/en/goalie/summary?limit=5&start=0&cayenneExp=seasonId={seasons[1]}%20and%20gameTypeId=2",
    }
    for name, url in tries.items():
        try:
            r = httpx.get(url, headers=ua, timeout=25.0, follow_redirects=True)
            j = None
            try:
                j = r.json()
            except Exception:
                pass
            data = (j or {}).get("data") if isinstance(j, dict) else None
            out[name] = {"status": r.status_code, "rows": (len(data) if data else 0),
                         "fields": sorted(list(data[0].keys()))[:60] if data else [],
                         "sample": data[0] if data else None}
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    # MoneyPuck (expected goals) — third-party host, may or may not be reachable
    for name, yr in (("moneypuck_skaters", seasons[1][:4]),):
        url = f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{yr}/regular/skaters.csv"
        try:
            r = httpx.get(url, headers=ua, timeout=25.0, follow_redirects=True)
            body = r.text or ""
            out[name] = {"status": r.status_code, "bytes": len(body),
                         "header": body.splitlines()[0][:600] if body.strip() else ""}
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    out["_seasons_tried"] = seasons
    return out


@app.get("/api/mlb/statcast-probe")
def mlb_statcast_probe():
    """Gate test for the Venom-style props build: can THIS server reach Baseball
    Savant (Statcast)? Tries the batter expected-stats and pitch-arsenal CSV
    leaderboards and reports status + size + the header row of each. If these come
    back 200 with real CSV, we can build the full Statcast depth; if they're blocked,
    we know before building and pick another route."""
    import httpx
    yr = dt.date.today().year
    targets = {
        "batter_expected": f"https://baseballsavant.mlb.com/leaderboard/expected_statistics?type=batter&year={yr}&position=&team=&min=q&csv=true",
        "batter_exitvelo": f"https://baseballsavant.mlb.com/leaderboard/statcast?type=batter&year={yr}&min=q&csv=true",
        "pitch_arsenal":   f"https://baseballsavant.mlb.com/leaderboard/pitch-arsenal-stats?type=pitcher&pitchType=&year={yr}&team=&min=100&csv=true",
    }
    out = {}
    headers = {"User-Agent": "Mozilla/5.0 (LineLogic StatcastProbe)"}
    for name, url in targets.items():
        try:
            r = httpx.get(url, headers=headers, timeout=25.0, follow_redirects=True)
            body = r.text or ""
            first = body.splitlines()[0][:400] if body.strip() else ""
            rows = max(0, body.count("\n") - 1)
            out[name] = {"status": r.status_code, "bytes": len(body),
                         "rows": rows, "header": first}
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    out["_year"] = yr
    out["_verdict"] = ("reachable" if any(isinstance(v, dict) and v.get("status") == 200
                                          and v.get("rows", 0) > 10 for v in out.values())
                       else "blocked_or_empty")
    return out


@app.get("/api/mlb/diag")
def mlb_diag(token: str = "", days: int = 40):
    """Read-only diagnostic for the MLB model over the last `days`. Reports record,
    calibration (model prob vs actual), units, and — the key one — CLV (did the
    picks beat the closing line). Positive CLV while losing = variance; negative
    CLV = real degradation. Also splits favorites vs underdogs and by week so we
    can see where it turned."""
    admin_tok = os.environ.get("PROMO_CRON_TOKEN", "").strip()
    if admin_tok and (token or "").strip() != admin_tok:
        return {"error": "forbidden"}
    from models import PickResult

    def imp(o):
        if o is None:
            return None
        o = float(o)
        return (-o / (-o + 100.0)) if o < 0 else (100.0 / (o + 100.0))

    def payout(o, won):
        if o is None:
            return 0.0
        o = float(o)
        if won:
            return (o / 100.0) if o > 0 else (100.0 / -o)
        return -1.0

    since = dt.datetime.now() - dt.timedelta(days=days)
    try:
        with SessionLocal() as db:
            rows = (db.query(PickResult)
                      .filter(PickResult.sport == "mlb",
                              PickResult.settled_date >= since)
                      .order_by(PickResult.settled_date).all())
    except Exception as e:
        return {"error": f"query failed: {str(e)[:150]}"}
    if not rows:
        return {"picks": 0, "note": "no MLB pick_results in this window"}

    n = len(rows)
    wins = sum(1 for r in rows if r.correct)
    probs = [r.prob for r in rows if r.prob is not None]
    priced = [r for r in rows if r.taken_odds is not None]
    units = round(sum(payout(r.taken_odds, r.correct) for r in priced), 2)
    clv_rows = [r for r in rows if r.taken_odds is not None and r.close_odds is not None]
    clv_vals = [imp(r.close_odds) - imp(r.taken_odds) for r in clv_rows]
    avg_clv = round(100.0 * sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    beat_close = sum(1 for v in clv_vals if v > 0)

    from collections import defaultdict
    wk = defaultdict(lambda: [0, 0, 0.0])
    for r in rows:
        k = r.settled_date.strftime("%Y-W%U")
        wk[k][0] += 1
        wk[k][1] += 1 if r.correct else 0
        if r.taken_odds is not None:
            wk[k][2] += payout(r.taken_odds, r.correct)
    weekly = [{"week": k, "picks": v[0], "wins": v[1],
               "win_pct": round(100.0 * v[1] / v[0], 1) if v[0] else 0,
               "units": round(v[2], 2)} for k, v in sorted(wk.items())]

    def split(rs):
        if not rs:
            return None
        w = sum(1 for r in rs if r.correct)
        return {"picks": len(rs), "wins": w,
                "win_pct": round(100.0 * w / len(rs), 1),
                "units": round(sum(payout(r.taken_odds, r.correct) for r in rs), 2)}

    return {
        "window_days": days, "picks": n, "wins": wins,
        "win_pct": round(100.0 * wins / n, 1),
        "avg_model_prob_pct": round(100.0 * sum(probs) / len(probs), 1) if probs else None,
        "units": units, "priced_picks": len(priced),
        "clv": {"picks_with_close": len(clv_rows), "avg_clv_pct": avg_clv,
                "beat_close": beat_close,
                "beat_close_pct": round(100.0 * beat_close / len(clv_rows), 1) if clv_rows else None},
        "favorites": split([r for r in priced if r.taken_odds < 0]),
        "underdogs": split([r for r in priced if r.taken_odds >= 0]),
        "weekly": weekly,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# LINE LOGIC DISCORD BOT INTEGRATION
#   /api/model     — single-team read for the bot's /model
#   /api/generate  — unified AI engine (/explain, /why, /tweet, /ask, ...)
#   notify_discord — backend -> bot webhook push
# Reuses _ensure_day, _gather_plays, _enrich_odds. Safe to delete this block.
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/api/model")
def _match_sides(match: str):
    """Split a board matchup into its two sides. Team sports are '{away} @ {home}',
    tennis is '{player_a} vs {player_b}'. Returns [] if the format is unknown —
    callers must treat that as 'side unresolved', never as a default."""
    s = str(match or "").strip()
    for sep in (" @ ", " vs ", " v "):
        if sep in s:
            a, _, b = s.partition(sep)
            a, b = a.strip(), b.strip()
            if a and b:
                return [a, b]
    return []


def _norm_name(s):
    """Lowercase, accent-free, punctuation-free form for name comparison."""
    import unicodedata as _ud
    s = _ud.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[.\-']", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def _name_matches(needle, name):
    """Does `needle` name `name`? Handles the abbreviated forms the tennis and
    UFC feeds use: the board stores 'F. C. Jianu' while people type 'Filip Jianu'
    or just 'Jianu', and a plain substring test misses both. Surname must match;
    if a forename was given, its initial must agree, so 'J. Smith' won't answer
    to 'Mike Smith'."""
    n, s = _norm_name(needle), _norm_name(name)
    if not n or not s:
        return False
    if n in s:
        return True
    nt, st = n.split(), s.split()
    if not nt or not st or nt[-1] != st[-1]:
        return False
    return len(nt) == 1 or nt[0][0] == st[0][0]


def _ufc_lookup(target, team):
    """UFC isn't part of _gather_plays, so /track could never find a fighter.
    Read the card directly and return a play-shaped dict."""
    try:
        import ufc_provider
        games = ufc_provider.get_games(target) or []
    except Exception as e:
        print(f"[model_lookup] ufc fetch failed for {target}: {e}")
        return None
    try:
        _attach_odds("ufc", games)
    except Exception:
        pass
    for g in games:
        home = (g.get("home") or {}).get("name")
        away = (g.get("away") or {}).get("name")
        if not home or not away:
            continue
        matched = next((s for s in (away, home) if _name_matches(team, s)), None)
        if not matched:
            continue
        ph = g.get("prob_home")
        pa = g.get("prob_away")
        if pa is None and ph is not None:
            pa = 1.0 - float(ph)
        ph, pa = float(ph or 0), float(pa or 0)
        pick = home if ph >= pa else away
        prob = max(ph, pa)
        o = g.get("odds") or {}
        mo = o.get("ml_home") if pick == home else o.get("ml_away")
        fair = (-round(100 * prob / (1 - prob)) if prob >= 0.5 and prob < 1
                else round(100 * (1 - prob) / prob) if 0 < prob < 0.5 else None)
        return {
            "found": True, "date": target.isoformat(), "sport": "ufc",
            "ref": str(g.get("id")) if g.get("id") is not None else None,
            "match": f"{away} vs {home}", "pick": pick, "prob": prob,
            "win_pct": round(prob * 100), "confidence": g.get("confidence"),
            "market_odds": mo, "fair_odds": fair,
            "edge_pct": None, "has_edge": False,
            "event_time": g.get("event_time") or g.get("time"),
            "sides": [away, home], "matched_side": matched,
            "side_is_model_pick": matched == pick,
        }
    return None


def model_lookup(team: str, sport: str | None = None, days: int = 3):
    """On-demand model read for one team/player across today..today+days.

    IMPORTANT: `pick` is the MODEL's side. It is NOT necessarily the side the
    caller searched for — searching 'Marlins' finds the Marlins/Astros game even
    when the model likes the Astros. `matched_side` is the side the search term
    actually names, and is what a caller recording a USER's bet must use. Reading
    `pick` for that purpose silently books people onto the opposite team."""
    needle = (team or "").strip().lower()
    if not needle:
        return {"found": False, "error": "no team provided"}
    days = max(1, min(int(days or 1), 7))
    today = dt.date.today()
    for offset in range(days):
        target = today + dt.timedelta(days=offset)
        try:
            _ensure_day(target)
            plays = _gather_plays(target)
        except Exception as e:
            print(f"[model_lookup] gather failed for {target}: {e}")
            plays = []
        for p in plays:
            if sport and p.get("sport") != sport:
                continue
            hay = (str(p.get("match", "")) + " " + str(p.get("pick", ""))).lower()
            # which side did the caller actually name? name-aware first, so
            # abbreviated tennis entries still resolve, then plain substring.
            sides = _match_sides(p.get("match"))
            matched = next((s for s in sides if _name_matches(team, s)), None)
            if matched is None and needle not in hay:
                continue
            p = dict(p)
            try:
                _enrich_odds(p)
            except Exception:
                pass
            prob = p.get("prob") or 0
            edge = p.get("edge_pct")
            pick = p.get("pick")
            is_model_pick = bool(matched and pick and
                                 _norm_name(matched) == _norm_name(pick))
            return {
                "found": True, "date": target.isoformat(), "sport": p.get("sport"),
                "ref": str(p.get("id")) if p.get("id") is not None else None,
                "match": p.get("match"), "pick": pick, "prob": prob,
                "win_pct": round(prob * 100), "confidence": p.get("confidence"),
                "market_odds": p.get("market_odds"), "fair_odds": p.get("fair_odds"),
                "edge_pct": edge, "has_edge": bool(edge is not None and edge > 0),
                "event_time": p.get("event_time"),
                "sides": sides, "matched_side": matched,
                "side_is_model_pick": is_model_pick,
            }
        # UFC lives outside _gather_plays entirely — search the card separately.
        # get_games() already falls forward to the next card up to 60 days out, so
        # one call covers the whole lookahead; repeating it per day would refetch
        # the same bouts.
        if offset == 0 and (not sport or sport == "ufc"):
            hit = _ufc_lookup(target, team)
            if hit:
                return hit
    return {"found": False, "team": team,
            "note": f"No game found for '{team}' in the next {days} day(s)."}


# ---- /api/generate : unified AI engine (Claude Haiku -> Gemini -> OpenAI) ----
_LLM_ANTHROPIC = (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_API_KEY") or "").strip()
_LLM_GEMINI = os.environ.get("GEMINI_API_KEY", "").strip()
_LLM_OPENAI = os.environ.get("OPENAI_API_KEY", "").strip()
_ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")

_LL_SYSTEM_PROMPT = (
    "You are a sports analytics writer for Line Logic. You explain WHY a "
    "mathematical model reached its projection, in plain, professional language. "
    "HARD RULES: Never invent stats, names, records, or reasons. Use ONLY the "
    "facts provided; if a fact isn't provided, don't mention it. Never use hype "
    "words (lock, guaranteed, insane, free money, max bet). Outcomes are "
    "high-variance; no single bet is guaranteed. When useful, explain how the "
    "model's win probability compares to the market price to create positive "
    "expected value."
)
_LL_ASK_SYSTEM_PROMPT = _LL_SYSTEM_PROMPT + (
    " You are answering a user's question about this play. Answer ONLY from the "
    "facts provided. If the facts don't contain the answer, say: 'The current "
    "Line Logic model doesn't include enough information to answer that "
    "confidently.' If the user asks how much to bet, whether to parlay, or any "
    "staking/bankroll-sizing question, DO NOT advise — reply that bet sizing is "
    "personal and point them to /learn unit and /learn bankroll."
)
_LL_MODE_PROMPTS = {
    "why": ("Give 3-5 short bullet reasons the model favors this side, each under "
            "12 words. Output plain lines starting with '- '. No preamble.", 300),
    "writeup": ("Write a 500-700 word analysis with these sections, each a short "
                "header: Overview, Model, Matchup, Market, Risks, Final Thoughts. "
                "Professional, no hype.", 1200),
    "full": ("Write a clean 3-paragraph breakdown of how the model's projection "
             "lines up against the market price. No hype.", 600),
    "confidence": ("Explain what the model's confidence grade means for THIS play "
                   "in 2-3 sentences: what makes the opportunity above or below "
                   "average. End by conveying, in your own words: confidence "
                   "reflects the quality of the betting opportunity, not the "
                   "certainty of the outcome — even high-confidence plays lose "
                   "sometimes.", 400),
    "tweet": ("Write a single X/Twitter post under 240 characters. One line on the "
              "play, then model %, market price, and edge as short stat lines. "
              "Calm and factual, no hashtag spam, no hype words.", 200),
    "discord": ("Write a short Discord-friendly blurb: one sentence of context, then "
                "model %, market, and edge as bold stat lines.", 300),
    "newsletter": ("Write a 150-250 word newsletter blurb: a friendly lead, the "
                   "model's read, and one line on the main risk.", 500),
    "article": ("Write a 1200-1500 word article-style breakdown for the website. "
                "Clear sections, informative, no hype.", 2200),
}
_LL_DISC_SHORT = "\n\nValue play, not a guaranteed outcome."
_LL_DISC_TWEET = "\n\nValue play — not a guarantee."
_LL_DISC_LONG = ("\n\n—\nLine Logic explanations describe the model's reasoning. "
                 "Betting involves risk and variance; no outcome is guaranteed. "
                 "Bet responsibly.")


def _ll_disclaimer_for(mode: str) -> str:
    if mode == "tweet":
        return _LL_DISC_TWEET
    if mode in ("writeup", "article", "newsletter"):
        return _LL_DISC_LONG
    return _LL_DISC_SHORT


def _ll_facts_from_play(play: dict) -> dict:
    facts = {}
    for k in ("match", "pick", "win_pct", "market_odds", "fair_odds",
              "edge_pct", "confidence", "sport"):
        v = play.get(k)
        if v is not None:
            facts[k] = v
    return facts


def _ll_sources_from_play(play: dict) -> dict:
    src = {"Model projection": "Line Logic model"}
    if play.get("market_odds") is not None:
        src["Market odds"] = "Sportsbook consensus (your odds provider)"
    return src


async def _ll_post_anthropic(system, user, max_tokens):
    import httpx
    async with httpx.AsyncClient(timeout=14.0) as c:
        r = await c.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": _LLM_ANTHROPIC, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": _ANTHROPIC_MODEL, "max_tokens": max_tokens,
                  "system": system, "messages": [{"role": "user", "content": user}]})
        if r.status_code >= 400:
            print(f"[anthropic] HTTP {r.status_code} using model='{_ANTHROPIC_MODEL}': {r.text[:400]}")
        r.raise_for_status()
        blocks = r.json().get("content", [])
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


async def _ll_post_gemini(system, user, max_tokens):
    import httpx
    async with httpx.AsyncClient(timeout=14.0) as c:
        r = await c.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent",
            params={"key": _LLM_GEMINI},
            json={"contents": [{"parts": [{"text": f"{system}\n\n{user}"}]}],
                  "generationConfig": {"maxOutputTokens": max_tokens}})
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


async def _ll_post_openai(system, user, max_tokens):
    import httpx
    async with httpx.AsyncClient(timeout=14.0) as c:
        r = await c.post("https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {_LLM_OPENAI}"},
            json={"model": "gpt-4o-mini", "max_tokens": max_tokens, "temperature": 0.4,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()


async def _ll_run_llm(system, user, max_tokens):
    for has_key, fn, name in (
        (_LLM_ANTHROPIC, _ll_post_anthropic, "anthropic"),
        (_LLM_GEMINI, _ll_post_gemini, "gemini"),
        (_LLM_OPENAI, _ll_post_openai, "openai"),
    ):
        if not has_key:
            continue
        try:
            out = await fn(system, user, max_tokens)
            if out:
                return out
        except Exception as e:
            print(f"[generate] {name} failed, falling through: {e}")
    return None


async def _ll_generate_impl(q: str, mode: str, question: str = ""):
    play = model_lookup(team=q)
    if not play or not play.get("found"):
        return {"found": False, "q": q}
    base = {"found": True, "mode": mode, "pick": play.get("pick"),
            "match": play.get("match"), "win_pct": play.get("win_pct"),
            "market_odds": play.get("market_odds"), "edge_pct": play.get("edge_pct"),
            "confidence": play.get("confidence")}
    if mode == "sources":
        return {**base, "sources": _ll_sources_from_play(play)}
    facts = _ll_facts_from_play(play)
    if mode == "ask":
        user = f"Facts (use only these):\n{facts}\n\nUser question: {question}"
        text = await _ll_run_llm(_LL_ASK_SYSTEM_PROMPT, user, 500)
        return {**base, "answer": (text or "") + (_LL_DISC_SHORT if text else "")}
    instruction, max_tokens = _LL_MODE_PROMPTS.get(mode, _LL_MODE_PROMPTS["full"])
    user = f"Facts (use only these):\n{facts}\n\nTask: {instruction}"
    text = await _ll_run_llm(_LL_SYSTEM_PROMPT, user, max_tokens)
    if not text:
        return {**base, "content": None}
    text += _ll_disclaimer_for(mode)
    if mode == "why":
        bullets = [ln.lstrip("-• ").strip() for ln in text.splitlines()
                   if ln.strip() and not ln.strip().startswith("Value play")]
        return {**base, "bullets": bullets[:6]}
    return {**base, "content": text}


@app.get("/api/generate")
async def generate_get(q: str, mode: str = "full", question: str = ""):
    return await _ll_generate_impl(q, mode, question)


@app.post("/api/generate")
async def generate_post(payload: dict):
    return await _ll_generate_impl(
        payload.get("q") or payload.get("team") or "",
        payload.get("mode", "full"), payload.get("question", ""))


# ---- notify_discord : push a post to the bot's webhook ----
_DISCORD_BOT_SERVICE_URL = os.environ.get("DISCORD_BOT_SERVICE_URL", "").strip()
_LL_WEBHOOK_SECRET = os.environ.get("WEBHOOK_SHARED_SECRET", "").strip()


async def notify_discord(channel_key: str, title: str, description: str = "",
                         fields: list | None = None, notify_sport: str | None = None):
    if not _DISCORD_BOT_SERVICE_URL:
        print("[notify_discord] DISCORD_BOT_SERVICE_URL not set; skipping.")
        return False
    import httpx
    url = f"{_DISCORD_BOT_SERVICE_URL}/post/{channel_key}"
    payload = {"title": title, "description": description, "fields": fields or []}
    if notify_sport:
        payload["notify_sport"] = notify_sport
    headers = {"X-Webhook-Secret": _LL_WEBHOOK_SECRET}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return True
    except Exception as e:
        print(f"[notify_discord] failed: {e}")
        return False


# ---- /api/picks/quick : board with odds, NO LLM narration (fast) -------------
# Enriched-board cache. _enrich_odds hits the odds providers per play (tennis
# calls its API once per match), so building the full board is slow enough to
# time out callers. We cache the enriched result briefly — the daily card, the
# bot, and the site all read the same warm copy instead of each rebuilding it.
_quick_cache: dict = {}
_QUICK_TTL = int(os.environ.get("PICKS_QUICK_TTL", "600"))   # seconds


# ---- Win totals : projected season wins vs the book -------------------------
WIN_TOTAL_SPORTS = {"nfl", "ncaaf", "nba", "ncaab", "nhl", "mlb"}
_wt_cache: dict = {}
_wt_building: set = set()
_WT_TTL = int(os.environ.get("WIN_TOTALS_TTL", "3600"))   # schedules move slowly


def _json_clean(o):
    """NaN/inf -> None, recursively. FastAPI refuses non-finite floats with a bare
    500, so one bad rating in a 365-team build used to blank the whole page."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _json_clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_clean(v) for v in o]
    return o


def _wt_build(sport: str):
    """Build one league's projections in the background. Projecting 30-100
    team schedules live takes 30-100s, so this never runs on the request
    path — it populates _wt_cache for the endpoint and warmer to serve."""
    if sport in _wt_building:
        return
    _wt_building.add(sport)
    # (threading wasn't imported at module level, so this raised a bare 500 on a
    # cold cache and left the sport flagged "building" until the warmer ran.)

    def _go():
        try:
            import win_totals_provider as WTP
            data = _json_clean(WTP.project_league(sport))
            _wt_cache[sport] = (time.time(), data)
        except Exception as e:
            print(f"[wintotals] {sport} failed: {e}")
        finally:
            _wt_building.discard(sport)
    threading.Thread(target=_go, daemon=True).start()


@app.get("/api/wintotals/{sport}")
def win_totals_league(sport: str):
    """Whole-league win-total projections. Projection-only for now (no book
    lines wired), ranked by projected wins. Served from a background-built
    cache so a cold request never blocks the browser for a minute."""
    sport = sport.lower()
    if sport not in WIN_TOTAL_SPORTS:
        return {"error": "unsupported", "supported": sorted(WIN_TOTAL_SPORTS)}
    now = time.time()
    hit = _wt_cache.get(sport)
    if hit and now - hit[0] < _WT_TTL:
        return hit[1]
    # Stale or cold: kick a background rebuild, serve what we have meanwhile.
    _wt_build(sport)
    if hit:
        return hit[1]
    return {"sport": sport, "teams": [], "building": True, "count": 0}


@app.get("/api/wintotals/{sport}/{team_id}")
def win_totals_team(sport: str, team_id: str):
    """One team's projected win total + game-by-game walk-through."""
    sport = sport.lower()
    if sport not in WIN_TOTAL_SPORTS:
        return {"error": "unsupported"}
    try:
        import win_totals_provider as WTP
        teams = {t["team_id"]: t for t in WTP.league_teams(sport)}
        meta = teams.get(str(team_id))
        name = meta["name"] if meta else str(team_id)
        pr = WTP.project_team(sport, str(team_id), name)
    except Exception as e:
        print(f"[wintotals] team {team_id} failed: {e}")
        return {"error": "unavailable"}
    if not pr:
        return {"error": "not_found"}
    return _json_clean(pr)


@app.get("/api/picks/quick")
def picks_quick(date: str | None = None, sport: str | None = None,
                min_prob: float = 0.0, min_edge: float = 0.0):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    ck = target.isoformat()
    hit = _quick_cache.get(ck)
    if hit and (time.time() - hit[0]) < _QUICK_TTL:
        cached = hit[1]
    else:
        cached = None
    if cached is not None:
        out = [p for p in cached
               if (not sport or p.get("sport") == sport)
               and (p.get("prob") or 0) >= min_prob
               and (min_edge <= 0 or (isinstance(p.get("edge_pct"), (int, float))
                                      and p["edge_pct"] >= min_edge))]
        return {"date": ck, "count": len(out), "picks": out, "cached": True}

    _ensure_day(target)
    plays = _gather_plays(target)
    out = []
    for p in plays:
        if sport and p.get("sport") != sport:
            continue
        if (p.get("prob") or 0) < min_prob:
            continue
        p = dict(p)
        try:
            _enrich_odds(p)
        except Exception:
            pass
        if min_edge > 0 and (p.get("edge_pct") is None or p.get("edge_pct", 0) < min_edge):
            continue
        out.append({
            "sport": p.get("sport"), "match": p.get("match"), "pick": p.get("pick"),
            "prob": p.get("prob"), "confidence": p.get("confidence"),
            "market_odds": p.get("market_odds"), "fair_odds": p.get("fair_odds"),
            "edge_pct": p.get("edge_pct"), "event_time": p.get("event_time"),
            # tour level (tennis: ATP/WTA/CHALLENGER/ITF) so clients can filter
            # out low-tier events where lines are thin and edges are often noise.
            # The tennis play object stores this as `subcat`; falling back to it
            # is essential — without it `tier` is always null and the alert bot's
            # ITF/CHALLENGER exclusion silently never fires.
            "tier": p.get("tier") or p.get("subcat"), "tournament": p.get("tournament"),
            # machine-readable start so alerts can refuse to fire on a match that
            # has already begun (the event_time string above is display-only).
            "start_ts": p.get("start_ts") or p.get("commence_time") or p.get("start"),
        })
    # cache the unfiltered board so later calls (any filter) are instant
    if not sport and min_prob <= 0 and min_edge <= 0:
        _quick_cache[ck] = (time.time(), out)
        for k in list(_quick_cache.keys()):
            if k != ck:
                _quick_cache.pop(k, None)
    return {"date": target.isoformat(), "count": len(out), "picks": out}


# ---- /api/slate : counts per sport only, NO odds enrichment (instant) --------
@app.get("/api/slate")
def slate_counts(date: str | None = None):
    target = dt.date.fromisoformat(date) if date else dt.date.today()
    _ensure_day(target)
    plays = _gather_plays(target)
    from collections import Counter
    counts = Counter(str(p.get("sport", "")).lower() for p in plays
                     if p.get("sport") and p.get("kind") != "draw")
    return {"date": target.isoformat(), "total": sum(counts.values()),
            "counts": dict(counts)}



# ═══════════════════════════════════════════════════════════════════════════════
# CAPPER PICK TRACKER — Stage 1 (store only; grading in Stage 3)
# Uses the CapperPick model you added to models.py + your existing SessionLocal.
# ═══════════════════════════════════════════════════════════════════════════════


# --- capper endpoints (see capper_routes.py). Registered last so every helper
# the routes reach back for (model_lookup, _catchup_grade_cappers) exists.
# Wrapped so a missing file can't crash the boot. ---
try:
    from capper_routes import router as _capper_router
    app.include_router(_capper_router)
except Exception as _e:
    print(f"[startup] capper router not loaded: {_e}")


# --- Tennis analysis page endpoint (profiles + CPI + weather + model lines) ---
# Registered at import time so GET /api/tennis/analysis/{id} is live before serving.
# Guarded so a missing/invalid module never takes down the rest of the app.
try:
    import tennis_analysis as _tennis_analysis
    _tennis_analysis.register(app)
    print("[tennis] analysis endpoint registered")
except Exception as _e:
    print(f"[tennis] analysis endpoint not registered: {_e}")


# --- Tennis player-profile builder (free Sackmann data) + weekly auto-refresh ---
def _run_profiles_build():
    try:
        import build_tennis_profiles as _bp
        _bp.build(years_recent=int(os.environ.get("PROFILE_YEARS", "4")),
                  out_path="/data/tennis_profiles.json")
        try:   # drop the analysis cache so the fresh file is picked up immediately
            import tennis_analysis as _ta
            _ta._PROFILES_CACHE["data"] = None
            _ta._PROFILES_CACHE["mtime"] = 0.0
        except Exception:
            pass
        print("[profiles] rebuild complete -> /data/tennis_profiles.json")
    except Exception as e:
        print(f"[profiles] build failed: {e}")


@app.get("/api/tennis/profiles/build")
def tennis_profiles_build(confirm: str = ""):
    """Rebuild tennis_profiles.json from Sackmann (ATP+WTA). Append ?confirm=yes."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to rebuild tennis_profiles.json from Sackmann",
                             "poll": "/api/tennis/profiles/status"})
    import threading as _th
    _th.Thread(target=_run_profiles_build, daemon=True).start()
    return JSONResponse({"status": "tennis profiles build started", "poll": "/api/tennis/profiles/status"})


@app.get("/api/tennis/profiles/status")
def tennis_profiles_status():
    import os as _os
    import json as _json
    import freshest
    for p in [x for x in (freshest.pick("tennis_profiles.json"),) if x]:
        if _os.path.exists(p):
            try:
                d = _json.load(open(p))
                tours = d.get("tours", {})
                return {"exists": True, "path": p, "generated": d.get("generated"),
                        "tours": {t: {"players": len(v.get("players", {})),
                                      "tournaments": len(v.get("tournaments", {})),
                                      "h2h": len(v.get("h2h", {}))}
                                  for t, v in tours.items()}}
            except Exception as e:
                return {"exists": True, "path": p, "error": str(e)}
    return {"exists": False, "note": "run /api/tennis/profiles/build?confirm=yes"}


def _profiles_refresh_loop():
    """Rebuild profiles on boot if missing, then weekly. Off with PROFILES_AUTOREFRESH=0."""
    import time as _t
    if os.environ.get("PROFILES_AUTOREFRESH", "1") != "1":
        print("[profiles] auto-refresh disabled")
        return
    _t.sleep(150)   # let the app settle first
    while True:
        try:
            p = "/data/tennis_profiles.json"
            need = True
            if os.path.exists(p):
                need = (_t.time() - os.path.getmtime(p)) > 7 * 86400
            if need:
                _run_profiles_build()
        except Exception as e:
            print(f"[profiles] refresh loop error: {e}")
        _t.sleep(24 * 3600)


try:
    import threading as _th_prof
    _th_prof.Thread(target=_profiles_refresh_loop, daemon=True).start()
    print("[profiles] weekly auto-refresh thread started")
except Exception as _e:
    print(f"[profiles] auto-refresh not started: {_e}")


# --- MLB Statcast profiles (Baseball Savant) — the Venom engine + daily refresh ---
def _statcast_path():
    import freshest
    for p in [x for x in (freshest.pick("mlb_statcast.json"),) if x]:
        if os.path.exists(p):
            return p
    return "/data/mlb_statcast.json"


def _run_statcast_build():
    try:
        import build_mlb_statcast as _bs
        out = "/data/mlb_statcast.json"
        try:
            os.makedirs("/data", exist_ok=True)
        except Exception:
            out = "mlb_statcast.json"
        _bs.build(out_path=out)
        try:    # drop the venom cache so the fresh file is picked up immediately
            import venom as _v
            _v._CACHE["data"] = None
            _v._CACHE["mtime"] = 0.0
        except Exception:
            pass
        print(f"[statcast] rebuild complete -> {out}")
    except Exception as e:
        print(f"[statcast] build failed: {e}")


@app.get("/api/mlb/statcast/build")
def mlb_statcast_build(confirm: str = ""):
    """Rebuild mlb_statcast.json from Baseball Savant. Append ?confirm=yes."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to rebuild mlb_statcast.json from Baseball Savant",
                             "poll": "/api/mlb/statcast/status"})
    import threading as _th
    _th.Thread(target=_run_statcast_build, daemon=True).start()
    return JSONResponse({"status": "statcast build started", "poll": "/api/mlb/statcast/status"})


@app.get("/api/mlb/statcast/status")
def mlb_statcast_status():
    import json as _json
    import freshest
    for p in [x for x in (freshest.pick("mlb_statcast.json"),) if x]:
        if os.path.exists(p):
            try:
                d = _json.load(open(p))
                return {"exists": True, "path": p, "generated": d.get("generated"),
                        "year": d.get("year"),
                        "batters": len(d.get("batters", {})),
                        "pitchers": len(d.get("pitchers", {}))}
            except Exception as e:
                return {"exists": True, "path": p, "error": str(e)}
    return {"exists": False, "note": "run /api/mlb/statcast/build?confirm=yes"}


def _statcast_refresh_loop():
    """Rebuild on boot if missing/stale, then daily (Statcast updates daily in-season).
    Off with STATCAST_AUTOREFRESH=0."""
    import time as _t
    if os.environ.get("STATCAST_AUTOREFRESH", "1") != "1":
        print("[statcast] auto-refresh disabled")
        return
    _t.sleep(180)
    while True:
        try:
            p = "/data/mlb_statcast.json"
            need = True
            if os.path.exists(p):
                need = (_t.time() - os.path.getmtime(p)) > 20 * 3600   # ~daily
            if need:
                _run_statcast_build()
        except Exception as e:
            print(f"[statcast] refresh loop error: {e}")
        _t.sleep(12 * 3600)


try:
    import threading as _th_sc
    _th_sc.Thread(target=_statcast_refresh_loop, daemon=True).start()
    print("[statcast] daily auto-refresh thread started")
except Exception as _e:
    print(f"[statcast] auto-refresh not started: {_e}")


# --- Venom scoring endpoint (/api/mlb/venom/{game_id}) ---
try:
    import venom as _venom
    _venom.register(app)
except Exception as _e:
    print(f"[venom] endpoint not registered: {_e}")


# --- NFL Player Edge: nflverse advanced stats profiles + scoring endpoint ---
def _run_nfl_build():
    try:
        import build_nfl_profiles as _bn
        out = "/data/nfl_profiles.json"
        try:
            os.makedirs("/data", exist_ok=True)
        except Exception:
            out = "nfl_profiles.json"
        _bn.build(out_path=out)
        try:
            import nfl_edge as _ne
            _ne._CACHE["data"] = None
            _ne._CACHE["mtime"] = 0.0
        except Exception:
            pass
        print(f"[nfl] rebuild complete -> {out}")
    except Exception as e:
        print(f"[nfl] build failed: {e}")


@app.get("/api/nfl/profiles/build")
def nfl_profiles_build(confirm: str = ""):
    """Rebuild nfl_profiles.json from nflverse. Append ?confirm=yes."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to rebuild nfl_profiles.json from nflverse",
                             "poll": "/api/nfl/profiles/status"})
    import threading as _th
    _th.Thread(target=_run_nfl_build, daemon=True).start()
    return JSONResponse({"status": "nfl profiles build started", "poll": "/api/nfl/profiles/status"})


@app.get("/api/nfl/profiles/status")
def nfl_profiles_status():
    import json as _json
    import freshest
    for p in [x for x in (freshest.pick("nfl_profiles.json"),) if x]:
        if os.path.exists(p):
            try:
                d = _json.load(open(p))
                return {"exists": True, "path": p, "generated": d.get("generated"),
                        "season": d.get("season"),
                        "players": len(d.get("players", {})),
                        "defenses": len(d.get("defense", {}))}
            except Exception as e:
                return {"exists": True, "path": p, "error": str(e)}
    return {"exists": False, "note": "run /api/nfl/profiles/build?confirm=yes (or commit nfl_profiles.json)"}


def _nfl_refresh_loop():
    """Weekly rebuild if the server can reach nflverse. Off with NFL_AUTOREFRESH=0.
    If github is blocked here, the committed nfl_profiles.json still serves."""
    import time as _t
    if os.environ.get("NFL_AUTOREFRESH", "1") != "1":
        return
    _t.sleep(240)
    while True:
        try:
            p = "/data/nfl_profiles.json"
            need = not os.path.exists(p) or (_t.time() - os.path.getmtime(p)) > 3 * 86400
            if need:
                _run_nfl_build()
        except Exception as e:
            print(f"[nfl] refresh loop error: {e}")
        _t.sleep(2 * 86400)


try:
    import threading as _th_nfl
    _th_nfl.Thread(target=_nfl_refresh_loop, daemon=True).start()
    import nfl_edge as _nfl_edge
    _nfl_edge.register(app)
    print("[nfl] Player Edge endpoint registered")
except Exception as _e:
    print(f"[nfl] edge not registered: {_e}")


# --- NHL Player Edge: NHL API + MoneyPuck xG profiles + scoring endpoint ---
def _run_nhl_build():
    try:
        import build_nhl_profiles as _bh
        out = "/data/nhl_profiles.json"
        try:
            os.makedirs("/data", exist_ok=True)
        except Exception:
            out = "nhl_profiles.json"
        _bh.build(out_path=out)
        try:
            import nhl_edge as _nh
            _nh._CACHE["data"] = None
            _nh._CACHE["mtime"] = 0.0
        except Exception:
            pass
        print(f"[nhl] rebuild complete -> {out}")
    except Exception as e:
        print(f"[nhl] build failed: {e}")


@app.get("/api/nhl/profiles/build")
def nhl_profiles_build(confirm: str = ""):
    """Rebuild nhl_profiles.json from the NHL API + MoneyPuck. Append ?confirm=yes."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to rebuild nhl_profiles.json",
                             "poll": "/api/nhl/profiles/status"})
    import threading as _th
    _th.Thread(target=_run_nhl_build, daemon=True).start()
    return JSONResponse({"status": "nhl profiles build started", "poll": "/api/nhl/profiles/status"})


@app.get("/api/nhl/profiles/status")
def nhl_profiles_status():
    import json as _json
    import freshest
    for p in [x for x in (freshest.pick("nhl_profiles.json"),) if x]:
        if os.path.exists(p):
            try:
                d = _json.load(open(p))
                return {"exists": True, "path": p, "generated": d.get("generated"),
                        "season": d.get("season"),
                        "skaters": len(d.get("players", {})),
                        "goalies": len(d.get("goalies", {})),
                        "defenses": len(d.get("defense", {}))}
            except Exception as e:
                return {"exists": True, "path": p, "error": str(e)}
    return {"exists": False, "note": "run /api/nhl/profiles/build?confirm=yes"}


def _nhl_refresh_loop():
    import time as _t
    if os.environ.get("NHL_AUTOREFRESH", "1") != "1":
        return
    _t.sleep(300)
    while True:
        try:
            p = "/data/nhl_profiles.json"
            need = not os.path.exists(p) or (_t.time() - os.path.getmtime(p)) > 20 * 3600
            if need:
                _run_nhl_build()
        except Exception as e:
            print(f"[nhl] refresh loop error: {e}")
        _t.sleep(12 * 3600)


try:
    import threading as _th_nhl
    _th_nhl.Thread(target=_nhl_refresh_loop, daemon=True).start()
    try:
        import nhl_headshots as _nhl_hs
        _th_nhl.Thread(target=_nhl_hs._load, daemon=True).start()   # current NHL photos, built in the background
    except Exception as _e:
        print(f"[nhl-hs] not started: {_e}")
    import nhl_edge as _nhl_edge
    _nhl_edge.register(app)
    print("[nhl] Player Edge endpoint registered")
except Exception as _e:
    print(f"[nhl] edge not registered: {_e}")


# --- NBA/WNBA Player Edge: live ESPN averages + hoops_advanced snapshot ---
try:
    import nba_edge as _nba_edge
    _nba_edge.register(app)
    print("[nba] Player Edge endpoint registered")
except Exception as _e:
    print(f"[nba] edge not registered: {_e}")


@app.get("/api/tennis/schedule-diag")
def tennis_schedule_diag():
    """Pinpoints why the tennis board is empty: is the flag on, are the tennis
    tournaments discovered, does the Odds API return events, and does the provider
    turn them into a schedule for today/tomorrow."""
    import datetime as _dt
    out = {"provider_name": PROVIDER_NAME, "provider_type": type(provider).__name__,
           "ODDS_TENNIS_env": os.environ.get("ODDS_TENNIS")}
    try:
        import odds_api
        out["tennis_odds_on"] = odds_api._tennis_odds_on()
        out["ODDS_API_KEY_present"] = bool(odds_api.API_KEY)
        try:
            out["active_tennis_keys"] = odds_api._active_tennis_keys()
        except Exception as e:
            out["active_tennis_keys_error"] = str(e)
        # UNFILTERED list of every tennis tournament the Odds API offers right now,
        # plus which ones the ODDS_SKIP_TENNIS filter is currently dropping. This is
        # how you tell "Odds API doesn't carry this tournament" from "we filtered it".
        try:
            allk = odds_api.all_tennis_keys()
            out["all_tennis_keys"] = allk
            if isinstance(allk, list):
                out["skipped_tennis_keys"] = [k for k in allk if odds_api._is_minor_tennis(k)]
                out["ODDS_SKIP_TENNIS"] = os.environ.get("ODDS_SKIP_TENNIS", "challenger,itf,futures,qual")
        except Exception as e:
            out["all_tennis_keys_error"] = str(e)
        try:
            evs = odds_api.get_tennis_events()
            out["events_count"] = len(evs)
            out["events_sample"] = [{"title": e.get("title"), "a": e.get("home"),
                                     "b": e.get("away"), "commence": e.get("commence"),
                                     "ml": [e.get("ml_home"), e.get("ml_away")]} for e in evs[:5]]
        except Exception as e:
            out["events_error"] = repr(e)
    except Exception as e:
        out["odds_api_error"] = repr(e)
    # what the provider actually yields for today + next 2 days
    try:
        today = _dt.date.today()
        for off in range(0, 3):
            d = today + _dt.timedelta(days=off)
            try:
                sched = provider.get_schedule(_dt.datetime(d.year, d.month, d.day, 12, 0))
                out[f"schedule_{d.isoformat()}"] = {
                    "count": len(sched),
                    "sample": [f"{m.player_a} vs {m.player_b} [{m.tier} {m.tournament}]" for m in sched[:4]]}
            except Exception as e:
                out[f"schedule_{d.isoformat()}_error"] = repr(e)
    except Exception as e:
        out["schedule_error"] = repr(e)
    out["provider_last_error"] = getattr(provider, "last_error", None)
    # what's ACTUALLY in the DB per day (this is what the board renders)
    try:
        from models import Match
        out["db"] = {}
        with SessionLocal() as db:
            total = db.query(Match.id).count()
            out["db_total_matches"] = total
            for off in range(0, 3):
                d = today + _dt.timedelta(days=off)
                s = _dt.datetime.combine(d, _dt.time.min); e2 = _dt.datetime.combine(d, _dt.time.max)
                rows = db.query(Match).filter(Match.scheduled >= s, Match.scheduled <= e2).all()
                out["db"][d.isoformat()] = {
                    "count": len(rows),
                    "sample": [{"pid": m.provider_match_id, "sched": str(m.scheduled),
                                "tourn": m.tournament, "team_filtered": _is_tennis_team_event(m)}
                               for m in rows[:4]],
                }
    except Exception as e:
        out["db_error"] = repr(e)
    # BUILD PROBE: replay build_day's per-match steps on the first scheduled match
    # and report exactly which step raises (build_day swallows + rolls back each).
    try:
        sched = provider.get_schedule(_dt.datetime(today.year, today.month, today.day))
        if not sched:
            sched = provider.get_schedule(_dt.datetime.now() + _dt.timedelta(days=1))
        if sched:
            info = sched[0]
            pr = {"pid": info.provider_match_id, "players": [info.player_a, info.player_b],
                  "scheduled": str(info.scheduled)}
            try:
                pa, conf = engine.predict_feed(info.player_a, info.player_b)
                pr["predict"] = [round(pa, 3), conf]
            except Exception as e:
                pr["predict_err"] = repr(e)
            try:
                sc = provider.get_live_score(info.provider_match_id)
                pr["livescore"] = "ok:" + sc.status
            except Exception as e:
                pr["livescore_err"] = repr(e)
            try:
                from models import Match as _M, LiveState as _LS, Prediction as _P
                with SessionLocal() as db:
                    m = _M(provider_match_id="PROBE:" + str(info.provider_match_id),
                           tier=info.tier, tournament=info.tournament, surface=info.surface,
                           player_a=info.player_a, player_b=info.player_b,
                           scheduled=info.scheduled, best_of=info.best_of, status=info.status,
                           prominence=2900.0)
                    db.add(m); db.flush()
                    db.add(_P(match_id=m.id, prob_a=0.5, confident=True, confidence="low"))
                    db.add(_LS(match_id=m.id, sets_a="", sets_b="", game_a="0", game_b="0",
                               server="a", status=info.status, winner=None))
                    db.flush()
                    db.rollback()   # never persist the probe row
                pr["db_insert"] = "ok (rolled back)"
            except Exception as e:
                pr["db_insert_err"] = repr(e)
            out["build_probe"] = pr
        else:
            out["build_probe"] = "no scheduled match to probe"
    except Exception as e:
        out["build_probe_fatal"] = repr(e)
    return out


@app.get("/api/tennis/resync")
def tennis_resync(confirm: str = ""):
    """One-shot: drop upcoming/active tennis rows so they rebuild with corrected
    (Central) dates, then let the lookahead refill. Append ?confirm=yes.
    Only touches not-finished matches from today-1 forward, so settled history is safe."""
    if confirm != "yes":
        return JSONResponse({"note": "append ?confirm=yes to clear & rebuild upcoming tennis matches"})
    from models import Match, Prediction, LiveState
    try:
        from models import MatchAnalysis
    except Exception:
        MatchAnalysis = None
    child_models = [m for m in (Prediction, LiveState, MatchAnalysis) if m is not None]
    cutoff = dt.datetime.combine(dt.date.today() - dt.timedelta(days=1), dt.time.min)
    deleted = 0
    orphans = 0
    with SessionLocal() as db:
        rows = db.query(Match).filter(Match.scheduled >= cutoff,
                                      Match.status != "finished").all()
        ids = [m.id for m in rows]
        for mid in ids:
            for Model in child_models:
                db.query(Model).filter_by(match_id=mid).delete()
        for m in rows:
            db.delete(m)
        deleted = len(ids)
        db.commit()
        # Sweep ORPHANED child rows (e.g. live_state left behind by an earlier
        # partial delete) — these collide on the UNIQUE live_state.match_id
        # constraint when build_day reuses an id and silently void every insert.
        valid = {r[0] for r in db.query(Match.id).all()}
        for Model in child_models:
            try:
                q = db.query(Model)
                orph = q.all() if not valid else q.filter(~Model.match_id.in_(valid)).all()
                for o in orph:
                    db.delete(o)
                orphans += len(orph)
            except Exception as e:
                print(f"[resync] orphan sweep {getattr(Model,'__name__','?')}: {e}")
        db.commit()
    # clear build throttles so the lookahead rebuilds immediately
    try:
        _built_dates.clear()
    except Exception:
        pass
    try:
        _build_attempts.clear()
    except Exception:
        pass
    # Rebuild in the BACKGROUND — build_day fetches weather per match, which is far
    # too slow (dozens of matches x days) to do inside the request without timing
    # out. Return right away; the board fills over the next minute or two.
    def _rebuild_bg():
        try:
            for off in range(0, int(os.environ.get("TENNIS_LOOKAHEAD_DAYS", "3")) + 1):
                d = dt.date.today() + dt.timedelta(days=off)
                try:
                    _ensure_day(d)
                except Exception as e:
                    print(f"[resync] {d}: {e}")
        except Exception as e:
            print(f"[resync] rebuild error: {e}")
    import threading as _th
    _th.Thread(target=_rebuild_bg, daemon=True).start()
    return JSONResponse({"deleted": deleted, "orphans_swept": orphans, "rebuilding": True,
                         "note": "rebuild running in background; check /api/tennis/schedule-diag "
                                 "or the board in ~1-2 minutes"})


@app.get("/api/tennis/profiles/probe")
def tennis_profiles_probe():
    """Fetch one Sackmann CSV from Railway to confirm the builder can reach the
    data and which branch serves it. Pinpoints a 0-player build fast."""
    import urllib.request as _ur
    import urllib.error as _ue
    import csv as _csv
    import io as _io
    srcs = {
        "jsdelivr_master": "https://cdn.jsdelivr.net/gh/JeffSackmann/tennis_atp@master/atp_matches_2024.csv",
        "jsdelivr_main": "https://cdn.jsdelivr.net/gh/JeffSackmann/tennis_atp@main/atp_matches_2024.csv",
        "raw_master": "https://raw.githubusercontent.com/JeffSackmann/tennis_atp/master/atp_matches_2024.csv",
    }
    out = {}
    for name, url in srcs.items():
        try:
            req = _ur.Request(url, headers={"User-Agent": "LineLogic/1.0"})
            with _ur.urlopen(req, timeout=30) as r:
                txt = r.read().decode("utf-8", "replace")
            rows = list(_csv.DictReader(_io.StringIO(txt)))
            out[name] = {"ok": True, "rows": len(rows),
                         "winner_sample": rows[0].get("winner_name") if rows else None}
        except _ue.HTTPError as e:
            out[name] = {"ok": False, "http": e.code}
        except Exception as e:
            out[name] = {"ok": False, "err": repr(e)}
    return out


# ---- freshness watchdog (freshness.py) --------------------------------------
# Every model input, its refresh limit while in season, and what happens when
# it goes stale: plays held for that sport, a rebuild attempt for inputs this
# server builds, a line in /api/ops/health, a banner for admins. Built after
# college basketball ran on June ratings until Dec 21 and the tennis Elo sat
# frozen at Roland Garros until Dec 27 without anything saying so.
def _heal_elo(sport):
    def run():
        if _ELO_BUILD["running"]:
            raise RuntimeError("another ratings build is running")
        _ELO_BUILD["running"] = True
        _run_elo_build(sport, None, None, 2)
        rep = _ELO_BUILD.get("report") or {}
        if rep.get("fatal"):
            raise RuntimeError(rep["fatal"])
        try:
            _plays_cache.clear()
            import espn_provider as _epc
            _epc._cache.clear()
        except Exception:
            pass
        return f"{rep.get('games')} games"
    return run


def _heal_nhl_stats():
    import nhl_provider, refresh_nhl_stats
    teams = refresh_nhl_stats.build(refresh_nhl_stats.fetch(refresh_nhl_stats.STANDINGS_URL))
    if len(teams) < 30:
        raise RuntimeError(f"only {len(teams)} teams from the NHL API")
    doc = {"_comment": "freshness heal " + dt.datetime.utcnow().isoformat() + "Z",
           "updated": dt.datetime.utcnow().isoformat() + "Z", "teams": teams}
    with open(nhl_provider.LIVE_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    return f"{nhl_provider.reload()} teams"


def _heal_nfl_qb():
    import injuries as _injm
    n, yr = _injm.build_qb("nfl")
    _injm.reload("nfl")
    if not n:
        raise RuntimeError("no quarterbacks built")
    return f"{n} QBs ({yr})"


def _heal_nhl_profiles():
    import build_nhl_profiles as _bh
    out = "/data/nhl_profiles.json" if os.path.isdir("/data") else "nhl_profiles.json"
    _bh.build(out_path=out)                     # raises on failure, unlike _run_nhl_build
    try:
        import nhl_edge as _nh
        _nh._CACHE["data"] = None
        _nh._CACHE["mtime"] = 0.0
    except Exception:
        pass
    return out


def _heal_ufc():
    import ufc_model
    r = ufc_model.refresh(force=True)
    if not r.get("ok") or r.get("source") != "upstream":
        raise RuntimeError(r.get("error") or str(r))
    return r


try:
    import freshness as _fresh
    _fresh.register_healer("nba_ratings", _heal_elo("nba"))
    _fresh.register_healer("nfl_ratings", _heal_elo("nfl"))
    _fresh.register_healer("wnba_ratings", _heal_elo("wnba"))
    _fresh.register_healer("nhl_stats", _heal_nhl_stats)
    _fresh.register_healer("nfl_qb", _heal_nfl_qb)
    _fresh.register_healer("nhl_profiles", _heal_nhl_profiles)
    _fresh.register_healer("ufc_fighters", _heal_ufc)
    _fresh.register_healer("mlb_statcast", lambda: _run_statcast_build())
    if os.environ.get("RUN_BACKGROUND", "1") == "1":
        import threading as _th_fr
        _th_fr.Thread(target=_fresh.loop, daemon=True).start()
        print("[freshness] watchdog started")
except Exception as _fr_err:
    print(f"[freshness] watchdog not started: {_fr_err}")


@app.get("/api/ops/freshness")
def ops_freshness():
    """Every model input: when it last refreshed, its limit while in season,
    whether it is stale, what that holds, and the last rebuild attempt."""
    import freshness
    rows = freshness.status()
    return JSONResponse({"checked": dt.datetime.utcnow().isoformat() + "Z",
                         "stale": [r["name"] for r in rows if r["stale"]],
                         "holding_plays": freshness.blocked(), "inputs": rows},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/ops/freshness/heal")
def ops_freshness_heal(request: Request, authorization: str | None = Header(None)):
    """Admin: start a rebuild of every stale input the server can rebuild now."""
    import paywall, freshness
    if not paywall._admin(request, authorization):
        return JSONResponse({"error": "admin only"}, status_code=403)
    return {"started": freshness.heal()}


# ---- rolling database backups (db_backup.py) --------------------------------
try:
    if os.environ.get("RUN_BACKGROUND", "1") == "1" and os.environ.get("DB_BACKUP", "1") == "1":
        import db_backup as _dbb
        import threading as _th_dbb
        _th_dbb.Thread(target=_dbb.loop, daemon=True).start()
        print("[db-backup] rolling backups every 6h -> " + _dbb.DIR)
except Exception as _dbb_err:
    print(f"[db-backup] not started: {_dbb_err}")


# ---- getting rows back from a rescued database (db_salvage.py) --------------
try:
    import db_salvage as _dbs
    _dbs.boot()
except Exception as _dbs_err:
    print(f"[salvage] not started: {_dbs_err}")
