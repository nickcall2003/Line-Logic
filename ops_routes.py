"""
ops_routes.py — one URL that tells you whether Line Logic is actually healthy.

main.py has always tried to import this; it just never existed, so the startup
log has been printing "ops router not loaded" every boot.

WHY THIS EXISTS
Running this solo from a phone, the failures that actually cost you are the
quiet ones: SGO silently in a 429 cooldown, the Odds API quota gone for the
month, a model file that didn't load so a sport is running on fallbacks. None
of those crash anything — the site keeps serving, just worse. This surfaces all
of it in a single request you can bookmark.

    /api/ops/health          everything, with an overall status
    /api/ops/health?quiet=1  only the things that are NOT ok

Deliberately read-only and side-effect free: it inspects module state that's
already in memory and never triggers a fetch. Checking your health should not
itself burn an API credit.
"""
from __future__ import annotations

import datetime as dt
import os
import time

from fastapi import APIRouter

router = APIRouter()

_BOOT = time.time()


def _ok(name, detail="", **extra):
    return dict(check=name, status="ok", detail=detail, **extra)


def _warn(name, detail="", **extra):
    return dict(check=name, status="warn", detail=detail, **extra)


def _fail(name, detail="", **extra):
    return dict(check=name, status="fail", detail=detail, **extra)


def _check_odds_api():
    try:
        import odds_api
    except Exception as e:
        return _fail("odds_api", f"module import failed: {e}")
    if not odds_api.enabled():
        return _warn("odds_api", "no ODDS_API_KEY set — team-sport lines rely on SGO alone")
    q = getattr(odds_api, "_quota", {}) or {}
    rem, used = q.get("remaining"), q.get("used")
    if rem is None:
        return _ok("odds_api", "enabled; no quota reading yet this boot")
    try:
        rem_i = int(rem)
    except (TypeError, ValueError):
        return _ok("odds_api", f"enabled; remaining={rem}")
    if rem_i <= 0:
        return _fail("odds_api", "quota exhausted — team-sport odds will be blank",
                     remaining=rem_i, used=used)
    if rem_i < 500:
        return _warn("odds_api", "quota running low", remaining=rem_i, used=used)
    return _ok("odds_api", "healthy", remaining=rem_i, used=used)


def _check_sgo():
    try:
        import sgo_api
    except Exception as e:
        return _fail("sgo", f"module import failed: {e}")
    if not sgo_api.enabled():
        return _warn("sgo", "no SPORTSGAMEODDS_KEY set")
    cooling = sgo_api.cooling()
    if cooling:
        until = getattr(sgo_api, "_cooldown_until", 0)
        secs = max(0, int(until - time.time()))
        # not a failure: the Odds API fallback covers this, which is exactly
        # why the cooldown exists rather than hammering a rate-limited host
        return _warn("sgo", f"in 429 cooldown for another {secs}s — "
                            f"falling back to The Odds API", cooldown_s=secs)
    cached = len(getattr(sgo_api, "_events_cache", {}) or {})
    return _ok("sgo", "available", cached_leagues=cached)


def _check_model_files():
    """The failures that don't crash anything but quietly degrade every pick."""
    out = []
    # The tennis engine lives in main (main._MODEL_STATUS records what loaded at
    # boot). This used to look for an engine on the predictions module, found
    # none, and reported "ranking-only" while 23k surface-Elo ratings were live.
    try:
        import sys
        st = (getattr(sys.modules.get("main"), "_MODEL_STATUS", None)
              or getattr(sys.modules.get("__main__"), "_MODEL_STATUS", None) or {})
        n = int(st.get("ratings_loaded") or 0)
        if n:
            out.append(_ok("tennis_ratings", f"{n:,} surface-Elo player ratings loaded"))
        elif st:
            out.append(_warn("tennis_ratings",
                             "no precomputed ratings: tennis is running "
                             "ranking-only (rebuild + commit ratings.json)"))
        else:
            out.append(_ok("tennis_ratings", "tennis engine not started in this process"))
    except Exception as e:
        out.append(_warn("tennis_ratings", f"not inspectable: {e}"))
    # The database's own rolling copies (db_backup.py)
    try:
        import db_backup
        b = db_backup.status()
        age = b.get("newest_age_h")
        if b.get("copies") and age is not None and age <= 7:
            out.append(_ok("db_backup", f"{b['copies']} copies, newest {age}h old"))
        else:
            out.append(_warn("db_backup", f"no backup in the last 7 hours ({b.get('copies', 0)} copies)"
                             + (f": {b['error']}" if b.get("error") else "")))
    except Exception as e:
        out.append(_warn("db_backup", f"not inspectable: {e}"))
    # Every model input on its refresh schedule (freshness.py)
    try:
        import freshness
        rows = freshness.status()
        bad = [r for r in rows if r["stale"] or r.get("missing")]
        for r in bad:
            hs = r.get("last_heal") or {}
            out.append(_warn("stale_" + r["name"],
                             f"{r['what']}: {('missing' if r['age_h'] is None else str(round(r['age_h'])) + 'h old')}"
                             f" (limit {r['max_h']}h in season)"
                             + (" - plays held" if (r["effect"] == "blocks" and r["stale"]) else "")
                             + (f" - last rebuild failed: {hs.get('error')}" if hs.get("error") else "")))
        if not bad:
            live = sum(1 for r in rows if r["in_season"])
            out.append(_ok("freshness", f"all {live} in-season model inputs inside their refresh limits"))
    except Exception as e:
        out.append(_warn("freshness", f"not inspectable: {e}"))
    # Match history behind the Match Lab, form and head-to-heads
    try:
        import tennis_lab
        md = tennis_lab.meta()
        if not md.get("available"):
            out.append(_warn("tennis_history", "tennis_matches.json missing: Lab, form and H2H are empty"))
        else:
            import datetime as _dt
            thr = md.get("through") or ""
            age = (_dt.date.today() - _dt.date.fromisoformat(thr[:10])).days if thr else 999
            msg = f"{md.get('matches', 0):,} matches through {thr}"
            out.append(_ok("tennis_history", msg) if age <= 3 else _warn("tennis_history", msg + f" ({age} days old)"))
    except Exception as e:
        out.append(_warn("tennis_history", f"not inspectable: {e}"))
    try:
        import tt_lab
        lv, msg = tt_lab.health()
        out.append(_ok("table_tennis", msg) if lv == "ok" else _warn("table_tennis", msg))
    except Exception as e:
        out.append(_warn("table_tennis", f"not inspectable: {e}"))

    try:
        import cfbd_usage as CU
        st = CU.status()
        used, lim = st.get("calls_this_month", 0), st.get("monthly_limit", 5000)
        l429 = st.get("last_429")
        msg = f"{used} server calls this month (limit {lim} shared with the GitHub jobs)"
        if l429 and l429[:10] == __import__("datetime").date.today().isoformat():
            out.append(_warn("cfbd_quota", msg + f"; hit the limit today ({l429[11:16]} UTC)"))
        elif used > 0.8 * lim:
            out.append(_warn("cfbd_quota", msg))
        else:
            out.append(_ok("cfbd_quota", msg))
    except Exception:
        pass
    try:
        import ncaab_provider as NP
        d = NP._load() or {}
        teams = len(d.get("teams") or {})
        st = NP.status() if hasattr(NP, "status") else {}
        age = st.get("age_hours")
        if teams and age is not None and age > 120:
            out.append(_warn("ncaab_ratings", f"{teams} teams, but {age:.0f}h old: college plays are paused "
                                              "until the ratings refresh"))
        elif teams:
            out.append(_ok("ncaab_ratings", f"{teams} teams, {age:.0f}h old" if age is not None else f"{teams} teams"))
        else:
            out.append(_warn("ncaab_ratings",
                             "no adjusted-efficiency file — NCAAB falls back to Elo"))
    except Exception:
        out.append(_ok("ncaab_ratings", "provider not loaded (out of season)"))
    return out


def _check_db():
    try:
        from db import SessionLocal
        with SessionLocal() as db:
            db.execute(__import__("sqlalchemy").text("SELECT 1"))
        return _ok("database", "reachable")
    except Exception as e:
        return _fail("database", f"unreachable: {e}")


def _check_ai():
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        return _warn("ai_writeups", "no ANTHROPIC_API_KEY — write-ups disabled")
    return _ok("ai_writeups", "key present (credit balance isn't visible from here)")


def _check_discord():
    if not os.environ.get("DISCORD_WEBHOOK_URL") and not os.environ.get("DISCORD_BOT_TOKEN"):
        return _warn("discord", "no webhook/bot credentials on the web service "
                                "(fine if the bot runs as its own service)")
    return _ok("discord", "credentials present")


def _check_play_alerts():
    on = os.environ.get("PLAY_ALERTS", "1") == "1"
    hook = bool(os.environ.get("PLAY_ALERTS_WEBHOOK", "").strip() or os.environ.get("DISCORD_WEBHOOK_URL", "").strip())
    if not on:
        return _warn("play_alerts", "off (PLAY_ALERTS=0)")
    if not hook:
        return _warn("play_alerts", "on, but no PLAY_ALERTS_WEBHOOK / DISCORD_WEBHOOK_URL on the web service")
    return _ok("play_alerts", "on: new posted plays go to the Discord webhook")


@router.get("/api/ops/health")
def ops_health(quiet: int = 0):
    """Everything at once. `quiet=1` returns only what isn't ok — the version
    worth bookmarking, because a healthy system answers with an empty list."""
    checks = [_check_db(), _check_odds_api(), _check_sgo(), _check_ai(),
              _check_discord(), _check_play_alerts()]
    checks.extend(_check_model_files())

    order = {"fail": 0, "warn": 1, "ok": 2}
    checks.sort(key=lambda c: order.get(c["status"], 3))
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    overall = "fail" if fails else ("warn" if warns else "ok")

    up = int(time.time() - _BOOT)
    body = {
        "status": overall,
        "summary": (f"{len(fails)} failing, {len(warns)} degraded, "
                    f"{len(checks) - len(fails) - len(warns)} healthy"),
        "uptime_s": up,
        "uptime_human": f"{up // 3600}h {(up % 3600) // 60}m",
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    body["checks"] = (fails + warns) if quiet else checks
    return body
