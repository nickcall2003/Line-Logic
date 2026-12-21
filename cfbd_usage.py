"""
cfbd_usage.py: one log for every call this server makes to CollegeFootballData
and CollegeBasketballData. Both sites share ONE monthly call quota per key
(Patreon Tier 1 = 5,000 calls/month), so every module goes through get() here:
it counts calls per day, keeps the last status and any quota headers the API
sends back, and exposes status() for /api/cfbd/usage and ops health.

The GitHub Actions jobs that also use the key (ratings and roster refreshes)
run off this server and are budgeted in their workflows instead.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time

PATH = "/data/cfbd_usage.json" if os.path.isdir("/data") else "cfbd_usage.json"
MONTHLY_LIMIT = int(os.environ.get("CFBD_MONTHLY_LIMIT", "5000"))
_lock = threading.Lock()
_state = None
_probe = {"t": 0.0, "r": None}


def _load():
    global _state
    if _state is None:
        try:
            with open(PATH) as f:
                _state = json.load(f)
        except Exception:
            _state = {}
        _state.setdefault("days", {})
    return _state


def _save():
    try:
        tmp = PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_state, f)
        os.replace(tmp, PATH)
    except Exception:
        pass


def _quota_headers(resp):
    out = {}
    try:
        for k, v in resp.headers.items():
            lk = k.lower()
            if "limit" in lk or "remaining" in lk or "quota" in lk or "patreon" in lk or "tier" in lk:
                out[k] = v
    except Exception:
        pass
    return out


def note(resp, path="", source=""):
    """Record one API response (or an exception string)."""
    with _lock:
        s = _load()
        day = dt.date.today().isoformat()
        d = s["days"].setdefault(day, {"calls": 0, "ok": 0, "429": 0, "err": 0, "by": {}})
        d["calls"] += 1
        d["by"][source or "?"] = d["by"].get(source or "?", 0) + 1
        code = getattr(resp, "status_code", None)
        if code == 200:
            d["ok"] += 1
        elif code == 429:
            d["429"] += 1
            s["last_429"] = dt.datetime.utcnow().isoformat() + "Z"
        else:
            d["err"] += 1
        s["last"] = {"at": dt.datetime.utcnow().isoformat() + "Z", "path": path, "source": source,
                     "status": code if code is not None else str(resp)[:120]}
        h = _quota_headers(resp) if code is not None else {}
        if h:
            s["headers"] = h
        # keep 62 days
        for k in sorted(s["days"])[:-62]:
            s["days"].pop(k, None)
        _save()


def get(url, params=None, key="", source="", timeout=30.0):
    """httpx.get with the Bearer key, logged. Raises like httpx would."""
    import httpx
    path = url.split(".com", 1)[-1]
    try:
        r = httpx.get(url, params=params or {}, timeout=timeout, follow_redirects=True,
                      headers={"Authorization": "Bearer " + (key or ""), "Accept": "application/json"})
    except Exception as e:
        note(f"{type(e).__name__}: {e}", path, source)
        raise
    note(r, path, source)
    return r


def status():
    s = _load()
    today = dt.date.today()
    month = today.strftime("%Y-%m")
    days = s.get("days", {})
    mtd = sum(v.get("calls", 0) for k, v in days.items() if k.startswith(month))
    last7 = [(k, v.get("calls", 0)) for k, v in sorted(days.items())[-7:]]
    by = {}
    for k, v in days.items():
        if k.startswith(month):
            for src, n in (v.get("by") or {}).items():
                by[src] = by.get(src, 0) + n
    return {"month": month, "calls_this_month": mtd, "monthly_limit": MONTHLY_LIMIT,
            "by_source_this_month": by, "last_7_days": last7,
            "last": s.get("last"), "last_429": s.get("last_429"),
            "quota_headers": s.get("headers") or {}, "probe": _probe.get("r")}


def probe(min_gap_s=900):
    """One cheap CBBD call (conference list) to confirm the key and quota work.
    At most one every 15 minutes, so the public endpoint can't drain the quota."""
    if time.time() - _probe["t"] < min_gap_s and _probe["r"] is not None:
        return _probe["r"]
    _probe["t"] = time.time()
    key = (os.environ.get("CBBD_API_KEY") or os.environ.get("CBB_API_KEY")
           or os.environ.get("CFBD_KEY") or os.environ.get("CFBD_API_KEY") or "").strip()
    if not key:
        _probe["r"] = {"ok": False, "error": "no key set on the server"}
        return _probe["r"]
    try:
        r = get("https://api.collegebasketballdata.com/conferences", key=key, source="probe", timeout=20)
        _probe["r"] = {"ok": r.status_code == 200, "status": r.status_code,
                       "at": dt.datetime.utcnow().isoformat() + "Z", "quota_headers": _quota_headers(r)}
    except Exception as e:
        _probe["r"] = {"ok": False, "error": str(e)[:160], "at": dt.datetime.utcnow().isoformat() + "Z"}
    return _probe["r"]
