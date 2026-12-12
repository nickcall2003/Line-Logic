"""
push.py
-------
Web push alerts for posted plays. A reader opts in from Today's Plays; when new
plays post we send ONE notification per batch to every subscribed browser.

No secrets to manage: the server makes its own VAPID key pair the first time it
is needed and keeps it on the /data volume. Overnight (11 PM - 8 AM Central)
alerts are held and sent as one digest in the morning.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import threading

_DIR = os.environ.get("PUSH_DIR", "/data")
_KEY = os.path.join(_DIR, "vapid_private.pem")
_PUB = os.path.join(_DIR, "vapid_public.txt")
_QUEUE = os.path.join(_DIR, "push_queue.json")
_SUBJECT = os.environ.get("PUSH_SUBJECT", "https://www.thelinelogic.com")
_lock = threading.Lock()


def enabled():
    return os.environ.get("PUSH_ALERTS", "1").strip().lower() not in ("0", "false", "no")


def public_key():
    """URL-safe base64 VAPID public key (application server key)."""
    with _lock:
        if os.path.exists(_KEY) and os.path.exists(_PUB):
            with open(_PUB) as f:
                return f.read().strip()
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        pk = ec.generate_private_key(ec.SECP256R1())
        pem = pk.private_bytes(serialization.Encoding.PEM,
                               serialization.PrivateFormat.TraditionalOpenSSL,
                               serialization.NoEncryption())
        raw = pk.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
        pub = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        with open(_KEY, "wb") as f:
            f.write(pem)
        os.chmod(_KEY, 0o600)
        with open(_PUB, "w") as f:
            f.write(pub)
        return pub


def send_one(sub, payload):
    """Send to one subscription row. Returns 'ok', 'gone' (drop it) or 'fail'."""
    from pywebpush import webpush, WebPushException
    public_key()                                   # make sure the key exists
    info = {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}}
    try:
        webpush(subscription_info=info, data=json.dumps(payload),
                vapid_private_key=_KEY, vapid_claims={"sub": _SUBJECT},
                ttl=6 * 3600, timeout=10)
        return "ok"
    except WebPushException as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        return "gone" if code in (404, 410) else "fail"
    except Exception:
        return "fail"


def _ct_now():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Chicago"))
    except Exception:
        return dt.datetime.utcnow() - dt.timedelta(hours=6)


def quiet_now():
    h = _ct_now().hour
    return h >= 23 or h < 8


def _load_queue():
    try:
        with open(_QUEUE) as f:
            return json.load(f) or []
    except Exception:
        return []


def _save_queue(q):
    try:
        with open(_QUEUE, "w") as f:
            json.dump(q[-200:], f)
    except Exception:
        pass


def _fmt_price(o):
    try:
        o = int(o)
        return f"+{o}" if o > 0 else str(o)
    except Exception:
        return ""


def build_payload(plays):
    """One notification for a batch of plays: [{sport, pick, price, edge_pct}]."""
    ps = sorted(plays, key=lambda p: -float(p.get("edge_pct") or 0))
    n = len(ps)
    title = "New play posted" if n == 1 else f"{n} new plays posted"
    lines = []
    for p in ps[:3]:
        lines.append(f"{str(p.get('sport', '')).upper()} {p.get('pick', '')} "
                     f"{_fmt_price(p.get('price'))} · edge +{p.get('edge_pct')}%")
    body = "\n".join(lines) + (f"\n+{n - 3} more" if n > 3 else "")
    return {"title": title, "body": body, "url": "/#plays",
            "tag": "plays-" + _ct_now().strftime("%Y%m%d")}


def build_teaser(plays, free):
    """What a free subscriber gets for a batch: the free play in full (if it's
    in the batch) and how many Pro plays posted with it."""
    n, nf = len(plays), len(free)
    locked = n - nf
    lines = [f"Free play: {str(p.get('sport', '')).upper()} {p.get('pick', '')} {_fmt_price(p.get('price'))}"
             for p in free[:1]]
    if locked:
        lines.append(f"\U0001F512 {locked} {'Pro play' if locked == 1 else 'Pro plays'} posted. "
                     "They unlock for everyone when their games end.")
    title = ("Today's free play is up" if nf else
             ("New Pro play posted" if locked == 1 else f"{locked} new Pro plays posted"))
    return {"title": title, "body": "\n".join(lines), "url": "/#plays",
            "tag": "plays-" + _ct_now().strftime("%Y%m%d")}


def prefs_of(sub):
    """{'plays': bool, 'results': bool} for a subscription row."""
    try:
        d = json.loads(sub.prefs) if getattr(sub, "prefs", None) else None
    except Exception:
        d = None
    if not isinstance(d, dict):
        return {"plays": True, "results": False}
    return {"plays": bool(d.get("plays", True)), "results": bool(d.get("results", False))}


def clean_prefs(d):
    d = d if isinstance(d, dict) else {}
    return {"plays": bool(d.get("plays", True)), "results": bool(d.get("results", True))}


def send_to(session_factory, payload, want, payload_for=None):
    """Send one payload to every subscriber whose prefs include `want`
    (payload_for(sub), when given, picks each subscriber's payload)."""
    sent = gone = failed = 0
    try:
        from models import PushSub
        with session_factory() as db:
            for s in db.query(PushSub).all():
                if not prefs_of(s).get(want):
                    continue
                r = send_one(s, payload_for(s) if payload_for else payload)
                if r == "ok":
                    sent += 1
                    s.fails = 0
                    s.last_sent = dt.datetime.utcnow()
                elif r == "gone":
                    gone += 1
                    db.delete(s)
                else:
                    failed += 1
                    s.fails = (s.fails or 0) + 1
                    if s.fails >= 5:
                        db.delete(s)
            db.commit()
    except Exception as e:
        print(f"[push] send {want} failed: {e}")
    return {"sent": sent, "dropped": gone, "failed": failed}


_RES_SENT = os.path.join(_DIR, "push_results_sent.json")


def _res_sent():
    try:
        with open(_RES_SENT) as f:
            return set(json.load(f) or [])
    except Exception:
        return set()


def results_payload(day, rows):
    """rows: [{pick, sport, result, units}] for one slate, all graded."""
    w = sum(1 for r in rows if r["result"] == "win")
    l = sum(1 for r in rows if r["result"] == "loss")
    p = sum(1 for r in rows if r["result"] == "push")
    u = sum(float(r.get("units") or 0) for r in rows)
    today = _ct_now().date()
    when = "Tonight's" if day == today else ("Last night's" if (today - day).days == 1 else day.strftime("%b %-d"))
    rec = f"{w}–{l}" + (f"–{p}" if p else "")
    title = f"{when} plays: {rec} ({u:+.2f}u)"
    mark = {"win": "✓", "loss": "✗", "push": "•"}
    lines = [f"{mark.get(r['result'], '')} {str(r.get('sport') or '').upper()} {r.get('pick', '')}" for r in rows[:4]]
    body = "\n".join(lines) + (f"\n+{len(rows) - 4} more" if len(rows) > 4 else "")
    return {"title": title, "body": body, "url": "/#results", "tag": "results-" + day.isoformat()}


def results_digest(session_factory, day, rows):
    """Send a slate's results once, when every play on it is graded. Held in
    quiet hours (sent at 8 AM). Returns True once it has been sent."""
    if not enabled() or not rows:
        return False
    key = day.isoformat()
    with _lock:
        done = _res_sent()
        if key in done:
            return True
        if quiet_now():
            return False
        done.add(key)
        try:
            with open(_RES_SENT, "w") as f:
                json.dump(sorted(done)[-60:], f)
        except Exception:
            pass
    r = send_to(session_factory, results_payload(day, rows), "results")
    print(f"[push] results {key}: {r}")
    return True


def notify(session_factory, plays):
    """Queue or send a batch of newly posted plays. Never raises."""
    if not enabled() or not plays:
        return
    slim = [{"sport": p.get("sport"), "pick": p.get("pick"),
             "price": p.get("market_odds", p.get("price")), "edge_pct": p.get("edge_pct"),
             "ref": str(p.get("ref") or p.get("id") or ""), "kind": p.get("kind")}
            for p in plays]
    with _lock:
        q = _load_queue() + slim
        _save_queue(q)
    if not quiet_now():
        threading.Thread(target=flush, args=(session_factory,), daemon=True).start()


def flush(session_factory):
    """Send whatever is queued (outside quiet hours). Returns counts."""
    if not enabled() or quiet_now():
        return {"sent": 0, "queued": len(_load_queue()), "quiet": quiet_now()}
    with _lock:
        q = _load_queue()
        if not q:
            return {"sent": 0, "queued": 0}
        _save_queue([])
    payload = build_payload(q)
    payload_for = None
    try:
        import paywall
        if paywall.paywall_on():
            # Line Logic Pro: members get the plays; everyone else gets the
            # day's free play (if it's in this batch) and a count of the rest.
            paywall._FREE["t"] = 0
            free = [x for x in q if paywall.is_free_ref(x.get("sport"), x.get("ref"))]
            teaser = build_teaser(q, free)
            with session_factory() as db:
                pro_ids = paywall.push_pro_users(db)
            payload_for = lambda s: payload if getattr(s, "user_id", None) in pro_ids else teaser
    except Exception as e:
        print(f"[push] pro split failed: {e}")
    r = send_to(session_factory, payload, "plays", payload_for)
    print(f"[push] {len(q)} plays -> sent {r['sent']}, dropped {r['dropped']}, failed {r['failed']}")
    return dict(r, plays=len(q))
