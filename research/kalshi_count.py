import time, httpx, collections, datetime as dt
B = "https://api.elections.kalshi.com/trade-api/v2"
c = httpx.Client(timeout=30)
for ser in ("KXNBAREB",):
    for path in ("/markets", "/historical/markets"):
        cur=None; n=0; pre=0; t0=time.time(); byday=collections.Counter()
        while True:
            q={"series_ticker":ser,"limit":1000}
            if path=="/markets": q["status"]="settled"
            if cur: q["cursor"]=cur
            r=c.get(B+path,params=q)
            if r.status_code!=200: print(path, r.status_code, r.text[:200]); break
            j=r.json(); ms=j.get("markets") or []
            for m in ms:
                n+=1
                ot=dt.datetime.fromisoformat(m["open_time"].replace("Z","+00:00")); oc=dt.datetime.fromisoformat(m["occurrence_datetime"].replace("Z","+00:00")) if m.get("occurrence_datetime") else None
                byday[m["close_time"][:7]]+=1
                if oc and (oc-ot).total_seconds()>3*3600: pre+=1
            cur=j.get("cursor")
            if not cur: break
        print(ser, path, "markets", n, "opened 3h+ before expected end", pre, dict(byday), round(time.time()-t0,1),"s")
