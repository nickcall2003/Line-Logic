import httpx, time
S="https://www.thelinelogic.com"; c=httpx.Client(timeout=60)
for i in range(30):
    t0=time.time()
    try: r=c.get(S+"/healthz"); print(i, r.status_code, r.text[:60], f"{time.time()-t0:.2f}s", flush=True)
    except Exception as e: print(i,"ERR",str(e)[:80], flush=True)
    time.sleep(10)
