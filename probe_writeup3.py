import httpx, json
c = httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
L = "basketball/mens-college-basketball"
j = c.get(f"https://site.web.api.espn.com/apis/site/v3/sports/{L}/teams/248/leaders").json()
print("V3KEYS", list(j.keys()))
lead = j.get("leaders") or {}
print("LEADKEYS", list(lead.keys()) if isinstance(lead, dict) else type(lead))
cats = lead.get("categories", []) if isinstance(lead, dict) else []
for cat in cats[:6]:
    print("CAT", cat.get("name"), cat.get("displayName"), [(l.get("athlete", {}).get("displayName"), l.get("displayValue"), l.get("statistics") and [(s.get("name"), s.get("displayValue")) for s in l.get("statistics", [])][:6]) for l in cat.get("leaders", [])[:6]])
j = c.get(f"https://site.api.espn.com/apis/site/v2/sports/{L}/teams/248/roster?enable=stats").json()
a = j.get("athletes", [])[0]
print("ROSTERKEYS", list(a.keys()))
print("ROSTERSTATS", json.dumps(a.get("statistics") or a.get("stats") or {})[:600])
j = c.get(f"https://site.web.api.espn.com/apis/common/v3/sports/{L}/statistics/byathlete", params={"team": "248", "limit": 15, "sort": "offensive.avgPoints:desc"}).json()
print("BYATH", [ (x["athlete"]["displayName"], x["athlete"].get("teamId") or x["athlete"].get("teamShortName")) for x in j.get("athletes", [])[:6]])
print("BYATHCATS", json.dumps(j.get("categories", [])[:2])[:500])
print("BYATH0", json.dumps(j.get("athletes", [{}])[0].get("categories", []))[:600])
