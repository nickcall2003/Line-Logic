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


def notify(session_factory, plays):
    """Queue or send a batch of newly posted plays. Never raises."""
    if not enabled() or not plays:
        return
    slim = [{"sport": p.get("sport"), "pick": p.get("pick"),
             "price": p.get("market_odds", p.get("price")), "edge_pct": p.get("edge_pct")}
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
    sent = gone = failed = 0
    try:
        from models import PushSub
        with session_factory() as db:
            subs = db.query(PushSub).all()
            for s in subs:
                r = send_one(s, payload)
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
        print(f"[push] flush failed: {e}")
    print(f"[push] {len(q)} plays -> sent {sent}, dropped {gone}, failed {failed}")
    return {"sent": sent, "dropped": gone, "failed": failed, "plays": len(q)}
