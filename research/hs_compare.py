"""Download ESPN vs NHL headshots for a few players to compare (public images only)."""
import os, httpx, unicodedata
os.makedirs("shots", exist_ok=True)
H = {"User-Agent": "Mozilla/5.0"}
def n(s): return "".join(c for c in unicodedata.normalize("NFKD", s) if c.isalnum()).lower()
for team, espn in (("VGK", "vgk"), ("TOR", "tor"), ("EDM", "edm")):
    e = httpx.get(f"https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/teams/{espn}/roster", headers=H, timeout=20).json()
    eh = {}
    for grp in e.get("athletes") or []:
        for a in grp.get("items") or []:
            eh[n(a.get("fullName") or "")] = ((a.get("headshot") or {}).get("href"), a.get("id"))
    r = httpx.get(f"https://api-web.nhle.com/v1/roster/{team}/20262027", headers=H, timeout=20, follow_redirects=True).json()
    k = 0
    for grp in ("forwards", "defensemen", "goalies"):
        for p in r.get(grp) or []:
            nm = f"{p['firstName']['default']} {p['lastName']['default']}"
            hit = eh.get(n(nm))
            print(team, nm, "| espn:", hit, "| nhl:", p.get("headshot"))
            if hit and hit[0] and k < 3:
                for tag, u in (("espn", hit[0]), ("nhl", p["headshot"])):
                    b = httpx.get(u, headers=H, timeout=20, follow_redirects=True)
                    open(f"shots/{team}_{n(nm)}_{tag}.png", "wb").write(b.content)
                k += 1
    print(team, "espn roster", len(eh))
