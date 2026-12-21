"""
freshest.py: pick the newest copy of a data file.

Several data files exist twice on the server: the copy built into the deploy
(committed by a GitHub Actions job) and a copy in /data (written by the server
itself at some point). Loaders used to take /data whenever it existed, so an
old /data copy silently shadowed a fresh committed one; that kept the college
basketball model on last season's ratings until Dec 21, 2026. pick() compares
the files' own "generated"/"updated" stamps (falling back to file time) and
returns the newest. Stamps are cached by file mtime, so this is cheap to call.
"""
from __future__ import annotations

import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_cache = {}


def _stamp(path, keys):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return ""
    hit = _cache.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    st = ""
    try:
        with open(path) as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k in keys:
                if d.get(k):
                    st = str(d[k]).replace("Z", "+00:00")
                    break
    except Exception:
        pass
    if not st:
        import datetime as dt
        st = dt.datetime.fromtimestamp(mt, dt.timezone.utc).isoformat()
    _cache[path] = (mt, st)
    return st


def pick(name, keys=("generated", "updated", "built")):
    """Path of the newest existing copy of `name` (/data, the build, or cwd), or None."""
    cands = []
    for p in ("/data/" + name, os.path.join(_HERE, name), name):
        if p not in cands and os.path.exists(p):
            cands.append(p)
    if not cands:
        return None
    return max(cands, key=lambda p: _stamp(p, keys))
