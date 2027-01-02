#!/usr/bin/env python3
"""Daily tennis value scan: pricing, log and record. Standard library only.

  python3 scan.py price  matches.json             show every match + qualifying plays
  python3 scan.py add    matches.json             same, and append the plays to log.json
  python3 scan.py grade  results.json             grade open plays
  python3 scan.py record                          record, ROI, closing-line value

matches.json: [{"id","start_utc":"2027-01-02T03:00","event","a","b","url",
                "books":{"DraftKings":[1.53,2.51], ...},   decimal, [a, b]
                "ll_a":0.70 or null}]                      Line Logic P(a wins)
results.json: [{"id","winner":"a"|"b"|"void","close":{"DraftKings":[..,..],...}}]
              use "void" for a walkover or retirement; "close" is optional

Nick bets at FanDuel only (MY_BOOK). A side is a play only when FANDUEL'S price
beats the fair price (the median of the OTHER books with the vig removed) by
2-10%, at least 3 other books price the match, the odds are between 1.25 and
4.00, and it starts 10+ minutes from now. Another book's better price is never a
play. The record counts FanDuel plays only.
Line Logic's number is recorded for comparison; it does not create or block a play.
"""
import json, os, statistics, sys, datetime as dt
MY_BOOK = "FanDuel"
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log.json")
MIN_EV, MAX_EV, MIN_ODDS, MAX_ODDS, MIN_OTHERS, MAX_PLAYS = .02, .10, 1.25, 4.0, 3, 3


def fair(a, b):
    lo, hi = .5, 2.0
    for _ in range(60):
        k = (lo + hi) / 2
        if a ** -k + b ** -k < 1: hi = k
        else: lo = k
    return a ** -k


def am(d): return f"+{round((d - 1) * 100)}" if d >= 2 else f"{round(-100 / (d - 1))}"
def mine(k): return k.lower().replace(" ", "") == MY_BOOK.lower()
def load(): return json.load(open(LOG)) if os.path.exists(LOG) else []
def save(x): json.dump(x, open(LOG, "w"), indent=1, ensure_ascii=False)


def price(ms, now=None):
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    plays = []
    for m in ms:
        bk = {k: v for k, v in m["books"].items() if v and v[0] > 1 and v[1] > 1}
        start = dt.datetime.fromisoformat(m["start_utc"].replace("Z", ""))
        for i, s in enumerate("ab"):
            best = next((k for k in bk if mine(k)), None)
            if best is None or len(bk) < 2:
                print(f"{m[s]:24.24s} no {MY_BOOK} price, or no other book to compare"); continue
            oth = [fair(*v) for k, v in bk.items() if k != best]
            p = statistics.median(oth); p = p if i == 0 else 1 - p
            d = bk[best][i]; ev = p * d - 1
            ll = m.get("ll_a"); ll = None if ll is None else (ll if i == 0 else 1 - ll)
            why = ("started" if start < now + dt.timedelta(minutes=10) else
                   "too few books" if len(oth) < MIN_OTHERS else
                   "odds range" if not MIN_ODDS <= d <= MAX_ODDS else
                   "no edge" if ev < MIN_EV else "edge too big, likely a bad price" if ev > MAX_EV else "PLAY")
            print(f"{m[s]:24.24s} {am(d):>5s} {MY_BOOK} fair {am(1/p):>5s} ({p:.1%}) edge {ev*100:+5.1f}%  LL {'-' if ll is None else f'{ll:.0%}'}  {why}")
            if why == "PLAY":
                plays.append({"id": m["id"], "side": s, "pick": m[s], "opp": m["b" if s == "a" else "a"], "event": m.get("event"),
                              "url": m.get("url"), "start_utc": m["start_utc"], "book": MY_BOOK, "odds": d, "american": am(d), "fair": round(p, 4),
                              "ev": round(ev, 4), "min_odds": round((1 + MIN_EV) / p, 3), "min_american": am((1 + MIN_EV) / p),
                              "ll": None if ll is None else round(ll, 3), "logged": now.isoformat(timespec="minutes"), "result": None, "close_fair": None})
    return sorted(plays, key=lambda x: -x["ev"])[:MAX_PLAYS]


def grade(rs):
    log, by = load(), {r["id"]: r for r in rs}
    for p in log:
        r = by.get(p["id"])
        if not r or p["result"]: continue
        p["result"] = "void" if r["winner"] == "void" else "W" if r["winner"] == p["side"] else "L"
        c = [fair(*v) for v in (r.get("close") or {}).values() if v and v[0] > 1 and v[1] > 1]
        if c:
            q = statistics.median(c); p["close_fair"] = round(q if p["side"] == "a" else 1 - q, 4)
    save(log)


def line(name, x):
    x = [p for p in x if p["result"] in ("W", "L")]
    if not x: return print(f"{name}: none graded")
    u = sum(p["odds"] - 1 if p["result"] == "W" else -1 for p in x); w = sum(p["result"] == "W" for p in x)
    c = [p["close_fair"] * p["odds"] - 1 for p in x if p.get("close_fair")]
    print(f"{name}: {w}-{len(x)-w}, {u:+.2f}u, ROI {u/len(x):+.1%}" + (f", value vs close {sum(c)/len(c):+.1%} ({sum(v>0 for v in c)}/{len(c)} beat it)" if c else ""))


def record():
    log = [p for p in load() if mine(p["book"])]; line("All", log)
    wk = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).isoformat()[:16]
    line("Last 7 days", [p for p in log if p["start_utc"] >= wk])
    line("Line Logic agrees", [p for p in log if p["ll"] is not None and p["ll"] * p["odds"] > 1])
    line("Line Logic disagrees", [p for p in log if p["ll"] is not None and p["ll"] * p["odds"] <= 1])
    days = {}
    for p in log: days.setdefault(p["logged"][:10], []).append(p)
    par = []
    for d in days.values():
        t = sorted(d, key=lambda x: -x["ev"])[:2]
        if len(t) == 2 and all(p["result"] in ("W", "L") for p in t):
            par.append({"odds": t[0]["odds"] * t[1]["odds"], "result": "W" if all(p["result"] == "W" for p in t) else "L"})
    line("Two-player parlay of each day's top two", par)
    print("Open:", sum(p["result"] is None for p in log))


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "record": record()
    elif cmd == "grade": grade(json.load(open(sys.argv[2]))); record()
    else:
        pl = price(json.load(open(sys.argv[2])))
        print("\nPLAYS:", "none" if not pl else "")
        for p in pl: print(f"  {p['pick']} over {p['opp']}: {p['american']} at {p['book']}, good to {p['min_american']}, edge {p['ev']:+.1%}")
        if cmd == "add":
            log = load(); have = {p["id"] for p in log}; save(log + [p for p in pl if p["id"] not in have])
