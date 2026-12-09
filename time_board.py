import httpx, time
S="https://www.thelinelogic.com"; c=httpx.Client(timeout=120)
print(c.get(S+"/healthz").json())
for i in range(8):
    for p in ["/api/ncaab/games?date=2026-12-09", "/api/nba/games?date=2026-12-09", "/api/plays"]:
        t0=time.time()
        try: r=c.get(S+p+f"&_t={time.time()}" if "?" in p else S+p); print(f"{i} {p:40s} {r.status_code} {time.time()-t0:6.2f}s")
        except Exception as e: print(i,p,"ERR",e)
    time.sleep(6)
