import httpx, json, os
os.makedirs("shots", exist_ok=True)
c = httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
L = "basketball/mens-college-basketball"
store = {}
def get(url, params=None):
    r = c.get(url, params=params); r.raise_for_status(); d = r.json()
    store[url + json.dumps(params or {}, sort_keys=True)] = d
    return d
for ev in ("401921705", "401906764"):
    s = get(f"https://site.web.api.espn.com/apis/site/v2/sports/{L}/summary", {"event": ev})
    comp = s["header"]["competitions"][0]
    yr = s["header"]["season"]["year"]
    for t in comp["competitors"]:
        tid = t["team"]["id"]
        get(f"https://site.api.espn.com/apis/site/v2/sports/{L}/teams/{tid}/schedule")
        try:
            get(f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/mens-college-basketball/seasons/{yr}/types/2/teams/{tid}/statistics")
        except Exception as e:
            print("core", e)
json.dump(store, open("shots/wu_fixtures.json", "w"))
print("saved", len(store))
