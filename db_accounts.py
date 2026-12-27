"""
db_accounts.py — accounts back from the Dec 27, 2026 database loss.

The users table's own pages weren't in the surviving write-ahead log, but many
of its INDEX pages were: every index stores its key next to the row id, so

  ix_users_username        -> username   + user id
  ix_users_stripe_customer -> Stripe customer + user id
  ix_auth_sessions_token   -> session token   + session id
  ix_auth_sessions_user_id -> user id         + session id
  ix_auth_sessions_expires_at -> expiry       + session id

Together: every account's id and username, which Stripe customer pays for it,
and which signed-in browsers belong to it. Passwords (stored only as hashes in
the lost table pages) can't come back.

What restore_accounts() does (once, only if an admin username is among the
names found, which proves the pages were read right):

  * every account comes back under its ORIGINAL id (Stripe's records carry the
    old id); accounts made since the loss move to new ids, and one made with
    a restored username becomes that account, keeping its new password
  * a browser still holding its old session is signed straight back in
  * an account without a password set gets "set a new password" when signed
    in; the owner can also reset one by hand from the admin panel
  * Pro: each paying account is re-linked to its Stripe subscription

Nothing about the accounts' contents is logged; only counts.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import struct

RESTORED_HASH = "!restored"
USER_RE = re.compile(r"^[A-Za-z0-9_.]{3,30}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,48}$")
DT_RE = re.compile(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d")
SPORTS = {"nba", "nfl", "mlb", "nhl", "ncaab", "ncaaf", "wnba", "wncaab", "ncaabb", "soccer", "ufc", "tennis",
          "golf", "tt", "mma", "cfb", "cbb"}


def _index_local(P, U):
    X = ((U - 12) * 64 // 255) - 23
    if P <= X:
        return P
    M = ((U - 12) * 32 // 255) - 23
    K = M + (P - M) % (U - 4)
    return K if K <= X else M


def index_records(store, buf, pgno):
    """Records of an index b-tree page (leaf 0x0A or interior 0x02)."""
    import db_salvage as S
    h = 100 if pgno == 1 else 0
    kind = buf[h]
    if kind not in (0x0A, 0x02):
        return []
    n = struct.unpack(">H", buf[h + 3:h + 5])[0]
    hl = 8 if kind == 0x0A else 12
    U = store.usable
    out = []
    for i in range(n):
        try:
            p = struct.unpack(">H", buf[h + hl + 2 * i:h + hl + 2 + 2 * i])[0]
            j = p + (4 if kind == 0x02 else 0)
            P, j = S.varint(buf, j)
            loc = _index_local(P, U)
            data = buf[j:j + loc]
            if loc < P:
                continue                      # long keys (overflow): not ones we need
            out.append(S.record(data, store.enc))
        except Exception:
            continue
    return out


def find(store) -> dict:
    """Scan every index page copy in the WAL for the account indexes."""
    users: dict[int, str] = {}           # user id -> username
    customers: dict[int, str] = {}       # user id -> cus_...
    tokens: dict[int, str] = {}          # session id -> token (newest page copies only)
    pages_int_int = []                   # (version, [(key, rowid)])
    pages_dt = []
    st = {"index_page_copies": 0, "username_pages": 0, "token_pages": 0, "customer_pages": 0}
    for pgno in sorted(store.versions):
        for ver in range(store.n_versions(pgno)):
            buf = store.page(pgno, ver)
            if buf is None or buf[100 if pgno == 1 else 0] not in (0x0A, 0x02):
                continue
            recs = [r for r in index_records(store, buf, pgno) if len(r) == 2 and isinstance(r[1], int)]
            if not recs:
                continue
            st["index_page_copies"] += 1
            keys = [r[0] for r in recs]
            if all(isinstance(k, str) for k in keys):
                if all(k.startswith("cus_") for k in keys):
                    st["customer_pages"] += 1
                    for k, rid in recs:
                        customers.setdefault(rid, k)
                    continue
                if ver == 0 and all(TOKEN_RE.match(k) for k in keys) and len(set(keys)) == len(keys):
                    st["token_pages"] += 1
                    for k, rid in recs:
                        tokens.setdefault(rid, k)
                    continue
                if all(DT_RE.match(k) for k in keys):
                    pages_dt.append((ver, recs))
                    continue
                if (len(set(keys)) == len(keys) and all(USER_RE.match(k) for k in keys)
                        and sum(k.isdigit() for k in keys) <= len(keys) // 4
                        and not any(k.lower() in SPORTS for k in keys)
                        and all(0 < rid < 10_000_000 for _k, rid in recs)):
                    st["username_pages"] += 1
                    for k, rid in recs:
                        users.setdefault(rid, k)
                    continue
            elif all(isinstance(k, int) for k in keys):
                pages_int_int.append((ver, recs))
            elif all(k is None or (isinstance(k, str) and k.startswith("cus_")) for k in keys) \
                    and any(isinstance(k, str) for k in keys):
                st["customer_pages"] += 1
                for k, rid in recs:
                    if k:
                        customers.setdefault(rid, k)
    # sessions: the (user id, session id) and (expiry, session id) pages are the
    # ones whose row ids are the token pages' session ids
    sess_user: dict[int, int] = {}
    sess_exp: dict[int, str] = {}
    sids = set(tokens)
    uids = set(users)
    if sids:
        for ver, recs in sorted(pages_int_int, key=lambda x: x[0]):
            rids = [rid for _k, rid in recs]
            if sum(r in sids for r in rids) >= 0.8 * len(rids) and \
                    sum(k in uids for k, _r in recs) >= 0.8 * len(recs):
                for k, rid in recs:
                    sess_user.setdefault(rid, k)
        for ver, recs in sorted(pages_dt, key=lambda x: x[0]):
            rids = [rid for _k, rid in recs]
            if sum(r in sids for r in rids) >= 0.8 * len(rids):
                for k, rid in recs:
                    sess_exp.setdefault(rid, k)
    st.update(users=len(users), customers=len(customers), tokens=len(tokens),
              sessions_with_user=sum(1 for s in tokens if s in sess_user),
              sessions_with_expiry=sum(1 for s in tokens if s in sess_exp),
              user_id_max=max(users) if users else None)
    return {"users": users, "customers": customers, "tokens": tokens, "sess_user": sess_user,
            "sess_exp": sess_exp, "stats": st}


def _admins():
    raw = ",".join([os.environ.get("ADMIN_USERNAMES", ""), os.environ.get("ADMIN_USERNAME", "")])
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


# every column that holds a user id
REFS = [("auth_sessions", "user_id"), ("recovery_codes", "user_id"), ("user_bets", "user_id"),
        ("push_subs", "user_id"), ("line_watches", "user_id")]


def _move_user(con, old, new):
    con.execute("update users set id=? where id=?", (new, old))
    for t, c in REFS:
        try:
            con.execute(f"update {t} set {c}=? where {c}=?", (new, old))
        except sqlite3.OperationalError:
            pass
    try:
        con.execute("update tracked_bets set owner=? where owner=?", (f"u:{new}", f"u:{old}"))
    except sqlite3.OperationalError:
        pass


def restore_accounts(live_path: str, found: dict) -> dict:
    users, customers = found["users"], found["customers"]
    out = {"found": len(users)}
    names_l = {v.lower() for v in users.values()}
    adm = _admins()
    out["admin_found"] = bool(adm & names_l)
    if not users or not out["admin_found"]:
        out["skipped"] = "no admin username among the names read: not restoring"
        return out
    # account ids are handed out in order and accounts aren't deleted, so the
    # ids read should fill most of 1..max; a stray non-account page would not
    out["density"] = round(len(users) / max(users), 3)
    if out["density"] < 0.6:
        out["skipped"] = "ids read are too sparse to be the accounts table: not restoring"
        return out
    if len(names_l) != len(users):
        # the same name under two ids: keep the newest reading (first set wins)
        seen, dedup = set(), {}
        for uid in sorted(users):
            n = users[uid].lower()
            if n in seen:
                continue
            seen.add(n)
            dedup[uid] = users[uid]
        users = dedup
    con = sqlite3.connect(live_path, timeout=60, isolation_level=None)
    try:
        con.execute("begin immediate")
        live = con.execute("select id, username from users").fetchall()
        by_name = {u.lower(): uid for uid, u in users.items()}
        top = max([max(users)] + [i for i, _ in live]) + 1000
        # 1. every account made since the loss steps aside
        for i, (lid, _n) in enumerate(live):
            _move_user(con, lid, top + i)
        live2 = con.execute("select id, username from users").fetchall()
        nxt = max(users) + 1
        merged = moved = 0
        for lid, name in live2:
            old = by_name.get((name or "").lower())
            if old is not None:
                _move_user(con, lid, old)          # the owner signed up again: same account
                merged += 1
            else:
                _move_user(con, lid, nxt)
                nxt += 1
                moved += 1
        # 2. the rest come back with their ids
        have = {r[0] for r in con.execute("select id from users")}
        created = 0
        for uid, name in users.items():
            if uid in have:
                if customers.get(uid):
                    con.execute("update users set stripe_customer=coalesce(stripe_customer, ?) where id=?",
                                (customers[uid], uid))
                continue
            con.execute("insert into users (id, username, email, pw_hash, pw_salt, created_at, stripe_customer) "
                        "values (?,?,?,?,?,?,?)",
                        (uid, name, None, RESTORED_HASH, "", "2026-01-01 00:00:00.000000", customers.get(uid)))
            created += 1
        # 3. signed-in browsers
        now = dt.datetime.utcnow()
        sess = 0
        have_tok = {r[0] for r in con.execute("select token from auth_sessions")}
        ids = {r[0] for r in con.execute("select id from users")}
        for sid, tok in found["tokens"].items():
            uid = found["sess_user"].get(sid)
            if uid is None or uid not in ids or tok in have_tok:
                continue
            exp = found["sess_exp"].get(sid)
            try:
                expd = dt.datetime.fromisoformat(exp.replace("T", " ")[:26]) if exp else None
            except Exception:
                expd = None
            if expd is not None and expd < now:
                continue
            expd = expd or (now + dt.timedelta(days=7))
            con.execute("insert into auth_sessions (token, user_id, created_at, expires_at) values (?,?,?,?)",
                        (tok, uid, now.strftime("%Y-%m-%d %H:%M:%S.%f"), expd.strftime("%Y-%m-%d %H:%M:%S.%f")))
            sess += 1
        con.execute("commit")
        out.update(created=created, merged_with_new_signup=merged, new_accounts_moved=moved,
                   sessions=sess, with_stripe=sum(1 for u in users if customers.get(u)))
    except Exception:
        try:
            con.execute("rollback")
        except Exception:
            pass
        raise
    finally:
        con.close()
    return out


def relink_stripe() -> dict:
    """Pro again for every account Stripe is billing: by its customer id, or
    the account id Stripe's subscription carries (ids are the original ones
    again)."""
    import paywall
    from db import SessionLocal
    from models import User
    out = {"subscriptions": 0, "linked": 0, "unmatched": 0}
    try:
        subs = []
        for st in ("active", "trialing", "past_due"):
            subs += paywall._stripe("GET", f"/subscriptions?status={st}&limit=100").get("data") or []
        out["subscriptions"] = len(subs)
        for sb in subs:
            cust = sb.get("customer")
            uid = (sb.get("metadata") or {}).get("user_id")
            with SessionLocal() as db:
                u = db.query(User).filter(User.stripe_customer == cust).first()
                if u is None and uid:
                    try:
                        u = db.query(User).filter(User.id == int(uid)).first()
                    except Exception:
                        u = None
                target = u.id if u is not None else None
            if target is None:
                out["unmatched"] += 1
                continue
            paywall._apply_subscription(sb, user_id=target)
            out["linked"] += 1
        paywall._UCACHE.clear()
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def boot(rescue_dir: str):
    mark = os.path.join(rescue_dir, "accounts")
    if os.path.exists(mark):
        return
    import glob
    import db_salvage
    from db import DATABASE_URL
    wals = glob.glob(os.path.join(rescue_dir, "*.db-wal"))
    if not wals:
        return
    store = db_salvage.WalPages(wals[0])
    found = find(store)
    print("[accounts] read from the WAL's index pages: " + json.dumps(found["stats"]), flush=True)
    res = restore_accounts(DATABASE_URL.replace("sqlite:///", ""), found)
    if res.get("created") is not None:
        res["stripe"] = relink_stripe()
        try:
            import paywall
            paywall._UCACHE.clear()
        except Exception:
            pass
    print("[accounts] " + json.dumps(res), flush=True)
    if res.get("created") is not None:
        with open(mark, "w") as f:
            json.dump(dict(res, at=dt.datetime.utcnow().isoformat() + "Z"), f)
