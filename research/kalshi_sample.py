import json, os, time, httpx
B = "https://api.elections.kalshi.com/trade-api/v2"
c = httpx.Client(timeout=30, headers={"User-Agent": "LineLogicResearch/1.0"})
def get(p, **q):
    for i in range(6):
        r = c.get(B + p, params=q)
        if r.status_code == 429: time.sleep(2 + 2 * i); continue
        if r.status_code >= 400: print("HTTP", r.status_code, p, r.text[:200]); return {}
        return r.json()
    return {}
for s in ("KXNBAREB", "KXNBAPTS"):
    j = get("/markets", series_ticker=s, limit=6, status="settled")
    print("==", s, "cursor" if j.get("cursor") else "", len(j.get("markets") or []))
    for m in (j.get("markets") or [])[:2]:
        print(json.dumps(m, indent=0)[:2500])
    ev = get("/events", series_ticker=s, limit=3, status="settled")
    print("events:", json.dumps(ev.get("events", [])[:2], indent=0)[:1500])
    if j.get("markets"):
        m = j["markets"][0]
        t = m["ticker"]
        ct = m.get("close_time"); ot = m.get("open_time")
        import datetime as dt
        def ts(x): return int(dt.datetime.fromisoformat(x.replace("Z","+00:00")).timestamp())
        cs = get(f"/series/{s}/markets/{t}/candlesticks", start_ts=ts(ot), end_ts=ts(ct), period_interval=60)
        print("candles", json.dumps(cs)[:1500])
        h = get(f"/historical/markets/{t}/candlesticks", start_ts=ts(ot), end_ts=ts(ct), period_interval=60)
        print("hist candles", json.dumps(h)[:800])
        tr = get("/markets/trades", ticker=t, limit=5)
        print("trades", json.dumps(tr)[:800])
print("cutoff", json.dumps(get("/historical/cutoff"))[:400])
