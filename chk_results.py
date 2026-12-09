import httpx
B="https://www.thelinelogic.com"; c=httpx.Client(timeout=60)
d=c.get(B+"/api/results/recent?days=4").json()
print("source:", d.get("source"), "summary:", d.get("summary"))
for day in d.get("days", []):
    print(day["date"], day["record"], day["units"], "roi", day.get("roi_pct"))
    for p in day["picks"]:
        print("   ", p["result"].upper(), p["pick"], p["odds"], p["sport"], p["stake"], p["units"])
# cross-check each slate against /api/plays for that date
for day in d.get("days", []):
    pl = c.get(B+f"/api/plays?date={day['date']}").json().get("plays", [])
    site = {(x["pick"], x.get("result")) for x in pl if x.get("result") in ("win","loss","push")}
    feed = {(x["pick"], x["result"]) for x in day["picks"]}
    print(day["date"], "MATCH" if site == feed else f"DIFF site-only={site-feed} feed-only={feed-site}")
