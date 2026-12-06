"""diag_teamstats.py — schema of ESPN team season statistics (with ranks) per sport."""
import json

import httpx

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124 Safari/537.36", "Referer": "https://www.espn.com/"}
for sp, path, tid in (("ncaab", "basketball/mens-college-basketball", "2641"), ("nba", "basketball/nba", "13"),
                      ("nfl", "football/nfl", "23"), ("ncaaf", "football/college-football", "2641"), ("nhl", "hockey/nhl", "6")):
    for host in ("site.api.espn.com", "site.web.api.espn.com"):
        r = httpx.get(f"https://{host}/apis/site/v2/sports/{path}/teams/{tid}/statistics", headers=H, timeout=20)
        print("=====", sp, host, r.status_code, len(r.text))
        if r.status_code != 200:
            continue
        d = r.json()
        print("top keys", list(d.keys())[:12])
        res = d.get("results") or d
        sp_ = (res.get("splits") if isinstance(res, dict) else None) or (d.get("splits"))
        cats = (sp_ or {}).get("categories") or []
        for c in cats[:6]:
            st = c.get("stats") or []
            print(" cat", c.get("name"), len(st), [(s.get("name"), s.get("displayValue"), s.get("rank"), s.get("rankDisplayValue")) for s in st[:8]])
        if not cats:
            print(json.dumps(d)[:1500])
        break
