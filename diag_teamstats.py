"""diag_teamstats.py — stat names per category in ESPN team season statistics."""
import httpx

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124 Safari/537.36", "Referer": "https://www.espn.com/"}
for sp, path, tid in (("ncaab", "basketball/mens-college-basketball", "2641"), ("nba", "basketball/nba", "13"),
                      ("nfl", "football/nfl", "23"), ("ncaaf", "football/college-football", "2641"), ("nhl", "hockey/nhl", "6")):
    d = httpx.get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/teams/{tid}/statistics", headers=H, timeout=20).json()
    print("=====", sp)
    for c in ((d.get("results") or {}).get("stats") or {}).get("categories") or []:
        print(" ", c.get("name"), "|", ", ".join(f"{s.get('name')}={s.get('displayValue')}{'/g=' + str(s.get('perGameDisplayValue')) if s.get('perGameDisplayValue') else ''}{' r' + str(s.get('rank')) if s.get('rank') else ''}" for s in c.get("stats") or []))
