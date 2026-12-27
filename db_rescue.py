"""
db_rescue.py — what the app does at boot when the SQLite file isn't a database.

On Dec 27, 2026 a ratings export wrote a small JSON file over
/data/linelogic.db. Every request then failed with "file is not a database",
including sign-in, so the whole site stopped loading.

At boot, before the engine is created:

  1. If DB_PATH exists and does not start with the SQLite header, the file and
     its -wal / -shm / -journal companions are MOVED (renamed, same volume,
     nothing copied or deleted) into /data/rescue-YYYYMMDD-HHMMSS/.
  2. The app then starts on a fresh, empty database at DB_PATH, so the site
     loads and new data is kept from that moment.
  3. A background thread writes a description of what was moved (sizes, the
     write-ahead log's frames and generations, which tables' pages it still
     holds) to the logs and to rescue.json in that folder. No row data is
     logged.

db_salvage.py reads the rescue folder to get rows back into the live database.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import struct
import threading

HEADER = b"SQLite format 3\x00"
WAL_MAGIC = (0x377F0682, 0x377F0683)
_STATE: dict = {"rescued": None}


def _is_sqlite_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == HEADER
    except Exception:
        return False


def needs_rescue(db_path: str) -> bool:
    """True when DB_PATH can't be opened as SQLite but there's something there
    (or a write-ahead log a fresh file would wrongly replay)."""
    if not os.path.exists(db_path):
        # A WAL with no database: SQLite would delete it on open. Keep it.
        return os.path.exists(db_path + "-wal") and os.path.getsize(db_path + "-wal") > 32
    size = os.path.getsize(db_path)
    if size == 0:
        return os.path.exists(db_path + "-wal") and os.path.getsize(db_path + "-wal") > 32
    return not _is_sqlite_file(db_path)


def rescue_on_boot(db_path: str) -> str | None:
    """Move a damaged database out of the way. Returns the rescue folder."""
    try:
        if not needs_rescue(db_path):
            return None
        import fcntl
        parent = os.path.dirname(db_path) or "."
        lock = open(os.path.join(parent, ".rescue.lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not needs_rescue(db_path):          # another process did it
                return None
            stamp = dt.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
            dest = os.path.join(parent, f"rescue-{stamp}")
            os.makedirs(dest, exist_ok=True)
            moved = []
            for suf in ("", "-wal", "-shm", "-journal"):
                p = db_path + suf
                if os.path.exists(p):
                    os.rename(p, os.path.join(dest, os.path.basename(p)))
                    moved.append(os.path.basename(p))
            print(f"[rescue] {db_path} was not a SQLite database: moved {moved} to {dest}; "
                  f"starting on a fresh database", flush=True)
            _STATE["rescued"] = dest
        finally:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass
        threading.Thread(target=_describe_safe, args=(dest, db_path), daemon=True,
                         name="db-rescue-describe").start()
        return dest
    except Exception as e:  # never stop the boot
        print(f"[rescue] failed: {type(e).__name__}: {e}", flush=True)
        return None


# ---------------------------------------------------------------- description

def _extents(path: str):
    """Data regions of a (possibly sparse) file: [(start, end), ...]."""
    out = []
    try:
        fd = os.open(path, os.O_RDONLY)
    except Exception:
        return out
    try:
        size = os.fstat(fd).st_size
        pos = 0
        while pos < size and len(out) < 10000:
            try:
                start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError:
                break
            end = os.lseek(fd, start, os.SEEK_HOLE)
            out.append((start, end))
            pos = end
    except Exception:
        pass
    finally:
        os.close(fd)
    return out


def wal_frames(wal_path: str):
    """Parse a WAL's header and every frame header (not the checksums: a WAL
    of a gigabyte can't be checksummed in Python at boot). Frames belong to a
    generation by their salts; the current generation's salts match the
    header. Returns (header dict, list of (offset, pgno, commit, salt1, salt2))."""
    frames = []
    with open(wal_path, "rb") as f:
        hdr = f.read(32)
        if len(hdr) < 32:
            return None, frames
        magic, ver, psz, ckseq, s1, s2, c1, c2 = struct.unpack(">8I", hdr)
        if magic not in WAL_MAGIC or psz < 512 or psz > 65536 or psz & (psz - 1):
            return {"magic": hex(magic), "valid": False}, frames
        size = os.fstat(f.fileno()).st_size
        fsz = 24 + psz
        off = 32
        while off + fsz <= size:
            f.seek(off)
            fh = f.read(24)
            pg, commit, fs1, fs2 = struct.unpack(">4I", fh[:16])
            if pg:
                frames.append((off, pg, commit, fs1, fs2))
            off += fsz
    return {"valid": True, "magic": hex(magic), "version": ver, "page_size": psz,
            "checkpoint_seq": ckseq, "salt1": s1, "salt2": s2,
            "bytes": os.path.getsize(wal_path)}, frames


def generations(hdr, frames):
    """Group frames by (salt1, salt2) and keep, per generation, the frames up
    to its last commit frame. Ordered newest first (the header's generation,
    then older ones by salt1, which goes up by one at every WAL reset)."""
    gens: dict = {}
    for fr in frames:
        gens.setdefault((fr[3], fr[4]), []).append(fr)
    out = []
    for key, frs in gens.items():
        # a generation's frames sit in file order; keep through the last commit
        last = max((i for i, fr in enumerate(frs) if fr[2]), default=-1)
        committed = frs[: last + 1]
        out.append({"salt1": key[0], "salt2": key[1], "frames": committed,
                    "uncommitted": len(frs) - len(committed),
                    "db_pages": committed[-1][2] if committed else 0,
                    "current": key == (hdr["salt1"], hdr["salt2"])})
    cur = (hdr["salt1"] if hdr else 0)
    out.sort(key=lambda g: (not g["current"], (cur - g["salt1"]) & 0xFFFFFFFF))
    return out


def latest_pages(wal_path: str):
    """{pgno: (offset of the newest committed copy, generation index)} across
    every generation, newest generation first. Also returns the header and
    the generation list."""
    hdr, frames = wal_frames(wal_path)
    if not hdr or not hdr.get("valid"):
        return hdr, [], {}
    gens = generations(hdr, frames)
    pages: dict = {}
    for gi, g in enumerate(gens):
        seen = {}
        for off, pg, _c, _a, _b in g["frames"]:
            seen[pg] = off                       # later frame in a generation wins
        for pg, off in seen.items():
            pages.setdefault(pg, (off + 24, gi))  # newer generation already set wins
    return hdr, gens, pages


def _describe_safe(dest, db_path):
    try:
        info = describe(dest, db_path)
        with open(os.path.join(dest, "rescue.json"), "w") as f:
            json.dump(info, f, indent=1, default=str)
        _STATE["describe"] = info
        print("[rescue] " + json.dumps(info, default=str)[:60000], flush=True)
        # Salvage straight away (rows go into the live database).
        try:
            import db_salvage
            db_salvage.run(dest)
        except ImportError:
            pass
    except Exception as e:
        print(f"[rescue] describe failed: {type(e).__name__}: {e}", flush=True)


def describe(dest: str, db_path: str) -> dict:
    info: dict = {"folder": dest, "at": dt.datetime.utcnow().isoformat() + "Z"}
    parent = os.path.dirname(db_path) or "."
    listing = []
    try:
        for e in sorted(os.scandir(parent), key=lambda e: e.name):
            if e.is_dir(follow_symlinks=False):
                tot = cnt = 0
                for root, _d, files in os.walk(e.path):
                    for fn in files:
                        try:
                            tot += os.path.getsize(os.path.join(root, fn)); cnt += 1
                        except Exception:
                            pass
                listing.append({"name": e.name + "/", "files": cnt, "mb": round(tot / 2**20, 1)})
            else:
                st = e.stat(follow_symlinks=False)
                listing.append({"name": e.name, "mb": round(st.st_size / 2**20, 2),
                                "mtime": dt.datetime.utcfromtimestamp(st.st_mtime).isoformat()})
    except Exception as e:
        listing.append({"error": str(e)})
    info["volume"] = listing
    base = os.path.basename(db_path)
    files = {}
    for suf in ("", "-wal", "-shm", "-journal"):
        p = os.path.join(dest, base + suf)
        if not os.path.exists(p):
            continue
        st = os.stat(p)
        ex = _extents(p)
        d = {"bytes": st.st_size, "allocated": st.st_blocks * 512,
             "data_regions": len(ex), "data_bytes": sum(b - a for a, b in ex),
             "mtime": dt.datetime.utcfromtimestamp(st.st_mtime).isoformat()}
        if suf == "":
            with open(p, "rb") as f:
                head = f.read(48)
            d["head"] = head.decode("latin-1")[:48]
            d["regions_head"] = ex[:12]
        files[base + suf] = d
    info["files"] = files
    wal = os.path.join(dest, base + "-wal")
    if os.path.exists(wal):
        hdr, gens, pages = latest_pages(wal)
        w = {"header": hdr, "generations": [
            {"salt1": g["salt1"], "current": g["current"], "frames": len(g["frames"]),
             "uncommitted": g["uncommitted"], "db_pages": g["db_pages"],
             "distinct_pages": len({fr[1] for fr in g["frames"]})} for g in gens[:40]],
            "generation_count": len(gens), "distinct_pages_all": len(pages)}
        if pages and hdr and hdr.get("valid"):
            psz = hdr["page_size"]
            kinds: dict = {}
            with open(wal, "rb") as f:
                for pg, (off, gi) in pages.items():
                    f.seek(off + (100 if pg == 1 else 0))
                    t = f.read(1)[:1]
                    k = {b"\x0d": "table_leaf", b"\x05": "table_interior", b"\x0a": "index_leaf",
                         b"\x02": "index_interior"}.get(t, "other")
                    kinds[k] = kinds.get(k, 0) + 1
            w["page_kinds"] = kinds
            w["has_page1"] = 1 in pages
            w["max_db_pages"] = max((g["db_pages"] for g in gens), default=0)
            w["db_mb_at_last_commit"] = round(gens[0]["db_pages"] * psz / 2**20, 1) if gens else 0
            try:
                import db_salvage
                w["schema"] = db_salvage.schema_summary(wal, pages, psz)
            except Exception as e:
                w["schema_error"] = f"{type(e).__name__}: {e}"
        info["wal"] = w
    return info


PAUSE_MAX_S = 4 * 3600


def posting_paused() -> bool:
    """True from a rescue until its rows are merged back (db_salvage writes
    'merged' in the folder), at most PAUSE_MAX_S. While the database is fresh
    the app thinks nothing was posted today and would post today's plays to
    Discord a second time."""
    import glob
    import time
    try:
        parent = os.path.dirname(os.environ.get("DB_PATH", "/data/linelogic.db")) or "."
        for d in glob.glob(os.path.join(parent, "rescue-*")):
            if not os.path.isdir(d) or os.path.exists(os.path.join(d, "merged")):
                continue
            if time.time() - os.path.getmtime(d) < PAUSE_MAX_S:
                return True
    except Exception:
        pass
    return False


def quiet_windows():
    """[(start, end)] UTC: from each rescue until its rows were merged back.
    Plays the fresh database posted inside one are re-posts of a slate whose
    plays had mostly gone out already that morning: the Discord bot never
    announces them."""
    import glob
    out = []
    try:
        parent = os.path.dirname(os.environ.get("DB_PATH", "/data/linelogic.db")) or "."
        for d in glob.glob(os.path.join(parent, "rescue-*")):
            try:
                start = dt.datetime.strptime(os.path.basename(d)[7:], "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            mk = os.path.join(d, "merged")
            end = (dt.datetime.utcfromtimestamp(os.path.getmtime(mk)) if os.path.exists(mk)
                   else dt.datetime.utcnow() + dt.timedelta(minutes=5))
            out.append((start - dt.timedelta(minutes=2), end))
    except Exception:
        pass
    return out


def quiet_ids() -> set:
    import glob
    out = set()
    try:
        parent = os.path.dirname(os.environ.get("DB_PATH", "/data/linelogic.db")) or "."
        for f in glob.glob(os.path.join(parent, "rescue-*", "quiet_ids.json")):
            out |= set(json.load(open(f)))
    except Exception:
        pass
    return out


def in_quiet_window(t, play_id=None) -> bool:
    if play_id is not None and play_id in quiet_ids():
        return True
    if not t:
        return False
    return any(a <= t <= b for a, b in quiet_windows())


def status() -> dict:
    return {"rescued": _STATE.get("rescued"),
            "describe": {k: v for k, v in (_STATE.get("describe") or {}).items() if k != "volume"}
            if _STATE.get("describe") else None}
