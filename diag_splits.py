"""diag_splits.py — raw markup of one NHL / NCAAB splits block + the league picker options."""
import re

import httpx

import splits

with httpx.Client(timeout=20, headers={"User-Agent": "Mozilla/5.0 (LineLogic splits)"}, follow_redirects=True) as c:
    r = c.get(splits.URL, params={"tb_eg": 42133, "tb_edate": "n7days", "tb_emt": "0", "tb_page": 1})
    t = r.text
    opts = re.findall(r'<option[^>]*value="(\d+)"[^>]*>(.*?)</option>', t, re.S)
    print("OPTIONS", [(v, re.sub(r"\s+", " ", n).strip()) for v, n in opts][:80])
    for m in re.finditer(r'tb_eg=(\d+)[^"]*"[^>]*>(.*?)<', t):
        pass
    links = set(re.findall(r'tb_eg=(\d+)', t))
    print("tb_eg ids on page", sorted(links)[:60])
    i = t.find('<div class="tb-se ')
    print("NHL BLOCK:\n", t[i:i + 2600])
    r = c.get(splits.URL, params={"tb_eg": 92483, "tb_edate": "n7days", "tb_emt": "0", "tb_page": 1})
    t = r.text
    i = t.find('<div class="tb-se ')
    print("NCAAB BLOCK:\n", t[i:i + 1800])
