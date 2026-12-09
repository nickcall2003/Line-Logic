import httpx, json
c = httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
L = "basketball/mens-college-basketball"
sc = c.get(f"https://site.api.espn.com/apis/site/v2/sports/{L}/teams/248/schedule").json()
nxt = [e for e in sc["events"] if not e["competitions"][0]["status"]["type"]["completed"]][0]
ev = nxt["id"]; print("NEXT", ev, nxt["name"])
s = c.get(f"https://site.web.api.espn.com/apis/site/v2/sports/{L}/summary", params={"event": ev}).json()
print("TOPKEYS", sorted(s.keys()))
for t in s.get("boxscore", {}).get("teams", []):
    print("BOX", t["team"]["displayName"], [(x.get("name"), x.get("label"), x.get("displayValue")) for x in t.get("statistics", [])][:30])
for t in s.get("leaders", [])[:2]:
    print("LEAD", t.get("team", {}).get("displayName"), [(l.get("name"), l.get("displayName"), [(a.get("athlete", {}).get("displayName"), a.get("displayValue"), a.get("summary")) for a in l.get("leaders", [])[:3]]) for l in t.get("leaders", [])])
for t in s.get("lastFiveGames", [])[:2]:
    print("LAST5", t.get("team", {}).get("displayName"), [(e.get("gameResult"), e.get("score"), e.get("atVs"), e.get("opponent", {}).get("displayName")) for e in t.get("events", [])])
for a in s.get("againstTheSpread", [])[:2]:
    print("ATS", a.get("team", {}).get("displayName"), json.dumps(a.get("records"))[:500])
print("PRED", json.dumps(s.get("predictor", {}))[:400])
print("INJ", json.dumps(s.get("injuries", []))[:600])
pc = s.get("pickcenter", [])
if pc: print("PC", {k: pc[0].get(k) for k in ("details", "overUnder", "spread")}, json.dumps(pc[0].get("homeTeamOdds"))[:400])
print("ODDS", json.dumps(s.get("odds", []))[:300])
# core team stats with ranks
r = c.get(f"https://sports.core.api.espn.com/v2/sports/{L.replace('basketball/','basketball/leagues/')}/seasons/2027/types/2/teams/248/statistics")
print("CORE", r.status_code)
try:
    j = r.json()
    for cat in j["splits"]["categories"]:
        print("CORECAT", cat["name"], [(x["name"], x.get("displayValue"), x.get("rank"), x.get("rankDisplayValue")) for x in cat["stats"]][:14])
except Exception as e:
    print("core err", e, r.text[:300])
for url in [f"https://site.web.api.espn.com/apis/common/v3/sports/{L}/statistics/byathlete?team=248&limit=20",
            f"https://site.api.espn.com/apis/site/v2/sports/{L}/teams/248/roster?enable=stats",
            f"https://site.web.api.espn.com/apis/site/v3/sports/{L}/teams/248/leaders",
            f"https://site.web.api.espn.com/apis/common/v3/sports/{L}/teams/248/statistics"]:
    r = c.get(url)
    print("URL", url.split("/apis/")[1][:80], r.status_code, r.text[:700].replace("\n", " "))
