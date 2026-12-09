import httpx, time
S = "https://www.thelinelogic.com"; c = httpx.Client(timeout=180)
for _ in range(20):
    try:
        if c.get(S + "/healthz").json().get("up_s", 1e9) < 400: break
    except Exception: pass
    time.sleep(15)
rows = c.get(S + "/api/writeups/today").json().get("writeups", [])
print("today", len(rows))
for r in rows:
    d = c.get(f"{S}/api/writeup/{r['sport']}/{r['ref']}?refresh=1").json()
    lead = ((d.get("sections") or [{}])[0].get("paras") or [""])[0]
    print(f"{r['pick']} | frozen={d.get('frozen')} pregame={d.get('pregame')} | {lead[:260]}")
