"""
restored.py — the published grade and closing number of plays re-entered after
the Dec 27, 2026 database loss (db_restore.py).

A restored play is graded by the normal code whenever the tables it grades
from have its game. Only when they don't (most closing lines, some results
weren't recoverable) does this answer, with exactly what the site published
for that play before the loss. A play only matches if sport, game, market and
posted time all agree, so a new play on the same game never inherits it.
"""
from __future__ import annotations

import datetime as dt
import json
import os

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "restore", "posted_plays_20261227.json")
_CACHE: dict | None = None


def reset():
    global _CACHE
    _CACHE = None


def _load() -> dict:
    global _CACHE
    if _CACHE is None:
        out = {}
        try:
            for x in json.load(open(_PATH))["plays"]:
                out[(x["sport"], str(x["ref"]), x["kind"])] = x
        except Exception:
            pass
        _CACHE = out
    return _CACHE


def _match(pp):
    x = _load().get((pp.sport, str(pp.ref), pp.kind))
    if not x or not pp.posted_at:
        return None
    try:
        t = dt.datetime.fromisoformat(str(x["posted_at"]).replace("Z", ""))
    except Exception:
        return None
    if abs((pp.posted_at - t).total_seconds()) > 2:
        return None
    return x


def result(pp):
    x = _match(pp)
    r = x.get("result") if x else None
    return r if r in ("win", "loss", "push") else None


def clv(pp):
    """(close_str, beat) as published, or (None, None)."""
    x = _match(pp)
    if not x or not x.get("close"):
        return None, None
    return x["close"], x.get("beat_close")
