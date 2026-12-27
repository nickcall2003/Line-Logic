"""
db_backup.py — rolling copies of the SQLite database on the volume.

On Dec 27, 2026 the live database file was overwritten (a ratings export
pointed at it) and nothing in the app kept a copy: getting the records back
depended on Railway's volume backups. This keeps its own:

  * every 6 hours, a consistent copy made with SQLite's online backup API
    (safe while the site is writing) to /data/backups/linelogic-YYYYMMDD-HH.db
  * the last 8 of those (two days) plus one a day for the last 14 days
  * never from a file that isn't a valid SQLite database, so a damaged file
    can't push the good copies out of the rotation
  * skipped when the volume doesn't have room for two more copies

Restoring is a Railway-side step: stop the service, copy the chosen backup over
/data/linelogic.db, start it again.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import sqlite3
import time

DIR = os.environ.get("DB_BACKUP_DIR", "/data/backups")
EVERY_S = 6 * 3600
KEEP_RECENT = 8
KEEP_DAILY = 14
_STATE = {"last": None, "error": None, "path": None, "bytes": None}


def _db_path():
    try:
        from db import DATABASE_URL
    except Exception:
        return None
    return DATABASE_URL.replace("sqlite:///", "") if DATABASE_URL.startswith("sqlite") else None


def _is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except Exception:
        return False


def backup_now():
    src = _db_path()
    if not src or not os.path.exists(src):
        raise RuntimeError("no SQLite database file to back up")
    if not _is_sqlite(src):
        raise RuntimeError(f"{src} is not a valid SQLite database: not backed up")
    os.makedirs(DIR, exist_ok=True)
    size = os.path.getsize(src)
    free = shutil.disk_usage(DIR).free
    if free < 2 * size + 50 * 1024 * 1024:
        raise RuntimeError(f"not enough room on the volume ({free // 2**20} MB free, database {size // 2**20} MB)")
    stamp = dt.datetime.utcnow().strftime("%Y%m%d-%H")
    dst = os.path.join(DIR, f"linelogic-{stamp}.db")
    tmp = dst + ".tmp"
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d, pages=2048, sleep=0.01)
    finally:
        d.close()
        s.close()
    if not _is_sqlite(tmp):
        os.remove(tmp)
        raise RuntimeError("backup copy is not a valid database")
    os.replace(tmp, dst)
    _prune()
    _STATE.update(last=time.time(), error=None, path=dst, bytes=os.path.getsize(dst))
    return dst


def _prune():
    files = sorted(f for f in os.listdir(DIR) if f.startswith("linelogic-") and f.endswith(".db"))
    keep = set(files[-KEEP_RECENT:])
    by_day = {}
    for f in files:
        by_day[f[10:18]] = f                     # last copy of each day
    keep |= set(sorted(by_day.values())[-KEEP_DAILY:])
    for f in files:
        if f not in keep:
            try:
                os.remove(os.path.join(DIR, f))
            except Exception:
                pass


def status():
    out = dict(_STATE)
    try:
        files = sorted(f for f in os.listdir(DIR) if f.endswith(".db"))
        out["copies"] = len(files)
        out["newest"] = files[-1] if files else None
        if files:
            out["newest_age_h"] = round((time.time() - os.path.getmtime(os.path.join(DIR, files[-1]))) / 3600, 1)
    except Exception:
        out["copies"] = 0
    return out


def loop():
    time.sleep(600)
    while True:
        try:
            st = status()
            if st.get("newest_age_h") is None or st["newest_age_h"] * 3600 >= EVERY_S - 60:
                p = backup_now()
                print(f"[db-backup] {p}")
        except Exception as e:
            _STATE["error"] = str(e)[:300]
            print(f"[db-backup] skipped: {e}")
        time.sleep(1800)
