"""diag_splits.py — fetch DK Network splits page 1 per league; status, size, parse count, samples."""
import re
import sys

import httpx

import splits

with httpx.Client(timeout=20, headers={"User-Agent": "Mozilla/5.0 (LineLogic splits)"}, follow_redirects=True) as c:
    for sp, eg in splits.LEAGUES.items():
        try:
            r = c.get(splits.URL, params={"tb_eg": eg, "tb_edate": "n7days", "tb_emt": "0", "tb_page": 1})
            evs = splits.parse(r.text)
            print(sp, eg, r.status_code, len(r.text), "blocks", r.text.count('<div class="tb-se '), "parsed", len(evs),
                  "| titles", re.findall(r'tb-se-title-new[^>]*>(.*?)</h5>', r.text, re.S)[:2])
            for e in evs[:2]:
                print("   ", e["away"], "@", e["home"], e["when"], {k: [(x["sel"], x["handle"], x["bets"]) for x in v] for k, v in e["markets"].items()})
            if sp == "nba":
                for e in evs:
                    if "MIN" in e["away"] + e["home"]:
                        print("   MIN:", e)
                        i = r.text.find(e["home"])
                        print(r.text[i:i + 3000])
                        break
        except Exception as ex:
            print(sp, "ERR", ex)
# other date windows for a quiet league
for win in ("today", "tomorrow", "n7days", "n30days"):
    r = httpx.get(splits.URL, params={"tb_eg": splits.LEAGUES["ncaab"], "tb_edate": win, "tb_emt": "0"}, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True, timeout=20)
    print("ncaab", win, r.status_code, len(splits.parse(r.text)))
