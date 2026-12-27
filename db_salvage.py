"""
db_salvage.py — get rows back out of a rescued database folder.

Dec 27, 2026: /data/linelogic.db (154 MB) was overwritten by a 102-byte JSON
file. What survived is its write-ahead log: 57 MB holding the newest copies of
~960 of the database's 39,401 pages (page 1 and the pages most recently
written). db_rescue.py moved both into /data/rescue-*/.

This reads that WAL directly (no SQLite involved: the main file is gone):

  * every committed copy of every page, newest generation first
  * sqlite_master from page 1, so tables keep their real column order
  * every table-leaf page is decoded; a page belongs to the table whose
    b-tree reaches it from its root, otherwise to the one table whose columns
    every record on it fits (types, column count)
  * per table, a row is the newest copy of its rowid

Results go to salvage.db in the rescue folder (same schema, original rowids)
and salvage.json (counts only: no row data is logged anywhere).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import struct

import db_rescue


# ------------------------------------------------------------------ page store

class WalPages:
    def __init__(self, wal_path: str):
        self.path = wal_path
        hdr, frames = db_rescue.wal_frames(wal_path)
        if not hdr or not hdr.get("valid"):
            raise ValueError("not a valid WAL")
        self.hdr = hdr
        self.psz = hdr["page_size"]
        gens = db_rescue.generations(hdr, frames)
        self.gens = gens
        # versions[pgno] = [offset of page data, ...] newest first
        self.versions: dict[int, list[int]] = {}
        for g in gens:
            per = {}
            for off, pg, _c, _a, _b in g["frames"]:
                per.setdefault(pg, []).append(off + 24)
            for pg, offs in per.items():
                self.versions.setdefault(pg, []).extend(reversed(offs))
        self._f = open(wal_path, "rb")
        p1 = self.page(1)
        self.reserved = p1[20] if p1 else 0
        self.usable = self.psz - self.reserved
        self.enc = struct.unpack(">I", p1[56:60])[0] if p1 else 1

    def page(self, pgno: int, version: int = 0):
        v = self.versions.get(pgno)
        if not v or version >= len(v):
            return None
        self._f.seek(v[version])
        return self._f.read(self.psz)

    def n_versions(self, pgno):
        return len(self.versions.get(pgno, ()))


# ------------------------------------------------------------------ decoding

def varint(b: bytes, i: int):
    v = 0
    for k in range(8):
        c = b[i + k]
        v = (v << 7) | (c & 0x7F)
        if not c & 0x80:
            return v, i + k + 1
    return (v << 8) | b[i + 8], i + 9


def _local_size(P: int, U: int) -> int:
    X = U - 35
    if P <= X:
        return P
    M = ((U - 12) * 32 // 255) - 23
    K = M + (P - M) % (U - 4)
    return K if K <= X else M


def page_kind(buf: bytes, pgno: int):
    return buf[100 if pgno == 1 else 0]


def table_cells(store: WalPages, buf: bytes, pgno: int):
    """Yield (rowid, payload bytes or None if an overflow page is missing)
    for a table-leaf page."""
    h = 100 if pgno == 1 else 0
    n = struct.unpack(">H", buf[h + 3:h + 5])[0]
    U = store.usable
    for i in range(n):
        try:
            p = struct.unpack(">H", buf[h + 8 + 2 * i:h + 10 + 2 * i])[0]
            if p < h + 8 or p >= store.psz:
                continue
            P, j = varint(buf, p)
            rowid, j = varint(buf, j)
            if rowid >= 1 << 63:
                rowid -= 1 << 64
            loc = _local_size(P, U)
            data = buf[j:j + loc]
            if loc < P:
                nxt = struct.unpack(">I", buf[j + loc:j + loc + 4])[0]
                parts = [data]
                need = P - loc
                hops = 0
                while need > 0 and nxt and hops < 5000:
                    ob = store.page(nxt)
                    if ob is None:
                        parts = None
                        break
                    take = min(need, U - 4)
                    parts.append(ob[4:4 + take])
                    need -= take
                    nxt = struct.unpack(">I", ob[:4])[0]
                    hops += 1
                data = b"".join(parts) if parts is not None and need <= 0 else None
            yield rowid, data
        except Exception:
            continue


def interior_children(buf: bytes, pgno: int):
    h = 100 if pgno == 1 else 0
    n = struct.unpack(">H", buf[h + 3:h + 5])[0]
    out = []
    for i in range(n):
        p = struct.unpack(">H", buf[h + 12 + 2 * i:h + 14 + 2 * i])[0]
        out.append(struct.unpack(">I", buf[p:p + 4])[0])
    out.append(struct.unpack(">I", buf[h + 8:h + 12])[0])
    return out


def record(data: bytes, enc: int = 1):
    hl, i = varint(data, 0)
    types = []
    while i < hl:
        t, i = varint(data, i)
        types.append(t)
    vals = []
    j = hl
    for t in types:
        if t == 0:
            vals.append(None)
        elif t in (1, 2, 3, 4, 5, 6):
            ln = (1, 2, 3, 4, 6, 8)[t - 1]
            vals.append(int.from_bytes(data[j:j + ln], "big", signed=True)); j += ln
        elif t == 7:
            vals.append(struct.unpack(">d", data[j:j + 8])[0]); j += 8
        elif t == 8:
            vals.append(0)
        elif t == 9:
            vals.append(1)
        elif t >= 12 and t % 2 == 0:
            ln = (t - 12) // 2
            vals.append(bytes(data[j:j + ln])); j += ln
        elif t >= 13:
            ln = (t - 13) // 2
            raw = data[j:j + ln]; j += ln
            vals.append(raw.decode({1: "utf-8", 2: "utf-16-le", 3: "utf-16-be"}.get(enc, "utf-8"), "replace"))
        else:
            raise ValueError("bad serial type")
        if j > len(data):
            raise ValueError("record overruns payload")
    return vals


# ------------------------------------------------------------------ schema

def _walk_rows(store: WalPages, root: int, seen_pages: set, missing: list, depth=0):
    """Rows reachable from a table b-tree root using the newest page copies."""
    if depth > 40:
        return
    buf = store.page(root)
    if buf is None:
        missing.append(root)
        return
    k = page_kind(buf, root)
    if k == 0x0D:
        seen_pages.add(root)
        for rowid, data in table_cells(store, buf, root):
            yield rowid, data, root
    elif k == 0x05:
        seen_pages.add(root)
        for c in interior_children(buf, root):
            yield from _walk_rows(store, c, seen_pages, missing, depth + 1)


def read_master(store: WalPages):
    rows, missing = [], []
    for rowid, data, _pg in _walk_rows(store, 1, set(), missing):
        if data is None:
            continue
        try:
            v = record(data, store.enc)
        except Exception:
            continue
        if len(v) >= 5:
            rows.append({"type": v[0], "name": v[1], "tbl_name": v[2], "rootpage": v[3], "sql": v[4]})
    return rows, missing


def columns_from_sql(sql: str):
    """[(name, decltype)] from a CREATE TABLE statement (SQLAlchemy style)."""
    body = sql[sql.index("(") + 1: sql.rindex(")")]
    parts, depth, cur = [], 0, ""
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur); cur = ""
        else:
            cur += ch
    parts.append(cur)
    cols = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        up = p.upper()
        if up.startswith(("PRIMARY KEY", "UNIQUE", "CONSTRAINT", "FOREIGN KEY", "CHECK")):
            continue
        m = re.match(r'"?([A-Za-z_][A-Za-z0-9_]*)"?\s*(.*)', p)
        if not m:
            continue
        rest = m.group(2).strip()
        t = re.match(r"([A-Za-z]+(?:\s*\([^)]*\))?)", rest)
        cols.append((m.group(1), (t.group(1) if t else "").upper()))
    return cols


def pk_alias(sql: str, cols):
    """Name of the INTEGER PRIMARY KEY (rowid alias) column, if any."""
    m = re.search(r"PRIMARY KEY\s*\(\s*\"?(\w+)\"?\s*\)", sql, re.I)
    if m:
        name = m.group(1)
        for c, t in cols:
            if c == name and t == "INTEGER":
                return name
        return None
    for c, t in cols:
        if t == "INTEGER" and re.search(rf'"?{c}"?\s+INTEGER[^,]*PRIMARY KEY', sql, re.I):
            return c
    return None


def _fits(v, decl: str, is_alias: bool) -> int:
    """2 exact, 1 acceptable, 0 incompatible."""
    if is_alias:
        return 2 if v is None else 0
    if v is None:
        return 1
    d = decl
    if "INT" in d:
        return 2 if isinstance(v, int) else 0
    if "BOOL" in d:
        return 2 if isinstance(v, int) and v in (0, 1) else 0
    if any(x in d for x in ("REAL", "FLOA", "DOUB", "NUMERIC", "DECIMAL")):
        return 2 if isinstance(v, (int, float)) else 0
    if any(x in d for x in ("DATE", "TIME")):
        if isinstance(v, str) and re.match(r"\d{4}-\d\d-\d\d", v):
            return 2
        return 0
    if any(x in d for x in ("CHAR", "TEXT", "CLOB", "JSON", "STRING")):
        return 2 if isinstance(v, str) else 0
    if "BLOB" in d:
        return 2 if isinstance(v, bytes) else 1
    return 1


# Columns added to existing tables with ALTER TABLE (db.py, main.py): on disk
# they sit after the table's original columns, in the order they were added,
# whatever their place in models.py. Groups were added at different times.
MIGRATED = {
    "golf_matchup_picks": [["edge", "s1", "s2", "s3"]],
    "pick_log": [["prob"]],
    "pick_results": [["prob", "subcat"]],
    "odds_snapshot": [["prob"], ["open_spread", "last_spread"],
                      ["open_margin", "open_prob_home", "ml_home_open", "ml_away_open", "ml_home_last",
                       "ml_away_last"], ["subcat"], ["home_key", "away_key"]],
    "prop_results": [["other_odds"], ["open_line", "open_over", "open_under", "open_proj", "open_lean",
                                      "open_at", "close_at"]],
    "pregame_locks": [["home_key", "away_key"]],
    "push_subs": [["prefs"], ["user_id"]],
    "users": [["pro_until", "plan_status", "stripe_customer", "stripe_sub", "trial_used_at"]],
    "ats_results": [["home_name", "away_name"], ["close_spread", "close_side", "close_result"]],
    "posted_plays": [["buy_line", "buy_price", "model_line", "caution"]],
    "tt_matches": [["hcp_a", "hcp_b"]],
    "tt_reads": [["pk", "gr"]],
}


def layouts(name, cols):
    """Candidate on-disk column orders: the schema's own, then the original
    columns followed by the migrated groups in each order they could have
    been added (groups keep their internal order)."""
    import itertools
    names = [c for c, _ in cols]
    out = [names]
    groups = [[c for c in g if c in names] for g in MIGRATED.get(name, [])]
    groups = [g for g in groups if g]
    if groups:
        mig = {c for g in groups for c in g}
        base = [c for c in names if c not in mig]
        perms = itertools.permutations(groups) if len(groups) <= 4 else [groups]
        for p in perms:
            lay = base + [c for g in p for c in g]
            if lay not in out:
                out.append(lay)
    return out


def score(vals, tbl, lay):
    types, alias = tbl["types"], tbl["alias"]
    n_mig = sum(len(g) for g in MIGRATED.get(tbl["name"], []))
    if len(vals) > len(lay) or len(vals) < len(lay) - n_mig:
        return 0
    s = 0
    for i, v in enumerate(vals):
        c = lay[i]
        f = _fits(v, types[c], c == alias)
        if f == 0:
            return 0
        if v is not None and c != alias:
            s += f
    return s + (5 if len(vals) == len(lay) else 0) + 1


# ------------------------------------------------------------------ salvage

def schema(store: WalPages, live_path: str | None):
    master, missing = read_master(store)
    tables = {}
    for r in master:
        if r["type"] == "table" and r["sql"] and not r["name"].startswith("sqlite_"):
            cols = columns_from_sql(r["sql"])
            al = pk_alias(r["sql"], cols)
            tables[r["name"]] = {"name": r["name"], "sql": r["sql"], "root": r["rootpage"],
                                 "cols": cols, "alias": al, "types": dict(cols),
                                 "layouts": [[c for c, _ in cols]], "from": "wal"}
    # tables the WAL's sqlite_master doesn't reach: the live schema's columns
    if live_path and os.path.exists(live_path):
        con = sqlite3.connect(f"file:{live_path}?mode=ro", uri=True)
        try:
            for name, sql in con.execute("select name, sql from sqlite_master where type='table'"):
                if name in tables or not sql or name.startswith("sqlite_"):
                    continue
                cols = columns_from_sql(sql)
                al = pk_alias(sql, cols)
                tables[name] = {"name": name, "sql": sql, "root": None, "cols": cols, "alias": al,
                                "types": dict(cols), "layouts": layouts(name, cols), "from": "live"}
        finally:
            con.close()
    return tables, master, missing


def schema_summary(wal_path, _pages=None, _psz=None):
    store = WalPages(wal_path)
    tables, master, missing = schema(store, None)
    return {"master_rows": len(master), "master_pages_missing": len(missing),
            "tables": len(tables),
            "roots_present": sum(1 for t in tables.values() if t["root"] and store.page(t["root"]))}


def salvage(rescue_dir: str, live_path: str | None = None) -> dict:
    import glob
    wals = glob.glob(os.path.join(rescue_dir, "*.db-wal"))
    if not wals:
        raise FileNotFoundError("no WAL in " + rescue_dir)
    wal = wals[0]
    store = WalPages(wal)
    tables, master, missing_master = schema(store, live_path)

    # 1. ownership by tree walk from each table's root (newest copies)
    owner: dict[int, str] = {}
    walk_missing = {}
    for t in tables.values():
        if not t["root"]:
            continue
        seen, miss = set(), []
        for _ in _walk_rows(store, t["root"], seen, miss):
            pass
        for pg in seen:
            owner[pg] = t["name"]
        walk_missing[t["name"]] = len(miss)

    # 2. every version of every table-leaf page
    rows: dict[str, dict] = {n: {} for n in tables}     # name -> rowid -> (age, vals)
    stats = {"pages_by_walk": 0, "pages_by_fit": 0, "pages_ambiguous": 0, "pages_unfit": 0,
             "cells_no_overflow": 0, "versions_read": 0}
    ambiguous_detail: dict = {}
    unfit_shapes: dict = {}
    lay_used: dict = {}
    for pgno in sorted(store.versions):
        for ver in range(store.n_versions(pgno)):
            buf = store.page(pgno, ver)
            if buf is None or page_kind(buf, pgno) != 0x0D or pgno == 1:
                continue
            stats["versions_read"] += 1
            cells = []
            for rowid, data in table_cells(store, buf, pgno):
                if data is None:
                    stats["cells_no_overflow"] += 1
                    continue
                try:
                    cells.append((rowid, record(data, store.enc)))
                except Exception:
                    continue
            if not cells:
                continue
            name, lay = None, None
            if ver == 0 and owner.get(pgno):
                t = tables[owner[pgno]]
                for L in t["layouts"]:
                    if all(score(v, t, L) for _r, v in cells):
                        name, lay = t["name"], L
                        break
            if name:
                stats["pages_by_walk"] += 1
            else:
                cand = []
                for t in tables.values():
                    for L in t["layouts"]:
                        sc = 0
                        for _r, v in cells:
                            x = score(v, t, L)
                            if not x:
                                sc = 0
                                break
                            sc += x
                        if sc:
                            cand.append((sc, t["name"], L))
                if not cand:
                    stats["pages_unfit"] += 1
                    shape = f"{len(cells[0][1])}cols"
                    unfit_shapes[shape] = unfit_shapes.get(shape, 0) + 1
                    continue
                cand.sort(key=lambda x: -x[0])
                top = cand[0][0]
                tied = sorted({c[1] for c in cand if c[0] == top})
                if len(tied) > 1:
                    stats["pages_ambiguous"] += 1
                    k = "|".join(tied)
                    ambiguous_detail[k] = ambiguous_detail.get(k, 0) + 1
                    continue
                _sc, name, lay = cand[0]
                stats["pages_by_fit"] += 1
                lay_used.setdefault(name, {})
                li = tables[name]["layouts"].index(lay)
                lay_used[name][li] = lay_used[name].get(li, 0) + 1
            age = (ver, -pgno)
            bucket = rows[name]
            t = tables[name]
            for rowid, v in cells:
                d = dict(zip(lay, v))
                if t["alias"]:
                    d[t["alias"]] = rowid
                prev = bucket.get(rowid)
                if prev is None or age < prev[0]:
                    bucket[rowid] = (age, d)

    # 3. write salvage.db
    out = os.path.join(rescue_dir, "salvage.db")
    if os.path.exists(out):
        os.remove(out)
    con = sqlite3.connect(out)
    report = {}
    for name, t in tables.items():
        b = rows[name]
        if not b:
            continue
        try:
            con.execute(t["sql"])
        except Exception as e:
            report[name] = {"error": f"create: {e}"}
            continue
        names = [c for c, _ in t["cols"]]
        newest = sum(1 for a, _v in b.values() if a[0] == 0)
        bad = 0
        q = ",".join(chr(34) + c + chr(34) for c in names)
        for rowid, (_age, d) in b.items():
            v = [d.get(c) for c in names]
            try:
                if t["alias"]:
                    con.execute(f'insert or replace into "{name}" ({q}) values ({",".join("?" * len(names))})', v)
                else:
                    con.execute(f'insert into "{name}" (rowid, {q}) values (?, {",".join("?" * len(names))})',
                                [rowid] + v)
            except Exception:
                bad += 1
        ids = sorted(b)
        report[name] = {"rows": len(b), "from_newest_copy": newest, "from_older_copy": len(b) - newest,
                        "rowid_min": ids[0], "rowid_max": ids[-1], "insert_errors": bad,
                        "schema_from": t["from"], "root_in_wal": bool(t["root"] and store.page(t["root"])),
                        "walk_missing_pages": walk_missing.get(name),
                        "layouts_used": lay_used.get(name)}
    con.commit()
    con.close()
    info = {"at": dt.datetime.utcnow().isoformat() + "Z", "rescue": rescue_dir,
            "wal_pages": len(store.versions), "page_size": store.psz,
            "master_rows": len(master), "master_pages_missing": len(missing_master),
            "tables_known": len(tables), "stats": stats, "ambiguous": ambiguous_detail, "unfit_shapes": unfit_shapes,
            "tables": report}
    with open(os.path.join(rescue_dir, "salvage.json"), "w") as f:
        json.dump(info, f, indent=1)
    return info


def run(rescue_dir: str):
    try:
        live = os.environ.get("DB_PATH", "/data/linelogic.db")
        info = salvage(rescue_dir, live)
        print("[salvage] " + json.dumps(info)[:60000], flush=True)
        return info
    except Exception as e:
        import traceback
        print(f"[salvage] failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}", flush=True)
        return None


def pending_rescues():
    import glob
    parent = os.path.dirname(os.environ.get("DB_PATH", "/data/linelogic.db")) or "."
    return sorted(d for d in glob.glob(os.path.join(parent, "rescue-*"))
                  if os.path.isdir(d) and glob.glob(os.path.join(d, "*.db-wal")))


def boot():
    """Background at startup: salvage any rescue folder not salvaged yet."""
    import threading

    def _go():
        for d in pending_rescues():
            if not os.path.exists(os.path.join(d, "salvage.json")):
                run(d)
            try:
                import db_accounts
                db_accounts.boot(d)
            except Exception as e:
                import traceback
                print(f"[accounts] failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}", flush=True)
            try:
                import db_restore
                db_restore.boot(d)
            except Exception as e:
                import traceback
                print(f"[restore] failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}", flush=True)
    threading.Thread(target=_go, daemon=True, name="db-salvage").start()
