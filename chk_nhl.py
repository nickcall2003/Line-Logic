import httpx
B="https://www.thelinelogic.com"; c=httpx.Client(timeout=60)
rows=c.get(B+"/api/perf/rows").json()["rows"]
print([r for r in rows if r[0]=="P" and r[2]=="ml"])
for d in ["2026-12-05","2026-12-06","2026-12-07","2026-12-08"]:
    for p in c.get(B+f"/api/plays?date={d}").json().get("plays",[]):
        if p["kind"]!="spread":
            print(d,p["sport"],p["ref"],p["pick"],p["side"],p["price"],"close",p["close"],p["beat_close"],p["result"])
