import httpx, json
c = httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
B = "https://www.thelinelogic.com"
pl = c.get(B + "/api/plays?date=2026-12-08").json()["plays"]
ala = [p for p in pl if "Alabama" in p["pick"]][0]
print("PLAY", {k: ala.get(k) for k in ("sport", "ref", "pick", "match", "line", "price", "prob", "edge_pct", "model_line", "why", "reason")})
print("PLAYKEYS", sorted(ala.keys()))
ev = ala["ref"]
s = c.get("https://site.web.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary", params={"event": ev}).json()
print("TOPKEYS", sorted(s.keys()))
comp = s["header"]["competitions"][0]
print("NEUTRAL", comp.get("neutralSite"), "DATE", comp.get("date"), "BCAST", [b.get("media", {}).get("shortName") for b in comp.get("broadcasts", [])])
print("VENUE", json.dumps(s.get("gameInfo", {}).get("venue", {}))[:300])
for t in comp["competitors"]:
    print("COMP", t["homeAway"], t["team"]["displayName"], t["team"]["id"], [ (r.get("type"), r.get("summary")) for r in t.get("record", [])], "rank", t.get("rank"))
for t in s.get("boxscore", {}).get("teams", []):
    print("BOXTEAM", t["team"]["displayName"], [(x.get("name"), x.get("displayValue"), x.get("rank") ) for x in t.get("statistics", [])][:40])
for t in s.get("leaders", [])[:2]:
    print("LEADERS", t.get("team", {}).get("displayName"), [(l.get("name"), [(a.get("athlete", {}).get("displayName"), a.get("displayValue")) for a in l.get("leaders", [])[:2]]) for l in t.get("leaders", [])])
for t in s.get("lastFiveGames", [])[:2]:
    print("LAST5", t.get("team", {}).get("displayName"), [(e.get("gameResult"), e.get("score"), e.get("atVs"), e.get("opponent", {}).get("displayName"), e.get("gameDate")) for e in t.get("events", [])])
print("ATS", json.dumps(s.get("againstTheSpread", []))[:700])
print("PICKCENTER", json.dumps(s.get("pickcenter", []))[:1200])
print("PREDICTOR", json.dumps(s.get("predictor", {}))[:300])
print("INJ", json.dumps(s.get("injuries", []))[:400])
print("STANDINGS", json.dumps(s.get("standings", {}))[:300])
print("SEASONSERIES", json.dumps(s.get("seasonseries", []))[:300])
print("NEWS", json.dumps(s.get("news", {}))[:200])
# team stats endpoint + schedule
tid = comp["competitors"][0]["team"]["id"]
ts = c.get(f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/teams/{tid}/statistics").json()
print("TEAMSTATS keys", list(ts.keys()))
try:
    cats = ts["results"]["stats"]["categories"]
    for cat in cats:
        print("CAT", cat["name"], [(x["name"], x.get("displayValue"), x.get("rank"), x.get("rankDisplayValue")) for x in cat["stats"]][:30])
except Exception as e:
    print("TS err", e, json.dumps(ts)[:600])
sc = c.get(f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/teams/{tid}/schedule").json()
evs = sc.get("events", [])
print("SCHED n", len(evs))
for e in evs[:12]:
    cp = e["competitions"][0]
    print("  ", e.get("date"), cp.get("neutralSite"), [(x["homeAway"], x["team"]["abbreviation"], (x.get("score") or {}).get("displayValue"), x.get("winner")) for x in cp["competitors"]], cp.get("status", {}).get("type", {}).get("completed"))
r = c.get("https://barttorvik.com/2027_team_results.csv")
print("TORVIK", r.status_code, r.text.split("\n")[0][:600])
r = c.get(f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/teams/{tid}/roster")
print("ROSTER", r.status_code, json.dumps(r.json().get("athletes", [])[:1])[:400])
r = c.get(f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/mens-college-basketball/teams/{tid}/athletes/statistics")
print("ATHSTATS", r.status_code, r.text[:600])
