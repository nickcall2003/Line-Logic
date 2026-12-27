"""
ledger.py — a tamper-evident public record of every posted play.

Every play Line Logic posts is written here once, as a canonical JSON payload of
the fields a bettor saw (pick, line, price, stake, edge, model %, timestamps).
Each entry is chained to the one before it:

    hash_n = sha256( hash_(n-1) + "|" + payload_n )      (hash_0's parent = 64 zeros)

So editing a past play, deleting it, or slipping one in later changes every hash
from that point on. Once a day the head hash goes out to Discord (an outside,
timestamped copy we can't edit), and the Verify page recomputes the whole chain
in the reader's own browser. Nothing has to be taken on trust.

Corrections are not hidden: if a posted play is later changed or removed (an
admin re-lock or a pre-game drop), reconcile() appends an 'amend' or 'void'
entry that says so; the original 'post' entry stays in the chain.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading

GENESIS = "0" * 64
_lock = threading.Lock()
FIELDS = ("sport", "ref", "kind", "side", "pick", "match", "event_time", "price", "line",
          "prob", "edge_pct", "stake_u")


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(prev: str, payload: str) -> str:
    return hashlib.sha256((prev + "|" + payload).encode("utf-8")).hexdigest()


def _iso(t):
    return t.replace(microsecond=0).isoformat() + "Z" if isinstance(t, dt.datetime) else t


def play_fields(pp) -> dict:
    out = {k: getattr(pp, k) for k in FIELDS}
    for k in ("prob", "edge_pct", "stake_u", "line"):
        if out.get(k) is not None:
            out[k] = round(float(out[k]), 4)
    out["play_date"] = pp.play_date.date().isoformat() if isinstance(pp.play_date, dt.datetime) else str(pp.play_date)
    out["posted_at"] = _iso(pp.posted_at)
    return out


def _append(db, kind, play_id, body):
    from models import LedgerEntry
    last = db.query(LedgerEntry).order_by(LedgerEntry.seq.desc()).first()
    seq = (last.seq + 1) if last else 1
    prev = last.hash if last else GENESIS
    now = dt.datetime.utcnow()
    payload = canon(dict(body, entry=kind, seq=seq, logged_at=_iso(now)))
    e = LedgerEntry(seq=seq, kind=kind, play_id=play_id, payload=payload, prev_hash=prev,
                    hash=chain_hash(prev, payload), created_at=now)
    db.add(e)
    db.flush()
    return e


def reconcile(db, reasons=None) -> dict:
    """Bring the ledger level with posted_plays: new plays -> 'post', changed
    posted fields -> 'amend', removed plays -> 'void'. Append-only."""
    from models import LedgerEntry, PostedPlay
    added = {"post": 0, "amend": 0, "void": 0}
    with _lock:
        latest = {}                     # play_id -> (kind, fields)
        for e in db.query(LedgerEntry).order_by(LedgerEntry.seq.asc()).all():
            if e.play_id is None:
                continue
            body = json.loads(e.payload)
            latest[e.play_id] = (e.kind, body.get("play") or {})
        plays = db.query(PostedPlay).order_by(PostedPlay.posted_at.asc(), PostedPlay.id.asc()).all()
        live = set()
        for pp in plays:
            live.add(pp.id)
            f = play_fields(pp)
            cur = latest.get(pp.id)
            if cur is None or cur[0] == "void":
                _append(db, "post", pp.id, {"play_id": pp.id, "play": f})
                added["post"] += 1
            elif cur[1] != f:
                changed = sorted(k for k in f if cur[1].get(k) != f.get(k))
                _append(db, "amend", pp.id, {"play_id": pp.id, "play": f, "changed": changed})
                added["amend"] += 1
        for pid, (kind, f) in latest.items():
            if kind != "void" and pid not in live:
                _append(db, "void", pid, {"play_id": pid, "play": f,
                                         "reason": (reasons or {}).get(pid)
                                         or "removed after posting (pre-game drop or re-lock)"})
                added["void"] += 1
        if any(added.values()):
            db.commit()
    return added


def head(db):
    from models import LedgerEntry
    e = db.query(LedgerEntry).order_by(LedgerEntry.seq.desc()).first()
    return {"seq": e.seq, "hash": e.hash, "at": _iso(e.created_at)} if e else {"seq": 0, "hash": GENESIS}


def verify(db) -> dict:
    """Recompute the whole chain server-side (the page does the same in-browser)."""
    from models import LedgerEntry
    prev, n, bad = GENESIS, 0, None
    for e in db.query(LedgerEntry).order_by(LedgerEntry.seq.asc()).all():
        n += 1
        if e.prev_hash != prev or chain_hash(prev, e.payload) != e.hash:
            bad = e.seq
            break
        prev = e.hash
    return {"entries": n, "intact": bad is None, "first_bad_seq": bad, "head": prev}


def export(db, since_seq=0, limit=5000):
    from models import LedgerAnchor, LedgerEntry
    rows = (db.query(LedgerEntry).filter(LedgerEntry.seq > since_seq)
            .order_by(LedgerEntry.seq.asc()).limit(limit).all())
    anchors = db.query(LedgerAnchor).order_by(LedgerAnchor.day.asc()).all()
    return {
        "genesis": GENESIS,
        "rule": "hash = sha256(prev_hash + '|' + payload), payload hashed exactly as given",
        "entries": [{"seq": e.seq, "kind": e.kind, "prev_hash": e.prev_hash, "hash": e.hash,
                     "payload": e.payload} for e in rows],
        "anchors": [{"day": a.day, "seq": a.seq, "hash": a.hash, "channel": a.channel,
                     "at": _iso(a.created_at)} for a in anchors],
        "head": head(db),
    }


def anchor_today(db, post_fn=None, day=None) -> dict | None:
    """Publish today's head once (Discord via post_fn) and record it."""
    from models import LedgerAnchor
    day = day or dt.date.today().isoformat()
    if db.query(LedgerAnchor).filter_by(day=day).first():
        return None
    h = head(db)
    if not h.get("seq"):
        return None
    ch = None
    if post_fn is not None:
        try:
            ch = "discord" if post_fn(day, h) else None
        except Exception as e:
            print(f"[ledger] anchor post failed: {e}")
    db.add(LedgerAnchor(day=day, seq=h["seq"], hash=h["hash"], created_at=dt.datetime.utcnow(), channel=ch))
    db.commit()
    return dict(h, day=day, channel=ch)
