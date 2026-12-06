"""diag_splits.py — does ESPN keep lines on completed games? scoreboard odds vs core odds API."""
import json

import httpx

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Referer": "https://www.espn.com/"}
for host in ("site.web.api.espn.com", "site.api.espn.com"):
    r = httpx.get(f"https://{host}/apis/site/v2/sports/basketball/nba/scoreboard", params={"dates": "20261202"}, headers=H, timeout=20)
    evs = r.json().get("events", [])
    comp = evs[0]["competitions"][0] if evs else {}
    print(host, r.status_code, len(evs), "odds:", json.dumps(comp.get("odds"))[:400])
ev = evs[0]["id"] if evs else None
for lg, eid in (("basketball/leagues/nba", ev),):
    r = httpx.get(f"https://sports.core.api.espn.com/v2/sports/{lg}/events/{eid}/competitions/{eid}/odds", headers=H, timeout=20)
    items = r.json().get("items", [])
    print("core", r.status_code, len(items))
    for x in items[:3]:
        h = x.get("homeTeamOdds") or {}
        print("  ", (x.get("provider") or {}).get("id"), (x.get("provider") or {}).get("name"), "spread", x.get("spread"), "ou", x.get("overUnder"), "details", x.get("details"),
              "close", json.dumps((h.get("close") or {}).get("pointSpread")), "open", json.dumps((h.get("open") or {}).get("pointSpread")))
r = httpx.get("https://site.web.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard", params={"dates": "20261202", "groups": "50"}, headers=H, timeout=20)
evs = r.json().get("events", [])
print("ncaab games", len(evs), "with odds", sum(1 for e in evs if (e["competitions"][0].get("odds"))))
if evs:
    eid = evs[0]["id"]
    r = httpx.get(f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/mens-college-basketball/events/{eid}/competitions/{eid}/odds", headers=H, timeout=20)
    for x in r.json().get("items", [])[:2]:
        print("  ncaab core", (x.get("provider") or {}).get("name"), x.get("spread"), x.get("overUnder"), x.get("details"))
